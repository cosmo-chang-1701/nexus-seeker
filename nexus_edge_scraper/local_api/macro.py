"""local_api：總經 GEX/流動性/FedWatch Playwright 抓取，以及個股 GEX 端點。"""

from datetime import date, datetime, datetime as _real_datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo
import asyncio
import json
import logging
import math
import os

import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter
from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeoutError,
)
from playwright_stealth import Stealth

import statistics
from gex_scraper import (
    RISK_FREE_RATE,
    _calculate_gamma,
    _filter_noise_contracts,
    _near_strike_count,
    is_valid_gex_profile,
    scrape_symbol_gex_core,
)

logger = logging.getLogger(__name__)

router = APIRouter()


_FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_FRED_SERIES_API_URL = "https://fred.stlouisfed.org/graph/api/series/"
_FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
_FRED_OBSERVATION_TZ = ZoneInfo("America/Chicago")


def _get_fred_api_key() -> str:
    val = os.environ.get("FRED_API_KEY", "").strip()
    if val:
        return val
    secret_path = Path("/run/secrets/FRED_API_KEY")
    if secret_path.is_file():
        return secret_path.read_text(encoding="utf-8").strip()
    return ""


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    from urllib.parse import quote

    out = text.replace(secret, "***")
    encoded = quote(secret, safe="")
    if encoded and encoded != secret:
        out = out.replace(encoded, "***")
    return out


def _today_et() -> date:
    """回傳美東（America/New_York）今日日期，避免主機為 UTC／UTC+8 時跨日後美股日期超前一天。"""
    return datetime.now(ZoneInfo("America/New_York")).date()


def _parse_fred_response(text: str, start_date: date) -> list[tuple[str, float]]:
    """解析 FRED JSON（官方 API 或圖表端點）或 CSV，回傳 (日期, 值) 清單（新到舊排序）。"""
    if text.lstrip().startswith("{"):
        payload = json.loads(text)
        obs_groups = payload.get("observations") if isinstance(payload, dict) else None
        if not isinstance(obs_groups, list) or not obs_groups:
            return []
        parsed_json: list[tuple[str, float]] = []
        if isinstance(obs_groups[0], dict):
            for item in reversed(obs_groups):
                if not isinstance(item, dict):
                    continue
                d_raw = item.get("date")
                v_raw = item.get("value")
                if (
                    not isinstance(d_raw, str)
                    or v_raw is None
                    or isinstance(v_raw, bool)
                ):
                    continue
                v_str = str(v_raw).strip()
                if not v_str or v_str == ".":
                    continue
                try:
                    obs_date = date.fromisoformat(d_raw.strip())
                    val = float(v_str)
                except ValueError:
                    continue
                if not math.isfinite(val) or obs_date < start_date:
                    continue
                parsed_json.append((obs_date.isoformat(), val))
            return parsed_json

        if not isinstance(obs_groups[0], list):
            return []
        for entry in reversed(obs_groups[0]):
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            raw_ts, raw_val = entry[0], entry[1]
            if (
                raw_ts is None
                or isinstance(raw_ts, bool)
                or raw_val is None
                or isinstance(raw_val, bool)
            ):
                continue
            try:
                ts_ms = float(raw_ts)
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(ts_ms) and math.isfinite(val)):
                continue
            try:
                obs_date = _real_datetime.fromtimestamp(
                    ts_ms / 1000.0, tz=_FRED_OBSERVATION_TZ
                ).date()
            except (OverflowError, OSError, ValueError):
                continue
            if obs_date < start_date:
                continue
            parsed_json.append((obs_date.isoformat(), val))
        return parsed_json

    start_iso = start_date.isoformat()
    parsed: list[tuple[str, float]] = []
    for line in reversed(text.splitlines()):
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        obs_date_str = parts[0].strip()
        raw_val = parts[1].strip()
        if (
            not obs_date_str
            or obs_date_str.lower() in ("date", "observation_date")
            or not raw_val
            or raw_val == "."
        ):
            continue
        try:
            date.fromisoformat(obs_date_str)
            val = float(raw_val)
        except ValueError:
            continue
        if not math.isfinite(val) or obs_date_str < start_iso:
            continue
        parsed.append((obs_date_str, val))
    return parsed


