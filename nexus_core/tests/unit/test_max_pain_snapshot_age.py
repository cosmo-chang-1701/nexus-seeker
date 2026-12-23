"""Max Pain 的 data_as_of 與 max_cache_age_s。全程離線。"""

import asyncio
import time
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from market_analysis.sentiment import max_pain as mp
from services.market_data_service import options as opt
from services.single_flight import SingleFlightManager


def _frames() -> Dict[str, Any]:
    strikes = [90.0, 95.0, 100.0, 105.0, 110.0]
    df = pd.DataFrame(
        {"strike": strikes, "openInterest": [100.0] * 5, "volume": [10.0] * 5}
    )
    return {"calls": df.copy(), "puts": df.copy(), "underlying": None}


class _Chain:
    def __init__(self, snapshot_ts: Optional[float]) -> None:
        f = _frames()
        self.calls = f["calls"]
        self.puts = f["puts"]
        self.underlying = None
        if snapshot_ts is not None:
            self.snapshot_ts = snapshot_ts


@pytest.fixture
def kv() -> Iterator[Dict[str, Any]]:
    store: Dict[str, Any] = {}

    async def _save(key: str, value: Any, *a: Any, **k: Any) -> None:
        store[key] = value

    def _get(key: str, *a: Any, **k: Any) -> Any:
        return store.get(key)

    with (
        patch("database.cache.get_kv_cache", _get),
        patch("database.cache.save_kv_cache", _save),
    ):
        yield store


@pytest.fixture(autouse=True)
def _env() -> Iterator[None]:
    SingleFlightManager._active_tasks.clear()
    with (
        patch.object(
            mp.market_data_service, "get_quote", AsyncMock(return_value={"c": 100.0})
        ),
        patch.object(
            mp.market_data_service, "get_stock_splits", AsyncMock(return_value=None)
        ),
    ):
        yield
    SingleFlightManager._active_tasks.clear()


# 最近一次 _raw() 抓鏈的呼叫參數（有型別的模組層 holder）
_LAST_CALL: List[Any] = []


async def _raw(chain: Any, **kw: Any) -> Dict[str, Any]:
    getter = AsyncMock(return_value=chain)
    with patch.object(mp.market_data_service, "get_option_chain", getter):
        res = await mp._calculate_max_pain_raw("AAPL", "2027-01-15", **kw)
    _LAST_CALL.clear()
    _LAST_CALL.append(getter.call_args)
    return res


@pytest.mark.asyncio
async def test_snapshot_chain_data_as_of_equals_snapshot_ts(kv: Dict[str, Any]) -> None:
    res = await _raw(_Chain(time.time() - 900))
    assert "error" not in res
    assert res["data_as_of"] == pytest.approx(time.time() - 900, abs=5)


@pytest.mark.asyncio
async def test_live_chain_data_as_of_is_now(kv: Dict[str, Any]) -> None:
    res = await _raw(_Chain(None))
    assert res["data_as_of"] == pytest.approx(time.time(), abs=5)


@pytest.mark.asyncio
async def test_kv_hit_without_age_cap_keeps_old_behavior(kv: Dict[str, Any]) -> None:
    await _raw(_Chain(time.time() - 900))
    getter = AsyncMock(return_value=_Chain(None))
    with patch.object(mp.market_data_service, "get_option_chain", getter):
        res = await mp._calculate_max_pain_raw("AAPL", "2027-01-15")
    getter.assert_not_called()
    assert res["data_as_of"] == pytest.approx(time.time() - 900, abs=5)


@pytest.mark.asyncio
async def test_kv_rejected_when_too_old(kv: Dict[str, Any]) -> None:
    await _raw(_Chain(time.time() - 900))
    res = await _raw(_Chain(None), max_cache_age_s=300.0)
    assert res["data_as_of"] == pytest.approx(time.time(), abs=5)
    assert _LAST_CALL[0].kwargs["force_live"] is False


