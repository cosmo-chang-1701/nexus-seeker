from typing import Any
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
import pandas as pd
import sqlite3
from datetime import datetime, timedelta
from market_analysis.sentiment_engine import SentimentEngine, _current_week_friday

# 整檔累計約 3.4~3.9 秒且分散在多個 Max Pain／Skew 案例（無單一 >= 1s 的測試），
# 故整檔標記；pre-push 快速子集排除，CI 全量仍執行。
pytestmark = pytest.mark.slow

MOCK_EXPIRY = _current_week_friday().strftime("%Y-%m-%d")
# calculate_skew() 只接受 DTE >= 7 的到期日（避免 0DTE/週選的偏斜值混進同一條
# 百分位序列），且會挑最接近 30 DTE 的一檔，因此 Skew 相關案例需要月選到期日。
MOCK_MONTHLY_EXPIRY = (datetime.now().date() + timedelta(days=30)).strftime("%Y-%m-%d")


@pytest.mark.asyncio
async def test_calculate_skew_full() -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        calls_df = pd.DataFrame(
            {
                "strike": [105, 110, 115],
                "impliedVolatility": [0.18, 0.17, 0.16],
                "volume": [100, 100, 100],
                "openInterest": [100, 100, 100],
            }
        )
        puts_df = pd.DataFrame(
            {
                "strike": [95, 90, 85],
                "impliedVolatility": [0.22, 0.23, 0.24],
                "volume": [100, 100, 100],
                "openInterest": [100, 100, 100],
            }
        )

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        with patch("market_analysis.greeks.calculate_contract_delta") as mock_delta:
            mock_delta.side_effect = [0.35, 0.25, 0.15, -0.35, -0.25, -0.15]

            result = await SentimentEngine.calculate_skew("AAPL")
            assert "skew" in result
            # 真 25-Delta 選檔：Call 取 δ=0.25 的 strike 110 (IV 0.17)、
            # Put 取 δ=-0.25 的 strike 90 (IV 0.23) → (0.23-0.17)*100 = 6.0。
            # 舊的固定 ±5% 代理會選到 strike 110 與 strike 85 (IV 0.24) → 7.0。
            assert result["skew"] == pytest.approx(6.0)
            assert result["state"] != "ERROR"
            assert result["call_delta"] == pytest.approx(0.25)
            assert result["put_delta"] == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_calculate_pcr() -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        mock_expiries.return_value = [MOCK_EXPIRY]

        calls_df = pd.DataFrame(
            {"strike": [100], "openInterest": [100], "volume": [50]}
        )
        puts_df = pd.DataFrame({"strike": [100], "openInterest": [120], "volume": [60]})

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        result = await SentimentEngine.calculate_pcr("AAPL")
        assert result["pcr"] == pytest.approx(1.2)


@pytest.mark.asyncio
async def test_detect_uoa() -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        calls_df = pd.DataFrame(
            {
                "strike": [110],
                "volume": [2000],
                "openInterest": [100],
                "impliedVolatility": [0.25],
                "lastPrice": [1.5],
                "change": [0.2],
                "percentChange": [15.0],
            }
        )
        puts_df = pd.DataFrame({"strike": [90], "volume": [10], "openInterest": [100]})

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        result = await SentimentEngine.detect_uoa("AAPL")
        assert len(result) >= 1
        assert result[0]["type"] == "CALL"
        assert result[0]["ratio"] == 20.0
        assert result[0]["trade_type"] == "BLOCK"
        assert result[0]["oi_change_net"] == 1900

        # Test with explicit columns
        calls_df["trade_type"] = ["SWEEP"]
        calls_df["oi_change_net"] = [123]
        mock_chain.return_value = MockChain(calls_df, puts_df)

        result_explicit = await SentimentEngine.detect_uoa("AAPL")
        assert len(result_explicit) >= 1
        assert result_explicit[0]["trade_type"] == "SWEEP"
        assert result_explicit[0]["oi_change_net"] == 123


@pytest.mark.asyncio
async def test_save_sentiment_history() -> None:
    with patch("sqlite3.connect") as mock_connect:
        mock_conn = MagicMock()
        mock_connect.return_value = mock_conn

        # Test success
        await SentimentEngine.save_sentiment_history("AAPL", "PCR", 0.8)
        mock_conn.cursor().execute.assert_called()

        # Test failure (branch coverage)
        mock_connect.side_effect = Exception("DB Error")
        await SentimentEngine.save_sentiment_history("AAPL", "PCR", 0.8)


