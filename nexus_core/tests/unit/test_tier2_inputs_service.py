import time
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

import market_time
from market_analysis.push_engine.tier2_signal import evaluate_tier2_signal
from market_analysis.squeeze_entry import timeframes
from services import tier2_inputs_service as mod
from services.bounded_cache import BoundedCache

TRADE_DATE = date(2026, 12, 29)
PREV_DAY = date(2026, 12, 28)


def _frame(n: int = 70, end: date = PREV_DAY) -> pd.DataFrame:
    index = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    return pd.DataFrame(
        {"Close": [100.0 + i for i in range(n)], "Low": [99.0 + i for i in range(n)]},
        index=index,
    )


@pytest.fixture
def history() -> Iterator[AsyncMock]:
    mock = AsyncMock(return_value=_frame())
    with (
        patch.object(mod.market_data_service, "get_history_df", mock),
        patch.object(mod, "_history_cache", BoundedCache(max_size=10)),
    ):
        yield mock


async def _load() -> Any:
    return await mod.load_tier2_daily_bars("NVDA", TRADE_DATE)


async def test_loads_bars_oldest_first(history: AsyncMock) -> None:
    bars = await _load()
    assert bars is not None
    assert bars.dates[-1] == PREV_DAY
    assert list(bars.dates) == sorted(bars.dates)
    assert len(bars.closes) == len(bars.lows) == len(bars.dates) == 70
    assert bars.closes[0] == 100.0 and bars.lows[0] == 99.0
    history.assert_awaited_once_with("NVDA", period="1y", interval="1d")


async def test_trade_date_bar_excluded(history: AsyncMock) -> None:
    history.return_value = _frame(71, end=TRADE_DATE)
    bars = await _load()
    assert bars is not None
    assert bars.dates[-1] == PREV_DAY
    assert len(bars.dates) == 70


async def test_stale_last_bar_none(history: AsyncMock) -> None:
    history.return_value = _frame(end=date(2026, 12, 24))
    assert await _load() is None


async def test_short_history_none(history: AsyncMock) -> None:
    history.return_value = _frame(62)
    assert await _load() is None
    history.return_value = _frame(63)
    assert await _load() is not None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -5.0])
async def test_invalid_close_none(history: AsyncMock, bad: float) -> None:
    frame = _frame()
    frame.iloc[10, frame.columns.get_loc("Close")] = bad
    history.return_value = frame
    assert await _load() is None


async def test_invalid_low_kept_as_none(history: AsyncMock) -> None:
    frame = _frame()
    frame.iloc[-1, frame.columns.get_loc("Low")] = float("nan")
    frame.iloc[-2, frame.columns.get_loc("Low")] = 0.0
    history.return_value = frame
    bars = await _load()
    assert bars is not None
    assert bars.lows[-2:] == (None, None)
    assert bars.lows[0] == 99.0


async def test_missing_low_column(history: AsyncMock) -> None:
    history.return_value = _frame()[["Close"]]
    bars = await _load()
    assert bars is not None
    assert set(bars.lows) == {None}


async def test_empty_frame_none(history: AsyncMock) -> None:
    history.return_value = pd.DataFrame()
    assert await _load() is None


async def test_exception_none(
    history: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    history.side_effect = RuntimeError("boom")
    assert await _load() is None
    assert "boom" in caplog.text


@pytest.mark.parametrize("offset,usable", [(-1.0, False), (3600.0, True)])
async def test_history_cache_expiry(
    history: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    offset: float,
    usable: bool,
) -> None:
    mod._history_cache[("NVDA", "1y", "1d")] = (_frame(), time.time() + offset)
    assert (await _load() is not None) is usable
    assert ("快取已到期" in caplog.text) is not usable


async def test_partial_bar_matrix_and_loader_agree(history: AsyncMock) -> None:
    """盤中含當日未完成 K 棒時，真實矩陣與載入器取同一根已收盤日線。"""
    start = date(2025, 1, 2)
    days = market_time.nyse_calendar.valid_days(start_date=start, end_date=TRADE_DATE)
    index = pd.DatetimeIndex(days).tz_localize(None)
    assert index[-1].date() == TRADE_DATE
    closes = [100.0 + 0.1 * i for i in range(len(index))]
    closes[-1] += 3.0  # 當日未完成 K 棒，與前一日收盤明顯不同
    frame = pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 2.0 for c in closes],
            "Low": [c - 2.0 for c in closes],
            "Close": closes,
            "Volume": [1_000_000] * len(index),
        },
        index=index,
    )
    history.return_value = frame

    matrix = timeframes.build_matrix(
        frame,
        None,
        None,
        datetime(2026, 12, 29, 11, 30),
        timeframes._session_ordinals(start, TRADE_DATE),
    )
    bars = await _load()

    assert bars is not None
    assert matrix["D"].bar_ts[:10] == bars.dates[-1].isoformat()
    assert matrix["D"].last_close == bars.closes[-1]
    signal, reason = evaluate_tier2_signal(
        matrix, bars=bars, atr_1d=4.0, spot=bars.closes[-1]
    )
    assert signal is not None, reason


async def test_validated_frame_public(history: AsyncMock) -> None:
    history.return_value = _frame(71, end=TRADE_DATE)
    frame = await mod.load_validated_daily_frame("NVDA", TRADE_DATE)
    assert frame is not None
    assert frame.index[-1].date() == PREV_DAY and len(frame) == 70
    history.return_value = _frame(70, end=date(2026, 12, 24))
    assert await mod.load_validated_daily_frame("NVDA", TRADE_DATE) is None
