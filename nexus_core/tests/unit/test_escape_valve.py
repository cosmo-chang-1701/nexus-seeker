"""極端防禦逃生閥狀態機與政策解析單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from database.escape_valve_state import (
    load_escape_valve_state,
    load_escape_valve_state_or_fail_closed,
)
from market_analysis.escape_valve import (
    EVENT_ENTER_COOLDOWN,
    EVENT_ENTER_STAGE_1,
    EVENT_HY_OAS_ESCALATION,
    EVENT_P0_RED_CLEAR,
    EVENT_P0_REVERT,
    EVENT_UNLOCKED,
    INITIAL_ESCAPE_VALVE_STATE,
    EscapeValveObservation,
    EscapeValvePolicy,
    EscapeValveState,
    evaluate_escape_valve_eod,
    resolve_escape_valve_policy,
)
from market_analysis.push_engine.silence_gate import DAILY_CIRCUIT_BREAKER_MAX_TRADES

_D0 = date(2026, 12, 1)


def _obs(day: int, **overrides: Any) -> EscapeValveObservation:
    """預設值讓所有加計與解除條件放行、且不觸發任何閘門。"""
    values: dict[str, Any] = {
        "trade_date": _D0 + timedelta(days=day),
        "guard_mode": "CONSERVATIVE",
        "rolling_30d_mdd": -0.01,
        "hy_tier": "NORMAL",
        "hy_oas_locked": False,
        "hy_oas_not_making_5d_high": True,
        "spx_buffer": 0.02,
        "vts": 0.90,
    }
    values.update(overrides)
    return EscapeValveObservation(**values)


def _cooldown(**overrides: Any) -> EscapeValveState:
    return replace(INITIAL_ESCAPE_VALVE_STATE, status="ACTIVE_COOLDOWN", **overrides)


def _stage1(**overrides: Any) -> EscapeValveState:
    return replace(
        INITIAL_ESCAPE_VALVE_STATE,
        status="RECOVERY_STAGE_1",
        cooldown_days=3,
        **overrides,
    )


def _policy(state: EscapeValveState, **overrides: Any) -> EscapeValvePolicy:
    values: dict[str, Any] = {
        "spx_buffer": 0.02,
        "hy_tier": "NORMAL",
        "regime_requires_forced": False,
        "in_first_limit_window": False,
    }
    values.update(overrides)
    return resolve_escape_valve_policy(state, **values)


def _run(
    state: EscapeValveState, *observations: EscapeValveObservation
) -> EscapeValveState:
    for observation in observations:
        state, _ = evaluate_escape_valve_eod(state, observation)
    return state


def test_trigger_by_hy_oas_red_sets_5_day_cooldown() -> None:
    state, events = evaluate_escape_valve_eod(
        INITIAL_ESCAPE_VALVE_STATE, _obs(0, hy_tier="SYSTEMIC")
    )
    assert events == (EVENT_ENTER_COOLDOWN,)
    assert state.status == "ACTIVE_COOLDOWN"
    assert state.triggered_by_hy_oas_red
    assert state.required_cooldown_days == 5
    assert _policy(state).boxx_floor == 0.40


def _check_near_limit(mode: str, below: float, at: float) -> None:
    state, events = evaluate_escape_valve_eod(
        INITIAL_ESCAPE_VALVE_STATE, _obs(0, guard_mode=mode, rolling_30d_mdd=below)
    )
    assert (state.status, events) == ("INACTIVE", ())
    state, events = evaluate_escape_valve_eod(
        INITIAL_ESCAPE_VALVE_STATE, _obs(0, guard_mode=mode, rolling_30d_mdd=at)
    )
    assert events == (EVENT_ENTER_COOLDOWN,)
    assert state.required_cooldown_days == 3
    assert state.mdd_red_silence_days_remaining == 0
    assert _policy(state).boxx_floor == 0.40

    # 冷卻中不重置計數；回撤回到門檻之上才重新武裝
    state = _run(state, _obs(1, guard_mode=mode, rolling_30d_mdd=at))
    assert (state.cooldown_days, state.near_limit_armed) == (1, False)
    state = _run(state, _obs(2, guard_mode=mode, rolling_30d_mdd=below))
    assert state.near_limit_armed
    state = _run(state, _obs(3, guard_mode=mode, rolling_30d_mdd=at))
    assert state.status == "RECOVERY_STAGE_1"
    assert not state.near_limit_armed


def test_conservative_mdd_near_limit_exact_boundary() -> None:
    _check_near_limit("CONSERVATIVE", -0.079, -0.080)


def test_aggressive_mdd_near_limit_exact_boundary() -> None:
    _check_near_limit("AGGRESSIVE", -0.124, -0.125)


def _check_red_handoff(mode: str, mdd: float) -> None:
    def obs(day: int) -> EscapeValveObservation:
        return _obs(day, guard_mode=mode, rolling_30d_mdd=mdd)

    state, events = evaluate_escape_valve_eod(INITIAL_ESCAPE_VALVE_STATE, obs(0))
    assert events == (EVENT_P0_RED_CLEAR,)
    assert state.mdd_red_silence_days_remaining == 3
    assert _policy(state).boxx_floor == 1.00
    assert _policy(state).available_equity_cap == 0.00

    for day in (1, 2, 3):
        state, events = evaluate_escape_valve_eod(state, obs(day))
        assert events == ()
        assert state.cooldown_days == 0
        assert state.mdd_red_silence_days_remaining == 3 - day
    assert state.status == "ACTIVE_COOLDOWN"
    assert _policy(state).boxx_floor == 0.40

    # 回撤停在紅燈之下：冷卻照常完成、進入第 1 階且不被退回
    state = _run(state, obs(4), obs(5), obs(6))
    assert state.status == "RECOVERY_STAGE_1"
    state, events = evaluate_escape_valve_eod(state, obs(7))
    assert (state.status, events) == ("RECOVERY_STAGE_1", ())


def test_conservative_red_light_9pct_handoff_to_escape_valve() -> None:
    _check_red_handoff("CONSERVATIVE", -0.090)
    _check_red_handoff("CONSERVATIVE", -0.091)


def test_aggressive_red_light_14pct_handoff_to_escape_valve() -> None:
    _check_red_handoff("AGGRESSIVE", -0.140)


def test_sticky_escalation_from_3d_to_5d_on_hy_oas_red() -> None:
    for start, expected in (
        (_cooldown(cooldown_days=2), EVENT_HY_OAS_ESCALATION),
        (_stage1(stage1_hold_days=1), EVENT_P0_REVERT),
    ):
        state, events = evaluate_escape_valve_eod(start, _obs(0, hy_tier="SYSTEMIC"))
        assert events == (expected,)
        assert state.status == "ACTIVE_COOLDOWN"
        assert state.triggered_by_hy_oas_red
        assert state.required_cooldown_days == 5
        assert (state.cooldown_days, state.stage1_hold_days) == (0, 0)

    # 靜默期間遇 🔴 也要記錄；之後的紅燈不得降回 3 日
    silent, _ = evaluate_escape_valve_eod(
        _cooldown(mdd_red_silence_days_remaining=2), _obs(0, hy_tier="SYSTEMIC")
    )
    assert silent.mdd_red_silence_days_remaining == 1
    assert silent.required_cooldown_days == 5
    again = _run(silent, _obs(1, rolling_30d_mdd=-0.095))
    assert again.mdd_red_silence_days_remaining == 3
    assert again.required_cooldown_days == 5


def test_active_cooldown_blocks_all_aggressive_and_rebound_below_flip() -> None:
    policy = _policy(_cooldown(), spx_buffer=-0.001, in_first_limit_window=True)
    assert not any(
        (
            policy.allow_aggressive_entry,
            policy.allow_pyramid_addon,
            policy.allow_channel4,
            policy.allow_stage0_probe,
            policy.allow_new_long_call,
            policy.allow_2x_etf,
            policy.allow_core_refill_spy_qqq,
            policy.allow_short_term_rebound,
        )
    )
    assert policy.available_new_long_budget == 0.0
    assert policy.rebound_signal == "INVALID_BOUNCE"
    assert policy.header_prefix == (
        "[極端防禦逃生閥｜BOXX ≥ 40%・可用權益 60%・冷卻 0/3 日]"
    )
    assert _policy(_cooldown(), spx_buffer=None).rebound_signal == "INVALID_BOUNCE"
    assert _policy(_cooldown()).rebound_signal is None
    silent = _policy(_cooldown(mdd_red_silence_days_remaining=2))
    assert silent.header_prefix == (
        "[極端防禦逃生閥｜MDD 紅燈清倉靜默 100% BOXX（剩餘 2 日）]"
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"spx_buffer": 0.009},
        {"spx_buffer": 0.010},
        {"spx_buffer": None},
        {"spx_buffer": float("nan")},
        {"vts": None},
        {"vts": float("nan")},
        {"hy_tier": "REDUCE"},
        {"hy_tier": None},
        {"hy_oas_not_making_5d_high": False},
        {"hy_oas_not_making_5d_high": None},
    ],
)
def test_cooldown_increments_only_when_all_3_conditions_pass(
    overrides: dict[str, Any],
) -> None:
    start = _cooldown(cooldown_days=1)
    held, _ = evaluate_escape_valve_eod(start, _obs(0, **overrides))
    assert held.cooldown_days == 1

    counted, _ = evaluate_escape_valve_eod(start, _obs(0, hy_tier="CAUTION"))
    assert counted.cooldown_days == 2
    for repeat_day in (0, -1):
        again, events = evaluate_escape_valve_eod(counted, _obs(repeat_day))
        assert (again, events) == (counted, ())


@pytest.mark.parametrize("overrides", [{"spx_buffer": -0.001}, {"vts": 1.01}])
def test_cooldown_resets_to_zero_on_flip_break_or_vts_inversion(
    overrides: dict[str, Any],
) -> None:
    state, _ = evaluate_escape_valve_eod(
        _cooldown(cooldown_days=2), _obs(0, **overrides)
    )
    assert state.cooldown_days == 0
    assert state.status == "ACTIVE_COOLDOWN"
    assert _policy(state).boxx_floor == 0.40


def test_stage1_transition_and_first_limit_window_enforcement() -> None:
    state, events = evaluate_escape_valve_eod(_cooldown(cooldown_days=2), _obs(0))
    assert events == (EVENT_ENTER_STAGE_1,)
    assert (state.status, state.stage1_hold_days) == ("RECOVERY_STAGE_1", 0)

    inside = _policy(state, in_first_limit_window=True)
    assert inside.allow_core_refill_spy_qqq
    assert (inside.boxx_floor, inside.available_equity_cap) == (0.30, 0.70)
    assert not _policy(state).allow_core_refill_spy_qqq
    assert not any(
        (
            inside.allow_aggressive_entry,
            inside.allow_pyramid_addon,
            inside.allow_channel4,
            inside.allow_2x_etf,
        )
    )
    assert inside.header_prefix == (
        "[逃生閥第 1 階恢復｜70% 核心（SPY 35% / QQQ 35%）+ BOXX 30%"
        "・觀察 0/2 日・僅首輪窗補回 SPY/QQQ]"
    )
    for tier, forced in (("CAUTION", False), (None, False), ("NORMAL", True)):
        policy = _policy(state, hy_tier=tier, regime_requires_forced=forced)
        assert (policy.boxx_floor, policy.available_equity_cap) == (0.30, 0.70)
    # 讀不到層級／緩衝時不得補回核心
    assert not _policy(
        state, hy_tier=None, in_first_limit_window=True
    ).allow_core_refill_spy_qqq
    assert not _policy(
        state, spx_buffer=None, in_first_limit_window=True
    ).allow_core_refill_spy_qqq


@pytest.mark.parametrize(
    "overrides",
    [{"spx_buffer": -0.001}, {"vts": 1.01}, {"rolling_30d_mdd": -0.080}],
)
def test_stage1_fail_closed_reverts_to_40_pct_on_flip_break(
    overrides: dict[str, Any],
) -> None:
    state, events = evaluate_escape_valve_eod(
        _stage1(stage1_hold_days=1), _obs(0, **overrides)
    )
    assert events == (EVENT_P0_REVERT,)
    assert state.status == "ACTIVE_COOLDOWN"
    assert (state.cooldown_days, state.stage1_hold_days) == (0, 0)
    assert _policy(state).boxx_floor == 0.40

    red, events = evaluate_escape_valve_eod(_stage1(), _obs(0, rolling_30d_mdd=-0.090))
    assert events == (EVENT_P0_REVERT, EVENT_P0_RED_CLEAR)
    assert red.mdd_red_silence_days_remaining == 3


def test_stage2_full_unlock_vs_hy_oas_yellow_hold() -> None:
    disarmed = _stage1(near_limit_armed=False, red_light_armed=False)
    first, events = evaluate_escape_valve_eod(disarmed, _obs(0, rolling_30d_mdd=-0.095))
    assert (first.status, first.stage1_hold_days, events) == (
        "RECOVERY_STAGE_1",
        1,
        (),
    )
    unlocked, events = evaluate_escape_valve_eod(first, _obs(1, rolling_30d_mdd=-0.095))
    assert events == (EVENT_UNLOCKED,)
    assert unlocked.status == "INACTIVE"
    assert (unlocked.cooldown_days, unlocked.stage1_hold_days) == (0, 0)
    assert not unlocked.triggered_by_hy_oas_red
    assert not unlocked.near_limit_armed and not unlocked.red_light_armed
    assert _policy(unlocked).boxx_floor == 0.00
    assert _run(unlocked, _obs(2, rolling_30d_mdd=-0.095)).status == "INACTIVE"

    one_day, _ = evaluate_escape_valve_eod(_stage1(), _obs(0), stage1_required_days=1)
    assert one_day.status == "INACTIVE"

    for blocked in (
        {"hy_tier": "CAUTION"},
        {"hy_tier": None},
        {"hy_oas_locked": True},
        {"hy_oas_locked": None},
        {"spx_buffer": 0.010},
        {"vts": None},
    ):
        held, _ = evaluate_escape_valve_eod(
            _stage1(stage1_hold_days=2), _obs(0, **blocked)
        )
        assert held.status == "RECOVERY_STAGE_1", blocked

    for invalid in (0, 3, True):
        with pytest.raises(ValueError):
            evaluate_escape_valve_eod(_stage1(), _obs(0), stage1_required_days=invalid)


@pytest.mark.parametrize(
    "overrides",
    [
        {"vts": None},
        {"vts": float("nan")},
        {"hy_tier": None},
        {"rolling_30d_mdd": None},
        {"spx_buffer": None},
        {"guard_mode": None},
    ],
)
def test_stage1_holds_count_when_input_missing(overrides: dict[str, Any]) -> None:
    for held_days in (0, 2):
        state, events = evaluate_escape_valve_eod(
            _stage1(stage1_hold_days=held_days), _obs(0, **overrides)
        )
        assert events == ()
        assert state.status == "RECOVERY_STAGE_1"
        assert state.stage1_hold_days == held_days


@pytest.mark.parametrize("mode", [None, "UNKNOWN"])
def test_unknown_guard_mode_skips_mdd_triggers_and_rearm(mode: Any) -> None:
    state, events = evaluate_escape_valve_eod(
        INITIAL_ESCAPE_VALVE_STATE,
        _obs(0, guard_mode=mode, rolling_30d_mdd=-0.20),
    )
    assert (state.status, events) == ("INACTIVE", ())
    assert state.near_limit_armed and state.red_light_armed

    disarmed = _cooldown(near_limit_armed=False, red_light_armed=False)
    state = _run(disarmed, _obs(0, guard_mode=mode, rolling_30d_mdd=-0.01))
    assert not state.near_limit_armed and not state.red_light_armed


def test_invariants_ssot_cleanups_and_corrupt_state_fail_closed() -> None:
    assert DAILY_CIRCUIT_BREAKER_MAX_TRADES == 3
    corrupt = ("BAD", 0, 3, 0, 0, 0, None, 1, 1, None)
    bad_conn = MagicMock()
    bad_conn.cursor.return_value.fetchone.return_value = corrupt
    with patch(
        "database.escape_valve_state.get_read_connection", return_value=bad_conn
    ):
        with pytest.raises(ValueError, match="status"):
            load_escape_valve_state(1)
    for row in (None, corrupt):
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = row
        with patch(
            "database.escape_valve_state.get_read_connection", return_value=conn
        ):
            state, ok = load_escape_valve_state_or_fail_closed(1)
        assert not ok
        assert _policy(state).boxx_floor == 0.40
        # 讀取失敗本身不得衍生清倉事件
        _, events = evaluate_escape_valve_eod(state, _obs(0, rolling_30d_mdd=-0.095))
        assert events == ()


@pytest.mark.parametrize("overrides", [{"rolling_30d_mdd": None}, {"guard_mode": None}])
def test_cooldown_needs_known_drawdown(overrides: dict[str, Any]) -> None:
    held, events = evaluate_escape_valve_eod(
        _cooldown(cooldown_days=2), _obs(0, **overrides)
    )
    assert (held.status, held.cooldown_days, events) == ("ACTIVE_COOLDOWN", 2, ())


def test_flat_account_completes_cooldown_and_unlocks() -> None:
    def obs(day: int) -> EscapeValveObservation:
        return _obs(day, rolling_30d_mdd=None, guard_mode=None, account_flat=True)

    state, events = evaluate_escape_valve_eod(_cooldown(cooldown_days=2), obs(0))
    assert events == (EVENT_ENTER_STAGE_1,)
    state = _run(state, obs(1), obs(2))
    assert state.status == "INACTIVE"


def _unlocked_at_9_5() -> EscapeValveState:
    start = _stage1(near_limit_armed=False, red_light_armed=False)
    state = _run(
        start, _obs(0, rolling_30d_mdd=-0.095), _obs(1, rolling_30d_mdd=-0.095)
    )
    assert (state.status, state.retrigger_ref_mdd) == ("INACTIVE", -0.095)
    return state


def test_retrigger_after_unlock_on_1pct_worsening() -> None:
    unlocked = _unlocked_at_9_5()
    held, events = evaluate_escape_valve_eod(unlocked, _obs(2, rolling_30d_mdd=-0.104))
    assert (held.status, held.retrigger_ref_mdd, events) == ("INACTIVE", -0.095, ())

    fired, events = evaluate_escape_valve_eod(unlocked, _obs(2, rolling_30d_mdd=-0.105))
    assert events == (EVENT_ENTER_COOLDOWN,)
    assert (fired.status, fired.retrigger_ref_mdd) == ("ACTIVE_COOLDOWN", -0.105)
    assert fired.mdd_red_silence_days_remaining == 0


def test_retrigger_in_stage1_reverts() -> None:
    start = _stage1(
        near_limit_armed=False, red_light_armed=False, retrigger_ref_mdd=-0.095
    )
    state, events = evaluate_escape_valve_eod(start, _obs(0, rolling_30d_mdd=-0.105))
    assert events == (EVENT_P0_REVERT,)
    assert state.status == "ACTIVE_COOLDOWN"


@pytest.mark.parametrize(
    "start",
    [
        replace(
            INITIAL_ESCAPE_VALVE_STATE, near_limit_armed=False, red_light_armed=False
        ),
        _stage1(near_limit_armed=False, red_light_armed=False),
    ],
)
def test_retrigger_ref_initialises_without_firing(start: EscapeValveState) -> None:
    state, events = evaluate_escape_valve_eod(start, _obs(0, rolling_30d_mdd=-0.13))
    assert (state.status, events) == (start.status, ())
    assert state.retrigger_ref_mdd == -0.13


def test_retrigger_ref_tracks_low_in_cooldown_and_clears_on_rearm() -> None:
    start = _cooldown(
        near_limit_armed=False, red_light_armed=False, retrigger_ref_mdd=-0.095
    )
    assert _run(start, _obs(0, rolling_30d_mdd=-0.12)).retrigger_ref_mdd == -0.12
    assert _run(start, _obs(0, rolling_30d_mdd=-0.085)).retrigger_ref_mdd == -0.095
    assert _run(start, _obs(0, rolling_30d_mdd=None)).retrigger_ref_mdd == -0.095
    rearmed = _run(start, _obs(0, rolling_30d_mdd=-0.01))
    assert rearmed.near_limit_armed
    assert rearmed.retrigger_ref_mdd is None


@pytest.mark.parametrize("mdd", [-0.07, None])
def test_guard_red_today_clears_like_red_light(mdd: Any) -> None:
    obs = _obs(0, rolling_30d_mdd=mdd, mdd_guard_red_today=True, mdd_guard_locked=True)
    state, events = evaluate_escape_valve_eod(INITIAL_ESCAPE_VALVE_STATE, obs)
    assert events == (EVENT_P0_RED_CLEAR,)
    assert state.mdd_red_silence_days_remaining == 3
    assert not state.near_limit_armed and not state.red_light_armed
    assert state.retrigger_ref_mdd == mdd

    state, events = evaluate_escape_valve_eod(
        state, replace(obs, trade_date=_D0 + timedelta(days=1))
    )
    assert events == ()
    assert state.mdd_red_silence_days_remaining == 2


def test_new_guard_red_fires_with_disarmed_flag_outside_silence() -> None:
    start = replace(
        INITIAL_ESCAPE_VALVE_STATE,
        near_limit_armed=False,
        red_light_armed=False,
        retrigger_ref_mdd=-0.095,
    )
    obs = _obs(
        0, rolling_30d_mdd=-0.092, mdd_guard_red_today=True, mdd_guard_locked=True
    )
    state, events = evaluate_escape_valve_eod(start, obs)
    assert events == (EVENT_P0_RED_CLEAR,)
    assert state.mdd_red_silence_days_remaining == 3

    again, events = evaluate_escape_valve_eod(
        state, replace(obs, trade_date=_D0 + timedelta(days=1))
    )
    assert events == ()
    assert again.mdd_red_silence_days_remaining == 2


def test_guard_red_and_eod_red_fire_once() -> None:
    state, events = evaluate_escape_valve_eod(
        _stage1(), _obs(0, rolling_30d_mdd=-0.095, mdd_guard_red_today=True)
    )
    assert events == (EVENT_P0_REVERT, EVENT_P0_RED_CLEAR)
    assert state.mdd_red_silence_days_remaining == 3


def test_second_dip_during_guard_lockout_keeps_silence() -> None:
    state = _run(
        INITIAL_ESCAPE_VALVE_STATE,
        _obs(0, rolling_30d_mdd=-0.07, mdd_guard_red_today=True, mdd_guard_locked=True),
        _obs(1, rolling_30d_mdd=-0.07, mdd_guard_locked=True),
    )
    state, events = evaluate_escape_valve_eod(
        state, _obs(2, rolling_30d_mdd=-0.095, mdd_guard_locked=True)
    )
    assert events == ()
    assert state.mdd_red_silence_days_remaining == 1

    # 解鎖後回撤回到紅燈線之上才重新武裝
    state = _run(state, _obs(3, mdd_guard_locked=False))
    assert state.red_light_armed
