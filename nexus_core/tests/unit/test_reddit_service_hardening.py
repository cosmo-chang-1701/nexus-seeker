"""單元測試：Reddit 服務強韌化（RateGate、SingleFlight、短快取、寫回、編碼與逾時）。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services import api_budget, rate_gate, reddit_service
from services.rate_gate import RateGateQueueFullError, RateGateTimeoutError


@pytest.fixture(autouse=True)
def _reset_reddit_and_budget() -> Iterator[None]:
    api_budget.reset_for_tests()
    reddit_service.clear_reddit_cache()
    yield
    api_budget.reset_for_tests()
    reddit_service.clear_reddit_cache()


def _make_async_client(
    *,
    json_payload: dict[str, Any] | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    side_effect: Exception | None = None,
) -> AsyncMock:
    client = AsyncMock()
    if side_effect is not None:
        client.get = AsyncMock(side_effect=side_effect)
    else:
        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = headers or {}
        resp.json.return_value = json_payload or {}
        if status_code >= 400:
            req = httpx.Request(
                "GET", "http://localhost:8000/api/v1/scrape/reddit/NVDA"
            )
            resp.raise_for_status = MagicMock(
                side_effect=httpx.HTTPStatusError(
                    f"HTTP {status_code}", request=req, response=resp
                )
            )
        else:
            resp.raise_for_status = MagicMock()
        client.get = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


@pytest.mark.asyncio
async def test_edge_rate_limited_payload_trips_cooldown_and_fast_circuits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """edge 回傳 rate_limited 與 retry_after 時應啟動冷卻，後續呼叫不打 HTTP。"""
    t = [1000.0]
    monkeypatch.setattr(rate_gate, "_clock", lambda: t[0])

    client = _make_async_client(
        json_payload={
            "status": "error",
            "error_code": "rate_limited",
            "retry_after": 42,
            "data": "429",
        }
    )

    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=client
        ) as mock_cls,
        patch("services.reddit_service.get_kv_cache_fresh", return_value=None),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        with rate_gate.mark_interactive_request():
            text1, posts1 = await reddit_service.get_reddit_details("NVDA", limit=3)

        assert text1 == reddit_service.REDDIT_ERR_RATE_LIMITED
        assert posts1 == []
        assert reddit_service.is_reddit_rate_limited() is True
        assert rate_gate.get_gate("reddit").cooldown_remaining() == pytest.approx(42.0)

        snap = api_budget.snapshot()
        assert snap["reddit/scrape_symbol/interactive"] == 1
        assert snap["reddit/scrape_symbol/429"] == 1
        assert mock_cls.call_count == 1

        # 冷卻中再次呼叫應直接熔斷，不建立 httpx.AsyncClient
        text2, posts2 = await reddit_service.get_reddit_details("AAPL", limit=3)
        assert text2 == reddit_service.REDDIT_ERR_RATE_LIMITED
        assert posts2 == []
        assert mock_cls.call_count == 1


@pytest.mark.asyncio
async def test_cooldown_fast_circuits_to_kv_cache_fallback_without_http() -> None:
    """冷卻中若有 kv_cache 備援，應直接回傳快取內容且零 HTTP 請求。"""
    rate_gate.get_gate("reddit").trip(retry_after=30.0)
    cached_str = "[stocks] NVDA strong demand\n"

    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch("services.reddit_service.httpx.AsyncClient") as mock_cls,
        patch("services.reddit_service.get_kv_cache_fresh", return_value=cached_str),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text, posts = await reddit_service.get_reddit_details("NVDA", limit=2)

    mock_cls.assert_not_called()
    assert text == f"{reddit_service.REDDIT_CACHE_MARKER}\n{cached_str.strip()}"
    assert len(posts) == 1
    assert posts[0]["title"] == "NVDA strong demand"


@pytest.mark.asyncio
async def test_http_429_trips_cooldown_with_retry_after_header_details_and_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 429 應解析 Retry-After 並於單筆與批次端點同步觸發冷卻。"""
    t = [2000.0]
    monkeypatch.setattr(rate_gate, "_clock", lambda: t[0])

    client_429 = _make_async_client(status_code=429, headers={"Retry-After": "75"})
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=client_429
        ) as mock_cls,
        patch("services.reddit_service.get_kv_cache_fresh", return_value=None),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text, posts = await reddit_service.get_reddit_details("TSLA")
        assert text == reddit_service.REDDIT_ERR_RATE_LIMITED
        assert posts == []
        assert rate_gate.get_gate("reddit").cooldown_remaining() == pytest.approx(75.0)
        assert api_budget.snapshot()["reddit/scrape_symbol/429"] == 1

        # 批次呼叫在冷卻中直接回傳 None，零 HTTP 請求
        batch_res = await reddit_service.get_reddit_context_batch(["TSLA", "NVDA"])
        assert batch_res == {"TSLA": None, "NVDA": None}
        assert mock_cls.call_count == 1

    # 重設後驗證批次端點收到 HTTP 429 也會觸發冷卻
    rate_gate.reset_for_tests()
    api_budget.reset_for_tests()
    batch_429 = _make_async_client(status_code=429, headers={"Retry-After": "90"})
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch("services.reddit_service.httpx.AsyncClient", return_value=batch_429),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        batch_res2 = await reddit_service.get_reddit_context_batch(["NVDA"])
        assert batch_res2 == {"NVDA": None}
        assert reddit_service.is_reddit_rate_limited() is True
        assert rate_gate.get_gate("reddit").cooldown_remaining() == pytest.approx(90.0)
        assert api_budget.snapshot()["reddit/feed/429"] == 1


