"""local_api：Reddit RSS 抓取（版塊最新貼文清單 / 個股關鍵字搜尋）。"""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import timezone
import email.utils
import logging
import math
import os
import random
import re
import time
from typing import Any, TypeVar
import urllib.parse
import weakref
import xml.etree.ElementTree as ET

import httpx
from fastapi import APIRouter, Query

logger = logging.getLogger(__name__)

router = APIRouter()

_REDDIT_CACHE_TTL = 600  # 10 分鐘，避免短時間內對同一標的重複打 Reddit RSS 觸發 429
_STALE_CACHE_MAX_AGE_SEC = 7200.0  # 2 小時，限流或上游失敗時的過期降級保留上限
_MAX_CACHE_ENTRIES = 256
_reddit_cache: dict[str, tuple[dict[str, Any], float]] = {}

_TARGET_SUBREDDITS: tuple[str, ...] = ("wallstreetbets", "stocks", "options")
_ATOM_NS: dict[str, str] = {"atom": "http://www.w3.org/2005/Atom"}
_NO_POSTS_MESSAGE = "過去 24 小時內無相關討論。"
_FEED_CACHE_LIMIT = 100
_TOTAL_FETCH_BUDGET_SEC = 25.0
_REQUEST_TIMEOUT_SEC = 8.0
_MAX_RETRY_DELAY_SEC = 15.0
_COOLDOWN_BASE_SEC = 60.0
_COOLDOWN_MAX_SEC = 300.0
_UPSTREAM_MAX_CONCURRENCY = 2
_UPSTREAM_MIN_SPACING_SEC = 0.5
_MAX_XML_BYTES = 2 * 1024 * 1024
_FORBIDDEN_XML_DECL_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)

_T = TypeVar("_T")

_cooldown_until: float = 0.0
_cooldown_strikes: int = 0
_last_trip_at: float | None = None
_cooldown_epoch: int = 0

_DEFAULT_REDDIT_USER_AGENT = "linux:nexus-seeker-edge:v1.19 (by /u/nexus_seeker_bot)"
REDDIT_USER_AGENT = (
    os.getenv("REDDIT_USER_AGENT") or ""
).strip() or _DEFAULT_REDDIT_USER_AGENT
if REDDIT_USER_AGENT == _DEFAULT_REDDIT_USER_AGENT:
    logger.warning(
        "⚠️ REDDIT_USER_AGENT 尚未設定，正使用預設應用程式 User-Agent，"
        "Reddit 可能因未使用專屬 UA 而優先限流。"
        "請在部署環境設定 REDDIT_USER_AGENT（格式：<platform>:<app_id>:<version> (by /u/<username>)）。"
    )


def _now_monotonic() -> float:
    """回傳單調時鐘秒數（獨立包裝以便測試隔離，不影響 asyncio 內部時鐘）。"""
    return time.monotonic()


class _LoopUpstreamGuard:
    """單一事件迴圈專屬的上游並行數限制與最小請求間隔守衛。"""

    def __init__(self, max_concurrency: int, min_spacing: float) -> None:
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.min_spacing = min_spacing
        self.next_slot_at: float | None = None

    def reserve_slot(self, now: float) -> float:
        """預留上游請求時槽，回傳需要等待的秒數。"""
        if self.next_slot_at is None or now >= self.next_slot_at:
            self.next_slot_at = now + self.min_spacing
            return 0.0
        wait_sec = self.next_slot_at - now
        self.next_slot_at = self.next_slot_at + self.min_spacing
        return wait_sec


_inflight_tasks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Task[Any]]
] = weakref.WeakKeyDictionary()
_loop_guards: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, _LoopUpstreamGuard
] = weakref.WeakKeyDictionary()


def _get_loop_guard() -> _LoopUpstreamGuard:
    """取得目前執行中事件迴圈專屬的上游限速守衛，避免跨迴圈共用 Semaphore。"""
    loop = asyncio.get_running_loop()
    guard = _loop_guards.get(loop)
    if guard is None:
        guard = _LoopUpstreamGuard(
            max_concurrency=_UPSTREAM_MAX_CONCURRENCY,
            min_spacing=_UPSTREAM_MIN_SPACING_SEC,
        )
        _loop_guards[loop] = guard
    return guard


def _parse_retry_after(value: str | None) -> float | None:
    """解析 Retry-After 標頭（支援整數、浮點數秒數與 RFC 7231 HTTP 日期）。"""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)
    except ValueError:
        pass

    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt.timestamp() - time.time()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def _cooldown_remaining() -> float:
    """回傳目前全域 Reddit 限流冷卻剩餘秒數；未在冷卻中則回傳 0.0。"""
    if _cooldown_until <= 0.0:
        return 0.0
    remaining = _cooldown_until - _now_monotonic()
    return remaining if remaining > 0.0 else 0.0


