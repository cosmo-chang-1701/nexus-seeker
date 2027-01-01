"""Long Call 衛星模組：市況閘門＋標的濾網＋額度（純函式 leaf）。

只做建議與篩選，不下單、不做 I/O、不讀資料庫、不連網、不呼叫 now()／today()
（時間一律由呼叫端傳入）。所有輸入 fail-closed：None／NaN／±inf／bool 一律視為
無效，缺值永遠不當 0、未知永遠不放行。

狀態：尚未接線（不推播、不改任何既有行為）。單日主動換倉額度（現金情境 A／B、
總筆數（含通道 4））、`has_long_stopout_today` 與逃生閥皆在市況閘門內判定；額度
檔位由 guard_profile 決定（擴張版＝跑贏大盤積極模式、基準版＝保守模式），HY OAS
一律沿用 `hy_oas_throttle.effective_throttle_tier` 的生效層級（不另設 bps 級距）。

所有常數皆為 PRE_CALIBRATION，並對應使用者決策 D-S6-x 的建議預設（使用者可能在
checkpoint 改值）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal, Optional

from market_analysis.hy_oas_throttle import (
    HY_OAS_TIERS,
    TIER_CAUTION,
    TIER_NORMAL,
    HyOasState,
    HyOasTier,
    effective_throttle_tier,
    tier_badge,
)
from market_analysis.push_engine.clock import LONG_CALL_ENTRY_ET_WINDOW, to_et
from market_analysis.push_engine.silence_gate import (
    CASH_SCENARIO_NON_CH4_CAP,
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    non_ch4_cap,
)
from market_analysis.mdd_guard import STATE_NORMAL, STATE_RED, STATE_YELLOW
from market_analysis.push_engine.router import (
    REGIME_C_MIN_VTS_EXCLUSIVE,
    Regime,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.sentiment.skew_taxonomy import (
    SKEW_DIVERGENCE_HIGH_PERCENTILE,
    SKEW_HIGH_DEFENSE_PERCENTILE,
)

# ── 市況閘門常數（PRE_CALIBRATION；D-S6-1／D-S6-2／D-S6-12 建議預設）─────
LONG_CALL_VTS_MAX: float = (
    REGIME_C_MIN_VTS_EXCLUSIVE  # PRE_CALIBRATION D-S6-2：VTS ≤ 1.00 才可開
)
LONG_CALL_HY_STALE_DAYS: int = 5  # PRE_CALIBRATION D-S6-1：觀測日逾此日曆天視為缺值
LONG_CALL_MDD_YELLOW_STATES: frozenset[str] = frozenset({STATE_YELLOW, STATE_RED})
_MDD_NORMAL_STATE: str = STATE_NORMAL
_EPS: float = 1e-9

# ── 額度常數（PRE_CALIBRATION；D-S6-2 建議預設）──────────────────────────
LONG_CALL_FULL_PER_TRADE_PCT_NAV: float = 2.0  # PRE_CALIBRATION
LONG_CALL_FULL_TOTAL_PCT_NAV: float = 3.0  # PRE_CALIBRATION
LONG_CALL_FULL_MAX_POSITIONS: int = 2  # PRE_CALIBRATION
LONG_CALL_HALF_PER_TRADE_PCT_NAV: float = 1.0  # PRE_CALIBRATION
LONG_CALL_HALF_TOTAL_PCT_NAV: float = 1.5  # PRE_CALIBRATION
LONG_CALL_HALF_MAX_POSITIONS: int = 1  # PRE_CALIBRATION

# ── 標的濾網常數（PRE_CALIBRATION；D-S6-6／D-S6-7／D-S6-8 建議預設）─────
LONG_CALL_IVR_MAX_EXCLUSIVE: float = 60.0  # PRE_CALIBRATION：IVR < 60
LONG_CALL_SKEW_MAX_PERCENTILE: float = (
    SKEW_DIVERGENCE_HIGH_PERCENTILE  # PRE_CALIBRATION：≤ 85
)
LONG_CALL_SKEW_DIVERGENCE_PERCENTILE: float = (
    SKEW_HIGH_DEFENSE_PERCENTILE  # > 90 → 結構背離
)
LONG_CALL_EARNINGS_BLOCK_DAYS: int = (
    14  # PRE_CALIBRATION D-S6-6/7：距財報 0～14 日曆天封鎖
)
LONG_CALL_GAP_UP_PCT: float = 8.0  # PRE_CALIBRATION：當日漲幅 > +8.0%
LONG_CALL_WALL_MIN_ROOM_PCT: float = (
    1.5  # PRE_CALIBRATION：與 CH1_WALL_MIN_ROOM_PCT 同值
)

# ── 進場窗（PRE_CALIBRATION D-S6-4，待使用者決策）──────────────────────
# 時間值以 clock.LONG_CALL_ENTRY_ET_WINDOW 為單一來源；與動能缺口期（10:15–11:30）
# 重疊，靜默防火牆的通道例外在 silence_gate 處理，不在本 leaf。
LONG_CALL_ENTRY_WINDOW_ET: tuple[time, time] = (
    LONG_CALL_ENTRY_ET_WINDOW.start,
    LONG_CALL_ENTRY_ET_WINDOW.end,
)

Tier = Literal["FULL", "HALF", "CLOSED"]


def _valid_num(x: object) -> bool:
    """有限數值（排除 None／bool／NaN／±inf）。"""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ── HY OAS ───────────────────────────────────────────────────────────────
def resolve_long_call_hy_tier(
    state: Optional[HyOasState], today: date
) -> Optional[HyOasTier]:
    """回傳 HY OAS 生效層級；None 代表不可用。

    不可用：狀態缺值、讀取失敗（data_available=False）、層級或鎖定旗標非法、
    從未觀測、觀測日為未來或逾 LONG_CALL_HY_STALE_DAYS 日曆天。
    """
    if not isinstance(state, HyOasState) or state.data_available is not True:
        return None
    if state.effective_tier not in HY_OAS_TIERS:
        return None
    if not isinstance(state.hysteresis_locked, bool):
        return None
    obs_date = state.last_fred_date
    if isinstance(obs_date, datetime) or not isinstance(obs_date, date):
        return None
    age = (today - obs_date).days
    if age < 0 or age > LONG_CALL_HY_STALE_DAYS:
        return None
    return effective_throttle_tier(state.effective_tier, state.hysteresis_locked)


# ── 市況閘門 ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class LongCallCaps:
    """Long Call 額度（皆為 NAV 百分比；max_positions 為檔數）。"""

    per_trade_pct_nav: float
    total_pct_nav: float
    max_positions: int


def _is_aggressive(profile: object) -> bool:
    """僅擴張版（AGGRESSIVE）為真；保守／未知／非法一律為假。"""
    return profile == REGIME_PROFILE_AGGRESSIVE


def caps_for_tier(
    tier: Tier, guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE
) -> Optional[LongCallCaps]:
    """額度：FULL 且擴張版 → 2.0／3.0／2；HALF 或 FULL＋非擴張版 → 1.0／1.5／1；CLOSED → None。"""
    if tier == "FULL" and _is_aggressive(guard_profile):
        return LongCallCaps(
            LONG_CALL_FULL_PER_TRADE_PCT_NAV,
            LONG_CALL_FULL_TOTAL_PCT_NAV,
            LONG_CALL_FULL_MAX_POSITIONS,
        )
    if tier in ("FULL", "HALF"):
        return LongCallCaps(
            LONG_CALL_HALF_PER_TRADE_PCT_NAV,
            LONG_CALL_HALF_TOTAL_PCT_NAV,
            LONG_CALL_HALF_MAX_POSITIONS,
        )
    return None


@dataclass(frozen=True)
class LongCallMarketInputs:
    """市況閘門輸入（None 代表未知）。

    active_trades_today：當日已認領的主動換倉總筆數（含通道 4），語意與
    silence_gate.DailyCounters.active_trades_today 相同；cash_scenario 缺值
    fail-closed（比 silence_gate 的「None 當 A」更嚴）。Long Call 開倉歸非通道 4
    額度，判定比照 silence_gate（熔斷與 non_ch4_cap 兩道）。

    hysteresis_alert：體制 A 遲滯警戒態，為真時額度一律 HALF。

    hy_state：HY OAS 節流閥狀態快照。escape_valve_active：極端防禦逃生閥是否限制
    新倉（呼叫端由 `get_escape_valve_entry_block` 換算：None → False，其餘含讀取
    失敗 → True）；僅 False 放行。
    """

    regime: Optional[Regime]
    vts_ratio: Optional[float]
    hy_state: Optional[HyOasState]
    mdd_level: Optional[str]
    rolling_30d_mdd: Optional[float]
    has_long_stopout_today: Optional[bool]
    today: date
    active_trades_today: Optional[int] = None
    cash_scenario: Optional[str] = None  # "A" | "B"
    escape_valve_active: Optional[bool] = None
    hysteresis_alert: bool = False


@dataclass(frozen=True)
class LongCallGateResult:
    tier: Tier
    reasons: tuple[str, ...]
    hy_tier: Optional[HyOasTier]  # None 代表 HY OAS 不可用
    caps: Optional[LongCallCaps]
    profile: str


def _mdd_blocks(
    rolling_30d_mdd: Optional[float],
    mdd_level: Optional[str],
    profile: RegimeRiskProfile,
) -> list[str]:
    """封鎖語意複製自 router._mdd_blocks_ch4，另加燈號未知／非法 fail-closed。"""
    out: list[str] = []
    line_profile = profile if _is_aggressive(profile) else REGIME_PROFILE_CONSERVATIVE
    if mdd_level in LONG_CALL_MDD_YELLOW_STATES:
        out.append(f"MDD 燈號為 {mdd_level}，禁止新開 Long Call")
    elif mdd_level != _MDD_NORMAL_STATE:
        out.append(f"MDD 燈號未知或非法（{mdd_level!r}），禁止新開 Long Call")
    if not _valid_num(rolling_30d_mdd) or rolling_30d_mdd is None:
        out.append("30 日滾動回撤缺值或無效，視為未知，禁止新開 Long Call")
    elif rolling_30d_mdd <= line_profile.mdd_yellow_dd + _EPS:
        out.append(
            f"30 日滾動回撤 {rolling_30d_mdd * 100:.2f}% 已達黃燈線 "
            f"{line_profile.mdd_yellow_dd * 100:.1f}%，禁止新開 Long Call"
        )
    return out


def _daily_quota_blocks(active: object, scenario: object) -> list[str]:
    """比照 silence_gate：總筆數（含 CH4）達熔斷或非通道 4 上限即封鎖；缺值 fail-closed。"""
    out: list[str] = []
    active_ok = isinstance(active, int) and not isinstance(active, bool) and active >= 0
    scen_ok = isinstance(scenario, str) and scenario in CASH_SCENARIO_NON_CH4_CAP
    if not active_ok:
        out.append("單日主動換倉已用筆數（含通道 4）缺值或無效，禁止新開 Long Call")
    if not scen_ok:
        out.append("現金情境缺值或非法（須為 A／B），禁止新開 Long Call")
    if (
        not (active_ok and scen_ok)
        or not isinstance(active, int)
        or not isinstance(scenario, str)
    ):
        return out
    if active >= DAILY_CIRCUIT_BREAKER_MAX_TRADES:
        out.append(
            f"每日 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆熔斷（已用 {active} 筆），禁止新開 Long Call"
        )
    cap = non_ch4_cap(scenario)
    if active >= cap:
        out.append(
            f"單日主動換倉額度已用盡（情境 {scenario}：已用 {active} 筆／非通道 4 上限 {cap} 筆），"
            "禁止新開 Long Call"
        )
    return out


def evaluate_long_call_market_gate(
    inputs: LongCallMarketInputs,
    *,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> LongCallGateResult:
    """市況閘門：收集所有紅線理由（不短路）。

    無任何理由才給額度：HY OAS 🟢 依體制給 FULL／HALF；🟡 與遲滯警戒態一律 HALF。
    """
    reasons: list[str] = []
    regime = inputs.regime

    # 體制
    if regime == "C":
        reasons.append("體制 C（深層破位），禁止新開 Long Call")
    elif regime not in ("A", "B"):
        reasons.append("體制未知（UNKNOWN），禁止新開 Long Call")

    # VTS
    vts = inputs.vts_ratio
    if not _valid_num(vts) or vts is None:
        reasons.append("VTS 缺值或無效，視為未知，禁止新開 Long Call")
    elif vts > LONG_CALL_VTS_MAX:
        reasons.append(
            f"VTS {vts:.2f} > {LONG_CALL_VTS_MAX:.2f}（期限結構倒掛），禁止新開 Long Call"
        )

    # HY OAS
    hy = resolve_long_call_hy_tier(inputs.hy_state, inputs.today)
    if hy is None:
        reasons.append(
            f"HY OAS 狀態不可用（缺值、讀取失敗或觀測日逾 {LONG_CALL_HY_STALE_DAYS} 日），"
            "禁止新開 Long Call"
        )
    elif hy not in (TIER_NORMAL, TIER_CAUTION):
        reasons.append(f"HY OAS {tier_badge(hy)}，禁止新開 Long Call")

    # 極端防禦逃生閥
    if inputs.escape_valve_active is not False:
        if inputs.escape_valve_active is True:
            reasons.append("極端防禦逃生閥啟動中，禁止新開 Long Call")
        else:
            reasons.append("極端防禦逃生閥狀態未知，禁止新開 Long Call")

    # MDD
    reasons.extend(_mdd_blocks(inputs.rolling_30d_mdd, inputs.mdd_level, guard_profile))

    # 同日停損
    if inputs.has_long_stopout_today is not False:
        if inputs.has_long_stopout_today is True:
            reasons.append("今日已有長倉停損，禁止新開 Long Call")
        else:
            reasons.append("今日是否已有長倉停損未知，禁止新開 Long Call")

    # 單日主動換倉額度
    reasons.extend(
        _daily_quota_blocks(inputs.active_trades_today, inputs.cash_scenario)
    )

    # 回報實際生效的參數組：非擴張版一律按保守版判定與給額度
    if not isinstance(guard_profile, RegimeRiskProfile):
        pname = "UNKNOWN"
    elif _is_aggressive(guard_profile):
        pname = guard_profile.name
    else:
        pname = REGIME_PROFILE_CONSERVATIVE.name
    if reasons:
        return LongCallGateResult("CLOSED", tuple(reasons), hy, None, pname)
    full = regime == "A" and hy == TIER_NORMAL and not inputs.hysteresis_alert
    tier: Tier = "FULL" if full else "HALF"
    return LongCallGateResult(tier, (), hy, caps_for_tier(tier, guard_profile), pname)


# ── 額度 ─────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class LongCallBudgetResult:
    allowed: bool
    max_premium_usd: Optional[float]
    reasons: tuple[str, ...]


def evaluate_long_call_budget(
    caps: Optional[LongCallCaps],
    nav: Optional[float],
    cash: Optional[float],
    open_premium_total: Optional[float],
    open_count: Optional[int],
    candidate_premium: Optional[float],
) -> LongCallBudgetResult:
    """權利金額度：單筆上限、總槽位剩餘、檔數、帳上現金（不假設可賣 BOXX）。"""
    if caps is None:
        return LongCallBudgetResult(False, None, ("市況閘門關閉，無額度",))
    reasons: list[str] = []
    if not _valid_num(nav) or nav is None or nav <= 0:
        reasons.append("NAV 缺值或 ≤ 0，不放行")
    if not _valid_num(cash) or cash is None or cash <= 0:
        reasons.append("帳上現金缺值或 ≤ 0，不放行")
    if (
        not _valid_num(open_premium_total)
        or open_premium_total is None
        or open_premium_total < 0
    ):
        reasons.append("已用權利金缺值或為負，不放行")
    if (
        open_count is None
        or isinstance(open_count, bool)
        or not isinstance(open_count, int)
        or open_count < 0
    ):
        reasons.append("已持檔數缺值或無效，不放行")
    if (
        not _valid_num(candidate_premium)
        or candidate_premium is None
        or candidate_premium <= 0
    ):
        reasons.append("候選權利金缺值或 ≤ 0，不放行")
    if reasons or nav is None or cash is None or open_premium_total is None:
        return LongCallBudgetResult(False, None, tuple(reasons))
    assert open_count is not None and candidate_premium is not None

    if open_count >= caps.max_positions:
        reasons.append(f"已持 {open_count} 檔，達上限 {caps.max_positions} 檔，不放行")
    per_trade = nav * caps.per_trade_pct_nav / 100.0
    total_left = nav * caps.total_pct_nav / 100.0 - open_premium_total
    if total_left <= 0:
        reasons.append(f"總槽位已滿（上限 {caps.total_pct_nav:.1f}% NAV），不放行")
    max_premium = max(min(per_trade, total_left, cash), 0.0)
    if candidate_premium > cash:
        reasons.append(
            f"權利金 {candidate_premium:,.0f} 美元 > 可用現金 {cash:,.0f} 美元，不放行"
        )
    if candidate_premium > per_trade + _EPS:
        reasons.append(
            f"權利金 {candidate_premium:,.0f} 美元 > 單筆上限 {per_trade:,.0f} 美元，不放行"
        )
    if total_left > 0 and candidate_premium > total_left + _EPS:
        reasons.append(
            f"權利金 {candidate_premium:,.0f} 美元 > 總槽位剩餘 {total_left:,.0f} 美元，不放行"
        )
    if reasons:
        return LongCallBudgetResult(False, max_premium, tuple(reasons))
    return LongCallBudgetResult(True, max_premium, ())


# ── 標的濾網 ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class LongCallSymbolInputs:
    """標的濾網輸入（None 代表未知）。

    day_change_pct：當日漲幅（相對前收，%）；call_wall：CallWall 價；
    weekly_pin_noise：週選釘住雜訊旗標；open_long_call_pnl：同標的既有 Long Call
    權利金損益（None 且 has_open_long_call 為 True 即未知）。
    """

    ivr: Optional[float]
    skew_percentile: Optional[float]
    days_to_earnings: Optional[int]
    net_gex: Optional[float]
    momentum_65m: Optional[float]
    momentum_d: Optional[float]
    momentum_d_prev: Optional[float]
    price: Optional[float]
    day_change_pct: Optional[float]
    call_wall: Optional[float]
    weekly_pin_noise: Optional[bool]
    has_open_long_call: Optional[bool]
    open_long_call_pnl: Optional[float]


@dataclass(frozen=True)
class LongCallFilterResult:
    passed: bool
    reasons: tuple[str, ...]
    basis: Optional[Literal["LONG_GAMMA", "REVERSAL"]]


def evaluate_long_call_symbol_filters(
    inputs: LongCallSymbolInputs,
) -> LongCallFilterResult:
    """標的濾網：全部須成立；收集所有理由、不短路。"""
    r: list[str] = []

    ivr = inputs.ivr
    if not _valid_num(ivr) or ivr is None:
        r.append("IVR 缺值，封鎖")
    elif ivr >= LONG_CALL_IVR_MAX_EXCLUSIVE:
        r.append(f"IVR {ivr:.0f} ≥ {LONG_CALL_IVR_MAX_EXCLUSIVE:.0f}，權利金過貴")

    sk = inputs.skew_percentile
    if not _valid_num(sk) or sk is None:
        r.append("Skew 百分位缺值，封鎖")
    elif sk > LONG_CALL_SKEW_MAX_PERCENTILE:
        if sk > LONG_CALL_SKEW_DIVERGENCE_PERCENTILE:
            r.append(
                f"Skew 百分位 {sk:.0f} > {LONG_CALL_SKEW_DIVERGENCE_PERCENTILE:.0f}（結構背離），封鎖"
            )
        else:
            r.append(
                f"Skew 百分位 {sk:.0f} > {LONG_CALL_SKEW_MAX_PERCENTILE:.0f}，封鎖"
            )

    de = inputs.days_to_earnings
    if de is None or isinstance(de, bool) or not isinstance(de, int):
        r.append("財報日未知，封鎖")
    elif de < 0:
        r.append(f"財報距離 {de} 日為負值（無效），視為未知，封鎖")
    elif de <= LONG_CALL_EARNINGS_BLOCK_DAYS:
        r.append(f"距財報 {de} 日（0–{LONG_CALL_EARNINGS_BLOCK_DAYS} 日內），封鎖")

    basis = _micro_basis(inputs)
    if basis is None:
        r.append("微結構不符：須淨 GEX > 0（LONG_GAMMA）或跌深反轉，封鎖")

    r.extend(_gap_wall_block(inputs))

    if not isinstance(inputs.has_open_long_call, bool):
        r.append("同標的是否已有 Long Call 未知，封鎖")
    elif inputs.has_open_long_call:
        pnl = inputs.open_long_call_pnl
        if not _valid_num(pnl) or pnl is None:
            r.append("同標的已有 Long Call 但損益未知，禁止攤平")
        elif pnl < 0:
            r.append(f"同標的已有 Long Call 且權利金損益 {pnl:,.0f} 美元 < 0，禁止攤平")

    if r:
        return LongCallFilterResult(False, tuple(r), None)
    return LongCallFilterResult(True, (), basis)


def _micro_basis(
    i: LongCallSymbolInputs,
) -> Optional[Literal["LONG_GAMMA", "REVERSAL"]]:
    if _valid_num(i.net_gex) and i.net_gex is not None and i.net_gex > 0:
        return "LONG_GAMMA"
    m65, d, dp = i.momentum_65m, i.momentum_d, i.momentum_d_prev
    if (
        _valid_num(m65)
        and _valid_num(d)
        and _valid_num(dp)
        and m65 is not None
        and d is not None
        and dp is not None
        and m65 > 0
        and d > dp
        and d <= 0
    ):
        return "REVERSAL"
    return None


def _gap_wall_block(i: LongCallSymbolInputs) -> list[str]:
    """當日漲幅 > +8% 且（貼 CallWall 或週選釘住雜訊）→ 封鎖；未知 fail-closed。"""
    chg = i.day_change_pct
    if not _valid_num(chg) or chg is None:
        return ["當日漲幅缺值，封鎖"]
    if chg <= LONG_CALL_GAP_UP_PCT:
        return []
    price, wall = i.price, i.call_wall
    near_wall: Optional[bool]
    if (
        _valid_num(price)
        and _valid_num(wall)
        and price is not None
        and wall is not None
        and price > 0
    ):
        near_wall = (
            price <= wall
            and (wall - price) / price * 100.0 <= LONG_CALL_WALL_MIN_ROOM_PCT + _EPS
        )
    else:
        near_wall = None
    pin: Optional[bool] = (
        i.weekly_pin_noise if isinstance(i.weekly_pin_noise, bool) else None
    )
    if near_wall is True or pin is True:
        return [
            f"當日漲幅 {chg:.1f}% > +{LONG_CALL_GAP_UP_PCT:.1f}% 且貼近 CallWall 或週選釘住，封鎖"
        ]
    if near_wall is None or pin is None:
        return [
            f"當日漲幅 {chg:.1f}% > +{LONG_CALL_GAP_UP_PCT:.1f}% 但現價／CallWall／釘住旗標未知，封鎖"
        ]
    return []


# ── 進場窗 ───────────────────────────────────────────────────────────────
def is_within_long_call_entry_window(now: datetime) -> bool:
    """now（轉 ET）是否落在 [10:45, 11:15) ；naive datetime 拒絕（ValueError）。"""
    t = to_et(now).time()
    start, end = LONG_CALL_ENTRY_WINDOW_ET
    return start <= t < end
