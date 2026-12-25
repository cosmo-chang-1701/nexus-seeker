"""單日換倉額度（3 筆）：認領／退回、第 3 筆通道 4 保留、現金情境、T+1 共用計數。"""

from __future__ import annotations

import asyncio
import itertools
import math
from collections.abc import Generator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders._core import NexusEmbed
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from database.connection import execute_write_async
from database.push_engine_state import MODE_DRY_RUN
from market_analysis.push_engine.card_payload import (
    ComplianceSnapshot,
    _compliance_line,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.silence_gate import (
    DailyCounters,
    SessionContext,
    SignalKind,
    SignalRequest,
    classify_cash_scenario,
    evaluate_silence_gate,
)
from tests.unit.test_wall_break_pipeline import (
    _account,
    _at,
    _funding_sources,
    _push,
    _settle,
)

DAY = date(2026, 12, 2)
DAY_TEXT = DAY.isoformat()
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
SESSION = SessionContext(
    True,
    datetime.min.time().replace(hour=9, minute=30),
    datetime.min.time().replace(hour=16),
)
T1_DAY = "2026-12-01"
_USERS = itertools.count(9000)


async def _wipe() -> None:
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    await execute_write_async("DELETE FROM push_engine_daily_state")


__all__ = ["_funding_sources"]


@pytest.fixture(autouse=True)
async def _clean(db_conn: Any) -> Any:
    await _wipe()
    yield
    await _wipe()


def _count(user_id: int, day: str = DAY_TEXT) -> int:
    return push_state.get_daily_state(user_id, MODE_DRY_RUN, day).active_trades_today


# ---------- 認領／退回 ----------
async def test_claim_race_at_two_yields_exactly_one() -> None:
    for _ in range(2):
        assert await push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 3)
    results = await asyncio.gather(
        push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 3),
        push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 3),
    )
    assert sorted(results) == [False, True]
    assert _count(1) == 3


async def test_claim_resets_on_new_day_and_release_never_negative() -> None:
    assert await push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 1)
    assert not await push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 1)
    assert await push_state.claim_active_trade(1, MODE_DRY_RUN, "2026-12-03", 1)
    await push_state.release_active_trade(1, MODE_DRY_RUN, "2026-12-03")
    await push_state.release_active_trade(1, MODE_DRY_RUN, "2026-12-03")
    assert _count(1, "2026-12-03") == 0


async def test_claim_with_non_positive_cap_is_refused() -> None:
    assert not await push_state.claim_active_trade(1, MODE_DRY_RUN, DAY_TEXT, 0)
    assert _count(1) == 0


# ---------- 現金情境 ----------
@pytest.mark.parametrize(
    ("cash", "collateral", "nav", "expected"),
    [
        (19000.0, 13000.0, 100000.0, "B"),
        (18999.0, 13000.0, 100000.0, "A"),
        (6000.0, 0.0, 100000.0, "B"),
        (None, 13000.0, 100000.0, "A"),
        (19000.0, None, 100000.0, "A"),
        (19000.0, -1.0, 100000.0, "A"),
        (19000.0, 13000.0, None, "A"),
        (19000.0, 13000.0, 0.0, "A"),
        (math.nan, 13000.0, 100000.0, "A"),
        (math.inf, 13000.0, 100000.0, "A"),
        (19000.0, math.nan, 100000.0, "A"),
        (19000.0, 13000.0, math.inf, "A"),
    ],
)
def test_classify_cash_scenario(
    cash: Optional[float],
    collateral: Optional[float],
    nav: Optional[float],
    expected: str,
) -> None:
    assert classify_cash_scenario(cash, collateral, nav) == expected


# ---------- 靜默防火牆 ----------
def _gate(
    active: int,
    scenario: Any = None,
    *,
    channel: str = "CH1",
    priority: Any = "P1",
    kind: SignalKind = "NEW_POSITION",
) -> Any:
    return evaluate_silence_gate(
        SignalRequest(priority, kind, "NVDA", channel),
        NOW,
        SESSION,
        (),
        True,
        DailyCounters(active, False, cash_scenario=scenario),
        None,
    )


@pytest.mark.parametrize("scenario", ["A", None])
def test_scenario_a_blocks_second_non_ch4_but_allows_ch4(scenario: Any) -> None:
    assert _gate(0, scenario).allowed
    blocked = _gate(1, scenario)
    assert blocked.reasons == ("第 3 筆額度保留給通道 4（情境 A：非通道 4 上限 1 筆）",)
    assert _gate(1, scenario, channel="CH4").allowed


