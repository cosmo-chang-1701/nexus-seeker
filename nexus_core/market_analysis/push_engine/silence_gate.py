"""新倉靜默防火牆（純函式）。

規則：開盤點差期／動能斷層期、半日市、總經 Tier-1/Tier-2 黑窗、每日 2 筆熔斷、
多單 −3x 停損鎖、60 分鐘可被升級覆寫的冷卻，以及 P0／排程白名單。
不做 I/O、不讀系統時間；`now` 由呼叫端傳入。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, Optional, Sequence

from market_analysis.push_engine.clock import (
    MOMENTUM_GAP_WINDOW_ET,
    OPEN_SPREAD_WINDOW_ET,
    is_half_day,
    is_within,
    to_et,
)

Priority = Literal["P0", "P1", "P2"]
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
MACRO_TIER2_PRE_HOURS = 4.0
MACRO_POST_MINUTES = 30.0
DAILY_CIRCUIT_BREAKER_MAX_TRADES = 2
SIGNAL_COOLDOWN_MINUTES = 60.0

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

WHITELIST_KINDS: frozenset[str] = frozenset(
    {"PRE_EXECUTION_REMINDER", "SCHEDULED_EXECUTION", "BOXX_SWEEP", "EXIT", "CC_CLOSE"}
)

MDD_RED_LOCKOUT_BLOCKED_KINDS: frozenset[str] = frozenset(
    {"NEW_POSITION", "ADD_POSITION", "MINUS3X_BUY", "CC_SELL", "HEDGE_SWITCH"}
)

_PRIORITY_ORDER: dict[str, int] = {"P2": 1, "P1": 2, "P0": 3}
_US_COUNTRIES = frozenset({"", "US"})


@dataclass(frozen=True)
class MacroEvent:
    name: str
    event_time_utc: datetime
    country: Optional[str] = None


@dataclass(frozen=True)
class DailyCounters:
    active_trades_today: int
    has_long_stopout_today: bool
    mdd_red_lockout: bool = False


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


def signal_rank(priority: Priority, stage: Optional[int]) -> int:
    """冷卻階級 = priority_order*10 + stage（P2=1、P1=2、P0=3）。"""
    return _PRIORITY_ORDER[priority] * 10 + (stage or 0)


def cooldown_key(symbol: Optional[str], channel: Optional[str]) -> Optional[str]:
    """冷卻鍵 '<SYMBOL>|<CHANNEL>'；缺 symbol 時回傳 None。"""
    if not symbol:
        return None
    return f"{symbol.upper()}|{channel or ''}"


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

    # −3x 鎖與 MDD 紅燈鎖：僅此兩條連 P0 與白名單類型也適用
    if request.kind == "MINUS3X_BUY" and daily.has_long_stopout_today:
        reasons.append("今日多單已停損，−3x 買入鎖定")
    if (
        daily.mdd_red_lockout is not False
        and request.kind in MDD_RED_LOCKOUT_BLOCKED_KINDS
    ):
        reasons.append("MDD 紅燈鎖定：禁止新倉推播")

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
            elif is_within(now, MOMENTUM_GAP_WINDOW_ET):
                reasons.append("動能斷層期（10:00–11:30 ET）禁止新倉")

        blackout = active_macro_blackout(events, now, calendar_known)
        if blackout is not None:
            reasons.append(blackout)

        if daily.active_trades_today >= DAILY_CIRCUIT_BREAKER_MAX_TRADES:
            reasons.append(f"每日 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆熔斷")

        rank = signal_rank(request.priority, request.stage)
        if cooldown is not None and now < cooldown.until_utc and rank <= cooldown.rank:
            reasons.append("冷卻期內（同級或較低階級）")

    key = cooldown_key(request.symbol, request.channel)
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
