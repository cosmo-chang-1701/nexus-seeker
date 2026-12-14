"""
gex_scraper.py

單一標的 GEX (Gamma Exposure) 抓取與計算核心邏輯，從 local_api.py 的
`/api/v1/scrape/options/{symbol}/gex` 端點抽出，改為接收一個已存在的
Playwright `Browser` 實例，而非每次呼叫自行 launch 一顆新的 headless browser。

供兩處共用：
- local_api.py 的即時端點（每次請求仍各自 launch 一顆短命 browser）
- scheduler.py 的背景排程（重用一顆長駐 browser，逐一輪詢多個標的以降低成本）
"""

from typing import Any, Mapping
import asyncio
import logging
import math
import re
import statistics
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from playwright.async_api import Browser, TimeoutError as PlaywrightTimeoutError
from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

FALLBACK_GEX: dict[str, Any] = {
    "spot": 0.0,
    "net_gex": 0.0,
    "call_wall": 0.0,
    "put_wall": 0.0,
    "gex_profile": {},
    "expiry": None,
}

_GEX_MIN_DELTA_THRESHOLD = 0.02
# 與 nexus_core/market_analysis/index_microstructure.py 的
# _GEX_VALID_MIN_NEAR_STRIKES／_GEX_VALID_NEAR_BAND 一致（PRE_CALIBRATION，
# 兩服務不共用模組，改動時須同步）：現價 ±25% 內至少 3 個相異非零履約價才算有效。
_GEX_VALID_MIN_NEAR_STRIKES = 3
_GEX_VALID_NEAR_BAND = 0.25
# 與 nexus_core/config.py RISK_FREE_RATE 一致 (兩服務不共用模組，由測試鎖定)
RISK_FREE_RATE = 0.042

# 股息率 q 的合理上限（小數，0.20 = 20%）。超出視為單位錯誤或壞資料，改用 0.0。
_MAX_PLAUSIBLE_DIVIDEND_YIELD = 0.20

# 自動查詢股息率的快取與限流退避（秒）。成功結果（含解析為 0.0）保留 24 小時。
_DIV_YIELD_SUCCESS_TTL_SECONDS = 86400.0
# 查詢失敗或 info 為空時的快取時間，避免背景排程每輪重打 Yahoo。
_DIV_YIELD_FAILURE_TTL_SECONDS = 1800.0
# 遇 Yahoo 限流後，全部標的暫停查詢 info 的時間。
_DIV_YIELD_RATE_LIMIT_BACKOFF_SECONDS = 1800.0
# 快取標的數上限。
_DIV_YIELD_CACHE_MAX_ENTRIES = 512

# 標的 -> (股息率 q, 到期時刻)
_div_yield_cache: dict[str, tuple[float, float]] = {}
_div_yield_backoff_until: float = 0.0


def today_et() -> date:
    """美東日期（不使用主機本地日期）。"""
    return datetime.now(ZoneInfo("America/New_York")).date()