async def _fetch_fred_series(
    series_id: str,
    client: httpx.AsyncClient | None = None,
    *,
    lookback_days: int = 365,
) -> list[tuple[str, float]]:
    """透過 httpx 下載 FRED 序列（有 FRED_API_KEY 時走官方 API，否則走圖表 JSON 端點），
    回傳 (日期, 值) 清單（新到舊排序）；缺值略過。"""
    start_date = _today_et() - timedelta(days=lookback_days)
    api_key = _get_fred_api_key()
    if api_key:
        url = _FRED_API_URL
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": start_date.isoformat(),
        }
    else:
        url = _FRED_SERIES_API_URL
        params = {"id": series_id, "obs": "true"}
    data: list[tuple[str, float]] = []

    async def _download(active_client: httpx.AsyncClient) -> list[tuple[str, float]]:
        resp = await active_client.get(url, params=params)
        if resp.status_code != 200:
            logger.warning(f"FRED 序列 {series_id} 下載失敗：HTTP {resp.status_code}")
            return []
        return _parse_fred_response(resp.text, start_date)

    try:
        if client is not None:
            data = await _download(client)
        else:
            async with httpx.AsyncClient(timeout=15.0) as owned_client:
                data = await _download(owned_client)
    except Exception as e:
        logger.warning(
            f"FRED 序列 {series_id} 抓取失敗：{_redact_secret(str(e), api_key)}"
        )
        return []
    return data


def _latest_common_observation(
    minuend: list[tuple[str, float]], subtrahend: list[tuple[str, float]]
) -> Optional[tuple[str, float, float]]:
    """取兩條 FRED 序列「共同的最新日期」，回傳 (日期, minuend 值, subtrahend 值)。

    兩條序列各取最後一筆會在發布時差 / 假日缺值時拿到不同日期的值相減。
    """
    sub_by_date = dict(subtrahend)
    for obs_date, value in minuend:
        if obs_date in sub_by_date:
            return obs_date, value, sub_by_date[obs_date]
    return None


_NYFED_EFFR_URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"


def _fetch_effr() -> tuple[float, float, float] | None:
    """抓 NY Fed 公布的 EFFR 與聯邦基金目標區間，回傳 (EFFR, 下限, 上限)，單位 %。

    ZQ 備援路徑的會前利率 r1 需要一個可靠的錨；13 週國庫券殖利率會偏離目標區間
    約 20bp，不能拿來推區間。任何錯誤、欄位缺漏或非有限值一律回 None，不拋例外。
    """
    try:
        resp = httpx.get(_NYFED_EFFR_URL, timeout=10.0)
        resp.raise_for_status()
        row = resp.json()["refRates"][0]
        effr = float(row["percentRate"])
        low = float(row["targetRateFrom"])
        high = float(row["targetRateTo"])
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (effr, low, high)):
        return None
    return effr, low, high


# ZQ 最後一根日線距今超過此日曆天數即視為缺值（涵蓋週末與連假）。
_FEDWATCH_MAX_BAR_AGE_DAYS = 7
# 會議月與相鄰月兩腳 ZQ 最後一根的日期最多可差的營業日數。
_FEDWATCH_MAX_LEG_GAP_BUSDAYS = 1


def _weekdays_between(first: date, last: date) -> int:
    """`[first, last)` 之間的週一至週五天數（不扣除假日）。"""
    return sum(
        (first + timedelta(days=offset)).weekday() < 5
        for offset in range((last - first).days)
    )


def _fedwatch_today() -> date:
    """FedWatch 判定「下一次 FOMC 會議」所用的今天日期。

    抽成模組層級函式，讓測試能固定日期——ZQ 期貨階梯的權重 (d_prior/d_post)
    與要查的合約月份都取決於距下一次會議的天數，寫死日期的斷言在真實日期
    越過會議日後就會失效。
    """
    return _today_et()


def calculate_total_gex(
    S: float,
    option_chain: list[dict[str, Any]],
    r: float = RISK_FREE_RATE,
    q: float = 0.013,
) -> float:
    total_gex = 0.0
    for contract in option_chain:
        strike = contract["strike"]
        oi = contract["oi"]
        iv = contract["iv"]
        t = contract["t"]
        is_call = contract["is_call"]

        gamma = _calculate_gamma(S, strike, t, r, iv, q=q)
        gex = oi * 100.0 * gamma * S * S
        if not is_call:
            gex = -gex
        total_gex += gex
    return total_gex


# 交叉點遠側（遠離現價那一側）總 GEX 峰值須達全搜尋區間 max|G| 的此比例，
# 否則該交叉位於 BS 尾端數值區（正負號由少數高 IV 深價外合約決定），剔除。
# 盤前 Yahoo IV 不穩（數分鐘內中位數 0.188→0.125），現價到尾端之間可能沒有實質交叉，
# 最近候選便退化成尾端雜訊點。2026-10-14 實例：SPY 778.01 → 834.48（+7.25%），
# 該處 |G| 僅為全區最大值的 2.75e-8。
_GAMMA_FLIP_MIN_FAR_SIDE_GEX_RATIO = 0.01


