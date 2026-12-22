"""共用的當前交易時段 Session VWAP 計算 helper。

比照 atr_utils.py 的呼叫慣例，供 symbol_deep_dive.py（/x symbol: 深度分析）使用。
CH1／CH2 市場快照則以 period="5d" 模式，從 ATR15、PSQ 15m 共用的同一份
(5d,15m) K 線切出最後一個交易日計算。
"""

import logging
from datetime import date
from typing import Literal, NamedTuple, Optional

import numpy as np
import pandas as pd

from services import market_data_service

logger = logging.getLogger(__name__)


async def fetch_session_vwap(
    symbol: str,
    force_refresh: bool = True,
    *,
    period: Literal["1d", "5d"] = "1d",
) -> float:
    """計算當前（或最近一個已結束）交易時段的 Session VWAP。

    VWAP 的定義本身就是單一交易時段內的累積成交量加權均價。預設
    period="1d" 讓 yfinance 自然只回傳當前/最近一個 session 的 15 分鐘K棒，
    不需要額外依交易日過濾。

    period="5d"：改取與 ATR15、PSQ 15m 相同的 (5d,15m) K 線，以共用 bar 對齊
    快取、少打一次 Yahoo 請求；只保留與最後一根同一個日曆日（tz-naive 美東
    時間）的 K 棒再套用相同公式，數值語意與 "1d" 模式一致。

    force_refresh：背景路徑的 intraday force_refresh 由 get_history_df() 的 bar
    對齊快取承接（到期 = 下一根 15m 收盤 + 60 秒），互動路徑才真的強刷。

    資料不足、零成交量或任何例外一律 fail-safe 回傳 0.0，交由呼叫端視為
    資料缺失（不應顯示為 $0.00）。
    """
    try:
        df_hist = await market_data_service.get_history_df(
            symbol, period=period, interval="15m", force_refresh=force_refresh
        )
        if df_hist is None or df_hist.empty:
            return 0.0

        if period == "5d":
            index = df_hist.index
            if not isinstance(index, pd.DatetimeIndex):
                return 0.0
            df_hist = df_hist[index.normalize() == index[-1].normalize()]
            # pandas 的 sum() 預設略過 NaN，必須明確檢查，避免以殘缺資料算出假值
            values = df_hist[["High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
            if values.size == 0 or not np.isfinite(values).all():
                logger.warning(
                    f"[{symbol}] Session VWAP 輸入 K 棒含非有限值，視為資料缺失"
                )
                return 0.0

        total_volume = float(df_hist["Volume"].sum())
        if total_volume <= 0:
            return 0.0

        typical_price = (df_hist["High"] + df_hist["Low"] + df_hist["Close"]) / 3.0
        vwap = float((typical_price * df_hist["Volume"]).sum() / total_volume)
        if period == "5d" and not np.isfinite(vwap):
            logger.warning(f"[{symbol}] Session VWAP 計算結果為非有限值，視為資料缺失")
            return 0.0
        return vwap
    except Exception as e:
        logger.warning(f"[{symbol}] Session VWAP 計算失敗: {e}")
        return 0.0


class SessionStats(NamedTuple):
    """同一份當日 15m K 線推導出的 Session VWAP 與區間極值。

    VWAP 與高低點刻意出自**同一份** K 線：`get_quote` 的 Tier 0 走 Alpaca IEX
    單一交易所成交，其日內高低點比全市場窄；若 VWAP（yfinance 全市場）與日高低
    （IEX）各自取數，就會出現「VWAP 高於當日最高價」這種數學上不可能的組合。
    """

    vwap: float
    high: float
    low: float
    volume: float
    bar_count: int
    session_date: Optional[date]


async def fetch_session_stats(
    symbol: str, force_refresh: bool = True
) -> Optional[SessionStats]:
    """與 `fetch_session_vwap()` 同一份資料，額外回傳區間極值與總量；失敗回傳 None。
    force_refresh 語意同 `fetch_session_vwap()`（背景 intraday 由 bar 對齊快取承接）。"""
    try:
        df_hist = await market_data_service.get_history_df(
            symbol, period="1d", interval="15m", force_refresh=force_refresh
        )
        if df_hist is None or df_hist.empty:
            return None

        total_volume = float(df_hist["Volume"].sum())
        if total_volume <= 0:
            return None

        typical_price = (df_hist["High"] + df_hist["Low"] + df_hist["Close"]) / 3.0
        vwap = float((typical_price * df_hist["Volume"]).sum() / total_volume)

        last_idx = df_hist.index[-1]
        session_date = (
            last_idx.to_pydatetime().date()
            if hasattr(last_idx, "to_pydatetime")
            else None
        )
        return SessionStats(
            vwap=vwap,
            high=float(df_hist["High"].max()),
            low=float(df_hist["Low"].min()),
            volume=total_volume,
            bar_count=len(df_hist),
            session_date=session_date,
        )
    except Exception as e:
        logger.warning(f"[{symbol}] Session 統計計算失敗: {e}")
        return None
