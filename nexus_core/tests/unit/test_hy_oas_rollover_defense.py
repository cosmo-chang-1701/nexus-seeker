"""HY OAS 三段式曝險節流閥整合至動態轉倉防禦模組之單元測試。

涵蓋 `margin_defense.py`、`pyramid_add.py`、`anti_washout.py` 與 `regime_hedge.py`
在 NORMAL／CAUTION／REDUCE／SYSTEMIC 與遲滯鎖定狀態下的行為與 fail-safe 降級。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.constants import resolve_risk_profile
from market_analysis.dynamic_rollover.margin_defense import evaluate_margin_defense_impl
from market_analysis.dynamic_rollover.pyramid_add import (
    _resolve_hy_oas_state,
    evaluate_pyramid_add_impl,
    format_pyramid_add_hy_oas_check,
)
from market_analysis.dynamic_rollover.regime_hedge import evaluate_regime_hedge_impl
from market_analysis.dynamic_rollover.regime_hedge_timing import MacroFreezeStatus
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    format_hy_oas_status_line,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.squeeze_entry import SqueezeEvaluation
from market_analysis.squeeze_entry.resistance import ResistanceContext
from market_analysis.squeeze_entry.rules import SqueezeEntryResult
from market_analysis.squeeze_entry.timeframes import TimeframeState

_FRED_DATE = date(2026, 12, 18)


def _state(
    tier: HyOasTier,
    *,
    locked: Optional[bool] = None,
    pending: Optional[HyOasTier] = None,
    breach_days: int = 0,
    recovery_days: int = 0,
    hy: float = 380.0,
    hy_1m: float = 10.0,
    ig: float = 100.0,
    ig_1m: float = 5.0,
) -> HyOasState:
    is_locked = locked if locked is not None else tier in (TIER_REDUCE, TIER_SYSTEMIC)
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=pending,
        consecutive_breach_days=breach_days,
        hysteresis_locked=is_locked,
        recovery_streak_days=recovery_days,
        last_fred_date=_FRED_DATE,
        hy_oas=hy,
        hy_oas_1m=hy_1m,
        ig_oas=ig,
        ig_oas_1m=ig_1m,
        hy_ig_spread=hy - ig,
        hy_ig_spread_1m=hy_1m - ig_1m,
        vts_ratio=0.95,
        reason="測試狀態",
    )


def _squeeze_eval(stop: float = 102.0) -> SqueezeEvaluation:
    matrix = {
        tf: TimeframeState(
            timeframe=tf,
            squeeze_level="Release",
            is_squeezing=False,
            momentum_value=1.5,
            momentum_color="LightBlue",
            green_dot=(tf == "D"),
            green_dot_bars_ago=0 if tf == "D" else None,
            turbo=False,
            squeeze_range_low=None,
            sma_20=104.0,
            last_close=110.0,
            bar_ts="2026-12-18",
        )
        for tf in ("W", "3D", "D", "65m", "15m", "5m")
    }
    res = ResistanceContext(
        atr_1d=2.0, overhead=None, is_approaching=False, broken=None
    )
    result = SqueezeEntryResult("WATCH", None, None, stop, "ok")
    return SqueezeEvaluation(result, matrix, res)


# ---------------------------------------------------------------------------
# 1. margin_defense.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_margin_defense_normal_preserves_existing_behavior() -> None:
    """NORMAL（未鎖定）下：大盤 NORMAL 且持有 QLD 無 GTC 赤字時，不應提前清倉。"""
    engine = DynamicRolloverEngine()
    portfolio = [
        {
            "symbol": "QLD",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        }
    ]
    with patch(
        "market_analysis.index_microstructure.get_market_regime",
        new=AsyncMock(return_value="NORMAL"),
    ):
        res = await evaluate_margin_defense_impl(
            engine,
            lambda _uid: MagicMock(cash_reserve=1_000.0, load_failed=False),
            1,
            portfolio,
            hy_oas_state=_state(TIER_NORMAL, locked=False),
        )
    assert res == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hy_state", "expect_reduce_flag", "expect_systemic_flag"),
    [
        (_state(TIER_CAUTION, hy=428.0, hy_1m=62.0), False, False),
        (
            _state(TIER_REDUCE, locked=True, recovery_days=2, hy=465.0, hy_1m=80.0),
            True,
            False,
        ),
        (_state(TIER_SYSTEMIC, locked=True, hy=565.0, hy_1m=130.0), True, True),
    ],
)
async def test_margin_defense_caution_plus_exits_plus2x_without_gtc_deficit(
    hy_state: HyOasState,
    expect_reduce_flag: bool,
    expect_systemic_flag: bool,
) -> None:
    """CAUTION / REDUCE / SYSTEMIC 即使大盤 NORMAL 且無 GTC 赤字，仍強制退出 QLD/SSO。"""
    engine = DynamicRolloverEngine()
    portfolio = [
        {
            "symbol": "QLD",
            "asset_class": "CORE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        },
        {
            "symbol": "SSO",
            "asset_class": "SATELLITE",
            "quantity": 50.0,
            "spot_price": 80.0,
            "current_value": 4_000.0,
        },
        {
            "symbol": "SPY",
            "asset_class": "CORE",
            "quantity": 100.0,
            "spot_price": 500.0,
            "current_value": 50_000.0,
        },
        {
            "symbol": "QLD",
            "asset_class": "SATELLITE",
            "quantity": 0.0,
            "spot_price": 100.0,
            "current_value": 0.0,
        },
    ]
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch("database.orders.get_user_active_orders", return_value=[]),
    ):
        res = await evaluate_margin_defense_impl(
            engine,
            lambda _uid: MagicMock(cash_reserve=50_000.0, load_failed=False),
            1,
            portfolio,
            already_flagged_symbols={("SSO", "SPOT")},
            hy_oas_state=hy_state,
        )

    assert len(res) == 1
    ins = res[0]
    assert ins["symbol"] == "QLD"
    assert ins["action"] == "LIQUIDATE"
    assert ins["sell_ratio"] == pytest.approx(1.0)
    assert ins["target_core"] == "BOXX"
    assert ins["scenario"] == "MARGIN_DEFENSE"
    assert "退出 +2x ETF（QLD／SSO）" in ins["reason"]
    assert "1.0x Beta" in ins["reason"]
    assert format_hy_oas_status_line(hy_state) in ins["reason"]
    assert ("撤出 SPY／QQQ 轉回 BOXX" in ins["reason"]) is expect_reduce_flag
    assert (
        "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）" in ins["reason"]
    ) is expect_systemic_flag


@pytest.mark.asyncio
async def test_margin_defense_systemic_triggers_suspected_regime_c_on_normal_regime() -> (
    None
):
    """SYSTEMIC 視為高度疑似體制 C：即使大盤仍為 NORMAL，GTC 赤字超標時仍清倉無勝率衛星。"""
    engine = DynamicRolloverEngine()
    engine._evaluate_structural_no_edge = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]
    engine._resolve_active_order_defense = MagicMock(return_value=(0.0, None))  # type: ignore[method-assign]
    engine._net_against_existing_order = MagicMock(return_value=(1.0, ""))  # type: ignore[method-assign]

    sys_state = _state(TIER_SYSTEMIC, locked=True, hy=580.0, hy_1m=140.0)
    portfolio = [
        {
            "symbol": "SPY",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 500.0,
            "current_value": 50_000.0,
        },
        {
            "symbol": "QLD",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        },
        {
            "symbol": "NVDA",
            "asset_class": "SATELLITE",
            "quantity": 20.0,
            "spot_price": 120.0,
            "current_value": 2_400.0,
        },
    ]
    orders = [
        {
            "symbol": "MSFT",
            "side": "BUY",
            "validity": "GTC",
            "limit_price": 500.0,
            "quantity": 20.0,
        }
    ]
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch("database.orders.get_user_active_orders", return_value=orders),
        patch(
            "market_analysis.dynamic_rollover.margin_defense.get_hy_oas_state",
            new=AsyncMock(return_value=sys_state),
        ),
    ):
        res = await evaluate_margin_defense_impl(
            engine,
            lambda _uid: MagicMock(cash_reserve=1_000.0, load_failed=False),
            1,
            portfolio,
        )

    by_sym = {ins["symbol"]: ins for ins in res}
    assert set(by_sym.keys()) == {"QLD", "NVDA"}
    assert "SPY" not in by_sym  # 核心防禦保護不破壞既有規則
    assert by_sym["QLD"]["target_core"] == "BOXX"
    assert by_sym["NVDA"]["target_core"] == "CASH"
    nvda_reason = by_sym["NVDA"]["reason"]
    assert format_hy_oas_status_line(sys_state) in nvda_reason
    assert "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）" in nvda_reason
    assert "撤出 SPY／QQQ 轉回 BOXX" in nvda_reason


@pytest.mark.asyncio
async def test_margin_defense_get_hy_oas_state_error_fails_safe_to_normal() -> None:
    """讀取 HY OAS 狀態拋例外時，fail-safe 退回 INITIAL_HY_OAS_STATE（常態）。"""
    engine = DynamicRolloverEngine()
    portfolio = [
        {
            "symbol": "QLD",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        }
    ]
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch(
            "market_analysis.dynamic_rollover.margin_defense.get_hy_oas_state",
            new=AsyncMock(side_effect=RuntimeError("sqlite locked")),
        ),
    ):
        res = await evaluate_margin_defense_impl(
            engine,
            lambda _uid: MagicMock(cash_reserve=1_000.0, load_failed=False),
            1,
            portfolio,
        )
    assert res == []


# ---------------------------------------------------------------------------
# 2. pyramid_add.py & anti_washout.py
# ---------------------------------------------------------------------------


def test_format_pyramid_add_hy_oas_check_displays_all_states() -> None:
    none_line = format_pyramid_add_hy_oas_check(None)
    assert "通過（允許順勢加碼）" in none_line
    assert "🟢 常態區" in none_line

    pending_line = format_pyramid_add_hy_oas_check(
        _state(
            TIER_NORMAL,
            locked=False,
            pending=TIER_CAUTION,
            breach_days=1,
            hy=424.0,
            hy_1m=18.0,
        )
    )
    assert "連 1 日達標預警（待次日確認或交叉確認）" in pending_line
    assert "424 bps" in pending_line

    reduce_line = format_pyramid_add_hy_oas_check(
        _state(TIER_REDUCE, locked=True, recovery_days=3, hy=410.0, hy_1m=25.0)
    )
    assert "通過（允許順勢加碼）" in reduce_line
    assert "非對稱恢復倒數 3/5 日" in reduce_line
    assert "410 bps" in reduce_line

    sys_line = format_pyramid_add_hy_oas_check(
        _state(TIER_SYSTEMIC, locked=True, hy=570.0, hy_1m=135.0)
    )
    assert "封鎖（禁止任何多頭加碼與新倉）" in sys_line
    assert "🔴 系統性壓力" in sys_line


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hy_state", "expect_allowed"),
    [
        (_state(TIER_NORMAL, locked=False), True),
        (
            _state(
                TIER_CAUTION,
                locked=False,
                pending=TIER_REDUCE,
                breach_days=1,
                hy=440.0,
                hy_1m=65.0,
            ),
            True,
        ),
        (
            _state(TIER_REDUCE, locked=True, recovery_days=4, hy=415.0, hy_1m=30.0),
            True,
        ),
        (_state(TIER_SYSTEMIC, locked=True, hy=560.0, hy_1m=125.0), False),
    ],
)
async def test_pyramid_add_condition8_hy_oas_gate_and_checklist(
    hy_state: HyOasState,
    expect_allowed: bool,
) -> None:
    """條件八：SYSTEMIC 封鎖加碼；其餘層級於原因內呈現完整 HY OAS 檢核資訊。"""
    asset = {
        "symbol": "NVDA",
        "asset_id": 7,
        "quantity": 100.0,
        "current_value": 1_000.0,
        "avg_cost": 100.0,
        "dynamic_strategy_state": {"pyramid_count": 0},
    }
    metrics = {"spot_price": 110.0}
    macro_resolver = AsyncMock(return_value="NORMAL")

    with patch(
        "market_analysis.squeeze_entry.evaluate_symbol",
        new=AsyncMock(return_value=_squeeze_eval()),
    ):
        res = await evaluate_pyramid_add_impl(
            engine=None,
            user_id=1,
            asset=asset,
            metrics=metrics,
            profile=resolve_risk_profile("DEFENSIVE"),
            capital=100_000.0,
            risk_limit_pct=15.0,
            vix_spot=20.0,
            resolve_macro_tier=macro_resolver,
            hy_oas_state=hy_state,
        )

    if not expect_allowed:
        assert res == []
        macro_resolver.assert_not_awaited()
    else:
        assert len(res) == 1
        reason = res[0]["reason"]
        assert "條件八（非逃頂警戒與 HY OAS 降速檢核）" in reason
        assert format_hy_oas_status_line(hy_state) in reason


@pytest.mark.asyncio
async def test_anti_washout_memoizes_hy_oas_state_once_per_user_run() -> None:
    """check_satellite_rebalancing 每個使用者僅讀取一次 HY OAS 並傳入 pyramid_add。"""
    engine = DynamicRolloverEngine()
    portfolio: List[Dict[str, Any]] = [
        {
            "symbol": "NVDA",
            "asset_id": 11,
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 1_000.0,
            "avg_cost": 100.0,
            "spot_price": 110.0,
            "call_wall": 120.0,
            "put_wall": 108.0,
            "atr_15m": 1.0,
            "atr_14": 2.0,
            "session_vwap": 105.0,
            "gamma_flip": 104.0,
            "gex_profile_data": {"net_gex": 500_000.0},
            "dynamic_strategy_state": {"pyramid_count": 0},
            "advisory_only": True,
        },
        {
            "symbol": "MSFT",
            "asset_id": 12,
            "asset_class": "SATELLITE",
            "quantity": 50.0,
            "current_value": 1_000.0,
            "avg_cost": 200.0,
            "spot_price": 220.0,
            "call_wall": 240.0,
            "put_wall": 215.0,
            "atr_15m": 1.0,
            "atr_14": 2.0,
            "session_vwap": 210.0,
            "gamma_flip": 205.0,
            "gex_profile_data": {"net_gex": 500_000.0},
            "dynamic_strategy_state": {"pyramid_count": 0},
            "advisory_only": True,
        },
    ]

    sys_state = _state(TIER_SYSTEMIC, locked=True, hy=575.0, hy_1m=130.0)
    mock_get_hy = AsyncMock(return_value=sys_state)

    with (
        patch(
            "market_analysis.dynamic_rollover.get_full_user_context",
            return_value=MagicMock(
                risk_appetite="DEFENSIVE", capital=100_000.0, risk_limit=15.0
            ),
        ),
        patch(
            "market_analysis.dynamic_rollover.is_gamma_cliff_confirmed",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "market_analysis.dynamic_rollover.anti_washout.get_hy_oas_state",
            new=mock_get_hy,
        ),
        patch(
            "market_analysis.squeeze_entry.evaluate_symbol",
            new=AsyncMock(return_value=_squeeze_eval()),
        ),
        patch(
            "market_analysis.squeeze_entry.vetoes.compute_macro_escape_tier",
            new=AsyncMock(return_value="NORMAL"),
        ),
    ):
        instructions = await engine.check_satellite_rebalancing(
            1, portfolio, 100_000.0, 20.0
        )

    assert mock_get_hy.await_count == 1
    assert [i for i in instructions if i.get("action") == "OPEN_PYRAMID"] == []


@pytest.mark.asyncio
async def test_anti_washout_hy_oas_read_error_falls_back_to_normal() -> None:
    """anti_washout 讀取 HY OAS 失敗時 fail-safe 退回 INITIAL_HY_OAS_STATE。"""
    engine = DynamicRolloverEngine()
    portfolio: List[Dict[str, Any]] = [
        {
            "symbol": "NVDA",
            "asset_id": 11,
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 1_000.0,
            "avg_cost": 100.0,
            "spot_price": 110.0,
            "call_wall": 120.0,
            "put_wall": 108.0,
            "atr_15m": 1.0,
            "atr_14": 2.0,
            "session_vwap": 105.0,
            "gamma_flip": 104.0,
            "gex_profile_data": {"net_gex": 500_000.0},
            "dynamic_strategy_state": {"pyramid_count": 0},
            "advisory_only": True,
        }
    ]
    with (
        patch(
            "market_analysis.dynamic_rollover.get_full_user_context",
            return_value=MagicMock(
                risk_appetite="DEFENSIVE", capital=100_000.0, risk_limit=15.0
            ),
        ),
        patch(
            "market_analysis.dynamic_rollover.is_gamma_cliff_confirmed",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "market_analysis.dynamic_rollover.anti_washout.get_hy_oas_state",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch(
            "market_analysis.squeeze_entry.evaluate_symbol",
            new=AsyncMock(return_value=_squeeze_eval()),
        ),
        patch(
            "market_analysis.squeeze_entry.vetoes.compute_macro_escape_tier",
            new=AsyncMock(return_value="NORMAL"),
        ),
    ):
        instructions = await engine.check_satellite_rebalancing(
            1, portfolio, 100_000.0, 20.0
        )

    adds = [i for i in instructions if i.get("action") == "OPEN_PYRAMID"]
    assert len(adds) == 1
    assert format_hy_oas_status_line(INITIAL_HY_OAS_STATE) in adds[0]["reason"]


# ---------------------------------------------------------------------------
# 3. regime_hedge.py
# ---------------------------------------------------------------------------


def _hedge_engine() -> DynamicRolloverEngine:
    prices = {"PSQ": 30.0, "SH": 35.0, "SQQQ": 10.0, "SPXU": 15.0, "SOXS": 20.0}
    eng = DynamicRolloverEngine()

    async def _price(sym: str) -> float:
        return prices.get(sym, 0.0)

    setattr(eng, "_resolve_target_reference_price", _price)
    setattr(
        eng, "_evaluate_structural_no_edge", AsyncMock(return_value=(True, True, False))
    )
    return eng


@pytest.mark.asyncio
async def test_regime_hedge_normal_hy_oas_unchanged() -> None:
    """NORMAL（未鎖定）下不應附加 HY OAS 註記或動作旗標。"""
    eng = _hedge_engine()
    assets = [
        {
            "symbol": "NVDA",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 50_000.0,
            "spot_price": 100.0,
            "put_wall": 120.0,
            "instrument_type": "SPOT",
        }
    ]
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_preliminary_window",
            return_value=False,
        ),
    ):
        out = await evaluate_regime_hedge_impl(
            eng,
            lambda _uid: MagicMock(cash_reserve=10_000.0, load_failed=False),
            1,
            assets,
            hy_oas_state=replace(INITIAL_HY_OAS_STATE),
        )

    assert len(out) == 1
    assert "HY OAS" not in out[0]["reason"]
    assert not any("HY OAS" in n for n in out[0]["hedge_plan"].notes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hy_state", "expected_substrings"),
    [
        (
            _state(TIER_CAUTION, locked=False, hy=430.0, hy_1m=65.0),
            ("🟡 警戒降速", "退出 +2x ETF"),
        ),
        (
            _state(TIER_REDUCE, locked=True, recovery_days=2, hy=470.0, hy_1m=85.0),
            (
                "🟠 實質減碼",
                "非對稱恢復倒數 2/5 日",
                "退出 +2x ETF",
                "撤出 SPY／QQQ 轉回 BOXX",
            ),
        ),
        (
            _state(TIER_SYSTEMIC, locked=True, hy=585.0, hy_1m=140.0),
            (
                "🔴 系統性壓力",
                "退出 +2x ETF",
                "撤出 SPY／QQQ 轉回 BOXX",
                "高度疑似體制 C",
            ),
        ),
    ],
)
async def test_regime_hedge_throttled_appends_hy_oas_notes_and_preserves_redline(
    hy_state: HyOasState,
    expected_substrings: tuple[str, ...],
) -> None:
    """HY OAS 節流時於 notes 與 reason 附上狀態與動作旗標，且不削弱 −3x 啟動紅線。"""
    eng = _hedge_engine()
    assets = [
        {
            "symbol": "NVDA",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 30_000.0,
            "spot_price": 100.0,
            "put_wall": 120.0,
            "instrument_type": "SPOT",
        },
        {
            "symbol": "AAPL",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "current_value": 30_000.0,
            "spot_price": 100.0,
            "put_wall": 120.0,
            "instrument_type": "SPOT",
        },
    ]
    # 故意設定 VIX=20.0 < 22.0（未達 −3x 啟動紅線），驗證 SYSTEMIC 不會弱化紅線保護
    inputs = MarketRegimeInputs("SHORT_GAMMA_CRITICAL", 20.0, 1.05, 98.0, 100.0, 0.0)
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="SHORT_GAMMA_CRITICAL"),
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.load_earnings_dates",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.load_macro_freeze_status",
            new=AsyncMock(
                return_value=MacroFreezeStatus(frozen=False, calendar_known=True)
            ),
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.is_preliminary_window",
            return_value=False,
        ),
        patch(
            "market_analysis.dynamic_rollover.regime_hedge.get_hy_oas_state",
            new=AsyncMock(return_value=hy_state),
        ),
    ):
        out = await evaluate_regime_hedge_impl(
            eng,
            lambda _uid: MagicMock(cash_reserve=10_000.0, load_failed=False),
            1,
            assets,
        )

    assert len(out) == 1
    ins = out[0]
    plan = ins["hedge_plan"]
    # −3x 啟動紅線依然生效，不得開啟 SQQQ/SOXS
    assert plan.legs == ()
    assert plan.minus3x_frozen_reason is not None

    notes_blob = "\n".join(plan.notes)
    status_line = format_hy_oas_status_line(hy_state)
    assert status_line in notes_blob
    assert status_line in ins["reason"]
    for sub in expected_substrings:
        assert sub in notes_blob
        assert sub in ins["reason"]


@pytest.mark.asyncio
async def test_systemic_block_message_appears_once() -> None:
    """SYSTEMIC 時動作旗標已含禁止新倉文案，原因內不得重複。"""
    phrase = "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）"
    engine = DynamicRolloverEngine()
    engine._evaluate_structural_no_edge = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]
    engine._resolve_active_order_defense = MagicMock(return_value=(0.0, None))  # type: ignore[method-assign]
    engine._net_against_existing_order = MagicMock(return_value=(1.0, ""))  # type: ignore[method-assign]
    portfolio = [
        {
            "symbol": symbol,
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        }
        for symbol in ("QLD", "NVDA")
    ]
    orders = [
        {
            "symbol": "MSFT",
            "side": "BUY",
            "validity": "GTC",
            "limit_price": 500.0,
            "quantity": 20.0,
        }
    ]
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
        patch("database.orders.get_user_active_orders", return_value=orders),
    ):
        res = await evaluate_margin_defense_impl(
            engine,
            lambda _uid: MagicMock(cash_reserve=1_000.0, load_failed=False),
            1,
            portfolio,
            hy_oas_state=_state(TIER_SYSTEMIC, locked=True, hy=580.0, hy_1m=140.0),
        )
    assert {ins["symbol"] for ins in res} == {"QLD", "NVDA"}
    for ins in res:
        assert ins["reason"].count(phrase) == 1


@pytest.mark.asyncio
async def test_hy_oas_state_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "market_analysis.dynamic_rollover.pyramid_add.get_hy_oas_state",
        new=AsyncMock(side_effect=RuntimeError("sqlite locked")),
    ):
        state = await _resolve_hy_oas_state(None)
    assert state == INITIAL_HY_OAS_STATE
    assert any(
        r.levelname == "WARNING" and "sqlite locked" in r.getMessage()
        for r in caplog.records
    )
