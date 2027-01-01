import asyncio
import json
import logging
import math
from datetime import date, datetime, time, timedelta
from typing import List, Optional, Union, Tuple, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, field_validator
from database.calendar_cache import (
    get_cached_earnings,
    get_macro_events_between,
    get_macro_month_status,
    replace_macro_month_events,
    save_earnings_cache,
)
from services import market_data_service
from services.edge_auth import edge_client_kwargs
from services.market_data_service import BoundedCache


ny_tz = ZoneInfo("America/New_York")

logger = logging.getLogger(__name__)


# ==========================================
# Data Models
# ==========================================


class CalendarEvent(BaseModel):
    """Base model for all calendar events."""

    type: str
    tte_hours: float

    @property
    def is_imminent(self) -> bool:
        return 0 < self.tte_hours <= 24


class EconomicEvent(CalendarEvent):
    """Model for macro economic events (CPI, FOMC, etc)."""

    type: str = "ECONOMIC"
    event: str
    time: str  # ISO format string
    impact: str
    country: str = "US"
    consensus_value: Optional[str] = None
    fedwatch_probability: Optional[float] = None

    @field_validator("time")
    @classmethod
    def validate_time(cls, v: str) -> str:
        # Basic validation to ensure it's a parseable timestamp
        try:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"Invalid timestamp format: {v}")
        return v


class EarningsEvent(CalendarEvent):
    """Model for equity earnings events."""

    type: str = "EARNINGS"
    symbol: str
    date: str  # YYYY-MM-DD
    hour: Optional[str] = None  # bmo, amc, dmh
    is_released: bool = False

    @field_validator("date")
    @classmethod
    def validate_date(cls, v: str) -> str:
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"Invalid date format: {v}")
        return v

    @property
    def days_to_earnings(self) -> float:
        return round(self.tte_hours / 24.0, 2)


class EconomicEventList(list):
    """Subclass of list that allows tracking whether fallback data was used."""

    is_fallback: bool = False


# FedWatch 定價只屬於「下一次利率決議」本身：排除會議紀要、記者會等同名事件
# （過去以 LIKE '%FOMC%' 比對，會把機率寫進 10/07 FOMC Minutes 與之後所有會議），
# 並清除其他未來事件殘留的舊定價，避免 /calendar 讀到過期值。
_UPDATE_NEXT_DECISION_FEDWATCH_SQL = """
UPDATE economic_calendar_events
SET fedwatch_probability = CASE WHEN rowid IN (
        SELECT rowid FROM economic_calendar_events
        WHERE (event LIKE '%利率決策%' OR event LIKE '%Fed Interest Rate%' OR event LIKE '%Federal Funds Rate%' OR event LIKE '%Rate Decision%')
          AND event NOT LIKE '%記者會%' AND event NOT LIKE '%Press%'
          AND event NOT LIKE '%Minutes%' AND event NOT LIKE '%紀要%'
          AND event_time = (
              SELECT MIN(event_time) FROM economic_calendar_events
              WHERE (event LIKE '%利率決策%' OR event LIKE '%Fed Interest Rate%' OR event LIKE '%Federal Funds Rate%' OR event LIKE '%Rate Decision%')
                AND event NOT LIKE '%記者會%' AND event NOT LIKE '%Press%'
                AND event NOT LIKE '%Minutes%' AND event NOT LIKE '%紀要%'
                AND event_time >= date('now')
          )
    ) THEN ? ELSE NULL END
WHERE event_time >= date('now')
"""


_CLEAR_FUTURE_FEDWATCH_SQL = """
UPDATE economic_calendar_events
SET fedwatch_probability = NULL
WHERE event_time >= date('now')
"""


def _is_static_fedwatch_fallback(raw_details: Any) -> bool:
    """kv `macro_fedwatch_details` 是否為 edge 的靜態備援（寫死的 50/50，不是市場定價）。

    舊版把 `source="fallback"` 的回應當成功寫入，資料庫可能仍殘留這份假資料。
    """
    if not raw_details:
        return False
    try:
        data = (
            raw_details
            if isinstance(raw_details, dict)
            else json.loads(str(raw_details))
        )
        return str(data.get("source", "")) == "fallback"
    except Exception:
        return False


def _has_zq_breakdown(
    data: dict[str, Any], source: str, side: str, side_pct: float
) -> bool:
    """ZQ 定價是否附有與單邊機率 `prob_{side}` 吻合的 1碼／2碼+ 拆解（`side` 為 cut／hike）。"""
    if "ZQ" not in source or side_pct > 100.0:
        return False
    breakdown = float(data.get(f"prob_{side}_25") or 0.0) + float(
        data.get(f"prob_{side}_50") or 0.0
    )
    return abs(breakdown - side_pct) <= 0.2


