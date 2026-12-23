"""HY OAS 三段式曝險節流閥純函式狀態機與下游上限解析（葉模組）。

僅依賴 Python 標準函式庫；不做任何 I/O、不讀寫資料庫、不呼叫 `datetime.now()`。
異常或缺失數值一律 fail-closed 處理（保留既有狀態或禁止誤判為常態）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal, Optional, TypeGuard

# ---------------------------------------------------------------------------
# 層級型別與常數
# ---------------------------------------------------------------------------

HyOasTier = Literal["NORMAL", "CAUTION", "REDUCE", "SYSTEMIC"]

TIER_NORMAL: HyOasTier = "NORMAL"
TIER_CAUTION: HyOasTier = "CAUTION"
TIER_REDUCE: HyOasTier = "REDUCE"
TIER_SYSTEMIC: HyOasTier = "SYSTEMIC"

HY_OAS_TIERS: tuple[HyOasTier, ...] = (
    TIER_NORMAL,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
)

TIER_SEVERITY: dict[HyOasTier, int] = {
    TIER_NORMAL: 0,
    TIER_CAUTION: 1,
    TIER_REDUCE: 2,
    TIER_SYSTEMIC: 3,
}

# ---------------------------------------------------------------------------
# 門檻與遲滯常數（單位：bps；VTS 為比值）
# ---------------------------------------------------------------------------

CAUTION_HY_OAS_BPS = 420.0
CAUTION_HY_OAS_1M_BPS = 60.0

REDUCE_HY_OAS_BPS = 450.0
REDUCE_HY_OAS_1M_BPS = 75.0

SYSTEMIC_HY_OAS_BPS = 550.0
SYSTEMIC_HY_OAS_1M_BPS = 120.0

CROSS_CONFIRM_VTS_EXCLUSIVE = 1.00
CROSS_CONFIRM_IG_OAS_1M_BPS = 15.0
CONSECUTIVE_BREACH_CONFIRM_DAYS = 2

RECOVERY_MAX_HY_OAS_BPS = 425.0
RECOVERY_MAX_HY_OAS_1M_BPS = 40.0  # 嚴格小於 40 bps
RECOVERY_REQUIRED_DAYS = 5

# ---------------------------------------------------------------------------
# 下游倉位上限常數（Stage 2 單一事實來源）
# ---------------------------------------------------------------------------

CAUTION_CORE_INDEX_CAP_BAND_PCT: tuple[float, float] = (50.0, 60.0)
CAUTION_CORE_INDEX_MAX_PCT = 60.0

REDUCE_BOXX_MIN_REGIME_A_PCT = 40.0
REDUCE_BOXX_MIN_REGIME_B_PCT = 75.0

SYSTEMIC_NON_BOXX_CAP_BAND_PCT: tuple[float, float] = (15.0, 25.0)
SYSTEMIC_NON_BOXX_MAX_PCT = 25.0

THROTTLED_CH4_MAX_NOMINAL_PCT = 6.0
THROTTLED_CH4_MAX_LOSS_PCT_NAV = 0.30
THROTTLED_CH4_MAX_HOLD_DAYS = 3

# ---------------------------------------------------------------------------
# 顯示文字常數（100% 繁體中文）
# ---------------------------------------------------------------------------

_TIER_BADGES: dict[HyOasTier, str] = {
    TIER_NORMAL: "🟢 常態區",
    TIER_CAUTION: "🟡 警戒降速",
    TIER_REDUCE: "🟠 實質減碼",
    TIER_SYSTEMIC: "🔴 系統性壓力",
}

_FLAG_EXIT_PLUS2X = "退出 +2x ETF（QLD／SSO）"
_FLAG_WITHDRAW_CORE_TO_BOXX = "撤出 SPY／QQQ 轉回 BOXX"
FLAG_BLOCK_ALL_NEW_LONGS = "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）"
_PENDING_SINGLE_DAY_WARNING = "連 1 日達標預警（待次日確認或交叉確認）"


# ---------------------------------------------------------------------------
# 內部驗證工具
# ---------------------------------------------------------------------------


def _finite_float(value: Any) -> Optional[float]:
    """僅接受非 bool 的有限數值，其餘（None／bool／NaN／inf／字串）回傳 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _is_valid_date(value: Any) -> TypeGuard[date]:
    """僅接受 date 型別（排除 datetime 子類別與非日期物件）。"""
    return isinstance(value, date) and not isinstance(value, datetime)


