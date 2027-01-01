from typing import Any
import pytest
import math
import pandas as pd
import sqlite3
from unittest.mock import AsyncMock, patch, MagicMock
from market_analysis.sentiment_engine import SentimentEngine, _iv_cache
from models.quant import IVMetrics
import config
import contextlib
import market_time

# Test Suite for Implied Volatility and IV Rank Calculations


@contextlib.contextmanager
def _patch_live_iv(live_iv: dict[str, Any]) -> Any:
    """以「單一履約價 = 現價」的期權鏈模擬盤中即時 IV。

    IV 定義已統一為期權鏈 (OI+量)/距離 加權 IV (不再讀 yfinance ticker.info)；
    單一合約時加權 IV 恰等於該合約 IV。`live_iv["iv"]` 可在測試中途修改。
    """

    async def _chain(symbol: str, expiry: Any, *a: Any, **k: Any) -> Any:
        if live_iv.get("iv") is None:
            return None
        chain = MagicMock()
        chain.calls = pd.DataFrame(
            {
                "strike": [live_iv.get("spot", 100.0)],
                "impliedVolatility": [live_iv["iv"]],
            }
        )
        chain.puts = pd.DataFrame()
        return chain

    with patch("yfinance.Ticker") as m_ticker, patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=["2099-06-19"],
    ), patch("services.market_data_service.get_option_chain", side_effect=_chain):
        yield m_ticker


@pytest.fixture(autouse=True)
def clear_iv_cache() -> Any:
    _iv_cache.clear()
    with patch("database.cache.get_kv_cache", return_value=None), patch(
        "database.cache.get_kv_cache_with_age", return_value=(None, None)
    ), patch("database.cache.save_kv_cache", new_callable=AsyncMock):
        yield
    _iv_cache.clear()


