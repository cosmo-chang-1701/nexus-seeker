"""收盤體制非對稱遲滯狀態機測試。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

import pytest

from market_analysis.regime_allocation import RegimeClose, RegimeName
from market_analysis.regime_hysteresis import (
    RegimeStateSnapshot,
    replay_regime_state,
)

# 週一起連續交易日
DAYS = [date(2026, 11, 30) + timedelta(days=i) for i in range(5)]


def _is_trading_day(day: date) -> bool:
    return day.weekday() < 5


def _close(
    index: int,
    buffer: Optional[float],
    *,
    regime: Optional[RegimeName] = None,
    vts: Optional[float] = 0.9,
    hy: Optional[str] = "NORMAL",
) -> RegimeClose:
    if regime is None:
        regime = "A" if buffer is None or buffer >= 0 else "B"
    return RegimeClose(DAYS[index], regime, buffer, 15.0, vts, hy)


def _replay(
    *closes: RegimeClose,
    latest: Optional[date] = None,
    intraday_c: tuple[date, ...] = (),
) -> RegimeStateSnapshot:
    return replay_regime_state(
        closes,
        latest_expected=latest or closes[-1].trade_date,
        is_trading_day=_is_trading_day,
        intraday_c_dates=intraday_c,
    )


def test_single_micro_break_is_alert_then_downgrade() -> None:
    first = _replay(_close(0, 1.0), _close(1, -0.20))
    assert (first.regime, first.phase, first.below_flip_streak) == ("A", "AB_ALERT", 1)
    assert first.status == "FRESH"
    second = _replay(_close(0, 1.0), _close(1, -0.20), _close(2, -0.20))
    assert (second.regime, second.phase, second.below_flip_streak) == ("B", "B", 2)
    assert (second.prev_regime, second.since, second.as_of) == ("A", DAYS[2], DAYS[2])


@pytest.mark.parametrize(
    "buffer,regime,phase", [(0.30, "B", "B_HOLD"), (0.55, "A", "A")]
)
def test_reentry_from_b(buffer: float, regime: str, phase: str) -> None:
    state = _replay(_close(0, -0.6), _close(1, buffer))
    assert (state.regime, state.phase) == (regime, phase)


@pytest.mark.parametrize(
    "prev_buffer,buffer,vts,hy,regime,phase",
    [
        (1.0, -0.10, 1.05, "NORMAL", "B", "B"),
        (1.0, -0.10, 0.90, "CAUTION", "B", "B"),
        (1.0, -0.10, 0.90, "NORMAL", "A", "AB_ALERT"),
        (1.0, -0.35, 0.90, "NORMAL", "A", "AB_ALERT"),
        (1.0, -0.3501, 0.90, "NORMAL", "B", "B"),
        (1.0, -0.10, 1.00, "NORMAL", "A", "AB_ALERT"),
        (1.0, -0.10, None, "NORMAL", "B", "B"),
        (1.0, -0.10, float("nan"), "NORMAL", "B", "B"),
        (1.0, -0.10, 0.90, None, "B", "B"),
        (1.0, 0.00, 0.90, "NORMAL", "A", "A_HALF"),
        (1.0, 0.25, 0.90, "NORMAL", "A", "A_HALF"),
        (1.0, 0.4999, 0.90, "NORMAL", "A", "A_HALF"),
        (1.0, 0.50, 0.90, "NORMAL", "A", "A"),
        (-1.0, 0.00, 0.90, "NORMAL", "B", "B_HOLD"),
        (-1.0, 0.4999, 0.90, "NORMAL", "B", "B_HOLD"),
        (-1.0, 0.50, 0.90, "NORMAL", "A", "A"),
    ],
)
def test_transition_table(
    prev_buffer: float,
    buffer: float,
    vts: Optional[float],
    hy: Optional[str],
    regime: str,
    phase: str,
) -> None:
    state = _replay(_close(0, prev_buffer), _close(1, buffer, vts=vts, hy=hy))
    assert (state.regime, state.phase) == (regime, phase)


@pytest.mark.parametrize(
    "recorded,buffer,regime,phase",
    [
        ("A", 0.25, "A", "A_HALF"),
        ("A", -0.20, "A", "AB_ALERT"),
        ("B", 0.25, "B", "B_HOLD"),
        ("B", -0.20, "B", "B"),
        ("B", 0.50, "A", "A"),
    ],
)
def test_first_row_uses_recorded_regime(
    recorded: RegimeName, buffer: float, regime: str, phase: str
) -> None:
    state = _replay(_close(0, buffer, regime=recorded))
    assert (state.regime, state.phase, state.prev_regime) == (regime, phase, None)


@pytest.mark.parametrize("gap", ["missing_row", "unknown_row", "missing_buffer"])
def test_gap_day_does_not_reset_streak(gap: str) -> None:
    rows = [_close(0, 1.0), _close(1, -0.20)]
    if gap == "unknown_row":
        rows.append(_close(2, 2.0, regime="UNKNOWN"))
    elif gap == "missing_buffer":
        rows.append(_close(2, None))
    rows.append(_close(3, -0.20))
    state = _replay(*rows)
    assert (state.regime, state.below_flip_streak) == ("B", 2)


def test_non_negative_close_resets_streak() -> None:
    state = _replay(_close(0, 1.0), _close(1, -0.2), _close(2, 0.6), _close(3, -0.2))
    assert (state.phase, state.below_flip_streak) == ("AB_ALERT", 1)


def test_c_row_takes_effect_same_day_and_needs_reentry() -> None:
    state = _replay(_close(0, 1.0), _close(1, -2.0, regime="C"))
    assert (state.regime, state.phase, state.since) == ("C", "C", DAYS[1])
    after = _replay(_close(0, 1.0), _close(1, -2.0, regime="C"), _close(2, 0.3))
    assert (after.regime, after.phase, after.prev_regime) == ("B", "B_HOLD", "C")


def test_intraday_c_current_and_past_day() -> None:
    current = _replay(_close(0, 1.0), intraday_c=(DAYS[1],))
    assert (current.status, current.regime, current.since) == ("FRESH", "C", DAYS[1])
    past = _replay(_close(0, 1.0), _close(1, 0.3), intraday_c=(DAYS[1],))
    assert (past.regime, past.phase) == ("C", "C")
    # 週末的盤中 C 日期忽略
    weekend = _replay(_close(0, 1.0), intraday_c=(date(2026, 12, 5),))
    assert weekend.regime == "A"


def test_statuses() -> None:
    empty = replay_regime_state(
        [], latest_expected=DAYS[0], is_trading_day=_is_trading_day
    )
    assert (empty.status, empty.regime) == ("EMPTY", None)
    stale = _replay(_close(0, 1.0), latest=DAYS[1])
    assert (stale.status, stale.regime, stale.as_of) == ("STALE", "A", DAYS[0])
    unknown_latest = _replay(_close(0, 1.0), _close(1, None, regime="UNKNOWN"))
    assert (unknown_latest.status, unknown_latest.regime) == ("STALE", "A")
    only_unknown = _replay(_close(0, None, regime="UNKNOWN"))
    assert (only_unknown.status, only_unknown.regime) == ("STALE", None)
    duplicate = _replay(_close(0, 1.0), _close(0, 1.0))
    assert (duplicate.status, duplicate.regime) == ("UNREADABLE", None)