def _trip_cooldown(retry_after: float | None = None) -> float:
    """觸發全域 Reddit 限流冷卻（指數退避 60s -> 120s -> 240s -> 上限 300s）。"""
    global _cooldown_until, _cooldown_strikes, _last_trip_at, _cooldown_epoch
    now = _now_monotonic()
    _cooldown_strikes += 1
    backoff_sec = min(
        _COOLDOWN_BASE_SEC * (2 ** (_cooldown_strikes - 1)),
        _COOLDOWN_MAX_SEC,
    )
    duration = backoff_sec
    if retry_after is not None and math.isfinite(retry_after):
        duration = min(max(backoff_sec, max(0.0, retry_after)), _COOLDOWN_MAX_SEC)

    _last_trip_at = now
    _cooldown_epoch += 1
    _cooldown_until = max(_cooldown_until, now + duration)
    remaining = max(0.0, _cooldown_until - now)
    logger.warning(
        f"Reddit 全域限流冷卻啟動（第 {_cooldown_strikes} 次觸發，"
        f"冷卻 {remaining:.1f}s）"
    )
    return remaining


def _mark_reddit_ok(sent_at: float | None = None, *, epoch: int | None = None) -> None:
    """僅當 2xx 回應於最近一次冷卻觸發之後才送出時，重設冷卻退避計數。"""
    global _cooldown_until, _cooldown_strikes
    if epoch is not None and epoch != _cooldown_epoch:
        return
    if sent_at is not None and _last_trip_at is not None and sent_at < _last_trip_at:
        return
    _cooldown_until = 0.0
    _cooldown_strikes = 0


def _reset_reddit_state() -> None:
    """重設 Reddit 快取、全域冷卻狀態、single-flight 任務與迴圈守衛（供測試隔離使用）。"""
    global _cooldown_until, _cooldown_strikes, _last_trip_at, _cooldown_epoch
    _reddit_cache.clear()
    _cooldown_until = 0.0
    _cooldown_strikes = 0
    _last_trip_at = None
    _cooldown_epoch = 0
    _inflight_tasks.clear()
    _loop_guards.clear()


def _cooldown_error_payload(remaining: float) -> dict[str, Any]:
    """組裝全域冷卻短路時的標準化限流錯誤回應。"""
    return {
        "status": "error",
        "error_code": "rate_limited",
        "retry_after": round(remaining, 1),
        "data": f"本地端執行例外: Reddit 限流冷卻中（剩餘 {remaining:.0f}s）",
    }