@pytest.mark.asyncio
async def test_save_and_get_last_stored_iv() -> None:
    """Verify that IV values can be saved to and retrieved from the database."""
    symbol = "TEST_SAVE"
    # Ensure any previous records are cleared
    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()

    # Save a record
    older_day, newer_day = market_time.get_recent_trading_dates(2)
    await SentimentEngine.save_historical_iv(symbol, 0.45, older_day)

    # Retrieve last stored IV
    last_iv = SentimentEngine.get_last_stored_iv(symbol)
    assert last_iv == pytest.approx(0.45)

    # Save a newer record and verify retrieve gets the newest one
    await SentimentEngine.save_historical_iv(symbol, 0.50, newer_day)
    last_iv = SentimentEngine.get_last_stored_iv(symbol)
    assert last_iv == pytest.approx(0.50)

    # Clean up
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
@pytest.mark.slow
async def test_fetch_and_calculate_iv_metrics_success() -> None:
    """Test fetch_and_calculate_iv_metrics when yfinance successfully returns impliedVolatility."""
    live_iv: dict[str, Any] = {"iv": None, "spot": 100.0}
    symbol = "TEST_SUCCESS"

    mock_quote = {"c": 100.0}
    mock_info = {"impliedVolatility": 0.40}

    # 252 days of historical data for HV
    dates = pd.date_range(end="2026-05-21", periods=252, freq="D")
    df_hist = pd.DataFrame(
        {"Close": [100.0 + i * 0.1 for i in range(252)]}, index=dates
    )

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, _patch_live_iv(live_iv), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=True
    ):
        m_quote.return_value = mock_quote
        m_hist.return_value = df_hist

        # Mock yfinance.Ticker info
        live_iv["iv"] = mock_info["impliedVolatility"]

        # Calculate (with default min_history_records=60, empty DB returns None for iv_rank)
        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert isinstance(metrics, IVMetrics)
        assert metrics.symbol == symbol
        assert metrics.current_iv == pytest.approx(0.40)
        assert metrics.expected_move_weekly == pytest.approx(
            100.0 * 0.40 * math.sqrt(7.0 / 365.0)
        )
        assert metrics.iv_rank is None
        assert metrics.iv_percentile is None
        assert metrics.iv_status == "Normal"

        # min_history_records=1 時母體只有今日一筆 (高=低)：IVR 無定義，仍為 None
        _iv_cache.clear()
        metrics_single = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )
        assert metrics_single.iv_rank is None
        assert metrics_single.iv_percentile is None


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_cache() -> None:
    """Verify that cached IV metrics are returned without executing logic again."""
    live_iv: dict[str, Any] = {"iv": None, "spot": 150.0}
    symbol = "TEST_CACHE"

    mock_quote = {"c": 150.0}
    mock_info = {"impliedVolatility": 0.25}

    # Mock data to return
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, _patch_live_iv(live_iv), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=True
    ):
        m_quote.return_value = mock_quote
        m_hist.return_value = pd.DataFrame()

        live_iv["iv"] = mock_info["impliedVolatility"]

        # First call
        metrics1 = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        # Modify the mock responses to verify they aren't called again
        m_quote.side_effect = Exception("Should not be called")

        # Second call should fetch from cache
        metrics2 = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert metrics1.current_iv == metrics2.current_iv
        assert metrics1.expected_move_weekly == metrics2.expected_move_weekly


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_fallback_option_chain() -> None:
    """Test ATM option chain impliedVolatility fallback when ticker.info doesn't return it."""
    symbol = "TEST_FALLBACK_OPT"

    mock_quote = {"c": 100.0}
    mock_info: dict[str, Any] = {}  # Empty yfinance info  # type: ignore

    # Mock expiries and option chain
    mock_expiries = ["2099-06-19"]

    calls_df = pd.DataFrame(
        {
            "strike": [95.0, 100.0, 105.0],
            "impliedVolatility": [0.35, 0.38, 0.32],  # ATM at 100.0 is 0.38
        }
    )

    class MockChain:
        def __init__(self, calls: Any):
            self.calls = calls
            self.puts = pd.DataFrame()

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch("yfinance.Ticker") as m_ticker, patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as m_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as m_chain, patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=True
    ):
        m_quote.return_value = mock_quote
        m_expiries.return_value = mock_expiries
        m_chain.return_value = MockChain(calls_df)
        m_hist.return_value = pd.DataFrame()

        mock_ticker_instance = MagicMock()
        mock_ticker_instance.info = mock_info
        m_ticker.return_value = mock_ticker_instance

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert metrics.current_iv == pytest.approx(0.36875)
        assert metrics.expected_move_weekly == pytest.approx(
            100.0 * 0.36875 * math.sqrt(7.0 / 365.0)
        )


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_fallback_db() -> None:
    """Test database fallback when both yfinance and options chain fail."""
    symbol = "TEST_FALLBACK_DB"

    mock_quote = {"c": 80.0}
    mock_info = {}  # type: ignore

    # Save a record in DB to trigger DB fallback
    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    await SentimentEngine.save_historical_iv(
        symbol, 0.28, market_time.get_recent_trading_dates(2)[0]
    )

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch("yfinance.Ticker") as m_ticker, patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as m_expiries, patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist:
        m_quote.return_value = mock_quote
        m_expiries.return_value = []  # No expiries, forcing DB check
        m_hist.return_value = pd.DataFrame()

        mock_ticker_instance = MagicMock()
        mock_ticker_instance.info = mock_info
        m_ticker.return_value = mock_ticker_instance

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert metrics.current_iv == pytest.approx(0.28)

    # Clean up DB
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_fallback_hv() -> None:
    """Test Historical Volatility fallback when yfinance, options chain, and DB have no data."""
    symbol = "TEST_FALLBACK_HV"

    mock_quote = {"c": 50.0}
    mock_info = {}  # type: ignore

    # 30 days of stock history with simple return values
    dates = pd.date_range(end="2026-05-21", periods=30, freq="D")
    prices = [50.0]
    for _ in range(29):
        # random-ish walk but deterministic: alternate +/- 1%
        prices.append(prices[-1] * (1.01 if len(prices) % 2 == 0 else 0.99))

    df_hist = pd.DataFrame({"Close": prices}, index=dates)

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch("yfinance.Ticker") as m_ticker, patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as m_expiries, patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist:
        m_quote.return_value = mock_quote
        m_expiries.return_value = []

        # First call to get_history_df is for fallback 1mo, second call is for 1y history
        m_hist.side_effect = [df_hist, df_hist]

        mock_ticker_instance = MagicMock()
        mock_ticker_instance.info = mock_info
        m_ticker.return_value = mock_ticker_instance

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert metrics.current_iv > 0.0
        assert metrics.expected_move_weekly > 0.0
        # [ISS-06] When only HV fallback is used and DB has no IV data, iv_rank is None
        assert metrics.iv_rank is None


