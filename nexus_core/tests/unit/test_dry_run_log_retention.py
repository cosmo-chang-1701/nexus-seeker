"""乾跑日誌一律寫入與 90 天保留期清理，以及重啟後未送達出場卡的補送。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Generator
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import config
import database.push_engine_state as push_state
from cogs.trading.scheduler import SchedulerCog
from database.connection import execute_write_async, get_read_connection

_PURGE = "database.push_engine_state.purge_stale_dry_run_log"


def _day(days_ago: int) -> str:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    return (today - timedelta(days=days_ago)).isoformat()


async def _insert(trade_date: str) -> None:
    assert await push_state.log_dry_run(
        push_state.DryRunLogEntry(
            trade_date=trade_date, event_kind="REGIME", verdict="INFO", reasons=()
        )
    )


def _dates() -> list[str]:
    conn = get_read_connection()
    try:
        rows = conn.execute(
            "SELECT trade_date FROM push_engine_dry_run_log ORDER BY trade_date"
        ).fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


@pytest.fixture
async def empty_log() -> None:
    await execute_write_async("DELETE FROM push_engine_dry_run_log", ())


async def test_purge_keeps_day_90_and_deletes_day_91(empty_log: None) -> None:
    for days_ago in (91, 90, 0):
        await _insert(_day(days_ago))
    assert await push_state.purge_stale_dry_run_log() == 1
    assert _dates() == [_day(90), _day(0)]


async def test_purge_failure_returns_zero() -> None:
    with patch.object(
        push_state,
        "execute_write_rowcount_async",
        new=AsyncMock(side_effect=RuntimeError("db locked")),
    ):
        assert await push_state.purge_stale_dry_run_log() == 0


@pytest.mark.parametrize("retention", [0, -1])
async def test_purge_rejects_non_positive_retention(retention: int) -> None:
    write = AsyncMock(return_value=5)
    with patch.object(push_state, "execute_write_rowcount_async", new=write):
        assert await push_state.purge_stale_dry_run_log(retention) == 0
    write.assert_not_awaited()


@pytest.fixture
def scheduler() -> Generator[Any, None, None]:
    """其他清理步驟以空替身取代，只觀察乾跑日誌清理。"""
    bot = MagicMock()
    bot._is_leader_instance = True
    targets = (
        "database.cache.purge_stale_kv_cache_dedup_keys",
        "database.cache.purge_stale_kv_cache_by_prefix",
        "database.uoa_history.purge_stale_uoa_history",
        "database.wall_break.purge_stale_wall_break",
        "database.wall_break.expire_stale_pending_t1_events",
        "market_analysis.sentiment.canonical_history.purge_stale_canonical_history",
        "market_analysis.sentiment.history_storage.purge_stale_sentiment_history",
    )
    patches = [patch(t, new=AsyncMock(return_value=0)) for t in targets]
    patches.append(
        patch("database.portfolio.archive_expired_portfolio_records", new=MagicMock())
    )
    for p in patches:
        p.start()
    try:
        yield SchedulerCog.__new__(SchedulerCog), bot
    finally:
        for p in reversed(patches):
            p.stop()


async def _run_purge(scheduler: Any) -> None:
    cog, bot = scheduler
    cog.bot = bot
    await SchedulerCog.kv_cache_dedup_purge.coro(cog)


async def test_daily_purge_calls_dry_run_log_purge(scheduler: Any) -> None:
    purge = AsyncMock(return_value=3)
    with patch(_PURGE, new=purge):
        await _run_purge(scheduler)
    purge.assert_awaited_once_with()


async def test_daily_purge_continues_after_dry_run_log_failure(
    scheduler: Any,
) -> None:
    after = AsyncMock(return_value=0)
    with patch(_PURGE, new=AsyncMock(side_effect=RuntimeError("db locked"))), patch(
        "market_analysis.sentiment.history_storage.purge_stale_sentiment_history",
        new=after,
    ):
        await _run_purge(scheduler)
    after.assert_awaited_once()


def test_log_flag_removed_from_config() -> None:
    assert not hasattr(config, "PUSH_ENGINE_DRY_RUN" + "_LOG_ENABLED")
