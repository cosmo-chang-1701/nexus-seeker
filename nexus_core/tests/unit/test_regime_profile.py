"""regime_profile 葉模組：參數值釘住、與消費端常數等值、選擇器狀態機。"""

from __future__ import annotations

import ast
import dataclasses
import math
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

import pytest

from market_analysis import mdd_guard
from market_analysis import regime_profile as rp
from market_analysis.push_engine import (
    capital_guard,
    cc_contract_screen,
    channel1_right_side,
    channel2_stage0,
    channel3_rs_leader,
    exits_positions,
    router,
    silence_gate,
)

# 2026-03-02 為週一
MON = date(2026, 3, 2)
TUE = date(2026, 3, 3)
WED = date(2026, 3, 4)
THU = date(2026, 3, 5)
FRI = date(2026, 3, 6)
SAT = date(2026, 3, 7)
NEXT_MON = date(2026, 3, 9)
NEXT_TUE = date(2026, 3, 10)

CONSERVATIVE_VALUES: dict[str, object] = {
    "name": "CONSERVATIVE",
    "mdd_yellow_dd": -0.065,
    "mdd_red_dd": -0.090,
    "mdd_design_target_dd": -0.100,
    "ch4_exempt_min_rolling_30d_mdd": -0.025,
    "ch4_macro_keep_min_rolling_30d_mdd": -0.020,
    "ch4_macro_keep_max_gap_loss_pct_nav": 0.50,
    "ch4_macro_keep_min_gain_pct": None,
    "ch1_max_slots": 2,
    "ch1_yellow_slots": 1,
    "ch1_boxx_min_nav_pct": 40.0,
    "ch1_stage_shares": (30, 40, 30),
    "ch1_yellow_stage1_shares": 15,
    "regime_a_max_equity_pct": 60.0,
    "stage0_max_tickers": 2,
    "stage0_max_total_pct": 12.0,
    "stage0_max_single_pct": 6.0,
    "stage0_max_loss_pct_nav": 0.20,
    "rs_max_capital_pct": 10.0,
    "rs_risk_max_pct": 10.0,
    "rs_max_loss_pct_nav": 1.0,
    "regime_b_max_total_pct": 22.0,
    "regime_b_boxx_min_nav_pct": 78.0,
    "regime_b_max_stop_loss_pct_nav": 1.4,
    "regime_b_with_ch4_max_total_pct": 25.0,
    "ch4_max_nominal_pct": 6.0,
    "ch4_max_loss_pct_nav": 0.30,
    "ch4_breakeven_trigger_gain_pct": 2.5,
    "ch4_max_hold_trading_days": 3,
    "cc_open_delta_min": 0.20,
    "cc_open_delta_max": 0.25,
}

AGGRESSIVE_VALUES: dict[str, object] = {
    "name": "AGGRESSIVE",
    "mdd_yellow_dd": -0.100,
    "mdd_red_dd": -0.140,
    "mdd_design_target_dd": -0.160,
    "ch4_exempt_min_rolling_30d_mdd": -0.045,
    "ch4_macro_keep_min_rolling_30d_mdd": -0.035,
    "ch4_macro_keep_max_gap_loss_pct_nav": 0.75,
    "ch4_macro_keep_min_gain_pct": 1.5,
    "ch1_max_slots": 3,
    "ch1_yellow_slots": 2,
    "ch1_boxx_min_nav_pct": 20.0,
    "ch1_stage_shares": (40, 35, 25),
    "ch1_yellow_stage1_shares": 20,
    "regime_a_max_equity_pct": 80.0,
    "stage0_max_tickers": 2,
    "stage0_max_total_pct": 15.0,
    "stage0_max_single_pct": 6.0,
    "stage0_max_loss_pct_nav": 0.35,
    "rs_max_capital_pct": 15.0,
    "rs_risk_max_pct": 7.5,
    "rs_max_loss_pct_nav": 1.1,
    "regime_b_max_total_pct": 22.0,
    "regime_b_boxx_min_nav_pct": 78.0,
    "regime_b_max_stop_loss_pct_nav": 1.4,
    "regime_b_with_ch4_max_total_pct": 35.0,
    "ch4_max_nominal_pct": 10.0,
    "ch4_max_loss_pct_nav": 0.60,
    "ch4_breakeven_trigger_gain_pct": 2.5,
    "ch4_max_hold_trading_days": 4,
    "cc_open_delta_min": 0.25,
    "cc_open_delta_max": 0.30,
}


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def _obs(
    trade_date: date = MON,
    regime: Optional[str] = "A",
    spx_buffer_pct: Optional[float] = 2.0,
    unlock_aggressive_equity: Optional[bool] = True,
    mdd_state: Optional[str] = "NORMAL",
    last_dd: Optional[float] = -0.01,
    unlock_full_cc: Optional[bool] = True,
) -> rp.ProfileObservation:
    return rp.ProfileObservation(
        trade_date=trade_date,
        regime=regime,
        spx_buffer_pct=spx_buffer_pct,
        unlock_aggressive_equity=unlock_aggressive_equity,
        mdd_state=mdd_state,
        last_dd=last_dd,
        unlock_full_cc=unlock_full_cc,
    )


