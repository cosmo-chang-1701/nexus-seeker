"""push_engine.clock 單元測試。"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
import pytest

from market_analysis.push_engine.clock import (
    CONFIRMATION_WINDOW_ET,
    ET_TZ,
    EtWindow,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    MOMENTUM_GAP_WINDOW_ET,
    OPEN_SPREAD_WINDOW_ET,
    TAIL_WINDOW_ET,
    format_utc8,
    is_half_day,
    is_us_dst,
    is_within,
    last_regular_session_before,
    post_close_scan_time,
    session_anchor_date,
    tail_confirm_window_for_date,
    tail_confirm_window_utc8_label,
    tail_core_time,
    to_et,
    utc8_window_label,
)


def _et(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=ET_TZ)


def test_to_et_naive_raises() -> None:
    with pytest.raises(ValueError):
        to_et(datetime(2026, 12, 1, 10, 0))


def test_to_et_converts_utc() -> None:
    dt = to_et(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc))
    assert dt.hour == 10


@pytest.mark.parametrize(
    ("now", "window", "expected"),
    [
        (_et(2026, 12, 1, 9, 59, 59), OPEN_SPREAD_WINDOW_ET, True),
        (_et(2026, 12, 1, 10, 0, 0), OPEN_SPREAD_WINDOW_ET, False),
        (_et(2026, 12, 1, 10, 0, 0), FIRST_ROUND_EXECUTION_WINDOW_ET, True),
        (_et(2026, 12, 1, 10, 14, 59), FIRST_ROUND_EXECUTION_WINDOW_ET, True),
        (_et(2026, 12, 1, 10, 15, 0), FIRST_ROUND_EXECUTION_WINDOW_ET, False),
        (_et(2026, 12, 1, 10, 0, 0), MOMENTUM_GAP_WINDOW_ET, False),
        (_et(2026, 12, 1, 10, 14, 59), MOMENTUM_GAP_WINDOW_ET, False),
        (_et(2026, 12, 1, 10, 15, 0), MOMENTUM_GAP_WINDOW_ET, True),
        (_et(2026, 12, 1, 11, 29, 59), MOMENTUM_GAP_WINDOW_ET, True),
        (_et(2026, 12, 1, 11, 30, 0), CONFIRMATION_WINDOW_ET, True),
        (_et(2026, 12, 1, 15, 20, 0), CONFIRMATION_WINDOW_ET, False),
        (_et(2026, 12, 1, 15, 20, 0), TAIL_WINDOW_ET, True),
        (_et(2026, 12, 1, 15, 40, 0), TAIL_WINDOW_ET, False),
    ],
)
def test_is_within_edges(now: datetime, window: EtWindow, expected: bool) -> None:
    assert is_within(now, window) is expected


@pytest.mark.parametrize(
    ("on_date", "expected"),
    [
        (date(2026, 12, 1), False),
        (date(2026, 7, 1), True),
        (date(2026, 3, 7), False),
        (date(2026, 3, 8), True),
    ],
)
def test_is_us_dst(on_date: date, expected: bool) -> None:
    assert is_us_dst(on_date) is expected


def test_utc8_label_winter() -> None:
    label = utc8_window_label(CONFIRMATION_WINDOW_ET, date(2026, 12, 1))
    assert label == "00:30–04:20 UTC+8（冬令）"
    assert utc8_window_label(OPEN_SPREAD_WINDOW_ET, date(2026, 12, 1)).startswith(
        "22:30"
    )


def test_utc8_label_summer() -> None:
    label = utc8_window_label(CONFIRMATION_WINDOW_ET, date(2026, 7, 1))
    assert label == "23:30–03:20 UTC+8（夏令）"
    assert utc8_window_label(OPEN_SPREAD_WINDOW_ET, date(2026, 7, 1)).startswith(
        "21:30"
    )


def test_first_round_window_edges_and_momentum_handoff() -> None:
    first, gap = FIRST_ROUND_EXECUTION_WINDOW_ET, MOMENTUM_GAP_WINDOW_ET
    assert is_within(_et(2026, 12, 1, 10, 0, 0), first)
    assert is_within(_et(2026, 12, 1, 10, 14, 59), first)
    assert not is_within(_et(2026, 12, 1, 10, 15, 0), first)
    assert not is_within(_et(2026, 12, 1, 10, 14, 59), gap)
    assert is_within(_et(2026, 12, 1, 10, 15, 0), gap)
    assert is_within(_et(2026, 12, 1, 11, 29, 59), gap)


def test_first_round_and_momentum_labels() -> None:
    winter, summer = date(2026, 12, 1), date(2026, 7, 1)
    first = FIRST_ROUND_EXECUTION_WINDOW_ET
    assert utc8_window_label(first, winter) == "23:00–23:15 UTC+8（冬令）"
    assert utc8_window_label(first, summer) == "22:00–22:15 UTC+8（夏令）"
    gap = MOMENTUM_GAP_WINDOW_ET
    assert utc8_window_label(gap, winter) == "23:15–00:30 UTC+8（冬令）"
    assert utc8_window_label(gap, summer) == "22:15–23:30 UTC+8（夏令）"


def test_format_utc8_naive_raises() -> None:
    with pytest.raises(ValueError):
        format_utc8(datetime(2026, 12, 1, 15, 0))


def test_format_utc8() -> None:
    dt = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    assert format_utc8(dt) == "2026-12-01 23:00 UTC+8"


def test_half_day_and_derived_times() -> None:
    assert is_half_day(time(13, 0)) is True
    assert is_half_day(time(16, 0)) is False
    assert is_half_day(None) is False
    assert tail_core_time(time(16, 0)) == time(15, 30)
    assert tail_core_time(time(13, 0)) == time(12, 30)
    assert post_close_scan_time(time(16, 0)) == time(16, 15)
    assert post_close_scan_time(time(13, 0)) == time(13, 15)
    assert tail_core_time(None) == time(15, 30)


def _weekday(d: date) -> bool:
    return d.weekday() < 5


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_et(2026, 12, 2, 10, 0), date(2026, 12, 2)),  # 週三盤中
        (_et(2026, 12, 2, 9, 29), date(2026, 12, 1)),  # 開盤前 → 前一交易日
        (_et(2026, 12, 5, 12, 0), date(2026, 12, 4)),  # 週六 → 週五
        (_et(2026, 12, 7, 9, 0), date(2026, 12, 4)),  # 週一開盤前 → 週五
    ],
)
def test_session_anchor_date(now: datetime, expected: date) -> None:
    assert session_anchor_date(now, _weekday) == expected


def test_session_anchor_date_no_trading_day() -> None:
    def _never(d: date) -> bool:
        return False

    with pytest.raises(ValueError):
        session_anchor_date(_et(2026, 12, 2, 10, 0), _never)


def test_tail_confirm_window_and_utc8_labels() -> None:
    full_start, full_end = tail_confirm_window_for_date(date(2026, 12, 3))
    assert full_start == _et(2026, 12, 3, 15, 20)
    assert full_end == _et(2026, 12, 3, 15, 40)

    half_start, half_end = tail_confirm_window_for_date(date(2026, 11, 27), time(13, 0))
    assert half_start == _et(2026, 11, 27, 12, 20)
    assert half_end == _et(2026, 11, 27, 12, 40)

    assert (
        tail_confirm_window_utc8_label(date(2026, 12, 3)) == "04:20–04:40 UTC+8（冬令）"
    )
    assert (
        tail_confirm_window_utc8_label(date(2026, 7, 2)) == "03:20–03:40 UTC+8（夏令）"
    )


def test_last_regular_session_before() -> None:
    # 週五 08:30 ET 非農（冬令 21:30 UTC+8）→ 前一個尾盤為週四 2026-12-03
    nfp_fri = _et(2026, 12, 4, 8, 30).astimezone(timezone.utc)
    assert last_regular_session_before(nfp_fri, _weekday) == date(2026, 12, 3)

    # 週三 14:00 ET 利率決策（冬令次日 03:00 UTC+8）→ 前一個尾盤為週二 2026-12-08
    fomc_wed = _et(2026, 12, 9, 14, 0).astimezone(timezone.utc)
    assert last_regular_session_before(fomc_wed, _weekday) == date(2026, 12, 8)

    # 週一 08:30 ET CPI → 跨週末回到週五 2026-12-04
    cpi_mon = _et(2026, 12, 7, 8, 30).astimezone(timezone.utc)
    assert last_regular_session_before(cpi_mon, _weekday) == date(2026, 12, 4)

    # naive datetime 拒絕；無交易日回傳 None
    with pytest.raises(ValueError):
        last_regular_session_before(datetime(2026, 12, 4, 13, 30), _weekday)
    assert last_regular_session_before(nfp_fri, lambda d: False) is None