@pytest.mark.asyncio
async def test_kv_accepted_when_fresh_enough(kv: Dict[str, Any]) -> None:
    await _raw(_Chain(time.time() - 900))
    getter = AsyncMock(return_value=_Chain(None))
    with patch.object(mp.market_data_service, "get_option_chain", getter):
        res = await mp._calculate_max_pain_raw(
            "AAPL", "2027-01-15", max_cache_age_s=1800.0
        )
    getter.assert_not_called()
    assert res["data_as_of"] == pytest.approx(time.time() - 900, abs=5)


@pytest.mark.asyncio
async def test_kv_without_data_as_of_rejected(kv: Dict[str, Any]) -> None:
    res0 = await _raw(_Chain(None))
    for k in list(kv):
        kv[k] = {x: y for x, y in kv[k].items() if x != "data_as_of"}
    assert res0
    res = await _raw(_Chain(None), max_cache_age_s=1800.0)
    assert _LAST_CALL[0].kwargs["force_live"] is False
    assert res["data_as_of"] == pytest.approx(time.time(), abs=5)


def _unified_patches(market_cache: Any) -> List[Any]:
    return [
        patch("database.get_market_cache", market_cache),
        patch("database.save_market_cache", AsyncMock()),
        patch.object(
            mp,
            "fetch_and_calculate_iv_metrics",
            AsyncMock(return_value=None),
        ),
        patch.object(
            mp.IVContext,
            "get_expected_move",
            AsyncMock(
                return_value={"expected_move_lower": 90, "expected_move_upper": 110}
            ),
        ),
    ]


@pytest.mark.asyncio
async def test_unified_returns_snapshot_data_as_of_from_kv(
    kv: Dict[str, Any],
) -> None:
    snap_ts = time.time() - 900
    reads: List[Any] = []

    def _mc(*a: Any, **k: Any) -> Any:
        reads.append(a)
        return None

    getter = AsyncMock(return_value=_Chain(snap_ts))
    ps = _unified_patches(_mc)
    with (
        ps[0],
        ps[1],
        ps[2],
        ps[3],
        patch.object(mp.market_data_service, "get_option_chain", getter),
    ):
        first = await mp.get_unified_max_pain(
            "AAPL", "2027-01-15", max_cache_age_s=3600.0
        )
        second = await mp.get_unified_max_pain(
            "AAPL", "2027-01-15", max_cache_age_s=3600.0
        )
    assert first["data_as_of"] == pytest.approx(snap_ts, abs=1)
    assert second["data_as_of"] == pytest.approx(snap_ts, abs=1)
    assert getter.call_count == 1
    # 設定 max_cache_age_s 時不得讀 market_cache
    assert reads == []


@pytest.mark.asyncio
async def test_unified_all_paths_have_data_as_of(kv: Dict[str, Any]) -> None:
    cache_row = {
        "reference_spot_price": 100.0,
        "is_stale": 0,
        "max_pain": 100.0,
        "circuit_breaker_triggered": 0,
        "updated_at": "2020-01-01 00:00:00",
        "expiry": "2027-01-15",
    }

    def _mc(*a: Any, **k: Any) -> Any:
        return dict(cache_row)

    ps = _unified_patches(_mc)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 5))
    cache_row["updated_at"] = now_str
    with ps[0], ps[1], ps[2], ps[3]:
        hit = await mp.get_unified_max_pain("AAPL", "2027-01-15")
    assert hit["fallback_source"] is None
    assert hit["data_as_of"] == pytest.approx(mp._utc_str_to_epoch(now_str), abs=1)

    SingleFlightManager._active_tasks.clear()
    with (
        ps[0],
        ps[1],
        ps[2],
        ps[3],
        patch.object(
            mp, "_calculate_max_pain_raw", AsyncMock(return_value={"error": "x"})
        ),
    ):
        fb = await mp.get_unified_max_pain("AAPL", "2027-01-15", force_refresh=True)
    assert fb["fallback_source"] == "SQLite"
    assert fb["data_as_of"] is not None

    SingleFlightManager._active_tasks.clear()
    with (
        patch("database.get_market_cache", lambda *a, **k: None),
        ps[1],
        ps[2],
        ps[3],
        patch.object(
            mp, "_calculate_max_pain_raw", AsyncMock(return_value={"error": "x"})
        ),
    ):
        none_res = await mp.get_unified_max_pain("AAPL", "2027-01-15")
    assert "data_as_of" in none_res and none_res["data_as_of"] is None