@pytest.mark.asyncio
async def test_iv_context_expected_move_uses_previous_close() -> None:
    from market_analysis.sentiment.iv_metrics import IVContext

    metrics = IVMetrics(
        symbol="AVGO",
        current_iv=0.42,
        iv_rank=55.0,
        iv_percentile=58.0,
        expected_move_weekly=14.18,
        iv_status="Normal",
        is_premarket=False,
        iv_source="LIVE_IV",
        reference_spot_price=394.08,
    )

    context = await IVContext.get_expected_move(
        "AVGO",
        quote={"c": 394.08, "pc": 388.69},
        iv_metrics=metrics,
    )

    assert context["reference_price"] == pytest.approx(388.69)
    assert context["expected_move_lower"] == pytest.approx(374.51, abs=0.01)
    assert context["expected_move_upper"] == pytest.approx(402.87, abs=0.01)


@pytest.mark.asyncio
async def test_iv_term_structure_guard_on_tiny_far_iv() -> None:
    from market_analysis.sentiment.iv_metrics import _calculate_iv_term_structure

    class MockChain:
        def __init__(self, calls: Any, puts: Any) -> None:
            self.calls = calls
            self.puts = puts

    near_calls = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.45]})
    near_puts = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.43]})
    far_calls = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.009]})
    far_puts = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.008]})

    with patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=["2026-07-10", "2026-08-21"],
    ), patch(
        "services.market_data_service.get_option_chain",
        new_callable=AsyncMock,
        side_effect=[
            MockChain(near_calls, near_puts),
            MockChain(far_calls, far_puts),
        ],
    ):
        status, ratio = await _calculate_iv_term_structure("TEST_TERM_GUARD", 100.0)

    assert status is None
    assert ratio is None


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_failure_graceful_degrade() -> None:
    """Test that engine gracefully returns degraded default model on complete failure."""
    symbol = "TEST_FAILURE"

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote:
        m_quote.side_effect = Exception("Market data service unavailable")

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert isinstance(metrics, IVMetrics)
        assert metrics.symbol == symbol
        assert metrics.current_iv is None
        assert metrics.iv_rank is None
        assert metrics.iv_percentile is None
        assert metrics.expected_move_weekly is None
        assert metrics.iv_status == "Normal"


@pytest.mark.asyncio
@pytest.mark.slow
async def test_iv_rank_flat_window_is_unknown() -> None:
    """數據正確性 L5：窗口 IV 高=低時 IVR 無定義，回 None 而非補 50。"""
    live_iv: dict[str, Any] = {"iv": 0.30, "spot": 100.0}
    symbol = "TEST_FLAT"

    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()

    past_days = [
        d
        for d in market_time.get_recent_trading_dates(6)
        if d < market_time.datetime.now(market_time.ny_tz).strftime("%Y-%m-%d")
    ][-3:]
    for d in past_days:
        await SentimentEngine.save_historical_iv(symbol, 0.30, d)

    with patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ), _patch_live_iv(live_iv), patch(
        "services.market_data_service.get_history_df",
        new_callable=AsyncMock,
        return_value=pd.DataFrame(),
    ), patch("market_analysis.sentiment.iv_metrics.is_market_open", return_value=True):
        # 母體 [0.30, 0.30, 0.30] + 今日 0.30 → high == low → IVR 無定義
        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

    assert metrics.current_iv == pytest.approx(0.30)
    assert metrics.iv_rank is None
    assert metrics.iv_percentile is None


