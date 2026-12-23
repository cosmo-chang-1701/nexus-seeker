"""逃生閥收盤評估、通知與新倉封鎖查詢。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import database
import market_time
from cogs.embed_builders.alert_embeds.escape_valve_alerts import CARD_EVENTS
from database.escape_valve_state import (
    enroll_escape_valve_user,
    is_escape_valve_enrolled,
    load_escape_valve_state,
    save_escape_valve_state,
)
from database.mdd_guard_state import save_mdd_state
from database.regime_profile_state import save_profile_state
from market_analysis import escape_valve as ev
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import INITIAL_MDD_STATE
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from services import downside_risk_service as dsvc
from services import escape_valve_service as svc
from services import mdd_guard_service as mdd

UID, UID2 = 7301, 7302
D0, D1, D2 = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)

_INPUTS = "market_analysis.index_microstructure.get_market_regime_inputs"
_UNLOCK = "market_analysis.trading_orchestration.is_covered_call_unlock_allowed"
_HY_LOAD = "services.hy_oas_service.load_hy_oas_state"


def _inputs(spot: float) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.9,
        spy_spot=spot,
        gamma_flip=600.0,
        computed_at=0.0,
    )


class Env:
    def __init__(self) -> None:
        self.guard_notify = AsyncMock(return_value=True)
        self.valve_notify = AsyncMock(return_value=True)
        self.inputs = AsyncMock(return_value=_inputs(612.0))
        self.users = [UID]

    def valve_keys(self) -> list[str]:
        return [c.kwargs["dedup_key"] for c in self.valve_notify.await_args_list]

    def valve_embeds(self) -> list[discord.Embed]:
        return [c.kwargs["embed"] for c in self.valve_notify.await_args_list]


@pytest.fixture
def env(db_conn: Any) -> Iterator[Env]:
    e = Env()
    with (
        patch.object(mdd, "notify", e.guard_notify),
        patch.object(svc, "notify", e.valve_notify),
        patch.object(
            dsvc, "get_users_with_positions", side_effect=lambda: list(e.users)
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(_INPUTS, e.inputs),
        patch(_UNLOCK, AsyncMock(return_value=True)),
    ):
        yield e


def _bot() -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = True
    return bot


async def _run(day: date = D1) -> None:
    await mdd.run_mdd_eod_job(_bot(), day)


def _navs(db_conn: Any, drawdowns: dict[date, float], uid: int = UID) -> None:
    prev_day: Optional[date] = None
    prev_close = 0.0
    for day, dd in drawdowns.items():
        close = 100.0 * (1.0 + dd)
        payload = {
            "shares": {"AAA": 10.0},
            "closes": {"AAA": close},
            "mdd": {
                "v": 1,
                "ok": True,
                "base_date": None if prev_day is None else prev_day.isoformat(),
                "returns": (
                    {} if prev_day is None else {"AAA": close / prev_close - 1.0}
                ),
            },
        }
        db_conn.execute(
            "INSERT OR REPLACE INTO portfolio_nav_daily "
            "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
            (uid, day.isoformat(), 10.0 * close, json.dumps(payload)),
        )
        prev_day, prev_close = day, close
    db_conn.commit()


def _hold(db_conn: Any, uid: int = UID) -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, 'AAA', 'HOLDING', ?)",
        (uid, json.dumps({"quantity": 10})),
    )
    db_conn.commit()


def _state(uid: int = UID) -> ev.EscapeValveState:
    state = load_escape_valve_state(uid)
    assert state is not None
    return state


def _cooldown(**changes: Any) -> ev.EscapeValveState:
    return replace(
        ev.INITIAL_ESCAPE_VALVE_STATE,
        status=ev.STATUS_ACTIVE_COOLDOWN,
        last_eval_date=D0,
        **changes,
    )


def test_red_lines_match_profiles() -> None:
    assert ev.RED_LIGHT_DD_CONSERVATIVE == REGIME_PROFILE_CONSERVATIVE.mdd_red_dd
    assert ev.RED_LIGHT_DD_AGGRESSIVE == REGIME_PROFILE_AGGRESSIVE.mdd_red_dd


_SELL_WORDS = ("賣出", "平倉", "清空", "清倉", "減碼", "轉回", "100% BOXX")


def _assert_no_sell_wording(embed: discord.Embed) -> None:
    text = f"{embed.title}\n{embed.description}"
    assert "暫停" in text
    for word in _SELL_WORDS:
        assert word not in text


# ---------------------------------------------------------------------------
# 載入情形
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_user_starts_inactive_and_is_enrolled(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    await _run()
    assert _state().status == ev.STATUS_INACTIVE
    assert _state().last_eval_date == D1
    assert is_escape_valve_enrolled(UID)
    env.valve_notify.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True])
async def test_missing_or_corrupt_row_rebuilds_fail_closed(
    db_conn: Any, env: Env, corrupt: bool, caplog: pytest.LogCaptureFixture
) -> None:
    await enroll_escape_valve_user(UID)
    if corrupt:
        await save_escape_valve_state(UID, ev.INITIAL_ESCAPE_VALVE_STATE)
        db_conn.execute(
            "UPDATE escape_valve_state SET last_eval_date = '2026-13-45' WHERE user_id = ?",
            (UID,),
        )
        db_conn.commit()
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    await _run()
    state = _state()
    assert state.status == ev.STATUS_ACTIVE_COOLDOWN
    assert state.required_cooldown_days == ev.COOLDOWN_DAYS_HY_OAS_RED
    assert any(
        r.name == svc.__name__ and r.levelname == "ERROR" for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target", ["load_escape_valve_state", "is_escape_valve_enrolled"]
)
async def test_db_error_saves_nothing(db_conn: Any, env: Env, target: str) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.085})
    with patch.object(svc, target, side_effect=RuntimeError("db locked")):
        await _run()
    assert load_escape_valve_state(UID) is None
    assert not is_escape_valve_enrolled(UID)
    env.valve_notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_day_rerun_changes_nothing(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.085})
    await _run()
    first = _state()
    assert first.status == ev.STATUS_ACTIVE_COOLDOWN
    assert env.valve_keys() == [f"escape_valve_ENTER_COOLDOWN_{UID}_20261201"]
    with patch.object(svc, "save_escape_valve_state", AsyncMock()) as save:
        await _run()
    save.assert_not_awaited()
    assert _state() == first
    assert env.valve_notify.await_count == 1


@pytest.mark.asyncio
async def test_enrolled_list_failure_still_evaluates_others(
    db_conn: Any, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    with patch.object(svc, "list_escape_valve_user_ids", side_effect=RuntimeError("x")):
        await _run()
    assert _state().last_eval_date == D1
    assert "納入名單讀取失敗" in caplog.text


@pytest.mark.asyncio
async def test_empty_user_list_with_other_sources_logs_error(
    db_conn: Any, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    with patch.object(svc, "get_all_user_ids", return_value=[]):
        await _run()
    assert _state().last_eval_date == D1
    assert "全體使用者清單為空" in caplog.text


@pytest.mark.asyncio
async def test_holder_list_failure_still_evaluates_enrolled(
    db_conn: Any, env: Env
) -> None:
    await enroll_escape_valve_user(UID2)
    await save_escape_valve_state(UID2, _cooldown())
    with patch.object(dsvc, "get_users_with_positions", side_effect=RuntimeError("x")):
        await _run()
    assert _state(UID2).last_eval_date == D1


@pytest.mark.asyncio
async def test_non_trading_day_does_not_evaluate(db_conn: Any, env: Env) -> None:
    await _run(date(2026, 12, 5))
    assert load_escape_valve_state(UID) is None


@pytest.mark.asyncio
async def test_memory_gate_skips_and_logs(
    db_conn: Any, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    with patch("services.llm_service.is_memory_safe", return_value=False):
        await _run()
    assert load_escape_valve_state(UID) is None
    assert "逃生閥未評估" in caplog.text


@pytest.mark.asyncio
async def test_valve_exception_does_not_affect_guard(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    with patch.object(
        svc, "run_escape_valve_eod", AsyncMock(side_effect=RuntimeError("x"))
    ):
        await _run()
    env.guard_notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_failure_keeps_state_and_other_users(
    db_conn: Any, env: Env
) -> None:
    env.users = [UID, UID2]
    _navs(db_conn, {D0: 0.0, D1: -0.085})
    _navs(db_conn, {D0: 0.0, D1: -0.085}, UID2)
    env.valve_notify.side_effect = [RuntimeError("boom"), True]
    await _run()
    assert _state().status == ev.STATUS_ACTIVE_COOLDOWN
    assert _state(UID2).status == ev.STATUS_ACTIVE_COOLDOWN
    assert env.valve_notify.await_count == 2


# ---------------------------------------------------------------------------
# 觸發與卡片
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aggressive_guard_is_not_judged_by_conservative_lines(
    db_conn: Any, env: Env
) -> None:
    database.upsert_user_config(UID, regime_profile_mode="CONSERVATIVE_ONLY")
    await save_profile_state(
        UID,
        ProfileSelectorState("AGGRESSIVE", "AGGRESSIVE", 3, D0, "ACTIVE", "A"),
    )
    _navs(db_conn, {D0: 0.0, D1: -0.125})
    await _run()
    state = _state()
    assert state.status == ev.STATUS_ACTIVE_COOLDOWN
    # 保守紅燈線 -9.0% 不得在同一天套用
    assert state.mdd_red_silence_days_remaining == 0
    assert state.red_light_armed
    assert env.valve_keys() == [f"escape_valve_ENTER_COOLDOWN_{UID}_20261201"]


@pytest.mark.asyncio
async def test_guard_red_day_sends_exactly_one_card(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    await _run()
    assert _state().mdd_red_silence_days_remaining == ev.RED_SILENCE_DAYS
    env.guard_notify.assert_awaited_once()
    env.valve_notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_red_day_from_stage1_sends_no_valve_card(
    db_conn: Any, env: Env
) -> None:
    await enroll_escape_valve_user(UID)
    await save_escape_valve_state(
        UID, replace(_cooldown(), status=ev.STATUS_RECOVERY_STAGE_1)
    )
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    await _run()
    env.guard_notify.assert_awaited_once()
    env.valve_notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_disarmed_guard_below_red_line_gets_valve_card_without_sell(
    db_conn: Any, env: Env
) -> None:
    await save_mdd_state(
        UID, replace(INITIAL_MDD_STATE, state="YELLOW_COOLDOWN", red_armed=False)
    )
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    await _run()
    env.guard_notify.assert_not_awaited()
    assert env.valve_keys() == [f"escape_valve_P0_RED_CLEAR_{UID}_20261201"]
    _assert_no_sell_wording(env.valve_embeds()[0])
    assert "紅燈靜默・暫停新倉（剩餘 3 日）" in str(env.valve_embeds()[0].description)


@pytest.mark.asyncio
async def test_intraday_red_with_recovery_starts_silence(
    db_conn: Any, env: Env
) -> None:
    await save_mdd_state(
        UID,
        replace(
            INITIAL_MDD_STATE,
            state="RED_LOCKOUT",
            red_armed=False,
            red_lockout_trigger_date=D1,
            red_lockout_until=date(2026, 12, 4),
            red_lockout_remaining_trading_days=3,
        ),
    )
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    await _run()
    assert _state().mdd_red_silence_days_remaining == ev.RED_SILENCE_DAYS

    # 鎖定期間的其後各日不得再次觸發
    _navs(db_conn, {D0: 0.0, D1: -0.01, D2: -0.01})
    await _run(D2)
    assert _state().mdd_red_silence_days_remaining == ev.RED_SILENCE_DAYS - 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("spot", "count"), [(605.4, 0), (606.6, 1)])
async def test_percent_buffer_is_converted_to_decimal(
    db_conn: Any, env: Env, spot: float, count: int
) -> None:
    env.inputs.return_value = _inputs(spot)  # +0.9% / +1.1%
    await enroll_escape_valve_user(UID)
    await save_escape_valve_state(UID, _cooldown())
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    with (
        patch.object(svc, "load_hy_oas_window", AsyncMock(return_value=MagicMock())),
        patch.object(svc, "hy_oas_not_making_5d_high", return_value=True),
    ):
        await _run()
    assert _state().cooldown_days == count


@pytest.mark.asyncio
async def test_cash_only_user_can_finish_cooldown(db_conn: Any, env: Env) -> None:
    env.users = []
    await enroll_escape_valve_user(UID)
    await save_escape_valve_state(UID, _cooldown(cooldown_days=2))
    with (
        patch.object(svc, "load_hy_oas_window", AsyncMock(return_value=MagicMock())),
        patch.object(svc, "hy_oas_not_making_5d_high", return_value=True),
    ):
        await _run()
    assert _state().status == ev.STATUS_RECOVERY_STAGE_1
    assert env.valve_keys() == [f"escape_valve_ENTER_STAGE_1_{UID}_20261201"]


# ---------------------------------------------------------------------------
# 新倉封鎖查詢
# ---------------------------------------------------------------------------


async def _block(uid: int = UID) -> Optional[svc.EscapeValveBlock]:
    return await svc.get_escape_valve_entry_block(uid)


async def _stored_dd(dd: float) -> None:
    await save_mdd_state(UID, replace(INITIAL_MDD_STATE, last_dd=dd))


@pytest.mark.asyncio
async def test_block_allows_new_and_inactive_users(db_conn: Any) -> None:
    assert await _block() is None
    await save_escape_valve_state(UID, ev.INITIAL_ESCAPE_VALVE_STATE)
    await _stored_dd(-0.01)
    assert await _block() is None


@pytest.mark.asyncio
async def test_block_enrolled_without_row(db_conn: Any) -> None:
    await enroll_escape_valve_user(UID)
    block = await _block()
    assert block is not None and block.read_failed


@pytest.mark.asyncio
async def test_block_corrupt_row(db_conn: Any) -> None:
    await save_escape_valve_state(UID, ev.INITIAL_ESCAPE_VALVE_STATE)
    db_conn.execute("UPDATE escape_valve_state SET last_eval_date = '2026-13-45'")
    db_conn.commit()
    block = await _block()
    assert block is not None and block.read_failed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "load_escape_valve_state",
        "is_escape_valve_enrolled",
        "load_mdd_state",
        "load_profile_state",
        "get_hy_oas_state_strict",
    ],
)
async def test_block_on_read_exception(db_conn: Any, target: str) -> None:
    await _stored_dd(-0.01)
    with patch.object(svc, target, side_effect=RuntimeError("db")):
        block = await _block()
    assert block is not None and block.read_failed


@pytest.mark.asyncio
async def test_block_when_hy_state_load_fails(db_conn: Any) -> None:
    with patch(_HY_LOAD, side_effect=RuntimeError("db")):
        block = await _block()
    assert block is not None and block.read_failed


@pytest.mark.asyncio
async def test_block_on_systemic_hy(db_conn: Any) -> None:
    from market_analysis.hy_oas_throttle import TIER_SYSTEMIC

    state = replace(INITIAL_HY_OAS_STATE, effective_tier=TIER_SYSTEMIC)
    with patch(_HY_LOAD, return_value=state):
        block = await _block()
    assert block is not None and not block.read_failed
    assert "HY OAS" in block.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        _cooldown(),
        _cooldown(mdd_red_silence_days_remaining=2),
        replace(_cooldown(), status=ev.STATUS_RECOVERY_STAGE_1),
    ],
)
async def test_block_non_inactive_uses_policy_header(
    db_conn: Any, state: ev.EscapeValveState
) -> None:
    await save_escape_valve_state(UID, state)
    block = await _block()
    assert block is not None and not block.read_failed
    assert block.reason.startswith("[") and "逃生閥" in block.reason


@pytest.mark.asyncio
async def test_block_near_limit_follows_guard_and_arming(db_conn: Any) -> None:
    await _stored_dd(-0.08)
    block = await _block()
    assert block is not None and not block.read_failed

    # 解除武裝後不再以回撤封鎖
    await save_escape_valve_state(
        UID, replace(ev.INITIAL_ESCAPE_VALVE_STATE, near_limit_armed=False)
    )
    assert await _block() is None

    await save_escape_valve_state(UID, ev.INITIAL_ESCAPE_VALVE_STATE)
    await save_profile_state(
        UID,
        ProfileSelectorState("AGGRESSIVE", "AGGRESSIVE", 3, D0, "ACTIVE", "A"),
    )
    assert await _block() is None
    await _stored_dd(-0.125)
    assert await _block() is not None


# ---------------------------------------------------------------------------
# 缺值輸入、存檔順序與觀測次數
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("silence", [0, 2])
@pytest.mark.parametrize("event", sorted(CARD_EVENTS))
async def test_production_header_has_no_sell_wording(event: str, silence: int) -> None:
    state = _cooldown(mdd_red_silence_days_remaining=silence)
    if event == ev.EVENT_UNLOCKED:
        state = ev.INITIAL_ESCAPE_VALVE_STATE
    market = svc._MarketInputs(
        hy_state=INITIAL_HY_OAS_STATE,
        not_making_5d_high=True,
        regime="A",
        spx_buffer=0.02,
        vts=0.9,
    )
    send = AsyncMock(return_value=True)
    with patch.object(svc, "notify", send):
        await svc._notify_events(_bot(), UID, D1, state, (event,), False, market)
    assert send.await_args is not None
    embed: discord.Embed = send.await_args.kwargs["embed"]
    text = f"{embed.title}\n{embed.description}"
    for word in _SELL_WORDS:
        assert word not in text
    if event == ev.EVENT_ENTER_STAGE_1:
        assert "例外開放首輪限價窗補回 SPY／QQQ" in text


@pytest.mark.asyncio
async def test_silence_block_reason_has_no_sell_wording(db_conn: Any) -> None:
    await save_escape_valve_state(UID, _cooldown(mdd_red_silence_days_remaining=2))
    block = await _block()
    assert block is not None
    assert "剩餘 2 日" in block.reason
    for word in _SELL_WORDS:
        assert word not in block.reason


async def _observe(env: Env) -> list[ev.EscapeValveObservation]:
    seen: list[ev.EscapeValveObservation] = []

    def _spy(
        prev: ev.EscapeValveState, obs: ev.EscapeValveObservation
    ) -> tuple[ev.EscapeValveState, tuple[str, ...]]:
        seen.append(obs)
        return ev.evaluate_escape_valve_eod(prev, obs)

    with patch.object(svc, "evaluate_escape_valve_eod", _spy):
        await _run()
    return seen


@pytest.mark.asyncio
async def test_corrupt_selector_gives_no_guard_mode(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.085})
    with patch.object(mdd, "load_profile_state", side_effect=ValueError("bad")):
        seen = await _observe(env)
    assert [o.guard_mode for o in seen] == [None]
    assert _state().status == ev.STATUS_INACTIVE


@pytest.mark.asyncio
async def test_unavailable_hy_gives_no_tier_or_lock(db_conn: Any, env: Env) -> None:
    with patch.object(
        mdd,
        "_refresh_hy_oas_safe",
        AsyncMock(return_value=HY_OAS_UNAVAILABLE_STATE),
    ):
        seen = await _observe(env)
    assert [(o.hy_tier, o.hy_oas_locked) for o in seen] == [(None, None)]


@pytest.mark.asyncio
async def test_unreadable_mdd_state_is_treated_as_locked(
    db_conn: Any, env: Env
) -> None:
    env.users = []
    await enroll_escape_valve_user(UID)
    with patch.object(svc, "load_mdd_state", side_effect=RuntimeError("db")):
        seen = await _observe(env)
    assert [(o.mdd_guard_red_today, o.mdd_guard_locked) for o in seen] == [(None, True)]


@pytest.mark.asyncio
async def test_guard_save_failure_still_sends_valve_card(
    db_conn: Any, env: Env
) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    with patch.object(mdd, "save_mdd_state", side_effect=RuntimeError("disk")):
        await _run()
    env.guard_notify.assert_not_awaited()
    assert env.valve_keys() == [f"escape_valve_P0_RED_CLEAR_{UID}_20261201"]


@pytest.mark.asyncio
async def test_enrolment_failure_still_notifies_and_retries(
    db_conn: Any, env: Env
) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.085})
    with patch.object(
        svc, "enroll_escape_valve_user", AsyncMock(side_effect=RuntimeError("x"))
    ):
        await _run()
    assert env.valve_keys() == [f"escape_valve_ENTER_COOLDOWN_{UID}_20261201"]
    assert not is_escape_valve_enrolled(UID)
    await _run()
    assert is_escape_valve_enrolled(UID)


@pytest.mark.asyncio
async def test_regime_is_observed_once_with_auto_user(db_conn: Any, env: Env) -> None:
    env.users = [UID, UID2]
    database.upsert_user_config(UID, regime_profile_mode="AUTO_SWITCH")
    _navs(db_conn, {D0: 0.0, D1: -0.01})
    _navs(db_conn, {D0: 0.0, D1: -0.01}, UID2)
    await _run()
    env.inputs.assert_awaited_once()
