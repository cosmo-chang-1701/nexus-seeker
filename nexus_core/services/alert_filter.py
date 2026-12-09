"""
AlertFilter — 條件式訊號降噪引擎 (Async)。
"""

import time
import logging
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


WHIPSAW_COOLDOWN_SECONDS = 14400
WHIPSAW_PRICE_BAND_PCT = 0.015


def is_whipsaw_noise(
    symbol: str,
    current_price: float,
    current_dir: str,
    last_state: Optional[Dict[str, Any]],
) -> bool:
    if not last_state or not last_state.get("last_cross_time"):
        return False
    last_dir, last_price, last_time = (
        last_state["last_cross_dir"],
        last_state["last_cross_price"],
        last_state["last_cross_time"],
    )
    now = time.time()
    if current_dir == last_dir and (now - last_time) < WHIPSAW_COOLDOWN_SECONDS:
        logger.info(f"🛡️ [AntiWhipsaw] {symbol} 同方向 ({current_dir}) 訊號被抑制")
        return True
    if (
        last_price
        and last_price > 0
        and abs(current_price - last_price) / last_price < WHIPSAW_PRICE_BAND_PCT
    ):
        logger.info(f"🛡️ [AntiWhipsaw] {symbol} 價格偏離不足，視為均線糾纏噪音")
        return True
    return False
