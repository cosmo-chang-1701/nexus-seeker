"""30D 滾動回撤守門的收盤 / 盤中判定與推播。"""

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pandas as pd
import pytest

import database
import market_time
from database.mdd_guard_state import load_mdd_state, save_mdd_state
from market_analysis.mdd_guard import INITIAL_MDD_STATE, MddState
from services import downside_risk_service as dsvc
from services import mdd_guard_service as svc

UID = 7001
D0, D1 = date(2026, 11, 30), date(2026, 12, 1)


@pytest.fixture
def notify_mock(db_conn: Any) -> Iterator[AsyncMock]:
    mock = AsyncMock(return_value=True)
    with (
        patch.object(svc, "notify", mock),
        patch.object(dsvc, "get_users_with_positions", return_value=[UID]),
        patch("services.llm_service.is_memory_safe", return_value=True),
    ):
        yield mock


def _bot() -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = True
    return bot


def _row(
    db_conn: Any,
    day: date,
    nav: float,
    close: float,
    ret: Optional[float] = None,
    base: Optional[date] = None,
    qty: float = 10.0,
) -> None:
    payload = {
        "shares": {"AAA": qty},
        "closes": {"AAA": close},
        "mdd": {
            "v": 1,
            "ok": True,
            "base_date": None if base is None else base.isoformat(),
            "returns": {} if ret is None else {"AAA": ret},
        },
    }
    db_conn.execute(
        "INSERT OR REPLACE INTO portfolio_nav_daily "
        "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
        (UID, day.isoformat(), nav, json.dumps(payload)),
    )
    db_conn.commit()


def _drop(db_conn: Any, ret: float) -> None:
    """全股票部位：D1 的指數回撤等於 `ret`。"""
    _row(db_conn, D0, 1000.0, 100.0)
    _row(db_conn, D1, 1000.0 * (1 + ret), 100.0 * (1 + ret), ret, D0)


def _asset(db_conn: Any, ctx: str, symbol: str, meta: dict[str, Any]) -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, ?, ?)",
        (UID, symbol, ctx, json.dumps(meta)),
    )
    db_conn.commit()


def _sent_embed(mock: AsyncMock) -> discord.Embed:
    assert mock.await_args is not None
    embed: discord.Embed = mock.await_args.kwargs["embed"]
    return embed


def _dedup(mock: AsyncMock) -> str:
    assert mock.await_args is not None
    return str(mock.await_args.kwargs["dedup_key"])


@pytest.mark.asyncio
async def test_yellow_at_exact_boundary_and_idempotent(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.05)
    await svc.run_mdd_eod_job(_bot(), D1)
    state = load_mdd_state(UID)
    assert state is not None and state.state == "YELLOW_COOLDOWN"
    assert state.pending_push is None
    notify_mock.assert_awaited_once()
    assert notify_mock.await_args is not None
    assert notify_mock.await_args.args[2] == "risk_portfolio_downside"
    assert _dedup(notify_mock).startswith("mdd_guard_yellow_")
    assert str(_sent_embed(notify_mock).title).startswith("🟡 [P2]")

    await svc.run_mdd_eod_job(_bot(), D1)
    notify_mock.assert_awaited_once()
    assert load_mdd_state(UID) == state


@pytest.mark.asyncio
async def test_red_at_exact_boundary_lists_positions_and_locks(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.068)
    _asset(db_conn, "HOLDING", "AAA", {"quantity": 10})
    _asset(db_conn, "HOLDING", "BOXX", {"quantity": 5})
    option = {"opt_type": "put", "strike": 90, "expiry": "2026-12-18"}
    _asset(db_conn, "TRADE", "BBB", {**option, "quantity": -2})
    _asset(db_conn, "TRADE", "CCC", option)
    _asset(db_conn, "TRADE", "OLD", {**option, "expiry": "2026-11-20", "quantity": 1})

    await svc.run_mdd_eod_job(_bot(), D1)

    state = load_mdd_state(UID)
    assert state is not None and state.state == "RED_LOCKOUT"
    assert state.red_lockout_until == date(2026, 12, 4)
    notify_mock.assert_awaited_once()
    assert _dedup(notify_mock) == f"mdd_guard_red_{UID}_20261201"
    embed = _sent_embed(notify_mock)
    assert "立即清空 BOXX／BIL／SHV／SGOV 以外的所有部位" in str(embed.description)
    listing = str(next(f.value for f in embed.fields if f.name == "📋 清倉清單"))
    assert "AAA：賣出 10 股" in listing
    assert "BBB 2026-12-18 $90 PUT：買回平倉 2 口" in listing
    assert "CCC 2026-12-18 $90 PUT：口數缺值，請自行核對" in listing
    assert "BOXX" not in listing and "OLD" not in listing
    for day in (2, 3, 4):
        assert await svc.is_red_lockout_active(UID, date(2026, 12, day)) is True
    assert await svc.is_red_lockout_active(UID, date(2026, 12, 7)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("boom"), False])