@pytest.mark.asyncio
async def test_rate_gate_timeout_and_queue_full_fallback_to_cache_or_err_timeout() -> (
    None
):
    """閘門逾時或滿載時應降級採用 kv_cache，無快取則回傳 REDDIT_ERR_TIMEOUT。"""
    for exc in (
        RateGateTimeoutError("reddit", "timeout"),
        RateGateQueueFullError("reddit", "full"),
    ):
        reddit_service.clear_reddit_cache()
        fake_gate = MagicMock()
        slot_cm = MagicMock()
        slot_cm.__aenter__ = AsyncMock(side_effect=exc)
        slot_cm.__aexit__ = AsyncMock(return_value=False)
        fake_gate.slot.return_value = slot_cm

        with (
            patch("services.reddit_service.config") as mock_cfg,
            patch("services.reddit_service.get_gate", return_value=fake_gate),
            patch("services.reddit_service.httpx.AsyncClient") as mock_cls,
            patch("services.reddit_service.get_kv_cache_fresh", return_value=None),
        ):
            mock_cfg.TUNNEL_URL = "http://localhost:8000"
            text, posts = await reddit_service.get_reddit_details("MSFT")
            assert text == reddit_service.REDDIT_ERR_TIMEOUT
            assert posts == []
            mock_cls.assert_not_called()

            batch = await reddit_service.get_reddit_context_batch(["MSFT"])
            assert batch == {"MSFT": None}
            mock_cls.assert_not_called()


@pytest.mark.asyncio
async def test_stale_response_skips_mark_ok_mem_cache_and_save_kv_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """edge 回傳 stale=True 時不得重置退避、不得寫入記憶體快取或 kv_cache。"""
    t = [3000.0]
    monkeypatch.setattr(rate_gate, "_clock", lambda: t[0])

    gate = rate_gate.get_gate("reddit")
    gate.trip()  # 啟動初始退避 60s
    t[0] += 61.0  # 冷卻期滿，但 _backoff 仍為 60s（需非過期成功才歸零）
    assert not gate.in_cooldown()

    stale_client = _make_async_client(
        json_payload={
            "status": "success",
            "stale": True,
            "data": "[stocks] NVDA stale post",
            "posts": [{"subreddit": "stocks", "title": "NVDA stale post"}],
        }
    )

    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=stale_client
        ) as mock_cls,
        patch(
            "services.reddit_service.save_kv_cache", new_callable=AsyncMock
        ) as mock_save,
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text, posts = await reddit_service.get_reddit_details("NVDA", limit=3)

        assert text == "[stocks] NVDA stale post"
        assert posts == [{"subreddit": "stocks", "title": "NVDA stale post"}]
        mock_save.assert_not_awaited()

        # _backoff 尚未被重置，因此再次 trip 會指數退避至 120s 而非 60s
        assert gate.trip() == pytest.approx(120.0)
        t[0] += 121.0

        # stale 回應不寫入 _reddit_mem_cache，下一次請求仍會打 HTTP
        await reddit_service.get_reddit_details("NVDA", limit=3)
        assert mock_cls.call_count == 2