# ---------------------------------------------------------------------------
# 資料結構
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HyOasObservation:
    """單次信用利差與 VTS 觀測輸入。"""

    hy_oas: Optional[float]
    hy_oas_1m: Optional[float]
    ig_oas: Optional[float]
    ig_oas_1m: Optional[float]
    as_of_date: Optional[date]
    vts_ratio: Optional[float] = None

    @property
    def hy_ig_spread(self) -> Optional[float]:
        """HY OAS 減 IG OAS；任一側無效則回傳 None。"""
        hy = _finite_float(self.hy_oas)
        ig = _finite_float(self.ig_oas)
        if hy is None or ig is None:
            return None
        return hy - ig

    @property
    def hy_ig_spread_1m(self) -> Optional[float]:
        """HY 1M 變動減 IG 1M 變動；任一側無效則回傳 None。"""
        hy_1m = _finite_float(self.hy_oas_1m)
        ig_1m = _finite_float(self.ig_oas_1m)
        if hy_1m is None or ig_1m is None:
            return None
        return hy_1m - ig_1m


@dataclass(frozen=True)
class HyOasState:
    """HY OAS 節流閥持久化狀態快照。"""

    effective_tier: HyOasTier
    raw_tier: HyOasTier
    pending_tier: Optional[HyOasTier]
    consecutive_breach_days: int
    hysteresis_locked: bool
    recovery_streak_days: int
    last_fred_date: Optional[date]
    hy_oas: Optional[float] = None
    hy_oas_1m: Optional[float] = None
    ig_oas: Optional[float] = None
    ig_oas_1m: Optional[float] = None
    hy_ig_spread: Optional[float] = None
    hy_ig_spread_1m: Optional[float] = None
    vts_ratio: Optional[float] = None
    reason: str = ""
    data_available: bool = True
    """False 表示狀態讀取失敗的替代值（不寫入資料庫），只限制新進場、不得產生賣出建議。"""


INITIAL_HY_OAS_STATE = HyOasState(
    effective_tier=TIER_NORMAL,
    raw_tier=TIER_NORMAL,
    pending_tier=None,
    consecutive_breach_days=0,
    hysteresis_locked=False,
    recovery_streak_days=0,
    last_fred_date=None,
)

HY_OAS_UNAVAILABLE_STATE = HyOasState(
    effective_tier=TIER_CAUTION,
    raw_tier=TIER_CAUTION,
    pending_tier=None,
    consecutive_breach_days=0,
    hysteresis_locked=True,
    recovery_streak_days=0,
    last_fred_date=None,
    reason="HY OAS 狀態讀取失敗，暫以警戒處理",
    data_available=False,
)


@dataclass(frozen=True)
class HyOasThrottleCaps:
    """由當前 HY OAS 層級解析出的下游風控上限與旗標。"""

    effective_tier: HyOasTier
    hysteresis_locked: bool
    allow_aggressive_mode: bool
    allow_unlock_aggressive_equity: bool
    lock_pure_1x_beta: bool
    plus2x_max_nav_pct: Optional[float]
    core_index_max_pct: Optional[float]
    core_index_cap_band_pct: Optional[tuple[float, float]]
    boxx_min_regime_a_pct: Optional[float]
    boxx_min_regime_b_pct: Optional[float]
    non_boxx_max_exposure_pct: Optional[float]
    non_boxx_cap_band_pct: Optional[tuple[float, float]]
    ch4_max_nominal_pct: Optional[float]
    ch4_max_loss_pct_nav: Optional[float]
    ch4_max_hold_trading_days: Optional[int]
    block_ch4_when_vts_above_1: bool
    allow_channel4: bool
    allow_any_new_long: bool
    suspected_regime_c: bool
    flag_exit_plus2x: bool
    flag_withdraw_core_to_boxx: bool


