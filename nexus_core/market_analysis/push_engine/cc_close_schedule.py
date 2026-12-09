"""推播引擎 CC 平倉次日排程輔助（純函式）：09:55 ET 提醒、10:00–10:15 ET 執行。

不做 I/O、不讀系統時間；時間一律由呼叫端傳入，naive datetime 一律拒絕。
觸發條件完全沿用 `evaluate_cc_close`（獲利 ≥ 50%、DTE ≤ 14、距財報 ≤ 48 小時
任一成立）；缺值的條件不判定，不當 0。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Callable, Collection
from datetime import date, datetime, time, timedelta
from typing import Literal, Optional

from market_analysis.push_engine.clock import (
    ET_TZ,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    TW_TZ,
    EtWindow,
    is_us_dst,
    to_et,
    utc8_window_label,
)
from market_analysis.push_engine.exits_hedge_cc import evaluate_cc_close
from market_analysis.push_engine.silence_gate import SignalRequest

# 與 database.push_engine_state 的 ACTION_STATUS_* 同值（本模組為純函式，不匯入 database）
_STATUS_EXECUTED = "EXECUTED"
_STATUS_CANCELLED = "CANCELLED"

CC_CLOSE_ACTION_KIND: str = "CC_CLOSE"
CC_CLOSE_SIGNAL_CHANNEL: str = "CC"
CC_CLOSE_REMINDER_WINDOW_ET = EtWindow(time(9, 55), time(10, 0), "CC 平倉提醒")
CC_CLOSE_EXECUTION_WINDOW_ET = EtWindow(
    FIRST_ROUND_EXECUTION_WINDOW_ET.start,
    FIRST_ROUND_EXECUTION_WINDOW_ET.end,
    "CC 平倉執行",
)

# 同一合約、同一組觸發種類在此交易日數內不重複排程（每日重推 = 噪音）
CC_CLOSE_REPUSH_TRADING_DAYS: int = 5
# DTE <= 此值視為末日結算風險：不受重推窗限制（原 DTE<=1 結算卡已退役）
CC_CLOSE_EXPIRY_MAX_DTE: int = 2

KIND_PROFIT = "PROFIT"
KIND_DTE = "DTE"
KIND_EARNINGS = "EARNINGS"
KIND_EXPIRY = "EXPIRY"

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


def cc_close_reason_kinds(
    symbol: str,
    profit_pct: Optional[float],
    dte: Optional[int],
    hours_to_earnings: Optional[float],
    execution_dte: Optional[int] = None,
) -> tuple[str, ...]:
    """成立的觸發「種類」（PROFIT／DTE／EARNINGS／EXPIRY），供重推比較。

    原因字串內嵌數字（每日不同），故重推判斷只比種類，不比字串；
    各條件沿用 `evaluate_cc_close` 單獨判定，不重複門檻。EXPIRY 以「執行日」
    DTE（`execution_dte`，掃描日隔天的交易日）判定，因卡片在執行日才送出。
    """
    kinds: list[str] = []
    if evaluate_cc_close(symbol, profit_pct, None, None).should_act:
        kinds.append(KIND_PROFIT)
    if evaluate_cc_close(symbol, None, dte, None).should_act:
        kinds.append(KIND_DTE)
    if evaluate_cc_close(symbol, None, None, hours_to_earnings).should_act:
        kinds.append(KIND_EARNINGS)
    if (
        execution_dte is not None
        and not isinstance(execution_dte, bool)
        and 0 <= execution_dte <= CC_CLOSE_EXPIRY_MAX_DTE
    ):
        kinds.append(KIND_EXPIRY)
    return tuple(kinds)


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


def trading_days_between(
    start: date, end: date, is_trading_day: Callable[[date], bool]
) -> int:
    """(start, end] 區間內的交易日數；end <= start 回 0。"""
    count = 0
    day = start
    while day < end:
        day += timedelta(days=1)
        if is_trading_day(day):
            count += 1
    return count


def should_repush_cc_close(
    previous_status: Optional[str],
    previous_execute_date: Optional[date],
    previous_kinds: Optional[Collection[str]],
    new_execute_date: date,
    new_kinds: Collection[str],
    is_trading_day: Callable[[date], bool],
) -> bool:
    """同一合約是否應再排一張平倉卡（單一、不重複訊號）。

    無前次紀錄、前次已取消、含 EXPIRY 種類、前次內容無法解析（`previous_kinds`
    為 None，保護性卡片 fail-safe 放行並由呼叫端記錄）、出現前次沒有的觸發種類、
    前次為過去日期卻仍 PENDING／REMINDED（未送達）、或距前次已滿 `CC_CLOSE_REPUSH_TRADING_DAYS` 個交易日時才排。
    """
    if previous_status is None or previous_execute_date is None:
        return True
    if previous_status == _STATUS_CANCELLED:
        return True
    if KIND_EXPIRY in new_kinds:
        return True
    if previous_kinds is None:
        return True
    # 過去日期仍 PENDING／REMINDED＝從未送完（停機等），不算已送達
    if previous_status != _STATUS_EXECUTED and previous_execute_date < new_execute_date:
        return True
    if any(kind not in previous_kinds for kind in new_kinds):
        return True
    elapsed = trading_days_between(
        previous_execute_date, new_execute_date, is_trading_day
    )
    return elapsed >= CC_CLOSE_REPUSH_TRADING_DAYS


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
