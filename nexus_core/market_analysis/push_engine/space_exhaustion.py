"""Tier 1「空間耗盡」判定純函式（供汰弱排序與優先輪動候選通知）。

當日成立 = 到首道壓力的 R/R < 0.5（嚴格）且日線動能轉弱。只作排序與通知，
不產生任何賣出指示。任何缺值一律回傳「資料缺漏」（None），由呼叫端保持原狀態。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from market_analysis.push_engine.entry_geometry import effective_ceiling, first_wall_rr
from market_analysis.push_engine.position_tiers import (
    TIER2_STOP_FLOOR_RATIO,
    compute_tier2_stop,
)
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.push_engine.tier2_signal import ema_series

SPACE_RR_MIN: float = 0.5
SPACE_STREAK_MIN: int = 2
SPACE_SWING_SESSIONS: int = 10
EMA8_SPAN: int = 8
EMA8_STREAK_MIN: int = 2

BASIS_CALL_WALL = "CallWall DTE>=5"
BASIS_STO_CAP = "已確認 STO 硬封頂"

# `analyze_psq` 的動能柱顏色 → 轉弱描述；其餘顏色（回升或零軸）不算轉弱
_FADING_LABELS: dict[str, str] = {"DarkBlue": "減速", "Red": "轉負"}
_EPS = 1e-9


@dataclass(frozen=True)
class Ceiling:
    price: float
    basis: str


@dataclass(frozen=True)
class SpaceDetail:
    """當日成立時的卡片數值。"""

    rr: float
    ceiling: Ceiling
    close: float
    risk: float
    fading: str


@dataclass(frozen=True)
class SpaceEvaluation:
    """`exhausted` 為 None 代表資料缺漏（不得視為未耗盡）。"""

    exhausted: Optional[bool]
    detail: Optional[SpaceDetail] = None
    gap: str = ""


def fading_label(momentum_color: Optional[str]) -> Optional[str]:
    return None if momentum_color is None else _FADING_LABELS.get(momentum_color)


def space_risk(
    close: float, atr_1d: Optional[float], swing_low: Optional[float]
) -> Optional[float]:
    """以收盤價為進場價的日線停損距離（§2.27 公式，不套最小寬度與通道停損）。

    10 日低點不低於收盤時，改用收盤 x 0.915 作結構低點；不使用持倉現有停損。
    """
    if swing_low is None or not math.isfinite(swing_low) or swing_low <= 0:
        return None
    low = swing_low if swing_low < close else close * TIER2_STOP_FLOOR_RATIO
    stop = compute_tier2_stop(close, atr_1d, low)
    if stop is None:
        return None
    risk = close - stop
    return risk if risk > 0 else None


def resolve_ceiling(
    call_wall: Optional[float],
    sto_caps: Sequence[StoCapRecord],
    close: float,
    trade_date: date,
) -> Optional[Ceiling]:
    # 本判定在收盤後執行：當日到期的硬封頂已失效，只計到期日晚於交易日者
    first_live = trade_date + timedelta(days=1)
    price = effective_ceiling(call_wall, sto_caps, close, as_of=first_live)
    if price is None or call_wall is None:
        return None
    # 收盤恰好停在硬封頂上（共用函式只取現價上方者）：空間為 0
    if any(
        cap.is_hard_cap
        and cap.expiry >= first_live.isoformat()
        and abs(cap.strike - close) <= _EPS
        for cap in sto_caps
    ) and not (price < close - _EPS):
        return Ceiling(close, BASIS_STO_CAP)
    return Ceiling(price, BASIS_STO_CAP if price < call_wall else BASIS_CALL_WALL)


def evaluate_space(
    *,
    close: float,
    atr_1d: Optional[float],
    swing_low: Optional[float],
    fading: str,
    ceiling: Optional[Ceiling],
) -> SpaceEvaluation:
    """動能已轉弱時的當日判定（動能未轉弱者呼叫端直接視為未成立）。"""
    risk = space_risk(close, atr_1d, swing_low)
    if risk is None:
        return SpaceEvaluation(None, gap="日線 ATR 或 10 日低點")
    if ceiling is None:
        return SpaceEvaluation(None, gap="CallWall DTE>=5")
    # 收盤恰好停在上緣代表沒有空間（R/R 0）；上緣低於收盤才是資料問題
    at_ceiling = abs(ceiling.price - close) <= _EPS
    rr = 0.0 if at_ceiling else first_wall_rr(close, risk, ceiling.price)
    if rr is None:
        return SpaceEvaluation(None, gap="上緣低於收盤")
    if not rr < SPACE_RR_MIN - _EPS:
        return SpaceEvaluation(False)
    return SpaceEvaluation(True, SpaceDetail(rr, ceiling, close, risk, fading))


def next_space_streak(
    stored: Optional[int],
    last_eval_date: Optional[str],
    trade_date: date,
    previous_trading_date: date,
    exhausted: bool,
    opened_date: Optional[date] = None,
) -> Optional[int]:
    """本交易日應寫入的連續天數；None 代表本日已評估、不得改動。

    開倉日晚於前一交易日代表重新建倉，不承接已存天數。
    """
    if last_eval_date == trade_date.isoformat():
        return None
    if not exhausted:
        return 0
    same_lifetime = opened_date is None or opened_date <= previous_trading_date
    if (
        same_lifetime
        and last_eval_date == previous_trading_date.isoformat()
        and stored
        and stored > 0
    ):
        return stored + 1
    return 1


def next_ema8_streak(
    *,
    closes: Sequence[float],
    dates: Sequence[date],
    opened_date: date,
    stored: Optional[int],
    last_eval_date: Optional[str],
    previous_trading_date: date,
) -> Optional[int]:
    """開倉日以來收盤連續低於 8 EMA 的天數（末筆為本交易日）。

    前一交易日已評估且開倉日不晚於該日者沿用已存天數遞增（歷史日線修正不改寫結果）；
    否則自日線回算。資料不足或本日已評估回 None（不得改動）。
    """
    if not closes or len(closes) != len(dates):
        return None
    if last_eval_date == dates[-1].isoformat():
        return None
    ema = ema_series(closes, EMA8_SPAN)
    if ema is None:
        return None
    offset = len(closes) - len(ema)
    if not closes[-1] < ema[-1] - _EPS:
        return 0
    if (
        opened_date <= previous_trading_date
        and last_eval_date == previous_trading_date.isoformat()
        and stored is not None
    ):
        return max(stored, 0) + 1
    streak = 0
    for index in range(len(closes) - 1, offset - 1, -1):
        if dates[index] < opened_date or not closes[index] < ema[index - offset] - _EPS:
            break
        streak += 1
    return streak


def fresh_flag(
    streak: Optional[int],
    eval_date: Optional[str],
    latest_completed_date: Optional[str],
    minimum: int,
) -> Optional[bool]:
    """只有評估日為最近一個已收盤交易日才給旗標，否則 None（未知）。"""
    if (
        streak is None
        or latest_completed_date is None
        or eval_date != latest_completed_date
    ):
        return None
    return streak >= minimum


def space_card_lines(
    detail: SpaceDetail, streak: int, cc_flag: Optional[bool]
) -> tuple[str, ...]:
    """通知內文（順序固定）；不含任何賣出指示或股數。"""
    lines = [
        f"首道壓力 R/R {math.floor(detail.rr * 100) / 100:.2f}x（低於 {SPACE_RR_MIN}x）："
        f"上緣 ${detail.ceiling.price:,.2f}（{detail.ceiling.basis}），"
        f"收盤 ${detail.close:,.2f}，日線風險距離 ${detail.risk:,.2f}",
        f"日線動能：{detail.fading}",
        f"連續 {streak} 個交易日成立",
        "僅供輪動排序參考，非賣出指示",
    ]
    if cc_flag is True:
        lines.append("備兌排除：持有未平倉的 Covered Call，平倉前此部位排除於輪動之外")
    elif cc_flag is None:
        lines.append(
            "備兌排除：無法確認有無未平倉的 Covered Call，若有，平倉前此部位排除於輪動之外"
        )
    return tuple(lines)
