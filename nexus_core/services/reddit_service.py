import asyncio
import logging
import math
import re
import time
import urllib.parse
from typing import Any, Mapping, Optional, Sequence

import httpx

import config
from database.cache import get_kv_cache_fresh, save_kv_cache
from services import api_budget, rate_gate
from services.bounded_cache import BoundedCache
from services.edge_auth import edge_client_kwargs
from services.rate_gate import (
    RateGateCooldownError,
    RateGateQueueFullError,
    RateGateTimeoutError,
    get_gate,
    parse_retry_after,
)
from services.single_flight import SingleFlightManager

logger = logging.getLogger(__name__)

# 記憶體短快取：避免同一輪分析或短時間內重複查詢相同標的的 Reddit 情緒
_REDDIT_MEM_CACHE_TTL_SECONDS: float = 600.0
_reddit_mem_cache: BoundedCache = BoundedCache(max_size=128)

# 08:30 ET 每日批次快取的可用寬限上限（涵蓋交易日與隔夜）。
REDDIT_CACHE_FALLBACK_MAX_AGE_SECONDS: float = 36 * 3600.0
REDDIT_NO_MATCH_MESSAGE: str = "過去 24 小時內無相關討論。"
REDDIT_CACHE_MARKER: str = "[快取]"

# 具名錯誤哨兵字串：用於區分失敗原因，並確保 is_reddit_error_text 僅匹配服務錯誤而非貼文標題。
REDDIT_ERR_TUNNEL_UNSET: str = "尚未配置本地 Tunnel URL，暫不抓取 Reddit 情緒。"
REDDIT_ERR_TIMEOUT: str = "本地節點連線超時。"
REDDIT_ERR_RATE_LIMITED: str = "Reddit 上游限流 (429)，暫無情緒資料。"
REDDIT_ERR_UPSTREAM_HTTP: str = "Reddit 上游端點異常 (404/403)，暫無情緒資料。"
REDDIT_ERR_EDGE_GENERIC: str = "本地備援節點發生錯誤，暫無情緒資料。"
REDDIT_ERR_CONNECTION: str = "邊緣運算節點連線異常。"

_ERROR_SENTINELS: tuple[str, ...] = (
    REDDIT_ERR_TUNNEL_UNSET,
    REDDIT_ERR_TIMEOUT,
    REDDIT_ERR_RATE_LIMITED,
    REDDIT_ERR_UPSTREAM_HTTP,
    REDDIT_ERR_EDGE_GENERIC,
    REDDIT_ERR_CONNECTION,
    "本地端執行例外:",
)

_CACHED_POST_RE = re.compile(r"^\[([^\]]+)\]\s+(.+)$")
_EN_WORD_RE = re.compile(r"[a-zA-Z']+")

_EN_NEGATORS: frozenset[str] = frozenset(
    {
        "not",
        "no",
        "never",
        "don't",
        "dont",
        "didn't",
        "didnt",
        "isn't",
        "isnt",
        "aren't",
        "arent",
        "won't",
        "wont",
        "can't",
        "cant",
        "hardly",
    }
)

_EN_BULLISH_TERMS: frozenset[str] = frozenset(
    {
        "bull",
        "bullish",
        "calls",
        "call",
        "moon",
        "mooning",
        "rocket",
        "yolo",
        "buy",
        "buying",
        "long",
        "beat",
        "beats",
        "soar",
        "soars",
        "soaring",
        "surge",
        "surges",
        "breakout",
        "rally",
        "upgrade",
        "upgraded",
        "ath",
        "accumulate",
        "undervalued",
        "squeeze",
        "rip",
        "ripping",
        "tendies",
        "pump",
        "pumping",
        "oversold",
    }
)

_EN_BEARISH_TERMS: frozenset[str] = frozenset(
    {
        "bear",
        "bearish",
        "puts",
        "put",
        "crash",
        "crashing",
        "dump",
        "dumping",
        "sell",
        "selling",
        "short",
        "shorting",
        "miss",
        "misses",
        "missed",
        "plunge",
        "plunges",
        "tank",
        "tanking",
        "drill",
        "drilling",
        "downgrade",
        "overvalued",
        "bubble",
        "wrecked",
        "shambles",
        "destroyed",
        "collapse",
        "rug",
        "bagholder",
        "drop",
        "drops",
        "selloff",
        "fall",
        "falling",
    }
)

