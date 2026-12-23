"""推播引擎 tick 對齊與自選輪轉節奏：對齊時刻、到期容差、Skew 節流與啟動補跑。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from discord.ext import tasks

from cogs.trading import push_engine_cc_sell as cc
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE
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


def _clock(now: datetime) -> MagicMock:
    clock = MagicMock()
    clock.now.return_value = now
    return clock


async def _startup_tick_arg(started: datetime) -> datetime:
    cog = MagicMock()
    cog.bot.wait_until_ready = AsyncMock()
    cog.run_tick = AsyncMock()
    with patch.object(mod, "datetime", _clock(started)):
        await mod.PushEngineDryRunCog.before_push_engine_task(cog)
    cog.run_tick.assert_awaited_once()
    passed: datetime = cog.run_tick.await_args.args[0]
    return passed


def _bare_cog(leader: bool = True) -> mod.PushEngineDryRunCog:
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot._is_leader_instance = leader
    with patch.object(tasks.Loop, "start"):
        return mod.PushEngineDryRunCog(bot)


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
    """格點只用於節流：啟動補跑傳實際時間。"""
    assert mod._snap_to_tick_grid(started) == snapped
    assert await _startup_tick_arg(started) == started


async def test_startup_catchup_uses_real_clock() -> None:
    late = NOW.replace(hour=16, minute=1, second=0)
    assert await _startup_tick_arg(late) == late


async def test_catchup_right_after_open_keeps_grid_clock() -> None:
    opened = NOW.replace(hour=9, minute=31, second=0)
    assert await _startup_tick_arg(opened) == NOW.replace(hour=9, minute=27)
    on_grid = NOW.replace(hour=9, minute=32, second=30)
    assert await _startup_tick_arg(on_grid) == on_grid


async def test_promotion_catchup_uses_real_clock() -> None:
    late = NOW.replace(hour=16, minute=1, second=0)
    cog = _bare_cog()
    run_tick = AsyncMock()
    with (
        patch.object(cog, "run_tick", run_tick),
        patch.object(mod, "datetime", _clock(late)),
    ):
        await cog._leader_promotion_catchup()
    run_tick.assert_awaited_once_with(late)


@pytest.mark.parametrize("throttle", ["ch1", "ch2", "skew", "cc_sell"])
async def test_off_grid_tick_stamps_throttle_on_grid(throttle: str) -> None:
    """11:34:50 評估過的標的，在 11:47:30 的 tick 即到期（skew 30 分、CC 依其間隔）。"""
    off_grid = NOW.replace(minute=34, second=50)
    grid = NOW.replace(minute=32, second=30)
    session = mod.SessionContext(True, time(9, 30), time(16, 0))
    tick = mod._Tick(now_et=off_grid, trade_date=off_grid.date(), session=session)
    assert tick.grid_et == grid
    host = MagicMock()
    phases = ch1.Ch1DryRunPhases(host)

    if throttle in ("ch1", "ch2"):
        interval = ch1.CH1_EVAL_INTERVAL if throttle == "ch1" else ch1.CH2_EVAL_INTERVAL
        select = (
            phases._select_symbols if throttle == "ch1" else phases._select_ch2_symbols
        )
        stamps = phases._last_eval if throttle == "ch1" else phases._last_eval_ch2
        host._in_regular_session.return_value = True
        host._hy_oas_state = AsyncMock(return_value=INITIAL_HY_OAS_STATE)
        if throttle == "ch2":
            tick.now_et = off_grid.replace(hour=15)
        tick.regime_decision = MagicMock(
            allow_channel1=True, allow_channel2=True, regime="A"
        )
        with (
            patch.object(ch1, "get_all_watchlist", return_value=[(1, "AAA", 0)]),
            patch.object(ch1, "filter_scanner_users", new=AsyncMock(return_value=[1])),
            patch.object(phases, "_load_snapshot", new=AsyncMock(return_value=None)),
        ):
            await phases.phase_ch1(tick)
        assert stamps["AAA"] == tick.grid_et
        next_due = tick.grid_et + interval
        assert select(["AAA"], next_due) == ["AAA"]
    elif throttle == "skew":
        load = AsyncMock(
            return_value=snapshot(
                "AAA", off_grid, skew_percentile=50.0, skew_percentile_source="test"
            )
        )
        with patch.object(ch1, "load_ch1_market_snapshot", new=load):
            await phases._load_snapshot(tick, "AAA")
        assert phases._skew_cache["AAA"][0] == grid
        assert load.await_args is not None
        assert load.await_args.args[1] == off_grid
        assert phases._recent_skew("AAA", grid + ch1.SKEW_REFRESH_INTERVAL) is None
    else:
        host._last_price = AsyncMock(return_value=None)
        host._symbol_call_wall = AsyncMock(return_value=None)
        phase = cc.CcSellPhase(host)
        position = MagicMock(symbol="AAA")
        key = f"{tick.date_text}:1:AAA"
        await phase._run_symbol(tick, 1, position, 100.0, None, 0, 0)
        assert phase._last_eval[key] == grid
        later = grid + cc.CC_SELL_EVAL_INTERVAL
        next_tick = mod._Tick(now_et=later, trade_date=later.date(), session=session)
        await phase._run_symbol(next_tick, 1, position, 100.0, None, 0, 0)
        assert phase._last_eval[key] == later


async def test_run_tick_marks_leader_tick_seen() -> None:
    cog = _bare_cog()
    with (
        patch.object(mod, "is_memory_safe", return_value=True),
        patch.object(cog, "_load_session", new=AsyncMock(return_value=None)),
    ):
        assert cog._leader_tick_seen is False
        await cog.run_tick(NOW)
    assert cog._leader_tick_seen is True


async def test_run_tick_serialised_by_lock() -> None:
    cog = _bare_cog()
    active = 0
    peak = 0

    async def _load(day: date) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    with (
        patch.object(mod, "is_memory_safe", return_value=True),
        patch.object(cog, "_load_session", side_effect=_load) as load,
    ):
        await asyncio.gather(cog.run_tick(NOW), cog.run_tick(NOW))
    assert load.call_count == 2
    assert peak == 1


async def test_run_tick_rechecks_leader_after_lock() -> None:
    cog = _bare_cog()
    load = AsyncMock(return_value=None)
    with (
        patch.object(mod, "is_memory_safe", return_value=True),
        patch.object(cog, "_load_session", new=load),
    ):
        async with cog._tick_lock:
            waiting = asyncio.create_task(cog.run_tick(NOW))
            await asyncio.sleep(0)
            cog.bot._is_leader_instance = False
        await waiting
    load.assert_not_awaited()
    assert cog._leader_tick_seen is False


async def test_cog_unload_cancels_leader_watcher() -> None:
    cog = _bare_cog(leader=False)
    with patch.object(mod, "LEADER_CATCHUP_POLL_SECONDS", 0.01):
        cog._start_leader_catchup_watch()
        watcher = cog._leader_catchup_task
        assert watcher is not None
        await asyncio.sleep(0)
        await cog.cog_unload()
        with pytest.raises(asyncio.CancelledError):
            await watcher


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
