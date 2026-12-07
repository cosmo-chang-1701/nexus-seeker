"""CH1 市場快照轉接層：把各資料來源組成原始輸入，並解析 edge 的 pin_noise。

每一項來源個別容錯；缺值一律為 None（絕不補 0），失敗原因記在 data_gaps。
外部資料只走既有服務函式；本模組自身沒有寫入語句。Skew 百分位僅在呼叫端傳
`include_skew=True` 時抓取，此時 `SentimentEngine.calculate_skew` 即時計算成功會寫入
一筆 Skew 歷史樣本。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import market_time
from database import push_engine_state as push_state
from database.cache import get_kv_cache
from database.calendar_cache import get_cached_earnings
from database.wall_break import get_latest_wall_anchor_before, get_wall_break_event
from market_analysis import atr_utils, index_microstructure, vwap_utils
from market_analysis.gex_pin_structure import (
    SUPPORT_FAILURE_MAX_DIST_PCT,
    support_failure_line,
)
from market_analysis.option_expiry_calendar import monthly_opex_date
from market_analysis.push_engine.clock import to_et
from market_analysis.push_engine.common import MomentumSnapshot, momentum_from_matrix
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.sentiment import max_pain as max_pain_module
from market_analysis.sentiment_engine import SentimentEngine
from market_analysis.squeeze_entry import timeframes
from services import market_data_service

logger = logging.getLogger(__name__)

_PIN_SCHEMA = 1
_MONTHLY_MIN_DAYS = 2
_PREV_WALL_MAX_SESSIONS = 3
_RETEST_PRIOR_SESSIONS = 2
_SESSION_LOOKBACK_DAYS = 10
_WALL_EPSILON = 1e-6
_FUTURE_TS_TOLERANCE_SECONDS = 60.0


@dataclass(frozen=True)
class EdgePinNoise:
    as_of_utc: Optional[datetime]
    as_of_et_date: Optional[date]
    complete: Optional[bool]
    call_wall: Optional[float]
    weekly_expiries: tuple[date, ...]
    monthly_expiry: Optional[date]
    weekly_oi_share: Optional[float]
    weekly_gex_share: Optional[float]
    ex_weekly_call_wall: Optional[float]


@dataclass(frozen=True)
class Ch1MarketSnapshot:
    symbol: str
    now_et: datetime
    spot: Optional[float]
    atr_15m: Optional[float]
    atr_1d: Optional[float]
    call_wall: Optional[float]
    put_wall: Optional[float]
    gex_profile: dict[float, float]
    net_gex: Optional[float]
    gex_age_minutes: Optional[float]
    gex_is_stale: bool
    stock_gamma_flip: Optional[float]
    structure_invalidation: Optional[float]
    prev_call_wall: Optional[float]  # 慢牛 creep：最近一個與目前不同的 CallWall
    retest_old_wall: Optional[float]  # 回踩：放量突破事件的舊牆
    volume_breakout: bool
    momentum: MomentumSnapshot
    max_pain: Optional[float]
    max_pain_degraded: bool
    earnings_date: Optional[date]
    pin_payload_present: bool
    pin: Optional[EdgePinNoise]
    monthly_target: Optional[date]
    data_gaps: tuple[str, ...]
    skew_percentile: Optional[float] = None  # 降級／無效一律 None
    skew_percentile_source: Optional[str] = None
    session_vwap: Optional[float] = None
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    sto_cap_records_ok: bool = True


# ── 基本轉換 ──────────────────────────────────────────────────────────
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


def _iso_date(value: Any) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _aware_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


# ── pin_noise ─────────────────────────────────────────────────────────
def parse_edge_pin_noise(raw: Any) -> Optional[EdgePinNoise]:
    """解析 edge pin_noise；非 dict 或 schema 不符回 None，壞欄位各自為 None。"""
    if not isinstance(raw, dict):
        return None
    schema = raw.get("schema")
    if isinstance(schema, bool) or schema != _PIN_SCHEMA:
        return None

    complete_raw = raw.get("complete")
    complete = complete_raw if isinstance(complete_raw, bool) else None

    expiries: tuple[date, ...] = ()
    raw_expiries = raw.get("weekly_expiries")
    parsed = (
        [_iso_date(item) for item in raw_expiries]
        if isinstance(raw_expiries, list)
        else [None]
    )
    valid = tuple(item for item in parsed if item is not None)
    if len(valid) == len(parsed):
        expiries = valid
    else:
        complete = False

    return EdgePinNoise(
        as_of_utc=_aware_utc(raw.get("as_of_utc")),
        as_of_et_date=_iso_date(raw.get("as_of_et_date")),
        complete=complete,
        call_wall=_positive(raw.get("call_wall")),
        weekly_expiries=expiries,
        monthly_expiry=_iso_date(raw.get("monthly_expiry")),
        weekly_oi_share=_finite(raw.get("weekly_oi_share")),
        weekly_gex_share=_finite(raw.get("weekly_gex_share")),
        ex_weekly_call_wall=_positive(raw.get("ex_weekly_call_wall")),
    )


def next_monthly_target(today_et: date) -> Optional[date]:
    """第一個距今超過 2 天的月選到期日（本月、下月）；例外時回 None。"""
    try:
        year, month = today_et.year, today_et.month
        following = (year + 1, 1) if month == 12 else (year, month + 1)
        for y, m in ((year, month), following):
            target = monthly_opex_date(y, m)
            if (target - today_et).days > _MONTHLY_MIN_DAYS:
                return target
    except Exception as e:
        logger.warning(f"月選到期日計算失敗: {e}")
    return None


# ── GEX ───────────────────────────────────────────────────────────────
def _clean_profile(raw: Any) -> dict[float, float]:
    if not isinstance(raw, dict):
        return {}
    profile: dict[float, float] = {}
    for key, value in raw.items():
        strike, gex = _finite(key), _finite(value)
        if strike is not None and gex is not None:
            profile[strike] = gex
    return profile


async def _gex_age_minutes(symbol: str, data: dict[str, Any]) -> Optional[float]:
    if data.get("_is_stale_cache"):
        data_ts = _positive(data.get("_data_ts"))
    else:
        envelope = await asyncio.to_thread(
            get_kv_cache, f"gex_metrics_{symbol.upper()}"
        )
        data_ts = (
            _positive(envelope.get("data_timestamp"))
            if isinstance(envelope, dict)
            else None
        )
    if data_ts is None:
        return None
    age_seconds = datetime.now(timezone.utc).timestamp() - data_ts
    # 明顯落在未來的時間戳不可信，不得當成完全新鮮
    if age_seconds < -_FUTURE_TS_TOLERANCE_SECONDS:
        return None
    return max(0.0, age_seconds / 60.0)


def _structure_invalidation(
    profile: dict[float, float], spot: float, atr_15m: Optional[float]
) -> Optional[float]:
    supports = [
        strike
        for strike, gex in profile.items()
        if gex > 0
        and strike < spot
        and (spot - strike) / spot * 100.0 < SUPPORT_FAILURE_MAX_DIST_PCT
    ]
    return support_failure_line(max(supports), atr_15m) if supports else None


# ── 牆的歷史 ──────────────────────────────────────────────────────────
def _prev_call_wall(symbol: str, today: date, call_wall: float) -> Optional[float]:
    """3 個交易日內最近一筆有效且與目前不同的 CallWall。"""
    cursor = today.isoformat()
    while True:
        anchor = get_latest_wall_anchor_before(symbol, cursor)
        if anchor is None:
            return None
        trade_date = str(anchor["trade_date"])
        if trade_date >= cursor:
            return None
        sessions = market_time.count_nyse_sessions_after(
            date.fromisoformat(trade_date), today
        )
        if sessions > _PREV_WALL_MAX_SESSIONS:
            return None
        wall = _positive(anchor.get("call_wall"))
        if wall is not None and abs(wall - call_wall) >= _WALL_EPSILON:
            return wall
        cursor = trade_date


def _retest_dates(today: date) -> list[date]:
    dates = [today]
    for back in range(1, _SESSION_LOOKBACK_DAYS + 1):
        if len(dates) > _RETEST_PRIOR_SESSIONS:
            break
        day = today - timedelta(days=back)
        if market_time.is_nyse_trading_day(day):
            dates.append(day)
    return dates


def _retest_old_wall(symbol: str, today: date, call_wall: float) -> Optional[float]:
    """近期放量突破事件中、低於目前 CallWall 的舊牆（由新到舊）。"""
    for day in _retest_dates(today):
        event = get_wall_break_event(
            symbol, day.isoformat(), "BREAKOUT", "CLOSE_BEYOND"
        )
        if event is None or event.get("t1_verdict") == "FAKE":
            continue
        if not (
            event.get("verdict") == "CANDIDATE"
            or event.get("t1_verdict") == "CONFIRMED"
        ):
            continue
        old_wall = _positive(event.get("old_wall"))
        if old_wall is not None and old_wall < call_wall - _WALL_EPSILON:
            return old_wall
    return None


# ── 組裝 ──────────────────────────────────────────────────────────────
async def load_ch1_market_snapshot(
    symbol: str, now_et: datetime, *, include_skew: bool = False
) -> Ch1MarketSnapshot:
    symbol = symbol.upper()
    today = to_et(now_et).date()
    gaps: list[str] = []

    def _failed(label: str, error: Exception) -> None:
        logger.warning(f"[{symbol}] CH1 {label}讀取失敗: {error}")
        gaps.append(f"{label}讀取失敗")

    spot: Optional[float] = None
    try:
        quote = await market_data_service.get_quote(symbol)
        spot = _positive(quote.get("c")) if quote else None
        if spot is None:
            gaps.append("報價缺失")
    except Exception as e:
        _failed("報價", e)

    atr_15m: Optional[float] = None
    try:
        atr_15m = _positive(await atr_utils.fetch_atr_15m(symbol))
        if atr_15m is None:
            gaps.append("ATR15 缺失")
    except Exception as e:
        _failed("ATR15", e)

    symbol_gex: dict[str, Any] = {}
    call_wall: Optional[float] = None
    put_wall: Optional[float] = None
    net_gex: Optional[float] = None
    profile: dict[float, float] = {}
    gex_is_stale = False
    try:
        raw_gex = await index_microstructure.fetch_symbol_gex_metrics(symbol)
        symbol_gex = raw_gex if isinstance(raw_gex, dict) else {}
        gex_is_stale = bool(symbol_gex.get("_is_stale_cache"))
        call_wall = _positive(symbol_gex.get("call_wall"))
        put_wall = _positive(symbol_gex.get("put_wall"))
        profile = _clean_profile(symbol_gex.get("gex_profile"))
        # 抓取全失敗時回傳的佔位資料 net_gex 為 0.0；沒有 profile 即視為未知
        net_gex = _finite(symbol_gex.get("net_gex")) if profile else None
        if not profile or call_wall is None or put_wall is None or net_gex is None:
            gaps.append("GEX 資料不完整")
    except Exception as e:
        _failed("GEX", e)

    gex_age: Optional[float] = None
    if symbol_gex:
        try:
            gex_age = await _gex_age_minutes(symbol, symbol_gex)
        except Exception as e:
            _failed("GEX 資料時間", e)
    if gex_age is None:
        gaps.append("GEX 資料時間未知")

    flip: Optional[float] = None
    invalidation: Optional[float] = None
    if spot is not None and profile:
        try:
            flip = _positive(
                index_microstructure.estimate_symbol_gamma_flip(profile, spot)
            )
        except Exception as e:
            _failed("Gamma Flip", e)
        try:
            invalidation = _structure_invalidation(profile, spot, atr_15m)
        except Exception as e:
            _failed("結構失效線", e)
    if flip is None:
        gaps.append("Gamma Flip 缺失")
    if invalidation is None:
        gaps.append("結構失效線缺失")

    prev_wall: Optional[float] = None
    retest_wall: Optional[float] = None
    if call_wall is not None:
        try:
            prev_wall = await asyncio.to_thread(
                _prev_call_wall, symbol, today, call_wall
            )
            if prev_wall is None:
                gaps.append("前次 CallWall 無可用紀錄")
        except Exception as e:
            _failed("前次 CallWall ", e)
        try:
            retest_wall = await asyncio.to_thread(
                _retest_old_wall, symbol, today, call_wall
            )
        except Exception as e:
            _failed("放量突破事件", e)

    momentum = MomentumSnapshot()
    try:
        matrix, _ = await timeframes.fetch_psq_matrix(symbol)
        momentum = momentum_from_matrix(matrix)
        if None in (momentum.w, momentum.d3, momentum.d, momentum.m65):
            gaps.append("動能資料不完整")
    except Exception as e:
        _failed("動能", e)

    max_pain: Optional[float] = None
    max_pain_degraded = True
    try:
        result = await max_pain_module.get_unified_max_pain(symbol)
        max_pain = _positive(result.get("max_pain"))
        max_pain_degraded = bool(result.get("is_degraded")) or bool(
            result.get("is_stale")
        )
        if max_pain is None:
            gaps.append("Max Pain 缺失")
    except Exception as e:
        max_pain, max_pain_degraded = None, True
        _failed("Max Pain ", e)

    earnings_date: Optional[date] = None
    try:
        row = await asyncio.to_thread(get_cached_earnings, symbol)
        earnings_date = _iso_date(row.get("earnings_date")) if row else None
        if earnings_date is None:
            gaps.append("財報日未知")
    except Exception as e:
        _failed("財報日", e)

    skew_percentile: Optional[float] = None
    skew_percentile_source: Optional[str] = None
    if include_skew:
        try:
            skew = await SentimentEngine.calculate_skew(symbol)
            if skew and not skew.get("is_fallback"):
                value = _finite(skew.get("skew_percentile"))
                if value is not None and 0.0 <= value <= 100.0:
                    skew_percentile = value
                    raw_source = skew.get("skew_percentile_source")
                    if raw_source is not None:
                        normalized = str(raw_source).strip()
                        skew_percentile_source = normalized or None
            if skew_percentile is None:
                gaps.append("Skew 百分位缺失")
        except Exception as e:
            _failed("Skew 百分位", e)

    pin_raw = symbol_gex.get("pin_noise")
    pin_present = pin_raw is not None
    pin: Optional[EdgePinNoise] = None
    try:
        pin = parse_edge_pin_noise(pin_raw)
    except Exception as e:
        _failed("pin_noise ", e)
    if pin is None:
        gaps.append("pin_noise 無法解析" if pin_present else "pin_noise 缺失")

    monthly_target = next_monthly_target(today)
    if monthly_target is None:
        gaps.append("月選到期日未知")

    session_vwap: Optional[float] = None
    try:
        session_vwap = _positive(
            await vwap_utils.fetch_session_vwap(symbol, force_refresh=False)
        )
        if session_vwap is None:
            gaps.append("Session VWAP 缺失")
    except Exception as e:
        _failed("Session VWAP ", e)

    sto_cap_records: tuple[StoCapRecord, ...] = ()
    sto_cap_records_ok = True
    try:
        sto_cap_records = tuple(
            await asyncio.to_thread(
                push_state.get_active_sto_caps, push_state.MODE_DRY_RUN, symbol
            )
        )
    except Exception as e:
        sto_cap_records_ok = False
        _failed("STO 封頂狀態", e)

    return Ch1MarketSnapshot(
        symbol=symbol,
        now_et=now_et,
        spot=spot,
        atr_15m=atr_15m,
        atr_1d=None,
        call_wall=call_wall,
        put_wall=put_wall,
        gex_profile=profile,
        net_gex=net_gex,
        gex_age_minutes=gex_age,
        gex_is_stale=gex_is_stale,
        stock_gamma_flip=flip,
        structure_invalidation=invalidation,
        prev_call_wall=prev_wall,
        retest_old_wall=retest_wall,
        volume_breakout=retest_wall is not None,
        momentum=momentum,
        max_pain=max_pain,
        max_pain_degraded=max_pain_degraded,
        earnings_date=earnings_date,
        pin_payload_present=pin_present,
        pin=pin,
        monthly_target=monthly_target,
        data_gaps=tuple(gaps),
        skew_percentile=skew_percentile,
        skew_percentile_source=skew_percentile_source,
        session_vwap=session_vwap,
        sto_cap_records=sto_cap_records,
        sto_cap_records_ok=sto_cap_records_ok,
    )
