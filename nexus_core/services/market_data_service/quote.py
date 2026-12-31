"""market_data_service：即時報價 (Quote) 與標的驗證。"""

from typing import Any, Dict, List, Optional
import asyncio
import logging
import re
import time
from datetime import datetime, time as dtime

import pandas as pd
import yfinance as yf

from market_time import is_equity_23x5_open, is_market_open, ny_tz
from services.market_data_service._core import (
    YahooEdgeBusyError,
    YahooRateLimitedError,
    _sanitize_ticker,
    _to_yfinance_symbol,
    call_yf,
    edge_get_yahoo,
    get_edge_client,
    is_yahoo_rate_limited,
    is_yf_rate_limit_error,
    note_yahoo_rate_limited,
)
from services.market_data_service.caches import (
    _FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS,
    _INVALID_SYMBOL_CACHE_TTL,
    _quote_cache,
    _QUOTE_CACHE_TTL,
    _VALID_SYMBOL_CACHE_TTL,
    _valid_symbol_cache,
)

logger = logging.getLogger(__name__)

_TICKER_PATTERN = re.compile(r"^[\^A-Z0-9.-]{1,10}$")
_FALLBACK_TABLES: tuple[str, ...] = (
    "assets",
    "market_cache",
    "historical_iv",
    "active_orders",
)


def _is_equity_symbol(symbol: str) -> bool:
    """是否為一般美股/ETF（排除指數 ^...、VIX 與期貨 =F）。"""
    return not (symbol.startswith("^") or symbol == "VIX" or symbol.endswith("=F"))


def _safe_bar_float(row: Any, col: str, fallback: float) -> float:
    """安全讀取 K 棒欄位浮點數；缺欄或 NaN 時回退 `fallback`。"""
    val = row.get(col) if hasattr(row, "get") else None
    if val is None or pd.isna(val):
        return fallback
    return float(val)


def _intraday_bar_quote_timestamp(bar_index: Any) -> int:
    """日內延長時段 K 棒時間戳轉為 epoch 秒（無時區則視為美東時間）。"""
    ts = pd.Timestamp(bar_index)
    if ts.tzinfo is None:
        ts = ts.tz_localize(ny_tz)
    else:
        ts = ts.tz_convert(ny_tz)
    return int(ts.timestamp())


def _build_quote_payload(
    *,
    current_price: float,
    prev_close: Optional[float],
    high: float,
    low: float,
    open_price: float,
    timestamp: int,
) -> Dict[str, Any]:
    """組裝與 Finnhub `/quote` 相容的標準報價字典。"""
    change: Optional[float] = None
    pct_change: Optional[float] = None
    if prev_close is not None and prev_close > 0:
        change = current_price - prev_close
        pct_change = change / prev_close * 100
    return {
        "c": round(current_price, 2),
        "d": round(change, 2) if change is not None else None,
        "dp": round(pct_change, 4) if pct_change is not None else None,
        "h": round(high, 2),
        "l": round(low, 2),
        "o": round(open_price, 2),
        "pc": round(prev_close, 2) if prev_close is not None else None,
        "t": timestamp,
    }