def _step(
    prev: rp.ProfileSelectorState,
    obs: rp.ProfileObservation,
    mode: object = rp.PROFILE_MODE_AUTO,
) -> rp.ProfileSelectorState:
    return rp.select_regime_profile(
        prev,
        obs,
        mode=mode,
        is_trading_day=_is_weekday,
    )


def _run(*days: date) -> rp.ProfileSelectorState:
    state = rp.INITIAL_SELECTOR_STATE
    for day in days:
        state = _step(state, _obs(day))
    return state


def _aggressive() -> rp.ProfileSelectorState:
    return _run(MON, TUE, WED)


# ── 參數值 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (rp.REGIME_PROFILE_CONSERVATIVE, CONSERVATIVE_VALUES),
        (rp.REGIME_PROFILE_AGGRESSIVE, AGGRESSIVE_VALUES),
    ],
)
def test_profile_values_pinned(
    profile: rp.RegimeRiskProfile, expected: dict[str, object]
) -> None:
    assert dataclasses.asdict(profile) == expected


def test_conservative_matches_consumer_constants() -> None:
    p = rp.REGIME_PROFILE_CONSERVATIVE
    pairs: list[tuple[object, object]] = [
        (p.mdd_yellow_dd, mdd_guard.MDD_YELLOW_DD),
        (p.mdd_red_dd, mdd_guard.MDD_RED_DD),
        (p.mdd_yellow_dd, router.CH4_MDD_CLOSE_THRESHOLD),
        (p.mdd_red_dd, router.CH4_MDD_RED_THRESHOLD),
        (
            p.ch4_exempt_min_rolling_30d_mdd,
            silence_gate.CH4_EXEMPT_MIN_ROLLING_30D_MDD,
        ),
        (
            p.ch4_macro_keep_min_rolling_30d_mdd,
            silence_gate.CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD,
        ),
        (
            p.ch4_macro_keep_max_gap_loss_pct_nav,
            silence_gate.CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV,
        ),
        (p.ch1_max_slots, capital_guard.MAX_REGIME_A_SLOTS),
        (p.ch1_yellow_slots, capital_guard.YELLOW_REGIME_A_SLOTS),
        (p.ch1_boxx_min_nav_pct, capital_guard.BOXX_MIN_NAV_PCT),
        (
            dict(enumerate(p.ch1_stage_shares, start=1)),
            channel1_right_side.CH1_STAGE_SHARES,
        ),
        (p.ch1_stage_shares[0], capital_guard.NORMAL_STAGE1_SHARES),
        (p.ch1_yellow_stage1_shares, capital_guard.YELLOW_STAGE1_SHARES),
        (p.regime_a_max_equity_pct, capital_guard.REGIME_A_MAX_EQUITY_PCT),
        (p.stage0_max_tickers, channel2_stage0.STAGE0_MAX_TICKERS),
        (p.stage0_max_total_pct, channel2_stage0.STAGE0_MAX_TOTAL_PCT),
        (p.stage0_max_single_pct, channel2_stage0.STAGE0_MAX_SINGLE_PCT),
        (p.stage0_max_loss_pct_nav, channel2_stage0.STAGE0_MAX_LOSS_PCT_NAV),
        (p.rs_max_capital_pct, channel3_rs_leader.RS_MAX_CAPITAL_PCT),
        (p.rs_risk_max_pct, channel3_rs_leader.RS_RISK_MAX_PCT),
        (p.rs_max_loss_pct_nav, channel3_rs_leader.RS_MAX_LOSS_PCT_NAV),
        (p.regime_b_max_total_pct, capital_guard.REGIME_B_MAX_TOTAL_PCT),
        (p.regime_b_boxx_min_nav_pct, capital_guard.REGIME_B_BOXX_MIN_NAV_PCT),
        (
            p.regime_b_max_stop_loss_pct_nav,
            capital_guard.REGIME_B_MAX_STOP_LOSS_PCT_NAV,
        ),
        (
            p.regime_b_with_ch4_max_total_pct,
            capital_guard.REGIME_B_WITH_CH4_MAX_TOTAL_PCT,
        ),
        (p.ch4_max_nominal_pct, capital_guard.CH4_MAX_NOMINAL_PCT),
        (p.ch4_max_loss_pct_nav, capital_guard.CH4_MAX_LOSS_PCT_NAV),
        (
            p.ch4_breakeven_trigger_gain_pct,
            exits_positions.CH4_BREAKEVEN_TRIGGER_GAIN_PCT,
        ),
        (p.ch4_max_hold_trading_days, exits_positions.CH4_MAX_HOLD_TRADING_DAYS),
        (p.cc_open_delta_min, cc_contract_screen.CC_OPEN_DELTA_MIN),
        (p.cc_open_delta_max, cc_contract_screen.CC_OPEN_DELTA_MAX),
        (
            rp.UNLOCK_MIN_BUFFER_PCT,
            router.UNLOCK_AGGRESSIVE_EQUITY_MIN_BUFFER_PCT,
        ),
        (rp.UNLOCK_MAX_VTS_RATIO, router.REGIME_C_MIN_VTS_EXCLUSIVE),
    ]
    for index, (actual, expected) in enumerate(pairs):
        assert actual == expected, f"pair #{index}"