# ---------------------------------------------------------------------------
# 純函式分類與狀態轉移
# ---------------------------------------------------------------------------


def classify_raw_tier(
    hy_oas: Optional[float], hy_oas_1m: Optional[float]
) -> Optional[HyOasTier]:
    """依 HY OAS 水位與 1M 變動判定原始層級；失效時 fail-closed 回傳 None。"""
    hy = _finite_float(hy_oas)
    hy_1m = _finite_float(hy_oas_1m)
    if hy is None and hy_1m is None:
        return None

    if (hy is not None and hy >= SYSTEMIC_HY_OAS_BPS) or (
        hy_1m is not None and hy_1m >= SYSTEMIC_HY_OAS_1M_BPS
    ):
        return TIER_SYSTEMIC
    if (hy is not None and hy >= REDUCE_HY_OAS_BPS) or (
        hy_1m is not None and hy_1m >= REDUCE_HY_OAS_1M_BPS
    ):
        return TIER_REDUCE
    if (hy is not None and hy >= CAUTION_HY_OAS_BPS) or (
        hy_1m is not None and hy_1m >= CAUTION_HY_OAS_1M_BPS
    ):
        return TIER_CAUTION

    # 綠燈需水位與 1M 同時成立；任一缺值且未達較高層級時不得誤判為 NORMAL（fail-closed）
    if hy is None or hy_1m is None:
        return None
    return TIER_NORMAL


def is_cross_confirmed(vts_ratio: Optional[float], ig_oas_1m: Optional[float]) -> bool:
    """任一交叉確認指標成立即回傳 True：VTS > 1.00 或 IG OAS 1M >= +15 bps。"""
    vts = _finite_float(vts_ratio)
    ig_1m = _finite_float(ig_oas_1m)
    return (vts is not None and vts > CROSS_CONFIRM_VTS_EXCLUSIVE) or (
        ig_1m is not None and ig_1m >= CROSS_CONFIRM_IG_OAS_1M_BPS
    )


def meets_recovery_condition(
    hy_oas: Optional[float], hy_oas_1m: Optional[float]
) -> bool:
    """解鎖恢復條件：HY OAS <= 425 bps 且 HY OAS 1M 變動 < +40 bps。"""
    hy = _finite_float(hy_oas)
    hy_1m = _finite_float(hy_oas_1m)
    if hy is None or hy_1m is None:
        return False
    return hy <= RECOVERY_MAX_HY_OAS_BPS and hy_1m < RECOVERY_MAX_HY_OAS_1M_BPS


def _build_state_from_obs(
    obs: HyOasObservation,
    *,
    effective_tier: HyOasTier,
    raw_tier: HyOasTier,
    pending_tier: Optional[HyOasTier],
    consecutive_breach_days: int,
    hysteresis_locked: bool,
    recovery_streak_days: int,
    as_of_date: date,
    reason: str,
) -> HyOasState:
    return HyOasState(
        effective_tier=effective_tier,
        raw_tier=raw_tier,
        pending_tier=pending_tier,
        consecutive_breach_days=consecutive_breach_days,
        hysteresis_locked=hysteresis_locked,
        recovery_streak_days=recovery_streak_days,
        last_fred_date=as_of_date,
        hy_oas=_finite_float(obs.hy_oas),
        hy_oas_1m=_finite_float(obs.hy_oas_1m),
        ig_oas=_finite_float(obs.ig_oas),
        ig_oas_1m=_finite_float(obs.ig_oas_1m),
        hy_ig_spread=obs.hy_ig_spread,
        hy_ig_spread_1m=obs.hy_ig_spread_1m,
        vts_ratio=_finite_float(obs.vts_ratio),
        reason=reason,
    )


