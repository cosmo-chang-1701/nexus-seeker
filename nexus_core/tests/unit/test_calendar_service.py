from typing import Any
import pytest
from unittest.mock import AsyncMock, patch
from services.calendar_service import CalendarService, EconomicEvent, EarningsEvent
from datetime import datetime, date


@pytest.mark.asyncio
async def test_get_high_impact_events() -> Any:
    fixed_now = datetime(2026, 5, 12, 12, 0, 0)
    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        from unittest.mock import MagicMock

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = [
                {
                    "event_name": "CPI Report",
                    "date": "2026-05-15",
                    "time": "12:30",
                }
            ]
            mock_get.return_value = mock_response

            service = CalendarService()
            events = await service.get_high_impact_events(days=7)
            service_reloaded = CalendarService()
            cached_events = await service_reloaded.get_high_impact_events(days=7)

    assert len(events) == 1
    assert isinstance(events[0], EconomicEvent)
    assert events[0].event == "CPI Report"
    assert events[0].impact == "high"
    assert len(cached_events) == 1
    assert mock_get.call_count == 1


@pytest.mark.asyncio
async def test_get_symbol_earnings() -> Any:
    fixed_now = datetime(2026, 5, 18, 12, 0, 0)
    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min
        mock_datetime.strptime = datetime.strptime

        with patch(
            "services.market_data_service.get_earnings_calendar_strict",
            new_callable=AsyncMock,
        ) as mock_calendar:
            target_date = date(2026, 5, 20)
            mock_calendar.return_value = [{"date": target_date.isoformat()}]

            service = CalendarService()
            info = await service.get_symbol_earnings("AAPL")
            service_reloaded = CalendarService()
            cached_info = await service_reloaded.get_symbol_earnings("AAPL")

    assert isinstance(info, EarningsEvent)
    assert info.symbol == "AAPL"
    assert info.date == "2026-05-20"
    assert info.tte_hours == 36.0
    assert info.days_to_earnings == pytest.approx(1.5)
    assert isinstance(cached_info, EarningsEvent)
    assert cached_info.date == "2026-05-20"
    assert cached_info.days_to_earnings == pytest.approx(1.5)
    assert mock_calendar.await_count == 1


@pytest.mark.asyncio
async def test_get_symbol_earnings_timezone_robustness() -> Any:
    from zoneinfo import ZoneInfo

    ny_tz = ZoneInfo("America/New_York")

    # Mock current time in NY as 2026-05-18 21:00:00
    fixed_now_ny = datetime(2026, 5, 18, 21, 0, 0, tzinfo=ny_tz)

    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now_ny if tz is None else fixed_now_ny.astimezone(tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min
        mock_datetime.strptime = datetime.strptime

        with patch(
            "services.market_data_service.get_earnings_calendar_strict",
            new_callable=AsyncMock,
        ) as mock_calendar:
            mock_calendar.return_value = [{"date": "2026-05-19"}]

            service = CalendarService()
            info = await service.get_symbol_earnings("AAPL")

    assert isinstance(info, EarningsEvent)
    assert info.symbol == "AAPL"
    assert info.date == "2026-05-19"
    # 2026-05-19 00:00:00 NY time - 2026-05-18 21:00:00 NY time = 3.0 hours
    assert info.tte_hours == 3.0


@pytest.mark.asyncio
async def test_calendar_service_cold_start_policy() -> Any:
    """Test that CalendarService cold-start cache-first policy bypasses API calls if cache exists."""
    fixed_now = datetime(2026, 5, 12, 12, 0, 0)
    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        # 1. Test macro events bypass
        with patch(
            "services.calendar_service.get_macro_month_status"
        ) as mock_status, patch(
            "services.calendar_service.get_macro_events_between"
        ) as mock_events_between, patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock
        ) as mock_get:
            mock_status.return_value = {
                "month_key": "2026-05",
                "checked_at": "2026-05-01 00:00:00",
            }
            mock_events_between.return_value = [
                {
                    "event": "FOMC",
                    "event_time": "2026-05-15T12:30:00Z",
                    "impact": "high",
                    "country": "US",
                }
            ]

            service = CalendarService()
            assert service._cold_start_complete is False

            events = await service.get_high_impact_events(days=3)
            assert service._cold_start_complete is True

            mock_get.assert_not_called()
            assert len(events) == 1
            assert events[0].event == "FOMC"

        # 2. Test earnings bypass
        with patch(
            "services.calendar_service.get_cached_earnings"
        ) as mock_get_earnings, patch(
            "services.market_data_service.get_earnings_calendar_strict"
        ) as mock_earnings_finnhub:
            mock_get_earnings.return_value = {
                "symbol": "AAPL",
                "earnings_date": "2026-05-20",
                "checked_at": "2026-05-01 00:00:00",
            }

            service = CalendarService()
            assert service._cold_start_complete is False

            earnings = await service.get_symbol_earnings("AAPL")
            mock_earnings_finnhub.assert_not_called()
            assert earnings is not None
            assert earnings.date == "2026-05-20"


