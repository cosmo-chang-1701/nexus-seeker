"""Unit tests for the 15m Microstructure (15分鐘微觀結構) fields in 標的分析中心."""

from datetime import datetime, timedelta
from typing import Any, Dict
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

import market_time
from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.price_volume_alert import (
    Confirmed15mBar,
    get_confirmed_15m_bar,
)


def _get_embed_text(embed: Any) -> str:
    parts: list[str] = [str(embed.description or "")]
    for field in getattr(embed, "fields", []):
        parts.append(str(field.name))
        parts.append(str(field.value))
    return "\n".join(parts)


def test_15m_microstructure_degraded_when_bar_none() -> None:
    data: Dict[str, Any] = {
        "symbol": "AAPL",
        "bar_15m": None,
    }
    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)
    assert "15m 量比" in text.split("欄位已折疊")[1]
    assert "15m 量比 " not in text.split("欄位已折疊")[0]


def test_15m_microstructure_omitted_when_no_15m_in_data() -> None:
    """測試當 data 完全沒有任何 15m 相關鍵值時，不破壞舊有調用端。"""
    data: Dict[str, Any] = {
        "symbol": "AAPL",
    }

    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)

    assert "⏱️ 15分鐘微觀結構 (15m Microstructure)" not in text


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_populates_ohlc() -> None:
    """測試 get_confirmed_15m_bar 確實填入 open, high, low, close 數值。"""
    now_naive = datetime.now(market_time.ny_tz).replace(tzinfo=None)
    last_bar_start = now_naive - timedelta(minutes=20)
    idx = [last_bar_start - timedelta(minutes=15 * i) for i in range(25)][::-1]

    opens = [100.0] * 24 + [378.10]
    highs = [101.0] * 24 + [380.46]
    lows = [99.0] * 24 + [377.90]
    closes = [100.5] * 24 + [378.87]
    volumes = [500.0] * 24 + [1420500.0]

    df = pd.DataFrame(
        {
            "Open": opens,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": volumes,
        },
        index=pd.DatetimeIndex(idx),
    )

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("QQQ")

    assert bar is not None
    assert bar.open == 378.10
    assert bar.high == 380.46
    assert bar.low == 377.90
    assert bar.close == 378.87
    assert bar.volume == 1420500.0
    assert bar.avg_volume == 500.0


def test_15m_microstructure_zero_or_nan_prices_handled_safely() -> None:
    data: Dict[str, Any] = {
        "symbol": "TSLA",
        "bar_15m": {
            "open": 0.0,
            "high": float("nan"),
            "low": 0.0,
            "close": 200.0,
            "volume": 50000.0,
            "avg_volume": 40000.0,
        },
    }
    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)
    assert "nan" not in text.lower()


def test_15m_microstructure_zero_sma20_yields_missing_status() -> None:
    data: Dict[str, Any] = {
        "symbol": "COIN",
        "open_15m": 250.0,
        "high_15m": 255.0,
        "low_15m": 249.0,
        "close_15m": 252.0,
        "volume_15m": 100000.0,
        "volume_15m_sma20": 0.0,
    }
    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)
    assert "15m 量比" in text.split("欄位已折疊")[1]
    assert "inf" not in text.lower()


def test_confirmed_15m_bar_none_ohlc_defaults() -> None:
    """測試 Confirmed15mBar 預設 open, high, low 為 None，向後相容舊有建構語法。"""
    bar = Confirmed15mBar(
        symbol="AMD",
        bar_time=datetime.now(),
        close=150.0,
        volume=10000.0,
        avg_volume=8000.0,
    )
    assert bar.open is None
    assert bar.high is None
    assert bar.low is None


def test_15m_atr_and_session_vwap_displayed_with_values() -> None:
    data: Dict[str, Any] = {
        "symbol": "QQQ",
        "price": 378.87,
        "quote": {"c": 378.87},
        "bar_15m": None,
        "atr_15m": 3.47,
        "session_vwap": 376.20,
    }
    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)
    assert "ATR₁₅ₘ $3.47" in text
    # 全表價差統一為 (target−spot)/spot：(376.20 − 378.87) / 378.87 = −0.70%
    assert "VWAP $376.20 (-0.70%)" in text


def test_15m_atr_and_session_vwap_degraded_when_missing() -> None:
    data: Dict[str, Any] = {
        "symbol": "AAPL",
        "bar_15m": None,
        "atr_15m": 0.0,
        "session_vwap": 0.0,
    }
    embed = create_tactical_symbol_embed(data)
    text = _get_embed_text(embed)
    assert "ATR₁₅ₘ $0.00" not in text
    assert "VWAP $0.00" not in text
