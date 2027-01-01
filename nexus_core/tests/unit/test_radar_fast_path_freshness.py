"""雷達 fast path 的 Max Pain／新鮮度真實性，與 slow path 的 force_refresh。"""

import asyncio
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.unified_terminal import radar_data
from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.radar_data import _KvSnapshot
from market_analysis.index_microstructure import (
    _GEX_SWR_REFRESH_BACKOFF_SECONDS,
    _empty_gex_fallback,
)

_SQZ = {"momentum": 1.0, "direction": "🟢", "is_squeezing": False}


@pytest.fixture(autouse=True)
def _isolated_swr_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    # 快速與慢速路徑都會寫入模組全域去重集合；任務若在啟動前被取消，鍵會殘留到
    # 同一 worker 的後續測試，故每個測試換成新集合。
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", set())
    # GEX 自癒冷卻同為模組全域狀態，逐測試重置。
    monkeypatch.setattr(
        "cogs.unified_terminal.radar_data._gex_revalidate_last_attempt", {}
    )
    # 逾期 UOA 重抓、Max Pain 退避與 edge GEX 探看的狀態同樣逐測試重置。
    mod = "cogs.unified_terminal.radar_data."
    monkeypatch.setattr(mod + "_active_uoa_overdue", set())
    monkeypatch.setattr(mod + "_uoa_overdue_last_attempt", {})
    monkeypatch.setattr(mod + "_UOA_OVERDUE_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(mod + "_mp_revalidate_failed_at", {})
    mi = "market_analysis.index_microstructure."
    monkeypatch.setattr(mi + "_gex_edge_peek_last_attempt", {})
    monkeypatch.setattr(mi + "_gex_edge_peek_paused_until", 0.0)


def _rows(
    radar: Optional[dict[str, Any]] = None,
    radar_age_s: Optional[float] = 60.0,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, tuple[Any, Optional[datetime]]]:
    now = datetime.now(timezone.utc)
    rows: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100}], now),
    }
    if radar is not None:
        rows["radar_terminal_NVDA"] = (
            radar,
            now - timedelta(seconds=radar_age_s) if radar_age_s is not None else None,
        )
    for k, v in (extra or {}).items():
        rows[k] = (v, now)
    return rows


async def _run_fast(
    rows: dict[str, tuple[Any, Optional[datetime]]],
    market_cache: Optional[dict[str, Any]] = None,
    session_fresh: Any = None,
    history_side_effects: Optional[dict[str, Any]] = None,
    revalidate: Optional[AsyncMock] = None,
) -> Any:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = revalidate or AsyncMock()  # type: ignore[method-assign]
    he = history_side_effects or {}
    with ExitStack() as st:
        st.enter_context(
            patch(
                "services.market_data_service.get_quote",
                return_value={"c": 150.0, "volume": 1000},
            )
        )
        st.enter_context(
            patch(
                "cogs.unified_terminal.radar_data._load_symbol_caches",
                return_value=(_KvSnapshot(rows), market_cache, dict(_SQZ)),
            )
        )
        st.enter_context(
            patch(
                "market_analysis.sentiment.history_storage.get_last_stored_iv",
                side_effect=he.get("iv", lambda s: None),
            )
        )
        st.enter_context(
            patch(
                "market_analysis.sentiment.history_storage.get_last_stored_sentiment",
                side_effect=he.get("sent", lambda s, i: None),
            )
        )
        st.enter_context(
            patch(
                "market_analysis.sentiment.history_storage.get_indicator_percentile_detail",
                side_effect=he.get("pct", lambda s, i, v: None),
            )
        )
        if session_fresh is not None:
            st.enter_context(
                patch("database.cache.session_fresh_value", side_effect=session_fresh)
            )
        return await cog._fetch_sym_radar_data_fast_raw("NVDA")


@pytest.mark.asyncio
async def test_a_no_known_expiry_yields_no_month_max_pain() -> None:
    data = await _run_fast(
        _rows({"mp_near": 120.0, "mp_far": 130.0}),
        {"max_pain": 120.0, "expiry": "WEEKLY"},
    )
    assert data["month_max_pains"] == []
    assert data["max_pain"]["expiry"] is None


