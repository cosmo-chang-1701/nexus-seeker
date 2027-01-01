"""market_data_service：基本面 (Financials/Profile/ETF)、行事曆、新聞與總經指標。"""

from typing import Any, Dict, List, Optional, cast
import asyncio
import logging
import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from services.background_tasks import spawn_background
from services.market_data_service._core import (
    _execute_api_call,
    _get_client,
    _is_interactive_request,
    is_finnhub_rate_limit_error,
    is_finnhub_rate_limited,
    _sanitize_ticker,
)
from services.market_data_service.caches import (
    BoundedCache,
    _earnings_calendar_cache,
    _etf_cache,
    _ETF_CACHE_TTL,
    _ETF_KV_MAX_AGE_SECONDS,
    _ETF_NEGATIVE_CACHE_TTL,
    _EARNINGS_CALENDAR_EMPTY_TTL,
    _EARNINGS_CALENDAR_PENDING_ACTUAL_TTL,
    _PROFILE_EMPTY_CACHE_TTL,
    _PROFILE_EMPTY_ETF_CACHE_TTL,
    _PROFILE_KV_MAX_AGE_SECONDS,
    _option_chain_cache,
    _profile_cache,
    _PROFILE_CACHE_TTL,
)

logger = logging.getLogger(__name__)

# VIX 抓取失敗時的重試冷卻（秒）：全程序最多重試一次，避免 Yahoo 故障時
# 每個呼叫端都重打已飽和的佇列。
_VIX_RETRY_COOLDOWN_S = 15.0
# 上次重試的 time.monotonic() 時間；None 表示尚未重試過。
_vix_retry_last_at: Optional[float] = None


# ---------------------------------------------------------------------------
# Basic Financials (具備 SQLite 持久化快取)
# ---------------------------------------------------------------------------
async def get_basic_financials(symbol: str, expiry_hours: int = 24) -> Dict[str, Any]:
    """取得基本面指標，優先從資料庫讀取快取。"""
    import database.financials as db_financials

    symbol = _sanitize_ticker(symbol)

    # 1. 優先檢查 SQLite 持久化快取，並用 to_thread 避免阻塞 event loop
    cached_data = await asyncio.to_thread(
        db_financials.get_cached_financials, symbol, expiry_hours
    )
    if cached_data:
        return cached_data

    # 2. 快取失效，執行 API 請求
    client = _get_client()
    try:
        data = await _execute_api_call(client.company_basic_financials, symbol, "all")
        metrics: Dict[str, Any] = (
            cast(Dict[str, Any], data.get("metric", {})) if data else {}
        )

        if metrics:
            # 3. 非同步寫入快取
            await asyncio.to_thread(
                db_financials.save_financials_cache, symbol, metrics
            )

        return metrics
    except Exception as e:
        logger.error(f"[{symbol}] Finnhub financials 失敗: {e}")
        return {}


_DIVIDEND_YIELD_CACHE_TTL: float = 24 * 3600.0
_DIVIDEND_YIELD_NEGATIVE_CACHE_TTL: float = 30 * 60.0
_dividend_yield_cache: Any = BoundedCache(max_size=500)


