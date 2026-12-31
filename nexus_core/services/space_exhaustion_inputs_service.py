"""空間耗盡判定所需市場資料的載入器。

日線取通過檢核的 `trade_date` 之前資料，再接上由本交易日收盤報價組成的當日 K 棒。
任何缺漏一律回傳 None（fail-closed），不向外拋出例外。
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

import pandas as pd

from market_analysis.atr_utils import compute_atr_14_from_daily_df
from market_analysis.psq_engine import analyze_psq
from market_analysis.push_engine.partial_profit import WallInput
from market_analysis.push_engine.space_exhaustion import SPACE_SWING_SESSIONS

# DTE>=5 CallWall 含日均成交額紙牆檢核，沿用部分停利的同一份實作
from services.partial_profit_inputs_service import _load_wall
from services.tier2_inputs_service import MIN_DAILY_BARS, load_validated_daily_frame

logger = logging.getLogger(__name__)

# 報價四價的高低點一致性容差（美元）
_BAR_TOLERANCE: float = 0.01


@dataclass(frozen=True)
class TodayBar:
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class DailySnapshot:
    """含本交易日的日線衍生值；`momentum_color` 為 None、`atr_1d` 為 0.0 代表缺值。"""

    closes: tuple[float, ...]
    dates: tuple[date, ...]
    atr_1d: float
    swing_low: float
    momentum_color: Optional[str]


def _positive(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def today_bar(open_: Any, high: Any, low: Any, close: Any) -> Optional[TodayBar]:
    """本交易日 K 棒；任一價缺值、非正值或高低點矛盾回傳 None。"""
    o, h, lo, c = (_positive(v) for v in (open_, high, low, close))
    if o is None or h is None or lo is None or c is None:
        return None
    if h + _BAR_TOLERANCE < max(o, c, lo) or lo - _BAR_TOLERANCE > min(o, c):
        return None
    return TodayBar(o, h, lo, c)


def _build_snapshot(
    prior: pd.DataFrame, bar: TodayBar, trade_date: date
) -> Optional[DailySnapshot]:
    # 只要求指標實際需要的近段開高低有效；更早的壞值不讓標的永久缺值
    recent = prior.tail(MIN_DAILY_BARS)
    if not {"High", "Low", "Close"} <= set(recent.columns):
        return None
    for column in ("High", "Low"):
        if any(_positive(raw) is None for raw in recent[column]):
            return None
    today = pd.DataFrame(
        {
            "Open": [bar.open],
            "High": [bar.high],
            "Low": [bar.low],
            "Close": [bar.close],
        },
        index=pd.DatetimeIndex([pd.Timestamp(trade_date)]),
    )
    columns = [c for c in today.columns if c in recent.columns]
    frame = pd.concat([recent[columns], today[columns]])
    psq = analyze_psq(frame)
    color: Optional[str] = None
    if psq is not None and math.isfinite(psq.momentum_value):
        color = psq.momentum_color
    return DailySnapshot(
        closes=tuple(float(raw) for raw in frame["Close"]),
        dates=tuple(ts.date() for ts in frame.index),
        atr_1d=compute_atr_14_from_daily_df(frame),
        swing_low=float(recent["Low"].tail(SPACE_SWING_SESSIONS).min()),
        momentum_color=color,
    )


async def load_daily_snapshot(
    symbol: str, trade_date: date, bar: TodayBar, timeout_seconds: float
) -> Optional[DailySnapshot]:
    """日線快照；逾時或任何缺漏回傳 None。"""

    async def _load() -> Optional[DailySnapshot]:
        prior = await load_validated_daily_frame(symbol, trade_date)
        if prior is None:
            return None
        return await asyncio.to_thread(_build_snapshot, prior, bar, trade_date)

    try:
        return await asyncio.wait_for(_load(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        logger.warning(f"[SpaceExhaustion] {symbol} 取得日線逾時")
    except Exception as exc:
        logger.warning(f"[SpaceExhaustion] {symbol} 取得日線失敗: {exc}")
    return None


async def load_wall(
    symbol: str, spot: float, trade_date: date, timeout_seconds: float
) -> Optional[WallInput]:
    """DTE>=5 CallWall（紙牆與缺成交額視為缺值）；逾時或失敗回傳 None。"""
    try:
        return await asyncio.wait_for(
            _load_wall(symbol, spot, trade_date), timeout=timeout_seconds
        )
    except asyncio.TimeoutError:
        logger.warning(f"[SpaceExhaustion] {symbol} 取得 CallWall 逾時")
    except Exception as exc:
        logger.warning(f"[SpaceExhaustion] {symbol} 取得 CallWall 失敗: {exc}")
    return None