@pytest.mark.asyncio
async def test_sentiment_edge_cases() -> None:
    # Test skew with no expiries
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries:
        mock_expiries.return_value = []
        res = await SentimentEngine.calculate_skew("AAPL")
        assert res["error"] == "No option expiries returned"

    # Test skew data insufficient (chain=None)
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain:
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_chain.return_value = None
        res = await SentimentEngine.calculate_skew("AAPL")
        assert res["state"] == "N/A"

    # Test PCR with no expiries
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        mock_expiries.return_value = []
        res = await SentimentEngine.calculate_pcr("AAPL")
        assert res["pcr"] is None

    # Test PCR with chain=None
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_chain.return_value = None
        res = await SentimentEngine.calculate_pcr("AAPL")
        assert res["pcr"] is None

    # Test detect_uoa exception
    with patch(
        "services.market_data_service.get_all_option_expiries",
        side_effect=Exception("API Error"),
    ):
        res = await SentimentEngine.detect_uoa("AAPL")
        assert res == []

    # Test skew spot_price = 0
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_chain.return_value = MagicMock()
        mock_quote.return_value = {"c": 0}
        res = await SentimentEngine.calculate_skew("AAPL")
        assert res["state"] == "N/A"

    # Test skew insufficient OTM options
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        class MockChainShort:
            def __init__(self) -> None:
                self.calls = pd.DataFrame({"strike": [101]})
                self.puts = pd.DataFrame({"strike": [99]})

        mock_chain.return_value = MockChainShort()
        res = await SentimentEngine.calculate_skew("AAPL")
        assert res["state"] == "數據不足"

    # Test PCR with call_vol = 0 (handled)
    # Test detect_uoa with no chain
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_chain.return_value = None
        res = await SentimentEngine.detect_uoa("AAPL")
        assert res == []

    # Test calculate_max_pain exception
    with patch(
        "services.market_data_service.get_all_option_expiries",
        side_effect=Exception("API Error"),
    ):
        res = await SentimentEngine._calculate_max_pain_raw("AAPL")
        assert "error" in res

    # Test skew with missing OTM call (branch 74-75)
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        class MockChainNoCall:
            def __init__(self) -> None:
                self.calls = pd.DataFrame({"strike": []})
                self.puts = pd.DataFrame({"strike": [90], "impliedVolatility": [0.2]})

        mock_chain.return_value = MockChainNoCall()
        res = await SentimentEngine.calculate_skew("AAPL")
        assert res["state"] == "數據不足"

    # Test PCR exception (branch 134-136)
    with patch(
        "services.market_data_service.get_all_option_expiries",
        side_effect=Exception("PCR Error"),
    ), patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        res = await SentimentEngine.calculate_pcr("AAPL")
        assert res["state"] == "ERROR"

    # Test save_sentiment_history failure logs (branch 254-256)
    with patch("sqlite3.connect", side_effect=sqlite3.Error("Conn error")):
        await SentimentEngine.save_sentiment_history("AAPL", "SKEW", 1.0)


@pytest.mark.asyncio
async def test_calculate_max_pain_full() -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        calls_df = pd.DataFrame(
            {"strike": [90, 100, 110], "openInterest": [10, 100, 10]}
        )
        puts_df = pd.DataFrame(
            {"strike": [90, 100, 110], "openInterest": [10, 100, 10]}
        )

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        result = await SentimentEngine.calculate_max_pain("AAPL")
        assert result["max_pain"] == 100


@pytest.mark.asyncio
async def test_calculate_max_pain_split_adjustment() -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch(
        "services.market_data_service.get_stock_splits", new_callable=AsyncMock
    ) as mock_splits:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 80.0}
        # 近期拆股 (5 天前)：鏈上仍殘留未調整 Strike 的同步窗口
        recent_split = pd.Timestamp.now().normalize() - pd.Timedelta(days=5)
        mock_splits.return_value = pd.Series([10.0], index=[recent_split])

        # Pre-split strikes at 800.0 (equivalent to post-split 80.0)
        calls_df = pd.DataFrame(
            {"strike": [700.0, 800.0, 900.0], "openInterest": [10, 100, 10]}
        )
        puts_df = pd.DataFrame(
            {"strike": [700.0, 800.0, 900.0], "openInterest": [10, 100, 10]}
        )

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        result = await SentimentEngine.calculate_max_pain("NVDA")
        # The pre-split strike of 800.0 should be adjusted by dividing by 10.0 to 80.0
        assert result["max_pain"] == 80.0
        assert result["current_price"] == 80.0
        assert result["distance_pct"] == 0.0


@pytest.mark.asyncio
async def test_iv_metrics_cache_invalidation_on_price_deviation() -> None:
    from market_analysis.sentiment_engine import _iv_cache, SentimentEngine
    from models.quant import IVMetrics
    import time

    _iv_cache.clear()

    # 1. Warm cache with ref price = 100.0
    metrics = IVMetrics(
        symbol="TSLA",
        current_iv=0.5,
        iv_rank=40.0,
        iv_percentile=40.0,
        expected_move_weekly=5.0,
        iv_status="Normal",
        is_premarket=False,
        iv_source="LIVE_IV",
        reference_spot_price=100.0,
    )
    _iv_cache["TSLA"] = (metrics, time.time() + 1800)

    # Mock market_data_service.get_quote to return a deviated price, e.g. 103.0 (> 2% deviation)
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries:
        mock_quote.return_value = {"c": 103.0}
        mock_expiries.return_value = []

        res = await SentimentEngine.fetch_and_calculate_iv_metrics("TSLA")
        assert res.iv_rank != 40.0  # it was invalidated!


@pytest.mark.asyncio
async def test_kv_cache_invalidation_on_price_deviation() -> None:
    from market_analysis.sentiment_engine import SentimentEngine
    from database.cache import save_kv_cache
    from datetime import datetime
    from market_time import ny_tz

    today_str = datetime.now(ny_tz).strftime("%Y-%m-%d")
    cache_key = f"iv_metrics_AMD_{today_str}"

    # Save a cached value with ref price = 100.0
    cached_data = {
        "symbol": "AMD",
        "current_iv": 0.5,
        "iv_rank": 40.0,
        "iv_percentile": 40.0,
        "expected_move_weekly": 5.0,
        "iv_status": "Normal",
        "is_premarket": False,
        "iv_source": "LIVE_IV",
        "reference_spot_price": 100.0,
    }
    await save_kv_cache(cache_key, cached_data)

    # Mock get_quote to return 105.0 (> 2% deviation)
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch("market_analysis.sentiment.cache._iv_cache", {}):
        mock_quote.return_value = {"c": 105.0}
        mock_expiries.return_value = []

        res = await SentimentEngine.fetch_and_calculate_iv_metrics("AMD")
        assert res.iv_rank != 40.0  # kv_cache was invalidated!