def test_field_whitelist() -> None:
    names = {f.name for f in dataclasses.fields(rp.RegimeRiskProfile)}
    assert names == set(CONSERVATIVE_VALUES)
    forbidden = re.compile(
        "circuit|stopout|active_trades|session|overnight|minus3x|inverse|unlock"
        "|recession|pyramid|avg|add_min|lockout_days|whitelist"
    )
    assert [n for n in names if forbidden.search(n)] == []


def test_module_imports_stdlib_only() -> None:
    tree = ast.parse(Path(rp.__file__).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert node.module is not None
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}


@pytest.mark.parametrize("name", [None, "", "aggressive", "UNKNOWN", True, 1])
def test_profile_by_name_unknown_is_conservative(name: object) -> None:
    assert rp.profile_by_name(name) is rp.REGIME_PROFILE_CONSERVATIVE


def test_profile_by_name_and_yellow_label() -> None:
    assert rp.profile_by_name("AGGRESSIVE") is rp.REGIME_PROFILE_AGGRESSIVE
    assert (
        rp.yellow_level_label(rp.REGIME_PROFILE_CONSERVATIVE)
        == (mdd_guard.MDD_LEVEL_LABELS[mdd_guard.STATE_YELLOW])
    )
    assert rp.yellow_level_label(rp.REGIME_PROFILE_AGGRESSIVE) == (
        "黃燈降檔 首段 20 股・2 槽"
    )


def test_format_unlock_switches() -> None:
    assert rp.format_unlock_switches(True, False) == "積極權益：已解鎖／CC 開倉：封鎖"
    assert rp.format_unlock_switches(False, True) == "積極權益：未解鎖／CC 開倉：已解鎖"
    assert rp.format_unlock_switches(True, None) == "積極權益：已解鎖／CC 開倉：未評估"
    assert rp.format_unlock_switches(None, None) == "積極權益：未評估／CC 開倉：未評估"


