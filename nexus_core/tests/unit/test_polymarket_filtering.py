from typing import Any
import asyncio
import pytest
from unittest.mock import AsyncMock, patch

from services import polymarket_service as poly_mod
from services.polymarket_service import OrderBook, PolymarketService


class MockBot:
    def __init__(self) -> None:
        self.queued_dms = []  # type: ignore

    async def queue_dm(self, user_id: Any, embed: Any) -> None:
        self.queued_dms.append((user_id, embed))


@pytest.fixture
def poly_service() -> Any:
    bot = MockBot()
    return PolymarketService(bot)


@pytest.fixture(autouse=True)
def _memory_safe() -> Any:
    """預設記憶體安全，避免容器實際負載影響背景補抓測試。"""
    with patch("services.polymarket_service.is_memory_safe", return_value=True):
        yield


def test_is_relevant_market_whitelist(poly_service: Any) -> Any:
    # Test items in whitelist
    market_info = {
        "question": "Will the FED raise interest rates in June?",
        "description": "This market resolves to Yes if the Federal Reserve increases the target range for the federal funds rate.",
    }
    assert poly_service._is_relevant_market(market_info) is True

    market_info = {
        "question": "Bitcoin price at the end of 2024?",
        "description": "Resolution based on Coindesk BPI.",
    }
    assert poly_service._is_relevant_market(market_info) is True


def test_is_relevant_market_blacklist(poly_service: Any):  # type: ignore
    # Test items in blacklist
    market_info = {
        "question": "Who will win the NBA Finals?",
        "description": "Resolution based on official NBA results.",
    }
    assert poly_service._is_relevant_market(market_info) is False

    market_info = {
        "question": "Will 'Movie Name' win the Oscar for Best Picture?",
        "description": "Resolution based on Academy Awards.",
    }
    assert poly_service._is_relevant_market(market_info) is False


def test_is_relevant_market_symbol_detection(poly_service: Any):  # type: ignore
    # Test symbol detection
    market_info = {
        "question": "Will NVDA reach $1000 before July?",
        "description": "Resolution based on Yahoo Finance.",
    }
    assert poly_service._is_relevant_market(market_info) is True

    # Test common non-stock caps
    market_info = {
        "question": "Will the USA win the most medals?",
        "description": "Olympic medals.",
    }
    assert poly_service._is_relevant_market(market_info) is False


def test_is_relevant_market_mixed(poly_service: Any):  # type: ignore
    # Mix of keywords
    market_info = {
        "question": "NVIDIA stock vs Apple stock in 2024",
        "description": "Tech giants comparison.",
    }
    assert poly_service._is_relevant_market(market_info) is True

    market_info = {
        "question": "NBA vs NFL viewership during Election night",
        "description": "Comparing sports and politics.",
    }
    # Now that we prioritize blacklist, hitting NBA/NFL should return False
    # even though "Election" is in allow_keywords.
    assert poly_service._is_relevant_market(market_info) is False


def test_is_relevant_market_unblocked_stocks(poly_service: Any) -> None:
    """驗證修復後的黑名單不再誤殺正牌美股、科技產品發布會或財報。"""
    netflix_market = {
        "question": "Will Netflix (NFLX) subscriber count grow by 5M in Q3?",
        "description": "Resolution based on Netflix quarterly earnings report.",
    }
    assert poly_service._is_relevant_market(netflix_market) is True

    apple_release_market = {
        "question": "Will Apple release M4 MacBook Pro at WWDC?",
        "description": "Official Apple hardware announcement.",
    }
    assert poly_service._is_relevant_market(apple_release_market) is True

    sony_market = {
        "question": "Sony gaming division revenue in 2026",
        "description": "PlayStation and gaming hardware financials.",
    }
    assert poly_service._is_relevant_market(sony_market) is True

    tesla_fsd_market = {
        "question": "Will Tesla release unsupervised FSD before end of year?",
        "description": "Full self driving robotaxi milestone.",
    }
    assert poly_service._is_relevant_market(tesla_fsd_market) is True


def test_is_relevant_market_expanded_whitelist(poly_service: Any) -> None:
    """驗證擴充後的白名單支援宏觀總經利率、聯準會決策與美股龍頭。"""
    test_cases = [
        {"question": "Will FOMC announce a 50bps rate cut in September?"},
        {"question": "Core PCE Inflation rate below 2.5% in August 2026?"},
        {"question": "Will Jerome Powell resign as Fed Chair before 2027?"},
        {"question": "Palantir (PLTR) total AIP customer count above 1000?"},
        {"question": "Broadcom (AVGO) Q3 AI revenue above $15B?"},
        {"question": "MicroStrategy (MSTR) Bitcoin holdings exceed 500k BTC?"},
        {"question": "Super Micro Computer (SMCI) gross margin expansion?"},
        {"question": "Eli Lilly (LLY) Mounjaro global sales reach $10B?"},
    ]
    for case in test_cases:
        assert (
            poly_service._is_relevant_market(case) is True
        ), f"Failed on: {case['question']}"