@pytest.mark.asyncio
async def test_calendar_service_swr_fallback(db_conn: Any):  # type: ignore
    """Test SWR fallback: when scraper fails, keep existing cache and mark fallback=True."""
    fixed_now = datetime(2026, 5, 12, 12, 0, 0)
    month_key = "2026-05"

    # Pre-populate database cache
    from database.calendar_cache import replace_macro_month_events

    pre_events = [
        {
            "event": "Cached FOMC",
            "time": "2026-05-15T18:00:00Z",
            "impact": "high",
            "country": "US",
        }
    ]
    replace_macro_month_events(month_key, pre_events)

    # Manually make the cache stale relative to fixed_now
    import sqlite3
    import config

    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE economic_calendar_month_cache SET checked_at = '2026-05-01 00:00:00' WHERE month_key = ?",
        (month_key,),
    )
    conn.commit()
    conn.close()

    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        # Mock API request to fail (e.g. status code 500)
        from unittest.mock import MagicMock

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_response = MagicMock()
            mock_response.status_code = 500
            mock_get.return_value = mock_response

            service = CalendarService()
            service._cold_start_complete = True
            # Force cache refresh so it tries to fetch from API
            events = await service.get_high_impact_events(days=7)

    # 1. Assert existing cache was NOT wiped out
    assert len(events) == 1
    assert events[0].event == "Cached FOMC"

    # 2. Assert is_fallback attribute is True
    assert getattr(events, "is_fallback", False) is True


@pytest.mark.asyncio
async def test_calendar_service_swr_no_cache_failure(db_conn: Any):  # type: ignore
    """Test SWR fallback when no cache is available: returns empty list with fallback=False."""
    fixed_now = datetime(2026, 5, 12, 12, 0, 0)
    month_key = "2026-05"

    # Clear cache state completely
    import sqlite3
    import config

    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM economic_calendar_month_cache WHERE month_key = ?", (month_key,)
    )
    cursor.execute(
        "DELETE FROM economic_calendar_events WHERE month_key = ?", (month_key,)
    )
    conn.commit()
    conn.close()

    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        from unittest.mock import MagicMock

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_response = MagicMock()
            mock_response.status_code = 500
            mock_get.return_value = mock_response

            service = CalendarService()
            # Must force fresh checking behavior
            service._cold_start_complete = True
            events = await service.get_high_impact_events(days=7)

    # Assert empty list and fallback is False
    assert len(events) == 0
    assert getattr(events, "is_fallback", False) is False


@pytest.mark.asyncio
async def test_calendar_embed_with_fallback() -> None:
    """Test build_calendar_embed correctly displays fallback suffix in title."""
    from services.calendar_service import EconomicEventList, EconomicEvent
    from cogs.embed_builders import build_calendar_embed

    macro_events = EconomicEventList(
        [
            EconomicEvent(
                type="ECONOMIC",
                event="FOMC",
                time="2026-05-15T18:00:00Z",
                impact="high",
                country="US",
                tte_hours=24.0,
            )
        ]
    )
    macro_events.is_fallback = True

    embed = build_calendar_embed(
        macro_events=macro_events,
        earnings_events=[],
        fedwatch_prob=0.75,
    )

    assert "總經數據暫時無法獲取，正使用本地歷史快取" in embed.title  # type: ignore


@pytest.mark.asyncio
async def test_calendar_service_unset_tunnel_url_degradation(db_conn: Any) -> None:
    """Test graceful degradation when TUNNEL_URL is empty: falls back to SQLite cache without making HTTP requests."""
    fixed_now = datetime(2026, 5, 12, 12, 0, 0)
    month_key = "2026-05"

    from database.calendar_cache import replace_macro_month_events
    import sqlite3
    import config

    # Pre-seed existing cache
    mock_cached_events = [
        {
            "event": "Cached Non-Farm Payrolls",
            "time": "2026-05-15T12:30:00Z",
            "impact": "high",
            "country": "US",
        }
    ]
    replace_macro_month_events(month_key, mock_cached_events)

    # Set checked_at to past so it would normally attempt refresh
    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE economic_calendar_month_cache SET checked_at = '2026-05-01 00:00:00' WHERE month_key = ?",
        (month_key,),
    )
    conn.commit()
    conn.close()

    with patch("services.calendar_service.datetime") as mock_datetime:
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        with patch("config.TUNNEL_URL", ""), patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock
        ) as mock_get:
            service = CalendarService()
            service._cold_start_complete = True
            events = await service.get_high_impact_events(days=7)

    # 1. Assert no HTTP request was made
    assert mock_get.call_count == 0

    # 2. Assert fallback to SQLite cache
    assert len(events) == 1
    assert events[0].event == "Cached Non-Farm Payrolls"
    assert getattr(events, "is_fallback", False) is True