@pytest.mark.asyncio
@pytest.mark.slow
async def test_iv_rank_and_percentile_math() -> None:
    """Explicitly verify IV Rank and IV Percentile calculations with specific test values."""
    live_iv: dict[str, Any] = {"iv": None, "spot": 100.0}
    symbol = "TEST_MATH"

    mock_quote = {"c": 100.0}
    mock_info = {"impliedVolatility": 0.40}  # current IV = 40%

    # Store historical database values: 0.20, 0.30, 0.50, 0.60
    # Current IV is 0.40.
    # Total set is [0.20, 0.30, 0.40, 0.50, 0.60] (includes current IV)
    # IV Rank: ((0.40 - 0.20) / (0.60 - 0.20)) * 100 = 50.0%
    # IV Percentile: (values < 0.40) is {0.20, 0.30} (count = 2).
    # Total count = 5. (2 / 5) * 100 = 40.0%

    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()

    # IV Rank 母體以「最近 252 個交易日」定義 (非交易日列會被排除)，故以
    # 最近 4 個已過交易日寫入，避免測試日期落在週末或窗口之外。
    past_days = [
        d
        for d in market_time.get_recent_trading_dates(6)
        if d < market_time.datetime.now(market_time.ny_tz).strftime("%Y-%m-%d")
    ][-4:]
    for iv_val, d in zip((0.20, 0.30, 0.50, 0.60), past_days):
        await SentimentEngine.save_historical_iv(symbol, iv_val, d)

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, _patch_live_iv(live_iv), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=True
    ):
        m_quote.return_value = mock_quote
        m_hist.return_value = pd.DataFrame()  # empty so we only use DB data

        live_iv["iv"] = mock_info["impliedVolatility"]

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

        assert metrics.iv_rank == pytest.approx(50.0)
        assert metrics.iv_percentile == pytest.approx(40.0)
        assert metrics.iv_status == "Normal"  # 50% is Normal (30-70)

        # Test status boundary low (< 30)
        # If current IV is 0.25 (range 0.20 to 0.60).
        # Rank: ((0.25 - 0.20) / (0.60 - 0.20)) * 100 = 12.5%
        # Status should be "Low"
        live_iv["iv"] = 0.25
        _iv_cache.clear()
        metrics_low = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )
        assert metrics_low.iv_status == "Low"

        # Test status boundary high (70 to 90)
        # If current IV is 0.52 (range 0.20 to 0.60).
        # Rank: ((0.52 - 0.20) / (0.60 - 0.20)) * 100 = 80.0%
        # Status should be "High"
        live_iv["iv"] = 0.52
        _iv_cache.clear()
        metrics_high = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )
        assert metrics_high.iv_status == "High"

        # Test status boundary extreme (> 90)
        # If current IV is 0.58 (range 0.20 to 0.60).
        # Rank: ((0.58 - 0.20) / (0.60 - 0.20)) * 100 = 95.0%
        # Status should be "Extreme"
        live_iv["iv"] = 0.58
        _iv_cache.clear()
        metrics_extreme = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )
        assert metrics_extreme.iv_status == "Extreme"

    # Clean up DB
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_value_error_warning() -> None:
    """Test that a ValueError raised during calculation is handled as warning and returns default
    metrics, with is_premarket reflecting the real market state (not hardcoded True) — a transient
    mid-day failure must not be mislabeled as pre-market."""
    symbol = "TEST_VALUE_ERROR"
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=False
    ):
        m_quote.return_value = {"c": 0.0}
        m_hist.return_value = pd.DataFrame()

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)
        assert isinstance(metrics, IVMetrics)
        assert metrics.symbol == symbol
        assert metrics.current_iv is None
        assert metrics.iv_rank is None
        assert metrics.iv_percentile is None
        assert metrics.expected_move_weekly is None
        assert metrics.iv_status == "Normal"
        assert metrics.is_premarket is True


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_value_error_during_market_hours_not_premarket() -> (
    None
):
    """A ValueError raised while the market is genuinely open must NOT be mislabeled as
    pre-market — is_premarket should track real market state even on the failure path."""
    symbol = "TEST_VALUE_ERROR_MARKET_OPEN"
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=True
    ):
        m_quote.return_value = {"c": 0.0}
        m_hist.return_value = pd.DataFrame()

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)
        assert isinstance(metrics, IVMetrics)
        assert metrics.iv_source == "UNAVAILABLE"
        assert metrics.is_premarket is False


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_premarket_success() -> None:
    """Test pre-market IV calculation falling back to previous day's close in DB."""
    symbol = "TEST_PREMARKET_OK"
    mock_quote = {"c": 120.0}

    # Populate DB with historical records
    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()

    # Pre-populate historical records: low=0.20, high=0.60
    # 以最近 3 個已過交易日寫入 (IV Rank 母體排除非交易日列)
    past_days = [
        d
        for d in market_time.get_recent_trading_dates(5)
        if d < market_time.datetime.now(market_time.ny_tz).strftime("%Y-%m-%d")
    ][-3:]
    await SentimentEngine.save_historical_iv(symbol, 0.20, past_days[0])
    await SentimentEngine.save_historical_iv(symbol, 0.60, past_days[1])
    await SentimentEngine.save_historical_iv(
        symbol, 0.40, past_days[2]
    )  # last stored is 0.40
    conn.commit()

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=False
    ), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist:
        m_quote.return_value = mock_quote
        m_hist.return_value = pd.DataFrame()  # empty to rely on DB values

        _iv_cache.clear()
        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

        assert isinstance(metrics, IVMetrics)
        assert metrics.symbol == symbol
        assert metrics.is_premarket is True
        assert metrics.current_iv == pytest.approx(
            0.40
        )  # should match the last DB record
        # History includes [0.20, 0.60, 0.40] -> min=0.20, max=0.60, current=0.40
        # Rank: ((0.40 - 0.20) / (0.60 - 0.20)) * 100 = 50.0%
        assert metrics.iv_rank == pytest.approx(50.0)

    # Clean up DB
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_fetch_and_calculate_iv_metrics_premarket_degraded() -> None:
    """Test pre-market IV calculation when DB is empty and options data fails, causing graceful degrade."""
    symbol = "TEST_PREMARKET_FAIL"
    mock_quote = {"c": 120.0}

    conn = sqlite3.connect(config.DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open", return_value=False
    ), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch("yfinance.Ticker") as m_ticker:
        m_quote.return_value = mock_quote
        m_hist.return_value = pd.DataFrame()  # empty
        m_ticker.side_effect = Exception("Ticker failure")

        _iv_cache.clear()
        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        assert isinstance(metrics, IVMetrics)
        assert metrics.symbol == symbol
        assert metrics.is_premarket is True
        assert metrics.current_iv is None
        assert metrics.iv_rank is None