async def get_dividend_yield_strict(symbol: str) -> Optional[float]:
    """取得「實際」年化股息率 (小數)；無法取得時回傳 None。

    1. Finnhub `dividendYieldIndicatedAnnual` (個股)。
    2. 缺值時 (ETF 多數不在 Finnhub basic financials 內) 改以 yfinance 近 12 個月
       實際配息總額 / 最新收盤價計算。
    兩者皆失敗回傳 None，由呼叫端標示「股息率未知」——不再以 ETF 一律 1.5%
    之類的常數冒充。真的不配息的標的回傳 0.0 (已知為零)。
    """
    from services.market_data_service import get_history_df
    from services.market_data_service._core import _to_yfinance_symbol, call_yf

    symbol = _sanitize_ticker(symbol)
    now = time.time()
    if symbol in _dividend_yield_cache:
        val, expiry = _dividend_yield_cache[symbol]
        if now < expiry:
            return cast(Optional[float], val)

    result: Optional[float] = None
    try:
        metrics = await get_basic_financials(symbol)
        raw = metrics.get("dividendYieldIndicatedAnnual") if metrics else None
        if raw is not None:
            result = round(float(raw) / 100.0, 4)
    except Exception as e:
        logger.debug(f"[{symbol}] Finnhub 股息率讀取失敗: {e}")

    if result is None:
        try:
            import yfinance as yf
            import pandas as pd

            ticker = yf.Ticker(_to_yfinance_symbol(symbol))
            divs = await call_yf(lambda: ticker.dividends, _endpoint="dividends")
            df = await get_history_df(symbol, "1y")
            price = (
                float(df["Close"].iloc[-1]) if df is not None and not df.empty else 0.0
            )
            if divs is not None and price > 0:
                idx = pd.to_datetime(divs.index)
                if getattr(idx, "tz", None) is not None:
                    idx = idx.tz_localize(None)
                cutoff = pd.Timestamp(datetime.now()) - pd.Timedelta(days=365)
                ttm = float(divs[idx >= cutoff].sum()) if len(divs) else 0.0
                result = round(ttm / price, 4)
        except Exception as e:
            logger.warning(f"[{symbol}] yfinance 近 12 月配息抓取失敗，股息率未知: {e}")

    # 抓不到 (None) 也短暫快取，避免每輪對同一個缺值標的重打 yfinance。
    ttl = (
        _DIVIDEND_YIELD_CACHE_TTL
        if result is not None
        else _DIVIDEND_YIELD_NEGATIVE_CACHE_TTL
    )
    _dividend_yield_cache[symbol] = (result, now + ttl)
    return result


_PE_PROFILE_CACHE_TTL: float = 24 * 3600.0
_PE_PROFILE_NEGATIVE_CACHE_TTL: float = 30 * 60.0
_pe_profile_cache: Any = BoundedCache(max_size=500)
# 季度 P/B 歷史：只由 get_pe_ttm_profile 順手寫入，讀取端不得另打 Finnhub
_pb_history_cache: Any = BoundedCache(max_size=500)


def _positive_series(rows: Any) -> List[float]:
    """Finnhub 季度序列 [{"v": ...}] → 有限且 > 0 的數值（維持原順序）。"""
    values: List[float] = []
    if isinstance(rows, list):
        for row in rows:
            try:
                v = float(row["v"])
            except (TypeError, ValueError, KeyError):
                continue
            if math.isfinite(v) and v > 0:
                values.append(v)
    return values


def get_pb_history(symbol: str) -> List[float]:
    """季度 P/B 歷史 [新→舊]；只讀快取，沒有或已過期回傳空清單。"""
    symbol = _sanitize_ticker(symbol)
    if symbol in _pb_history_cache:
        history, expiry = _pb_history_cache[symbol]
        if time.time() < expiry:
            return list(cast(List[float], history))
    return []


async def get_pe_ttm_profile(
    symbol: str,
) -> Optional[tuple[Optional[float], List[float]]]:
    """取得 Finnhub 的 (目前 peTTM, 季度 peTTM 歷史 [新→舊])。

    只保留有限且 > 0 的數值。Finnhub 呼叫失敗回傳 None（暫時性失敗）；
    呼叫成功但沒有資料回傳 (None, [])。成功快取 24 小時，空值／失敗 30 分鐘。
    不改動 get_basic_financials（該函式只保留 metric）。
    同一回應的季度 P/B 序列順手寫入快取，供 get_pb_history 讀取。
    """
    symbol = _sanitize_ticker(symbol)
    now = time.time()
    if symbol in _pe_profile_cache:
        val, expiry = _pe_profile_cache[symbol]
        if now < expiry:
            return cast(Optional[tuple[Optional[float], List[float]]], val)

    result: Optional[tuple[Optional[float], List[float]]] = None
    try:
        client = _get_client()
        data = await _execute_api_call(client.company_basic_financials, symbol, "all")
        metric = data.get("metric") if isinstance(data, dict) else None
        raw_now = metric.get("peTTM") if isinstance(metric, dict) else None
        current: Optional[float] = None
        try:
            if raw_now is not None:
                cand = float(raw_now)
                if math.isfinite(cand) and cand > 0:
                    current = cand
        except (TypeError, ValueError):
            current = None

        series = data.get("series") if isinstance(data, dict) else None
        quarterly = series.get("quarterly") if isinstance(series, dict) else None
        rows = quarterly.get("peTTM") if isinstance(quarterly, dict) else None
        result = (current, _positive_series(rows))
        pb_history = _positive_series(
            quarterly.get("pb") if isinstance(quarterly, dict) else None
        )
        if pb_history:
            _pb_history_cache[symbol] = (pb_history, now + _PE_PROFILE_CACHE_TTL)
    except Exception as e:
        logger.warning(f"[{symbol}] Finnhub 本益比歷史失敗: {e}")
        result = None

    ok = result is not None and len(result[1]) > 0
    ttl = _PE_PROFILE_CACHE_TTL if ok else _PE_PROFILE_NEGATIVE_CACHE_TTL
    _pe_profile_cache[symbol] = (result, now + ttl)
    return result