# ---------------------------------------------------------------------------
# Quote (即時報價)
# ---------------------------------------------------------------------------
async def _fetch_history_via_edge(
    symbol: str,
    *,
    period: str,
    interval: Optional[str] = None,
    auto_adjust: bool = True,
    prepost: bool = False,
) -> Optional[pd.DataFrame]:
    """優先透過 Edge 節點即時抓取 K 線。未設定 TUNNEL_URL 或抓取失敗/空值時回傳 None。

    Yahoo 限流（冷卻中、HTTP 429 或 JSON status=rate_limited）一律拋
    `YahooRateLimitedError`，由 `_safe_yf_history` 決定不走資料中心直連。"""
    from config import TUNNEL_URL
    import urllib.parse

    base_url = (
        getattr(TUNNEL_URL, "rstrip", lambda x: TUNNEL_URL)("/") if TUNNEL_URL else ""
    )
    if not base_url:
        return None

    # 冷卻中不發請求（edge 與直連共用同一個全域冷卻）
    if is_yahoo_rate_limited():
        raise YahooRateLimitedError("Yahoo 限流冷卻中")

    try:
        req_url = f"{base_url}/api/v1/scrape/yf/history/{urllib.parse.quote(str(symbol))}?period={period}"
        if interval:
            req_url += f"&interval={interval}"
        if not auto_adjust:
            req_url += "&auto_adjust=false"
        if prepost:
            req_url += "&prepost=true"

        async with get_edge_client() as client:
            # 統一 Yahoo 預算／429 冷卻／退避重置：與期權路徑共用 edge_get_yahoo
            res = await edge_get_yahoo(client, req_url, "edge_history")
            data = res.data
            if res.response.status_code == 200 and isinstance(data, dict):
                if data.get("status") == "success":
                    records = data.get("data", [])
                    if records:
                        df_edge = pd.DataFrame(records)
                        if "Date" in df_edge.columns:
                            df_edge["Date"] = pd.to_datetime(
                                df_edge["Date"], utc=True
                            ).dt.tz_convert(ny_tz)
                            df_edge.set_index("Date", inplace=True)
                        elif "Datetime" in df_edge.columns:
                            df_edge["Datetime"] = pd.to_datetime(
                                df_edge["Datetime"], utc=True
                            ).dt.tz_convert(ny_tz)
                            df_edge.set_index("Datetime", inplace=True)
                        logger.info(f"[{symbol}] Edge 節點成功抓取 K 線")
                        return df_edge
                    else:
                        # Edge 節點已明確確認查無數據 (如標的下市)，回傳空 DataFrame 避免無謂本地重試
                        return pd.DataFrame()
    except (YahooRateLimitedError, YahooEdgeBusyError):
        raise
    except Exception as ex:
        logger.warning(f"[{symbol}] Edge 節點即時抓取 K 線失敗: {ex}")

    return None


async def _direct_yf_history(
    ticker: yf.Ticker,
    *,
    period: str,
    interval: Optional[str] = None,
    auto_adjust: bool = True,
    prepost: bool = False,
) -> Optional[pd.DataFrame]:
    """nexus_core 直連 yfinance 抓取 K 線（降級方案），加入 repair 容錯。"""
    if is_yahoo_rate_limited():
        return None
    df = None
    try:
        kwargs: dict[str, Any] = {
            "period": period,
            "auto_adjust": auto_adjust,
            "repair": True,
        }
        if interval is not None:
            kwargs["interval"] = interval
        if prepost:
            kwargs["prepost"] = True

        df = await call_yf(ticker.history, **kwargs)
    except (YahooRateLimitedError, YahooEdgeBusyError):
        # 冷卻中，或 yahoo 閘門排隊逾時／佇列已滿（暫時性失敗）：不重試、不改參數
        # 再打——改 repair=False 重新排隊只會在飽和的閘門上再等一輪
        return None
    except Exception as e:
        if is_yf_rate_limit_error(e):
            # 限流不要再用 repair=False 重打，直接啟動全域冷卻
            if not is_yahoo_rate_limited():  # call_yf 已計數並設冷卻則略過
                note_yahoo_rate_limited("history")
            return None
        logger.warning(
            f"yfinance history (repair=True) 失敗: {e}，嘗試降級使用 repair=False 重試..."
        )
        try:
            kwargs_fallback: dict[str, Any] = {
                "period": period,
                "auto_adjust": auto_adjust,
                "repair": False,
            }
            if interval is not None:
                kwargs_fallback["interval"] = interval
            if prepost:
                kwargs_fallback["prepost"] = True
            df = await call_yf(ticker.history, **kwargs_fallback)
        except (YahooRateLimitedError, YahooEdgeBusyError):
            return None
        except Exception as e2:
            if is_yf_rate_limit_error(e2) and not is_yahoo_rate_limited():
                note_yahoo_rate_limited("history")
            logger.warning(f"yfinance history 直接呼叫失敗: {e2}")

    if df is None or getattr(df, "empty", True):
        return None
    return df