@pytest.mark.asyncio
async def test_b_known_expiry_yields_single_entry_without_far() -> None:
    data = await _run_fast(
        _rows({"mp_near": 120.0, "mp_far": 130.0, "mp_near_expiry": "2026-10-23"}),
        {"max_pain": 120.0, "expiry": "WEEKLY"},
    )
    assert data["month_max_pains"] == [{"expiry": "2026-10-23", "max_pain": 120.0}]
    assert data["max_pain"]["expiry"] == "2026-10-23"


@pytest.mark.asyncio
async def test_c_market_cache_max_pain_preferred_over_snapshot() -> None:
    data = await _run_fast(
        _rows({"mp_near": 120.0, "mp_near_expiry": "2026-10-23"}),
        {"max_pain": 150.0, "expiry": "WEEKLY"},
    )
    assert data["max_pain"]["max_pain"] == 150.0
    # 數值與快照不同，不得沿用快照的到期日
    assert data["max_pain"]["expiry"] is None
    assert data["month_max_pains"] == []


@pytest.mark.asyncio
async def test_c2_market_cache_real_expiry_is_used() -> None:
    data = await _run_fast(
        _rows({"mp_near": 120.0}), {"max_pain": 150.0, "expiry": "2026-10-30"}
    )
    assert data["month_max_pains"] == [{"expiry": "2026-10-30", "max_pain": 150.0}]


@pytest.mark.asyncio
async def test_d_uoa_fallback_carries_snapshot_age() -> None:
    rows = _rows({"uoa": [{"strike": 1}]}, radar_age_s=7200.0)
    del rows["uoa_NVDA"]
    data = await _run_fast(rows, {})
    assert data["uoa_age_seconds"] == pytest.approx(7200.0, abs=5)
    assert data["_freshness"]["uoa_age_seconds"] == pytest.approx(7200.0, abs=5)
    assert data["_freshness"]["is_any_stale"] is True


@pytest.mark.asyncio
async def test_e_walls_from_old_snapshot_are_stale() -> None:
    data = await _run_fast(
        _rows(
            {"put_wall_strike": 140.0, "call_wall_strike": 160.0, "net_gex": 5.0},
            radar_age_s=7200.0,
        ),
        {},
    )
    assert data["gex_metrics"]["put_wall"] == 140.0
    assert data["gex_metrics"]["_is_stale_cache"] is True
    assert data["gex_profile_data"]["_is_stale_cache"] is True


@pytest.mark.asyncio
async def test_e2_walls_from_fresh_snapshot_not_stale() -> None:
    data = await _run_fast(_rows({"put_wall_strike": 140.0}, radar_age_s=60.0), {})
    assert data["gex_metrics"]["_is_stale_cache"] is False


@pytest.mark.asyncio
async def test_f_stale_snapshot_hvn_not_used() -> None:
    def _sf(value: Any, updated_at: Any) -> Any:
        # 快照（dict）視為非當日有效；volume_poc 鍵（數值）有效
        return None if isinstance(value, dict) else value

    data = await _run_fast(
        _rows({"hvn_price": 111.0}, extra={"volume_poc_NVDA": 123.0}),
        {},
        session_fresh=_sf,
    )
    assert data["volume_poc"] == 123.0
    assert data["vp_data"]["hvn"] == 123.0


@pytest.mark.asyncio
async def test_f2_fresh_snapshot_hvn_used() -> None:
    data = await _run_fast(
        _rows({"hvn_price": 111.0}, extra={"volume_poc_NVDA": 123.0}),
        {},
        session_fresh=lambda v, t: v,
    )
    assert data["volume_poc"] == 111.0