# ---------------------------------------------------------------------------
# Company Profile & ETF
# ---------------------------------------------------------------------------
def _flight_origin_suffix() -> str:
    """SingleFlight key 的來源尾綴：互動 "_i"／背景 "_b"。

    互動請求（/x）與背景排程走不同的限流池（互動遇 429 快速熔斷、背景會等待重試），
    若共乘同一個 in-flight 呼叫，背景請求會繼承互動的熔斷例外，或互動請求被背景的
    長等待拖住。比照 options.py 把 force_live 併入 key 的作法，讓兩者不共乘。
    """
    return "_i" if _is_interactive_request.get() else "_b"


def _profile_kv_key(symbol: str) -> str:
    """kv 持久化 key 與 `_profile_cache` 的 cache key 同構（皆以 symbol 區分）。"""
    return f"company_profile_{symbol}"


def _profile_single_flight_key(symbol: str) -> str:
    """SingleFlight key：kv key 加上互動／背景尾綴。"""
    return f"{_profile_kv_key(symbol)}{_flight_origin_suffix()}"


async def _is_known_etf(symbol: str) -> bool:
    """僅查本地狀態（記憶體 → kv），不打 API；已知為 ETF 才回 True。"""
    if symbol in _etf_cache:
        val, expiry = _etf_cache[symbol]
        if time.time() < expiry:
            return val is True
    from database.cache import get_kv_cache_fresh

    kv_val = await asyncio.to_thread(
        get_kv_cache_fresh, f"etf_flag_{symbol}", _ETF_KV_MAX_AGE_SECONDS
    )
    return kv_val is True


async def _load_company_profile_uncached(symbol: str) -> Dict[str, Any]:
    """kv 讀取＋company_profile2 抓取（供 SingleFlight 共享）。

    kv 讀取也放在共享函式內，同 key 併發只讀一次 SQLite、最多打一次 API。
    """
    # 延遲 import：避免 database 套件與 market_data_service 的循環匯入
    from database.cache import get_kv_cache_with_age, save_kv_cache

    kv_key = _profile_kv_key(symbol)
    now = time.time()
    # SQLite 持久化（24 小時）：重啟／藍綠部署後第一輪掃描免對整份 watchlist
    # 重打 company_profile2。讀取走 to_thread，避免阻塞 event loop。
    kv_val, kv_age = await asyncio.to_thread(get_kv_cache_with_age, kv_key)
    if (
        isinstance(kv_val, dict)
        and kv_val
        and kv_age is not None
        and 0 <= kv_age <= _PROFILE_KV_MAX_AGE_SECONDS
    ):
        # 記憶體到期 = now + (24h - kv 年齡)：總資料年齡不超過 24 小時
        _profile_cache[symbol] = (kv_val, now + (_PROFILE_CACHE_TTL - kv_age))
        return dict(kv_val)

    client = _get_client()
    data = await _execute_api_call(client.company_profile2, symbol=symbol)
    res: Dict[str, Any] = cast(Dict[str, Any], data) if data else {}
    now = time.time()
    if res:
        _profile_cache[symbol] = (res, now + _PROFILE_CACHE_TTL)
        await save_kv_cache(kv_key, res)
    else:
        # 空回應只在記憶體負向快取（不寫 kv）：已知 ETF 鎖 24 小時，否則 1 小時
        ttl = (
            _PROFILE_EMPTY_ETF_CACHE_TTL
            if await _is_known_etf(symbol)
            else _PROFILE_EMPTY_CACHE_TTL
        )
        _profile_cache[symbol] = ({}, now + ttl)
    return res


