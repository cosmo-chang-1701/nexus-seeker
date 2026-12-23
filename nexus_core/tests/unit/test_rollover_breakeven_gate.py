"""三條「停損上移至成本」路徑的保本閘門（+1R／1.0×ATR(1D)）測試。

每個案例只讓被測規則成為唯一的阻擋因素：其他觸發條件一律放行。
"""

from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.transition_engine import (
    evaluate_transition_for_position,
)

_BLOCKING_ATRS = [0.0, 0.01, float("nan")]


@pytest.fixture
def engine() -> DynamicRolloverEngine:
    return DynamicRolloverEngine()


def _long(spot: float, **overrides: Any) -> Dict[str, Any]:
    """錨點 80、CallWall 115、成本 100、ATR 5：保本進度恆 >= 50%。"""
    base: Dict[str, Any] = {
        "spot_price": spot,
        "price_15m_close": spot,
        "call_wall": 115.0,
        "avg_cost": 100.0,
        "atr_14": 5.0,
    }
    base.update(overrides)
    return base


def _short(spot: float, **overrides: Any) -> Dict[str, Any]:
    """空頭鏡像：錨點 120、PutWall 85、成本 100、ATR 5。"""
    base: Dict[str, Any] = {
        "spot_price": spot,
        "price_15m_close": spot,
        "put_wall": 85.0,
        "avg_cost": 100.0,
        "atr_14": 5.0,
        "quantity": -100.0,
    }
    base.update(overrides)
    return base


def _exempt(spot: float, **overrides: Any) -> Dict[str, Any]:
    base = _long(
        spot,
        call_wall=spot,
        previous_call_wall=spot * 0.98,
        net_gex=1000.0,
        session_vwap=spot - 1.0,
    )
    base.update(overrides)
    return base


# ---------------------------------------------------------------- SL-動態保本
@pytest.mark.parametrize("spot,fires", [(104.9, False), (105.0, True)])
def test_long_breakeven_threshold(
    engine: DynamicRolloverEngine, spot: float, fires: bool
) -> None:
    tier, _r, reason, new_stop = engine._evaluate_microstructure_sl_ladder(
        _long(spot), 80.0, 79.0, "SPOT"
    )
    assert (tier == "SL_TRAILING_BREAKEVEN") is fires
    assert new_stop == (100.0 if fires else None)
    assert reason


@pytest.mark.parametrize("spot,fires", [(95.1, False), (95.0, True)])
def test_short_breakeven_threshold(
    engine: DynamicRolloverEngine, spot: float, fires: bool
) -> None:
    tier, _r, _reason, new_stop = engine._evaluate_microstructure_sl_ladder(
        _short(spot), 120.0, 121.0, "SPOT"
    )
    assert (tier == "SL_TRAILING_BREAKEVEN") is fires
    assert new_stop == (100.0 if fires else None)


@pytest.mark.parametrize("atr", _BLOCKING_ATRS)
def test_missing_atr_never_fires(engine: DynamicRolloverEngine, atr: float) -> None:
    tier, _r, _reason, new_stop = engine._evaluate_microstructure_sl_ladder(
        _long(110.0, atr_14=atr), 80.0, 79.0, "SPOT"
    )
    assert tier is None and new_stop is None


def test_spot_without_cost_never_fires(engine: DynamicRolloverEngine) -> None:
    tier, _r, _reason, new_stop = engine._evaluate_microstructure_sl_ladder(
        _long(110.0, avg_cost=0.0), 80.0, 79.0, "SPOT"
    )
    assert tier is None and new_stop is None


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_options_stop_must_stay_behind_price(
    engine: DynamicRolloverEngine, side: str
) -> None:
    """期權不套 ATR 閘門，但保本點落在現價錯誤側時不輸出。"""
    if side == "LONG":
        result = engine._evaluate_microstructure_sl_ladder(
            _long(110.0, avg_cost=120.0), 80.0, 79.0, "OPTIONS"
        )
    else:
        result = engine._evaluate_microstructure_sl_ladder(
            _short(90.0, avg_cost=80.0), 120.0, 121.0, "OPTIONS"
        )
    assert result[0] is None and result[3] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["HOLD", "REDUCE"])
async def test_blocked_breakeven_holds_even_when_reduce_requested(
    engine: DynamicRolloverEngine, requested: str
) -> None:
    report = await engine._generate_rule_based_rebalance_report(
        symbol="XYZ",
        metrics=_long(104.0, support_wall=80.0),
        requested_action=requested,
    )
    assert report["final_action"] == "HOLD"
    assert report["new_ratchet_stop"] is None
    assert report["exit_tier"] is None
    assert report["options_strategy"].startswith("HOLD (停損不變)")


# ---------------------------------------------------------------- TP1 趨勢豁免
def test_exempt_below_threshold_uses_anchor_only(
    engine: DynamicRolloverEngine,
) -> None:
    tier, ratio, _reason, new_stop = engine._evaluate_microstructure_tp_ladder(
        _exempt(104.0), anchor_base=90.0
    )
    assert tier is None and ratio == 0.0
    assert new_stop == 90.0