@pytest.mark.asyncio
async def test_unified_age_cap_skips_market_cache_hit(kv: Dict[str, Any]) -> None:
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 5))
    row = {
        "reference_spot_price": 100.0,
        "is_stale": 0,
        "max_pain": 100.0,
        "circuit_breaker_triggered": 0,
        "updated_at": now_str,
    }
    ps = _unified_patches(lambda *a, **k: dict(row))
    getter = AsyncMock(return_value=_Chain(None))
    with (
        ps[0],
        ps[1],
        ps[2],
        ps[3],
        patch.object(mp.market_data_service, "get_option_chain", getter),
    ):
        res = await mp.get_unified_max_pain("AAPL", "2027-01-15", max_cache_age_s=600.0)
    assert getter.call_count == 1
    assert res["fallback_source"] is None


@pytest.mark.asyncio
async def test_singleflight_separates_scope_and_non_scope(kv: Dict[str, Any]) -> None:
    gate = asyncio.Event()
    calls: List[bool] = []

    async def _raw_fake(*a: Any, **k: Any) -> Dict[str, Any]:
        calls.append(True)
        await gate.wait()
        return {"error": "x"}

    ps = _unified_patches(lambda *a, **k: None)

    async def _in_scope() -> Dict[str, Any]:
        with opt.x_scope_chain_sharing():
            return await mp.get_unified_max_pain(
                "AAPL", "2027-01-15", force_refresh=True
            )

    async def _out_scope() -> Dict[str, Any]:
        return await mp.get_unified_max_pain("AAPL", "2027-01-15", force_refresh=True)

    with ps[0], ps[1], ps[2], ps[3], patch.object(
        mp, "_calculate_max_pain_raw", _raw_fake
    ):
        t1 = asyncio.create_task(_in_scope())
        t2 = asyncio.create_task(_out_scope())
        try:
            # gate 保持關閉，直到兩個呼叫都進到 _raw_fake；key 相同時 calls 會卡在 1
            deadline = time.monotonic() + 3.0
            while len(calls) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            assert len(calls) == 2
            keys = [
                k
                for k in SingleFlightManager._active_tasks
                if str(k).startswith("max_pain_calc_")
            ]
            assert len(keys) == 2
            assert sum("|xs" in str(k) for k in keys) == 1
        finally:
            gate.set()
            await asyncio.gather(t1, t2)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
async def test_non_finite_age_cap_treated_as_none(
    kv: Dict[str, Any], bad: float
) -> None:
    ps = _unified_patches(lambda *a, **k: None)
    getter = AsyncMock(return_value=_Chain(None))
    with (
        ps[0],
        ps[1],
        ps[2],
        ps[3],
        patch.object(mp.market_data_service, "get_option_chain", getter),
    ):
        res = await mp.get_unified_max_pain("AAPL", "2027-01-15", max_cache_age_s=bad)
    assert "data_as_of" in res


@pytest.mark.asyncio
@pytest.mark.parametrize("has_old_cache", [False, True])
async def test_swr_stale_returns_carry_data_as_of(
    kv: Dict[str, Any], has_old_cache: bool
) -> None:
    old = {"max_pain": 100.0} if has_old_cache else None
    snap_ts = time.time() - 900
    with (
        patch.object(mp, "_calculate_max_pain_with_weights", return_value=200.0),
        patch(
            "services.market_data_service.check_and_reconcile_max_pain_anomaly",
            AsyncMock(),
        ),
        patch("database.get_market_cache", lambda *a, **k: old),
    ):
        res = await _raw(_Chain(snap_ts))
    assert res["is_stale"] is True
    assert "data_as_of" in res
    if has_old_cache:
        assert res["data_as_of"] is None
    else:
        assert res["data_as_of"] == pytest.approx(snap_ts, abs=1)
