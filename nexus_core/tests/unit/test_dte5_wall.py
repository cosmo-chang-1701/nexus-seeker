"""DTE >= 5 近月 CallWall 的單元測試。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from market_analysis.push_engine.dte5_wall import (
    Dte5Wall,
    call_wall_from_gex,
    select_dte5_expiries,
)
from market_time import ny_tz
from services import market_data_service
from services.dte5_wall_service import (
    load_dte5_call_wall,
    load_entry_call_wall,
    reset_entry_wall_cache,
)

TRADE_DATE = date(2026, 12, 14)
LOGGER_NAME = "services.dte5_wall_service"


def _iso(dte: int) -> str:
    return (TRADE_DATE + timedelta(days=dte)).isoformat()


def _chain(
    *rows: tuple[float, float, float],
    snapshot_ts: float | None = None,
    quote: tuple[float, float] | None = None,
) -> SimpleNamespace:
    calls = pd.DataFrame(
        list(rows), columns=["strike", "openInterest", "impliedVolatility"]
    )
    if quote is not None:
        calls["bid"], calls["ask"] = quote
    chain = SimpleNamespace(calls=calls, puts=pd.DataFrame())
    if snapshot_ts is not None:
        chain.snapshot_ts = snapshot_ts
    return chain


@contextmanager
def _market(chains: dict[int, Any]) -> Iterator[AsyncMock]:
    """以 {DTE: 期權鏈或例外} 模擬行情服務，回傳期權鏈抓取的 mock。"""
    by_expiry = {_iso(dte): chain for dte, chain in chains.items()}

    async def _get_chain(symbol: str, expiry: str, **kwargs: Any) -> Any:
        result = by_expiry[expiry]
        if isinstance(result, Exception):
            raise result
        return result

    chain_mock = AsyncMock(side_effect=_get_chain)
    with (
        patch.object(
            market_data_service,
            "get_all_option_expiries",
            AsyncMock(return_value=list(by_expiry)),
        ),
        patch.object(market_data_service, "get_option_chain", chain_mock),
    ):
        yield chain_mock


@pytest.mark.parametrize(
    ("dte", "included"), [(4, False), (5, True), (45, True), (46, False)]
)
def test_select_expiries_dte_boundaries(dte: int, included: bool) -> None:
    assert bool(select_dte5_expiries([_iso(dte)], TRADE_DATE)) is included


def test_select_expiries_sorted_first_four_and_skips_invalid() -> None:
    texts = [_iso(40), "bad", _iso(12), _iso(5), _iso(19), _iso(26), _iso(5)]

    assert select_dte5_expiries(texts, TRADE_DATE) == tuple(
        TRADE_DATE + timedelta(days=dte) for dte in (5, 12, 19, 26)
    )


def test_call_wall_tie_takes_lower_strike() -> None:
    assert call_wall_from_gex({110.0: 5.0, 105.0: 5.0, 120.0: 1.0}, 100.0) == 105.0


def test_call_wall_without_positive_gex_is_none() -> None:
    assert call_wall_from_gex({105.0: 0.0, 95.0: 9.0}, 100.0) is None


async def test_near_expiry_wall_is_ignored() -> None:
    chains = {
        2: _chain((101.0, 1_000_000, 0.3)),
        7: _chain((110.0, 2000, 0.3), (105.0, 100, 0.3)),
    }
    with _market(chains) as chain_mock:
        wall = await load_dte5_call_wall("abc", 100.0, TRADE_DATE)

    assert wall is not None
    assert (wall.symbol, wall.call_wall, wall.spot) == ("ABC", 110.0, 100.0)
    assert wall.expiries == (TRADE_DATE + timedelta(days=7),)
    chain_mock.assert_awaited_once_with("ABC", _iso(7), prune_pct=0.35)


async def test_only_first_four_expiries_are_fetched() -> None:
    chains = {dte: _chain((105.0, 100, 0.3)) for dte in (7, 14, 21, 28)}
    chains[35] = _chain((120.0, 1_000_000, 0.3))
    with _market(chains) as chain_mock:
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert wall is not None and wall.call_wall == 105.0
    assert chain_mock.await_count == 4


async def test_gex_is_aggregated_across_expiries() -> None:
    # 110 在兩個到期日各自都不是最大，合計後才超過單一到期日的 105
    chains = {
        7: _chain((105.0, 1000, 0.3), (110.0, 4500, 0.3)),
        8: _chain((110.0, 4500, 0.3)),
    }
    with _market(chains):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert wall is not None and wall.call_wall == 110.0
    single = []
    for dte in (7, 8):
        with _market({dte: chains[dte]}):
            one = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)
        assert one is not None
        single.append(one)
    assert single[0].call_wall == 105.0
    assert wall.wall_gex > single[1].wall_gex > 0


async def test_strike_equal_to_spot_qualifies() -> None:
    with _market({7: _chain((100.0, 1000, 0.3), (110.0, 10, 0.3))}):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert wall is not None and wall.call_wall == 100.0


async def test_nan_oi_and_iv_rows_are_skipped() -> None:
    nan = float("nan")
    rows = (
        (105.0, nan, 0.3),
        (106.0, 10, nan),
        (107.0, 0, 0.3),
        (108.0, 10, 0.0),
        (nan, 1_000_000, 0.3),
        (95.0, 1_000_000, nan),
        (110.0, 100, 0.3),
    )
    with _market({7: _chain(*rows)}):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert wall is not None and wall.call_wall == 110.0


@pytest.mark.parametrize(("invalid_oi", "available"), [(20, True), (21, False)])
async def test_invalid_iv_oi_ratio_boundary(invalid_oi: int, available: bool) -> None:
    rows = ((105.0, 100 - invalid_oi, 0.3), (110.0, invalid_oi, float("nan")))
    with _market({7: _chain(*rows)}):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert (wall is not None) is available


@pytest.mark.parametrize("iv", [0.00001, 0.01])
async def test_collapsed_iv_chain_returns_none(iv: float) -> None:
    with _market({7: _chain((100.0, 1000, iv), (110.0, 1000, iv))}):
        assert await load_dte5_call_wall("ABC", 100.0, TRADE_DATE) is None


@pytest.mark.parametrize(
    ("quote", "available"),
    [((0.0, 0.0), False), ((float("nan"), 0.0), False), ((0.0, 0.5), True)],
)
async def test_unquoted_chain_returns_none(
    quote: tuple[float, float], available: bool, caplog: pytest.LogCaptureFixture
) -> None:
    chain = _chain((105.0, 100, 0.3), quote=quote)
    with _market({7: chain}), caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert (wall is not None) is available
    assert len([r for r in caplog.records if r.name == LOGGER_NAME]) == (
        0 if available else 1
    )


@pytest.mark.parametrize(("unquoted_oi", "available"), [(20, True), (21, False)])
async def test_unquoted_rows_count_as_invalid_iv(
    unquoted_oi: int, available: bool
) -> None:
    # 無報價的近價平列帶失真的低 IV，若未剔除其 gamma 會蓋過真正的牆位
    chain = _chain(
        (100.0, unquoted_oi, 0.03), (105.0, 100 - unquoted_oi, 0.3), quote=(1.0, 1.1)
    )
    chain.calls.loc[0, ["bid", "ask"]] = 0.0
    with _market({7: chain}):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert (wall.call_wall if wall else None) == (105.0 if available else None)


@pytest.mark.parametrize(
    "chains",
    [
        pytest.param({2: _chain((105.0, 100, 0.3))}, id="no_expiry"),
        pytest.param({7: _chain((95.0, 1000, 0.3))}, id="only_below_spot"),
        pytest.param({7: _chain((105.0, 100, 0.3)), 14: None}, id="chain_none"),
        pytest.param({7: _chain((105.0, 100, 0.3)), 14: _chain()}, id="chain_empty"),
        pytest.param(
            {7: _chain((105.0, 100, 0.3)), 14: _chain((105.0, 0, 0.3))},
            id="no_usable_rows",
        ),
        pytest.param(
            {7: _chain((105.0, 100, 0.3)), 14: RuntimeError("boom")},
            id="chain_raises",
        ),
    ],
)
async def test_incomplete_data_returns_none_with_one_warning(
    chains: dict[int, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with _market(chains), caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        assert await load_dte5_call_wall("ABC", 100.0, TRADE_DATE) is None

    assert len([r for r in caplog.records if r.name == LOGGER_NAME]) == 1


@pytest.mark.parametrize("spot", [0.0, -1.0, float("nan"), float("inf")])
async def test_invalid_spot_returns_none_without_requests(spot: float) -> None:
    with _market({7: _chain((105.0, 100, 0.3))}) as chain_mock:
        assert await load_dte5_call_wall("ABC", spot, TRADE_DATE) is None

    chain_mock.assert_not_awaited()


@pytest.mark.parametrize(("day_offset", "available"), [(0, True), (-1, False)])
async def test_snapshot_must_be_from_trade_date(
    day_offset: int, available: bool
) -> None:
    # 紐約時間 23:00 在 UTC 已是隔日，用以確認以紐約日期判定
    snapshot = datetime(2026, 12, 14, 23, 0, tzinfo=ny_tz) + timedelta(days=day_offset)
    chain = _chain((105.0, 100, 0.3), snapshot_ts=snapshot.timestamp())
    with _market({7: chain}):
        wall = await load_dte5_call_wall("ABC", 100.0, TRADE_DATE)

    assert (wall is not None) is available


# ── 進場／CC 用載入器（薄牆判定、短快取、缺值 fail-closed）────────────

# ADV = 1,000 萬股 × $100 = 10 億 → 門檻 1,000,000（原始尺度）＝每 1% 尺度 10,000
ADV_HISTORY = pd.DataFrame({"Close": [100.0] * 20, "Volume": [10_000_000.0] * 20})
THIN_EDGE_PER_ONE_PCT = 10_000.0


@pytest.fixture(autouse=True)
def _clear_entry_cache() -> Iterator[None]:
    reset_entry_wall_cache()
    yield
    reset_entry_wall_cache()


def _wall(call_wall: float = 110.0, wall_gex: float = 50_000.0) -> Dte5Wall:
    return Dte5Wall(
        "ABC", call_wall, wall_gex, 100.0, TRADE_DATE, (TRADE_DATE + timedelta(11),)
    )


@contextmanager
def _entry_sources(
    wall: Any, history: Any = ADV_HISTORY
) -> Iterator[tuple[AsyncMock, AsyncMock]]:
    if isinstance(wall, Exception):
        loader = AsyncMock(side_effect=wall)
    else:
        loader = AsyncMock(return_value=wall)
    daily = AsyncMock(return_value=history)
    with (
        patch("services.dte5_wall_service.load_dte5_call_wall", new=loader),
        patch.object(market_data_service, "get_history_df", new=daily),
    ):
        yield loader, daily


async def test_entry_wall_ok_names_basis() -> None:
    with _entry_sources(_wall()):
        entry = await load_entry_call_wall("abc", 100.0, TRADE_DATE)
    assert entry.status == "OK" and entry.call_wall == 110.0 and entry.gap == ""
    assert entry.basis == "DTE≥5 CallWall $110.00（彙總到期日 2026-12-25）"


@pytest.mark.parametrize(
    ("wall_gex", "status"),
    [(THIN_EDGE_PER_ONE_PCT, "OK"), (THIN_EDGE_PER_ONE_PCT - 1.0, "THIN")],
)
async def test_entry_wall_thin_threshold_uses_raw_units(
    wall_gex: float, status: str
) -> None:
    """模組 GEX 以每 1% 計，須還原成原始尺度後才與薄牆門檻比較。"""
    with _entry_sources(_wall(wall_gex=wall_gex)):
        entry = await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
    assert entry.status == status
    if status == "THIN":
        assert entry.call_wall is None and entry.basis is None
        assert "紙牆" in entry.gap


@pytest.mark.parametrize(
    ("wall", "history"),
    [
        (None, ADV_HISTORY),
        (RuntimeError("chain"), ADV_HISTORY),
        (_wall(), pd.DataFrame()),  # ADV 未知
    ],
)
async def test_entry_wall_missing_fails_closed(wall: Any, history: Any) -> None:
    with _entry_sources(wall, history):
        entry = await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
    assert entry.status == "MISSING" and entry.call_wall is None
    assert "缺值" in entry.gap


async def test_entry_wall_invalid_spot_makes_no_request() -> None:
    with _entry_sources(_wall()) as (loader, _):
        entry = await load_entry_call_wall("ABC", float("nan"), TRADE_DATE)
    assert entry.status == "MISSING"
    loader.assert_not_awaited()


async def test_entry_wall_timeout_is_missing() -> None:
    async def _slow(*args: Any) -> None:
        await asyncio.sleep(1)

    with (
        patch("services.dte5_wall_service.load_dte5_call_wall", new=_slow),
        patch("services.dte5_wall_service.ENTRY_WALL_LOAD_TIMEOUT_SECONDS", 0.01),
    ):
        entry = await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
    assert entry.status == "MISSING"


async def test_entry_wall_cache_reuse_and_invalidation() -> None:
    with _entry_sources(_wall()) as (loader, _):
        await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
        await load_entry_call_wall("ABC", 101.0, TRADE_DATE)
        assert loader.await_count == 1
        await load_entry_call_wall("ABC", 110.5, TRADE_DATE)  # 站上快取牆
        assert loader.await_count == 2
        await load_entry_call_wall("ABC", 105.0, TRADE_DATE)  # 較快取現價下跌
        assert loader.await_count == 3
        with patch("services.dte5_wall_service.ENTRY_WALL_CACHE_TTL_SECONDS", 0.0):
            await load_entry_call_wall("ABC", 105.0, TRADE_DATE)
    assert loader.await_count == 4


async def test_entry_wall_logs_success_and_failure_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    with _entry_sources(_wall()):
        await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
    with _entry_sources(None):
        await load_entry_call_wall("XYZ", 100.0, TRADE_DATE)
    assert "累計 成功 1／缺值 1／紙牆 0" in caplog.text


async def test_entry_wall_failure_is_not_shared_across_reference_prices() -> None:
    with _entry_sources(None) as (loader, _):
        await load_entry_call_wall("ABC", 100.0, TRADE_DATE)
        await load_entry_call_wall("ABC", 100.2, TRADE_DATE)
        assert loader.await_count == 1
        await load_entry_call_wall("ABC", 104.0, TRADE_DATE)
    assert loader.await_count == 2