@pytest.mark.asyncio
async def test_max_pain_anomaly_warning_and_retry() -> None:
    from market_analysis.sentiment_engine import SentimentEngine

    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch(
        "services.market_data_service.check_and_reconcile_max_pain_anomaly",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_anomaly:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        calls_df = pd.DataFrame(
            {
                "strike": [50.0],
                "openInterest": [100.0],
            }  # Max Pain is at 50, which is > 30% away from 100
        )
        puts_df = pd.DataFrame({"strike": [50.0], "openInterest": [100.0]})

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        await SentimentEngine.calculate_max_pain("AAPL")
        # Assert check_and_reconcile_max_pain_anomaly was called
        mock_anomaly.assert_called_once()


@pytest.mark.asyncio
async def test_calculate_max_pain_sqlite_fallback() -> None:
    # Test fallback to SQLite market_cache when raw calculation fails / returns Data_Missing
    with patch(
        "services.market_data_service.get_all_option_expiries",
        side_effect=Exception("API Error"),
    ), patch("database.get_market_cache") as mock_get_cache, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_get_cache.return_value = {
            "symbol": "AAPL",
            "max_pain": 120.0,
            "expected_move_lower": 115.0,
            "expected_move_upper": 125.0,
        }
        mock_quote.return_value = {"c": 100.0}

        result = await SentimentEngine.calculate_max_pain("AAPL")
        assert result["max_pain"] == 120.0
        assert result["is_stale"] is True
        assert result["fallback_source"] == "SQLite"
        assert result["distance_pct"] == pytest.approx(-16.67, abs=0.01)


@pytest.mark.asyncio
async def test_get_expected_move_rebuilds_bounds_from_reference_price() -> None:
    from market_analysis.sentiment.iv_metrics import IVContext

    result = await IVContext.get_expected_move(
        "AAPL",
        quote={"c": 101.0, "pc": 100.0},
        iv_metrics={"expected_move_weekly": 7.25},
    )

    assert result["reference_price"] == 100.0
    assert result["expected_move_weekly"] == 7.25
    assert result["expected_move_lower"] == 92.75
    assert result["expected_move_upper"] == 107.25


@pytest.mark.asyncio
async def test_get_unified_max_pain_sets_circuit_breaker_on_large_deviation() -> None:
    from market_analysis.sentiment.max_pain import get_unified_max_pain

    with patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ), patch("database.get_market_cache", return_value=None), patch(
        "market_analysis.sentiment.max_pain.fetch_and_calculate_iv_metrics",
        new_callable=AsyncMock,
        return_value=MagicMock(expected_move_weekly=5.0),
    ), patch(
        "market_analysis.sentiment.max_pain._calculate_max_pain_raw",
        new_callable=AsyncMock,
        return_value={
            "symbol": "AAPL",
            "expiry": MOCK_EXPIRY,
            "max_pain": 200.0,
            "calculation_mode": "OI",
            "is_degraded": 0,
            "circuit_breaker_triggered": 0,
        },
    ), patch(
        "market_analysis.sentiment.max_pain.IVContext.get_expected_move",
        new_callable=AsyncMock,
        return_value={
            "expected_move_lower": 95.0,
            "expected_move_upper": 105.0,
        },
    ), patch("database.save_market_cache", new_callable=AsyncMock):
        result = await get_unified_max_pain("AAPL", force_refresh=True)

    assert result["max_pain"] is None
    assert result["circuit_breaker_triggered"] is True


@pytest.mark.asyncio
async def test_calculate_max_pain_incomplete_oi_fallback() -> None:
    from market_analysis.sentiment_engine import SentimentEngine

    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        # 12 contracts in total. Only 1 has openInterest > 0.
        # This will trigger the (total_contracts > 10 and active_oi_contracts <= 3) fallback condition
        calls_df = pd.DataFrame(
            {
                "strike": [90.0, 95.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [0.0, 0.0, 200.0, 0.0, 0.0, 0.0],
                "volume": [10.0, 20.0, 100.0, 50.0, 10.0, 5.0],
            }
        )
        puts_df = pd.DataFrame(
            {
                "strike": [90.0, 95.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "volume": [5.0, 10.0, 50.0, 80.0, 15.0, 5.0],
            }
        )

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts

        mock_chain.return_value = MockChain(calls_df, puts_df)

        result = await SentimentEngine.calculate_max_pain("AAPL")

        # [ISS-08] Volume-weighted fallback is prohibited.
        # Insufficient OI returns None for max_pain and marks calculation as degraded.
        assert result["max_pain"] is None
        assert result["is_degraded"] is True


@pytest.mark.asyncio
async def test_iv_fallback_earnings_event_loading_factor() -> None:
    from market_analysis.sentiment_engine import SentimentEngine
    from datetime import datetime, timedelta

    today_dt = datetime.now()
    earnings_date_str = (today_dt + timedelta(days=5)).strftime("%Y-%m-%d")

    # Mock fallback sequence and earnings event within 14 days
    with patch(
        "market_analysis.sentiment.iv_metrics.get_last_stored_iv",
        return_value=0.50,
    ), patch("database.calendar_cache.get_cached_earnings") as mock_earn, patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ), patch(
        "services.market_data_service.get_history_df",
        new_callable=AsyncMock,
        return_value=pd.DataFrame(),
    ), patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=[],
    ), patch("yfinance.Ticker") as mock_ticker, patch(
        "market_time.is_market_open", return_value=True
    ), patch("database.cache.get_kv_cache", return_value=None), patch(
        "market_analysis.sentiment.history_storage.sqlite3.connect"
    ):
        mock_earn.return_value = {"earnings_date": earnings_date_str}
        mock_ticker.return_value.info = {}

        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics("AAPL")
        # Base IV was 0.50. With 1.4x Event Loading Factor, it should be 0.70.
        assert metrics.current_iv == pytest.approx(0.70)
        assert metrics.iv_source == "STORED_IV"


