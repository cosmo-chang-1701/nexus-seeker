"""兩級體制避險核心規則升級整合與邊界單元測試。"""

from datetime import date
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.terminal.trades import add_trade_impl, classify_option_trade_category
from market_analysis import index_microstructure as im
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover import regime_hedge_sizing as rhs
from market_analysis.dynamic_rollover.advisory_mode import is_advisory_asset
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CORE_HEDGE_MIN_SHARES,
    HedgePosition,
    build_shallow_negative_gamma_plan,
    build_tier1_plan,
    build_tier2_plan,
    classify_hedge_etf,
    evaluate_minus3x_exit,
    is_shallow_negative_gamma,
    minus3x_activation_block_reason,
)
from market_analysis.dynamic_rollover.regime_hedge_timing import MacroFreezeStatus

TODAY = date(2026, 11, 16)
PRICES: dict[str, float] = {
    "PSQ": 30.0,
    "SH": 35.0,
    "SQQQ": 10.0,
    "SPXU": 15.0,
    "SOXS": 20.0,
}


# ---------------------------------------------------------------------------
# 1. 三重硬鎖與淺負 Gamma（0% ～ -1.0%）
# ---------------------------------------------------------------------------
def test_triple_lock_strict_1pct_flip_breach_and_shallow_zone() -> None:
    # 剛好 -1.0% 破位：仍屬淺負 Gamma，紅線封鎖、triple lock 為 False
    assert im.classify_gamma_flip_zone(99.0, 100.0) == "SHALLOW_NEGATIVE_GAMMA"
    assert is_shallow_negative_gamma(99.0, 100.0) is True
    assert im.is_deep_breakdown_triple_lock(22.0, 1.01, 99.0, 100.0) is False
    block = minus3x_activation_block_reason(
        vix=22.0, vts_ratio=1.01, spy_spot=99.0, gamma_flip=100.0
    )
    assert block is not None and "淺負 Gamma" in block

    # 嚴格超過 1.0%（98.99 vs 100.0）：進入深層破位且通過三重硬鎖
    assert im.classify_gamma_flip_zone(98.99, 100.0) == "DEEP_BREAKDOWN"
    assert is_shallow_negative_gamma(98.99, 100.0) is False
    assert im.is_deep_breakdown_triple_lock(22.0, 1.01, 98.99, 100.0) is True
    assert (
        minus3x_activation_block_reason(
            vix=22.0, vts_ratio=1.01, spy_spot=98.99, gamma_flip=100.0
        )
        is None
    )


def test_tier1_supports_psq_and_sh_and_rejects_minus3x() -> None:
    pos = [
        HedgePosition("SPY", 40_000.0, shares=100.0),
        HedgePosition("BOXX", 60_000.0),
    ]
    plan = build_tier1_plan(
        pos,
        100_000.0,
        ["SPY"],
        60_000.0,
        PRICES,
        inverse_symbol="SH",
        shallow_negative_gamma=True,
    )
    assert plan.mode == "SHALLOW_NEG_GAMMA"
    assert [leg.symbol for leg in plan.legs] == ["SH"]
    assert plan.legs[0].stop_pct == pytest.approx(3.5)
    assert plan.minus3x_frozen_reason is not None

    with pytest.raises(ValueError):
        build_tier1_plan(
            pos, 100_000.0, ["SPY"], 60_000.0, PRICES, inverse_symbol="SQQQ"
        )


def test_shallow_negative_gamma_plan_never_emits_minus3x() -> None:
    pos = [
        HedgePosition("NVDA", 30_000.0, shares=200.0),
        HedgePosition("SPY", 50_000.0, shares=100.0),
        HedgePosition("BOXX", 20_000.0),
    ]
    plan = build_shallow_negative_gamma_plan(
        pos,
        100_000.0,
        liquidate_symbols=["NVDA"],
        broken_symbols=["SPY"],
        cash_equivalent_value=20_000.0,
        prices=PRICES,
        tier=2,
        inverse_symbol="SH",
    )
    assert plan.mode == "SHALLOW_NEG_GAMMA"
    assert all(leg.symbol not in rhs.MINUS3X_ETF_SYMBOLS for leg in plan.legs)
    assert [leg.symbol for leg in plan.legs] == ["SH"]
    assert plan.boxx_target_value > 0.0
    assert plan.liquidate_symbols == ("NVDA",)


