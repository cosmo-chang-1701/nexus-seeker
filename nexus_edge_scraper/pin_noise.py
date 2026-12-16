"""
pin_noise.py

週選即期合約 (DTE ≤ 2) 對現行 CallWall 的「釘住雜訊」量測：週一至週五盤中抓
「最近到期日至下一個月線 OpEx」的期權鏈，計算即期合約佔該牆履約價 Call OI 與
Call GEX 的比例，以及剔除即期合約後的真實 CallWall。沒有即期合約的日子仍產出
剔除週選後的 CallWall（ex_weekly_ready），占比維持 null、complete=false。

edge 主機 CPU 吃緊，額外抓取嚴格節流（每檔 20 分鐘一次、CallWall 異動時即時
重抓、每輪最多 4 檔且提前結束未抓鏈時退還額度、到期日最多 6 個、每次 refresh
共用一個 yf.Ticker，以不帶參數的 option_chain() 一次取得到期日清單與最近到
期日期權鏈並複用，其餘到期日各打一次 HTTP 請求）。任何抓取／解析失敗一律標記
complete=false，缺值不以 0 代替。
"""

from typing import Any, Mapping, Optional, Sequence
import asyncio
import logging
import math
import random
import statistics
import time
from datetime import date, datetime, timedelta, timezone

import yfinance as yf

import database
from gex_scraper import (
    RISK_FREE_RATE,
    _calculate_gamma,
    _filter_noise_contracts,
    _finite_number,
    today_et,
)

logger = logging.getLogger(__name__)

PIN_NOISE_MIN_INTERVAL_SECONDS = 1200
PIN_NOISE_MAX_SYMBOLS_PER_ROUND = 4
PIN_NOISE_MAX_EXPIRIES = 6
WEEKLY_MAX_DTE = 2

_PIN_NOISE_WEEKDAYS = (0, 1, 2, 3, 4)  # 週一至週五
_STRIKE_TOLERANCE = 1e-6

_last_attempt_ts: dict[str, float] = {}
_last_call_wall: dict[str, float] = {}
_round_count = 0
_non_priority_used = 0
_pending_non_priority = 0


def reset_round_budget(pending_non_priority: int = 0) -> None:
    """每輪輪詢開頭歸零本輪的抓取檔數，並記錄待處理的非優先標的數以保留額度。"""
    global _round_count, _non_priority_used, _pending_non_priority
    _round_count = 0
    _non_priority_used = 0
    _pending_non_priority = max(0, pending_non_priority)


def release_non_priority_slot() -> None:
    """標記一檔非優先標的已結束本輪資格判定（或失敗未觸發），釋放保留名額。"""
    global _pending_non_priority
    _pending_non_priority = max(0, _pending_non_priority - 1)


def _refund_round_budget(*, is_priority: bool = False) -> None:
    """提前結束未抓多到期日期權鏈時，安全退還本輪額度（下限為 0）。"""
    global _round_count, _non_priority_used
    _round_count = max(0, _round_count - 1)
    if not is_priority:
        _non_priority_used = max(0, _non_priority_used - 1)


def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def is_monthly_expiry(expiry: date, listed: Sequence[date]) -> bool:
    """第三個週五；若該週五未掛牌（假日），則其前一天。"""
    friday = third_friday(expiry.year, expiry.month)
    if expiry == friday:
        return True
    return expiry == friday - timedelta(days=1) and friday not in listed


def select_expiries(
    expiries: Sequence[str], today: date
) -> tuple[list[str], list[str], Optional[str]]:
    """回傳 (range, weekly, monthly)。找不到月線時 range 為空。
    無法解析的到期日字串拋出 ValueError（不得靜默略過）。"""
    listed = sorted({date.fromisoformat(e) for e in expiries})
    upcoming = [e for e in listed if (e - today).days >= 0]
    weekly = [e.isoformat() for e in upcoming if (e - today).days <= WEEKLY_MAX_DTE]
    monthly = next(
        (
            e
            for e in upcoming
            if (e - today).days > WEEKLY_MAX_DTE and is_monthly_expiry(e, listed)
        ),
        None,
    )
    if monthly is None:
        return [], weekly, None
    in_range = [e.isoformat() for e in upcoming if e <= monthly]
    return in_range, weekly, monthly.isoformat()


