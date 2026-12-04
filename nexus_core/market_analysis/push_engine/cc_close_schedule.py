"""推播引擎 CC 平倉次日排程輔助（純函式）：09:55 ET 提醒、10:00–10:05 ET 執行。

不做 I/O、不讀系統時間；時間一律由呼叫端傳入，naive datetime 一律拒絕。
觸發條件完全沿用 `evaluate_cc_close`（獲利 ≥ 50%、DTE ≤ 21、距財報 ≤ 48 小時
任一成立）；缺值的條件不判定，不當 0。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Literal, Optional

from market_analysis.push_engine.clock import (
    ET_TZ,
    TW_TZ,
    EtWindow,
    is_us_dst,
    to_et,
    utc8_window_label,
)
from market_analysis.push_engine.exits_hedge_cc import evaluate_cc_close
from market_analysis.push_engine.silence_gate import SignalRequest

CC_CLOSE_ACTION_KIND: str = "CC_CLOSE"
CC_CLOSE_SIGNAL_CHANNEL: str = "CC"
CC_CLOSE_REMINDER_WINDOW_ET = EtWindow(time(9, 55), time(10, 0), "CC 平倉提醒")
CC_CLOSE_EXECUTION_WINDOW_ET = EtWindow(time(10, 0), time(10, 5), "CC 平倉執行")

SchedulePhase = Literal["BEFORE", "REMINDER", "EXECUTION", "EXPIRED"]


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def cc_profit_pct(
    entry_premium: Optional[float], current_mid: Optional[float]
) -> Optional[float]:
    """賣方獲利百分比；進場權利金無效或 ≤ 0、現價中價無效或 < 0 回傳 None。"""
    entry = _finite(entry_premium)
    mid = _finite(current_mid)
    if entry is None or mid is None or entry <= 0.0 or mid < 0.0:
        return None
    return (entry - mid) / entry * 100.0


def cc_close_trigger_reasons(
    symbol: str,
    profit_pct: Optional[float],
    dte: Optional[int],
    hours_to_earnings: Optional[float],
) -> tuple[str, ...]:
    """成立的平倉觸發原因（供卡片顯示）；空 tuple 表示不排程。"""
    return evaluate_cc_close(symbol, profit_pct, dte, hours_to_earnings).reasons


def should_schedule_cc_close(
    symbol: str,
    profit_pct: Optional[float],
    dte: Optional[int],
    hours_to_earnings: Optional[float],
) -> bool:
    """任一平倉條件成立即須排程次日平倉。"""
    return evaluate_cc_close(symbol, profit_pct, dte, hours_to_earnings).should_act


def cc_action_symbol(underlying: str, expiry: date, strike: float) -> str:
    """排程用合約代號，例如 'NVDA 2026-12-31 C150'。"""
    return f"{underlying.upper()} {expiry.isoformat()} C{strike:g}"


def next_trading_day(
    day: date, is_trading_day: Callable[[date], bool], max_lookahead: int = 10
) -> date:
    """`day` 之後（不含當日）的第一個交易日；超出回看上限拋出 ValueError。"""
    for ahead in range(1, max_lookahead + 1):
        candidate = day + timedelta(days=ahead)
        if is_trading_day(candidate):
            return candidate
    raise ValueError(f"往後 {max_lookahead} 天內找不到交易日")


def schedule_phase(now: datetime) -> SchedulePhase:
    """依 ET 時鐘時間判定排程階段（不檢查日期）。"""
    t = to_et(now).time()
    if t < CC_CLOSE_REMINDER_WINDOW_ET.start:
        return "BEFORE"
    if t < CC_CLOSE_REMINDER_WINDOW_ET.end:
        return "REMINDER"
    if t < CC_CLOSE_EXECUTION_WINDOW_ET.end:
        return "EXECUTION"
    return "EXPIRED"


def reminder_request(action_symbol: str) -> SignalRequest:
    """執行前提醒的靜默防火牆請求（白名單）。"""
    return SignalRequest(
        "P0",
        "PRE_EXECUTION_REMINDER",
        action_symbol,
        CC_CLOSE_SIGNAL_CHANNEL,
        None,
    )


def execution_request(action_symbol: str) -> SignalRequest:
    """排程執行的靜默防火牆請求（白名單）。"""
    return SignalRequest(
        "P0", "SCHEDULED_EXECUTION", action_symbol, CC_CLOSE_SIGNAL_CHANNEL, None
    )


def reminder_label(day: date) -> str:
    """提醒時點的 UTC+8 標籤，例如 '22:55 UTC+8（冬令）'。"""
    at = datetime.combine(day, CC_CLOSE_REMINDER_WINDOW_ET.start, tzinfo=ET_TZ)
    season = "夏令" if is_us_dst(day) else "冬令"
    return f"{at.astimezone(TW_TZ):%H:%M} UTC+8（{season}）"


def execution_label(day: date) -> str:
    """執行視窗的 UTC+8 標籤。"""
    return utc8_window_label(CC_CLOSE_EXECUTION_WINDOW_ET, day)