def _evaluate_same_date(prev: HyOasState, obs: HyOasObservation) -> HyOasState:
    """同一 FRED 觀測日重算：絕不推進連日突破或恢復計數；僅允許待確認交叉確認升檔。"""
    vts = _finite_float(obs.vts_ratio)
    ig = _finite_float(obs.ig_oas)
    ig_1m = _finite_float(obs.ig_oas_1m)
    next_vts = vts if vts is not None else prev.vts_ratio

    if prev.pending_tier is not None and is_cross_confirmed(vts, ig_1m):
        promoted = prev.pending_tier
        if TIER_SEVERITY[promoted] > TIER_SEVERITY[prev.effective_tier]:
            next_ig = ig if ig is not None else prev.ig_oas
            next_ig_1m = ig_1m if ig_1m is not None else prev.ig_oas_1m
            next_spread = (
                prev.hy_oas - next_ig
                if prev.hy_oas is not None and next_ig is not None
                else prev.hy_ig_spread
            )
            next_spread_1m = (
                prev.hy_oas_1m - next_ig_1m
                if prev.hy_oas_1m is not None and next_ig_1m is not None
                else prev.hy_ig_spread_1m
            )
            return replace(
                prev,
                effective_tier=promoted,
                pending_tier=None,
                consecutive_breach_days=0,
                hysteresis_locked=True,
                recovery_streak_days=0,
                ig_oas=next_ig,
                ig_oas_1m=next_ig_1m,
                hy_ig_spread=next_spread,
                hy_ig_spread_1m=next_spread_1m,
                vts_ratio=next_vts,
                reason=f"同日交叉確認觸發，升級至 {_TIER_BADGES[promoted]}",
            )

    if next_vts != prev.vts_ratio:
        return replace(prev, vts_ratio=next_vts)
    return prev


def _evaluate_escalation(
    prev: HyOasState,
    obs: HyOasObservation,
    raw: HyOasTier,
    as_of_date: date,
) -> HyOasState:
    """處理新 FRED 日且原始層級高於目前有效層級的升級邏輯。"""
    if is_cross_confirmed(obs.vts_ratio, obs.ig_oas_1m):
        return _build_state_from_obs(
            obs,
            effective_tier=raw,
            raw_tier=raw,
            pending_tier=None,
            consecutive_breach_days=0,
            hysteresis_locked=True,
            recovery_streak_days=0,
            as_of_date=as_of_date,
            reason=f"交叉確認成立，立即升級至 {_TIER_BADGES[raw]}",
        )

    if prev.pending_tier is not None and prev.consecutive_breach_days >= 1:
        confirmed = min(prev.pending_tier, raw, key=lambda t: TIER_SEVERITY[t])
        if TIER_SEVERITY[confirmed] > TIER_SEVERITY[prev.effective_tier]:
            eff_tier = confirmed
            new_locked = True
            new_streak = 0
        else:
            eff_tier = prev.effective_tier
            new_locked = prev.hysteresis_locked
            new_streak = 0 if prev.hysteresis_locked else prev.recovery_streak_days

        if TIER_SEVERITY[raw] > TIER_SEVERITY[confirmed]:
            # 跨級跳升（例：第 1 日警戒、第 2 日實質減碼）：先落地較低確認層級並保留高階待確認
            return _build_state_from_obs(
                obs,
                effective_tier=eff_tier,
                raw_tier=raw,
                pending_tier=raw,
                consecutive_breach_days=1,
                hysteresis_locked=new_locked,
                recovery_streak_days=new_streak,
                as_of_date=as_of_date,
                reason=(
                    f"連續 2 日達標確認 {_TIER_BADGES[eff_tier]}，"
                    f"另待確認 {_TIER_BADGES[raw]}"
                ),
            )
        return _build_state_from_obs(
            obs,
            effective_tier=eff_tier,
            raw_tier=raw,
            pending_tier=None,
            consecutive_breach_days=0,
            hysteresis_locked=new_locked,
            recovery_streak_days=new_streak,
            as_of_date=as_of_date,
            reason=f"連續 2 個 FRED 日達標，確認升級至 {_TIER_BADGES[eff_tier]}",
        )

    # 第 1 日達標但無交叉確認：先掛預警，不提前升檔
    return _build_state_from_obs(
        obs,
        effective_tier=prev.effective_tier,
        raw_tier=raw,
        pending_tier=raw,
        consecutive_breach_days=1,
        hysteresis_locked=prev.hysteresis_locked,
        recovery_streak_days=0 if prev.hysteresis_locked else prev.recovery_streak_days,
        as_of_date=as_of_date,
        reason=f"首日觸及 {_TIER_BADGES[raw]}，待次日確認或交叉確認",
    )