# ---------------------------------------------------------------------------
# 2. 零股（< 100 股）排除與 >= 100 股核心部位順位
# ---------------------------------------------------------------------------
def test_odd_lot_holdings_never_trigger_extra_minus3x_orders() -> None:
    assert CORE_HEDGE_MIN_SHARES == 100
    # 全部留存多頭皆不足 100 股 → 不得加開 -3x，資金泊入 BOXX
    all_odd = [
        HedgePosition("NVDA", 40_000.0, shares=50.0),
        HedgePosition("MSFT", 40_000.0, shares=80.0),
        HedgePosition("BOXX", 20_000.0),
    ]
    plan_all_odd = build_tier2_plan(all_odd, 100_000.0, [], 20_000.0, PRICES, {}, TODAY)
    assert plan_all_odd.mode == "HEDGE"
    assert plan_all_odd.legs == ()
    assert plan_all_odd.boxx_target_value == pytest.approx(20_000.0)
    assert any("零股" in n and "BOXX" in n for n in plan_all_odd.notes)

    # 混合：NVDA 50 股（零股排除）+ MSFT 200 股（>=100 股核心）→ 只對 MSFT 計 SQQQ，不開 SOXS
    mixed = [
        HedgePosition("NVDA", 30_000.0, shares=50.0),
        HedgePosition("MSFT", 50_000.0, shares=200.0),
        HedgePosition("BOXX", 20_000.0),
    ]
    plan_mixed = build_tier2_plan(mixed, 100_000.0, [], 20_000.0, PRICES, {}, TODAY)
    assert [leg.symbol for leg in plan_mixed.legs] == ["SQQQ"]
    # target = -10k, core_kept = 50k → s_amt = (50k - (-10k)) / 3 = 20k
    assert plan_mixed.legs[0].target_value == pytest.approx(20_000.0)
    assert any("NVDA" in n and "零股" in n for n in plan_mixed.notes)


def test_core_100_plus_shares_priority_and_basis_divergence_suppression() -> None:
    core = [
        HedgePosition("SPY", 70_000.0, shares=150.0),
        HedgePosition("BOXX", 30_000.0),
    ]
    # 確認無基差背離：帶優先順位說明，且標普部位路由至 SPXU
    confirmed = build_tier2_plan(
        core,
        100_000.0,
        [],
        30_000.0,
        PRICES,
        {},
        TODAY,
        systemic_no_basis_divergence=True,
    )
    assert [leg.symbol for leg in confirmed.legs] == ["SPXU"]
    assert confirmed.core_hedge_priority_note is not None
    assert "BOXX" in confirmed.core_hedge_priority_note
    assert "Protective Put" in confirmed.core_hedge_priority_note

    # 未確認（存在個股／板塊基差背離）：壓抑 -3x，全數轉 BOXX／Protective Put
    suppressed = build_tier2_plan(
        core,
        100_000.0,
        [],
        30_000.0,
        PRICES,
        {},
        TODAY,
        systemic_no_basis_divergence=False,
    )
    assert suppressed.legs == ()
    assert suppressed.boxx_target_value == pytest.approx(30_000.0)
    assert suppressed.core_hedge_priority_note is not None
    assert "暫不部署 −3x" in suppressed.core_hedge_priority_note


# ---------------------------------------------------------------------------
# 3. 寬基 SPXU 路由與止損轉空壓低上限（40% + 60% BOXX / SOXS 25%-30%）
# ---------------------------------------------------------------------------
def test_spxu_routing_and_stop_short_caps() -> None:
    assert classify_hedge_etf("SPY") == "SPXU"
    assert classify_hedge_etf("VOO") == "SPXU"
    assert classify_hedge_etf("SPX") == "SPXU"

    pos_spx = [
        HedgePosition("SPY", 80_000.0, shares=200.0),
        HedgePosition("BOXX", 20_000.0),
    ]
    plan_spx = build_tier2_plan(
        pos_spx, 100_000.0, ["SPY"], 20_000.0, PRICES, {}, TODAY
    )
    assert plan_spx.mode == "STOP_SHORT"
    assert [leg.symbol for leg in plan_spx.legs] == ["SPXU"]
    assert plan_spx.legs[0].target_value == pytest.approx(40_000.0)
    assert plan_spx.boxx_target_value == pytest.approx(60_000.0)

    pos_semi = [
        HedgePosition("NVDA", 80_000.0, shares=200.0),
        HedgePosition("BOXX", 20_000.0),
    ]
    plan_semi = build_tier2_plan(
        pos_semi, 100_000.0, ["NVDA"], 20_000.0, PRICES, {}, TODAY
    )
    assert plan_semi.mode == "STOP_SHORT"
    assert [leg.symbol for leg in plan_semi.legs] == ["SOXS"]
    assert plan_semi.legs[0].target_value == pytest.approx(30_000.0)
    assert plan_semi.boxx_target_value == pytest.approx(70_000.0)


