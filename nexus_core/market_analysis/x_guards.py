"""/x 單標的面板與批次雷達共用的進場防護規則。

葉節點純函式模組：不做 I/O、不讀資料庫、不讀時鐘、不匯入 `discord`。
時間相關輸入（資料年齡、距事件時數）一律由呼叫端傳入。
缺值（None／非有限值）絕不當成 0，也不得讓 NaN 通過比較。
所有門檻皆為 PRE_CALIBRATION（尚未經前向樣本校準）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, Optional

from market_analysis.hy_oas_throttle import (
    RECOVERY_REQUIRED_DAYS,
    TIER_SYSTEMIC,
    HyOasState,
    effective_throttle_tier,
    resolve_throttle_caps,
    tier_badge,
)
from market_analysis.push_engine.entry_geometry import (
    CH4_STOP_ATR15_MULT,
    CH4_STOP_MAX_PCT,
    CH4_STOP_MIN_PCT,
    channel_stop_geometry,
    effective_ceiling,
    first_wall_rr,
    near_support_invalidation,
)
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    classify_sto_dte_bucket,
    effective_confirmed_sto_cap,
)
from market_analysis.regime_profile import format_unlock_switches
from market_analysis.room_threshold import _ROOM_STOP_ATR_15M_MULTIPLIER

if TYPE_CHECKING:
    from market_analysis.push_engine.router import RegimeDecision
    from market_analysis.regime_hysteresis import RegimePhase

# ── 顯示文字 ──────────────────────────────────────────────────────────
LABEL_DATA_DEGRADED: str = "⏸ 觀察名單（數據降級/缺失）"
LABEL_CACHE_STALE: str = "⏸ 觀察名單（快取逾時）"
LABEL_AWAITING_DATA: str = "⏸ 觀察名單（等待補抓）"
LABEL_MACRO_OVERRIDE: str = "⏸ 觀察名單（宏觀負 Gamma 降級覆寫）"
LABEL_BELOW_VWAP: str = "⏸ 觀察名單（現價低於 VWAP）"
BADGE_WEEKLY_DOMINATED: str = "⚠️ 週選主導 (DTE≤2)"
TEXT_STOP_TOO_WIDE: str = "⛔ 停損過寬 (>8.5%)"
TEXT_STO_HARD_CAP: str = "⛔ STO 物理封頂"
TEXT_STO_UNTRACKED: str = "STO 封頂未追蹤"
TEXT_STO_UNKNOWN: str = "STO 狀態未知"

# ── 門檻（全部 PRE_CALIBRATION）───────────────────────────────────────
WEEKLY_DOMINANCE_MIN_SHARE: float = 0.50  # PRE_CALIBRATION
KEY_DATA_MAX_AGE_SECONDS: float = 1800.0  # PRE_CALIBRATION
# UOA 成交資料可供決策的年齡上限；各消費端應引用本常數。
UOA_MAX_AGE_SECONDS: float = KEY_DATA_MAX_AGE_SECONDS
EARNINGS_LOCK_HOURS: float = 72.0  # PRE_CALIBRATION
EARNINGS_LOCK_HOURS_REGULAR: float = 48.0  # PRE_CALIBRATION
EARNINGS_WARN_MAX_HOURS: float = 240.0  # PRE_CALIBRATION
# 停損常數與推播引擎通道 4 同源；葉節點用百分點，此處換回小數。
STOP_ATR15_MULT: float = CH4_STOP_ATR15_MULT  # PRE_CALIBRATION
STOP_MIN_PCT: float = CH4_STOP_MIN_PCT / 100  # PRE_CALIBRATION（小數：2.5%）
SUPPORT_ATR15_MULT: float = _ROOM_STOP_ATR_15M_MULTIPLIER  # PRE_CALIBRATION
STOP_MAX_WIDTH_PCT: float = CH4_STOP_MAX_PCT / 100  # PRE_CALIBRATION（小數：8.5%）
RR_MIN: float = 2.20  # PRE_CALIBRATION

_EPS: float = 1e-9
_PROTECTIVE_PREFIXES: tuple[str, ...] = ("🔴", "🚨", "🛑", "⛔")
# 尚未輪詢：完全沒有快取紀錄，沒有任何資料過期
_REASON_UOA_UNPOLLED: str = "UOA 尚無快取"
# 僅代表快取過期／沿用舊值的降級原因（非資料缺失或抓取失敗）
_CACHE_STALE_ONLY_REASONS: frozenset[str] = frozenset(
    {
        "GEX 快取逾時",
        "GEX 沿用舊快照",
        "UOA 快取逾時",
        "GEX 非最近 RTH 快照",
    }
)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _positive(value: Any) -> Optional[float]:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0.0 else None


# ── 宏觀狀態 ──────────────────────────────────────────────────────────
# 需另行標示遲滯狀態的 phase；其餘 phase 沿用 `label`
_PHASE_HEADS: dict[str, str] = {
    "A_HALF": "體制 A 縮半區",
    "AB_ALERT": "體制 A 遲滯警戒態",
    "B_HOLD": "體制 B（緩衝未達 +0.50%）",
    "B_PENDING": "體制 B（待收盤確認）",
}


@dataclass(frozen=True)
class MacroState:
    """大盤 Gamma 體制（SPY 代理 SPX）。spx_buffer_pct 為百分比（+0.85 即 +0.85%）。"""

    regime: Literal["A", "B", "C", "UNKNOWN"]
    spx_buffer_pct: Optional[float]
    b_zone: Optional[Literal["SHALLOW", "DEEP"]] = None
    vix: Optional[float] = None
    vts_ratio: Optional[float] = None
    allow_channel1: bool = False
    allow_channel4: bool = False
    ch4_reduced_sizing: bool = False
    risk_mode: Optional[Literal["CONSERVATIVE", "AGGRESSIVE"]] = None
    # MDD 設計目標，百分比正值（10.0 即 MDD ≤ 10.0%）
    mdd_design_target_pct: Optional[float] = None
    # 兩組獨立開關：積極權益解鎖（SPX > +1.0% 且 VTS ≤ 1.00）與 CC 開倉解鎖（含衰退警告）
    unlock_aggressive_equity: Optional[bool] = None
    unlock_full_cc: Optional[bool] = None
    # 沿用舊快照時的年齡（秒）；None 代表本次即時取得
    stale_age_seconds: Optional[float] = None
    hy_oas_state: Optional[HyOasState] = None
    # 套用收盤體制狀態後的階段；None 代表未套用或體制未知
    phase: Optional[RegimePhase] = None
    hysteresis_alert: bool = False

    @property
    def unlock_status_label(self) -> str:
        """積極權益與 CC 開倉開關狀態文字。"""
        return format_unlock_switches(
            self.unlock_aggressive_equity, self.unlock_full_cc
        )

    @property
    def detail_label(self) -> str:
        """`label` 加上 VTS、風險模式與快照年齡；僅供字數寬裕的版面使用。"""
        if self.regime == "UNKNOWN":
            text = "未知"
        else:
            vts = _finite(self.vts_ratio)
            vts_text = "VTS 未知" if vts is None else f"VTS {vts:.2f}"
            head = self._detail_head()
            text = (
                f"{head[:-1]}｜{vts_text}）"
                if head.endswith("）")
                else f"{head}（{vts_text}）"
            )
            target = _finite(self.mdd_design_target_pct)
            if self.risk_mode is not None and target is not None:
                mode = "積極" if self.risk_mode == "AGGRESSIVE" else "保守"
                text += f"｜{mode} MDD ≤ {target:.1f}%"
            if self.stale_age_seconds is not None:
                age = _finite(self.stale_age_seconds)
                minutes = "?" if age is None else str(max(1, math.ceil(age / 60.0)))
                text += f"（{minutes} 分鐘前快照）"
        if self.hy_oas_state is not None and not self.hy_oas_state.data_available:
            text += "｜HY OAS 資料不可用"
        elif self.hy_oas_state is not None:
            eff_tier = effective_throttle_tier(
                self.hy_oas_state.effective_tier,
                self.hy_oas_state.hysteresis_locked,
            )
            text += f"｜HY OAS {tier_badge(eff_tier)}"
            if (
                self.hy_oas_state.pending_tier is not None
                and self.hy_oas_state.consecutive_breach_days == 1
            ):
                text += "（連 1 日預警）"
            elif self.hy_oas_state.hysteresis_locked:
                text += (
                    f"（恢復 {self.hy_oas_state.recovery_streak_days}"
                    f"/{RECOVERY_REQUIRED_DAYS} 日）"
                )
        return text

    def _detail_head(self) -> str:
        """`detail_label` 的開頭：遲滯相關 phase 改用狀態文字並保留緩衝值。"""
        head = _PHASE_HEADS.get(self.phase or "")
        if head is None:
            return self.label
        buffer = _finite(self.spx_buffer_pct)
        if buffer is None:
            return head
        buffer_text = f"緩衝 {buffer:+.2f}%".replace("-", "−")
        if head.endswith("）"):
            return f"{head[:-1]}｜{buffer_text}）"
        return f"{head}（{buffer_text}）"

    @property
    def label(self) -> str:
        if self.regime == "UNKNOWN":
            return "未知"
        head: str = self.regime
        buffer = _finite(self.spx_buffer_pct)
        # 收盤狀態留在 B 而盤中已回到 Flip 上方時，不得標為負緩衝區間
        if self.phase == "B_HOLD" and buffer is not None and buffer >= 0.0:
            head += " 留駐"
        elif self.regime == "B" and self.b_zone is not None:
            head += " 淺負" if self.b_zone == "SHALLOW" else " 深負"
        if buffer is None:
            return head
        return f"{head}（緩衝 {f'{buffer:+.2f}'.replace('-', '−')}%）"


UNKNOWN_MACRO: MacroState = MacroState(regime="UNKNOWN", spx_buffer_pct=None)


def macro_state_from_decision(
    decision: RegimeDecision,
    *,
    vix: Optional[float] = None,
    vts_ratio: Optional[float] = None,
    risk_mode: Optional[Literal["CONSERVATIVE", "AGGRESSIVE"]] = None,
    mdd_design_target_pct: Optional[float] = None,
    mdd_known: bool = False,
    cc_open_blocked_known: bool = True,
    stale_age_seconds: Optional[float] = None,
    hy_oas_state: Optional[HyOasState] = None,
) -> MacroState:
    """路由結果轉為顯示狀態；MDD 未知時 Tier 1／通道 4 一律不放行，VTS 未知時通道 4 不放行。"""
    hy_systemic = (
        hy_oas_state is not None and hy_oas_state.effective_tier == TIER_SYSTEMIC
    )
    # HY OAS 降速器不允許積極模式（CAUTION／REDUCE／SYSTEMIC／持久鎖）時，
    # 不得沿用體制路由的積極股票解鎖；無降速器狀態時維持原行為。
    aggressive_mode_allowed = (
        hy_oas_state is None
        or resolve_throttle_caps(hy_oas_state).allow_aggressive_mode
    )
    return MacroState(
        regime=decision.regime,
        spx_buffer_pct=decision.spx_buffer_pct,
        b_zone=decision.regime_b_zone,
        vix=_finite(vix),
        vts_ratio=_finite(vts_ratio),
        allow_channel1=mdd_known and decision.allow_channel1 and not hy_systemic,
        allow_channel4=(
            mdd_known
            and _finite(vts_ratio) is not None
            and decision.allow_channel4
            and not hy_systemic
        ),
        ch4_reduced_sizing=(
            mdd_known
            and _finite(vts_ratio) is not None
            and decision.ch4_reduced_sizing
            and not hy_systemic
        ),
        risk_mode=risk_mode,
        mdd_design_target_pct=mdd_design_target_pct,
        unlock_aggressive_equity=(
            decision.unlock_aggressive_equity and aggressive_mode_allowed
        ),
        unlock_full_cc=decision.unlock_full_cc if cc_open_blocked_known else None,
        stale_age_seconds=stale_age_seconds,
        hy_oas_state=hy_oas_state,
        phase=decision.phase,
        hysteresis_alert=decision.hysteresis_alert,
    )


def _hy_systemic(s: MacroState) -> bool:
    """HY OAS 曝險降速器有效層級是否為 SYSTEMIC（系統性壓力）。"""
    return s.hy_oas_state is not None and s.hy_oas_state.effective_tier == TIER_SYSTEMIC


def macro_override_active(s: MacroState) -> bool:
    """體制 C、B 深負或 HY OAS 系統性壓力時覆寫為觀察名單；UNKNOWN 不覆寫。"""
    return (
        s.regime == "C" or (s.regime == "B" and s.b_zone == "DEEP") or _hy_systemic(s)
    )


def macro_allows_priority(s: MacroState) -> bool:
    """僅即時取得的體制 A 允許優先追蹤（沿用舊快照、遲滯警戒態不給）。

    HY OAS 系統性壓力（SYSTEMIC）時一律不給優先追蹤，與 macro_override_active 一致；
    NORMAL／CAUTION／REDUCE 與 hy_oas_state 缺席時維持原行為。
    """
    return (
        s.regime == "A"
        and not s.hysteresis_alert
        and s.stale_age_seconds is None
        and not _hy_systemic(s)
    )


# ── 警示文字 ──────────────────────────────────────────────────────────
def is_protective_alert(text: str) -> bool:
    return text.startswith(_PROTECTIVE_PREFIXES)


def data_degraded_tactical(text: str) -> str:
    """數據降級時：防護性警示保留並加註，其餘一律改為降級標籤。"""
    if is_protective_alert(text):
        return f"{text}（數據降級）"
    return LABEL_DATA_DEGRADED


def is_cache_stale_only_reasons(reasons: Sequence[str]) -> bool:
    """至少一項快取時效類原因，其餘僅可能為尚未輪詢時為 True。"""
    return any(r in _CACHE_STALE_ONLY_REASONS for r in reasons) and all(
        r in _CACHE_STALE_ONLY_REASONS or r == _REASON_UOA_UNPOLLED for r in reasons
    )


def is_awaiting_data_only_reasons(reasons: Sequence[str]) -> bool:
    """降級原因非空且全部為尚未輪詢時為 True。"""
    return bool(reasons) and all(r == _REASON_UOA_UNPOLLED for r in reasons)


def awaiting_data_tactical(tactical: str) -> str:
    """僅等待補抓時：防護性警示保留並加註，其餘一律改為等待補抓標籤。"""
    if is_protective_alert(tactical):
        return f"{tactical}（等待補抓）"
    return LABEL_AWAITING_DATA


def cache_stale_tactical(tactical: str) -> str:
    """僅快取逾時時：防護性警示保留並加註，其餘一律改為快取逾時標籤。"""
    if is_protective_alert(tactical):
        return f"{tactical}（快取逾時）"
    return LABEL_CACHE_STALE


# ── 週選主導 ──────────────────────────────────────────────────────────
def short_dte_gex_share(net_le2: Any, net_gt2: Any) -> Optional[float]:
    """DTE≤2 淨 GEX 的絕對值佔比：|le2| / (|le2| + |gt2|)。"""
    le2 = _finite(net_le2)
    gt2 = _finite(net_gt2)
    if le2 is None or gt2 is None:
        return None
    total = abs(le2) + abs(gt2)
    if not math.isfinite(total) or total <= 0.0:
        return None
    return abs(le2) / total


def is_weekly_dominated(share: Optional[float]) -> bool:
    value = _finite(share)
    return value is not None and value >= WEEKLY_DOMINANCE_MIN_SHARE


# ── VWAP 與支撐 ───────────────────────────────────────────────────────
def is_below_vwap(spot: Any, vwap: Any) -> bool:
    s = _positive(spot)
    v = _positive(vwap)
    return s is not None and v is not None and s < v


def nearest_positive_gex_support(
    profile: Mapping[Any, Any], spot: Any
) -> Optional[float]:
    """現價下方 GEX > 0 的最高履約價。"""
    price = _positive(spot)
    if price is None:
        return None
    best: Optional[float] = None
    for raw_strike, raw_gex in profile.items():
        strike = _positive(raw_strike)
        gex = _finite(raw_gex)
        if strike is None or gex is None or gex <= 0.0 or strike >= price:
            continue
        if best is None or strike > best:
            best = strike
    return best


# ── 停損與 R/R ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class StopPlan:
    """width_pct 為小數（0.085 即 8.5%）。"""

    stop_distance: float
    stop_price: float
    width_pct: float
    too_wide: bool
    target: Optional[float]
    rr: Optional[float]


def compact_stop_plan(
    price: Any,
    atr_15m: Any,
    support_strike: Any,
    call_wall: Any,
    confirmed_cap: Any,
) -> Optional[StopPlan]:
    """推播引擎通道 4 的停損與首牆 R/R；現價或 ATR15 缺失回 None（不當成 0）。

    支撐僅在現價下方 2.0% 內才納入；上檔為 min(CallWall, 現價上方已確認封頂)，
    CallWall 缺失或不高於現價時不給 R/R。超寬（`too_wide`）仍回傳全部數值。
    """
    px = _positive(price)
    atr = _positive(atr_15m)
    if px is None or atr is None:
        return None
    support = _positive(support_strike)
    invalidation = (
        None if support is None else near_support_invalidation({support: 1.0}, px, atr)
    )
    stop = channel_stop_geometry(
        "CH4", spot=px, atr_15m=atr, invalidation_line=invalidation
    )
    if stop is None or not stop.stop_price > 0:
        return None
    target = effective_ceiling(_positive(call_wall), (), px)
    cap = _positive(confirmed_cap)
    if target is not None and cap is not None and cap > px:
        target = min(target, cap)
    if target is not None and not target > px:
        target = None
    return StopPlan(
        stop_distance=stop.risk_per_share,
        stop_price=stop.stop_price,
        width_pct=stop.width_pct / 100,
        too_wide=stop.too_wide,
        target=target,
        rr=first_wall_rr(px, stop.risk_per_share, target),
    )


# ── STO 封頂 ──────────────────────────────────────────────────────────
def confirmed_cap_strike(
    records: Sequence[StoCapRecord], spot: Any, *, as_of: Optional[date] = None
) -> Optional[float]:
    """現價上方最低的 CONFIRMED_HARD_CAP 履約價。

    有給 as_of 時忽略到期日早於該日的紀錄（到期當日仍計入）。
    """
    price = _positive(spot)
    if price is None:
        return None
    if as_of is not None:
        cutoff = as_of.isoformat()
        records = [r for r in records if r.expiry >= cutoff]
    record = effective_confirmed_sto_cap(records, price)
    return None if record is None else float(record.strike)


def sto_status_label(dte: Optional[int], status: Optional[str]) -> str:
    """顯示用狀態代碼：status 優先；否則依 DTE 分桶；皆無法判定回「STO 狀態未知」。"""
    if status:
        return status
    if dte is None or isinstance(dte, bool) or dte < 0:
        return TEXT_STO_UNKNOWN
    bucket = classify_sto_dte_bucket(dte)
    return "PROVISIONAL_CAP_WARNING" if bucket == "MIDTERM_TWO_STAGE" else bucket


def sto_tracking_note(enabled: bool, read_ok: bool) -> Optional[str]:
    """追蹤未啟用或讀取失敗時的註記：沒有紀錄不代表沒有封頂。"""
    if not enabled:
        return TEXT_STO_UNTRACKED
    if not read_ok:
        return TEXT_STO_UNKNOWN
    return None


# ── 財報分級 ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class EarningsTier:
    kind: Literal["LOCK", "WARN"]
    text: str


def earnings_tier(
    hours: Any, *, lock_hours: float = EARNINGS_LOCK_HOURS
) -> Optional[EarningsTier]:
    h = _finite(hours)
    if h is None or h < 0.0:
        return None
    if h <= lock_hours:
        return EarningsTier("LOCK", f"🚨 財報地雷鎖 (E:{round(h)}h)")
    if h <= EARNINGS_WARN_MAX_HOURS:
        return EarningsTier(
            "WARN", f"⚠️ 財報前夕避險期 (E:{round(h / 24)}d｜防範機構 Put 壓盤)"
        )
    return None


# ── 數據降級 fail-closed ─────────────────────────────────────────────
def _expired(age_seconds: Optional[float]) -> bool:
    """年齡未提供不判定；提供但非有限值視為逾時。"""
    if age_seconds is None:
        return False
    age = _finite(age_seconds)
    return age is None or age > KEY_DATA_MAX_AGE_SECONDS


def data_fail_closed_reasons(
    *,
    intraday: bool,
    gex_stale: bool,
    gex_age_seconds: Optional[float],
    uoa_missing: bool,
    uoa_age_seconds: Optional[float],
    mp_degraded: bool,
    matrix: Optional[Mapping[str, Any]],
    gex_missing: bool = False,
    uoa_unpolled: bool = False,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if mp_degraded:
        reasons.append("MP 降級")
    if matrix is None or matrix.get("D") is None:
        reasons.append("MTF D 缺失")
    if matrix is None or matrix.get("15m") is None:
        reasons.append("MTF 15m 缺失")
    if intraday:
        if gex_missing:
            reasons.append("GEX 資料缺失")
        elif _expired(gex_age_seconds):
            reasons.append("GEX 快取逾時")
        elif gex_stale:
            reasons.append("GEX 沿用舊快照")
        if uoa_missing:
            reasons.append("UOA 抓取失敗")
        elif uoa_unpolled:
            reasons.append(_REASON_UOA_UNPOLLED)
        elif _expired(uoa_age_seconds):
            reasons.append("UOA 快取逾時")
    elif gex_stale:
        reasons.append("GEX 非最近 RTH 快照")
    return tuple(reasons)