def _evaluate_non_escalation(
    prev: HyOasState,
    obs: HyOasObservation,
    raw: HyOasTier,
    as_of_date: date,
) -> HyOasState:
    """處理新 FRED 日且原始層級未高於目前有效層級的維持／恢復邏輯。"""
    if prev.hysteresis_locked:
        # 鎖定期間黃燈維持黃燈（不得升成 REDUCE 而觸發核心轉 BOXX），其餘維持 REDUCE
        hold_tier = TIER_CAUTION if prev.effective_tier == TIER_CAUTION else TIER_REDUCE
        if meets_recovery_condition(obs.hy_oas, obs.hy_oas_1m):
            new_streak = min(prev.recovery_streak_days + 1, RECOVERY_REQUIRED_DAYS)
            if new_streak >= RECOVERY_REQUIRED_DAYS:
                unlocked = raw == TIER_NORMAL
                return _build_state_from_obs(
                    obs,
                    effective_tier=raw,
                    raw_tier=raw,
                    pending_tier=None,
                    consecutive_breach_days=0,
                    hysteresis_locked=not unlocked,
                    recovery_streak_days=0 if unlocked else new_streak,
                    as_of_date=as_of_date,
                    reason=(
                        f"連續 {RECOVERY_REQUIRED_DAYS} 日滿足恢復條件，"
                        f"解除遲滯鎖定並轉為 {_TIER_BADGES[raw]}"
                        if unlocked
                        else f"已滿足恢復條件但仍處 {_TIER_BADGES[raw]}，維持遲滯鎖定"
                    ),
                )
            return _build_state_from_obs(
                obs,
                effective_tier=hold_tier,
                raw_tier=raw,
                pending_tier=None,
                consecutive_breach_days=0,
                hysteresis_locked=True,
                recovery_streak_days=new_streak,
                as_of_date=as_of_date,
                reason=(
                    f"遲滯恢復倒數 {new_streak}/{RECOVERY_REQUIRED_DAYS} 日，"
                    f"暫維持 {_TIER_BADGES[hold_tier]}"
                ),
            )

        eff_tier = TIER_SYSTEMIC if raw == TIER_SYSTEMIC else hold_tier
        return _build_state_from_obs(
            obs,
            effective_tier=eff_tier,
            raw_tier=raw,
            pending_tier=None,
            consecutive_breach_days=0,
            hysteresis_locked=True,
            recovery_streak_days=0,
            as_of_date=as_of_date,
            reason=f"尚未滿足恢復條件，維持 {_TIER_BADGES[eff_tier]} 遲滯鎖定",
        )

    # 未被遲滯鎖定（僅 NORMAL）：隨原始層級更新
    return _build_state_from_obs(
        obs,
        effective_tier=raw,
        raw_tier=raw,
        pending_tier=None,
        consecutive_breach_days=0,
        hysteresis_locked=False,
        recovery_streak_days=0,
        as_of_date=as_of_date,
        reason=f"更新為 {_TIER_BADGES[raw]}",
    )


