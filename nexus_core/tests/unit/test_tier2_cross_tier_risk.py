"""槽位 8 檔、跨層未保本風險三重門檻與停損風險公式。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional

import pytest

from market_analysis.push_engine.position_tiers import (
    BREAKEVEN_LOCK_RATIO,
    CODE_CROSS_TIER_RISK,
    CODE_NO_PYRAMID_REGIME_B,
    CODE_SLOT_CAP,
    CROSS_TIER_OPEN_RISK_MAX_PCT,
    LEGACY_TIER1_MV_MAX_PCT,
    MAX_STOCK_SLOTS,
    MAX_TIER1_SLOTS,
    MAX_TIER2_SLOTS,
    PositionTier,
    StockHolding,
    Tier2GateInputs,
    Tier2Subtype,
    Tier2UpgradeInputs,
    check_total_stock_slots,
    evaluate_cross_tier_risk,
    evaluate_tier2_account,
    evaluate_tier2_gate,
    evaluate_tier2_upgrade,
    format_tier2_account_line,
    position_open_risk_usd,
    size_tier2_order,
    tier2_remaining_risk,
)
from market_analysis.push_engine.silence_gate import Tier2Blackout

NAV = 100_000.0
TODAY = date(2026, 12, 23)
T1 = PositionTier.TIER1_ATTACK
T2 = PositionTier.TIER2_HTF_PROBE


def lot(
    symbol: str,
    tier: PositionTier = T1,
    value: Optional[float] = 500.0,
    risk: Optional[float] = 0.0,
    **kw: Any,
) -> StockHolding:
    kw.setdefault("quantity", 10.0)
    return StockHolding(symbol, tier, market_value=value, open_risk=risk, **kw)


def gate(holdings: Any, **changes: Any) -> Any:
    base = Tier2GateInputs(
        symbol="NEW",
        holdings=holdings,
        nav=NAV,
        regime="B",
        hy_tier="NORMAL",
        hy_oas_locked=False,
        mdd_level="NORMAL",
        escape_valve_status="INACTIVE",
        has_long_stopout_today=False,
        daily_active_trades=0,
        w_positive=True,
        d3_positive=True,
        d_positive=False,
        daily_close=101.0,
        ema_21=100.0,
        blackout=Tier2Blackout((), (), frozenset()),
        today_et=TODAY,
        earnings_date=TODAY + timedelta(days=30),
        near_dte_share=0.1,
    )
    return evaluate_tier2_gate(replace(base, **changes))


def test_constants() -> None:
    assert (MAX_STOCK_SLOTS, MAX_TIER1_SLOTS, MAX_TIER2_SLOTS) == (8, 8, 2)
    assert (CROSS_TIER_OPEN_RISK_MAX_PCT, LEGACY_TIER1_MV_MAX_PCT) == (0.010, 0.40)
    assert BREAKEVEN_LOCK_RATIO == 1.002


def test_seven_of_eight_allows_eight_of_eight_blocks() -> None:
    seven = tuple(lot(s) for s in "ABCDEFG")
    core = tuple(lot(s) for s in ("SPY", "QQQ", "BOXX"))
    assert check_total_stock_slots((*seven, *core), "NEW").allowed
    full = (*seven, lot("H"), *core)
    assert check_total_stock_slots(full, "NEW").code == CODE_SLOT_CAP


def test_position_open_risk_formula_and_breakeven_boundary() -> None:
    assert position_open_risk_usd(100.0, 95.0, 10.0) == pytest.approx(50.0)
    assert position_open_risk_usd(100.0, 99.9, 10.0) == pytest.approx(1.0)
    assert position_open_risk_usd(100.0, 100.2, 10.0) == 0.0
    assert position_open_risk_usd(100.0, 130.0, 10.0) == 0.0


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, 0.0, -1.0, True])
@pytest.mark.parametrize("index", [0, 1, 2])
def test_position_open_risk_invalid_input_is_unknown(index: int, bad: Any) -> None:
    args: list[Any] = [100.0, 95.0, 10.0]
    args[index] = bad
    assert position_open_risk_usd(*args) is None


def test_two_locked_legacy_names_do_not_consume_anything() -> None:
    legacy = (lot("A", value=9_000.0), lot("B", value=9_000.0))
    state = evaluate_cross_tier_risk(legacy, NAV)
    assert state.ok and state.reasons == ()
    assert state.legacy_tier1_risk_pct == 0.0
    assert state.legacy_tier1_mv_pct == pytest.approx(0.18)
    assert state.remaining_usd == pytest.approx(1_000.0)
    assert gate(legacy).allowed
    assert tier2_remaining_risk(legacy, NAV, cross_tier=True) == pytest.approx(250.0)


def test_unprotected_085_pct_leaves_015_pct_headroom() -> None:
    legacy = (lot("A", value=9_000.0, risk=850.0),)
    state = evaluate_cross_tier_risk(legacy, NAV)
    assert state.ok
    assert state.total_pct == pytest.approx(0.0085)
    assert state.remaining_usd == pytest.approx(150.0)
    remaining = tier2_remaining_risk(legacy, NAV, cross_tier=True)
    assert remaining == pytest.approx(150.0)
    # 未套跨層時只受 Tier 2 合計 0.45% 限制
    assert tier2_remaining_risk(legacy, NAV) == pytest.approx(450.0)
    size = size_tier2_order(
        nav=NAV,
        subtype=Tier2Subtype.MTF_PS_PULLBACK,
        entry_price=100.0,
        stop_price=91.5,
        remaining_notional=5_000.0,
        remaining_risk=remaining,
        tier2_count=0,
    )
    assert size.shares == 17
    assert size.risk <= 150.0


def test_remaining_risk_takes_tier2_total_and_single_caps() -> None:
    existing = (lot("A", T2, risk=300.0),)
    assert tier2_remaining_risk(existing, NAV, cross_tier=True) == pytest.approx(150.0)
    legacy = (*existing, lot("B", risk=600.0))
    assert tier2_remaining_risk(legacy, NAV, cross_tier=True) == pytest.approx(100.0)
    unknown = (*existing, lot("B", risk=None))
    assert tier2_remaining_risk(unknown, NAV, cross_tier=True) == 0.0
    assert tier2_remaining_risk(None, NAV, cross_tier=True) == 0.0


def test_total_at_one_pct_blocks() -> None:
    below = (lot("A", risk=600.0), lot("B", T2, risk=399.0))
    assert evaluate_cross_tier_risk(below, NAV).ok
    at = (lot("A", risk=600.0), lot("B", T2, risk=400.0))
    state = evaluate_cross_tier_risk(at, NAV)
    assert not state.ok and state.remaining_usd == 0.0
    assert state.tier2_risk_pct == pytest.approx(0.004)
    assert state.legacy_tier1_risk_pct == pytest.approx(0.006)
    assert gate(at).code == CODE_CROSS_TIER_RISK
    assert gate(below).allowed


@pytest.mark.parametrize(
    ("values", "allowed"),
    [
        ((15_000.0, 15_000.0, 15_000.0), False),
        ((20_000.0, 20_000.0), True),
        ((20_000.0, 20_001.0), False),
    ],
    ids=["45pct", "exactly-40pct", "above-40pct"],
)
def test_legacy_market_value_guard(values: tuple[float, ...], allowed: bool) -> None:
    legacy = tuple(lot(f"S{i}", value=v) for i, v in enumerate(values))
    decision = gate(legacy)
    assert decision.allowed is allowed
    if not allowed:
        assert decision.code == CODE_CROSS_TIER_RISK
        assert "40% 上限" in decision.reason


@pytest.mark.parametrize("value", [None, math.nan, 0.0])
def test_unknown_legacy_value_blocks(value: Optional[float]) -> None:
    assert not evaluate_cross_tier_risk((lot("A", value=value),), NAV).ok
    assert evaluate_cross_tier_risk((lot("A", value=500.0),), NAV).ok
    assert not gate((lot("A", value=value),)).allowed


@pytest.mark.parametrize("tier", [T1, T2])
def test_missing_stop_blocks(tier: PositionTier) -> None:
    decision = gate((lot("A", tier, risk=None),))
    assert not decision.allowed
    assert "未保本風險未知" in decision.reason
    assert gate((lot("A", tier, risk=1.0),)).allowed


@pytest.mark.parametrize("nav", [None, math.nan, 0.0])
def test_invalid_nav_or_holdings_is_not_ok(nav: Optional[float]) -> None:
    assert not evaluate_cross_tier_risk((), nav).ok
    assert not evaluate_cross_tier_risk(None, NAV).ok
    assert evaluate_cross_tier_risk((), NAV).ok


def test_buy_and_hold_and_leveraged_lots_are_not_legacy_tier1() -> None:
    excluded = (
        lot("HODL", value=None, risk=None, buy_and_hold=True),
        lot("TQQQ", value=None, risk=None),
        lot("SQQQ", value=None, risk=None),
        lot("SPY", value=90_000.0, risk=None),
    )
    state = evaluate_cross_tier_risk(excluded, NAV)
    assert state.ok
    assert (state.legacy_tier1_mv_pct, state.total_pct) == (0.0, 0.0)
    assert gate(excluded).allowed
    # 對照：同樣缺值但非長期持有即阻擋
    assert not evaluate_cross_tier_risk((lot("HODL", value=None, risk=None),), NAV).ok


def test_total_seven_with_one_tier2_allows_eight_blocks() -> None:
    seven = (*(lot(s) for s in "ABCDEF"), lot("T", T2))
    assert gate(seven).allowed
    assert gate((*seven, lot("G"))).code == CODE_SLOT_CAP


def test_total_five_with_two_tier2_blocks() -> None:
    held = (*(lot(s) for s in "ABC"), lot("T", T2), lot("U", T2))
    assert gate(held).code == "BLOCK_TIER2_SLOT_CAP"
    assert gate(held[:-1]).allowed


@pytest.mark.parametrize("regime", ["A", "B"])
def test_hy_caution_closes_cross_tier_entry(regime: str) -> None:
    kwargs: dict[str, Any] = {"regime": regime, "cross_tier_gate": True}
    assert gate((), hy_tier="CAUTION", **kwargs).code == "BLOCK_HY_OAS"
    assert gate((), hy_tier=None, **kwargs).code == "BLOCK_HY_OAS"
    assert gate((), **kwargs).allowed


def test_cross_tier_gate_applies_the_thresholds_in_regime_a() -> None:
    heavy = (lot("A", value=45_000.0),)
    assert gate(heavy, regime="A").allowed
    assert gate(heavy, regime="A", cross_tier_gate=True).code == CODE_CROSS_TIER_RISK


def test_alert_state_forbids_tier2_add_on() -> None:
    held = (lot("NEW", T2),)
    alert = gate(held, regime="A", cross_tier_gate=True)
    assert alert.code == CODE_NO_PYRAMID_REGIME_B
    assert "遲滯警戒態" in alert.reason
    assert gate(held, regime="A").code == "BLOCK_ALREADY_HELD"


def _account_open(regime: str) -> Any:
    return evaluate_tier2_account(
        regime=regime,
        hy_tier="NORMAL",
        hy_oas_locked=False,
        mdd_level="NORMAL",
        escape_valve_status="INACTIVE",
        has_long_stopout_today=False,
        daily_active_trades=0,
    )


@pytest.mark.parametrize(("regime", "cross_tier"), [("A", True), ("B", False)])
def test_account_line_reflects_cross_tier_gate(regime: str, cross_tier: bool) -> None:
    heavy = (lot("A", value=45_000.0),)
    line = format_tier2_account_line(
        _account_open(regime), heavy, NAV, regime, cross_tier=cross_tier
    )
    assert line.startswith("Tier 2：關閉（0%）｜")
    assert "45.0% 超過 40% 上限" in line
    light = (lot("A", value=30_000.0),)
    assert format_tier2_account_line(
        _account_open(regime), light, NAV, regime, cross_tier=cross_tier
    ).startswith("Tier 2：開放")


def test_account_line_regime_a_without_cross_tier_ignores_legacy_value() -> None:
    line = format_tier2_account_line(
        _account_open("A"), (lot("A", value=45_000.0),), NAV, "A"
    )
    assert line.startswith("Tier 2：開放")


def _upgrade(tier1_names: str, other_tier2: str = "") -> Any:
    holdings = (
        lot("UP", T2, unrealized_r=1.5),
        *(lot(s, unrealized_r=1.0) for s in tier1_names),
        *(lot(s, T2, unrealized_r=1.0) for s in other_tier2),
    )
    return evaluate_tier2_upgrade(
        Tier2UpgradeInputs(
            symbol="UP",
            holdings=holdings,
            regime="A",
            aggressive_mode=True,
            pyramid_conditions_met=True,
            hy_tier="NORMAL",
            hy_oas_locked=False,
            mdd_level="NORMAL",
            escape_valve_status="INACTIVE",
            has_long_stopout_today=False,
            daily_active_trades=0,
        )
    )


def test_upgrade_only_requires_culling_at_eight_of_eight() -> None:
    # Tier 1 五檔、總七檔：不觸發
    assert _upgrade("ABCDE", other_tier2="Z").allowed
    full = _upgrade("ABCDEFG")
    assert full.code == "BLOCK_TIER1_FULL"
    assert "全帳戶個股已滿 8/8" in full.reason
    assert full.weakest_tier1 == tuple("ABCDEFG")
