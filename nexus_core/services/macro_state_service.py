"""/x 面板與批次雷達共用的大盤 Gamma 體制狀態（A／B／C／未知）。"""

from __future__ import annotations

import asyncio
import logging

from market_analysis import index_microstructure
from market_analysis.push_engine.router import route_regime
from market_analysis.x_guards import (
    UNKNOWN_MACRO,
    MacroState,
    macro_state_from_decision,
)

logger = logging.getLogger(__name__)


async def get_shared_macro_state(timeout_s: float = 8.0) -> MacroState:
    """以 `get_market_regime_inputs()` 的快照路由體制；任何失敗一律回未知。"""
    try:
        inputs = await asyncio.wait_for(
            index_microstructure.get_market_regime_inputs(), timeout=timeout_s
        )
        if inputs is None:
            logger.warning("大盤體制輸入快照不可得，宏觀狀態視為未知")
            return UNKNOWN_MACRO
        decision = route_regime(
            inputs.spy_spot, inputs.gamma_flip, inputs.vix, inputs.vts_ratio, None
        )
        return macro_state_from_decision(decision)
    except Exception as e:
        logger.warning(f"取得大盤體制狀態失敗: {str(e) or type(e).__name__}")
        return UNKNOWN_MACRO
