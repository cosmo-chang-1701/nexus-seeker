"""Gamma 市場掃描、WS 訂閱上限與連線參數。"""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import polymarket_service as poly_mod
from services.polymarket_service import PolymarketService


@pytest.fixture
def poly_service() -> PolymarketService:
    return PolymarketService(MagicMock())


def _market(index: int, **overrides: Any) -> dict[str, Any]:
    market: dict[str, Any] = {
        "question": f"Will the Fed cut rates in scenario {index}?",
        "conditionId": f"cond-{index}",
        "clobTokenIds": json.dumps([f"{index}-yes", f"{index}-no"]),
        "outcomes": json.dumps(["Yes", "No"]),
        "outcomePrices": json.dumps(["0.6", "0.4"]),
        "volumeNum": 1000.0,
        "slug": f"market-{index}",
        "events": [{"slug": f"event-{index}"}],
    }
    market.update(overrides)
    return market


def _response(markets: list[dict[str, Any]], status_code: int = 200) -> MagicMock:
    response = MagicMock(status_code=status_code)
    response.json.return_value = markets
    return response


async def _fetch(
    svc: PolymarketService, *responses: MagicMock
) -> tuple[list[str], AsyncMock]:
    """依序回傳指定頁面，之後一律回空頁。"""
    pages = list(responses)

    async def _request(*args: Any, **kwargs: Any) -> MagicMock:
        return pages.pop(0) if pages else _response([])

    mock = AsyncMock(side_effect=_request)
    with patch.object(poly_mod, "gated_request", mock):
        return await svc._fetch_all_active_asset_ids(), mock


async def test_every_market_on_a_page_is_kept(
    poly_service: PolymarketService,
) -> None:
    ids, _ = await _fetch(poly_service, _response([_market(i) for i in range(5)]))

    assert ids == [f"{i}-{side}" for i in range(5) for side in ("yes", "no")]
    assert len(poly_service._active_markets) == 5
    first = poly_service._active_markets[0]
    assert first["slug"] == "market-0"
    assert first["event_slug"] == "event-0"
    assert poly_service._market_cache["0-no"]["outcome"] == "No"
    assert poly_service._market_cache["cond-0"]["outcome"] == "Yes"


async def test_request_is_ordered_by_24h_volume(
    poly_service: PolymarketService,
) -> None:
    _, mock = await _fetch(poly_service, _response([_market(0)]))

    params = mock.await_args_list[0].kwargs["params"]
    assert params["order"] == "volume24hr"
    assert params["ascending"] == "false"
    assert params["limit"] == poly_mod.GAMMA_MARKETS_PAGE_SIZE
    assert mock.await_args_list[1].kwargs["params"]["offset"] == 100


async def test_subscription_is_capped_on_whole_markets(
    poly_service: PolymarketService,
) -> None:
    pages = [
        _response([_market(i) for i in range(start, start + 100)])
        for start in range(0, 500, 100)
    ]

    ids, mock = await _fetch(poly_service, *pages)

    assert len(ids) == poly_mod.POLY_WS_MAX_SUBSCRIBED_TOKENS
    assert ids == [f"{i}-{side}" for i in range(250) for side in ("yes", "no")]
    assert [m["slug"] for m in poly_service._active_markets] == [
        f"market-{i}" for i in range(250)
    ]
    assert all(len(m["tokens"]) == 2 for m in poly_service._active_markets)
    assert mock.await_count == 3
    assert len(poly_service._market_cache) <= len(ids) + 250


async def test_market_that_would_exceed_the_cap_is_not_split(
    poly_service: PolymarketService,
) -> None:
    with patch.object(poly_mod, "POLY_WS_MAX_SUBSCRIBED_TOKENS", 3):
        ids, mock = await _fetch(
            poly_service, _response([_market(0), _market(1)]), _response([_market(2)])
        )

    assert ids == ["0-yes", "0-no"]
    assert "1-yes" not in poly_service._market_cache
    assert mock.await_count == 1


async def test_irrelevant_market_is_excluded(
    poly_service: PolymarketService,
) -> None:
    nba = _market(1, question="Will the Lakers win the NBA Finals?")

    ids, _ = await _fetch(poly_service, _response([_market(0), nba, _market(2)]))

    assert ids == ["0-yes", "0-no", "2-yes", "2-no"]
    assert "1-yes" not in poly_service._market_cache