def test_exempt_at_threshold_uses_cost(engine: DynamicRolloverEngine) -> None:
    *_, new_stop = engine._evaluate_microstructure_tp_ladder(
        _exempt(105.0), anchor_base=90.0
    )
    assert new_stop == 100.0


@pytest.mark.parametrize("atr", _BLOCKING_ATRS)
def test_exempt_missing_atr_uses_anchor_only(
    engine: DynamicRolloverEngine, atr: float
) -> None:
    *_, new_stop = engine._evaluate_microstructure_tp_ladder(
        _exempt(110.0, atr_14=atr), anchor_base=90.0
    )
    assert new_stop == 90.0


@pytest.mark.asyncio
async def test_exempt_without_anchor_holds_over_reduce(
    engine: DynamicRolloverEngine,
) -> None:
    metrics = _exempt(104.0)
    tp = engine._evaluate_microstructure_tp_ladder(metrics, anchor_base=0.0)
    assert tp[0] is None and tp[3] is None
    result = engine._apply_decision_matrix(
        symbol="XYZ",
        metrics=metrics,
        requested_action="REDUCE",
        target="VOO",
        asset_class="SPOT",
        tp_tier_result=tp,
        sl_tier_result=(None, 0.0, "", None),
        stop_loss=99.0,
        anchor_base=0.0,
    )
    assert result[0] == "HOLD"
    assert result[7] is None


# ---------------------------------------------------------------- 路徑 1
def _path1_asset(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "symbol": "XYZ",
        "asset_id": 1,
        "avg_cost": 100.0,
        "instrument_type": "SPOT",
        "dynamic_strategy_state": {"entry_regime": "REGIME_I_LEFT_CATCH"},
    }
    base.update(overrides)
    return base


def _path1_metrics(spot: float, **overrides: Any) -> Dict[str, Any]:
    base = _long(
        spot,
        support_wall=80.0,
        gamma_flip=90.0,
        session_vwap=90.0,
        vwap_reclaim_with_volume=True,
    )
    base.update(overrides)
    return base


@pytest.mark.asyncio
@pytest.mark.parametrize("spot,count", [(104.9, 0), (105.0, 1)])
async def test_path1_threshold(
    engine: DynamicRolloverEngine, spot: float, count: int
) -> None:
    out = await evaluate_transition_for_position(
        engine, 1, _path1_asset(), _path1_metrics(spot)
    )
    assert len(out) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("atr", _BLOCKING_ATRS)
async def test_path1_missing_atr_does_not_fire(
    engine: DynamicRolloverEngine, atr: float
) -> None:
    out = await evaluate_transition_for_position(
        engine, 1, _path1_asset(), _path1_metrics(110.0, atr_14=atr)
    )
    assert out == []


# ---------------------------------------------------------------- 三條路徑
@pytest.mark.asyncio
async def test_underwater_position_never_gets_stop_above_price(
    engine: DynamicRolloverEngine,
) -> None:
    """成本 120、現價 110：三條路徑都不得產生 >= 110 的停損。"""
    under = dict(avg_cost=120.0, support_wall=100.0)
    sl = engine._evaluate_microstructure_sl_ladder(
        _long(110.0, **under), 100.0, 99.0, "SPOT"
    )
    assert sl[3] is None
    tp = engine._evaluate_microstructure_tp_ladder(
        _exempt(110.0, **under), anchor_base=100.0
    )
    assert tp[3] == 100.0
    path1 = await evaluate_transition_for_position(
        engine, 1, _path1_asset(avg_cost=120.0), _path1_metrics(110.0, **under)
    )
    assert path1 == []


# ---------------------------------------------------------------- 端到端
async def _run(
    spot: float, fetched: float, **overrides: Any
) -> tuple[list[Any], AsyncMock]:
    asset: Dict[str, Any] = {
        "symbol": "NVDA",
        "asset_id": 42,
        "asset_class": "SATELLITE",
        "quantity": 100.0,
        "current_value": 50_000.0,
        "max_allocation_pct": 0.3,
        "avg_cost": 100.0,
        "spot_price": spot,
        "call_wall": 115.0,
        "put_wall": 80.0,
        "gex_profile_data": {"net_gex": 500_000.0},
        "dynamic_strategy_state": {},
    }
    asset.update(overrides)
    fetch = AsyncMock(return_value=fetched)
    with patch(
        "market_analysis.dynamic_rollover.get_full_user_context",
        return_value=MagicMock(risk_appetite="DEFENSIVE"),
    ), patch(
        "market_analysis.dynamic_rollover.is_gamma_cliff_confirmed",
        new_callable=AsyncMock,
        return_value=False,
    ), patch("market_analysis.atr_utils.fetch_atr_1d", fetch):
        out = await DynamicRolloverEngine().check_satellite_rebalancing(
            1, [asset], 100_000.0
        )
    return list(out), fetch


