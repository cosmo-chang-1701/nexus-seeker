"""services/macro_state_service.py：失敗一律回未知，正常時路由 A／B／C。"""

import asyncio
from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest

from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.x_guards import UNKNOWN_MACRO
from services.macro_state_service import get_shared_macro_state, reset_last_good

_TARGET = "market_analysis.index_microstructure.get_market_regime_inputs"


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    reset_last_good()


def _inputs(spot: Optional[float], vix: float, vts: float) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="NORMAL",
        vix=vix,
        vts_ratio=vts,
        spy_spot=spot,
        gamma_flip=100.0,
        computed_at=0.0,
    )


@pytest.mark.asyncio
async def test_none_inputs_is_unknown() -> None:
    with patch(_TARGET, AsyncMock(return_value=None)):
        assert await get_shared_macro_state() == UNKNOWN_MACRO


@pytest.mark.asyncio
async def test_exception_is_unknown() -> None:
    with patch(_TARGET, AsyncMock(side_effect=RuntimeError("boom"))):
        assert await get_shared_macro_state() == UNKNOWN_MACRO


@pytest.mark.asyncio
async def test_timeout_is_unknown() -> None:
    async def _hang() -> None:
        await asyncio.Event().wait()

    with patch(_TARGET, _hang):
        assert await get_shared_macro_state(timeout_s=0.01) == UNKNOWN_MACRO


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spot, vix, vts, regime, zone",
    [
        (101.0, 15.0, 0.9, "A", None),
        (99.5, 15.0, 0.9, "B", "SHALLOW"),
        (98.0, 15.0, 0.9, "B", "DEEP"),
        (98.0, 25.0, 1.05, "C", None),
        (None, 15.0, 0.9, "UNKNOWN", None),
    ],
)
async def test_routes_regime(
    spot: Optional[float], vix: float, vts: float, regime: str, zone: Optional[str]
) -> None:
    with patch(_TARGET, AsyncMock(return_value=_inputs(spot, vix, vts))):
        state = await get_shared_macro_state()
    assert (state.regime, state.b_zone) == (regime, zone)