def test_get_latest_released_economic_event(db_conn: Any) -> None:
    """已公布（含 actual_value）的事件應被找到，未公布或名稱不符的事件應被排除，
    且不可將「核心 CPI 年增率」誤判為「CPI 年增率」。"""
    from database.calendar_cache import (
        replace_macro_month_events,
        get_latest_released_economic_event,
    )

    month_key = "2026-07"
    events: list[dict[str, Any]] = [
        {
            "event": "CPI 年增率",
            "time": "2026-07-14T12:30:00Z",
            "impact": "high",
            "country": "US",
            "actual_value": 3.1,
            "consensus_value": "3.0",
        },
        {
            # 未來事件：尚未公布，無 actual_value
            "event": "CPI 年增率",
            "time": "2026-08-13T12:30:00Z",
            "impact": "high",
            "country": "US",
        },
        {
            # 核心 CPI，名稱不同，不應被「CPI 年增率」查詢誤抓
            "event": "核心 CPI 年增率",
            "time": "2026-07-14T12:30:00Z",
            "impact": "high",
            "country": "US",
            "actual_value": 2.6,
            "consensus_value": "2.8",
        },
    ]
    replace_macro_month_events(month_key, events)

    result = get_latest_released_economic_event(
        "CPI 年增率", as_of="2026-08-01T00:00:00Z"
    )
    assert result is not None
    assert result["actual_value"] == 3.1
    assert result["consensus_value"] == "3.0"

    # 不存在的事件名稱應回傳 None
    assert get_latest_released_economic_event("不存在的事件") is None


@pytest.mark.asyncio
async def test_ensure_macro_month_cached_empty_future_month_succeeds(
    db_conn: Any,
) -> None:
    """未來月份未公布事件時（HTTP 200 []），應記錄空快取並回傳 (True, False)。"""
    from unittest.mock import MagicMock
    import config
    from database.calendar_cache import get_macro_month_status

    fixed_now = datetime(2026, 12, 2, 12, 0, 0)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    with (
        patch.object(config, "TUNNEL_URL", "http://mock-tunnel"),
        patch("services.calendar_service.datetime") as mock_datetime,
        patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response
        ),
    ):
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        service = CalendarService()
        success, is_fallback = await service._ensure_macro_month_cached(
            "2027-01", force_fetch=True
        )

    assert (success, is_fallback) == (True, False)
    status = get_macro_month_status("2027-01")
    assert status is not None
    assert status["event_count"] == 0


@pytest.mark.asyncio
async def test_ensure_macro_month_cached_empty_future_month_preserves_existing_cache(
    db_conn: Any,
) -> None:
    """未來月份已有快取事件時若收到 HTTP 200 []，仍保留 SWR 快取並回傳 (False, True)。"""
    from unittest.mock import MagicMock
    import config
    from database.calendar_cache import (
        get_macro_events_between,
        get_macro_month_status,
        replace_macro_month_events,
    )

    month_key = "2027-01"
    replace_macro_month_events(
        month_key,
        [
            {
                "event": "FOMC",
                "time": "2027-01-28T19:00:00Z",
                "impact": "high",
                "country": "US",
            }
        ],
    )

    fixed_now = datetime(2026, 12, 2, 12, 0, 0)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    with (
        patch.object(config, "TUNNEL_URL", "http://mock-tunnel"),
        patch("services.calendar_service.datetime") as mock_datetime,
        patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response
        ),
    ):
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        service = CalendarService()
        success, is_fallback = await service._ensure_macro_month_cached(
            month_key, force_fetch=True
        )

    assert (success, is_fallback) == (False, True)
    status = get_macro_month_status(month_key)
    assert status is not None and status["event_count"] == 1
    assert len(get_macro_events_between("2027-01-01", "2027-01-31")) == 1


