"""事件迴圈延遲監看：週期 sleep 的實際耗時超出預期即代表迴圈被阻塞。"""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Optional

logger = logging.getLogger(__name__)

# PRE_CALIBRATION：尚無實測樣本，門檻待觀察後校準。
LOOP_LAG_SAMPLE_SECONDS = 1.0
LOOP_LAG_WARN_SECONDS = 1.5
LOOP_LAG_LOG_INTERVAL_SECONDS = 60.0


class LagTracker:
    """累積超過門檻的最大延遲，並限制 WARNING 頻率。"""

    def __init__(
        self,
        warn_seconds: float = LOOP_LAG_WARN_SECONDS,
        log_interval_seconds: float = LOOP_LAG_LOG_INTERVAL_SECONDS,
    ) -> None:
        self._warn = warn_seconds
        self._interval = log_interval_seconds
        self._max_lag = 0.0
        self._count = 0
        self._last_log: Optional[float] = None

    def observe(self, lag_s: float, now_s: float) -> Optional[str]:
        if isinstance(lag_s, bool) or isinstance(now_s, bool):
            return None
        if not math.isfinite(lag_s) or not math.isfinite(now_s):
            return None
        if lag_s > self._warn:
            self._count += 1
            self._max_lag = max(self._max_lag, lag_s)
        if self._count == 0:
            return None
        if self._last_log is not None and now_s - self._last_log < self._interval:
            return None
        msg = (
            f"⚠️ 事件迴圈延遲偏高：累計 {self._count} 次超過 "
            f"{self._warn:.1f} 秒，最大延遲 {self._max_lag:.2f} 秒"
        )
        self._last_log = now_s
        self._max_lag = 0.0
        self._count = 0
        return msg


async def run_loop_lag_monitor(
    is_closed: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    tracker = LagTracker()
    while not is_closed():
        start = clock()
        await sleep(LOOP_LAG_SAMPLE_SECONDS)
        end = clock()
        lag = (end - start) - LOOP_LAG_SAMPLE_SECONDS
        msg = tracker.observe(max(lag, 0.0), end)
        if msg:
            logger.warning(msg)
