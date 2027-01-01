"""戰術緩衝宏觀觸發：三項條件各自的門檻、缺值與讀取失敗。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Optional

import market_time
import pytest
from services import tactical_buffer_trigger_service as mod

# 2026-12-23（週三）10:00 ET
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=market_time.ny_tz)

_US10Y = "US10Y"
_FEDWATCH = "FedWatch 升息機率"
_CALENDAR = "總經日曆"


class Feed:
    def __init__(self) -> None:
        self.us10y: Any = 4.0
        self.fedwatch: Any = (50.0, False, {"prob_hike": 10.0}, False)
        self.month: Any = "OK"
        self.events: Any = []


def _give(value: Any) -> Any:
    if isinstance(value, BaseException):
        raise value
    return value


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> Feed:
    data = Feed()
    monkeypatch.setattr(mod, "get_kv_cache_fresh", lambda *a: _give(data.us10y))
    monkeypatch.setattr(
        mod.calendar_service,
        "get_latest_fedwatch_info",
        lambda: _give(data.fedwatch),
    )
    monkeypatch.setattr(mod, "get_macro_month_status", lambda key: data.month)
    monkeypatch.setattr(mod, "read_macro_events_between", lambda *a: _give(data.events))
    return data


def _event(when: str, name: str = "CPI", country: str = "US") -> dict[str, str]:
    return {"event": name, "country": country, "event_time": when}


async def test_quiet_macro_is_inactive_and_fully_known(feed: Feed) -> None:
    result = await mod.load_tactical_trigger(NOW)
    assert result == mod.TacticalTrigger(False, (), ())


@pytest.mark.parametrize(
    "value,active,unknown",
    [
        (5.0, True, False),
        (4.99, False, False),
        (None, False, True),
        (math.nan, False, True),
        (RuntimeError("boom"), False, True),
    ],
)
async def test_us10y(feed: Feed, value: Any, active: bool, unknown: bool) -> None:
    feed.us10y = value
    result = await mod.load_tactical_trigger(NOW)
    assert result.active is active
    assert (_US10Y in result.unknown) is unknown


@pytest.mark.parametrize(
    "info,active,unknown",
    [
        ((50.0, False, {"prob_hike": 75.0}, False), True, False),
        ((50.0, False, {"prob_hike": 74.9}, False), False, False),
        ((50.0, True, {"prob_hike": 90.0}, False), False, True),
        ((50.0, False, {"prob_hike": 90.0}, True), False, True),
        ((None, False, {"prob_hike": 90.0}, False), False, True),
        ((50.0, False, {}, False), False, True),
        ((50.0, False, {"prob_hike": math.inf}, False), False, True),
        (RuntimeError("boom"), False, True),
    ],
)
async def test_fedwatch(feed: Feed, info: Any, active: bool, unknown: bool) -> None:
    feed.fedwatch = info
    result = await mod.load_tactical_trigger(NOW)
    assert result.active is active
    assert (_FEDWATCH in result.unknown) is unknown


@pytest.mark.parametrize(
    "event,expected",
    [
        # 下一個交易日
        (_event("2026-12-24T13:30:00+00:00"), "CPI"),
        # 今日尚未發布（10:30 ET）
        (_event("2026-12-23T15:30:00+00:00"), "CPI"),
        # 今日已發布（08:30 ET）
        (_event("2026-12-23T13:30:00+00:00"), None),
        (_event("2026-12-24T13:30:00+00:00", country="JP"), None),
        (_event("2026-12-24T13:30:00+00:00", name="Wholesale Inventories"), None),
    ],
)
async def test_tier1_event(
    feed: Feed, event: dict[str, str], expected: Optional[str]
) -> None:
    feed.events = [event]
    result = await mod.load_tactical_trigger(NOW)
    assert result.tier1_event == expected
    assert result.active is (expected is not None)


@pytest.mark.parametrize("field,value", [("month", None), ("events", OSError("x"))])
async def test_calendar_unreadable_is_unknown(
    feed: Feed, field: str, value: Any
) -> None:
    setattr(feed, field, value)
    result = await mod.load_tactical_trigger(NOW)
    assert not result.active and _CALENDAR in result.unknown


async def test_naive_now_is_unknown_not_raised(feed: Feed) -> None:
    result = await mod.load_tactical_trigger(NOW.replace(tzinfo=None))
    assert _CALENDAR in result.unknown