async def get_company_profile(symbol: str) -> Dict[str, Any]:
    """取得公司/ETF 基本資料。"""
    from services.single_flight import SingleFlightManager

    symbol = _sanitize_ticker(symbol)
    if symbol in _profile_cache:
        val, expiry = _profile_cache[symbol]
        if time.time() < expiry:
            return dict(val)

    try:
        res = await SingleFlightManager.run(
            _profile_single_flight_key(symbol),
            _load_company_profile_uncached,
            symbol,
        )
        return dict(cast(Dict[str, Any], res))
    except Exception as e:
        logger.error(f"[{symbol}] Finnhub company profile 失敗: {e}")
        return {}


# Finnhub symbol_lookup 對 ETF 回傳的 type 值（實測 SPY → "ETP"；個股為 "Common Stock"）。
# 免費方案的 etfs_profile 實測回 403，故改以 symbol_lookup 判斷。
_ETF_LOOKUP_TYPES = frozenset({"ETP"})


async def _fetch_is_etf_uncached(symbol: str) -> bool:
    """實際查 symbol_lookup 並寫入記憶體／kv 快取（供 SingleFlight 共享；例外不快取）。"""
    from database.cache import save_kv_cache

    client = _get_client()
    data = await _execute_api_call(client.symbol_lookup, symbol)
    results = data.get("result", []) if data else []
    # 允許 BRK-B / BRK.B 兩種寫法，與 quote.py 的比對方式一致
    targets = {symbol, symbol.replace("-", "."), symbol.replace(".", "-")}
    res = any(
        (
            str(r.get("symbol", "")).upper() in targets
            or str(r.get("displaySymbol", "")).upper() in targets
        )
        and str(r.get("type", "")) in _ETF_LOOKUP_TYPES
        for r in results
    )
    _etf_cache[symbol] = (res, time.time() + _ETF_CACHE_TTL)
    # 只持久化 True：新上市 ETF 若被誤判為非 ETF，False 鎖 30 天會長期錯誤；
    # False 僅留在記憶體 24 小時快取，重啟後自然重新查詢。
    if res:
        await save_kv_cache(f"etf_flag_{symbol}", res)
    return res


async def is_etf(symbol: str) -> bool:
    """判斷標的是否為 ETF。

    查詢順序：記憶體 → SQLite kv（30 天，僅 True）→ Finnhub symbol_lookup（免費端點，
    經 SingleFlight；互動／背景不共乘）。
    查詢例外時寫入 1 小時負向快取（回傳 False），避免每輪重打並白燒配額；
    限流類例外（429／冷卻中熔斷）不寫負向快取，直接回 False。
    """
    from services.single_flight import SingleFlightManager

    symbol = _sanitize_ticker(symbol)
    now = time.time()
    if symbol in _etf_cache:
        val, expiry = _etf_cache[symbol]
        if now < expiry:
            return val  # type: ignore

    # 延遲 import：避免 database 套件與 market_data_service 的循環匯入
    from database.cache import get_kv_cache_fresh

    kv_key = f"etf_flag_{symbol}"
    kv_val = await asyncio.to_thread(
        get_kv_cache_fresh, kv_key, _ETF_KV_MAX_AGE_SECONDS
    )
    if isinstance(kv_val, bool):
        _etf_cache[symbol] = (kv_val, now + _ETF_CACHE_TTL)
        return kv_val

    try:
        res = await SingleFlightManager.run(
            f"{kv_key}{_flight_origin_suffix()}",
            _fetch_is_etf_uncached,
            symbol,
        )
        return bool(res)
    except Exception as e:
        if is_finnhub_rate_limited() or is_finnhub_rate_limit_error(e):
            # 限流（含冷卻中的互動快速熔斷）是暫時性狀態，不是「這檔不是 ETF」：
            # 不寫負向快取，冷卻結束後下一輪即可重新判斷。
            logger.warning(
                f"[{symbol}] Finnhub 限流，ETF 判斷暫回非 ETF（不快取）: {e}"
            )
            return False
        logger.warning(f"[{symbol}] Finnhub ETF 判斷失敗，1 小時內視為非 ETF: {e}")
        _etf_cache[symbol] = (False, time.time() + _ETF_NEGATIVE_CACHE_TTL)
        return False


# ---------------------------------------------------------------------------
# Earnings Calendar (財報日期)
# ---------------------------------------------------------------------------
def _earnings_single_flight_key(symbol: str, from_date: str, to_date: str) -> str:
    """SingleFlight key：與 `_earnings_calendar_cache` 的 cache key 同構，加互動／背景尾綴。"""
    # 尾綴區分互動／背景，理由同 `_flight_origin_suffix`
    return (
        f"earnings_cal_{symbol.upper()}_{from_date}_{to_date}{_flight_origin_suffix()}"
    )


