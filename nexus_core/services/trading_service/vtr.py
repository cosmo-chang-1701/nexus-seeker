"""VTR (虛擬交易) 持倉管理 Mixin。"""

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from market_analysis.ghost_trader import GhostTrader

logger = logging.getLogger(__name__)


class VtrMixin:
    if TYPE_CHECKING:
        vtr_engine: GhostTrader

    async def manage_vtr_positions(self) -> None:
        """
        管理 VTR 持倉並執行轉倉 (靜默、不推播)；績效由終端介面按需查詢。
        例外交由呼叫端處理。
        """
        await self.vtr_engine.manage_virtual_positions()
        await self.vtr_engine.execute_virtual_roll()