@pytest.mark.asyncio
async def test_ensure_macro_month_cached_empty_current_month_preserves_swr(
    db_conn: Any,
) -> None:
    """當月收到 HTTP 200 [] 不應視為合法空月，應維持 SWR 保護。"""
    from unittest.mock import MagicMock
    import config
    from database.calendar_cache import (
        get_macro_month_status,
        replace_macro_month_events,
    )

    fixed_now = datetime(2026, 12, 2, 12, 0, 0)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    with (
        patch.object(config, "TUNNEL_URL", "http://mock-tunnel"),
        patch("services.calendar_service.datetime") as mock_datetime,
        patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response
        ),
    ):
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        service = CalendarService()
        # 無快取的當月 → 失敗且不寫入空快取
        assert await service._ensure_macro_month_cached(
            "2026-12", force_fetch=True
        ) == (False, False)
        assert get_macro_month_status("2026-12") is None

        # 已有快取的當月 → 保留 SWR 快取並回傳 (False, True)
        replace_macro_month_events(
            "2026-12",
            [
                {
                    "event": "CPI",
                    "time": "2026-12-10T13:30:00Z",
                    "impact": "high",
                    "country": "US",
                }
            ],
        )
        assert await service._ensure_macro_month_cached(
            "2026-12", force_fetch=True
        ) == (False, True)
        status = get_macro_month_status("2026-12")
        assert status is not None and status["event_count"] == 1


@pytest.mark.asyncio
async def test_ensure_macro_month_cached_future_month_http_502_preserves_swr(
    db_conn: Any,
) -> None:
    """未來月份遇到 HTTP 502 必須維持失敗與 SWR 快取保護，不可覆寫快取。"""
    from unittest.mock import MagicMock
    import config
    from database.calendar_cache import (
        get_macro_month_status,
        replace_macro_month_events,
    )

    fixed_now = datetime(2026, 12, 2, 12, 0, 0)
    mock_response = MagicMock()
    mock_response.status_code = 502

    with (
        patch.object(config, "TUNNEL_URL", "http://mock-tunnel"),
        patch("services.calendar_service.datetime") as mock_datetime,
        patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response
        ),
    ):
        mock_datetime.now.side_effect = (
            lambda tz=None: fixed_now if tz is None else fixed_now.replace(tzinfo=tz)
        )
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_datetime.strptime = datetime.strptime
        mock_datetime.combine = datetime.combine
        mock_datetime.min = datetime.min

        service = CalendarService()
        assert await service._ensure_macro_month_cached(
            "2027-01", force_fetch=True
        ) == (False, False)
        assert get_macro_month_status("2027-01") is None

        replace_macro_month_events(
            "2027-01",
            [
                {
                    "event": "FOMC",
                    "time": "2027-01-28T19:00:00Z",
                    "impact": "high",
                    "country": "US",
                }
            ],
        )
        assert await service._ensure_macro_month_cached(
            "2027-01", force_fetch=True
        ) == (False, True)
        status = get_macro_month_status("2027-01")
        assert status is not None and status["event_count"] == 1


@pytest.mark.asyncio
async def test_get_symbol_earnings_fetch_error_does_not_poison_caches() -> None:
    """抓取失敗時絕不寫入 SQLite 與記憶體快取（避免將失敗誤快取為「無財報」）。"""
    with (
        patch("services.calendar_service.get_cached_earnings", return_value=None),
        patch("services.calendar_service.save_earnings_cache") as mock_save,
        patch(
            "services.market_data_service.get_earnings_calendar_strict",
            new_callable=AsyncMock,
            side_effect=RuntimeError("Finnhub 429"),
        ),
    ):
        service = CalendarService()
        assert await service.get_symbol_earnings("NVDA") is None
        mock_save.assert_not_called()
        assert "NVDA" not in service._earnings_cache

        with pytest.raises(RuntimeError, match="Finnhub 429"):
            await service.get_symbol_earnings("NVDA", raise_on_error=True)
        mock_save.assert_not_called()
        assert "NVDA" not in service._earnings_cache


@pytest.mark.asyncio
async def test_get_symbol_earnings_empty_success_still_caches_none() -> None:
    """API 明確成功並回傳空陣列時，仍正常寫入 None 快取。"""
    with (
        patch("services.calendar_service.get_cached_earnings", return_value=None),
        patch("services.calendar_service.save_earnings_cache") as mock_save,
        patch(
            "services.market_data_service.get_earnings_calendar_strict",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        service = CalendarService()
        assert await service.get_symbol_earnings("SPY", raise_on_error=True) is None
        mock_save.assert_called_once_with("SPY", None, None)
        assert service._earnings_cache["SPY"] is None
