"""個股倉位分級純函式測試。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional

import pytest

from market_analysis.push_engine.silence_gate import Tier2Blackout
from market_analysis.push_engine.position_tiers import (
    CODE_BUY_AND_HOLD_SYMBOL,
    CODE_NO_PYRAMID_REGIME_B,
    CODE_SLOT_CAP,
    CODE_TIER2_UPGRADE_REQUIRED,
    FLAG_TIER2_MACRO_EXEMPT,
    REASON_SLOT_CAP,
    PositionTier,
    SlotCounts,
    StockHolding,
    Tier2GateInputs,
    Tier2Subtype,
    Tier2UpgradeInputs,
    GateDecision,
    apply_tier2_upgrade,
    check_new_stock_slot,
    check_total_stock_slots,
    compute_tier2_stop,
    count_stock_slots,
    evaluate_tier2_account,
    evaluate_tier2_gate,
    evaluate_tier2_upgrade,
    format_tier2_account_line,
    format_tier2_status,
    rank_weakest_tier1,
    size_tier2_order,
    tier2_remaining_budget,
    tier2_remaining_risk,
)

NAV = 100_000.0
TODAY = date(2026, 12, 23)
T1 = PositionTier.TIER1_ATTACK
T2 = PositionTier.TIER2_HTF_PROBE
PROBE = PositionTier.STAGE0_PROBE


def holding(
    symbol: str, tier: PositionTier = T1, value: Optional[float] = 500.0, **kw: Any
) -> StockHolding:
    kw.setdefault("quantity", 10.0)
    kw.setdefault("open_risk", 50.0)
    return StockHolding(symbol=symbol, tier=tier, market_value=value, **kw)


def _blackout(
    blocking: tuple[str, ...] = (), exempted: tuple[str, ...] = ()
) -> Tier2Blackout:
    return Tier2Blackout(blocking, exempted, frozenset())


def gate_inputs(**changes: Any) -> Tier2GateInputs:
    base = Tier2GateInputs(
        symbol="NEW",
        holdings=(),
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
        blackout=_blackout(),
        today_et=TODAY,
        earnings_date=TODAY + timedelta(days=30),
        near_dte_share=0.1,
    )
    return replace(base, **changes)


def upgrade_inputs(**changes: Any) -> Tier2UpgradeInputs:
    base = Tier2UpgradeInputs(
        symbol="UP",
        holdings=(holding("UP", T2, unrealized_r=1.5), holding("AAA")),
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
    return replace(base, **changes)


def test_slot_counting_dedup_exclusions_and_signed_quantity() -> None:
    holdings = (
        holding("A", T2),
        holding("a", T1),
        holding("B", T2, quantity=-5.0),
        holding("C", PROBE, quantity=None),
        holding("D", quantity=0.0),
        holding("SPY"),
        holding("QQQ"),
        holding("BOXX"),
    )
    assert count_stock_slots(holdings) == SlotCounts(tier1=1, tier2=1, probe=1)
    assert count_stock_slots(None) is None


@pytest.mark.parametrize("tier", [T1, T2, PROBE])
def test_eight_slot_cap_blocks_every_new_symbol(tier: PositionTier) -> None:
    holdings = (
        *(holding(s) for s in "ABCFGH"),
        holding("D", T2),
        holding("E", PROBE),
    )
    assert check_new_stock_slot(holdings[1:], "NEW", T1).allowed
    decision = check_new_stock_slot(holdings, "NEW", tier)
    assert not decision.allowed
    assert decision.reason == REASON_SLOT_CAP
    assert check_new_stock_slot(holdings, "A", T1).allowed


def test_sub_limits_and_unknown_holdings() -> None:
    two_tier2 = (holding("A", T2), holding("B", T2))
    assert not check_new_stock_slot(two_tier2, "NEW", T2).allowed
    assert check_new_stock_slot(two_tier2, "NEW", T1).allowed
    assert not check_new_stock_slot((holding("A", PROBE),), "NEW", PROBE).allowed
    assert not check_new_stock_slot(None, "NEW", T1).allowed
    assert evaluate_tier2_gate(gate_inputs(holdings=None)).code == (
        "BLOCK_HOLDINGS_UNKNOWN"
    )


def test_regime_b_legacy_tier1_value_not_charged_to_tier2_budget() -> None:
    legacy = tuple(holding(s, value=3_100.0) for s in ("A", "B", "C", "D"))
    decision = evaluate_tier2_gate(gate_inputs(holdings=legacy))
    assert decision.allowed
    assert decision.tier2_max_nav_pct == 0.05


def test_budget_counts_tier2_only_in_both_regimes() -> None:
    legacy = (holding("A", value=5_000.0),)
    assert evaluate_tier2_gate(gate_inputs(holdings=legacy)).allowed
    assert tier2_remaining_budget(legacy, NAV, "B") == pytest.approx(5_000.0)
    assert tier2_remaining_budget(legacy, NAV, "A") == pytest.approx(5_000.0)
    assert tier2_remaining_budget(legacy, NAV, "C") == 0.0
    full = (holding("A", T2, value=5_000.0),)
    assert tier2_remaining_budget(full, NAV, "B") == 0.0
    assert evaluate_tier2_gate(gate_inputs(holdings=full)).code == "BLOCK_TIER2_BUDGET"


@pytest.mark.parametrize("value", [None, math.nan, True, 0.0])
def test_missing_market_value_blocks(value: Optional[float]) -> None:
    holdings = (holding("A", value=value),)
    assert tier2_remaining_budget(holdings, NAV, "A") == 0.0
    decision = evaluate_tier2_gate(gate_inputs(holdings=holdings, regime="A"))
    assert decision.code == "BLOCK_MARKET_VALUE_UNKNOWN"


def test_gate_baseline_allows() -> None:
    decision = evaluate_tier2_gate(gate_inputs())
    assert decision.tier2_allowed
    assert decision.tier2_max_nav_pct == 0.05
    assert not decision.disable_wall_tp_rr


@pytest.mark.parametrize(
    "changes",
    [
        {"hy_tier": "CAUTION"},
        {"hy_tier": "REDUCE"},
        {"hy_tier": "SYSTEMIC"},
        {"hy_tier": None},
        {"hy_oas_locked": True},
        {"hy_oas_locked": None},
        {"regime": "C"},
        {"regime": "UNKNOWN"},
        {"regime": None},
        {"mdd_level": "YELLOW_COOLDOWN"},
        {"mdd_level": "RED_LOCKOUT"},
        {"mdd_level": None},
        {"escape_valve_status": "ACTIVE_COOLDOWN"},
        {"escape_valve_status": "RECOVERY_STAGE_1"},
        {"escape_valve_status": None},
        {"has_long_stopout_today": True},
        {"has_long_stopout_today": None},
        {"daily_active_trades": 3},
        {"daily_active_trades": None},
        {"nav": None},
        {"nav": math.nan},
        {"d3_positive": False},
        {"d3_positive": None},
        {"daily_close": 99.0},
        {"daily_close": math.nan},
        {"ema_21": None},
        {"blackout": None},
        {"blackout": _blackout(blocking=("FOMC 利率決策",))},
        {"blackout": _blackout(blocking=("Nonfarm Payrolls",), exempted=("CPI",))},
        {"earnings_date": TODAY + timedelta(days=2)},
    ],
)
def test_each_condition_blocks_alone(changes: dict[str, Any]) -> None:
    decision = evaluate_tier2_gate(gate_inputs(**changes))
    assert not decision.tier2_allowed
    assert decision.tier2_max_nav_pct == 0.0


def test_vwap_m15_and_iv_do_not_veto() -> None:
    decision = evaluate_tier2_gate(
        gate_inputs(below_vwap=True, m15_momentum=-1.0, iv_fetch_failed=True)
    )
    assert decision.allowed
    assert len(decision.warnings) == 2


@pytest.mark.parametrize("name", ["Core PCE Price Index", "CPI MoM"])
def test_pce_cpi_blackout_is_exempt(name: str) -> None:
    decision = evaluate_tier2_gate(gate_inputs(blackout=_blackout(exempted=(name,))))
    assert decision.allowed
    assert FLAG_TIER2_MACRO_EXEMPT in decision.flags


def test_unknown_earnings_passes_with_note() -> None:
    decision = evaluate_tier2_gate(gate_inputs(earnings_date=None))
    assert decision.allowed
    assert any("財報日未知" in w for w in decision.warnings)


@pytest.mark.parametrize("share", [1.0, 0.5, None, math.nan])
def test_near_dte_share_warns_without_blocking(share: Optional[float]) -> None:
    decision = evaluate_tier2_gate(gate_inputs(near_dte_share=share))
    assert decision.allowed
    assert decision.disable_wall_tp_rr
    assert any(w.startswith("WARNING") for w in decision.warnings)


def test_held_symbol_cannot_add() -> None:
    held = (holding("NEW", T2),)
    assert evaluate_tier2_gate(gate_inputs(holdings=held)).code == (
        CODE_NO_PYRAMID_REGIME_B
    )
    decision = evaluate_tier2_gate(gate_inputs(holdings=held, regime="A"))
    assert decision.code == "BLOCK_ALREADY_HELD"


def test_stop_is_capped_and_ch1_tighter_stop_wins() -> None:
    assert compute_tier2_stop(100.0, 2.0, 90.0) == pytest.approx(97.0)
    assert compute_tier2_stop(100.0, 8.0, 88.0) == pytest.approx(91.5)
    assert compute_tier2_stop(100.0, 8.0, 88.0, ch1_stop=95.0) == pytest.approx(95.0)
    assert compute_tier2_stop(100.0, 2.0, 90.0, ch1_stop=90.0) == pytest.approx(97.0)
    for bad in (None, math.nan, True, 0.0):
        assert compute_tier2_stop(100.0, bad, 90.0) is None
        assert compute_tier2_stop(100.0, 2.0, bad) is None
    assert compute_tier2_stop(100.0, 2.0, 90.0, ch1_stop=math.nan) is None


def size(**changes: Any) -> int:
    args: dict[str, Any] = {
        "nav": NAV,
        "subtype": Tier2Subtype.MTF_PS_PULLBACK,
        "entry_price": 100.0,
        "stop_price": 97.0,
        "remaining_notional": 5_000.0,
        "remaining_risk": 450.0,
        "tier2_count": 0,
    }
    args.update(changes)
    return size_tier2_order(**args).shares


def test_sizing_takes_minimum_of_three_tracks() -> None:
    assert size() == 30
    assert size(subtype=Tier2Subtype.HIGH_COMPRESSION_BREAKOUT) == 15
    assert size(remaining_notional=1_050.0) == 10
    assert size(stop_price=91.5) == 29


def test_second_position_shrinks_on_combined_risk() -> None:
    first = (holding("A", T2, open_risk=250.0),)
    remaining = tier2_remaining_risk(first, NAV)
    assert remaining == pytest.approx(200.0)
    assert size(stop_price=91.5, remaining_risk=remaining, tier2_count=1) == 23
    assert tier2_remaining_risk((holding("A", T2, open_risk=None),), NAV) == 0.0


@pytest.mark.parametrize(
    "field",
    [
        "nav",
        "entry_price",
        "stop_price",
        "remaining_notional",
        "remaining_risk",
    ],
)
@pytest.mark.parametrize("value", [None, math.nan, True, 0.0, -1.0])
def test_sizing_invalid_input_gives_zero(field: str, value: Any) -> None:
    assert size(**{field: value}) == 0


def test_sizing_other_zero_cases() -> None:
    assert size(subtype=None) == 0
    assert size(tier2_count=2) == 0
    assert size(tier2_count=None) == 0
    assert size(tier2_count=math.nan) == 0
    assert size(tier2_count=True) == 0
    assert size(tier2_count=-1) == 0
    assert size(stop_price=100.0) == 0
    assert size(remaining_notional=50.0) == 0


def test_upgrade_moves_slot() -> None:
    inputs = upgrade_inputs()
    assert inputs.holdings is not None
    decision = evaluate_tier2_upgrade(inputs)
    assert decision.allowed
    after = apply_tier2_upgrade(inputs.holdings, decision)
    assert count_stock_slots(inputs.holdings) == SlotCounts(1, 1, 0)
    assert count_stock_slots(after) == SlotCounts(2, 0, 0)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"regime": "B"}, CODE_NO_PYRAMID_REGIME_B),
        ({"regime": None}, "BLOCK_NOT_AGGRESSIVE"),
        ({"aggressive_mode": False}, "BLOCK_NOT_AGGRESSIVE"),
        ({"pyramid_conditions_met": None}, "BLOCK_PYRAMID_CONDITIONS"),
        ({"hy_tier": "CAUTION"}, "BLOCK_HY_OAS"),
        ({"hy_oas_locked": True}, "BLOCK_HY_OAS_LOCKED"),
        ({"hy_oas_locked": None}, "BLOCK_HY_OAS_LOCKED"),
        ({"mdd_level": "YELLOW_COOLDOWN"}, "BLOCK_MDD"),
        ({"escape_valve_status": "ACTIVE_COOLDOWN"}, "BLOCK_ESCAPE_VALVE"),
        ({"has_long_stopout_today": True}, "BLOCK_LONG_STOPOUT"),
        ({"daily_active_trades": 3}, "BLOCK_DAILY_TRADES"),
        ({"holdings": None}, "BLOCK_HOLDINGS_UNKNOWN"),
        ({"holdings": (holding("UP", T2, unrealized_r=0.9),)}, "BLOCK_BELOW_1R"),
        ({"holdings": (holding("UP", T2, unrealized_r=None),)}, "BLOCK_BELOW_1R"),
    ],
)
def test_upgrade_blocks(changes: dict[str, Any], code: str) -> None:
    decision = evaluate_tier2_upgrade(upgrade_inputs(**changes))
    assert not decision.allowed
    assert decision.code == code


def test_upgrade_with_full_tier1_lists_weakest_in_layers() -> None:
    tier1 = (
        holding("LOW", unrealized_r=-0.5),
        holding("EMA", unrealized_r=2.0, below_ema8_unreclaimed=True),
        holding("EXH", unrealized_r=3.0, space_exhausted=True),
        holding("NONE", unrealized_r=None),
        holding("HIGH", unrealized_r=1.0),
        holding("MID1", unrealized_r=1.2),
        holding("MID2", unrealized_r=1.3),
    )
    holdings = (*tier1, holding("UP", T2, unrealized_r=1.5))
    decision = evaluate_tier2_upgrade(upgrade_inputs(holdings=holdings))
    assert decision.code == "BLOCK_TIER1_FULL"
    assert "全帳戶個股已滿 8/8" in decision.reason
    assert decision.weakest_tier1 == (
        "EXH",
        "EMA",
        "NONE",
        "LOW",
        "HIGH",
        "MID1",
        "MID2",
    )
    assert rank_weakest_tier1(holdings) == decision.weakest_tier1
    assert apply_tier2_upgrade(holdings, decision) == holdings


def test_status_text() -> None:
    inputs = gate_inputs(holdings=(holding("A", T2, value=1_000.0),))
    text = format_tier2_status(
        inputs,
        evaluate_tier2_gate(inputs),
        subtype=Tier2Subtype.MTF_PS_PULLBACK,
        stop_price=97.0,
    )
    assert "名目已用 1.0%／剩餘 4.0%｜檔數 1/2｜風險 0.05%" in text
    assert "HTF 共振：W／3D" in text
    assert "STOP MARKET (GTC_90)：$97.00" in text
    assert "體制 B 禁止加碼" in text


@pytest.mark.parametrize("tier,regime", [(T2, "B"), (T2, "A")], ids=["t2-b", "t2-a"])
def test_probe_lot_of_charged_symbol_counts_toward_budget(
    tier: PositionTier, regime: str
) -> None:
    holdings = (
        holding("A", tier, value=1_000.0),
        holding("A", PROBE, value=2_000.0),
    )
    assert tier2_remaining_budget(holdings, NAV, regime) == pytest.approx(2_000.0)


def test_probe_lot_of_tier2_symbol_counts_toward_risk() -> None:
    lots = (holding("A", T2, open_risk=100.0), holding("A", PROBE, open_risk=200.0))
    assert tier2_remaining_risk(lots, NAV) == pytest.approx(150.0)
    missing = (holding("A", T2), holding("A", PROBE, open_risk=None))
    assert tier2_remaining_risk(missing, NAV) == 0.0


def test_regime_a_keeps_tier2_lot_of_tier1_symbol_charged() -> None:
    holdings = (holding("A", value=2_000.0), holding("A", T2, value=1_000.0))
    assert tier2_remaining_budget(holdings, NAV, "A") == pytest.approx(4_000.0)


@pytest.mark.parametrize(
    "holdings,code",
    [
        (tuple(holding(s) for s in "ABCDEFGH"), "BLOCK_STOCK_SLOT_CAP"),
        ((holding("A", T2), holding("B", T2)), "BLOCK_TIER2_SLOT_CAP"),
    ],
)
def test_gate_enforces_slot_caps(holdings: tuple[StockHolding, ...], code: str) -> None:
    decision = evaluate_tier2_gate(gate_inputs(holdings=holdings, regime="A"))
    assert not decision.allowed
    assert decision.code == code


def test_sub_limit_applies_to_symbol_held_in_another_tier() -> None:
    holdings = (holding("A", T2), holding("B", T2), holding("C"))
    assert not check_new_stock_slot(holdings, "C", T2).allowed
    assert check_new_stock_slot(holdings, "A", T2).allowed


@pytest.mark.parametrize("quantity", [None, math.nan, -10.0])
def test_upgrade_requires_long_quantity(quantity: Optional[float]) -> None:
    holdings = (holding("UP", T2, unrealized_r=1.5, quantity=quantity),)
    decision = evaluate_tier2_upgrade(upgrade_inputs(holdings=holdings))
    assert not decision.allowed
    assert decision.code == "BLOCK_INVALID_QUANTITY"


def test_upgrade_releases_tier2_slot_and_budget() -> None:
    holdings = (
        holding("UP", T2, value=2_000.0, unrealized_r=1.5),
        holding("OTHER", T2, value=1_000.0),
        holding("AAA"),
    )
    decision = evaluate_tier2_upgrade(upgrade_inputs(holdings=holdings))
    after = apply_tier2_upgrade(holdings, decision)
    assert count_stock_slots(holdings) == SlotCounts(tier1=1, tier2=2, probe=0)
    assert count_stock_slots(after) == SlotCounts(tier1=2, tier2=1, probe=0)
    assert tier2_remaining_budget(holdings, NAV, "A") == pytest.approx(2_000.0)
    assert tier2_remaining_budget(after, NAV, "A") == pytest.approx(4_000.0)


@pytest.mark.parametrize(
    "symbol", ["TQQQ", "SQQQ", "SH", "QLD", "SGOV", "SRTY", "TECS", "FAZ", "NVD"]
)
def test_excluded_etfs_do_not_count(symbol: str) -> None:
    assert count_stock_slots((holding(symbol),)) == SlotCounts(0, 0, 0)
    full = tuple(holding(s) for s in "ABCDEFGH")
    assert check_total_stock_slots(full, symbol).allowed
    assert check_new_stock_slot(full, symbol, T1).allowed


@pytest.mark.parametrize("symbol", ["VOO", "ZZZZ"])
def test_unlisted_symbols_count(symbol: str) -> None:
    assert count_stock_slots((holding(symbol),)) == SlotCounts(1, 0, 0)


def test_buy_and_hold_frees_a_slot() -> None:
    full = tuple(holding(s) for s in "ABCDEFGH")
    assert check_total_stock_slots(full, "NEW").code == CODE_SLOT_CAP
    assert check_total_stock_slots(full, " a ").allowed
    marked = (holding("A", buy_and_hold=True), *full[1:])
    assert check_total_stock_slots(marked, "NEW").allowed
    assert check_new_stock_slot(marked, "NEW", T1).allowed
    assert count_stock_slots(marked) == SlotCounts(7, 0, 0)
    assert "A" not in rank_weakest_tier1(marked)
    mixed = (*marked, holding("A"))
    assert count_stock_slots(mixed) == SlotCounts(8, 0, 0)
    assert check_total_stock_slots(mixed, "NEW").code == CODE_SLOT_CAP


@pytest.mark.parametrize(
    "quantity,counted", [(None, 1), (0.0, 0), (-5.0, 1)], ids=["none", "zero", "short"]
)
def test_slot_quantity_semantics(quantity: Optional[float], counted: int) -> None:
    assert count_stock_slots((holding("A", quantity=quantity),)) == SlotCounts(
        counted, 0, 0
    )


@pytest.mark.parametrize("quantity", [10.0, -5.0, None])
def test_new_entry_on_buy_and_hold_symbol_is_blocked(
    quantity: Optional[float],
) -> None:
    holdings = (holding("A", quantity=quantity, buy_and_hold=True),)
    for tier in (T1, T2, PROBE):
        decision = check_new_stock_slot(holdings, "a", tier)
        assert decision.code == CODE_BUY_AND_HOLD_SYMBOL
    assert check_total_stock_slots(holdings, "A").code == CODE_BUY_AND_HOLD_SYMBOL
    closed = (holding("A", quantity=0.0, buy_and_hold=True),)
    assert check_total_stock_slots(closed, "A").allowed


def test_total_slot_check_unknown_holdings() -> None:
    assert check_total_stock_slots(None, "SPY").code == "BLOCK_HOLDINGS_UNKNOWN"


def test_held_tier2_requested_as_tier1_requires_upgrade() -> None:
    held = (holding("A", T2),)
    decision = check_new_stock_slot(held, "A", T1)
    assert not decision.allowed
    assert decision.code == CODE_TIER2_UPGRADE_REQUIRED
    assert check_total_stock_slots(held, "A").allowed


@pytest.mark.parametrize("tier", [T1, T2, PROBE])
def test_only_tier2_buy_and_hold_lots_charge_tier2_budget(tier: PositionTier) -> None:
    """僅 Tier 2 的長期持有批次仍計名目與風險；其他層級不計名目。"""
    plain = (holding("A", tier, value=2_000.0),)
    marked = (holding("A", tier, value=2_000.0, buy_and_hold=True),)
    for regime in ("A", "B"):
        expected = tier2_remaining_budget(plain, NAV, regime) if tier == T2 else 5_000.0
        assert tier2_remaining_budget(marked, NAV, regime) == pytest.approx(expected)
    assert tier2_remaining_risk(marked, NAV) == pytest.approx(
        tier2_remaining_risk(plain, NAV)
    )


@pytest.mark.parametrize("value", [12_000.0, None])
def test_buy_and_hold_does_not_block_regime_b(value: Optional[float]) -> None:
    holdings = (
        holding("HODL", value=value, buy_and_hold=True),
        holding("A", value=2_000.0),
    )
    assert tier2_remaining_budget(holdings, NAV, "B") == pytest.approx(5_000.0)
    assert evaluate_tier2_gate(gate_inputs(holdings=holdings)).allowed
    own = evaluate_tier2_gate(gate_inputs(holdings=holdings, symbol="HODL"))
    assert own.code == "BLOCK_ALREADY_HELD"


def test_buy_and_hold_tier2_missing_value_still_blocks() -> None:
    holdings = (holding("A", T2, value=None, buy_and_hold=True),)
    assert tier2_remaining_budget(holdings, NAV, "A") == 0.0


def account(**changes: Any) -> GateDecision:
    args: dict[str, Any] = {
        "regime": "B",
        "hy_tier": "NORMAL",
        "hy_oas_locked": False,
        "mdd_level": "NORMAL",
        "escape_valve_status": "INACTIVE",
        "has_long_stopout_today": False,
        "daily_active_trades": 0,
    }
    args.update(changes)
    return evaluate_tier2_account(**args)


@pytest.mark.parametrize(
    "changes",
    [
        {"hy_tier": "CAUTION"},
        {"hy_tier": "REDUCE"},
        {"hy_tier": "SYSTEMIC"},
        {"hy_tier": None},
        {"hy_oas_locked": True},
        {"regime": None},
    ],
)
def test_account_gate_closed_matches_symbol_gate(changes: dict[str, Any]) -> None:
    decision = account(**changes)
    assert not decision.allowed
    full = evaluate_tier2_gate(gate_inputs(**changes))
    assert (decision.code, decision.reason) == (full.code, full.reason)
    line = format_tier2_account_line(decision, (), NAV, "B")
    assert line == f"Tier 2：關閉（0%）｜{decision.reason}"


def test_account_line_open() -> None:
    holdings = (holding("A", T2, value=2_000.0),)
    text = "Tier 2：開放 ≤ 5%（已用 2.0%／剩餘 3.0%｜1/2 檔）"
    args = (account(), holdings, NAV, "B")
    assert format_tier2_account_line(*args) == text


@pytest.mark.parametrize(
    "holdings,nav,expected",
    [
        (None, NAV, "持倉讀取失敗"),
        ((), None, "NAV 缺失"),
        ((), math.nan, "NAV 缺失"),
        ((holding("A", value=None),), NAV, "市值缺失"),
        ((holding("A", T2, value=5_000.0),), NAV, "名目額度已用罄"),
        ((holding("A", value=45_000.0),), NAV, "超過 40% 上限"),
        (tuple(holding(s) for s in "ABCDEFGH"), NAV, "8/8"),
        ((holding("A", T2), holding("B", T2)), NAV, "2/2"),
        ((holding("A", T2, open_risk=None),), NAV, "風險缺值"),
        ((holding("A", T2, open_risk=450.0),), NAV, "風險額度已用罄"),
        ((holding("A", T2, open_risk=900.0),), NAV, "風險額度已用罄"),
    ],
    ids=[
        "holdings",
        "nav-none",
        "nav-nan",
        "value",
        "budget",
        "legacy-mv",
        "slots",
        "tier2",
        "risk-none",
        "risk-zero",
        "risk-over",
    ],
)
def test_account_line_closed(
    holdings: Optional[tuple[StockHolding, ...]],
    nav: Optional[float],
    expected: str,
) -> None:
    line = format_tier2_account_line(account(), holdings, nav, "B")
    assert line.startswith("Tier 2：關閉（0%）｜")
    assert expected in line


def test_stop_min_width() -> None:
    assert compute_tier2_stop(100.0, 2.0, 99.5) == pytest.approx(99.5)
    assert compute_tier2_stop(100.0, 2.0, 99.5, min_width_pct=2.0) == 98.0
    assert compute_tier2_stop(100.0, 2.0, 90.0, min_width_pct=2.0) == 97.0
    assert compute_tier2_stop(
        100.0, 2.0, 99.5, ch1_stop=99.0, min_width_pct=2.0
    ) == pytest.approx(99.0)
    for bad in (math.nan, True, 0.0, -1.0, 9.0):
        assert compute_tier2_stop(100.0, 2.0, 99.5, min_width_pct=bad) is None


def _unfilled_add_on(symbol: str, tier: PositionTier) -> StockHolding:
    """過期或未成交的加碼卡：股數、浮盈 R 皆未知。"""
    return StockHolding(
        symbol, tier, None, 1_000.0, open_risk=50.0, pending_add_on=True
    )


def test_upgrade_ignores_unfilled_add_on_card() -> None:
    held = holding("UP", T2, unrealized_r=1.5)
    holdings = (held, _unfilled_add_on("UP", T2))
    assert evaluate_tier2_upgrade(upgrade_inputs(holdings=holdings)).allowed
    only = (_unfilled_add_on("UP", T2),)
    decision = evaluate_tier2_upgrade(upgrade_inputs(holdings=only))
    assert decision.code == "BLOCK_NOT_TIER2"
    # 仍計入名目與風險額度
    assert tier2_remaining_budget(holdings, NAV, "A") == pytest.approx(3_500.0)
    assert tier2_remaining_risk(holdings, NAV) == pytest.approx(350.0)


def test_weakest_ranking_ignores_unfilled_add_on_card() -> None:
    holdings = (holding("LOW", unrealized_r=-0.5), holding("HIGH", unrealized_r=1.0))
    with_add_on = (*holdings, _unfilled_add_on("HIGH", T1))
    assert rank_weakest_tier1(with_add_on) == ("LOW", "HIGH")
    assert rank_weakest_tier1((_unfilled_add_on("GONE", T1),)) == ()
