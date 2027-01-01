"""get_market_regime_inputs() 輸入快照（−3x 啟動紅線資料來源）單元測試。"""

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

import market_analysis.index_microstructure as im
from services.single_flight import SingleFlightManager


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    def _do() -> None:
        im._market_regime_cache_value = None
        im._market_regime_cache_expiry = 0.0
        im._market_regime_inputs_value = None
        SingleFlightManager._active_tasks.clear()

    _do()
    yield
    _do()


def _patches(vix: float, vts: float, spot: float, flip: float) -> Any:
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new=AsyncMock(return_value=vix),
        )
    )
    stack.enter_context(
        patch(
            "services.market_data_service.get_vix_term_structure",
            new=AsyncMock(return_value={"vts_ratio": vts, "is_valid": True}),
        )
    )
    stack.enter_context(
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": spot}),
        )
    )
    stack.enter_context(
        patch.object(
            im,
            "fetch_gex_metrics",
            new=AsyncMock(return_value={"spy_spot": spot, "gamma_flip": flip}),
        )
    )
    stack.enter_context(
        patch.object(
            im,
            "fetch_liquidity_metrics",
            new=AsyncMock(return_value={"_is_fallback": True}),
        )
    )
    return stack


async def test_redline_inputs_snapshot_normal() -> None:
    with _patches(15.0, 0.9, 520.0, 515.0):
        inputs = await im.get_market_regime_inputs()
    assert inputs is not None
    assert inputs.regime == "NORMAL"
    assert inputs.vix == 15.0
    assert inputs.vts_ratio == 0.9
    assert inputs.spy_spot == 520.0
    assert inputs.gamma_flip == 515.0


async def test_redline_inputs_snapshot_short_gamma_critical() -> None:
    with _patches(25.0, 1.05, 505.0, 515.0):
        inputs = await im.get_market_regime_inputs()
    assert inputs is not None
    assert inputs.regime == "SHORT_GAMMA_CRITICAL"
    assert inputs.vix == 25.0
    assert inputs.gamma_flip == 515.0


async def test_redline_inputs_cleared_by_invalidate() -> None:
    with _patches(25.0, 1.05, 505.0, 515.0):
        await im.get_market_regime_inputs()
    assert im._market_regime_inputs_value is not None
    im.invalidate_market_regime_cache()
    assert im._market_regime_inputs_value is None


async def test_redline_inputs_none_when_regime_disagrees() -> None:
    with _patches(25.0, 1.05, 505.0, 515.0):
        await im.get_market_regime()
    # 他處只重設 regime 快取、快照殘留且 regime 不一致 → None
    im._market_regime_cache_value = "NORMAL"
    im._market_regime_cache_expiry = time.time() + 60.0
    assert await im.get_market_regime_inputs() is None


async def test_redline_inputs_none_when_snapshot_stale() -> None:
    with _patches(25.0, 1.05, 505.0, 515.0):
        await im.get_market_regime()
    snap = im._market_regime_inputs_value
    assert snap is not None
    im._market_regime_inputs_value = im.MarketRegimeInputs(
        regime=snap.regime,
        vix=snap.vix,
        vts_ratio=snap.vts_ratio,
        spy_spot=snap.spy_spot,
        gamma_flip=snap.gamma_flip,
        computed_at=time.time() - im._MARKET_REGIME_CACHE_TTL - 5.0,
    )
    assert await im.get_market_regime_inputs() is None


def test_gamma_flip_zone_and_triple_lock_helpers() -> None:
    assert im.compute_gamma_flip_breach_pct(99.0, 100.0) == pytest.approx(1.0)
    assert im.compute_gamma_flip_breach_pct(None, 100.0) is None
    assert im.classify_gamma_flip_zone(100.0, 100.0) == "POSITIVE_GAMMA"
    assert im.classify_gamma_flip_zone(99.0, 100.0) == "SHALLOW_NEGATIVE_GAMMA"
    assert im.classify_gamma_flip_zone(98.99, 100.0) == "DEEP_BREAKDOWN"
    assert im.classify_gamma_flip_zone(0.0, 100.0) == "UNKNOWN"
    assert im.is_deep_breakdown_triple_lock(22.0, 1.01, 98.99, 100.0) is True
    assert im.is_deep_breakdown_triple_lock(22.0, 1.01, 99.0, 100.0) is False
    assert im.is_deep_breakdown_triple_lock(22.0, 1.00, 98.0, 100.0) is False
    assert im.is_deep_breakdown_triple_lock(21.99, 1.05, 98.0, 100.0) is False


async def test_inputs_carry_panel_snapshots_and_resolved_buffer() -> None:
    now = time.time()
    with (
        _patches(15.0, 0.9, 520.0, 515.0),
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": 520.0, "t": int(now) + 5}),
        ),
        patch.object(
            im,
            "fetch_gex_metrics",
            new=AsyncMock(return_value={"spy_spot": 518.0, "gamma_flip": 515.0}),
        ),
        patch.object(im, "_load_macro_panel_snapshot", return_value=None),
    ):
        inputs = await im.get_market_regime_inputs()
    assert inputs is not None
    panels = dict(inputs.panels)
    assert list(panels) == ["即時報價", "GEX 快照"]
    assert panels["即時報價"].spot_ts == float(int(now) + 5)
    assert panels["即時報價"].flip_ts == panels["GEX 快照"].flip_ts
    assert panels["GEX 快照"].spot_ts == panels["GEX 快照"].flip_ts
    assert inputs.buffer is not None
    assert inputs.buffer.source == "MIN"
    assert inputs.buffer.fail_safe_applied is True
    assert inputs.buffer.effective_buffer_pct == pytest.approx(3.0 / 515.0 * 100.0)
    assert (inputs.spy_spot, inputs.gamma_flip) == (520.0, 515.0)


async def test_macro_panel_failure_only_drops_that_panel() -> None:
    with (
        _patches(15.0, 0.9, 520.0, 515.0),
        patch.object(
            im, "_load_macro_panel_snapshot", side_effect=RuntimeError("kv down")
        ),
    ):
        inputs = await im.get_market_regime_inputs()
    assert inputs is not None
    assert [name for name, _ in inputs.panels] == ["即時報價", "GEX 快照"]
    assert inputs.buffer is not None
    assert inputs.buffer.effective_buffer_pct == pytest.approx(5.0 / 515.0 * 100.0)


def test_macro_panel_from_kv_and_staleness() -> None:
    now = datetime.now(timezone.utc)
    values = {"macro_spy_spot": 520.0, "macro_spy_gamma_flip": 515.0}
    old = now - timedelta(seconds=im.MACRO_GEX_STALE_MAX_AGE_SECONDS + 60)
    for written, expected in ((now, True), (old, False)):
        with patch(
            "database.cache.get_kv_cache_with_updated_at",
            side_effect=lambda key, at=written: (values[key], at),
        ):
            snap = im._load_macro_panel_snapshot()
        assert (snap is not None) is expected
        if snap is not None:
            assert snap.spot_ts == snap.flip_ts == written.timestamp()
