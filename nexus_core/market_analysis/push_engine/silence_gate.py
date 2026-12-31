"""新倉靜默防火牆（純函式）。

規則：開盤點差期（09:30–10:00）／首輪例行限價執行期（10:00–10:15）／動能斷層期（10:15–11:30）、半日市、總經 Tier-1/Tier-2 黑窗、每日 3 筆熔斷、
第 3 筆通道 4 保留額度（依現金情境限制非通道 4 的 P1 新倉／加碼）、
多單 −3x 停損鎖、Long Call 進場窗（僅該通道 P1 新倉於 10:45–11:15 通過動能斷層期，窗外一律禁止新倉）、
60 分鐘可被升級覆寫的冷卻、逃生閥新倉封鎖，以及 P0／排程白名單。
不做 I/O、不讀系統時間；`now` 由呼叫端傳入。
僅通道 4 的總經例外讀取 `profile`；`evaluate_silence_gate` 的規則與參數組無關。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Literal, Optional, Sequence

from market_analysis.push_engine.clock import (
    ET_TZ,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    LONG_CALL_ENTRY_ET_WINDOW,
    MOMENTUM_GAP_WINDOW_ET,
    OPEN_SPREAD_WINDOW_ET,
    SESSION_OPEN_ET,
    TW_TZ,
    format_utc8,
    is_half_day,
    is_within,
    last_regular_session_before,
    tail_confirm_window_for_date,
    tail_confirm_window_utc8_label,
    to_et,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_MACRO_KEEP,
    ExitDecision,
    gap_shock_loss_pct_of_nav,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

Priority = Literal["P0", "P1", "P2"]
CashScenario = Literal["A", "B"]
SignalKind = Literal[
    "NEW_POSITION",
    "ADD_POSITION",
    "CC_SELL",
    "HEDGE_SWITCH",
    "MINUS3X_BUY",
    "EXIT",
    "CC_CLOSE",
    "PRE_EXECUTION_REMINDER",
    "SCHEDULED_EXECUTION",
    "BOXX_SWEEP",
]

MACRO_TIER1_PRE_HOURS = 8.0
MACRO_TIER1_EXTENDED_PRE_HOURS = 48.0
MACRO_TIER2_PRE_HOURS = 4.0
MACRO_POST_MINUTES = 30.0
DAILY_CIRCUIT_BREAKER_MAX_TRADES = 3
CH4_RESERVED_DAILY_SLOTS = 1
CH4_CHANNEL = "CH4"
# 現金情境 → 非通道 4 的單日筆數上限（A 的另 1 筆供 BOXX 換現；換現本身不另計數）
CASH_SCENARIO_NON_CH4_CAP: dict[str, int] = {
    "A": 1,
    "B": DAILY_CIRCUIT_BREAKER_MAX_TRADES - CH4_RESERVED_DAILY_SLOTS,
}
# 計入單日額度的訊號：僅 P1 進場卡（P2 觀察卡同樣用 NEW_POSITION，不得計入）
QUOTA_PRIORITY = "P1"
QUOTA_KINDS: frozenset[str] = frozenset({"NEW_POSITION", "ADD_POSITION"})
SIGNAL_COOLDOWN_MINUTES = 60.0
CH4_EXEMPT_MIN_EARNINGS_HOURS = 72.0
CH4_EXEMPT_MIN_RVOL_15M = 1.2
CH4_EXEMPT_MIN_ADV_DOLLAR = 500_000_000.0
CH4_EXEMPT_MIN_ROLLING_30D_MDD = -0.025
CH4_MACRO_NEXT_OPEN_WINDOW_HOURS = 8.0
_EPS = 1e-9

# 通道 4 總經前夕低風險保留例外（30 日滾動 MDD 為 ≤ 0 的小數，例 -0.019）
CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD: float = -0.02
CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV: float = 0.5
_NEXT_SESSION_LOOKAHEAD_DAYS = 10

# 不使用單獨的 "FOMC"／"非農"：會誤中會議紀要、經濟預測與小非農（ADP）。
MACRO_TIER1_TERMS: tuple[str, ...] = (
    "利率決策",
    "FED DECISION",
    "INTEREST RATE DECISION",
    "CPI",
    "非農就業",
    "NONFARM",
    "NON FARM",
)
MACRO_TIER2_TERMS: tuple[str, ...] = ("PCE", "ISM", "JOLT")

# Tier 2 新倉可豁免的事件：僅 PCE／CPI、僅 T-4h～T+30m；利率決策類一律不豁免。
TIER2_EXEMPT_CHANNEL = "TIER2"
TIER2_EXEMPTABLE_TERMS: frozenset[str] = frozenset({"PCE", "CPI"})
TIER2_NEVER_EXEMPT_TERMS: tuple[str, ...] = (
    "FOMC",
    "利率決策",
    "FED DECISION",
    "INTEREST RATE DECISION",
)
TIER2_EXEMPT_PRE_HOURS = 4.0
# Long Call 通道：新倉僅限進場窗；窗內 P1 新倉為動能斷層期的唯一例外
LONG_CALL_CHANNEL = "LONG_CALL"
# 現金情境 B 所需的最低可用現金（佔 NAV 百分點）
CASH_SCENARIO_B_MIN_FREE_PCT = 6.0

WHITELIST_KINDS: frozenset[str] = frozenset(
    {"PRE_EXECUTION_REMINDER", "SCHEDULED_EXECUTION", "BOXX_SWEEP", "EXIT", "CC_CLOSE"}
)

MDD_RED_LOCKOUT_BLOCKED_KINDS: frozenset[str] = frozenset(
    {"NEW_POSITION", "ADD_POSITION", "MINUS3X_BUY", "CC_SELL", "HEDGE_SWITCH"}
)

# 同日多單停損後禁止的類型（−3x 買入另有專屬鎖）
LONG_STOPOUT_BLOCKED_KINDS: frozenset[str] = frozenset({"NEW_POSITION", "ADD_POSITION"})

# 逃生閥啟動時禁止的類型（僅新倉；出場、避險與 CC 賣出不受影響）
ESCAPE_VALVE_BLOCKED_KINDS: frozenset[str] = frozenset(
    {"NEW_POSITION", "ADD_POSITION", "MINUS3X_BUY"}
)

_PRIORITY_ORDER: dict[str, int] = {"P2": 1, "P1": 2, "P0": 3}
_US_COUNTRIES = frozenset({"", "US"})


@dataclass(frozen=True)
class MacroEvent:
    name: str
    event_time_utc: datetime
    country: Optional[str] = None


@dataclass(frozen=True)
class Tier2Blackout:
    """目前黑窗內事件對 Tier 2 新倉的分類。

    `exempt_terms` 為豁免事件命中的字面詞（CPI／PCE），可直接填入 `SignalRequest.exempt_events`。
    """

    blocking: tuple[str, ...]
    exempted: tuple[str, ...]
    exempt_terms: frozenset[str]


@dataclass(frozen=True)
class DailyCounters:
    active_trades_today: int
    has_long_stopout_today: bool
    mdd_red_lockout: bool = False
    cash_scenario: Optional[CashScenario] = None  # None 一律按情境 A
    escape_valve_block: Optional[str] = None  # 逃生閥封鎖原因；None 表示放行


@dataclass(frozen=True)
class CooldownRecord:
    rank: int
    until_utc: datetime


@dataclass(frozen=True)
class SignalRequest:
    priority: Priority
    kind: SignalKind
    symbol: Optional[str] = None
    channel: Optional[str] = None
    stage: Optional[int] = None
    # 冷卻鍵附加範圍（如 STO 的「到期日|履約價」）；None 維持 SYM|CHANNEL
    scope: Optional[str] = None
    # 僅 TIER2 通道 P1 新倉生效的總經事件豁免詞（限 PCE／CPI）
    exempt_events: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SessionContext:
    is_trading_day: bool
    session_open_et: time
    session_close_et: time


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    whitelisted: bool
    reasons: tuple[str, ...]
    cooldown_key: Optional[str]
    new_cooldown: Optional[CooldownRecord]


@dataclass(frozen=True)
class Ch4MacroExemptionInputs:
    """通道 4 在總經 Tier-1 事件 T-48h～T-8h 區間的縮窗豁免條件。"""

    hours_to_earnings: Optional[float]
    rvol_15m: Optional[float]
    avg_daily_dollar_volume: Optional[float]
    rolling_30d_mdd: Optional[float]


@dataclass(frozen=True)
class Ch4MacroGateResult:
    """通道 4 總經黑窗判定結果（含縮窗豁免與尾盤強平截止時間）。"""

    allowed: bool
    exempted: bool
    reasons: tuple[str, ...]
    blocking_event: Optional[str] = None
    tail_flatten_deadline_utc8: Optional[str] = None


def classify_cash_scenario(
    cash: Optional[float], collateral: Optional[float], nav: Optional[float]
) -> CashScenario:
    """情境 B：(現金 − 賣出 Put 擔保金) ≥ NAV 的 6%；其餘與任何缺值一律 A。"""
    if (
        cash is None
        or collateral is None
        or nav is None
        or not _finite_float(cash)
        or not _finite_float(collateral)
        or not _finite_float(nav)
        or nav <= 0
        or collateral < 0
    ):
        return "A"
    free = cash - collateral
    return "B" if free >= nav * CASH_SCENARIO_B_MIN_FREE_PCT / 100.0 - _EPS else "A"


def non_ch4_cap(scenario: Optional[str]) -> int:
    """非通道 4 的單日筆數上限；情境未知按 A。"""
    return CASH_SCENARIO_NON_CH4_CAP.get(
        scenario or "A", CASH_SCENARIO_NON_CH4_CAP["A"]
    )


def daily_trade_cap(channel: Optional[str], scenario: Optional[str]) -> int:
    """該通道可認領到的單日筆數上限。"""
    if channel == CH4_CHANNEL:
        return DAILY_CIRCUIT_BREAKER_MAX_TRADES
    return non_ch4_cap(scenario)


def ch4_reservation_reason(scenario: Optional[str]) -> str:
    label = scenario if scenario in CASH_SCENARIO_NON_CH4_CAP else "A"
    return (
        f"第 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆額度保留給通道 4"
        f"（情境 {label}：非通道 4 上限 {non_ch4_cap(label)} 筆）"
    )


def classify_macro_tier(name: str) -> Optional[int]:
    """依事件名稱判斷 Tier（1 或 2），不分大小寫；不屬於者回傳 None。"""
    upper = name.upper()
    if any(term.upper() in upper for term in MACRO_TIER1_TERMS):
        return 1
    if any(term.upper() in upper for term in MACRO_TIER2_TERMS):
        return 2
    return None


def active_macro_blackout(
    events: Sequence[MacroEvent], now_utc: datetime, calendar_known: bool
) -> Optional[str]:
    """目前若處於總經黑窗回傳原因字串，否則 None。日曆未知則 fail-closed。"""
    if not calendar_known:
        return "總經日曆未知（fail-closed）"
    post = timedelta(minutes=MACRO_POST_MINUTES)
    for ev in events:
        if (ev.country or "").strip().upper() not in _US_COUNTRIES:
            continue
        tier = classify_macro_tier(ev.name)
        if tier is None:
            continue
        pre_hours = MACRO_TIER1_PRE_HOURS if tier == 1 else MACRO_TIER2_PRE_HOURS
        start = ev.event_time_utc - timedelta(hours=pre_hours)
        end = ev.event_time_utc + post
        if start <= now_utc < end:
            return f"總經 Tier-{tier} 黑窗：{ev.name}"
    return None


def active_macro_event_names(
    events: Sequence[MacroEvent], now_utc: datetime, calendar_known: bool
) -> Optional[tuple[str, ...]]:
    """目前落在黑窗內的全部事件名稱；日曆未知回傳 None（不等於無事件）。"""
    if not calendar_known:
        return None
    return tuple(
        ev.name
        for ev in events
        if active_macro_blackout((ev,), now_utc, calendar_known) is not None
    )


def _tier2_matched_terms(
    event: MacroEvent, granted_terms: frozenset[str], now_utc: datetime
) -> frozenset[str]:
    """Tier 2 事件豁免規則：回傳使此事件豁免的字面詞；空集合代表不豁免。"""
    upper = event.name.upper()
    if any(term in upper for term in TIER2_NEVER_EXEMPT_TERMS):
        return frozenset()
    granted = granted_terms & TIER2_EXEMPTABLE_TERMS
    matched = frozenset(term for term in granted if term in upper)
    if not matched:
        return frozenset()
    # 同列另含未豁免的總經事件詞（如非農）一律不豁免
    if any(
        term.upper() in upper and term.upper() not in granted
        for term in (*MACRO_TIER1_TERMS, *MACRO_TIER2_TERMS)
    ):
        return frozenset()
    if now_utc < event.event_time_utc - timedelta(hours=TIER2_EXEMPT_PRE_HOURS):
        return frozenset()
    return matched


def tier2_blackout(
    events: Sequence[MacroEvent], now_utc: datetime, calendar_known: bool
) -> Optional[Tier2Blackout]:
    """分類目前黑窗內的事件（阻擋／Tier 2 豁免）；日曆未知回傳 None。"""
    if not calendar_known:
        return None
    blocking: list[str] = []
    exempted: list[str] = []
    exempt_terms: frozenset[str] = frozenset()
    for ev in events:
        if active_macro_blackout((ev,), now_utc, calendar_known) is None:
            continue
        matched = _tier2_matched_terms(ev, TIER2_EXEMPTABLE_TERMS, now_utc)
        if matched:
            exempted.append(ev.name)
            exempt_terms |= matched
        else:
            blocking.append(ev.name)
    return Tier2Blackout(tuple(blocking), tuple(exempted), exempt_terms)


def _is_exempted_event(
    request: SignalRequest, event: MacroEvent, now_utc: datetime
) -> bool:
    """此事件是否對本次請求豁免黑窗。"""
    if (
        request.channel != TIER2_EXEMPT_CHANNEL
        or request.priority != "P1"
        or request.kind != "NEW_POSITION"
    ):
        return False
    return bool(_tier2_matched_terms(event, request.exempt_events, now_utc))


def _is_long_call_gap_exempt(request: SignalRequest, now: datetime) -> bool:
    """通道、P1、新倉、進場窗四項同時成立，才略過動能斷層期理由。"""
    return (
        request.channel == LONG_CALL_CHANNEL
        and request.priority == "P1"
        and request.kind == "NEW_POSITION"
        and is_within(now, LONG_CALL_ENTRY_ET_WINDOW)
    )


def signal_rank(priority: Priority, stage: Optional[int]) -> int:
    """冷卻階級 = priority_order*10 + stage（P2=1、P1=2、P0=3）。"""
    return _PRIORITY_ORDER[priority] * 10 + (stage or 0)


def cooldown_key(
    symbol: Optional[str], channel: Optional[str], scope: Optional[str] = None
) -> Optional[str]:
    """冷卻鍵 '<SYMBOL>|<CHANNEL>'（有 scope 時加 '|<scope>'）；缺 symbol 時回傳 None。"""
    if not symbol:
        return None
    base = f"{symbol.upper()}|{channel or ''}"
    return f"{base}|{scope}" if scope else base


def evaluate_silence_gate(
    request: SignalRequest,
    now: datetime,
    session: SessionContext,
    events: Sequence[MacroEvent],
    calendar_known: bool,
    daily: DailyCounters,
    cooldown: Optional[CooldownRecord],
) -> GateDecision:
    """評估推播是否放行；蒐集所有阻擋原因（不短路）。"""
    now_et = to_et(now)  # naive 一律拒絕（含白名單路徑）
    reasons: list[str] = []
    whitelisted = request.priority == "P0" or request.kind in WHITELIST_KINDS

    # −3x 鎖、同日停損鎖、MDD 紅燈鎖與逃生閥：僅這四條鎖（與下方 Long Call 進場窗限制）連 P0 與白名單類型也適用
    if request.kind == "MINUS3X_BUY" and daily.has_long_stopout_today is not False:
        reasons.append("今日多單已停損，−3x 買入鎖定")
    if (
        daily.has_long_stopout_today is not False
        and request.kind in LONG_STOPOUT_BLOCKED_KINDS
    ):
        reasons.append("今日多單已停損：暫停所有新倉與加碼（僅放行出場與停損預警）")
    if (
        daily.mdd_red_lockout is not False
        and request.kind in MDD_RED_LOCKOUT_BLOCKED_KINDS
    ):
        reasons.append("MDD 紅燈鎖定：禁止新倉推播")
    if (
        daily.escape_valve_block is not None
        and request.kind in ESCAPE_VALVE_BLOCKED_KINDS
    ):
        reasons.append(daily.escape_valve_block)

    # Long Call 新倉的進場窗限制：任何優先級（含 P0）一律適用
    if (
        request.channel == LONG_CALL_CHANNEL
        and request.kind == "NEW_POSITION"
        and not is_within(now, LONG_CALL_ENTRY_ET_WINDOW)
    ):
        reasons.append("Long Call 新倉僅限進場窗（10:45–11:15 ET）")

    if not whitelisted:
        if not session.is_trading_day:
            reasons.append("非交易日")
        elif is_half_day(session.session_close_et):
            reasons.append("半日市：全日禁止新倉")
        else:
            t = now_et.time()
            if not (session.session_open_et <= t < session.session_close_et):
                reasons.append("非正規交易時段")
            elif is_within(now, OPEN_SPREAD_WINDOW_ET):
                reasons.append("開盤點差期（09:30–10:00 ET）禁止新倉")
            elif is_within(now, FIRST_ROUND_EXECUTION_WINDOW_ET):
                reasons.append(
                    "首輪例行限價執行期（10:00–10:15 ET）僅放行白名單排程執行，禁止新倉"
                )
            elif is_within(
                now, MOMENTUM_GAP_WINDOW_ET
            ) and not _is_long_call_gap_exempt(request, now):
                reasons.append("動能斷層期（10:15–11:30 ET）禁止新倉")

        blocking = [ev for ev in events if not _is_exempted_event(request, ev, now)]
        blackout = active_macro_blackout(blocking, now, calendar_known)
        if blackout is not None:
            reasons.append(blackout)

        if daily.active_trades_today >= DAILY_CIRCUIT_BREAKER_MAX_TRADES:
            reasons.append(f"每日 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆熔斷")
        if (
            request.priority == QUOTA_PRIORITY
            and request.kind in QUOTA_KINDS
            and request.channel != CH4_CHANNEL
            and daily.active_trades_today >= non_ch4_cap(daily.cash_scenario)
        ):
            reasons.append(ch4_reservation_reason(daily.cash_scenario))

        rank = signal_rank(request.priority, request.stage)
        if cooldown is not None and now < cooldown.until_utc and rank <= cooldown.rank:
            reasons.append("冷卻期內（同級或較低階級）")

    key = cooldown_key(request.symbol, request.channel, request.scope)
    allowed = not reasons
    new_cd: Optional[CooldownRecord] = None
    if allowed and key is not None:
        new_cd = CooldownRecord(
            rank=signal_rank(request.priority, request.stage),
            until_utc=now + timedelta(minutes=SIGNAL_COOLDOWN_MINUTES),
        )
    return GateDecision(
        allowed=allowed,
        whitelisted=whitelisted,
        reasons=tuple(reasons),
        cooldown_key=key,
        new_cooldown=new_cd,
    )


def _finite_float(value: Optional[float]) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value)


def _pct_text(value: float) -> str:
    """百分比文字，負號以 U+2212 顯示。"""
    return f"{value:.2f}%".replace("-", "−")


def _default_weekday_trading_day(d: date) -> bool:
    return d.weekday() < 5


def _ch4_exemption_failures(
    exemption: Optional[Ch4MacroExemptionInputs],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> list[str]:
    if exemption is None:
        return ["缺少通道 4 縮窗豁免檢核資料（fail-closed）"]

    min_mdd = profile.ch4_exempt_min_rolling_30d_mdd
    failures: list[str] = []
    if (
        not _finite_float(exemption.hours_to_earnings)
        or exemption.hours_to_earnings is None
        or exemption.hours_to_earnings <= CH4_EXEMPT_MIN_EARNINGS_HOURS + _EPS
    ):
        failures.append(f"距財報須 > {CH4_EXEMPT_MIN_EARNINGS_HOURS:.0f} 小時")
    if (
        not _finite_float(exemption.rvol_15m)
        or exemption.rvol_15m is None
        or exemption.rvol_15m < CH4_EXEMPT_MIN_RVOL_15M - _EPS
    ):
        failures.append(f"15 分 K 相對量須 ≥ {CH4_EXEMPT_MIN_RVOL_15M:.1f}")
    if (
        not _finite_float(exemption.avg_daily_dollar_volume)
        or exemption.avg_daily_dollar_volume is None
        or exemption.avg_daily_dollar_volume <= CH4_EXEMPT_MIN_ADV_DOLLAR + _EPS
    ):
        failures.append("日均成交金額須 > 5 億美元")
    if (
        not _finite_float(exemption.rolling_30d_mdd)
        or exemption.rolling_30d_mdd is None
        or exemption.rolling_30d_mdd <= min_mdd + _EPS
    ):
        failures.append(f"30 日滾動 MDD 須 > {min_mdd * 100:.1f}%")
    return failures


def evaluate_ch4_macro_blackout(
    events: Sequence[MacroEvent],
    now_utc: datetime,
    calendar_known: bool,
    exemption: Optional[Ch4MacroExemptionInputs] = None,
    *,
    is_trading_day: Optional[Callable[[date], bool]] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> Ch4MacroGateResult:
    """評估通道 4 總經黑窗：T-8h～T+30m 一律封鎖；T-48h～T-8h 須四項豁免全過才放行。"""
    to_et(now_utc)
    if not calendar_known:
        return Ch4MacroGateResult(
            allowed=False,
            exempted=False,
            reasons=("總經日曆未知（fail-closed）",),
        )

    post = timedelta(minutes=MACRO_POST_MINUTES)
    reasons: list[str] = []
    blocking_event: Optional[str] = None
    exempted_events: list[MacroEvent] = []

    for ev in events:
        if (ev.country or "").strip().upper() not in _US_COUNTRIES:
            continue
        tier = classify_macro_tier(ev.name)
        if tier is None:
            continue
        if tier == 2:
            start_t2 = ev.event_time_utc - timedelta(hours=MACRO_TIER2_PRE_HOURS)
            end_t2 = ev.event_time_utc + post
            if start_t2 <= now_utc < end_t2:
                reasons.append(f"總經 Tier-2 黑窗：{ev.name}")
                if blocking_event is None:
                    blocking_event = ev.name
            continue

        pre_8h = ev.event_time_utc - timedelta(hours=MACRO_TIER1_PRE_HOURS)
        pre_48h = ev.event_time_utc - timedelta(hours=MACRO_TIER1_EXTENDED_PRE_HOURS)
        end_t1 = ev.event_time_utc + post
        if pre_8h <= now_utc < end_t1:
            reasons.append(f"總經 Tier-1 黑窗（T-8h 內）：{ev.name}")
            if blocking_event is None:
                blocking_event = ev.name
        elif pre_48h <= now_utc < pre_8h:
            failures = _ch4_exemption_failures(exemption, profile=profile)
            if failures:
                reasons.append(
                    f"總經 Tier-1 通道 4 黑窗（T-48h～T-8h 未豁免）：{ev.name}"
                    f"（{'；'.join(failures)}）"
                )
                if blocking_event is None:
                    blocking_event = ev.name
            else:
                exempted_events.append(ev)

    if reasons:
        return Ch4MacroGateResult(
            allowed=False,
            exempted=False,
            reasons=tuple(reasons),
            blocking_event=blocking_event,
            tail_flatten_deadline_utc8=None,
        )

    if exempted_events:
        earliest = min(exempted_events, key=lambda item: item.event_time_utc)
        trading_fn = is_trading_day or _default_weekday_trading_day
        session_date = last_regular_session_before(earliest.event_time_utc, trading_fn)
        if session_date is not None:
            win_start_et, _ = tail_confirm_window_for_date(session_date)
            win_date_tw = win_start_et.astimezone(TW_TZ).strftime("%Y-%m-%d")
            deadline_utc8 = (
                f"{win_date_tw} {tail_confirm_window_utc8_label(session_date)}"
            )
        else:
            deadline_utc8 = format_utc8(
                earliest.event_time_utc - timedelta(hours=MACRO_TIER1_PRE_HOURS)
            )
        return Ch4MacroGateResult(
            allowed=True,
            exempted=True,
            reasons=(),
            blocking_event=None,
            tail_flatten_deadline_utc8=deadline_utc8,
        )

    return Ch4MacroGateResult(
        allowed=True,
        exempted=False,
        reasons=(),
        blocking_event=None,
        tail_flatten_deadline_utc8=None,
    )


def _ch4_macro_hold(symbol: str, reason: str) -> ExitDecision:
    return ExitDecision(
        symbol=symbol,
        action=CH4_ACTION_MACRO_FLATTEN,
        priority="NONE",
        should_act=False,
        reasons=(reason,),
    )


def evaluate_ch4_macro_overnight_flatten(
    symbol: str,
    *,
    now_utc: datetime,
    entry_price: float,
    stop_price: Optional[float],
    events: Sequence[MacroEvent],
    calendar_known: bool,
    is_trading_day: Callable[[date], bool],
    session_close_et: Optional[time] = None,
    rolling_30d_mdd: Optional[float] = None,
    position_notional: Optional[float] = None,
    account_nav: Optional[float] = None,
    current_price: Optional[float] = None,
    stop_market_protected: Optional[bool] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> ExitDecision:
    """通道 4 總經前夕可執行尾盤平倉判定。

    僅於交易日尾盤確認視窗（常規 15:20–15:40 ET，冬令 04:20–04:40／夏令 03:20–03:40 UTC+8）觸發；
    美股休市或盤外時段（如 13:30 UTC+8）一律不動作。
    若下一正規交易日開盤 O + 8h 內有美股 Tier-1 事件且尚未鎖定保本停損（≥ entry × 1.002），執行 P0 平倉。
    低風險保留例外：30 日滾動 MDD > −2.0% 且 −15% 跳空損失 < 0.50% NAV 時，
    不發 P0 而回傳保留通知（action = CH4_MACRO_KEEP、should_act=False）；
    MDD、NAV、部位名目或停損價任一缺值／無效即例外不成立，維持原 P0（fail-closed）。
    擴張組的低風險例外門檻為 MDD > −3.5% 且跳空損失 < 0.75% NAV，另有浮盈例外（OR）：
    浮盈 ≥ +1.5% 且 stop_market_protected is True 時同樣回傳保留通知；
    current_price 缺值／無效或旗標非 True 一律不成立。基準組沒有浮盈例外。
    """
    now_et = to_et(now_utc)
    if not calendar_known:
        return _ch4_macro_hold(symbol, "總經日曆未知，不觸發通道 4 總經前夕尾盤平倉")
    if not _finite_float(entry_price) or entry_price <= 0:
        return _ch4_macro_hold(symbol, "進場價無效，不觸發通道 4 總經前夕尾盤平倉")

    today_et = now_et.date()
    if not is_trading_day(today_et):
        return _ch4_macro_hold(symbol, "非美股交易日，不觸發通道 4 總經前夕尾盤平倉")

    win_start_et, win_end_et = tail_confirm_window_for_date(today_et, session_close_et)
    if not (win_start_et <= now_et < win_end_et):
        return _ch4_macro_hold(
            symbol, "非尾盤確認可執行視窗（15:20–15:40 ET），不觸發總經前夕平倉"
        )

    next_trading_day: Optional[date] = None
    for ahead in range(1, _NEXT_SESSION_LOOKAHEAD_DAYS + 1):
        candidate = today_et + timedelta(days=ahead)
        if is_trading_day(candidate):
            next_trading_day = candidate
            break
    if next_trading_day is None:
        return _ch4_macro_hold(symbol, "找不到下一正規交易日，不觸發總經前夕平倉")

    next_open_et = datetime.combine(next_trading_day, SESSION_OPEN_ET, tzinfo=ET_TZ)
    window_end_utc = next_open_et.astimezone(timezone.utc) + timedelta(
        hours=CH4_MACRO_NEXT_OPEN_WINDOW_HOURS
    )

    matched_names: list[str] = []
    for ev in events:
        if (ev.country or "").strip().upper() not in _US_COUNTRIES:
            continue
        if classify_macro_tier(ev.name) != 1:
            continue
        if now_utc < ev.event_time_utc <= window_end_utc:
            matched_names.append(ev.name)

    if not matched_names:
        return _ch4_macro_hold(
            symbol, "下一交易日開盤窗口前／內無美股 Tier-1 總經事件，不觸發平倉"
        )

    if (
        stop_price is not None
        and _finite_float(stop_price)
        and stop_price >= entry_price * 1.002 - _EPS
    ):
        return _ch4_macro_hold(
            symbol,
            f"已鎖定保本停損（{stop_price:.2f} ≥ {entry_price * 1.002:.2f}），可抱單過總經事件",
        )

    stop_ok = (
        stop_price is not None
        and not isinstance(stop_price, bool)
        and _finite_float(stop_price)
        and stop_price > 0
    )
    mdd_ok = (
        rolling_30d_mdd is not None
        and not isinstance(rolling_30d_mdd, bool)
        and _finite_float(rolling_30d_mdd)
        and rolling_30d_mdd <= _EPS  # MDD 為 ≤ 0 的小數；正值視為無效
    )
    keep_min_mdd = profile.ch4_macro_keep_min_rolling_30d_mdd
    keep_max_gap = profile.ch4_macro_keep_max_gap_loss_pct_nav
    keep_mdd_text = _pct_text(keep_min_mdd * 100)
    gap_pct: Optional[float] = None
    if position_notional is not None and position_notional > 0:
        gap_pct = gap_shock_loss_pct_of_nav(position_notional, account_nav)
    if (
        stop_ok
        and stop_price is not None
        and mdd_ok
        and rolling_30d_mdd is not None
        and rolling_30d_mdd > keep_min_mdd + _EPS
        and gap_pct is not None
        and gap_pct < keep_max_gap - _EPS
    ):
        return ExitDecision(
            symbol=symbol,
            action=CH4_ACTION_MACRO_KEEP,
            priority="NONE",
            should_act=False,
            reasons=(
                f"低風險例外：30 日滾動 MDD {_pct_text(rolling_30d_mdd * 100)}（> {keep_mdd_text}）"
                f"且 −15% 跳空損失 {gap_pct:.2f}% NAV（< {keep_max_gap:.2f}%），"
                f"保留原 STOP MARKET @ ${stop_price:,.2f}，"
                f"不執行總經前夕平倉（{'、'.join(matched_names)}）",
            ),
        )

    min_gain = profile.ch4_macro_keep_min_gain_pct
    if (
        min_gain is not None
        and stop_market_protected is True
        and current_price is not None
        and _finite_float(current_price)
        and current_price > 0
    ):
        gain_pct = (current_price - entry_price) / entry_price * 100.0
        if gain_pct >= min_gain - _EPS:
            stop_text = (
                f" @ ${stop_price:,.2f}" if stop_ok and stop_price is not None else ""
            )
            return ExitDecision(
                symbol=symbol,
                action=CH4_ACTION_MACRO_KEEP,
                priority="NONE",
                should_act=False,
                reasons=(
                    f"浮盈例外：浮盈 {gain_pct:+.2f}%（≥ +{min_gain:.2f}%）"
                    f"且已掛 STOP MARKET{stop_text}，"
                    f"不執行總經前夕平倉（{'、'.join(matched_names)}）",
                ),
            )

    failures: list[str] = []
    if not stop_ok:
        failures.append("停損價缺值（fail-closed）")
    if (
        rolling_30d_mdd is None
        or isinstance(rolling_30d_mdd, bool)
        or not _finite_float(rolling_30d_mdd)
    ):
        failures.append("30 日 MDD 缺值（fail-closed）")
    elif not mdd_ok:
        failures.append("30 日 MDD 為正值（無效，fail-closed）")
    elif rolling_30d_mdd <= keep_min_mdd + _EPS:
        failures.append(
            f"30 日 MDD {_pct_text(rolling_30d_mdd * 100)} ≤ {keep_mdd_text}"
        )
    if gap_pct is None:
        failures.append("NAV 或部位名目缺值（fail-closed）")
    elif gap_pct >= keep_max_gap - _EPS:
        failures.append(f"−15% 跳空損失 {gap_pct:.2f}% NAV ≥ {keep_max_gap:.2f}%")

    window_label = tail_confirm_window_utc8_label(today_et)
    return ExitDecision(
        symbol=symbol,
        action=CH4_ACTION_MACRO_FLATTEN,
        priority="P0",
        should_act=True,
        reasons=(
            f"總經 Tier-1 事件前最後正規尾盤確認（{window_label}）："
            f"{'、'.join(matched_names)} 將於下一交易日開盤窗口前／內登場，"
            "且未鎖定保本停損，執行 P0 平倉",
            "低風險例外未成立：" + "；".join(failures),
        ),
    )