@pytest.mark.asyncio
async def test_g_radar_age_seconds_exposed() -> None:
    data = await _run_fast(_rows({"mp_near": 1.0}, radar_age_s=900.0), {})
    assert data["_freshness"]["radar_age_seconds"] == pytest.approx(900.0, abs=5)
    assert data["_freshness"]["oldest_age_seconds"] >= 890

    missing = await _run_fast(_rows(None), {})
    assert missing["_freshness"]["radar_age_seconds"] is None

    no_ts = await _run_fast(_rows({"mp_near": 1.0}, radar_age_s=None), {})
    assert no_ts["_freshness"]["radar_age_seconds"] is None


@pytest.mark.asyncio
async def test_j_history_reads_run_off_event_loop() -> None:
    on_loop: list[bool] = []

    def _rec(ret: Any) -> Any:
        def _f(*a: Any) -> Any:
            on_loop.append(threading.current_thread() is threading.main_thread())
            return ret

        return _f

    await _run_fast(
        _rows({"mp_near": 1.0}),
        {},
        history_side_effects={
            "iv": _rec(0.3),
            "sent": _rec(-0.2),
            "pct": _rec(None),
        },
    )
    # last_iv、skew、skew percentile、PCR 共四次
    assert len(on_loop) == 4
    assert not any(on_loop)


# ── WEEKLY 失敗列節流 ─────────────────────────────────────────────


