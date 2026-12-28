"""浮盈加碼 65m 資料載入器測試。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd

from services.pyramid_add_service import M65Hold, load_m65_hold

_HISTORY = "services.pyramid_add_service.market_data_service.get_history_df"


def _day(day: str, price: float, bars: int = 78) -> pd.DataFrame:
    """自 09:30 起的 5m K 線（tz-naive 美東）。"""
    start = datetime.fromisoformat(f"{day} 09:30")
    index = pd.DatetimeIndex([start + timedelta(minutes=5 * i) for i in range(bars)])
    return pd.DataFrame(
        {
            "Open": price,
            "High": price,
            "Low": price,
            "Close": price,
            "Volume": 1000.0,
        },
        index=index,
    )


def _history(today_bars: int = 26, days: int = 4) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-15", periods=days)
    frames = [_day(d.date().isoformat(), 100.0) for d in dates]
    frames.append(_day("2026-12-16", 110.0, today_bars))
    return pd.concat(frames)


def _load(df: Any, now: datetime) -> Optional[M65Hold]:
    async def run() -> Optional[M65Hold]:
        with patch(_HISTORY, AsyncMock(return_value=df)):
            return await load_m65_hold("BE", now)

    return asyncio.run(run())


def test_fetch_arguments_and_values() -> None:
    async def run() -> Optional[M65Hold]:
        with patch(_HISTORY, AsyncMock(return_value=_history())) as fetch:
            got = await load_m65_hold("BE", datetime(2026, 12, 16, 11, 45))
            fetch.assert_awaited_once_with(
                "BE", period="1mo", interval="5m", force_refresh=True
            )
            return got

    got = asyncio.run(run())
    assert got is not None and got.close == 110.0
    # 24 根昨日以前的 100 加今日兩根 110
    assert got.ema8 is not None and 100.0 < got.ema8 < 110.0


def test_unconfirmed_last_bar_ignored() -> None:
    df = _history(today_bars=16)
    df.iloc[-3:, df.columns.get_loc("Close")] = 500.0  # 10:35 起的未收盤 65m 棒
    got = _load(df, datetime(2026, 12, 16, 10, 50))
    assert got is not None and got.close == 110.0


def test_ema_needs_24_bars() -> None:
    got = _load(_history(days=3), datetime(2026, 12, 16, 10, 45))
    assert got == M65Hold(110.0, None)


def test_lagging_5m_data_returns_none() -> None:
    now = datetime(2026, 12, 16, 11, 0)
    # 09:30 那根 65m 依時鐘已收盤，但 5m 只到 10:00 或 10:25
    assert _load(_history(today_bars=7), now) is None
    assert _load(_history(today_bars=12), now) is None
    # 到 10:30（起始 + 60 分鐘）才算完整
    assert _load(_history(today_bars=13), now) is not None


def test_missing_or_nan_last_5m_bar_returns_none() -> None:
    now = datetime(2026, 12, 16, 11, 0)
    last = pd.Timestamp("2026-12-16 10:30")
    assert _load(_history().drop(index=last), now) is None
    df = _history()
    df.loc[last, "Close"] = float("nan")
    assert _load(df, now) is None


def test_stale_bar_returns_none() -> None:
    df = _history()  # 今日 5m 到 11:35
    assert _load(df, datetime(2026, 12, 16, 11, 45)) is not None
    # 11:45 起的棒在 12:50 應已收盤，資料未到即視為過期
    assert _load(df, datetime(2026, 12, 16, 12, 50)) is None
    assert _load(df, datetime(2026, 12, 16, 15, 15)) is None


def test_only_yesterday_bars_returns_none() -> None:
    df = _history(today_bars=0)
    assert _load(df, datetime(2026, 12, 16, 11, 45)) is None
    # 今日第一根尚未收盤
    assert _load(_history(today_bars=6), datetime(2026, 12, 16, 10, 0)) is None


def test_empty_or_error_returns_none() -> None:
    now = datetime(2026, 12, 16, 11, 45)
    assert _load(pd.DataFrame(), now) is None
    assert _load(None, now) is None

    async def run() -> Optional[M65Hold]:
        with patch(_HISTORY, AsyncMock(side_effect=RuntimeError("boom"))):
            return await load_m65_hold("BE", now)

    assert asyncio.run(run()) is None