# Yahoo 對期貨（`=F`，CME／CBOT／NYMEX）的短 range（1d／2d／5d）回傳 0 根 K 棒
# （2026-12-30 實測 CL=F、ES=F、ZQ=F），改抓 1mo 再裁回最後 N 個「日曆日期」的
# K 棒。日線即最後 N 根；日內 K 棒的日期不等於交易日（Globex 週日晚間開盤自成
# 一個日期），因此跨週末時涵蓋的完整交易日會少於 N。
_FUTURES_SHORT_PERIOD_SESSIONS: dict[str, int] = {"1d": 1, "2d": 2, "5d": 5}
_FUTURES_FETCH_PERIOD = "1mo"


def _trim_to_last_sessions(
    df: Optional[pd.DataFrame], sessions: int
) -> Optional[pd.DataFrame]:
    """僅保留最後 `sessions` 個日曆日期（非交易日）的 K 棒。"""
    if df is None or df.empty or not isinstance(df.index, pd.DatetimeIndex):
        return df
    dates = df.index.date
    first_kept = sorted(set(dates))[-sessions:][0]
    return df.loc[dates >= first_kept]


async def _safe_yf_history(
    ticker: yf.Ticker,
    *,
    period: str,
    interval: Optional[str] = None,
    auto_adjust: bool = True,
    prepost: bool = False,
) -> Optional[pd.DataFrame]:
    """安全包裝 yfinance history：優先透過 Edge 節點抓取，
    nexus_core 直連 yfinance（含 repair 容錯）僅作為 Edge 不可用時的降級方案。

    期貨的短 `period` 以 `1mo` 抓取後裁回；呼叫端的 `period`（快取鍵與到期
    規則）不變。
    """

    symbol = getattr(ticker, "ticker", "")
    sessions = (
        _FUTURES_SHORT_PERIOD_SESSIONS.get(period)
        if isinstance(symbol, str) and symbol.endswith("=F")
        else None
    )
    fetch_period = period if sessions is None else _FUTURES_FETCH_PERIOD
    df = await _fetch_yf_history_frame(
        ticker,
        period=fetch_period,
        interval=interval,
        auto_adjust=auto_adjust,
        prepost=prepost,
    )
    return df if sessions is None else _trim_to_last_sessions(df, sessions)


async def _fetch_yf_history_frame(
    ticker: yf.Ticker,
    *,
    period: str,
    interval: Optional[str],
    auto_adjust: bool,
    prepost: bool,
) -> Optional[pd.DataFrame]:
    """`_safe_yf_history` 的抓取本體（Edge 優先、直連降級），照傳入的 `period` 抓取。"""

    symbol = getattr(ticker, "ticker", "")
    if symbol:
        try:
            df_edge = await _fetch_history_via_edge(
                symbol,
                period=period,
                interval=interval,
                auto_adjust=auto_adjust,
                prepost=prepost,
            )
        except YahooRateLimitedError:
            # 限流時改用資料中心 IP 直連只會更容易被封，直接回 None 由呼叫端 fail-safe
            logger.warning(f"[{symbol}] Yahoo 限流冷卻中，略過資料中心直連")
            return None
        except YahooEdgeBusyError:
            # edge 排隊逾時屬暫時性失敗：不設冷卻，但同樣不改用資料中心直連
            logger.warning(f"[{symbol}] Edge 節點忙碌（排隊逾時），略過資料中心直連")
            return None
        if df_edge is not None:
            if not df_edge.empty:
                return df_edge
            # Edge 節點已確認無數據，直接返回 None，不再走本地直連
            return None
        logger.info(f"[{symbol}] 降級改用本地 yfinance 直連抓取 K 線...")

    return await _direct_yf_history(
        ticker,
        period=period,
        interval=interval,
        auto_adjust=auto_adjust,
        prepost=prepost,
    )