_ZH_BULLISH_TERMS: tuple[str, ...] = (
    "看多",
    "樂觀",
    "買進",
    "加碼",
    "突破",
    "暴漲",
    "大漲",
    "起飛",
    "超預期",
    "做多",
)

_ZH_BEARISH_TERMS: tuple[str, ...] = (
    "看空",
    "悲觀",
    "恐慌",
    "崩盤",
    "暴跌",
    "大跌",
    "做空",
    "放空",
    "減碼",
    "出貨",
    "破底",
    "泡沫",
)

_ZH_NEGATORS: tuple[str, ...] = ("不要", "沒有", "不", "沒", "別", "非", "未")
_ZH_CLAUSE_BOUNDARY_RE = re.compile(r"[，,。！!？?；;：:\s]+")
_ZH_NON_NEGATING_COMPOUNDS_RE = re.compile(
    r"(?:不得不|非常|非凡|未來|不斷|不錯|不少|不只|不僅|別人)"
)

_EDGE_ERROR_CODE_MAP: dict[str, str] = {
    "rate_limited": REDDIT_ERR_RATE_LIMITED,
    "upstream_404": REDDIT_ERR_UPSTREAM_HTTP,
    "upstream_403": REDDIT_ERR_UPSTREAM_HTTP,
    "timeout": REDDIT_ERR_TIMEOUT,
    "upstream_error": REDDIT_ERR_EDGE_GENERIC,
}


def is_reddit_error_text(text: Optional[str]) -> bool:
    """僅比對已知的 Reddit 服務錯誤哨兵字串（精確／前綴比對），不誤傷貼文標題。"""
    if not text:
        return False
    cleaned = text.strip()
    if not cleaned:
        return False
    return any(
        cleaned == sentinel or cleaned.startswith(sentinel)
        for sentinel in _ERROR_SENTINELS
    )


def _parse_cached_reddit_posts(cached_text: str) -> list[dict[str, str]]:
    """將 kv_cache 中的 `[subreddit] title` 多行文字解析為結構化貼文清單。"""
    posts: list[dict[str, str]] = []
    for raw_line in cached_text.splitlines():
        line = raw_line.strip()
        if not line or line == REDDIT_CACHE_MARKER or line == REDDIT_NO_MATCH_MESSAGE:
            continue
        match = _CACHED_POST_RE.match(line)
        if not match:
            continue
        subreddit, title = match.group(1).strip(), match.group(2).strip()
        if not title:
            continue
        posts.append(
            {
                "subreddit": subreddit or "reddit",
                "title": title,
                "url": "",
                "published": "",
            }
        )
    return posts


def _is_zh_negated(title: str, pos: int) -> bool:
    """檢查中文情緒詞彙前方是否為同一子句內的真實否定詞，排除非否定複合詞。"""
    clause = _ZH_CLAUSE_BOUNDARY_RE.split(title[:pos])[-1]
    masked = _ZH_NON_NEGATING_COMPOUNDS_RE.sub(lambda m: "_" * len(m.group(0)), clause)
    return any(neg in masked[-3:] for neg in _ZH_NEGATORS)


def _score_title_sentiment(title: str) -> int:
    """以詞界金融詞庫與簡易否定視窗計算單一標題的方向淨分。"""
    score = 0
    tokens = _EN_WORD_RE.findall(title.lower())
    for idx, token in enumerate(tokens):
        window = tokens[max(0, idx - 2) : idx]
        negated = any(prev in _EN_NEGATORS for prev in window)
        if token in _EN_BULLISH_TERMS:
            score += -1 if negated else 1
        elif token in _EN_BEARISH_TERMS:
            score += 1 if negated else -1

    for terms, base_weight in ((_ZH_BULLISH_TERMS, 1), (_ZH_BEARISH_TERMS, -1)):
        for term in terms:
            start = 0
            while True:
                pos = title.find(term, start)
                if pos < 0:
                    break
                score += -base_weight if _is_zh_negated(title, pos) else base_weight
                start = pos + len(term)

    return score


def _map_error_label(error_text: str) -> str:
    """將服務錯誤哨兵對映為具體的失敗狀態標籤（皆保留「抓取失敗」或「無法」關鍵字）。"""
    cleaned = error_text.strip()
    if cleaned == REDDIT_ERR_TUNNEL_UNSET:
        return "⚠️ 無法抓取 (未配置邊緣節點)"
    if cleaned == REDDIT_ERR_TIMEOUT:
        return "⚠️ 抓取失敗 (邊緣節點超時)"
    if cleaned == REDDIT_ERR_RATE_LIMITED:
        return "⚠️ 抓取失敗 (Reddit 上游限流)"
    if cleaned == REDDIT_ERR_UPSTREAM_HTTP:
        return "⚠️ 抓取失敗 (Reddit 上游異常)"
    return "⚠️ 抓取失敗 (邊緣節點異常)"