@pytest.mark.asyncio
async def test_detect_uoa_sanity_filters() -> None:
    from market_analysis.sentiment_engine import SentimentEngine

    exp = [MOCK_EXPIRY]

    # Create calls DataFrame containing:
    # 1. Normal trade: volume=1000, OI=100, strike=100 (passes filters)
    # 2. Conservation law violator: volume=100000, OI=100, strike=110 (volume > total_chain_volume)
    # 3. Nominal value violator: volume=25000, OI=10, strike=120, lastPrice=250.0 (volume * price * 100 = 625M > 500M)
    # 4. Deep ITM liquidity outlier: volume=6000, OI=50, strike=80 (vol > 5*OI, spot is 100, Delta is ~1.0 > 0.70)
    calls_df = pd.DataFrame(
        [
            {
                "strike": 100.0,
                "volume": 1000.0,
                "openInterest": 100.0,
                "lastPrice": 1.0,
                "bid": 0.95,
                "ask": 1.05,
                "impliedVolatility": 0.3,
            },
            {
                "strike": 110.0,
                "volume": 100000.0,  # Conservation Law violation (exceeds sum of other volumes)
                "openInterest": 100.0,
                "lastPrice": 1.5,
                "bid": 1.4,
                "ask": 1.6,
                "impliedVolatility": 0.3,
            },
            {
                "strike": 120.0,
                "volume": 25000.0,  # Nominal value = 25000 * 250.0 * 100 = 625M (> 500M)
                "openInterest": 10.0,
                "lastPrice": 250.0,
                "bid": 249.0,
                "ask": 251.0,
                "impliedVolatility": 0.3,
            },
            {
                "strike": 80.0,
                "volume": 6000.0,  # Deep ITM: spot=100, strike=80 (call), Delta=1.0. vol > 5*OI.
                "openInterest": 50.0,
                "lastPrice": 21.0,
                "bid": 20.9,
                "ask": 21.1,
                "impliedVolatility": 0.3,
            },
            {
                "strike": 130.0,
                "volume": 1000.0,  # Zero open interest check
                "openInterest": 0.0,
                "lastPrice": 1.0,
                "bid": 0.95,
                "ask": 1.05,
                "impliedVolatility": 0.3,
            },
        ]
    )

    puts_df = pd.DataFrame([])

    class MockChain:
        def __init__(self, calls: Any, puts: Any):
            self.calls = calls
            self.puts = puts

    mock_chain = MockChain(calls_df, puts_df)

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=exp
    ), patch(
        "services.market_data_service.get_option_chain", return_value=mock_chain
    ), patch(
        "services.market_data_service.get_quote", return_value={"c": 100.0}
    ), patch.object(pd.Series, "sum", return_value=1000.0):
        uoa_results = await SentimentEngine.detect_uoa("MU")

        # Only the normal trade at strike 100 should remain!
        assert len(uoa_results) == 1
        assert uoa_results[0]["strike"] == 100.0


@pytest.mark.asyncio
@patch("services.market_data_service.get_company_profile", new_callable=AsyncMock)
async def test_polymarket_fuzzy_matching_and_odds_format(mock_get_company: Any):  # type: ignore
    from cogs.unified_terminal import find_matching_polymarket_odds

    mock_get_company.return_value = {"name": "Micron Technology, Inc."}

    poly_markets = [
        {
            "question": "Will Micron's Q3 revenue exceed $6.6 billion?",
            "tokens": [
                {"outcome": "Yes", "price": 0.98},
                {"outcome": "No", "price": 0.02},
            ],
        }
    ]

    odds = await find_matching_polymarket_odds("MU", poly_markets)
    assert (
        odds
        == "[Will Micron's Q3 revenue exceed $6.6 billion?](https://polymarket.com) (Yes: 98.0%)"
    )

    poly_markets_new = [
        {
            "question": "Will Micron's Q3 revenue exceed $6.6 billion?",
            "odds_distribution": [
                {"outcome": "Yes", "odds": 0.98},
                {"outcome": "No", "odds": 0.02},
            ],
        }
    ]
    odds_new = await find_matching_polymarket_odds("MU", poly_markets_new)
    assert (
        odds_new
        == "[Will Micron's Q3 revenue exceed $6.6 billion?](https://polymarket.com) (Yes: 98.0%)"
    )

    poly_markets_other = [
        {
            "question": "Will mutual fund interest rates drop?",
            "tokens": [{"outcome": "Yes", "price": 0.50}],
        }
    ]
    odds_other = await find_matching_polymarket_odds("MU", poly_markets_other)
    assert odds_other == "N/A"

    # Word-boundary truncation: a question over 75 chars should cut at a
    # space (never mid-word/mid-number) and end with a single ellipsis char.
    long_question = (
        "Will Micron's fiscal Q3 2026 revenue exceed $6.6 billion after "
        "the memory pricing surge continues into next quarter?"
    )
    poly_markets_long = [
        {
            "question": long_question,
            "tokens": [{"outcome": "Yes", "price": 0.42}],
        }
    ]
    odds_long = await find_matching_polymarket_odds("MU", poly_markets_long)
    assert odds_long == (
        "[Will Micron's fiscal Q3 2026 revenue exceed $6.6 billion after the memory"
        "…](https://polymarket.com) (Yes: 42.0%)"
    )

    # Redundant "Will {Company} (TICKER) hit " prefix on Polymarket's stock
    # price-target template should be stripped so the truncation budget is
    # spent on the actually informative tail (strike / period), not on
    # information already implied by the symbol context in the embed.
    poly_markets_price_target = [
        {
            "question": (
                "Will Palantir Technologies Inc. (PLTR) hit (LOW) $120 in August?"
            ),
            "tokens": [{"outcome": "Yes", "price": 0.031}],
        },
        {
            "question": (
                "Will Palantir Technologies Inc. (PLTR) hit (HIGH) $192 "
                "Week of August 17-21?"
            ),
            "tokens": [{"outcome": "Yes", "price": 0.045}],
            "volumeNum": 100.0,
        },
    ]
    odds_price_target = await find_matching_polymarket_odds(
        "PLTR", poly_markets_price_target
    )
    assert odds_price_target == (
        "[Hit (HIGH) $192 Week of August 17-21?](https://polymarket.com) (Yes: 4.5% · 池量 $100)\n"
        " • [Hit (LOW) $120 in August?](https://polymarket.com) (Yes: 3.1%)"
    )
    assert "Palantir" not in odds_price_target
    assert "…" not in odds_price_target