async def get_yfinance_quote(
    symbol: str, *, include_extended: bool = False
) -> Dict[str, Any]:
    """使用 yfinance 取得即時報價，並轉換格式與 Finnhub 相容。

    防禦性處理：
    - 自動清洗 ticker（移除 `$` 與空白），避免 yfinance HTTP 400。
    - 若回傳為空則記錄 warning 並回傳空 dict，避免中斷批次任務。
    - `include_extended=True` 時以 `5d`/`1d` (`auto_adjust=False`) 取得官方前收盤 `pc`，
      並以 `2d`/`5m` (`prepost=True`) 取得最新延長／夜盤價格與時間戳（若 5m 無資料
      則退回日線收盤價）。
    """

    yf_symbol = _to_yfinance_symbol(symbol)
    try:
        ticker = yf.Ticker(yf_symbol)
        # 抓取最近幾個交易日以取得昨日收盤 (pc)。必須用未經股息調整的收盤價：
        # auto_adjust 會在除息日把前收盤下修股息金額，使 d／dp 與 Finnhub 的
        # 原始報價語意不一致。
        df = await _safe_yf_history(ticker, period="5d", auto_adjust=False)
        if df is None or getattr(df, "empty", True):
            logger.warning(f"[{yf_symbol}] yfinance quote 回傳資料為空")
            import yfinance as yf_module

            if hasattr(yf_module, "shared") and hasattr(yf_module.shared, "_ERRORS"):
                if yf_symbol in yf_module.shared._ERRORS:
                    err_msg = str(yf_module.shared._ERRORS[yf_symbol]).lower()
                    if "no data found" in err_msg or "delisted" in err_msg:
                        raise ValueError("SYMBOL_NOT_FOUND")
            return {}

        df_daily = df.dropna(subset=["Close"])
        if df_daily.empty:
            return {}

        if include_extended:
            df_ext = await _safe_yf_history(
                ticker, period="2d", interval="5m", prepost=True
            )
            if df_ext is not None and not df_ext.empty:
                df_ext_valid = df_ext.dropna(subset=["Close"])
                if not df_ext_valid.empty:
                    latest_ext = df_ext_valid.iloc[-1]
                    ext_price = float(latest_ext["Close"])
                    official_pc = float(df_daily.iloc[-1]["Close"])
                    return _build_quote_payload(
                        current_price=ext_price,
                        prev_close=official_pc,
                        high=_safe_bar_float(latest_ext, "High", ext_price),
                        low=_safe_bar_float(latest_ext, "Low", ext_price),
                        open_price=_safe_bar_float(latest_ext, "Open", ext_price),
                        timestamp=_intraday_bar_quote_timestamp(df_ext_valid.index[-1]),
                    )

        latest = df_daily.iloc[-1]
        current_price = float(latest["Close"])
        # 只有一根日線 (例如新上市) 時前收盤未知：不再以當日開盤價冒充
        prev_close: Optional[float] = (
            float(df_daily.iloc[-2]["Close"]) if len(df_daily) > 1 else None
        )
        return _build_quote_payload(
            current_price=current_price,
            prev_close=prev_close,
            high=_safe_bar_float(latest, "High", current_price),
            low=_safe_bar_float(latest, "Low", current_price),
            open_price=_safe_bar_float(latest, "Open", current_price),
            timestamp=_daily_bar_quote_timestamp(df_daily.index[-1]),
        )
    except Exception as e:
        if "SYMBOL_NOT_FOUND" in str(e):
            raise
        logger.error(f"[{yf_symbol}] yfinance quote 失敗: {e}")
        return {}


def _daily_bar_quote_timestamp(bar_index: Any, now: Optional[datetime] = None) -> int:
    """日線報價的時間戳：日線索引是當日 00:00，直接取用會讓報價看起來永遠
    「已過期」。當日 K 棒取 min(現在, 16:00 ET)，過去的 K 棒取該日 16:00 ET。"""
    bar_date = pd.Timestamp(bar_index).date()
    close_dt = datetime.combine(bar_date, dtime(16, 0), tzinfo=ny_tz)
    now_dt = now if now is not None else datetime.now(ny_tz)
    return int(min(now_dt, close_dt).timestamp())