def find_gamma_flip(
    spot_price: float,
    option_chain: list[dict[str, Any]],
    r: float = RISK_FREE_RATE,
    q: float = 0.013,
) -> float:
    """在 [0.8, 1.2] x spot 網格上掃描總 GEX 曲線，回傳距現價最近的有效零交叉價。

    有效交叉：遠側（遠離現價那一側）的 |G| 峰值須達全區 max|G| 的
    _GAMMA_FLIP_MIN_FAR_SIDE_GEX_RATIO，否則視為 BS 尾端雜訊並剔除。
    無有效候選（含恆正／恆負）時回傳 0.0，由呼叫端走缺值路徑。
    """
    if spot_price <= 0 or not option_chain:
        return 0.0
    low_price = spot_price * 0.8
    high_price = spot_price * 1.2
    steps = 100
    prices = [
        low_price + (high_price - low_price) * i / steps for i in range(steps + 1)
    ]
    gex_values = [calculate_total_gex(p, option_chain, r=r, q=q) for p in prices]

    # 若全鏈在搜索區間內恆正或恆負（無做市商正負 Gamma 翻轉），回傳 0.0
    if max(gex_values) <= 0.0 or min(gex_values) >= 0.0:
        return 0.0

    max_abs = max(abs(g) for g in gex_values)
    candidates: list[tuple[float, int]] = []
    for i in range(len(prices) - 1):
        g1, g2 = gex_values[i], gex_values[i + 1]
        p1, p2 = prices[i], prices[i + 1]
        # 嚴格符號變化：一正一負
        if g1 * g2 < 0:
            candidates.append((p1 - g1 * (p2 - p1) / (g2 - g1), i))
        # 剛好觸碰 0 且兩側變號
        elif g1 == 0.0 and i > 0 and gex_values[i - 1] * g2 < 0:
            candidates.append((p1, i))

    valid: list[float] = []
    for x, i in candidates:
        far_side = gex_values[i + 1 :] if x >= spot_price else gex_values[: i + 1]
        far_peak = max((abs(g) for g in far_side), default=0.0)
        if far_peak >= _GAMMA_FLIP_MIN_FAR_SIDE_GEX_RATIO * max_abs:
            valid.append(x)
        else:
            logger.info(
                "find_gamma_flip: 剔除尾端雜訊交叉 %.2f（遠側峰值/max|G| = %.3e）",
                x,
                far_peak / max_abs,
            )

    if not valid:
        return 0.0
    # 最近距離選取：若存在多次局部交叉，優先選取距現價最近者
    return min(valid, key=lambda k: abs(k - spot_price))


