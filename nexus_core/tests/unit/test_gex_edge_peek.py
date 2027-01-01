"""未過期的 kv GEX 探看 edge 背景快照：只讀快照、較新才採用，不即時抓取。"""

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.radar_data import _KvSnapshot
from market_analysis import index_microstructure
from market_analysis.index_microstructure import (
    fetch_symbol_gex_metrics,
    peek_newer_edge_gex,
)

_MI = "market_analysis.index_microstructure."
_RD = "cogs.unified_terminal.radar_data."
MINUTE = 60.0


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MI + "_gex_edge_peek_last_attempt", {})
    monkeypatch.setattr(_MI + "_gex_edge_peek_paused_until", 0.0)
    monkeypatch.setattr(_RD + "_active_swr_tasks", set())
    monkeypatch.setattr(_RD + "_gex_revalidate_last_attempt", {})
    monkeypatch.setattr(_RD + "_mp_revalidate_failed_at", {})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """只替換本模組看到的時鐘，不影響 event loop。"""
    now = [1000.0]
    monkeypatch.setattr(
        _MI + "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0])
    )
    return now


def _snap(tag: float) -> dict[str, Any]:
    return {
        "spot": tag,
        "net_gex": 1000.0,
        "call_wall": tag + 5,
        "put_wall": tag - 5,
        "gex_profile": {
            str(tag - 5): 200.0,
            str(tag): 500.0,
            str(tag + 5): -300.0,
        },
    }


def _edge(data: dict[str, Any], age_s: float) -> dict[str, Any]:
    return {"data": data, "age_seconds": age_s}


def _kv(tag: float, age_s: float) -> dict[str, Any]:
    ts = time.time() - age_s
    return {"data": _snap(tag), "timestamp": ts, "data_timestamp": ts}


@contextmanager
def _env(
    edge: Any, kv: Optional[dict[str, Any]] = None, is_rth: bool = True
) -> Iterator[tuple[AsyncMock, AsyncMock, AsyncMock]]:
    store: dict[str, Any] = {} if kv is None else {"gex_metrics_NVDA": kv}

    async def _save(key: str, value: Any) -> bool:
        store[key] = value
        return True

    kwargs: dict[str, Any] = (
        {"side_effect": edge}
        if isinstance(edge, BaseException) or callable(edge)
        else {"return_value": edge}
    )
    get_edge = AsyncMock(**kwargs)
    save = AsyncMock(side_effect=_save)
    scrape = AsyncMock()
    with (
        patch("services.edge_cache_client.get_cached_gex", new=get_edge),
        patch("database.cache.get_kv_cache", side_effect=store.get),
        patch("database.cache.save_kv_cache", new=save),
        patch(_MI + "_scrape_symbol_gex_raw", new=scrape),
        patch(_MI + "_gex_session_is_regular", return_value=is_rth),
    ):
        yield get_edge, save, scrape


# ── fetch_symbol_gex_metrics 新鮮捷徑 ─────────────────────────


@pytest.mark.asyncio
async def test_young_kv_does_not_read_edge() -> None:
    with _env(_edge(_snap(168.0), 60.0), _kv(214.0, 9 * MINUTE)) as (get, save, scrape):
        res = await fetch_symbol_gex_metrics("NVDA")
    assert res["spot"] == 214.0
    get.assert_not_awaited()
    save.assert_not_awaited()
    scrape.assert_not_awaited()


@pytest.mark.asyncio
async def test_newer_edge_adopted_and_written_with_real_data_time() -> None:
    edge_data = {**_snap(168.0), "_is_stale_cache": True, "_data_ts": 1.0}
    with _env(_edge(edge_data, 2 * MINUTE), _kv(214.0, 12 * MINUTE)) as (
        get,
        save,
        scrape,
    ):
        res = await fetch_symbol_gex_metrics("NVDA")
    assert res == _snap(168.0)
    get.assert_awaited_once_with("NVDA")
    save.assert_awaited_once()
    key, envelope = save.await_args_list[0].args
    assert key == "gex_metrics_NVDA"
    assert envelope["data"] == _snap(168.0)
    assert envelope["data_timestamp"] == pytest.approx(
        time.time() - 2 * MINUTE, abs=5.0
    )
    scrape.assert_not_awaited()


@pytest.mark.parametrize(
    "edge",
    [
        pytest.param(_edge(_snap(168.0), 20 * MINUTE), id="older"),
        pytest.param(_edge(_snap(168.0), 11.5 * MINUTE), id="within_tolerance"),
        pytest.param(
            _edge({"spot": 168.0, "gex_profile": {}}, 60.0), id="invalid_profile"
        ),
        pytest.param({"data": _snap(168.0), "age_seconds": None}, id="no_age"),
        pytest.param(None, id="miss"),
        pytest.param(RuntimeError("edge 離線"), id="error"),
    ],
)
@pytest.mark.asyncio
async def test_unusable_edge_keeps_kv(edge: Any) -> None:
    with _env(edge, _kv(214.0, 12 * MINUTE)) as (get, save, scrape):
        res = await fetch_symbol_gex_metrics("NVDA")
    assert res["spot"] == 214.0
    get.assert_awaited_once()
    save.assert_not_awaited()
    scrape.assert_not_awaited()