def _is_finnhub_quote_stale(
    data: Dict[str, Any], *, include_extended: bool = False
) -> bool:
    """盤中判斷 Finnhub `/quote` 回傳的報價是否陳舊（例如帳號無美股即時報價權限，
    只回傳上一交易日收盤價）。

    - 預設 (`include_extended=False`) 僅在常規盤開盤時檢查——收盤/週末時 `t` 停留在
      最後成交時間屬正常現象，不應誤判為過期。
    - `include_extended=True` 用於活躍 23/5 延長時段：要求 `t` 必須存在且不超過
      `_FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS`（5 分鐘），否則改用延長時段 K 棒。
    """
    if include_extended:
        quote_ts = data.get("t")
        if not quote_ts:
            return True
        age_seconds = time.time() - float(quote_ts)
        return age_seconds > _FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS

    if not is_market_open():
        return False

    quote_ts = data.get("t")
    if not quote_ts:
        return False

    age_seconds = time.time() - float(quote_ts)
    return age_seconds > _FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS


async def get_quote(
    symbol: str,
    allow_stale: bool = False,
    *,
    include_extended: bool = False,
) -> Dict[str, Any]:
    """取得即時報價 (非同步，支援 15 秒快取與併發請求合併)。對於指數型標的，強制轉向 yfinance。

    `include_extended=True` 且處於盤外 23/5 活躍延長時段（OVERNIGHT / PRE_MARKET /
    AFTER_HOURS）的個股／ETF 時，改用隔離快取鍵 (`{symbol}__ext`) 與延長時段報價路徑，
    不影響常規盤與 `include_extended=False` 呼叫端。

    ⚠️ **為什麼 15 秒 TTL 不足以取代 single-flight**：快取寫入發生在網路 `await`
    之後，同一瞬間 miss 的呼叫端會各自打一次 Finnhub／yfinance。已知的併發同標的
    呼叫點：`/x symbol` 的 `quote_task` 與同一並行池中 `uoa_detector` 的
    `get_quote(symbol)`、以及 `get_option_chain` 內 Strike Pruning 的 `_get_spot()`。
    """
    symbol = _sanitize_ticker(symbol)
    use_extended = (
        include_extended
        and _is_equity_symbol(symbol)
        and not is_market_open()
        and is_equity_23x5_open()
    )
    cache_key = f"{symbol}__ext" if use_extended else symbol
    now = time.time()
    if cache_key in _quote_cache:
        val, expiry = _quote_cache[cache_key]
        if now < expiry or (allow_stale and val.get("c", 0) > 0):
            return val  # type: ignore

    from services.single_flight import SingleFlightManager

    # allow_stale 與 use_extended 必須併入 key：它們會改變 _fetch() 的行為與快取隔離
    # 語意，共乘會拿到不同語意的資料。
    sf_key = f"quote_{symbol}_{'stale_ok' if allow_stale else 'std'}"
    if use_extended:
        return await SingleFlightManager.run(  # type: ignore[no-any-return]
            f"{sf_key}_ext",
            _fetch_quote_uncached,
            symbol,
            allow_stale,
            now,
            include_extended=True,
        )
    return await SingleFlightManager.run(  # type: ignore[no-any-return]
        sf_key,
        _fetch_quote_uncached,
        symbol,
        allow_stale,
        now,
    )


def _get_stream_quote(symbol: str) -> Optional[Dict[str, Any]]:
    """Tier 0：Alpaca 串流的分鐘級現價（僅盤中、資料新鮮且完整時）；否則 None。

    `pc` 是官方日線昨收而非上一根分 K 收盤——`intraday_pipeline/metrics.py`、
    `sentiment/iv_metrics.py`、`order_telemetry_service.py` 都把 `pc` 當昨收使用。
    延遲 import：`services → bot` 的反向相依會造成循環 import，故經模組層級 registry 取得。
    """
    try:
        from services.alpaca_stream_service import get_stream_service

        service = get_stream_service()
        if service is None:
            return None
        return service.get_quote_snapshot(symbol)
    except Exception as e:
        logger.warning(f"[{symbol}] Alpaca 串流報價檢查失敗，改走 Finnhub: {e}")
        return None


