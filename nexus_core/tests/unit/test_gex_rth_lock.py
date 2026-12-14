"""非常規交易時段的 GEX「RTH 鎖定」：不即時重算，只回最近交易時段快照。"""

import math
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from market_analysis.index_microstructure import (
    _gex_session_is_regular,
    fetch_symbol_gex_metrics,
    get_last_rth_close_ts,
    is_last_rth_snapshot_ts,
)

_MODULE = "market_analysis.index_microstructure"
_ET = ZoneInfo("America/New_York")


def _et(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 6, day, hour, minute, second, tzinfo=_ET)


# 2026-06-08 (一) ~ 06-12 (五) 皆為完整交易日
NOW = _et(10, 20)  # 週三盤後
CLOSE_TS = _et(10, 16).timestamp()


def _snap(tag: float) -> dict[str, Any]:
    return {
        "spot": tag,
        "net_gex": 1000.0,
        "call_wall": tag + 5,
        "put_wall": tag - 5,
        "gex_profile": {str(tag - 5): 200.0, str(tag): 500.0, str(tag + 5): -300.0},
    }


def _kv(tag: float, ts: float) -> dict[str, Any]:
    return {"data": _snap(tag), "timestamp": ts, "data_timestamp": ts}


def _edge(tag: float, ts: float) -> dict[str, Any]:
    return {"data": _snap(tag), "age_seconds": NOW.timestamp() - ts}


class _Env:
    def __init__(self) -> None:
        self.kv: Optional[dict[str, Any]] = None
        self.edge: Optional[dict[str, Any]] = None
        self.scrape = AsyncMock(return_value=_snap(999.0))
        self.spawn = MagicMock()
        self.save = AsyncMock(return_value=True)


@pytest.fixture
def env() -> Iterator[_Env]:
    e = _Env()
    fake_datetime = MagicMock(wraps=datetime)
    fake_datetime.now.return_value = NOW.astimezone(timezone.utc)
    fake_datetime.strptime = datetime.strptime
    with (
        patch(f"{_MODULE}._gex_session_is_regular", return_value=False),
        patch(f"{_MODULE}.datetime", fake_datetime),
        patch(f"{_MODULE}.time.time", return_value=NOW.timestamp()),
        patch(f"{_MODULE}._scrape_symbol_gex_raw", e.scrape),
        patch(f"{_MODULE}.spawn_background", e.spawn),
        patch("database.cache.get_kv_cache", side_effect=lambda key: e.kv),
        patch("database.cache.save_kv_cache", e.save),
        patch(
            "services.edge_cache_client.get_cached_gex",
            AsyncMock(side_effect=lambda symbol: e.edge),
        ),
    ):
        yield e


def _assert_no_live(e: _Env) -> None:
    e.scrape.assert_not_called()
    e.spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("force_live", [True, False])
@pytest.mark.parametrize("has_kv", [True, False])
async def test_off_hours_never_scrapes(
    env: _Env, force_live: bool, has_kv: bool
) -> None:
    env.kv = _kv(100.0, CLOSE_TS - 3 * 86400) if has_kv else None
    with patch("services.single_flight.SingleFlightManager.run") as single_flight:
        await fetch_symbol_gex_metrics("NVDA", force_live=force_live)
    single_flight.assert_not_called()
    _assert_no_live(env)


@pytest.mark.asyncio
async def test_off_hours_returns_rth_snapshot_with_flags(env: _Env) -> None:
    env.kv = _kv(100.0, CLOSE_TS - 600)
    result = await fetch_symbol_gex_metrics("NVDA", force_live=True)
    assert result["spot"] == 100.0
    assert result["_rth_locked"] is True
    assert result["_data_ts"] == CLOSE_TS - 600
    assert result["_is_stale_cache"] is False
    env.save.assert_not_called()


