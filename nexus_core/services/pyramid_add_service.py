"""浮盈加碼所需行情的載入器：65 分鐘已收盤收盤價與 EMA8。

5m K 線參數與多時間框架矩陣相同，共用同一份快取。錯誤一律不拋出，回 None。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd

from market_analysis.squeeze_entry.timeframes import (
    resample_65m,
    split_intraday_confirmed,
)
from services import market_data_service
from services.market_data_service.caches import _BAR_SETTLE_GRACE_SECONDS

logger = logging.getLogger(__name__)

M65_BAR_MINUTES: int = 65
# 65m 棒內最後一根 5m 棒相對起始時間的偏移（分鐘）
LAST_5M_OFFSET_MINUTES: int = 60
# 常規交易時段一天的 65m 根數（09:30 起）
M65_BARS_PER_SESSION: int = 6
EMA_SPAN: int = 8
# EMA8 需要的最少已收盤 65m 根數
EMA_MIN_BARS: int = 24


@dataclass(frozen=True)
class M65Hold:
    """最後一根已收盤 65m K 棒的收盤價與 EMA8（根數不足為 None）。"""

    close: float
    ema8: Optional[float]


def _expected_bar_start(now_et: datetime) -> Optional[datetime]:
    """依時鐘推算今日此刻應已收盤（含定案寬限）的最新 65m 棒起始時間。"""
    session_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    settle = timedelta(minutes=M65_BAR_MINUTES, seconds=_BAR_SETTLE_GRACE_SECONDS)
    for k in reversed(range(M65_BARS_PER_SESSION)):
        start = session_open + timedelta(minutes=M65_BAR_MINUTES * k)
        if start + settle <= now_et:
            return start
    return None


def _m65_hold(df_5m: pd.DataFrame, now_et: datetime) -> Optional[M65Hold]:
    """由 5m K 線計算。

    最後一根已收盤 65m 棒不是依時鐘此刻應已收盤的今日（美東）最新棒，或 5m 資料
    缺該棒的最後一根（資料落後，65m 棒並不完整）即回 None。
    """
    expected = _expected_bar_start(now_et)
    if expected is None:
        return None
    confirmed, _ = split_intraday_confirmed(
        resample_65m(df_5m.sort_index()), M65_BAR_MINUTES, now_et
    )
    if confirmed.empty or confirmed.index[-1] != expected:
        return None
    last_5m = confirmed.index[-1] + timedelta(minutes=LAST_5M_OFFSET_MINUTES)
    if not (df_5m.loc[df_5m.index == last_5m, "Close"] > 0).any():
        return None
    closes = confirmed["Close"].astype(float)
    close = float(closes.iloc[-1])
    if not math.isfinite(close) or close <= 0:
        return None
    ema8: Optional[float] = None
    if len(closes) >= EMA_MIN_BARS:
        value = float(closes.ewm(span=EMA_SPAN, adjust=False).mean().iloc[-1])
        if math.isfinite(value) and value > 0:
            ema8 = value
    return M65Hold(close=close, ema8=ema8)


async def load_m65_hold(symbol: str, now_et: datetime) -> Optional[M65Hold]:
    """載入 65m 站穩判定資料；`now_et` 為 tz-naive 美東時間。"""
    try:
        df_5m = await market_data_service.get_history_df(
            symbol, period="1mo", interval="5m", force_refresh=True
        )
        if df_5m is None or df_5m.empty:
            logger.warning(f"[{symbol}] 加碼 65m 資料為空")
            return None
        return await asyncio.to_thread(_m65_hold, df_5m, now_et)
    except Exception as e:
        logger.warning(f"[{symbol}] 加碼 65m 資料載入失敗: {e}")
        return None
