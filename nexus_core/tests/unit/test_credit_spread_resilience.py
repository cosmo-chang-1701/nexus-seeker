"""信用利差韌性：逾時後背景落地、單側合併、DB 退回、失敗 log 內容（全部 mock，無網路）。"""

import asyncio
import contextlib
import logging
import re
from datetime import date
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

import services.credit_spread_service as svc
from market_analysis.macro_signals import Observation
from services.single_flight import SingleFlightManager


def _obs(d: date, v: float) -> Observation:
    return Observation(d, v, d)


def _side(bps: int, d: str) -> dict[str, Any]:
    return {"bps": bps, "change_1m_bps": None, "obs_date": d}


OLD: dict[str, Any] = {"hy": _side(343, "2026-12-11"), "ig": _side(94, "2026-12-11")}
STALE_AGE = 9 * 3600.0


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    svc._last_failure_at = None
    SingleFlightManager._active_tasks.clear()
    with patch.object(svc, "load_observations", return_value=[]):
        yield
    SingleFlightManager._active_tasks.clear()


def _kv(value: Any = OLD, age: Any = STALE_AGE) -> Any:
    return patch.object(svc, "get_kv_cache_with_age", return_value=(value, age))


def _db(mapping: dict[str, Any]) -> Any:
    def _load(series_id: str) -> list[Observation]:
        v = mapping[series_id]
        if isinstance(v, Exception):
            raise v
        return list(v)

    return patch.object(svc, "load_observations", side_effect=_load)


# ── 合併 ──


def test_merge_none_side_keeps_old() -> None:
    fresh = {"hy": _side(350, "2026-12-14"), "ig": None}
    out = svc._merge_sides(OLD, fresh)
    assert out["hy"]["bps"] == 350 and out["ig"] == OLD["ig"]


def test_merge_newer_obs_date_wins_and_invalid_date_never_wins() -> None:
    older = {"hy": _side(300, "2026-12-01"), "ig": _side(80, "garbage")}
    out = svc._merge_sides(OLD, older)
    assert out["hy"] == OLD["hy"] and out["ig"] == OLD["ig"]


def test_merge_strict_newer_keeps_old_on_same_day() -> None:
    same = {"hy": _side(999, "2026-12-11"), "ig": None}
    assert svc._merge_sides(OLD, same, strict_newer=True)["hy"] == OLD["hy"]
    assert svc._merge_sides(OLD, same)["hy"]["bps"] == 999


# ── 逾時後背景落地 ──


async def test_save_still_happens_after_outer_timeout() -> None:
    release = asyncio.Event()
    fetched = asyncio.Event()

    async def _gated(sid: str, today: date, kind: str = "daily") -> list[Observation]:
        fetched.set()
        await release.wait()
        return [_obs(date(2026, 12, 15), 3.5 if sid == svc.HY_OAS_SERIES else 0.9)]

    save = AsyncMock(return_value=True)
    with (
        _kv(),
        _db({svc.HY_OAS_SERIES: [], svc.IG_OAS_SERIES: []}),
        patch.object(svc, "fetch_fred_series", new=_gated),
        patch.object(svc, "save_kv_cache", new=save),
        patch.object(svc, "_FETCH_TIMEOUT_SECONDS", 0.01),
    ):
        out = await svc.get_credit_spreads()
        assert out == OLD
        assert fetched.is_set()
        save.assert_not_called()
        release.set()
        task = SingleFlightManager._active_tasks["credit_spread_refresh"]
        await task
    save.assert_awaited_once()
    assert save.await_args is not None
    key, saved = save.await_args.args
    assert key == svc.CREDIT_SPREAD_KV_KEY
    assert saved["hy"]["bps"] == 350 and saved["ig"]["bps"] == 90
    assert saved["hy"]["obs_date"] == "2026-12-15"
    assert svc._last_failure_at is None


# ── 單側失敗不覆蓋舊值 ──


async def test_one_side_failure_saves_old_valid_value_for_that_side() -> None:
    async def _fetch(sid: str, today: date, kind: str = "daily") -> list[Observation]:
        if sid == svc.IG_OAS_SERIES:
            raise RuntimeError("ig down")
        return [_obs(date(2026, 12, 15), 3.5)]

    save = AsyncMock(return_value=True)
    with (
        _kv(),
        patch.object(svc, "fetch_fred_series", new=_fetch),
        patch.object(svc, "save_kv_cache", new=save),
    ):
        out = await svc.get_credit_spreads()
    assert save.await_args is not None
    saved = save.await_args.args[1]
    assert saved["ig"] == OLD["ig"] and saved["hy"]["bps"] == 350
    assert out == saved and set(out) == {"hy", "ig"}


# ── DB 退回 ──


async def _failing_get(
    old: Any, db: dict[str, Any]
) -> tuple[dict[str, Any], AsyncMock]:
    save = AsyncMock()
    with (
        _kv(old, STALE_AGE if old is not None else None),
        _db(db),
        patch.object(
            svc, "fetch_fred_series", new=AsyncMock(side_effect=RuntimeError("boom"))
        ),
        patch.object(svc, "save_kv_cache", new=save),
    ):
        return await svc.get_credit_spreads(), save


async def test_db_newer_is_returned_and_not_saved() -> None:
    db = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 15), 3.6)],
        svc.IG_OAS_SERIES: [_obs(date(2026, 12, 15), 0.95)],
    }
    out, save = await _failing_get(OLD, db)
    assert out["hy"]["bps"] == 360 and out["ig"]["obs_date"] == "2026-12-15"
    save.assert_not_called()


