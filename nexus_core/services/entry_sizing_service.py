"""個股進場股數所需市場資料的載入器：日線 ATR、結構低點與四巫日。

兩個日線值皆只用 `trade_date` 之前的已收盤交易日（不含當日未完成 K 棒）。
資料錯誤一律不拋出：日線值回 None；四巫日判定失敗回 True（半額）。
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date
from typing import Any, Optional

from market_analysis.atr_utils import compute_atr_14_from_daily_df
from market_analysis.option_expiry_calendar import is_quad_witching_date
from market_analysis.push_engine.entry_sizing import (
    ATR_PLACEHOLDER_MAX,
    EntrySizingInputs,
)
from services import market_data_service

logger = logging.getLogger(__name__)

# 結構低點回看的已收盤交易日數
STRUCTURAL_LOW_SESSIONS: int = 10
# 最新已收盤 K 棒距 trade_date 超過此日曆天數視為過期
MAX_BAR_AGE_DAYS: int = 7


def _daily_values(
    df_daily: Any, trade_date: date
) -> tuple[Optional[float], Optional[float]]:
    """回傳 (ATR(14), 結構低點)；缺值為 None。"""
    if df_daily is None or df_daily.empty:
        return None, None
    prior = df_daily[df_daily.index.date < trade_date].sort_index()
    if prior.empty or (trade_date - prior.index[-1].date()).days > MAX_BAR_AGE_DAYS:
        return None, None

    atr = compute_atr_14_from_daily_df(prior)
    atr_1d = atr if math.isfinite(atr) and atr > ATR_PLACEHOLDER_MAX else None

    structural_low: Optional[float] = None
    lows = prior["Low"].tail(STRUCTURAL_LOW_SESSIONS)
    if len(lows) == STRUCTURAL_LOW_SESSIONS:
        values = [float(v) for v in lows]
        if all(math.isfinite(v) and v > 0 for v in values):
            structural_low = min(values)
    return atr_1d, structural_low


async def load_entry_sizing_inputs(
    symbol: str, trade_date: date, *, need_daily: bool = True
) -> EntrySizingInputs:
    """載入股數計算資料；`need_daily=False` 時不抓日線。"""
    try:
        is_quad = await asyncio.to_thread(is_quad_witching_date, trade_date)
    except Exception as e:
        logger.warning(f"四巫日判定失敗（{trade_date}），按半額處理: {e}")
        is_quad = True

    atr_1d: Optional[float] = None
    structural_low: Optional[float] = None
    if need_daily:
        try:
            df_daily = await market_data_service.get_history_df(
                symbol, period="1y", interval="1d"
            )
            atr_1d, structural_low = _daily_values(df_daily, trade_date)
        except Exception as e:
            logger.warning(f"[{symbol}] 進場股數日線資料載入失敗: {e}")
    return EntrySizingInputs(
        atr_1d=atr_1d, structural_low=structural_low, is_quad_witching=is_quad
    )
