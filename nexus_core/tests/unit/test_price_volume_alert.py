"""Unit tests for shared 15-minute confirmed bar utilities."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import market_time
from market_analysis.price_volume_alert import (
    Confirmed15mBar,
    get_confirmed_15m_bar,
    trim_to_confirmed_15m_bars,
)


def _make_15m_df(
    last_bar_age_minutes: float,
    num_bars: int = 22,
    last_close: float = 100.0,
    last_volume: float = 1000.0,
    lookback_volume: float = 100.0,
) -> pd.DataFrame:
    """建立一份 15 分鐘 K 線 DataFrame，最後一根的「起始時間」在
    `last_bar_age_minutes` 分鐘前，其餘全部往前推 15 分鐘一根。
    """
    now_naive = datetime.now(market_time.ny_tz).replace(tzinfo=None)
    last_bar_start = now_naive - timedelta(minutes=last_bar_age_minutes)
    idx = [last_bar_start - timedelta(minutes=15 * i) for i in range(num_bars)][::-1]

    closes = [50.0] * (num_bars - 1) + [last_close]
    volumes = [lookback_volume] * (num_bars - 1) + [last_volume]

    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes,
            "Low": closes,
            "Close": closes,
            "Volume": volumes,
        },
        index=pd.DatetimeIndex(idx),
    )


# ============================================================================
# 1. get_confirmed_15m_bar — bar-completeness tests
# ============================================================================


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_excludes_forming_bar() -> None:
    """盤中查詢時，最後一根尚未收盤 (起始時間 + 15分 > 現在)，應改用倒數第二根。"""
    df = _make_15m_df(
        last_bar_age_minutes=5,  # 5 分鐘前開始，尚未收盤
        last_close=999.0,
        last_volume=999999.0,
    )

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is not None
    # 應使用倒數第二根 (bar_time == df.index[-2])，不可用尚在成型的最後一根
    assert bar.bar_time == df.index[-2].to_pydatetime()
    assert bar.close == 50.0
    assert bar.close != 999.0


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_uses_last_bar_when_closed() -> None:
    """最後一根起始時間 + 15分 已過去，代表已收盤，應直接使用最後一根。"""
    df = _make_15m_df(
        last_bar_age_minutes=20,  # 20 分鐘前開始，已收盤
        last_close=123.45,
        last_volume=5000.0,
        lookback_volume=1000.0,
    )

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is not None
    assert bar.bar_time == df.index[-1].to_pydatetime()
    assert bar.close == 123.45
    assert bar.volume == 5000.0
    assert bar.avg_volume == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_force_refresh_used() -> None:
    """必須繞過快取，確保排程不會拿到過期資料。"""
    df = _make_15m_df(last_bar_age_minutes=20)

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        await get_confirmed_15m_bar("AAPL")

    mock_hist.assert_called_once()
    _, kwargs = mock_hist.call_args
    assert kwargs["force_refresh"] is True
    assert kwargs["interval"] == "15m"


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_insufficient_data_returns_none() -> None:
    """資料不足 20+2 根時應回傳 None，不誤判。"""
    df = _make_15m_df(last_bar_age_minutes=20, num_bars=10)

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_empty_df_returns_none() -> None:
    """空 DataFrame (抓取失敗/無資料) 應回傳 None。"""
    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = pd.DataFrame()
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_fetch_exception_returns_none() -> None:
    """抓取拋出例外應被攔截並回傳 None，而非讓例外向外傳遞。"""
    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.side_effect = Exception("network error")
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


# ----------------------------------------------------------------------
# trim_to_confirmed_15m_bars：get_confirmed_15m_bar 與 dynamic_rollover
# 左側鐵律/Regime 分類器共用的單一「已收盤 K 棒」截斷定義
# ----------------------------------------------------------------------


def test_trim_to_confirmed_15m_bars_drops_forming_last_bar() -> None:
    """最後一根仍在成型 (起始時間距今未滿 15 分鐘) 時必須被截掉。"""
    df = _make_15m_df(last_bar_age_minutes=5.0, num_bars=22)
    trimmed = trim_to_confirmed_15m_bars(df)
    assert trimmed is not None
    assert len(trimmed) == len(df) - 1
    assert trimmed.index[-1] == df.index[-2]


def test_trim_to_confirmed_15m_bars_keeps_closed_last_bar() -> None:
    """最後一根已收盤時應原樣保留，不得誤砍一根。"""
    df = _make_15m_df(last_bar_age_minutes=20.0, num_bars=22)
    trimmed = trim_to_confirmed_15m_bars(df)
    assert trimmed is not None
    assert len(trimmed) == len(df)
    assert trimmed.index[-1] == df.index[-1]


def test_trim_to_confirmed_15m_bars_non_datetime_index_fails_safe() -> None:
    """索引非日期型別時無從判定收盤狀態，一律 fail-safe 回傳 None，而非退回
    「假設已收盤」讓成型中的 K 棒重新溜進判定。"""
    df = pd.DataFrame({"Close": [1.0] * 25, "Volume": [1.0] * 25})
    assert trim_to_confirmed_15m_bars(df) is None


def test_trim_to_confirmed_15m_bars_insufficient_bars_returns_none() -> None:
    """截斷後不足 20 根回看均量基準時回傳 None。"""
    df = _make_15m_df(last_bar_age_minutes=5.0, num_bars=21)
    assert trim_to_confirmed_15m_bars(df) is None


# ============================================================================
# Alpaca 串流資料來源分派 (影子比對)
# ============================================================================


def _stream_bar(symbol: str) -> Confirmed15mBar:
    return Confirmed15mBar(
        symbol=symbol,
        bar_time=datetime(2026, 9, 22, 10, 0),
        close=777.0,
        volume=9000.0,
        avg_volume=1000.0,
    )


@pytest.mark.asyncio
async def test_shadow_mode_decides_with_yfinance_even_when_stream_has_bar() -> None:
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=_stream_bar("AAPL"),
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")
    assert bar is not None
    assert bar.close != 777.0
    mock_hist.assert_called_once()


def test_stream_bar_conversion_is_tz_naive_eastern() -> None:
    from datetime import timezone

    from market_analysis.price_volume_alert import get_confirmed_15m_bar_from_stream
    from market_analysis.stream_bars import Bar15m

    start = datetime(2026, 9, 22, 14, 0, tzinfo=timezone.utc)
    fake = MagicMock()
    fake.get_confirmed_15m_bar.return_value = (
        Bar15m(start=start, open=1.0, high=2.0, low=0.5, close=1.5, volume=300.0),
        100.0,
    )
    with patch("services.alpaca_stream_service.get_stream_service", return_value=fake):
        bar = get_confirmed_15m_bar_from_stream("AAPL")
    assert bar is not None
    assert bar.bar_time == datetime(2026, 9, 22, 10, 0)
    assert bar.bar_time.tzinfo is None
    assert (bar.volume, bar.avg_volume, bar.close) == (300.0, 100.0, 1.5)


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_extended_uses_prepost_and_skips_stream() -> None:
    """延長／夜盤模式（include_extended=True）應跳過 RTH 串流並傳入 prepost=True。"""
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=_stream_bar("AAPL"),
        ) as mock_stream,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL", include_extended=True)

    mock_stream.assert_not_called()
    mock_hist.assert_called_once_with(
        "AAPL",
        period="5d",
        interval="15m",
        force_refresh=True,
        prepost=True,
    )
    assert bar is not None
    assert bar.close != 777.0


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_default_preserves_history_signature() -> None:
    """預設 include_extended=False 時應維持原有 get_history_df 呼叫簽名（不傳 prepost）。"""
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=None,
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    mock_hist.assert_called_once_with(
        "AAPL",
        period="5d",
        interval="15m",
        force_refresh=True,
    )
    assert bar is not None