# ---------------------------------------------------------------------------
# 4. −3x 出場紀律與顧問模式豁免
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kwargs", "expected_exit"),
    [
        (
            {
                "holding_trading_days": 9,
                "vts_ratio": 1.02,
                "spy_spot": 98.0,
                "gamma_flip": 100.0,
            },
            False,
        ),
        (
            {
                "holding_trading_days": 10,
                "vts_ratio": 1.02,
                "spy_spot": 98.0,
                "gamma_flip": 100.0,
            },
            True,
        ),
        (
            {
                "holding_trading_days": 3,
                "vts_ratio": 0.99,
                "spy_spot": 98.0,
                "gamma_flip": 100.0,
            },
            True,
        ),
        (
            {
                "holding_trading_days": 3,
                "vts_ratio": 1.05,
                "spy_spot": 100.0,
                "gamma_flip": 100.0,
            },
            True,
        ),
    ],
)
def test_evaluate_minus3x_exit_triggers(
    kwargs: dict[str, Any], expected_exit: bool
) -> None:
    dec = evaluate_minus3x_exit("SQQQ", **kwargs)
    assert dec.should_exit is expected_exit
    assert dec.unconditional_next_day is expected_exit
    assert (
        evaluate_minus3x_exit(
            "PSQ",
            holding_trading_days=20,
            vts_ratio=0.9,
            spy_spot=105.0,
            gamma_flip=100.0,
        ).should_exit
        is False
    )


def test_advisory_exempts_minus3x_positions() -> None:
    for sym in ("SQQQ", "SPXU", "SOXS"):
        assert (
            is_advisory_asset({"symbol": sym, "advisory_only": True, "quantity": 50.0})
            is False
        )
    assert (
        is_advisory_asset({"symbol": "PSQ", "advisory_only": True, "quantity": 50.0})
        is True
    )


# ---------------------------------------------------------------------------
# 5. 引擎整合：EXIT_MINUS3X 優先於新開倉、淺負 Gamma 禁 -3x
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_engine_emits_exit_minus3x_before_new_hedges() -> None:
    eng = DynamicRolloverEngine()
    setattr(
        eng,
        "_resolve_target_reference_price",
        AsyncMock(side_effect=lambda s: PRICES.get(s, 0.0)),
    )
    setattr(
        eng,
        "_evaluate_structural_no_edge",
        AsyncMock(return_value=(False, False, False)),
    )

    assets: List[Dict[str, Any]] = [
        {
            "symbol": "SQQQ",
            "asset_class": "SATELLITE",
            "quantity": 500.0,
            "current_value": 10_000.0,
            "spot_price": 20.0,
            "put_wall": 0.0,
            "instrument_type": "SPOT",
            "holding_trading_days": 10,
        },
        {
            "symbol": "NVDA",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 40_000.0,
            "spot_price": 400.0,
            "put_wall": 450.0,
            "instrument_type": "SPOT",
        },
    ]
    inputs = im.MarketRegimeInputs(
        "SHORT_GAMMA_CRITICAL", 25.0, 0.98, 100.0, 100.0, 0.0
    )
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.dynamic_rollover.get_full_user_context",
            return_value=MagicMock(cash_reserve=10_000.0, load_failed=False),
        ),
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_preliminary_window",
            return_value=False,
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_notification_enabled",
            return_value=False,
        ),
    ):
        out = await eng.evaluate_regime_hedge(1, assets, None)

    assert len(out) == 1
    ins = out[0]
    assert ins["action"] == "EXIT_MINUS3X"
    assert ins["target_core"] == "BOXX"
    assert ins["hedge_plan"].mode == "EXIT_MINUS3X"
    assert ins["hedge_plan"].liquidate_symbols == ("SQQQ",)
    assert ins["hedge_plan"].legs == ()


