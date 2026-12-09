"""CC 平倉次日排程純輔助。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import pytest

from market_analysis.push_engine.cc_close_schedule import (
    CC_CLOSE_EXECUTION_WINDOW_ET,
    cc_action_symbol,
    cc_close_trigger_reasons,
    cc_profit_pct,
    execution_label,
    execution_request,
    next_trading_day,
    reminder_label,
    reminder_request,
    schedule_phase,
    should_schedule_cc_close,
)
from market_analysis.push_engine.clock import ET_TZ, FIRST_ROUND_EXECUTION_WINDOW_ET
from market_analysis.push_engine.silence_gate import (
    DailyCounters,
    MacroEvent,
    SessionContext,
    active_macro_blackout,
    evaluate_silence_gate,
)

DAY = date(2026, 12, 7)


def _et(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute, second), tzinfo=ET_TZ)


def test_profit_pct_and_schedule() -> None:
    assert cc_profit_pct(2.0, 1.0) == 50.0
    assert should_schedule_cc_close("NVDA", cc_profit_pct(2.0, 1.0), 30, None)
    assert not should_schedule_cc_close("NVDA", cc_profit_pct(1.0, 0.501), 30, None)
    assert cc_profit_pct(2.0, 0.0) == 100.0


@pytest.mark.parametrize(
    "entry,mid",
    [
        (0.0, 1.0),
        (-1.0, 1.0),
        (None, 1.0),
        (2.0, None),
        (2.0, -0.01),
        (float("nan"), 1.0),
        (2.0, float("inf")),
        (True, 0.1),
        (2.0, False),
    ],
)
def test_profit_pct_invalid(entry: Optional[float], mid: Optional[float]) -> None:
    assert cc_profit_pct(entry, mid) is None


@pytest.mark.parametrize(
    "profit,dte,hours,count",
    [
        (49.9, None, None, 0),
        (50.0, None, None, 1),
        (None, 15, None, 0),
        (None, 14, None, 1),
        (None, None, 48.1, 0),
        (None, None, 48.0, 1),
        (None, None, 0.0, 1),
        (None, None, -0.1, 0),
        (None, None, None, 0),
        (float("nan"), None, float("nan"), 0),
        (50.0, 14, 48.0, 3),
    ],
)
def test_trigger_boundaries(
    profit: Optional[float], dte: Optional[int], hours: Optional[float], count: int
) -> None:
    reasons = cc_close_trigger_reasons("NVDA", profit, dte, hours)
    assert len(reasons) == count
    assert should_schedule_cc_close("NVDA", profit, dte, hours) is (count > 0)


def test_action_symbol() -> None:
    assert cc_action_symbol("nvda", date(2026, 12, 31), 150.0) == (
        "NVDA 2026-12-31 C150"
    )
    assert cc_action_symbol("F", date(2026, 12, 31), 12.5).endswith("C12.5")


def test_next_trading_day() -> None:
    friday = date(2026, 12, 4)
    assert next_trading_day(friday, lambda d: d.weekday() < 5) == DAY
    assert next_trading_day(friday, lambda d: True) == friday + timedelta(days=1)
    with pytest.raises(ValueError):
        next_trading_day(friday, lambda d: False)


@pytest.mark.parametrize(
    "clock,phase",
    [
        ((9, 54, 59), "BEFORE"),
        ((9, 55, 0), "REMINDER"),
        ((9, 59, 59), "REMINDER"),
        ((10, 0, 0), "EXECUTION"),
        ((10, 14, 59), "EXECUTION"),
        ((10, 15, 0), "EXPIRED"),
    ],
)
def test_cc_close_window_ten_fifteen_phases(
    clock: tuple[int, int, int], phase: str
) -> None:
    assert schedule_phase(_et(*clock)) == phase
    assert schedule_phase(_et(*clock).astimezone(timezone.utc)) == phase


def test_schedule_phase_rejects_naive() -> None:
    with pytest.raises(ValueError):
        schedule_phase(datetime(2026, 12, 7, 10, 0))


def test_labels() -> None:
    assert reminder_label(DAY) == "22:55 UTC+8（冬令）"
    assert execution_label(DAY) == "23:00–23:15 UTC+8（冬令）"
    assert reminder_label(date(2026, 7, 7)) == "21:55 UTC+8（夏令）"
    assert execution_label(date(2026, 7, 7)) == "22:00–22:15 UTC+8（夏令）"


def test_requests_pierce_silence_gate() -> None:
    session = SessionContext(True, time(9, 30), time(16, 0))
    events = [MacroEvent("CPI", _et(10, 30).astimezone(timezone.utc), "US")]
    symbol = cc_action_symbol("NVDA", date(2026, 12, 31), 150.0)
    for request, now in (
        (reminder_request(symbol), _et(9, 55)),
        (execution_request(symbol), _et(10, 0)),
    ):
        assert active_macro_blackout(events, now, True) is not None
        decision = evaluate_silence_gate(
            request, now, session, events, True, DailyCounters(2, True), None
        )
        assert decision.allowed and decision.whitelisted


# ── 重推判斷 ──────────────────────────────────────────────────────────
from market_analysis.push_engine.cc_close_schedule import (  # noqa: E402
    CC_CLOSE_REPUSH_TRADING_DAYS,
    cc_close_reason_kinds,
    should_repush_cc_close,
    trading_days_between,
)


def _weekday(day: date) -> bool:
    return day.weekday() < 5


_PREV = date(2026, 12, 4)  # 週五


def test_repush_constant() -> None:
    assert CC_CLOSE_REPUSH_TRADING_DAYS == 5


def test_trading_days_between_skips_weekend() -> None:
    assert trading_days_between(_PREV, date(2026, 12, 7), _weekday) == 1
    assert trading_days_between(_PREV, _PREV, _weekday) == 0


def test_reason_kinds_by_condition() -> None:
    assert cc_close_reason_kinds("NVDA", 50.0, 30, None) == ("PROFIT",)
    assert cc_close_reason_kinds("NVDA", None, 14, None) == ("DTE",)
    assert cc_close_reason_kinds("NVDA", None, None, 30.0) == ("EARNINGS",)
    assert cc_close_reason_kinds("NVDA", None, 2, None) == ("DTE",)
    assert cc_close_reason_kinds("NVDA", None, 3, None, 0) == ("DTE", "EXPIRY")
    assert cc_close_reason_kinds("NVDA", None, 3, None, 3) == ("DTE",)
    assert cc_close_reason_kinds("NVDA", None, 3, None, -1) == ("DTE",)
    assert cc_close_reason_kinds("NVDA", None, 15, None) == ()


@pytest.mark.parametrize(
    "status,prev,prev_kinds,new_day,new_kinds,expected",
    [
        (None, None, None, date(2026, 12, 7), ("DTE",), True),
        ("CANCELLED", _PREV, ("DTE",), date(2026, 12, 7), ("DTE",), True),
        ("EXECUTED", _PREV, ("DTE",), date(2026, 12, 7), ("DTE",), False),
        (
            "EXECUTED",
            _PREV,
            ("DTE", "EXPIRY"),
            date(2026, 12, 7),
            ("DTE", "EXPIRY"),
            True,
        ),
        ("PENDING", _PREV, ("DTE",), date(2026, 12, 7), ("DTE",), True),
        ("REMINDED", _PREV, ("DTE",), date(2026, 12, 7), ("DTE",), True),
        ("PENDING", _PREV, ("DTE",), _PREV, ("DTE",), False),
        ("EXECUTED", _PREV, ("DTE",), date(2026, 12, 7), ("DTE", "PROFIT"), True),
        ("EXECUTED", _PREV, ("DTE",), date(2026, 12, 7), ("DTE", "EXPIRY"), True),
        ("EXECUTED", _PREV, None, date(2026, 12, 7), ("DTE",), True),
        ("EXECUTED", _PREV, ("DTE",), date(2026, 12, 10), ("DTE",), False),
        ("EXECUTED", _PREV, ("DTE",), date(2026, 12, 11), ("DTE",), True),
    ],
)
def test_should_repush(
    status: Optional[str],
    prev: Optional[date],
    prev_kinds: Optional[tuple[str, ...]],
    new_day: date,
    new_kinds: tuple[str, ...],
    expected: bool,
) -> None:
    assert (
        should_repush_cc_close(status, prev, prev_kinds, new_day, new_kinds, _weekday)
        is expected
    )


def test_cc_close_execution_window_aligned_with_first_round() -> None:
    assert CC_CLOSE_EXECUTION_WINDOW_ET.start == FIRST_ROUND_EXECUTION_WINDOW_ET.start
    assert CC_CLOSE_EXECUTION_WINDOW_ET.end == FIRST_ROUND_EXECUTION_WINDOW_ET.end