@pytest.mark.asyncio
async def test_format_gamma_market(poly_service: Any) -> None:
    """驗證 Gamma API 市場資料格式化結構。"""
    raw_gamma_market = {
        "id": "12345",
        "question": "Will NVIDIA beat quarterly earnings?",
        "description": "Non-GAAP EPS resolution.",
        "endDate": "2026-08-26T21:00:00Z",
        "clobTokenIds": '["tok_yes_1", "tok_no_2"]',
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.95", "0.05"]',
        "volumeNum": 54200.0,
        "slug": "nvda-beat-earnings-2026",
        "closed": False,
        "active": True,
    }
    raw_event = {"slug": "nvda-earnings-event", "title": "NVDA Earnings"}

    formatted = poly_service._format_gamma_market(raw_gamma_market, raw_event)
    assert formatted["question"] == "Will NVIDIA beat quarterly earnings?"
    assert formatted["event_slug"] == "nvda-earnings-event"
    assert formatted["volumeNum"] == 54200.0
    assert len(formatted["tokens"]) == 2
    assert formatted["tokens"][0]["outcome"] == "Yes"
    assert formatted["tokens"][0]["price"] == "0.95"


@pytest.mark.asyncio
async def test_search_markets_and_get_symbol_markets(poly_service: Any) -> None:
    """驗證 search_markets 與 get_symbol_markets 在線檢索與排序。"""
    mock_search_response = {
        "events": [
            {
                "title": "NVIDIA Stock Target",
                "slug": "nvda-target-event",
                "markets": [
                    {
                        "question": "Will NVIDIA (NVDA) close above $180?",
                        "description": "Yahoo Finance close.",
                        "outcomes": ["Yes", "No"],
                        "outcomePrices": [0.98, 0.02],
                        "volumeNum": 120000.0,
                        "slug": "nvda-180",
                        "closed": False,
                        "active": True,
                    }
                ],
            }
        ]
    }

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.json = lambda: mock_search_response

    with patch("httpx.AsyncClient.get", return_value=mock_resp):
        # 1. 測試 search_markets
        res = await poly_service.search_markets("NVDA", limit=5)
        assert len(res) >= 1
        assert "NVIDIA" in res[0]["question"] or "NVDA" in res[0]["question"]

        # 2. 測試 get_symbol_markets (多別名自動補齊)
        sym_res = await poly_service.get_symbol_markets("NVDA", limit=3)
        assert len(sym_res) >= 1
        assert sym_res[0]["slug"] == "nvda-180"


@pytest.mark.asyncio
async def test_get_symbol_markets_dispatches_search_terms_concurrently(
    poly_service: Any,
) -> None:
    """驗證 get_symbol_markets 對多個別名搜尋詞是透過 asyncio.gather 併發派發，
    而非逐一序列 await —— 序列版本會在請求尾端疊加多次網路往返延遲。"""
    call_order: list[str] = []

    async def _fake_search_markets(
        term: str, limit: int = 5, active_only: bool = True
    ) -> list:
        call_order.append(f"start:{term}")
        # 若是序列 await，第二個詞要等第一個詞完全 return 才會 start；
        # 併發版本則應該在第一個詞 return 前就看到後續詞的 start。
        await __import__("asyncio").sleep(0)
        call_order.append(f"end:{term}")
        return []

    with patch.object(
        poly_service, "search_markets", side_effect=_fake_search_markets
    ), patch(
        "market_analysis.stock_alias_matrix.StockAliasMatrix.get_aliases_for_symbol",
        new_callable=AsyncMock,
        return_value=["NVIDIA"],
    ):
        await poly_service.get_symbol_markets("NVDA", limit=3)

    # 併發派發：所有 start 事件應在任一 end 事件之前發生
    starts = [i for i, ev in enumerate(call_order) if ev.startswith("start:")]
    ends = [i for i, ev in enumerate(call_order) if ev.startswith("end:")]
    assert max(starts) < min(
        ends
    ), f"Expected concurrent dispatch (all starts before any end), got: {call_order}"


