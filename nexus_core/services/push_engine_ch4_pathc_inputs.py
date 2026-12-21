"""通道 4 路徑 C（財報後 PEAD 零股）市場輸入載入層。

每一項來源各自容錯；缺值一律為 None（絕不補 0、讀取失敗不視為空），失敗原因記在 data_gaps。
資料庫僅唯讀（`get_read_connection`，執行於 `asyncio.to_thread`，finally 關閉連線，參數化 SQL）；
外部資料只走既有 `services.market_data_service`／`market_analysis.price_volume_alert`。
本模組不寫入任何資料、不傳送任何訊息，且永不拋出例外。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional

import pandas as pd

import market_time
from database.connection import get_read_connection
from market_analysis import price_volume_alert
from market_analysis.push_engine.channel4_catalyst_rebound import (
    CH4_PATH_C_MAX_DAYS_SINCE_T0,
)
from market_analysis.uoa_telemetry import is_uoa_direction_flipped
from services import market_data_service
from services.push_engine_ch1_inputs import Ch1MarketSnapshot

logger = logging.getLogger(__name__)

_ORB_SLOTS: tuple[time, ...] = (time(9, 30), time(9, 45), time(10, 0), time(10, 15))
_MAX_T0_LOOKAHEAD_DAYS: int = 10
_MAX_COUNT_DAYS: int = 400


class _Skip(Exception):
    """內部旗標：略過該行情抓取（非錯誤）。"""


@dataclass(frozen=True)
class PathCMarketData:
    """路徑 C 評估所需的市場輸入；None 表示缺值（一律否決）。"""

    days_since_t0: Optional[int]
    t0_gap_pct: Optional[float]
    double_beat: Optional[bool]
    guidance_raised: Optional[bool]
    iv_crush_pct: Optional[float]
    ivr: Optional[float]
    orb60_high: Optional[float]
    t0_body_mid: Optional[float]
    rvol_15m: Optional[float]
    has_new_uoa: Optional[bool]
    new_uoa_min_dte: Optional[int]
    ex_weekly_call_wall: Optional[float]
    data_gaps: tuple[str, ...]
    t0: Optional[date] = None


@dataclass(frozen=True)
class _SurpriseRow:
    fiscal_period: str
    session: str
    announced_on: str
    eps_surprise_pct: Optional[float]
    revenue_surprise_pct: Optional[float]


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _next_trading_day(day: date) -> Optional[date]:
    cursor = day
    for _ in range(_MAX_T0_LOOKAHEAD_DAYS):
        cursor += timedelta(days=1)
        if market_time.is_nyse_trading_day(cursor):
            return cursor
    return None


def _prev_trading_day(day: date) -> Optional[date]:
    cursor = day
    for _ in range(_MAX_T0_LOOKAHEAD_DAYS):
        cursor -= timedelta(days=1)
        if market_time.is_nyse_trading_day(cursor):
            return cursor
    return None


def resolve_t0(announced_on: str, session: str) -> Optional[date]:
    """BMO 取公告日、AMC 取公告日之後的下一個 NYSE 交易日；UNKNOWN 或無法解析為 None。"""
    try:
        announced = date.fromisoformat(announced_on[:10])
    except (TypeError, ValueError):
        return None
    if session == "BMO":
        return announced if market_time.is_nyse_trading_day(announced) else None
    if session == "AMC":
        return _next_trading_day(announced)
    return None


def trading_days_since(t0: date, today: date) -> Optional[int]:
    """T0 < d <= today 的 NYSE 交易日數（T0 當日為 0）；T0 在未來回傳 None。"""
    if t0 > today:
        return None
    if (today - t0).days > _MAX_COUNT_DAYS:
        return None
    count = 0
    cursor = t0
    while cursor < today:
        cursor += timedelta(days=1)
        if market_time.is_nyse_trading_day(cursor):
            count += 1
    return count


def _read_surprise(symbol: str) -> Optional[_SurpriseRow]:
    conn = get_read_connection()
    try:
        row = conn.execute(
            "SELECT fiscal_period, session, announced_on, eps_surprise_pct, "
            "revenue_surprise_pct FROM earnings_surprise "
            "WHERE symbol = ? AND status = 'PROCESSED' AND announced_on IS NOT NULL "
            "ORDER BY announced_on DESC LIMIT 1",
            (symbol,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return _SurpriseRow(
        fiscal_period=str(row[0]),
        session=str(row[1]),
        announced_on=str(row[2]),
        eps_surprise_pct=_finite(row[3]),
        revenue_surprise_pct=_finite(row[4]),
    )


def _read_guidance_tone(symbol: str, fiscal_period: str) -> Optional[float]:
    conn = get_read_connection()
    try:
        row = conn.execute(
            "SELECT tone_delta_score FROM guidance_extraction "
            "WHERE symbol = ? AND fiscal_period = ?",
            (symbol, fiscal_period),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return _finite(row[0])


def _read_iv_pair(symbol: str, t0: date) -> tuple[Optional[float], Optional[float]]:
    iso = t0.isoformat()
    conn = get_read_connection()
    try:
        pre = conn.execute(
            "SELECT iv FROM historical_iv WHERE symbol = ? AND date < ? "
            "ORDER BY date DESC LIMIT 1",
            (symbol, iso),
        ).fetchone()
        now = conn.execute(
            "SELECT iv FROM historical_iv WHERE symbol = ? AND date >= ? "
            "ORDER BY date DESC LIMIT 1",
            (symbol, iso),
        ).fetchone()
    finally:
        conn.close()
    return (
        _positive(pre[0]) if pre is not None else None,
        _positive(now[0]) if now is not None else None,
    )


def compute_iv_crush_pct(
    iv_pre: Optional[float], iv_now: Optional[float]
) -> Optional[float]:
    """(iv_pre - iv_now) / iv_pre * 100；任一值缺失或非正有限值回傳 None。"""
    pre = _positive(iv_pre)
    cur = _positive(iv_now)
    if pre is None or cur is None:
        return None
    return (pre - cur) / pre * 100.0


def _row_on(df: pd.DataFrame, day: date) -> Optional[pd.Series]:
    for ts, row in df.iterrows():
        if isinstance(ts, pd.Timestamp) and ts.date() == day:
            return row
    return None


def compute_gap_and_body(
    df_daily: pd.DataFrame, t0: date, days_since_t0: Optional[int]
) -> tuple[Optional[float], Optional[float]]:
    """T0 跳空幅度（%）與 T0 實體中點（僅 days_since_t0 >= 1）；缺資料為 None。"""
    if df_daily is None or df_daily.empty:
        return None, None
    prev_day = _prev_trading_day(t0)
    if prev_day is None:
        return None, None
    row_t0 = _row_on(df_daily, t0)
    row_prev = _row_on(df_daily, prev_day)
    if row_t0 is None or row_prev is None:
        return None, None
    open_t0 = _positive(row_t0.get("Open"))
    close_t0 = _positive(row_t0.get("Close"))
    close_prev = _positive(row_prev.get("Close"))
    gap: Optional[float] = None
    if open_t0 is not None and close_prev is not None:
        gap = (open_t0 - close_prev) / close_prev * 100.0
    body: Optional[float] = None
    if (
        days_since_t0 is not None
        and days_since_t0 >= 1
        and open_t0 is not None
        and close_t0 is not None
    ):
        body = (open_t0 + close_t0) / 2.0
    return gap, body


def compute_orb60_high(df_15m: pd.DataFrame, today: date) -> Optional[float]:
    """今日 09:30／09:45／10:00／10:15 四根 15m K 棒最高價之最大值；缺任何一根為 None。"""
    if df_15m is None or df_15m.empty:
        return None
    highs: list[float] = []
    for slot in _ORB_SLOTS:
        found: Optional[float] = None
        for ts, row in df_15m.iterrows():
            if (
                isinstance(ts, pd.Timestamp)
                and ts.date() == today
                and ts.time() == slot
            ):
                found = _positive(row.get("High"))
                break
        if found is None:
            return None
        highs.append(found)
    return max(highs)


def parse_new_uoa(raw_uoa: Any, today: date) -> tuple[Optional[bool], Optional[int]]:
    """由 `uoa_{SYM}` 快取萃取新 CALL BTO 異常流：(是否存在, 最小 DTE)；無法解析為 (None, None)。

    鍵集合與 runner 的 `_extract_sto_candidates` 同構：僅計入已辨識清單內的 dict 項目；無 dict 項目且頂層有 `strike` 時以整份 dict 為單筆候選；僅此處另要求 CALL＋BTO＋可解析且未過期的 expiry。
    """
    items: Optional[list[Any]] = None
    if isinstance(raw_uoa, list):
        items = raw_uoa
    elif isinstance(raw_uoa, dict):
        collected: list[Any] = []
        recognized = False
        for key in (
            "physical_cap_strikes",
            "sto_strikes",
            "sto_physical_cap_strikes",
            "uoa",
            "uoa_list",
        ):
            val = raw_uoa.get(key)
            if isinstance(val, list):
                recognized = True
                collected.extend(item for item in val if isinstance(item, dict))
        if collected:
            items = collected
        elif "strike" in raw_uoa:
            items = [raw_uoa]
        elif recognized:
            items = collected
    if items is None:
        return None, None
    dtes: list[int] = []
    for entry in items:
        if not isinstance(entry, dict) or is_uoa_direction_flipped(entry):
            continue
        opt_type = str(entry.get("type") or entry.get("opt_type") or "").strip().upper()
        action = str(entry.get("action") or "").upper()
        if opt_type != "CALL" or "BTO" not in action:
            continue
        expiry = entry.get("expiry")
        if not isinstance(expiry, str):
            continue
        try:
            exp_date = date.fromisoformat(expiry[:10])
        except ValueError:
            continue
        dte = (exp_date - today).days
        if dte < 0:
            continue
        dtes.append(dte)
    if not dtes:
        return False, None
    return True, min(dtes)


async def load_path_c_market_data(
    symbol: str,
    snap: Ch1MarketSnapshot,
    now_et: datetime,
    raw_uoa: Any,
) -> PathCMarketData:
    """載入路徑 C 輸入；各子項獨立容錯，失敗為 None 並記錄資料缺口，永不拋出。"""
    sym = symbol.upper()
    today = now_et.date()
    gaps: list[str] = []

    t0: Optional[date] = None
    days_since: Optional[int] = None
    double_beat: Optional[bool] = None
    guidance_raised: Optional[bool] = None

    try:
        surprise = await asyncio.to_thread(_read_surprise, sym)
    except Exception as exc:
        logger.warning(f"[Ch4PathC] {sym} 財報預期差讀取失敗: {exc}")
        surprise = None
        gaps.append("財報預期差讀取失敗")
    else:
        if surprise is None:
            gaps.append("無已處理的財報預期差資料")

    if surprise is not None:
        try:
            t0 = resolve_t0(surprise.announced_on, surprise.session)
            if t0 is None:
                gaps.append("財報 T0 無法判定（盤前盤後時段未知）")
            else:
                days_since = trading_days_since(t0, today)
                if days_since is None:
                    gaps.append("財報 T0 天數無效")
        except Exception as exc:
            logger.warning(f"[Ch4PathC] {sym} T0 計算失敗: {exc}")
            t0, days_since = None, None
            gaps.append("財報 T0 計算失敗")
        eps = surprise.eps_surprise_pct
        rev = surprise.revenue_surprise_pct
        double_beat = bool(eps is not None and eps > 0 and rev is not None and rev > 0)
        try:
            tone = await asyncio.to_thread(
                _read_guidance_tone, sym, surprise.fiscal_period
            )
        except Exception as exc:
            logger.warning(f"[Ch4PathC] {sym} 指引讀取失敗: {exc}")
            tone = None
            gaps.append("財報指引讀取失敗")
        else:
            if tone is None:
                gaps.append("無同期財報指引資料")
        if tone is not None:
            guidance_raised = tone > 0

    # T0 未知或已逾期時路徑 C 必定否決，略過日線、15 分 K 與 RVOL 三個外部抓取
    stale = days_since is None or days_since > CH4_PATH_C_MAX_DAYS_SINCE_T0
    if stale:
        gaps.append("財報 T0 未知或已逾 T+3，略過行情抓取")

    gap_pct: Optional[float] = None
    body_mid: Optional[float] = None
    if not stale and t0 is not None and days_since is not None:
        try:
            df_daily = await market_data_service.get_history_df(
                sym, period="1mo", interval="1d"
            )
            gap_pct, body_mid = compute_gap_and_body(df_daily, t0, days_since)
            if gap_pct is None:
                gaps.append("T0 跳空幅度無法計算")
        except Exception as exc:
            logger.warning(f"[Ch4PathC] {sym} 日線讀取失敗: {exc}")
            gap_pct, body_mid = None, None
            gaps.append("日線讀取失敗")

    orb: Optional[float] = None
    try:
        if stale:
            raise _Skip
        df_15m = await market_data_service.get_history_df(
            sym, period="5d", interval="15m"
        )
        orb = compute_orb60_high(df_15m, today)
        if orb is None:
            gaps.append("開盤 60 分鐘高點資料不足")
    except _Skip:
        orb = None
    except Exception as exc:
        logger.warning(f"[Ch4PathC] {sym} 15m 讀取失敗: {exc}")
        orb = None
        gaps.append("15 分 K 讀取失敗")

    iv_crush: Optional[float] = None
    if t0 is not None:
        try:
            iv_pre, iv_now = await asyncio.to_thread(_read_iv_pair, sym, t0)
            iv_crush = compute_iv_crush_pct(iv_pre, iv_now)
            if iv_crush is None:
                gaps.append("IV 崩落資料不足")
        except Exception as exc:
            logger.warning(f"[Ch4PathC] {sym} 歷史 IV 讀取失敗: {exc}")
            iv_crush = None
            gaps.append("歷史 IV 讀取失敗")

    rvol: Optional[float] = None
    try:
        if stale:
            raise _Skip
        bar = await price_volume_alert.get_confirmed_15m_bar(sym)
        if bar is not None and bar.bar_time.date() == today:
            base = _positive(bar.tod_avg_volume)
            vol = _finite(bar.volume)
            if base is not None and vol is not None and vol >= 0:
                rvol = vol / base
        if rvol is None:
            gaps.append("15 分 RVOL 資料不足")
    except _Skip:
        rvol = None
    except Exception as exc:
        logger.warning(f"[Ch4PathC] {sym} RVOL 計算失敗: {exc}")
        rvol = None
        gaps.append("15 分 RVOL 計算失敗")

    has_uoa: Optional[bool] = None
    uoa_dte: Optional[int] = None
    try:
        has_uoa, uoa_dte = parse_new_uoa(raw_uoa, today)
    except Exception as exc:
        logger.warning(f"[Ch4PathC] {sym} UOA 解析失敗: {exc}")
        has_uoa, uoa_dte = None, None
    if has_uoa is None:
        gaps.append("新 UOA 快取缺失或無法解析")

    ex_wall: Optional[float] = None
    pin = snap.pin
    if pin is not None:
        ex_wall = _positive(pin.ex_weekly_call_wall)
    if ex_wall is None:
        gaps.append("剔除週選後月線 CallWall 缺失")

    return PathCMarketData(
        days_since_t0=days_since,
        t0_gap_pct=gap_pct,
        double_beat=double_beat,
        guidance_raised=guidance_raised,
        iv_crush_pct=iv_crush,
        ivr=None,
        orb60_high=orb,
        t0_body_mid=body_mid,
        rvol_15m=rvol,
        has_new_uoa=has_uoa,
        new_uoa_min_dte=uoa_dte,
        ex_weekly_call_wall=ex_wall,
        data_gaps=tuple(gaps),
        t0=t0,
    )