def classify_reddit_sentiment(
    reddit_text: Optional[str],
    reddit_posts: Optional[Sequence[Mapping[str, Any]]] = None,
) -> str:
    """根據貼文標題或服務錯誤狀態評定 Reddit 散戶情緒標籤。"""
    if not reddit_posts and is_reddit_error_text(reddit_text):
        return _map_error_label(str(reddit_text))

    is_cached = isinstance(reddit_text, str) and reddit_text.lstrip().startswith(
        REDDIT_CACHE_MARKER
    )
    suffix = f" {REDDIT_CACHE_MARKER}" if is_cached else ""

    titles: list[str] = []
    if reddit_posts:
        for post in reddit_posts:
            if isinstance(post, Mapping):
                title = str(post.get("title") or "").strip()
                if title:
                    titles.append(title)
    elif reddit_text:
        parsed_posts = _parse_cached_reddit_posts(reddit_text)
        if parsed_posts:
            titles = [p["title"] for p in parsed_posts]
        else:
            for raw_line in reddit_text.splitlines():
                line = raw_line.strip()
                if (
                    not line
                    or line == REDDIT_CACHE_MARKER
                    or line == REDDIT_NO_MATCH_MESSAGE
                    or is_reddit_error_text(line)
                ):
                    continue
                titles.append(line)

    if not titles:
        return f"⚖️ 中性{suffix}"

    total_score = sum(_score_title_sentiment(title) for title in titles)
    if total_score > 0:
        return f"🚀 樂觀 (Bullish){suffix}"
    if total_score < 0:
        return f"💀 恐慌 (Bearish){suffix}"
    return f"⚖️ 中性{suffix}"


def _map_edge_error_message(response_json: Mapping[str, Any]) -> str:
    """依 edge JSON 回應的 error_code（並相容舊版 data 文字）挑選具體錯誤訊息。"""
    error_code = str(response_json.get("error_code") or "").strip().lower()
    if error_code in _EDGE_ERROR_CODE_MAP:
        return _EDGE_ERROR_CODE_MAP[error_code]

    data_str = str(response_json.get("data") or "").lower()
    if "429" in data_str:
        return REDDIT_ERR_RATE_LIMITED
    if "404" in data_str or "403" in data_str:
        return REDDIT_ERR_UPSTREAM_HTTP
    if "timeout" in data_str or "超時" in data_str or "逾時" in data_str:
        return REDDIT_ERR_TIMEOUT
    return REDDIT_ERR_EDGE_GENERIC


def _monotonic() -> float:
    """單調時鐘包裝（測試應 patch 本函式，勿直接 patch 全域 time.monotonic）。"""
    return time.monotonic()


def clear_reddit_cache() -> None:
    """清空 Reddit 記憶體短快取（主要供單元測試隔離使用）。"""
    _reddit_mem_cache.clear()


def is_reddit_rate_limited() -> bool:
    """回傳 Reddit 對外限流閘門目前是否處於全域冷卻中。"""
    return get_gate("reddit").in_cooldown()


def _extract_retry_after(response_json: Mapping[str, Any]) -> Optional[float]:
    """從 edge 回應 JSON 解析正有限數值 retry_after 秒數；無效時回傳 None。"""
    raw = response_json.get("retry_after")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _mem_cache_get(
    sym_clean: str, limit: int
) -> Optional[tuple[Optional[str], list[dict[str, str]]]]:
    key = (sym_clean, limit)
    if key not in _reddit_mem_cache:
        return None
    raw_data, posts, expires_at = _reddit_mem_cache[key]
    if _monotonic() >= expires_at:
        _reddit_mem_cache.pop(key, None)
        return None
    return raw_data, [dict(p) for p in posts]


def _mem_cache_set(
    sym_clean: str,
    limit: int,
    raw_data: Optional[str],
    posts: list[dict[str, str]],
) -> None:
    _reddit_mem_cache[(sym_clean, limit)] = (
        raw_data,
        [dict(p) for p in posts],
        _monotonic() + _REDDIT_MEM_CACHE_TTL_SECONDS,
    )


