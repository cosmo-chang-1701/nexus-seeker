"""推播引擎 CC 開倉合約篩選（純函式）。

只做篩選與建議，不下單、不做 I/O、不呼叫 `now()`。所有輸入皆 fail-closed：
None／NaN／±inf／bool 一律視為無效，缺值永遠不當 0。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Optional

from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

CC_OPEN_IV_MIN_PCT: float = 45.0
CC_OPEN_IV_MAX_PCT: float = 85.0
CC_OPEN_IV_MIN_PCT_LOW_VIX: float = 35.0
CC_OPEN_IV_VIX_THRESHOLD: float = 20.0
CC_OPEN_DTE_MIN: int = 25
CC_OPEN_DTE_MAX: int = 35
CC_OPEN_DELTA_MIN: float = 0.20
CC_OPEN_DELTA_MAX: float = 0.25
_EPS: float = 1e-9
_SHARES_PER_CONTRACT: int = 100


def cc_open_iv_floor_pct(vix: object) -> float:
    """依 VIX 決定 CC 開倉 IV 下限（%）：VIX 缺值／無效一律採嚴格 45%。"""
    v = _finite(vix)
    if v is None or v <= 0.0:
        return CC_OPEN_IV_MIN_PCT
    if v < CC_OPEN_IV_VIX_THRESHOLD - _EPS:
        return CC_OPEN_IV_MIN_PCT_LOW_VIX
    return CC_OPEN_IV_MIN_PCT


def _delta_bounds(profile: RegimeRiskProfile) -> tuple[float, float]:
    """開倉 Delta 區間；基準版沿用本模組常數。"""
    if profile.name == REGIME_PROFILE_CONSERVATIVE.name:
        return CC_OPEN_DELTA_MIN, CC_OPEN_DELTA_MAX
    return profile.cc_open_delta_min, profile.cc_open_delta_max


def _no_match_reason(
    vix: object, floor: float, delta_min: float, delta_max: float
) -> str:
    v = _finite(vix)
    if v is None or v <= 0.0:
        note = f"VIX 缺值或無效，採嚴格 IV 下限 {floor:.0f}%"
    elif v < CC_OPEN_IV_VIX_THRESHOLD - _EPS:
        note = f"VIX {v:.2f} < {CC_OPEN_IV_VIX_THRESHOLD:.1f}，IV 下限 {floor:.0f}%"
    else:
        note = f"VIX {v:.2f} ≥ {CC_OPEN_IV_VIX_THRESHOLD:.1f}，IV 下限 {floor:.0f}%"
    return (
        f"無合約同時符合 DTE {CC_OPEN_DTE_MIN}–{CC_OPEN_DTE_MAX}、Delta "
        f"{delta_min:.2f}–{delta_max:.2f}、"
        f"IV {floor:.0f}%–{CC_OPEN_IV_MAX_PCT:.0f}%（{note}）與單腳 Call 條件"
    )


@dataclass(frozen=True)
class CcCandidate:
    """候選合約；iv_pct 為百分比（例如 55.0）。"""

    expiry: date
    strike: float
    opt_type: str
    delta: Optional[float]
    iv_pct: Optional[float]
    bid: Optional[float]
    ask: Optional[float]


@dataclass(frozen=True)
class CcContractPick:
    """篩選結果；contract 為 None 時 contracts 為 0，reasons 說明原因。"""

    contract: Optional[CcCandidate]
    contracts: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class _Eligible:
    candidate: CcCandidate
    dte: int
    strike: float
    delta: float
    iv_pct: float


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _within(value: float, low: float, high: float) -> bool:
    return low - _EPS <= value <= high + _EPS


def _eligible(
    candidate: CcCandidate,
    today: date,
    iv_floor: float,
    delta_min: float,
    delta_max: float,
) -> Optional[_Eligible]:
    if str(candidate.opt_type).upper() != "CALL":
        return None
    dte = (candidate.expiry - today).days
    if not CC_OPEN_DTE_MIN <= dte <= CC_OPEN_DTE_MAX:
        return None
    strike = _finite(candidate.strike)
    if strike is None or strike <= 0.0:
        return None
    iv = _finite(candidate.iv_pct)
    if iv is None or not _within(iv, iv_floor, CC_OPEN_IV_MAX_PCT):
        return None
    delta = _finite(candidate.delta)
    if delta is None or not _within(delta, delta_min, delta_max):
        return None
    bid = _finite(candidate.bid)
    ask = _finite(candidate.ask)
    if bid is None or ask is None or bid <= 0.0 or ask < bid:
        return None
    return _Eligible(candidate, dte, strike, delta, iv)


def _reject(reason: str) -> CcContractPick:
    return CcContractPick(None, 0, (reason,))


def select_cc_contract(
    candidates: Sequence[CcCandidate],
    *,
    today: date,
    spot: Optional[float],
    call_wall: Optional[float],
    unlock_full_cc: bool,
    shares: Optional[float],
    vix: Optional[float] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> CcContractPick:
    """挑選 CC 開倉合約：履約價最近 CallWall，其次 DTE 較短、履約價較高。"""
    if unlock_full_cc is not True:
        return _reject("未解鎖完整 CC（unlock_full_cc 非 True），不開新 CC")
    share_f = _finite(shares)
    if share_f is None or share_f < 0.0:
        return _reject("持股數量缺值（fail-closed）")
    share_count = math.floor(share_f)
    if share_count < _SHARES_PER_CONTRACT:
        return _reject(f"持股 {share_count} 股不足 100 股（零股禁開 CC）")
    spot_f = _finite(spot)
    if spot_f is None or spot_f <= 0.0:
        return _reject("現價缺失或無效（fail-closed）")
    wall = _finite(call_wall)
    if wall is None or wall <= 0.0:
        return _reject("CallWall 缺失或無效（fail-closed）")

    floor = cc_open_iv_floor_pct(vix)
    delta_min, delta_max = _delta_bounds(profile)
    pool = [
        e
        for c in candidates
        if (e := _eligible(c, today, floor, delta_min, delta_max)) is not None
    ]
    if not pool:
        return _reject(_no_match_reason(vix, floor, delta_min, delta_max))
    best = min(pool, key=lambda e: (abs(e.strike - wall), e.dte, -e.strike))
    reason = (
        f"選定 {best.candidate.expiry.isoformat()} ${best.strike:.2f}C："
        f"DTE {best.dte}、Delta {best.delta:.2f}、IV {best.iv_pct:.1f}%、"
        f"距 CallWall ${wall:.2f} 差 ${abs(best.strike - wall):.2f}"
    )
    return CcContractPick(
        best.candidate, share_count // _SHARES_PER_CONTRACT, (reason,)
    )