@pytest.mark.asyncio
@pytest.mark.slow
async def test_fetch_and_calculate_iv_metrics_premarket_cache_bypassed_when_market_opens() -> (
    None
):
    """Verify that cached pre-market IV metrics are bypassed if the market is now open."""
    live_iv: dict[str, Any] = {"iv": None, "spot": 100.0}
    symbol = "TEST_BYPASS"
    mock_quote = {"c": 100.0}

    # 252 days of historical data for HV
    dates = pd.date_range(end="2026-05-21", periods=252, freq="D")
    df_hist = pd.DataFrame(
        {"Close": [100.0 + i * 0.1 for i in range(252)]}, index=dates
    )

    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as m_quote, _patch_live_iv(live_iv), patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as m_hist, patch(
        "market_analysis.sentiment.iv_metrics.is_market_open"
    ) as m_market_open, patch(
        "market_analysis.sentiment.iv_metrics.get_last_stored_iv",
        return_value=0.40,
    ):
        # 1. First call: Premarket (is_market_open = False)
        m_market_open.return_value = False
        m_quote.return_value = mock_quote
        m_hist.return_value = df_hist

        # Call under premarket conditions
        metrics1 = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)
        assert metrics1.is_premarket is True
        assert metrics1.current_iv == pytest.approx(0.40)

        # 2. Second call: Market open (is_market_open = True)
        m_market_open.return_value = True

        # Mock yfinance.Ticker info to return live IV
        live_iv["iv"] = 0.45

        metrics2 = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)

        # It should bypass cache and fetch the new live IV (0.45)
        assert metrics2.is_premarket is False
        assert metrics2.current_iv == pytest.approx(0.45)