def normalize_hy_oas_state(state: HyOasState) -> HyOasState:
    """非綠燈層級一律視為已遲滯鎖定（相容舊版「CAUTION 未鎖定」列，恢復計數歸零）。"""
    if state.effective_tier != TIER_NORMAL and not state.hysteresis_locked:
        return replace(state, hysteresis_locked=True, recovery_streak_days=0)
    return state


def _reset_recovery_if_1m_missing(
    prev: HyOasState, obs: HyOasObservation, as_of_date: date
) -> HyOasState:
    """無法分類的觀測：鎖定中且新 FRED 日缺 1M 變動時，恢復計數歸零；其餘沿用前值。"""
    is_new_day = prev.last_fred_date is None or as_of_date > prev.last_fred_date
    if (
        prev.hysteresis_locked
        and prev.recovery_streak_days > 0
        and is_new_day
        and _finite_float(obs.hy_oas_1m) is None
    ):
        return replace(
            prev,
            recovery_streak_days=0,
            reason="HY OAS 1M 變動缺值，遲滯恢復倒數歸零",
        )
    return prev


def evaluate_hy_oas_throttle(prev: HyOasState, obs: HyOasObservation) -> HyOasState:
    """推進 HY OAS 節流閥狀態機一步（純函式）。"""
    prev = normalize_hy_oas_state(prev)
    if not _is_valid_date(obs.as_of_date):
        return prev
    raw = classify_raw_tier(obs.hy_oas, obs.hy_oas_1m)
    if raw is None:
        return _reset_recovery_if_1m_missing(prev, obs, obs.as_of_date)

    as_of_date = obs.as_of_date
    if prev.last_fred_date is not None:
        if as_of_date < prev.last_fred_date:
            return prev
        if as_of_date == prev.last_fred_date:
            return _evaluate_same_date(prev, obs)

    if TIER_SEVERITY[raw] > TIER_SEVERITY[prev.effective_tier]:
        return _evaluate_escalation(prev, obs, raw, as_of_date)
    return _evaluate_non_escalation(prev, obs, raw, as_of_date)


def effective_throttle_tier(
    tier: Optional[HyOasTier], hysteresis_locked: bool = False
) -> HyOasTier:
    """解析實際生效層級；非綠燈照原層級，層級缺值或綠燈卻遲滯鎖定時強制 REDUCE。"""
    if tier in (TIER_CAUTION, TIER_REDUCE, TIER_SYSTEMIC):
        return tier
    return TIER_REDUCE if hysteresis_locked else TIER_NORMAL