def test_scenario_b_blocks_third_non_ch4_but_allows_ch4() -> None:
    assert _gate(1, "B").allowed
    blocked = _gate(2, "B", kind="ADD_POSITION")
    assert blocked.reasons == ("第 3 筆額度保留給通道 4（情境 B：非通道 4 上限 2 筆）",)
    assert _gate(2, "B", channel="CH4").allowed


def test_ch4_blocked_at_three() -> None:
    assert _gate(3, "B", channel="CH4").reasons == ("每日 3 筆熔斷",)


def test_p2_watch_and_exits_not_silenced_by_reservation() -> None:
    assert _gate(2, "A", priority="P2").allowed
    assert _gate(9, "A", priority="P0", kind="EXIT").allowed


def test_unknown_stopout_flag_locks_minus3x_buy() -> None:
    decision = evaluate_silence_gate(
        SignalRequest("P0", "MINUS3X_BUY"),
        NOW,
        SESSION,
        (),
        True,
        DailyCounters(0, None),  # type: ignore[arg-type]
        None,
    )
    assert "今日多單已停損，−3x 買入鎖定" in decision.reasons


# ---------- 宿主 Cog：認領 → 送出 → 退回 ----------
@pytest.fixture
def host() -> Generator[SimpleNamespace, None, None]:
    cog = mod.PushEngineDryRunCog(MagicMock())
    notify = AsyncMock(return_value=True)
    with patch.object(
        cog, "_macro_context", new=AsyncMock(return_value=([], True))
    ), patch(
        "services.mdd_guard_service.is_red_lockout_active",
        new=AsyncMock(return_value=False),
    ), patch.object(mod, "notify", new=notify):
        yield SimpleNamespace(
            cog=cog,
            notify=notify,
            user=next(_USERS),
            tick=mod._Tick(now_et=NOW, trade_date=DAY, session=SESSION),
        )


async def _send(
    host: SimpleNamespace,
    symbol: str,
    *,
    priority: Any = "P1",
    kind: SignalKind = "NEW_POSITION",
    channel: str = "CH1",
    live: bool = True,
) -> Any:
    return await host.cog._gate_and_record(
        host.tick,
        host.user,
        SignalRequest(priority, kind, symbol, channel),
        event_kind="CH1_ENTRY",
        reasons=(),
        payload={},
        channel=channel,
        embed=NexusEmbed(title="t") if live else None,
        notif_channel="push_engine_p1_entry" if live else None,
    )


@pytest.mark.parametrize("kind", ["NEW_POSITION", "ADD_POSITION"])
async def test_delivered_entry_counts_once(host: Any, kind: SignalKind) -> None:
    assert (await _send(host, "AAA", kind=kind)).allowed
    assert _count(host.user) == 1
    assert (
        await host.cog._daily_counters(host.tick, host.user)
    ).active_trades_today == 1


async def test_exit_and_p2_watch_do_not_count(host: Any) -> None:
    await _send(host, "AAA", priority="P0", kind="EXIT")
    await _send(host, "BBB", priority="P2")
    assert host.notify.await_count == 2
    assert _count(host.user) == 0


async def test_p2_watch_still_allowed_when_non_ch4_cap_reached(host: Any) -> None:
    await _send(host, "AAA")
    assert (await _send(host, "BBB", priority="P2")).allowed
    assert _count(host.user) == 1


async def test_record_only_signal_does_not_count(host: Any) -> None:
    await _send(host, "AAA", live=False)
    assert _count(host.user) == 0


async def test_silenced_signal_does_not_claim(host: Any) -> None:
    await _send(host, "AAA")
    assert not (await _send(host, "BBB")).allowed
    assert host.notify.await_count == 1
    assert _count(host.user) == 1


async def test_unsent_card_releases_claim(host: Any) -> None:
    outcome = AsyncMock(return_value=False)
    with patch.object(mod, "notify", new=outcome):
        await _send(host, "AAA")
    outcome.assert_awaited_once()
    assert _count(host.user) == 0


async def test_notify_raising_keeps_claim(host: Any) -> None:
    outcome = AsyncMock(side_effect=RuntimeError("dedup write"))
    with patch.object(mod, "notify", new=outcome):
        await _send(host, "AAA")
    outcome.assert_awaited_once()
    assert _count(host.user) == 1