@pytest.mark.asyncio
async def test_engine_shallow_negative_gamma_routes_without_minus3x() -> None:
    eng = DynamicRolloverEngine()
    setattr(
        eng,
        "_resolve_target_reference_price",
        AsyncMock(side_effect=lambda s: PRICES.get(s, 0.0)),
    )
    setattr(
        eng,
        "_evaluate_structural_no_edge",
        AsyncMock(side_effect=lambda **kw: (kw["symbol"] == "NVDA", False, False)),
    )
    assets: List[Dict[str, Any]] = [
        {
            "symbol": "NVDA",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 30_000.0,
            "spot_price": 100.0,
            "put_wall": 95.0,
            "instrument_type": "SPOT",
        },
        {
            "symbol": "SPY",
            "asset_class": "CORE",
            "quantity": 100.0,
            "current_value": 50_000.0,
            "spot_price": 500.0,
            "put_wall": 510.0,
            "instrument_type": "SPOT",
        },
    ]
    # 0.5% 淺負 Gamma 區（VIX 25, VTS 1.05, SPY 99.5 vs Flip 100.0）
    inputs = im.MarketRegimeInputs("SHORT_GAMMA_CRITICAL", 25.0, 1.05, 99.5, 100.0, 0.0)
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="SHORT_GAMMA_CRITICAL"),
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.dynamic_rollover.get_full_user_context",
            return_value=MagicMock(cash_reserve=20_000.0, load_failed=False),
        ),
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.load_earnings_dates",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.load_macro_freeze_status",
            new=AsyncMock(return_value=MacroFreezeStatus(False, True)),
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_preliminary_window",
            return_value=False,
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_notification_enabled",
            return_value=False,
        ),
    ):
        out = await eng.evaluate_regime_hedge(1, assets, None)

    assert len(out) == 1
    plan = out[0]["hedge_plan"]
    assert plan.mode == "SHALLOW_NEG_GAMMA"
    assert all(leg.symbol in ("PSQ", "SH") for leg in plan.legs)
    assert not any(leg.symbol in ("SQQQ", "SPXU", "SOXS") for leg in plan.legs)
    assert plan.liquidate_symbols == ("NVDA",)


# ---------------------------------------------------------------------------
# 6. /add_trade 自動 HEDGE 判定（含 PSQ/SH/SQQQ/SPXU/SOXS 長 CALL）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("symbol", "opt_type", "qty", "holding_qty", "expected"),
    [
        ("PSQ", "call", 1, 0.0, "HEDGE"),
        ("SH", "call", 2, 0.0, "HEDGE"),
        ("SQQQ", "call", 1, 0.0, "HEDGE"),
        ("SPXU", "call", 1, 0.0, "HEDGE"),
        ("SOXS", "call", 1, 0.0, "HEDGE"),
        ("SQQQ", "put", 1, 0.0, "SPECULATIVE"),
        ("SQQQ", "call", -1, 0.0, "SPECULATIVE"),
        ("SPY", "put", 1, 0.0, "HEDGE"),
        ("QQQ", "call", -1, 0.0, "HEDGE"),
        ("NVDA", "call", 1, 0.0, "SPECULATIVE"),
    ],
)
def test_classify_option_trade_category_for_inverse_etfs(
    symbol: str, opt_type: str, qty: int, holding_qty: float, expected: str
) -> None:
    assert (
        classify_option_trade_category(symbol, opt_type, qty, holding_qty) == expected
    )


@pytest.mark.asyncio
async def test_add_trade_impl_persists_hedge_category_for_inverse_etf_long_call() -> (
    None
):
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.response = AsyncMock()
    interaction.followup = AsyncMock()
    opt_choice = SimpleNamespace(name="Call", value="call")

    manager = MagicMock()
    manager.get_assets.return_value = []
    manager.add_asset.return_value = True

    with (
        patch(
            "services.market_data_service.validate_symbol",
            new=AsyncMock(return_value=True),
        ),
        patch("services.asset_manager.AssetManager", return_value=manager),
    ):
        await add_trade_impl(
            interaction=interaction,
            symbol="spxu",
            opt_type=opt_choice,  # type: ignore[arg-type]
            strike=15.0,
            expiry="2026-12-18",
            entry_price=1.2,
            quantity=2,
        )

    saved_asset = manager.add_asset.call_args.args[0]
    assert saved_asset.symbol == "SPXU"
    assert saved_asset.metadata["category"] == "HEDGE"