@pytest.mark.asyncio
async def test_single_flight_coalesces_concurrent_details_and_batch_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """併發相同的 get_reddit_details 與 get_reddit_context_batch 應合併為單次 HTTP。"""
    gate = rate_gate.get_gate("reddit")
    monkeypatch.setattr(
        gate, "policy", dataclasses.replace(gate.policy, min_interval=0.0)
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    get_calls = 0

    async def _slow_get(url: str) -> MagicMock:
        nonlocal get_calls
        get_calls += 1
        entered.set()
        await release.wait()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        if "/feed" in url:
            resp.json.return_value = {
                "status": "success",
                "data": [{"subreddit": "stocks", "title": "NVDA rally"}],
            }
        else:
            resp.json.return_value = {
                "status": "success",
                "data": "[stocks] NVDA rally",
                "posts": [{"subreddit": "stocks", "title": "NVDA rally"}],
            }
        return resp

    client = AsyncMock()
    client.get = AsyncMock(side_effect=_slow_get)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch("services.reddit_service.httpx.AsyncClient", return_value=client),
        patch("services.reddit_service.save_kv_cache", new_callable=AsyncMock),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        tasks = [
            asyncio.create_task(reddit_service.get_reddit_details("NVDA", limit=3))
            for _ in range(4)
        ]
        await entered.wait()
        release.set()
        results = await asyncio.gather(*tasks)

        assert get_calls == 1
        for text, posts in results:
            assert text == "[stocks] NVDA rally"
            assert len(posts) == 1

        # 呼叫端修改回傳的 posts 不得污染其他呼叫端或記憶體快取
        results[0][1][0]["title"] = "MUTATED"
        cached_text, cached_posts = await reddit_service.get_reddit_details(
            "NVDA", limit=3
        )
        assert cached_text == "[stocks] NVDA rally"
        assert cached_posts[0]["title"] == "NVDA rally"
        assert get_calls == 1

        # 批次端點併發合併測試
        entered.clear()
        release.clear()
        batch_tasks = [
            asyncio.create_task(reddit_service.get_reddit_context_batch(["NVDA"]))
            for _ in range(3)
        ]
        await entered.wait()
        release.set()
        batch_results = await asyncio.gather(*batch_tasks)
        assert get_calls == 2
        for res in batch_results:
            assert res["NVDA"] is not None and "NVDA rally" in res["NVDA"]


@pytest.mark.asyncio
async def test_mem_cache_ttl_expiry_and_no_error_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """記憶體短快取應於 TTL 內命中、逾時失效，且不快取錯誤哨兵。"""
    gate = rate_gate.get_gate("reddit")
    monkeypatch.setattr(
        gate, "policy", dataclasses.replace(gate.policy, min_interval=0.0)
    )

    now = [5000.0]
    monkeypatch.setattr(reddit_service, "_monotonic", lambda: now[0])

    ok_client = _make_async_client(
        json_payload={
            "status": "success",
            "data": "[stocks] AAPL earnings beat",
            "posts": [{"subreddit": "stocks", "title": "AAPL earnings beat"}],
        }
    )

    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=ok_client
        ) as mock_cls,
        patch("services.reddit_service.save_kv_cache", new_callable=AsyncMock),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        t1, _ = await reddit_service.get_reddit_details("AAPL", limit=3)
        assert t1 == "[stocks] AAPL earnings beat"
        assert mock_cls.call_count == 1

        # TTL 內命中快取，零 HTTP
        now[0] += reddit_service._REDDIT_MEM_CACHE_TTL_SECONDS - 10.0
        t2, _ = await reddit_service.get_reddit_details("AAPL", limit=3)
        assert t2 == "[stocks] AAPL earnings beat"
        assert mock_cls.call_count == 1

        # 超過 TTL 後失效，重新請求
        now[0] += 20.0
        t3, _ = await reddit_service.get_reddit_details("AAPL", limit=3)
        assert t3 == "[stocks] AAPL earnings beat"
        assert mock_cls.call_count == 2

    # 錯誤哨兵不得寫入記憶體快取
    reddit_service.clear_reddit_cache()
    err_client = _make_async_client(
        json_payload={"status": "error", "error_code": "upstream_404", "data": "404"}
    )
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=err_client
        ) as mock_cls,
        patch("services.reddit_service.get_kv_cache_fresh", return_value=None),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        e1, _ = await reddit_service.get_reddit_details("AMD", limit=3)
        e2, _ = await reddit_service.get_reddit_details("AMD", limit=3)
        assert e1 == reddit_service.REDDIT_ERR_UPSTREAM_HTTP
        assert e2 == reddit_service.REDDIT_ERR_UPSTREAM_HTTP
        assert mock_cls.call_count == 2