def _base_payload(
    *,
    spot: float,
    call_wall: float,
    weekly: Sequence[str],
    monthly: Optional[str],
    today: date,
    as_of_utc: str,
) -> dict[str, Any]:
    return {
        "schema": 1,
        "as_of_utc": as_of_utc,
        "as_of_et_date": today.isoformat(),
        "spot": _finite_number(spot),
        "call_wall": _finite_number(call_wall),
        "weekly_expiries": list(weekly),
        "weekly_dte": [(date.fromisoformat(e) - today).days for e in weekly],
        "monthly_expiry": monthly,
        "expiries_used": [],
        "complete": False,
        "weekly_call_oi": None,
        "total_call_oi": None,
        "weekly_call_gex": None,
        "total_call_gex": None,
        "weekly_oi_share": None,
        "weekly_gex_share": None,
        "ex_weekly_call_wall": None,
        "ex_weekly_ready": False,
    }


def _call_contracts(
    chain: Optional[Mapping[str, Any]], spot: float, dte: int
) -> Optional[list[dict[str, Any]]]:
    """單一到期日的有效 Call 合約。鏈缺漏、格式錯誤或沒有任何正 OI（OI 未就緒）
    時回傳 None，由呼叫端標記不完整。"""
    if not isinstance(chain, Mapping):
        return None
    rows = chain.get("calls")
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        return None

    ivs: list[Optional[float]] = []
    for row in rows:
        iv = _finite_number(row.get("impliedVolatility"))
        ivs.append(iv if iv is not None and iv > 0.01 else None)
    valid_ivs = [iv for iv in ivs if iv is not None]
    fallback_iv = float(statistics.median(valid_ivs)) if valid_ivs else 0.30

    t = max(dte, 2) / 365.0
    contracts: list[dict[str, Any]] = []
    for row, row_iv in zip(rows, ivs):
        strike = _finite_number(row.get("strike"))
        oi = _finite_number(row.get("openInterest"))
        if strike is None or strike <= 0 or oi is None or oi <= 0:
            continue
        contracts.append(
            {
                "strike": strike,
                "oi": oi,
                "iv": row_iv if row_iv is not None else fallback_iv,
                "t": t,
                "is_call": True,
            }
        )
    if not contracts:
        return None
    return _filter_noise_contracts(contracts, spot)


