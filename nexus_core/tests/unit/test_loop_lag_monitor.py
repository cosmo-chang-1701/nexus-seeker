"""LagTracker 與 run_loop_lag_monitor：全部用注入時鐘，不做真實 sleep。"""

import logging
from typing import Optional

import pytest

from services.loop_lag_monitor import (
    LOOP_LAG_LOG_INTERVAL_SECONDS,
    LOOP_LAG_SAMPLE_SECONDS,
    LOOP_LAG_WARN_SECONDS,
    LagTracker,
    run_loop_lag_monitor,
)


def test_below_threshold_returns_none() -> None:
    t = LagTracker()
    assert t.observe(LOOP_LAG_WARN_SECONDS, 1000.0) is None
    assert t.observe(0.0, 2000.0) is None


def test_over_threshold_logs_once_per_interval_with_max() -> None:
    t = LagTracker()
    first = t.observe(2.0, 1000.0)
    assert first is not None and "2.00" in first
    assert t.observe(3.0, 1010.0) is None
    assert t.observe(2.5, 1000.0 + LOOP_LAG_LOG_INTERVAL_SECONDS - 1) is None
    second = t.observe(1.6, 1000.0 + LOOP_LAG_LOG_INTERVAL_SECONDS)
    assert second is not None and "3.00" in second
    assert t.observe(0.1, 5000.0) is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_ignored(bad: float) -> None:
    t = LagTracker()
    assert t.observe(bad, 1000.0) is None
    assert t.observe(2.0, bad) is None
    assert t.observe(0.1, 1000.0) is None


@pytest.mark.asyncio
async def test_run_loop_lag_monitor_warns_on_lag(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [0.0]
    calls = [0]
    closed = [False]
    jumps = [LOOP_LAG_SAMPLE_SECONDS + 3.0]

    def clock() -> float:
        return now[0]

    async def fake_sleep(sec: float) -> None:
        calls[0] += 1
        now[0] += jumps.pop(0) if jumps else sec
        if calls[0] >= 2:
            closed[0] = True

    def is_closed() -> bool:
        return closed[0]

    with caplog.at_level(logging.WARNING, logger="services.loop_lag_monitor"):
        await run_loop_lag_monitor(is_closed, clock=clock, sleep=fake_sleep)
    msgs: list[Optional[str]] = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "3.00" in (msgs[0] or "")
