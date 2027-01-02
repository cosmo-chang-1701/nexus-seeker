"""推播引擎第三層共用積木：共通否決、動能快照、風險算術與結果型別。

三個通道（CH1／STAGE0／RS_LEADER）共用同一組否決規則；本模組為純函式，
不做 I/O、不讀資料庫、不呼叫 `now()`，日期一律由呼叫端傳入。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Literal, Optional

from market_analysis.dynamic_rollover.regime_hedge_sizing import EARNINGS_ISOLATION_DAYS
from market_analysis.regime_profile import RegimeRiskProfile

if TYPE_CHECKING:
    from market_analysis.push_engine.ch1_mechanisms import PinNoiseResult, RetestPlan
    from market_analysis.squeeze_entry.timeframes import TimeframeState

Channel = Literal["CH1", "STAGE0", "RS_LEADER", "CH4"]
EntryStatus = Literal["ENTRY", "WATCH", "VETOED", "BLOCKED"]
EntryKind = Literal[
    "STANDARD",
    "SLOW_BULL_EXEMPT",
    "RETEST",
    "CH4_DUAL_RESONANCE",
    "CH4_PEAD",
    "TIER2_BREAKOUT",
    "TIER2_PULLBACK",
    "IPO_LIGHT_EVENT",
]
Ch4Path = Literal["A", "B", "C"]
WatchKind = Literal["RETEST_AMBUSH", "PIN_NOISE", "STO_PROVISIONAL_CAP"]

# 財報隔離天數（美東日曆日 0–2 天 ≈ 48 小時），沿用既有常數不重打
EARNINGS_LOCK_DAYS: int = EARNINGS_ISOLATION_DAYS
# 通道 4 財報隔離天數（美東日曆日 0–3 天 ≈ 72 小時）
CH4_EARNINGS_LOCK_DAYS: int = 3
# GEX 資料年齡上限（分鐘）
GEX_MAX_AGE_MINUTES: float = 30.0
# 乖離比較容差：避免浮點誤差把剛好等於上限的價位誤否決
MAX_PAIN_PREMIUM_EPS: float = 1e-9
# Max Pain 正乖離上限（%）：高於此值否決。CH1／STAGE0 以現價為分母，RS_LEADER 以 Max Pain 為分母
MAX_PAIN_MAX_PREMIUM_PCT: dict[str, float] = {
    "CH1": 15.0,
    "STAGE0": 15.0,
    "RS_LEADER": 25.0,
}

# 通道 4 規範常數（與第二層評估器及推播卡片共用單一來源）
CH4_MAX_ACTIVE: int = 1
CH4_MAX_PAIN_MAX_DEVIATION_PCT: float = 18.0
# 通道 4 路徑 A／B：現價貼近 20 日低點（≤ 低點 × 1.12）時的 Max Pain 偏離上限（%）
CH4_MAX_PAIN_NEAR_LOW_DEVIATION_PCT: float = 22.0
CH4_MAX_PAIN_NEAR_LOW_MULT: float = 1.12
CH4_LOW_LOOKBACK_SESSIONS: int = 20
CH4_ACTION_BREAKEVEN_LOCK: str = "CH4_BREAKEVEN_LOCK"
CH4_ACTION_TIME_STOP: str = "CH4_TIME_STOP"
CH4_ACTION_LIQUIDATE: str = "LIQUIDATE_CH4"
CH4_ACTION_MACRO_FLATTEN: str = "CH4_MACRO_FLATTEN"
CH4_ACTION_MACRO_KEEP: str = "CH4_MACRO_KEEP"
# 通道 4 單筆硬停損寬度上限（%）：寬度較大時由 0.30% NAV 風險預算自動縮減股數
CH4_STOP_MAX_PCT: float = 8.5
# 通道 4 跳空壓力情境（%）：停損失效、隔夜直接跳空的假設跌幅
CH4_GAP_SHOCK_PCT: float = 15.0
# 通道 4 各路徑的保本鎖觸發浮盈（%）；其餘情況取參數組的 ch4_breakeven_trigger_gain_pct
CH4_PATH_A_CONSERVATIVE_BREAKEVEN_PCT: float = 3.0
CH4_PATH_C_BREAKEVEN_PCT: float = 2.5

_CHANNEL_LABEL: dict[str, str] = {
    "CH1": "Tier 1",
    "STAGE0": "第 0 段 A（超跌反轉｜軌道 2A）",
    "RS_LEADER": "RS 龍頭零股",
    "CH4": "通道 4",
}


@dataclass(frozen=True)
class DataQuality:
    """資料品質旗標，由呼叫端自快照彙整。"""

    max_pain_degraded: bool
    using_cached_data: bool
    gex_age_minutes: Optional[float]
    micro_15m_available: bool


@dataclass(frozen=True)
class MomentumSnapshot:
    """W／3D／D／65m／15m 的擠壓動能值、日線動能顏色、綠點與擠壓狀態。"""

    w: Optional[float] = None
    d3: Optional[float] = None
    d: Optional[float] = None
    m65: Optional[float] = None
    d_color: Optional[str] = None
    m15: Optional[float] = None
    d_green_dot: bool = False
    d_prev: Optional[float] = None
    d_squeeze_status: Optional[str] = None

    def all_positive(self, *fields: str) -> bool:
        """指定欄位（w／d3／d／m65／m15）皆有值且大於 0 才為真；未指定欄位時為假。"""
        if not fields:
            return False
        for name in fields:
            value: Optional[float] = getattr(self, name)
            if value is None or not value > 0:
                return False
        return True

    @property
    def d_expanding(self) -> bool:
        """日線動能為正且顏色為 LightBlue（正且上升）。"""
        return self.d is not None and self.d > 0 and self.d_color == "LightBlue"

    @property
    def d_converging_from_negative(self) -> bool:
        """日線動能仍為負值，但呈金黃色或較前值收斂上升。"""
        return (
            self.d is not None
            and math.isfinite(self.d)
            and self.d < 0
            and (
                self.d_color == "Golden"
                or (
                    self.d_prev is not None
                    and math.isfinite(self.d_prev)
                    and self.d > self.d_prev
                )
            )
        )

    @property
    def d_catalyst_momentum_ok(self) -> bool:
        """日線催化動能合格：D 有限且 > 0，或 D < 0 且為 Golden／較前值收斂上升。

        綠點僅在 D > 0 時有效（已含於 D > 0）；D 為 0、缺失或非有限一律不合格。不受「⚪ 解除」／「Release」影響。
        """
        d_positive = self.d is not None and math.isfinite(self.d) and self.d > 0
        return d_positive or self.d_converging_from_negative


def momentum_from_matrix(matrix: Mapping[str, TimeframeState]) -> MomentumSnapshot:
    """自擠壓矩陣取動能快照；缺少的時間框架對應欄位為 None。"""

    def _value(key: str) -> Optional[float]:
        state = matrix.get(key)
        return None if state is None else state.momentum_value

    d_state = matrix.get("D")
    return MomentumSnapshot(
        w=_value("W"),
        d3=_value("3D"),
        d=_value("D"),
        m65=_value("65m"),
        d_color=None if d_state is None else d_state.momentum_color,
        m15=_value("15m"),
        d_green_dot=False if d_state is None else bool(d_state.green_dot),
        d_squeeze_status=None if d_state is None else d_state.squeeze_level,
    )


@dataclass(frozen=True)
class VetoResult:
    """共通否決結果；passed 為真時 reasons 為空，備註（如財報日未知）放在 notes。"""

    passed: bool
    reasons: tuple[str, ...]
    max_pain_premium_pct: Optional[float]
    notes: tuple[str, ...] = ()
    # 本次套用的 Max Pain 上限（%）
    max_pain_limit_pct: Optional[float] = None


def ch4_max_pain_limit_pct(spot: float, low_20d: Optional[float]) -> float:
    """通道 4 路徑 A／B 的 Max Pain 偏離上限（%）。

    現價 ≤ 20 日低點 × 1.12 時為 22.0，其餘為 18.0；低點或現價缺失、無效一律 18.0。
    """
    if low_20d is None or not math.isfinite(low_20d) or low_20d <= 0:
        return CH4_MAX_PAIN_MAX_DEVIATION_PCT
    if not math.isfinite(spot) or spot <= 0:
        return CH4_MAX_PAIN_MAX_DEVIATION_PCT
    if spot <= low_20d * CH4_MAX_PAIN_NEAR_LOW_MULT + MAX_PAIN_PREMIUM_EPS:
        return CH4_MAX_PAIN_NEAR_LOW_DEVIATION_PCT
    return CH4_MAX_PAIN_MAX_DEVIATION_PCT


def max_pain_premium_pct(spot: float, max_pain: Optional[float]) -> Optional[float]:
    """Max Pain 乖離百分比 (spot − MP) / MP × 100；MP 缺失或非正時為 None。"""
    if max_pain is None or not math.isfinite(max_pain) or max_pain <= 0:
        return None
    if not math.isfinite(spot):
        return None
    return (spot - max_pain) / max_pain * 100.0


def max_pain_deviation_from_price_pct(
    spot: float, max_pain: Optional[float]
) -> Optional[float]:
    """以現價為分母的 Max Pain 偏離百分比 (spot − MP) / spot × 100；輸入無效時為 None。"""
    if max_pain is None or not math.isfinite(max_pain) or max_pain <= 0:
        return None
    if not math.isfinite(spot) or spot <= 0:
        return None
    return (spot - max_pain) / spot * 100.0


def ch4_breakeven_trigger_pct(path: Optional[str], profile: RegimeRiskProfile) -> float:
    """通道 4 保本鎖觸發浮盈（%）：基準組路徑 A 為 3.0、路徑 C 為 2.5，其餘取參數組值。"""
    if path == "A" and profile.name == "CONSERVATIVE":
        return CH4_PATH_A_CONSERVATIVE_BREAKEVEN_PCT
    if path == "C":
        return CH4_PATH_C_BREAKEVEN_PCT
    return profile.ch4_breakeven_trigger_gain_pct


def evaluate_common_vetoes(
    channel: Channel,
    *,
    spot: float,
    max_pain: Optional[float],
    earnings_date: Optional[date],
    today_et: date,
    quality: DataQuality,
    ch4_limit_pct: float = CH4_MAX_PAIN_MAX_DEVIATION_PCT,
) -> VetoResult:
    """套用財報、資料新鮮度與 Max Pain 三組共通否決，回傳所有失敗原因。

    財報日未知時放行，並在 notes 附「財報日未知」備註（不列入否決原因）；差距為 0–EARNINGS_LOCK_DAYS 個美東
    日曆日（通道 4 為 0–CH4_EARNINGS_LOCK_DAYS）者否決，已過去的財報日不影響。

    Max Pain：RS_LEADER 以 Max Pain 為分母；CH1／STAGE0／CH4 以現價為分母。
    `ch4_limit_pct` 僅通道 4 使用（見 `ch4_max_pain_limit_pct`）。
    """
    reasons: list[str] = []
    notes: list[str] = []

    if earnings_date is not None:
        days = (earnings_date - today_et).days
        lock_days = CH4_EARNINGS_LOCK_DAYS if channel == "CH4" else EARNINGS_LOCK_DAYS
        if 0 <= days <= lock_days:
            if channel == "CH4":
                reasons.append(
                    f"財報隔離：距財報 {days} 天（≤ {CH4_EARNINGS_LOCK_DAYS} 天，通道 4 ≈ 72 小時內）"
                )
            else:
                reasons.append(
                    f"財報隔離：距財報 {days} 天（≤ {EARNINGS_LOCK_DAYS} 天 ≈ 48 小時內）"
                )

    elif earnings_date is None:
        notes.append("財報日未知，放行（請自行確認）")

    if quality.using_cached_data:
        reasons.append("資料否決：使用快取資料，非即時快照")
    if quality.gex_age_minutes is None:
        reasons.append("資料否決：GEX 資料年齡未知")
    elif quality.gex_age_minutes > GEX_MAX_AGE_MINUTES:
        reasons.append(
            f"資料否決：GEX 資料已過期 {quality.gex_age_minutes:.1f} 分鐘"
            f"（上限 {GEX_MAX_AGE_MINUTES:.0f} 分鐘）"
        )
    if not quality.micro_15m_available:
        reasons.append("資料否決：15 分 K 微觀資料不可用")

    if channel == "RS_LEADER":
        premium = max_pain_premium_pct(spot, max_pain)
        spot_invalid = not math.isfinite(spot)
    else:
        premium = max_pain_deviation_from_price_pct(spot, max_pain)
        spot_invalid = not math.isfinite(spot) or spot <= 0
    limit = ch4_limit_pct if channel == "CH4" else MAX_PAIN_MAX_PREMIUM_PCT[channel]

    if spot_invalid:
        reasons.append("資料否決：現價無效")
    elif quality.max_pain_degraded:
        reasons.append("資料否決：Max Pain 資料降級")
    elif premium is None:
        reasons.append("資料否決：Max Pain 缺失")
    elif premium > limit + MAX_PAIN_PREMIUM_EPS:
        reasons.append(
            f"Max Pain 正乖離 {premium:+.1f}%（{_CHANNEL_LABEL[channel]} 上限 {limit:.1f}%）"
        )

    return VetoResult(
        passed=not reasons,
        reasons=tuple(reasons),
        max_pain_premium_pct=premium,
        notes=tuple(notes),
        max_pain_limit_pct=limit,
    )


def risk_reward_ratio(reward: float, risk: float) -> Optional[float]:
    """報酬風險比；風險或報酬 ≤ 0（或非有限值）時為 None。"""
    if not (math.isfinite(reward) and math.isfinite(risk)):
        return None
    if risk <= 0 or reward <= 0:
        return None
    return reward / risk


def max_loss_pct_of_nav(shares: int, entry: float, stop: float, nav: float) -> float:
    """停損觸發時的最大虧損佔 NAV 百分比；輸入無效時為 0.0。"""
    if (
        shares <= 0
        or not math.isfinite(nav)
        or nav <= 0
        or not math.isfinite(entry)
        or not math.isfinite(stop)
    ):
        return 0.0
    loss = max(entry - stop, 0.0) * shares
    return loss / nav * 100.0


def gap_shock_loss_pct_of_nav(
    notional: Optional[float],
    nav: Optional[float],
    shock_pct: float = CH4_GAP_SHOCK_PCT,
) -> Optional[float]:
    """跳空壓力損失佔 NAV 的百分比（例：0.45 代表 0.45%）；輸入無效時為 None。"""
    for v in (notional, nav, shock_pct):
        if v is None or isinstance(v, bool) or not math.isfinite(v):
            return None
    assert notional is not None and nav is not None
    if notional < 0 or nav <= 0:
        return None
    return notional * shock_pct / 100.0 / nav * 100.0


def shares_for_capital_pct(nav: float, pct: float, price: float) -> int:
    """以 NAV 的 pct% 資金可買股數（無條件捨去，允許零股）；輸入無效時為 0。"""
    if not (math.isfinite(nav) and math.isfinite(pct) and math.isfinite(price)):
        return 0
    if nav <= 0 or pct <= 0 or price <= 0:
        return 0
    return int(math.floor(nav * pct / 100.0 / price))


@dataclass(frozen=True)
class EntryEvaluation:
    """單一通道對單一標的的進場評估結果。"""

    channel: Channel
    symbol: str
    status: EntryStatus
    priority: Optional[str]
    stage: Optional[int]
    target_shares: int
    target_capital_pct: Optional[float]
    entry_price: Optional[float]
    stop_price: Optional[float]
    risk_per_share: Optional[float]
    reward_per_share: Optional[float]
    rr: Optional[float]
    max_loss_pct_nav: Optional[float]
    max_pain_premium_pct: Optional[float]
    breakout_wall: Optional[float]
    new_call_wall: Optional[float]
    reasons: tuple[str, ...]
    notes: tuple[str, ...] = ()
    risk_basis: Optional[str] = None
    entry_kind: Optional[EntryKind] = None
    watch_kind: Optional[WatchKind] = None
    slow_bull_exempt: bool = False
    retest: Optional["RetestPlan"] = None
    pin_noise: Optional["PinNoiseResult"] = None
    session_vwap: Optional[float] = None
    high_price_bridge: bool = False
    allow_covered_call: Optional[bool] = None
    allow_inverse_3x: Optional[bool] = None
    sto_cap_status: Optional[str] = None
    sto_cap_strike: Optional[float] = None
    macro_close_deadline_utc8: Optional[str] = None
    ch4_reduced_sizing: bool = False
    # 本次套用的 Max Pain 上限（%），卡片據此顯示；None 代表沿用通道固定值
    max_pain_limit_pct: Optional[float] = None
    # 日線 21 EMA（僅 Tier 2 進場卡顯示）
    ema_21: Optional[float] = None
    sizing_note: Optional[str] = None


@dataclass(frozen=True)
class ExitDecision:
    """持倉出場判定結果。"""

    symbol: str
    action: str
    priority: str
    should_act: bool
    reasons: tuple[str, ...]
    notes: tuple[str, ...] = ()
    red_line: Optional[str] = None
    schedule_next_day: bool = False
