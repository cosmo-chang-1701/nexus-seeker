"""推播引擎出場／避險／CC 規則單元測試。"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from market_analysis.dynamic_rollover import regime_hedge_sizing as rhs
from market_analysis.push_engine import exits_hedge_cc as mod
from market_analysis.push_engine.card_payload import build_p0_card
from market_analysis.push_engine.common import ExitDecision
from market_analysis.push_engine.exits_hedge_cc import (
    CC_STOP_RESTORE_WARNING,
    BoxxSweep,
    HoldingView,
    compute_boxx_sweep,
    dispatch_regime_c,
    evaluate_cc_close,
    evaluate_cc_sell,
    evaluate_minus3x_liquidation,
)

FLIP = 500.0
NAN = float("nan")
INF = float("inf")


def _spot(buffer_pct: float) -> float:
    return FLIP * (1.0 + buffer_pct / 100.0)


def _liq(
    *,
    symbol: str = "SPXU",
    days: float | None = 1,
    vts: float | None = 1.2,
    buffer_pct: float | None = -5.0,
    momentum: float | None = -1.0,
) -> ExitDecision:
    spot = None if buffer_pct is None else _spot(buffer_pct)
    return evaluate_minus3x_liquidation(symbol, days, vts, spot, FLIP, momentum)


# ── −3x 清倉 ─────────────────────────────────────────────────────────
def test_liquidation_baseline_holds() -> None:
    d = _liq()
    assert not d.should_act and d.action == "HOLD" and not d.schedule_next_day
    assert d.priority == "NONE"


def test_non_minus3x_symbol_not_applicable() -> None:
    d = _liq(symbol="PSQ", buffer_pct=0.0, momentum=5.0)
    assert not d.should_act and d.reasons == ()


def test_buffer_boundary_exact_triggers() -> None:
    d = _liq(buffer_pct=-1.0)
    assert d.should_act and d.priority == "P0" and d.action == "LIQUIDATE_MINUS3X"
    assert d.schedule_next_day
    assert len(d.reasons) == 1 and "緩衝" in d.reasons[0]
    assert any(
        "09:55 ET（冬令 22:55／夏令 21:55 UTC+8）" in n
        and "10:00 ET（冬令 23:00／夏令 22:00 UTC+8）" in n
        for n in d.notes
    )


def test_buffer_just_above_and_below() -> None:
    assert _liq(buffer_pct=-0.99).should_act
    assert not _liq(buffer_pct=-1.01).should_act


def test_vts_boundary() -> None:
    assert not _liq(vts=1.0).should_act
    d = _liq(vts=0.99)
    assert d.should_act and "VTS" in d.reasons[0] and len(d.reasons) == 1


def test_sqz_boundary() -> None:
    assert not _liq(momentum=0.0).should_act
    assert not _liq(momentum=-0.0001).should_act
    d = _liq(momentum=0.0001)
    assert d.should_act and "SQZ" in d.reasons[0] and len(d.reasons) == 1


def test_sqz_uses_mapped_underlying() -> None:
    assert "SOXX" in _liq(symbol="SOXS", momentum=1.0).reasons[0]
    assert "QQQ" in _liq(symbol="SQQQ", momentum=1.0).reasons[0]
    assert "SPY" in _liq(symbol="spxu", momentum=1.0).reasons[0]


def test_ten_day_boundary() -> None:
    assert not _liq(days=9).should_act
    d = _liq(days=10)
    assert d.should_act and len(d.reasons) == 1 and "10" in d.reasons[0]


def test_calls_existing_exit_evaluator() -> None:
    fake = rhs.Minus3xExitDecision("SPXU", True, ("既有規則命中",), True)
    with patch.object(mod, "evaluate_minus3x_exit", return_value=fake) as m:
        d = _liq()
    m.assert_called_once()
    assert d.should_act and d.reasons == ("既有規則命中",)


def test_multiple_reasons_accumulate() -> None:
    d = _liq(days=10, vts=0.9, buffer_pct=0.5, momentum=1.0)
    assert d.should_act and len(d.reasons) == 5


@pytest.mark.parametrize("bad", [None, NAN, INF, -INF])
def test_liquidation_bad_momentum_fail_closed(bad: float | None) -> None:
    d = _liq(momentum=bad)
    assert not d.should_act
    assert any("動能" in n for n in d.notes)


@pytest.mark.parametrize("flip", [None, NAN, INF, 0.0, -1.0])
def test_liquidation_bad_flip_no_crash(flip: float | None) -> None:
    d = evaluate_minus3x_liquidation("SQQQ", 1, 1.2, 490.0, flip, -1.0)
    assert not d.should_act
    assert any("緩衝" in n for n in d.notes)


def test_liquidation_bad_days_and_vts_notes() -> None:
    d = evaluate_minus3x_liquidation("SQQQ", -3, NAN, _spot(-5.0), FLIP, -1.0)
    assert not d.should_act
    assert any("交易日" in n for n in d.notes) and any("VTS" in n for n in d.notes)
    d2 = evaluate_minus3x_liquidation("SQQQ", None, None, None, None, None)
    assert not d2.should_act


# ── 體制 C 分派 ──────────────────────────────────────────────────────
def _h(sym: str, shares: float, cc: bool | None = False) -> HoldingView:
    return HoldingView(sym, shares, shares * 100.0, cc)


@pytest.mark.parametrize(
    "holdings",
    [[], [_h("A", 50)], [_h("A", 300, True)], [_h("A", 300), _h("B", 10)]],
)
def test_stopout_never_allows_minus3x(holdings: list[HoldingView]) -> None:
    d = dispatch_regime_c(holdings, True)
    assert d.branch == "BLOCKED_STOPOUT" and not d.minus3x_allowed


@pytest.mark.parametrize("flag", [None, 1, "False", 0, True, ""])
@pytest.mark.parametrize("holdings", [[], [_h("A", 300)], [_h("A", 5)]])
def test_stopout_flag_not_explicit_false_blocks(
    holdings: list[HoldingView], flag: object
) -> None:
    d = dispatch_regime_c(holdings, flag)
    assert d.branch == "BLOCKED_STOPOUT"
    assert not d.minus3x_allowed and d.minus3x_band_pct is None
    assert d.red_line is None
    assert "−3x" in d.lines[0] and any("BOXX" in line for line in d.lines)


@pytest.mark.parametrize("flag", [True, None])
@pytest.mark.parametrize(
    "holdings",
    [
        [_h("A", 300, True)],
        [_h("A", 300, None)],
        [HoldingView("A", NAN, 0.0, True)],
    ],
)
def test_stopout_branch_keeps_cc_red_line(
    holdings: list[HoldingView], flag: object
) -> None:
    d = dispatch_regime_c(holdings, flag)
    assert d.branch == "BLOCKED_STOPOUT" and not d.minus3x_allowed
    assert d.red_line is not None and "Covered Call" in d.red_line


@pytest.mark.parametrize("flag", [True, None])
@pytest.mark.parametrize("holdings", [[_h("A", 50, True)], [_h("A", 300, False)]])
def test_stopout_branch_no_red_line_when_not_needed(
    holdings: list[HoldingView], flag: object
) -> None:
    assert dispatch_regime_c(holdings, flag).red_line is None


def test_np_types_for_dte_and_floats() -> None:
    np = pytest.importorskip("numpy")
    d = evaluate_cc_close("NVDA", np.float32(10.0), np.int64(14), np.float64(500.0))
    assert d.should_act and len(d.reasons) == 1 and "DTE" in d.reasons[0]
    assert not evaluate_cc_close("NVDA", 10.0, np.int64(15), 500.0).should_act


def test_odd_lot_only() -> None:
    d = dispatch_regime_c([_h("A", 99), _h("B", 1)], False)
    assert d.branch == "ODD_LOT_ONLY" and not d.minus3x_allowed
    assert "零股" in d.lines[0] and "追空" in d.lines[0]


def test_odd_lot_vs_core_boundary() -> None:
    assert dispatch_regime_c([_h("A", 99)], False).branch == "ODD_LOT_ONLY"
    assert dispatch_regime_c([_h("A", 100)], False).branch == "CORE_HEDGE"


def test_core_hedge_has_no_minus3x() -> None:
    d = dispatch_regime_c([_h("A", 100), _h("B", 5)], False)
    assert d.branch == "CORE_HEDGE" and not d.minus3x_allowed
    assert d.minus3x_band_pct is None
    assert "BOXX 至少 30%" in d.lines[0]
    assert any("Protective Put" in line for line in d.lines)
    assert d.red_line is None


@pytest.mark.parametrize(
    "holdings,stopout,branch",
    [
        ([], False, "NO_LONG"),
        ([_h("A", 50)], False, "ODD_LOT_ONLY"),
        ([_h("A", 300)], False, "CORE_HEDGE"),
        ([_h("A", 300), _h("B", NAN)], False, "CORE_HEDGE"),
        ([_h("A", NAN)], False, "ODD_LOT_ONLY"),
        ([_h("A", 300)], True, "BLOCKED_STOPOUT"),
        ([], None, "BLOCKED_STOPOUT"),
    ],
)
def test_every_branch_has_no_minus3x_and_keeps_exit_line(
    holdings: list[HoldingView], stopout: object, branch: str
) -> None:
    d = dispatch_regime_c(holdings, stopout)
    assert d.branch == branch
    assert not d.minus3x_allowed and d.minus3x_band_pct is None
    assert d.lines[-1] == (
        "若仍持有 SQQQ／SPXU／SOXS，不得加碼，依既有 −3x 出場規則處理"
        "（最長 10 個交易日）"
    )
    body = "".join(d.lines[:-1])
    assert "NAV" not in body and "SQQQ" not in body and "SOXS" not in body


def test_core_cc_red_line() -> None:
    d = dispatch_regime_c([_h("A", 200, True)], False)
    assert d.red_line is not None and "Covered Call" in d.red_line
    assert "買回" in d.red_line


def test_red_line_only_for_core_holdings() -> None:
    d = dispatch_regime_c([_h("A", 200, False), _h("B", 50, True)], False)
    assert d.red_line is None


def test_no_long() -> None:
    d = dispatch_regime_c([], False)
    assert d.branch == "NO_LONG" and not d.minus3x_allowed
    assert d.minus3x_band_pct is None
    assert "無多頭持股" in d.lines[0] and "BOXX" in d.lines[1]


def test_float_shares_are_real_holdings() -> None:
    d = dispatch_regime_c([_h("A", 300.0, True)], False)
    assert d.branch == "CORE_HEDGE" and not d.minus3x_allowed
    assert d.red_line is not None
    assert dispatch_regime_c([_h("A", 99.0)], False).branch == "ODD_LOT_ONLY"
    assert dispatch_regime_c([_h("A", 100.0)], False).branch == "CORE_HEDGE"


@pytest.mark.parametrize("bad", [NAN, INF, -INF, -5.0, 100.5, -1])
def test_invalid_shares_never_allow_minus3x(bad: float) -> None:
    only_bad = dispatch_regime_c([_h("A", bad)], False)
    assert only_bad.branch == "ODD_LOT_ONLY" and not only_bad.minus3x_allowed
    assert any("資料未知" in ln for ln in only_bad.lines)
    mixed = dispatch_regime_c([_h("A", bad), _h("B", 300)], False)
    assert mixed.branch == "CORE_HEDGE" and not mixed.minus3x_allowed
    assert mixed.minus3x_band_pct is None
    assert any("資料無效" in ln for ln in mixed.lines)


def test_explicit_zero_shares_is_flat() -> None:
    d = dispatch_regime_c([_h("A", 0), _h("B", 0.0, True)], False)
    assert d.branch == "NO_LONG" and not d.minus3x_allowed


def test_unknown_cc_state_shows_red_line() -> None:
    d = dispatch_regime_c([_h("A", 200, None)], False)
    assert d.red_line is not None
    assert dispatch_regime_c([_h("A", 200, False)], False).red_line is None


def test_liquidation_nonpositive_vts_not_triggering() -> None:
    for vts in (0.0, -0.5, NAN, INF):
        d = _liq(vts=vts)
        assert not d.should_act, vts
        assert any("VTS" in n for n in d.notes)


def test_liquidation_bad_days_values() -> None:
    for days in (INF, -1, 9.5, 10.5, NAN):
        d = evaluate_minus3x_liquidation("SQQQ", days, 1.2, _spot(-5.0), FLIP, -1.0)
        assert not d.should_act, days
        assert any("交易日" in n for n in d.notes), days


def test_liquidation_passes_cleaned_inputs_to_base() -> None:
    fake = rhs.Minus3xExitDecision("SQQQ", False, (), False)
    with patch.object(mod, "evaluate_minus3x_exit", return_value=fake) as m:
        evaluate_minus3x_liquidation("SQQQ", 10.5, -0.5, _spot(-5.0), FLIP, -1.0)
        assert m.call_args.args[1] is None and m.call_args.args[2] is None
        evaluate_minus3x_liquidation("SQQQ", 7.0, 1.2, _spot(-5.0), FLIP, -1.0)
        assert m.call_args.args[1] == 7 and m.call_args.args[2] == 1.2
        evaluate_minus3x_liquidation("SQQQ", 3, 1.2, NAN, INF, -1.0)
        assert m.call_args.args[3] is None and m.call_args.args[4] is None


def test_np_int64_shares_accepted() -> None:
    np = pytest.importorskip("numpy")
    d = dispatch_regime_c([_h("A", np.int64(300), True)], False)
    assert d.branch == "CORE_HEDGE" and not d.minus3x_allowed
    assert d.red_line is not None
    assert dispatch_regime_c([_h("A", np.float64(50.0))], False).branch == (
        "ODD_LOT_ONLY"
    )


def test_unknown_shares_cc_red_line_case_a() -> None:
    d = dispatch_regime_c([HoldingView("A", NAN, 0.0, True)], False)
    assert d.branch == "ODD_LOT_ONLY" and d.red_line is not None
    assert "清倉零股" not in d.lines[0] and "核對持股" in d.lines[0]


def test_unknown_shares_cc_red_line_case_b() -> None:
    d = dispatch_regime_c(
        [_h("A", 300, False), HoldingView("B", NAN, 0.0, True)], False
    )
    assert d.branch == "CORE_HEDGE" and d.red_line is not None
    assert not d.minus3x_allowed


def test_unknown_shares_without_cc_no_red_line() -> None:
    d = dispatch_regime_c([HoldingView("A", NAN, 0.0, False)], False)
    assert d.red_line is None
    d2 = dispatch_regime_c([_h("A", 300, False), _h("B", NAN, False)], False)
    assert d2.red_line is None


# ── CC 賣出 ──────────────────────────────────────────────────────────
WALL = 200.0


def _sell(
    *,
    unlock: bool = True,
    shares: int = 100,
    spot: float | None = 199.0,
    wall: float | None = WALL,
) -> ExitDecision:
    return evaluate_cc_sell("NVDA", unlock, shares, spot, wall)


def test_cc_sell_happy_path() -> None:
    d = _sell()
    assert d.should_act and d.action == "CC_SELL" and d.priority == "P1"
    assert d.red_line is not None and "STOP MARKET" in d.red_line
    assert "一券一用" in d.red_line


def test_cc_sell_not_unlocked() -> None:
    assert not _sell(unlock=False).should_act


def test_cc_sell_shares_boundary() -> None:
    assert _sell(shares=100).should_act
    assert not _sell(shares=99).should_act


def test_cc_sell_proximity_boundary() -> None:
    assert _sell(spot=WALL * 0.985).should_act  # 恰好 1.5%
    assert not _sell(spot=WALL * 0.9849).should_act  # 剛好超出
    assert _sell(spot=WALL).should_act  # 恰在牆上
    assert not _sell(spot=WALL * 1.0001).should_act  # 已站上牆


@pytest.mark.parametrize("bad", [None, NAN, INF, -INF, 0.0, -5.0])
def test_cc_sell_bad_prices_fail_closed(bad: float | None) -> None:
    assert not _sell(spot=bad).should_act
    assert not _sell(wall=bad).should_act


# ── CC 平倉 ──────────────────────────────────────────────────────────
def _close(
    *,
    profit: float | None = 10.0,
    dte: int | None = 30,
    hours: float | None = 200.0,
) -> ExitDecision:
    return evaluate_cc_close("NVDA", profit, dte, hours)


def test_cc_close_baseline_holds() -> None:
    assert not _close().should_act


def test_cc_close_profit_boundary() -> None:
    d = _close(profit=50.0)
    assert d.should_act and d.action == "CC_CLOSE" and d.priority == "P0"
    assert len(d.reasons) == 1 and "獲利" in d.reasons[0]
    assert "嚴禁 Roll Down 凹單" in d.notes
    assert not _close(profit=49.99).should_act
    assert not _close(profit=-80.0).should_act


def test_cc_close_dte_14_15_boundary() -> None:
    d = _close(dte=14)
    assert d.should_act and len(d.reasons) == 1 and "DTE" in d.reasons[0]
    assert not _close(dte=15).should_act
    assert _close(dte=0).should_act


def test_cc_close_earnings_boundary() -> None:
    d = _close(hours=48.0)
    assert d.should_act and len(d.reasons) == 1 and "財報" in d.reasons[0]
    assert not _close(hours=48.01).should_act
    assert _close(hours=0.0).should_act
    assert not _close(hours=-5.0).should_act  # 財報已過


def test_cc_close_multiple_reasons() -> None:
    assert len(_close(profit=60.0, dte=5, hours=10.0).reasons) == 3


@pytest.mark.parametrize("bad", [None, NAN, INF, -INF])
def test_cc_close_bad_floats_not_triggering(bad: float | None) -> None:
    d = _close(profit=bad, hours=bad)
    assert not d.should_act
    assert len(d.notes) == 2


def test_cc_close_bad_dte() -> None:
    for bad in (None, -1):
        d = _close(dte=bad)
        assert not d.should_act
        assert any("DTE" in n for n in d.notes)


# ── BOXX 歸倉 ────────────────────────────────────────────────────────
def test_boxx_exact_threshold() -> None:
    s = compute_boxx_sweep(1500.0, 1000.0, 100.0)
    assert s == BoxxSweep(excess_cash=500.0, shares=5, limit_price=100.0)


def test_boxx_just_below_threshold() -> None:
    assert compute_boxx_sweep(1499.99, 1000.0, 100.0) is None
    assert compute_boxx_sweep(499.99, 0.0, 10.0) is None


def test_boxx_float_noise_at_threshold() -> None:
    s = compute_boxx_sweep(1500.1, 1000.1, 100.0)
    assert s is not None and s.shares == 5


def test_boxx_price_exceeds_excess() -> None:
    assert compute_boxx_sweep(2000.0, 1000.0, 1000.01, min_excess=500.0) is None
    s = compute_boxx_sweep(2000.0, 1000.0, 1000.0, min_excess=500.0)
    assert s is not None and s.shares == 1


def test_boxx_floor_shares() -> None:
    s = compute_boxx_sweep(1999.0, 1000.0, 110.0)
    assert s is not None and s.shares == 9 and s.excess_cash == 999.0


def test_boxx_custom_min_excess() -> None:
    assert compute_boxx_sweep(1200.0, 1000.0, 100.0, min_excess=200.0) is not None
    assert compute_boxx_sweep(1199.99, 1000.0, 100.0, min_excess=200.0) is None


def test_boxx_negative_excess() -> None:
    assert compute_boxx_sweep(500.0, 1000.0, 100.0) is None


@pytest.mark.parametrize("bad", [None, NAN, INF, -INF, -1.0])
def test_boxx_bad_inputs_fail_closed(bad: float | None) -> None:
    assert compute_boxx_sweep(bad, 0.0, 100.0) is None
    assert compute_boxx_sweep(5000.0, bad, 100.0) is None
    assert compute_boxx_sweep(5000.0, 0.0, bad) is None


def test_boxx_bad_price_zero_and_min_excess() -> None:
    assert compute_boxx_sweep(5000.0, 0.0, 0.0) is None
    assert compute_boxx_sweep(5000.0, 0.0, 100.0, min_excess=NAN) is None
    assert compute_boxx_sweep(5000.0, 0.0, 100.0, min_excess=-1.0) is None


def test_cc_close_carries_stop_restore_warning() -> None:
    assert evaluate_cc_close("NVDA", 49.9, 30, None).action == "HOLD"
    decision = evaluate_cc_close("NVDA", 50.0, 30, None)
    assert decision.action == "CC_CLOSE" and decision.priority == "P0"
    assert decision.red_line == CC_STOP_RESTORE_WARNING
    assert CC_STOP_RESTORE_WARNING == (
        "平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單"
    )
    card = build_p0_card(decision, datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc))
    assert card.red_line == CC_STOP_RESTORE_WARNING


def test_dispatch_regime_c_channel4_excluded_from_core_minus3x_and_cc_red_line() -> (
    None
):
    ch4 = HoldingView(
        "NVDA",
        200,
        20_000.0,
        True,
        channel="CH4",
        allow_covered_call=False,
        allow_inverse_3x=False,
    )
    d = dispatch_regime_c([ch4], False)
    assert d.branch == "ODD_LOT_ONLY"
    assert not d.minus3x_allowed
    assert d.red_line is None
    assert "通道 4 零股（NVDA）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）" in d.lines

    # 僅設定 allow_inverse_3x=False 同樣視為通道 4 禁對沖
    banned = HoldingView("AAPL", 150, 15_000.0, None, allow_inverse_3x=False)
    d_ban = dispatch_regime_c([banned], False)
    assert d_ban.branch == "ODD_LOT_ONLY"
    assert not d_ban.minus3x_allowed
    assert d_ban.red_line is None
    assert "通道 4 零股（AAPL）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）" in d_ban.lines

    # 混合正常核心倉：Ch4 不會觸發 CC 紅字，且附帶 Ch4 清倉指示
    core = HoldingView("MSFT", 200, 40_000.0, False, channel="CH1")
    d_mix = dispatch_regime_c([ch4, core], False)
    assert d_mix.branch == "CORE_HEDGE"
    assert not d_mix.minus3x_allowed
    assert d_mix.red_line is None
    assert "通道 4 零股（NVDA）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）" in d_mix.lines

    # 停損日封鎖分支同樣附帶 Ch4 清倉指示且不觸發 CC 紅字
    d_stop = dispatch_regime_c([ch4], True)
    assert d_stop.branch == "BLOCKED_STOPOUT"
    assert not d_stop.minus3x_allowed
    assert d_stop.red_line is None
    assert "通道 4 零股（NVDA）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）" in d_stop.lines

    # 非 CH4 核心倉但明確 allow_covered_call=False 時亦不誤觸發 CC 紅字
    no_cc_core = HoldingView(
        "MSFT", 200, 40_000.0, True, channel="CH1", allow_covered_call=False
    )
    d_no_cc = dispatch_regime_c([no_cc_core], False)
    assert d_no_cc.branch == "CORE_HEDGE"
    assert d_no_cc.red_line is None


def test_evaluate_cc_sell_rejects_channel4_and_allow_covered_call_false() -> None:
    d_ch4 = evaluate_cc_sell("NVDA", True, 200, 199.0, WALL, channel="CH4")
    assert not d_ch4.should_act
    assert d_ch4.action == "HOLD"
    assert d_ch4.reasons == ("通道 4 零股嚴禁賣出 Covered Call",)

    d_flag = evaluate_cc_sell("NVDA", True, 200, 199.0, WALL, allow_covered_call=False)
    assert not d_flag.should_act
    assert d_flag.action == "HOLD"
    assert d_flag.reasons == ("通道 4 零股嚴禁賣出 Covered Call",)

    # 既有呼叫（未帶關鍵字參數）維持相容
    assert evaluate_cc_sell("NVDA", True, 100, 199.0, WALL).should_act