# ── 冷卻、暫停與盤後 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_per_symbol_cooldown(clock: list[float]) -> None:
    with _env(None) as (get, _, _):
        await peek_newer_edge_gex("NVDA", 0.0)
        clock[0] += 119.0
        await peek_newer_edge_gex("nvda", 0.0)
        get.assert_awaited_once()
        await peek_newer_edge_gex("AMD", 0.0)
        assert get.await_count == 2
        clock[0] += 2.0
        await peek_newer_edge_gex("NVDA", 0.0)
        assert get.await_count == 3


@pytest.mark.asyncio
async def test_timeout_pauses_all_symbols(clock: list[float]) -> None:
    with _env(TimeoutError()) as (get, _, scrape):
        assert await peek_newer_edge_gex("NVDA", 0.0) is None
        clock[0] += 59.0
        assert await peek_newer_edge_gex("AMD", 0.0) is None
        get.assert_awaited_once()
        clock[0] += 2.0
        await peek_newer_edge_gex("AMD", 0.0)
        assert get.await_count == 2
    scrape.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_response_used_but_pauses(clock: list[float]) -> None:
    async def _slow(symbol: str) -> dict[str, Any]:
        clock[0] += 1.5
        return _edge(_snap(168.0), 60.0)

    with _env(_slow) as (get, _, _):
        res = await peek_newer_edge_gex("NVDA", 0.0)
        assert res is not None
        assert res[0] == _snap(168.0)
        assert res[1] == pytest.approx(time.time() - 60.0, abs=5.0)
        assert await peek_newer_edge_gex("AMD", 0.0) is None
        get.assert_awaited_once()
        clock[0] += 61.0
        await peek_newer_edge_gex("AMD", 0.0)
        assert get.await_count == 2


@pytest.mark.asyncio
async def test_off_session_does_not_peek() -> None:
    with _env(_edge(_snap(168.0), 60.0), is_rth=False) as (get, save, _):
        assert await peek_newer_edge_gex("NVDA", 0.0) is None
    get.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_older_than_96_hours_rejected() -> None:
    with _env(_edge(_snap(168.0), 97 * 3600.0)) as (_, save, _):
        assert await peek_newer_edge_gex("NVDA", 0.0) is None
    save.assert_not_awaited()


# ── 雷達 fast path ───────────────────────────────────────────


async def _run_fast(kv: Optional[dict[str, Any]]) -> Any:
    now = _KvSnapshot({})._loaded_at
    rows: dict[str, Any] = {"uoa_NVDA": ([{"strike": 100}], now)}
    if kv is not None:
        rows["gex_metrics_NVDA"] = (kv, now)
    cog = UnifiedTerminalCog(MagicMock())
    with (
        patch.object(cog, "_async_revalidate_market_cache", new=AsyncMock()),
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 170.0, "volume": 1000},
        ),
        patch(
            _RD + "_load_symbol_caches",
            return_value=(
                _KvSnapshot(rows),
                None,
                {"momentum": 1.0, "direction": "🟢", "is_squeezing": False},
            ),
        ),
        patch(_RD + "_fetch_rth_session_vwap", new=AsyncMock(return_value=None)),
        patch(
            "market_analysis.squeeze_entry.timeframes.fetch_psq_matrix",
            new=AsyncMock(return_value=({}, None)),
        ),
    ):
        data = await cog._fetch_sym_radar_data_fast_raw("NVDA")
        for _ in range(10):
            await asyncio.sleep(0)
    return data


@pytest.mark.parametrize(
    ("kv_age_m", "edge_age_m", "stale"),
    [
        pytest.param(40, 5, False, id="edge_fresh"),
        pytest.param(50, 35, True, id="edge_still_old"),
    ],
)
@pytest.mark.asyncio
async def test_fast_path_adopts_newer_edge(
    kv_age_m: int, edge_age_m: int, stale: bool
) -> None:
    kv = _kv(214.0, kv_age_m * MINUTE)
    with _env(_edge(_snap(168.0), edge_age_m * MINUTE), kv) as (get, _, scrape):
        data = await _run_fast(kv)
    get.assert_awaited_once_with("NVDA")
    assert data["gex_metrics"]["put_wall"] == 163.0
    assert data["gex_metrics"]["_is_stale_cache"] is stale
    assert data["_freshness"]["gex_age_seconds"] == pytest.approx(
        edge_age_m * MINUTE, abs=5.0
    )
    scrape.assert_not_awaited()


@pytest.mark.parametrize("kv_age_m", [None, 9])
@pytest.mark.asyncio
async def test_fast_path_skips_peek_without_old_gex(kv_age_m: Optional[int]) -> None:
    kv = None if kv_age_m is None else _kv(214.0, kv_age_m * MINUTE)
    with _env(_edge(_snap(168.0), 60.0), kv) as (get, _, scrape):
        await _run_fast(kv)
    get.assert_not_awaited()
    scrape.assert_not_awaited()


def test_peek_thresholds() -> None:
    assert index_microstructure._GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS == 600.0
    assert index_microstructure._GEX_EDGE_PEEK_TIMEOUT_SECONDS == 2.0