@router.get("/api/v1/scrape/macro/gex")
async def scrape_gex() -> dict[str, Any]:
    import re

    # Standard fallback values
    fallback = {
        "spy_spot": 510.0,
        "gamma_flip": 515.0,
        "put_wall": 505.0,
        "is_fallback": True,
    }

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-setuid-sandbox"]
            )
            try:
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                )
                await Stealth().apply_stealth_async(context)

                # Speed up loading by blocking images and CSS
                async def safe_route(route: Any) -> None:
                    try:
                        if route.request.resource_type in [
                            "image",
                            "stylesheet",
                            "font",
                        ]:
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
                            "https://finance.yahoo.com/quote/SPY/options",
                            timeout=10000,
                            wait_until="commit",
                        )
                    except PlaywrightTimeoutError:
                        logger.info(
                            "Page.goto timeout for SPY, attempting to proceed with loaded content..."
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
                        "SPY spot price parsed <= 0 from Yahoo Finance, using fallbacks."
                    )
                    return {"status": "success", "data": fallback}

                # Parse option tables
                tables = soup.select("table")
                if len(tables) < 2:
                    logger.warning(
                        "Yahoo Finance options tables not found, using fallbacks."
                    )
                    return {"status": "success", "data": fallback}

                option_chain: list[dict[str, Any]] = []
                today = _today_et()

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
                                r"SPY(\d{2})(\d{2})(\d{2})[CP]", contract_name
                            )
                            if match:
                                exp_yr = 2000 + int(match.group(1))
                                exp_mo = int(match.group(2))
                                exp_dy = int(match.group(3))
                                exp_date = date(exp_yr, exp_mo, exp_dy)
                                days_to_exp = (exp_date - today).days
                            else:
                                days_to_exp = 7

                            # 防範假牆：0-DTE / 1-DTE 合約在結算日當天 t->0 導致 Gamma 虛高膨脹，至少以 2.0 天作為 Gamma 定價底限
                            t = max(days_to_exp, 2.0) / 365.0

                            option_chain.append(
                                {
                                    "strike": strike,
                                    "oi": oi,
                                    "iv": iv_val_parsed,
                                    "t": t,
                                    "is_call": is_call,
                                }
                            )
                        except Exception:
                            pass

                parse_table(tables[0], is_call=True)
                parse_table(tables[1], is_call=False)

                if not option_chain:
                    logger.warning("No option chain contracts parsed, using fallbacks.")
                    return {"status": "success", "data": fallback}

                # 自適應 IV 估計：提取全鏈有效 IV 中位數作為缺失合約的自適應基準
                valid_ivs = [
                    c["iv"]
                    for c in option_chain
                    if c["iv"] is not None and c["iv"] > 0.01
                ]
                adaptive_iv = float(statistics.median(valid_ivs)) if valid_ivs else 0.30
                for c in option_chain:
                    if c["iv"] is None or c["iv"] <= 0.01:
                        c["iv"] = adaptive_iv

                # 過濾深度價外雜訊合約 (|delta| < 0.02)
                option_chain = _filter_noise_contracts(
                    option_chain, spot_price, r=RISK_FREE_RATE, q=0.013
                )
                if not option_chain:
                    logger.warning(
                        "All option chain contracts filtered as noise, using fallbacks."
                    )
                    return {"status": "success", "data": fallback}

                # 盤前 Yahoo OI 尚未就緒時僅剩極少數履約價，不足以構成有效剖面
                gex_by_strike: dict[float, float] = {}
                for c in option_chain:
                    gamma = _calculate_gamma(
                        spot_price,
                        c["strike"],
                        c["t"],
                        RISK_FREE_RATE,
                        c["iv"],
                        q=0.013,
                    )
                    signed_gex = (
                        c["oi"] * 100.0 * gamma * spot_price * spot_price
                        if c["is_call"]
                        else -c["oi"] * 100.0 * gamma * spot_price * spot_price
                    )
                    gex_by_strike[c["strike"]] = (
                        gex_by_strike.get(c["strike"], 0.0) + signed_gex
                    )
                if not is_valid_gex_profile(gex_by_strike, spot_price):
                    logger.warning(
                        f"SPY 大盤 GEX 剖面稀疏（現價±25%內僅 "
                        f"{_near_strike_count(gex_by_strike, spot_price)} 個有效履約價，"
                        "OI 尚未就緒），改用 fallback。"
                    )
                    return {"status": "success", "data": fallback}

                # Calculate Put Wall
                put_wall = spot_price - 5.0
                put_oi_by_strike: dict[float, int] = {}
                for c in option_chain:
                    if not c["is_call"] and c["oi"] > 0:
                        put_oi_by_strike[c["strike"]] = (
                            put_oi_by_strike.get(c["strike"], 0) + c["oi"]
                        )
                if put_oi_by_strike:
                    put_wall = max(put_oi_by_strike, key=lambda k: put_oi_by_strike[k])

                # Calculate Gamma Flip
                gamma_flip = find_gamma_flip(
                    spot_price, option_chain, r=RISK_FREE_RATE, q=0.013
                )

                payload: dict[str, Any] = {
                    "spy_spot": round(spot_price, 2),
                    "gamma_flip": round(gamma_flip, 2),
                    "put_wall": round(put_wall, 2),
                }
                if gamma_flip <= 0.0:
                    payload["is_fallback"] = True
                return {"status": "success", "data": payload}
            except Exception as e:
                logger.warning(
                    f"GEX scrape failed with exception: {e}, using fallbacks."
                )
                return {"status": "success", "data": fallback}
            finally:
                try:
                    await browser.close()
                except Exception as close_err:
                    logger.warning(f"GEX browser close failed: {close_err}")
    except Exception as e:
        # Playwright 啟動／關閉失敗（例如 Chromium 版本與套件不符）也不得讓路由拋出 500
        logger.warning(f"GEX scrape failed with exception: {e}, using fallbacks.")
        return {"status": "success", "data": fallback}


