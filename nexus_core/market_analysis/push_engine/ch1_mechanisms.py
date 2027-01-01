"""Tier 1 的三項附加機制：慢牛第一段豁免、回踩舊 CallWall 限價區、即期釘住雜訊分類。

葉節點純函式模組：不做 I/O、不讀系統時間；不得匯入 `channel1_right_side` 與 `common`。
缺值與非有限值一律 fail-closed，不當成 0。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Optional

from market_analysis.gex_pin_structure import support_failure_line
from market_analysis.push_engine.clock import to_et

SLOW_BULL_EXEMPT_ROOM_PCT: float = 1.0
SLOW_BULL_EXEMPT_MIN_RR: float = 0.60
RETEST_STAGE1_MIN_RR: float = 1.20
RETEST_STAGE2_MIN_RR: float = 2.20
RETEST_MAX_DEPTH_PCT: float = 8.0
WEEKLY_PIN_NOISE_THRESHOLD: float = 0.50
WEEKLY_PIN_MAX_DTE: int = 2
PIN_NOISE_MAX_AGE_MINUTES: float = 60.0
PinStatus = Literal["NOT_APPLICABLE", "NOISE", "CLEAN", "UNKNOWN"]
RetestKind = Literal["ENTRY", "AMBUSH", "NONE"]

_EPS: float = 1e-9
_STRIKE_TOL: float = 1e-6
_PIN_FUTURE_TOLERANCE_MINUTES: float = 5.0
_PIN_WEEKDAYS: tuple[int, int] = (3, 4)  # 週四、週五


def _finite(value: Optional[float]) -> Optional[float]:
    """有限數值原樣回傳，否則 None。"""
    if value is None or not math.isfinite(value):
        return None
    return value


def _positive(value: Optional[float]) -> Optional[float]:
    v = _finite(value)
    return None if v is None or v <= 0 else v


@dataclass(frozen=True)
class SlowBullCheck:
    exempt: bool
    reasons: tuple[str, ...]  # 未成立的原因


def slow_bull_stage1_exempt(
    *,
    w: Optional[float],
    d3: Optional[float],
    d: Optional[float],
    spot: Optional[float],
    stock_gamma_flip: Optional[float],
    current_call_wall: Optional[float],
    prev_call_wall: Optional[float],
    squeeze_status: Optional[str] = None,
) -> SlowBullCheck:
    """判定慢牛第一段豁免；每一項輸入都必須是有限數值。

    `squeeze_status`（如「⚪ 解除」／「Release」）僅作契約顯式參數與審計留存，
    絕不否定已轉正的數值動能（`W`、`3D`、`D` > 0）。
    """
    _ = squeeze_status
    reasons: list[str] = []
    for label, value in (("W", w), ("3D", d3), ("D", d)):
        if _positive(value) is None:
            reasons.append(f"慢牛豁免：{label} 動能須 > 0")
    s = _finite(spot)
    flip = _positive(stock_gamma_flip)
    if s is None or flip is None or not s > flip:
        reasons.append("慢牛豁免：現價須站上個股 Gamma Flip")
    cw = _positive(current_call_wall)
    prev = _positive(prev_call_wall)
    if cw is None or prev is None or not cw > prev:
        reasons.append("慢牛豁免：CallWall 須較前一日上移")
    if cw is None or s is None or not cw > s:
        reasons.append("慢牛豁免：CallWall 須高於現價")
    return SlowBullCheck(exempt=not reasons, reasons=tuple(reasons))


@dataclass(frozen=True)
class RetestPlan:
    stage: int
    prev_call_wall: float
    current_call_wall: float
    floor: float
    failure_line: float
    mid: float
    upside_pct: float
    risk_per_share: float
    rr: float
    threshold: float
    in_zone: bool
    live_reward: Optional[float]
    live_risk: Optional[float]
    live_rr: Optional[float]
    live_stop: Optional[float]


@dataclass(frozen=True)
class RetestResult:
    kind: RetestKind
    plan: Optional[RetestPlan]
    reasons: tuple[str, ...]


def _no_retest(reason: str, plan: Optional[RetestPlan] = None) -> RetestResult:
    return RetestResult(kind="NONE", plan=plan, reasons=(reason,))


def _retest_floor(prev: float, gex_profile: Mapping[float, float]) -> Optional[float]:
    """自舊牆向下的連續正 GEX 下緣；舊牆缺值或未翻正時回 None。"""
    strikes = sorted((k for k in gex_profile if math.isfinite(k)), reverse=True)
    match = next((k for k in strikes if abs(k - prev) <= _STRIKE_TOL), None)
    if match is None or _positive(gex_profile[match]) is None:
        return None
    floor = prev
    for k in strikes:
        if k >= match:
            continue
        if _positive(gex_profile[k]) is None:
            break
        floor = k
    return floor


def compute_retest(
    *,
    stage: int,
    spot: float,
    prev_call_wall: Optional[float],
    current_call_wall: Optional[float],
    gex_profile: Optional[Mapping[float, float]],
    atr_15m: Optional[float],
    volume_breakout: bool,
    risk_atr_mult: float,
    risk_min_pct: float,
    risk_max_pct: float,
    min_room_pct: float,
) -> RetestResult:
    """計算回踩舊 CallWall 的限價區；任一步失敗回傳 NONE 與原因。"""
    if not volume_breakout:
        return _no_retest("未偵測到放量突破舊 CallWall")
    p = _positive(prev_call_wall)
    c = _positive(current_call_wall)
    s = _positive(spot)
    if p is None or c is None or s is None or not (c > p and c > s):
        return _no_retest(
            "回踩牆位無效：新舊 CallWall／現價缺失，或新牆未高於舊牆與現價"
        )
    depth = (s - p) / s * 100.0
    if depth > RETEST_MAX_DEPTH_PCT + _EPS:
        return _no_retest(
            f"深度接刀：回踩區上緣距現價 {depth:.2f}% > "
            f"{RETEST_MAX_DEPTH_PCT:.0f}%，不出回踩卡"
        )
    floor = None if gex_profile is None else _retest_floor(p, gex_profile)
    if floor is None:
        return _no_retest("舊 CallWall 尚未翻轉為正 GEX 支撐")
    atr = _positive(atr_15m)
    failure = None if atr is None else support_failure_line(floor, atr)
    if atr is None or failure is None:
        return _no_retest("ATR15 缺失，無法計算回踩失效線")
    if s < floor:
        return _no_retest("已跌破回踩區下緣，回踩失效")

    mid = (floor + p) / 2.0
    upside = (c - mid) / mid * 100.0
    risk_mid = max(risk_atr_mult * atr, risk_min_pct / 100.0 * mid, mid - failure)
    if risk_mid > risk_max_pct / 100.0 * mid + _EPS:
        return _no_retest("回踩停損寬度超限")
    rr = (c - mid) / risk_mid
    threshold = RETEST_STAGE1_MIN_RR if stage == 1 else RETEST_STAGE2_MIN_RR
    in_zone = floor <= s <= p

    live_reward: Optional[float] = None
    live_risk: Optional[float] = None
    live_rr: Optional[float] = None
    live_stop: Optional[float] = None
    if in_zone:
        live_reward = c - s
        live_risk = max(risk_atr_mult * atr, risk_min_pct / 100.0 * s, s - failure)
        live_rr = live_reward / live_risk
        live_stop = s - live_risk
    plan = RetestPlan(
        stage=stage,
        prev_call_wall=p,
        current_call_wall=c,
        floor=floor,
        failure_line=failure,
        mid=mid,
        upside_pct=upside,
        risk_per_share=risk_mid,
        rr=rr,
        threshold=threshold,
        in_zone=in_zone,
        live_reward=live_reward,
        live_risk=live_risk,
        live_rr=live_rr,
        live_stop=live_stop,
    )

    if live_reward is not None and live_risk is not None and live_rr is not None:
        if (
            live_risk <= risk_max_pct / 100.0 * s + _EPS
            and live_reward / s * 100.0 >= min_room_pct - _EPS
            and live_rr >= threshold - _EPS
        ):
            return RetestResult(kind="ENTRY", plan=plan, reasons=())
        return _no_retest(
            f"回踩區內即時條件不足：R/R {live_rr:.2f}（需 ≥ {threshold:.2f}）、"
            f"空間 {live_reward / s * 100.0:.2f}%（需 ≥ {min_room_pct}%）、"
            f"風險 {live_risk / s * 100.0:.2f}%（上限 {risk_max_pct}%）",
            plan,
        )
    if rr >= threshold - _EPS:
        return RetestResult(kind="AMBUSH", plan=plan, reasons=())
    return _no_retest(f"預估回踩 R/R {rr:.2f} 未達 {threshold:.2f}", plan)


@dataclass(frozen=True)
class PinNoiseResult:
    status: PinStatus
    weekly_call_wall: Optional[float]
    weekly_expiry: Optional[date]
    weekly_dte: Optional[int]
    weekly_oi_share: Optional[float]
    weekly_gex_share: Optional[float]
    ex_weekly_call_wall: Optional[float]
    ex_weekly_upside_pct: Optional[float]
    monthly_expiry: Optional[date]
    reasons: tuple[str, ...]

    @property
    def is_weekly_pin_noise(self) -> bool:
        return self.status == "NOISE"


def is_pin_weekday(day: date) -> bool:
    """週四／週五才適用即期釘住判定。"""
    return day.weekday() in _PIN_WEEKDAYS


def empty_pin_result(status: PinStatus, reason: str) -> PinNoiseResult:
    """不帶任何明細的釘住判定結果。"""
    return PinNoiseResult(
        status=status,
        weekly_call_wall=None,
        weekly_expiry=None,
        weekly_dte=None,
        weekly_oi_share=None,
        weekly_gex_share=None,
        ex_weekly_call_wall=None,
        ex_weekly_upside_pct=None,
        monthly_expiry=None,
        reasons=(reason,),
    )


def _share(value: Optional[float]) -> Optional[float]:
    v = _finite(value)
    return None if v is None or not 0.0 <= v <= 1.0 else v


def classify_pin_noise(
    *,
    today_et: date,
    now_utc: datetime,
    spot: float,
    call_wall: Optional[float],
    payload_present: bool,
    as_of_utc: Optional[datetime],
    as_of_et_date: Optional[date],
    complete: Optional[bool],
    evaluated_call_wall: Optional[float],
    weekly_expiries: Sequence[date],
    monthly_expiry: Optional[date],
    monthly_target: Optional[date],
    weekly_oi_share: Optional[float],
    weekly_gex_share: Optional[float],
    ex_weekly_call_wall: Optional[float],
) -> PinNoiseResult:
    """週四／週五即期釘住雜訊分類；資料不足一律 UNKNOWN。"""
    if not is_pin_weekday(today_et):
        return empty_pin_result("NOT_APPLICABLE", "非週四／週五，不適用即期釘住判定")
    if not payload_present:
        return empty_pin_result("UNKNOWN", "edge 未提供分到期資料")
    # naive 時間無法判定年齡，視同過期（不得讓 to_et 拋錯中斷評估）。
    aware = as_of_utc is not None and as_of_utc.utcoffset() is not None
    stale = as_of_et_date != today_et or not aware
    if as_of_utc is not None and aware:
        age = (to_et(now_utc) - to_et(as_of_utc)).total_seconds() / 60.0
        stale = (
            stale
            or age > PIN_NOISE_MAX_AGE_MINUTES
            or age < -_PIN_FUTURE_TOLERANCE_MINUTES
        )
    if stale:
        return empty_pin_result("UNKNOWN", "釘住資料過期")
    if complete is not True:
        return empty_pin_result("UNKNOWN", "分到期資料不完整")
    cw = _finite(call_wall)
    evaluated = _finite(evaluated_call_wall)
    if cw is None or evaluated is None or abs(cw - evaluated) > _STRIKE_TOL:
        return empty_pin_result("UNKNOWN", "CallWall 不一致")

    def _build(
        status: PinStatus,
        reason: str,
        *,
        expiry: Optional[date] = None,
    ) -> PinNoiseResult:
        exw = _positive(ex_weekly_call_wall)
        s = _positive(spot)
        return PinNoiseResult(
            status=status,
            weekly_call_wall=cw,
            weekly_expiry=expiry,
            weekly_dte=None if expiry is None else (expiry - today_et).days,
            weekly_oi_share=None if expiry is None else _share(weekly_oi_share),
            weekly_gex_share=None if expiry is None else _share(weekly_gex_share),
            ex_weekly_call_wall=exw,
            ex_weekly_upside_pct=(
                None if exw is None or s is None else (exw - s) / s * 100.0
            ),
            monthly_expiry=monthly_expiry,
            reasons=(reason,),
        )

    if monthly_target is None or monthly_expiry != monthly_target:
        return _build("UNKNOWN", "月線到期日不一致")
    near = [
        e for e in weekly_expiries if 0 <= (e - today_et).days <= WEEKLY_PIN_MAX_DTE
    ]
    if not near:
        return _build("NOT_APPLICABLE", f"無 {WEEKLY_PIN_MAX_DTE} 日內到期的週選")
    expiry = min(near)
    shares = (_share(weekly_oi_share), _share(weekly_gex_share))
    limit = WEEKLY_PIN_NOISE_THRESHOLD
    if any(v is not None and v >= limit - _EPS for v in shares):
        return _build("NOISE", "即期週選集中度達釘住門檻", expiry=expiry)
    if all(v is not None for v in shares):
        return _build("CLEAN", "即期週選集中度未達釘住門檻", expiry=expiry)
    return _build("UNKNOWN", "即期週選占比缺失", expiry=expiry)


def spot_geometry(
    *,
    spot: float,
    target: Optional[float],
    atr_15m: Optional[float],
    structure_invalidation: Optional[float],
    risk_atr_mult: float,
    risk_min_pct: float,
    risk_max_pct: float,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """回傳（空間 %, 每股風險, R/R），公式與 `evaluate_channel1` 相同。

    與評估器一致：風險超過 `risk_max_pct` 屬否決條件而非無效輸入，數值照常回傳。
    """
    s = _positive(spot)
    if s is None:
        return None, None, None
    t = _finite(target)
    reward = None if t is None else t - s
    room = None if reward is None else reward / s * 100.0
    atr = _positive(atr_15m)
    invalidation = _finite(structure_invalidation)
    risk: Optional[float] = None
    if atr is not None and invalidation is not None:
        risk = max(risk_atr_mult * atr, risk_min_pct / 100.0 * s, s - invalidation)
    rr: Optional[float] = None
    if reward is not None and risk is not None and reward > 0 and risk > 0:
        rr = reward / risk
    return room, risk, rr
