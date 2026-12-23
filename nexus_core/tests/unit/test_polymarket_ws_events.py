"""Polymarket market channel 事件處理、補抓負向快取與 stop/start 世代隔離。"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import polymarket_service as poly_mod
from services.polymarket_service import OrderBook, PolymarketService


@pytest.fixture
def poly_service() -> PolymarketService:
    return PolymarketService(MagicMock())


@pytest.fixture(autouse=True)
def _memory_safe() -> Any:
    """預設記憶體安全，避免容器實際負載影響背景補抓測試。"""
    with patch("services.polymarket_service.is_memory_safe", return_value=True):
        yield


async def _drain(svc: PolymarketService) -> None:
    while svc._book_fetch_tasks:
        await asyncio.gather(*list(svc._book_fetch_tasks))


def _book(aid: str) -> OrderBook:
    ob = OrderBook(token_id=aid)
    ob.update("buy", 0.4, 10.0)
    ob.update("sell", 0.6, 20.0)
    return ob


def _change(aid: str, side: str, price: str, size: str) -> dict[str, str]:
    return {"asset_id": aid, "side": side, "price": price, "size": size}


def test_book_event_replaces_book(poly_service: PolymarketService) -> None:
    poly_service._order_books["tok"] = _book("tok")
    poly_service._handle_ws_payload(
        {
            "event_type": "book",
            "asset_id": "tok",
            "bids": [{"price": "0.48", "size": "30"}],
            "asks": [{"price": "0.52", "size": "25"}],
        }
    )
    assert poly_service._order_books["tok"].bids == {0.48: 30.0}
    assert poly_service._order_books["tok"].asks == {0.52: 25.0}


def test_book_event_skips_invalid_levels(poly_service: PolymarketService) -> None:
    poly_service._handle_ws_payload(
        {
            "event_type": "book",
            "asset_id": "tok",
            "bids": [
                {"price": "nan", "size": "1"},
                {"price": "0.3", "size": "inf"},
                {"price": "0", "size": "5"},
                {"price": "0.2"},
                {"price": "0.48", "size": "30"},
            ],
            "asks": [],
        }
    )
    assert poly_service._order_books["tok"].bids == {0.48: 30.0}


def test_book_event_without_levels_keeps_existing_book(
    poly_service: PolymarketService,
) -> None:
    poly_service._order_books["tok"] = _book("tok")
    poly_service._handle_ws_payload({"event_type": "book", "asset_id": "tok"})
    assert poly_service._order_books["tok"].bids == {0.4: 10.0}


def test_price_change_updates_multiple_assets_and_removes_level(
    poly_service: PolymarketService,
) -> None:
    poly_service._order_books["a"] = _book("a")
    poly_service._order_books["b"] = _book("b")
    poly_service._handle_ws_payload(
        {
            "event_type": "price_change",
            "price_changes": [
                _change("a", "BUY", "0.45", "7"),
                _change("b", "SELL", "0.6", "0"),
            ],
        }
    )
    assert poly_service._order_books["a"].bids == {0.4: 10.0, 0.45: 7.0}
    assert poly_service._order_books["b"].asks == {}
    assert poly_service._order_books["b"].bids == {0.4: 10.0}


@pytest.mark.parametrize(
    "change",
    [
        _change("a", "BUY", "nan", "7"),
        _change("a", "BUY", "abc", "7"),
        _change("a", "BUY", "-0.1", "7"),
        _change("a", "BUY", "0.4", "nan"),
        {"asset_id": "a", "side": "BUY", "price": "0.4"},
        _change("a", "", "0.45", "7"),
    ],
)
def test_price_change_ignores_invalid_level(
    poly_service: PolymarketService, change: dict[str, str]
) -> None:
    poly_service._order_books["a"] = _book("a")
    poly_service._handle_ws_payload(
        {"event_type": "price_change", "price_changes": [change]}
    )
    assert poly_service._order_books["a"].bids == {0.4: 10.0}
    assert poly_service._order_books["a"].asks == {0.6: 20.0}


@pytest.mark.asyncio
async def test_price_change_for_uncached_asset_fetches_without_creating_book(
    poly_service: PolymarketService,
) -> None:
    with patch.object(
        poly_service, "_initialize_order_books", new_callable=AsyncMock
    ) as mock_init:
        poly_service._handle_ws_payload(
            {
                "event_type": "price_change",
                "price_changes": [
                    _change("new", "BUY", "0.4", "7"),
                    _change("new", "SELL", "0.6", "7"),
                ],
            }
        )
        assert "new" not in poly_service._order_books
        await _drain(poly_service)
    mock_init.assert_awaited_once_with(["new"])
    assert "new" not in poly_service._order_books


def test_price_change_legacy_shape(poly_service: PolymarketService) -> None:
    poly_service._order_books["a"] = _book("a")
    poly_service._handle_ws_payload(
        {
            "event_type": "price_change",
            "asset_id": "a",
            "changes": [{"side": "SELL", "price": "0.55", "size": "3"}],
        }
    )
    assert poly_service._order_books["a"].asks == {0.6: 20.0, 0.55: 3.0}


def test_array_frame_applies_events_in_order(
    poly_service: PolymarketService,
) -> None:
    poly_service._handle_ws_payload(
        [
            {
                "event_type": "book",
                "asset_id": "a",
                "bids": [{"price": "0.4", "size": "10"}],
                "asks": [],
            },
            "junk",
            {
                "event_type": "price_change",
                "price_changes": [_change("a", "BUY", "0.41", "2")],
            },
        ]
    )
    assert poly_service._order_books["a"].bids == {0.4: 10.0, 0.41: 2.0}


def test_order_book_update_event_is_ignored(
    poly_service: PolymarketService,
) -> None:
    poly_service._order_books["a"] = _book("a")
    poly_service._handle_ws_payload(
        {
            "event_type": "order_book_update",
            "asset_id": "a",
            "side": "buy",
            "price": 0.45,
            "size": 10,
        }
    )
    assert poly_service._order_books["a"].bids == {0.4: 10.0}


_TRADE = {"event_type": "last_trade_price", "asset_id": "tok", "price": "0.5"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [MagicMock(status_code=404), RuntimeError("boom")],
    ids=["non_200", "exception"],
)
async def test_failed_book_fetch_is_not_retried_within_ttl(
    poly_service: PolymarketService, outcome: Any
) -> None:
    with patch.object(
        poly_mod, "gated_request", new_callable=AsyncMock, side_effect=[outcome] * 2
    ) as mock_request, patch.object(poly_mod, "time") as clock:
        clock.monotonic.return_value = 1000.0
        poly_service._handle_ws_payload(_TRADE)
        await _drain(poly_service)

        clock.monotonic.return_value = (
            1000.0 + poly_mod.BOOK_FETCH_NEGATIVE_TTL_SECONDS - 1
        )
        poly_service._handle_ws_payload(_TRADE)
        await _drain(poly_service)
        assert mock_request.await_count == 1

        clock.monotonic.return_value = 1000.0 + poly_mod.BOOK_FETCH_NEGATIVE_TTL_SECONDS
        poly_service._handle_ws_payload(_TRADE)
        await _drain(poly_service)
        assert mock_request.await_count == 2


@pytest.mark.asyncio
async def test_successful_book_fetch_clears_negative_entry(
    poly_service: PolymarketService,
) -> None:
    response = MagicMock(status_code=200)
    response.json.return_value = {"bids": [], "asks": []}
    poly_service._book_fetch_failed["tok"] = 0.0
    with patch.object(
        poly_mod, "gated_request", new_callable=AsyncMock, return_value=response
    ):
        await poly_service._initialize_order_books(["tok"])
    assert "tok" not in poly_service._book_fetch_failed


@pytest.mark.asyncio
async def test_old_generation_task_keeps_new_inflight_marker(
    poly_service: PolymarketService,
) -> None:
    release = asyncio.Event()

    async def _blocked_init(asset_ids: list[str]) -> None:
        await release.wait()

    with patch.object(
        poly_service, "_initialize_order_books", side_effect=_blocked_init
    ), patch.object(
        poly_service, "_monitor_loop", new_callable=AsyncMock
    ), patch.object(poly_service, "_periodic_cleanup", new_callable=AsyncMock):
        poly_service._handle_ws_payload(_TRADE)
        old_task = next(iter(poly_service._book_fetch_tasks))
        await asyncio.sleep(0)  # 讓舊任務進入抓取，取消時才會執行 finally

        poly_service.stop()
        poly_service.start()
        poly_service._handle_ws_payload(_TRADE)
        await asyncio.gather(old_task, return_exceptions=True)
        assert poly_service._book_fetch_inflight == {"tok"}

        release.set()
        await _drain(poly_service)
        assert poly_service._book_fetch_inflight == set()
        poly_service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [
        {
            "event_type": "price_change",
            "price_changes": [_change("a", "SELL", "0.6", "0")],
        },
        {"event_type": "book", "asset_id": "a", "bids": [], "asks": []},
    ],
    ids=["last_ask_removed", "empty_snapshot"],
)
async def test_snapshot_keeps_gamma_price_without_two_sided_book(
    poly_service: PolymarketService, frame: dict[str, Any]
) -> None:
    poly_service._active_markets = [
        {
            "question": "Q",
            "tokens": [{"token_id": "a", "outcome": "Yes", "price": 0.8}],
            "volumeNum": 1234.0,
            "slug": "q-slug",
            "event_slug": "q-event",
        }
    ]
    poly_service._order_books["a"] = _book("a")
    before = await poly_service.get_market_snapshot()
    assert before[0]["odds_distribution"][0]["odds"] == 0.5  # (0.4 + 0.6) / 2
    assert before[0]["volumeNum"] == 1234.0
    assert before[0]["slug"] == "q-slug"
    assert before[0]["event_slug"] == "q-event"

    poly_service._handle_ws_payload(frame)
    after = await poly_service.get_market_snapshot()
    assert after[0]["odds_distribution"][0]["odds"] == 0.8


@pytest.mark.asyncio
@pytest.mark.parametrize("had_book", [False, True], ids=["uncached", "replaced"])
async def test_rest_response_does_not_overwrite_newer_ws_book(
    poly_service: PolymarketService, had_book: bool
) -> None:
    if had_book:
        poly_service._order_books["a"] = _book("a")
    response = MagicMock(status_code=200)
    response.json.return_value = {"bids": [{"price": "0.1", "size": "1"}], "asks": []}

    async def _request(*args: Any, **kwargs: Any) -> Any:
        poly_service._handle_ws_payload(
            {
                "event_type": "book",
                "asset_id": "a",
                "bids": [{"price": "0.7", "size": "2"}],
                "asks": [],
            }
        )
        return response

    with patch.object(poly_mod, "gated_request", side_effect=_request):
        await poly_service._initialize_order_books(["a"])
    assert poly_service._order_books["a"].bids == {0.7: 2.0}


@pytest.mark.asyncio
async def test_rest_response_replaces_unchanged_book(
    poly_service: PolymarketService,
) -> None:
    poly_service._order_books["a"] = _book("a")
    response = MagicMock(status_code=200)
    response.json.return_value = {"bids": [{"price": "0.1", "size": "1"}], "asks": []}
    with patch.object(
        poly_mod, "gated_request", new_callable=AsyncMock, return_value=response
    ):
        await poly_service._initialize_order_books(["a"])
    assert poly_service._order_books["a"].bids == {0.1: 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_price",
    [None, "", "abc", "nan", True, 1.5],
    ids=["none", "empty", "non_numeric", "nan", "bool", "out_of_range"],
)
async def test_snapshot_skips_invalid_token_price(
    poly_service: PolymarketService,
    caplog: pytest.LogCaptureFixture,
    bad_price: Any,
) -> None:
    poly_service._active_markets = [
        {
            "question": "部分異常",
            "slug": "partial-slug",
            "tokens": [
                {"token_id": "a", "outcome": "Yes", "price": bad_price},
                {"token_id": "b", "outcome": "No", "price": "0.3"},
            ],
        },
        {
            "question": "全部異常",
            "slug": "all-bad-slug",
            "tokens": [{"token_id": "c", "outcome": "Yes", "price": bad_price}],
        },
        {
            "question": "正常",
            "slug": "ok-slug",
            "tokens": [{"token_id": "d", "outcome": "Yes", "price": 0.8}],
        },
    ]

    snapshot = await poly_service.get_market_snapshot()

    assert [m["question"] for m in snapshot] == ["部分異常", "正常"]
    assert snapshot[0]["odds_distribution"] == [{"outcome": "No", "odds": 0.3}]
    assert snapshot[1]["odds_distribution"] == [{"outcome": "Yes", "odds": 0.8}]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    assert "部分異常" in warnings[0] and "partial-slug" in warnings[0]
    assert "全部異常" in warnings[1] and "all-bad-slug" in warnings[1]


async def test_invalid_price_warning_is_throttled(
    poly_service: PolymarketService, caplog: pytest.LogCaptureFixture
) -> None:
    poly_service._active_markets = [
        {"question": f"Q{i}", "slug": f"s{i}", "tokens": [{"token_id": f"t{i}"}]}
        for i in range(2)
    ]

    def _count() -> int:
        return sum("價格無效" in r.getMessage() for r in caplog.records)

    clock = MagicMock(return_value=1000.0)
    with patch.object(poly_mod.time, "monotonic", clock), caplog.at_level(
        "WARNING", logger=poly_mod.logger.name
    ):
        await poly_service.get_market_snapshot()
        await poly_service.get_market_snapshot()
        assert _count() == 2  # 每個市場各一次
        clock.return_value = 1000.0 + poly_mod.INVALID_PRICE_WARNING_INTERVAL_SECONDS
        await poly_service.get_market_snapshot()
    assert _count() == 4
