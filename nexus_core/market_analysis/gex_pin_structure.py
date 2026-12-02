"""GEX 結構純計算：帶號價差、Pin Magnet、失效／加速線、熱力圖檔位挑選。

純呈現 leaf：不改任何引擎閘門，所有門檻皆為具名常數（PRE_CALIBRATION）。
所有 % 一律以「呼叫端傳入的同一個 spot」為分母，經 ``signed_pct`` 計算。
資料不足時回 None（無推薦），不補預設值。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Mapping, Optional

from market_analysis.room_threshold import (
    _DAILY_NOISE_STOP_ATR_1D_MULT,
    _ROOM_STOP_ATR_15M_MULTIPLIER,
    is_valid_daily_atr,
)

SUPPORT_FAILURE_MAX_DIST_PCT: float = 2.0  # PRE_CALIBRATION／僅呈現
PUTWALL_ACCEL_MIN_DIST_PCT: float = 3.0  # PRE_CALIBRATION／僅呈現
SPOT_STRIKE_MAX_DIST_PCT: float = (
    1.0  # PRE_CALIBRATION：現價視為落在某履約價上的最大距離
)
GEX_NEUTRAL_ABS: float = 50_000.0  # PRE_CALIBRATION：|淨 GEX| ≤ 此值視為中性
HEATMAP_MIN_ROWS: int = 6
HEATMAP_MAX_ROWS: int = 8
HEATMAP_NOISE_RATIO: float = (
    0.2  # PRE_CALIBRATION：非錨點低於已選列最大 |GEX|×此值視為雜訊
)


def _finite(x: Optional[float]) -> bool:
    return x is not None and math.isfinite(x)


def _valid_atr_15m(atr: Optional[float]) -> bool:
    return atr is not None and math.isfinite(atr) and atr > 0


def signed_pct(target: float, spot: float) -> Optional[float]:
    """帶號價差 % = (target − spot)/spot × 100；spot<=0 或非有限值回 None。"""
    if not (_finite(target) and _finite(spot)) or spot <= 0:
        return None
    return (target - spot) / spot * 100.0


def fmt_signed_pct(pct: Optional[float]) -> str:
    """強制帶號：``+5.26%``、``-6.77%``、``+0.00%``；None → ``—``。"""
    if pct is None or not math.isfinite(pct):
        return "—"
    if round(pct, 2) == 0:
        return "+0.00%"
    return f"{pct:+.2f}%"


def find_pin_magnet(
    profile: Mapping[float, float], spot: float, atr_1d: Optional[float]
) -> Optional[float]:
    """[spot−ATR₁D, spot+ATR₁D] 內 GEX>0 且最大的履約價；ATR₁D 無效或無正 GEX 回 None。"""
    if atr_1d is None or not is_valid_daily_atr(atr_1d):
        return None
    if not _finite(spot) or spot <= 0:
        return None
    lo, hi = spot - atr_1d, spot + atr_1d
    best: Optional[float] = None
    best_gex = 0.0
    for k, v in profile.items():
        if not (_finite(k) and _finite(v)) or v <= 0:
            continue
        if k < lo or k > hi:
            continue
        if (
            best is None
            or v > best_gex
            or (v == best_gex and abs(k - spot) < abs(best - spot))
        ):
            best, best_gex = k, v
    return best


def support_failure_line(strike: float, atr_15m: Optional[float]) -> Optional[float]:
    """支撐失效線 = K − 0.5×ATR₁₅ₘ；ATR₁₅ₘ 無效回 None。"""
    if not _valid_atr_15m(atr_15m) or not _finite(strike):
        return None
    assert atr_15m is not None
    return strike - _ROOM_STOP_ATR_15M_MULTIPLIER * atr_15m


def putwall_acceleration_line(
    strike: float, atr_1d: Optional[float]
) -> Optional[float]:
    """PutWall 加速線 = K − 0.25×ATR₁D；ATR₁D 無效回 None。"""
    if atr_1d is None or not is_valid_daily_atr(atr_1d) or not _finite(strike):
        return None
    return strike - _DAILY_NOISE_STOP_ATR_1D_MULT * atr_1d


@dataclass(frozen=True)
class LevelLine:
    kind: Literal["失效", "加速"]
    price: float


def level_line(
    strike: float,
    strike_gex: Optional[float],
    spot: float,
    *,
    atr_15m: Optional[float],
    atr_1d: Optional[float],
    is_put_wall: bool,
) -> Optional[LevelLine]:
    """依該履約價自己的 GEX 與距離，決定失效線／加速線／無線。"""
    if strike_gex is None or not math.isfinite(strike_gex):
        return None
    pct = signed_pct(strike, spot)
    if pct is None:
        return None
    if strike_gex > 0 and strike < spot and abs(pct) < SUPPORT_FAILURE_MAX_DIST_PCT:
        price = support_failure_line(strike, atr_15m)
        return LevelLine("失效", price) if price is not None else None
    if is_put_wall and strike_gex < 0 and abs(pct) > PUTWALL_ACCEL_MIN_DIST_PCT:
        price = putwall_acceleration_line(strike, atr_1d)
        return LevelLine("加速", price) if price is not None else None
    return None


def spot_strike(profile: Mapping[float, float], spot: float) -> Optional[float]:
    """距 spot 不到 1% 的最近履約價，否則 None。"""
    best: Optional[float] = None
    best_d = 0.0
    for k, v in profile.items():
        if not _finite(v):
            continue
        pct = signed_pct(k, spot)
        if pct is None or abs(pct) >= SPOT_STRIKE_MAX_DIST_PCT:
            continue
        d = abs(k - spot)
        if best is None or d < best_d:
            best, best_d = k, d
    return best


def select_heatmap_strikes(
    profile: Mapping[float, float],
    spot: float,
    anchors: Mapping[str, Optional[float]],
) -> list[float]:
    """挑熱力圖檔位（由高到低）：錨點必收，其餘依 |GEX| 補位至 6–8 列。"""
    clean: dict[float, float] = {
        k: v for k, v in profile.items() if _finite(k) and _finite(v)
    }
    anchor_set: set[float] = set()
    for val in anchors.values():
        if val is not None and math.isfinite(val) and val > 0 and val in clean:
            anchor_set.add(val)
    selected: list[float] = sorted(anchor_set)
    if anchor_set:
        lo, hi = min(anchor_set), max(anchor_set)
    else:
        lo = hi = spot

    def _dist(k: float) -> float:
        return max(lo - k, k - hi, 0.0)

    in_range = sorted(
        (k for k in clean if k not in anchor_set and lo <= k <= hi),
        key=lambda k: (-abs(clean[k]), abs(k - spot)),
    )
    max_abs = max((abs(clean[k]) for k in selected), default=0.0)
    for k in in_range:
        if len(selected) >= HEATMAP_MAX_ROWS:
            break
        if abs(clean[k]) >= HEATMAP_NOISE_RATIO * max_abs:
            selected.append(k)
            max_abs = max(max_abs, abs(clean[k]))
    if len(selected) < HEATMAP_MIN_ROWS:
        chosen = set(selected)
        rest = [k for k in in_range if k not in chosen]
        outside = sorted(
            (k for k in clean if k not in anchor_set and not (lo <= k <= hi)),
            key=lambda k: (_dist(k), -abs(clean[k])),
        )
        for k in rest + outside:
            if len(selected) >= HEATMAP_MIN_ROWS:
                break
            selected.append(k)
    return sorted(selected, reverse=True)
