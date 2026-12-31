"""long_call_gate 純函式 leaf 單元測試（每個測試只隔離一條規則）。"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from cogs.embed_builders import market_embeds
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    HyOasState,
)
from market_analysis.push_engine import long_call_gate as g
from market_analysis.push_engine import router
from market_analysis.push_engine.clock import LONG_CALL_ENTRY_ET_WINDOW
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)
from market_analysis.sentiment import skew_taxonomy

TODAY = date(2026, 12, 17)
OBS = date(2026, 12, 16)
NAN = float("nan")
INF = float("inf")


def hy_state(**kw: Any) -> HyOasState:
    base: dict[str, Any] = dict(last_fred_date=OBS)
    base.update(kw)
    return dataclasses.replace(INITIAL_HY_OAS_STATE, **base)


def mkt(**kw: Any) -> g.LongCallMarketInputs:
    base: dict[str, Any] = dict(
        regime="A",
        vts_ratio=0.9,
        hy_state=hy_state(),
        escape_valve_active=False,
        mdd_level="NORMAL",
        rolling_30d_mdd=-0.01,
        has_long_stopout_today=False,
        today=TODAY,
        active_trades_today=0,
        cash_scenario="B",
    )
    base.update(kw)
    return g.LongCallMarketInputs(**base)


def sym(**kw: Any) -> g.LongCallSymbolInputs:
    base: dict[str, Any] = dict(
        ivr=40.0,
        skew_percentile=50.0,
        days_to_earnings=30,
        net_gex=1.0,
        momentum_65m=None,
        momentum_d=None,
        momentum_d_prev=None,
        price=100.0,
        day_change_pct=1.0,
        call_wall=120.0,
        weekly_pin_noise=False,
        has_open_long_call=False,
        open_long_call_pnl=None,
    )
    base.update(kw)
    return g.LongCallSymbolInputs(**base)


def test_is_aggressive_compares_profile_equality() -> None:
    assert g._is_aggressive(dataclasses.replace(REGIME_PROFILE_AGGRESSIVE))
    # 名稱相同但參數不同者不得視為擴張版
    altered = dataclasses.replace(REGIME_PROFILE_AGGRESSIVE, mdd_yellow_dd=-0.5)
    assert altered.name == REGIME_PROFILE_AGGRESSIVE.name
    assert not g._is_aggressive(altered)
    assert not g._is_aggressive(REGIME_PROFILE_CONSERVATIVE)
    assert not g._is_aggressive(None)


# ── 常數釘住 ─────────────────────────────────────────────────────────────
def test_constants_pinned() -> None:
    assert g.LONG_CALL_HY_STALE_DAYS == market_embeds._CREDIT_SPREAD_STALE_DAYS
    assert g.LONG_CALL_VTS_MAX == router.REGIME_C_MIN_VTS_EXCLUSIVE == 1.0
    assert (
        g.LONG_CALL_SKEW_MAX_PERCENTILE
        == skew_taxonomy.SKEW_DIVERGENCE_HIGH_PERCENTILE
        == 85.0
    )
    assert (
        g.LONG_CALL_SKEW_DIVERGENCE_PERCENTILE
        == skew_taxonomy.SKEW_HIGH_DEFENSE_PERCENTILE
        == 90.0
    )


def test_wall_room_constant_pinned() -> None:
    from market_analysis.push_engine.channel1_right_side import CH1_WALL_MIN_ROOM_PCT

    assert g.LONG_CALL_WALL_MIN_ROOM_PCT == CH1_WALL_MIN_ROOM_PCT


# ── 市況閘門：tier ───────────────────────────────────────────────────────
AGG = REGIME_PROFILE_AGGRESSIVE


def test_full_tier() -> None:
    r = g.evaluate_long_call_market_gate(mkt(), guard_profile=AGG)
    assert r.tier == "FULL" and r.reasons == () and r.hy_tier == "NORMAL"
    assert r.caps == g.LongCallCaps(2.0, 3.0, 2) and r.profile == "AGGRESSIVE"


def test_half_tier_regime_b() -> None:
    r = g.evaluate_long_call_market_gate(mkt(regime="B"), guard_profile=AGG)
    assert r.tier == "HALF"
    assert r.caps == g.LongCallCaps(1.0, 1.5, 1)


HALF_CAPS = g.LongCallCaps(1.0, 1.5, 1)
FULL_CAPS = g.LongCallCaps(2.0, 3.0, 2)


@pytest.mark.parametrize(
    "regime,profile,tier,caps",
    [
        ("A", AGG, "FULL", FULL_CAPS),
        ("A", REGIME_PROFILE_CONSERVATIVE, "FULL", HALF_CAPS),
        ("B", AGG, "HALF", HALF_CAPS),
        ("B", REGIME_PROFILE_CONSERVATIVE, "HALF", HALF_CAPS),
    ],
)
def test_regime_profile_four_combinations(
    regime: str, profile: Any, tier: str, caps: Any
) -> None:
    r = g.evaluate_long_call_market_gate(mkt(regime=regime), guard_profile=profile)
    assert r.tier == tier and r.caps == caps


def test_unknown_profile_gets_half_caps() -> None:
    weird: Any = "WEIRD"
    fake = dataclasses.replace(AGG, name=weird)
    r = g.evaluate_long_call_market_gate(mkt(), guard_profile=fake)
    assert r.tier == "FULL" and r.caps == HALF_CAPS


def test_modified_aggressive_profile_reported_as_conservative() -> None:
    fake = dataclasses.replace(AGG, mdd_yellow_dd=AGG.mdd_yellow_dd - 0.01)
    r = g.evaluate_long_call_market_gate(mkt(), guard_profile=fake)
    assert r.caps == HALF_CAPS
    assert r.profile == REGIME_PROFILE_CONSERVATIVE.name
    agg = g.evaluate_long_call_market_gate(mkt(), guard_profile=AGG)
    assert agg.profile == AGG.name


def test_non_profile_object_gets_half_caps() -> None:
    not_profile: Any = None
    assert g.caps_for_tier("FULL", not_profile) == HALF_CAPS


# ── 單日額度 ─────────────────────────────────────────────────────────────
def test_quota_a_used_zero_open() -> None:
    assert (
        g.evaluate_long_call_market_gate(
            mkt(cash_scenario="A", active_trades_today=0)
        ).tier
        == "FULL"
    )


def test_quota_a_used_one_closed() -> None:
    r = g.evaluate_long_call_market_gate(mkt(cash_scenario="A", active_trades_today=1))
    assert r.tier == "CLOSED" and any("額度已用盡" in x for x in r.reasons)


def test_quota_b_used_one_open() -> None:
    assert (
        g.evaluate_long_call_market_gate(
            mkt(cash_scenario="B", active_trades_today=1)
        ).tier
        == "FULL"
    )


def test_quota_b_used_two_closed() -> None:
    r = g.evaluate_long_call_market_gate(mkt(cash_scenario="B", active_trades_today=2))
    # 總數（含 CH4）2 筆；情境 B 非通道 4 上限 2 → 只有額度封鎖，尚未熔斷
    assert r.tier == "CLOSED" and any("額度已用盡" in x for x in r.reasons)
    assert not any("熔斷" in x for x in r.reasons)


@pytest.mark.parametrize("scenario", ["A", "B"])
def test_quota_circuit_breaker_and_cap_both_listed(scenario: str) -> None:
    r = g.evaluate_long_call_market_gate(
        mkt(cash_scenario=scenario, active_trades_today=3)
    )
    assert r.tier == "CLOSED"
    assert any("熔斷" in x for x in r.reasons)
    assert any("額度已用盡" in x for x in r.reasons)


def test_quota_both_invalid_lists_both_reasons() -> None:
    r = g.evaluate_long_call_market_gate(
        mkt(active_trades_today=None, cash_scenario=None)
    )
    assert any("已用筆數" in x for x in r.reasons) and any(
        "現金情境" in x for x in r.reasons
    )


@pytest.mark.parametrize("bad", [None, -1, True, 1.0, "1"])
def test_quota_used_invalid_closed(bad: Any) -> None:
    assert (
        g.evaluate_long_call_market_gate(mkt(active_trades_today=bad)).tier == "CLOSED"
    )


@pytest.mark.parametrize("bad", [None, "C", "", True, 1])
def test_quota_scenario_invalid_closed(bad: Any) -> None:
    assert g.evaluate_long_call_market_gate(mkt(cash_scenario=bad)).tier == "CLOSED"


def test_vts_equal_one_open() -> None:
    assert g.evaluate_long_call_market_gate(mkt(vts_ratio=1.0)).tier == "FULL"


def test_vts_above_one_closed() -> None:
    r = g.evaluate_long_call_market_gate(mkt(vts_ratio=1.01))
    assert r.tier == "CLOSED" and r.caps is None and any("VTS" in x for x in r.reasons)


@pytest.mark.parametrize("bad", [None, NAN, INF, True])
def test_vts_unknown_closed(bad: Any) -> None:
    r = g.evaluate_long_call_market_gate(mkt(vts_ratio=bad))
    assert r.tier == "CLOSED" and any("VTS 缺值" in x for x in r.reasons)


def test_regime_c_closed() -> None:
    r = g.evaluate_long_call_market_gate(mkt(regime="C"))
    assert r.tier == "CLOSED" and any("體制 C" in x for x in r.reasons)


@pytest.mark.parametrize("bad", ["UNKNOWN", None, "X"])
def test_regime_unknown_closed(bad: Any) -> None:
    r = g.evaluate_long_call_market_gate(mkt(regime=bad))
    assert r.tier == "CLOSED" and any("體制未知" in x for x in r.reasons)


@pytest.mark.parametrize("regime", ["A", "B"])
@pytest.mark.parametrize("locked", [True, False])
def test_hy_caution_half_caps(regime: str, locked: bool) -> None:
    state = hy_state(effective_tier="CAUTION", hysteresis_locked=locked)
    r = g.evaluate_long_call_market_gate(
        mkt(regime=regime, hy_state=state), guard_profile=AGG
    )
    assert r.tier == "HALF" and r.caps == HALF_CAPS and r.hy_tier == "CAUTION"


@pytest.mark.parametrize("tier", ["REDUCE", "SYSTEMIC"])
def test_hy_reduce_systemic_closed(tier: str) -> None:
    r = g.evaluate_long_call_market_gate(mkt(hy_state=hy_state(effective_tier=tier)))
    assert r.tier == "CLOSED" and r.caps is None and r.hy_tier == tier
    assert any("HY OAS" in x for x in r.reasons)


def test_hy_normal_but_locked_is_reduce() -> None:
    r = g.evaluate_long_call_market_gate(mkt(hy_state=hy_state(hysteresis_locked=True)))
    assert r.tier == "CLOSED" and r.hy_tier == "REDUCE"


@pytest.mark.parametrize(
    "state",
    [
        None,
        HY_OAS_UNAVAILABLE_STATE,
        INITIAL_HY_OAS_STATE,
        hy_state(data_available=False),
        hy_state(effective_tier="garbage"),
        hy_state(hysteresis_locked=None),
        hy_state(last_fred_date=TODAY - timedelta(days=6)),
        hy_state(last_fred_date=TODAY + timedelta(days=1)),
        hy_state(last_fred_date=datetime(2026, 12, 16)),
    ],
)
def test_hy_unavailable_closed(state: Any) -> None:
    r = g.evaluate_long_call_market_gate(mkt(hy_state=state))
    assert r.tier == "CLOSED" and r.hy_tier is None
    assert any("HY OAS 狀態不可用" in x for x in r.reasons)


def test_hy_5_days_old_still_available() -> None:
    state = hy_state(last_fred_date=TODAY - timedelta(days=5))
    assert g.evaluate_long_call_market_gate(mkt(hy_state=state)).tier == "FULL"


@pytest.mark.parametrize("value,text", [(True, "啟動中"), (None, "未知"), (0, "未知")])
def test_escape_valve_closed(value: Any, text: str) -> None:
    r = g.evaluate_long_call_market_gate(mkt(escape_valve_active=value))
    assert r.tier == "CLOSED" and r.caps is None
    assert any("逃生閥" in x and text in x for x in r.reasons)


@pytest.mark.parametrize("lvl", ["YELLOW_COOLDOWN", "RED_LOCKOUT"])
def test_mdd_level_closed(lvl: str) -> None:
    assert g.evaluate_long_call_market_gate(mkt(mdd_level=lvl)).tier == "CLOSED"


@pytest.mark.parametrize("lvl", [None, "garbage", ""])
def test_mdd_level_unknown_closed(lvl: Any) -> None:
    r = g.evaluate_long_call_market_gate(mkt(mdd_level=lvl))
    assert r.tier == "CLOSED" and any("未知或非法" in x for x in r.reasons)


def test_mdd_rolling_at_yellow_line_closed() -> None:
    line = REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd
    assert g.evaluate_long_call_market_gate(mkt(rolling_30d_mdd=line)).tier == "CLOSED"


def test_mdd_rolling_above_line_open() -> None:
    line = REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd
    assert (
        g.evaluate_long_call_market_gate(mkt(rolling_30d_mdd=line + 0.001)).tier
        == "FULL"
    )


def test_mdd_rolling_uses_guard_profile() -> None:
    wide = REGIME_PROFILE_AGGRESSIVE
    inp = mkt(rolling_30d_mdd=-0.08)
    assert g.evaluate_long_call_market_gate(inp).tier == "CLOSED"
    assert g.evaluate_long_call_market_gate(inp, guard_profile=wide).tier == "FULL"


@pytest.mark.parametrize("bad", [None, NAN, INF, -INF, True])
def test_mdd_rolling_invalid_closed(bad: Any) -> None:
    r = g.evaluate_long_call_market_gate(mkt(rolling_30d_mdd=bad))
    assert r.tier == "CLOSED" and any("30 日滾動回撤缺值或無效" in x for x in r.reasons)


def test_mdd_state_strings_pinned() -> None:
    assert g.LONG_CALL_MDD_YELLOW_STATES == {"YELLOW_COOLDOWN", "RED_LOCKOUT"}
    assert g._MDD_NORMAL_STATE == "NORMAL"


def test_mdd_line_falls_back_for_none_profile() -> None:
    bad: Any = None
    r = g.evaluate_long_call_market_gate(mkt(rolling_30d_mdd=-0.08), guard_profile=bad)
    assert r.tier == "CLOSED" and r.profile == "UNKNOWN"
    assert g.evaluate_long_call_market_gate(mkt(), guard_profile=bad).tier == "FULL"


def test_mdd_semantics_match_router() -> None:
    for lvl, roll in [("NORMAL", -0.08), ("NORMAL", -0.01), ("YELLOW_COOLDOWN", None)]:
        expect = router._mdd_blocks_ch4(roll, lvl)
        got = g.evaluate_long_call_market_gate(
            mkt(mdd_level=lvl, rolling_30d_mdd=roll)
        ).tier
        assert (got == "CLOSED") == expect


def test_stopout_true_closed() -> None:
    assert (
        g.evaluate_long_call_market_gate(mkt(has_long_stopout_today=True)).tier
        == "CLOSED"
    )


def test_stopout_none_closed() -> None:
    r = g.evaluate_long_call_market_gate(mkt(has_long_stopout_today=None))
    assert r.tier == "CLOSED" and any("未知" in x for x in r.reasons)


def test_reasons_collected_not_short_circuited() -> None:
    r = g.evaluate_long_call_market_gate(mkt(regime="C", vts_ratio=1.5, hy_state=None))
    assert len(r.reasons) >= 3


# ── 額度 ─────────────────────────────────────────────────────────────────
def test_caps_for_tier() -> None:
    assert g.caps_for_tier("CLOSED") is None
    assert g.caps_for_tier("FULL", AGG) == g.LongCallCaps(2.0, 3.0, 2)


FULL = g.caps_for_tier("FULL", AGG)


def test_budget_spec_example() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 50_000, 2_500, 1, 400)
    assert r.allowed and r.max_premium_usd == 500.0


def test_budget_cash_limits_max() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 300, 0, 0, 200)
    assert r.allowed and r.max_premium_usd == 300.0


def test_budget_candidate_exceeds_cash() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 300, 0, 0, 301)
    assert not r.allowed and any("可用現金" in x for x in r.reasons)


def test_budget_candidate_exceeds_per_trade() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 50_000, 0, 0, 2_001)
    assert not r.allowed and any("單筆上限" in x for x in r.reasons)


def test_budget_candidate_exceeds_remaining_total() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 50_000, 2_500, 1, 501)
    assert not r.allowed and any("總槽位剩餘" in x for x in r.reasons)


def test_budget_max_positions() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 50_000, 1_000, 2, 100)
    assert not r.allowed and any("檔" in x for x in r.reasons)


def test_budget_total_full() -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, 50_000, 3_000, 1, 100)
    assert not r.allowed and any("總槽位已滿" in x for x in r.reasons)


def test_budget_half_caps() -> None:
    half = g.caps_for_tier("HALF", AGG)
    r = g.evaluate_long_call_budget(half, 100_000, 50_000, 0, 0, 900)
    assert r.allowed and r.max_premium_usd == 1_000.0
    assert not g.evaluate_long_call_budget(half, 100_000, 50_000, 500, 1, 100).allowed


def test_budget_closed_caps_none() -> None:
    r = g.evaluate_long_call_budget(None, 100_000, 50_000, 0, 0, 100)
    assert not r.allowed and r.max_premium_usd is None


@pytest.mark.parametrize("bad", [None, NAN, INF, 0, -1, True])
def test_budget_nav_invalid(bad: Any) -> None:
    r = g.evaluate_long_call_budget(FULL, bad, 50_000, 0, 0, 100)
    assert not r.allowed and any("NAV" in x for x in r.reasons)


@pytest.mark.parametrize("bad", [None, NAN, INF, 0, -1, True])
def test_budget_cash_invalid(bad: Any) -> None:
    r = g.evaluate_long_call_budget(FULL, 100_000, bad, 0, 0, 100)
    assert not r.allowed and any("現金" in x for x in r.reasons)


@pytest.mark.parametrize("bad", [None, NAN, -1.0, True])
def test_budget_open_premium_invalid(bad: Any) -> None:
    assert not g.evaluate_long_call_budget(FULL, 100_000, 50_000, bad, 0, 100).allowed


@pytest.mark.parametrize("bad", [None, -1, True, 1.5])
def test_budget_open_count_invalid(bad: Any) -> None:
    assert not g.evaluate_long_call_budget(FULL, 100_000, 50_000, 0, bad, 100).allowed


@pytest.mark.parametrize("bad", [None, NAN, 0, -5, True])
def test_budget_candidate_invalid(bad: Any) -> None:
    assert not g.evaluate_long_call_budget(FULL, 100_000, 50_000, 0, 0, bad).allowed


# ── 標的濾網 ─────────────────────────────────────────────────────────────
def test_filters_pass_long_gamma() -> None:
    r = g.evaluate_long_call_symbol_filters(sym())
    assert r.passed and r.basis == "LONG_GAMMA" and r.reasons == ()


def test_ivr_boundary() -> None:
    assert g.evaluate_long_call_symbol_filters(sym(ivr=59.9)).passed
    assert not g.evaluate_long_call_symbol_filters(sym(ivr=60.0)).passed


@pytest.mark.parametrize("bad", [None, NAN, INF, True])
def test_ivr_invalid(bad: Any) -> None:
    r = g.evaluate_long_call_symbol_filters(sym(ivr=bad))
    assert not r.passed and any("IVR" in x for x in r.reasons)


def test_skew_boundary_85() -> None:
    assert g.evaluate_long_call_symbol_filters(sym(skew_percentile=85.0)).passed
    assert not g.evaluate_long_call_symbol_filters(sym(skew_percentile=85.1)).passed


def test_skew_over_90_structural_divergence() -> None:
    r = g.evaluate_long_call_symbol_filters(sym(skew_percentile=91.0))
    assert not r.passed and any("結構背離" in x for x in r.reasons)


def test_skew_between_85_90_not_divergence_text() -> None:
    r = g.evaluate_long_call_symbol_filters(sym(skew_percentile=88.0))
    assert not r.passed and not any("結構背離" in x for x in r.reasons)


@pytest.mark.parametrize("bad", [None, NAN, True])
def test_skew_invalid(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(skew_percentile=bad)).passed


@pytest.mark.parametrize("d", [0, 7, 14])
def test_earnings_blocked(d: int) -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(days_to_earnings=d)).passed


def test_earnings_15_ok() -> None:
    assert g.evaluate_long_call_symbol_filters(sym(days_to_earnings=15)).passed


@pytest.mark.parametrize("bad", [None, True, -1])
def test_earnings_unknown_blocked(bad: Any) -> None:
    r = g.evaluate_long_call_symbol_filters(sym(days_to_earnings=bad))
    assert not r.passed and any("財報" in x for x in r.reasons)


def test_micro_net_gex_zero_fails() -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(net_gex=0.0)).passed


def test_micro_net_gex_negative_fails() -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(net_gex=-5.0)).passed


@pytest.mark.parametrize("bad", [None, NAN, True])
def test_micro_net_gex_invalid_fails(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(net_gex=bad)).passed


def _rev(**kw: Any) -> g.LongCallSymbolInputs:
    base: dict[str, Any] = dict(
        net_gex=-1.0, momentum_65m=1.0, momentum_d=-2.0, momentum_d_prev=-5.0
    )
    base.update(kw)
    return sym(**base)


def test_reversal_passes() -> None:
    r = g.evaluate_long_call_symbol_filters(_rev())
    assert r.passed and r.basis == "REVERSAL"


def test_reversal_d_zero_ok() -> None:
    assert g.evaluate_long_call_symbol_filters(_rev(momentum_d=0.0)).passed


def test_reversal_65m_not_positive() -> None:
    assert not g.evaluate_long_call_symbol_filters(_rev(momentum_65m=0.0)).passed


def test_reversal_d_not_rising() -> None:
    assert not g.evaluate_long_call_symbol_filters(_rev(momentum_d=-5.0)).passed


def test_reversal_d_positive_fails() -> None:
    assert not g.evaluate_long_call_symbol_filters(
        _rev(momentum_d=1.0, momentum_d_prev=0.5)
    ).passed


@pytest.mark.parametrize("field", ["momentum_65m", "momentum_d", "momentum_d_prev"])
@pytest.mark.parametrize("bad", [None, NAN, True])
def test_reversal_invalid_input(field: str, bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(_rev(**{field: bad})).passed


def _gap(**kw: Any) -> g.LongCallSymbolInputs:
    base: dict[str, Any] = dict(
        day_change_pct=9.0, price=100.0, call_wall=101.0, weekly_pin_noise=False
    )
    base.update(kw)
    return sym(**base)


def test_gap_near_wall_excluded() -> None:
    assert not g.evaluate_long_call_symbol_filters(_gap()).passed


def test_gap_exactly_8_not_excluded() -> None:
    assert g.evaluate_long_call_symbol_filters(_gap(day_change_pct=8.0)).passed


def test_gap_wall_room_boundary_1_5_excluded() -> None:
    assert not g.evaluate_long_call_symbol_filters(_gap(call_wall=101.5)).passed


def test_gap_wall_far_not_excluded() -> None:
    assert g.evaluate_long_call_symbol_filters(_gap(call_wall=102.0)).passed


def test_gap_price_above_wall_not_near() -> None:
    assert g.evaluate_long_call_symbol_filters(_gap(call_wall=99.0)).passed


def test_gap_pin_excluded_even_if_wall_far() -> None:
    assert not g.evaluate_long_call_symbol_filters(
        _gap(call_wall=150.0, weekly_pin_noise=True)
    ).passed


def test_gap_unknown_wall_blocked() -> None:
    assert not g.evaluate_long_call_symbol_filters(_gap(call_wall=None)).passed


def test_gap_unknown_pin_blocked_when_wall_far() -> None:
    assert not g.evaluate_long_call_symbol_filters(
        _gap(call_wall=150.0, weekly_pin_noise=None)
    ).passed


@pytest.mark.parametrize("bad", [None, NAN, True])
def test_day_change_invalid_blocked(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(day_change_pct=bad)).passed


def test_no_averaging_down_loss_blocked() -> None:
    r = g.evaluate_long_call_symbol_filters(
        sym(has_open_long_call=True, open_long_call_pnl=-1.0)
    )
    assert not r.passed and any("攤平" in x for x in r.reasons)


def test_existing_position_profit_allowed() -> None:
    assert g.evaluate_long_call_symbol_filters(
        sym(has_open_long_call=True, open_long_call_pnl=0.0)
    ).passed


@pytest.mark.parametrize("bad", [None, NAN, True])
def test_existing_position_pnl_unknown_blocked(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(
        sym(has_open_long_call=True, open_long_call_pnl=bad)
    ).passed


def test_existing_position_flag_unknown_blocked() -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(has_open_long_call=None)).passed


def test_filter_reasons_collected() -> None:
    r = g.evaluate_long_call_symbol_filters(
        sym(ivr=90.0, skew_percentile=95.0, days_to_earnings=3)
    )
    assert len(r.reasons) >= 3 and r.basis is None


# ── 進場窗 ───────────────────────────────────────────────────────────────
def _utc8(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=timezone(timedelta(hours=8)))


def test_window_winter_inside() -> None:
    assert g.is_within_long_call_entry_window(_utc8(2026, 12, 17, 23, 45))


def test_window_summer_inside() -> None:
    assert g.is_within_long_call_entry_window(_utc8(2026, 7, 15, 22, 45))


def test_window_end_exclusive() -> None:
    assert not g.is_within_long_call_entry_window(_utc8(2026, 12, 18, 0, 15))


def test_window_before_start() -> None:
    assert not g.is_within_long_call_entry_window(_utc8(2026, 12, 17, 23, 44))


def test_window_naive_rejected() -> None:
    with pytest.raises(ValueError):
        g.is_within_long_call_entry_window(datetime(2026, 12, 17, 10, 50))


def test_module_has_no_io_imports() -> None:
    import inspect

    src = inspect.getsource(g)
    for banned in (
        "import database",
        "from database",
        "from services",
        "httpx",
        "from cogs",
        "datetime.now",
        "date.today",
    ):
        assert banned not in src


@pytest.mark.parametrize("bad", [1, "yes"])
def test_has_open_long_call_nonbool_blocked(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(sym(has_open_long_call=bad)).passed


@pytest.mark.parametrize("bad", [0, 1, "no"])
def test_weekly_pin_nonbool_blocked_on_gap(bad: Any) -> None:
    assert not g.evaluate_long_call_symbol_filters(
        _gap(call_wall=150.0, weekly_pin_noise=bad)
    ).passed


def test_gap_wall_room_float_noise_excluded() -> None:
    assert not g.evaluate_long_call_symbol_filters(
        _gap(price=100.0, call_wall=101.5 + 1e-12)
    ).passed


def test_entry_window_derived_from_clock() -> None:
    assert g.LONG_CALL_ENTRY_WINDOW_ET == (
        LONG_CALL_ENTRY_ET_WINDOW.start,
        LONG_CALL_ENTRY_ET_WINDOW.end,
    )
    assert [t.isoformat() for t in g.LONG_CALL_ENTRY_WINDOW_ET] == [
        "10:45:00",
        "11:15:00",
    ]