# ── 選擇器 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", [rp.PROFILE_MODE_LOCKED, None, "auto_switch"])
def test_non_auto_mode_is_always_conservative(mode: object) -> None:
    state = rp.INITIAL_SELECTOR_STATE
    for day in (MON, TUE, WED, THU):
        state = _step(state, _obs(day), mode)
        assert (state.entry_profile, state.guard_profile) == (
            "CONSERVATIVE",
            "CONSERVATIVE",
        )
        assert (state.upgrade_streak, state.reason_code) == (0, rp.REASON_MODE_LOCKED)
    dropped = _step(_aggressive(), _obs(THU), mode)
    assert (dropped.entry_profile, dropped.upgrade_streak) == ("CONSERVATIVE", 0)


@pytest.mark.parametrize(
    ("obs", "reason"),
    [
        (_obs(THU, regime=None), rp.REASON_REGIME_NOT_A),
        (_obs(THU, regime="UNKNOWN"), rp.REASON_REGIME_NOT_A),
        (_obs(THU, spx_buffer_pct=None), rp.REASON_BUFFER_LOW),
        (_obs(THU, spx_buffer_pct=math.nan), rp.REASON_BUFFER_LOW),
        (_obs(THU, spx_buffer_pct=math.inf), rp.REASON_BUFFER_LOW),
        (_obs(THU, spx_buffer_pct=1.0), rp.REASON_BUFFER_LOW),
        (_obs(THU, unlock_aggressive_equity=None), rp.REASON_UNLOCK_FALSE),
        (_obs(THU, unlock_aggressive_equity=False), rp.REASON_UNLOCK_FALSE),
        (_obs(THU, mdd_state=None), rp.REASON_MDD_RED_OR_UNKNOWN),
        (_obs(THU, mdd_state="UNKNOWN"), rp.REASON_MDD_RED_OR_UNKNOWN),
        (_obs(THU, mdd_state="RED_LOCKOUT"), rp.REASON_MDD_RED_OR_UNKNOWN),
        (
            _obs(
                THU,
                regime="B",
                spx_buffer_pct=None,
                unlock_aggressive_equity=False,
            ),
            rp.REASON_REGIME_NOT_A,
        ),
        (
            _obs(THU, spx_buffer_pct=0.0, unlock_aggressive_equity=False),
            rp.REASON_BUFFER_LOW,
        ),
    ],
)
def test_failed_conditions(obs: rp.ProfileObservation, reason: str) -> None:
    # 基準中：streak 歸零
    from_conservative = _step(_run(MON, TUE), dataclasses.replace(obs, trade_date=WED))
    assert from_conservative.entry_profile == "CONSERVATIVE"
    assert from_conservative.upgrade_streak == 0
    assert from_conservative.reason_code == reason
    # 擴張中：entry 立即降回基準（回撤淺，guard 可能同步降回）
    from_aggressive = _step(_aggressive(), obs)
    assert from_aggressive.entry_profile == "CONSERVATIVE"
    assert from_aggressive.upgrade_streak == 0


def test_upgrade_needs_three_consecutive_trading_days() -> None:
    first = _run(MON)
    assert (first.entry_profile, first.upgrade_streak) == ("CONSERVATIVE", 1)
    assert first.reason_code == rp.REASON_DEBOUNCING
    second = _run(MON, TUE)
    assert (second.entry_profile, second.upgrade_streak) == ("CONSERVATIVE", 2)
    third = _aggressive()
    assert (third.entry_profile, third.guard_profile) == ("AGGRESSIVE", "AGGRESSIVE")
    assert (third.upgrade_streak, third.reason_code) == (3, rp.REASON_ACTIVE)
    assert (third.last_observed_trade_date, third.last_regime) == (WED, "A")
    # 跨週末仍算連續
    assert _run(THU, FRI, NEXT_MON).entry_profile == "AGGRESSIVE"


def test_missed_day_restarts_streak() -> None:
    state = _run(MON, TUE, THU)
    assert (state.entry_profile, state.upgrade_streak) == ("CONSERVATIVE", 1)