async def _fetch_quote_uncached(
    symbol: str,
    allow_stale: bool,
    now: float,
    *,
    include_extended: bool = False,
) -> Dict[str, Any]:
    """實際抓取即時報價並寫入 `_quote_cache`（Finnhub 優先、yfinance 降級）。

    `SYMBOL_NOT_FOUND` 會外拋給所有共乘者——那是「標的不存在」的確定結論，
    不是暫時性失敗，不應被吞成空 dict。
    """
    # 延遲從套件頂層 import：讓單元測試對 `services.market_data_service.X`
    # (is_finnhub_rate_limited / _get_client / _execute_api_call / get_yfinance_quote)
    # 的 patch 能正確攔截本函式內部呼叫（這幾個名稱originally 與 get_quote 同屬
    # 一個模組，拆分為套件後若在檔案頂層綁定，會繞過套件層級的 monkeypatch）。
    from services.market_data_service import (
        _execute_api_call,
        _get_client,
        get_yfinance_quote as _get_yfinance_quote,
        is_finnhub_rate_limited,
    )

    cache_key = f"{symbol}__ext" if include_extended else symbol

    async def _yf_fallback() -> Any:
        if include_extended:
            return await _get_yfinance_quote(symbol, include_extended=True)
        return await _get_yfinance_quote(symbol)

    async def _fetch() -> Any:
        if not _is_equity_symbol(symbol):
            return await _get_yfinance_quote(symbol)

        if not include_extended:
            stream_quote = _get_stream_quote(symbol)
            if stream_quote is not None:
                return stream_quote

        if is_finnhub_rate_limited():
            logger.warning(
                f"[{symbol}] Finnhub 處於限流冷卻中，直接轉向 yfinance fallback，避免堆積等待"
            )
            return await _yf_fallback()

        client = _get_client()
        try:
            data = await _execute_api_call(client.quote, symbol)
            if data and data.get("c", 0) > 0:
                is_stale = (
                    _is_finnhub_quote_stale(data, include_extended=True)
                    if include_extended
                    else _is_finnhub_quote_stale(data)
                )
                if not allow_stale and is_stale:
                    logger.warning(
                        f"[{symbol}] Finnhub quote 時間戳過舊 (t={data.get('t')})，"
                        f"疑似帳號無即時報價權限，改用 yfinance fallback"
                    )
                    return await _yf_fallback()
                return data

            # 若 Finnhub 回傳無效或報權限錯誤 (c=0 有可能是權限問題或標的不存在)
            # 快速驗證標的是否存在，避免在無效標的上耗費 yfinance 的長時間請求
            lookup = await _execute_api_call(client.symbol_lookup, symbol)
            if lookup:
                results_list = lookup.get("result", [])
                target_syms = {
                    symbol,
                    symbol.replace("-", "."),
                    symbol.replace(".", "-"),
                }
                has_match = any(
                    str(r.get("symbol", "")).upper() in target_syms
                    or str(r.get("displaySymbol", "")).upper() in target_syms
                    for r in results_list
                )
                if not has_match:
                    logger.warning(
                        f"[{symbol}] Finnhub 確認標的不存在 (無匹配代號)，直接中斷"
                    )
                    raise ValueError("SYMBOL_NOT_FOUND")

            # 嘗試作為 fallback 轉向 yfinance
            logger.warning(f"[{symbol}] Finnhub quote 無效，嘗試 yfinance fallback")
            return await _yf_fallback()
        except Exception as e:
            if "SYMBOL_NOT_FOUND" in str(e):
                raise
            # 任何 Finnhub 錯誤（包含限流 429、權限問題等）皆強制轉向 yfinance fallback，避免回傳 {} 導致下游算式崩潰
            logger.warning(
                f"[{symbol}] Finnhub quote 失敗: {e}，強制轉向 yfinance fallback"
            )
            return await _yf_fallback()

    try:
        res = await _fetch()
    except Exception as ex:
        _quote_cache[cache_key] = ({}, now + _QUOTE_CACHE_TTL)
        if "SYMBOL_NOT_FOUND" in str(ex):
            raise
        return {}

    if res and res.get("c", 0) > 0:
        _quote_cache[cache_key] = (res, now + _QUOTE_CACHE_TTL)
    else:
        _quote_cache[cache_key] = ({}, now + _QUOTE_CACHE_TTL)
    return res  # type: ignore


