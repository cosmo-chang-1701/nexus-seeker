"""體制風險參數組（基準／擴張）的單一來源與選擇器狀態機。

葉模組：只匯入標準函式庫，讓 `mdd_guard`／`push_engine` 匯入時不會循環。
純函式：不做 I/O、不讀資料庫、不呼叫 `now()`；交易日曆由呼叫端注入。
缺值、NaN、inf、bool、未知字串一律走基準版路徑（fail-closed）。

兩種 profile 的用途不同：
- entry profile：新進場參數；條件一不成立就立即降回基準。
- guard profile：MDD 守門門檻；降檔有遲滯，回撤回到基準版黃燈線以上才換回基準。

單位：段位為股數；`*_dd`／`*_mdd` 為 ≤ 0 的小數；`*_pct`／`*_pct_nav` 為百分數。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Literal, Optional, TypeGuard

ProfileName = Literal["CONSERVATIVE", "AGGRESSIVE"]
HyOasTier = Literal["NORMAL", "CAUTION", "REDUCE", "SYSTEMIC"]

PROFILE_MODE_LOCKED = "LOCKED_CONSERVATIVE"
PROFILE_MODE_AUTO = "AUTO_SWITCH"
PROFILE_MODES: tuple[str, ...] = (PROFILE_MODE_LOCKED, PROFILE_MODE_AUTO)

UPGRADE_DEBOUNCE_EOD_COUNT = 3
# 與 push_engine.router.UNLOCK_AGGRESSIVE_EQUITY_MIN_BUFFER_PCT 相等（由測試釘住）
UNLOCK_MIN_BUFFER_PCT = 1.0
UNLOCK_MAX_VTS_RATIO = 1.0

REASON_MODE_LOCKED = "MODE_LOCKED"
REASON_REGIME_NOT_A = "REGIME_NOT_A"
REASON_BUFFER_LOW = "BUFFER_LOW"
REASON_UNLOCK_FALSE = "UNLOCK_FALSE"
REASON_MDD_RED_OR_UNKNOWN = "MDD_RED_OR_UNKNOWN"
# 維持條件成立，但升檔所需的「燈號正常且回撤高於黃燈線」未成立
REASON_MDD_NOT_RECOVERED = "MDD_NOT_RECOVERED"
REASON_DEBOUNCING = "DEBOUNCING"
REASON_ACTIVE = "ACTIVE"
REASON_GUARD_HOLD = "GUARD_HOLD"
REASON_HY_OAS_LOCKED = "HY_OAS_LOCKED"
# 黃燈造成的降檔在黃燈解除後、重新升檔前的標記：期間沿用擴張版 guard
REASON_HY_CAUTION_CARRY = "HY_CAUTION_CARRY"
_CAUTION_CARRY_REASONS: frozenset[str] = frozenset(
    {REASON_HY_OAS_LOCKED, REASON_HY_CAUTION_CARRY}
)

_HY_OAS_LOCKED_TIERS: frozenset[str] = frozenset({"CAUTION", "REDUCE", "SYSTEMIC"})

# 燈號字串與 mdd_guard 的 STATE_* 相同（葉模組不得匯入它）
_MDD_NORMAL = "NORMAL"
_MDD_YELLOW = "YELLOW_COOLDOWN"
_MDD_RED = "RED_LOCKOUT"
_ENTRY_OK_MDD_STATES = frozenset({_MDD_NORMAL, _MDD_YELLOW})

_BUFFER_EPS = 1e-9
_DD_EPS = 1e-12
# 往回找前一個交易日的日曆天上限
_MAX_LOOKBACK_DAYS = 30


@dataclass(frozen=True)
class RegimeRiskProfile:
    """一組體制風險參數。不得放入任何會影響五條鐵律的欄位。"""

    name: ProfileName
    # MDD 守門（紅燈值同時是再武裝線；設計目標只供顯示與文件）
    mdd_yellow_dd: float
    mdd_red_dd: float
    mdd_design_target_dd: float
    # 通道 4 靜默閘門例外
    ch4_exempt_min_rolling_30d_mdd: float
    ch4_macro_keep_min_rolling_30d_mdd: float
    ch4_macro_keep_max_gap_loss_pct_nav: float
    ch4_macro_keep_min_gain_pct: Optional[float]
    # 體制 A 通道 1
    ch1_max_slots: int
    ch1_yellow_slots: int
    ch1_boxx_min_nav_pct: float
    ch1_stage_shares: tuple[int, int, int]
    ch1_yellow_stage1_shares: int
    regime_a_max_equity_pct: float
    # 通道 2 Stage 0
    stage0_max_tickers: int
    stage0_max_total_pct: float
    stage0_max_single_pct: float
    stage0_max_loss_pct_nav: float
    # 通道 3 相對強勢龍頭
    rs_max_capital_pct: float
    rs_risk_max_pct: float
    rs_max_loss_pct_nav: float
    # 體制 B 合併上限
    regime_b_max_total_pct: float
    regime_b_boxx_min_nav_pct: float
    regime_b_max_stop_loss_pct_nav: float
    regime_b_with_ch4_max_total_pct: float
    # 通道 4 催化反彈
    ch4_max_nominal_pct: float
    ch4_max_loss_pct_nav: float
    ch4_breakeven_trigger_gain_pct: float
    ch4_max_hold_trading_days: int
    # Covered Call 開倉 Delta 區間
    cc_open_delta_min: float
    cc_open_delta_max: float


REGIME_PROFILE_CONSERVATIVE = RegimeRiskProfile(
    name="CONSERVATIVE",
    mdd_yellow_dd=-0.050,
    mdd_red_dd=-0.068,
    mdd_design_target_dd=-0.075,
    ch4_exempt_min_rolling_30d_mdd=-0.025,
    ch4_macro_keep_min_rolling_30d_mdd=-0.020,
    ch4_macro_keep_max_gap_loss_pct_nav=0.50,
    ch4_macro_keep_min_gain_pct=None,
    ch1_max_slots=2,
    ch1_yellow_slots=1,
    ch1_boxx_min_nav_pct=40.0,
    ch1_stage_shares=(30, 40, 30),
    ch1_yellow_stage1_shares=15,
    regime_a_max_equity_pct=60.0,
    stage0_max_tickers=2,
    stage0_max_total_pct=12.0,
    stage0_max_single_pct=6.0,
    stage0_max_loss_pct_nav=0.20,
    rs_max_capital_pct=10.0,
    rs_risk_max_pct=10.0,
    rs_max_loss_pct_nav=1.0,
    regime_b_max_total_pct=22.0,
    regime_b_boxx_min_nav_pct=78.0,
    regime_b_max_stop_loss_pct_nav=1.4,
    regime_b_with_ch4_max_total_pct=25.0,
    ch4_max_nominal_pct=6.0,
    ch4_max_loss_pct_nav=0.30,
    ch4_breakeven_trigger_gain_pct=2.5,
    ch4_max_hold_trading_days=3,
    cc_open_delta_min=0.20,
    cc_open_delta_max=0.25,
)

REGIME_PROFILE_AGGRESSIVE = RegimeRiskProfile(
    name="AGGRESSIVE",
    mdd_yellow_dd=-0.100,
    mdd_red_dd=-0.140,
    mdd_design_target_dd=-0.160,
    ch4_exempt_min_rolling_30d_mdd=-0.045,
    ch4_macro_keep_min_rolling_30d_mdd=-0.035,
    ch4_macro_keep_max_gap_loss_pct_nav=0.75,
    ch4_macro_keep_min_gain_pct=1.5,
    ch1_max_slots=3,
    ch1_yellow_slots=2,
    ch1_boxx_min_nav_pct=20.0,
    ch1_stage_shares=(40, 35, 25),
    ch1_yellow_stage1_shares=20,
    regime_a_max_equity_pct=80.0,
    stage0_max_tickers=2,
    stage0_max_total_pct=15.0,
    stage0_max_single_pct=6.0,
    stage0_max_loss_pct_nav=0.35,
    rs_max_capital_pct=15.0,
    rs_risk_max_pct=7.5,
    rs_max_loss_pct_nav=1.1,
    regime_b_max_total_pct=22.0,
    regime_b_boxx_min_nav_pct=78.0,
    regime_b_max_stop_loss_pct_nav=1.4,
    regime_b_with_ch4_max_total_pct=35.0,
    ch4_max_nominal_pct=10.0,
    ch4_max_loss_pct_nav=0.60,
    ch4_breakeven_trigger_gain_pct=2.5,
    ch4_max_hold_trading_days=4,
    cc_open_delta_min=0.25,
    cc_open_delta_max=0.30,
)


def profile_by_name(name: object) -> RegimeRiskProfile:
    """依名稱取得參數組；未知值一律回基準版。"""
    if name == "AGGRESSIVE":
        return REGIME_PROFILE_AGGRESSIVE
    return REGIME_PROFILE_CONSERVATIVE


def yellow_level_label(profile: RegimeRiskProfile) -> str:
    """黃燈燈號的顯示文字。"""
    if profile.ch1_yellow_slots == 1:
        return f"黃燈降檔 首段 {profile.ch1_yellow_stage1_shares} 股・單槽"
    return (
        f"黃燈降檔 首段 {profile.ch1_yellow_stage1_shares} 股・"
        f"{profile.ch1_yellow_slots} 槽"
    )


@dataclass(frozen=True)
class ProfileObservation:
    """一次收盤觀測。"""

    trade_date: date
    regime: Optional[str]
    spx_buffer_pct: Optional[float]
    unlock_aggressive_equity: Optional[bool]
    mdd_state: Optional[str]
    last_dd: Optional[float]
    unlock_full_cc: Optional[bool] = None
    hy_oas_tier: Optional[HyOasTier] = None
    hy_oas_hysteresis_locked: bool = False
    # 未經 HY OAS 路由疊加的原始 VTS；黃燈時用來辨識期限倒掛
    vts_ratio: Optional[float] = None


@dataclass(frozen=True)
class ProfileSelectorState:
    entry_profile: ProfileName
    guard_profile: ProfileName
    upgrade_streak: int
    last_observed_trade_date: Optional[date]
    reason_code: str
    last_regime: Optional[str]


INITIAL_SELECTOR_STATE = ProfileSelectorState(
    entry_profile="CONSERVATIVE",
    guard_profile="CONSERVATIVE",
    upgrade_streak=0,
    last_observed_trade_date=None,
    reason_code="",
    last_regime=None,
)


def _is_finite_number(value: object) -> TypeGuard[float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # 超出 float 範圍的整數
        return False


def _dd_above(last_dd: Optional[float], threshold: float) -> bool:
    return _is_finite_number(last_dd) and last_dd > threshold + _DD_EPS


def _is_hy_oas_locked(
    hy_oas_tier: Optional[str], hy_oas_hysteresis_locked: bool
) -> bool:
    """HY OAS 任何非綠燈層級或遲滯鎖定時，新進場強制鎖定基準模式。"""
    return hy_oas_hysteresis_locked is True or hy_oas_tier in _HY_OAS_LOCKED_TIERS


def _entry_blocker(obs: ProfileObservation) -> Optional[str]:
    """回傳第一個不成立的維持／升檔條件；全部成立回 None。"""
    if _is_hy_oas_locked(obs.hy_oas_tier, obs.hy_oas_hysteresis_locked):
        return REASON_HY_OAS_LOCKED
    return _market_blocker(obs)


def _market_blocker(obs: ProfileObservation) -> Optional[str]:
    """HY OAS 以外的阻擋條件。"""
    if obs.regime != "A":
        return REASON_REGIME_NOT_A
    buffer_pct = obs.spx_buffer_pct
    if not (
        _is_finite_number(buffer_pct)
        and buffer_pct > UNLOCK_MIN_BUFFER_PCT + _BUFFER_EPS
    ):
        return REASON_BUFFER_LOW
    # 黃燈時路由疊加必定關閉解鎖旗標，改以原始 VTS 判定（倒掛或未知即不成立）
    if obs.hy_oas_tier == "CAUTION":
        vts = obs.vts_ratio
        if not (_is_finite_number(vts) and vts <= UNLOCK_MAX_VTS_RATIO + _BUFFER_EPS):
            return REASON_UNLOCK_FALSE
    elif obs.unlock_aggressive_equity is not True:
        return REASON_UNLOCK_FALSE
    if obs.mdd_state not in _ENTRY_OK_MDD_STATES:
        return REASON_MDD_RED_OR_UNKNOWN
    return None


def _previous_trading_day(
    day: date, is_trading_day: Callable[[date], bool]
) -> Optional[date]:
    cursor = day
    for _ in range(_MAX_LOOKBACK_DAYS):
        cursor -= timedelta(days=1)
        if is_trading_day(cursor):
            return cursor
    return None


def _next_streak(
    prev: ProfileSelectorState,
    trade_date: date,
    is_trading_day: Callable[[date], bool],
) -> int:
    last = prev.last_observed_trade_date
    if last is not None and trade_date <= last:
        return prev.upgrade_streak  # 同日或更早日期重送：冪等
    if not is_trading_day(trade_date):
        return prev.upgrade_streak  # 非交易日不算一次收盤確認
    if last is not None and last == _previous_trading_day(trade_date, is_trading_day):
        return prev.upgrade_streak + 1
    return 1


def select_regime_profile(
    prev: ProfileSelectorState,
    obs: ProfileObservation,
    *,
    mode: object,
    is_trading_day: Callable[[date], bool],
    debounce_days: int = UPGRADE_DEBOUNCE_EOD_COUNT,
) -> ProfileSelectorState:
    """依一次收盤觀測推進選擇器狀態。降檔立即生效，升檔需連續交易日確認。"""
    entry: ProfileName = "CONSERVATIVE"
    streak = 0

    if mode != PROFILE_MODE_AUTO:
        reason = REASON_MODE_LOCKED
    else:
        blocker = _entry_blocker(obs)
        if blocker is not None:
            reason = blocker
        elif prev.entry_profile == "AGGRESSIVE":
            entry = "AGGRESSIVE"
            streak = prev.upgrade_streak
            reason = REASON_ACTIVE
        elif obs.mdd_state != _MDD_NORMAL or not _dd_above(
            obs.last_dd, profile_by_name(prev.guard_profile).mdd_yellow_dd
        ):
            reason = REASON_MDD_NOT_RECOVERED
        else:
            streak = _next_streak(prev, obs.trade_date, is_trading_day)
            required = max(debounce_days, 1)
            if streak >= required:
                entry = "AGGRESSIVE"
                reason = REASON_ACTIVE
            else:
                reason = REASON_DEBOUNCING

    guard: ProfileName = entry
    # 黃燈只鎖進場參數組；🟠／🔴 與「綠燈仍鎖定」才解除降檔遲滯
    hy_releases_guard = obs.hy_oas_tier != "CAUTION" and _is_hy_oas_locked(
        obs.hy_oas_tier, obs.hy_oas_hysteresis_locked
    )
    if (
        not hy_releases_guard
        and entry != "AGGRESSIVE"
        and prev.guard_profile == "AGGRESSIVE"
    ):
        # 只因黃燈造成的降檔，不論回撤多少都不改持久化的 guard
        caused_by_caution = prev.reason_code in _CAUTION_CARRY_REASONS or (
            obs.hy_oas_tier == "CAUTION" and prev.entry_profile == "AGGRESSIVE"
        )
        recovered = _dd_above(obs.last_dd, REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd)
        if (
            mode == PROFILE_MODE_AUTO
            and caused_by_caution
            and _market_blocker(obs) is None
        ):
            guard = "AGGRESSIVE"
            reason = (
                REASON_HY_OAS_LOCKED
                if obs.hy_oas_tier == "CAUTION"
                else REASON_HY_CAUTION_CARRY
            )
        elif not (recovered and obs.mdd_state != _MDD_RED):
            guard = "AGGRESSIVE"
            reason = REASON_GUARD_HOLD

    last = prev.last_observed_trade_date
    return ProfileSelectorState(
        entry_profile=entry,
        guard_profile=guard,
        upgrade_streak=streak,
        last_observed_trade_date=(
            obs.trade_date if last is None else max(last, obs.trade_date)
        ),
        reason_code=reason,
        last_regime=obs.regime,
    )


def effective_entry_profile(
    state: ProfileSelectorState,
    *,
    mode: object,
    live_regime: Optional[str],
    live_unlock_aggressive_equity: Optional[bool] = None,
    live_unlock_full_cc: Optional[bool] = None,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> RegimeRiskProfile:
    """新進場實際使用的參數組：收盤狀態與即時條件都成立才回擴張版。"""
    if _is_hy_oas_locked(hy_oas_tier, hy_oas_hysteresis_locked):
        return REGIME_PROFILE_CONSERVATIVE
    # 僅在呼叫端尚未遷移（未傳 live_unlock_aggressive_equity）時退回舊參數
    effective_unlock = (
        live_unlock_full_cc
        if live_unlock_aggressive_equity is None
        else live_unlock_aggressive_equity
    )
    if (
        state.entry_profile == "AGGRESSIVE"
        and mode == PROFILE_MODE_AUTO
        and live_regime == "A"
        and effective_unlock is True
    ):
        return REGIME_PROFILE_AGGRESSIVE
    return REGIME_PROFILE_CONSERVATIVE


def guard_profile_of(state: ProfileSelectorState) -> RegimeRiskProfile:
    """MDD 守門實際使用的參數組。"""
    return profile_by_name(state.guard_profile)


_TEXT_MODE_LOCKED = "設定為固定基準"
_TEXT_NOT_EVALUATED = "尚未評估"


def reason_text(state: ProfileSelectorState) -> str:
    """狀態原因的繁體中文說明；未知原因碼回「尚未評估」。"""
    code = state.reason_code
    if code == REASON_REGIME_NOT_A:
        if state.last_regime in ("B", "C"):
            return f"體制 {state.last_regime}"
        return "體制未知"
    if code == REASON_DEBOUNCING:
        return f"升檔確認中 {state.upgrade_streak}/{UPGRADE_DEBOUNCE_EOD_COUNT}"
    if code == REASON_HY_CAUTION_CARRY:
        return (
            f"黃燈解除後升檔確認中 {state.upgrade_streak}/{UPGRADE_DEBOUNCE_EOD_COUNT}"
        )
    if code == REASON_GUARD_HOLD:
        line = f"{abs(REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd) * 100:.1f}"
        return f"降檔遲滯：MDD 門檻維持擴張版直到回撤回到 −{line}% 以上"
    return {
        REASON_MODE_LOCKED: _TEXT_MODE_LOCKED,
        REASON_BUFFER_LOW: f"SPX 緩衝未超過 +{UNLOCK_MIN_BUFFER_PCT}%",
        REASON_UNLOCK_FALSE: f"積極權益解鎖未成立（VTS > {UNLOCK_MAX_VTS_RATIO:.2f} 或未知）",
        REASON_MDD_RED_OR_UNKNOWN: "MDD 紅燈或狀態未知",
        REASON_MDD_NOT_RECOVERED: "MDD 非正常燈號或回撤未回到黃燈線以上",
        REASON_HY_OAS_LOCKED: "HY OAS 節流鎖定基準模式（黃燈以上或遲滯鎖定）",
        REASON_ACTIVE: "條件成立",
    }.get(code, _TEXT_NOT_EVALUATED)


def explain_effective(
    mode: object, state: Optional[ProfileSelectorState]
) -> tuple[str, str]:
    """回傳（生效名稱「基準」或「擴張」, 原因）。"""
    if mode != PROFILE_MODE_AUTO:
        return "基準", _TEXT_MODE_LOCKED
    if state is None:
        return "基準", _TEXT_NOT_EVALUATED
    name = "擴張" if state.entry_profile == "AGGRESSIVE" else "基準"
    # 模式剛切換、尚未重新評估時，舊原因碼已不適用
    if state.reason_code == REASON_MODE_LOCKED:
        return name, _TEXT_NOT_EVALUATED
    return name, reason_text(state)


def profile_mode_label(profile: Optional[RegimeRiskProfile]) -> str:
    """推播卡片標題的模式前綴；缺值一律視為保守模式。"""
    if profile is not None and profile.name == "AGGRESSIVE":
        return f"[積極模式 {abs(profile.mdd_design_target_dd) * 100:.1f}%]"
    target = REGIME_PROFILE_CONSERVATIVE.mdd_design_target_dd
    return f"[保守模式 {abs(target) * 100:.1f}%]"


def _switch_status_text(flag: Optional[bool], *, unlocked: str, locked: str) -> str:
    if flag is True:
        return unlocked
    if flag is False:
        return locked
    return "未評估"


def format_unlock_switches(
    unlock_aggressive_equity: Optional[bool],
    unlock_full_cc: Optional[bool],
) -> str:
    """回傳積極權益解鎖與 CC 開倉兩組獨立開關的繁體中文狀態文字。"""
    eq_txt = _switch_status_text(
        unlock_aggressive_equity, unlocked="已解鎖", locked="未解鎖"
    )
    cc_txt = _switch_status_text(unlock_full_cc, unlocked="已解鎖", locked="封鎖")
    return f"積極權益：{eq_txt}／CC 開倉：{cc_txt}"
