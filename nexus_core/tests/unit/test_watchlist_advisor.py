"""自選標的進場顧問：entry_advisor 核心與 /x 進場鐵律一致性測試。"""

import typing
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, patch

import pytest

from market_analysis import evaluation_recorder
from market_analysis.dynamic_rollover.models import DynamicRegime
from market_analysis.intraday_pipeline import IntradayScanPipeline, entry_advisor
from market_analysis.intraday_pipeline.entry_advisor import (
    EntryAdvice,
    evaluate_entry_advice,
)
from models.schemas import WatchlistTacticalPlan
from tests.unit.short_entry_helpers import make_short_entry_evaluation

_RADAR: Dict[str, Any] = {
    "quote": {"c": 100.0},
    "gex_profile_data": {"call_wall": 110.0, "put_wall": 95.0},
    "uoa": [],
}


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    entry_advisor.clear_advice_cache()
    evaluation_recorder.clear_buffer()
    yield
    entry_advisor.clear_advice_cache()
    evaluation_recorder.clear_buffer()


@pytest.fixture(autouse=True)
def _no_real_macro_calendar() -> Iterator[None]:
    """影子否決的日曆抓取一律 mock，測試不碰真實日曆。"""
    with patch(
        "market_analysis.squeeze_entry.shadow_vetoes.nearest_macro_event_tte_hours",
        AsyncMock(return_value=(True, None)),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_real_credit_spreads() -> Iterator[None]:
    """影子否決的信用利差抓取一律 mock，測試不碰 FRED。"""
    with patch(
        "services.credit_spread_service.get_credit_spreads",
        AsyncMock(return_value={"hy": None, "ig": None}),
    ):
        yield


def test_scenario_literal_unchanged() -> None:
    args = typing.get_args(WatchlistTacticalPlan.model_fields["scenario"].annotation)
    assert set(args) == {"premium-harvest", "hard-hedge", "wait"}


def test_pipeline_no_longer_dispatches_entry_advisor_alert() -> None:
    assert not hasattr(IntradayScanPipeline, "_dispatch_entry_advisor_alert")
    assert not hasattr(IntradayScanPipeline, "_resolve_candidate_radar")


# ── entry_advisor：策略分派（與 /x 一致）＋記憶化 ─────────────────


_OK = (True, "條件一✅", "Long Call")
_SQZ_OK = EntryAdvice(
    passed=True,
    reason="✅ T2",
    structure_directive=None,
    strategy="RIGHT_SIDE",
    tier=2,
    size_pct=1.5,
)
_SQZ_NO = EntryAdvice(
    passed=False,
    reason="⏸️ 尚未形成擠壓進場條件",
    structure_directive=None,
    strategy="RIGHT_SIDE",
)
_PATH_SQUEEZE = "market_analysis.intraday_pipeline.entry_advisor._evaluate_squeeze_long"
_PATH_LEFT = (
    "market_analysis.dynamic_rollover.left_side_entry._confirm_left_entry_signal"
)
_PATH_SHORT = "market_analysis.dynamic_rollover.short_side_entry.evaluate_short_entry"
_PATH_CLASSIFY = (
    "market_analysis.dynamic_rollover.regime_classifier.classify_dynamic_regime"
)
_LEVELS = "market_analysis.intraday_pipeline.entry_advisor._compute_long_levels"


def _mkt() -> Any:
    from market_analysis.dynamic_rollover.models import RegimeMarketData

    return RegimeMarketData(df_15m=None, session_vwap=100.0, atr_15m=1.0)


@pytest.fixture
def gates() -> Iterator[Dict[str, AsyncMock]]:
    mocks = {
        "right": AsyncMock(return_value=_SQZ_OK),
        "left": AsyncMock(return_value=_OK),
        "short": AsyncMock(return_value=make_short_entry_evaluation()),
        "classify": AsyncMock(),
        "levels": AsyncMock(return_value=(100.0, 95.0, 112.0, 2.4)),
    }
    with (
        patch(_PATH_SQUEEZE, mocks["right"]),
        patch(_PATH_LEFT, mocks["left"]),
        patch(_PATH_SHORT, mocks["short"]),
        patch(_PATH_CLASSIFY, mocks["classify"]),
        patch(_LEVELS, mocks["levels"]),
    ):
        yield mocks


@pytest.mark.parametrize(
    "strategy,expected",
    [
        ("RIGHT_SIDE", "right"),
        ("LEFT_SIDE", "left"),
        ("SHORT_SIDE", "short"),
        ("SOMETHING_UNKNOWN", "right"),  # 與 symbol_view 一致：其餘走右側
    ],
)
async def test_strategy_dispatch_matches_symbol_view(
    gates: Dict[str, AsyncMock], strategy: str, expected: str
) -> None:
    advice = await evaluate_entry_advice(strategy, "NVDA", _RADAR, 100.0)
    for name in ("right", "left", "short"):
        assert (gates[name].await_count == 1) == (name == expected), name
    gates["classify"].assert_not_awaited()
    assert advice.passed is True


@pytest.mark.parametrize(
    "regime,expected",
    [
        (DynamicRegime.REGIME_III_RIGHT_MOMENTUM, "right"),
        (DynamicRegime.REGIME_III_B_TREND_CONTINUATION, "right"),
        (DynamicRegime.REGIME_II_CHAOS_STANDASIDE, "right"),
        (DynamicRegime.REGIME_IV_STRUCTURAL_CAP_CRISIS, "right"),
        (DynamicRegime.REGIME_I_LEFT_CATCH, "left"),
        (DynamicRegime.REGIME_V_BREAKDOWN_CHASE, "short"),
    ],
)
async def test_dynamic_regime_routing(
    gates: Dict[str, AsyncMock], regime: DynamicRegime, expected: str
) -> None:
    """多頭建倉（非左側、非做空的 Regime）一律走擠壓規則；宏觀鎖定改由擠壓
    路徑的否決條件判定，不再在路由層直接拒絕。"""
    gates["classify"].return_value = (regime, "理由", _mkt())
    await evaluate_entry_advice("DYNAMIC", "NVDA", _RADAR, 100.0)
    for name in ("right", "left", "short"):
        assert (gates[name].await_count == 1) == (name == expected), name
    if expected == "right":
        call = gates["right"].await_args
        assert call is not None
        assert call.args[3] == regime.value


async def test_two_users_same_symbol_classify_once(
    gates: Dict[str, AsyncMock],
) -> None:
    gates["classify"].return_value = (
        DynamicRegime.REGIME_III_RIGHT_MOMENTUM,
        "理由",
        _mkt(),
    )
    a = await evaluate_entry_advice("DYNAMIC", "NVDA", _RADAR, 100.0)
    b = await evaluate_entry_advice("DYNAMIC", "NVDA", _RADAR, 100.0)
    assert gates["classify"].await_count == 1
    assert a == b


async def test_cache_key_includes_strategy(gates: Dict[str, AsyncMock]) -> None:
    await evaluate_entry_advice("RIGHT_SIDE", "NVDA", _RADAR, 100.0)
    await evaluate_entry_advice("LEFT_SIDE", "NVDA", _RADAR, 100.0)
    assert gates["right"].await_count == 1
    assert gates["left"].await_count == 1


async def test_exception_is_fail_safe_and_not_cached(
    gates: Dict[str, AsyncMock],
) -> None:
    gates["right"].side_effect = [RuntimeError("net"), _SQZ_OK]
    first = await evaluate_entry_advice("RIGHT_SIDE", "NVDA", _RADAR, 100.0)
    assert first.passed is False
    second = await evaluate_entry_advice("RIGHT_SIDE", "NVDA", _RADAR, 100.0)
    assert second.passed is True  # 失敗結果未入快取，下一輪可重試


async def test_invalid_spot_or_radar_is_fail_safe(gates: Dict[str, AsyncMock]) -> None:
    assert (
        await evaluate_entry_advice("RIGHT_SIDE", "NVDA", _RADAR, 0.0)
    ).passed is False
    gates["right"].assert_not_awaited()
    for strategy in ("LEFT_SIDE", "SHORT_SIDE"):
        assert (
            await evaluate_entry_advice(strategy, "NVDA", {}, 100.0)
        ).passed is False
    gates["left"].assert_not_awaited()
    gates["short"].assert_not_awaited()
    # 擠壓路徑不需要雷達
    assert (await evaluate_entry_advice("RIGHT_SIDE", "NVDA", {}, 100.0)).passed is True


async def test_failed_gate_skips_level_computation(gates: Dict[str, AsyncMock]) -> None:
    gates["right"].return_value = _SQZ_NO
    advice = await evaluate_entry_advice("RIGHT_SIDE", "NVDA", _RADAR, 100.0)
    assert advice.passed is False and advice.entry_price is None
    gates["levels"].assert_not_awaited()


async def test_left_catch_is_flagged_for_phase1_entry(
    gates: Dict[str, AsyncMock],
) -> None:
    await evaluate_entry_advice("LEFT_SIDE", "NVDA", _RADAR, 100.0, phase1_price=97.0)
    levels_call = gates["levels"].await_args
    assert levels_call is not None
    assert levels_call.args[-2:] == (97.0, True)


# ── 做空價位：沿用 build_short_entry_levels，fail-closed ─────────


async def test_short_side_uses_short_levels(gates: Dict[str, AsyncMock]) -> None:
    advice = await evaluate_entry_advice("SHORT_SIDE", "NVDA", _RADAR, 100.0)
    assert advice.passed and advice.direction == "SHORT"
    assert (advice.entry_price, advice.stop_loss, advice.target) == (100.0, 105.5, 90.0)
    assert advice.rr_ratio == pytest.approx(1.82)


async def test_short_without_legal_levels_does_not_pass(
    gates: Dict[str, AsyncMock],
) -> None:
    gates["short"].return_value = make_short_entry_evaluation(put_wall=0.0)
    advice = await evaluate_entry_advice("SHORT_SIDE", "NVDA", _RADAR, 100.0)
    assert advice.passed is False


# ── 多頭價位計算 ─────────────────────────────────────────────────


async def test_long_levels_use_shared_stop_and_target_definitions() -> None:
    from market_analysis.room_threshold import (
        compute_reference_stop,
        resolve_effective_target,
    )

    radar = {
        "quote": {"c": 100.0},
        "gex_profile_data": {"call_wall": 112.0, "put_wall": 96.0},
        "atr_14": 3.0,
    }
    with (
        patch(
            "market_analysis.dynamic_rollover._shared.resolve_room_threshold_inputs",
            AsyncMock(return_value=(96.0, 1.0, 3.0)),
        ),
        patch(
            "market_analysis.dynamic_rollover.structural_signals._scan_gex_walls",
            return_value=(96.0, 112.0, 1.0, 1.0),
        ),
        patch("market_analysis.atr_utils.fetch_high_60d", AsyncMock(return_value=0.0)),
    ):
        entry, stop, target, rr = await entry_advisor._compute_long_levels(
            "NVDA", radar, 100.0, None, None, False
        )
    exp_stop = compute_reference_stop(100.0, 96.0, 1.0, "LONG")
    exp_target = resolve_effective_target(100.0, 112.0, 0.0, 3.0).target
    assert entry == 100.0
    assert stop == round(exp_stop, 2)
    assert target == round(exp_target, 2)
    assert rr == round((exp_target - 100.0) / (100.0 - exp_stop), 2)


async def test_long_levels_rr_is_none_when_denominator_non_positive() -> None:
    with (
        patch(
            "market_analysis.dynamic_rollover._shared.resolve_room_threshold_inputs",
            AsyncMock(return_value=(96.0, 0.0, 3.0)),  # ATR₁₅ₘ 缺失 → 無停損
        ),
        patch(
            "market_analysis.dynamic_rollover.structural_signals._scan_gex_walls",
            return_value=(96.0, 112.0, 1.0, 1.0),
        ),
        patch("market_analysis.atr_utils.fetch_high_60d", AsyncMock(return_value=0.0)),
    ):
        _e, stop, _t, rr = await entry_advisor._compute_long_levels(
            "NVDA", {"gex_profile_data": {"call_wall": 112.0}}, 100.0, None, None, False
        )
    assert stop is None and rr is None


# ── embed 向後相容 ───────────────────────────────────────────────


def test_embed_without_prices_has_no_price_field() -> None:
    from cogs.embed_builders.portfolio_embeds import create_entry_rules_embed

    embed = create_entry_rules_embed("NVDA", True, ["條件一✅"])
    assert not any("價位建議" in str(f.name) for f in embed.fields)


def test_embed_rr_none_renders_na() -> None:
    from cogs.embed_builders.portfolio_embeds import create_entry_rules_embed

    embed = create_entry_rules_embed(
        "NVDA", True, ["條件一✅"], entry_price=100.0, rr_ratio=None
    )
    body = " ".join(str(f.value) for f in embed.fields if "價位建議" in str(f.name))
    assert "$100.00" in body and "N/A" in body


# ── 擠壓路徑轉接（_evaluate_squeeze_long）──────────────────────────


async def test_squeeze_long_maps_result_and_records_forward_data() -> None:
    from market_analysis.squeeze_entry import SqueezeEvaluation
    from market_analysis.squeeze_entry.resistance import (
        ResistanceContext,
        ResistanceZone,
    )
    from market_analysis.squeeze_entry.rules import SqueezeEntryResult

    res = ResistanceContext(
        atr_1d=4.0,
        overhead=ResistanceZone(108.0, 109.0, 2),
        is_approaching=False,
        broken=None,
    )
    result = SqueezeEntryResult(
        "ENTRY",
        3,
        2.5,
        95.5,
        "✅ T3：D Green Dot",
        ["D Green Dot"],
        3,
        "上方壓力區 $108.00–$109.00（觸及 2 次）",
    )
    vetoes = AsyncMock(return_value=(["財報"], "逃頂警戒 WATCH"))
    evaluate = AsyncMock(return_value=SqueezeEvaluation(result, {}, res))
    token = evaluation_recorder.set_evaluation_source("WATCHLIST_ADVISOR")
    try:
        with (
            patch(
                "market_analysis.squeeze_entry.vetoes.resolve_long_entry_vetoes",
                vetoes,
            ),
            patch("market_analysis.squeeze_entry.evaluate_symbol", evaluate),
        ):
            advice = await entry_advisor._evaluate_squeeze_long(
                "DYNAMIC", "NVDA", 100.0, "REGIME_II_CHAOS_STANDASIDE", "休眠"
            )
    finally:
        evaluation_recorder.reset_evaluation_source(token)

    args = evaluate.await_args
    assert args is not None
    assert args.args == ("NVDA", 100.0, ["財報"], "逃頂警戒 WATCH")
    assert advice.passed is True and advice.tier == 3 and advice.size_pct == 2.5
    assert advice.entry_price == 100.0 and advice.stop_loss == 95.5
    assert advice.target is None and advice.rr_ratio is None
    assert advice.regime == "REGIME_II_CHAOS_STANDASIDE"
    assert "上方壓力區" in advice.reason
    assert evaluation_recorder.pending_count() == 1


@pytest.mark.parametrize(
    ("radar_payload", "expected_short_gamma", "expected_vwap"),
    [
        ({"gex_profile_data": {"net_gex": -100.0}}, True, None),
        ({"gex_metrics": {"net_gex": -50.0}}, True, None),
        ({"radar_cache": {"net_gex": -1.0}}, True, None),
        ({"gex_profile_data": {"gamma_flip": 105.0}}, True, None),
        ({"gex_metrics": {"put_wall": 102.0}}, True, None),
        (
            {
                "session_vwap": 99.5,
                "gex_profile_data": {
                    "net_gex": 500.0,
                    "gamma_flip": 95.0,
                    "put_wall": 92.0,
                },
            },
            False,
            99.5,
        ),
    ],
)
async def test_squeeze_long_forwards_vwap_and_short_gamma_from_radar(
    radar_payload: Dict[str, Any],
    expected_short_gamma: bool,
    expected_vwap: Optional[float],
) -> None:
    from market_analysis.squeeze_entry import SqueezeEvaluation
    from market_analysis.squeeze_entry.rules import SqueezeEntryResult

    result = SqueezeEntryResult("ENTRY", 1, 1.0, 95.0, "✅ T1")
    evaluate = AsyncMock(return_value=SqueezeEvaluation(result, {}, None))
    with (
        patch(
            "market_analysis.squeeze_entry.vetoes.resolve_long_entry_vetoes",
            AsyncMock(return_value=([], None)),
        ),
        patch("market_analysis.squeeze_entry.evaluate_symbol", evaluate),
    ):
        await entry_advisor._evaluate_squeeze_long(
            "RIGHT_SIDE", "TSLA", 100.0, radar=radar_payload
        )
    call = evaluate.await_args
    assert call is not None
    assert call.args == ("TSLA", 100.0, [], None)
    assert call.kwargs["is_short_gamma"] is expected_short_gamma
    assert call.kwargs["session_vwap"] == expected_vwap


async def test_squeeze_long_explicit_vwap_overrides_radar_and_dynamic_forwards() -> (
    None
):
    from market_analysis.dynamic_rollover.models import RegimeMarketData
    from market_analysis.squeeze_entry import SqueezeEvaluation
    from market_analysis.squeeze_entry.rules import SqueezeEntryResult

    result = SqueezeEntryResult("ENTRY", 1, 1.0, 95.0, "✅ T1")
    evaluate = AsyncMock(return_value=SqueezeEvaluation(result, {}, None))
    with (
        patch(
            "market_analysis.squeeze_entry.vetoes.resolve_long_entry_vetoes",
            AsyncMock(return_value=([], None)),
        ),
        patch("market_analysis.squeeze_entry.evaluate_symbol", evaluate),
    ):
        await entry_advisor._evaluate_squeeze_long(
            "DYNAMIC",
            "NVDA",
            100.0,
            radar={"session_vwap": 95.0},
            session_vwap=101.25,
        )
    call = evaluate.await_args
    assert call is not None
    assert call.kwargs["session_vwap"] == 101.25

    squeeze_mock = AsyncMock(return_value=_SQZ_OK)
    classify_mock = AsyncMock(
        return_value=(
            DynamicRegime.REGIME_III_RIGHT_MOMENTUM,
            "突破",
            RegimeMarketData(df_15m=None, session_vwap=98.75, atr_15m=1.2),
        )
    )
    with (
        patch.object(entry_advisor, "_evaluate_squeeze_long", squeeze_mock),
        patch(_PATH_CLASSIFY, classify_mock),
    ):
        await entry_advisor._evaluate_uncached("DYNAMIC", "NVDA", _RADAR, 100.0, None)
    sq_call = squeeze_mock.await_args
    assert sq_call is not None
    assert sq_call.kwargs["session_vwap"] == 98.75