def _check_symbols_in_db(symbols: list[str]) -> set[str]:
    """比對本地資料庫中是否已有該批標的之運作紀錄（快篩機制）。"""
    if not symbols:
        return set()

    import sqlite3
    from database.connection import get_read_connection

    found: set[str] = set()
    upper_symbols: list[str] = [s.strip().upper() for s in symbols if s]
    if not upper_symbols:
        return found

    try:
        conn = get_read_connection()
        try:
            cursor = conn.cursor()
            placeholders = ",".join("?" for _ in upper_symbols)
            for table in _FALLBACK_TABLES:
                try:
                    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                    cursor.execute(
                        f"SELECT DISTINCT symbol FROM {table} WHERE symbol IN ({placeholders})",
                        upper_symbols,
                    )
                    for row in cursor.fetchall():
                        found.add(str(row[0]).upper())
                    if len(found) == len(upper_symbols):
                        break
                except sqlite3.OperationalError:
                    continue
        finally:
            conn.close()
    except Exception as e:
        logger.error(f"validate_symbol 資料庫後備驗證失敗: {e}")

    return found


async def validate_symbol(symbol: str, check_db: bool = True) -> bool:
    """驗證標的代號是否有效 (具備即時報價、本地資料庫對比及格式後備機制)。"""
    if not symbol:
        return False

    symbol = symbol.strip().upper()

    # 1. 基礎格式驗證：代號長度不合理或包含非法字元直接過濾
    if not _TICKER_PATTERN.match(symbol):
        return False

    now = time.time()

    # 2. 記憶體快取快篩
    if symbol in _valid_symbol_cache:
        val, expiry = _valid_symbol_cache[symbol]
        if now < expiry:
            return bool(val)

    if symbol in _quote_cache:
        q, _ = _quote_cache[symbol]
        if q and q.get("c", 0) > 0:
            _valid_symbol_cache[symbol] = (True, now + _VALID_SYMBOL_CACHE_TTL)
            return True

    # 3. 本地資料庫優先比對（assets, market_cache, historical_iv, active_orders）
    if check_db and symbol in _check_symbols_in_db([symbol]):
        _valid_symbol_cache[symbol] = (True, now + _VALID_SYMBOL_CACHE_TTL)
        return True

    # 4. 嘗試獲取即時報價，若有價格大於 0 則必為有效標的
    # 延遲從套件頂層 import get_quote：讓 `patch("services.market_data_service.get_quote")`
    # 能正確攔截這裡的內部呼叫。
    from services.market_data_service import get_quote as _get_quote

    try:
        quote = await _get_quote(symbol, allow_stale=True)
        if quote and quote.get("c", 0) > 0:
            _valid_symbol_cache[symbol] = (True, now + _VALID_SYMBOL_CACHE_TTL)
            return True
    except Exception as e:
        if "SYMBOL_NOT_FOUND" in str(e):
            logger.warning(f"[{symbol}] API 回傳標的不存在，直接中斷後續動作")
            _valid_symbol_cache[symbol] = (False, now + _INVALID_SYMBOL_CACHE_TTL)
            return False
        logger.warning(f"validate_symbol 獲取報價異常: {e}")

    _valid_symbol_cache[symbol] = (False, now + _INVALID_SYMBOL_CACHE_TTL)
    return False