def _utc_ts(hours_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


async def _run_fast_with_weekly(
    monkeypatch: pytest.MonkeyPatch,
    market_cache: Optional[dict[str, Any]],
    weekly_row: Optional[dict[str, Any]],
) -> tuple[Any, AsyncMock, MagicMock]:
    """執行快速路徑並等背景任務跑完；回傳 (輸出, 重算 mock, get_market_cache mock)。"""
    # 全域去重集合可能殘留先前測試的鍵，換成新的避免誤判為「已在重算」。
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", set())
    revalidate = AsyncMock()
    before = asyncio.all_tasks()
    with patch(
        "database.market_cache.get_market_cache", return_value=weekly_row
    ) as get_mc:
        data = await _run_fast(_rows(None), market_cache, revalidate=revalidate)
    spawned = asyncio.all_tasks() - before - {asyncio.current_task()}
    if spawned:
        await asyncio.gather(*spawned)
    return data, revalidate, get_mc


@pytest.mark.parametrize("is_stale", [0, 1])
@pytest.mark.asyncio
async def test_weekly_failure_row_throttles_revalidation(
    monkeypatch: pytest.MonkeyPatch, is_stale: int
) -> None:
    _, revalidate, get_mc = await _run_fast_with_weekly(
        monkeypatch,
        None,
        {"expiry": "WEEKLY", "is_stale": is_stale, "updated_at": _utc_ts(1)},
    )
    get_mc.assert_called_once_with("NVDA", "WEEKLY")
    revalidate.assert_not_called()


@pytest.mark.parametrize(
    "weekly_row",
    [
        pytest.param(
            {"expiry": "WEEKLY", "is_stale": 0, "updated_at": _utc_ts(7)},
            id="seven_hours",
        ),
        pytest.param(
            {"expiry": "WEEKLY", "updated_at": "1970-01-01 00:00:00"}, id="epoch"
        ),
        pytest.param(None, id="no_row"),
        pytest.param({"expiry": "WEEKLY", "updated_at": "not-a-time"}, id="bad_ts"),
    ],
)
@pytest.mark.asyncio
async def test_weekly_failure_row_expired_triggers_revalidation(
    monkeypatch: pytest.MonkeyPatch, weekly_row: Optional[dict[str, Any]]
) -> None:
    _, revalidate, _ = await _run_fast_with_weekly(monkeypatch, None, weekly_row)
    revalidate.assert_awaited_once_with("NVDA", 150.0)


@pytest.mark.parametrize(
    ("hours_ago", "is_stale", "expect_revalidate"),
    [(7.0, 0, True), (1.0, 1, True), (1.0, 0, False)],
)
@pytest.mark.asyncio
async def test_weekly_failure_row_ignored_when_near_term_row_exists(
    monkeypatch: pytest.MonkeyPatch,
    hours_ago: float,
    is_stale: int,
    expect_revalidate: bool,
) -> None:
    near_row = {
        "expiry": "2026-10-30",
        "max_pain": 150.0,
        "is_stale": is_stale,
        "updated_at": _utc_ts(hours_ago),
    }
    # WEEKLY 列的新舊與近月列相反，確保結果只由近月列決定。
    weekly_row = {
        "expiry": "WEEKLY",
        "updated_at": _utc_ts(0.1 if expect_revalidate else 7),
    }
    _, revalidate, get_mc = await _run_fast_with_weekly(
        monkeypatch, near_row, weekly_row
    )
    get_mc.assert_not_called()
    assert revalidate.await_count == int(expect_revalidate)


@pytest.mark.asyncio
async def test_weekly_failure_row_values_not_in_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weekly_row = {
        "expiry": "WEEKLY",
        "max_pain": 123.0,
        "expected_move_lower": 90.0,
        "expected_move_upper": 110.0,
        "is_stale": 1,
        "is_degraded": 1,
        "circuit_breaker_triggered": 1,
        "calculation_mode": "Volume",
        "previous_call_wall": 170.0,
        "previous_put_wall": 130.0,
        "updated_at": _utc_ts(1),
    }
    data, _, _ = await _run_fast_with_weekly(monkeypatch, None, weekly_row)

    assert data["max_pain"] == {
        "max_pain": None,
        "expiry": None,
        "distance_pct": 0.0,
        "is_stale": False,
        "calculation_mode": "OI",
        "is_degraded": False,
        "circuit_breaker_triggered": False,
        "updated_at": None,
    }
    assert data["iv_metrics"]["expected_move_lower"] == 0.0
    assert data["iv_metrics"]["expected_move_upper"] == 0.0
    assert data["_freshness"]["mp_age_seconds"] is None
    assert data["month_max_pains"] == []
    assert data["previous_call_wall"] == 0.0
    assert data["previous_put_wall"] == 0.0


# ── slow path ────────────────────────────────────────────────────


async def _run_slow(
    mp_data: dict[str, Any],
    force_refresh: bool = False,
    squeeze_row: Optional[dict[str, Any]] = None,
    gex: Optional[dict[str, Any]] = None,
    uoa_error: Optional[Exception] = None,
) -> dict[str, Any]:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    df = pd.DataFrame(
        {
            "Close": [100.0] * 30,
            "High": [105.0] * 30,
            "Low": [95.0] * 30,
            "Volume": [1000.0] * 30,
        }
    )
    saved: dict[str, Any] = {}

    async def _save_kv(k: str, v: Any) -> None:
        saved[k] = v

    se = "market_analysis.sentiment_engine.SentimentEngine."
    with ExitStack() as st:
        mocks: dict[str, Any] = {}
        st.enter_context(
            patch(
                "services.market_data_service.get_quote",
                return_value={"c": 100.0, "volume": 1000},
            )
        )
        st.enter_context(
            patch("services.market_data_service.get_history_df", return_value=df)
        )
        st.enter_context(
            patch(
                "services.market_data_service.get_all_option_expiries",
                return_value=[],
            )
        )
        st.enter_context(
            patch("database.squeeze_cache.get_squeeze_cache", return_value=squeeze_row)
        )
        mocks["save_sqz"] = st.enter_context(
            patch("database.squeeze_cache.save_squeeze_cache", new=AsyncMock())
        )
        mocks["psq"] = st.enter_context(
            patch("market_analysis.psq_engine.analyze_psq", return_value=None)
        )
        st.enter_context(
            patch(
                "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
                return_value={"put_wall": 90.0, "call_wall": 110.0}
                if gex is None
                else gex,
            )
        )
        st.enter_context(
            patch("market_analysis.atr_utils.fetch_atr_15m", return_value=None)
        )
        st.enter_context(
            patch(
                se + "detect_uoa_with_physical_caps",
                return_value=([], []),
                side_effect=uoa_error,
            )
        )
        st.enter_context(patch(se + "calculate_pcr", return_value={}))
        st.enter_context(patch(se + "calculate_skew", return_value={"skew": None}))
        mocks["iv"] = st.enter_context(
            patch(se + "fetch_and_calculate_iv_metrics", return_value=None)
        )
        st.enter_context(patch(se + "get_expected_move", return_value={}))
        mocks["mp"] = st.enter_context(
            patch(se + "get_unified_max_pain", return_value=mp_data)
        )
        mocks["save_mc"] = st.enter_context(
            patch("database.market_cache.save_wall_levels", new=AsyncMock())
        )
        st.enter_context(
            patch("database.market_cache.get_market_cache", return_value={})
        )
        st.enter_context(patch("database.cache.save_kv_cache", side_effect=_save_kv))
        st.enter_context(
            patch("database.cache.get_kv_cache_with_age", return_value=(None, 0.0))
        )
        st.enter_context(
            patch("database.cache.get_kv_cache_session_fresh", return_value=None)
        )
        result = await cog._fetch_sym_radar_data_slow_raw(
            "NVDA", force_refresh=force_refresh
        )
    return {
        "result": result,
        "saved": saved,
        "revalidate": cog._async_revalidate_market_cache,
        **mocks,
    }


@pytest.mark.asyncio
async def test_h_slow_path_writes_walls_only_not_max_pain_row() -> None:
    """D3：慢速路徑只經 save_wall_levels 寫牆位，不得再以 save_market_cache 刷新
    updated_at／reference_spot_price（否則 Max Pain 6h TTL 與 2% 基準失效）。"""
    r = await _run_slow(
        {
            "max_pain": 100.0,
            "expiry": "2026-10-23",
            "is_stale": True,
            "is_degraded": True,
            "calculation_mode": "Volume",
        }
    )
    r["save_mc"].assert_awaited_once()
    kwargs = r["save_mc"].call_args.kwargs
    assert set(kwargs) <= {"call_wall", "put_wall"}
    assert r["saved"]["radar_terminal_NVDA"]["mp_near_expiry"] == "2026-10-23"


@pytest.mark.asyncio
async def test_i_slow_path_weekly_expiry_stored_as_none() -> None:
    r = await _run_slow({"max_pain": 100.0, "expiry": "WEEKLY"})
    assert r["saved"]["radar_terminal_NVDA"]["mp_near_expiry"] is None


@pytest.mark.asyncio
async def test_k_force_refresh_forces_recompute() -> None:
    sqz = {"momentum": 1.0, "direction": "🟢", "is_squeezing": False}
    forced = await _run_slow({"max_pain": 100.0}, force_refresh=True, squeeze_row=sqz)
    forced["mp"].assert_awaited_once_with("NVDA", force_refresh=True)
    forced["iv"].assert_awaited_once_with("NVDA", force_refresh=True)
    forced["psq"].assert_called()

    default = await _run_slow({"max_pain": 100.0}, squeeze_row=sqz)
    default["mp"].assert_awaited_once_with("NVDA")
    default["iv"].assert_awaited_once_with("NVDA")
    default["psq"].assert_not_called()


@pytest.mark.asyncio
async def test_k2_force_refresh_uses_distinct_single_flight_key() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    keys: list[str] = []

    async def _run(key: str, fn: Any, *a: Any, **kw: Any) -> str:
        keys.append(key)
        return "ok"

    with patch("services.single_flight.SingleFlightManager.run", side_effect=_run):
        await cog._fetch_sym_radar_data_slow("NVDA")
        await cog._fetch_sym_radar_data_slow("NVDA", force_refresh=True)
    assert len(set(keys)) == 2


# ── slow path 背景重算去重 ────────────────────────────────────────

_STALE_MP: dict[str, Any] = {"max_pain": 100.0, "is_stale": True}


async def _drain_loop() -> None:
    """讓出數次 event loop，使已排程的背景重算任務跑完。"""
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_slow_path_stale_revalidation_skips_when_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = {"mc_NVDA"}
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", active)
    r = await _run_slow(dict(_STALE_MP))
    await _drain_loop()
    r["revalidate"].assert_not_awaited()
    # 在途鍵屬於另一個重算任務，不得被移除
    assert active == {"mc_NVDA"}


@pytest.mark.asyncio
async def test_slow_path_stale_revalidation_scheduled_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active: set[str] = set()
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", active)
    r = await _run_slow(dict(_STALE_MP))
    await _drain_loop()
    r["revalidate"].assert_awaited_once_with("NVDA", 100.0)
    assert "mc_NVDA" not in active


@pytest.mark.asyncio
async def test_slow_path_stale_revalidation_not_triggered_when_fresh() -> None:
    r = await _run_slow({"max_pain": 100.0, "is_stale": False})
    await _drain_loop()
    r["revalidate"].assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_path_stale_revalidation_uses_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acquired: list[None] = []

    class _CountingSemaphore(asyncio.Semaphore):
        async def acquire(self) -> Any:
            acquired.append(None)
            return await super().acquire()

    monkeypatch.setattr(
        "cogs.unified_terminal.radar_data._SWR_REVALIDATE_SEM", _CountingSemaphore(3)
    )
    r = await _run_slow(dict(_STALE_MP))
    await _drain_loop()
    r["revalidate"].assert_awaited_once()
    assert len(acquired) == 1


# ── 盤中 GEX／UOA 新鮮度管線 ─────────────────────────────────────


@contextmanager
def _rth_patches(gex_fetch: AsyncMock) -> Iterator[None]:
    """固定為盤中時段，並隔離背景任務與 VWAP／PSQ matrix 的對外呼叫。"""
    mi = "market_analysis.index_microstructure."
    with (
        patch(mi + "_gex_session_is_regular", return_value=True),
        patch(mi + "fetch_symbol_gex_metrics", new=gex_fetch),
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


def _gex_row(data: dict[str, Any], ts: float) -> dict[str, Any]:
    return {"gex_metrics_NVDA": {"data": data, "data_timestamp": ts}}


@pytest.mark.asyncio
async def test_rth_missing_gex_sets_flag_and_triggers_swr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active: set[str] = set()
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", active)
    fetch = AsyncMock(side_effect=RuntimeError("edge 離線"))
    with _rth_patches(fetch):
        data = await _run_fast(_rows(None), {})
        await _drain_loop()
        assert data["gex_missing"] is True
        fetch.assert_awaited_once_with("NVDA")
        # 失敗後仍須釋放去重鍵
        assert "gex_NVDA" not in active

        # 已在途者不重複發動（先清掉冷卻，單獨驗證在途去重）
        radar_data._gex_revalidate_last_attempt.clear()
        active.add("gex_NVDA")
        await _run_fast(_rows(None), {})
        await _drain_loop()
        fetch.assert_awaited_once()

        partial = await _run_fast(_rows({"put_wall_strike": 95.0}), {})
        assert partial["gex_missing"] is False


@pytest.mark.asyncio
async def test_rth_zeroed_radar_snapshot_is_missing_and_respects_cooldown() -> None:
    """慢速路徑在 GEX 失敗時把全零值寫入雷達快照，快照雖新鮮仍屬缺值。"""
    zeroed = {"put_wall_strike": 0.0, "call_wall_strike": 0.0, "net_gex": 0.0}
    fetch = AsyncMock(return_value=_empty_gex_fallback())
    with _rth_patches(fetch):
        data = await _run_fast(_rows(zeroed), {})
        await _drain_loop()
        assert data["gex_missing"] is True
        fetch.assert_awaited_once_with("NVDA")

        # 冷卻期內不重抓
        again = await _run_fast(_rows(zeroed), {})
        await _drain_loop()
        assert again["gex_missing"] is True
        fetch.assert_awaited_once()

        # 冷卻期滿後重新發動
        radar_data._gex_revalidate_last_attempt["gex_NVDA"] -= (
            _GEX_SWR_REFRESH_BACKOFF_SECONDS + 1.0
        )
        await _run_fast(_rows(zeroed), {})
        await _drain_loop()
        assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_rth_uoa_cold_cache_sets_uoa_unpolled_not_fetch_failed() -> None:
    rows = _rows(None)
    del rows["uoa_NVDA"]
    detect = AsyncMock(return_value=[])
    with (
        _rth_patches(AsyncMock(return_value={})),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa", new=detect
        ),
        patch("database.cache.save_kv_cache", new=AsyncMock()),
    ):
        data = await _run_fast(rows, {})
        await _drain_loop()
    assert data["uoa_unpolled"] is True
    assert data["uoa_fetch_failed"] is False
    detect.assert_awaited_once_with("NVDA", strict=True)


@pytest.mark.asyncio
async def test_stale_gex_with_data_ts_preserves_age() -> None:
    now = time.time()
    stale = {
        "put_wall": 140.0,
        "_is_stale_cache": True,
        "_data_ts": now - 4000.0,
    }
    with _rth_patches(AsyncMock(return_value={})):
        data = await _run_fast(_rows(None, extra=_gex_row(stale, now)), {})
        await _drain_loop()
    assert data["_freshness"]["gex_age_seconds"] == pytest.approx(4000.0, abs=5)
    assert data["gex_metrics"]["_is_stale_cache"] is True

    # 部分欄位取自快照時取兩者較舊者；快照年齡不明則整體不明
    radar = {"call_wall_strike": 160.0}
    for radar_age, expected in ((9000.0, 9000.0), (60.0, 4000.0), (None, None)):
        with _rth_patches(AsyncMock(return_value={})):
            mixed = await _run_fast(
                _rows(radar, radar_age_s=radar_age, extra=_gex_row(stale, now)), {}
            )
            await _drain_loop()
        age = mixed["_freshness"]["gex_age_seconds"]
        if expected is None:
            assert age is None
        else:
            assert age == pytest.approx(expected, abs=5)


@pytest.mark.asyncio
async def test_slow_path_sets_gex_missing_and_uoa_unpolled_false() -> None:
    present = (await _run_slow({"max_pain": 100.0}))["result"]
    assert present["gex_missing"] is False
    assert present["uoa_unpolled"] is False
    assert present["uoa_fetch_failed"] is False

    missing = (
        await _run_slow(
            {"max_pain": 100.0},
            gex=_empty_gex_fallback(),
            uoa_error=RuntimeError("失敗"),
        )
    )["result"]
    assert missing["gex_missing"] is True
    assert missing["uoa_unpolled"] is False
    assert missing["uoa_fetch_failed"] is True

    partial = (await _run_slow({"max_pain": 100.0}, gex={"put_wall": 95.0}))["result"]
    assert partial["gex_missing"] is False


@pytest.mark.asyncio
async def test_exact_1800_age_not_marked_stale() -> None:
    now = time.time()
    fetch = AsyncMock(return_value={})
    with (
        _rth_patches(fetch),
        patch("time.time", return_value=now),
        patch.object(
            _KvSnapshot,
            "get_with_age",
            lambda self, key: (self.get(key), 1800.0 if self.get(key) else None),
        ),
    ):
        data = await _run_fast(
            _rows(None, extra=_gex_row({"put_wall": 140.0}, now - 1800.0)), {}
        )
        await _drain_loop()
    assert data["gex_metrics"]["_is_stale_cache"] is False
    assert data["_freshness"]["is_any_stale"] is False
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_radar_snapshot_at_exact_max_age_is_fresh() -> None:
    radar = {"put_wall_strike": 140.0, "call_wall_strike": 160.0, "net_gex": 5.0}
    with patch.object(
        _KvSnapshot,
        "get_with_age",
        lambda self, key: (self.get(key), 1800.0 if self.get(key) else None),
    ):
        data = await _run_fast(_rows(radar), {})
    # 由快照回退的牆位沿用快照新鮮度，恰好 1800 秒不算過期
    assert data["gex_metrics"]["put_wall"] == 140.0
    assert data["gex_metrics"]["_is_stale_cache"] is False
    assert data["gex_profile_data"]["_is_stale_cache"] is False