def _trip_reddit_rate_limit(
    gate: rate_gate.RateGate, endpoint: str, retry_after: Optional[float]
) -> None:
    api_budget.record_rate_limited("reddit", endpoint)
    gate.trip(retry_after=retry_after)


async def _try_kv_cache_fallback(
    symbol: str, limit: int
) -> Optional[tuple[str, list[dict[str, str]]]]:
    """當邊緣抓取失敗時，嘗試從 kv_cache 讀取 36 小時內有效的每日批次快取。"""
    try:
        cached = await asyncio.to_thread(
            get_kv_cache_fresh,
            f"reddit_sentiment_{symbol.upper()}",
            REDDIT_CACHE_FALLBACK_MAX_AGE_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"[{symbol}] 讀取 Reddit kv_cache 備援快取失敗: {exc}")
        return None
    if not isinstance(cached, str):
        return None
    cleaned = cached.strip()
    if not cleaned or is_reddit_error_text(cleaned):
        return None
    parsed_posts = _parse_cached_reddit_posts(cleaned)[: max(limit, 0)]
    return f"{REDDIT_CACHE_MARKER}\n{cleaned}", parsed_posts


async def _fetch_reddit_details(
    sym_clean: str, limit: int
) -> tuple[Optional[str], list[dict[str, str]]]:
    """經 RateGate 與 edge Tunnel 實際抓取單一標的 Reddit 情緒與貼文。"""
    empty_posts: list[dict[str, str]] = []
    gate = get_gate("reddit")

    try:
        logger.info(
            f"[{sym_clean}] 啟動邊緣運算呼叫，透過 Tunnel 要求本地端爬取 Reddit..."
        )

        base_url = config.TUNNEL_URL.rstrip("/")

        # 透過 StockAliasMatrix 取得別名與構建精準 Boolean Search Query
        from market_analysis.stock_alias_matrix import StockAliasMatrix

        aliases = await StockAliasMatrix.get_aliases_for_symbol(sym_clean)
        custom_query = StockAliasMatrix.build_reddit_query(sym_clean, aliases)
        sym_encoded = urllib.parse.quote(sym_clean, safe="")
        query_encoded = urllib.parse.quote(custom_query, safe="")
        req_url = (
            f"{base_url}/api/v1/scrape/reddit/{sym_encoded}"
            f"?limit={limit}&custom_query={query_encoded}"
        )

        async with gate.slot():
            api_budget.record_call(
                "reddit",
                "scrape_symbol",
                interactive=(rate_gate.current_lane() == "interactive"),
            )
            req_started_at = rate_gate.clock()
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                **edge_client_kwargs(),
            ) as client:
                res = await client.get(req_url)
                res.raise_for_status()
                response_json = res.json()

        if response_json.get("status") == "success":
            raw_data = response_json.get("data")
            posts: list[dict[str, str]] = response_json.get("posts") or []
            is_stale = response_json.get("stale") is True
            if not is_stale:
                gate.mark_ok(req_started_at)
                _mem_cache_set(sym_clean, limit, raw_data, posts)
                if (
                    isinstance(raw_data, str)
                    and raw_data.strip()
                    and not is_reddit_error_text(raw_data)
                    and (bool(posts) or raw_data.strip() != REDDIT_NO_MATCH_MESSAGE)
                ):
                    try:
                        await save_kv_cache(f"reddit_sentiment_{sym_clean}", raw_data)
                    except Exception as cache_exc:
                        logger.debug(
                            f"[{sym_clean}] 寫入 Reddit kv_cache 失敗（略過）: {cache_exc}"
                        )
            logger.info(
                f"[{sym_clean}] 成功從本地端取得 Reddit 資料！"
                + ("（edge 過期快取）" if is_stale else "")
            )
            return raw_data, [dict(p) for p in posts]

        err_msg = _map_edge_error_message(response_json)
        error_code = str(response_json.get("error_code") or "").strip().lower()
        if error_code == "rate_limited" or err_msg == REDDIT_ERR_RATE_LIMITED:
            _trip_reddit_rate_limit(
                gate, "scrape_symbol", _extract_retry_after(response_json)
            )
        logger.warning(
            f"[{sym_clean}] 本地端爬取發生內部錯誤 "
            f"[{response_json.get('error_code', 'unknown')}]: {response_json.get('data')}"
        )
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            logger.info(f"[{sym_clean}] 已降級採用 kv_cache Reddit 情緒快取。")
            return fallback
        return err_msg, empty_posts

    except RateGateCooldownError:
        logger.warning(f"[{sym_clean}] Reddit 閘門冷卻中，跳過邊緣請求。")
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            logger.info(f"[{sym_clean}] 冷卻中已降級採用 kv_cache Reddit 情緒快取。")
            return fallback
        return REDDIT_ERR_RATE_LIMITED, empty_posts
    except (RateGateTimeoutError, RateGateQueueFullError) as e:
        logger.warning(f"[{sym_clean}] Reddit 閘門排隊拒絕 ({e})，跳過邊緣請求。")
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            logger.info(
                f"[{sym_clean}] 閘門超時／滿載已降級採用 kv_cache Reddit 情緒快取。"
            )
            return fallback
        return REDDIT_ERR_TIMEOUT, empty_posts
    except httpx.TimeoutException:
        logger.warning(f"[{sym_clean}] Tunnel 請求超時，本地端無回應。")
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            logger.info(
                f"[{sym_clean}] Tunnel 超時，已降級採用 kv_cache Reddit 情緒快取。"
            )
            return fallback
        return REDDIT_ERR_TIMEOUT, empty_posts
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code if e.response is not None else 0
        logger.warning(f"[{sym_clean}] 呼叫本地 Tunnel HTTP 錯誤 ({status_code}): {e}")
        if status_code == 429:
            headers = e.response.headers if e.response is not None else None
            _trip_reddit_rate_limit(gate, "scrape_symbol", parse_retry_after(headers))
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            return fallback
        if status_code == 429:
            return REDDIT_ERR_RATE_LIMITED, empty_posts
        if status_code in (403, 404):
            return REDDIT_ERR_UPSTREAM_HTTP, empty_posts
        return REDDIT_ERR_CONNECTION, empty_posts
    except Exception as e:
        logger.warning(f"[{sym_clean}] 呼叫本地 Tunnel 失敗: {e}")
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            logger.info(
                f"[{sym_clean}] 連線異常，已降級採用 kv_cache Reddit 情緒快取。"
            )
            return fallback
        return REDDIT_ERR_CONNECTION, empty_posts