def _earnings_cache_expiry(rows: List[Dict[str, Any]], now_ny: datetime) -> float:
    """依結果內容決定財報日曆的快取到期時間戳。

    - 空結果：最多 1 小時（不鎖整天）。
    - 有「上一個已完成交易日～今天（ET）」條目但 epsActual 尚未公布：僅 10 分鐘
      （以交易日而非「昨天」判斷，週一／假日後讀到週五盤後條目也算近期待公布）。
    - 其餘：當日 23:59:59 ET。
    """
    day_end = now_ny.replace(hour=23, minute=59, second=59, microsecond=0).timestamp()
    now_ts = now_ny.timestamp()
    if not rows:
        return min(day_end, now_ts + _EARNINGS_CALENDAR_EMPTY_TTL)
    from market_time import get_last_completed_trading_date

    today = now_ny.strftime("%Y-%m-%d")
    window_start = min(get_last_completed_trading_date(now_ny), today)
    if any(
        window_start <= str(r.get("date") or "") <= today and r.get("epsActual") is None
        for r in rows
    ):
        return min(day_end, now_ts + _EARNINGS_CALENDAR_PENDING_ACTUAL_TTL)
    return day_end


async def _fetch_earnings_calendar_uncached(
    symbol: str,
    from_date: str,
    to_date: str,
    cache_key: tuple[str, str, str],
) -> List[Dict[str, Any]]:
    """實際抓取財報日曆並寫入快取（供 SingleFlight 共享；例外不快取）。"""
    client = _get_client()
    data = await _execute_api_call(
        client.earnings_calendar, _from=from_date, to=to_date, symbol=symbol
    )
    # 格式不符的「成功」回應不得當成無財報，須在寫快取前拋出
    if not isinstance(data, dict) or "earningsCalendar" not in data:
        raise ValueError("財報日曆回應格式不符：缺少 earningsCalendar")
    raw = data["earningsCalendar"]
    if raw is not None and not isinstance(raw, list):
        raise ValueError("財報日曆回應格式不符：earningsCalendar 非清單")
    earnings: List[Dict[str, Any]] = list(raw or [])
    earnings.sort(key=lambda x: x.get("date", ""))
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    _earnings_calendar_cache[cache_key] = (
        [dict(e) for e in earnings],
        _earnings_cache_expiry(earnings, now_ny),
    )
    return earnings


async def _load_earnings_calendar(
    symbol: str,
    from_date: Optional[str],
    to_date: Optional[str],
) -> List[Dict[str, Any]]:
    """記憶化＋SingleFlight 的財報日曆讀取（例外一律外拋）。"""
    from services.single_flight import SingleFlightManager

    now_ny = datetime.now(ZoneInfo("America/New_York"))
    if from_date is None:
        from_date = now_ny.strftime("%Y-%m-%d")
    if to_date is None:
        to_date = (now_ny + timedelta(days=90)).strftime("%Y-%m-%d")

    # 免費方案個股查詢只回「今日起」條目，同日內結果不會變；
    # 17:30／19:00／20:00 ClockJob 與日曆服務的重複查詢在此合併。
    cache_key = (symbol.upper(), from_date, to_date)
    # 命中讀取走 __getitem__（move_to_end 維持 LRU），不用 .get()
    if cache_key in _earnings_calendar_cache:
        rows, expiry = _earnings_calendar_cache[cache_key]
        if now_ny.timestamp() < expiry:
            return [dict(e) for e in rows]

    shared = await SingleFlightManager.run(
        _earnings_single_flight_key(symbol, from_date, to_date),
        _fetch_earnings_calendar_uncached,
        symbol,
        from_date,
        to_date,
        cache_key,
    )
    # 併發共乘者共用同一份 list，一律逐筆複製後回傳
    return [dict(e) for e in cast(List[Dict[str, Any]], shared)]