@pytest.mark.asyncio
async def test_calculate_max_pain_split_anomaly_and_degradation() -> None:
    from market_analysis.sentiment_engine import SentimentEngine

    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch("database.cache.get_kv_cache", return_value=None), patch(
        "market_analysis.sentiment.max_pain.logger.warning"
    ) as mock_logger_warning:
        mock_expiries.return_value = [MOCK_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        # 12 contracts total.
        # Calls:
        # - Strike 90 (ITM Call): volume=600, openInterest=100 (6x, suspect split anomaly, should be excluded!)
        # - Strike 95 (ITM Call): volume=10, openInterest=5 (kept)
        # - Strike 100 (ATM Call): volume=10, openInterest=5 (kept)
        # - Strike 105 (OTM Call): volume=10, openInterest=5 (kept)
        # - Strike 110 (OTM Call): volume=10, openInterest=5 (kept)
        # - Strike 115 (OTM Call): volume=10, openInterest=5 (kept)
        calls_df = pd.DataFrame(
            {
                "strike": [90.0, 95.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [50.0, 5.0, 5.0, 5.0, 5.0, 5.0],
                "volume": [300.0, 10.0, 10.0, 10.0, 10.0, 10.0],
            }
        )

        # Puts:
        # - Strike 90 (OTM Put): volume=10, openInterest=5 (kept)
        # - Strike 95 (OTM Put): volume=10, openInterest=5 (kept)
        # - Strike 100 (ATM Put): volume=10, openInterest=5 (kept)
        # - Strike 105 (ITM Put): volume=300, openInterest=50 (6x, suspect split anomaly, should be excluded!)
        # - Strike 110 (ITM Put): volume=10, openInterest=5 (kept)
        # - Strike 115 (ITM Put): volume=10, openInterest=5 (kept)
        puts_df = pd.DataFrame(
            {
                "strike": [90.0, 95.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [5.0, 5.0, 5.0, 50.0, 5.0, 5.0],
                "volume": [10.0, 10.0, 10.0, 300.0, 10.0, 10.0],
            }
        )

        class MockChain:
            def __init__(self, calls: Any, puts: Any):
                self.calls = calls
                self.puts = puts
                self.underlying = {"price": 100.0}

        mock_chain.return_value = MockChain(calls_df, puts_df)

        # Call calculate_max_pain
        result = await SentimentEngine.calculate_max_pain("MU", _retry=True)
        assert result is not None

        # Verify logger warning for split anomaly exclusion was printed
        any_excluding = any(
            "Excluding suspect unadjusted split data" in args[0]
            for args, _ in mock_logger_warning.call_args_list
        )
        assert any_excluding, "Should log Excluding suspect unadjusted split data"

        # Valid contracts with OI > 0 is 10 (since the two anomalous ones are excluded, and 10 remain with OI=5)
        # But wait, is valid_oi_count <= 3? No, it's 10. So it shouldn't trigger "Valid OI too low" downgrade here.
        # Now let's test the "Valid OI too low" condition:
        # If we change calls_df and puts_df to have almost all openInterest = 0.
        calls_df["openInterest"] = [50.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        puts_df["openInterest"] = [0.0, 0.0, 0.0, 50.0, 0.0, 0.0]

        mock_chain.return_value = MockChain(calls_df, puts_df)

        # Clear mock calls log
        mock_logger_warning.reset_mock()

        result2 = await SentimentEngine.calculate_max_pain("MU", _retry=True)
        assert result2 is not None

        # Excluded split warning should still run (since ITM calls/puts still have volume > 5*OI and OI > 0)
        # Total contracts remaining is 10 (12 - 2). valid_oi_count is 0 (since the two with OI=100 were excluded and the rest have OI=0).
        # Total contracts is 10. Total contracts is not > 10 (it is exactly 10).
        # Let's add more contracts to make total_contracts > 10.
        calls_df = pd.DataFrame(
            {
                "strike": [90.0, 92.0, 95.0, 98.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [50.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "volume": [300.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0],
            }
        )
        puts_df = pd.DataFrame(
            {
                "strike": [90.0, 92.0, 95.0, 98.0, 100.0, 105.0, 110.0, 115.0],
                "openInterest": [0.0, 0.0, 0.0, 0.0, 0.0, 50.0, 0.0, 0.0],
                "volume": [10.0, 10.0, 10.0, 10.0, 10.0, 300.0, 10.0, 10.0],
            }
        )
        mock_chain.return_value = MockChain(calls_df, puts_df)
        mock_logger_warning.reset_mock()

        result3 = await SentimentEngine.calculate_max_pain("MU", _retry=True)
        # Verify downgrading warning log is printed
        any_downgrading = any(
            "Data integrity degraded (Valid OI too low" in args[0]
            for args, _ in mock_logger_warning.call_args_list
        )
        assert any_downgrading, "Should log Data integrity degraded (Valid OI too low)"
        # [ISS-08] Volume fallback is prohibited. When raw calculation fails due to insufficient OI,
        # it falls back to previous SQLite cache with is_degraded=True (never calculating Volume-weighted max pain).
        assert result3["fallback_source"] == "SQLite"
        assert result3["is_degraded"] is True


@pytest.mark.asyncio
async def test_get_unified_max_pain_cache_hit_carries_updated_at() -> None:
    """快取命中路徑應把 market_cache.updated_at 一併帶入回傳字典，讓下游
    embed builder 能顯示快取資料實際的日期時間，而不只是布林式降級標記。

    刻意透過真實 SQLite 寫入 (database.market_cache.save_market_cache) 而非
    mock get_market_cache：get_unified_max_pain 內部有 is_mock 偵測邏輯，
    在 pytest 環境下若 get_market_cache 被 mock 會強制跳過快取命中分支、
    改走即時計算路徑，因此必須用真實資料庫寫入才能命中該分支。"""
    from market_analysis.sentiment.max_pain import get_unified_max_pain
    from database.market_cache import save_market_cache

    assert await save_market_cache(
        symbol="MPFRESH",
        max_pain=100.0,
        expected_move_lower=95.0,
        expected_move_upper=105.0,
        reference_spot_price=100.0,
        is_stale=0,
        calculation_mode="OI",
        is_degraded=0,
        circuit_breaker_triggered=0,
        expiry="WEEKLY",
    )

    with patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ):
        result = await get_unified_max_pain("MPFRESH", expiry="WEEKLY")

    assert result["max_pain"] == 100.0
    assert result["updated_at"] is not None
    assert isinstance(result["updated_at"], str)


@pytest.mark.asyncio
async def test_get_unified_max_pain_writes_back_when_expected_move_fails() -> None:
    """第 6 步（計算本週預期區間 IVContext.get_expected_move）例外不應阻斷第 7 步
    的 save_market_cache 寫回，否則 market_cache.updated_at 會永久凍結在舊時間
    戳記——這正是導致雷達終端某標的「121 小時未更新」的根因。修復後即使第 6 步
    失敗，也應強制標記 is_stale 並仍完成寫回。"""
    from market_analysis.sentiment.max_pain import get_unified_max_pain

    with patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ), patch("database.get_market_cache", return_value=None), patch(
        "market_analysis.sentiment.max_pain.fetch_and_calculate_iv_metrics",
        new_callable=AsyncMock,
        return_value=MagicMock(expected_move_weekly=5.0),
    ), patch(
        "market_analysis.sentiment.max_pain._calculate_max_pain_raw",
        new_callable=AsyncMock,
        return_value={
            "symbol": "AAPL",
            "expiry": MOCK_EXPIRY,
            "max_pain": 100.0,
            "calculation_mode": "OI",
            "is_degraded": 0,
            "circuit_breaker_triggered": 0,
        },
    ), patch(
        "market_analysis.sentiment.max_pain.IVContext.get_expected_move",
        new_callable=AsyncMock,
        side_effect=Exception("SYMBOL_NOT_FOUND"),
    ), patch("database.save_market_cache", new_callable=AsyncMock) as mock_save:
        result = await get_unified_max_pain("AAPL", force_refresh=True)

    mock_save.assert_called_once()
    assert result["is_stale"] is True
    assert result["max_pain"] == 100.0


@pytest.mark.asyncio
async def test_get_unified_max_pain_ttl_forces_recompute_even_without_price_deviation() -> (
    None
):
    """即使股價完全沒有偏離 reference_spot_price（0% 偏離度，遠低於 2% 門檻），
    market_cache 一旦超過絕對 TTL（_MARKET_CACHE_MAX_AGE_SECONDS）仍應強制重新
    計算並寫回，避免長期盤整標的的 market_cache 無限期凍結（is_stale 全程維持 0
    卻已過期多日的結構性缺口）。"""
    from datetime import datetime, timedelta, timezone
    from database.connection import execute_write_async
    from database.market_cache import save_market_cache
    from market_analysis.sentiment.max_pain import get_unified_max_pain

    assert await save_market_cache(
        symbol="MPTTL",
        max_pain=100.0,
        expected_move_lower=95.0,
        expected_move_upper=105.0,
        reference_spot_price=100.0,
        is_stale=0,
        calculation_mode="OI",
        is_degraded=0,
        circuit_breaker_triggered=0,
        expiry="WEEKLY",
    )

    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=7)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    await execute_write_async(
        "UPDATE market_cache SET updated_at = ? WHERE symbol = ? AND expiry = ?",
        (stale_ts, "MPTTL", "WEEKLY"),
    )

    with patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 100.0},
    ), patch(
        "market_analysis.sentiment.max_pain.fetch_and_calculate_iv_metrics",
        new_callable=AsyncMock,
        return_value=MagicMock(expected_move_weekly=5.0),
    ), patch(
        "market_analysis.sentiment.max_pain._calculate_max_pain_raw",
        new_callable=AsyncMock,
        return_value={
            "symbol": "MPTTL",
            "expiry": "WEEKLY",
            "max_pain": 100.0,
            "calculation_mode": "OI",
            "is_degraded": 0,
            "circuit_breaker_triggered": 0,
        },
    ) as mock_calc, patch(
        "market_analysis.sentiment.max_pain.IVContext.get_expected_move",
        new_callable=AsyncMock,
        return_value={"expected_move_lower": 95.0, "expected_move_upper": 105.0},
    ):
        await get_unified_max_pain("MPTTL", expiry="WEEKLY")

    mock_calc.assert_called_once()


# ---------------------------------------------------------------------------
# 百分位樣本數守衛與 25-Delta 涵蓋度守衛
# ---------------------------------------------------------------------------


def _patch_percentile_rows(values: list[float], days: int = 5) -> Any:
    """把 get_indicator_percentile 的 SQLite 讀取換成固定的樣本列。"""
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = [
        (v, f"2026-09-0{i % days + 1}") for i, v in enumerate(values)
    ]
    conn.cursor.return_value = cursor
    return patch("database.connection.get_read_connection", return_value=conn)


def test_get_indicator_percentile_requires_minimum_samples() -> None:
    """樣本不足時回傳 None，不得回傳看似合理的 50.0 或 0.0。

    舊實作在「完全無歷史」與 DB 例外時都回傳 50.0（正好落在 skew_commentary 的
    30-70 抑制窗，資料全滅會被報成「屬常態」）；只有 1 筆樣本時
    count(v < current) == 0 → 回傳 0.0%，單一觀測值就足以點燃
    `skew_percentile <= 20` 的「市場上行看漲需求爆發」。
    """
    from market_analysis.sentiment.history_storage import get_indicator_percentile

    with _patch_percentile_rows([1.0] * 19):
        assert get_indicator_percentile("AAPL", "SKEW_D25", 5.0) is None

    with _patch_percentile_rows([]):
        assert get_indicator_percentile("AAPL", "SKEW_D25", 5.0) is None

    with _patch_percentile_rows([float(i) for i in range(20)]):
        assert get_indicator_percentile("AAPL", "SKEW_D25", 100.0) == pytest.approx(
            100.0
        )


def test_get_indicator_percentile_returns_none_on_db_error() -> None:
    """DB 例外不得被靜默偽裝成「常態」百分位。"""
    from market_analysis.sentiment.history_storage import get_indicator_percentile

    with patch(
        "database.connection.get_read_connection", side_effect=sqlite3.Error("boom")
    ):
        assert get_indicator_percentile("AAPL", "SKEW_D25", 5.0) is None


def test_get_indicator_percentile_uses_midrank_for_ties() -> None:
    """所有樣本相等（行情停滯/資料源卡住）應回到 50.0，而非塌陷成 0.0。

    舊實作用嚴格 `<` 計數，全同值時 count == 0 → 0.0%，與真正的極端低位
    無法區分，會直接餵進 evaluation.py 的 `< 15.0` 背離閘門。
    """
    from market_analysis.sentiment.history_storage import (
        get_indicator_percentile_with_sample_size,
    )

    with _patch_percentile_rows([3.0] * 30):
        percentile, sample_size = get_indicator_percentile_with_sample_size(
            "AAPL", "SKEW_D25", 3.0
        )
    assert percentile == pytest.approx(50.0)
    assert sample_size == 30


@pytest.mark.asyncio
async def test_calculate_skew_rejects_chain_without_25delta_coverage() -> None:
    """期權鏈未涵蓋 25-Delta 區域時降級，不硬湊一個不像 25-Delta 的合約。"""
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "services.market_data_service.get_option_chain", new_callable=AsyncMock
    ) as mock_chain, patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_quote, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment",
        return_value=None,
    ):
        mock_expiries.return_value = [MOCK_MONTHLY_EXPIRY]
        mock_quote.return_value = {"c": 100.0}

        frame = pd.DataFrame({"strike": [105, 110], "impliedVolatility": [0.18, 0.17]})
        put_frame = pd.DataFrame(
            {"strike": [95, 90], "impliedVolatility": [0.22, 0.23]}
        )

        class MockChain:
            def __init__(self) -> None:
                self.calls = frame
                self.puts = put_frame

        mock_chain.return_value = MockChain()

        with patch("market_analysis.greeks.calculate_contract_delta") as mock_delta:
            # 全部深度價外（|δ| 遠低於 _SKEW_DELTA_MIN=0.10）
            mock_delta.side_effect = [0.04, 0.02, -0.04, -0.02]
            res = await SentimentEngine.calculate_skew("AAPL")

        assert res["skew"] is None
        assert res["state"] == "數據不足"