def compute_pin_noise(
    *,
    spot: float,
    call_wall: float,
    chains: Mapping[str, Optional[Mapping[str, Any]]],
    expiries_in_range: Sequence[str],
    weekly: Sequence[str],
    monthly: Optional[str],
    today: date,
    as_of_utc: str,
) -> dict[str, Any]:
    """依各到期日期權鏈計算 pin_noise payload（純函式）。

    ex_weekly_ready 表示範圍內每個到期日都解析成功；complete 另外要求存在即期
    合約，沒有即期合約時占比與合計一律維持 None。"""
    payload = _base_payload(
        spot=spot,
        call_wall=call_wall,
        weekly=weekly,
        monthly=monthly,
        today=today,
        as_of_utc=as_of_utc,
    )
    if (
        payload["spot"] is None
        or payload["spot"] <= 0
        or payload["call_wall"] is None
        or payload["call_wall"] <= 0
        or monthly is None
        or not expiries_in_range
        or len(expiries_in_range) > PIN_NOISE_MAX_EXPIRIES
    ):
        return payload

    parsed: dict[str, list[dict[str, Any]]] = {}
    for expiry in expiries_in_range:
        try:
            dte = (date.fromisoformat(expiry) - today).days
            contracts = _call_contracts(chains.get(expiry), spot, dte)
        except Exception as e:
            logger.warning(f"pin_noise 解析 {expiry} 期權鏈失敗: {e}")
            contracts = None
        if contracts is not None:
            parsed[expiry] = contracts
    payload["expiries_used"] = list(parsed)
    if len(parsed) != len(expiries_in_range):
        return payload

    weekly_oi = total_oi = weekly_gex = total_gex = 0.0
    ex_weekly: dict[float, float] = {}
    for expiry, contracts in parsed.items():
        is_weekly = expiry in weekly
        for c in contracts:
            strike = c["strike"]
            gamma = _calculate_gamma(
                spot, strike, c["t"], RISK_FREE_RATE, c["iv"], q=0.0
            )
            gex = c["oi"] * 100 * gamma * spot**2
            if not math.isfinite(gex):
                return payload
            if abs(strike - call_wall) <= _STRIKE_TOLERANCE:
                total_oi += c["oi"]
                total_gex += gex
                if is_weekly:
                    weekly_oi += c["oi"]
                    weekly_gex += gex
            if not is_weekly:
                ex_weekly[strike] = ex_weekly.get(strike, 0.0) + gex

    candidates = [
        (strike, gex)
        for strike, gex in ex_weekly.items()
        if strike > spot and not math.isclose(strike, spot, abs_tol=1e-4) and gex > 0
    ]
    payload.update(
        ex_weekly_ready=True,
        ex_weekly_call_wall=(
            max(candidates, key=lambda it: (it[1], -it[0]))[0] if candidates else None
        ),
    )
    if not weekly:
        return payload  # 沒有即期合約：占比無從量測，complete 維持 False
    payload.update(
        complete=True,
        weekly_call_oi=weekly_oi,
        total_call_oi=total_oi,
        weekly_call_gex=weekly_gex,
        total_call_gex=total_gex,
        weekly_oi_share=weekly_oi / total_oi if total_oi > 0 else None,
        weekly_gex_share=weekly_gex / total_gex if total_gex > 0 else None,
    )
    return payload


def _df_to_records(df: Any) -> list[dict[str, Any]]:
    """將 yfinance DataFrame 轉為 dict list，並將 lastTradeDate 轉成字串。"""
    if df is None:
        return []
    copied = df.copy()
    columns = getattr(copied, "columns", None)
    if columns is not None and "lastTradeDate" in columns:
        copied["lastTradeDate"] = copied["lastTradeDate"].astype(str)
    records: list[dict[str, Any]] = copied.to_dict(orient="records")
    return records


async def _fetch_initial(
    symbol: str,
) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
    """建立本次 refresh 專用的 Ticker，以一次 option_chain() HTTP 請求同時取得
    到期日清單與最近到期日的完整 calls/puts。"""

    def _fetch() -> tuple[Any, list[str], Optional[dict[str, Any]]]:
        ticker = yf.Ticker(symbol)
        chain = ticker.option_chain()
        expiries = list(ticker.options)
        if not expiries or chain is None:
            return ticker, expiries, None
        calls_df = getattr(chain, "calls", None)
        puts_df = getattr(chain, "puts", None)
        if calls_df is None:
            return ticker, expiries, None
        nearest: dict[str, Any] = {
            "expiry": expiries[0],
            "calls": _df_to_records(calls_df),
            "puts": _df_to_records(puts_df),
        }
        return ticker, expiries, nearest

    return await asyncio.to_thread(_fetch)


async def _fetch_chain(ticker: Any, expiry: str) -> Optional[dict[str, Any]]:
    """在同一個 Ticker 上抓單一到期日。Ticker 已快取到期日，故只有一次請求；
    每次新建 Ticker（如 yf_api.fetch_option_chain_dict）會多打一次不帶日期的請求。"""

    def _fetch() -> Optional[dict[str, Any]]:
        calls = ticker.option_chain(expiry).calls
        if calls is None:
            return None
        return {"calls": calls.to_dict(orient="records")}

    return await asyncio.to_thread(_fetch)


