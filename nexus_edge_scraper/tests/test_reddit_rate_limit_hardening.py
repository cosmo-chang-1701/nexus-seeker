"""測試 Reddit RSS 429 防護強化：短路、全域冷卻、限速守衛、Single-Flight 與安全防禦。"""

import asyncio
from datetime import datetime, timedelta, timezone
import email.utils
import time
from typing import Any
from unittest.mock import patch
import xml.etree.ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

import local_api
from local_api import app
from local_api.reddit import (
    _COOLDOWN_MAX_SEC,
    _MAX_CACHE_ENTRIES,
    _REQUEST_TIMEOUT_SEC,
    _STALE_CACHE_MAX_AGE_SEC,
    _UPSTREAM_MIN_SPACING_SEC,
    _cooldown_remaining,
    _fetch_and_parse_url,
    _fetch_feed_entries,
    _fetch_reddit_rss,
    _get_cached_feed_entries,
    _mark_reddit_ok,
    _parse_atom_entries,
    _parse_retry_after,
    _trip_cooldown,
)

client = TestClient(app)


def _atom_feed(entries: list[tuple[str, str, str, str]]) -> str:
    """建立測試用 Reddit Atom XML 字串（title, subreddit, url, published）。"""
    items: list[str] = []
    for title, sub, url, published in entries:
        items.append(
            f"""
        <entry>
            <title>{title}</title>
            <category term="{sub}" label="r/{sub}"/>
            <link href="{url}"/>
            <published>{published}</published>
        </entry>"""
        )
    return (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
        + "".join(items)
        + "</feed>"
    )


async def _noop_sleep(_delay: float) -> None:
    return None


def test_scrape_reddit_429_layer1_short_circuits_layer2_and_layer3() -> None:
    """第一層 search.rss 回傳 429 時，必須立即短路，對 Layer 2 與 Layer 3 零網路請求。"""
    called_urls: list[str] = []

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        called_urls.append(url)
        req = httpx.Request("GET", url)
        return httpx.Response(429, headers={"Retry-After": "45"}, request=req)

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp = client.get("/api/v1/scrape/reddit/TSLA")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "error"
    assert body["error_code"] == "rate_limited"
    assert body["retry_after"] == 60.0
    assert len(called_urls) == 1
    assert "r/wallstreetbets+stocks+options/search.rss" in called_urls[0]


