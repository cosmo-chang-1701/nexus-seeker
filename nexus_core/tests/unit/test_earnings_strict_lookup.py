"""單元測試：失敗即拋出的財報查詢（T+1 財報隔離用）。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from services.market_data_service import fundamentals as f
from services.market_data_service import get_earnings_calendar_strict
from services.market_data_service.caches import _earnings_calendar_cache


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    _earnings_calendar_cache.clear()
    with patch.object(f, "_get_client", MagicMock()):
        yield
    _earnings_calendar_cache.clear()


async def test_earnings_calendar_strict_raises_on_fetch_error() -> None:
    api = AsyncMock(side_effect=RuntimeError("429"))
    with patch.object(f, "_execute_api_call", api):
        with pytest.raises(RuntimeError):
            await get_earnings_calendar_strict("NVDA")


async def test_earnings_calendar_strict_empty_result_is_not_error() -> None:
    api = AsyncMock(return_value={"earningsCalendar": []})
    with patch.object(f, "_execute_api_call", api):
        assert await get_earnings_calendar_strict("SPY") == []


async def test_earnings_calendar_strict_malformed_response_raises() -> None:
    api = AsyncMock(return_value={})
    with patch.object(f, "_execute_api_call", api):
        with pytest.raises(ValueError):
            await get_earnings_calendar_strict("NVDA")
    assert len(_earnings_calendar_cache) == 0


async def test_earnings_calendar_non_strict_still_returns_empty_on_error() -> None:
    api = AsyncMock(side_effect=RuntimeError("429"))
    with patch.object(f, "_execute_api_call", api):
        assert await f.get_earnings_calendar("NVDA") == []


async def test_lookup_next_earnings_date_strict_ignores_poisoned_caches() -> None:
    # 延遲匯入：先匯入 calendar_service 會踩到 database → market_analysis 的既有匯入環
    from services.calendar_service import CalendarService

    day: date = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=5)
    service = CalendarService()
    service._earnings_cache["NVDA"] = None
    api = AsyncMock(return_value={"earningsCalendar": [{"date": day.isoformat()}]})
    db_read = MagicMock(return_value={"earnings_date": None})
    db_write = MagicMock()
    with patch.object(f, "_execute_api_call", api), patch(
        "services.calendar_service.get_cached_earnings", db_read
    ), patch("services.calendar_service.save_earnings_cache", db_write):
        assert await service.lookup_next_earnings_date_strict("NVDA") == day
    db_read.assert_not_called()
    db_write.assert_not_called()


async def test_lookup_next_earnings_date_strict_partial_bad_entry_raises() -> None:
    from services.calendar_service import CalendarService

    day: date = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=60)
    rows = [{"date": "??"}, {"date": day.isoformat()}]
    api = AsyncMock(return_value={"earningsCalendar": rows})
    with patch.object(f, "_execute_api_call", api):
        with pytest.raises(ValueError):
            await CalendarService().lookup_next_earnings_date_strict("NVDA")


async def test_earnings_calendar_strict_forwards_date_range() -> None:
    api = AsyncMock(return_value={"earningsCalendar": [{"date": "2026-05-20"}]})
    with patch.object(f, "_execute_api_call", api):
        rows = await get_earnings_calendar_strict(
            "NVDA", from_date="2026-01-01", to_date="2026-06-30"
        )
    assert rows == [{"date": "2026-05-20"}]
    assert api.await_args is not None
    assert api.await_args.kwargs["_from"] == "2026-01-01"
    assert api.await_args.kwargs["to"] == "2026-06-30"
    assert api.await_args.kwargs["symbol"] == "NVDA"


async def test_earnings_calendar_strict_with_date_range_raises_on_error() -> None:
    api = AsyncMock(side_effect=RuntimeError("503"))
    with patch.object(f, "_execute_api_call", api):
        with pytest.raises(RuntimeError):
            await get_earnings_calendar_strict(
                "NVDA", from_date="2026-01-01", to_date="2026-06-30"
            )
    assert len(_earnings_calendar_cache) == 0


async def test_get_next_earnings_date_logs_warning_on_strict_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    from market_analysis.data import get_next_earnings_date

    mock_earn = AsyncMock(side_effect=RuntimeError("Finnhub 429"))
    with (
        patch(
            "market_analysis.data.calendar_service.get_symbol_earnings",
            mock_earn,
        ),
        caplog.at_level(logging.WARNING, logger="market_analysis.data"),
    ):
        result = await get_next_earnings_date("NVDA")

    assert result is None
    mock_earn.assert_awaited_once_with("NVDA", raise_on_error=True)
    assert "取得財報日期失敗" in caplog.text