@router.get("/api/v1/scrape/macro/core_metrics")
async def scrape_core_macro_metrics() -> dict[str, Any]:
    # 抓不到的欄位一律回 None (未知)，不以 sahm 0.35、fear_greed 48 之類的常數
    # 冒充真實值——core 端會把它們寫進 KV 並據以放行 Covered Call、判定市況。
    # 整批失敗時附 is_fallback=True，供 core 端整批視為未知。
    fallback: dict[str, Any] = {
        "rrp": None,
        "rrp_change_30d": None,
        "fed_balance": None,
        "uer": None,
        "sahm_rule": None,
        "sahm_rule_date": None,
        "fear_greed": None,
        "is_fallback": True,
    }

    async def fetch_fred_csv(series_id: str, client: httpx.AsyncClient) -> float | None:
        data = await _fetch_fred_series(series_id, client)
        return data[0][1] if data else None

    async def fetch_cnn_fgi() -> float | None:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Referer": "https://edition.cnn.com/",
            "Origin": "https://edition.cnn.com",
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(url, headers=headers)
                if res.status_code == 200:
                    data = res.json()
                    return float(data["fear_and_greed"]["score"])
        except Exception as e:
            logger.warning(f"CNN Fear & Greed 抓取失敗：{e}")
        return None

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            rrp_data, walcl, unrate, sahm_data, fgi = await asyncio.gather(
                _fetch_fred_series("RRPONTSYD", client),
                fetch_fred_csv("WALCL", client),
                fetch_fred_csv("UNRATE", client),
                _fetch_fred_series("SAHMREALTIME", client),
                fetch_cnn_fgi(),
            )

        # 薩姆規則為月頻序列：同時回傳最新觀測值與其所屬月份 (YYYY-MM)
        sahm = sahm_data[0][1] if sahm_data else None
        sahm_date = sahm_data[0][0][:7] if sahm_data else None
        rrp = rrp_data[0][1] if rrp_data else None
        rrp_change: float | None = None
        if rrp_data and len(rrp_data) > 30:
            # RRPONTSYD is daily, so index 30 is roughly 30 days ago
            past_rrp = rrp_data[30][1]
            if past_rrp > 0 and rrp is not None:
                rrp_change = round(((rrp - past_rrp) / past_rrp) * 100.0, 1)

        values = (rrp, walcl, unrate, sahm, fgi)
        return {
            "status": "success",
            "data": {
                "rrp": round(rrp, 1) if rrp is not None else None,
                "rrp_change_30d": rrp_change,
                "fed_balance": round(walcl / 1000000.0, 2)
                if walcl is not None
                else None,
                "uer": round(unrate, 1) if unrate is not None else None,
                "sahm_rule": round(sahm, 2) if sahm is not None else None,
                "sahm_rule_date": sahm_date,
                "fear_greed": round(fgi, 1) if fgi is not None else None,
                "is_fallback": all(v is None for v in values),
            },
        }
    except Exception as e:
        logger.warning(
            f"Macro core metrics scrape failed with exception: {e}, using fallbacks."
        )
        return {"status": "success", "data": fallback}