async def batch_validate_symbols(symbols: list[str]) -> dict[str, bool]:
    """批次驗證標的代號是否有效（高效能快篩 + 併發降級）。

    優化策略：
    1. 格式快篩 (Regex)：無效格式立即判定為 False。
    2. 記憶體快取篩查：若在 `_valid_symbol_cache` 或 `_quote_cache` 中有命中，直接使用快取。
    3. 資料庫批次快篩：一次性在 assets, market_cache 等表中批次比對，大幅減少 I/O 與網路往返。
    4. 對於未命中 DB/快取的少數未知標的，先以 clean symbol 去重，再併發執行 market_data_service.validate_symbol(check_db=False)。
    """
    if not symbols:
        return {}

    from services import market_data_service

    results: dict[str, bool] = {}
    clean_map: dict[str, str] = {}
    for raw in symbols:
        if not raw:
            results[raw] = False
            continue
        s_upper = raw.strip().upper()
        clean_map[raw] = s_upper
        if not _TICKER_PATTERN.match(s_upper):
            results[raw] = False

    pending_raw: list[str] = [r for r in symbols if r not in results]
    if not pending_raw:
        return results

    now = time.time()
    # 記憶體快取檢查
    for r in pending_raw:
        sym = clean_map[r]
        if sym in _valid_symbol_cache:
            val, expiry = _valid_symbol_cache[sym]
            if now < expiry:
                results[r] = bool(val)
        elif sym in _quote_cache:
            q, _ = _quote_cache[sym]
            if q and q.get("c", 0) > 0:
                results[r] = True
                _valid_symbol_cache[sym] = (True, now + _VALID_SYMBOL_CACHE_TTL)

    # 本地資料庫批次快篩
    unresolved_raw: list[str] = [r for r in pending_raw if r not in results]
    if unresolved_raw:
        unresolved_symbols: list[str] = [clean_map[r] for r in unresolved_raw]
        db_found = _check_symbols_in_db(unresolved_symbols)
        for r in unresolved_raw:
            sym = clean_map[r]
            if sym in db_found:
                results[r] = True
                _valid_symbol_cache[sym] = (True, now + _VALID_SYMBOL_CACHE_TTL)

    # 仍未解析之標的（未在 DB 亦未在記憶體中，去重後走即時驗證，且略過重複之 DB 查詢）
    remaining_raw: list[str] = [r for r in unresolved_raw if r not in results]
    if remaining_raw:
        unique_syms: list[str] = list({clean_map[r] for r in remaining_raw})
        sem = asyncio.Semaphore(10)

        async def _eval_one(clean_sym: str) -> tuple[str, bool]:
            async with sem:
                try:
                    try:
                        is_val = await market_data_service.validate_symbol(
                            clean_sym, check_db=False
                        )
                    except TypeError:
                        is_val = await market_data_service.validate_symbol(clean_sym)
                    return clean_sym, is_val
                except Exception:
                    return clean_sym, False

        resolved_pairs: list[tuple[str, bool]] = await asyncio.gather(
            *[_eval_one(s) for s in unique_syms]
        )
        sym_status_map: dict[str, bool] = dict(resolved_pairs)
        for r in remaining_raw:
            results[r] = sym_status_map.get(clean_map[r], False)

    return results


async def batch_get_quotes(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """批次取得多檔標的的即時報價。

    防禦性設計：
    - 先做 ticker 清洗（移除 `$`/空白並大寫），避免 yfinance/Finnhub 請求格式錯誤。
    - 使用批次級 ``asyncio.Semaphore(3)`` 限制同時在途的報價請求數量，
      避免大量 watchlist 標的同時湧入下游 limiter 佇列而觸發 Finnhub 429。
      （每個 ``get_quote()`` 仍有自己的 per-call rate limiter，此為外層保護層。）
    """
    clean_symbols = [_sanitize_ticker(s) for s in symbols if s]
    batch_sem = asyncio.Semaphore(3)

    async def _throttled_quote(sym: str) -> Dict[str, Any]:
        async with batch_sem:
            return await get_quote(sym)

    tasks = [_throttled_quote(sym) for sym in clean_symbols]
    quotes = await asyncio.gather(*tasks)
    return {sym: q for sym, q in zip(clean_symbols, quotes) if q}