def resolve_throttle_caps(
    state: Optional[HyOasState] = None,
    *,
    tier: Optional[HyOasTier] = None,
    hysteresis_locked: bool = False,
) -> HyOasThrottleCaps:
    """由狀態或層級解析下游倉位與通道上限（單一事實來源）。"""
    if state is not None and not state.data_available:
        # 讀取失敗：沿用黃燈的進場限制，但不得觸發任何賣出旗標
        return replace(
            resolve_throttle_caps(tier=TIER_CAUTION, hysteresis_locked=True),
            flag_exit_plus2x=False,
            flag_withdraw_core_to_boxx=False,
        )
    if state is not None:
        eff_locked = bool(state.hysteresis_locked)
        eff_tier = effective_throttle_tier(state.effective_tier, eff_locked)
    else:
        eff_locked = bool(hysteresis_locked)
        eff_tier = effective_throttle_tier(tier, eff_locked)

    if eff_tier == TIER_NORMAL:
        return HyOasThrottleCaps(
            effective_tier=TIER_NORMAL,
            hysteresis_locked=eff_locked,
            allow_aggressive_mode=True,
            allow_unlock_aggressive_equity=True,
            lock_pure_1x_beta=False,
            plus2x_max_nav_pct=None,
            core_index_max_pct=None,
            core_index_cap_band_pct=None,
            boxx_min_regime_a_pct=None,
            boxx_min_regime_b_pct=None,
            non_boxx_max_exposure_pct=None,
            non_boxx_cap_band_pct=None,
            ch4_max_nominal_pct=None,
            ch4_max_loss_pct_nav=None,
            ch4_max_hold_trading_days=None,
            block_ch4_when_vts_above_1=False,
            allow_channel4=True,
            allow_any_new_long=True,
            suspected_regime_c=False,
            flag_exit_plus2x=False,
            flag_withdraw_core_to_boxx=False,
        )

    if eff_tier == TIER_CAUTION:
        return HyOasThrottleCaps(
            effective_tier=TIER_CAUTION,
            hysteresis_locked=eff_locked,
            allow_aggressive_mode=False,
            allow_unlock_aggressive_equity=False,
            lock_pure_1x_beta=True,
            plus2x_max_nav_pct=0.0,
            core_index_max_pct=CAUTION_CORE_INDEX_MAX_PCT,
            core_index_cap_band_pct=CAUTION_CORE_INDEX_CAP_BAND_PCT,
            boxx_min_regime_a_pct=None,
            boxx_min_regime_b_pct=None,
            non_boxx_max_exposure_pct=None,
            non_boxx_cap_band_pct=None,
            ch4_max_nominal_pct=THROTTLED_CH4_MAX_NOMINAL_PCT,
            ch4_max_loss_pct_nav=THROTTLED_CH4_MAX_LOSS_PCT_NAV,
            ch4_max_hold_trading_days=THROTTLED_CH4_MAX_HOLD_DAYS,
            block_ch4_when_vts_above_1=True,
            allow_channel4=True,
            allow_any_new_long=True,
            suspected_regime_c=False,
            flag_exit_plus2x=True,
            flag_withdraw_core_to_boxx=False,
        )

    if eff_tier == TIER_REDUCE:
        return HyOasThrottleCaps(
            effective_tier=TIER_REDUCE,
            hysteresis_locked=eff_locked,
            allow_aggressive_mode=False,
            allow_unlock_aggressive_equity=False,
            lock_pure_1x_beta=True,
            plus2x_max_nav_pct=0.0,
            core_index_max_pct=CAUTION_CORE_INDEX_MAX_PCT,
            core_index_cap_band_pct=CAUTION_CORE_INDEX_CAP_BAND_PCT,
            boxx_min_regime_a_pct=REDUCE_BOXX_MIN_REGIME_A_PCT,
            boxx_min_regime_b_pct=REDUCE_BOXX_MIN_REGIME_B_PCT,
            non_boxx_max_exposure_pct=None,
            non_boxx_cap_band_pct=None,
            ch4_max_nominal_pct=THROTTLED_CH4_MAX_NOMINAL_PCT,
            ch4_max_loss_pct_nav=THROTTLED_CH4_MAX_LOSS_PCT_NAV,
            ch4_max_hold_trading_days=THROTTLED_CH4_MAX_HOLD_DAYS,
            block_ch4_when_vts_above_1=True,
            allow_channel4=True,
            allow_any_new_long=True,
            suspected_regime_c=False,
            flag_exit_plus2x=True,
            flag_withdraw_core_to_boxx=True,
        )

    return HyOasThrottleCaps(
        effective_tier=TIER_SYSTEMIC,
        hysteresis_locked=eff_locked,
        allow_aggressive_mode=False,
        allow_unlock_aggressive_equity=False,
        lock_pure_1x_beta=True,
        plus2x_max_nav_pct=0.0,
        core_index_max_pct=SYSTEMIC_NON_BOXX_MAX_PCT,
        core_index_cap_band_pct=SYSTEMIC_NON_BOXX_CAP_BAND_PCT,
        boxx_min_regime_a_pct=100.0 - SYSTEMIC_NON_BOXX_MAX_PCT,
        boxx_min_regime_b_pct=100.0 - SYSTEMIC_NON_BOXX_MAX_PCT,
        non_boxx_max_exposure_pct=SYSTEMIC_NON_BOXX_MAX_PCT,
        non_boxx_cap_band_pct=SYSTEMIC_NON_BOXX_CAP_BAND_PCT,
        ch4_max_nominal_pct=0.0,
        ch4_max_loss_pct_nav=0.0,
        ch4_max_hold_trading_days=THROTTLED_CH4_MAX_HOLD_DAYS,
        block_ch4_when_vts_above_1=True,
        allow_channel4=False,
        allow_any_new_long=False,
        suspected_regime_c=True,
        flag_exit_plus2x=True,
        flag_withdraw_core_to_boxx=True,
    )