@pytest.mark.asyncio
async def test_calculate_skew_rejects_expiries_below_dte_floor() -> None:
    """只有 0DTE/週選可用時降級，不讓短天期偏斜值汙染百分位序列。"""
    near_expiry = (datetime.now().date() + timedelta(days=2)).strftime("%Y-%m-%d")
    with patch(
        "services.market_data_service.get_all_option_expiries", new_callable=AsyncMock
    ) as mock_expiries, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment",
        return_value=None,
    ):
        mock_expiries.return_value = [near_expiry]
        res = await SentimentEngine.calculate_skew("AAPL")

    assert res["skew"] is None
    assert "Insufficient DTE coverage" in res["error"]


@pytest.mark.asyncio
async def test_calculate_pcr_zero_call_volume_reports_bearish() -> None:
    """當看漲期權成交量為 0 而看跌期權爆量時，PCR 不得塌陷為 0.0 被判定為『看漲主導』(ISSUE-2.4)。"""
    import pandas as pd
    from market_analysis.sentiment_engine import SentimentEngine

    class MockChain:
        def __init__(self) -> None:
            self.calls = pd.DataFrame({"volume": [0.0], "openInterest": [10.0]})
            self.puts = pd.DataFrame({"volume": [5000.0], "openInterest": [100.0]})

    with patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=["2026-06-19", "2026-07-17"],
    ), patch(
        "services.market_data_service.get_option_chain",
        new_callable=AsyncMock,
        return_value=MockChain(),
    ), patch(
        "market_analysis.sentiment.options_flow.save_sentiment_history",
        new_callable=AsyncMock,
    ) as mock_save, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        res = await SentimentEngine.calculate_pcr("AAPL")

    assert res is not None
    # 比率無定義 → None (不再寫 99.9 哨兵值)，但狀態仍判為空頭主導
    assert res["volume_pcr"] is None
    assert res["state"].startswith("🐻 偏向空頭/看空主導")
    assert res["oi_pcr"] == 10.0
    assert [c for c in mock_save.await_args_list if c.args[1] == "PCR"] == []
    mock_save.assert_awaited_once_with("AAPL", "OI_PCR", 10.0)