# ---------------------------------------------------------------------------
# A4：盤中 kv IV 快取年齡 > 30 分鐘視為 miss
# ---------------------------------------------------------------------------
def _kv_iv_payload() -> dict:
    from models.quant import IVMetrics

    return IVMetrics(
        symbol="KVAGE",
        current_iv=0.3,
        iv_rank=50.0,
        iv_percentile=50.0,
        reference_spot_price=100.0,
    ).model_dump()


@pytest.mark.parametrize(
    "market_open,age,expect_hit",
    [
        (True, 1801.0, False),
        (True, 1799.0, True),
        (True, None, False),
        (False, 4 * 3600.0, True),
    ],
)
@pytest.mark.asyncio
async def test_kv_iv_cache_age_gate(
    market_open: bool, age: Any, expect_hit: bool
) -> None:
    from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics

    m_expiries = AsyncMock(return_value=[])
    with (
        patch(
            "database.cache.get_kv_cache_with_age",
            return_value=(_kv_iv_payload(), age),
        ),
        patch(
            "market_analysis.sentiment.iv_metrics.is_market_open",
            return_value=market_open,
        ),
        patch(
            "market_analysis.sentiment.iv_metrics.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 100.0},
        ),
        patch(
            "market_analysis.sentiment.iv_metrics.market_data_service.get_all_option_expiries",
            m_expiries,
        ),
    ):
        try:
            result = await fetch_and_calculate_iv_metrics("KVAGE")
        except Exception:
            result = None
    if expect_hit:
        assert result is not None and result.current_iv == pytest.approx(0.3)
        m_expiries.assert_not_called()
    else:
        # 命中 kv 時不會走到重算（盤中重算會先查期權到期日）
        m_expiries.assert_called()


@pytest.mark.parametrize(
    "market_open,age,expected_remaining",
    [
        (True, 1500.0, 300.0),  # 盤中：記憶體到期扣掉 kv 年齡
        (True, 0.0, 1800.0),
        (False, 4 * 3600.0, 1800.0),  # 盤外維持完整 TTL
    ],
)
@pytest.mark.asyncio
async def test_kv_hit_backfills_memory_cache_minus_age(
    market_open: bool, age: float, expected_remaining: float
) -> None:
    from market_analysis.sentiment.cache import _IV_CACHE_TTL, _iv_cache
    from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics

    assert _IV_CACHE_TTL == 1800
    _iv_cache.pop("KVAGE", None)
    with (
        patch(
            "database.cache.get_kv_cache_with_age",
            return_value=(_kv_iv_payload(), age),
        ),
        patch(
            "market_analysis.sentiment.iv_metrics.is_market_open",
            return_value=market_open,
        ),
        patch(
            "market_analysis.sentiment.iv_metrics.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 100.0},
        ),
        patch("market_analysis.sentiment.iv_metrics.time.time", return_value=5000.0),
    ):
        await fetch_and_calculate_iv_metrics("KVAGE")
    _metrics, expiry = _iv_cache["KVAGE"]
    _iv_cache.pop("KVAGE", None)
    assert expiry - 5000.0 == pytest.approx(expected_remaining)


# ---------------------------------------------------------------------------
# 盤中降級 IV 不固定快取、到期日過濾與美東日鍵
# ---------------------------------------------------------------------------
_IVM = "market_analysis.sentiment.iv_metrics"


