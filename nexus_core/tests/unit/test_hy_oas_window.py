"""HY OAS 近 5 個觀測日高點視窗純函式測試。"""

from datetime import date, timedelta
from typing import Optional

import pytest

from market_analysis.hy_oas_window import (
    HyOasWindow,
    build_hy_oas_window,
    hy_oas_not_making_5d_high,
)
from market_analysis.macro_signals import Observation

AS_OF = date(2026, 12, 18)
LAST = date(2026, 12, 17)


def _obs(d: date, v: float, available: Optional[date] = None) -> Observation:
    return Observation(d, v, available if available is not None else d)


def _series(*values: float, last: date = LAST) -> list[Observation]:
    """連續日曆日的觀測，最後一筆落在 `last`。"""
    n = len(values)
    return [_obs(last - timedelta(days=n - 1 - i), v) for i, v in enumerate(values)]


def _window(observations: list[Observation]) -> HyOasWindow:
    window = build_hy_oas_window(observations, AS_OF)
    assert window is not None
    return window


def test_equal_to_prior_high_is_not_new_high() -> None:
    window = _window(_series(3.0, 3.5, 3.1, 3.2, 3.3, 3.5))
    assert window.high_5d_bps == pytest.approx(350.0)
    assert window.obs_date == LAST
    assert window.lag_calendar_days == 1
    assert hy_oas_not_making_5d_high(window) is True


def test_tenth_bp_above_prior_high_is_new_high() -> None:
    window = _window(_series(3.0, 3.5, 3.1, 3.2, 3.3, 3.501))
    assert window.today_bps == pytest.approx(350.1)
    assert hy_oas_not_making_5d_high(window) is False


@pytest.mark.parametrize("excess,expected", [(5e-7, True), (1e-5, False)])
def test_float_tolerance(excess: float, expected: bool) -> None:
    window = HyOasWindow(350.0 + excess, LAST, (350.0,) * 5, 350.0, 1)
    assert hy_oas_not_making_5d_high(window) is expected


def test_only_last_five_prior_observations_count() -> None:
    window = _window(_series(9.0, 3.0, 3.1, 3.2, 3.3, 3.4, 3.5))
    assert window.prior_bps == pytest.approx((300.0, 310.0, 320.0, 330.0, 340.0))
    assert hy_oas_not_making_5d_high(window) is False


def test_four_days_of_history_is_insufficient() -> None:
    window = build_hy_oas_window(_series(3.5, 3.1, 3.2, 3.3, 3.0), AS_OF)
    assert window is None
    assert hy_oas_not_making_5d_high(window) is False


def test_duplicate_obs_date_does_not_take_a_slot() -> None:
    observations = _series(3.5, 3.1, 3.2, 3.3, 3.0)
    observations.append(_obs(LAST - timedelta(days=1), 3.3))
    assert build_hy_oas_window(observations, AS_OF) is None


def test_duplicate_obs_date_prefers_latest_available_then_larger() -> None:
    observations = _series(3.0, 3.1, 3.2, 3.3, 3.4, 3.0)
    observations.append(_obs(LAST, 3.6, LAST - timedelta(days=1)))
    assert _window(observations).today_bps == pytest.approx(300.0)
    observations.append(_obs(LAST, 3.7))
    assert _window(observations).today_bps == pytest.approx(370.0)
    observations.append(_obs(LAST, 3.2))
    assert _window(observations).today_bps == pytest.approx(370.0)


def test_not_yet_available_observation_is_ignored() -> None:
    observations = _series(3.5, 3.1, 3.2, 3.3, 3.4, 3.0)
    observations.append(_obs(AS_OF, 9.0, AS_OF + timedelta(days=1)))
    window = _window(observations)
    assert window.obs_date == LAST
    assert hy_oas_not_making_5d_high(window) is True


def test_future_obs_date_is_ignored() -> None:
    observations = _series(3.5, 3.1, 3.2, 3.3, 3.4, 3.0)
    observations.append(_obs(AS_OF + timedelta(days=1), 9.0, AS_OF))
    assert _window(observations).obs_date == LAST


@pytest.mark.parametrize("age,expected", [(5, True), (6, False)])
def test_stale_after_five_calendar_days(age: int, expected: bool) -> None:
    observations = _series(
        3.5, 3.1, 3.2, 3.3, 3.4, 3.0, last=AS_OF - timedelta(days=age)
    )
    window = build_hy_oas_window(observations, AS_OF)
    assert hy_oas_not_making_5d_high(window) is expected


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True])
@pytest.mark.parametrize("position", [0, 5])
def test_non_finite_observation_does_not_change_result(
    bad: float, position: int
) -> None:
    observations = _series(3.5, 3.1, 3.2, 3.3, 3.4, 3.0)
    observations.insert(position, _obs(AS_OF, bad))
    assert _window(observations) == _window(_series(3.5, 3.1, 3.2, 3.3, 3.4, 3.0))


@pytest.mark.parametrize(
    "today,high", [(float("nan"), 350.0), (300.0, float("nan")), (300.0, float("inf"))]
)
def test_non_finite_window_is_false(today: float, high: float) -> None:
    window = HyOasWindow(today, LAST, (high,) * 5, high, 1)
    assert hy_oas_not_making_5d_high(window) is False
