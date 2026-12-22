from typing import Any, Dict, List, Mapping, Optional, cast
import asyncio
import json
import logging
import math
import re
import time
import datetime
import websockets
import httpx
from dataclasses import dataclass, field

from services.bounded_cache import BoundedCache
from services.http_gate import gated_request
from services.llm_service import is_memory_safe

import gc

logger = logging.getLogger(__name__)

POLY_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
POLY_API_BASE = "https://clob.polymarket.com"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"

# 限制快取大小以節省記憶體 (1GB RAM VPS 優化)。BoundedCache 的實作已集中到
# services/bounded_cache.py（過去這裡與 market_data_service.py 各自維護一份
# 完全相同的 class，容量上限已分歧且無文件說明理由）。
MAX_CACHE_SIZE = 2000

# 成交事件觸發的背景補抓 order book 同時進行上限（每次抓取各自開 httpx client，
# 需限制以免 1–2GB VPS 堆積；超過時略過，下一筆成交事件會再重試）。
BOOK_FETCH_MAX_INFLIGHT = 4

# /book 抓取失敗（非 200 或例外）的 asset，在此秒數內 WS 路徑不再排程背景補抓。
BOOK_FETCH_NEGATIVE_TTL_SECONDS = 300

# WS 訂閱上限：以整個市場為單位，不拆開同一市場的 token。2026-12-10 實測初始 book
# 快照是單一訊息，500 個 token 約 2.0 MB；訂閱 1000 個以上 token 時伺服器不送初始快照。
POLY_WS_MAX_SUBSCRIBED_TOKENS = 500
# websockets 預設 max_size 為 1 MiB，約 200 個 token 的初始快照就會超過而以 1009 斷線。
POLY_WS_MAX_MESSAGE_BYTES = 8 * 1024 * 1024
GAMMA_MARKETS_PAGE_SIZE = 100
GAMMA_MARKETS_MAX_PAGES = 10
# 快照價格無效的 WARNING：同一市場在此秒數內只記一次
INVALID_PRICE_WARNING_INTERVAL_SECONDS = 300