@pytest.mark.parametrize("volume", [None, "abc", "nan"])
async def test_unusable_volume_keeps_the_market(
    poly_service: PolymarketService, volume: Any
) -> None:
    ids, _ = await _fetch(poly_service, _response([_market(0, volumeNum=volume)]))

    assert ids == ["0-yes", "0-no"]
    assert poly_service._active_markets[0]["volumeNum"] == 0.0


@pytest.mark.parametrize("clob_ids", [None, "", "[]", "not-json"])
async def test_market_without_clob_token_ids_is_skipped(
    poly_service: PolymarketService, clob_ids: Any
) -> None:
    ids, _ = await _fetch(
        poly_service, _response([_market(0, clobTokenIds=clob_ids), _market(1)])
    )

    assert ids == ["1-yes", "1-no"]
    assert len(poly_service._active_markets) == 1


async def test_failed_later_page_keeps_earlier_pages(
    poly_service: PolymarketService, caplog: pytest.LogCaptureFixture
) -> None:
    ids, mock = await _fetch(
        poly_service,
        _response([_market(0)]),
        _response([], status_code=500),
        _response([_market(1)]),
    )

    assert ids == ["0-yes", "0-no"]
    assert mock.await_count == 2
    assert "HTTP 500" in caplog.text


async def test_failed_first_page_keeps_previous_markets(
    poly_service: PolymarketService,
) -> None:
    previous = [{"question": "Q", "tokens": []}]
    poly_service._active_markets = previous

    ids, _ = await _fetch(poly_service, _response([], status_code=429))

    assert ids == []
    assert poly_service._active_markets is previous
    assert len(poly_service._market_cache) == 0


async def test_duplicate_tokens_are_removed_in_stable_order(
    poly_service: PolymarketService,
) -> None:
    page = [_market(3), _market(1), _market(3), _market(2)]

    first, _ = await _fetch(poly_service, _response(page))
    second, _ = await _fetch(poly_service, _response(page))

    assert first == ["3-yes", "3-no", "1-yes", "1-no", "2-yes", "2-no"]
    assert second == first
    assert len(poly_service._active_markets) == 3
    assert len(poly_service._market_cache) == 9


async def test_gamma_parse_error_log_names_market(
    poly_service: PolymarketService, caplog: pytest.LogCaptureFixture
) -> None:
    original = poly_service._format_gamma_market

    def _format(m: dict[str, Any]) -> dict[str, Any]:
        if m["slug"] == "market-0":
            raise ValueError("boom")
        return original(m)

    page: list[Any] = [_market(0), "junk", _market(1)]
    with patch.object(poly_service, "_format_gamma_market", side_effect=_format):
        ids, _ = await _fetch(poly_service, _response(page))

    assert ids == ["1-yes", "1-no"]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 2
    assert _market(0)["question"] in errors[0]
    assert "market-0" in errors[0]
    assert "str" in errors[1]


async def test_connect_passes_enlarged_max_size(
    poly_service: PolymarketService,
) -> None:
    with patch.object(
        poly_mod.websockets, "connect", new_callable=AsyncMock
    ) as connect:
        await poly_service._connect_ws()

    connect.assert_awaited_once_with(
        poly_mod.POLY_WS_URL, max_size=poly_mod.POLY_WS_MAX_MESSAGE_BYTES
    )
    assert poly_mod.POLY_WS_MAX_MESSAGE_BYTES == 8 * 1024 * 1024


async def test_order_book_skips_invalid_levels(
    poly_service: PolymarketService,
) -> None:
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "bids": [
            {"price": "nan", "size": "1"},
            {"price": "0.3", "size": "inf"},
            {"price": "0", "size": "5"},
            {"price": "0.2"},
            {"price": "0.48", "size": "30"},
        ],
        "asks": [{"price": "bad", "size": "1"}, {"price": "0.52", "size": "25"}],
    }
    with patch.object(poly_mod, "gated_request", AsyncMock(return_value=response)):
        await poly_service._initialize_order_books(["tok"])

    book = poly_service._order_books["tok"]
    assert book.bids == {0.48: 30.0}
    assert book.asks == {0.52: 25.0}


def test_missing_outcome_prices_default_to_none(
    poly_service: PolymarketService,
) -> None:
    with_ids = poly_service._format_gamma_market(_market(0, outcomePrices="[]"))
    without_ids = poly_service._format_gamma_market(
        _market(1, clobTokenIds="[]", outcomePrices="[]")
    )
    for market in (with_ids, without_ids):
        assert [t["price"] for t in market["tokens"]] == [None, None]