def test_same_or_earlier_day_is_idempotent() -> None:
    state = _run(MON, TUE, TUE, TUE, MON)
    assert (state.entry_profile, state.upgrade_streak) == ("CONSERVATIVE", 2)
    assert state.last_observed_trade_date == TUE


def test_non_trading_day_does_not_count() -> None:
    state = _run(THU, FRI, SAT)
    assert (state.entry_profile, state.upgrade_streak) == ("CONSERVATIVE", 2)
    assert _step(state, _obs(NEXT_TUE)).upgrade_streak == 1


@pytest.mark.parametrize(
    ("mdd_state", "last_dd"),
    [
        ("YELLOW_COOLDOWN", -0.01),
        ("NORMAL", -0.065),
        ("NORMAL", -0.08),
        ("NORMAL", None),
        ("NORMAL", math.nan),
        ("NORMAL", -math.inf),
        ("NORMAL", False),
    ],
)
def test_cannot_upgrade_without_recovered_mdd(
    mdd_state: str, last_dd: Optional[float]
) -> None:
    state = _step(_run(MON, TUE), _obs(WED, mdd_state=mdd_state, last_dd=last_dd))
    assert (state.entry_profile, state.upgrade_streak) == ("CONSERVATIVE", 0)
    assert state.reason_code == rp.REASON_MDD_NOT_RECOVERED


def test_aggressive_holds_through_yellow() -> None:
    state = _step(_aggressive(), _obs(THU, mdd_state="YELLOW_COOLDOWN", last_dd=-0.11))
    assert (state.entry_profile, state.guard_profile) == ("AGGRESSIVE", "AGGRESSIVE")
    assert state.reason_code == rp.REASON_ACTIVE


def test_cc_block_does_not_block_aggressive_upgrade_or_hold() -> None:
    state = rp.INITIAL_SELECTOR_STATE
    for day in (MON, TUE, WED):
        state = _step(
            state,
            _obs(
                day,
                spx_buffer_pct=1.2,
                unlock_aggressive_equity=True,
                unlock_full_cc=False,
            ),
        )
    assert (state.entry_profile, state.guard_profile) == ("AGGRESSIVE", "AGGRESSIVE")
    assert state.reason_code == rp.REASON_ACTIVE


def _held() -> rp.ProfileSelectorState:
    """擴張版在回撤 -7% 時遇到體制 B。"""
    return _step(_aggressive(), _obs(THU, regime="B", last_dd=-0.07))


def test_guard_hysteresis_on_regime_downgrade() -> None:
    state = _held()
    assert (state.entry_profile, state.guard_profile) == (
        "CONSERVATIVE",
        "AGGRESSIVE",
    )
    assert state.reason_code == rp.REASON_GUARD_HOLD
    assert rp.guard_profile_of(state) is rp.REGIME_PROFILE_AGGRESSIVE


@pytest.mark.parametrize(
    ("mdd_state", "last_dd", "guard"),
    [
        ("NORMAL", -0.064, "CONSERVATIVE"),
        ("NORMAL", -0.065, "AGGRESSIVE"),
        ("NORMAL", None, "AGGRESSIVE"),
        ("NORMAL", math.nan, "AGGRESSIVE"),
        ("RED_LOCKOUT", -0.01, "AGGRESSIVE"),
        (None, -0.01, "CONSERVATIVE"),
    ],
)
def test_guard_release(
    mdd_state: Optional[str], last_dd: Optional[float], guard: str
) -> None:
    state = _step(_held(), _obs(FRI, regime="B", mdd_state=mdd_state, last_dd=last_dd))
    assert state.guard_profile == guard


def test_is_finite_number_rejects_oversized_int() -> None:
    assert rp._is_finite_number(10**400) is False


def test_upgrade_threshold_follows_current_guard_profile() -> None:
    # guard 仍為擴張時，升檔回撤線是擴張版的 -10.0%
    state = _step(_held(), _obs(FRI, last_dd=-0.09))
    assert (state.upgrade_streak, state.guard_profile) == (1, "AGGRESSIVE")


