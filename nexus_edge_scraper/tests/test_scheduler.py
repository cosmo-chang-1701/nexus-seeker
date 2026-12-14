import asyncio
import os
import tempfile
from datetime import datetime
from typing import Any, Generator, cast

import pytest

import database
import pin_noise
import scheduler


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setattr(database, "DB_PATH", path)
    database.init_db()
    # _poll_cursor 是模組層級游標，跨測試共用同一個 process，測試間必須重置，
    # 避免前一個測試留下的游標位置讓本測試的批次輪替變得不可預期。
    monkeypatch.setattr(scheduler, "_poll_cursor", 0)
    monkeypatch.setattr(scheduler, "_priority_cursor", 0)
    monkeypatch.setattr(pin_noise, "_last_attempt_ts", {})
    monkeypatch.setattr(pin_noise, "_last_call_wall", {})
    monkeypatch.setattr(pin_noise, "_round_count", 0)
    monkeypatch.setattr(pin_noise, "_non_priority_used", 0)
    monkeypatch.setattr(pin_noise, "_pending_non_priority", 0)
    yield
    try:
        os.remove(path)
    except OSError:
        pass


class _FakeBrowser:
    async def close(self) -> None:
        pass


class _FakeChromium:
    async def launch(self, **kwargs: object) -> "_FakeBrowser":
        return _FakeBrowser()


class _FakePlaywright:
    chromium = _FakeChromium()


class _FakeAsyncPlaywrightCtx:
    async def __aenter__(self) -> "_FakePlaywright":
        return _FakePlaywright()

    async def __aexit__(self, *args: object) -> None:
        pass


@pytest.mark.asyncio
async def test_poll_once_writes_snapshots_for_tracked_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.upsert_tracked_symbols(["AAPL", "TSLA"])

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> dict[str, Any]:
        return {
            "expiry": "2026-09-18",
            "calls": [{"strike": 100.0}],
            "puts": [{"strike": 90.0}],
        }

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    # 分批輪詢：2 個標的、POLL_ROTATION_CYCLES=5 時每輪批次大小為 1，
    # 需呼叫兩次 poll_once() 讓 round-robin 游標輪過所有標的。
    await scheduler.poll_once()
    await scheduler.poll_once()

    for sym in ["AAPL", "TSLA"]:
        gex_row = database.get_gex_snapshot(sym)
        assert gex_row is not None
        assert gex_row["call_wall"] == 110.0

        chain_row = database.get_option_chain_snapshot(sym)
        assert chain_row is not None
        assert chain_row["expiry"] == "2026-09-18"
        assert chain_row["calls"] == [{"strike": 100.0}]


@pytest.mark.asyncio
async def test_poll_symbol_passes_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
            "expiry": "2026-11-20",
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)

    browser = cast(Any, _FakeBrowser())
    await scheduler._poll_symbol("AAPL", browser, asyncio.Semaphore(1))

    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["expiry"] == "2026-11-20"