# ---------------------------------------------------------------------------
# 繁體中文顯示格式化
# ---------------------------------------------------------------------------


def tier_badge(tier: HyOasTier) -> str:
    """回傳層級對應的繁體中文燈號徽章。"""
    return _TIER_BADGES[tier]


def _fmt_bps(value: Optional[float]) -> str:
    num = _finite_float(value)
    if num is None:
        return "--"
    if abs(num - round(num)) < 1e-6:
        return str(round(num))
    return f"{num:.1f}"


def _fmt_change_bps(value: Optional[float]) -> str:
    num = _finite_float(value)
    if num is None:
        return "--"
    if abs(num - round(num)) < 1e-6:
        return f"{round(num):+d}"
    return f"{num:+.1f}"


def format_hy_oas_metrics_summary(state: HyOasState) -> str:
    """格式化 HY OAS、IG OAS、HY−IG 利差與 FRED 日期摘要。"""
    fred_str = (
        state.last_fred_date.isoformat()
        if _is_valid_date(state.last_fred_date)
        else "--"
    )
    return (
        f"HY OAS {_fmt_bps(state.hy_oas)} bps (1M {_fmt_change_bps(state.hy_oas_1m)})"
        f"｜IG OAS {_fmt_bps(state.ig_oas)} bps (1M {_fmt_change_bps(state.ig_oas_1m)})"
        f"｜HY−IG {_fmt_bps(state.hy_ig_spread)} bps "
        f"(1M {_fmt_change_bps(state.hy_ig_spread_1m)})"
        f"｜FRED {fred_str}"
    )


def format_hy_oas_status_line(state: HyOasState) -> str:
    """組合燈號、預警／恢復倒數與指標摘要的單行狀態字串。"""
    if not state.data_available:
        return "⚠️ 資料不可用（僅限制新進場）"
    parts: list[str] = [tier_badge(state.effective_tier)]
    if state.pending_tier is not None and state.consecutive_breach_days == 1:
        parts.append(_PENDING_SINGLE_DAY_WARNING)
    if state.hysteresis_locked:
        parts.append(
            f"非對稱恢復倒數 {state.recovery_streak_days}/{RECOVERY_REQUIRED_DAYS} 日"
        )
    parts.append(format_hy_oas_metrics_summary(state))
    return "｜".join(parts)


def format_hy_oas_action_flags(state: HyOasState) -> tuple[str, ...]:
    """依生效層級回傳目前啟用的風控動作旗標。"""
    if not state.data_available:
        return ()
    eff = effective_throttle_tier(state.effective_tier, state.hysteresis_locked)
    flags: list[str] = []
    if TIER_SEVERITY[eff] >= TIER_SEVERITY[TIER_CAUTION]:
        flags.append(_FLAG_EXIT_PLUS2X)
    if TIER_SEVERITY[eff] >= TIER_SEVERITY[TIER_REDUCE]:
        flags.append(_FLAG_WITHDRAW_CORE_TO_BOXX)
    if eff == TIER_SYSTEMIC:
        flags.append(FLAG_BLOCK_ALL_NEW_LONGS)
    return tuple(flags)


def format_hy_oas_summary_lines(state: HyOasState) -> tuple[str, ...]:
    """回傳供報告與 Embed 使用的結構化繁體中文摘要行。"""
    lines: list[str] = [format_hy_oas_status_line(state)]
    flags = format_hy_oas_action_flags(state)
    if flags:
        lines.append("動作旗標：" + "／".join(flags))
    if state.reason:
        lines.append(f"判定依據：{state.reason}")
    return tuple(lines)
