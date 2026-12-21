"""F4／F5 整合單元測試：體制 A 核心泊車、+2x 槓桿加速、投組 Beta 追蹤與 margin_defense 一致性。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.constants import CORE_DEFENSE_ETF_SYMBOLS
from market_analysis.dynamic_rollover.margin_defense import (
    is_core_defense_protected_symbol,
    is_inverse_3x_hedge_allowed_for_asset,
)
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    NET_DELTA_CEILING_PCT,
    PLUS2X_ETF_SYMBOLS,
    PLUS2X_MAX_NAV_PCT,
    PLUS2X_MAX_SWING_TRADING_DAYS,
    PLUS2X_STOP_MARKET_PCT,
    HedgePosition,
    evaluate_plus2x_boost,
    evaluate_plus2x_exit,
    leverage_multiplier,
)
from market_analysis.portfolio import PortfolioStatusOrchestrator
from market_analysis.push_engine.capital_guard import (
    CORE_BASE_INDEX_SYMBOLS,
    SAFETY_RED_LINE_USD,
    available_equity_budget,
    compute_ch4_shares,
    compute_core_parking_plan,
    count_regime_a_slots,
    evaluate_core_rotation,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)
from market_analysis.report_formatter import format_macro_risk_report
from market_analysis.risk_engine import get_macro_risk_metrics
from models.quant import (
    PORTFOLIO_BETA_TARGET_MAX,
    PORTFOLIO_BETA_TARGET_MIN,
    MacroRiskMetrics,
)
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs

NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
FLIP = 10000.0
REGIME_A: RegimeDecision = route_regime(FLIP * 1.02, FLIP, 15.0, 0.9, False)


def _ch4_inputs(**overrides: Any) -> Any:
    return base_ch4_inputs(**overrides)


# ── F4：情境 (c) 核心泊車、輪動與預算校準 ───────────────────────────────
def test_scenario_c_core_parking_protects_13k_red_line() -> None:
    assert SAFETY_RED_LINE_USD == 13_000.0
    assert CORE_BASE_INDEX_SYMBOLS == frozenset({"SPY", "QQQ"})

    plan = compute_core_parking_plan(
        "A",
        spx_buffer_pct=0.5,
        vts_ratio=0.92,
        boxx_value=45_000.0,
        cash=5_000.0,
    )
    assert plan.allowed is True
    assert plan.protected_red_line == pytest.approx(13_000.0)
    assert plan.parkable_amount == pytest.approx(37_000.0)
    assert plan.remaining_cash_buffer == pytest.approx(13_000.0)
    assert plan.assumed_beta == 1.0
    assert set(plan.target_symbols) == {"SPY", "QQQ"}

    # 流動性壓力時紅線高於 $13,000 → 嚴守更高紅線
    stress_plan = compute_core_parking_plan(
        "A",
        spx_buffer_pct=0.5,
        vts_ratio=0.95,
        boxx_value=20_000.0,
        cash=5_000.0,
        red_line=18_000.0,
    )
    assert stress_plan.allowed is True
    assert stress_plan.protected_red_line == pytest.approx(18_000.0)
    assert stress_plan.parkable_amount == pytest.approx(7_000.0)

    # 低於紅線、體制 B／C、VTS > 1.00、或緩衝負值皆禁止轉泊
    assert (
        compute_core_parking_plan(
            "A", spx_buffer_pct=0.5, vts_ratio=0.92, boxx_value=10_000.0, cash=3_000.0
        ).parkable_amount
        == 0.0
    )
    for bad_regime in ("B", "C", "UNKNOWN"):
        r = compute_core_parking_plan(
            bad_regime,
            spx_buffer_pct=1.0,
            vts_ratio=0.90,
            boxx_value=50_000.0,
            cash=5_000.0,
        )
        assert r.allowed is False and r.parkable_amount == 0.0
    assert (
        compute_core_parking_plan(
            "A", spx_buffer_pct=-0.1, vts_ratio=0.90, boxx_value=50_000.0, cash=5_000.0
        ).allowed
        is False
    )
    assert (
        compute_core_parking_plan(
            "A", spx_buffer_pct=0.5, vts_ratio=1.01, boxx_value=50_000.0, cash=5_000.0
        ).allowed
        is False
    )
    assert (
        compute_core_parking_plan(
            "A",
            spx_buffer_pct=float("nan"),
            vts_ratio=0.90,
            boxx_value=50_000.0,
            cash=5_000.0,
        ).allowed
        is False
    )


def test_core_rotation_boxx_to_core_and_back() -> None:
    to_core = evaluate_core_rotation(
        "B",
        "A",
        spx_buffer_pct=0.2,
        vts_ratio=0.94,
        boxx_value=60_000.0,
        cash=3_000.0,
        core_index_value=0.0,
    )
    assert to_core.direction == "BOXX_TO_CORE"
    assert to_core.amount == pytest.approx(50_000.0)
    assert to_core.protected_red_line == pytest.approx(13_000.0)
    assert set(to_core.target_symbols) == {"SPY", "QQQ"}

    to_boxx_b = evaluate_core_rotation(
        "A",
        "B",
        spx_buffer_pct=-0.3,
        vts_ratio=1.05,
        boxx_value=15_000.0,
        cash=2_000.0,
        core_index_value=45_000.0,
    )
    assert to_boxx_b.direction == "CORE_TO_BOXX"
    assert to_boxx_b.amount == pytest.approx(45_000.0)
    assert to_boxx_b.target_symbols == ("BOXX",)

    to_boxx_c = evaluate_core_rotation(
        "A",
        "C",
        spx_buffer_pct=-2.0,
        vts_ratio=1.20,
        boxx_value=13_000.0,
        cash=0.0,
        core_index_value=30_000.0,
    )
    assert to_boxx_c.direction == "CORE_TO_BOXX"
    assert to_boxx_c.amount == pytest.approx(30_000.0)

    # A → B（淺負 Gamma）即使 vts_ratio / spx_buffer_pct / boxx_value / cash 為 None 仍須撤回 BOXX
    to_boxx_missing_vts = evaluate_core_rotation(
        "A",
        "B",
        spx_buffer_pct=None,
        vts_ratio=None,
        boxx_value=None,
        cash=None,
        core_index_value=42_000.0,
    )
    assert to_boxx_missing_vts.direction == "CORE_TO_BOXX"
    assert to_boxx_missing_vts.amount == pytest.approx(42_000.0)
    assert to_boxx_missing_vts.target_symbols == ("BOXX",)

    # 無效輸入 fail-closed
    assert (
        evaluate_core_rotation(
            "B",
            "A",
            spx_buffer_pct=None,
            vts_ratio=0.9,
            boxx_value=50_000.0,
            cash=0.0,
            core_index_value=0.0,
        ).direction
        == "NONE"
    )
    assert (
        evaluate_core_rotation(
            "A",
            "B",
            spx_buffer_pct=None,
            vts_ratio=None,
            boxx_value=None,
            cash=None,
            core_index_value=None,
        ).direction
        == "NONE"
    )


def test_scenario_c_core_spy_qqq_does_not_crowd_out_ch1_or_ch4() -> None:
    # 體制 A 核心 SPY／QQQ 不佔用通道 1 槽位
    assert count_regime_a_slots({"SPY": 100.0, "QQQ": 50.0, "BOXX": 300.0}) == 0
    assert count_regime_a_slots({"SPY": 100.0, "NVDA": 30.0}) == 1

    # 情境 (c)：NAV $100k，核心 SPY/QQQ 佔 $50k（無衛星持倉）
    budget_a = available_equity_budget(
        "A",
        100_000.0,
        50_000.0,
        profile=REGIME_PROFILE_CONSERVATIVE,
        core_index_equity=50_000.0,
    )
    assert budget_a == pytest.approx(60_000.0)
    sizing = compute_ch4_shares(100_000.0, 200.0, 196.0, budget_a)
    assert not sizing.abandoned and sizing.shares == 30

    # 若核心佔 $55k 且另有 $55k 衛星（超出 60% 上限的剩餘空間為 $5k）
    tight_budget = available_equity_budget(
        "A",
        100_000.0,
        110_000.0,
        core_index_equity=55_000.0,
    )
    assert tight_budget == pytest.approx(5_000.0)

    # 體制 B 仍以全額非 BOXX 權益計入（維持 BOXX >= 75% 底線）
    budget_b = available_equity_budget(
        "B", 100_000.0, 22_000.0, core_index_equity=20_000.0
    )
    assert budget_b == pytest.approx(3_000.0)

    # evaluate_channel4 在體制 A 持有核心 SPY/QQQ 時不會被排擠否決
    ev_allowed = evaluate_channel4(
        _ch4_inputs(current_non_boxx_equity=60_000.0, core_index_equity=60_000.0),
        REGIME_A,
        NOW_ET,
    )
    assert ev_allowed.status == "ENTRY"
    assert ev_allowed.target_shares == 30

    # 對照組：若全數 $60k 皆為衛星（core_index_equity=0），則剩餘預算 0 → VETOED
    ev_crowded = evaluate_channel4(
        _ch4_inputs(current_non_boxx_equity=60_000.0, core_index_equity=0.0),
        REGIME_A,
        NOW_ET,
    )
    assert ev_crowded.status == "VETOED"


# ── F5：+2x ETF 加速與 +160% 淨 Delta 天花板 ────────────────────────────
def test_plus2x_boost_rules_and_net_delta_ceiling() -> None:
    assert PLUS2X_ETF_SYMBOLS == frozenset({"QLD", "SSO"})
    assert NET_DELTA_CEILING_PCT == pytest.approx(160.0)
    assert leverage_multiplier("QLD") == pytest.approx(2.0)
    assert leverage_multiplier("SSO") == pytest.approx(2.0)

    base_positions = [HedgePosition("SPY", 100_000.0)]  # +100% 淨 Delta
    # 擴張模式 + 確認體制 A 突破（buffer > 1.0%, VTS <= 1.00）+ <= 30% NAV + <= +160% 淨 Delta + STOP MARKET
    ok = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=30_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.01,
        vts_ratio=1.00,
        has_stop_market=True,
    )
    assert ok.allowed is True
    assert ok.approved_value == pytest.approx(30_000.0)
    assert ok.post_trade_plus2x_pct == pytest.approx(PLUS2X_MAX_NAV_PCT)
    assert ok.post_trade_net_delta_pct == pytest.approx(160.0)
    assert ok.stop_market_pct == pytest.approx(PLUS2X_STOP_MARKET_PCT)
    assert ok.max_hold_trading_days == PLUS2X_MAX_SWING_TRADING_DAYS
    assert ok.margin_used_pct == pytest.approx(0.0)

    # 基準模式禁止（max_allowed_value 亦須為 0）
    cons_rejected = evaluate_plus2x_boost(
        "SSO",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_CONSERVATIVE,
        regime="A",
        spx_buffer_pct=2.0,
        vts_ratio=0.90,
    )
    assert cons_rejected.allowed is False
    assert cons_rejected.max_allowed_value == 0.0

    # spx_buffer <= +1.0% 或 VTS > 1.00 或 非體制 A 禁止（max_allowed_value 皆須為 0）
    low_buf = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.0,
        vts_ratio=0.90,
    )
    assert low_buf.allowed is False and low_buf.max_allowed_value == 0.0

    high_vts = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.5,
        vts_ratio=1.01,
    )
    assert high_vts.allowed is False and high_vts.max_allowed_value == 0.0

    wrong_regime = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="B",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
    )
    assert wrong_regime.allowed is False and wrong_regime.max_allowed_value == 0.0

    # 必須掛載 STOP MARKET（否則 max_allowed_value 亦為 0）
    no_stop = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=base_positions,
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
        has_stop_market=False,
    )
    assert no_stop.allowed is False and no_stop.max_allowed_value == 0.0

    # 總 +2x 配置 > 30% NAV 禁止
    over_cap = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=15_000.0,
        current_plus2x_value=20_000.0,
        positions=[HedgePosition("SPY", 50_000.0)],
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
    )
    assert over_cap.allowed is False and any("30%" in r for r in over_cap.reasons)
    # 超過 +160% 淨 Delta 天花板禁止
    over_delta = evaluate_plus2x_boost(
        "SSO",
        nav=100_000.0,
        target_value=20_000.0,
        current_plus2x_value=0.0,
        positions=[HedgePosition("NVDA", 130_000.0)],
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
    )
    assert over_delta.allowed is False and any("160%" in r for r in over_delta.reasons)
    # 非 +2x 標的禁止
    non_plus2x = evaluate_plus2x_boost(
        "QQQ",
        nav=100_000.0,
        target_value=10_000.0,
        current_plus2x_value=0.0,
        positions=[],
        profile=REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
    )
    assert non_plus2x.allowed is False and non_plus2x.max_allowed_value == 0.0

    # positions 含 NaN／-inf 時必須 fail-closed
    for bad_mv in (float("nan"), float("-inf")):
        bad_pos = evaluate_plus2x_boost(
            "QLD",
            nav=100_000.0,
            target_value=10_000.0,
            current_plus2x_value=0.0,
            positions=[HedgePosition("NVDA", bad_mv)],
            profile=REGIME_PROFILE_AGGRESSIVE,
            regime="A",
            spx_buffer_pct=1.5,
            vts_ratio=0.90,
        )
        assert bad_pos.allowed is False
        assert bad_pos.approved_value == 0.0
        assert bad_pos.max_allowed_value == 0.0


def test_plus2x_exit_triggers() -> None:
    hold = evaluate_plus2x_exit(
        "QLD", holding_trading_days=9, regime="A", spx_buffer_pct=1.2, vts_ratio=0.92
    )
    assert hold.should_exit is False
    assert "STOP MARKET" in hold.stop_market_note

    by_days = evaluate_plus2x_exit(
        "QLD", holding_trading_days=10, regime="A", spx_buffer_pct=1.2, vts_ratio=0.92
    )
    assert by_days.should_exit is True
    assert any("10" in r for r in by_days.reasons)

    by_regime = evaluate_plus2x_exit(
        "SSO", holding_trading_days=2, regime="B", spx_buffer_pct=-0.2, vts_ratio=1.05
    )
    assert by_regime.should_exit is True
    assert len(by_regime.reasons) == 3

    # 非 +2x 標的無條件回傳 False
    assert (
        evaluate_plus2x_exit(
            "SPY",
            holding_trading_days=20,
            regime="C",
            spx_buffer_pct=-5.0,
            vts_ratio=1.5,
        ).should_exit
        is False
    )


# ── F5：投組 Beta (1.05x–1.15x) 與報告呈現 ──────────────────────────────
def test_portfolio_beta_metrics_and_formatter_and_stock_fallback() -> None:
    assert PORTFOLIO_BETA_TARGET_MIN == pytest.approx(1.05)
    assert PORTFOLIO_BETA_TARGET_MAX == pytest.approx(1.15)

    # 淨曝險 $110,000 / 總資金 $100,000 → portfolio_beta = 1.10
    metrics = get_macro_risk_metrics(
        total_beta_delta=220.0,
        total_theta=5.0,
        total_margin_used=0.0,
        total_gamma=0.1,
        user_capital=100_000.0,
        spy_price=500.0,
    )
    assert isinstance(metrics, MacroRiskMetrics)
    assert metrics.portfolio_beta == pytest.approx(1.10)

    rendered = "".join(format_macro_risk_report(metrics, 500.0))
    assert "【宏觀風險與資金水位報告】" in rendered
    assert "淨 SPY Delta 曝險" in rendered
    assert "整體投組 Beta" in rendered
    assert "`1.10x`（目標區間 1.05x–1.15x）" in rendered


@pytest.mark.asyncio
async def test_portfolio_orchestrator_cash_equiv_zero_beta_and_plus2x_fallback() -> (
    None
):
    orch = PortfolioStatusOrchestrator(user_capital=100_000.0)
    orch.spy_hist = pd.DataFrame()
    empty_hist = pd.DataFrame()
    with (
        patch(
            "market_analysis.portfolio.market_data_service.get_quote",
            AsyncMock(return_value={"c": 100.0}),
        ),
        patch(
            "market_analysis.portfolio.market_data_service.get_dividend_yield_strict",
            AsyncMock(return_value=0.0),
        ),
    ):
        sgov_info = await orch._get_stock_info("SGOV", empty_hist)
        qld_info = await orch._get_stock_info("QLD", empty_hist)
        sso_info = await orch._get_stock_info("SSO", empty_hist)

    assert sgov_info is not None and sgov_info["beta"] == pytest.approx(0.0)
    assert qld_info is not None and qld_info["beta"] == pytest.approx(2.0)
    assert sso_info is not None and sso_info["beta"] == pytest.approx(2.0)


# ── F5：margin_defense.py 一致性稽核 ───────────────────────────────────
@pytest.mark.asyncio
async def test_margin_defense_protects_spy_qqq_and_flags_plus2x_and_keeps_ch4_ban() -> (
    None
):
    assert "SPY" in CORE_DEFENSE_ETF_SYMBOLS and "QQQ" in CORE_DEFENSE_ETF_SYMBOLS
    assert (
        "QLD" not in CORE_DEFENSE_ETF_SYMBOLS and "SSO" not in CORE_DEFENSE_ETF_SYMBOLS
    )
    assert is_core_defense_protected_symbol("SPY") is True
    assert is_core_defense_protected_symbol("QQQ") is True
    assert is_core_defense_protected_symbol("QLD") is False
    assert is_core_defense_protected_symbol("SSO") is False

    # CH4 與零股 -3x 禁令不變
    assert (
        is_inverse_3x_hedge_allowed_for_asset({"channel": "CH4", "quantity": 200})
        is False
    )
    assert is_inverse_3x_hedge_allowed_for_asset({"quantity": 50}) is False
    assert is_inverse_3x_hedge_allowed_for_asset({"quantity": 100}) is True

    engine = DynamicRolloverEngine()
    engine._evaluate_structural_no_edge = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]
    engine._resolve_active_order_defense = MagicMock(return_value=(0.0, None))  # type: ignore[method-assign]
    engine._net_against_existing_order = MagicMock(return_value=(1.0, ""))  # type: ignore[method-assign]

    portfolio = [
        {
            "symbol": "SPY",
            "asset_class": "SATELLITE",  # 即便誤標仍受 CORE_DEFENSE_ETF_SYMBOLS 保護
            "quantity": 100.0,
            "spot_price": 500.0,
            "current_value": 50_000.0,
        },
        {
            "symbol": "QLD",
            "asset_class": "CORE",  # 即便誤標為 CORE，+2x 仍視同衛星受結構防禦檢核
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        },
    ]
    orders = [
        {
            "symbol": "NVDA",
            "side": "BUY",
            "validity": "GTC",
            "limit_price": 100.0,
            "quantity": 100.0,
        }
    ]

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            AsyncMock(return_value="SHORT_GAMMA_CRITICAL"),
        ),
        patch("database.orders.get_user_active_orders", return_value=orders),
        patch(
            "market_analysis.dynamic_rollover.get_full_user_context",
            return_value=MagicMock(cash_reserve=1_000.0, load_failed=False),
        ),
    ):
        instructions = await engine.evaluate_margin_defense(1, portfolio)

    symbols = [ins["symbol"] for ins in instructions]
    assert "SPY" not in symbols
    assert "QLD" in symbols
    assert instructions[0]["target_core"] == "CASH"
    assert not math.isnan(float(instructions[0]["sell_ratio"]))