async def test_undelivered_push_is_resent_once(
    db_conn: Any, notify_mock: AsyncMock, failure: Any
) -> None:
    _drop(db_conn, -0.068)
    notify_mock.side_effect = [failure, True]
    await svc.run_mdd_eod_job(_bot(), D1)
    state = load_mdd_state(UID)
    assert state is not None and state.pending_push == "RED"

    await svc.run_mdd_eod_job(_bot(), D1)
    state = load_mdd_state(UID)
    assert state is not None and state.pending_push is None
    await svc.run_mdd_eod_job(_bot(), D1)
    assert notify_mock.await_count == 2
    keys = {c.kwargs["dedup_key"] for c in notify_mock.await_args_list}
    assert keys == {f"mdd_guard_red_{UID}_20261201"}


@pytest.mark.asyncio
async def test_intraday_resends_pending_without_reading(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.068)
    notify_mock.side_effect = [False, True]
    await svc.run_mdd_eod_job(_bot(), D1)
    with patch.object(market_time, "is_market_open", return_value=True):
        await svc.run_mdd_intraday_checks(
            _bot(), {}, datetime(2026, 12, 2, 10, tzinfo=market_time.ny_tz)
        )
    state = load_mdd_state(UID)
    assert state is not None and state.pending_push is None
    assert notify_mock.await_count == 2


async def _leave_red_pending(db_conn: Any, notify_mock: AsyncMock) -> None:
    _drop(db_conn, -0.068)
    notify_mock.return_value = False
    await svc.run_mdd_eod_job(_bot(), D1)
    state = load_mdd_state(UID)
    assert state is not None and state.pending_push == "RED"
    notify_mock.reset_mock()
    notify_mock.return_value = True


def _pending() -> Optional[str]:
    state: Optional[MddState] = load_mdd_state(UID)
    assert state is not None
    return state.pending_push