@pytest.mark.asyncio
async def test_get_symbol_markets_isolates_per_term_failure(poly_service: Any) -> None:
    """驗證單一搜尋詞失敗不會拖垮整個 get_symbol_markets 呼叫。"""

    async def _fake_search_markets(
        term: str, limit: int = 5, active_only: bool = True
    ) -> list:
        if term == "NVDA":
            raise RuntimeError("simulated network failure")
        return [
            {
                "question": "Will NVIDIA beat earnings?",
                "description": "",
                "slug": "nvda-earnings",
                "volumeNum": 1000.0,
            }
        ]

    with patch.object(
        poly_service, "search_markets", side_effect=_fake_search_markets
    ), patch(
        "market_analysis.stock_alias_matrix.StockAliasMatrix.get_aliases_for_symbol",
        new_callable=AsyncMock,
        return_value=["NVIDIA"],
    ):
        result = await poly_service.get_symbol_markets("NVDA", limit=3)

    assert len(result) == 1
    assert result[0]["slug"] == "nvda-earnings"


async def _drain(svc: Any) -> None:
    while svc._book_fetch_tasks:
        await asyncio.gather(*list(svc._book_fetch_tasks))


@pytest.mark.asyncio
async def test_ws_trade_for_uncached_asset_fetches_book_once_without_push(
    poly_service: Any,
) -> None:
    """未快取 asset 的成交事件：連續兩筆只補抓一次 book，且不推播、不排私訊。"""
    trade = {
        "event_type": "last_trade_price",
        "asset_id": "tok",
        "price": 0.2,
        "size": 1e6,
    }
    fetched: list[list[str]] = []

    async def _fake_init(asset_ids: list[str]) -> None:
        fetched.append(list(asset_ids))
        await asyncio.sleep(0)
        for aid in asset_ids:
            poly_service._order_books[aid] = OrderBook(token_id=aid)

    with patch.object(poly_service, "_initialize_order_books", side_effect=_fake_init):
        poly_service._handle_ws_payload(trade)
        poly_service._handle_ws_payload([trade, trade])
        await _drain(poly_service)

    assert fetched == [["tok"]]
    assert "tok" in poly_service._order_books
    assert poly_service._book_fetch_inflight == set()
    assert poly_service.bot.queued_dms == []


@pytest.mark.asyncio
async def test_ws_trade_for_cached_asset_triggers_no_fetch(poly_service: Any) -> None:
    poly_service._order_books["tok"] = OrderBook(token_id="tok")
    with patch.object(
        poly_service, "_initialize_order_books", new_callable=AsyncMock
    ) as mock_init:
        poly_service._handle_ws_payload(
            [
                {"event_type": "last_trade_price", "asset_id": "tok", "price": 0.2},
                {"event_type": "last_trade_price", "asset_id": "tok", "price": 0.9},
            ]
        )
        await _drain(poly_service)
    mock_init.assert_not_called()
    assert poly_service.bot.queued_dms == []


@pytest.mark.asyncio
async def test_book_fetch_cap_blocks_new_assets(poly_service: Any) -> None:
    """同時進行數達上限時，不同 asset 的成交事件不再排程；有空位後下一筆可重試。"""
    gate = asyncio.Event()
    fetched: list[str] = []

    async def _blocked_init(asset_ids: list[str]) -> None:
        fetched.extend(asset_ids)
        await gate.wait()

    with patch.object(
        poly_service, "_initialize_order_books", side_effect=_blocked_init
    ):
        for i in range(poly_mod.BOOK_FETCH_MAX_INFLIGHT):
            poly_service._handle_ws_payload(
                {"event_type": "last_trade_price", "asset_id": f"a{i}", "price": 0.5}
            )
        await asyncio.sleep(0)
        assert (
            len(poly_service._book_fetch_inflight) == poly_mod.BOOK_FETCH_MAX_INFLIGHT
        )

        poly_service._handle_ws_payload(
            {"event_type": "last_trade_price", "asset_id": "extra", "price": 0.5}
        )
        assert "extra" not in poly_service._book_fetch_inflight
        assert "extra" not in fetched

        gate.set()
        await _drain(poly_service)
        poly_service._handle_ws_payload(
            {"event_type": "last_trade_price", "asset_id": "extra", "price": 0.5}
        )
        await _drain(poly_service)
    assert "extra" in fetched


@pytest.mark.asyncio
async def test_book_fetch_skipped_when_memory_unsafe(poly_service: Any) -> None:
    with patch(
        "services.polymarket_service.is_memory_safe", return_value=False
    ), patch.object(
        poly_service, "_initialize_order_books", new_callable=AsyncMock
    ) as mock_init:
        poly_service._handle_ws_payload(
            {"event_type": "last_trade_price", "asset_id": "tok", "price": 0.5}
        )
        await _drain(poly_service)
    mock_init.assert_not_called()
    assert poly_service._book_fetch_inflight == set()