def test_guard_hysteresis_applies_when_locked() -> None:
    mode = rp.PROFILE_MODE_LOCKED
    held = _step(_aggressive(), _obs(THU, last_dd=-0.07), mode)
    assert (held.entry_profile, held.guard_profile) == ("CONSERVATIVE", "AGGRESSIVE")
    assert held.reason_code == rp.REASON_GUARD_HOLD
    released = _step(held, _obs(FRI, last_dd=-0.064), mode)
    assert released.guard_profile == "CONSERVATIVE"


def test_effective_entry_profile() -> None:
    def effective(
        state: rp.ProfileSelectorState,
        mode: object = rp.PROFILE_MODE_AUTO,
        live_regime: Optional[str] = "A",
        live_unlock_equity: Optional[bool] = True,
        live_unlock_cc: Optional[bool] = None,
    ) -> str:
        return rp.effective_entry_profile(
            state,
            mode=mode,
            live_regime=live_regime,
            live_unlock_aggressive_equity=live_unlock_equity,
            live_unlock_full_cc=live_unlock_cc,
        ).name

    state = _aggressive()
    assert effective(state) == "AGGRESSIVE"
    assert effective(state, live_unlock_equity=True, live_unlock_cc=False) == (
        "AGGRESSIVE"
    )
    assert effective(state, live_unlock_equity=False, live_unlock_cc=True) == (
        "CONSERVATIVE"
    )
    assert effective(state, live_unlock_equity=None, live_unlock_cc=True) == (
        "AGGRESSIVE"
    )
    assert effective(rp.INITIAL_SELECTOR_STATE) == "CONSERVATIVE"
    assert effective(state, mode=rp.PROFILE_MODE_LOCKED) == "CONSERVATIVE"
    assert effective(state, mode=None) == "CONSERVATIVE"
    assert effective(state, live_regime="B") == "CONSERVATIVE"
    assert effective(state, live_regime=None) == "CONSERVATIVE"
    assert effective(state, live_unlock_equity=False) == "CONSERVATIVE"
    assert effective(state, live_unlock_equity=None) == "CONSERVATIVE"


def test_explain_effective() -> None:
    auto = rp.PROFILE_MODE_AUTO
    active = _aggressive()
    for mode in (rp.PROFILE_MODE_LOCKED, None, "???"):
        assert rp.explain_effective(mode, active) == ("基準", "設定為固定基準")
    assert rp.explain_effective(auto, None) == ("基準", "尚未評估")
    assert rp.explain_effective(auto, rp.INITIAL_SELECTOR_STATE) == (
        "基準",
        "尚未評估",
    )
    stale = _step(rp.INITIAL_SELECTOR_STATE, _obs(), rp.PROFILE_MODE_LOCKED)
    assert rp.explain_effective(auto, stale) == ("基準", "尚未評估")
    assert rp.explain_effective(auto, active) == ("擴張", "條件成立")
    assert rp.explain_effective(auto, _run(MON, TUE)) == (
        "基準",
        "升檔確認中 2/3",
    )
    assert rp.explain_effective(auto, _held()) == (
        "基準",
        "降檔遲滯：MDD 門檻維持擴張版直到回撤回到 −6.5% 以上",
    )


@pytest.mark.parametrize(
    ("obs", "text"),
    [
        (_obs(regime="B"), "體制 B"),
        (_obs(regime=None), "體制未知"),
        (_obs(spx_buffer_pct=0.8), "SPX 緩衝未超過 +1.0%"),
        (
            _obs(unlock_aggressive_equity=False),
            "積極權益解鎖未成立（VTS > 1.00 或未知）",
        ),
        (_obs(mdd_state=None), "MDD 紅燈或狀態未知"),
        (_obs(mdd_state="YELLOW_COOLDOWN"), "MDD 非正常燈號或回撤未回到黃燈線以上"),
    ],
)
def test_reason_text(obs: rp.ProfileObservation, text: str) -> None:
    assert rp.reason_text(_step(rp.INITIAL_SELECTOR_STATE, obs)) == text
