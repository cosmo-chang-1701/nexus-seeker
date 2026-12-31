"""Tier 2 訊號所需日線資料的載入器。

只取 `trade_date` 之前的已收盤交易日。任何資料問題一律回傳 None（fail-closed），
不向外拋出例外。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import date
from typing import Any, Optional

import pandas as pd

import market_time
from market_analysis.mdd_guard import previous_trading_day
from market_analysis.push_engine.tier2_signal import (
    EMA_SPAN,
    EMA_WARMUP_MULT,
    Tier2DailyBars,
)
from services import market_data_service
from services.market_data_service.caches import _history_cache

logger = logging.getLogger(__name__)

# 與 `ema_series` 的最少根數一致
MIN_DAILY_BARS: int = EMA_WARMUP_MULT * EMA_SPAN


def _price(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _is_history_cache_expired(symbol: str) -> bool:
    """日線快取是否已到期。

    `get_history_df` 抓取失敗時會沿用逾期快取，其中昨日盤中的未完成 K 棒會被
    誤認為收盤值；無快取紀錄則不另行拒絕。
    """
    key = (market_data_service._to_yfinance_symbol(symbol), "1y", "1d")
    if key not in _history_cache:
        return False
    _, expiry = _history_cache[key]
    return bool(time.time() >= expiry)


def _validate_frame(
    df_daily: Any, trade_date: date, prev_day: date
) -> pd.DataFrame | str:
    """回傳 `trade_date` 之前的日線；不可用時回傳原因字串。"""
    if df_daily is None or df_daily.empty:
        return "日線資料為空"
    prior = df_daily[df_daily.index.date < trade_date].sort_index()
    if len(prior) < MIN_DAILY_BARS:
        return f"日線根數不足 {len(prior)}/{MIN_DAILY_BARS}"
    dates = tuple(ts.date() for ts in prior.index)
    if dates[-1] != prev_day:
        return f"最後一根日線 {dates[-1]} 非前一交易日 {prev_day}"
    if len(set(dates)) != len(dates):
        return "日線日期重複"
    for raw in prior["Close"]:
        if _price(raw) is None:
            return "日線收盤價異常"
    return prior


def _to_bars(prior: pd.DataFrame) -> Tier2DailyBars:
    """已驗證的日線 frame → Tier 2 日線資料。"""
    dates = tuple(ts.date() for ts in prior.index)
    closes = tuple(float(raw) for raw in prior["Close"])
    if "Low" in prior.columns:
        lows = tuple(_price(raw) for raw in prior["Low"])
    else:
        lows = (None,) * len(dates)
    return Tier2DailyBars(dates=dates, closes=closes, lows=lows)


async def load_validated_daily_frame(
    symbol: str, trade_date: date
) -> Optional[pd.DataFrame]:
    """載入通過檢核的日線（僅 `trade_date` 之前）；不可用時記錄 WARNING 並回傳 None。

    只保證日期與收盤價有效；開高低需由呼叫端自行檢核。
    """
    try:
        prev_day = await asyncio.to_thread(
            previous_trading_day, trade_date, market_time.is_nyse_trading_day
        )
        df_daily = await market_data_service.get_history_df(
            symbol, period="1y", interval="1d"
        )
        if _is_history_cache_expired(symbol):
            result: pd.DataFrame | str = "日線快取已到期（抓取失敗沿用舊資料）"
        else:
            result = _validate_frame(df_daily, trade_date, prev_day)
    except Exception as e:
        logger.warning(f"[{symbol}] Tier 2 日線資料載入失敗: {e}")
        return None
    if isinstance(result, str):
        logger.warning(f"[{symbol}] Tier 2 日線資料不可用: {result}")
        return None
    return result


async def load_tier2_daily_bars(
    symbol: str, trade_date: date
) -> Optional[Tier2DailyBars]:
    """載入 `trade_date` 之前的日線；不可用時記錄 WARNING 並回傳 None。"""
    frame = await load_validated_daily_frame(symbol, trade_date)
    if frame is None:
        return None
    try:
        return _to_bars(frame)
    except Exception as e:
        logger.warning(f"[{symbol}] Tier 2 日線資料載入失敗: {e}")
        return None