@pytest.mark.asyncio
async def test_calculate_skew_and_pcr_passes_prune_pct_35() -> None:
    """計算 Skew 與 PCR 時必須傳入 prune_pct=0.35，避免高波動 25-Delta 合約遭物理截斷 (ISSUE-2.3)。"""
    from market_analysis.sentiment_engine import SentimentEngine
    from datetime import datetime, timedelta

    future_expiries = [
        (datetime.now().date() + timedelta(days=30)).strftime("%Y-%m-%d"),
        (datetime.now().date() + timedelta(days=60)).strftime("%Y-%m-%d"),
        (datetime.now().date() + timedelta(days=90)).strftime("%Y-%m-%d"),
    ]

    with patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=future_expiries,
    ), patch(
        "services.market_data_service.get_option_chain",
        new_callable=AsyncMock,
        return_value=None,
    ) as mock_chain, patch(
        "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
        return_value=(None, None),
    ):
        await SentimentEngine.calculate_skew("TSLA")
        assert mock_chain.call_args is not None
        assert mock_chain.call_args.kwargs.get("prune_pct") == 0.35

        mock_chain.reset_mock()
        await SentimentEngine.calculate_pcr("TSLA")
        assert mock_chain.call_args is not None
        assert mock_chain.call_args.kwargs.get("prune_pct") == 0.35