@pytest.mark.asyncio
async def test_poll_once_is_noop_when_no_tracked_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = {"n": 0}

    def _fake_launch_tracker(*args: object, **kwargs: object) -> None:
        called["n"] += 1

    monkeypatch.setattr(scheduler, "async_playwright", lambda: _fake_launch_tracker())

    # 沒有任何 tracked symbol 時應直接 return，不觸發 Playwright。
    await scheduler.poll_once()
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_poll_once_continues_when_one_symbol_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.upsert_tracked_symbols(["BAD", "GOOD"])

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        if symbol == "BAD":
            raise RuntimeError("scrape failed")
        return {
            "spot": 1.0,
            "net_gex": 1.0,
            "call_wall": 1.0,
            "put_wall": 1.0,
            "gex_profile": {"0.9": 1.0, "1.0": 1.0, "1.1": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    # 分批輪詢：2 個標的、POLL_ROTATION_CYCLES=5 時每輪批次大小為 1，
    # 需呼叫兩次 poll_once() 讓 round-robin 游標輪過所有標的。
    await scheduler.poll_once()
    await scheduler.poll_once()

    assert database.get_gex_snapshot("BAD") is None
    good_row = database.get_gex_snapshot("GOOD")
    assert good_row is not None
    assert good_row["call_wall"] == 1.0


@pytest.mark.asyncio
async def test_poll_once_polls_priority_symbols_every_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持倉標的（priority）不受批次輪替影響，應該每一輪都被抓取；
    一般自選標的（non-priority）仍走原本的分批輪替。"""
    database.upsert_tracked_symbols(["AAPL", "TSLA", "MSFT"], priority_symbols=["NVDA"])

    polled: list[list[str]] = [[]]

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        polled[-1].append(symbol)
        return {
            "spot": 1.0,
            "net_gex": 1.0,
            "call_wall": 1.0,
            "put_wall": 1.0,
            "gex_profile": {},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    await scheduler.poll_once()
    polled.append([])
    await scheduler.poll_once()
    polled.append([])
    await scheduler.poll_once()

    # NVDA (priority) 出現在每一輪；一般自選標的的批次大小為 1
    # (ceil(3/6)=1)，同一輪不會全部一起出現。
    for round_symbols in polled[:3]:
        assert "NVDA" in round_symbols
        assert len(round_symbols) == 2  # NVDA + 該輪的一支 non-priority 標的


def test_prune_runs_after_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    database.upsert_tracked_symbols(["OLD"])
    conn = database._get_connection()
    try:
        conn.execute(
            "UPDATE tracked_symbols SET last_synced_at = datetime('now', '-72 hours') WHERE symbol = 'OLD'"
        )
        conn.commit()
    finally:
        conn.close()

    removed = database.prune_stale_symbols(48)
    assert removed == 1
    assert database.get_tracked_symbols() == []


def test_is_us_market_hours_weekday_during_session() -> None:
    from zoneinfo import ZoneInfo

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FixedDateTime":
            return cls(2026, 8, 19, 10, 30, tzinfo=ZoneInfo("America/New_York"))

    import scheduler as scheduler_module

    original = scheduler_module.datetime
    scheduler_module.datetime = _FixedDateTime  # type: ignore[misc]
    try:
        assert scheduler_module._is_us_market_hours() is True
    finally:
        scheduler_module.datetime = original  # type: ignore[misc]


def test_is_us_market_hours_weekend_is_false() -> None:
    from zoneinfo import ZoneInfo

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FixedDateTime":
            # 2026-08-22 is a Saturday
            return cls(2026, 8, 22, 10, 30, tzinfo=ZoneInfo("America/New_York"))

    import scheduler as scheduler_module

    original = scheduler_module.datetime
    scheduler_module.datetime = _FixedDateTime  # type: ignore[misc]
    try:
        assert scheduler_module._is_us_market_hours() is False
    finally:
        scheduler_module.datetime = original  # type: ignore[misc]


def test_start_and_stop_are_idempotent() -> None:
    import asyncio

    async def _run() -> None:
        scheduler.start()
        assert scheduler._task is not None
        scheduler.start()  # second call should be a no-op, not raise
        scheduler.stop()
        assert scheduler._task is None
        scheduler.stop()  # stopping twice should not raise

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_gex_history_prune_runs_at_most_once_per_et_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def _prune(retention_days: int = 180) -> int:
        calls.append(retention_days)
        return 0

    monkeypatch.setattr(database, "prune_gex_history", _prune)
    monkeypatch.setattr(scheduler, "_last_history_prune_date", None)
    await scheduler._maybe_prune_gex_history()
    await scheduler._maybe_prune_gex_history()
    assert len(calls) == 1


def test_rotation_cycles_is_five() -> None:
    assert scheduler.POLL_ROTATION_CYCLES == 5


@pytest.mark.parametrize("n", [10, 7])
def test_rotation_covers_all_non_priority_in_five_rounds(n: int) -> None:
    symbols = [f"S{i}" for i in range(n)]
    counts: dict[str, int] = {s: 0 for s in symbols}
    for _ in range(scheduler.POLL_ROTATION_CYCLES):
        for sym in scheduler._next_batch(symbols):
            counts[sym] += 1
    assert all(c >= 1 for c in counts.values())
    if n % scheduler.POLL_ROTATION_CYCLES == 0:
        # N=10 -> 每輪 2 檔，5 輪每檔恰好一次
        assert all(c == 1 for c in counts.values())


async def _run_one_loop_iteration(
    monkeypatch: pytest.MonkeyPatch, elapsed: float
) -> list[float]:
    """跑 _loop 一圈並回傳 asyncio.sleep 收到的秒數。"""
    clock = {"t": 1000.0}
    sleeps: list[float] = []

    async def _fake_poll_once() -> float:
        clock["t"] += elapsed
        return elapsed

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(scheduler, "poll_once", _fake_poll_once)
    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)
    monkeypatch.setattr(scheduler.random, "uniform", lambda a, b: 3.0)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await scheduler._loop()
    return sleeps


@pytest.mark.asyncio
async def test_fixed_rate_sleep_subtracts_round_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = await _run_one_loop_iteration(monkeypatch, 40.0)
    assert sleeps == [max(30, 300 - 40.0) + 3.0]


@pytest.mark.asyncio
async def test_fixed_rate_sleep_floor_when_round_overruns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = await _run_one_loop_iteration(monkeypatch, 400.0)
    assert sleeps == [scheduler.POLL_MIN_SLEEP_SECONDS + 3.0]


@pytest.mark.asyncio
async def test_poll_symbol_calls_pin_noise_and_survives_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, float, float]] = []

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> dict[str, Any]:
        return {"expiry": "2026-09-18", "calls": [], "puts": []}

    async def _failing_pin(
        symbol: str, spot: float, call_wall: float, **_kwargs: Any
    ) -> None:
        calls.append((symbol, spot, call_wall))
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(scheduler, "maybe_refresh_pin_noise", _failing_pin)

    browser = cast(Any, _FakeBrowser())
    await scheduler._poll_symbol("AAPL", browser, asyncio.Semaphore(1))

    assert calls == [("AAPL", 100.0, 110.0)]
    assert database.get_option_chain_snapshot("AAPL") is not None


@pytest.mark.asyncio
async def test_poll_symbol_reuses_nearest_chain_from_pin_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nearest_calls: list[str] = []

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_pin(
        symbol: str,
        spot: float,
        call_wall: float,
        *,
        out_nearest_chain: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if out_nearest_chain is not None:
            out_nearest_chain.update(
                {
                    "expiry": "2026-12-04",
                    "calls": [{"strike": 110.0, "openInterest": 500}],
                    "puts": [{"strike": 90.0, "openInterest": 300}],
                }
            )
        return {"schema": 1, "complete": True}

    async def _fake_nearest_chain(symbol: str) -> dict[str, Any]:
        nearest_calls.append(symbol)
        return {"expiry": "should-not-use", "calls": [], "puts": []}

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "maybe_refresh_pin_noise", _fake_pin)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)

    browser = cast(Any, _FakeBrowser())
    await scheduler._poll_symbol("AAPL", browser, asyncio.Semaphore(1))

    assert nearest_calls == []
    chain_row = database.get_option_chain_snapshot("AAPL")
    assert chain_row is not None
    assert chain_row["expiry"] == "2026-12-04"
    assert chain_row["calls"] == [{"strike": 110.0, "openInterest": 500}]
    assert chain_row["puts"] == [{"strike": 90.0, "openInterest": 300}]


@pytest.mark.asyncio
async def test_poll_once_non_priority_eligible_when_priority_fills_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持倉數 >= PIN_NOISE_MAX_SYMBOLS_PER_ROUND 時，非優先標的仍可取得 pin_noise 額度，
    不被持倉標的長期餓死。"""
    from zoneinfo import ZoneInfo

    priorities = ["P1", "P2", "P3", "P4", "P5"]
    non_priorities = ["N1", "N2"]
    database.upsert_tracked_symbols(non_priorities, priority_symbols=priorities)

    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)
    monkeypatch.setattr(
        pin_noise,
        "today_et",
        lambda: datetime(
            2026, 12, 3, 11, 0, tzinfo=ZoneInfo("America/New_York")
        ).date(),
    )

    refreshed_pin_noise: list[str] = []

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    async def _fake_initial(
        symbol: str,
    ) -> tuple[Any, list[str], dict[str, Any]]:
        refreshed_pin_noise.append(symbol)
        return (
            object(),
            ["2026-12-04", "2026-12-18"],
            {
                "expiry": "2026-12-04",
                "calls": [
                    {"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}
                ],
                "puts": [],
            },
        )

    async def _fake_chain(ticker: Any, expiry: str) -> dict[str, Any]:
        return {
            "calls": [{"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}]
        }

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "maybe_refresh_pin_noise", pin_noise.maybe_refresh_pin_noise
    )
    monkeypatch.setattr(pin_noise, "_fetch_initial", _fake_initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _fake_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(pin_noise.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    await scheduler.poll_once()
    assert any(sym in non_priorities for sym in refreshed_pin_noise)
    assert len(refreshed_pin_noise) == pin_noise.PIN_NOISE_MAX_SYMBOLS_PER_ROUND


@pytest.mark.asyncio
async def test_poll_once_non_priority_still_eligible_when_gex_slower_than_priorities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使非優先標的 GEX 抓取比持倉慢，保留名額機制仍能確保其拿到 pin_noise 額度。"""
    from zoneinfo import ZoneInfo

    priorities = ["P1", "P2", "P3", "P4", "P5"]
    non_priorities = ["N1", "N2"]
    database.upsert_tracked_symbols(non_priorities, priority_symbols=priorities)

    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)
    monkeypatch.setattr(
        pin_noise,
        "today_et",
        lambda: datetime(
            2026, 12, 3, 11, 0, tzinfo=ZoneInfo("America/New_York")
        ).date(),
    )

    refreshed_pin_noise: list[str] = []
    real_sleep = asyncio.sleep

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        if symbol in non_priorities:
            await real_sleep(0.05)
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    async def _fake_initial(
        symbol: str,
    ) -> tuple[Any, list[str], dict[str, Any]]:
        refreshed_pin_noise.append(symbol)
        return (
            object(),
            ["2026-12-04", "2026-12-18"],
            {
                "expiry": "2026-12-04",
                "calls": [
                    {"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}
                ],
                "puts": [],
            },
        )

    async def _fake_chain(ticker: Any, expiry: str) -> dict[str, Any]:
        return {
            "calls": [{"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}]
        }

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "maybe_refresh_pin_noise", pin_noise.maybe_refresh_pin_noise
    )
    monkeypatch.setattr(pin_noise, "_fetch_initial", _fake_initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _fake_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(pin_noise.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    await scheduler.poll_once()
    assert any(sym in non_priorities for sym in refreshed_pin_noise)
    assert len(refreshed_pin_noise) == pin_noise.PIN_NOISE_MAX_SYMBOLS_PER_ROUND


@pytest.mark.asyncio
async def test_poll_once_releases_reservation_when_non_priority_gex_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非優先標的若在 GEX 階段失敗未呼叫 pin_noise，仍應釋放保留名額。"""
    from zoneinfo import ZoneInfo

    priorities = ["P1", "P2", "P3", "P4", "P5"]
    non_priorities = ["N1", "N2"]
    database.upsert_tracked_symbols(non_priorities, priority_symbols=priorities)

    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)
    monkeypatch.setattr(
        pin_noise,
        "today_et",
        lambda: datetime(
            2026, 12, 3, 11, 0, tzinfo=ZoneInfo("America/New_York")
        ).date(),
    )

    refreshed_pin_noise: list[str] = []

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        if symbol in non_priorities:
            raise RuntimeError("gex failed")
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    async def _fake_initial(
        symbol: str,
    ) -> tuple[Any, list[str], dict[str, Any]]:
        refreshed_pin_noise.append(symbol)
        return (
            object(),
            ["2026-12-04", "2026-12-18"],
            {
                "expiry": "2026-12-04",
                "calls": [
                    {"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}
                ],
                "puts": [],
            },
        )

    async def _fake_chain(ticker: Any, expiry: str) -> dict[str, Any]:
        return {
            "calls": [{"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}]
        }

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "maybe_refresh_pin_noise", pin_noise.maybe_refresh_pin_noise
    )
    monkeypatch.setattr(pin_noise, "_fetch_initial", _fake_initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _fake_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(pin_noise.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    await scheduler.poll_once()
    assert pin_noise._pending_non_priority == 0
    assert len(refreshed_pin_noise) == pin_noise.PIN_NOISE_MAX_SYMBOLS_PER_ROUND


@pytest.mark.asyncio
async def test_poll_once_priority_not_starved_when_non_priority_fills_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """non_priority_batch >= PIN_NOISE_MAX_SYMBOLS_PER_ROUND 時，持倉標的仍保留至少 1 個 pin_noise 名額，不會被非優先標的餓死。"""
    from zoneinfo import ZoneInfo

    priorities = ["P1", "P2"]
    # POLL_ROTATION_CYCLES=5，20 檔非優先標的每輪批次大小為 ceil(20/5)=4 (>= PIN_NOISE_MAX_SYMBOLS_PER_ROUND)
    non_priorities = [f"N{i:02d}" for i in range(20)]
    database.upsert_tracked_symbols(non_priorities, priority_symbols=priorities)

    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)
    monkeypatch.setattr(
        pin_noise,
        "today_et",
        lambda: datetime(
            2026, 12, 3, 11, 0, tzinfo=ZoneInfo("America/New_York")
        ).date(),
    )

    refreshed_pin_noise: list[str] = []

    async def _fake_gex_core(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {"98.0": 1.0, "100.0": 1.0, "102.0": 1.0},
        }

    async def _fake_nearest_chain(symbol: str) -> None:
        return None

    async def _fake_initial(
        symbol: str,
    ) -> tuple[Any, list[str], dict[str, Any]]:
        refreshed_pin_noise.append(symbol)
        return (
            object(),
            ["2026-12-04", "2026-12-18"],
            {
                "expiry": "2026-12-04",
                "calls": [
                    {"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}
                ],
                "puts": [],
            },
        )

    async def _fake_chain(ticker: Any, expiry: str) -> dict[str, Any]:
        return {
            "calls": [{"strike": 110.0, "openInterest": 100, "impliedVolatility": 0.4}]
        }

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex_core)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_nearest_chain)
    monkeypatch.setattr(
        scheduler, "maybe_refresh_pin_noise", pin_noise.maybe_refresh_pin_noise
    )
    monkeypatch.setattr(pin_noise, "_fetch_initial", _fake_initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _fake_chain)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(pin_noise.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        scheduler, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    await scheduler.poll_once()
    assert any(sym in priorities for sym in refreshed_pin_noise)
    assert any(sym in non_priorities for sym in refreshed_pin_noise)
    assert len(refreshed_pin_noise) == pin_noise.PIN_NOISE_MAX_SYMBOLS_PER_ROUND


@pytest.mark.parametrize(
    "now_ny, expected",
    [
        (datetime(2026, 6, 10, 16, 0), False),
        (datetime(2026, 6, 10, 16, 1), True),
        (datetime(2026, 6, 10, 16, 35), True),
        (datetime(2026, 6, 10, 16, 36), False),
        (datetime(2026, 6, 13, 16, 10), False),  # 週六
        (datetime(2026, 6, 14, 16, 10), False),  # 週日
    ],
)
def test_close_capture_window_boundaries(now_ny: datetime, expected: bool) -> None:
    assert scheduler._is_close_capture_window(now_ny) is expected


@pytest.mark.asyncio
async def test_loop_close_window_polls_without_history_and_keeps_offhours_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def _fake_poll_once(record_history: bool = True) -> float:
        calls.append(f"poll:{record_history}")
        raise RuntimeError("boom")  # 抓取失敗不得影響離峰工作

    async def _fake_probe() -> int:
        calls.append("oi_probe")
        return 0

    def _fake_em_window() -> bool:
        calls.append("em_window")
        return True

    async def _fake_em() -> int:
        calls.append("em_snapshot")
        return 0

    async def _fake_sleep(delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: False)
    monkeypatch.setattr(scheduler, "_is_close_capture_window", lambda: True)
    monkeypatch.setattr(scheduler, "poll_once", _fake_poll_once)
    monkeypatch.setattr(scheduler, "record_oi_probe_once", _fake_probe)
    monkeypatch.setattr(scheduler, "_is_em_snapshot_window", _fake_em_window)
    monkeypatch.setattr(scheduler, "record_em_snapshot_once", _fake_em)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler._loop()

    assert calls == ["poll:False", "oi_probe", "em_window", "em_snapshot"]


@pytest.mark.asyncio
async def test_poll_once_without_history_writes_snapshot_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.upsert_tracked_symbols(["AAPL"])

    async def _fake_gex(symbol: str, browser: object) -> dict[str, Any]:
        return {
            "spot": 100.0,
            "net_gex": 5.0,
            "net_gex_dte_le2": 2.0,
            "net_gex_dte_gt2": 3.0,
            "call_wall": 105.0,
            "put_wall": 95.0,
            "gex_profile": {"95": -1.0, "100": 2.0, "105": 4.0},
        }

    async def _fake_chain(symbol: str) -> None:
        return None

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(database, "GEX_HISTORY_ENABLED", True)
    monkeypatch.setattr(scheduler, "scrape_symbol_gex_core", _fake_gex)
    monkeypatch.setattr(scheduler, "fetch_nearest_option_chain", _fake_chain)
    monkeypatch.setattr(scheduler, "async_playwright", _FakeAsyncPlaywrightCtx)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _no_sleep)

    await scheduler.poll_once(record_history=False)

    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert (row["net_gex_dte_le2"], row["net_gex_dte_gt2"]) == (2.0, 3.0)
    assert database.get_gex_history("AAPL") == []
