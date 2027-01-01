"""收盤體制狀態的讀取與盤中套用（唯讀；不寫入任何狀態）。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime
from functools import lru_cache
from typing import Optional

import market_time
from database.core_rotation_state import load_regime_intraday_c
from database.regime_close_daily import load_regime_closes
from market_analysis.push_engine.regime_overlay import apply_regime_state
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.regime_hysteresis import (
    RegimeStateSnapshot,
    replay_regime_state,
    unreadable_state,
)

logger = logging.getLogger(__name__)

_CLOSES_LIMIT = 120
_CACHE_TTL_SECONDS = 60.0
# latest_expected -> (讀取時的 monotonic 秒, 狀態)
_cache: dict[date, tuple[float, RegimeStateSnapshot]] = {}


def clear_regime_state_cache() -> None:
    _cache.clear()


def _load_state_sync(latest_expected: date) -> RegimeStateSnapshot:
    closes = load_regime_closes(until=latest_expected, limit=_CLOSES_LIMIT)
    since = closes[0].trade_date if closes else latest_expected
    return replay_regime_state(
        closes,
        latest_expected=latest_expected,
        is_trading_day=lru_cache(maxsize=None)(market_time.is_nyse_trading_day),
        intraday_c_dates=load_regime_intraday_c(since=since),
    )


async def load_regime_state(now: Optional[datetime] = None) -> RegimeStateSnapshot:
    """讀取並重播收盤體制狀態；任何失敗回傳 UNREADABLE。naive `now` 視為美東時間。

    僅快取 FRESH 結果，收盤紀錄寫入後下一次讀取即可見。
    """
    try:
        latest_expected = date.fromisoformat(
            market_time.get_last_completed_trading_date(now)
        )
        cached = _cache.get(latest_expected)
        if cached is not None and time.monotonic() - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        state = await asyncio.to_thread(_load_state_sync, latest_expected)
    except Exception as e:
        logger.warning(f"[RegimeState] 體制收盤紀錄讀取失敗: {e}")
        return unreadable_state("體制收盤紀錄讀取失敗")
    _cache.clear()
    if state.status == "FRESH":
        _cache[latest_expected] = (time.monotonic(), state)
    return state


async def apply_live_regime_state(
    decision: RegimeDecision,
    *,
    vts_ratio: Optional[float],
    now: Optional[datetime] = None,
) -> RegimeDecision:
    """以目前的收盤體制狀態收緊盤中路由結果。"""
    return apply_regime_state(
        decision, await load_regime_state(now), vts_ratio=vts_ratio
    )