@pytest.mark.asyncio
async def test_off_hours_excludes_after_close_recompute(env: _Env) -> None:
    # kv 是盤後重算殘留（比 edge 新），不得採用
    env.kv = _kv(200.0, CLOSE_TS + 3 * 3600)
    env.edge = _edge(100.0, CLOSE_TS - 300)
    result = await fetch_symbol_gex_metrics("NVDA", force_live=True)
    assert result["spot"] == 100.0
    assert result["_data_ts"] == pytest.approx(CLOSE_TS - 300)
    assert result["_is_stale_cache"] is False
    _assert_no_live(env)


@pytest.mark.asyncio
async def test_off_hours_writes_back_newer_edge_rth_snapshot(env: _Env) -> None:
    env.kv = _kv(200.0, CLOSE_TS - 7200)
    env.edge = _edge(100.0, CLOSE_TS + 600)
    result = await fetch_symbol_gex_metrics("NVDA")
    assert result["spot"] == 100.0
    saved = env.save.call_args.args[1]
    assert saved["data_timestamp"] == pytest.approx(CLOSE_TS + 600)
    assert "_rth_locked" not in saved["data"]


@pytest.mark.asyncio
async def test_off_hours_previous_session_only_is_stale(env: _Env) -> None:
    prev_ts = _et(9, 15).timestamp()
    env.kv = _kv(100.0, prev_ts)
    result = await fetch_symbol_gex_metrics("NVDA", force_live=True)
    assert result["spot"] == 100.0
    assert result["_is_stale_cache"] is True
    assert result["_rth_locked"] is True
    assert result["_data_ts"] == prev_ts


@pytest.mark.asyncio
async def test_off_hours_without_snapshot_returns_stale_empty(env: _Env) -> None:
    result = await fetch_symbol_gex_metrics("NVDA", force_live=True)
    assert result["gex_profile"] == {}
    assert result["_is_stale_cache"] is True
    assert result["_rth_locked"] is True
    _assert_no_live(env)


@pytest.mark.asyncio
async def test_regular_session_keeps_live_path(env: _Env) -> None:
    env.kv = _kv(100.0, NOW.timestamp())
    with patch(f"{_MODULE}._gex_session_is_regular", return_value=True):
        result = await fetch_symbol_gex_metrics("NVDA", force_live=True)
    assert result["spot"] == 999.0
    assert "_rth_locked" not in result
    env.scrape.assert_awaited_once()


def test_snapshot_ts_close_grace_boundary() -> None:
    assert is_last_rth_snapshot_ts(CLOSE_TS + 2400, now=NOW)
    assert not is_last_rth_snapshot_ts(CLOSE_TS + 2401, now=NOW)
    open_ts = _et(10, 9, 30).timestamp()
    assert is_last_rth_snapshot_ts(open_ts, now=NOW)
    assert not is_last_rth_snapshot_ts(open_ts - 1, now=NOW)
    assert get_last_rth_close_ts(now=NOW) == CLOSE_TS


def test_snapshot_ts_monday_premarket_maps_to_friday() -> None:
    monday = _et(15, 8)
    friday_close = _et(12, 16).timestamp()
    assert is_last_rth_snapshot_ts(friday_close, now=monday)
    assert not is_last_rth_snapshot_ts(_et(11, 15).timestamp(), now=monday)
    assert get_last_rth_close_ts(now=monday) == friday_close


@pytest.mark.parametrize("bad", [math.nan, math.inf, 0.0, -1.0])
def test_snapshot_ts_rejects_non_finite_and_non_positive(bad: float) -> None:
    assert not is_last_rth_snapshot_ts(bad, now=NOW)


def test_calendar_failure_fails_closed() -> None:
    with patch("market_time.get_session_bounds_utc", side_effect=RuntimeError):
        assert not is_last_rth_snapshot_ts(CLOSE_TS, now=NOW)
        assert get_last_rth_close_ts(now=NOW) is None


def test_session_check_failure_is_not_regular() -> None:
    # 以模組層級匯入的原函式驗證（conftest 只替換模組屬性）
    with patch("market_time.is_market_open", side_effect=RuntimeError):
        assert _gex_session_is_regular() is False