@contextlib.contextmanager
def _rth_iv_env(expiries: list[str], chain: Any) -> Any:
    """盤中環境：固定現價、到期日清單與期權鏈；回傳 (get_option_chain, save_kv)。"""
    save = AsyncMock()
    chain_mock = AsyncMock(return_value=chain)
    with (
        patch(f"{_IVM}.is_market_open", return_value=True),
        patch(
            f"{_IVM}.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 100.0},
        ),
        patch(
            f"{_IVM}.market_data_service.get_all_option_expiries",
            new_callable=AsyncMock,
            return_value=expiries,
        ),
        patch(f"{_IVM}.market_data_service.get_option_chain", chain_mock),
        patch(
            f"{_IVM}.market_data_service.get_history_df",
            new_callable=AsyncMock,
            return_value=pd.DataFrame(),
        ),
        patch(f"{_IVM}.get_last_stored_iv", return_value=0.4),
        patch(f"{_IVM}.save_historical_iv", new_callable=AsyncMock),
        patch("database.cache.save_kv_cache", save),
    ):
        yield chain_mock, save


def _live_chain() -> Any:
    chain = MagicMock()
    chain.calls = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.3]})
    chain.puts = pd.DataFrame()
    return chain


@pytest.mark.asyncio
async def test_intraday_degraded_iv_not_pinned_in_kv_cache() -> None:
    from market_analysis.sentiment.iv_metrics import (
        _IV_DEGRADED_CACHE_TTL,
        fetch_and_calculate_iv_metrics,
    )

    with _rth_iv_env(["2099-06-19"], None) as (_, save), patch(
        f"{_IVM}.time.time", return_value=5000.0
    ):
        result = await fetch_and_calculate_iv_metrics("DEGR")
    assert result.iv_source == "STORED_IV"
    save.assert_not_called()
    assert _iv_cache["DEGR"][1] == pytest.approx(5000.0 + _IV_DEGRADED_CACHE_TTL)

    # kv 中殘留的降級值盤中不得命中
    _iv_cache.clear()
    with _rth_iv_env(["2099-06-19"], _live_chain()), patch(
        "database.cache.get_kv_cache_with_age",
        return_value=(result.model_dump(), 10.0),
    ):
        refreshed = await fetch_and_calculate_iv_metrics("DEGR")
    assert refreshed.iv_source == "LIVE_IV"


@pytest.mark.asyncio
async def test_live_iv_uses_20pct_prune_and_skips_expired_expiry() -> None:
    from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics

    with _rth_iv_env(["2000-01-07", "2099-06-19", "2099-06-26"], None) as (m, _):
        m.side_effect = lambda sym, expiry, **kw: (
            None if expiry == "2099-06-19" else _live_chain()
        )
        result = await fetch_and_calculate_iv_metrics("PRUNE")
    assert result.iv_source == "LIVE_IV"
    assert result.current_iv_expiry == "2099-06-26"
    live_calls = [c for c in m.call_args_list if c.kwargs.get("prune_pct") == 0.20]
    assert [c.args[1] for c in live_calls] == ["2099-06-19", "2099-06-26"]
    assert all(c.args[1] != "2000-01-07" for c in m.call_args_list)


@pytest.mark.asyncio
async def test_kv_cache_key_uses_ny_tz_date() -> None:
    from datetime import datetime
    from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics

    # 美東 1/1 晚上 = UTC 1/2 凌晨
    ny_now = datetime(2026, 1, 1, 22, 0, tzinfo=market_time.ny_tz)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            if tz is None:
                return datetime(2026, 1, 2, 3, 0)
            return ny_now.astimezone(tz)

    m_get = MagicMock(return_value=(_kv_iv_payload(), 10.0))
    with (
        patch("datetime.datetime", _Clock),
        patch("database.cache.get_kv_cache_with_age", m_get),
        patch(f"{_IVM}.is_market_open", return_value=False),
        patch(
            f"{_IVM}.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 100.0},
        ),
    ):
        await fetch_and_calculate_iv_metrics("KVAGE")
    m_get.assert_called_once_with("iv_metrics_KVAGE_2026-01-01")