@pytest.mark.asyncio
async def test_released_lockout_drops_pending_red(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _leave_red_pending(db_conn, notify_mock)
    await svc.run_mdd_eod_job(_bot(), date(2026, 12, 7))
    assert _pending() is None
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_lockout_intraday_drops_pending_red(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _leave_red_pending(db_conn, notify_mock)
    with patch.object(market_time, "is_market_open", return_value=True):
        await svc.run_mdd_intraday_checks(
            _bot(), {}, datetime(2026, 12, 7, 10, tzinfo=market_time.ny_tz)
        )
    assert _pending() is None
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_yellow_view_drops_pending_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await save_mdd_state(UID, replace(INITIAL_MDD_STATE, pending_push="YELLOW"))
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _pending() is None
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_dedup_flag_counts_as_delivered(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.068)
    await database.save_kv_cache(f"mdd_guard_red_{UID}_20261201", True)
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _pending() is None
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_channel_keeps_pending_until_reenabled(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.068)
    with patch("database.is_notification_enabled", return_value=False):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert _pending() == "RED"
    notify_mock.assert_not_awaited()

    for _ in range(2):
        with patch("database.is_notification_enabled", return_value=True):
            await svc.run_mdd_eod_job(_bot(), date(2026, 12, 2))
    assert _pending() is None
    notify_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_intraday_uses_et_date_of_aware_now(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _row(db_conn, date(2026, 11, 27), 1000.0, 100.0)
    _row(db_conn, D0, 1000.0, 100.0, 0.0, date(2026, 11, 27))
    # UTC 12-02 01:00 = ET 12-01 20:00
    with patch.object(market_time, "is_market_open", return_value=True):
        await svc.run_mdd_intraday_checks(
            _bot(),
            {"AAA": (93.0, 100.0)},
            datetime(2026, 12, 2, 1, tzinfo=timezone.utc),
        )
    state = load_mdd_state(UID)
    assert state is not None and state.red_lockout_trigger_date == D1


@pytest.mark.asyncio
async def test_deposit_and_withdrawal_are_not_drawdown(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    d2 = date(2026, 12, 2)
    _row(db_conn, D0, 1000.0, 100.0)
    _row(db_conn, D1, 5000.0, 100.0, 0.0, D0)  # 入金
    _row(db_conn, d2, 1000.0, 100.0, 0.0, D1)  # 提領
    await svc.run_mdd_eod_job(_bot(), d2)
    state = load_mdd_state(UID)
    assert state is not None and state.state == "NORMAL"
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_today_snapshot_does_not_transition(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.07)
    await svc.run_mdd_eod_job(_bot(), date(2026, 12, 2))
    state = load_mdd_state(UID)
    assert state is not None and state.state == "NORMAL"
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_state_read_failure_writes_nothing(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.07)
    save = AsyncMock()
    with (
        patch.object(svc, "load_mdd_state", side_effect=ValueError("corrupt")),
        patch.object(svc, "save_mdd_state", save),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    save.assert_not_awaited()
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_follower_instance_does_nothing(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _drop(db_conn, -0.07)
    bot = _bot()
    bot._is_leader_instance = False
    await svc.run_mdd_eod_job(bot, D1)
    assert load_mdd_state(UID) is None
    notify_mock.assert_not_awaited()


async def _intraday(quote: tuple[float, float]) -> None:
    with patch.object(market_time, "is_market_open", return_value=True):
        await svc.run_mdd_intraday_checks(
            _bot(), {"AAA": quote}, datetime(2026, 12, 1, 11, tzinfo=market_time.ny_tz)
        )


@pytest.mark.asyncio
async def test_intraday_drop_triggers_red(db_conn: Any, notify_mock: AsyncMock) -> None:
    _row(db_conn, date(2026, 11, 27), 1000.0, 100.0)
    _row(db_conn, D0, 1000.0, 100.0, 0.0, date(2026, 11, 27))
    await _intraday((93.0, 100.0))
    state = load_mdd_state(UID)
    assert state is not None and state.state == "RED_LOCKOUT"
    notify_mock.assert_awaited_once()
    assert str(_sent_embed(notify_mock).title).startswith("🔴 [P0]")


@pytest.mark.asyncio
async def test_intraday_rebound_never_releases_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    _row(db_conn, date(2026, 11, 27), 1000.0, 100.0)
    _row(db_conn, D0, 1000.0, 100.0, 0.0, date(2026, 11, 27))
    await _intraday((94.0, 100.0))
    await _intraday((110.0, 100.0))
    state = load_mdd_state(UID)
    assert state is not None and state.state == "YELLOW_COOLDOWN"
    notify_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_pre_market_briefing_contains_mdd_field(db_conn: Any) -> None:
    from cogs.embed_builders.order_embeds.pre_market_briefing import (
        build_pre_market_briefing_embed,
    )

    database.upsert_user_config(UID, cash_reserve=0.0)
    _drop(db_conn, -0.02)
    field = await svc.build_mdd_report_field(UID, D1)
    embed = build_pre_market_briefing_embed(macro_data={}, mdd_fields=[field])
    value = str(next(f.value for f in embed.fields if f.name == "🛡️ 30D 滾動回撤守門"))
    for text in (
        "30D 回撤",
        "30D 峰值淨值",
        "距 -5.0% 黃燈安全空間",
        "距 -6.8% 紅燈安全空間",
        "目前 MDD 等級",
    ):
        assert text in value


# ---------------------------------------------------------------------------
# 零部位解除黃燈
# ---------------------------------------------------------------------------

D2 = date(2026, 12, 2)


async def _set_yellow(uid: int = UID) -> None:
    await save_mdd_state(uid, replace(INITIAL_MDD_STATE, state="YELLOW_COOLDOWN"))


def _state_name(uid: int = UID) -> str:
    state = load_mdd_state(uid)
    assert state is not None
    return state.state


def _liquidation_day(db_conn: Any, ret: float) -> None:
    """D0 持股、D1 全數出清（本日列 shares 為空）。"""
    _row(db_conn, D0, 1000.0, 100.0)
    payload = {
        "shares": {},
        "closes": {},
        "open_options": False,
        "mdd": {
            "v": 1,
            "ok": True,
            "base_date": D0.isoformat(),
            "returns": {"AAA": ret},
        },
    }
    db_conn.execute(
        "INSERT OR REPLACE INTO portfolio_nav_daily "
        "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
        (UID, D1.isoformat(), 1000.0 * (1 + ret), json.dumps(payload)),
    )
    db_conn.commit()


@pytest.mark.asyncio
async def test_flat_liquidation_row_releases_yellow_without_retrigger(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _set_yellow()
    _liquidation_day(db_conn, -0.06)
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "NORMAL"
    notify_mock.assert_not_awaited()

    with patch.object(market_time, "is_market_open", return_value=True):
        await svc.run_mdd_intraday_checks(
            _bot(), {}, datetime(D2.year, D2.month, D2.day, 11, 0)
        )
    assert _state_name() == "NORMAL"
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_flat_liquidation_day_loss_still_enters_red(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _set_yellow()
    _liquidation_day(db_conn, -0.07)
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "RED_LOCKOUT"
    notify_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_flat_account_without_row_releases_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _set_yellow()
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "NORMAL"
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_flat_boxx_only_holding_releases_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _set_yellow()
    _asset(db_conn, "HOLDING", "BOXX", {"quantity": 5})
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "NORMAL"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ctx", "meta"),
    [
        ("HOLDING", {"quantity": -3}),
        (
            "TRADE",
            {"opt_type": "put", "strike": 90, "expiry": "2026-12-18", "quantity": -1},
        ),
        ("HOLDING", {}),
    ],
)
async def test_flat_check_keeps_yellow_with_open_position(
    db_conn: Any, notify_mock: AsyncMock, ctx: str, meta: dict[str, Any]
) -> None:
    await _set_yellow()
    _asset(db_conn, ctx, "AAA", meta)
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "YELLOW_COOLDOWN"


@pytest.mark.asyncio
async def test_flat_check_read_failure_keeps_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    await _set_yellow()
    with patch.object(
        svc, "get_holding_quantities_strict", side_effect=RuntimeError("boom")
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "YELLOW_COOLDOWN"


@pytest.mark.asyncio
async def test_flat_release_is_per_user(db_conn: Any, notify_mock: AsyncMock) -> None:
    other = UID + 1
    await _set_yellow()
    await _set_yellow(other)
    _asset(db_conn, "HOLDING", "AAA", {"quantity": 1})
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "YELLOW_COOLDOWN"
    assert _state_name(other) == "NORMAL"


@pytest.mark.asyncio
async def test_flat_netted_short_strangle_keeps_yellow(
    db_conn: Any, notify_mock: AsyncMock
) -> None:
    """同標的短 Put＋短 Call 的 Delta 淨額為 0，但仍是未平倉部位。"""
    await _set_yellow()
    database.upsert_user_config(UID, cash_reserve=10_000.0)
    _row(db_conn, D0, 1000.0, 100.0)
    option = {"strike": 90, "expiry": "2026-12-18", "quantity": -1}
    _asset(db_conn, "TRADE", "AAA", {**option, "opt_type": "put"})
    _asset(db_conn, "TRADE", "AAA", {**option, "opt_type": "call"})
    closes = {"AAA": pd.Series([100.0, 98.0], index=pd.to_datetime([D0, D1]))}

    with patch.object(dsvc, "_fetch_closes", new=AsyncMock(return_value=closes)):
        await dsvc.run_daily_downside_job(_bot(), D1)
    row = dsvc.load_mdd_snapshots(UID)[-1]
    assert row.date == D1.isoformat() and row.ok
    assert row.shares == {} and row.open_options is True

    await svc.run_mdd_eod_job(_bot(), D1)
    assert _state_name() == "YELLOW_COOLDOWN"
