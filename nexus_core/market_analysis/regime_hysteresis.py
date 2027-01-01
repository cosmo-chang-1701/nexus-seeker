"""以正規盤收盤緩衝重播體制 A↔B 非對稱遲滯與體制 C 的狀態機（純函式）。

狀態一律由原始收盤紀錄重播，不另行持久化。緩衝單位為百分點。
缺值一律 fail-closed：缺 VTS 或 HY 層級不得停留在遲滯警戒態。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Iterable, Literal, Optional, Sequence

from market_analysis.hy_oas_throttle import TIER_NORMAL
from market_analysis.regime_allocation import (
    AGGRESSIVE_MAX_VTS,
    CRITICAL_BUFFER_PCT,
    RegimeClose,
    RegimeName,
)

# 體制 A 單日微破仍可停留在遲滯警戒態的緩衝下限（百分點，含）
DOWNGRADE_BUFFER_PCT = -0.35
# 體制 B 回到體制 A 所需的收盤緩衝（百分點，含）
REENTRY_BUFFER_PCT = CRITICAL_BUFFER_PCT

_EPS = 1e-9

RegimePhase = Literal["A", "A_HALF", "AB_ALERT", "B", "B_HOLD", "B_PENDING", "C"]
StateStatus = Literal["FRESH", "STALE", "EMPTY", "UNREADABLE"]


@dataclass(frozen=True)
class RegimeStateSnapshot:
    """收盤體制狀態。

    `prev_regime` 為最後一次有效收盤之前的體制；`below_flip_streak` 為連續收在
    Flip 下方的收盤數；`since` 為現行體制起始日；`as_of` 為最後一次有效資料日。
    """

    status: StateStatus
    regime: Optional[RegimeName]
    phase: Optional[RegimePhase]
    prev_regime: Optional[RegimeName]
    below_flip_streak: int
    since: Optional[date]
    as_of: Optional[date]
    reasons: tuple[str, ...]


def unreadable_state(reason: str) -> RegimeStateSnapshot:
    return RegimeStateSnapshot("UNREADABLE", None, None, None, 0, None, None, (reason,))


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _transition(
    base: RegimeName, buffer: float, streak: int, row: RegimeClose
) -> tuple[RegimeName, RegimePhase, str]:
    """由前態與單一收盤推得新狀態；`base` 只區分 A 與非 A。"""
    buf_txt = f"收盤緩衝 {buffer:+.2f}%"
    if buffer >= REENTRY_BUFFER_PCT - _EPS:
        return "A", "A", f"{buf_txt} ≥ {REENTRY_BUFFER_PCT:+.2f}%：體制 A"
    if buffer >= -_EPS:
        if base == "A":
            return "A", "A_HALF", f"{buf_txt} 未達 {REENTRY_BUFFER_PCT:+.2f}%：縮半區"
        return (
            "B",
            "B_HOLD",
            f"{buf_txt} 未達 {REENTRY_BUFFER_PCT:+.2f}%：維持體制 B",
        )
    if base == "A":
        vts = _finite(row.vts_ratio)
        if (
            buffer >= DOWNGRADE_BUFFER_PCT - _EPS
            and streak == 1
            and vts is not None
            and vts <= AGGRESSIVE_MAX_VTS + _EPS
            and row.hy_oas_tier == TIER_NORMAL
        ):
            return "A", "AB_ALERT", f"{buf_txt} 單日微破：遲滯警戒態"
        return "B", "B", f"{buf_txt} 跌破 Flip 且不符遲滯條件：降級體制 B"
    return "B", "B", f"{buf_txt} 位於 Flip 下方：體制 B"


def replay_regime_state(
    closes: Sequence[RegimeClose],
    *,
    latest_expected: date,
    is_trading_day: Callable[[date], bool],
    intraday_c_dates: Iterable[date] = (),
) -> RegimeStateSnapshot:
    """依日期重播收盤序列。

    `intraday_c_dates` 當日視為體制 C；晚於 `latest_expected` 者為當日盤中 C。
    UNKNOWN 或緩衝缺值的列不改變狀態，也不重置跌破天數。
    """
    rows: dict[date, RegimeClose] = {}
    for item in closes:
        if item.trade_date > latest_expected or not is_trading_day(item.trade_date):
            continue
        if item.trade_date in rows:
            return unreadable_state("體制收盤紀錄出現重複日期")
        rows[item.trade_date] = item
    c_dates = {d for d in intraday_c_dates if is_trading_day(d)}

    regime: Optional[RegimeName] = None
    phase: Optional[RegimePhase] = None
    prev: Optional[RegimeName] = None
    streak = 0
    since: Optional[date] = None
    as_of: Optional[date] = None
    reason: Optional[str] = None

    for day in sorted(set(rows) | {d for d in c_dates if d <= latest_expected}):
        row = rows.get(day)
        buffer = (
            None
            if row is None or row.regime == "UNKNOWN"
            else _finite(row.spx_buffer_pct)
        )
        if buffer is not None:
            streak = streak + 1 if buffer < -_EPS else 0

        new_regime: RegimeName
        new_phase: RegimePhase
        if day in c_dates or (row is not None and row.regime == "C"):
            new_regime, new_phase, reason = "C", "C", "體制 C 當日生效"
        elif row is None or buffer is None:
            continue
        else:
            base = regime if regime is not None else row.regime
            new_regime, new_phase, reason = _transition(base, buffer, streak, row)

        prev = regime
        if new_regime != regime:
            since = day
        regime, phase, as_of = new_regime, new_phase, day

    latest_known = as_of == latest_expected
    current_c = sorted(d for d in c_dates if d > latest_expected)
    if current_c:
        prev = regime
        if regime != "C":
            since = current_c[0]
        regime, phase, as_of = "C", "C", current_c[-1]
        reason = "盤中出現體制 C"
        latest_known = True

    status: StateStatus
    if latest_known:
        status = "FRESH"
    elif not closes and regime is None:
        status = "EMPTY"
    else:
        status = "STALE"
    return RegimeStateSnapshot(
        status,
        regime,
        phase,
        prev,
        streak,
        since,
        as_of,
        () if reason is None else (reason,),
    )