async def get_earnings_calendar(
    symbol: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """取得財報日曆（同日同參數記憶化，隔日 00:00 ET 失效）；失敗回 `[]`。"""
    try:
        return await _load_earnings_calendar(symbol, from_date, to_date)
    except Exception as e:
        logger.error(f"[{symbol}] Finnhub earnings calendar 失敗: {e}")
        return []


async def get_earnings_calendar_strict(
    symbol: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """同 `get_earnings_calendar` 的日期窗與快取，但抓取失敗時拋出例外。"""
    return await _load_earnings_calendar(symbol, from_date, to_date)


# ---------------------------------------------------------------------------
# Company News (公司新聞)
# ---------------------------------------------------------------------------
async def get_company_news(
    symbol: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """取得公司新聞。"""
    client = _get_client()
    try:
        if to_date is None:
            to_date = datetime.now().strftime("%Y-%m-%d")
        if from_date is None:
            from_date = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")

        data = await _execute_api_call(
            client.company_news, symbol, _from=from_date, to=to_date
        )
        if not data:
            return []

        import re

        cleaned_news = []
        seen_headlines = set()
        symbol_pattern = re.compile(rf"\b{re.escape(symbol)}\b", re.IGNORECASE)

        for item in data:
            headline = item.get("headline", "").strip()
            summary = item.get("summary", "").strip()
            if not headline:
                continue
            hl_lower = headline.lower()
            if hl_lower in seen_headlines:
                continue
            content_text = f"{headline} {summary}"
            if not symbol_pattern.search(content_text):
                continue
            seen_headlines.add(hl_lower)
            cleaned_news.append(item)

        return cleaned_news[:limit]
    except Exception as e:
        logger.error(f"[{symbol}] Finnhub company news 失敗: {e}")
        return []


# ---------------------------------------------------------------------------
# Macro Environment (異步併發優化)
# ---------------------------------------------------------------------------
async def get_macro_environment() -> Dict[str, Any]:
    """併發取得 VIX 與原油數據；任一項未知時該欄位為 None（**不補備援常數**）。

    回傳 `{"vix": float|None, "oil": float|None, "vix_change": float|None}`：
    - `vix` 取自 `get_vix_spot_strict()`（即時 quote），與原油互相獨立——原油
      抓不到不再拖累 VIX 一起退回 18.0。
    - `vix_change` 為 VIX 相對昨收的變動率（小數，0.05 = +5%）。
    - 呼叫端必須自行處理 None（fail-closed 或在畫面上標示「資料不足」）。
    """
    from services.market_data_service import get_history_df

    async def _oil() -> Optional[float]:
        try:
            oil_df = await get_history_df("CL=F", period="5d")
            if oil_df is None or oil_df.empty:
                return None
            oil_val = float(oil_df["Close"].iloc[-1])
            if math.isnan(oil_val) or oil_val <= 0:
                return None
            return round(oil_val, 2)
        except Exception as e:
            logger.warning(f"原油 (CL=F) 抓取失敗，回傳 None: {e}")
            return None

    vix_snapshot, oil_val = await asyncio.gather(_vix_quote_snapshot(), _oil())
    vix_val, vix_change = vix_snapshot
    if vix_val is None:
        logger.warning("宏觀數據：VIX 未知 (不補 18.0 備援值)")
    if oil_val is None:
        logger.warning("宏觀數據：原油價格未知 (不補 75.0 備援值)")
    return {"vix": vix_val, "oil": oil_val, "vix_change": vix_change}


async def _vix_quote_snapshot() -> tuple[Optional[float], Optional[float]]:
    """以即時 quote 取得 (VIX 現值, 相對昨收變動率)；失敗時重試一次。

    重試前先清掉 `^VIX` 的失敗報價快取（失敗結果會快取 15 秒），確保是真的重抓；
    期間若其他呼叫端已寫入成功報價則保留並直接採用。
    Yahoo 冷卻中、或距上次重試未滿 `_VIX_RETRY_COOLDOWN_S` 秒時不清快取、
    不重試。仍失敗回傳 (None, None)，由呼叫端 fail-closed。
    """
    global _vix_retry_last_at
    # 延遲從套件頂層 import：理由同 get_macro_environment()。
    from services.market_data_service import (
        drop_failed_quote_cache,
        is_yahoo_rate_limited,
    )

    snapshot = await _vix_quote_attempt()
    if snapshot[0] is not None:
        return snapshot
    if is_yahoo_rate_limited():
        logger.warning("VIX 抓取失敗：Yahoo 冷卻中，不重試")
        return snapshot

    now = time.monotonic()
    if (
        _vix_retry_last_at is not None
        and now - _vix_retry_last_at < _VIX_RETRY_COOLDOWN_S
    ):
        logger.info("VIX 抓取失敗：重試冷卻中，不重試")
        return snapshot
    # 檢查與登記之間沒有 await，併發呼叫端只會有一個取得重試資格。
    _vix_retry_last_at = now

    logger.warning("VIX 抓取失敗，清除失敗的報價快取後重試一次")
    drop_failed_quote_cache("^VIX")
    snapshot = await _vix_quote_attempt()
    if snapshot[0] is None:
        logger.warning("VIX 重試仍失敗，維持未知")
    else:
        logger.info(f"VIX 重試成功: {snapshot[0]}")
    return snapshot


async def _vix_quote_attempt() -> tuple[Optional[float], Optional[float]]:
    """單次嘗試取得並解析 VIX 報價；任一失敗回傳 None。"""
    from services.market_data_service import get_quote

    try:
        quote = await get_quote("^VIX")
    except Exception as e:
        logger.warning(f"VIX 即時報價抓取失敗，回傳 None: {e}")
        return None, None
    if not quote:
        return None, None
    try:
        vix_val = float(quote.get("c") or 0.0)
    except (TypeError, ValueError):
        return None, None
    if math.isnan(vix_val) or vix_val <= 0:
        return None, None
    change: Optional[float] = None
    try:
        pc = float(quote.get("pc") or 0.0)
        if pc > 0 and not math.isnan(pc):
            change = round((vix_val - pc) / pc, 4)
    except (TypeError, ValueError):
        change = None
    return round(vix_val, 2), change


async def get_vix_spot_strict() -> Optional[float]:
    """取得 VIX 即時值（quote）；任何失敗或空資料回傳 None。

    全 repo 的 VIX 消費端統一走這裡（或 `get_macro_environment()["vix"]`，
    兩者同源），未知時回傳 None，由呼叫端 fail-closed——不得以 18.0 冒充
    真實值（18.0 落在 Ready 階梯，會讓部位照常放大）。過去取自 6 小時快取的
    日線收盤，盤中可能是前一日的舊值；現改用 15 秒快取的即時 quote。
    """
    vix_val, _change = await _vix_quote_snapshot()
    return vix_val


async def get_vix_term_structure() -> Dict[str, Any]:
    """取得 VIX 期限結構 (以 ^VIX / ^VIX3M 為代理)。"""
    # 延遲從套件頂層 import：理由同 get_macro_environment()。
    from services.market_data_service import get_history_df

    try:
        vix_task = get_history_df("^VIX", period="5d")
        vix3m_task = get_history_df("^VIX3M", period="5d")
        vix_df, vix3m_df = await asyncio.gather(vix_task, vix3m_task)

        if vix_df.empty or vix3m_df.empty:
            logger.warning("VIX 或 VIX3M 歷史數據為空，無法計算 VTS 期限結構")
            return {
                "vts_ratio": 0.0,
                "vts_state": "UNKNOWN",
                "vix_front": None,
                "vix_back": None,
                "is_valid": False,
            }

        vix_close = float(vix_df["Close"].iloc[-1])
        vix3m_close = float(vix3m_df["Close"].iloc[-1])

        # 數據合理性驗證 (VIX 與 VIX3M 歷史常態在 5.0 ~ 150.0 之間)
        if (
            math.isnan(vix_close)
            or math.isnan(vix3m_close)
            or vix_close < 5.0
            or vix_close > 150.0
            or vix3m_close < 5.0
            or vix3m_close > 150.0
        ):
            logger.warning(
                f"VIX 期限結構數據異常 (VIX: {vix_close}, VIX3M: {vix3m_close})，放棄計算"
            )
            return {
                "vts_ratio": 0.0,
                "vts_state": "UNKNOWN",
                "vix_front": None,
                "vix_back": None,
                "is_valid": False,
            }

        vts_ratio = round(vix_close / vix3m_close, 3)
        state = "Backwardation" if vts_ratio >= 1.0 else "Contango"
        return {
            "vts_ratio": vts_ratio,
            "vts_state": state,
            "vix_front": round(vix_close, 2),
            "vix_back": round(vix3m_close, 2),
            "is_valid": True,
        }
    except Exception as e:
        logger.error(f"VIX 期限結構計算失敗: {e}")
        return {
            "vts_ratio": 0.0,
            "vts_state": "UNKNOWN",
            "vix_front": None,
            "vix_back": None,
            "is_valid": False,
        }


async def get_vix_zscores() -> Dict[str, float]:
    """取得 VIX 30天與60天 Z-Score"""
    # 延遲從套件頂層 import：理由同 get_macro_environment()。
    from services.market_data_service import get_history_df

    try:
        # 取得至少 60 天以上的營業日，約需 90 個真實日曆天
        df = await get_history_df("^VIX", period="6mo")
        if df.empty or len(df) < 60:
            return {"zscore_30": 0.0, "zscore_60": 0.0}

        current_vix = float(df["Close"].iloc[-1])

        # 30 day z-score
        mean_30 = float(df["Close"].tail(30).mean())
        std_30 = float(df["Close"].tail(30).std())
        z_30 = (current_vix - mean_30) / std_30 if std_30 > 0.01 else 0.0

        # 60 day z-score
        mean_60 = float(df["Close"].tail(60).mean())
        std_60 = float(df["Close"].tail(60).std())
        z_60 = (current_vix - mean_60) / std_60 if std_60 > 0.01 else 0.0

        return {"zscore_30": round(z_30, 2), "zscore_60": round(z_60, 2)}
    except Exception as e:
        logger.error(f"VIX Z-score 計算失敗: {e}")
        return {"zscore_30": 0.0, "zscore_60": 0.0}


async def check_and_reconcile_max_pain_anomaly(
    symbol: str, max_pain: float, spot_price: float, expiry: Optional[str] = None
) -> bool:
    """
    Check if the Max Pain price deviates from the spot price by more than 30%.
    If so, record a warning log, mark database cache as stale, trigger background revalidation, and return True.
    指定 ``expiry`` 時只標記該到期日的快取列；未指定時標記該標的所有列。
    """
    if spot_price <= 0.0 or max_pain <= 0.0:
        return False

    deviation = abs(max_pain - spot_price) / spot_price
    if deviation > 0.30:
        logger.warning(
            f"🚨 [Max Pain Anomaly Alert] For {symbol}, Max Pain (${max_pain:.2f}) "
            f"deviates from spot price (${spot_price:.2f}) by {deviation:.2%} (> 30%). "
            f"Marking cache as stale and triggering background revalidation..."
        )
        try:
            from database import mark_market_cache_stale

            # Mark stale in DB instead of deleting
            await mark_market_cache_stale(symbol, expiry)

            # Trigger background revalidation task
            async def _async_revalidate_max_pain() -> None:
                try:
                    logger.info(
                        f"🔄 [SWR] Background revalidating option chain/max pain for {symbol}..."
                    )
                    # Fetch fresh option chain and force update of the cache
                    from market_analysis.sentiment_engine import SentimentEngine

                    # Clear memory cache for this symbol first to force a fresh pull in background task
                    from market_analysis.sentiment_engine import _iv_cache

                    if symbol.upper() in _iv_cache:
                        del _iv_cache[symbol.upper()]
                    keys_to_del = [
                        k
                        for k in _option_chain_cache.keys()
                        if k[0].upper() == symbol.upper()
                    ]
                    for k in keys_to_del:
                        del _option_chain_cache[k]

                    # Clear SQLite KV cache for the symbol's Max Pain
                    # 這裡刻意不用 sqlite3.connect() 直寫：那會繞過
                    # DatabaseWriteQueue，並在 event loop 執行緒上阻塞。
                    from database.connection import execute_write_async

                    try:
                        await execute_write_async(
                            "DELETE FROM kv_cache WHERE key LIKE ?",
                            (f"max_pain_{symbol.upper()}%",),
                        )
                    except Exception as db_err:
                        logger.warning(
                            f"Failed to clear SQLite KV cache for {symbol} Max Pain: {db_err}"
                        )

                    # Re-run calculate_max_pain with _retry=True to bypass cache check and pull fresh options data
                    res = await SentimentEngine.calculate_max_pain(symbol, _retry=True)
                    if res and not res.get("error"):
                        logger.info(
                            f"✅ [SWR] Background revalidation completed for {symbol}: Max Pain = {res.get('max_pain')}"
                        )
                except Exception as ex:
                    logger.error(
                        f"❌ [SWR] Background revalidation failed for {symbol}: {ex}"
                    )

            # Trigger background revalidation
            spawn_background(_async_revalidate_max_pain())

            return True  # Anomaly detected and handled via SWR
        except Exception as e:
            logger.error(f"Failed to mark cache as stale: {e}")
    return False