def test_scrape_reddit_429_serves_local_cached_feed_without_network_fallback() -> None:
    """第一層 429 時不打 Layer 2/3 網路，但仍應降級使用本地快取版塊貼文做比對。"""
    local_api._reddit_cache["__feed__|100"] = (
        {
            "status": "success",
            "data": [
                {
                    "title": "$TSLA Cybertruck production update",
                    "subreddit": "stocks",
                    "published": "2026-10-01T12:00:00+00:00",
                    "url": "https://reddit.com/r/stocks/1",
                }
            ],
        },
        time.time() + 300.0,
    )
    called_urls: list[str] = []

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        called_urls.append(url)
        return httpx.Response(
            429, headers={"Retry-After": "30"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp = client.get("/api/v1/scrape/reddit/TSLA")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert "[stocks] $TSLA Cybertruck production update" in body["data"]
    assert len(body["posts"]) == 1
    assert "stale" not in body
    assert len(called_urls) == 1


@pytest.mark.asyncio
async def test_fetch_feed_entries_429_stops_per_subreddit_fanout() -> None:
    """Multireddit 或任一單版塊回傳 429 時，必須立即停止後續版塊請求。"""
    called_urls: list[str] = []

    async def fake_multi_429(
        self: Any, url: str, headers: Any = None
    ) -> httpx.Response:
        called_urls.append(url)
        return httpx.Response(
            429, headers={"Retry-After": "30"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fake_multi_429),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        async with httpx.AsyncClient() as http_client:
            posts, err_code, _, _ = await _fetch_feed_entries(http_client, limit=50)

    assert posts is None
    assert err_code == "rate_limited"
    assert len(called_urls) == 1

    # 情境二：Multireddit 404 -> wallstreetbets 200 -> stocks 429，不得繼續打 options
    local_api._reset_reddit_state()
    called_urls.clear()
    wsb_xml = _atom_feed(
        [
            (
                "NVDA earnings preview",
                "wallstreetbets",
                "https://reddit.com/r/wallstreetbets/1",
                "2026-10-01T12:00:00+00:00",
            )
        ]
    )

    async def fake_sub_429(self: Any, url: str, headers: Any = None) -> httpx.Response:
        called_urls.append(url)
        req = httpx.Request("GET", url)
        if "wallstreetbets+stocks+options" in url:
            return httpx.Response(404, request=req)
        if "/r/wallstreetbets/new.rss" in url:
            return httpx.Response(200, text=wsb_xml, request=req)
        if "/r/stocks/new.rss" in url:
            return httpx.Response(429, headers={"Retry-After": "60"}, request=req)
        raise AssertionError(f"429 後不應再呼叫其他版塊: {url}")

    with (
        patch("httpx.AsyncClient.get", new=fake_sub_429),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        async with httpx.AsyncClient() as http_client:
            posts, err_code, _, _ = await _fetch_feed_entries(http_client, limit=50)

    assert posts is not None
    assert err_code is None
    assert len(posts) == 1
    assert len(called_urls) == 3
    assert _cooldown_remaining() > 0.0


def test_parse_retry_after_supports_int_float_and_http_date() -> None:
    """Retry-After 應支援整數、空白浮點數、RFC 7231 HTTP 日期並拒絕無效格式。"""
    assert _parse_retry_after(None) is None
    assert _parse_retry_after("   ") is None
    assert _parse_retry_after("60") == 60.0
    assert _parse_retry_after(" 12.5 ") == 12.5
    assert _parse_retry_after("-3") == 0.0
    assert _parse_retry_after("nan") is None
    assert _parse_retry_after("inf") is None
    assert _parse_retry_after("not-a-date") is None

    future_dt = datetime.now(timezone.utc) + timedelta(seconds=95)
    future_hdr = email.utils.format_datetime(future_dt, usegmt=True)
    parsed_future = _parse_retry_after(future_hdr)
    assert parsed_future is not None
    assert 85.0 <= parsed_future <= 100.0

    past_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
    past_hdr = email.utils.format_datetime(past_dt, usegmt=True)
    assert _parse_retry_after(past_hdr) == 0.0


@pytest.mark.asyncio
async def test_large_retry_after_does_not_clamp_and_retry() -> None:
    """Retry-After 超過 15s 時不得截斷重試，應直接回傳 429 並啟動全域冷卻。"""
    calls = 0

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429, headers={"Retry-After": "90"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        async with httpx.AsyncClient() as http_client:
            resp = await _fetch_reddit_rss(
                http_client, "https://www.reddit.com/r/stocks/new.rss", max_retries=3
            )

    assert resp.status_code == 429
    assert calls == 1
    assert 85.0 <= _cooldown_remaining() <= 90.0

    # 超大 Retry-After 應以 _COOLDOWN_MAX_SEC (300s) 為上限
    local_api._reset_reddit_state()
    calls = 0

    async def fake_get_huge(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429, headers={"Retry-After": "999"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fake_get_huge),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        async with httpx.AsyncClient() as http_client:
            resp2 = await _fetch_reddit_rss(
                http_client, "https://www.reddit.com/r/stocks/new.rss", max_retries=3
            )

    assert resp2.status_code == 429
    assert calls == 1
    assert abs(_cooldown_remaining() - _COOLDOWN_MAX_SEC) <= 1.0


def test_global_cooldown_short_circuits_and_resets_backoff_after_2xx() -> None:
    """冷卻期間零網路請求、指數退避 60->120->240->300，冷卻後成功 2xx 才重設。"""
    sim_now = [1000.0]
    called_urls: list[str] = []

    with patch("local_api.reddit._now_monotonic", side_effect=lambda: sim_now[0]):
        assert _trip_cooldown() == 60.0
        assert _trip_cooldown() == 120.0
        assert _trip_cooldown() == 240.0
        assert _trip_cooldown() == 300.0

        # 冷卻未結束前，於觸發前就送出的 2xx 不得重設冷卻
        _mark_reddit_ok(sent_at=999.0)
        assert _cooldown_remaining() == 300.0

        async def should_not_be_called(
            self: Any, url: str, headers: Any = None
        ) -> httpx.Response:
            called_urls.append(url)
            raise AssertionError(f"冷卻期間不應發送任何網路請求: {url}")

        with patch("httpx.AsyncClient.get", new=should_not_be_called):
            sym_resp = client.get("/api/v1/scrape/reddit/NVDA")
            feed_resp = client.get("/api/v1/scrape/reddit/feed?limit=50")

        assert len(called_urls) == 0
        for resp in (sym_resp, feed_resp):
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "error"
            assert body["error_code"] == "rate_limited"
            assert body["retry_after"] == 300.0
            assert "Reddit 限流冷卻中" in body["data"]

        # 冷卻過期後取得 200，退避計數應重設回 60s
        sim_now[0] = 1301.0
        assert _cooldown_remaining() == 0.0

        async def ok_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
            called_urls.append(url)
            return httpx.Response(
                200,
                text=_atom_feed([]),
                request=httpx.Request("GET", url),
            )

        with (
            patch("httpx.AsyncClient.get", new=ok_get),
            patch("asyncio.sleep", new=_noop_sleep),
        ):
            ok_resp = client.get("/api/v1/scrape/reddit/AAPL")

        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "success"
        assert len(called_urls) == 1

        # 重設後再次觸發冷卻應回到 60.0s
        assert _trip_cooldown() == 60.0


@pytest.mark.asyncio
async def test_single_flight_coalesces_concurrent_requests() -> None:
    """相同標的或版塊清單的並發請求應透過 single-flight 合併為單一上游請求。"""
    call_count = 0
    xml_text = _atom_feed(
        [
            (
                "TSLA FSD rollout",
                "stocks",
                "https://reddit.com/r/stocks/1",
                "2026-10-01T12:00:00+00:00",
            )
        ]
    )

    async def slow_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, text=xml_text, request=httpx.Request("GET", url))

    with (
        patch("httpx.AsyncClient.get", new=slow_get),
        patch("random.uniform", return_value=0.0),
    ):
        res1, res2, res3 = await asyncio.gather(
            local_api.scrape_reddit("tsla", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("$TSLA", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("TSLA", company_name="", custom_query="", limit=5),
        )

    assert call_count == 1
    assert res1 == res2 == res3
    assert res1["status"] == "success"
    assert len(res1["posts"]) == 1

    # 並發呼叫 scrape_reddit_feed 亦應合併為單次上游請求
    local_api._reset_reddit_state()
    call_count = 0
    with (
        patch("httpx.AsyncClient.get", new=slow_get),
        patch("random.uniform", return_value=0.0),
    ):
        f1, f2 = await asyncio.gather(
            local_api.scrape_reddit_feed(limit=100),
            local_api.scrape_reddit_feed(limit=100),
        )

    assert call_count == 1
    assert f1 == f2
    assert f1["status"] == "success"


@pytest.mark.asyncio
async def test_single_flight_coalesces_layer3_feed_fallback_across_symbols() -> None:
    """不同標的同時降級至第三層 new.rss 時，_fetch_feed_entries 應合併為單一上游抓取。"""
    feed_calls = 0
    feed_xml = _atom_feed(
        [
            (
                "TSLA and NVDA rally together",
                "stocks",
                "https://reddit.com/r/stocks/1",
                "2026-10-01T12:00:00+00:00",
            )
        ]
    )

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal feed_calls
        req = httpx.Request("GET", url)
        if "search.rss" in url:
            return httpx.Response(404, request=req)
        feed_calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, text=feed_xml, request=req)

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("random.uniform", return_value=0.0),
    ):
        r_tsla, r_nvda = await asyncio.gather(
            local_api.scrape_reddit("TSLA", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("NVDA", company_name="", custom_query="", limit=5),
        )

    assert feed_calls == 1
    assert r_tsla["status"] == "success"
    assert r_nvda["status"] == "success"


def test_per_loop_pacing_guard_works_across_separate_event_loops() -> None:
    """每個事件迴圈應有獨立限速守衛，跨迴圈執行不得拋出跨迴圈錯誤或洩漏狀態。"""
    recorded_sleeps: list[float] = []

    async def track_sleep(delay: float) -> None:
        recorded_sleeps.append(delay)

    async def two_concurrent_requests() -> None:
        async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
            return httpx.Response(
                200, text=_atom_feed([]), request=httpx.Request("GET", url)
            )

        with (
            patch("local_api.reddit._now_monotonic", return_value=100.0),
            patch("random.uniform", return_value=0.0),
            patch("asyncio.sleep", side_effect=track_sleep),
            patch("httpx.AsyncClient.get", new=fake_get),
        ):
            async with httpx.AsyncClient() as http_client:
                await asyncio.gather(
                    _fetch_reddit_rss(http_client, "https://www.reddit.com/1.rss"),
                    _fetch_reddit_rss(http_client, "https://www.reddit.com/2.rss"),
                )

    asyncio.run(two_concurrent_requests())
    assert _UPSTREAM_MIN_SPACING_SEC in recorded_sleeps

    recorded_sleeps.clear()
    asyncio.run(two_concurrent_requests())
    assert _UPSTREAM_MIN_SPACING_SEC in recorded_sleeps


def test_bounded_cache_eviction_and_stale_while_error_fallback() -> None:
    """快取容量應有上限、過期條目於 429/冷卻時可降級且不會於正常成功路徑回傳。"""
    now = time.time()
    for i in range(_MAX_CACHE_ENTRIES + 20):
        local_api.reddit._set_cache_entry(
            f'"sym{i}"|5',
            {"status": "success", "data": f"d{i}", "posts": []},
        )
    assert len(local_api._reddit_cache) <= _MAX_CACHE_ENTRIES

    # 測試過期降級（1 小時前過期，仍在 2 小時保留視窗內）
    local_api._reset_reddit_state()
    stale_payload: dict[str, Any] = {
        "status": "success",
        "data": "[stocks] TSLA cached news\n",
        "posts": [
            {
                "title": "TSLA cached news",
                "subreddit": "stocks",
                "published": "2026-10-01T10:00:00+00:00",
                "url": "https://reddit.com/r/stocks/99",
            }
        ],
    }
    local_api._reddit_cache['"tsla"|5'] = (stale_payload, now - 600.0)

    # 1) 上游 429 時應回傳 stale=True 並保留完整資料
    async def fail_429(self: Any, url: str, headers: Any = None) -> httpx.Response:
        return httpx.Response(
            429, headers={"Retry-After": "60"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fail_429),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp_stale = client.get("/api/v1/scrape/reddit/TSLA")

    assert resp_stale.status_code == 200
    body_stale = resp_stale.json()
    assert body_stale["status"] == "success"
    assert body_stale["stale"] is True
    assert body_stale["posts"][0]["title"] == "TSLA cached news"

    # 2) 冷卻中亦應回傳 stale=True 且零網路請求
    with patch("httpx.AsyncClient.get", side_effect=AssertionError("不應呼叫網路")):
        resp_cooldown_stale = client.get("/api/v1/scrape/reddit/tsla")
    assert resp_cooldown_stale.status_code == 200
    assert resp_cooldown_stale.json()["stale"] is True

    # 3) 冷卻解除且上游成功時，應回傳全新資料（不含 stale）
    local_api._reset_reddit_state()
    local_api._reddit_cache['"tsla"|5'] = (stale_payload, now - 600.0)
    fresh_xml = _atom_feed(
        [
            (
                "TSLA fresh headline",
                "stocks",
                "https://reddit.com/r/stocks/100",
                "2026-10-01T12:00:00+00:00",
            )
        ]
    )

    async def ok_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        return httpx.Response(200, text=fresh_xml, request=httpx.Request("GET", url))

    with (
        patch("httpx.AsyncClient.get", new=ok_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp_fresh = client.get("/api/v1/scrape/reddit/TSLA")

    body_fresh = resp_fresh.json()
    assert body_fresh["status"] == "success"
    assert "stale" not in body_fresh
    assert body_fresh["posts"][0]["title"] == "TSLA fresh headline"

    # 4) 超過 _STALE_CACHE_MAX_AGE_SEC (2h) 的過期快取不得再被使用
    local_api._reset_reddit_state()
    local_api._reddit_cache["__feed__|100"] = (
        {"status": "success", "data": [{"title": "old", "subreddit": "stocks"}]},
        time.time() - _STALE_CACHE_MAX_AGE_SEC - 10.0,
    )
    assert _get_cached_feed_entries(allow_stale=True) is None


def test_input_validation_and_url_encoding_safe_empty() -> None:
    """limit 超界應回傳 422，且查詢字串中的斜線應以 %2F 編碼（safe=""）。"""
    assert client.get("/api/v1/scrape/reddit/feed?limit=0").status_code == 422
    assert client.get("/api/v1/scrape/reddit/feed?limit=101").status_code == 422
    assert client.get("/api/v1/scrape/reddit/TSLA?limit=0").status_code == 422
    assert client.get("/api/v1/scrape/reddit/TSLA?limit=51").status_code == 422

    captured_urls: list[str] = []

    async def ok_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        captured_urls.append(url)
        return httpx.Response(
            200, text=_atom_feed([]), request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=ok_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp = client.get("/api/v1/scrape/reddit/BRK?custom_query=BRK/B")

    assert resp.status_code == 200
    assert len(captured_urls) == 1
    assert "q=BRK%2FB" in captured_urls[0]


def test_xml_safety_guards_reject_doctype_entity_and_oversized_payload() -> None:
    """XML 安全守衛應拒絕 DOCTYPE、ENTITY 與超過 2 MiB 的回應。"""
    with pytest.raises(ET.ParseError):
        _parse_atom_entries(
            '<!DOCTYPE feed><feed xmlns="http://www.w3.org/2005/Atom"></feed>', limit=5
        )

    with pytest.raises(ET.ParseError):
        _parse_atom_entries(
            '<!entity xxe SYSTEM "file:///etc/passwd">'
            '<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
            limit=5,
        )

    oversized = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        + ("a" * (2 * 1024 * 1024 + 100))
        + "</feed>"
    )
    with pytest.raises(ET.ParseError):
        _parse_atom_entries(oversized, limit=5)


@pytest.mark.asyncio
async def test_per_request_timeout_not_misclassified_as_budget_exhausted() -> None:
    """牆鐘預算尚充裕時的單次 8s TimeoutError 不得誤判為 _BudgetExhaustedError。"""

    async def fake_wait_for(coro: Any, timeout: float) -> Any:
        coro.close()
        raise TimeoutError("single request timeout")

    with (
        patch("local_api.reddit._now_monotonic", return_value=2.0),
        patch("asyncio.sleep", new=_noop_sleep),
        patch("asyncio.wait_for", side_effect=fake_wait_for),
    ):
        async with httpx.AsyncClient() as http_client:
            entries, err_code, _, is_budget = await _fetch_and_parse_url(
                http_client,
                "https://www.reddit.com/r/stocks/new.rss",
                limit=5,
                max_retries=0,
                deadline=2.0 + _REQUEST_TIMEOUT_SEC + 10.0,
            )

    assert entries is None
    assert err_code == "timeout"
    assert is_budget is False


def test_layer2_429_short_circuits_layer3_and_serves_stale_feed_if_present() -> None:
    """第一層 404 後第二層回傳 429 時，不得發動第三層網路請求；若有過期版塊快取則以 stale=True 回傳。"""
    local_api._reddit_cache["__feed__|100"] = (
        {
            "status": "success",
            "data": [
                {
                    "title": "$TSLA stale feed match",
                    "subreddit": "stocks",
                    "published": "2026-10-01T10:00:00+00:00",
                    "url": "https://reddit.com/r/stocks/2",
                }
            ],
        },
        time.time() - 600.0,
    )
    called_urls: list[str] = []

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        called_urls.append(url)
        req = httpx.Request("GET", url)
        if "r/wallstreetbets+stocks+options/search.rss" in url:
            return httpx.Response(404, request=req)
        if "www.reddit.com/search.rss" in url:
            return httpx.Response(429, headers={"Retry-After": "45"}, request=req)
        raise AssertionError(f"第二層 429 後不應呼叫第三層網路: {url}")

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("asyncio.sleep", new=_noop_sleep),
    ):
        resp = client.get("/api/v1/scrape/reddit/TSLA")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["stale"] is True
    assert body["posts"][0]["title"] == "$TSLA stale feed match"
    assert len(called_urls) == 2


@pytest.mark.asyncio
async def test_per_loop_guard_caps_max_concurrent_upstream_requests() -> None:
    """同一事件迴圈內的並行上游請求數不得超過 _UPSTREAM_MAX_CONCURRENCY (2)。"""
    in_flight = 0
    max_in_flight = 0

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return httpx.Response(
            200, text=_atom_feed([]), request=httpx.Request("GET", url)
        )

    with (
        patch("random.uniform", return_value=0.0),
        patch("httpx.AsyncClient.get", new=fake_get),
    ):
        async with httpx.AsyncClient() as http_client:
            await asyncio.gather(
                *[
                    _fetch_reddit_rss(http_client, f"https://www.reddit.com/{i}.rss")
                    for i in range(4)
                ]
            )

    assert max_in_flight <= 2


@pytest.mark.asyncio
async def test_429_followed_by_deadline_exhaustion_on_retry_still_trips_cooldown() -> (
    None
):
    """前次嘗試取得 429 並進入重試後，若下一次嘗試於抖動/排隊階段耗盡牆鐘預算，仍必須啟動冷卻與回傳 retry_after。"""
    sim_now = [0.0]
    calls = 0
    slept_retry = False

    async def advancing_sleep(delay: float) -> None:
        nonlocal slept_retry
        if delay == 2.0:
            slept_retry = True
            sim_now[0] += delay
            return
        if slept_retry:
            # 模擬第 2 次嘗試的 jitter 期間牆鐘耗盡
            sim_now[0] = 25.5
            return
        sim_now[0] += max(delay, 0.0)

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429, headers={"Retry-After": "2"}, request=httpx.Request("GET", url)
        )

    with (
        patch("local_api.reddit._now_monotonic", side_effect=lambda: sim_now[0]),
        patch("asyncio.sleep", side_effect=advancing_sleep),
        patch("random.uniform", return_value=0.5),
        patch("httpx.AsyncClient.get", new=fake_get),
    ):
        res = await local_api.scrape_reddit(
            "TSLA", company_name="", custom_query="", limit=5
        )
        assert slept_retry is True
        assert calls == 1
        assert res["status"] == "error"
        assert res["error_code"] == "rate_limited"
        assert res["retry_after"] > 0.0
        assert _cooldown_remaining() > 0.0


@pytest.mark.asyncio
async def test_concurrent_distinct_symbols_short_circuit_once_sibling_trips_cooldown() -> (
    None
):
    """不同標的並發進入時，一旦任一請求觸發 429 全域冷卻，其餘排隊請求不得再送出任何上游 HTTP 請求。"""
    called_symbols: list[str] = []

    async def fake_get(self: Any, url: str, headers: Any = None) -> httpx.Response:
        called_symbols.append(url)
        await asyncio.sleep(0.02)
        return httpx.Response(
            429, headers={"Retry-After": "45"}, request=httpx.Request("GET", url)
        )

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("random.uniform", return_value=0.0),
    ):
        results = await asyncio.gather(
            local_api.scrape_reddit("TSLA", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("NVDA", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("AAPL", company_name="", custom_query="", limit=5),
            local_api.scrape_reddit("MSFT", company_name="", custom_query="", limit=5),
        )

    # 最多只有初始同時進入 semaphore(2) 的前兩個請求打向上游（或因 pacing spacing 僅第一個打到即啟動冷卻），
    # 排隊中的其餘請求必須在 semaphore/spacing 後被冷卻檢查攔截，且不可重複累加冷卻退避。
    assert len(called_symbols) <= 2
    for res in results:
        assert res["status"] == "error"
        assert res["error_code"] == "rate_limited"
        assert res["retry_after"] > 0.0
    assert local_api.reddit._cooldown_strikes == len(called_symbols)