@pytest.mark.asyncio
async def test_book_fetch_failure_clears_inflight_and_allows_retry(
    poly_service: Any,
) -> None:
    calls: list[str] = []

    async def _failing_init(asset_ids: list[str]) -> None:
        calls.extend(asset_ids)
        raise RuntimeError("boom")

    trade = {"event_type": "last_trade_price", "asset_id": "tok", "price": 0.5}
    with patch.object(
        poly_service, "_initialize_order_books", side_effect=_failing_init
    ):
        poly_service._handle_ws_payload(trade)
        await _drain(poly_service)
        assert poly_service._book_fetch_inflight == set()
        poly_service._handle_ws_payload(trade)
        await _drain(poly_service)
    assert calls == ["tok", "tok"]


@pytest.mark.asyncio
async def test_stop_cancels_book_fetch_tasks_and_clears_state(
    poly_service: Any,
) -> None:
    async def _never(asset_ids: list[str]) -> None:
        await asyncio.Event().wait()

    with patch.object(poly_service, "_initialize_order_books", side_effect=_never):
        poly_service._handle_ws_payload(
            {"event_type": "last_trade_price", "asset_id": "tok", "price": 0.5}
        )
        task = next(iter(poly_service._book_fetch_tasks))
        poly_service.stop()
        assert poly_service._book_fetch_tasks == set()
        assert poly_service._book_fetch_inflight == set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


def _both_shapes(
    question: str,
    fee_type: Any = None,
    sports_market_type: Any = None,
    description: str = "",
) -> list[dict[str, Any]]:
    """同一市場的兩種呼叫端形狀：格式化結構與 Gamma 原始 dict。"""
    base = {"question": question, "description": description}
    return [
        {**base, "fee_type": fee_type, "sports_market_type": sports_market_type},
        {**base, "feeType": fee_type, "sportsMarketType": sports_market_type},
    ]


def test_category_gate_sports_market_type_beats_whitelist(poly_service: Any) -> None:
    """有 sportsMarketType 時，題目含白名單詞（隊名 FED）仍排除。"""
    question = "Will FED win the match against Spirit?"
    assert poly_service._is_relevant_market({"question": question}) is True
    for market in _both_shapes(question, sports_market_type="moneyline"):
        assert poly_service._is_relevant_market(market) is False


@pytest.mark.parametrize("fee_type", ["sports_fees_v3", "weather_fees", "culture_fees"])
def test_category_gate_rejects_excluded_fee_types(
    poly_service: Any, fee_type: str
) -> None:
    for market in _both_shapes("Will Trump attend the event?", fee_type=fee_type):
        assert poly_service._is_relevant_market(market) is False


def test_category_gate_keeps_culture_units_sold_market(poly_service: Any) -> None:
    """公司營運數字例外：豁免分類規則後由一般白名單（描述中的 revenue）放行。"""
    description = (
        "Resolves to the units sold figure Take-Two officially reports. "
        "Figures for pre-orders, revenue or net bookings will not count."
    )
    for market in _both_shapes(
        "How many GTA VI units sold reported before 2027?",
        fee_type="culture_fees",
        description=description,
    ):
        assert poly_service._is_relevant_market(market) is True


def test_category_gate_exempted_culture_market_still_hits_blacklist(
    poly_service: Any,
) -> None:
    for market in _both_shapes(
        "Will Disney box office sales top $1B?", fee_type="culture_fees"
    ):
        assert poly_service._is_relevant_market(market) is False


@pytest.mark.parametrize(
    "question",
    [
        "Esports: will Trump's favorite team win?",
        "Counter-Strike: FED vs Spirit",
        "Dota 2: FED vs Liquid",
        "Valorant: FED vs Sentinels",
        "League of Legends: FED vs T1",
        "Will Trump be TIME Person of the Year?",
    ],
)
def test_category_gate_keyword_fallback_without_category_fields(
    poly_service: Any, question: str
) -> None:
    assert poly_service._is_relevant_market({"question": question}) is False


@pytest.mark.parametrize(
    "fee_type", ["economics_fees", "crypto_fees_v2", "zero_fees", None, 123]
)
@pytest.mark.parametrize(
    "question",
    [
        "Will the Fed cut rates in January?",
        "Will Bitcoin reach $200k in 2027?",
        "Will the H100 rental price fall below $2 per hour?",
    ],
)
def test_category_gate_leaves_other_categories_unchanged(
    poly_service: Any, question: str, fee_type: Any
) -> None:
    for market in _both_shapes(question, fee_type=fee_type):
        assert poly_service._is_relevant_market(market) is True


def test_category_gate_format_gamma_market_carries_category_keys(
    poly_service: Any,
) -> None:
    formatted = poly_service._format_gamma_market(
        {"question": "Q", "feeType": "sports_fees_v3", "sportsMarketType": "totals"}
    )
    assert formatted["fee_type"] == "sports_fees_v3"
    assert formatted["sports_market_type"] == "totals"

    missing = poly_service._format_gamma_market({"question": "Q"})
    assert missing["fee_type"] is None
    assert missing["sports_market_type"] is None