def _finite_number(value: Any) -> float | None:
    """將值轉為有限浮點數；缺值、非數值、NaN／Inf 回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _near_strike_count(gex_profile: Mapping[Any, Any] | None, spot: float) -> int:
    """計算 profile 中有效（非零）的相異履約價數；spot > 0 時僅計現價 ±25% 內。"""
    if not gex_profile:
        return 0
    strikes: set[float] = set()
    for key, value in gex_profile.items():
        strike = _finite_number(key)
        gex = _finite_number(value)
        if strike is None or gex is None or abs(gex) <= 1e-4:
            continue
        if spot > 0 and abs(strike - spot) > spot * _GEX_VALID_NEAR_BAND:
            continue
        strikes.add(strike)
    return len(strikes)


def is_valid_gex_profile(
    gex_profile: dict[str, float] | dict[float, float], spot: float
) -> bool:
    """GEX profile 是否可視為真實剖面（與 core 同一規則）。

    現價 ±25% 內至少 3 個 |GEX| > 1e-4 的相異履約價；spot <= 0 時改為全 profile
    至少 3 個非零履約價。非數值／非有限的鍵或值一律忽略。
    """
    return _near_strike_count(gex_profile, spot) >= _GEX_VALID_MIN_NEAR_STRIKES


def _resolve_info_dividend_yield(info: Mapping[str, Any] | None) -> float:
    """由 yfinance info 解析股息率 q（小數）。

    yfinance 1.x 的 `dividendYield` 為百分比（0.99 代表 0.99%），須除以 100；
    `trailingAnnualDividendYield` 才是小數，不須換算。前者缺值或無效時退回後者。
    結果須落在 [0, _MAX_PLAUSIBLE_DIVIDEND_YIELD]，否則回傳 0.0 並記錄警告。
    """
    if not info:
        return 0.0
    pct = _finite_number(info.get("dividendYield"))
    if pct is not None:
        q = pct / 100.0
    else:
        trailing = _finite_number(info.get("trailingAnnualDividendYield"))
        if trailing is None:
            return 0.0
        q = trailing
    if not 0.0 <= q <= _MAX_PLAUSIBLE_DIVIDEND_YIELD:
        logger.warning(
            f"股息率解析結果 {q} 超出合理範圍 [0, {_MAX_PLAUSIBLE_DIVIDEND_YIELD}]，改用 0.0。"
        )
        return 0.0
    return q


def _clock() -> float:
    """股息率快取與退避使用的單調時鐘（獨立函式以便測試替換）。"""
    return time.monotonic()


def _reset_dividend_yield_cache() -> None:
    """清空股息率快取與限流退避狀態。"""
    global _div_yield_backoff_until
    _div_yield_cache.clear()
    _div_yield_backoff_until = 0.0


def _fetch_ticker_info(symbol_upper: str) -> Any:
    """同步抓取 yfinance info（阻塞 I/O，須在 event loop 外呼叫）。"""
    import yfinance as yf

    return getattr(yf.Ticker(symbol_upper), "info", None)


def _store_dividend_yield(symbol_upper: str, q: float, ttl: float) -> None:
    """寫入股息率快取；滿容量時先清過期項，仍滿則丟棄最早插入者。"""
    now = _clock()
    _div_yield_cache.pop(symbol_upper, None)
    if len(_div_yield_cache) >= _DIV_YIELD_CACHE_MAX_ENTRIES:
        for key in [k for k, (_, exp) in _div_yield_cache.items() if exp <= now]:
            del _div_yield_cache[key]
    while len(_div_yield_cache) >= _DIV_YIELD_CACHE_MAX_ENTRIES:
        del _div_yield_cache[next(iter(_div_yield_cache))]
    _div_yield_cache[symbol_upper] = (q, now + ttl)


async def _auto_dividend_yield(symbol_upper: str) -> float:
    """查詢並快取標的股息率 q（小數）。任何失敗皆回傳 0.0，不拋出例外。"""
    global _div_yield_backoff_until

    now = _clock()
    cached = _div_yield_cache.get(symbol_upper)
    if cached is not None and now < cached[1]:
        return cached[0]
    if now < _div_yield_backoff_until:
        return 0.0

    try:
        info = await asyncio.to_thread(_fetch_ticker_info, symbol_upper)
        # yfinance 查詢失敗時可能回傳 None、{} 或僅含 trailingPegRatio 的退化結果
        if not isinstance(info, Mapping) or not any(
            key in info
            for key in ("quoteType", "dividendYield", "trailingAnnualDividendYield")
        ):
            logger.warning(
                f"{symbol_upper} yfinance info 為空或不完整，股息率暫用 0.0。"
            )
            _store_dividend_yield(symbol_upper, 0.0, _DIV_YIELD_FAILURE_TTL_SECONDS)
            return 0.0
        q = _resolve_info_dividend_yield(info)
    except Exception as e:
        logger.warning(f"{symbol_upper} 股息率查詢失敗：{e}，暫用 0.0。")
        from yf_api import _is_rate_limit_error

        if _is_rate_limit_error(e):
            _div_yield_backoff_until = _clock() + _DIV_YIELD_RATE_LIMIT_BACKOFF_SECONDS
            logger.warning(
                "Yahoo 限流，暫停股息率查詢 "
                f"{_DIV_YIELD_RATE_LIMIT_BACKOFF_SECONDS:.0f} 秒。"
            )
        _store_dividend_yield(symbol_upper, 0.0, _DIV_YIELD_FAILURE_TTL_SECONDS)
        return 0.0

    _store_dividend_yield(symbol_upper, q, _DIV_YIELD_SUCCESS_TTL_SECONDS)
    return q


def _ndtr_prime(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _ndtr(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _calculate_gamma(
    S: float, K: float, t: float, r: float, sigma: float, q: float = 0.0
) -> float:
    if S <= 0 or K <= 0 or t <= 0 or sigma <= 0:
        return 0.0
    try:
        d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * t) / (
            sigma * math.sqrt(t)
        )
        return (math.exp(-q * t) * _ndtr_prime(d1)) / (S * sigma * math.sqrt(t))
    except Exception:
        return 0.0


def _calculate_delta(
    S: float, K: float, t: float, r: float, sigma: float, is_call: bool, q: float = 0.0
) -> float:
    if S <= 0 or K <= 0 or t <= 0 or sigma <= 0:
        return 0.0
    try:
        d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * t) / (
            sigma * math.sqrt(t)
        )
        if is_call:
            return math.exp(-q * t) * _ndtr(d1)
        else:
            return math.exp(-q * t) * (_ndtr(d1) - 1.0)
    except Exception:
        return 0.0


def _filter_noise_contracts(
    chain: list[dict[str, Any]], spot: float, r: float = RISK_FREE_RATE, q: float = 0.0
) -> list[dict[str, Any]]:
    """過濾雜訊合約：先剔除 oi<=0（本就對曝險零貢獻），再對每邊
    (calls / puts) 各自嘗試以 |delta| < _GEX_MIN_DELTA_THRESHOLD 剔除
    深度價外、Delta 趨近於零的合約（避免掛牌雜訊/長天期價外合約的異常
    OI 堆積扭曲 Wall 判定與 Gamma Flip 估算）。若對某一邊套用 delta 過濾
    後會導致該邊清空，則該邊 fail-safe 退回只套用 oi>0 過濾，確保 Wall /
    Gamma Flip 計算永遠有資料可用。
    """
    oi_filtered = [c for c in chain if c["oi"] > 0]
    if not oi_filtered:
        return oi_filtered

    def _delta_filter(contracts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept = []
        for c in contracts:
            delta = _calculate_delta(
                spot, c["strike"], c["t"], r, c["iv"], c["is_call"], q=q
            )
            if abs(delta) >= _GEX_MIN_DELTA_THRESHOLD:
                kept.append(c)
        return kept

    calls = [c for c in oi_filtered if c["is_call"]]
    puts = [c for c in oi_filtered if not c["is_call"]]

    calls_filtered = _delta_filter(calls) or calls
    puts_filtered = _delta_filter(puts) or puts

    return calls_filtered + puts_filtered


async def scrape_symbol_gex_core(
    symbol: str,
    browser: Browser,
    risk_free_rate: float = RISK_FREE_RATE,
    dividend_yield: Any | None = None,
) -> dict[str, Any]:
    """對已存在的 Playwright browser 實例執行單一標的的 GEX 抓取與計算。

    永遠回傳一個 data dict（成功時為實際計算結果，任何解析/抓取失敗時
    回傳 `FALLBACK_GEX` 的副本），與原本端點行為一致，不拋出例外。
    """
    symbol_upper = symbol.upper()
    fallback = dict(FALLBACK_GEX)

    try:
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        )
        try:
            await Stealth().apply_stealth_async(context)

            # Speed up loading by blocking images and CSS
            async def safe_route(route: Any) -> None:
                try:
                    if route.request.resource_type in ["image", "stylesheet", "font"]:
                        await route.abort()
                    else:
                        await route.continue_()
                except Exception:
                    pass

            await context.route("**/*", safe_route)
            page = await context.new_page()
            try:
                try:
                    await page.goto(
                        f"https://finance.yahoo.com/quote/{symbol_upper}/options",
                        timeout=10000,
                        wait_until="commit",
                    )
                except PlaywrightTimeoutError:
                    logger.info(
                        f"Page.goto timeout for {symbol_upper}, attempting to proceed with loaded content..."
                    )

                try:
                    # 等待關鍵資料(表格)出現，最多等待 10 秒
                    await page.wait_for_selector("table", timeout=10000)
                except PlaywrightTimeoutError:
                    pass

                # 短暫等待以確保動態渲染(React/Client-side)完成
                await page.wait_for_timeout(1500)

                html = await page.content()
            finally:
                await context.unroute_all(behavior="ignoreErrors")
                await page.close()
        finally:
            await context.close()

        soup = BeautifulSoup(html, "lxml")

        # Parse spot price
        spot_elem = soup.select_one('[data-testid="qsp-price"]')
        spot_price = 0.0
        if spot_elem and spot_elem.text:
            try:
                spot_price = float(spot_elem.text.replace(",", ""))
            except ValueError:
                pass

        if spot_price <= 0:
            logger.warning(
                f"{symbol_upper} spot price parsed <= 0 from Yahoo Finance, using fallbacks."
            )
            return fallback

        # Parse option tables
        tables = soup.select("table")
        if len(tables) < 2:
            logger.warning(
                f"Yahoo Finance options tables not found for {symbol_upper}, using fallbacks."
            )
            return fallback

        option_chain: list[dict[str, Any]] = []
        today = today_et()

        def parse_table(table: Any, is_call: bool) -> None:
            rows = table.select("tr")
            for r in rows[1:]:
                cols = [td.text.strip() for td in r.select("td")]
                if len(cols) < 11:
                    continue
                try:
                    contract_name = cols[0]
                    strike = float(cols[2].replace(",", ""))

                    oi_text = cols[9].replace(",", "")
                    oi = int(oi_text) if oi_text and oi_text != "-" else 0

                    iv_text = cols[10].replace("%", "").replace(",", "")
                    try:
                        iv_val_parsed = (
                            float(iv_text) / 100.0
                            if iv_text and iv_text != "-"
                            else None
                        )
                    except ValueError:
                        iv_val_parsed = None

                    match = re.match(
                        r"[A-Za-z]+(\d{2})(\d{2})(\d{2})[CP]", contract_name
                    )
                    if match:
                        exp_yr = 2000 + int(match.group(1))
                        exp_mo = int(match.group(2))
                        exp_dy = int(match.group(3))
                        exp_date = date(exp_yr, exp_mo, exp_dy)
                        days_to_exp = (exp_date - today).days
                        exp_iso: str | None = exp_date.isoformat()
                    else:
                        days_to_exp = 7
                        exp_iso = None

                    # 防範假牆 (ISSUE-3.4)：0-DTE / 1-DTE 合約在結算日當天 t->0 導致 Gamma 虛高膨脹，
                    # 至少以 2.0 天作為 Gamma 定價底限，過濾即將歸零的幻影假牆 (Phantom Wall)。
                    t = max(days_to_exp, 2.0) / 365.0

                    option_chain.append(
                        {
                            "strike": strike,
                            "oi": oi,
                            "iv": iv_val_parsed,
                            "t": t,
                            "is_call": is_call,
                            "exp": exp_iso,
                            "dte": days_to_exp,
                        }
                    )
                except Exception:
                    pass

        parse_table(tables[0], is_call=True)
        parse_table(tables[1], is_call=False)

        if not option_chain:
            logger.warning(
                f"No option chain parsed for {symbol_upper}, using fallbacks."
            )
            return fallback

        # 自適應 IV 估計 (ISSUE-3.4)：嚴禁硬編碼 0.20 導致高波/低波股 Gamma 嚴重扭曲。
        # 提取全鏈有效 IV 中位數作為缺失合約的自適應基準。
        valid_ivs = [
            c["iv"] for c in option_chain if c["iv"] is not None and c["iv"] > 0.01
        ]
        adaptive_iv = float(statistics.median(valid_ivs)) if valid_ivs else 0.30
        for c in option_chain:
            if c["iv"] is None or c["iv"] <= 0.01:
                c["iv"] = adaptive_iv

        # 解析或補齊股息率 q (ISSUE-4.3)
        effective_div_yield = 0.0
        if dividend_yield is not None and float(dividend_yield) >= 0:
            effective_div_yield = float(dividend_yield)
        else:
            effective_div_yield = await _auto_dividend_yield(symbol_upper)

        option_chain = _filter_noise_contracts(
            option_chain, spot_price, r=risk_free_rate, q=effective_div_yield
        )
        if not option_chain:
            logger.warning(
                f"All contracts filtered as noise for {symbol_upper}, using fallbacks."
            )
            return fallback

        net_gex = 0.0
        # Net GEX 依到期天數拆分，兩者相加等於 net_gex
        net_gex_dte_le2 = 0.0
        net_gex_dte_gt2 = 0.0
        gex_by_strike: dict[float, float] = {}
        call_gex_by_strike: dict[float, float] = {}
        put_gex_by_strike: dict[float, float] = {}

        for contract in option_chain:
            strike = contract["strike"]
            oi = contract["oi"]
            iv = contract["iv"]
            t = contract["t"]
            is_call = contract["is_call"]

            gamma = _calculate_gamma(
                spot_price, strike, t, risk_free_rate, iv, q=effective_div_yield
            )
            # 補齊美股 100 股合約乘數 (ISSUE-4.2)：Dollar GEX = OI * 100 * Gamma * S^2
            raw_gex = oi * 100.0 * gamma * spot_price * spot_price

            if is_call:
                call_gex_by_strike[strike] = (
                    call_gex_by_strike.get(strike, 0.0) + raw_gex
                )
                signed_gex = raw_gex
            else:
                put_gex_by_strike[strike] = put_gex_by_strike.get(strike, 0.0) + raw_gex
                signed_gex = -raw_gex

            net_gex += signed_gex
            if 0 <= contract["dte"] <= 2:
                net_gex_dte_le2 += signed_gex
            else:
                net_gex_dte_gt2 += signed_gex
            gex_by_strike[strike] = gex_by_strike.get(strike, 0.0) + signed_gex

        # 空候選集 sentinel 刻意用 0.0 而非 spot_price：後者與「確實存在一道牆
        # 且恰落在現價上」在數值上無法區分，會讓下游把 0.00% 的牆距當成真實數據
        # 渲染（intraday_pipeline/evaluation.py 的牆距欄位曾如此）。0.0 與同檔
        # FALLBACK_GEX 共用同一個「缺失」語意，而 nexus_core 全部消費端都以
        # `> 0` 為閘門，會正確走缺失／重錨路徑。
        call_wall = 0.0
        put_wall = 0.0

        # Call Wall (Resistance Ceiling): 現價以上，Call GEX 曝險最大的履約價
        call_wall_candidates: dict[float, float] = {
            k: v
            for k, v in call_gex_by_strike.items()
            if not math.isclose(k, spot_price, abs_tol=1e-4)
            and k > spot_price
            and v > 0
        }
        if call_wall_candidates:
            call_wall = max(call_wall_candidates, key=lambda k: call_wall_candidates[k])

        # Put Wall (GEX Support Wall): 現價以下，Put GEX 曝險最大的履約價
        put_wall_candidates: dict[float, float] = {
            k: v
            for k, v in put_gex_by_strike.items()
            if not math.isclose(k, spot_price, abs_tol=1e-4)
            and k < spot_price
            and v > 0
        }
        if put_wall_candidates:
            put_wall = max(put_wall_candidates, key=lambda k: put_wall_candidates[k])

        # 被計入 GEX 的合約中最常見的到期日；供 core 在 /x 標註 GEX 涵蓋的到期日。
        # 只新增欄位、向下相容：舊版 core 忽略它，沒解析到時為 None。
        exp_counts: dict[str, int] = {}
        for contract in option_chain:
            _e = contract.get("exp")
            if _e:
                exp_counts[_e] = exp_counts.get(_e, 0) + 1
        dominant_expiry = (
            max(exp_counts, key=lambda e: (exp_counts[e], e)) if exp_counts else None
        )

        # 夜間 Yahoo OI 未就緒時只會剩單一遠端履約價，不能當成真實剖面回傳
        if not is_valid_gex_profile(gex_by_strike, spot_price):
            logger.warning(
                f"{symbol_upper} GEX 剖面稀疏（現價±25%內僅 "
                f"{_near_strike_count(gex_by_strike, spot_price)} 個有效履約價，"
                "OI 未就緒），改用 fallback。"
            )
            return fallback

        return {
            "spot": round(spot_price, 2),
            "net_gex": round(net_gex, 2),
            "net_gex_dte_le2": round(net_gex_dte_le2, 2),
            "net_gex_dte_gt2": round(net_gex_dte_gt2, 2),
            "call_wall": round(call_wall, 2),
            "put_wall": round(put_wall, 2),
            "gex_profile": {k: round(v, 2) for k, v in gex_by_strike.items()},
            "expiry": dominant_expiry,
        }
    except Exception as e:
        logger.warning(
            f"Symbol GEX scrape failed with exception: {e}, using fallbacks."
        )
        return fallback
