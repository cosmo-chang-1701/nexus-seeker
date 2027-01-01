"""雷達背景重抓：逾期 UOA 自癒、Max Pain 重算失敗退避。"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.unified_terminal import radar_data
from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.radar_data import _KvSnapshot
from services import rate_gate

_MI = "market_analysis.index_microstructure."
_DETECT = "market_analysis.sentiment_engine.SentimentEngine.detect_uoa"
_MAX_PAIN = "market_analysis.sentiment_engine.SentimentEngine.get_unified_max_pain"


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch) -> None:
    # 模組全域狀態逐測試重置；Semaphore 換新以免綁在前一個測試的 event loop。
    mod = "cogs.unified_terminal.radar_data."
    monkeypatch.setattr(mod + "_active_swr_tasks", set())
    monkeypatch.setattr(mod + "_active_uoa_overdue", set())
    monkeypatch.setattr(mod + "_uoa_overdue_last_attempt", {})
    monkeypatch.setattr(mod + "_mp_revalidate_failed_at", {})
    monkeypatch.setattr(mod + "_gex_revalidate_last_attempt", {})
    monkeypatch.setattr(mod + "_UOA_OVERDUE_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(mod + "_SWR_REVALIDATE_SEM", asyncio.Semaphore(3))


async def _drain() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _snapshot(
    uoa_age_s: Optional[float] = None,
    radar_uoa: bool = False,
    symbol: str = "NVDA",
    radar_age_s: Optional[float] = None,
) -> _KvSnapshot:
    """uoa_age_s 不為 None 時放入 kv UOA；radar_uoa 時放入快照 UOA。"""
    now = datetime.now(timezone.utc)
    rows: dict[str, tuple[Any, Optional[datetime]]] = {}
    if uoa_age_s is not None:
        rows[f"uoa_{symbol}"] = ([{"strike": 100}], now - timedelta(seconds=uoa_age_s))
    if radar_uoa:
        rows[f"radar_terminal_{symbol}"] = (
            {"uoa": [{"strike": 1}]},
            None if radar_age_s is None else now - timedelta(seconds=radar_age_s),
        )
    kv = _KvSnapshot(rows)
    kv._loaded_at = now  # 讓年齡精確等於指定秒數
    return kv


@contextmanager
def _fast_env(
    kv: _KvSnapshot,
    market_cache: Optional[dict[str, Any]] = None,
    is_rth: bool = True,
) -> Iterator[None]:
    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 150.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(
                kv,
                market_cache,
                {"momentum": 1.0, "direction": "🟢", "is_squeezing": False},
            ),
        ),
        patch(_MI + "_gex_session_is_regular", return_value=is_rth),
        patch(_MI + "get_last_rth_close_ts", return_value=None),
        patch(
            "cogs.unified_terminal.radar_data._fetch_rth_session_vwap",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "market_analysis.squeeze_entry.timeframes.fetch_psq_matrix",
            new=AsyncMock(return_value=({}, None)),
        ),
    ):
        yield


async def _fast(
    kv: _KvSnapshot,
    sym: str = "NVDA",
    market_cache: Optional[dict[str, Any]] = None,
    is_rth: bool = True,
) -> Any:
    cog = UnifiedTerminalCog(MagicMock())
    with (
        _fast_env(kv, market_cache, is_rth),
        patch.object(cog, "_async_revalidate_market_cache", new=AsyncMock()),
    ):
        data = await cog._fetch_sym_radar_data_fast_raw(sym)
        await _drain()
    return data


@contextmanager
def _uoa_io(detect: AsyncMock) -> Iterator[AsyncMock]:
    save = AsyncMock()
    with patch(_DETECT, new=detect), patch("database.cache.save_kv_cache", new=save):
        yield save


def _uoa_writes(save: AsyncMock) -> list[tuple[Any, ...]]:
    return [c.args for c in save.await_args_list if c.args[0].startswith("uoa_")]


# ── 逾期 UOA 重抓 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_overdue_uoa_refetched_once_and_written() -> None:
    detect = AsyncMock(return_value=[{"strike": 200}])
    with _uoa_io(detect) as save:
        data = await _fast(_snapshot(uoa_age_s=1801.0))
        # 當次仍回舊資料與真實年齡
        assert data["uoa"] == [{"strike": 100}]
        assert data["uoa_age_seconds"] == pytest.approx(1801.0)
        detect.assert_awaited_once_with("NVDA", strict=True)
        assert _uoa_writes(save) == [("uoa_NVDA", [{"strike": 200}])]

        await _fast(_snapshot(uoa_age_s=1801.0))
        detect.assert_awaited_once()

        radar_data._uoa_overdue_last_attempt["uoa_NVDA"] -= 301.0
        await _fast(_snapshot(uoa_age_s=1801.0))
        assert detect.await_count == 2


@pytest.mark.asyncio
async def test_failed_refetch_keeps_old_cache_and_cools_down() -> None:
    detect = AsyncMock(side_effect=RuntimeError("抓取失敗"))
    with _uoa_io(detect) as save:
        await _fast(_snapshot(uoa_age_s=3600.0))
        await _fast(_snapshot(uoa_age_s=3600.0))
    detect.assert_awaited_once()
    assert _uoa_writes(save) == []
    assert radar_data._active_swr_tasks.isdisjoint({"uoa_NVDA"})
    assert not radar_data._active_uoa_overdue


@pytest.mark.parametrize("radar_age_s", [None, 3600.0])
@pytest.mark.asyncio
async def test_snapshot_uoa_overdue_or_unknown_age_refetched(
    radar_age_s: Optional[float],
) -> None:
    detect = AsyncMock(return_value=[])
    with _uoa_io(detect):
        await _fast(_snapshot(radar_uoa=True, radar_age_s=radar_age_s))
    detect.assert_awaited_once_with("NVDA", strict=True)


@pytest.mark.parametrize(
    ("sym", "age_s", "is_rth", "no_options"),
    [
        pytest.param("NVDA", 1800.0, True, False, id="exactly_1800"),
        pytest.param("NVDA", 7200.0, False, False, id="off_session"),
        pytest.param("NVDA", 7200.0, True, True, id="no_options"),
        pytest.param("BOXX", 7200.0, True, False, id="boxx"),
        pytest.param("BIL", 7200.0, True, False, id="bil"),
        pytest.param("SHV", 7200.0, True, False, id="shv"),
    ],
)
@pytest.mark.asyncio
async def test_overdue_refetch_not_triggered(
    sym: str, age_s: float, is_rth: bool, no_options: bool
) -> None:
    detect = AsyncMock(return_value=[])
    with (
        _uoa_io(detect),
        patch(
            "services.market_data_service.is_confirmed_no_options",
            return_value=no_options,
        ),
    ):
        await _fast(_snapshot(uoa_age_s=age_s, symbol=sym), sym=sym, is_rth=is_rth)
    detect.assert_not_awaited()


@pytest.mark.asyncio
async def test_cold_cache_ignores_overdue_cooldown_and_cap() -> None:
    radar_data._uoa_overdue_last_attempt["uoa_NVDA"] = radar_data.time.monotonic()
    radar_data._active_uoa_overdue.update(f"uoa_S{i}" for i in range(6))
    detect = AsyncMock(return_value=[])
    with _uoa_io(detect):
        data = await _fast(_snapshot())
    assert data["uoa_unpolled"] is True
    detect.assert_awaited_once_with("NVDA", strict=True)


@pytest.mark.asyncio
async def test_overdue_refetch_uses_background_lane_even_if_interactive() -> None:
    lanes: list[str] = []

    async def _detect(*a: Any, **kw: Any) -> list[Any]:
        lanes.append(rate_gate.current_lane())
        return []

    with _uoa_io(AsyncMock(side_effect=_detect)):
        with rate_gate.mark_interactive_request():
            await _fast(_snapshot(uoa_age_s=3600.0))
            assert rate_gate.current_lane() == "interactive"
    assert lanes == ["background"]


@pytest.mark.asyncio
async def test_overdue_refetch_in_flight_capped_without_cooldown() -> None:
    release = asyncio.Event()
    running: list[str] = []

    async def _detect(sym: str, **kw: Any) -> list[Any]:
        running.append(sym)
        await release.wait()
        return []

    with _uoa_io(AsyncMock(side_effect=_detect)):
        for i in range(7):
            radar_data._schedule_uoa_revalidation(f"S{i}", overdue=True)
        await _drain()
        # 一次只跑一檔，其餘排隊；第 7 檔不排程也不記冷卻
        assert running == ["S0"]
        assert len(radar_data._active_uoa_overdue) == 6
        assert "uoa_S6" not in radar_data._active_swr_tasks
        assert "uoa_S6" not in radar_data._uoa_overdue_last_attempt
        release.set()
        await _drain()
        assert running == [f"S{i}" for i in range(6)]
        assert not radar_data._active_uoa_overdue

        radar_data._schedule_uoa_revalidation("S6", overdue=True)
        await _drain()
        assert running[-1] == "S6"


# ── Max Pain 重算失敗退避 ─────────────────────────────────────


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param({"max_pain": 100.0, "is_stale": False}, True, id="ok"),
        pytest.param(
            {"max_pain": None, "circuit_breaker_triggered": True}, True, id="breaker"
        ),
        pytest.param({"max_pain": 100.0, "is_stale": True}, False, id="stale"),
        pytest.param({"max_pain": None}, False, id="none"),
        pytest.param({"max_pain": 0.0}, False, id="zero"),
        pytest.param({"error": "No expiries"}, False, id="error_dict"),
        pytest.param(RuntimeError("失敗"), False, id="raises"),
    ],
)
@pytest.mark.asyncio
async def test_revalidate_market_cache_reports_outcome(
    result: Any, expected: bool
) -> None:
    cog = UnifiedTerminalCog(MagicMock())
    kwargs: dict[str, Any] = (
        {"side_effect": result}
        if isinstance(result, Exception)
        else {"return_value": result}
    )
    with patch(_MAX_PAIN, new=AsyncMock(**kwargs)):
        assert await cog._async_revalidate_market_cache("NVDA", 150.0) is expected


@pytest.mark.asyncio
async def test_failed_revalidation_backs_off_for_20_minutes() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    revalidate = AsyncMock(return_value=False)

    with patch.object(cog, "_async_revalidate_market_cache", new=revalidate):
        assert cog._schedule_market_cache_revalidation("NVDA", 150.0) is True
        await _drain()
        assert cog._schedule_market_cache_revalidation("nvda", 150.0) is False
        radar_data._mp_revalidate_failed_at["NVDA"] -= 1199.0
        assert cog._schedule_market_cache_revalidation("NVDA", 150.0) is False
        await _drain()
        revalidate.assert_awaited_once()

        radar_data._mp_revalidate_failed_at["NVDA"] -= 2.0
        revalidate.return_value = True
        assert cog._schedule_market_cache_revalidation("NVDA", 150.0) is True
        await _drain()
    assert "NVDA" not in radar_data._mp_revalidate_failed_at


@pytest.mark.asyncio
async def test_mock_return_value_is_not_a_failure() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    with patch.object(cog, "_async_revalidate_market_cache", new=AsyncMock()):
        assert cog._schedule_market_cache_revalidation("NVDA", 150.0) is True
        await _drain()
        assert cog._schedule_market_cache_revalidation("NVDA", 150.0) is True
        await _drain()


@pytest.mark.parametrize(
    ("hours_ago", "backing_off", "db_flag", "expected"),
    [
        pytest.param(7.0, True, 0, True, id="expired_and_failing"),
        pytest.param(7.0, False, 0, False, id="expired_only"),
        pytest.param(1.0, True, 0, False, id="within_ttl"),
        pytest.param(1.0, False, 1, True, id="db_flag"),
    ],
)
@pytest.mark.asyncio
async def test_fast_path_max_pain_stale_flag(
    hours_ago: float, backing_off: bool, db_flag: int, expected: bool
) -> None:
    updated = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    market_cache = {
        "max_pain": 150.0,
        "expiry": "2026-10-30",
        "is_stale": db_flag,
        "updated_at": updated.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if backing_off:
        radar_data._mp_revalidate_failed_at["NVDA"] = radar_data.time.monotonic()
    with patch("database.market_cache.save_market_cache", new=AsyncMock()) as save_mc:
        data = await _fast(_snapshot(uoa_age_s=60.0), market_cache=market_cache)
    assert data["max_pain"]["is_stale"] is expected
    if expected:
        assert data["_freshness"]["is_any_stale"] is True
    save_mc.assert_not_awaited()
