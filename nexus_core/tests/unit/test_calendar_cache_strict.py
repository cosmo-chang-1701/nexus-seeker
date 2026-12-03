"""單元測試：read_macro_events_between（讀取失敗拋出例外的嚴格讀取器）。"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from database.calendar_cache import (
    get_macro_events_between,
    read_macro_events_between,
)
from database.connection import execute_write_async


@pytest.fixture(autouse=True)
async def _clean_table(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM economic_calendar_events")
    yield
    await execute_write_async("DELETE FROM economic_calendar_events")


def test_read_macro_events_between_raises_on_error() -> None:
    with patch(
        "database.calendar_cache.get_read_connection",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError):
            read_macro_events_between("2026-12-01", "2026-12-31")


async def test_read_macro_events_between_matches_legacy_rows() -> None:
    for event, event_time in (
        ("FOMC", "2026-12-09 14:00:00"),
        ("CPI", "2026-12-02 08:30:00"),
        ("範圍外", "2027-01-05 08:30:00"),
    ):
        await execute_write_async(
            "INSERT INTO economic_calendar_events"
            " (month_key, event, event_time, impact, country)"
            " VALUES (?, ?, ?, 'high', 'US')",
            (event_time[:7], event, event_time),
        )
    rows = read_macro_events_between("2026-12-01", "2026-12-31")
    assert [r["event"] for r in rows] == ["CPI", "FOMC"]
    assert rows == get_macro_events_between("2026-12-01", "2026-12-31")