def _parse_level(level: Any) -> Optional[tuple[float, float]]:
    """解析 WS 價位為 (price, size)；缺值、無法解析、非有限值或 price <= 0 回傳 None。"""
    if not isinstance(level, dict):
        return None
    try:
        price = float(level["price"])
        size = float(level["size"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(price) or not math.isfinite(size) or price <= 0:
        return None
    return price, size


def _parse_volume(market: Mapping[str, Any]) -> float:
    """解析 Gamma 市場成交量；缺值、無法解析或非有限值回傳 0.0。"""
    try:
        volume = float(market.get("volumeNum") or market.get("volume") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return volume if math.isfinite(volume) else 0.0


def _parse_odds(value: Any) -> Optional[float]:
    """解析賠率；布林、缺值、無法解析、非有限值或超出 [0, 1] 回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        odds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(odds) or not 0.0 <= odds <= 1.0:
        return None
    return odds


def _category_field(market: Mapping[str, Any], *keys: str) -> str:
    """依序讀取分類欄位（格式化與 Gamma 原始鍵名）；缺值或非字串回傳空字串。"""
    for key in keys:
        value = market.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _is_excluded_category(market: Mapping[str, Any], question_upper: str) -> bool:
    """依 Gamma 分類欄位判斷是否為體育、電競、天氣或娛樂文化市場。"""
    if _category_field(market, "sports_market_type", "sportsMarketType"):
        return True
    fee_type = _category_field(market, "fee_type", "feeType")
    # feeType 帶版本後綴（如 sports_fees_v3），以前綴比對
    if fee_type.startswith(("sports_fees", "weather_fees")):
        return True
    if fee_type.startswith("culture_fees"):
        # 公司營運數字（如遊戲銷量）例外，仍交由後續黑白名單判斷
        return not re.search(r"\b(UNITS SOLD|SALES|REVENUE)\b", question_upper)
    return False


@dataclass
class OrderBook:
    token_id: str
    bids: Dict[float, float] = field(default_factory=dict)  # price -> size
    asks: Dict[float, float] = field(default_factory=dict)  # price -> size
    last_update_at: datetime.datetime = field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc)
    )

    def update(self, side: str, price: float, size: float) -> Any:
        target = self.bids if side.lower() in ["buy", "bid"] else self.asks
        if size <= 0:
            target.pop(price, None)
        else:
            target[price] = size
        self.last_update_at = datetime.datetime.now(datetime.timezone.utc)

    def get_mid_price(self) -> Optional[float]:
        """買賣一中間價；單邊或空 book、或結果非有限值時回傳 None。"""
        if not self.bids or not self.asks:
            return None
        mid = (max(self.bids.keys()) + min(self.asks.keys())) / 2
        return mid if math.isfinite(mid) else None


class PolymarketService:
    def __init__(self, bot: Any):
        self.bot = bot
        self.running = False
        self._market_cache = BoundedCache(max_size=MAX_CACHE_SIZE)
        self._active_markets: list[
            dict[str, Any]
        ] = []  # 儲存目前活躍市場的詳細資訊  # type: ignore
        self._order_books = BoundedCache(max_size=MAX_CACHE_SIZE)
        self._search_cache = BoundedCache(max_size=200)
        self._monitor_task = None
        self._ping_task = None
        self._cleanup_task = None
        # 成交事件觸發補抓 order book 的背景任務（去重：同一 asset 同時只抓一次）
        self._book_fetch_inflight: set[str] = set()
        self._book_fetch_tasks: set[asyncio.Task[Any]] = set()
        # stop() 遞增；舊世代任務結束時不得清除新世代的 in-flight 標記
        self._book_fetch_generation = 0
        # asset_id -> 最近一次 /book 抓取失敗的 monotonic 時間
        self._book_fetch_failed = BoundedCache(max_size=MAX_CACHE_SIZE)
        # 市場 slug／question -> 最近一次價格無效 WARNING 的 monotonic 時間
        self._invalid_price_warned = BoundedCache(max_size=MAX_CACHE_SIZE)
        self._cache_lock = asyncio.Lock()

        # 狀態追蹤
        self.last_message_at = None
        self.asset_count = 0
        self.error_count = 0
        self.is_connected = False

    async def get_market_snapshot(self, limit: int = 5) -> List[Dict[str, Any]]:
        """
        [Snapshot Mechanism] 獲取目前快取中活躍市場的即時快照。
        用於對沖觸發時的歸因分析。
        """
        async with self._cache_lock:
            snapshot = []
            target_markets = (
                self._active_markets if limit <= 0 else self._active_markets[:limit]
            )
            for m in target_markets:
                tokens = m.get("tokens", [])
                token_snapshots = []
                skipped = 0
                for t in tokens:
                    tid = t.get("token_id")
                    price = t.get("price")
                    if tid in self._order_books:
                        mid = self._order_books[tid].get_mid_price()
                        if mid is not None:
                            price = mid

                    odds = _parse_odds(price)
                    if odds is None:
                        skipped += 1
                        continue
                    token_snapshots.append(
                        {"outcome": t.get("outcome"), "odds": round(odds, 4)}
                    )

                if skipped:
                    self._warn_invalid_price(m, skipped)
                    if not token_snapshots:
                        continue

                snapshot.append(
                    {
                        "question": m.get("question"),
                        "odds_distribution": token_snapshots,
                        "volumeNum": m.get("volumeNum", 0.0),
                        "slug": m.get("slug"),
                        "event_slug": m.get("event_slug"),
                        "last_updated": datetime.datetime.now(
                            datetime.timezone.utc
                        ).isoformat(),
                    }
                )
            return snapshot

    def _warn_invalid_price(self, market: Mapping[str, Any], skipped: int) -> None:
        """記錄快照略過無效價格的 WARNING（依市場節流，避免輪詢洗版）。"""
        key = str(market.get("slug") or market.get("question") or "")
        now = time.monotonic()
        last = self._invalid_price_warned.get(key)
        if last is not None and now - last < INVALID_PRICE_WARNING_INTERVAL_SECONDS:
            return
        self._invalid_price_warned[key] = now
        logger.warning(
            f"市場快照略過 {skipped} 個價格無效的 token"
            f"（question={market.get('question')!r}、slug={market.get('slug')!r}）"
        )

    def get_status(self) -> Dict[str, Any]:
        """獲取目前服務狀態摘要"""
        if self.last_message_at:
            ts = int(self.last_message_at.timestamp())
            last_msg = f"<t:{ts}:F>"
        else:
            last_msg = "從未收到"

        return {
            "running": self.running,
            "connected": self.is_connected,
            "asset_count": self.asset_count,
            "order_book_count": len(self._order_books),
            "last_message": last_msg,
            "errors": self.error_count,
        }

    def get_active_markets(self, limit: int = 20) -> List[Dict[str, Any]]:
        """獲取目前監控中的活躍市場清單 (套用類別過濾)"""
        filtered = []
        for m in self._active_markets:
            if self._is_relevant_market(m):
                filtered.append(m)
            if len(filtered) >= limit:
                break
        return filtered

    def _is_relevant_market(self, market_info: Dict[str, Any]) -> bool:
        """
        [Category Hard Gate] 篩選無關市場。
        採用「黑名單優先」策略，確保娛樂、體育等非財經標的被絕對攔截，
        同時保護正牌美股（如 NFLX, SONY）、科技發布會與總經利率合約。
        """
        from market_analysis.stock_alias_matrix import STOCK_ALIAS_MAP

        question = market_info.get("question", "").upper()
        description = (market_info.get("description") or "").upper()
        full_text = f"{question} {description}"

        # 0. 分類欄位閘門 (先於白名單，白名單關鍵字無法覆蓋)
        if _is_excluded_category(market_info, question):
            return False

        # 1. 絕對排除黑名單 (精準定位體育、娛樂八卦與純天氣預測)
        deny_keywords = [
            # 體育賽事
            "NBA",
            "FINALS",
            "SUPER BOWL",
            "NFL",
            "MLB",
            "NHL",
            "SOCCER",
            "FOOTBALL",
            "BASKETBALL",
            "BASEBALL",
            "CHAMPIONS LEAGUE",
            "PREMIER LEAGUE",
            "WORLD CUP",
            "FIFA",
            "UFC",
            "BOXING",
            "WRESTLING",
            "WWE",
            "FIGHT NIGHT",
            "FORMULA 1",
            "F1",
            "NASCAR",
            "PGA",
            "TENNIS",
            "WIMBLEDON",
            "OLYMPICS",
            "BALLON D'OR",
            # 電競
            "ESPORTS",
            "COUNTER-STRIKE",
            "DOTA",
            "VALORANT",
            "LEAGUE OF LEGENDS",
            # 娛樂頒獎與演藝八卦
            "OSCAR",
            "ACADEMY AWARDS",
            "GRAMMY",
            "EMMY",
            "GOLDEN GLOBE",
            "BAFTA",
            "EUROVISION",
            "MET GALA",
            "BOX OFFICE",
            "BILLBOARD",
            "REALITY TV",
            "SURVIVOR",
            "BACHELOR",
            "BACHELORETTE",
            "KARDASHIAN",
            "JENNER",
            "MRBEAST",
            "DRAKE",
            "KENDRICK LAMAR",
            "CELEBRITY DEATH",
            "DIVORCE",
            "DATING",
            "BREAKUP",
            "PERSON OF THE YEAR",
            # 天氣雜項
            "TEMPERATURE IN",
            "WEATHER IN",
            "RAIN IN",
            "SNOW IN",
        ]

        for kw in deny_keywords:
            if re.search(rf"\b{re.escape(kw)}\b", full_text):
                return False

        # 2. 關鍵字白名單 (包含宏觀政策、美股個股、科技生態與財報)
        allow_keywords = [
            # 宏觀政策與經濟指標
            "FED",
            "FEDERAL RESERVE",
            "POWELL",
            "FOMC",
            "INTEREST RATE",
            "RATE CUT",
            "RATE HIKE",
            "FED FUNDS",
            "INFLATION",
            "CPI",
            "CORE CPI",
            "PCE",
            "PPI",
            "GDP",
            "RECESSION",
            "TREASURY",
            "YIELD",
            "10-YEAR",
            "2-YEAR",
            "PAYROLLS",
            "NONFARM",
            "NFP",
            "UNEMPLOYMENT",
            "JOBLESS CLAIMS",
            "DEBT CEILING",
            "SHUTDOWN",
            "TARIFF",
            "TRADE WAR",
            "SANCTIONS",
            "VIX",
            # 美股市場與指數
            "STOCK",
            "STOCKS",
            "EQUITIES",
            "MARKET CAP",
            "S&P",
            "S&P 500",
            "SPY",
            "NASDAQ",
            "QQQ",
            "DJIA",
            "DOW JONES",
            "RUSSELL",
            "IWM",
            "EARNINGS",
            "REVENUE",
            "EPS",
            "GUIDANCE",
            "BUYBACK",
            "DIVIDEND",
            "STOCK SPLIT",
            "GROSS MARGIN",
            "IPO",
            "BANKRUPTCY",
            "ACQUISITION",
            "MERGER",
            "ANTITRUST",
            "DOJ",
            "FTC",
            "SEC",
            # 主要美股公司與生態
            "NVIDIA",
            "NVDA",
            "APPLE",
            "AAPL",
            "MICROSOFT",
            "MSFT",
            "GOOGLE",
            "GOOGL",
            "ALPHABET",
            "AMAZON",
            "AMZN",
            "META",
            "FACEBOOK",
            "TESLA",
            "TSLA",
            "BROADCOM",
            "AVGO",
            "AMD",
            "TAIWAN SEMICONDUCTOR",
            "TSMC",
            "TSM",
            "ASML",
            "MICRON",
            "MU",
            "INTEL",
            "INTC",
            "QUALCOMM",
            "QCOM",
            "ARM",
            "SUPERMICRO",
            "SUPER MICRO",
            "SMCI",
            "PALANTIR",
            "PLTR",
            "COINBASE",
            "COIN",
            "MICROSTRATEGY",
            "MSTR",
            "CROWDSTRIKE",
            "CRWD",
            "NETFLIX",
            "NFLX",
            "DISNEY",
            "DIS",
            "ORACLE",
            "ORCL",
            "SALESFORCE",
            "CRM",
            "BOEING",
            "BA",
            "ELI LILLY",
            "LLY",
            "WALMART",
            "WMT",
            "COSTCO",
            "COST",
            "BERKSHIRE",
            "JPMORGAN",
            "JPM",
            "GOLDMAN SACHS",
            "GS",
            "BITCOIN",
            "ETH",
            "CRYPTO",
            "SOLANA",
            # AI 科技與前沿突破
            "OPENAI",
            "CHATGPT",
            "ANTHROPIC",
            "CLAUDE",
            "GEMINI",
            "DEEPMIND",
            "LLAMA",
            "BLACKWELL",
            "HOPPER",
            "H100",
            "B200",
            "CUDA",
            "ROBOTAXI",
            "FSD",
            "CYBERTRUCK",
            "OPTIMUS",
            # 政治與大選宏觀
            "ELECTION",
            "PRESIDENT",
            "TRUMP",
            "BIDEN",
            "HARRIS",
            "REPUBLICAN",
            "DEMOCRAT",
        ]

        for kw in allow_keywords:
            if re.search(rf"\b{re.escape(kw)}\b", full_text):
                return True

        # 3. 股票代碼庫檢查 (直接檢查 STOCK_ALIAS_MAP 鍵值)
        raw_question = market_info.get("question", "")
        for sym in STOCK_ALIAS_MAP.keys():
            if re.search(rf"\b{re.escape(sym)}\b", raw_question):
                return True

        # 4. 一般股票代碼偵測 (包含 2-5 個連續大寫字母且非常見縮寫)
        symbols = re.findall(r"\b([A-Z]{2,5})\b", raw_question)
        common_non_stock_caps = [
            "USA",
            "US",
            "UK",
            "EU",
            "UN",
            "AI",
            "CEO",
            "CFO",
            "SEC",
            "FED",
            "WHO",
            "WILL",
            "WIN",
            "THE",
            "YES",
            "NO",
            "MAY",
            "GTA",
            "VI",
            "II",
            "III",
            "IV",
            "V",
            "X",
            "NEW",
            "TOP",
            "PRO",
            "MAX",
            "DATE",
            "TIME",
            "LIVE",
            "AN",
            "OR",
            "IF",
            "HOW",
            "WHY",
            "WAS",
            "FOR",
            "OUT",
            "IN",
            "OFF",
            "ON",
        ]

        for sym in symbols:
            if sym not in common_non_stock_caps:
                return True

        return False

    def _format_gamma_market(
        self, m: Dict[str, Any], event: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """將 Gamma API 回傳之市場資料格式化為系統通用結構。"""
        q = m.get("question") or (event.get("title") if event else "未知市場")
        clob_tokens_raw = m.get("clobTokenIds")
        outcomes_raw = m.get("outcomes", [])
        prices_raw = m.get("outcomePrices", [])

        try:
            if isinstance(clob_tokens_raw, str):
                t_ids = json.loads(clob_tokens_raw)
            else:
                t_ids = clob_tokens_raw if isinstance(clob_tokens_raw, list) else []

            if isinstance(outcomes_raw, str):
                outcomes = json.loads(outcomes_raw)
            else:
                outcomes = outcomes_raw if isinstance(outcomes_raw, list) else []

            if isinstance(prices_raw, str):
                outcome_prices = json.loads(prices_raw)
            else:
                outcome_prices = prices_raw if isinstance(prices_raw, list) else []
        except Exception:
            t_ids = []
            outcomes = []
            outcome_prices = []

        event_slug = None
        if event and "slug" in event:
            event_slug = event.get("slug")
        elif "events" in m and m["events"] and isinstance(m["events"], list):
            event_slug = m["events"][0].get("slug")
        elif "event" in m and m["event"]:
            event_slug = m["event"].get("slug")

        tokens = []
        for i, tid in enumerate(t_ids):
            outcome_name = (
                str(outcomes[i]).strip().strip('"') if i < len(outcomes) else "未知選項"
            )
            price_val = outcome_prices[i] if i < len(outcome_prices) else None
            tokens.append(
                {
                    "token_id": tid,
                    "outcome": outcome_name,
                    "price": price_val,
                }
            )

        # 若無 clobTokenIds 但有 outcomes/prices，構建基本 token 清單
        if not tokens and outcomes:
            for i, out in enumerate(outcomes):
                price_val = outcome_prices[i] if i < len(outcome_prices) else None
                tokens.append(
                    {
                        "token_id": str(i),
                        "outcome": str(out).strip().strip('"'),
                        "price": price_val,
                    }
                )

        return {
            "question": q,
            "description": m.get("description"),
            "end_date": m.get("endDate"),
            "tokens": tokens,
            "volumeNum": _parse_volume(m),
            "slug": m.get("slug"),
            "event_slug": event_slug,
            "closed": bool(m.get("closed", False)),
            "active": bool(m.get("active", True)),
            "fee_type": m.get("feeType"),
            "sports_market_type": m.get("sportsMarketType"),
        }

    async def search_markets(
        self, query: str, limit: int = 10, active_only: bool = True
    ) -> List[Dict[str, Any]]:
        """
        搜尋 Polymarket 市場 (支援本地快取 + Gamma API /public-search 即時回退)。
        """
        query_clean = query.strip()
        if not query_clean:
            return self.get_active_markets(limit=limit)

        cache_key = f"search_{query_clean.lower()}_{limit}_{active_only}"
        if cache_key in self._search_cache:
            return cast(List[Dict[str, Any]], self._search_cache[cache_key])

        matched: List[Dict[str, Any]] = []
        seen_slugs: set[str] = set()

        # 1. 優先搜尋本地活躍快取
        query_lower = query_clean.lower()
        for m in self._active_markets:
            if active_only and m.get("closed", False):
                continue
            q_text = f"{m.get('question', '')} {m.get('description', '')}".lower()
            if query_lower in q_text and self._is_relevant_market(m):
                slug = str(m.get("slug") or m.get("question") or "")
                if slug and slug not in seen_slugs:
                    seen_slugs.add(slug)
                    matched.append(m)

        # 2. 若本地匹配數量不足，調用 Gamma API /public-search
        if len(matched) < limit:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await gated_request(
                        "polymarket",
                        client,
                        "GET",
                        f"{GAMMA_API_BASE}/public-search",
                        endpoint="gamma_public_search",
                        params={"q": query_clean, "limit": 20},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        for ev in data.get("events", []):
                            for m in ev.get("markets", []):
                                if active_only and m.get("closed", False):
                                    continue
                                formatted = self._format_gamma_market(m, ev)
                                slug = str(
                                    formatted.get("slug")
                                    or formatted.get("question")
                                    or ""
                                )
                                if not slug or slug in seen_slugs:
                                    continue
                                if self._is_relevant_market(formatted):
                                    seen_slugs.add(slug)
                                    matched.append(formatted)
            except Exception as e:
                logger.warning(f"Gamma API search failed for '{query_clean}': {e}")

        # 按成交量降序排列
        matched.sort(key=lambda x: float(x.get("volumeNum", 0.0)), reverse=True)
        results = matched[:limit]
        self._search_cache[cache_key] = results
        return results

    async def get_symbol_markets(
        self, symbol: str, limit: int = 5, active_only: bool = True
    ) -> List[Dict[str, Any]]:
        """
        獲取特定美股標的之預測市場清單 (使用 StockAliasMatrix 多別名自動補齊與檢索)。
        """
        from market_analysis.stock_alias_matrix import StockAliasMatrix

        aliases = await StockAliasMatrix.get_aliases_for_symbol(symbol)
        all_results: List[Dict[str, Any]] = []
        seen_slugs: set[str] = set()

        # 搜尋前 3 個最具代表性的別名 (例如 NVDA, NVIDIA)
        search_terms = [symbol] + [a for a in aliases if a.upper() != symbol.upper()][
            :2
        ]

        search_results = await asyncio.gather(
            *[
                self.search_markets(term, limit=limit, active_only=active_only)
                for term in search_terms
            ],
            return_exceptions=True,
        )

        for term, res in zip(search_terms, search_results):
            if isinstance(res, BaseException):
                logger.debug(f"[{symbol}] Polymarket 搜尋詞 '{term}' 失敗: {res}")
                continue
            for m in res:
                slug = str(m.get("slug") or m.get("question") or "")
                if slug and slug not in seen_slugs:
                    # 嚴格校驗是否匹配該代碼 (防範模糊搜尋的 False Positive)
                    q_full = f"{m.get('question', '')} {m.get('description', '')}"
                    if StockAliasMatrix.is_text_matching_symbol(
                        q_full, symbol, aliases
                    ):
                        seen_slugs.add(slug)
                        all_results.append(m)

        all_results.sort(key=lambda x: float(x.get("volumeNum", 0.0)), reverse=True)
        return all_results[:limit]

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())  # type: ignore
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())  # type: ignore
        logger.info(
            "Polymarket market data feed started with Memory-Safe Bounded Cache."
        )

    def stop(self) -> None:
        self.running = False
        self.is_connected = False
        self._book_fetch_generation += 1
        if self._monitor_task:
            self._monitor_task.cancel()
        if self._ping_task:
            self._ping_task.cancel()
        if self._cleanup_task:
            self._cleanup_task.cancel()
        for task in list(self._book_fetch_tasks):
            task.cancel()
        self._book_fetch_tasks.clear()
        self._book_fetch_inflight.clear()
        logger.info("🛑 Polymarket market data feed stopped.")

    async def _periodic_cleanup(self) -> None:
        """每 15 分鐘執行一次強制垃圾回收與過期快取清理。"""
        while self.running:
            await asyncio.sleep(900)  # 15 min
            try:
                now = datetime.datetime.now(datetime.timezone.utc)
                async with self._cache_lock:
                    # 1. 清理過期的 OrderBooks (TTL 15 min)
                    expired_aids = []
                    for aid, ob in self._order_books.items():
                        if (now - ob.last_update_at).total_seconds() > 900:
                            expired_aids.append(aid)

                    for aid in expired_aids:
                        del self._order_books[aid]
                        if aid in self._market_cache:
                            del self._market_cache[aid]

                # 2. 強制垃圾回收
                gc.collect()
                logger.info(
                    f"🧹 [記憶體優化] 已清理 {len(expired_aids)} 筆過期期貨快取並執行 GC。"
                )
            except Exception as e:
                logger.error(f"Cleanup error: {e}")

    async def _monitor_loop(self) -> None:
        retry_delay = 5
        max_delay = 60

        while self.running:
            try:
                # 1. 獲取所有活躍市場以取得 asset_id 列表
                asset_ids = await self._fetch_all_active_asset_ids()
                if not asset_ids:
                    logger.warning(
                        f"No active asset IDs found. Retrying in {retry_delay}s..."
                    )
                    self.error_count += 1
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, max_delay)
                    continue

                self.asset_count = len(asset_ids)
                retry_delay = 5  # 重設延遲

                # 預熱依 24 小時成交量排序的前 50 個 token（約前 25 個市場）
                await self._initialize_order_books(asset_ids[:50])

                try:
                    ws = await asyncio.wait_for(self._connect_ws(), timeout=10)
                except asyncio.TimeoutError:
                    logger.error(
                        f"Polymarket WS connection timed out. Retrying in {retry_delay}s..."
                    )
                    self.error_count += 1
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, max_delay)
                    continue

                async with ws:
                    self.is_connected = True
                    # Subscribe to market channel（處理 book 快照、price_change 增量
                    # 與 last_trade_price；其餘事件忽略）
                    sub_msg = {
                        "type": "market",
                        "assets_ids": asset_ids,
                        "custom_feature_enabled": True,
                    }
                    await ws.send(json.dumps(sub_msg))
                    logger.info(
                        f"Subscribed to 'market' channel for {len(asset_ids)} assets (L2 updates)."
                    )

                    # 啟動 PING 任務
                    self._ping_task = asyncio.create_task(self._ping_loop(ws))  # type: ignore

                    async for message in ws:
                        if not self.running:
                            break

                        self.last_message_at = datetime.datetime.now(  # type: ignore
                            datetime.timezone.utc
                        )
                        retry_delay = 5  # 成功通訊後重設延遲

                        try:
                            data = json.loads(message)

                            self._handle_ws_payload(data)

                        except json.JSONDecodeError:
                            continue
                        except Exception as e:
                            self.error_count += 1
                            logger.error(f"Error processing Polymarket WS message: {e}")

            except websockets.exceptions.ConnectionClosed:
                self.is_connected = False
                logger.warning(
                    f"Polymarket WS connection closed. Reconnecting in {retry_delay}s..."
                )
            except Exception as e:
                self.is_connected = False
                self.error_count += 1
                logger.error(
                    f"Polymarket WS monitor loop encountered error: {e}. Reconnecting in {retry_delay}s..."
                )
            finally:
                if self._ping_task:
                    self._ping_task.cancel()

            if self.running:
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_delay)

    async def _connect_ws(self) -> Any:
        """建立 market channel 連線；放寬單一訊息上限以容納初始 book 快照。"""
        return await websockets.connect(POLY_WS_URL, max_size=POLY_WS_MAX_MESSAGE_BYTES)

    async def _initialize_order_books(self, asset_ids: List[str]) -> Any:
        """從 CLOB API 抓取初始 Order Book 快照"""
        async with httpx.AsyncClient(timeout=10.0) as client:
            for aid in asset_ids:
                try:
                    book_before = self._order_books.get(aid)
                    resp = await gated_request(
                        "polymarket",
                        client,
                        "GET",
                        f"{POLY_API_BASE}/book",
                        endpoint="clob_book",
                        params={"token_id": aid},
                    )
                    if resp.status_code != 200:
                        self._book_fetch_failed[aid] = time.monotonic()
                    else:
                        data = resp.json()
                        ob = OrderBook(token_id=aid)
                        for side, key in (("buy", "bids"), ("sell", "asks")):
                            for level in data.get(key, []):
                                parsed = _parse_level(level)
                                if parsed is not None:
                                    ob.update(side, *parsed)
                        # 請求期間 WS book 事件已寫入較新的快照時，不以 REST 結果覆蓋
                        current = self._order_books.get(aid)
                        if current is None or current is book_before:
                            self._order_books[aid] = ob
                        self._book_fetch_failed.pop(aid, None)
                except Exception as e:
                    self._book_fetch_failed[aid] = time.monotonic()
                    logger.debug(f"Failed to fetch initial book for {aid}: {e}")
                # 請求間隔由 rate_gate 的 polymarket 閘門（min_interval=0.1s）負責

    def _handle_ws_payload(self, data: Any) -> None:
        """
        分派 market channel 訊息（單一物件或陣列）。book 以完整快照取代本地 book，
        price_change 對既有 book 套用增量；last_trade_price 不推播，僅在該 asset
        尚無 book 時於背景補抓一次。其他事件一律忽略。
        """
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            event_type = item.get("event_type")
            if event_type == "book":
                self._apply_book_snapshot(item)
            elif event_type == "price_change":
                self._apply_price_changes(item)
            elif event_type == "last_trade_price":
                self._schedule_book_fetch(item.get("asset_id"))

    def _apply_book_snapshot(self, item: Dict[str, Any]) -> None:
        """以 book 事件的完整快照取代本地 book；缺 bids/asks 陣列時保留原狀。"""
        asset_id = item.get("asset_id")
        bids = item.get("bids")
        asks = item.get("asks")
        if not asset_id or not isinstance(bids, list) or not isinstance(asks, list):
            return
        aid = str(asset_id)
        ob = OrderBook(token_id=aid)
        for side, levels in (("buy", bids), ("sell", asks)):
            for level in levels:
                parsed = _parse_level(level)
                if parsed is not None:
                    ob.update(side, *parsed)
        self._order_books[aid] = ob

    def _apply_price_changes(self, item: Dict[str, Any]) -> None:
        """
        套用 price_change 增量。現行格式每筆自帶 asset_id（price_changes），
        舊格式為頂層 asset_id + changes。沒有快照的 asset 不以增量建 book，改排程補抓。
        """
        changes = item.get("price_changes")
        legacy_asset_id = None
        if changes is None:
            changes = item.get("changes")
            legacy_asset_id = item.get("asset_id")
        if not isinstance(changes, list):
            return
        for change in changes:
            if not isinstance(change, dict):
                continue
            asset_id = change.get("asset_id") or legacy_asset_id
            if not asset_id:
                continue
            aid = str(asset_id)
            if aid not in self._order_books:
                self._schedule_book_fetch(aid)
                continue
            side = str(change.get("side", "")).lower()
            parsed = _parse_level(change)
            if side in ("buy", "sell") and parsed is not None:
                self._order_books[aid].update(side, *parsed)

    def _schedule_book_fetch(self, asset_id: Any) -> None:
        """asset 無快取 book 且無進行中抓取時，排程背景補抓（不阻塞 WS 迴圈）。"""
        if not asset_id:
            return
        aid = str(asset_id)
        if aid in self._order_books or aid in self._book_fetch_inflight:
            return
        failed_at = self._book_fetch_failed.get(aid)
        if (
            failed_at is not None
            and time.monotonic() - failed_at < BOOK_FETCH_NEGATIVE_TTL_SECONDS
        ):
            return
        if len(self._book_fetch_inflight) >= BOOK_FETCH_MAX_INFLIGHT:
            return
        if not is_memory_safe():
            return
        self._book_fetch_inflight.add(aid)
        task = asyncio.create_task(
            self._fetch_book_background(aid, self._book_fetch_generation)
        )
        self._book_fetch_tasks.add(task)
        task.add_done_callback(self._book_fetch_tasks.discard)

    async def _fetch_book_background(self, aid: str, generation: int) -> None:
        try:
            await self._initialize_order_books([aid])
        except Exception as e:
            logger.debug(f"Background book fetch failed for {aid}: {e}")
        finally:
            if generation == self._book_fetch_generation:
                self._book_fetch_inflight.discard(aid)

    async def _fetch_all_active_asset_ids(self) -> List[str]:
        """
        依 24 小時成交量由高到低掃描 Gamma 活躍市場，回傳要訂閱的 token（順序固定）。
        只收通過類別閘門的市場，以整個市場為單位，最多 POLY_WS_MAX_SUBSCRIBED_TOKENS 個。
        一個市場都沒取得時回傳空清單，並保留上一輪的市場資料。
        """
        token_ids: list[str] = []
        seen_tokens: set[str] = set()
        markets_data: list[dict[str, Any]] = []
        cache_entries: dict[str, dict[str, Any]] = {}
        cap_reached = False

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                for page in range(GAMMA_MARKETS_MAX_PAGES):
                    offset = page * GAMMA_MARKETS_PAGE_SIZE
                    params: Dict[str, Any] = {
                        "active": "true",
                        "closed": "false",
                        "limit": GAMMA_MARKETS_PAGE_SIZE,
                        "offset": offset,
                        "order": "volume24hr",
                        "ascending": "false",
                    }
                    resp = await gated_request(
                        "polymarket",
                        client,
                        "GET",
                        f"{GAMMA_API_BASE}/markets",
                        endpoint="gamma_markets",
                        params=params,
                    )
                    if resp.status_code != 200:
                        logger.warning(
                            f"Gamma markets page at offset {offset} returned "
                            f"HTTP {resp.status_code}; stop paging with "
                            f"{len(markets_data)} markets collected."
                        )
                        break

                    markets = resp.json()
                    if not markets:
                        break

                    for m in markets:
                        try:
                            raw_ids = m.get("clobTokenIds")
                            if isinstance(raw_ids, str):
                                raw_ids = json.loads(raw_ids)
                            # 缺 clobTokenIds 時 _format_gamma_market 會補假 token，須先排除
                            if not isinstance(raw_ids, list) or not raw_ids:
                                continue

                            info = self._format_gamma_market(m)
                            if not self._is_relevant_market(info):
                                continue

                            fresh: dict[str, dict[str, Any]] = {
                                t["token_id"]: t
                                for t in info["tokens"]
                                if t["token_id"] not in seen_tokens
                            }
                            if not fresh:
                                continue
                            if (
                                len(token_ids) + len(fresh)
                                > POLY_WS_MAX_SUBSCRIBED_TOKENS
                            ):
                                cap_reached = True
                                break

                            condition_id = m.get("conditionId")
                            entries: dict[str, dict[str, Any]] = {
                                tid: {
                                    "question": info["question"],
                                    "description": info["description"],
                                    "end_date": info["end_date"],
                                    "condition_id": condition_id,
                                    "slug": info["slug"],
                                    "event_slug": info["event_slug"],
                                    "outcome": t["outcome"],
                                }
                                for tid, t in fresh.items()
                            }
                            if condition_id:
                                entries[condition_id] = next(iter(entries.values()))

                            info["tokens"] = list(fresh.values())
                            markets_data.append(info)
                            token_ids.extend(fresh)
                            seen_tokens.update(fresh)
                            cache_entries.update(entries)
                        except Exception as e:
                            # m 可能不是 dict（try 內即因此失敗），不可直接呼叫 .get
                            label = (
                                f"question={m.get('question')!r}、slug={m.get('slug')!r}"
                                if isinstance(m, dict)
                                else f"非物件的市場元素，型別 {type(m).__name__}"
                            )
                            logger.error(f"解析 Gamma 市場失敗（{label}）：{e}")

                    if cap_reached or len(token_ids) >= POLY_WS_MAX_SUBSCRIBED_TOKENS:
                        break

            if not markets_data:
                return []

            self._active_markets = markets_data
            # 只保留本輪訂閱的項目，避免多次重連後累積舊市場
            self._market_cache.clear()
            for key, entry in cache_entries.items():
                self._market_cache[key] = entry
            return token_ids
        except Exception as e:
            logger.error(f"Failed to fetch active asset IDs via Gamma API: {e}")
        return []

    async def _ping_loop(self, ws: Any):  # type: ignore
        try:
            while self.running and self.is_connected:
                await ws.send("PING")
                await asyncio.sleep(10)
        except Exception:
            pass