async def get_reddit_details(
    symbol: str, limit: int = 3, *, enable_tunnel: bool = True
) -> tuple[Optional[str], list[dict[str, str]]]:
    """透過 Cloudflare Tunnel 爬取 Reddit，同時回傳情緒摘要文字與結構化貼文清單 (含 URL)。

    Returns:
        (reddit_text, posts_list)
    """
    empty_posts: list[dict[str, str]] = []
    # ── Gate 1: 呼叫端明確關閉 ──────────────────────────────────
    if not enable_tunnel:
        logger.info(f"⏭️ [{symbol}] 呼叫端明確跳過本地 Tunnel (Reddit Scraper) 呼叫。")
        return None, empty_posts

    sym_clean = symbol.replace("$", "").strip().upper()

    # ── Gate 2: TUNNEL_URL 配置檢查 ─────────────────────────────
    if not getattr(config, "TUNNEL_URL", ""):
        fallback = await _try_kv_cache_fallback(sym_clean, limit)
        if fallback is not None:
            return fallback
        return REDDIT_ERR_TUNNEL_UNSET, empty_posts

    cached_mem = _mem_cache_get(sym_clean, limit)
    if cached_mem is not None:
        return cached_mem

    raw_data, posts = await SingleFlightManager.run(
        f"reddit_details_{sym_clean}_{limit}",
        _fetch_reddit_details,
        sym_clean,
        limit,
    )
    return raw_data, [dict(p) for p in posts]


async def get_reddit_context(
    symbol: str, limit: int = 3, *, enable_tunnel: bool = True
) -> Optional[str]:
    """透過 Cloudflare Tunnel 呼叫本地端爬取 Reddit。

    Returns:
        Reddit 情緒摘要文字，或 ``None`` 表示已跳過呼叫。
    """
    text, _ = await get_reddit_details(symbol, limit=limit, enable_tunnel=enable_tunnel)
    return text


