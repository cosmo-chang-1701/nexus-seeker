"""推播引擎 Long Call 選約篩選（純函式）。

只做篩選、排序與口數建議，不下單、不做 I/O、不呼叫 `now()`／`today()`。
所有輸入 fail-closed：None／NaN／±inf／bool 一律視為無效，缺值永遠不當 0。
本模組不匯入 long_call_gate／long_call_exits；單筆上限由呼叫端傳入。

規格（D-S6-9，均為 PRE_CALIBRATION）：
- DTE 60–120（含端點）才推薦新倉；< 45 一律淘汰（代碼 BLOCKED_DTE_UNDER_45，
  禁降級）；45–59 與 > 120 不推薦新倉。
- 履約價須 ≤ DTE≥5 CallWall；現價上方有負 Gamma 泥淖時取兩者較低者為上限。
  CallWall 缺值、泥淖有無未知或泥淖價位無效一律淘汰。牆位由呼叫端傳入。
- Delta 0.45–0.65（含端點）才推薦；0.30–0.45 與 > 0.65 不推薦。
- Delta < 0.30 為深價外，預設淘汰；僅在 allow_deep_otm_exception=True 且
  該筆權利金 ≤ NAV 的 0.25%（NAV 須為有限正數，否則破例不成立）時破例入選，且排在一般合約之後。
- 僅限單腿 Call；put 與其他型別一律排除。
- 權利金以 ask × 100 計；口數 = floor(單筆上限 / (ask × 100))。
- 排序（建議預設）：|delta − 0.55|、|DTE − 90|、ask 由小到大。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Optional

# PRE_CALIBRATION D-S6-9
LONG_CALL_DTE_MIN: int = 60
LONG_CALL_DTE_MAX: int = 120
LONG_CALL_DTE_HARD_MIN: int = 45
LONG_CALL_DELTA_MIN: float = 0.45
LONG_CALL_DELTA_MAX: float = 0.65
LONG_CALL_DELTA_FLOOR: float = 0.30
LONG_CALL_DELTA_TARGET: float = 0.55
LONG_CALL_DTE_TARGET: int = 90
LONG_CALL_DEEP_OTM_EXCEPTION_MAX_PCT_NAV: float = 0.25
LONG_CALL_BLOCKED_DTE_UNDER_45: str = "BLOCKED_DTE_UNDER_45"
_EPS: float = 1e-9
_SHARES_PER_CONTRACT: int = 100
_CALL_TYPES: frozenset[str] = frozenset({"CALL", "C"})


@dataclass(frozen=True)
class LongCallCandidate:
    """候選合約。"""

    expiry: date
    strike: float
    opt_type: str
    delta: Optional[float]
    bid: Optional[float]
    ask: Optional[float]


@dataclass(frozen=True)
class LongCallPick:
    """入選合約；deep_otm_exception 為 True 表示深價外破例。"""

    candidate: LongCallCandidate
    dte: int
    contracts: int
    premium_total_usd: float
    deep_otm_exception: bool = False
    reason: str = ""


@dataclass(frozen=True)
class LongCallScreenResult:
    best: Optional[LongCallPick]
    ranked: tuple[LongCallPick, ...]
    rejected_reasons: tuple[str, ...]
    blocked_codes: tuple[str, ...] = ()


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _label(c: LongCallCandidate) -> str:
    strike = _finite(c.strike)
    s = f"${strike:.2f}" if strike is not None else "履約價無效"
    return f"{c.expiry.isoformat()} {s}"


def _strike_ceiling(
    dte5_call_wall: Optional[float],
    has_swamp: Optional[bool],
    swamp_strike: Optional[float],
) -> tuple[Optional[float], str]:
    """回傳 (履約價上限, 上限名稱)；上限不可判定時為 (None, 淘汰理由)。"""
    wall = _finite(dte5_call_wall)
    if wall is None or wall <= 0.0:
        return None, "DTE≥5 CallWall 缺值或無效（fail-closed）"
    if not isinstance(has_swamp, bool):
        return None, "現價上方有無負 Gamma 泥淖未知（fail-closed）"
    if not has_swamp:
        if swamp_strike is not None:
            return None, "負 Gamma 泥淖資料自相矛盾（fail-closed）"
        return wall, "DTE≥5 CallWall"
    swamp = _finite(swamp_strike)
    if swamp is None or swamp <= 0.0:
        return None, "負 Gamma 泥淖價位缺值或無效（fail-closed）"
    if swamp < wall:
        return swamp, "負 Gamma 泥淖"
    return wall, "DTE≥5 CallWall"


def _evaluate(
    c: LongCallCandidate,
    today: date,
    cap: float,
    nav: Optional[float],
    allow_exception: bool,
    ceiling: Optional[float],
    ceiling_name: str,
) -> tuple[Optional[LongCallPick], Optional[str]]:
    """回傳 (入選, None) 或 (None, 淘汰理由)。"""
    label = _label(c)
    if str(c.opt_type).strip().upper() not in _CALL_TYPES:
        return None, f"{label}：非 Call（僅限單腿 Call）"
    strike = _finite(c.strike)
    if strike is None or strike <= 0.0:
        return None, f"{label}：履約價缺值或無效"
    dte = (c.expiry - today).days
    if dte < LONG_CALL_DTE_HARD_MIN:
        return None, (
            f"{label}：DTE {dte} < {LONG_CALL_DTE_HARD_MIN}，一律淘汰"
            f"（{LONG_CALL_BLOCKED_DTE_UNDER_45}）"
        )
    if dte < LONG_CALL_DTE_MIN:
        return None, (
            f"{label}：DTE {dte} 介於 {LONG_CALL_DTE_HARD_MIN}–"
            f"{LONG_CALL_DTE_MIN - 1}，不推薦新倉"
        )
    if dte > LONG_CALL_DTE_MAX:
        return None, f"{label}：DTE {dte} > {LONG_CALL_DTE_MAX}，不推薦新倉"
    if ceiling is None:
        return None, f"{label}：{ceiling_name}"
    if strike > ceiling + _EPS:
        return None, f"{label}：履約價高於{ceiling_name} ${ceiling:.2f}"
    delta = _finite(c.delta)
    if delta is None:
        return None, f"{label}：Delta 缺值或無效（fail-closed）"
    bid = _finite(c.bid)
    ask = _finite(c.ask)
    if bid is None or ask is None or bid <= 0.0 or ask <= 0.0:
        return None, f"{label}：bid／ask 缺值或無效（fail-closed）"
    if ask < bid:
        return None, f"{label}：ask {ask:.2f} 低於 bid {bid:.2f}（報價異常）"
    per_contract = ask * _SHARES_PER_CONTRACT
    if delta <= 0.0:
        return None, f"{label}：Delta {delta:.2f} 無效（須為正）"
    deep = delta < LONG_CALL_DELTA_FLOOR - _EPS
    if deep:
        if not allow_exception:
            return None, (
                f"{label}：Delta {delta:.2f} < {LONG_CALL_DELTA_FLOOR:.2f}，深價外淘汰"
            )
    elif delta < LONG_CALL_DELTA_MIN - _EPS:
        return None, (
            f"{label}：Delta {delta:.2f} 介於 {LONG_CALL_DELTA_FLOOR:.2f}–"
            f"{LONG_CALL_DELTA_MIN:.2f}，不推薦"
        )
    elif delta > LONG_CALL_DELTA_MAX + _EPS:
        return None, f"{label}：Delta {delta:.2f} > {LONG_CALL_DELTA_MAX:.2f}，不推薦"
    contracts = math.floor((cap + _EPS) / per_contract)
    if contracts < 1:
        return None, (
            f"{label}：單口權利金 ${per_contract:.2f} 超過單筆上限 ${cap:.2f}"
        )
    if deep:
        nav_f = _finite(nav)
        if nav_f is None or nav_f <= 0.0:
            return (
                None,
                f"{label}：Delta {delta:.2f} 深價外，NAV 缺值或無效，破例不成立",
            )
        nav_cap = nav_f * LONG_CALL_DEEP_OTM_EXCEPTION_MAX_PCT_NAV / 100.0
        if per_contract > nav_cap + _EPS:
            return None, (
                f"{label}：Delta {delta:.2f} 深價外，權利金 ${per_contract:.2f} "
                f"超過 NAV {LONG_CALL_DEEP_OTM_EXCEPTION_MAX_PCT_NAV:.2f}% "
                f"（${nav_cap:.2f}），破例不成立"
            )
        contracts = min(contracts, math.floor((nav_cap + _EPS) / per_contract))
    total = round(per_contract * contracts, 2)
    tag = "；深價外破例" if deep else ""
    reason = (
        f"選定 {label}C：DTE {dte}、Delta {delta:.2f}、ask ${ask:.2f}、"
        f"{contracts} 口、權利金 ${total:.2f}{tag}"
    )
    return LongCallPick(c, dte, contracts, total, deep, reason), None


def screen_long_call_candidates(
    candidates: Sequence[LongCallCandidate],
    today: date,
    per_trade_cap_usd: Optional[float],
    *,
    nav: Optional[float] = None,
    allow_deep_otm_exception: bool = False,
    dte5_call_wall: Optional[float] = None,
    has_overhead_neg_gamma_swamp: Optional[bool] = None,
    neg_gamma_swamp_strike: Optional[float] = None,
) -> LongCallScreenResult:
    """篩選並排序 Long Call 候選；單筆上限缺值／無效／≤0 時全部不推薦。

    dte5_call_wall 與泥淖參數的預設值為未知，未傳入即全部不推薦。
    """
    cap = _finite(per_trade_cap_usd)
    if cap is None or cap <= 0.0:
        return LongCallScreenResult(
            None, (), ("單筆權利金上限缺值或無效（fail-closed），不推薦任何合約",)
        )
    picks: list[LongCallPick] = []
    rejected: list[str] = []
    codes: set[str] = set()
    ceiling, ceiling_name = _strike_ceiling(
        dte5_call_wall, has_overhead_neg_gamma_swamp, neg_gamma_swamp_strike
    )
    for c in candidates:
        pick, why = _evaluate(
            c,
            today,
            cap,
            nav,
            allow_deep_otm_exception is True,
            ceiling,
            ceiling_name,
        )
        if why is not None and LONG_CALL_BLOCKED_DTE_UNDER_45 in why:
            codes.add(LONG_CALL_BLOCKED_DTE_UNDER_45)
        if pick is not None:
            picks.append(pick)
        elif why is not None:
            rejected.append(why)

    def _key(p: LongCallPick) -> tuple[int, float, int, float]:
        delta = _finite(p.candidate.delta) or 0.0
        ask = _finite(p.candidate.ask) or 0.0
        return (
            1 if p.deep_otm_exception else 0,
            abs(delta - LONG_CALL_DELTA_TARGET),
            abs(p.dte - LONG_CALL_DTE_TARGET),
            ask,
        )

    ranked = tuple(sorted(picks, key=_key))
    return LongCallScreenResult(
        ranked[0] if ranked else None, ranked, tuple(rejected), tuple(sorted(codes))
    )
