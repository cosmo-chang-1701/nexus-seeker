"""/x 範圍內 force_live 期權鏈 90 秒共用；範圍外行為不變。"""

import asyncio
from typing import Any, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from services.market_data_service import options as opt
from services.market_data_service.caches import (
    _option_chain_cache,
    _x_scope_chain_cache,
)
from services.single_flight import SingleFlightManager

_FETCH = "services.market_data_service.options._fetch_option_chain_raw"
_QUOTE = "services.market_data_service.get_quote"


def _chain() -> opt.OptionChainData:
    calls = pd.DataFrame({"strike": [100.0], "openInterest": [10.0]})
    puts = pd.DataFrame({"strike": [100.0], "openInterest": [20.0]})
    return opt.OptionChainData(calls=calls, puts=puts, underlying={"x": 1})


class _Fake:
    def __init__(self, result: Any = "default") -> None:
        self.calls: List[Tuple[str, str, bool]] = []
        self.result = result

    async def __call__(self, symbol: str, expiry: str, force_live: bool) -> Any:
        self.calls.append((symbol, expiry, force_live))
        await asyncio.sleep(0)
        if self.result == "default":
            return _chain()
        return self.result


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    _option_chain_cache.clear()
    _x_scope_chain_cache.clear()
    SingleFlightManager._active_tasks.clear()
    with patch(_QUOTE, new=AsyncMock(return_value={"c": 100.0})):
        yield
    _option_chain_cache.clear()
    _x_scope_chain_cache.clear()
    SingleFlightManager._active_tasks.clear()


async def _get(force_live: bool = True) -> Optional[Any]:
    return await opt.get_option_chain("AAPL", "2027-01-15", force_live=force_live)


@pytest.mark.asyncio
async def test_in_scope_sequential_fetches_once() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        await _get()
        await _get()
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_in_scope_gather_fetches_once() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        await asyncio.gather(_get(), _get())
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_out_of_scope_sequential_fetches_twice() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake):
        await _get()
        await _get()
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_reuse_expires_after_90_seconds() -> None:
    fake = _Fake()
    t = [1000.0]
    with (
        patch(_FETCH, new=fake),
        patch("services.market_data_service.options.time.time", lambda: t[0]),
        opt.x_scope_chain_sharing(),
    ):
        await _get()
        t[0] += 91.0
        await _get()
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_two_scopes_fetch_separately() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake):
        with opt.x_scope_chain_sharing():
            await _get()
        with opt.x_scope_chain_sharing():
            await _get()
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_nested_scope_reuses_outer_id() -> None:
    with opt.x_scope_chain_sharing():
        outer = opt.current_x_scope_id()
        with opt.x_scope_chain_sharing():
            assert opt.current_x_scope_id() == outer
    assert opt.current_x_scope_id() is None


@pytest.mark.asyncio
async def test_in_scope_non_live_does_not_read_scope_cache() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        await _get(force_live=True)
        _option_chain_cache.clear()
        await _get(force_live=False)
    assert [c[2] for c in fake.calls] == [True, False]


@pytest.mark.asyncio
async def test_child_task_inherits_scope() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        await _get()
        await asyncio.create_task(_get())
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_returned_dataframe_is_copy() -> None:
    fake = _Fake()
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        first = await _get()
        assert first is not None
        first.calls.loc[0, "openInterest"] = 999.0
        second = await _get()
    assert second is not None
    assert second.calls.loc[0, "openInterest"] == 10.0


@pytest.mark.asyncio
async def test_none_result_not_cached() -> None:
    fake = _Fake(result=None)
    with patch(_FETCH, new=fake), opt.x_scope_chain_sharing():
        assert await _get() is None
        assert await _get() is None
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_edge_snapshot_returns_snapshot_ts() -> None:
    raw = _chain()
    snap = opt._EdgeSnapshotChainData(
        calls=raw.calls, puts=raw.puts, underlying=raw.underlying
    )
    snap.snapshot_ts = 1234.5
    fake = _Fake(result=snap)
    with patch(_FETCH, new=fake):
        res = await _get(force_live=False)
    assert isinstance(res, opt._EdgeSnapshotChainData)
    assert res.snapshot_ts == 1234.5
