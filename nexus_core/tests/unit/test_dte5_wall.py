"""DTE >= 5 近月 CallWall 的單元測試。"""

from __future__ import annotations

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
    call_wall_from_gex,
    select_dte5_expiries,
)
from market_time import ny_tz
from services import market_data_service
from services.dte5_wall_service import load_dte5_call_wall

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