async def _run_single_flight(
    flight_key: str,
    coro_factory: Callable[[], Coroutine[Any, Any, _T]],
) -> _T:
    """依目前事件迴圈合併相同的進行中請求，避免並發重複打向上游。"""
    loop = asyncio.get_running_loop()
    loop_tasks = _inflight_tasks.get(loop)
    if loop_tasks is None:
        loop_tasks = {}
        _inflight_tasks[loop] = loop_tasks

    existing_task = loop_tasks.get(flight_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    task: asyncio.Task[_T] = loop.create_task(coro_factory())
    loop_tasks[flight_key] = task

    def _cleanup(done_task: asyncio.Task[_T]) -> None:
        if loop_tasks.get(flight_key) is done_task:
            loop_tasks.pop(flight_key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


class _BudgetExhaustedError(httpx.ReadTimeout):
    """超過總牆鐘請求預算時拋出的逾時例外，相容 httpx.ReadTimeout 呼叫端契約。"""


class _CooldownActiveError(Exception):
    """全域限流冷卻啟動中時於內部短路的例外，避免排隊請求再打上游或重複累加冷卻。"""


def _classify_http_status(status_code: int) -> str:
    """將上游 HTTP 狀態碼對應至結構化錯誤代碼。"""
    if status_code == 429:
        return "rate_limited"
    if status_code == 404:
        return "upstream_404"
    if status_code == 403:
        return "upstream_403"
    return "upstream_error"


def _parse_atom_entries(xml_text: str, limit: int) -> list[dict[str, str]]:
    """解析 Reddit Atom XML 回應為標準化貼文清單。

    若 XML 超過安全上限、含禁止宣告、格式損毀或非合法 Atom 文件，
    會拋出 ``ET.ParseError`` 供呼叫端降級處理。
    """
    if len(xml_text) > _MAX_XML_BYTES or len(xml_text.encode("utf-8")) > _MAX_XML_BYTES:
        raise ET.ParseError("Atom XML 回應超過大小上限 (2 MiB)")
    if _FORBIDDEN_XML_DECL_RE.search(xml_text):
        raise ET.ParseError("Atom XML 含有禁止的 DOCTYPE 或 ENTITY 宣告")

    root = ET.fromstring(xml_text)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ET.ParseError(f"非預期 Atom 根節點: {root.tag}")
    if limit <= 0:
        return []
    entries = root.findall("atom:entry", _ATOM_NS)

    posts: list[dict[str, str]] = []
    for entry in entries[:limit]:
        title = entry.find("atom:title", _ATOM_NS)
        title_text = (
            title.text if title is not None and title.text is not None else "N/A"
        )

        category = entry.find("atom:category", _ATOM_NS)
        sub = (
            category.attrib.get("label", "unknown")
            if category is not None
            else "unknown"
        )
        sub = sub.replace("r/", "")

        published = entry.find("atom:published", _ATOM_NS)
        published_text = (
            published.text
            if published is not None and published.text is not None
            else ""
        )

        link = entry.find("atom:link", _ATOM_NS)
        link_url = link.attrib.get("href", "") if link is not None else ""

        posts.append(
            {
                "title": title_text or "N/A",
                "subreddit": sub,
                "published": published_text,
                "url": link_url,
            }
        )
    return posts


def _extract_query_tokens(
    symbol_clean: str, company_name: str, custom_query: str
) -> list[str]:
    """從代碼、公司名稱與布林查詢字串萃取出待比對的關鍵字清單。"""
    raw_tokens: list[str] = []
    if symbol_clean.strip():
        raw_tokens.append(symbol_clean.strip())
    if company_name.strip():
        raw_tokens.append(company_name.strip())

    if custom_query.strip():
        quoted = re.findall(r'"([^"]+)"', custom_query)
        raw_tokens.extend(quoted)

        unquoted_text = re.sub(r'"[^"]*"', " ", custom_query)
        unquoted_text = unquoted_text.replace("(", " ").replace(")", " ")
        for piece in unquoted_text.split():
            if piece.upper() in {"OR", "AND", "NOT"}:
                continue
            raw_tokens.append(piece)

    tokens: list[str] = []
    seen: set[str] = set()
    for raw in raw_tokens:
        cleaned = raw.strip().lstrip("$").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            tokens.append(cleaned)
    return tokens


def _entry_matches_query(
    title: str, symbol_clean: str, company_name: str, custom_query: str
) -> bool:
    """以詞界正規表示式（不分大小寫）比對貼文標題是否符合目標標的查詢。"""
    if not title or title == "N/A":
        return False

    tokens = _extract_query_tokens(symbol_clean, company_name, custom_query)
    for token in tokens:
        pattern = rf"(?<!\w){re.escape(token)}(?!\w)"
        if re.search(pattern, title, re.IGNORECASE):
            return True
    return False


def _format_symbol_response(
    posts_list: list[dict[str, str]],
) -> dict[str, Any]:
    """組裝個股 Reddit 查詢的成功回應格式。"""
    if not posts_list:
        empty_posts: list[dict[str, str]] = []
        return {
            "status": "success",
            "data": _NO_POSTS_MESSAGE,
            "posts": empty_posts,
        }

    posts_text = "".join(
        f"[{post['subreddit']}] {post['title']}\n" for post in posts_list
    )
    return {
        "status": "success",
        "data": posts_text,
        "posts": posts_list,
    }


def _deduplicate_posts(posts: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """依 URL 與標題去除重複貼文，並依發佈時間降冪排序後截斷至上限。"""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    unique_posts: list[dict[str, str]] = []

    for post in posts:
        url = post.get("url", "").strip()
        title = post.get("title", "").strip()
        title_key = title.lower() if title and title != "N/A" else ""

        if url and url in seen_urls:
            continue
        if title_key and title_key in seen_titles:
            continue

        if url:
            seen_urls.add(url)
        if title_key:
            seen_titles.add(title_key)
        unique_posts.append(post)

    unique_posts.sort(key=lambda item: item.get("published", ""), reverse=True)
    return unique_posts[: max(limit, 0)]


def _stale_cutoff(expiry: float) -> float:
    """回傳快取條目的過期降級截止時間戳（自建立起算最長保留 2 小時）。"""
    return expiry + (_STALE_CACHE_MAX_AGE_SEC - _REDDIT_CACHE_TTL)


def _prune_expired_cache(now: float) -> None:
    """移除超過過期降級保留期限的快取條目。"""
    expired_keys = [
        key
        for key, (_, expiry) in _reddit_cache.items()
        if now >= _stale_cutoff(expiry)
    ]
    for key in expired_keys:
        _reddit_cache.pop(key, None)


def _set_cache_entry(
    cache_key: str,
    data: dict[str, Any],
    ttl: float = _REDDIT_CACHE_TTL,
) -> None:
    """寫入有界快取：先清理過期降級條目，再依最舊到期時間逐出至容量上限內。"""
    now = time.time()
    _prune_expired_cache(now)
    _reddit_cache.pop(cache_key, None)
    while len(_reddit_cache) >= _MAX_CACHE_ENTRIES:
        oldest_key = min(_reddit_cache, key=lambda k: _reddit_cache[k][1])
        _reddit_cache.pop(oldest_key, None)
    _reddit_cache[cache_key] = (data, now + ttl)


def _get_cache_entry(
    cache_key: str, *, allow_stale: bool = False
) -> tuple[dict[str, Any], bool] | None:
    """讀取快取條目，回傳 ``(payload, is_stale)`` 或 ``None``。"""
    cached = _reddit_cache.get(cache_key)
    if cached is None:
        return None
    data, expiry = cached
    now = time.time()
    if now < expiry:
        return data, False
    if now >= _stale_cutoff(expiry):
        _reddit_cache.pop(cache_key, None)
        return None
    if allow_stale:
        return data, True
    return None


def _stale_response_copy(data: dict[str, Any]) -> dict[str, Any]:
    """回傳標記 ``stale=True`` 的淺拷貝回應，避免汙染快取原始字典。"""
    return {**data, "stale": True}


def _get_cached_feed_with_staleness(
    allow_stale: bool = False,
) -> tuple[list[dict[str, str]], bool] | None:
    """從本地快取讀取最新貼文清單，優先回傳未過期資料，必要時回傳可降級之過期資料。"""
    now = time.time()
    preferred_key = f"__feed__|{_FEED_CACHE_LIMIT}"
    candidate_keys = [preferred_key] + [
        k for k in _reddit_cache if k.startswith("__feed__|") and k != preferred_key
    ]
    stale_match: list[dict[str, str]] | None = None

    for key in candidate_keys:
        cached = _reddit_cache.get(key)
        if cached is None:
            continue
        data, expiry = cached
        if data.get("status") != "success":
            continue
        raw_posts = data.get("data")
        if not isinstance(raw_posts, list):
            continue
        if now < expiry:
            return raw_posts, False
        if allow_stale and now < _stale_cutoff(expiry) and stale_match is None:
            stale_match = raw_posts

    if stale_match is not None:
        return stale_match, True
    return None


def _get_cached_feed_entries(
    allow_stale: bool = False,
) -> list[dict[str, str]] | None:
    """從本地快取讀取最新貼文清單，供個股搜尋最後一線降級使用。"""
    matched = _get_cached_feed_with_staleness(allow_stale=allow_stale)
    return matched[0] if matched is not None else None


async def _fetch_reddit_rss(
    client: httpx.AsyncClient,
    url: str,
    max_retries: int = 3,
    deadline: float | None = None,
) -> httpx.Response:
    """帶指數退避、抖動與每迴圈間隔守衛的 Reddit RSS 請求，統一處理 429 與總預算。"""
    headers = {"User-Agent": REDDIT_USER_AGENT}
    base_delay = 5.0
    last_resp: httpx.Response | None = None
    last_retry_after: float | None = None
    guard = _get_loop_guard()

    def _return_last_or_exhausted() -> httpx.Response:
        if last_resp is not None:
            if last_resp.status_code == 429:
                _trip_cooldown(retry_after=last_retry_after)
            return last_resp
        raise _BudgetExhaustedError("已超過總請求時間預算")

    for attempt in range(max_retries + 1):
        if _cooldown_remaining() > 0.0:
            raise _CooldownActiveError("Reddit 全域限流冷卻中，中止請求")

        jitter = random.uniform(0.3, 1.0)
        if deadline is not None:
            remaining = deadline - _now_monotonic()
            if remaining <= 0:
                return _return_last_or_exhausted()
            await asyncio.sleep(min(jitter, remaining))
            req_remaining = deadline - _now_monotonic()
            if req_remaining <= 0:
                return _return_last_or_exhausted()
        else:
            await asyncio.sleep(jitter)

        async with guard.semaphore:
            if _cooldown_remaining() > 0.0:
                raise _CooldownActiveError("Reddit 全域限流冷卻中，中止排隊請求")

            slot_now = _now_monotonic()
            slot_remaining: float | None = None
            if deadline is not None:
                slot_remaining = deadline - slot_now
                if slot_remaining <= 0:
                    return _return_last_or_exhausted()

            wait_sec = guard.reserve_slot(slot_now)
            if wait_sec > 0.0:
                if slot_remaining is not None:
                    await asyncio.sleep(min(wait_sec, slot_remaining))
                else:
                    await asyncio.sleep(wait_sec)

            if _cooldown_remaining() > 0.0:
                raise _CooldownActiveError("Reddit 全域限流冷卻中，中止請求")

            sent_at = _now_monotonic()
            epoch_at_send = _cooldown_epoch
            if deadline is not None:
                req_remaining = deadline - sent_at
                if req_remaining <= 0:
                    return _return_last_or_exhausted()
                try:
                    resp = await asyncio.wait_for(
                        client.get(url, headers=headers),
                        timeout=min(_REQUEST_TIMEOUT_SEC, req_remaining),
                    )
                except TimeoutError as exc:
                    if (
                        req_remaining <= _REQUEST_TIMEOUT_SEC
                        or _now_monotonic() >= deadline
                    ):
                        raise _BudgetExhaustedError("請求超過剩餘牆鐘預算") from exc
                    raise httpx.ReadTimeout("單次請求逾時") from exc
            else:
                resp = await client.get(url, headers=headers)

        last_resp = resp

        if 200 <= resp.status_code < 300:
            _mark_reddit_ok(sent_at, epoch=epoch_at_send)
            return resp

        if resp.status_code != 429:
            return resp

        parsed_retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
        last_retry_after = parsed_retry_after

        if attempt >= max_retries:
            _trip_cooldown(retry_after=parsed_retry_after)
            return resp

        if parsed_retry_after is not None:
            if parsed_retry_after > _MAX_RETRY_DELAY_SEC:
                logger.warning(
                    f"Reddit RSS 429 要求 Retry-After {parsed_retry_after:.1f}s "
                    f"超過單次重試上限 {_MAX_RETRY_DELAY_SEC:.0f}s，立即中止重試並啟動冷卻"
                )
                _trip_cooldown(retry_after=parsed_retry_after)
                return resp
            delay = parsed_retry_after
        else:
            delay = min(
                base_delay * (2**attempt) + random.uniform(1.0, 3.0),
                _MAX_RETRY_DELAY_SEC,
            )

        if deadline is not None and _now_monotonic() + delay >= deadline:
            logger.warning(
                f"Reddit RSS 429 Too Many Requests（第 {attempt + 1} 次），"
                f"退避 {delay:.1f}s 將超過總預算，中止重試"
            )
            _trip_cooldown(retry_after=parsed_retry_after)
            return resp

        logger.warning(
            f"Reddit RSS 429 Too Many Requests（第 {attempt + 1} 次），{delay:.1f}s 後重試"
        )
        await asyncio.sleep(delay)

    assert last_resp is not None
    return last_resp


async def _fetch_and_parse_url(
    client: httpx.AsyncClient,
    url: str,
    limit: int,
    max_retries: int = 3,
    deadline: float | None = None,
) -> tuple[list[dict[str, str]] | None, str | None, str | None, bool]:
    """抓取並解析單一 Atom RSS URL，回傳 ``(entries, error_code, error_detail, is_budget_exhausted)``。"""
    try:
        resp = await _fetch_reddit_rss(
            client, url, max_retries=max_retries, deadline=deadline
        )
        if resp.status_code >= 400:
            code = _classify_http_status(resp.status_code)
            return None, code, f"HTTP {resp.status_code} ({url})", False
        entries = _parse_atom_entries(resp.text, limit=limit)
        return entries, None, None, False
    except _CooldownActiveError:
        remaining = _cooldown_remaining()
        return (
            None,
            "rate_limited",
            f"Reddit 限流冷卻中（剩餘 {remaining:.0f}s）",
            False,
        )
    except _BudgetExhaustedError as e:
        return None, "timeout", f"連線逾時: {e}", True
    except httpx.TimeoutException as e:
        return None, "timeout", f"連線逾時: {e}", False
    except httpx.HTTPStatusError as e:
        code = _classify_http_status(e.response.status_code)
        return None, code, f"HTTP {e.response.status_code}: {e}", False
    except ET.ParseError as e:
        return None, "upstream_error", f"Atom XML 解析失敗: {e}", False
    except Exception as e:
        return None, "upstream_error", str(e), False


async def _fetch_feed_entries_impl(
    client: httpx.AsyncClient | None,
    limit: int,
    deadline: float | None = None,
) -> tuple[list[dict[str, str]] | None, str | None, str | None, bool]:
    """實際執行版塊最新貼文抓取；遭遇 429 時立即短路，其餘錯誤才降級逐版塊抓取。"""
    owned_client: httpx.AsyncClient | None = None
    active_client = client
    if active_client is None:
        owned_client = httpx.AsyncClient(
            timeout=_REQUEST_TIMEOUT_SEC, follow_redirects=True
        )
        active_client = owned_client

    try:
        multi_sub = "+".join(_TARGET_SUBREDDITS)
        multireddit_url = f"https://www.reddit.com/r/{multi_sub}/new.rss?limit={limit}"

        entries, err_code, err_detail, err_budget = await _fetch_and_parse_url(
            active_client,
            multireddit_url,
            limit=limit,
            max_retries=2,
            deadline=deadline,
        )
        if entries is not None:
            return entries, None, None, False

        if err_code == "rate_limited":
            logger.warning(
                f"Multireddit new.rss 觸發 429 限流（{err_detail}），立即停止逐版塊降級請求"
            )
            return None, err_code, err_detail, err_budget

        logger.warning(
            f"Multireddit new.rss 抓取失敗（{err_code}: {err_detail}），降級為逐版塊抓取..."
        )

        merged_posts: list[dict[str, str]] = []
        any_succeeded = False
        last_code = err_code
        last_detail = err_detail
        last_budget = err_budget

        for sub in _TARGET_SUBREDDITS:
            cooldown_rem = _cooldown_remaining()
            if cooldown_rem > 0.0:
                last_code = "rate_limited"
                last_detail = f"Reddit 限流冷卻中（剩餘 {cooldown_rem:.0f}s）"
                last_budget = False
                break
            if deadline is not None and _now_monotonic() >= deadline:
                logger.warning("已達 Reddit RSS 總牆鐘時間上限，停止後續版塊降級請求。")
                break

            sub_url = f"https://www.reddit.com/r/{sub}/new.rss?limit={limit}"
            sub_entries, sub_code, sub_detail, sub_budget = await _fetch_and_parse_url(
                active_client, sub_url, limit=limit, max_retries=1, deadline=deadline
            )
            if sub_entries is not None:
                any_succeeded = True
                merged_posts.extend(sub_entries)
            else:
                if sub_code == "rate_limited":
                    logger.warning(
                        f"版塊 r/{sub} new.rss 觸發 429 限流（{sub_detail}），"
                        "立即停止剩餘版塊請求"
                    )
                    last_code = sub_code
                    last_detail = sub_detail
                    last_budget = sub_budget
                    break
                if not sub_budget or last_code is None:
                    last_code = sub_code
                    last_detail = sub_detail
                    last_budget = sub_budget

        if any_succeeded:
            return _deduplicate_posts(merged_posts, limit=limit), None, None, False

        return (
            None,
            last_code or "upstream_error",
            last_detail or "所有版塊抓取均失敗",
            last_budget,
        )
    finally:
        if owned_client is not None:
            await owned_client.aclose()


async def _fetch_feed_entries(
    client: httpx.AsyncClient | None,
    limit: int,
    deadline: float | None = None,
) -> tuple[list[dict[str, str]] | None, str | None, str | None, bool]:
    """抓取版塊最新貼文清單，同迴圈內相同上限的並發呼叫以 single-flight 合併。"""
    return await _run_single_flight(
        f"feed:{limit}",
        lambda: _fetch_feed_entries_impl(client, limit=limit, deadline=deadline),
    )


def _build_rate_limited_error(detail: str) -> dict[str, Any]:
    """組裝含 retry_after 資訊的 429 錯誤回應，供上游核心同步冷卻狀態。"""
    remaining = _cooldown_remaining()
    return {
        "status": "error",
        "error_code": "rate_limited",
        "retry_after": round(remaining, 1),
        "data": f"本地端執行例外: {detail}",
    }


@router.get("/api/v1/scrape/reddit/feed")
async def scrape_reddit_feed(
    limit: int = Query(100, ge=1, le=100, description="抓取貼文數量上限"),
) -> dict[str, Any]:
    """一次性抓取版塊最新貼文清單（不帶關鍵字），交由上游本地端做多標的關鍵字比對。

    相較於逐標的呼叫 /api/v1/scrape/reddit/{symbol}，這個端點讓批次任務
    （例如每日 watchlist 情緒快取更新）只需對 Reddit 發出 1 次請求，
    大幅降低請求數量與 429 風險。

    註：此路由必須註冊在 /api/v1/scrape/reddit/{symbol} 之前，
    否則 "feed" 會被動態路由當成 symbol 攔截。
    """
    cache_key = f"__feed__|{limit}"
    fresh_cached = _get_cache_entry(cache_key, allow_stale=False)
    if fresh_cached is not None:
        return fresh_cached[0]

    async def _execute_feed() -> dict[str, Any]:
        cached_again = _get_cache_entry(cache_key, allow_stale=False)
        if cached_again is not None:
            return cached_again[0]

        cooldown_rem = _cooldown_remaining()
        if cooldown_rem > 0.0:
            stale_cached = _get_cache_entry(cache_key, allow_stale=True)
            if stale_cached is not None:
                return _stale_response_copy(stale_cached[0])
            return _cooldown_error_payload(cooldown_rem)

        deadline = _now_monotonic() + _TOTAL_FETCH_BUDGET_SEC
        try:
            posts, err_code, err_detail, _ = await _fetch_feed_entries(
                None, limit=limit, deadline=deadline
            )
            if posts is not None:
                result: dict[str, Any] = {"status": "success", "data": posts}
                _set_cache_entry(cache_key, result)
                return result

            stale_cached = _get_cache_entry(cache_key, allow_stale=True)
            if stale_cached is not None:
                return _stale_response_copy(stale_cached[0])

            final_code = err_code or "upstream_error"
            final_detail = err_detail or "未知錯誤"
            logger.error(f"Reddit RSS feed 執行失敗 [{final_code}]: {final_detail}")
            if final_code == "rate_limited":
                return _build_rate_limited_error(final_detail)
            return {
                "status": "error",
                "error_code": final_code,
                "data": f"本地端執行例外: {final_detail}",
            }
        except Exception as e:
            logger.error(f"Reddit RSS feed 執行嚴重例外: {str(e)}")
            return {
                "status": "error",
                "error_code": "upstream_error",
                "data": f"本地端執行例外: {str(e)}",
            }

    return await _run_single_flight(f"feed_endpoint:{limit}", _execute_feed)


@router.get("/api/v1/scrape/reddit/{symbol}")
async def scrape_reddit(
    symbol: str,
    company_name: str = Query("", description="公司名稱"),
    custom_query: str = Query("", description="自訂搜尋條件"),
    limit: int = Query(5, ge=1, le=50, description="回傳的貼文數量上限"),
) -> dict[str, Any]:
    symbol_clean = symbol.replace("$", "").strip().upper()

    if custom_query:
        q_term = custom_query
    elif company_name:
        q_term = f'"{symbol_clean}" OR "{company_name}"'
    else:
        q_term = f'"{symbol_clean}"'

    q_encoded = urllib.parse.quote(q_term, safe="")

    cache_key = f"{q_term.lower()}|{limit}"
    fresh_cached = _get_cache_entry(cache_key, allow_stale=False)
    if fresh_cached is not None:
        return fresh_cached[0]

    def _zero_network_fallback(
        err_code: str,
        err_detail: str,
        *,
        from_cooldown: bool = False,
        cooldown_rem: float = 0.0,
    ) -> dict[str, Any]:
        """在 429 或全域冷卻期間，零網路存取檢查過期標的快取與快取版塊貼文。"""
        stale_symbol = _get_cache_entry(cache_key, allow_stale=True)
        if stale_symbol is not None:
            return _stale_response_copy(stale_symbol[0])

        cached_feed = _get_cached_feed_with_staleness(allow_stale=True)
        if cached_feed is not None:
            feed_entries, feed_is_stale = cached_feed
            matched = [
                post
                for post in feed_entries
                if _entry_matches_query(
                    post.get("title", ""),
                    symbol_clean,
                    company_name,
                    custom_query,
                )
            ][: max(limit, 0)]
            result = _format_symbol_response(matched)
            if feed_is_stale:
                return _stale_response_copy(result)
            if err_code != "rate_limited" and not from_cooldown:
                _set_cache_entry(cache_key, result)
            return result

        if from_cooldown:
            return _cooldown_error_payload(cooldown_rem)

        logger.error(f"[{symbol_clean}] Reddit RSS 執行失敗 [{err_code}]: {err_detail}")
        if err_code == "rate_limited":
            return _build_rate_limited_error(err_detail)
        return {
            "status": "error",
            "error_code": err_code,
            "data": f"本地端執行例外: {err_detail}",
        }

    async def _execute_symbol() -> dict[str, Any]:
        cached_again = _get_cache_entry(cache_key, allow_stale=False)
        if cached_again is not None:
            return cached_again[0]

        cooldown_rem = _cooldown_remaining()
        if cooldown_rem > 0.0:
            return _zero_network_fallback(
                "rate_limited",
                "",
                from_cooldown=True,
                cooldown_rem=cooldown_rem,
            )

        multi_sub = "+".join(_TARGET_SUBREDDITS)
        primary_url = (
            f"https://www.reddit.com/r/{multi_sub}/search.rss"
            f"?q={q_encoded}"
            f"&restrict_sr=on"
            f"&sort=new"
            f"&t=day"
        )
        global_search_url = (
            f"https://www.reddit.com/search.rss?q={q_encoded}&sort=new&t=day"
        )

        deadline = _now_monotonic() + _TOTAL_FETCH_BUDGET_SEC
        last_code: str | None = None
        last_detail: str | None = None

        try:
            async with httpx.AsyncClient(
                timeout=_REQUEST_TIMEOUT_SEC, follow_redirects=True
            ) as client:
                # 第一層：Multireddit search.rss
                entries, err_code, err_detail, _ = await _fetch_and_parse_url(
                    client, primary_url, limit=limit, max_retries=2, deadline=deadline
                )
                if entries is not None:
                    result = _format_symbol_response(entries)
                    _set_cache_entry(cache_key, result)
                    return result

                if err_code == "rate_limited":
                    logger.warning(
                        f"[{symbol_clean}] 主搜尋 Multireddit search.rss 觸發 429 限流"
                        f"（{err_detail}），立即中止後續網路備援"
                    )
                    return _zero_network_fallback(
                        "rate_limited", err_detail or "HTTP 429"
                    )

                last_code, last_detail = err_code, err_detail
                logger.warning(
                    f"[{symbol_clean}] 主搜尋 Multireddit search.rss 失敗"
                    f"（{err_code}: {err_detail}），切換至全站 search.rss 備援..."
                )

                # 第二層：全站 search.rss
                cooldown_rem = _cooldown_remaining()
                if cooldown_rem > 0.0:
                    return _zero_network_fallback(
                        "rate_limited",
                        "",
                        from_cooldown=True,
                        cooldown_rem=cooldown_rem,
                    )
                if _now_monotonic() < deadline:
                    (
                        global_entries,
                        g_code,
                        g_detail,
                        g_budget,
                    ) = await _fetch_and_parse_url(
                        client,
                        global_search_url,
                        limit=limit,
                        max_retries=1,
                        deadline=deadline,
                    )
                    if global_entries is not None:
                        result = _format_symbol_response(global_entries)
                        _set_cache_entry(cache_key, result)
                        return result

                    if g_code == "rate_limited":
                        logger.warning(
                            f"[{symbol_clean}] 全站 search.rss 觸發 429 限流"
                            f"（{g_detail}），立即中止後續網路備援"
                        )
                        return _zero_network_fallback(
                            "rate_limited", g_detail or "HTTP 429"
                        )

                    if not g_budget or last_code is None:
                        last_code, last_detail = g_code, g_detail
                    logger.warning(
                        f"[{symbol_clean}] 全站 search.rss 失敗"
                        f"（{g_code}: {g_detail}），降級為最新貼文清單本地比對..."
                    )

                # 第三層：使用未過期快取或最新抓取之 new.rss 清單並做本地關鍵字過濾
                fresh_feed = _get_cached_feed_with_staleness(allow_stale=False)
                feed_entries: list[dict[str, str]] | None = (
                    fresh_feed[0] if fresh_feed is not None else None
                )
                if feed_entries is None:
                    cooldown_rem = _cooldown_remaining()
                    if cooldown_rem > 0.0:
                        return _zero_network_fallback(
                            "rate_limited",
                            "",
                            from_cooldown=True,
                            cooldown_rem=cooldown_rem,
                        )
                if feed_entries is None and _now_monotonic() < deadline:
                    (
                        fetched_feed,
                        f_code,
                        f_detail,
                        f_budget,
                    ) = await _fetch_feed_entries(
                        None, limit=_FEED_CACHE_LIMIT, deadline=deadline
                    )
                    if fetched_feed is not None:
                        feed_entries = fetched_feed
                        feed_cache_payload: dict[str, Any] = {
                            "status": "success",
                            "data": fetched_feed,
                        }
                        _set_cache_entry(
                            f"__feed__|{_FEED_CACHE_LIMIT}", feed_cache_payload
                        )
                    elif f_code == "rate_limited":
                        return _zero_network_fallback(
                            "rate_limited", f_detail or "HTTP 429"
                        )
                    elif not f_budget or last_code is None:
                        last_code, last_detail = f_code, f_detail

                if feed_entries is not None:
                    matched = [
                        post
                        for post in feed_entries
                        if _entry_matches_query(
                            post.get("title", ""),
                            symbol_clean,
                            company_name,
                            custom_query,
                        )
                    ][: max(limit, 0)]
                    result = _format_symbol_response(matched)
                    _set_cache_entry(cache_key, result)
                    return result

            return _zero_network_fallback(
                last_code or "upstream_error", last_detail or "未知錯誤"
            )

        except Exception as e:
            logger.error(f"Reddit RSS 執行嚴重例外: {str(e)}")
            return {
                "status": "error",
                "error_code": "upstream_error",
                "data": f"本地端執行例外: {str(e)}",
            }

    return await _run_single_flight(f"symbol:{cache_key}", _execute_symbol)