async def test_failed_claim_write_sends_nothing(host: Any) -> None:
    with patch.object(
        push_state, "claim_active_trade", new=AsyncMock(side_effect=RuntimeError("db"))
    ):
        decision = await _send(host, "AAA")
    assert not decision.allowed
    assert decision.new_cooldown is None
    host.notify.assert_not_awaited()


async def test_scenario_b_third_slot_is_ch4_only_then_breaker(host: Any) -> None:
    host.tick.cash_scenarios[host.user] = "B"
    assert (await _send(host, "AAA")).allowed
    assert (await _send(host, "BBB")).allowed
    third = await _send(host, "CCC")
    assert not third.allowed
    assert "第 3 筆額度保留給通道 4（情境 B：非通道 4 上限 2 筆）" in third.reasons
    assert (await _send(host, "DDD", channel="CH4")).allowed
    fourth = await _send(host, "EEE", channel="CH4")
    assert not fourth.allowed
    assert "每日 3 筆熔斷" in fourth.reasons
    assert host.notify.await_count == 3
    assert _count(host.user) == 3


async def test_scenario_applies_after_counters_were_cached(host: Any) -> None:
    assert await push_state.claim_active_trade(host.user, MODE_DRY_RUN, DAY_TEXT, 3)
    await _send(host, "AAA", priority="P0", kind="EXIT")  # 先快取計數
    host.tick.cash_scenarios[host.user] = "B"
    assert (await _send(host, "BBB")).allowed


# ---------- 卡片 ----------
def test_card_shows_count_scenario_and_reservation() -> None:
    text = _compliance_line(
        ComplianceSnapshot(
            True, 1, False, 0, 0, cash_scenario="A", ch4_reserve_available=True
        ),
        channel="CH4",
        premium_pct=0.0,
    )
    assert "熔斷 1/3 ｜ 情境 A ｜ 通道 4 保留額度：可用" in text
    used = _compliance_line(
        ComplianceSnapshot(
            True, 3, False, 0, 0, cash_scenario="B", ch4_reserve_available=False
        ),
        channel="CH4",
        premium_pct=0.0,
    )
    assert "情境 B ｜ 通道 4 保留額度：已用" in used


# ---------- T+1 ----------
def _actions(sent: AsyncMock) -> list[str]:
    return [c.kwargs["record"].action for c in sent.await_args_list]


async def test_t1_p1_counts_on_shared_counter() -> None:
    sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    assert _actions(sent) == ["WALL_BREAK_T1_P1"]
    assert _count(7, T1_DAY) == 1


async def test_t1_scenario_a_refused_at_count_one() -> None:
    assert await push_state.claim_active_trade(7, MODE_DRY_RUN, T1_DAY, 3)
    sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    assert "WALL_BREAK_T1_P1" not in _actions(sent)
    assert _count(7, T1_DAY) == 1


async def test_t1_scenario_b_allows_count_one() -> None:
    assert await push_state.claim_active_trade(7, MODE_DRY_RUN, T1_DAY, 3)
    sent, _ = await _push(
        _settle(_at(11, 40)), _at(11, 40), account=_account(cash=50000.0)
    )
    assert _actions(sent) == ["WALL_BREAK_T1_P1"]
    assert _count(7, T1_DAY) == 2


async def test_t1_unsent_releases_shared_claim() -> None:
    await _push(_settle(_at(11, 40)), _at(11, 40), sent=AsyncMock(return_value=False))
    assert _count(7, T1_DAY) == 0


async def test_t1_notify_raising_keeps_claim() -> None:
    sent = AsyncMock(side_effect=RuntimeError("dedup write"))
    await _push(_settle(_at(11, 40)), _at(11, 40), sent=sent)
    sent.assert_awaited_once()
    assert _count(7, T1_DAY) == 1


async def test_t1_claim_write_failure_sends_nothing() -> None:
    with patch.object(
        push_state, "claim_active_trade", new=AsyncMock(side_effect=RuntimeError("db"))
    ):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    sent.assert_not_awaited()


async def test_t1_counter_read_failure_never_p1() -> None:
    with patch.object(push_state, "get_daily_state", side_effect=RuntimeError("db")):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    assert "WALL_BREAK_T1_P1" not in _actions(sent)