async def maybe_refresh_pin_noise(
    symbol: str,
    spot: float,
    call_wall: float,
    *,
    now_et: Optional[datetime] = None,
    out_nearest_chain: Optional[dict[str, Any]] = None,
    is_priority: bool = False,
) -> Optional[dict[str, Any]]:
    """節流後抓取並儲存單一標的的 pin_noise。不符合執行條件時回傳 None。
    若傳入 out_nearest_chain，抓到最近到期日期權鏈時會就地填入供呼叫端複用。"""
    global _round_count, _non_priority_used
    # 延遲匯入：scheduler 於模組層匯入本模組，避免循環匯入。
    from scheduler import _is_us_market_hours

    non_priority_consumed = False
    try:
        today = now_et.date() if now_et is not None else today_et()
        if today.weekday() not in _PIN_NOISE_WEEKDAYS or not _is_us_market_hours():
            return None
        if not (math.isfinite(spot) and spot > 0):
            return None
        if not (math.isfinite(call_wall) and call_wall > 0):
            return None
        key = symbol.upper()
        mono = time.monotonic()
        last = _last_attempt_ts.get(key)
        prev_wall = _last_call_wall.get(key)
        wall_moved = (
            prev_wall is not None and abs(call_wall - prev_wall) > _STRIKE_TOLERANCE
        )
        if (
            last is not None
            and mono - last < PIN_NOISE_MIN_INTERVAL_SECONDS
            and not wall_moved
        ):
            return None
        if not is_priority:
            release_non_priority_slot()
            non_priority_consumed = True
        reserved = (
            min(
                _pending_non_priority,
                max(0, PIN_NOISE_MAX_SYMBOLS_PER_ROUND - 1 - _non_priority_used),
            )
            if is_priority
            else 0
        )
        if _round_count >= PIN_NOISE_MAX_SYMBOLS_PER_ROUND - reserved:
            return None
        # 在任何 await 之前記錄，併發下額度不會超用；成敗皆計一次嘗試。
        _last_attempt_ts[key] = mono
        _last_call_wall[key] = call_wall
        _round_count += 1
        if not is_priority:
            _non_priority_used += 1
    finally:
        if not is_priority and not non_priority_consumed:
            release_non_priority_slot()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    weekly: list[str] = []
    monthly: Optional[str] = None
    try:
        ticker, expiries, nearest_chain = await _fetch_initial(symbol)
        if not expiries:
            raise ValueError("到期日清單為空")
        if nearest_chain is not None and out_nearest_chain is not None:
            out_nearest_chain.update(nearest_chain)
        in_range, weekly, monthly = select_expiries(expiries, today)
        if all(date.fromisoformat(e) < today for e in expiries):
            raise ValueError("到期日清單沒有未到期項目")
        chains: dict[str, Optional[Mapping[str, Any]]] = {}
        if len(in_range) <= PIN_NOISE_MAX_EXPIRIES:
            for index, expiry in enumerate(in_range):
                if nearest_chain is not None and expiry == expiries[0]:
                    chains[expiry] = nearest_chain
                    continue
                if index:
                    await asyncio.sleep(random.uniform(0.5, 1.5))
                chains[expiry] = await _fetch_chain(ticker, expiry)
                if chains[expiry] is None:
                    break  # 結果已不完整，不再多打請求
        # 沒有抓任何多到期日期權鏈（超過上限，或無即期合約且找不到月線）才退額度
        if len(in_range) > PIN_NOISE_MAX_EXPIRIES or not (in_range or weekly):
            _refund_round_budget(is_priority=is_priority)
        payload = compute_pin_noise(
            spot=spot,
            call_wall=call_wall,
            chains=chains,
            expiries_in_range=in_range,
            weekly=weekly,
            monthly=monthly,
            today=today,
            as_of_utc=stamp,
        )
    except Exception as e:
        logger.warning(f"[{symbol}] pin_noise 抓取失敗: {e}")
        payload = _base_payload(
            spot=spot,
            call_wall=call_wall,
            weekly=weekly,
            monthly=monthly,
            today=today,
            as_of_utc=stamp,
        )

    try:
        await asyncio.to_thread(database.save_pin_noise, symbol, payload)
    except Exception as e:
        logger.warning(f"[{symbol}] pin_noise 寫入失敗: {e}")
        payload["complete"] = False
        payload["ex_weekly_ready"] = False
    return payload