async def _fetch_reddit_feed_posts() -> Optional[list[dict[str, str]]]:
    """透過 RateGate 抓取 edge 端 Reddit 最新貼文清單（供批次比對共用）。"""
    gate = get_gate("reddit")
    base_url = config.TUNNEL_URL.rstrip("/")
    req_url = f"{base_url}/api/v1/scrape/reddit/feed?limit=100"

    try:
        async with gate.slot():
            api_budget.record_call(
                "reddit",
                "feed",
                interactive=(rate_gate.current_lane() == "interactive"),
            )
            req_started_at = rate_gate.clock()
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                **edge_client_kwargs(),
            ) as client:
                res = await client.get(req_url)
                res.raise_for_status()
                response_json = res.json()

        if response_json.get("status") != "success":
            error_code = str(response_json.get("error_code") or "").strip().lower()
            err_msg = _map_edge_error_message(response_json)
            if error_code == "rate_limited" or err_msg == REDDIT_ERR_RATE_LIMITED:
                _trip_reddit_rate_limit(
                    gate, "feed", _extract_retry_after(response_json)
                )
            logger.warning(
                f"[批次] 本地端爬取發生內部錯誤 "
                f"[{response_json.get('error_code', 'unknown')}]: "
                f"{response_json.get('data')}"
            )
            return None

        if response_json.get("stale") is not True:
            gate.mark_ok(req_started_at)
        posts: list[dict[str, str]] = response_json.get("data") or []
        return posts
    except RateGateCooldownError:
        logger.warning("[批次] Reddit 閘門冷卻中，跳過邊緣請求。")
        return None
    except (RateGateTimeoutError, RateGateQueueFullError) as e:
        logger.warning(f"[批次] Reddit 閘門排隊拒絕 ({e})，跳過邊緣請求。")
        return None
    except httpx.TimeoutException:
        logger.warning("[批次] Tunnel 請求超時，本地端無回應。")
        return None
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code if e.response is not None else 0
        logger.warning(f"[批次] 呼叫本地 Tunnel HTTP 錯誤 ({status_code}): {e}")
        if status_code == 429:
            headers = e.response.headers if e.response is not None else None
            _trip_reddit_rate_limit(gate, "feed", parse_retry_after(headers))
        return None
    except Exception as e:
        logger.warning(f"[批次] 呼叫本地 Tunnel 失敗: {e}")
        return None


async def get_reddit_context_batch(
    symbols: list[str], limit_per_symbol: int = 5
) -> dict[str, Optional[str]]:
    """一次性抓取版塊最新貼文清單，並在本地端對多個標的做關鍵字比對。

    相較於逐標的呼叫 :func:`get_reddit_context`，本函式只對 Reddit 發出
    **1 次** HTTP 請求即可覆蓋整批 ``symbols``，大幅降低每日批次任務
    （如 watchlist 情緒快取更新）的請求數量與 429 風險。適合覆蓋大量標的
    的低頻批次場景；單一標的的精準查詢仍應使用 :func:`get_reddit_context`。

    Returns:
        ``{symbol: 情緒摘要文字或 None}``。若整批請求失敗或本地 Tunnel
        被關閉，所有標的一律回傳 ``None``（維持與 ``get_reddit_context``
        一致的降級語意）。
    """
    empty_result: dict[str, Optional[str]] = dict.fromkeys(symbols, None)

    if not symbols:
        return {}

    # ── Gate: TUNNEL_URL 配置檢查 ─────────────────────────────
    if not getattr(config, "TUNNEL_URL", ""):
        return empty_result

    try:
        logger.info(
            f"[批次] 啟動邊緣運算呼叫，一次抓取 Reddit 最新貼文清單（{len(symbols)} 個標的）..."
        )
        posts: Optional[list[dict[str, str]]] = await SingleFlightManager.run(
            "reddit_batch_feed_100",
            _fetch_reddit_feed_posts,
        )
        if posts is None:
            return empty_result

        from market_analysis.stock_alias_matrix import StockAliasMatrix

        results: dict[str, Optional[str]] = {}
        for symbol in symbols:
            aliases = await StockAliasMatrix.get_aliases_for_symbol(symbol)
            matched = [
                post
                for post in posts
                if StockAliasMatrix.is_text_matching_symbol(
                    post.get("title", ""), symbol, aliases
                )
            ][:limit_per_symbol]

            if not matched:
                results[symbol] = REDDIT_NO_MATCH_MESSAGE
                continue

            posts_text = "".join(
                f"[{post.get('subreddit', 'unknown')}] {post.get('title', 'N/A')}\n"
                for post in matched
            )
            results[symbol] = posts_text

        logger.info(
            f"[批次] 成功從本地端取得 Reddit 資料，已對 {len(symbols)} 個標的完成本地關鍵字比對。"
        )
        return results

    except Exception as e:
        logger.warning(f"[批次] 處理 Reddit 批次情緒失敗: {e}")
        return empty_result