@pytest.mark.asyncio
async def test_kv_cache_writeback_guards_and_best_effort_error_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非過期實質成功應盡力寫回 kv_cache；無討論且空貼文不覆寫；寫入失敗不中斷主流程。"""
    gate = rate_gate.get_gate("reddit")
    monkeypatch.setattr(
        gate, "policy", dataclasses.replace(gate.policy, min_interval=0.0)
    )

    client_posts = _make_async_client(
        json_payload={
            "status": "success",
            "data": "[stocks] NVDA call flow",
            "posts": [{"subreddit": "stocks", "title": "NVDA call flow"}],
        }
    )
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch("services.reddit_service.httpx.AsyncClient", return_value=client_posts),
        patch(
            "services.reddit_service.save_kv_cache",
            new_callable=AsyncMock,
            side_effect=RuntimeError("db locked"),
        ) as mock_save,
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text, posts = await reddit_service.get_reddit_details("$nvda ", limit=3)

    mock_save.assert_awaited_once_with(
        "reddit_sentiment_NVDA", "[stocks] NVDA call flow"
    )
    assert text == "[stocks] NVDA call flow"
    assert len(posts) == 1

    # REDDIT_NO_MATCH_MESSAGE 且 posts 為空時不得寫回，保留既有較豐富的快取
    reddit_service.clear_reddit_cache()
    client_no_match = _make_async_client(
        json_payload={
            "status": "success",
            "data": reddit_service.REDDIT_NO_MATCH_MESSAGE,
            "posts": [],
        }
    )
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=client_no_match
        ),
        patch(
            "services.reddit_service.save_kv_cache", new_callable=AsyncMock
        ) as mock_save2,
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text2, posts2 = await reddit_service.get_reddit_details("ZZZZ", limit=3)

    assert text2 == reddit_service.REDDIT_NO_MATCH_MESSAGE
    assert posts2 == []
    mock_save2.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_encoding_safe_empty_and_timeout_alignment_and_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """驗證 safe='' URL 編碼、httpx.Timeout(30, connect=10) 與 ConnectTimeout 映射。"""
    gate = rate_gate.get_gate("reddit")
    monkeypatch.setattr(
        gate, "policy", dataclasses.replace(gate.policy, min_interval=0.0)
    )

    ok_client = _make_async_client(
        json_payload={"status": "success", "data": "ok", "posts": []}
    )
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=ok_client
        ) as mock_cls,
        patch(
            "market_analysis.stock_alias_matrix.StockAliasMatrix.build_reddit_query",
            return_value="BRK/B OR Berkshire/A",
        ),
        patch("services.reddit_service.save_kv_cache", new_callable=AsyncMock),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000/"
        await reddit_service.get_reddit_details(" $brk/b ", limit=4)

        call_url = ok_client.get.call_args[0][0]
        assert "/api/v1/scrape/reddit/BRK%2FB?" in call_url
        assert "custom_query=BRK%2FB%20OR%20Berkshire%2FA" in call_url

        client_kwargs = mock_cls.call_args.kwargs
        timeout_arg = client_kwargs["timeout"]
        assert isinstance(timeout_arg, httpx.Timeout)
        assert timeout_arg.read == 30.0
        assert timeout_arg.connect == 10.0
        assert client_kwargs["follow_redirects"] is True

    # ConnectTimeout 在單筆與批次皆應視為超時
    timeout_client = _make_async_client(side_effect=httpx.ConnectTimeout("connect err"))
    with (
        patch("services.reddit_service.config") as mock_cfg,
        patch(
            "services.reddit_service.httpx.AsyncClient", return_value=timeout_client
        ) as mock_cls,
        patch("services.reddit_service.get_kv_cache_fresh", return_value=None),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        text, posts = await reddit_service.get_reddit_details("NVDA")
        assert text == reddit_service.REDDIT_ERR_TIMEOUT
        assert posts == []

        batch_res = await reddit_service.get_reddit_context_batch(["NVDA", "AMD"])
        assert batch_res == {"NVDA": None, "AMD": None}
        batch_timeout = mock_cls.call_args.kwargs["timeout"]
        assert isinstance(batch_timeout, httpx.Timeout)
        assert batch_timeout.read == 30.0
        assert batch_timeout.connect == 10.0


@pytest.mark.asyncio
async def test_batch_logs_error_code_and_trips_cooldown_on_rate_limited_payload(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """批次端點回傳內部錯誤時應記錄 error_code，遇 rate_limited 應啟動冷卻。"""
    t = [4000.0]
    monkeypatch.setattr(rate_gate, "_clock", lambda: t[0])

    client = _make_async_client(
        json_payload={
            "status": "error",
            "error_code": "rate_limited",
            "retry_after": 33,
            "data": "upstream busy",
        }
    )
    with (
        caplog.at_level(logging.WARNING, logger=reddit_service.logger.name),
        patch("services.reddit_service.config") as mock_cfg,
        patch("services.reddit_service.httpx.AsyncClient", return_value=client),
    ):
        mock_cfg.TUNNEL_URL = "http://localhost:8000"
        res = await reddit_service.get_reddit_context_batch(["NVDA", "TSLA"])

    assert res == {"NVDA": None, "TSLA": None}
    assert reddit_service.is_reddit_rate_limited() is True
    assert rate_gate.get_gate("reddit").cooldown_remaining() == pytest.approx(33.0)
    assert api_budget.snapshot()["reddit/feed/429"] == 1
    assert any("rate_limited" in r.getMessage() for r in caplog.records)
