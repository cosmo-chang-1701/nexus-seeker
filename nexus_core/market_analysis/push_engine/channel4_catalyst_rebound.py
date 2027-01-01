"""推播引擎通道 4：催化劑反彈與短線雙週期反轉共振戰術零股。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`、不匯入 `discord`；時間由呼叫端傳入。
核心規範：
- 適用體制：體制 A 與體制 B 淺負（VTS ≤ 1.00 且 MDD 健康）採全額零股；
  體制 B 深負（< -1.0%，未達體制 C）在 VTS ≤ 1.00 且 MDD 健康時開放減半零股額度
  （名目 ≤ 4.0% NAV、單筆風險 ≤ 0.20% NAV）；VTS > 1.00（期限倒掛）或體制 C 一律封鎖。
- 兩條准入路徑（皆須 (+) LONG_GAMMA、15m > 0、站上當日 VWAP、有效天花板空間 ≥ 2.0%、
  至第一道目標牆 R/R ≥ 1.00x、Max Pain 偏離 ≤ 18.0%（現價 ≤ 20 日低點 × 1.12 時 ≤ 22.0%）；兩者皆成立時取 B）：
  - B 短線雙週期反轉共振：65m > 0 且 15m > 0（豁免 W／3D 負值）。
  - A 日線動能：D > 0、綠點或由負收斂轉強，且 15m > 0（不要求 65m）。
  進場型態皆為 `CH4_DUAL_RESONANCE`。可驗證催化劑僅作標註，不作准入條件。
- 財報隔離：距財報 0–3 個美東日曆日（≈ 72 小時）否決。
- 最多同時持有 1 檔通道 4 部位；嚴禁 Covered Call 與 −3x 反向槓桿。
- 停損採用 US $0.01 Tick（ROUND_HALF_UP）量化，單筆寬度 > 8.5% 或不足 1 股即放棄訊號；保本鎖觸發浮盈依路徑與參數組（基準組路徑 A 3.0%、其餘 2.5%），且須達 +1R 或 1.0×ATR(1D)。
- 以上數值以基準組為例：倉位與事件參數取自 `profile`，MDD 門檻取自 `guard_profile`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Iterable, Optional

from market_analysis.hy_oas_throttle import (
    THROTTLED_CH4_MAX_HOLD_DAYS,
    THROTTLED_CH4_MAX_LOSS_PCT_NAV,
    THROTTLED_CH4_MAX_NOMINAL_PCT,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    effective_throttle_tier,
    tier_badge,
)
from market_analysis.push_engine.capital_guard import (
    CH4_DEEP_B_MAX_LOSS_PCT_NAV,
    CH4_DEEP_B_MAX_NOMINAL_PCT,
    available_equity_budget,
    compute_ch4_shares,
    is_high_price_leader,
)
from market_analysis.push_engine.clock import to_et
from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_TIME_STOP,
    CH4_GAP_SHOCK_PCT,
    CH4_MAX_ACTIVE,
    CH4_MAX_PAIN_MAX_DEVIATION_PCT,
    CH4_PATH_C_BREAKEVEN_PCT,
    CH4_STOP_MAX_PCT,
    GEX_MAX_AGE_MINUTES,
    MAX_PAIN_PREMIUM_EPS,
    Ch4Path,
    DataQuality,
    EntryEvaluation,
    EntryKind,
    EntryStatus,
    MomentumSnapshot,
    ch4_breakeven_trigger_pct,
    ch4_max_pain_limit_pct,
    evaluate_common_vetoes,
    gap_shock_loss_pct_of_nav,
    max_pain_deviation_from_price_pct,
    risk_reward_ratio,
)
from market_analysis.push_engine.entry_geometry import ch4_momentum_paths
from market_analysis.push_engine.router import (
    HY_OAS_UNAVAILABLE_LABEL,
    RegimeDecision,
    is_channel4_force_liquidate,
)
from market_analysis.push_engine.silence_gate import (
    Ch4MacroExemptionInputs,
    MacroEvent,
    evaluate_ch4_macro_blackout,
)
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    effective_confirmed_sto_cap,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

__all__ = [
    "CH4_ACTION_BREAKEVEN_LOCK",
    "CH4_ACTION_LIQUIDATE",
    "CH4_ACTION_MACRO_FLATTEN",
    "CH4_ACTION_TIME_STOP",
    "CH4_BREAKEVEN_LOCK_MULT",
    "CH4_BREAKEVEN_TRIGGER_GAIN_PCT",
    "CH4_BRIDGE_BTO_MIN_DTE",
    "CH4_DUAL_RESONANCE_MIN_RR",
    "CH4_HIGH_PRICE_BRIDGE_BONUS",
    "CH4_MAX_ACTIVE",
    "CH4_PATH_C_GAP_MAX_PCT",
    "CH4_PATH_C_GAP_MIN_PCT",
    "CH4_PATH_C_MAX_DAYS_SINCE_T0",
    "CH4_PATH_C_MAX_IVR",
    "CH4_PATH_C_MAX_PAIN_EARLY_PCT",
    "CH4_PATH_C_MIN_IV_CRUSH_PCT",
    "CH4_PATH_C_MIN_MINUTES_AFTER_OPEN",
    "CH4_PATH_C_MIN_PRICE",
    "CH4_PATH_C_MIN_ROOM_PCT",
    "CH4_PATH_C_MIN_RR",
    "CH4_PATH_C_MIN_RVOL_15M",
    "CH4_PATH_C_MIN_UOA_DTE",
    "CH4_PATH_C_VWAP_ATR_MULT",
    "CH4_MAX_HOLD_TRADING_DAYS",
    "CH4_MIN_ROOM_PCT",
    "CH4_STOP_ATR15_MULT",
    "CH4_STOP_MAX_PCT",
    "CH4_STOP_MIN_PCT",
    "CatalystEvidence",
    "Ch4Inputs",
    "Ch4PathCInputs",
    "Ch4Score",
    "Ch4ScoreInputs",
    "evaluate_channel4",
    "evaluate_channel4_path_c",
    "rank_ch4_candidates",
    "score_ch4_candidate",
]

CH4_MIN_ROOM_PCT: float = 2.0
CH4_STOP_ATR15_MULT: float = 1.5
CH4_STOP_MIN_PCT: float = 2.5
CH4_BRIDGE_BTO_MIN_DTE: int = 14
CH4_HIGH_PRICE_BRIDGE_BONUS: float = 25.0
CH4_BREAKEVEN_TRIGGER_GAIN_PCT: float = 2.5
CH4_BREAKEVEN_LOCK_MULT: float = 1.002
CH4_MAX_HOLD_TRADING_DAYS: int = 3
CH4_DUAL_RESONANCE_MIN_RR: float = 1.0
CH4_PATH_C_MIN_PRICE: float = 450.0
CH4_PATH_C_MAX_DAYS_SINCE_T0: int = 3
CH4_PATH_C_GAP_MIN_PCT: float = 3.0
CH4_PATH_C_GAP_MAX_PCT: float = 12.0
CH4_PATH_C_MIN_IV_CRUSH_PCT: float = 20.0
CH4_PATH_C_MAX_IVR: float = 60.0
CH4_PATH_C_MIN_UOA_DTE: int = 14
CH4_PATH_C_MIN_RVOL_15M: float = 1.3
CH4_PATH_C_MIN_ROOM_PCT: float = 2.5
CH4_PATH_C_MIN_RR: float = 1.0
CH4_PATH_C_MAX_PAIN_EARLY_PCT: float = 20.0
CH4_PATH_C_VWAP_ATR_MULT: float = 0.5
CH4_PATH_C_MIN_MINUTES_AFTER_OPEN: int = 75
# 開盤 09:30 + 75 分鐘；由最小分鐘數推得的衍生門檻，不改動任何時間窗
_PATH_C_EARLIEST_ET: time = time(10, 45)

_PRIORITY: str = "P1"
_CORE_UNKNOWN_REASON: str = "核心指數部位未知（fail-closed）"
_EPS: float = 1e-9
_TICK_CENT: Decimal = Decimal("0.01")
_STO_NON_HARD_PRIORITY: dict[str, int] = {
    "PENDING_NEXT_DAY_OI": 0,
    "PROVISIONAL_CAP_WARNING": 1,
    "INTRAWEEK_PRESSURE": 2,
    "WEEKLY_PIN_NOISE": 3,
}
_CATALYST_POINTS_EACH: float = 10.0
_MOMENTUM_OK_POINTS: float = 15.0
_GREEN_DOT_POINTS: float = 5.0
_D_EXPANDING_POINTS: float = 5.0
_M15_POSITIVE_POINTS: float = 10.0
_ROOM_POINTS_PER_PCT: float = 2.0
_ROOM_PCT_CAP: float = 10.0
_RVOL_BONUS_MAX: float = 10.0
_RVOL_BONUS_BASE: float = 1.0
_RVOL_BONUS_MIN: float = 1.2
_RVOL_BONUS_MULT: float = 5.0


@dataclass(frozen=True)
class CatalystEvidence:
    """通道 4 可驗證催化劑證據（須至少符合一項機構或基本面催化條件）。"""

    tier1_bank_upgrade: bool = False
    major_commercial_deal: bool = False
    ddp_double_hit: bool = False
    catalyst_summary: Optional[str] = None

    @property
    def is_valid(self) -> bool:
        """任一可驗證催化條件為真即通過鎖 1 檢核。"""
        return (
            self.tier1_bank_upgrade is True
            or self.major_commercial_deal is True
            or self.ddp_double_hit is True
        )


@dataclass(frozen=True)
class Ch4Inputs:
    """通道 4 評估輸入；價位缺失或未知以 None 表示（fail-closed）。"""

    symbol: str
    spot: float
    nav: float
    atr_15m: Optional[float]
    session_vwap: Optional[float]
    stock_gamma_flip: Optional[float]
    call_wall: Optional[float]
    near_pos_gex_invalidation_line: Optional[float]
    momentum: MomentumSnapshot
    max_pain: Optional[float]
    earnings_date: Optional[date]
    quality: DataQuality
    catalyst: CatalystEvidence
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    ch4_active_ticker: Optional[str] = None
    current_non_boxx_equity: Optional[float] = None
    core_index_equity: Optional[float] = None
    rolling_30d_mdd: Optional[float] = None
    mdd_level: Optional[str] = None
    has_monthly_bto_call_dte14: bool = False
    monthly_bto_call_dte: Optional[int] = None
    macro_exemption: Optional[Ch4MacroExemptionInputs] = None
    macro_events: tuple[MacroEvent, ...] = ()
    calendar_known: bool = True
    is_trading_day: Optional[Callable[[date], bool]] = None
    # 近 20 個已收盤交易日最低價；缺值時 Max Pain 上限固定 18%
    low_20d: Optional[float] = None


@dataclass(frozen=True)
class Ch4PathCInputs:
    """通道 4 路徑 C（財報後 PEAD 零股）評估輸入；缺值一律以 None 表示並視為否決。"""

    symbol: str
    spot: float
    nav: float
    atr_15m: Optional[float]
    session_vwap: Optional[float]
    stock_gamma_flip: Optional[float]
    near_pos_gex_invalidation_line: Optional[float]
    momentum: MomentumSnapshot
    max_pain: Optional[float]
    quality: DataQuality
    ex_weekly_call_wall: Optional[float]
    days_since_t0: Optional[int]
    t0_gap_pct: Optional[float]
    double_beat: Optional[bool]
    guidance_raised: Optional[bool]
    iv_crush_pct: Optional[float]
    ivr: Optional[float]
    orb60_high: Optional[float]
    t0_body_mid: Optional[float]
    rvol_15m: Optional[float]
    has_new_uoa: Optional[bool]
    new_uoa_min_dte: Optional[int]
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    ch4_active_ticker: Optional[str] = None
    current_non_boxx_equity: Optional[float] = None
    core_index_equity: Optional[float] = None
    rolling_30d_mdd: Optional[float] = None
    mdd_level: Optional[str] = None
    macro_events: tuple[MacroEvent, ...] = ()
    calendar_known: bool = True
    is_trading_day: Optional[Callable[[date], bool]] = None
    # True：天花板改用 `room_call_wall`（DTE>=5 CallWall），不用月線牆
    use_room_wall: bool = False
    room_call_wall: Optional[float] = None


@dataclass(frozen=True)
class Ch4ScoreInputs:
    """通道 4 動態排序評分輸入。"""

    symbol: str
    spot: Optional[float]
    nav: Optional[float]
    call_wall: Optional[float]
    momentum: MomentumSnapshot
    catalyst: CatalystEvidence = CatalystEvidence()
    has_monthly_bto_call_dte14: bool = False
    monthly_bto_call_dte: Optional[int] = None
    rvol_15m: Optional[float] = None
    confirmed_sto_cap_strike: Optional[float] = None


@dataclass(frozen=True)
class Ch4Score:
    """通道 4 動態排序評分結果。"""

    symbol: str
    score: float
    base_score: float
    high_price_bridge_bonus: float
    high_price_bridge: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ch4Evaluation(EntryEvaluation):
    """通道 4 評估結果；額外攜帶准入路徑供卡片標示（不影響任何准入判定）。"""

    # True 表示由路徑 A（日線動能）放行；entry_kind 仍為 CH4_DUAL_RESONANCE
    momentum_path_a: bool = False
    # 准入路徑；BLOCKED 或兩條路徑皆不成立時為 None
    ch4_path: Optional[Ch4Path] = None


def _finite(value: Optional[float]) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value)


def _positive(value: Optional[float]) -> bool:
    return _finite(value) and value is not None and value > 0


def _has_bridge_bto_flow(
    has_monthly_bto_call_dte14: bool, monthly_bto_call_dte: Optional[int]
) -> bool:
    if has_monthly_bto_call_dte14 is True:
        return True
    return (
        monthly_bto_call_dte is not None
        and not isinstance(monthly_bto_call_dte, bool)
        and monthly_bto_call_dte >= CH4_BRIDGE_BTO_MIN_DTE
    )


def _inspect_sto_caps(
    records: tuple[StoCapRecord, ...], spot: float
) -> tuple[Optional[StoCapRecord], Optional[str], Optional[float], list[str]]:
    """彙整 STO 封頂狀態：僅 CONFIRMED_HARD_CAP 參與天花板計算，其餘僅附註記。"""
    confirmed = effective_confirmed_sto_cap(records, spot)
    notes: list[str] = []
    spot_ok = _positive(spot)

    non_hard: list[StoCapRecord] = []
    has_cleared = False
    for rec in records:
        if rec.status == "CLEARED":
            has_cleared = True
            continue
        if rec.status == "CONFIRMED_HARD_CAP":
            continue
        if not spot_ok or (_finite(rec.strike) and rec.strike > spot):
            non_hard.append(rec)

    for rec in non_hard:
        if rec.status == "WEEKLY_PIN_NOISE":
            notes.append(
                f"STO 短週期雜訊提示（{rec.strike:.2f}C，DTE {rec.dte_at_detection}）：不構成硬封頂，不阻擋通道 4 進場"
            )
        elif rec.status == "INTRAWEEK_PRESSURE":
            notes.append(
                f"STO 週內壓力提示（{rec.strike:.2f}C，DTE {rec.dte_at_detection}）：不構成硬封頂，不阻擋通道 4 進場"
            )
        elif rec.status == "PROVISIONAL_CAP_WARNING":
            notes.append(
                f"STO 盤中暫定封頂警示（{rec.strike:.2f}C，DTE {rec.dte_at_detection}）：待盤後與次日 OI 驗證，不阻擋通道 4 進場"
            )
        elif rec.status == "PENDING_NEXT_DAY_OI":
            notes.append(
                f"STO 待次日 OI 驗證警示（{rec.strike:.2f}C，DTE {rec.dte_at_detection}）：尚未升級為硬封頂，不阻擋通道 4 進場"
            )

    if confirmed is not None:
        return confirmed, confirmed.status, confirmed.strike, notes
    if non_hard:
        selected = min(
            non_hard,
            key=lambda r: (
                _STO_NON_HARD_PRIORITY.get(r.status, 99),
                r.strike,
                r.expiry,
            ),
        )
        return None, selected.status, selected.strike, notes
    if has_cleared:
        return None, "CLEARED", None, notes
    return None, None, None, notes


def _result(
    inputs: Ch4Inputs,
    status: EntryStatus,
    reasons: list[str],
    notes: list[str],
    *,
    shares: int = 0,
    capital_pct: Optional[float] = None,
    stop: Optional[float] = None,
    risk: Optional[float] = None,
    reward: Optional[float] = None,
    rr: Optional[float] = None,
    max_loss: Optional[float] = None,
    premium: Optional[float] = None,
    breakout_wall: Optional[float] = None,
    new_call_wall: Optional[float] = None,
    high_price_bridge: bool = False,
    sto_cap_status: Optional[str] = None,
    sto_cap_strike: Optional[float] = None,
    macro_deadline_utc8: Optional[str] = None,
    entry_kind: Optional[EntryKind] = None,
    ch4_reduced_sizing: bool = False,
    momentum_path_a: bool = False,
    ch4_path: Optional[Ch4Path] = None,
    max_pain_limit: Optional[float] = None,
) -> EntryEvaluation:
    entry = status == "ENTRY"
    vwap_val = (
        float(inputs.session_vwap)
        if inputs.session_vwap is not None and _positive(inputs.session_vwap)
        else None
    )
    return Ch4Evaluation(
        momentum_path_a=momentum_path_a,
        ch4_path=ch4_path,
        channel="CH4",
        symbol=inputs.symbol,
        status=status,
        priority=_PRIORITY if entry else None,
        stage=None,
        target_shares=shares if entry else 0,
        target_capital_pct=capital_pct if entry else None,
        entry_price=inputs.spot if entry else None,
        stop_price=stop if entry else None,
        risk_per_share=risk,
        reward_per_share=reward,
        rr=rr,
        max_loss_pct_nav=max_loss if entry else None,
        max_pain_premium_pct=premium,
        max_pain_limit_pct=max_pain_limit,
        breakout_wall=breakout_wall,
        new_call_wall=new_call_wall,
        reasons=tuple(reasons),
        notes=tuple(notes),
        risk_basis=(
            f"max({CH4_STOP_ATR15_MULT:.1f}×ATR15, {CH4_STOP_MIN_PCT:.1f}%×現價, 近端正GEX失效線)"
            if entry
            else None
        ),
        entry_kind=entry_kind,
        session_vwap=vwap_val,
        high_price_bridge=high_price_bridge if entry else False,
        allow_covered_call=False,
        allow_inverse_3x=False,
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
        macro_close_deadline_utc8=macro_deadline_utc8,
        ch4_reduced_sizing=ch4_reduced_sizing if entry else False,
    )


def _ch4_blocked_reasons(
    regime: RegimeDecision,
    *,
    ch4_active_ticker: Optional[str],
    rolling_30d_mdd: Optional[float],
    mdd_level: Optional[str],
    guard_profile: RegimeRiskProfile,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> list[str]:
    """通道 4 共用阻擋閘門（體制、MDD 強制清倉、HY OAS 系統性壓力、單檔上限）；A／B／C 路徑共用。"""
    blocked: list[str] = []
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    if eff_tier == TIER_SYSTEMIC:
        blocked.append(
            f"HY OAS {tier_badge(eff_tier)}：全面停開通道 4 新倉（高度疑似體制 C 風險）"
        )
    liquidate, mdd_reasons = is_channel4_force_liquidate(
        regime,
        rolling_30d_mdd=rolling_30d_mdd,
        mdd_level=mdd_level,
        guard_profile=guard_profile,
    )
    if not regime.allow_channel4:
        if regime.regime == "B" and regime.regime_b_zone == "DEEP":
            if not liquidate:
                blocked.append(
                    "體制 B 深負區域（< -1.0%）因 VTS 期限倒掛（> 1.00）或風險閘門封鎖通道 4 新倉"
                )
        elif regime.regime == "A" or (
            regime.regime == "B" and regime.regime_b_zone == "SHALLOW"
        ):
            if not liquidate:
                blocked.append("體制路由已因 VTS 期限倒掛／MDD 風險閘門關閉通道 4 新倉")
        elif regime.regime != "C":
            blocked.append(f"體制 {regime.regime} 不開放通道 4 新倉")
    if liquidate:
        blocked.extend(mdd_reasons)
    if ch4_active_ticker is not None and ch4_active_ticker.strip():
        blocked.append(
            f"已持有通道 4 部位 {ch4_active_ticker}（最多 {CH4_MAX_ACTIVE} 檔）"
        )
    return blocked


def evaluate_channel4(
    inputs: Ch4Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    hy_oas_available: bool = True,
) -> EntryEvaluation:
    """評估通道 4 催化劑反彈戰術零股進場；回傳 ENTRY／VETOED／BLOCKED。"""
    today_et = to_et(now).date()
    confirmed_cap, sto_status, sto_strike, sto_notes = _inspect_sto_caps(
        inputs.sto_cap_records, inputs.spot
    )

    blocked = _ch4_blocked_reasons(
        regime,
        ch4_active_ticker=inputs.ch4_active_ticker,
        rolling_30d_mdd=inputs.rolling_30d_mdd,
        mdd_level=inputs.mdd_level,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    if blocked:
        return _result(
            inputs,
            "BLOCKED",
            blocked,
            sto_notes,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
        )

    macro_deadline: Optional[str] = None
    macro_notes: list[str] = list(sto_notes)
    if inputs.macro_events or not inputs.calendar_known:
        macro_gate = evaluate_ch4_macro_blackout(
            inputs.macro_events,
            now,
            inputs.calendar_known,
            inputs.macro_exemption,
            is_trading_day=inputs.is_trading_day,
            profile=profile,
        )
        if not macro_gate.allowed:
            return _result(
                inputs,
                "BLOCKED",
                list(macro_gate.reasons),
                macro_notes,
                sto_cap_status=sto_status,
                sto_cap_strike=sto_strike,
            )
        macro_deadline = macro_gate.tail_flatten_deadline_utc8
        if macro_gate.exempted and macro_deadline is not None:
            macro_notes.append(
                f"總經 Tier-1 縮窗豁免放行，強制尾盤平倉截止時間：{macro_deadline}"
            )

    if not (_positive(inputs.spot) and _positive(inputs.nav)):
        return _result(
            inputs,
            "VETOED",
            ["資料否決：現價或總資產（NAV）無效"],
            macro_notes,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
        )

    veto = evaluate_common_vetoes(
        "CH4",
        spot=inputs.spot,
        max_pain=inputs.max_pain,
        earnings_date=inputs.earnings_date,
        today_et=today_et,
        quality=inputs.quality,
        ch4_limit_pct=ch4_max_pain_limit_pct(inputs.spot, inputs.low_20d),
    )
    reasons: list[str] = list(veto.reasons)
    notes: list[str] = [*macro_notes, *veto.notes]

    # 動能路徑判定：短線雙週期反轉共振（B）優先於日線動能（A）；催化劑僅作標註
    m = inputs.momentum
    m65_positive = _finite(m.m65) and (m.m65 or 0.0) > 0
    m15_positive = _finite(m.m15) and (m.m15 or 0.0) > 0

    ch4_path: Optional[Ch4Path] = None
    if m65_positive and m15_positive:
        ch4_path = "B"
    elif ch4_momentum_paths(
        d=m.d,
        m65=m.m65,
        m15=m.m15,
        spot=inputs.spot,
        session_vwap=inputs.session_vwap,
        d_color=m.d_color,
        d_prev=m.d_prev,
        d_green_dot=m.d_green_dot,
    ).path_a:
        ch4_path = "A"
    daily_momentum_ok = ch4_path == "A"
    breakeven_pct = ch4_breakeven_trigger_pct(ch4_path, profile)

    entry_kind: Optional[EntryKind] = None
    if ch4_path == "B":
        entry_kind = "CH4_DUAL_RESONANCE"
        notes.append(
            "短線雙週期反轉共振（65m > 0 且 15m > 0，站上 Flip 與 Session VWAP）："
            f"豁免 W／3D 負值與催化劑硬鎖，浮盈 +{breakeven_pct:.1f}% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖"
        )
    elif ch4_path == "A":
        entry_kind = "CH4_DUAL_RESONANCE"
        if m.d_squeeze_status in ("⚪ 解除", "Release"):
            notes.append("日線擠壓狀態為解除（Release），通道 4 催化反彈豁免擠壓限制")
        notes.append(
            "路徑 A（日線動能）准入：D > 0、綠點或由負收斂轉強，且 15m > 0，"
            "站上 Flip 與 Session VWAP（不要求 65m 與催化劑）；"
            f"浮盈 +{breakeven_pct:.1f}% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖（保本門檻依出場檢查當下的模式判定）"
        )
    else:
        reasons.append(
            "鎖 1 未過：路徑 A（日線 D > 0、綠點或由負收斂轉強）與路徑 B（65m > 0 且 15m > 0）皆未成立"
        )
    if inputs.catalyst.is_valid:
        hits = "、".join(
            label
            for flag, label in (
                (inputs.catalyst.tier1_bank_upgrade, "Tier-1 投行升評"),
                (inputs.catalyst.major_commercial_deal, "重大商業合約"),
                (inputs.catalyst.ddp_double_hit, "DDP 雙重命中"),
            )
            if flag is True
        )
        notes.append(f"催化劑標註：{hits}（僅標註，不作准入條件）")

    # 鎖 2 共通微結構：(＋) LONG_GAMMA、15m > 0、站上當日 VWAP
    if not _positive(inputs.stock_gamma_flip):
        reasons.append("資料否決：個股 Gamma Flip 缺失或無效")
    else:
        assert inputs.stock_gamma_flip is not None
        if inputs.spot <= inputs.stock_gamma_flip:
            reasons.append(
                f"鎖 2 未過：現價 {inputs.spot:.2f} 未高於個股 Gamma Flip {inputs.stock_gamma_flip:.2f}（非正 Gamma 環境）"
            )

    if not m15_positive:
        reasons.append("鎖 2 未過：15 分鐘動能（15m）未轉正或缺失")

    if not _positive(inputs.session_vwap):
        reasons.append("資料否決：當日 VWAP 缺失或無效")
    else:
        assert inputs.session_vwap is not None
        if inputs.spot < inputs.session_vwap - _EPS:
            reasons.append(
                f"鎖 2 未過：現價 {inputs.spot:.2f} 低於當日 VWAP {inputs.session_vwap:.2f}"
            )

    # 鎖 3：有效天花板（min(CallWall, 已確認 STO 硬封頂)）上方空間 ≥ 2.0%
    ceiling: Optional[float] = None
    if not _positive(inputs.call_wall):
        reasons.append("資料否決：CallWall 缺失或無效")
    else:
        assert inputs.call_wall is not None
        ceiling = inputs.call_wall
        if confirmed_cap is not None:
            ceiling = min(ceiling, confirmed_cap.strike)
        room_pct = (ceiling - inputs.spot) / inputs.spot * 100.0
        if room_pct < CH4_MIN_ROOM_PCT - _EPS:
            reasons.append(
                f"鎖 3 未過：上方有效空間 {room_pct:.2f}% < {CH4_MIN_ROOM_PCT:.1f}%（天花板 {ceiling:.2f}）"
            )

    # 停損距離計算與 US $0.01 Tick 量化
    stop_price: Optional[float] = None
    effective_risk: Optional[float] = None
    reward: Optional[float] = None
    rr: Optional[float] = None
    if not _positive(inputs.atr_15m):
        reasons.append("資料否決：15 分 ATR 缺失或無效")
    else:
        assert inputs.atr_15m is not None
        spot_dec = Decimal(str(inputs.spot))
        atr_dist_dec = Decimal(str(CH4_STOP_ATR15_MULT)) * Decimal(str(inputs.atr_15m))
        min_dist_dec = spot_dec * Decimal(str(CH4_STOP_MIN_PCT)) / Decimal("100")
        gex_dist_dec = Decimal("0")
        if (
            _positive(inputs.near_pos_gex_invalidation_line)
            and inputs.near_pos_gex_invalidation_line is not None
            and inputs.near_pos_gex_invalidation_line < inputs.spot
        ):
            gex_dist_dec = spot_dec - Decimal(
                str(inputs.near_pos_gex_invalidation_line)
            )
        raw_stop_dist_dec = max(atr_dist_dec, min_dist_dec, gex_dist_dec)
        max_stop_dist_dec = spot_dec * Decimal(str(CH4_STOP_MAX_PCT)) / Decimal("100")
        if raw_stop_dist_dec > max_stop_dist_dec + Decimal("1e-9"):
            pct_width = float(raw_stop_dist_dec / spot_dec * Decimal("100"))
            reasons.append(
                f"停損寬度 {pct_width:.2f}% 超過上限 {CH4_STOP_MAX_PCT:.1f}%，放棄本筆訊號"
            )
        else:
            stop_dist_q = raw_stop_dist_dec.quantize(_TICK_CENT, rounding=ROUND_HALF_UP)
            stop_dec = spot_dec - stop_dist_q
            stop_price = round(float(stop_dec), 2)
            effective_risk = float(spot_dec - Decimal(str(stop_price)))
            if Decimal(str(effective_risk)) > max_stop_dist_dec + Decimal("1e-9"):
                pct_width = float(
                    Decimal(str(effective_risk)) / spot_dec * Decimal("100")
                )
                reasons.append(
                    f"停損寬度 {pct_width:.2f}% 超過上限 {CH4_STOP_MAX_PCT:.1f}%，放棄本筆訊號"
                )
            elif ceiling is not None:
                reward = ceiling - inputs.spot
                rr = risk_reward_ratio(reward, effective_risk)
                # 兩條路徑（A／B）皆須通過第一道目標牆 R/R
                if rr is None or rr < CH4_DUAL_RESONANCE_MIN_RR - _EPS:
                    if rr is None:
                        reasons.append(
                            "鎖 3 未過：第一道目標牆 R/R 無法計算或低於 1.00x"
                        )
                    else:
                        path_label = (
                            "日線動能（路徑 A）"
                            if daily_momentum_ok
                            else "短線雙週期反轉共振"
                            if ch4_path == "B"
                            else ""
                        )
                        reasons.append(
                            f"鎖 3 未過：{path_label}第一道目標牆 R/R {rr:.2f}x < {CH4_DUAL_RESONANCE_MIN_RR:.2f}x（天花板 {ceiling:.2f}）"
                        )

    if reasons or stop_price is None or effective_risk is None or stop_price <= 0:
        return _result(
            inputs,
            "VETOED",
            reasons or ["資料否決：停損價計算無效"],
            notes,
            risk=effective_risk,
            reward=reward,
            rr=rr,
            premium=veto.max_pain_premium_pct,
            max_pain_limit=veto.max_pain_limit_pct,
            new_call_wall=ceiling,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
            entry_kind=entry_kind,
            ch4_path=ch4_path,
        )

    # 跨通道權益預算與零股計算（名目上限 / NAV 風險上限 / 剩餘預算）
    budget = available_equity_budget(
        regime.regime,
        inputs.nav,
        inputs.current_non_boxx_equity,
        profile=profile,
        core_index_equity=inputs.core_index_equity,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    sizing = compute_ch4_shares(
        inputs.nav,
        inputs.spot,
        stop_price,
        budget,
        profile=profile,
        reduced_sizing=regime.ch4_reduced_sizing,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    if sizing.abandoned or sizing.shares < 1:
        return _result(
            inputs,
            "VETOED",
            [_CORE_UNKNOWN_REASON]
            if inputs.core_index_equity is None
            else list(sizing.reasons)
            or ["可用預算或風險額度不足以買進 1 股，放棄本筆通道 4 進場"],
            notes,
            risk=effective_risk,
            reward=reward,
            rr=rr,
            premium=veto.max_pain_premium_pct,
            max_pain_limit=veto.max_pain_limit_pct,
            new_call_wall=ceiling,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
            entry_kind=entry_kind,
            ch4_path=ch4_path,
        )

    bridge = is_high_price_leader(inputs.spot) and _has_bridge_bto_flow(
        inputs.has_monthly_bto_call_dte14, inputs.monthly_bto_call_dte
    )
    if bridge:
        notes.append(
            "[高價龍頭跨通道銜接] 屬高價龍頭且具月選 BTO Call（DTE ≥ 14），禁止轉正併入 Tier 1，維持通道 4 獨立運轉"
        )
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    eff_nominal_cap_pct = profile.ch4_max_nominal_pct
    eff_max_loss_pct = profile.ch4_max_loss_pct_nav
    if eff_tier in (TIER_CAUTION, TIER_REDUCE):
        hy_label = (
            f"HY OAS {tier_badge(eff_tier)} 節流"
            if hy_oas_available
            else HY_OAS_UNAVAILABLE_LABEL
        )
        eff_nominal_cap_pct = min(eff_nominal_cap_pct, THROTTLED_CH4_MAX_NOMINAL_PCT)
        eff_max_loss_pct = min(eff_max_loss_pct, THROTTLED_CH4_MAX_LOSS_PCT_NAV)
        notes.append(
            f"{hy_label}：通道 4 上限收斂至名目 ≤ {eff_nominal_cap_pct:.1f}% NAV、"
            f"單筆風險 ≤ {eff_max_loss_pct:.2f}% NAV、未保本最長持有 T+{THROTTLED_CH4_MAX_HOLD_DAYS}"
        )
    if regime.ch4_reduced_sizing:
        eff_nominal_cap_pct = min(eff_nominal_cap_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)
        eff_max_loss_pct = min(eff_max_loss_pct, CH4_DEEP_B_MAX_LOSS_PCT_NAV)
        notes.append(
            f"體制 B 深負且 VTS ≤ 1.00：採用減半零股額度（名目上限 ≤ {eff_nominal_cap_pct:.1f}% NAV、單筆風險 ≤ {eff_max_loss_pct:.2f}% NAV）"
        )
    nominal_shares = int(math.floor((sizing.nominal_cap or 0.0) / inputs.spot))
    if sizing.shares < nominal_shares:
        width_pct = effective_risk / inputs.spot * 100.0
        notes.append(
            f"停損寬度 {width_pct:.2f}%：{eff_max_loss_pct:.2f}% NAV "
            f"風險預算限縮股數為 {sizing.shares} 股"
            f"（名目上限可買 {nominal_shares} 股）"
        )
    gap_notional = sizing.shares * inputs.spot
    gap_loss_pct = gap_shock_loss_pct_of_nav(gap_notional, inputs.nav)
    if gap_loss_pct is not None:
        notes.append(
            f"−{CH4_GAP_SHOCK_PCT:.0f}% 跳空壓力：{sizing.shares} 股 × ${inputs.spot:,.2f} × "
            f"{CH4_GAP_SHOCK_PCT:.0f}% = ${gap_notional * CH4_GAP_SHOCK_PCT / 100.0:,.2f}"
            f"（{gap_loss_pct:.2f}% NAV）"
        )
    notes.append("零股催化反彈部位嚴禁開立 Covered Call（CC）或買入 −3x 反向槓桿 ETF")

    if daily_momentum_ok:
        entry_reason = (
            "通道 4 日線動能（路徑 A）進場：D > 0、綠點或由負收斂轉強，且 15m > 0、正 Gamma 站上 VWAP、"
            f"有效空間與 R/R 達標（停損 ${stop_price:.2f}、{sizing.shares} 股）"
        )
    else:
        entry_reason = (
            "通道 4 短線雙週期反轉共振進場：65m > 0 且 15m > 0、正 Gamma 站上 VWAP、"
            f"有效空間與 R/R 達標（停損 ${stop_price:.2f}、{sizing.shares} 股）"
        )
    return _result(
        inputs,
        "ENTRY",
        [entry_reason],
        notes,
        shares=sizing.shares,
        capital_pct=sizing.nominal_pct_nav,
        stop=stop_price,
        risk=effective_risk,
        reward=reward,
        rr=rr,
        max_loss=sizing.risk_pct_nav,
        premium=veto.max_pain_premium_pct,
        max_pain_limit=veto.max_pain_limit_pct,
        new_call_wall=ceiling,
        high_price_bridge=bridge,
        sto_cap_status=sto_status,
        sto_cap_strike=sto_strike,
        macro_deadline_utc8=macro_deadline,
        entry_kind=entry_kind,
        ch4_reduced_sizing=regime.ch4_reduced_sizing,
        momentum_path_a=daily_momentum_ok,
        ch4_path=ch4_path,
    )


def _path_c_result(
    inputs: Ch4PathCInputs,
    status: EntryStatus,
    reasons: list[str],
    notes: list[str],
    *,
    ch4_path: Optional[Ch4Path] = "C",
    shares: int = 0,
    capital_pct: Optional[float] = None,
    stop: Optional[float] = None,
    risk: Optional[float] = None,
    reward: Optional[float] = None,
    rr: Optional[float] = None,
    max_loss: Optional[float] = None,
    premium: Optional[float] = None,
    max_pain_limit: Optional[float] = None,
    new_call_wall: Optional[float] = None,
    sto_cap_status: Optional[str] = None,
    sto_cap_strike: Optional[float] = None,
    macro_deadline_utc8: Optional[str] = None,
    ch4_reduced_sizing: bool = False,
) -> Ch4Evaluation:
    entry = status == "ENTRY"
    return Ch4Evaluation(
        momentum_path_a=False,
        ch4_path=ch4_path,
        channel="CH4",
        symbol=inputs.symbol,
        status=status,
        priority=_PRIORITY if entry else None,
        stage=None,
        target_shares=shares if entry else 0,
        target_capital_pct=capital_pct if entry else None,
        entry_price=inputs.spot if entry else None,
        stop_price=stop if entry else None,
        risk_per_share=risk,
        reward_per_share=reward,
        rr=rr,
        max_loss_pct_nav=max_loss if entry else None,
        max_pain_premium_pct=premium,
        max_pain_limit_pct=max_pain_limit,
        breakout_wall=None,
        new_call_wall=new_call_wall,
        reasons=tuple(reasons),
        notes=tuple(notes),
        risk_basis=(
            f"max(max({CH4_STOP_ATR15_MULT:.1f}×ATR15, {CH4_STOP_MIN_PCT:.1f}%×現價, 近端正GEX失效線), "
            f"VWAP − {CH4_PATH_C_VWAP_ATR_MULT:.1f}×ATR15)"
            if entry
            else None
        ),
        entry_kind="CH4_PEAD" if ch4_path == "C" else None,
        session_vwap=(
            float(inputs.session_vwap)
            if inputs.session_vwap is not None and _positive(inputs.session_vwap)
            else None
        ),
        allow_covered_call=False,
        allow_inverse_3x=False,
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
        macro_close_deadline_utc8=macro_deadline_utc8,
        ch4_reduced_sizing=ch4_reduced_sizing if entry else False,
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def evaluate_channel4_path_c(
    inputs: Ch4PathCInputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    hy_oas_available: bool = True,
) -> Ch4Evaluation:
    """評估通道 4 路徑 C（財報後 PEAD 高價龍頭零股）；回傳 ENTRY／VETOED／BLOCKED。

    純函式；時間窗由呼叫端（runner）於通道 4 既有視窗內控管，此處僅檢查衍生的開盤後 75 分鐘門檻。
    缺值一律否決，數值須為有限值才參與比較。
    """
    _, sto_status, sto_strike, sto_notes = _inspect_sto_caps(
        inputs.sto_cap_records, inputs.spot
    )
    confirmed_cap = effective_confirmed_sto_cap(inputs.sto_cap_records, inputs.spot)

    blocked = _ch4_blocked_reasons(
        regime,
        ch4_active_ticker=inputs.ch4_active_ticker,
        rolling_30d_mdd=inputs.rolling_30d_mdd,
        mdd_level=inputs.mdd_level,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    if to_et(now).time() < _PATH_C_EARLIEST_ET:
        blocked.append(f"路徑 C：開盤未滿 {CH4_PATH_C_MIN_MINUTES_AFTER_OPEN} 分鐘")
    if blocked:
        return _path_c_result(
            inputs,
            "BLOCKED",
            blocked,
            list(sto_notes),
            ch4_path=None,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
        )

    macro_deadline: Optional[str] = None
    macro_notes: list[str] = list(sto_notes)
    if inputs.macro_events or not inputs.calendar_known:
        macro_gate = evaluate_ch4_macro_blackout(
            inputs.macro_events,
            now,
            inputs.calendar_known,
            None,
            is_trading_day=inputs.is_trading_day,
            profile=profile,
        )
        if not macro_gate.allowed:
            return _path_c_result(
                inputs,
                "BLOCKED",
                list(macro_gate.reasons),
                macro_notes,
                ch4_path=None,
                sto_cap_status=sto_status,
                sto_cap_strike=sto_strike,
            )
        macro_deadline = macro_gate.tail_flatten_deadline_utc8
        if macro_gate.exempted and macro_deadline is not None:
            macro_notes.append(
                f"總經 Tier-1 縮窗豁免放行，強制尾盤平倉截止時間：{macro_deadline}"
            )

    if not (_positive(inputs.spot) and _positive(inputs.nav)):
        return _path_c_result(
            inputs,
            "VETOED",
            ["資料否決：現價或總資產（NAV）無效"],
            macro_notes,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
        )

    spot = inputs.spot
    reasons: list[str] = []
    notes: list[str] = list(macro_notes)

    # 1 價格
    if not spot > CH4_PATH_C_MIN_PRICE:
        reasons.append(f"路徑 C：股價未高於 ${CH4_PATH_C_MIN_PRICE:.0f}")

    # 2 T0 天數
    d = inputs.days_since_t0
    d_ok = d is not None and _is_int(d) and 0 <= d <= CH4_PATH_C_MAX_DAYS_SINCE_T0
    if not d_ok:
        reasons.append(f"路徑 C：財報 T0 未知或已逾 T+{CH4_PATH_C_MAX_DAYS_SINCE_T0}")
    day = d if d_ok and d is not None else None

    # 3 T0 跳空幅度
    gap = inputs.t0_gap_pct
    if not (
        _finite(gap)
        and gap is not None
        and CH4_PATH_C_GAP_MIN_PCT <= gap <= CH4_PATH_C_GAP_MAX_PCT
    ):
        reasons.append(
            f"路徑 C：T0 跳空幅度未落在 {CH4_PATH_C_GAP_MIN_PCT:.1f}%–{CH4_PATH_C_GAP_MAX_PCT:.1f}%"
        )

    # 4 催化分級
    if not (inputs.double_beat is True and inputs.guidance_raised is True):
        reasons.append("路徑 C：催化分級未達實質雙 beat＋上修指引")

    # 5 LONG_GAMMA
    flip = inputs.stock_gamma_flip
    if not _positive(flip):
        reasons.append("資料否決：個股 Gamma Flip 缺失或無效")
    else:
        assert flip is not None
        if not spot > flip:
            reasons.append(
                f"路徑 C：現價 {spot:.2f} 未高於個股 Gamma Flip {flip:.2f}（非正 Gamma 環境）"
            )

    # 6 波動率：IV crush 或 IVR（缺值不得放行）
    crush_ok = (
        _finite(inputs.iv_crush_pct)
        and inputs.iv_crush_pct is not None
        and inputs.iv_crush_pct >= CH4_PATH_C_MIN_IV_CRUSH_PCT
    )
    ivr_ok = (
        _finite(inputs.ivr)
        and inputs.ivr is not None
        and inputs.ivr < CH4_PATH_C_MAX_IVR
    )
    if not (crush_ok or ivr_ok):
        reasons.append(
            f"路徑 C：IV 未明顯壓縮（IV crush ≥ {CH4_PATH_C_MIN_IV_CRUSH_PCT:.0f}% 或 IVR < {CH4_PATH_C_MAX_IVR:.0f} 皆未成立或缺值）"
        )

    # 7 新 UOA 到期日
    if inputs.has_new_uoa is None:
        reasons.append("路徑 C：新 UOA 狀態未知")
    elif inputs.has_new_uoa is True:
        uoa_dte = inputs.new_uoa_min_dte
        if not (
            uoa_dte is not None
            and _is_int(uoa_dte)
            and uoa_dte >= CH4_PATH_C_MIN_UOA_DTE
        ):
            reasons.append(
                f"路徑 C：新 UOA 最短 DTE 未達 {CH4_PATH_C_MIN_UOA_DTE} 天或缺值"
            )

    # 8 VWAP
    vwap = inputs.session_vwap
    if not _positive(vwap):
        reasons.append("資料否決：當日 VWAP 缺失或無效")
    else:
        assert vwap is not None
        if spot < vwap - _EPS:
            reasons.append(f"路徑 C：現價 {spot:.2f} 低於當日 VWAP {vwap:.2f}")

    # 9 ORB60 與 T0 實體中點
    orb = inputs.orb60_high
    if not _positive(orb):
        reasons.append("資料否決：開盤 60 分鐘高點缺失或無效")
    else:
        assert orb is not None
        if spot < orb - _EPS:
            reasons.append(f"路徑 C：現價 {spot:.2f} 未站上開盤 60 分鐘高點 {orb:.2f}")
    if day is not None and day >= 1:
        mid = inputs.t0_body_mid
        if not _positive(mid):
            reasons.append("資料否決：T0 實體中點缺失或無效")
        else:
            assert mid is not None
            if spot < mid - _EPS:
                reasons.append(f"路徑 C：現價 {spot:.2f} 跌破 T0 實體中點 {mid:.2f}")

    # 10 動能
    m = inputs.momentum
    if not (_positive(m.m65) and _positive(m.m15)):
        reasons.append("路徑 C：65 分與 15 分鐘動能須同時為正")

    # 11 RVOL
    if not (
        _finite(inputs.rvol_15m)
        and inputs.rvol_15m is not None
        and inputs.rvol_15m >= CH4_PATH_C_MIN_RVOL_15M
    ):
        reasons.append(
            f"路徑 C：15 分鐘相對量能未達 {CH4_PATH_C_MIN_RVOL_15M:.1f} 倍或缺值"
        )

    # 12 天花板
    ceiling: Optional[float] = None
    if inputs.use_room_wall:
        wall, wall_label = inputs.room_call_wall, "DTE≥5"
    else:
        wall, wall_label = inputs.ex_weekly_call_wall, "排除週選之"
    if not (_positive(wall) and wall is not None and wall > spot):
        reasons.append(f"資料否決：{wall_label} Call Wall 缺失、無效或不高於現價")
    else:
        ceiling = wall
        if confirmed_cap is not None:
            ceiling = min(ceiling, confirmed_cap.strike)
        room_pct = (ceiling - spot) / spot * 100.0
        if not (room_pct >= CH4_PATH_C_MIN_ROOM_PCT - _EPS):
            reasons.append(
                f"路徑 C：上方有效空間 {room_pct:.2f}% < {CH4_PATH_C_MIN_ROOM_PCT:.1f}%（天花板 {ceiling:.2f}）"
            )

    # 13 資料品質（財報隔離不適用）
    q = inputs.quality
    if q.using_cached_data:
        reasons.append("資料否決：使用快取資料，非即時快照")
    if q.gex_age_minutes is None:
        reasons.append("資料否決：GEX 資料年齡未知")
    elif not (_finite(q.gex_age_minutes) and q.gex_age_minutes <= GEX_MAX_AGE_MINUTES):
        reasons.append(
            f"資料否決：GEX 資料已過期或無效（上限 {GEX_MAX_AGE_MINUTES:.0f} 分鐘）"
        )
    if not q.micro_15m_available:
        reasons.append("資料否決：15 分 K 微觀資料不可用")

    # 14 Max Pain
    dev = max_pain_deviation_from_price_pct(spot, inputs.max_pain)
    # 路徑 C 上限只看距 T0 天數，不套用 20 日低點放寬
    mp_limit = (
        CH4_PATH_C_MAX_PAIN_EARLY_PCT
        if day is not None and day <= 1
        else CH4_MAX_PAIN_MAX_DEVIATION_PCT
    )
    if q.max_pain_degraded:
        reasons.append("資料否決：Max Pain 資料降級")
    elif dev is None:
        reasons.append("資料否決：Max Pain 缺失")
    elif dev > mp_limit + MAX_PAIN_PREMIUM_EPS:
        reasons.append(f"Max Pain 正乖離 {dev:+.1f}%（路徑 C 上限 {mp_limit:.1f}%）")

    # 15 停損：max(一般停損, VWAP − 0.5×ATR15)
    stop_price: Optional[float] = None
    effective_risk: Optional[float] = None
    reward: Optional[float] = None
    rr: Optional[float] = None
    atr = inputs.atr_15m
    if not _positive(atr):
        reasons.append("資料否決：15 分 ATR 缺失或無效")
    else:
        assert atr is not None
        spot_dec = Decimal(str(spot))
        atr_dec = Decimal(str(atr))
        atr_dist_dec = Decimal(str(CH4_STOP_ATR15_MULT)) * atr_dec
        min_dist_dec = spot_dec * Decimal(str(CH4_STOP_MIN_PCT)) / Decimal("100")
        gex_dist_dec = Decimal("0")
        inv = inputs.near_pos_gex_invalidation_line
        if _positive(inv) and inv is not None and inv < spot:
            gex_dist_dec = spot_dec - Decimal(str(inv))
        raw_dist_dec = max(atr_dist_dec, min_dist_dec, gex_dist_dec)
        dist_q = raw_dist_dec.quantize(_TICK_CENT, rounding=ROUND_HALF_UP)
        normal_stop_dec = spot_dec - dist_q
        stop_dec = normal_stop_dec
        if _positive(vwap) and vwap is not None:
            tight_dec = (
                Decimal(str(vwap)) - Decimal(str(CH4_PATH_C_VWAP_ATR_MULT)) * atr_dec
            ).quantize(_TICK_CENT, rounding=ROUND_HALF_UP)
            stop_dec = max(normal_stop_dec, tight_dec)
        width_dec = (spot_dec - stop_dec) / spot_dec * Decimal("100")
        max_width_dec = Decimal(str(CH4_STOP_MAX_PCT))
        if width_dec > max_width_dec + Decimal("1e-9") or stop_dec >= spot_dec:
            reasons.append(
                f"停損寬度 {float(width_dec):.2f}% 超過上限 {CH4_STOP_MAX_PCT:.1f}%，放棄本筆訊號"
            )
            if day == 0:
                notes.append(
                    "T+0 停損超標：本日放棄，T+1 起依當時價位重新評估（無專屬追蹤）"
                )
        else:
            stop_price = round(float(stop_dec), 2)
            effective_risk = float(spot_dec - Decimal(str(stop_price)))
            if ceiling is not None:
                reward = ceiling - spot
                rr = risk_reward_ratio(reward, effective_risk)
                if rr is None or rr < CH4_PATH_C_MIN_RR - _EPS:
                    rr_text = "無法計算" if rr is None else f"{rr:.2f}x"
                    reasons.append(
                        f"路徑 C：第一道目標牆 R/R {rr_text} < {CH4_PATH_C_MIN_RR:.2f}x（天花板 {ceiling:.2f}）"
                    )

    if reasons or stop_price is None or effective_risk is None or stop_price <= 0:
        return _path_c_result(
            inputs,
            "VETOED",
            reasons or ["資料否決：停損價計算無效"],
            notes,
            risk=effective_risk,
            reward=reward,
            rr=rr,
            premium=dev,
            max_pain_limit=mp_limit,
            new_call_wall=ceiling,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
        )

    # 17 零股計算
    budget = available_equity_budget(
        regime.regime,
        inputs.nav,
        inputs.current_non_boxx_equity,
        profile=profile,
        core_index_equity=inputs.core_index_equity,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    sizing = compute_ch4_shares(
        inputs.nav,
        spot,
        stop_price,
        budget,
        profile=profile,
        reduced_sizing=regime.ch4_reduced_sizing,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )
    if sizing.abandoned or sizing.shares < 1:
        return _path_c_result(
            inputs,
            "VETOED",
            [_CORE_UNKNOWN_REASON]
            if inputs.core_index_equity is None
            else list(sizing.reasons)
            or ["可用預算或風險額度不足以買進 1 股，放棄本筆通道 4 進場"],
            notes,
            risk=effective_risk,
            reward=reward,
            rr=rr,
            premium=dev,
            max_pain_limit=mp_limit,
            new_call_wall=ceiling,
            sto_cap_status=sto_status,
            sto_cap_strike=sto_strike,
            macro_deadline_utc8=macro_deadline,
        )

    gap_notional = sizing.shares * spot
    gap_loss_pct = gap_shock_loss_pct_of_nav(gap_notional, inputs.nav)
    if gap_loss_pct is not None:
        notes.append(
            f"−{CH4_GAP_SHOCK_PCT:.0f}% 跳空壓力：{sizing.shares} 股 × ${spot:,.2f} × "
            f"{CH4_GAP_SHOCK_PCT:.0f}% = ${gap_notional * CH4_GAP_SHOCK_PCT / 100.0:,.2f}"
            f"（{gap_loss_pct:.2f}% NAV）"
        )
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    eff_nominal_cap_pct = profile.ch4_max_nominal_pct
    eff_max_loss_pct = profile.ch4_max_loss_pct_nav
    if eff_tier in (TIER_CAUTION, TIER_REDUCE):
        hy_label = (
            f"HY OAS {tier_badge(eff_tier)} 節流"
            if hy_oas_available
            else HY_OAS_UNAVAILABLE_LABEL
        )
        eff_nominal_cap_pct = min(eff_nominal_cap_pct, THROTTLED_CH4_MAX_NOMINAL_PCT)
        eff_max_loss_pct = min(eff_max_loss_pct, THROTTLED_CH4_MAX_LOSS_PCT_NAV)
        notes.append(
            f"{hy_label}：通道 4 上限收斂至名目 ≤ {eff_nominal_cap_pct:.1f}% NAV、"
            f"單筆風險 ≤ {eff_max_loss_pct:.2f}% NAV、未保本最長持有 T+{THROTTLED_CH4_MAX_HOLD_DAYS}"
        )
    if regime.ch4_reduced_sizing:
        eff_max_loss_pct = min(eff_max_loss_pct, CH4_DEEP_B_MAX_LOSS_PCT_NAV)
        eff_nominal_cap_pct = min(eff_nominal_cap_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)
        notes.append(
            f"體制 B 深負且 VTS ≤ 1.00：採用減半零股額度（名目上限 ≤ {eff_nominal_cap_pct:.1f}% NAV、單筆風險 ≤ {eff_max_loss_pct:.2f}% NAV）"
        )
    notes.append("零股催化反彈部位嚴禁開立 Covered Call（CC）或買入 −3x 反向槓桿 ETF")
    notes.append(
        f"路徑 C（財報後 PEAD 零股）：浮盈 +{CH4_PATH_C_BREAKEVEN_PCT:.1f}% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖"
    )
    notes.append("催化分級：實質雙 beat＋上修指引")
    return _path_c_result(
        inputs,
        "ENTRY",
        [
            "通道 4 路徑 C（財報後 PEAD）進場：實質雙 beat＋上修指引、正 Gamma 站上 VWAP 與開盤區間高點、"
            f"有效空間與 R/R 達標（停損 ${stop_price:.2f}、{sizing.shares} 股）"
        ],
        notes,
        shares=sizing.shares,
        capital_pct=sizing.nominal_pct_nav,
        stop=stop_price,
        risk=effective_risk,
        reward=reward,
        rr=rr,
        max_loss=sizing.risk_pct_nav,
        premium=dev,
        max_pain_limit=mp_limit,
        new_call_wall=ceiling,
        sto_cap_status=sto_status,
        sto_cap_strike=sto_strike,
        macro_deadline_utc8=macro_deadline,
        ch4_reduced_sizing=regime.ch4_reduced_sizing,
    )


def score_ch4_candidate(inp: Ch4ScoreInputs) -> Ch4Score:
    """計算單一通道 4 候選標的之動態排序分數；高價龍頭且具 DTE ≥ 14 月選 BTO Call 加權。"""
    base = 0.0
    if inp.catalyst is not None:
        catalyst_hits = sum(
            1
            for flag in (
                inp.catalyst.tier1_bank_upgrade,
                inp.catalyst.major_commercial_deal,
                inp.catalyst.ddp_double_hit,
            )
            if flag is True
        )
        base += _CATALYST_POINTS_EACH * catalyst_hits

    mom = inp.momentum
    if mom.d_catalyst_momentum_ok:
        base += _MOMENTUM_OK_POINTS
    if mom.d_green_dot:
        base += _GREEN_DOT_POINTS
    if mom.d_expanding:
        base += _D_EXPANDING_POINTS
    if _positive(mom.m15):
        base += _M15_POSITIVE_POINTS

    ceiling: Optional[float] = inp.call_wall if _positive(inp.call_wall) else None
    if _positive(inp.confirmed_sto_cap_strike):
        assert inp.confirmed_sto_cap_strike is not None
        ceiling = (
            inp.confirmed_sto_cap_strike
            if ceiling is None
            else min(ceiling, inp.confirmed_sto_cap_strike)
        )
    if _positive(inp.spot) and ceiling is not None:
        assert inp.spot is not None
        room_pct = (ceiling - inp.spot) / inp.spot * 100.0
        base += _ROOM_POINTS_PER_PCT * min(max(room_pct, 0.0), _ROOM_PCT_CAP)

    if _positive(inp.rvol_15m):
        assert inp.rvol_15m is not None
        if inp.rvol_15m >= _RVOL_BONUS_MIN - _EPS:
            base += min(
                (inp.rvol_15m - _RVOL_BONUS_BASE) * _RVOL_BONUS_MULT,
                _RVOL_BONUS_MAX,
            )

    bridge = is_high_price_leader(inp.spot) and _has_bridge_bto_flow(
        inp.has_monthly_bto_call_dte14, inp.monthly_bto_call_dte
    )
    bonus = CH4_HIGH_PRICE_BRIDGE_BONUS if bridge else 0.0
    notes: tuple[str, ...] = ("[高價龍頭跨通道銜接]",) if bridge else ()
    return Ch4Score(
        symbol=inp.symbol,
        score=base + bonus,
        base_score=base,
        high_price_bridge_bonus=bonus,
        high_price_bridge=bridge,
        notes=notes,
    )


def rank_ch4_candidates(items: Iterable[Ch4ScoreInputs]) -> list[Ch4Score]:
    """依動態總分由高至低排序通道 4 候選標的；同分依代號字母序排列。"""
    return sorted(
        (score_ch4_candidate(item) for item in items),
        key=lambda s: (-s.score, s.symbol),
    )


# 探測「牆位以外閘門」用的極遠牆倍數
_PROBE_WALL_MULT: float = 1000.0


def ch4_needs_room_wall(
    inputs: Ch4Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    hy_oas_available: bool = True,
) -> bool:
    """路徑 A/B 牆位以外的閘門是否全過（僅此時才值得載入 DTE>=5 CallWall）。"""
    probe = replace(inputs, call_wall=inputs.spot * _PROBE_WALL_MULT)
    result = evaluate_channel4(
        probe,
        regime,
        now,
        profile=profile,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        hy_oas_available=hy_oas_available,
    )
    return result.status == "ENTRY"


def ch4_path_c_needs_room_wall(
    inputs: Ch4PathCInputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    hy_oas_available: bool = True,
) -> bool:
    """路徑 C 牆位以外的閘門是否全過（僅此時才值得載入 DTE>=5 CallWall）。"""
    probe = replace(
        inputs, use_room_wall=True, room_call_wall=inputs.spot * _PROBE_WALL_MULT
    )
    result = evaluate_channel4_path_c(
        probe,
        regime,
        now,
        profile=profile,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        hy_oas_available=hy_oas_available,
    )
    return result.status == "ENTRY"