@router.get("/api/v1/scrape/macro/liquidity")
async def scrape_liquidity() -> dict[str, Any]:
    # 同 core_metrics：抓不到就是未知 (None + is_fallback)，不以 TED 0.15 冒充
    # ——core 端的流動性危機三值邏輯會把它當成「已知未達警戒」。
    #
    # TED = 3M AA 金融商業本票 (DCPF3M，無擔保銀行融資成本，LIBOR 停用後最接近
    # 原 TED 定義的代理) − 3M T-Bill (DTB3)，取兩序列共同的最新日期。過去用
    # SOFR90DAYAVG：有擔保回購利率且為「過去 90 天」平均，與前瞻的 DTB3 口徑
    # 不同，降息/升息循環中會出現 −0.35 這種無意義的負值。
    fallback: dict[str, Any] = {
        "ted_spread": None,
        "cp_fin_3m": None,
        "dtb3": None,
        "high_yield_spread": None,
        "is_fallback": True,
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            cp_series, tbill_series, hy_series = await asyncio.gather(
                _fetch_fred_series("DCPF3M", client),
                _fetch_fred_series("DTB3", client),
                _fetch_fred_series("BAMLH0A0HYM2", client),
            )

        common = _latest_common_observation(cp_series, tbill_series)
        if common is None:
            logger.warning(
                f"流動性指標缺少共同最新日期，改用 fallback"
                f"（DCPF3M 筆數={len(cp_series)}，DTB3 筆數={len(tbill_series)}）"
            )
            return {"status": "success", "data": fallback}

        obs_date, cp_fin_3m, dtb3 = common
        hy_spread = hy_series[0][1] if hy_series else None

        return {
            "status": "success",
            "data": {
                "ted_spread": round(cp_fin_3m - dtb3, 4),
                "cp_fin_3m": round(cp_fin_3m, 4),
                "dtb3": round(dtb3, 4),
                "ted_as_of": obs_date,
                "high_yield_spread": round(hy_spread, 4)
                if hy_spread is not None
                else None,
                "is_fallback": False,
            },
        }
    except Exception as e:
        logger.warning(
            f"Macro liquidity scrape failed with exception: {e}, using fallbacks."
        )
        return {"status": "success", "data": fallback}


@router.get("/api/v1/scrape/macro/fedwatch")
async def scrape_fedwatch() -> dict[str, Any]:
    import calendar
    import asyncio
    from datetime import date
    import yfinance as yf

    fallback: dict[str, Any] = {
        "probability": 0.50,
        "meeting_date": "",
        "current_target": "",
        "prob_maintain": 50.0,
        "prob_hike": 0.0,
        "prob_cut": 50.0,
        "prob_hike_25": 0.0,
        "prob_hike_50": 0.0,
        "prob_cut_25": 0.0,
        "prob_cut_50": 0.0,
        "ladder_saturated": False,
        "decision": "maintain",
        "source": "fallback",
    }

    def _fetch_and_calculate_zq_futures() -> dict[str, Any]:
        """從 CBOT 30 天期聯邦基金期貨 (ZQ) 報價即時計算 CME FedWatch 利率定價機率。"""
        # 決議日 = 兩日會議的第二天。來源：federalreserve.gov/monetarypolicy/fomccalendars.htm
        # （2026-10 查核）。2028 年目前僅公布 1 月；之後的日期待 Fed 公布再補，
        # 切勿自行推估（錯一週就會錨錯期貨合約月份）。
        fomc_schedule: list[date] = [
            # 2026
            date(2026, 1, 28),
            date(2026, 3, 18),
            date(2026, 4, 29),
            date(2026, 6, 17),
            date(2026, 7, 29),
            date(2026, 9, 16),
            date(2026, 10, 28),
            date(2026, 12, 9),
            # 2027
            date(2027, 1, 27),
            date(2027, 3, 17),
            date(2027, 4, 28),
            date(2027, 6, 9),
            date(2027, 7, 28),
            date(2027, 9, 15),
            date(2027, 10, 27),
            date(2027, 12, 8),
            # 2028
            date(2028, 1, 26),
        ]
        month_codes: dict[int, str] = {
            1: "F",
            2: "G",
            3: "H",
            4: "J",
            5: "K",
            6: "M",
            7: "N",
            8: "Q",
            9: "U",
            10: "V",
            11: "X",
            12: "Z",
        }

        today = _fedwatch_today()
        future_meetings = [m for m in fomc_schedule if m >= today]
        if not future_meetings:
            # 日程表已過期：寧可整段失敗轉備援，也不要錨到錯誤的會議月份。
            raise ValueError("FOMC schedule exhausted; update fomc_schedule")
        next_meeting = min(future_meetings)
        meeting_months = {(m.year, m.month) for m in fomc_schedule}

        def _zq_symbol(year: int, month: int) -> str:
            return f"ZQ{month_codes[month]}{str(year)[-2:]}.CBT"

        def _latest_close(symbol: str) -> tuple[float, date] | None:
            # Yahoo 對 CME/CBOT 期貨的 range=5d 回傳 0 根 K 棒（2026-12-30 實測），
            # 因此一律抓 1mo 取最後收盤；區間變長後須擋掉過舊的最後一根。
            try:
                hist_df = yf.Ticker(symbol).history(period="1mo")
                if hist_df.empty:
                    return None
                closes = hist_df["Close"].dropna()
                if closes.empty:
                    return None
                bar_date: date = closes.index[-1].date()
                bar_age_days = (today - bar_date).days
                if bar_age_days > _FEDWATCH_MAX_BAR_AGE_DAYS:
                    logger.warning(
                        f"FedWatch {symbol} last bar is {bar_age_days} days old; "
                        "treated as missing"
                    )
                    return None
                return float(closes.iloc[-1]), bar_date
            except Exception:
                return None

        ticker_symbol = _zq_symbol(next_meeting.year, next_meeting.month)

        prior_month = 12 if next_meeting.month == 1 else next_meeting.month - 1
        prior_year = (
            next_meeting.year - 1 if next_meeting.month == 1 else next_meeting.year
        )
        post_month = 1 if next_meeting.month == 12 else next_meeting.month + 1
        post_year = (
            next_meeting.year + 1 if next_meeting.month == 12 else next_meeting.year
        )

        # 不以 `ZQ=F` 頂替：它是近月連續合約，未必是本次會議月，算出的機率是錯的。
        meeting_leg = _latest_close(ticker_symbol)
        if meeting_leg is None:
            raise ValueError(f"Unable to fetch futures data for {ticker_symbol}")
        latest_price, meeting_bar_date = meeting_leg

        def _adjacent_close(year: int, month: int) -> float | None:
            symbol = _zq_symbol(year, month)
            leg = _latest_close(symbol)
            if leg is None:
                return None
            price, bar_date = leg
            # 兩腳必須是同一時點的價格，否則價差反映的是時間差而非利率預期。
            # 例外：合約月早於本月者已到期，最後一根即最終結算價，日期本來就較舊。
            if (year, month) >= (today.year, today.month):
                first, last = sorted((bar_date, meeting_bar_date))
                if _weekdays_between(first, last) > _FEDWATCH_MAX_LEG_GAP_BUSDAYS:
                    raise ValueError(
                        f"ZQ legs out of sync: {ticker_symbol} {meeting_bar_date} "
                        f"vs {symbol} {bar_date}"
                    )
            return price

        # 會前利率 r1 的預設錨 = NY Fed 實際 EFFR（相鄰合約可用時會被覆蓋）；
        # 目標區間同樣取自 NY Fed，抓不到就留空，不以國庫券推算。
        effr_info = _fetch_effr()
        effr: float | None = None
        r1: float | None = None
        current_target = ""
        if effr_info is not None:
            effr, low_t, high_t = effr_info
            r1 = effr
            current_target = f"{low_t:.2f}%-{high_t:.2f}%"

        _, days_in_month = calendar.monthrange(next_meeting.year, next_meeting.month)
        d_prior = next_meeting.day
        d_post = max(1, days_in_month - d_prior)
        implied_avg = 100.0 - latest_price

        # CME 錨定法：
        # (a) 前一個月沒有會議 → 前月合約均價即進入會議月時的利率 R_start，
        #     再以會議月均價反推會後利率 R_end。
        # (b) 前一個月本身有會議（其均價混合了會前/會後利率，不能當 R_start）
        #     且下一個月沒有會議 → 次月合約均價即 R_end，反推 R_start。
        # 例：2026-10-28 會議的前月 9 月有 9/16 會議，必須走 (b)。
        prior_price: float | None = None
        post_price: float | None = None
        if (prior_year, prior_month) not in meeting_months:
            prior_price = _adjacent_close(prior_year, prior_month)
        elif (post_year, post_month) not in meeting_months:
            post_price = _adjacent_close(post_year, post_month)

        if post_price is not None:
            r2 = 100.0 - post_price
            r1 = (days_in_month * implied_avg - d_post * r2) / d_prior
        else:
            if prior_price is not None:
                r1 = 100.0 - prior_price
            if r1 is None:
                # 相鄰合約與 EFFR 皆缺：寧可整段失敗轉備援，也不用常數猜 r1。
                raise ValueError(
                    "No r1 anchor: adjacent ZQ contracts and EFFR unavailable"
                )
            # 以會議月均價依天數權重反推會後利率 R2
            r2 = (days_in_month * implied_avg - d_prior * r1) / d_post
        delta_r = r2 - r1

        # 階梯內插：把隱含變動幅度（以 25bp 為一階）拆解成「已完全定價的整數階」
        # 與「下一階的部分機率」。舊版單一步階 clamp 只要 |delta_r| 跨過一整碼
        # 就會把維持機率硬壓成失真的 0.0（例如市場真實分佈是 20% 維持 / 50% 降1碼 /
        # 30% 降2碼，加權平均仍會超過一整碼，但維持機率明明不是 0%）。
        anchor_gap_bp: float | None = None
        if effr is not None and abs(r1 - effr) > 0.10:
            anchor_gap_bp = round((r1 - effr) * 100.0, 1)
            logger.warning(
                f"FedWatch r1 from ZQ contracts ({r1:.3f}) deviates from EFFR "
                f"({effr:.3f}) by {anchor_gap_bp}bp"
            )

        steps = abs(delta_r) / 0.25
        floor_steps = int(steps)
        frac_pct = round((steps - floor_steps) * 100.0, 1)

        prob_hike_25 = 0.0
        prob_hike_50 = 0.0
        prob_cut_25 = 0.0
        prob_cut_50 = 0.0
        ladder_saturated = floor_steps >= 1

        if delta_r >= 0.0:
            prob_cut = 0.0
            if floor_steps == 0:
                prob_hike = frac_pct
                prob_hike_25 = prob_hike
            elif floor_steps == 1:
                prob_hike = 100.0
                prob_hike_50 = frac_pct
                prob_hike_25 = round(100.0 - frac_pct, 1)
            else:
                # 隱含變動已超過 2 整碼（極端罕見情境），機率質量全數併入「2碼+」桶
                prob_hike = 100.0
                prob_hike_50 = 100.0
            prob_maintain = round(100.0 - prob_hike, 1)
        else:
            prob_hike = 0.0
            if floor_steps == 0:
                prob_cut = frac_pct
                prob_cut_25 = prob_cut
            elif floor_steps == 1:
                prob_cut = 100.0
                prob_cut_50 = frac_pct
                prob_cut_25 = round(100.0 - frac_pct, 1)
            else:
                prob_cut = 100.0
                prob_cut_50 = 100.0
            prob_maintain = round(100.0 - prob_cut, 1)

        # 分類與宏觀緊縮純量計算
        if prob_hike >= 50.0 or (
            prob_hike >= 30.0 and prob_hike > prob_cut and prob_hike > prob_maintain
        ):
            decision = "hike"
            prob = round(min(0.95, (50.0 + prob_hike / 2.0) / 100.0), 4)
        elif prob_cut >= 50.0 or (
            prob_cut >= 30.0 and prob_cut > prob_hike and prob_cut > prob_maintain
        ):
            decision = "cut"
            prob = round(max(0.05, (50.0 - prob_cut / 2.0) / 100.0), 4)
        elif prob_maintain >= 50.0:
            decision = "maintain"
            prob = round(
                max(0.05, min(0.95, (50.0 + (prob_hike - prob_cut) / 2.0) / 100.0)),
                4,
            )
        else:
            decision = "split"
            prob = round(
                max(0.05, min(0.95, (50.0 + (prob_hike - prob_cut) / 2.0) / 100.0)),
                4,
            )

        result: dict[str, Any] = {
            "probability": prob,
            "meeting_date": next_meeting.strftime("%m/%d"),
            "current_target": current_target,
            "prob_maintain": round(prob_maintain, 1),
            "prob_hike": round(prob_hike, 1),
            "prob_cut": round(prob_cut, 1),
            "prob_hike_25": round(prob_hike_25, 1),
            "prob_hike_50": round(prob_hike_50, 1),
            "prob_cut_25": round(prob_cut_25, 1),
            "prob_cut_50": round(prob_cut_50, 1),
            "ladder_saturated": ladder_saturated,
            "decision": decision,
            "futures_price": latest_price,
            "effr": effr,
            "source": "CME 30-Day Fed Funds Futures (ZQ)",
        }
        if anchor_gap_bp is not None:
            result["anchor_gap_bp"] = anchor_gap_bp
        return result

    # 1. Primary: CBOT 30-Day Fed Funds Futures (ZQ) 即時階梯算式；失敗則用靜態備援
    try:
        zq_data = await asyncio.to_thread(_fetch_and_calculate_zq_futures)
        return {
            "status": "success",
            "data": zq_data,
        }
    except Exception as e:
        logger.warning(
            f"Primary CBOT ZQ Fed Funds Futures calc failed with exception: {e}, using static fallbacks."
        )
        return {"status": "success", "data": fallback}


@router.get("/api/v1/scrape/options/{symbol}/gex")
async def scrape_symbol_gex(
    symbol: str,
    r: Optional[float] = None,
    q: Optional[float] = None,
) -> dict[str, Any]:
    """即時抓取單一標的 GEX(每次請求各自啟動一顆短命 browser)。
    實際抓取/計算邏輯已抽至 gex_scraper.scrape_symbol_gex_core，供本端點與
    背景排程 (scheduler.py) 共用。"""
    from gex_scraper import FALLBACK_GEX

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-setuid-sandbox"]
            )
            try:
                kwargs: dict[str, Any] = {}
                if r is not None:
                    kwargs["risk_free_rate"] = r
                if q is not None:
                    kwargs["dividend_yield"] = q
                data = await scrape_symbol_gex_core(symbol, browser, **kwargs)
                return {"status": "success", "data": data}
            finally:
                await browser.close()
    except Exception as e:
        logger.warning(f"[{symbol}] Playwright GEX scrape failed: {e}, using fallback.")
        return {"status": "success", "data": dict(FALLBACK_GEX)}
