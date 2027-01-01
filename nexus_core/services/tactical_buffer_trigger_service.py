"""戰術緩衝的宏觀觸發條件（唯讀）。

任一成立即觸發：美國 10 年期公債殖利率 ≥ 5.0%、FedWatch 升息機率 ≥ 75%、
下一個美股交易日（或今日尚未發布）有美國 Tier-1 總經事件。缺值、過期或讀取
失敗的項目不算成立，並列入 `unknown`。本模組不寫入任何資料。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import market_time
from database.cache import get_kv_cache_fresh
from database.calendar_cache import get_macro_month_status, read_macro_events_between
from market_analysis.push_engine.silence_gate import classify_macro_tier
from services.calendar_service import calendar_service

logger = logging.getLogger(__name__)

# 單位：百分點
US10Y_TRIGGER_PCT = 5.0
PROB_HIKE_TRIGGER_PCT = 75.0

_US10Y_KEY = "macro_us10y"
_US_COUNTRIES = frozenset({"", "US"})
# 下一個交易日最多往後找的日曆天數
_NEXT_SESSION_LOOKAHEAD_DAYS = 10

_UNKNOWN_US10Y = "US10Y"
_UNKNOWN_FEDWATCH = "FedWatch 升息機率"
_UNKNOWN_CALENDAR = "總經日曆"


@dataclass(frozen=True)
class TacticalTrigger:
    """`reasons` 為成立的條件、`unknown` 為無法判定的項目。

    `tier1_event` 是即將發布的 Tier-1 事件名稱（沒有或未知為 None）。
    """

    active: bool
    reasons: tuple[str, ...]
    unknown: tuple[str, ...]
    tier1_event: Optional[str] = None


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _read_us10y() -> Optional[float]:
    """新鮮的 US10Y（百分點）；缺值或過期回 None。"""
    from market_analysis.trading_orchestration import (
        MACRO_US10Y_CACHE_MAX_AGE_SECONDS,
        normalize_us10y_pct,
    )

    return normalize_us10y_pct(
        get_kv_cache_fresh(_US10Y_KEY, MACRO_US10Y_CACHE_MAX_AGE_SECONDS)
    )


def _read_prob_hike() -> Optional[float]:
    """非過期、非備援的升息機率（0–100）；否則 None。"""
    prob, is_fallback, details, is_stale = calendar_service.get_latest_fedwatch_info()
    if prob is None or is_fallback or is_stale:
        return None
    value = _finite(details.get("prob_hike"))
    return value if value is not None and 0.0 <= value <= 100.0 else None


def _next_trading_day(today: date) -> date:
    for offset in range(1, _NEXT_SESSION_LOOKAHEAD_DAYS + 1):
        day = today + timedelta(days=offset)
        if market_time.is_nyse_trading_day(day):
            return day
    raise ValueError("找不到下一個交易日")


def _read_tier1_event(now: datetime) -> tuple[Optional[str], bool]:
    """回傳（尚未發布的美國 Tier-1 事件名稱，日曆是否完整可判定）。"""
    today = now.astimezone(market_time.ny_tz).date()
    end = _next_trading_day(today)
    months = {today.strftime("%Y-%m"), end.strftime("%Y-%m")}
    known = all(get_macro_month_status(key) is not None for key in months)
    for row in read_macro_events_between(today.isoformat(), end.isoformat()):
        if str(row.get("country") or "").strip().upper() not in _US_COUNTRIES:
            continue
        name = str(row.get("event") or "")
        if classify_macro_tier(name) != 1:
            continue
        try:
            when = datetime.fromisoformat(
                str(row.get("event_time")).replace("Z", "+00:00")
            )
        except ValueError:
            known = False
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when > now:
            return name, known
    return None, known


async def load_tactical_trigger(now: datetime) -> TacticalTrigger:
    """讀取三項觸發條件；`now` 須帶時區。除 `CancelledError` 外不拋例外。"""
    reasons: list[str] = []
    unknown: list[str] = []

    try:
        us10y = await asyncio.to_thread(_read_us10y)
    except Exception as e:
        logger.warning("[TacticalBuffer] US10Y 讀取失敗: %s", type(e).__name__)
        us10y = None
    if us10y is None:
        unknown.append(_UNKNOWN_US10Y)
    elif us10y >= US10Y_TRIGGER_PCT:
        reasons.append(f"US10Y {us10y:.2f}% ≥ {US10Y_TRIGGER_PCT:.1f}%")

    try:
        prob_hike = await asyncio.to_thread(_read_prob_hike)
    except Exception as e:
        logger.warning("[TacticalBuffer] FedWatch 讀取失敗: %s", type(e).__name__)
        prob_hike = None
    if prob_hike is None:
        unknown.append(_UNKNOWN_FEDWATCH)
    elif prob_hike >= PROB_HIKE_TRIGGER_PCT:
        reasons.append(
            f"FedWatch 升息機率 {prob_hike:.0f}% ≥ {PROB_HIKE_TRIGGER_PCT:.0f}%"
        )

    event: Optional[str] = None
    try:
        if now.utcoffset() is None:
            raise ValueError("now 缺時區")
        event, known = await asyncio.to_thread(_read_tier1_event, now)
    except Exception as e:
        logger.warning("[TacticalBuffer] 總經日曆讀取失敗: %s", type(e).__name__)
        known = False
    if event is not None:
        reasons.append(f"Tier-1 總經事件將發布：{event}")
    elif not known:
        unknown.append(_UNKNOWN_CALENDAR)

    return TacticalTrigger(bool(reasons), tuple(reasons), tuple(unknown), event)