class CalendarService:
    """
    Service for monitoring major economic events (CPI, FOMC) and equity earnings.
    Implements LRU Bounded Cache for 1GB RAM optimization and Pydantic for type safety.
    """

    def __init__(self) -> None:
        # LRU Bounded Cache with 500 entries
        self._economic_cache = BoundedCache(max_size=500)
        self._earnings_cache = BoundedCache(max_size=500)
        self._macro_cache_hours = 24
        self._earnings_cache_hours = 24
        self._cold_start_complete = False
        self._high_impact_keywords = [
            "CPI",
            "FOMC",
            "Fed Interest Rate",
            "Nonfarm Payrolls",
            "Employment Situation",
        ]

    def _is_timestamp_fresh(self, raw_ts: Optional[str], max_age_hours: int) -> bool:
        if not raw_ts:
            return False
        try:
            ts_str = raw_ts.replace(" ", "T")
            if (
                not ts_str.endswith("Z")
                and "+" not in ts_str
                and "-" not in ts_str[10:]
            ):
                # SQLite CURRENT_TIMESTAMP is UTC without timezone offset
                ts_str += "+00:00"
            checked_at = datetime.fromisoformat(ts_str)
        except ValueError:
            return False
        from datetime import timezone

        now_utc = datetime.now(timezone.utc)
        return checked_at >= now_utc - timedelta(hours=max_age_hours)

    def _iter_month_keys(self, start_date: date, end_date: date) -> list[str]:
        cursor = date(start_date.year, start_date.month, 1)
        month_keys: list[str] = []
        while cursor <= end_date:
            month_keys.append(cursor.strftime("%Y-%m"))
            if cursor.month == 12:
                cursor = date(cursor.year + 1, 1, 1)
            else:
                cursor = date(cursor.year, cursor.month + 1, 1)
        return month_keys

    def _month_bounds(self, month_key: str) -> tuple[str, str]:
        month_start = datetime.strptime(f"{month_key}-01", "%Y-%m-%d").date()
        if month_start.month == 12:
            next_month = date(month_start.year + 1, 1, 1)
        else:
            next_month = date(month_start.year, month_start.month + 1, 1)
        month_end = next_month - timedelta(days=1)
        return month_start.isoformat(), month_end.isoformat()

    def _extract_next_earnings_info(
        self, entries: list[dict[str, object]] | None
    ) -> tuple[Optional[date], Optional[str]]:
        if not entries:
            return None, None

        today = datetime.now(ny_tz).date()
        parsed_entries: list[tuple[date, Optional[str]]] = []
        for entry in entries:
            raw_date = entry.get("date")
            if not raw_date or not isinstance(raw_date, str):
                continue
            try:
                d = date.fromisoformat(raw_date)
                raw_hour = entry.get("hour")
                h_str = (
                    str(raw_hour).strip().lower()
                    if raw_hour and isinstance(raw_hour, str)
                    else None
                )
                parsed_entries.append((d, h_str))
            except ValueError:
                continue

        if not parsed_entries:
            return None, None

        for item_date, item_hour in parsed_entries:
            if item_date >= today:
                return item_date, item_hour
        return parsed_entries[-1]

    def _extract_next_earnings_date(
        self, entries: list[dict[str, object]] | None
    ) -> Optional[date]:
        d, _ = self._extract_next_earnings_info(entries)
        return d

    async def _ensure_macro_month_cached(
        self, month_key: str, force_fresh: bool = True, force_fetch: bool = False
    ) -> Tuple[bool, bool]:
        """
        Ensures macro month events are cached in SQLite.
        Returns a tuple: (success: bool, is_fallback: bool)
        - success: True if fetch succeeded or if existing cache was fresh.
        - is_fallback: True if fetch failed but we fell back to existing cache.
        """
        status = await asyncio.to_thread(get_macro_month_status, month_key)
        if status and not force_fetch:
            if not force_fresh or self._is_timestamp_fresh(
                status.get("checked_at"), self._macro_cache_hours
            ):
                return True, False

        import httpx
        import config

        try:
            year_str, month_str = month_key.split("-")
            year = int(year_str)
            month = int(month_str)
        except ValueError:
            return False, False

        tunnel_url = getattr(config, "TUNNEL_URL", "").rstrip("/")
        if not tunnel_url:
            logger.info(f"未配置 TUNNEL_URL，跳過宏觀日曆爬取 ({month_key})。")
            if status is not None:
                return False, True
            return False, False

        url = f"{tunnel_url}/api/v1/macro/calendar?year={year}&month={month}&high_impact_only=true"

        high_impact: list[dict[str, Any]] = []
        api_success = False
        empty_valid_response = False
        try:
            async with httpx.AsyncClient(
                timeout=30.0, **edge_client_kwargs()
            ) as client:
                res = await client.get(url)
                if res.status_code == 200:
                    events = res.json()
                    if isinstance(events, list):
                        if len(events) > 0:
                            utc_tz = ZoneInfo("UTC")

                            for ev in events:
                                date_val = ev.get("date", f"{year}-{month:02d}-01")
                                time_val = ev.get("time", "00:00")
                                event_name = ev.get("event_name", "Unknown Event")

                                try:
                                    # Parse as US Eastern Time
                                    dt_naive = datetime.strptime(
                                        f"{date_val} {time_val}", "%Y-%m-%d %H:%M"
                                    )
                                    dt_aware = dt_naive.replace(tzinfo=ny_tz)
                                    # Convert to UTC
                                    dt_utc = dt_aware.astimezone(utc_tz)
                                    iso_time = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                                except Exception as parse_e:
                                    logger.error(
                                        f"Failed to parse time {date_val} {time_val}: {parse_e}"
                                    )
                                    iso_time = f"{date_val}T{time_val}:00Z"

                                entry: dict[str, Any] = {
                                    "event": event_name,
                                    "time": iso_time,
                                    "impact": "high",
                                    "country": "US",
                                }
                                actual_val = ev.get("actual_value")
                                if actual_val is not None:
                                    entry["actual_value"] = actual_val
                                # 借用既有的 consensus_value 欄位存放 forecast，避免新增冗餘欄位
                                forecast_val = ev.get("forecast_value")
                                if forecast_val is not None:
                                    entry["consensus_value"] = str(forecast_val)
                                high_impact.append(entry)
                            api_success = True
                        else:
                            empty_valid_response = True
        except Exception as e:
            logger.error(f"Edge Scraper API request failed for macro calendar: {e}")

        # SWR: Only replace cache if scraper explicitly returned a valid non-empty list of events,
        # or if it returned an empty list for an unpopulated future month.
        if api_success and len(high_impact) > 0:
            await asyncio.to_thread(replace_macro_month_events, month_key, high_impact)
            return True, False

        if empty_valid_response:
            now_ny = datetime.now(ny_tz)
            is_future_month = (year, month) > (now_ny.year, now_ny.month)
            has_cached_events = (
                status is not None and int(status.get("event_count") or 0) > 0
            )
            if is_future_month and not has_cached_events:
                logger.info(
                    f"未來月份 {month_key} 總經日曆尚無排定事件（HTTP 200 []），記錄空快取。"
                )
                await asyncio.to_thread(replace_macro_month_events, month_key, [])
                return True, False

        # Fallback to existing SQLite cached events (if they exist)
        if status is not None:
            logger.warning(
                f"API request failed for macro calendar ({month_key}). Falling back to existing SQLite cache."
            )
            return False, True
        logger.warning(
            f"API request failed for macro calendar ({month_key}) and no SQLite cache exists."
        )
        return False, False

    async def prefetch_monthly_macro_cache(
        self,
        reference: Optional[datetime] = None,
        months_ahead: int = 0,
        force_fetch: bool = False,
    ) -> bool:
        """確保當月（及往後 months_ahead 個月）的總經日曆已快取。

        回傳值：所有月份皆成功取得（快取仍新鮮，或本次從 Edge Scraper 成功
        抓取並寫入）時回傳 True；任一月份抓取失敗（僅能沿用舊 SQLite 快取或
        完全無資料）時回傳 False。既有排程呼叫端忽略回傳值不受影響，供
        /force_macro_update 等手動刷新流程如實回報是否真的更新成功。
        """
        now = reference or datetime.now()
        target = date(now.year, now.month, 1)
        month_keys = [target.strftime("%Y-%m")]
        cursor = target
        for _ in range(months_ahead):
            if cursor.month == 12:
                cursor = date(cursor.year + 1, 1, 1)
            else:
                cursor = date(cursor.year, cursor.month + 1, 1)
            month_keys.append(cursor.strftime("%Y-%m"))

        if force_fetch:
            self._economic_cache.clear()

        results = await asyncio.gather(
            *(
                self._ensure_macro_month_cached(key, force_fetch=force_fetch)
                for key in month_keys
            )
        )
        return all(bool(r[0]) for r in results)

    async def get_high_impact_events(self, days: int = 7) -> List[EconomicEvent]:
        """
        Fetch high-impact economic events from Finnhub within a rolling window.
        """
        now = datetime.now()
        start_day = now.date()
        end_day = (now + timedelta(days=days)).date()
        start_date = start_day.strftime("%Y-%m-%d")
        end_date = end_day.strftime("%Y-%m-%d")

        cache_key = f"economic_{start_date}_{end_date}"
        if cache_key in self._economic_cache:
            return self._economic_cache[cache_key]  # type: ignore

        try:
            month_keys = self._iter_month_keys(start_day, end_day)

            tasks = []
            for key in month_keys:
                force_fresh = True
                if not self._cold_start_complete:
                    if await asyncio.to_thread(get_macro_month_status, key) is not None:
                        force_fresh = False
                tasks.append(
                    self._ensure_macro_month_cached(key, force_fresh=force_fresh)
                )

            if not self._cold_start_complete:
                self._cold_start_complete = True

            results = await asyncio.gather(*tasks)
            any_fallback = any(r[1] for r in results if r is not None)

            raw_events = await asyncio.to_thread(
                get_macro_events_between, start_date, end_date
            )

            high_impact = EconomicEventList()
            high_impact.is_fallback = any_fallback

            for event in raw_events:
                event_time_str = str(event.get("event_time", ""))
                if not event_time_str:
                    continue
                event_dt = datetime.fromisoformat(event_time_str.replace("Z", "+00:00"))
                now_aware = datetime.now(event_dt.tzinfo)
                tte_hours = (event_dt - now_aware).total_seconds() / 3600

                try:
                    ev = EconomicEvent(
                        event=str(event.get("event", "")),
                        time=event_time_str,
                        impact=str(event.get("impact", "high")),
                        country=str(event.get("country", "US")),
                        tte_hours=round(tte_hours, 1),
                        consensus_value=event.get("consensus_value"),
                        fedwatch_probability=event.get("fedwatch_probability"),
                    )
                    high_impact.append(ev)
                except Exception as ve:
                    logger.warning(f"Skipping malformed economic event: {ve}")

            # Sort all events chronologically
            high_impact.sort(
                key=lambda x: datetime.fromisoformat(x.time.replace("Z", "+00:00"))
            )

            self._economic_cache[cache_key] = high_impact
            return high_impact

        except Exception as e:
            logger.error(f"Failed to fetch economic calendar: {e}")
            return []

    def _build_earnings_event(
        self, symbol: str, earnings_date: date, hour: Optional[str] = None
    ) -> Optional[EarningsEvent]:
        """依「現在」與財報公布時段 (bmo/amc/dmh) 重新計算 tte_hours 並組出 EarningsEvent。

        Finnhub 回傳 hour 欄位：
        - bmo: Before Market Open，錨定美東 08:30。若美東開盤後 (>= 08:30)，
          財報已發布並定價完畢，is_released=True，解除 event-lock。
        - amc: After Market Close，錨定美東 16:30。盤中 (09:30-16:00 ET) 維持
          精確分鐘級倒數 (tte_hours > 0)，維持 event-lock 封鎖；16:30 後 is_released=True。
        - dmh: During Market Hours，錨定美東 12:00。
        - 未知/None: 盤中採保守防禦，錨定 16:30 (AMC)。
        """
        now = datetime.now(ny_tz)
        today = now.date()

        norm_hour = hour.strip().lower() if hour and isinstance(hour, str) else None
        if norm_hour == "bmo":
            target_time = time(8, 30)
        elif norm_hour == "amc":
            target_time = time(16, 30)
        elif norm_hour == "dmh":
            target_time = time(12, 0)
        else:
            # 未知/None 時：若為當天採保守防禦 (16:30 AMC)，未來日期錨定 00:00
            target_time = (
                time(16, 30) if earnings_date == today else datetime.min.time()
            )

        next_dt = datetime.combine(earnings_date, target_time).replace(tzinfo=ny_tz)
        tte_hours = (next_dt - now).total_seconds() / 3600.0

        is_released = False
        if earnings_date < today:
            is_released = True
        elif earnings_date == today:
            if now >= next_dt:
                is_released = True

        try:
            return EarningsEvent(
                symbol=symbol,
                date=earnings_date.strftime("%Y-%m-%d"),
                hour=norm_hour,
                tte_hours=round(tte_hours, 1),
                is_released=is_released,
            )
        except Exception as ve:
            logger.warning(f"Skipping malformed earnings event for {symbol}: {ve}")
            return None

    async def get_symbol_earnings(
        self, symbol: str, *, raise_on_error: bool = False
    ) -> Optional[EarningsEvent]:
        """
        Get the next earnings date for a specific symbol.
        """
        symbol = symbol.upper()
        # 快取內容是財報日期與時段字典（或 None 代表「已查過、目前無財報」），
        # 不是算好的 EarningsEvent——原因見 _build_earnings_event 的 docstring。
        if symbol in self._earnings_cache:
            cached_val = self._earnings_cache[symbol]
            if cached_val is None:
                return None
            if isinstance(cached_val, dict):
                cached_date_str = cached_val.get("date")
                cached_hour = cached_val.get("hour")
            else:
                cached_date_str = cached_val
                cached_hour = None
            try:
                cached_day = datetime.strptime(str(cached_date_str), "%Y-%m-%d").date()
            except ValueError:
                del self._earnings_cache[symbol]
            else:
                # 財報日未過（或當日）皆可重算即時倒數
                if cached_day >= datetime.now(ny_tz).date():
                    return self._build_earnings_event(symbol, cached_day, cached_hour)
                del self._earnings_cache[symbol]

        try:
            cached = await asyncio.to_thread(get_cached_earnings, symbol)
            today = datetime.now(ny_tz).date()
            if cached and (
                self._is_timestamp_fresh(
                    cached.get("checked_at"), self._earnings_cache_hours
                )
                or not self._cold_start_complete
            ):
                cached_date = cached.get("earnings_date")
                cached_hour = cached.get("hour")
                if not cached_date:
                    self._earnings_cache[symbol] = None
                    return None
                try:
                    parsed_cached = datetime.strptime(cached_date, "%Y-%m-%d").date()
                except ValueError:
                    parsed_cached = None

                if parsed_cached is not None and parsed_cached >= today:
                    self._earnings_cache[symbol] = {
                        "date": parsed_cached.strftime("%Y-%m-%d"),
                        "hour": cached_hour,
                    }
                    return self._build_earnings_event(
                        symbol, parsed_cached, cached_hour
                    )

            raw_entries = await market_data_service.get_earnings_calendar_strict(symbol)
            next_date, next_hour = self._extract_next_earnings_info(raw_entries)
            await asyncio.to_thread(
                save_earnings_cache,
                symbol,
                next_date.strftime("%Y-%m-%d") if next_date else None,
                next_hour,
            )

            if next_date is not None:
                earnings_info = self._build_earnings_event(symbol, next_date, next_hour)
                if earnings_info is not None:
                    self._earnings_cache[symbol] = {
                        "date": next_date.strftime("%Y-%m-%d"),
                        "hour": next_hour,
                    }
                    return earnings_info
            else:
                self._earnings_cache[symbol] = None

        except Exception as e:
            logger.error(f"Failed to fetch earnings for {symbol}: {e}")
            if raise_on_error:
                raise

        return None

    async def lookup_next_earnings_date_strict(self, symbol: str) -> Optional[date]:
        """失敗即拋出的下一個財報日查詢；None 代表查詢成功但無財報資料。

        不讀寫 `_earnings_cache` 與 `earnings_calendar_cache`：兩者可能存有
        抓取失敗被當成「無財報」的結果。
        """
        entries = await market_data_service.get_earnings_calendar_strict(symbol.upper())
        today = datetime.now(ny_tz).date()
        days: list[date] = []
        for entry in entries:
            raw = entry.get("date")
            if not isinstance(raw, str):
                raise ValueError("財報日曆條目缺少日期")
            days.append(date.fromisoformat(raw))  # 無法解析即拋 ValueError
        return min((day for day in days if day >= today), default=None)

    async def get_symbol_earnings_batch(
        self, symbols: List[str]
    ) -> dict[str, Optional[EarningsEvent]]:
        unique_symbols = sorted({symbol.upper() for symbol in symbols if symbol})
        results = await asyncio.gather(
            *(self.get_symbol_earnings(symbol) for symbol in unique_symbols)
        )
        return dict(zip(unique_symbols, results))

    async def get_next_high_impact_event(
        self, *, days: int = 7, max_tte_hours: Optional[float] = None
    ) -> Optional[EconomicEvent]:
        events = await self.get_high_impact_events(days=days)
        for event in sorted(events, key=lambda item: item.tte_hours):
            # 放寬篩選條件至 tte_hours >= -2.0 (ISSUE-1.4)：重大事件發布後 2 小時冷卻期內
            # （如 FOMC 決策發布後鮑爾記者會與市場劇烈消化期）持續保留事件，避免風控防線過點瞬間裸奔。
            if event.tte_hours < -2.0:
                continue
            if max_tte_hours is not None and event.tte_hours > max_tte_hours:
                continue
            return event
        return None

    async def get_symbol_catalysts(
        self, symbol: str, days: int = 14
    ) -> List[Union[EconomicEvent, EarningsEvent]]:
        """
        Get all high-impact events and earnings affecting a specific symbol.
        """
        events_task = self.get_high_impact_events(days)
        earnings_task = self.get_symbol_earnings(symbol)

        economic_events, earnings_event = await asyncio.gather(
            events_task, earnings_task
        )

        all_events: List[Union[EconomicEvent, EarningsEvent]] = []
        all_events.extend(economic_events)
        if earnings_event is not None and earnings_event.tte_hours <= days * 24:
            all_events.append(earnings_event)

        combined = sorted(all_events, key=lambda x: x.tte_hours)
        return combined

    async def get_portfolio_events(
        self, user_id: int, days: int = 7
    ) -> List[Union[EconomicEvent, EarningsEvent]]:
        """
        Get all high-impact events and earnings affecting a user's holdings.
        """
        from database.holdings import get_user_holdings

        holdings = await asyncio.to_thread(get_user_holdings, user_id)
        symbols = [h["symbol"] for h in holdings]

        events_task = self.get_high_impact_events(days)
        earnings_task = self.get_symbol_earnings_batch(symbols)

        economic_events, earnings_map = await asyncio.gather(events_task, earnings_task)

        earnings_events = [
            event for event in earnings_map.values() if event is not None
        ]

        all_events: List[Union[EconomicEvent, EarningsEvent]] = []
        all_events.extend(economic_events)
        all_events.extend(earnings_events)

        combined = sorted(all_events, key=lambda x: x.tte_hours)
        return combined

    async def _mark_fedwatch_update_failed(self) -> None:
        """標記 FedWatch 更新失敗。保留上次的真實定價（逾齡後自然失效），
        但若 kv 殘留的是靜態備援值，連同決議事件列的定價一併清除，避免進場閘門
        與 /calendar 把它當成資料。"""
        from database.cache import get_kv_cache, save_kv_cache
        from database.connection import execute_write_async

        if _is_static_fedwatch_fallback(get_kv_cache("macro_fedwatch_details")):
            # 先清事件列：失敗時明細仍在，下一輪會再清一次
            await execute_write_async(_CLEAR_FUTURE_FEDWATCH_SQL, ())
            await save_kv_cache("macro_fedwatch_probability", None)
            await save_kv_cache("macro_fedwatch_details", None)
        await save_kv_cache("macro_fedwatch_is_fallback", 1)

    async def update_fedwatch_probability(self) -> bool:
        """從 edge scraper 獲取下週 FOMC 最新利率定價機率，並寫入資料庫。

        失敗時不拋例外（僅記錄 log 並將 macro_fedwatch_is_fallback 設為 1），
        因此以回傳值表示結果：成功寫入最新定價回傳 True；未配置 TUNNEL_URL、
        爬取失敗、edge 回傳靜態備援 (`source="fallback"`) 或數據未通過合理性
        閘門回傳 False。既有排程呼叫端忽略回傳值不受影響。"""
        import json
        import httpx
        import config
        from database.cache import save_kv_cache
        from database.connection import execute_write_async

        if not getattr(config, "TUNNEL_URL", ""):
            logger.info("未配置 TUNNEL_URL，跳過 FedWatch 爬取。")
            await self._mark_fedwatch_update_failed()
            return False

        try:
            async with httpx.AsyncClient(
                timeout=15.0, **edge_client_kwargs()
            ) as client:
                res = await client.get(
                    f"{config.TUNNEL_URL}/api/v1/scrape/macro/fedwatch"
                )
                if res.status_code == 200:
                    payload = res.json()
                    if payload.get("status") == "success":
                        data = payload.get("data", {})
                        try:
                            prob = float(data["probability"])
                        except (KeyError, TypeError, ValueError):
                            prob = math.nan
                        prob_hike = float(data.get("prob_hike", 0.0))
                        prob_cut = float(data.get("prob_cut", 0.0))
                        source = str(data.get("source", ""))
                        ladder_saturated = bool(data.get("ladder_saturated", False))

                        # edge 抓不到期貨時回傳寫死的 50/50，不是市場定價：不得寫入
                        if source == "fallback":
                            logger.warning(
                                "FedWatch edge 端回傳靜態備援資料 (source=fallback)，視為更新失敗。"
                            )
                            await self._mark_fedwatch_update_failed()
                            return False

                        if not math.isfinite(prob):
                            logger.warning(
                                f"FedWatch 回應缺少有效的 probability (source={source})，視為更新失敗。"
                            )
                            await self._mark_fedwatch_update_failed()
                            return False

                        # 數值合理性閘門 (Sanity Gating)：阻斷歷史污染或極端異常值。
                        # 注意：壓縮後的純量 `prob` 在降息情境下會被夾在 [0.05, 0.95]
                        # (見 macro.py 的 `prob = max(0.05, (50.0 - prob_cut/2.0)/100.0)`)，
                        # 即使 prob_cut 已飽和到 100.0 也不會觸發 `prob <= 0.01`，因此需要
                        # 額外對 prob_cut/prob_hike 做對稱檢查。但飽和到接近 100% 本身不一定是
                        # bug：跨過整碼時 edge 會帶 `ladder_saturated=True`；未跨整碼的
                        # 99.x% ZQ 定價則帶有與之吻合的 prob_{side}_25/50 拆解，兩者皆是
                        # 合理的高信心定價。只有「沒有拆解中繼資料」（或來源非 ZQ）卻仍
                        # 飽和時，才是失真的假精確度徵兆，需要攔截轉為備援模式。
                        suspicious_saturation = any(
                            side_pct >= 99.0
                            and not ladder_saturated
                            and not _has_zq_breakdown(data, source, side, side_pct)
                            for side, side_pct in (
                                ("cut", prob_cut),
                                ("hike", prob_hike),
                            )
                        )

                        if prob >= 0.99 or prob <= 0.01 or suspicious_saturation:
                            logger.warning(
                                f"FedWatch 返回疑似異常/污染數據 (prob={prob}, prob_hike={prob_hike}%, prob_cut={prob_cut}%, source={source})，觸發防禦阻斷並轉為備援模式。"
                            )
                            await self._mark_fedwatch_update_failed()
                            return False

                        await execute_write_async(
                            _UPDATE_NEXT_DECISION_FEDWATCH_SQL, (prob,)
                        )
                        await save_kv_cache("macro_fedwatch_probability", prob)
                        await save_kv_cache("macro_fedwatch_details", json.dumps(data))
                        logger.info(
                            f"成功更新 CME FedWatch FOMC 利率定價: {prob * 100:.1f}%, 明細: {data}"
                        )
                        await save_kv_cache("macro_fedwatch_is_fallback", 0)
                        return True
        except Exception as e:
            logger.error(f"更新 FedWatch 概率失敗: {e}")

        await self._mark_fedwatch_update_failed()
        return False

    # CPI YoY 事件在行事曆快取中的中文標準名稱，須與 TRANSLATIONS 字典的輸出保持一致
    # (nexus_edge_scraper/local_api/macro_calendar.py 與 market_analysis/macro_calendar_translator.py)
    _CPI_YOY_EVENT_NAME = "CPI 年增率"

    async def update_cpi_deviation(self) -> bool:
        """從已快取的總經行事曆（TradingView）取得最新一期已公布 CPI YoY 的
        實際值與市場預測值，計算偏差並寫入 kv_cache。不另發送 HTTP 請求，
        改為沿用 prefetch_monthly_macro_cache() 既有的 24 小時 SWR 快取。

        每月月初到當月 CPI 公布前這段期間（例如每月 1 日~11 日左右），當月
        尚無已公布數據，最新一期已公布 CPI 只會落在「上個月」的行事曆快取裡。
        `prefetch_monthly_macro_cache(months_ahead=0)` 只確保「當月」被快取，
        上個月的資料過去純粹是靠其他行事曆功能（如 /calendar）順帶快取後殘留
        在 SQLite 裡才拿得到——這在全新資料庫（冷啟動）或月初尚未有人觸發過
        其他行事曆功能時會找不到任何已公布 CPI 數據。因此這裡額外明確確保
        上個月也已快取，讓本函式的正確性不依賴其他功能的副作用。

        失敗時不拋例外（僅記錄 log 並將 macro_cpi_is_fallback 設為 1），因此以
        回傳值表示結果：成功寫入最新偏差數據回傳 True；無已公布數據、數據未通過
        合理性閘門或發生例外回傳 False。既有排程呼叫端忽略回傳值不受影響。"""
        from database.cache import save_kv_cache
        from database.calendar_cache import get_latest_released_economic_event

        try:
            await self.prefetch_monthly_macro_cache(months_ahead=0)

            today = date.today()
            previous_month_end = date(today.year, today.month, 1) - timedelta(days=1)
            previous_month_key = previous_month_end.strftime("%Y-%m")
            await self._ensure_macro_month_cached(previous_month_key)

            row = await asyncio.to_thread(
                get_latest_released_economic_event, self._CPI_YOY_EVENT_NAME
            )
            if (
                row is None
                or row.get("actual_value") is None
                or row.get("consensus_value") is None
            ):
                logger.info(
                    "尚無已發布且含實際值/預測值的 CPI YoY 資料，跳過 CPI 偏差更新。"
                )
                await save_kv_cache("macro_cpi_is_fallback", 1)
                return False

            actual = float(row["actual_value"])
            expected = float(row["consensus_value"])

            # 數值合理性閘門：CPI YoY 正常範圍約 -2% ~ 15%，超出視為異常/污染數據
            if not (-2.0 <= actual <= 15.0) or not (-2.0 <= expected <= 15.0):
                logger.warning(
                    f"CPI YoY 返回疑似異常數據 (actual={actual}, expected={expected})，"
                    "觸發防禦阻斷並轉為備援模式。"
                )
                await save_kv_cache("macro_cpi_is_fallback", 1)
                return False

            await save_kv_cache("macro_cpi_actual", actual)
            await save_kv_cache("macro_cpi_expected", expected)
            await save_kv_cache("macro_cpi_is_fallback", 0)
            logger.info(
                f"成功更新 CPI YoY 偏差數據: actual={actual}%, expected={expected}%"
            )
            return True
        except Exception as e:
            logger.error(f"更新 CPI 偏差數據失敗: {e}")
            await save_kv_cache("macro_cpi_is_fallback", 1)
            return False

    def get_latest_fedwatch_probability(
        self,
    ) -> tuple[Optional[float], bool, bool]:
        """讀取最新 FedWatch 概率，回傳 `(prob, is_fallback, is_stale)`。

        - `is_stale=True`：kv 有值但已逾 `FEDWATCH_PROB_MAX_AGE_SECONDS`（與進場閘門
          共用同一上限，簡報與閘門得到相同的過期判斷）。此時一律回傳
          `(None, is_fallback, True)`——**不得**改用 `economic_calendar_events` 的備援
          值（那是 `update_fedwatch_probability()` 同一次寫入的同一個數字，等於
          繞過年齡上限），也不得回傳寫死的 0.50。`is_fallback` 沿用 kv 的實際旗標。
        - 查無有效資料（冷啟動：kv 完全無值；或值超出 (0.01, 0.99)／無法轉成 float）：
          回傳 `(None, True, False)`，視為「未知」。**不得**查 `economic_calendar_events`
          （該欄位與 kv 同一次寫入、無年齡上限，不含獨立資訊），也不得回傳寫死的 0.50，
          使簡報與進場閘門在無資料時落在同一逃頂分級（其餘因子常態時為 UNKNOWN）。
          超出範圍的原始值閘門仍會計分，兩者僅在無資料與過期情境保證一致。
        """
        from database.cache import (
            FEDWATCH_PROB_MAX_AGE_HOURS,
            get_fedwatch_probability_fresh,
            get_kv_cache,
            should_warn_fedwatch_stale,
        )

        fallback_val = get_kv_cache("macro_fedwatch_is_fallback")
        is_fallback = fallback_val is None or int(fallback_val) == 1

        # 舊版誤存的靜態備援 50/50 不是資料：視同查無資料
        if _is_static_fedwatch_fallback(get_kv_cache("macro_fedwatch_details")):
            return None, True, False

        cached_prob, prob_is_stale = get_fedwatch_probability_fresh()
        if should_warn_fedwatch_stale("briefing", prob_is_stale):
            logger.warning(
                f"FedWatch 快取已逾 {FEDWATCH_PROB_MAX_AGE_HOURS} 小時，簡報標示資料過期（不使用備援值）"
            )
        if prob_is_stale:
            return None, is_fallback, True
        if cached_prob is not None:
            try:
                prob_val = float(cached_prob)
                if 0.01 < prob_val < 0.99:
                    return prob_val, is_fallback, False
            except (ValueError, TypeError):
                pass

        # 冷啟動（kv 完全無值）或值超出 (0.01, 0.99)／無法轉成 float：視為未知，
        # 與進場閘門的 (None, False) 一致，不得以 0.50 或日曆表備援值冒充。
        return None, True, False

    def get_latest_fedwatch_info(
        self,
    ) -> tuple[Optional[float], bool, dict[str, Any], bool]:
        """讀取最新 FedWatch 概率，回傳 `(prob, is_fallback, details, is_stale)`。

        更新失敗（旗標為 1）但 kv 明細仍是與 `prob` 一致的真實定價時，原樣回傳
        明細並加上 `carried_over=True`（沿用），`is_fallback` 回傳 False；否則由
        `prob` 反推備援明細。

        過期時 `prob=None, is_stale=True, details={}`：不反推備援明細，避免把過期數字
        包裝成看似有效的三桶機率。
        """
        import json
        from database.cache import get_kv_cache

        prob, is_fallback, is_stale = self.get_latest_fedwatch_probability()
        if prob is None:
            return None, is_fallback, {}, is_stale
        raw_details = get_kv_cache("macro_fedwatch_details")
        details: dict[str, Any] = {}
        if raw_details:
            try:
                if isinstance(raw_details, dict):
                    details = raw_details
                else:
                    details = json.loads(str(raw_details))
            except Exception:
                details = {}

        if is_fallback and isinstance(details, dict):
            source = str(details.get("source") or "")
            try:
                detail_prob = float(details.get("probability", math.nan))
            except (TypeError, ValueError):
                detail_prob = math.nan
            if (
                source
                and source != "fallback"
                and math.isfinite(detail_prob)
                and abs(detail_prob - prob) < 1e-6
            ):
                return prob, False, {**details, "carried_over": True}, False

        if not details or is_fallback:
            # 備援明細：以 edge 端壓縮公式 prob = (50 + (加息 - 降息) / 2) / 100
            # 反推單邊機率，三桶加總恆為 100%，且決策與數字方向一致（過去
            # prob > 0.70 會產生「決策=加息、加息 0% / 降息 50%」的矛盾明細）。
            if prob >= 0.5:
                p_hike = round(min(100.0, (prob - 0.5) * 200.0), 1)
                p_cut = 0.0
            else:
                p_hike = 0.0
                p_cut = round(min(100.0, (0.5 - prob) * 200.0), 1)
            p_maintain = round(100.0 - p_hike - p_cut, 1)
            if p_hike >= 50.0:
                decision = "hike"
            elif p_cut >= 50.0:
                decision = "cut"
            else:
                decision = "maintain"
            details = {
                "probability": prob,
                # 備援時明細與本次數字對不上，會議日期一併不採用
                "meeting_date": "",
                # 備援時無從得知現行目標區間，留空而非寫死過時的數字
                "current_target": "",
                "prob_maintain": p_maintain,
                "prob_hike": p_hike,
                "prob_cut": p_cut,
                "decision": decision,
                "source": "fallback",
            }
        return prob, is_fallback, details, False


# Singleton instance
calendar_service = CalendarService()
