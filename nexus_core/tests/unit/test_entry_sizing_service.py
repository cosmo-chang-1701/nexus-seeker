"""進場股數資料載入器測試。"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from services.entry_sizing_service import load_entry_sizing_inputs

TRADE_DATE = date(2026, 12, 16)
_HISTORY = "services.entry_sizing_service.market_data_service.get_history_df"
_QUAD = "services.entry_sizing_service.is_quad_witching_date"


def _frame(end: str = "2026-12-15", rows: int = 40) -> pd.DataFrame:
    index = pd.bdate_range(end=end, periods=rows, tz="America/New_York")
    return pd.DataFrame(
        {
            "Open": [100.0] * rows,
            "High": [102.0] * rows,
            "Low": [98.0] * rows,
            "Close": [100.0] * rows,
        },
        index=index,
    )


def _load(df: Any, day: date = TRADE_DATE, **kw: Any) -> EntrySizingInputs:
    async def run() -> EntrySizingInputs:
        with patch(_HISTORY, AsyncMock(return_value=df)):
            return await load_entry_sizing_inputs("BE", day, **kw)

    return asyncio.run(run())


def test_values_from_completed_sessions_and_single_fetch() -> None:
    df = _frame()
    df.iloc[-11, df.columns.get_loc("Low")] = 50.0  # 回看窗外
    df.iloc[-10, df.columns.get_loc("Low")] = 97.0

    async def run() -> EntrySizingInputs:
        with patch(_HISTORY, AsyncMock(return_value=df)) as fetch:
            got = await load_entry_sizing_inputs("BE", TRADE_DATE)
            fetch.assert_awaited_once_with("BE", period="1y", interval="1d")
            return got

    got = asyncio.run(run())
    assert got.structural_low == 97.0
    assert got.atr_1d is not None and got.atr_1d > 0.01
    assert got.is_quad_witching is False


def test_today_partial_bar_changes_nothing() -> None:
    base = _frame()
    results = []
    for high, low in ((102.0, 98.0), (500.0, 1.0)):
        today = pd.DataFrame(
            {"Open": [100.0], "High": [high], "Low": [low], "Close": [low]},
            index=pd.DatetimeIndex([pd.Timestamp("2026-12-16", tz="America/New_York")]),
        )
        results.append(_load(pd.concat([base, today])))
    assert results[0] == results[1] == _load(base)
    assert results[0].structural_low == 98.0


def test_fewer_than_ten_sessions() -> None:
    assert _load(_frame(rows=9)).structural_low is None
    assert _load(_frame(rows=10)).structural_low == 98.0


def test_stale_data_is_missing() -> None:
    got = _load(_frame(end="2026-12-08"))  # 8 天前
    assert (got.atr_1d, got.structural_low) == (None, None)
    assert _load(_frame(end="2026-12-09")).structural_low == 98.0


def test_placeholder_atr_is_missing() -> None:
    df = _frame()
    df["High"] = df["Low"] = df["Close"] = 100.0
    assert _load(df).atr_1d is None


@pytest.mark.parametrize(
    "df", [None, pd.DataFrame(), pd.DataFrame({"Low": [1.0]}), "bad"]
)
def test_bad_data_never_raises(df: Any) -> None:
    got = _load(df)
    assert (got.atr_1d, got.structural_low) == (None, None)


def test_fetch_error_returns_none() -> None:
    async def run() -> EntrySizingInputs:
        with patch(_HISTORY, AsyncMock(side_effect=RuntimeError("boom"))):
            return await load_entry_sizing_inputs("BE", TRADE_DATE)

    got = asyncio.run(run())
    assert (got.atr_1d, got.structural_low) == (None, None)


def test_need_daily_false_skips_fetch() -> None:
    async def run() -> None:
        with patch(_HISTORY, AsyncMock()) as fetch:
            got = await load_entry_sizing_inputs("BE", TRADE_DATE, need_daily=False)
            fetch.assert_not_awaited()
            assert (got.atr_1d, got.structural_low) == (None, None)

    asyncio.run(run())


@pytest.mark.parametrize(
    "day,expected",
    [
        (date(2026, 12, 18), True),
        # 2026-06-19 為 Juneteenth 休市，四巫日提前到週四
        (date(2026, 6, 18), True),
        (date(2026, 6, 19), False),
        (TRADE_DATE, False),
    ],
)
def test_quad_witching(day: date, expected: bool) -> None:
    assert _load(None, day, need_daily=False).is_quad_witching is expected


def test_quad_calendar_error_halves() -> None:
    with patch(_QUAD, side_effect=RuntimeError("boom")):
        assert _load(None, need_daily=False).is_quad_witching is True


def test_cancelled_error_propagates() -> None:
    async def run() -> None:
        with patch(_HISTORY, AsyncMock(side_effect=asyncio.CancelledError())):
            await load_entry_sizing_inputs("BE", TRADE_DATE)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