@pytest.mark.asyncio
async def test_blocked_over_allocated_position_is_not_reduced() -> None:
    out, fetch = await _run(104.0, fetched=5.0)
    fetch.assert_awaited_once_with("NVDA")
    assert out == []  # 不發卡，也不得落入比例控管變成 REDUCE


@pytest.mark.asyncio
async def test_fetched_atr_allows_breakeven() -> None:
    out, _fetch = await _run(105.0, fetched=5.0)
    assert out[0]["exit_tier"] == "SL_TRAILING_BREAKEVEN"
    assert out[0]["dynamic_state_patch"] == {"ratchet_stop": 100.0}


@pytest.mark.asyncio
async def test_no_atr_fetch_when_not_in_profit() -> None:
    _out, fetch = await _run(99.0, fetched=5.0)
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_over_allocated_control_case_is_reduced() -> None:
    """對照組：同一超額部位在未觸及保本進度時確實會 REDUCE。"""
    out, _fetch = await _run(96.0, fetched=5.0)
    assert [i["action"] for i in out] == ["REDUCE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fetched", [0.0, 5.0])
async def test_short_deferral_emits_nothing(fetched: float) -> None:
    """空頭端到端：浮盈不足或 ATR 缺值時無卡片、無 REDUCE。"""
    out, fetch = await _run(
        96.0,
        fetched=fetched,
        quantity=-100.0,
        current_value=-50_000.0,
        call_wall=120.0,
        put_wall=85.0,
        gex_profile_data={"net_gex": -500_000.0},
    )
    fetch.assert_awaited_once_with("NVDA")
    assert out == []


@pytest.mark.parametrize("atr", _BLOCKING_ATRS)
def test_short_missing_atr_never_fires(
    engine: DynamicRolloverEngine, atr: float
) -> None:
    tier, _r, _reason, new_stop = engine._evaluate_microstructure_sl_ladder(
        _short(90.0, atr_14=atr), 120.0, 121.0, "SPOT"
    )
    assert tier is None and new_stop is None


# ---------------------------------------------------------------- 只收緊不放寬
@pytest.mark.asyncio
async def test_exemption_never_lowers_existing_ratchet() -> None:
    out, _fetch = await _run(
        104.0,
        fetched=5.0,
        call_wall=104.0,
        previous_call_wall=101.92,
        put_wall=90.0,
        session_vwap=103.0,
        dynamic_strategy_state={"ratchet_stop": 100.0},
    )
    assert all("dynamic_state_patch" not in i for i in out)
    assert out == []


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_breakeven_never_loosens_existing_ratchet(
    engine: DynamicRolloverEngine, side: str
) -> None:
    if side == "LONG":
        result = engine._evaluate_microstructure_sl_ladder(
            _long(110.0, ratchet_stop=105.0), 80.0, 104.0, "SPOT"
        )
    else:
        result = engine._evaluate_microstructure_sl_ladder(
            _short(90.0, ratchet_stop=95.0), 120.0, 96.0, "SPOT"
        )
    assert result[0] is None and result[3] is None


@pytest.mark.asyncio
async def test_path1_never_lowers_existing_ratchet(
    engine: DynamicRolloverEngine,
) -> None:
    out = await evaluate_transition_for_position(
        engine, 1, _path1_asset(), _path1_metrics(110.0, ratchet_stop=105.0)
    )
    assert out == []


# ---------------------------------------------------------------- 無效錨點
def test_exempt_anchor_above_price_keeps_cost_stop(
    engine: DynamicRolloverEngine,
) -> None:
    *_, new_stop = engine._evaluate_microstructure_tp_ladder(
        _exempt(110.0), anchor_base=112.0
    )
    assert new_stop == 100.0


def test_exempt_anchor_above_price_below_threshold_has_no_stop(
    engine: DynamicRolloverEngine,
) -> None:
    tier, _r, _reason, new_stop = engine._evaluate_microstructure_tp_ladder(
        _exempt(104.0), anchor_base=104.0
    )
    assert tier is None and new_stop is None


@pytest.mark.asyncio
async def test_path1_anchor_above_price_uses_cost(
    engine: DynamicRolloverEngine,
) -> None:
    out = await evaluate_transition_for_position(
        engine, 1, _path1_asset(), _path1_metrics(110.0, support_wall=112.0)
    )
    patch_payload = out[0]["dynamic_state_patch"]
    assert patch_payload is not None
    assert patch_payload["ratchet_stop"] == 100.0


@pytest.mark.asyncio
async def test_path1_option_anchor_above_price_emits_nothing(
    engine: DynamicRolloverEngine,
) -> None:
    out = await evaluate_transition_for_position(
        engine,
        1,
        _path1_asset(avg_cost=0.0, instrument_type="OPTION"),
        _path1_metrics(110.0, support_wall=112.0),
    )
    assert out == []
