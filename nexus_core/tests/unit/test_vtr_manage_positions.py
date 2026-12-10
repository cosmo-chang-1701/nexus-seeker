"""VtrMixin.manage_vtr_positions：先管理持倉、再轉倉；例外往外拋。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.trading_service.vtr import VtrMixin


@pytest.mark.asyncio
async def test_manages_positions_before_rolling() -> None:
    calls: list[str] = []

    async def _manage() -> None:
        calls.append("manage_start")
        await asyncio.sleep(0)
        calls.append("manage_end")

    async def _roll() -> None:
        calls.append("roll")

    mixin = VtrMixin()
    mixin.vtr_engine = MagicMock()
    mixin.vtr_engine.manage_virtual_positions = AsyncMock(side_effect=_manage)
    mixin.vtr_engine.execute_virtual_roll = AsyncMock(side_effect=_roll)

    await mixin.manage_vtr_positions()

    assert calls == ["manage_start", "manage_end", "roll"]


@pytest.mark.asyncio
async def test_manage_failure_propagates_and_skips_roll() -> None:
    mixin = VtrMixin()
    mixin.vtr_engine = MagicMock()
    mixin.vtr_engine.manage_virtual_positions = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    mixin.vtr_engine.execute_virtual_roll = AsyncMock()

    with pytest.raises(RuntimeError, match="boom"):
        await mixin.manage_vtr_positions()

    mixin.vtr_engine.execute_virtual_roll.assert_not_awaited()