@pytest.mark.asyncio
async def test_calculate_skew_timeout_triggers_fallback_off_loop() -> None:
    """calculate_skew 超時時應觸發 _get_skew_fallback，且 SQLite 讀取須在背景執行緒執行。"""
    import asyncio
    import threading
    from market_analysis.sentiment.history_storage import PercentileResult

    main_thread = threading.current_thread()
    threads_used: list[threading.Thread] = []

    def _fake_last_sentiment(symbol: str, indicator: str) -> float:
        threads_used.append(threading.current_thread())
        return 4.5

    def _fake_pct(symbol: str, indicator: str, val: float) -> PercentileResult:
        threads_used.append(threading.current_thread())
        return PercentileResult(
            percentile=60.0, sample_size=25, source="CANONICAL", robust_z=0.5
        )

    async def _slow_expiries(symbol: str) -> list[str]:
        await asyncio.sleep(1.0)
        return [MOCK_MONTHLY_EXPIRY]

    with (
        patch("market_analysis.sentiment.options_flow._SKEW_IO_TIMEOUT_SECONDS", 0.01),
        patch(
            "services.market_data_service.get_all_option_expiries",
            side_effect=_slow_expiries,
        ),
        patch(
            "market_analysis.sentiment.options_flow.get_last_stored_sentiment",
            side_effect=_fake_last_sentiment,
        ),
        patch(
            "market_analysis.sentiment.options_flow.get_indicator_percentile_detail",
            side_effect=_fake_pct,
        ),
    ):
        res = await SentimentEngine.calculate_skew("AAPL")

    assert res["is_fallback"] is True
    assert res["skew"] == 4.5
    assert res["expiry"] == "CACHE"
    assert len(threads_used) == 2
    assert all(t is not main_thread for t in threads_used)


@pytest.mark.asyncio
async def test_calculate_skew_and_pcr_offload_sqlite_reads() -> None:
    """calculate_skew 正常路徑與 calculate_pcr 的 SQLite 讀取皆須透過 asyncio.to_thread 執行。"""
    import threading
    from market_analysis.sentiment.history_storage import PercentileResult

    main_thread = threading.current_thread()
    skew_threads: list[threading.Thread] = []
    pcr_threads: list[threading.Thread] = []

    def _fake_skew_pct(symbol: str, indicator: str, val: float) -> PercentileResult:
        skew_threads.append(threading.current_thread())
        return PercentileResult(
            percentile=55.0, sample_size=30, source="CANONICAL", robust_z=0.2
        )

    def _fake_pcr_fallback(symbol: str, indicator: str) -> float:
        pcr_threads.append(threading.current_thread())
        return 1.15

    def _fake_oi_cache(
        symbol: str, indicator: str, max_age_seconds: int = 0
    ) -> tuple[float, float]:
        pcr_threads.append(threading.current_thread())
        return 1.3, 120.0

    calls_df = pd.DataFrame(
        {
            "strike": [110],
            "impliedVolatility": [0.17],
            "volume": [100],
            "openInterest": [100],
        }
    )
    puts_df = pd.DataFrame(
        {
            "strike": [90],
            "impliedVolatility": [0.23],
            "volume": [100],
            "openInterest": [100],
        }
    )

    class MockChain:
        def __init__(self, calls: Any, puts: Any) -> None:
            self.calls = calls
            self.puts = puts

    with (
        patch(
            "services.market_data_service.get_all_option_expiries",
            AsyncMock(return_value=[MOCK_MONTHLY_EXPIRY]),
        ),
        patch(
            "services.market_data_service.get_option_chain",
            AsyncMock(return_value=MockChain(calls_df, puts_df)),
        ),
        patch(
            "services.market_data_service.get_quote",
            AsyncMock(return_value={"c": 100.0}),
        ),
        patch(
            "market_analysis.greeks.calculate_contract_delta", side_effect=[0.25, -0.25]
        ),
        patch(
            "market_analysis.sentiment.options_flow.save_sentiment_history", AsyncMock()
        ),
        patch(
            "market_analysis.sentiment.options_flow.get_indicator_percentile_detail",
            side_effect=_fake_skew_pct,
        ),
    ):
        skew_res = await SentimentEngine.calculate_skew("AAPL")

    assert skew_res["skew"] == pytest.approx(6.0)
    assert len(skew_threads) == 1
    assert skew_threads[0] is not main_thread

    with (
        patch(
            "services.market_data_service.get_all_option_expiries",
            AsyncMock(return_value=[]),
        ),
        patch(
            "market_analysis.sentiment.options_flow.get_last_stored_sentiment",
            side_effect=_fake_pcr_fallback,
        ),
        patch(
            "market_analysis.sentiment.options_flow.get_last_stored_sentiment_with_age",
            side_effect=_fake_oi_cache,
        ),
    ):
        pcr_res = await SentimentEngine.calculate_pcr("AAPL")

    assert pcr_res["pcr"] == pytest.approx(1.15)
    assert pcr_res["oi_pcr_cached"] == pytest.approx(1.3)
    assert len(pcr_threads) == 2
    assert all(t is not main_thread for t in pcr_threads)