async def test_db_older_returns_old() -> None:
    db = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 1), 3.0)],
        svc.IG_OAS_SERIES: [_obs(date(2026, 12, 1), 0.8)],
    }
    out, _ = await _failing_get(OLD, db)
    assert out == OLD


async def test_db_read_raises_returns_old() -> None:
    db = {svc.HY_OAS_SERIES: OSError("db"), svc.IG_OAS_SERIES: OSError("db")}
    out, _ = await _failing_get(OLD, db)
    assert out == OLD


async def test_no_old_and_empty_db_returns_empty_sides() -> None:
    db: dict[str, Any] = {svc.HY_OAS_SERIES: [], svc.IG_OAS_SERIES: []}
    out, _ = await _failing_get(None, db)
    assert out == {"hy": None, "ig": None}


async def test_no_old_with_db_data_returns_db_value() -> None:
    db = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 15), 3.6)],
        svc.IG_OAS_SERIES: [],
    }
    out, _ = await _failing_get(None, db)
    assert out["hy"]["bps"] == 360 and out["ig"] is None


async def test_backoff_branch_also_uses_db_fallback() -> None:
    svc._last_failure_at = svc.time.monotonic()
    db = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 15), 3.6)],
        svc.IG_OAS_SERIES: [],
    }
    fetch = AsyncMock()
    with _kv(), _db(db), patch.object(svc, "fetch_fred_series", new=fetch):
        out = await svc.get_credit_spreads()
    fetch.assert_not_called()
    assert out["hy"]["bps"] == 360 and out["ig"] == OLD["ig"]


# ── log 內容 ──


async def test_timeout_warning_has_type_and_elapsed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _never(*_a: Any, **_k: Any) -> list[Observation]:
        await asyncio.Event().wait()
        return []

    with (
        _kv(),
        _db({svc.HY_OAS_SERIES: [], svc.IG_OAS_SERIES: []}),
        patch.object(svc, "fetch_fred_series", new=_never),
        patch.object(svc, "_FETCH_TIMEOUT_SECONDS", 0.01),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        out = await svc.get_credit_spreads()
        task = SingleFlightManager._active_tasks["credit_spread_refresh"]
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert out == OLD
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "TimeoutError" in m and re.search(r"耗時 \d+\.\d+ 秒", m) and "背景刷新" in m
        for m in msgs
    )


async def test_single_side_failure_log_names_series(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _fetch(sid: str, today: date, kind: str = "daily") -> list[Observation]:
        if sid == svc.IG_OAS_SERIES:
            raise RuntimeError("ig down")
        return [_obs(date(2026, 12, 15), 3.5)]

    with (
        _kv(),
        patch.object(svc, "fetch_fred_series", new=_fetch),
        patch.object(svc, "save_kv_cache", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        await svc.get_credit_spreads()
    msgs = [r.getMessage() for r in caplog.records]
    assert any(svc.IG_OAS_SERIES in m and "ig down" in m for m in msgs)
    assert not any(svc.HY_OAS_SERIES in m for m in msgs)


async def test_fresh_partial_none_cache_does_not_skip_refresh() -> None:
    """快取未過期但缺任一側（例如 hy=None）時，不得鎖死 4 小時，應重新抓取補齊。"""
    partial: dict[str, Any] = {"hy": None, "ig": OLD["ig"]}
    save = AsyncMock(return_value=True)

    async def _fetch(sid: str, today: date, kind: str = "daily") -> list[Observation]:
        return [_obs(date(2026, 12, 17), 3.71 if sid == svc.HY_OAS_SERIES else 0.99)]

    with (
        _kv(partial, 60.0),
        patch.object(svc, "fetch_fred_series", new=_fetch),
        patch.object(svc, "save_kv_cache", new=save),
    ):
        out = await svc.get_credit_spreads()
    assert out["hy"]["bps"] == 371
    assert out["ig"]["bps"] == 99
    save.assert_awaited_once()


async def test_db_fallback_logs_adoption(caplog: pytest.LogCaptureFixture) -> None:
    newer = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 15), 3.6)],
        svc.IG_OAS_SERIES: [_obs(date(2026, 12, 1), 0.8)],
    }
    older = {
        svc.HY_OAS_SERIES: [_obs(date(2026, 12, 1), 3.0)],
        svc.IG_OAS_SERIES: [_obs(date(2026, 12, 1), 0.8)],
    }
    with caplog.at_level(logging.INFO, logger=svc.logger.name):
        with _db(older):
            await svc._db_fallback(OLD)
        assert not [r for r in caplog.records if "改採資料庫" in r.getMessage()]
        with _db(newer):
            await svc._db_fallback(OLD)
    [record] = [r for r in caplog.records if "改採資料庫" in r.getMessage()]
    assert record.levelno == logging.INFO
    assert "HY" in record.getMessage() and "IG" not in record.getMessage()


async def test_timeout_without_live_task_omits_background_note(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        _kv(),
        patch.object(
            SingleFlightManager,
            "run",
            new=AsyncMock(side_effect=asyncio.TimeoutError()),
        ),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        await svc.get_credit_spreads()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("TimeoutError" in m for m in msgs)
    assert not any("背景刷新仍持續" in m for m in msgs)
