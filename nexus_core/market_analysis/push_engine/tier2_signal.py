"""Tier 2 訊號（正向時間框架、子類型、21 EMA 檢核）的純函式。

不做任何 I/O、不讀資料庫、不看時鐘。任何資料缺漏一律不給訊號（fail-closed）。
單一時間框架「正向」＝ Green Dot，或 Turbo，或（擠壓中且動能 > 0）；
僅擠壓中不算正向。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Optional

from market_analysis.push_engine.position_tiers import (
    TIER2_MIN_HTF_POSITIVE,
    Tier2Subtype,
)
from market_analysis.squeeze_entry.rules import STATUS_ENTRY, evaluate_squeeze_entry
from market_analysis.squeeze_entry.timeframes import PsqMatrix, TimeframeState

EMA_SPAN: int = 21
# EMA 收斂所需的最少收盤根數（span 的倍數）
EMA_WARMUP_MULT: int = 3
# D 擠壓收盤與日線最後收盤的最大相對差（超過代表其中一份資料過期）
MAX_D_CLOSE_DEVIATION: float = 0.001
# 視為突破型的擠壓進場等級（T1 不算）
_BREAKOUT_TIERS: tuple[int, ...] = (2, 3)


@dataclass(frozen=True)
class Tier2DailyBars:
    """`trade_date` 之前的已收盤日線，由舊到新；單日低點缺漏為 None。"""

    dates: tuple[date, ...]
    closes: tuple[float, ...]
    lows: tuple[Optional[float], ...]


@dataclass(frozen=True)
class Tier2Signal:
    subtype: Tier2Subtype
    w_positive: bool
    d3_positive: bool
    d_positive: bool
    daily_close: float
    ema_21: float
    atr_1d: float


def _is_positive_number(value: Optional[float]) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def ema_series(closes: Sequence[float], span: int) -> Optional[tuple[float, ...]]:
    """以 SMA 起算的 EMA（定義同 `psq_engine._fast_ema`）。

    回傳自索引 `span - 1` 起、每個收盤各一個值；根數少於 `3 * span`，
    或任一收盤非有限值／<= 0 時回傳 None。
    """
    if span < 1 or len(closes) < EMA_WARMUP_MULT * span:
        return None
    if not all(_is_positive_number(value) for value in closes):
        return None
    alpha = 2.0 / (span + 1)
    ema = math.fsum(closes[:span]) / span
    values = [ema]
    for close in closes[span:]:
        ema += alpha * (close - ema)
        values.append(ema)
    return tuple(values)


def is_tier2_positive(state: Optional[TimeframeState]) -> Optional[bool]:
    """單一時間框架是否正向；缺資料或動能非有限值回傳 None。"""
    if state is None or not math.isfinite(state.momentum_value):
        return None
    return bool(
        state.green_dot
        or state.turbo
        or (state.is_squeezing and state.momentum_value > 0)
    )


def _is_breakout(matrix: PsqMatrix) -> bool:
    result = evaluate_squeeze_entry(matrix, None)
    return result.status == STATUS_ENTRY and result.tier in _BREAKOUT_TIERS


def evaluate_tier2_signal(
    matrix: Optional[PsqMatrix],
    *,
    bars: Optional[Tier2DailyBars],
    atr_1d: Optional[float],
    spot: Optional[float],
) -> tuple[Optional[Tier2Signal], str]:
    """判定 Tier 2 訊號；回傳 (訊號, 拒絕原因)，成立時原因為空字串。"""
    if not matrix:
        return None, "缺少多時間框架擠壓資料"
    w, d3, d = matrix.get("W"), matrix.get("3D"), matrix.get("D")
    w_positive = is_tier2_positive(w)
    d3_positive = is_tier2_positive(d3)
    d_positive = is_tier2_positive(d)
    if (
        w is None
        or d is None
        or w_positive is None
        or d3_positive is None
        or d_positive is None
    ):
        return None, "W／3D／D 擠壓資料不完整"
    if bars is None or not bars.dates or not bars.closes:
        return None, "缺少已收盤日線資料"
    if d.bar_ts[:10] != bars.dates[-1].isoformat():
        return None, "D 擠壓資料與日線最後交易日不一致"
    if atr_1d is None or not _is_positive_number(atr_1d):
        return None, "缺少日線 ATR"
    if spot is None or not _is_positive_number(spot):
        return None, "缺少即時現價"
    ema_values = ema_series(bars.closes, EMA_SPAN)
    if ema_values is None:
        return None, "日線根數不足或收盤價異常，無法計算 21 EMA"

    daily_close = bars.closes[-1]
    if not (abs(d.last_close - daily_close) <= daily_close * MAX_D_CLOSE_DEVIATION):
        return None, "D 擠壓收盤價與日線收盤價不一致"

    positives = sum((w_positive, d3_positive, d_positive))
    if positives < TIER2_MIN_HTF_POSITIVE:
        return (
            None,
            f"W／3D／D 僅 {positives} 個時間框架正向，未達 {TIER2_MIN_HTF_POSITIVE} 個",
        )
    ema_21 = ema_values[-1]
    if daily_close < ema_21:
        return None, "前一日收盤低於 21 EMA"
    if spot < ema_21:
        return None, "現價低於 21 EMA"

    # 兩種子類型同時成立時取突破型（單檔上限 1.5%）
    if _is_breakout(matrix):
        subtype = Tier2Subtype.HIGH_COMPRESSION_BREAKOUT
    elif d.momentum_value > 0 and w.momentum_color != "Red" and spot <= ema_21 + atr_1d:
        subtype = Tier2Subtype.MTF_PS_PULLBACK
    else:
        return None, "不符合高度壓縮突破或回踩條件"

    return (
        Tier2Signal(
            subtype=subtype,
            w_positive=w_positive,
            d3_positive=d3_positive,
            d_positive=d_positive,
            daily_close=daily_close,
            ema_21=ema_21,
            atr_1d=atr_1d,
        ),
        "",
    )
