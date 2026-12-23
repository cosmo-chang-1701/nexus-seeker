"""推播引擎 tick 對齊與自選輪轉節奏：對齊時刻、到期容差、Skew 節流與啟動補跑。"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from discord.ext import tasks

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import MomentumSnapshot
from tests.unit.test_push_engine_dry_run_ch1 import snapshot

NOW = datetime(2026, 12, 2, 11, 32, 30, tzinfo=ET_TZ)


def _phases() -> ch1.Ch1DryRunPhases:
    return ch1.Ch1DryRunPhases(MagicMock())


def _ticks(*offsets_ms: int) -> list[datetime]:
    return [
        NOW + timedelta(minutes=5 * i, milliseconds=ms)
        for i, ms in enumerate(offsets_ms)
    ]


def test_tick_times_are_five_minute_grid_150s_after_bar_close() -> None:
    times = mod.PUSH_ENGINE_TICK_TIMES
    assert len(times) == 288
    assert len({(t.hour, t.minute, t.second) for t in times}) == 288
    for t in times:
        assert t.minute % 5 == 2
        assert t.second == 30
        assert t.tzinfo == ET_TZ


def test_ch1_due_check_tolerates_tick_jitter() -> None:
    phases = _phases()
    assert phases._select_symbols(["AAA"], NOW) == ["AAA"]
    assert phases._select_symbols(["AAA"], NOW + timedelta(minutes=10)) == []
    early = NOW + timedelta(minutes=15, seconds=-0.5)
    assert phases._select_symbols(["AAA"], early) == ["AAA"]


def test_ch1_33_symbols_each_selected_once_per_15_minutes() -> None:
    phases = _phases()
    symbols = [f"S{i:02d}" for i in range(33)]
    first, second, third, fourth = _ticks(40, 12, 3, 1)
    batches = [phases._select_symbols(symbols, t) for t in (first, second, third)]
    assert [len(b) for b in batches] == [12, 12, 9]
    assert sorted(s for b in batches for s in b) == symbols
    assert phases._select_symbols(symbols, fourth) == batches[0]


def test_ch1_full_preflip_pool_rotation_within_20_minutes() -> None:
    phases = _phases()
    pool = ["P0", "P1", "P2"]
    others = [f"N{i:02d}" for i in range(30)]
    for symbol in pool:
        phases._track_preflip(
            NOW.date(),
            symbol,
            snapshot(
                symbol,
                NOW,
                spot=100.0,
                stock_gamma_flip=101.2,
                momentum=MomentumSnapshot(d=25.0),
            ),
            drop=True,
        )
    seen: set[str] = set()
    for tick in _ticks(40, 12, 3, 1):
        selected = phases._select_symbols(sorted(pool + others), tick)
        assert set(pool) <= set(selected)
        seen.update(selected)
    assert set(others) <= seen


def test_ch2_due_check_tolerates_tick_jitter() -> None:
    phases = _phases()
    assert phases._select_ch2_symbols(["AAA"], NOW) == ["AAA"]
    assert phases._select_ch2_symbols(["AAA"], NOW + timedelta(minutes=5)) == []
    early = NOW + timedelta(minutes=10, seconds=-0.5)
    assert phases._select_ch2_symbols(["AAA"], early) == ["AAA"]


def test_skew_refresh_interval_decoupled_from_eval_interval() -> None:
    assert ch1.CH1_EVAL_INTERVAL < ch1.SKEW_REFRESH_INTERVAL == timedelta(minutes=30)
    phases = _phases()
    entry = (NOW, 50.0, "test")
    phases._skew_cache["AAA"] = entry
    assert phases._recent_skew("AAA", NOW + timedelta(minutes=15)) == entry
    early = NOW + timedelta(minutes=30, seconds=-0.5)
    assert phases._recent_skew("AAA", early) is None
    assert phases._recent_skew("AAA", NOW + timedelta(days=1)) is None


async def test_startup_runs_one_tick_before_first_scheduled_time() -> None:
    cog = MagicMock()
    cog.bot.wait_until_ready = AsyncMock()
    cog.run_tick = AsyncMock()
    before = mod.PushEngineDryRunCog.before_push_engine_task
    await before(cog)
    cog.run_tick.assert_awaited_once()

    cog.run_tick = AsyncMock(side_effect=RuntimeError("boom"))
    await before(cog)
    cog.run_tick.assert_awaited_once()


def test_unrelated_throttle_constants_unchanged() -> None:
    assert ch1.CH2_EVAL_INTERVAL == timedelta(minutes=10)
    assert ch1.CH2_MAX_SYMBOLS_PER_TICK == 12
    assert ch1.PREFLIP_MAX_SYMBOLS_PER_TICK == 3
    assert ch1.CH1_SNAPSHOT_TIMEOUT_SECONDS == 30.0
    assert ch1.OPEX_REEVAL_MAX_PER_TICK == 6


@pytest.mark.parametrize(
    "started,snapped",
    [
        (NOW, NOW),
        (NOW + timedelta(seconds=1, microseconds=5), NOW),
        (NOW - timedelta(microseconds=1), NOW - timedelta(minutes=5)),
        (NOW + timedelta(minutes=4, seconds=59), NOW),
        (NOW.replace(hour=11, minute=0, second=0), NOW.replace(hour=10, minute=57)),
    ],
)
async def test_off_grid_startup_snaps_to_tick_grid(
    started: datetime, snapped: datetime
) -> None:
    assert mod._snap_to_tick_grid(started) == snapped

    cog = MagicMock()
    cog.bot.wait_until_ready = AsyncMock()
    cog.run_tick = AsyncMock()
    clock = MagicMock()
    clock.now.return_value = started
    with patch.object(mod, "datetime", clock):
        await mod.PushEngineDryRunCog.before_push_engine_task(cog)
    cog.run_tick.assert_awaited_once_with(snapped)


@pytest.mark.parametrize("scheduled_tick_first", [False, True])
async def test_leader_promotion_runs_exactly_one_catchup(
    scheduled_tick_first: bool,
) -> None:
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot._is_leader_instance = False
    with patch.object(tasks.Loop, "start"):
        cog = mod.PushEngineDryRunCog(bot)
    run_tick = AsyncMock()
    with (
        patch.object(cog, "run_tick", run_tick),
        patch.object(mod, "LEADER_CATCHUP_POLL_SECONDS", 0.0),
    ):
        # before_loop 立即返回（不等待晉升），重複啟動監看不會多開任務
        await cog.before_push_engine_task()
        watcher = cog._leader_catchup_task
        assert watcher is not None
        cog._start_leader_catchup_watch()
        assert cog._leader_catchup_task is watcher
        run_tick.assert_not_awaited()

        bot._is_leader_instance = True
        cog._leader_tick_seen = scheduled_tick_first
        await watcher

    assert run_tick.await_count == (0 if scheduled_tick_first else 1)
