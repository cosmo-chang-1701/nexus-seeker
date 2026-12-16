from typing import Any
import pytest
import time
from unittest.mock import AsyncMock, patch, MagicMock
from services import rate_gate
from services.market_data_service import _execute_api_call


def _ygate() -> Any:
    return rate_gate.get_gate("yahoo")


def _fgate() -> Any:
    return rate_gate.get_gate("finnhub")


@pytest.mark.asyncio
async def test_execute_api_call_success() -> None:
    """Test _execute_api_call runs successfully under normal conditions."""
    mock_func = MagicMock(return_value="success")
    res = await _execute_api_call(mock_func, "arg1", kwarg1="val")
    assert res == "success"
    mock_func.assert_called_once_with("arg1", kwarg1="val")


@pytest.mark.asyncio
async def test_execute_api_call_background_waits_out_cooldown() -> None:
    """背景請求遇到冷卻：留在佇列等冷卻結束後才送出（不快速熔斷、不佔名額）。"""
    mock_func = MagicMock(return_value="delayed_success")
    _fgate().trip(retry_after=0.2)

    t0 = time.monotonic()
    res = await _execute_api_call(mock_func)
    assert res == "delayed_success"
    assert time.monotonic() - t0 >= 0.15
    mock_func.assert_called_once()


class _Resp429:
    def __init__(self, retry_after: str) -> None:
        self.headers = {"Retry-After": retry_after}


class _Finnhub429(Exception):
    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.response = _Resp429(retry_after) if retry_after is not None else None


@pytest.mark.asyncio
async def test_execute_api_call_trips_gate_on_429_and_requeues() -> None:
    """背景遇 429：啟動全域冷卻、離開 slot 後重新排隊，冷卻結束後成功。"""
    from services import api_budget

    api_budget.reset_for_tests()
    mock_func = MagicMock()
    mock_func.side_effect = [_Finnhub429("429 Too Many Requests", "0.1"), "recovered"]

    res = await _execute_api_call(mock_func)
    assert res == "recovered"
    assert mock_func.call_count == 2
    assert _fgate().drain_stats().cooldowns == 1
    assert api_budget.snapshot()["finnhub/unknown/429"] == 1
    # 重新排隊前已離開 slot：沒有名額洩漏
    assert _fgate().in_flight() == 0


@pytest.mark.asyncio
async def test_get_history_df_caching_success() -> None:
    """Test that get_history_df caches results and returns cached copies on subsequent calls."""
    import pandas as pd
    from services.market_data_service import get_history_df, clear_history_cache

    clear_history_cache()

    mock_df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    mock_df.index.name = "Date"

    mock_ticker = MagicMock()
    mock_ticker.ticker = "AAPL"
    mock_ticker.history = MagicMock(return_value=mock_df)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
    ):
        # First call: cache miss
        df1 = await get_history_df("AAPL", period="1y", interval="1d")
        assert not df1.empty
        assert df1.loc["2026-05-25", "Close"] == 102.0
        mock_yf_ticker.assert_called_once_with("AAPL")
        mock_ticker.history.assert_called_once_with(
            period="1y", auto_adjust=True, repair=True, interval="1d"
        )

        # Second call: cache hit
        mock_yf_ticker.reset_mock()
        mock_ticker.history.reset_mock()

        df2 = await get_history_df("AAPL", period="1y", interval="1d")
        assert not df2.empty
        assert df2.loc["2026-05-25", "Close"] == 102.0
        # Should NOT call yfinance again
        mock_yf_ticker.assert_not_called()
        mock_ticker.history.assert_not_called()


@pytest.mark.asyncio
async def test_get_history_df_cache_expiry() -> None:
    """Test that cache expires correctly after TTL."""
    import pandas as pd
    from services.market_data_service import get_history_df, clear_history_cache

    clear_history_cache()

    mock_df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    mock_df.index.name = "Date"

    mock_ticker = MagicMock()
    mock_ticker.ticker = "AAPL"
    mock_ticker.history = MagicMock(return_value=mock_df)

    start_time = 100000.0
    with (
        patch("config.TUNNEL_URL", ""),
        patch("services.market_data_service.yf.Ticker", return_value=mock_ticker),
        patch("time.time", return_value=start_time),
        # 到期時間改由 history_cache_expiry 依時段決定；此測試只驗證「超過期限即重抓」
        patch(
            "services.market_data_service.history.history_cache_expiry",
            side_effect=lambda i, p, now: now + 21600,
        ),
    ):
        df1 = await get_history_df("AAPL", period="1y", interval="1d")
        assert not df1.empty

    # Fast forward past TTL (6 hours = 21600 seconds)
    expiry_time = start_time + 21601.0
    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
        patch("time.time", return_value=expiry_time),
    ):
        df2 = await get_history_df("AAPL", period="1y", interval="1d")
        assert not df2.empty
        # Should call yfinance again due to expiry
        mock_yf_ticker.assert_called_once_with("AAPL")


@pytest.mark.asyncio
async def test_get_history_df_copy_isolation() -> None:
    """Test that modifying a returned dataframe does not mutate the cached dataframe."""
    import pandas as pd
    from services.market_data_service import get_history_df, clear_history_cache

    clear_history_cache()

    mock_df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    mock_df.index.name = "Date"

    mock_ticker = MagicMock()
    mock_ticker.ticker = "AAPL"
    mock_ticker.history = MagicMock(return_value=mock_df)

    with (
        patch("config.TUNNEL_URL", ""),
        patch("services.market_data_service.yf.Ticker", return_value=mock_ticker),
    ):
        df1 = await get_history_df("AAPL", period="1y", interval="1d")
        assert not df1.empty
        assert "modified_col" not in df1.columns

        # Mutate df1
        df1["modified_col"] = 42

        # Fetch again: cache hit should return clean copy
        df2 = await get_history_df("AAPL", period="1y", interval="1d")
        assert "modified_col" not in df2.columns


@pytest.mark.asyncio
async def test_clear_history_cache() -> None:
    """Test that clear_history_cache properly invalidates the cache."""
    import pandas as pd
    from services.market_data_service import get_history_df, clear_history_cache

    clear_history_cache()

    mock_df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    mock_df.index.name = "Date"

    mock_ticker = MagicMock()
    mock_ticker.ticker = "AAPL"
    mock_ticker.history = MagicMock(return_value=mock_df)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
    ):
        # Fetch once to populate cache
        await get_history_df("AAPL", period="1y", interval="1d")
        mock_yf_ticker.assert_called_once()
        mock_yf_ticker.reset_mock()

        # Clear cache
        clear_history_cache()

        # Fetch again: should be cache miss
        await get_history_df("AAPL", period="1y", interval="1d")
        mock_yf_ticker.assert_called_once()


# ---------------------------------------------------------------------------
# 併發請求合併 (single-flight)
#
# _history_cache 的寫入發生在 await 之後，因此 TTL 快取無法消除「同輪次併發」的
# 重複請求——在 t=0 一起建立的多個 task 會雙雙 miss 快取並各自打一次 yfinance。
# ---------------------------------------------------------------------------


def _single_flight_mock_df() -> Any:
    import pandas as pd

    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    df.index.name = "Date"
    return df


@pytest.mark.asyncio
async def test_get_history_df_single_flight_merges_concurrent_calls() -> None:
    """同一 cache key 的併發呼叫只發出一次網路請求，且 force_refresh 也共乘。"""
    import asyncio
    from services.market_data_service import get_history_df, clear_history_cache
    from services.market_data_service import history as history_mod
    from services.single_flight import SingleFlightManager

    clear_history_cache()
    SingleFlightManager._active_tasks.clear()

    calls = 0
    gate = asyncio.Event()

    async def fake_safe_yf_history(
        ticker: Any, *, period: str, interval: Any = None
    ) -> Any:
        nonlocal calls
        calls += 1
        await gate.wait()  # 把抓取卡在飛行中，確保三個 task 同時在途
        return _single_flight_mock_df()

    with (
        patch("config.TUNNEL_URL", ""),
        patch.object(history_mod, "_safe_yf_history", fake_safe_yf_history),
        patch.object(history_mod.yf, "Ticker", return_value=MagicMock()),
    ):
        leader = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        rider = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        forced = asyncio.create_task(
            get_history_df("AAPL", period="1y", interval="1d", force_refresh=True)
        )
        for _ in range(8):
            await asyncio.sleep(0)  # 讓三個 task 都推進到各自的 await

        assert calls == 1, "併發同 key 只應發出一次抓取"
        gate.set()
        df_leader, df_rider, df_forced = await asyncio.gather(leader, rider, forced)

    assert calls == 1
    for df in (df_leader, df_rider, df_forced):
        assert not df.empty
        assert df.loc["2026-05-25", "Close"] == 102.0
    # SingleFlightManager 的 active task 表必須自我清理（done_callback 是排程的
    # 非同步清理，先讓 loop 跑一圈）
    await asyncio.sleep(0)
    assert SingleFlightManager._active_tasks == {}


@pytest.mark.asyncio
async def test_get_history_df_single_flight_isolates_copies() -> None:
    """共乘者拿到的是各自獨立的副本，改動其一不得污染其他呼叫端。"""
    import asyncio
    from services.market_data_service import get_history_df, clear_history_cache
    from services.market_data_service import history as history_mod
    from services.single_flight import SingleFlightManager

    clear_history_cache()
    SingleFlightManager._active_tasks.clear()

    gate = asyncio.Event()

    async def fake_safe_yf_history(
        ticker: Any, *, period: str, interval: Any = None
    ) -> Any:
        await gate.wait()
        return _single_flight_mock_df()

    with (
        patch("config.TUNNEL_URL", ""),
        patch.object(history_mod, "_safe_yf_history", fake_safe_yf_history),
        patch.object(history_mod.yf, "Ticker", return_value=MagicMock()),
    ):
        leader = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        rider = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        for _ in range(8):
            await asyncio.sleep(0)
        gate.set()
        df_leader, df_rider = await asyncio.gather(leader, rider)

    assert df_leader is not df_rider
    df_rider.loc["2026-05-25", "Close"] = 999.0
    assert df_leader.loc["2026-05-25", "Close"] == 102.0

    # 後續的快取命中同樣不受污染（快取存的是獨立副本）
    with patch("config.TUNNEL_URL", ""):
        df_cached = await get_history_df("AAPL", period="1y", interval="1d")
    assert df_cached.loc["2026-05-25", "Close"] == 102.0


@pytest.mark.asyncio
async def test_get_history_df_single_flight_survives_rider_cancellation() -> None:
    """共乘者被取消不得連帶取消共享 Future，領隊與其他共乘者必須照常完成。"""
    import asyncio
    from services.market_data_service import get_history_df, clear_history_cache
    from services.market_data_service import history as history_mod
    from services.single_flight import SingleFlightManager

    clear_history_cache()
    SingleFlightManager._active_tasks.clear()

    gate = asyncio.Event()

    async def fake_safe_yf_history(
        ticker: Any, *, period: str, interval: Any = None
    ) -> Any:
        await gate.wait()
        return _single_flight_mock_df()

    with (
        patch("config.TUNNEL_URL", ""),
        patch.object(history_mod, "_safe_yf_history", fake_safe_yf_history),
        patch.object(history_mod.yf, "Ticker", return_value=MagicMock()),
    ):
        leader = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        rider = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        survivor = asyncio.create_task(
            get_history_df("AAPL", period="1y", interval="1d")
        )
        for _ in range(8):
            await asyncio.sleep(0)

        rider.cancel()
        for _ in range(4):
            await asyncio.sleep(0)

        gate.set()
        df_leader, df_survivor = await asyncio.gather(leader, survivor)

    assert not df_leader.empty
    assert not df_survivor.empty
    assert df_survivor.loc["2026-05-25", "Close"] == 102.0
    await asyncio.sleep(0)
    assert SingleFlightManager._active_tasks == {}


@pytest.mark.asyncio
async def test_get_history_df_single_flight_survives_first_caller_cancellation() -> (
    None
):
    """第一個發起者被取消，共乘者仍取得完整結果。

    SingleFlightManager 把抓取放在獨立的 asyncio.Task 上，呼叫端之間沒有「領隊」
    關係；再加上呼叫端的 asyncio.shield（manager 的無 timeout 路徑是 `await
    task`，不 shield 會讓任一呼叫端的取消反向取消共享 task），任何一個呼叫端消失
    都不得影響其餘呼叫端。"""
    import asyncio
    from services.market_data_service import get_history_df, clear_history_cache
    from services.market_data_service import history as history_mod
    from services.single_flight import SingleFlightManager

    clear_history_cache()
    SingleFlightManager._active_tasks.clear()

    gate = asyncio.Event()

    async def fake_safe_yf_history(
        ticker: Any, *, period: str, interval: Any = None
    ) -> Any:
        await gate.wait()
        return _single_flight_mock_df()

    with (
        patch("config.TUNNEL_URL", ""),
        patch.object(history_mod, "_safe_yf_history", fake_safe_yf_history),
        patch.object(history_mod.yf, "Ticker", return_value=MagicMock()),
    ):
        first = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        rider = asyncio.create_task(get_history_df("AAPL", period="1y", interval="1d"))
        for _ in range(8):
            await asyncio.sleep(0)

        first.cancel()
        gate.set()
        df_rider = await asyncio.wait_for(rider, timeout=2.0)

    assert not df_rider.empty, (
        "SingleFlightManager 的抓取跑在獨立 task 上，任一呼叫端被取消都不影響它，"
        "共乘者仍應取得完整結果"
    )
    assert df_rider.loc["2026-05-25", "Close"] == 102.0


@pytest.mark.asyncio
async def test_get_all_option_expiries_caching() -> None:
    """Test that get_all_option_expiries caches the returned expiry dates list."""
    from services.market_data_service import (
        get_all_option_expiries,
        clear_options_cache,
    )

    clear_options_cache()

    mock_ticker = MagicMock()
    mock_ticker.options = ["2026-06-19", "2026-07-17"]

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
    ):
        # Miss
        expiries1 = await get_all_option_expiries("MSFT")
        assert expiries1 == ["2026-06-19", "2026-07-17"]
        mock_yf_ticker.assert_called_once_with("MSFT")

        # Hit
        mock_yf_ticker.reset_mock()
        expiries2 = await get_all_option_expiries("MSFT")
        assert expiries2 == ["2026-06-19", "2026-07-17"]
        mock_yf_ticker.assert_not_called()

        # Clear
        clear_options_cache()
        expiries3 = await get_all_option_expiries("MSFT")
        assert expiries3 == ["2026-06-19", "2026-07-17"]
        mock_yf_ticker.assert_called_once_with("MSFT")


@pytest.mark.asyncio
async def test_get_option_chain_caching() -> None:
    """Test that get_option_chain caches the chain and enforces copy-isolation on dataframes."""
    import pandas as pd
    from services.market_data_service import get_option_chain, clear_options_cache

    clear_options_cache()

    mock_calls = pd.DataFrame(
        {"strike": [150.0], "impliedVolatility": [0.3]}, index=[0]
    )
    mock_puts = pd.DataFrame(
        {"strike": [140.0], "impliedVolatility": [0.32]}, index=[0]
    )
    mock_underlying = {"symbol": "MSFT", "price": 145.0}

    mock_chain = MagicMock()
    mock_chain.calls = mock_calls
    mock_chain.puts = mock_puts
    mock_chain.underlying = mock_underlying

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(return_value=mock_chain)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 145.0},
        ),
    ):
        # First call: cache miss
        chain1 = await get_option_chain("MSFT", "2026-06-19")
        assert chain1 is not None
        assert list(chain1.calls["strike"]) == [150.0]
        mock_yf_ticker.assert_called_once_with("MSFT")
        mock_ticker.option_chain.assert_called_once_with("2026-06-19")

        # Second call: cache hit
        mock_yf_ticker.reset_mock()
        mock_ticker.option_chain.reset_mock()
        chain2 = await get_option_chain("MSFT", "2026-06-19")
        assert chain2 is not None
        assert list(chain2.calls["strike"]) == [150.0]
        mock_yf_ticker.assert_not_called()
        mock_ticker.option_chain.assert_not_called()

        # Mutate chain1 dataframe and check copy isolation
        chain1.calls["strike"] = [999.0]
        chain3 = await get_option_chain("MSFT", "2026-06-19")
        assert list(chain3.calls["strike"]) == [150.0]  # type: ignore


@pytest.mark.asyncio
async def test_get_option_chain_prefers_fresh_edge_cache_over_yfinance() -> None:
    """edge 快取命中且夠新鮮時，應直接採用，完全不呼叫 yfinance。"""
    from services.market_data_service import get_option_chain, clear_options_cache

    clear_options_cache()

    edge_payload = {
        "data": {
            "calls": [{"strike": 200.0, "openInterest": 500}],
            "puts": [{"strike": 190.0, "openInterest": 300}],
        },
        "age_seconds": 60.0,
    }

    with (
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=edge_payload,
        ),
        patch("services.market_data_service.yf.Ticker") as mock_yf_ticker,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 195.0},
        ),
    ):
        chain = await get_option_chain("NVDA", "2026-09-18")

        assert chain is not None
        assert list(chain.calls["strike"]) == [200.0]
        assert list(chain.puts["strike"]) == [190.0]
        mock_yf_ticker.assert_not_called()


@pytest.mark.asyncio
async def test_get_option_chain_falls_back_to_yfinance_when_edge_cache_stale() -> None:
    """edge 快取過舊 (age_seconds 超過新鮮度門檻) 時，應完全 fallback 回既有的
    yfinance 即時抓取路徑，行為與 edge 未部署時完全一致。"""
    import pandas as pd
    from services.market_data_service import get_option_chain, clear_options_cache

    clear_options_cache()

    stale_edge_payload = {
        "data": {
            "calls": [{"strike": 999.0, "openInterest": 1}],
            "puts": [],
        },
        "age_seconds": 7200.0,  # 遠超過新鮮度門檻
    }

    mock_calls = pd.DataFrame({"strike": [150.0], "impliedVolatility": [0.3]})
    mock_puts = pd.DataFrame({"strike": [140.0], "impliedVolatility": [0.32]})
    mock_chain = MagicMock()
    mock_chain.calls = mock_calls
    mock_chain.puts = mock_puts
    mock_chain.underlying = {"symbol": "MSFT", "price": 145.0}

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(return_value=mock_chain)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=stale_edge_payload,
        ),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 145.0},
        ),
    ):
        chain = await get_option_chain("MSFT", "2026-06-19")

        assert chain is not None
        assert list(chain.calls["strike"]) == [150.0]
        mock_yf_ticker.assert_called_once_with("MSFT")


@pytest.mark.asyncio
async def test_get_option_chain_falls_back_when_edge_cache_older_than_tightened_threshold() -> (
    None
):
    """新鮮度門檻已從 3600 秒收緊到 1800 秒（對齊背景輪詢 ~25-30 分鐘的設計
    週期），驗證這個收緊確實生效：一個介於新舊門檻之間（1800~3600 秒）的
    edge 快照，收緊前會被視為新鮮直接採用，收緊後應正確 fallback 回
    yfinance，而不是照單全收將近 1 小時舊的資料。"""
    import pandas as pd
    from services.market_data_service import get_option_chain, clear_options_cache

    clear_options_cache()

    stale_edge_payload = {
        "data": {
            "calls": [{"strike": 999.0, "openInterest": 1}],
            "puts": [],
        },
        "age_seconds": 2400.0,  # 40 分鐘：< 舊門檻 3600s，>= 新門檻 1800s
    }

    mock_calls = pd.DataFrame({"strike": [150.0], "impliedVolatility": [0.3]})
    mock_puts = pd.DataFrame({"strike": [140.0], "impliedVolatility": [0.32]})
    mock_chain = MagicMock()
    mock_chain.calls = mock_calls
    mock_chain.puts = mock_puts
    mock_chain.underlying = {"symbol": "MSFT", "price": 145.0}

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(return_value=mock_chain)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=stale_edge_payload,
        ),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 145.0},
        ),
    ):
        chain = await get_option_chain("MSFT", "2026-06-19")

        assert chain is not None
        assert list(chain.calls["strike"]) == [150.0]
        mock_yf_ticker.assert_called_once_with("MSFT")


@pytest.mark.asyncio
async def test_get_option_chain_falls_back_to_yfinance_when_edge_unreachable() -> None:
    """edge 連不上/離線時 (get_cached_option_chain 回傳 None)，應完全
    fallback 回既有的 yfinance 即時抓取路徑，watchlist 心跳不受影響。"""
    import pandas as pd
    from services.market_data_service import get_option_chain, clear_options_cache

    clear_options_cache()

    mock_calls = pd.DataFrame({"strike": [150.0], "impliedVolatility": [0.3]})
    mock_puts = pd.DataFrame({"strike": [140.0], "impliedVolatility": [0.32]})
    mock_chain = MagicMock()
    mock_chain.calls = mock_calls
    mock_chain.puts = mock_puts
    mock_chain.underlying = {"symbol": "MSFT", "price": 145.0}

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(return_value=mock_chain)

    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "services.market_data_service.yf.Ticker", return_value=mock_ticker
        ) as mock_yf_ticker,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 145.0},
        ),
    ):
        chain = await get_option_chain("MSFT", "2026-06-19")

        assert chain is not None
        assert list(chain.calls["strike"]) == [150.0]
        mock_yf_ticker.assert_called_once_with("MSFT")


@pytest.mark.asyncio
async def test_fetch_option_chain_raw_edge_tunnel_retries_once_then_succeeds() -> None:
    """Edge tunnel 期權鏈抓取遇到暫時性例外時，應在同一層內重試一次；第二次
    成功後不應降級至下一層 (本地 yfinance 直連)。"""
    from services.market_data_service import (
        _fetch_option_chain_raw,
        clear_options_cache,
    )

    clear_options_cache()

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "status": "success",
        "data": {
            "calls": [{"strike": 150.0, "impliedVolatility": 0.3}],
            "puts": [],
        },
    }

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=[Exception("timeout"), mock_response])
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__aenter__.return_value = mock_client

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(
        side_effect=AssertionError(
            "本地 yfinance 不應被呼叫，edge tunnel 重試後應已成功"
        )
    )

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", mock_client_cls),
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("services.market_data_service.yf.Ticker", return_value=mock_ticker),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        chain = await _fetch_option_chain_raw("MSFT", "2026-06-19")

        assert chain is not None
        assert list(chain.calls["strike"]) == [150.0]
        assert mock_client.get.call_count == 2
        mock_ticker.option_chain.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_option_chain_raw_edge_tunnel_persistent_failure_falls_through() -> (
    None
):
    """Edge tunnel 兩次嘗試 (首次 + 重試一次) 皆失敗時，仍應正確降級至本地
    yfinance 直連，而不是拋出例外或回傳 None。"""
    import pandas as pd
    from services.market_data_service import (
        _fetch_option_chain_raw,
        clear_options_cache,
    )

    clear_options_cache()

    mock_calls = pd.DataFrame({"strike": [150.0], "impliedVolatility": [0.3]})
    mock_puts = pd.DataFrame({"strike": [140.0], "impliedVolatility": [0.32]})
    mock_chain = MagicMock()
    mock_chain.calls = mock_calls
    mock_chain.puts = mock_puts
    mock_chain.underlying = {}

    mock_ticker = MagicMock()
    mock_ticker.option_chain = MagicMock(return_value=mock_chain)

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=Exception("connection refused"))
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__aenter__.return_value = mock_client

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", mock_client_cls),
        patch(
            "services.edge_cache_client.get_cached_option_chain",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("services.market_data_service.yf.Ticker", return_value=mock_ticker),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        chain = await _fetch_option_chain_raw("MSFT", "2026-06-19")

        assert chain is not None
        assert list(chain.calls["strike"]) == [150.0]
        # 首次嘗試 + 重試一次，共兩次呼叫，仍失敗後才降級
        assert mock_client.get.call_count == 2
        mock_ticker.option_chain.assert_called_once_with("2026-06-19")


@pytest.mark.asyncio
async def test_execute_api_call_respects_retry_after() -> None:
    """429 的 Retry-After 標頭直接成為閘門冷卻秒數。"""
    mock_func = MagicMock()
    mock_func.side_effect = [
        _Finnhub429("429 Too Many Requests", "0.15"),
        "recovered_after_retry",
    ]

    gate = _fgate()
    with patch.object(gate, "trip", wraps=gate.trip) as m_trip:
        t0 = time.monotonic()
        res = await _execute_api_call(mock_func)
    assert res == "recovered_after_retry"
    m_trip.assert_called_once_with(0.15)
    assert time.monotonic() - t0 >= 0.12


@pytest.mark.asyncio
async def test_execute_api_call_connection_error_retries_outside_slot() -> None:
    """連線錯誤：離開 slot 後睡眠再重試，睡眠期間不佔併發名額。"""
    in_flight_during_sleep: list[int] = []

    async def _fake_sleep(delay: float) -> None:
        in_flight_during_sleep.append(_fgate().in_flight())

    mock_func = MagicMock()
    mock_func.side_effect = [Exception("Connection aborted"), "ok"]
    with patch("asyncio.sleep", side_effect=_fake_sleep):
        assert await _execute_api_call(mock_func) == "ok"
    assert in_flight_during_sleep == [0]
    assert not _fgate().in_cooldown()


@pytest.mark.asyncio
async def test_get_quote_fast_fail_to_yfinance() -> None:
    """Test that get_quote bypasses Finnhub and directly calls yfinance when in rate limit cooldown."""
    import services.market_data_service as mds

    with (
        patch(
            "services.market_data_service.is_finnhub_rate_limited", return_value=True
        ),
        patch(
            "services.market_data_service.get_yfinance_quote", new_callable=AsyncMock
        ) as mock_yf_quote,
        patch(
            "services.market_data_service._execute_api_call", new_callable=AsyncMock
        ) as mock_exec_api,
    ):
        mock_yf_quote.return_value = {"c": 120.0}

        res = await mds.get_quote("AAPL")
        assert res == {"c": 120.0}

        # Verify yfinance was called and Finnhub was bypassed
        mock_yf_quote.assert_called_once_with("AAPL")
        mock_exec_api.assert_not_called()


@pytest.mark.asyncio
async def test_get_quote_futures_symbol_bypasses_finnhub() -> None:
    """Yahoo-style futures tickers (e.g. CL=F) must skip Finnhub's quote/symbol_lookup
    entirely and go straight to yfinance, since Finnhub doesn't recognize the =F suffix
    and would otherwise fast-fail with SYMBOL_NOT_FOUND."""
    import services.market_data_service as mds

    with (
        patch(
            "services.market_data_service.get_yfinance_quote", new_callable=AsyncMock
        ) as mock_yf_quote,
        patch(
            "services.market_data_service._execute_api_call", new_callable=AsyncMock
        ) as mock_exec_api,
    ):
        mock_yf_quote.return_value = {"c": 65.5}

        res = await mds.get_quote("CL=F")
        assert res == {"c": 65.5}

        mock_yf_quote.assert_called_once_with("CL=F")
        mock_exec_api.assert_not_called()


def test_is_finnhub_quote_stale_market_closed_is_never_stale() -> None:
    """收盤/週末時 Finnhub `t` 停在最後成交時間屬正常現象，不應被判定為過期。"""
    from services.market_data_service.quote import _is_finnhub_quote_stale

    with patch("services.market_data_service.quote.is_market_open", return_value=False):
        stale_data = {"c": 100.0, "t": time.time() - 999999}
        assert _is_finnhub_quote_stale(stale_data) is False


def test_is_finnhub_quote_stale_market_open_fresh_quote() -> None:
    """盤中且時間戳夠新鮮 (< 5 分鐘) 時不應判定為過期。"""
    from services.market_data_service.quote import _is_finnhub_quote_stale

    with patch("services.market_data_service.quote.is_market_open", return_value=True):
        fresh_data = {"c": 100.0, "t": time.time() - 30}
        assert _is_finnhub_quote_stale(fresh_data) is False


def test_is_finnhub_quote_stale_market_open_old_quote() -> None:
    """盤中但 `t` 超過 5 分鐘門檻（例如帳號無即時報價權限只回傳上一交易日收盤價）
    時應判定為過期。"""
    from services.market_data_service.quote import _is_finnhub_quote_stale

    with patch("services.market_data_service.quote.is_market_open", return_value=True):
        stale_data = {"c": 100.0, "t": time.time() - 3 * 86400}  # 3 天前收盤
        assert _is_finnhub_quote_stale(stale_data) is True


@pytest.mark.asyncio
async def test_get_quote_falls_back_to_yfinance_when_finnhub_quote_stale() -> None:
    """盤中若 Finnhub `/quote` 回傳的 `c>0` 但時間戳陳舊（無即時報價權限），
    get_quote() 應自動改用 yfinance，而非照單全收過期價格。"""
    import services.market_data_service as mds

    stale_finnhub_data = {
        "c": 266.47,
        "d": 10.21,
        "dp": 3.98,
        "h": 267.56,
        "l": 257.78,
        "o": 262.16,
        "pc": 256.26,
        "t": time.time() - 3 * 86400,
    }

    with (
        patch(
            "services.market_data_service.is_finnhub_rate_limited", return_value=False
        ),
        patch(
            "services.market_data_service._execute_api_call", new_callable=AsyncMock
        ) as mock_exec_api,
        patch(
            "services.market_data_service.get_yfinance_quote", new_callable=AsyncMock
        ) as mock_yf_quote,
        patch("services.market_data_service.quote.is_market_open", return_value=True),
    ):
        mock_exec_api.return_value = stale_finnhub_data
        mock_yf_quote.return_value = {"c": 261.70}

        res = await mds.get_quote("AMZN")

        assert res == {"c": 261.70}
        mock_yf_quote.assert_called_once_with("AMZN")


@pytest.mark.asyncio
async def test_get_quote_uses_finnhub_when_quote_is_fresh() -> None:
    """盤中若 Finnhub `/quote` 時間戳新鮮，維持原行為直接採用，不觸發 fallback。"""
    import services.market_data_service as mds

    fresh_finnhub_data = {"c": 266.47, "t": time.time() - 5}

    with (
        patch(
            "services.market_data_service.is_finnhub_rate_limited", return_value=False
        ),
        patch(
            "services.market_data_service._execute_api_call", new_callable=AsyncMock
        ) as mock_exec_api,
        patch(
            "services.market_data_service.get_yfinance_quote", new_callable=AsyncMock
        ) as mock_yf_quote,
        patch("services.market_data_service.quote.is_market_open", return_value=True),
    ):
        mock_exec_api.return_value = fresh_finnhub_data

        res = await mds.get_quote("AMZN")

        assert res == fresh_finnhub_data
        mock_yf_quote.assert_not_called()


@pytest.mark.asyncio
async def test_validate_symbol(mock_symbol_validation: Any):  # type: ignore
    validate_symbol = mock_symbol_validation.real_fn
    import sqlite3
    import config

    # 1. Invalid input or format mismatch
    assert not await validate_symbol("")
    assert not await validate_symbol("TOOLONGTICKERNAME")
    assert not await validate_symbol("INVALID$")

    # 2. Valid quote case (returns True)
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_get_quote:
        mock_get_quote.return_value = {"c": 150.0}
        assert await validate_symbol("AAPL")

    # 3. Failed quote, but exists in DB (market_cache)
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_get_quote:
        mock_get_quote.return_value = {}

        # Connect to test DB and insert the symbol into market_cache
        conn = sqlite3.connect(config.DB_NAME)
        cursor = conn.cursor()
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS market_cache (symbol TEXT PRIMARY KEY, max_pain REAL)"
        )
        cursor.execute(
            "INSERT OR REPLACE INTO market_cache (symbol, expiry, max_pain) VALUES ('XYZ', 'WEEKLY', 10.0)"
        )
        conn.commit()
        conn.close()

        assert await validate_symbol("XYZ")

    # 4. Failed quote, missing in DB, but matches standard ticker format (1-6 alphanumeric/dot/dash)
    with patch(
        "services.market_data_service.get_quote", new_callable=AsyncMock
    ) as mock_get_quote:
        mock_get_quote.return_value = {}

        # Make sure it's not in the DB
        conn = sqlite3.connect(config.DB_NAME)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM market_cache WHERE symbol = 'ABC'")
        conn.commit()
        conn.close()

        assert not await validate_symbol("ABC")


@pytest.mark.asyncio
async def test_get_vix_term_structure_success() -> None:
    """Test get_vix_term_structure successfully returns valid VTS ratio and state."""
    import pandas as pd
    from services.market_data_service import get_vix_term_structure

    vix_df = pd.DataFrame({"Close": [18.5]}, index=pd.to_datetime(["2026-05-25"]))
    vix3m_df = pd.DataFrame({"Close": [20.0]}, index=pd.to_datetime(["2026-05-25"]))

    with patch(
        "services.market_data_service.get_history_df",
        side_effect=[vix_df, vix3m_df],
    ):
        res = await get_vix_term_structure()
        assert res["is_valid"] is True
        assert res["vts_ratio"] == 0.925
        assert res["vts_state"] == "Contango"
        assert res["vix_front"] == 18.5
        assert res["vix_back"] == 20.0


@pytest.mark.asyncio
async def test_get_vix_term_structure_empty_dfs() -> None:
    """Test get_vix_term_structure safely handles empty history data."""
    import pandas as pd
    from services.market_data_service import get_vix_term_structure

    empty_df = pd.DataFrame()

    with patch(
        "services.market_data_service.get_history_df",
        side_effect=[empty_df, empty_df],
    ):
        res = await get_vix_term_structure()
        assert res["is_valid"] is False
        assert res["vts_ratio"] == 0.0
        assert res["vts_state"] == "UNKNOWN"
        assert res["vix_front"] is None


@pytest.mark.asyncio
async def test_get_vix_term_structure_invalid_values() -> None:
    """Test get_vix_term_structure rejects out-of-bounds or zero VIX values."""
    import pandas as pd
    import numpy as np
    from services.market_data_service import get_vix_term_structure

    # 1. Zero VIX
    vix_df_zero = pd.DataFrame({"Close": [0.0]}, index=pd.to_datetime(["2026-05-25"]))
    vix3m_df = pd.DataFrame({"Close": [20.0]}, index=pd.to_datetime(["2026-05-25"]))

    with patch(
        "services.market_data_service.get_history_df",
        side_effect=[vix_df_zero, vix3m_df],
    ):
        res = await get_vix_term_structure()
        assert res["is_valid"] is False
        assert res["vts_ratio"] == 0.0
        assert res["vts_state"] == "UNKNOWN"

    # 2. NaN value
    vix_df_nan = pd.DataFrame({"Close": [np.nan]}, index=pd.to_datetime(["2026-05-25"]))
    with patch(
        "services.market_data_service.get_history_df",
        side_effect=[vix_df_nan, vix3m_df],
    ):
        res_nan = await get_vix_term_structure()
        assert res_nan["is_valid"] is False
        assert res_nan["vts_ratio"] == 0.0


@pytest.mark.asyncio
async def test_get_vix_term_structure_exception() -> None:
    """Test get_vix_term_structure returns safe defaults on exception."""
    from services.market_data_service import get_vix_term_structure

    with patch(
        "services.market_data_service.get_history_df",
        side_effect=Exception("Network error"),
    ):
        res = await get_vix_term_structure()
        assert res["is_valid"] is False
        assert res["vts_ratio"] == 0.0
        assert res["vts_state"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_safe_yf_history_success_with_repair() -> None:
    """Test _safe_yf_history returns DataFrame directly when repair=True succeeds
    (with Edge disabled, so it exercises the direct-yfinance fallback path)."""
    import pandas as pd
    from services.market_data_service import _safe_yf_history

    mock_df = pd.DataFrame(
        {"Close": [150.0], "Open": [148.0]},
        index=pd.to_datetime(["2026-08-17"]),
    )
    mock_ticker = MagicMock()
    mock_ticker.ticker = "AAPL"
    mock_ticker.history = MagicMock(return_value=mock_df)

    with patch("config.TUNNEL_URL", ""):
        res = await _safe_yf_history(mock_ticker, period="2d")
    assert res is not None
    assert not res.empty
    assert res.iloc[0]["Close"] == 150.0
    mock_ticker.history.assert_called_once_with(
        period="2d", auto_adjust=True, repair=True
    )


@pytest.mark.asyncio
async def test_safe_yf_history_fallback_when_repair_raises_sklearn_missing() -> None:
    """Test _safe_yf_history gracefully retries with repair=False if repair=True raises
    ModuleNotFoundError (with Edge disabled, so it exercises the direct-yfinance path)."""
    import pandas as pd
    from services.market_data_service import _safe_yf_history

    mock_df = pd.DataFrame(
        {"Close": [200.0], "Open": [198.0]},
        index=pd.to_datetime(["2026-08-17"]),
    )
    mock_ticker = MagicMock()
    mock_ticker.ticker = "TSLA"
    # First call with repair=True raises ModuleNotFoundError, second with repair=False succeeds
    mock_ticker.history = MagicMock(
        side_effect=[
            ModuleNotFoundError("No module named 'sklearn'"),
            mock_df,
        ]
    )

    with patch("config.TUNNEL_URL", ""):
        res = await _safe_yf_history(mock_ticker, period="5d", interval="1d")
    assert res is not None
    assert not res.empty
    assert res.iloc[0]["Close"] == 200.0
    assert mock_ticker.history.call_count == 2
    mock_ticker.history.assert_any_call(
        period="5d", auto_adjust=True, repair=True, interval="1d"
    )
    mock_ticker.history.assert_any_call(
        period="5d", auto_adjust=True, repair=False, interval="1d"
    )


@pytest.mark.asyncio
async def test_safe_yf_history_prefers_edge_over_direct_yfinance() -> None:
    """Test _safe_yf_history hits the Edge tunnel first and skips direct yfinance
    entirely when Edge returns usable data."""
    from services.market_data_service import _safe_yf_history

    mock_ticker = MagicMock()
    mock_ticker.ticker = "NVDA"
    mock_ticker.history = MagicMock(
        side_effect=AssertionError(
            "direct yfinance should not be called when Edge succeeds"
        )
    )

    mock_edge_response = MagicMock()
    mock_edge_response.status_code = 200
    mock_edge_response.json.return_value = {
        "status": "success",
        "data": [
            {
                "Date": "2026-08-17 00:00:00+00:00",
                "Open": 120.0,
                "High": 125.0,
                "Low": 119.0,
                "Close": 124.0,
                "Volume": 50000,
            }
        ],
    }

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_edge_response)
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__aenter__.return_value = mock_client

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", mock_client_cls),
    ):
        res = await _safe_yf_history(mock_ticker, period="1mo", interval="1d")
        assert res is not None
        assert not res.empty
        assert res.iloc[0]["Close"] == 124.0
        mock_ticker.history.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_history_via_edge_handles_dst_mixed_offsets() -> None:
    """Test _fetch_history_via_edge tolerates a Date column whose rows carry
    different raw UTC offsets across a DST boundary (e.g. -0500 vs -0400),
    which plain pd.to_datetime() rejects with 'Mixed timezones detected'."""
    from services.market_data_service import _fetch_history_via_edge

    mock_edge_response = MagicMock()
    mock_edge_response.status_code = 200
    mock_edge_response.json.return_value = {
        "status": "success",
        "data": [
            {
                "Date": "2026-01-02 00:00:00-0500",
                "Open": 100.0,
                "High": 101.0,
                "Low": 99.0,
                "Close": 100.5,
                "Volume": 10000,
            },
            {
                "Date": "2026-07-20 00:00:00-0400",
                "Open": 110.0,
                "High": 111.0,
                "Low": 109.0,
                "Close": 110.5,
                "Volume": 20000,
            },
        ],
    }

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_edge_response)
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__aenter__.return_value = mock_client

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", mock_client_cls),
    ):
        df = await _fetch_history_via_edge("ETN", period="1y", interval="1d")

        assert df is not None
        assert not df.empty
        assert len(df) == 2
        assert str(df.index.tz) == "America/New_York"
        assert df.iloc[0]["Close"] == 100.5
        assert df.iloc[1]["Close"] == 110.5


@pytest.mark.asyncio
async def test_safe_yf_history_falls_back_to_direct_when_edge_fails() -> None:
    """Test _safe_yf_history falls back to direct yfinance (降級) when the Edge
    tunnel is configured but unreachable/fails."""
    import pandas as pd
    from services.market_data_service import _safe_yf_history

    mock_df = pd.DataFrame(
        {"Close": [124.0], "Open": [120.0]},
        index=pd.to_datetime(["2026-08-17"]),
    )
    mock_ticker = MagicMock()
    mock_ticker.ticker = "NVDA"
    mock_ticker.history = MagicMock(return_value=mock_df)

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=Exception("connection refused"))
    mock_client_cls = MagicMock()
    mock_client_cls.return_value.__aenter__.return_value = mock_client

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", mock_client_cls),
    ):
        res = await _safe_yf_history(mock_ticker, period="1mo", interval="1d")
        assert res is not None
        assert not res.empty
        assert res.iloc[0]["Close"] == 124.0
        mock_ticker.history.assert_called_once_with(
            period="1mo", auto_adjust=True, repair=True, interval="1d"
        )


def test_finnhub_gate_policy_structure() -> None:
    """Finnhub 閘門：50/60s 窗口、互動保留 15（背景最多 35）、每秒 burst 3、併發 5/背景 2。"""
    p = _fgate().policy
    assert (p.window_limit, p.window_seconds) == (50, 60.0)
    assert p.interactive_reserve == 15
    assert p.burst_limit == 3
    assert (p.max_concurrency, p.bg_concurrency) == (5, 2)
    assert p.background_fail_fast_in_cooldown is False


@pytest.mark.asyncio
async def test_execute_api_call_interactive_fast_circuit_on_429() -> None:
    """互動請求遇 429：不 sleep、不重試，直接外拋並啟動冷卻。"""
    from services.market_data_service import mark_interactive_request

    mock_func = MagicMock()
    mock_func.side_effect = Exception("429 Too Many Requests")

    with (
        mark_interactive_request(),
        patch("asyncio.sleep", new_callable=AsyncMock) as m_sleep,
    ):
        with pytest.raises(Exception, match="429"):
            await _execute_api_call(mock_func)
        m_sleep.assert_not_called()

    # 互動 429 不重試
    assert mock_func.call_count == 1
    assert _fgate().in_cooldown()
    assert _fgate().in_flight() == 0


@pytest.mark.asyncio
async def test_execute_api_call_interactive_fast_circuit_when_in_cooldown() -> None:
    """冷卻中互動請求不進佇列：快速熔斷，訊息維持舊字串（呼叫端以字串判斷）。"""
    from services.market_data_service import mark_interactive_request

    mock_func = MagicMock()
    _fgate().trip(retry_after=10)

    with (
        mark_interactive_request(),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        with pytest.raises(
            Exception, match="Finnhub rate limited, fast-circuit to fallback"
        ) as ei:
            await _execute_api_call(mock_func)

    assert isinstance(ei.value, rate_gate.RateGateCooldownError)
    mock_func.assert_not_called()


@pytest.mark.asyncio
async def test_execute_api_call_cooldown_while_queued_spends_no_budget() -> None:
    """排隊期間才開始冷卻：佇列中的互動請求被快速熔斷，且不消耗窗口配額。"""
    import asyncio

    from services.market_data_service import mark_interactive_request

    from dataclasses import replace

    # 關掉 burst／最小間隔，避免佔滿併發名額的前置步驟被每秒 3 次的 burst 拖慢
    relaxed = replace(rate_gate.POLICIES["finnhub"], burst_limit=None, min_interval=0)
    rate_gate.reset_for_tests()
    with patch.dict(rate_gate.POLICIES, {"finnhub": relaxed}):
        gate = _fgate()
    held = []
    for _ in range(gate.policy.max_concurrency):  # 佔滿總併發，讓測試中的呼叫必須排隊
        with mark_interactive_request():
            held.append(await gate.acquire())
    granted_before = len(gate._state().window)

    mock_func = MagicMock()

    async def _call() -> None:
        with mark_interactive_request():
            await _execute_api_call(mock_func)

    task = asyncio.create_task(_call())
    for _ in range(5):
        await asyncio.sleep(0)
    assert gate.queue_depth("interactive") == 1

    gate.trip(retry_after=10)  # 兄弟請求在此刻觸發冷卻
    try:
        with pytest.raises(
            Exception, match="Finnhub rate limited, fast-circuit to fallback"
        ):
            await asyncio.wait_for(task, 2)
        mock_func.assert_not_called()
        # 核心斷言：被熔斷的請求沒有扣到窗口配額
        assert len(gate._state().window) == granted_before
    finally:
        for t in held:
            gate.release(t)
    assert gate.in_flight() == 0


# ---------------------------------------------------------------------------
# Alpaca 串流 Tier 0
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_quote_uses_alpaca_stream_snapshot_when_available() -> None:
    import services.market_data_service as mds
    from services.alpaca_stream_service import get_stream_service, set_stream_service

    snapshot = {"c": 101.0, "d": 1.0, "dp": 1.0, "h": 102.0, "l": 99.0,
                "o": 100.0, "pc": 100.0, "t": int(time.time())}  # fmt: skip
    fake = MagicMock()
    fake.get_quote_snapshot.return_value = snapshot
    original = get_stream_service()
    mds.clear_quote_cache()
    try:
        set_stream_service(fake)
        with patch(
            "services.market_data_service._execute_api_call", new_callable=AsyncMock
        ) as mock_exec_api:
            res = await mds.get_quote("TIERZ")
        assert res == snapshot
        mock_exec_api.assert_not_called()
    finally:
        set_stream_service(original)
        mds.clear_quote_cache()


@pytest.mark.asyncio
async def test_get_quote_falls_through_to_finnhub_when_stream_has_no_snapshot() -> None:
    import services.market_data_service as mds
    from services.alpaca_stream_service import get_stream_service, set_stream_service

    fake = MagicMock()
    fake.get_quote_snapshot.return_value = None
    fresh = {"c": 50.0, "t": time.time() - 5}
    original = get_stream_service()
    mds.clear_quote_cache()
    try:
        set_stream_service(fake)
        with (
            patch(
                "services.market_data_service.is_finnhub_rate_limited",
                return_value=False,
            ),
            patch(
                "services.market_data_service._execute_api_call",
                new_callable=AsyncMock,
                return_value=fresh,
            ),
            patch(
                "services.market_data_service.quote.is_market_open", return_value=True
            ),
        ):
            res = await mds.get_quote("TIERY")
        assert res == fresh
        fake.get_quote_snapshot.assert_called_once_with("TIERY")
    finally:
        set_stream_service(original)
        mds.clear_quote_cache()


@pytest.mark.asyncio
async def test_get_quote_indices_never_consult_stream() -> None:
    import services.market_data_service as mds
    from services.alpaca_stream_service import get_stream_service, set_stream_service

    fake = MagicMock()
    original = get_stream_service()
    mds.clear_quote_cache()
    try:
        set_stream_service(fake)
        with patch(
            "services.market_data_service.get_yfinance_quote",
            new_callable=AsyncMock,
            return_value={"c": 20.0},
        ):
            await mds.get_quote("^VIX")
        fake.get_quote_snapshot.assert_not_called()
    finally:
        set_stream_service(original)
        mds.clear_quote_cache()


# ---------------------------------------------------------------------------
# PR-A：bar 對齊快取／背景 force_refresh／Yahoo 統一預算與 429 冷卻
# ---------------------------------------------------------------------------
def _ohlcv_df() -> Any:
    import pandas as pd

    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [95.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.to_datetime(["2026-05-25"]),
    )
    df.index.name = "Date"
    return df


@pytest.fixture
def _yahoo_clean() -> Any:
    from services.market_data_service import clear_history_cache

    def _reset() -> None:
        rate_gate.reset_for_tests()
        clear_history_cache()

    _reset()
    yield
    _reset()


@pytest.mark.asyncio
async def test_background_intraday_force_refresh_uses_bar_aligned_cache(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import get_history_df

    ticker = MagicMock()
    ticker.ticker = "AAPL"
    ticker.history = MagicMock(return_value=_ohlcv_df())
    with (
        patch("config.TUNNEL_URL", ""),
        patch("services.market_data_service.yf.Ticker", return_value=ticker) as m_t,
    ):
        await get_history_df("AAPL", period="5d", interval="15m", force_refresh=True)
        await get_history_df("AAPL", period="5d", interval="15m", force_refresh=True)
        assert m_t.call_count == 1  # 第二次由快取承接


@pytest.mark.asyncio
async def test_interactive_intraday_force_refresh_refetches(_yahoo_clean: Any) -> None:
    from services.market_data_service import get_history_df, mark_interactive_request

    ticker = MagicMock()
    ticker.ticker = "AAPL"
    ticker.history = MagicMock(return_value=_ohlcv_df())
    with (
        patch("config.TUNNEL_URL", ""),
        patch("services.market_data_service.yf.Ticker", return_value=ticker) as m_t,
    ):
        await get_history_df("AAPL", period="5d", interval="15m")
        with mark_interactive_request():
            await get_history_df(
                "AAPL", period="5d", interval="15m", force_refresh=True
            )
        assert m_t.call_count == 2


@pytest.mark.asyncio
async def test_background_daily_force_refresh_still_refetches(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import get_history_df

    ticker = MagicMock()
    ticker.ticker = "AAPL"
    ticker.history = MagicMock(return_value=_ohlcv_df())
    with (
        patch("config.TUNNEL_URL", ""),
        patch("services.market_data_service.yf.Ticker", return_value=ticker) as m_t,
    ):
        await get_history_df("AAPL", period="1y", interval="1d")
        await get_history_df("AAPL", period="1y", interval="1d", force_refresh=True)
        assert m_t.call_count == 2


def _edge_429_client() -> Any:
    resp = MagicMock()
    resp.status_code = 429
    resp.headers = {}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    return cls, client


@pytest.mark.asyncio
async def test_edge_429_skips_direct_and_enters_cooldown(_yahoo_clean: Any) -> None:
    from services.market_data_service import (
        get_history_df,
        is_yahoo_rate_limited,
    )

    cls, client = _edge_429_client()
    ticker = MagicMock()
    ticker.ticker = "AAPL"
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
        patch("services.market_data_service.yf.Ticker", return_value=ticker),
        patch(
            "services.market_data_service.quote._direct_yf_history",
            new_callable=AsyncMock,
        ) as m_direct,
    ):
        df = await get_history_df("AAPL", period="1y", interval="1d")
        assert df.empty
        m_direct.assert_not_called()
        assert is_yahoo_rate_limited() is True
        assert client.get.await_count == 1

        # 冷卻中再次呼叫：不發請求、仍不直連
        await get_history_df("MSFT", period="1y", interval="1d")
        assert client.get.await_count == 1
        m_direct.assert_not_called()


@pytest.mark.asyncio
async def test_edge_json_rate_limited_status_marks_cooldown(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import (
        YahooRateLimitedError,
        _fetch_history_via_edge,
        is_yahoo_rate_limited,
    )

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "rate_limited"}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
    ):
        with pytest.raises(YahooRateLimitedError):
            await _fetch_history_via_edge("AAPL", period="1y", interval="1d")
    assert is_yahoo_rate_limited() is True


def test_yahoo_backoff_exponential_and_reset(_yahoo_clean: Any) -> None:
    from services.market_data_service import (
        mark_yahoo_ok,
        mark_yahoo_rate_limited,
    )

    clock = [1000.0]
    with patch.object(rate_gate, "_clock", lambda: clock[0]):
        mark_yahoo_rate_limited()
        assert _ygate()._cd_until == pytest.approx(1060.0)
        clock[0] = 1061.0  # 冷卻結束後再次限流才升級
        mark_yahoo_rate_limited()
        assert _ygate()._backoff == 120.0
        for _ in range(10):
            clock[0] = _ygate()._cd_until + 1
            mark_yahoo_rate_limited()
        assert _ygate()._backoff == 900.0
        clock[0] = _ygate()._cd_until + 1
        mark_yahoo_ok(clock[0])  # 冷卻已結束且請求晚於最近一次 429：重置
        assert _ygate()._backoff == 0.0
        clock[0] = _ygate()._cd_until + 1
        mark_yahoo_rate_limited(retry_after=30)
        assert _ygate()._cd_until == pytest.approx(clock[0] + 30)


def test_yahoo_backoff_not_escalated_during_cooldown(_yahoo_clean: Any) -> None:
    """同一波多個在途請求各自 429：冷卻中不重複升級退避倍數。"""
    from services.market_data_service import mark_yahoo_rate_limited

    with patch.object(rate_gate, "_clock", return_value=1000.0):
        mark_yahoo_rate_limited()
        for _ in range(5):
            mark_yahoo_rate_limited()
        assert _ygate()._backoff == 60.0
        assert _ygate()._cd_until == pytest.approx(1060.0)
        # 冷卻中的 Retry-After 較短：不縮短；較長：延長，但仍不升級倍數
        mark_yahoo_rate_limited(retry_after=10)
        assert _ygate()._cd_until == pytest.approx(1060.0)
        mark_yahoo_rate_limited(retry_after=300)
        assert _ygate()._cd_until == pytest.approx(1300.0)
        assert _ygate()._backoff == 60.0


def test_is_yf_rate_limit_error_ignores_epoch_timestamp() -> None:
    from services.market_data_service import is_yf_rate_limit_error

    assert is_yf_rate_limit_error(ValueError("period1=1791429600 bad")) is False
    assert is_yf_rate_limit_error(ValueError("HTTP Error 429: x")) is True
    assert is_yf_rate_limit_error(ValueError("Too Many Requests.")) is True
    assert is_yf_rate_limit_error(ValueError("TOO MANY REQUESTS")) is True

    class YFRateLimitError(Exception):
        pass

    assert is_yf_rate_limit_error(YFRateLimitError("x")) is True


@pytest.mark.asyncio
async def test_call_yf_rate_limit_marks_cooldown_and_success_resets_backoff(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import call_yf, is_yahoo_rate_limited

    def _boom() -> None:
        raise Exception("Too Many Requests. Rate limited.")

    with pytest.raises(Exception, match="Too Many"):
        await call_yf(_boom)
    assert is_yahoo_rate_limited() is True
    assert _ygate()._backoff == 60.0

    # 非限流錯誤不設冷卻；成功呼叫重置退避
    _ygate()._cd_until = 0.0
    assert await call_yf(lambda: 1) == 1
    assert _ygate()._backoff == 0.0


@pytest.mark.asyncio
async def test_retry_once_does_not_retry_rate_limit(_yahoo_clean: Any) -> None:
    from services.market_data_service.options import _retry_once

    calls = 0

    async def _fn() -> None:
        nonlocal calls
        calls += 1
        raise Exception("429 Too Many Requests")

    with pytest.raises(Exception, match="429"):
        await _retry_once(_fn, delay=0)
    assert calls == 1


def _edge_resp(status: int, body: Any = None, headers: Any = None) -> Any:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {}
    resp.json.return_value = body or {}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    return client


@pytest.mark.asyncio
async def test_edge_options_429_enters_cooldown_and_success_resets(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import (
        YahooRateLimitedError,
        is_yahoo_rate_limited,
    )
    from services.market_data_service.options import _edge_get_counted

    with pytest.raises(YahooRateLimitedError):
        await _edge_get_counted(_edge_resp(429, headers={"Retry-After": "120"}), "u")
    assert is_yahoo_rate_limited() is True

    _ygate()._cd_until = 0.0
    _ygate()._backoff = 240.0
    await _edge_get_counted(_edge_resp(200, {"status": "success", "data": []}), "u")
    assert _ygate()._backoff == 0.0


@pytest.mark.asyncio
async def test_edge_busy_503_returns_none_without_direct_or_cooldown(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import get_history_df, is_yahoo_rate_limited

    client = _edge_resp(503, {"status": "busy"})
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    ticker = MagicMock()
    ticker.ticker = "AAPL"
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
        patch("services.market_data_service.yf.Ticker", return_value=ticker),
        patch(
            "services.market_data_service.quote._direct_yf_history",
            new_callable=AsyncMock,
        ) as m_direct,
    ):
        df = await get_history_df("AAPL", period="1y", interval="1d")
    assert df.empty
    m_direct.assert_not_called()
    assert is_yahoo_rate_limited() is False


@pytest.mark.asyncio
async def test_edge_busy_status_body_returns_none_without_direct(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import YahooEdgeBusyError, _fetch_history_via_edge

    client = _edge_resp(200, {"status": "busy"})
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
    ):
        with pytest.raises(YahooEdgeBusyError):
            await _fetch_history_via_edge("AAPL", period="1y", interval="1d")


@pytest.mark.asyncio
async def test_stale_daily_cache_returned_on_fetch_failure(_yahoo_clean: Any) -> None:
    from services.market_data_service import _history_cache, get_history_df

    now = time.time()
    _history_cache[("AAPL", "1y", "1d")] = (_ohlcv_df(), now - 3600)  # 逾期 1 小時
    with patch(
        "services.market_data_service.history._safe_yf_history",
        new_callable=AsyncMock,
        return_value=None,
    ):
        df = await get_history_df("AAPL", period="1y", interval="1d")
    assert not df.empty
    assert float(df["Close"].iloc[0]) == 102.0


@pytest.mark.asyncio
async def test_stale_daily_cache_not_used_beyond_24h_or_intraday(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import _history_cache, get_history_df

    now = time.time()
    _history_cache[("AAPL", "1y", "1d")] = (_ohlcv_df(), now - 90000)
    _history_cache[("AAPL", "5d", "15m")] = (_ohlcv_df(), now - 3600)
    with patch(
        "services.market_data_service.history._safe_yf_history",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert (await get_history_df("AAPL", period="1y", interval="1d")).empty
        assert (await get_history_df("AAPL", period="5d", interval="15m")).empty


@pytest.mark.asyncio
async def test_yahoo_slot_entered_on_edge_path(_yahoo_clean: Any) -> None:
    from contextlib import asynccontextmanager

    from services.market_data_service import _fetch_history_via_edge

    entered: list[int] = []

    @asynccontextmanager
    async def _fake_slot() -> Any:
        entered.append(1)
        yield

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "success", "data": []}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
        patch("services.market_data_service._core.yahoo_slot", _fake_slot),
    ):
        await _fetch_history_via_edge("AAPL", period="1y", interval="1d")
    assert entered == [1]


@pytest.mark.asyncio
async def test_edge_connection_error_not_counted_as_yahoo_call(
    _yahoo_clean: Any,
) -> None:
    """edge 連不上／逾時（沒拿到 HTTP 回應）不計入 Yahoo 呼叫。"""
    from services import api_budget
    from services.market_data_service.options import _edge_get_counted

    api_budget.reset_for_tests()
    client = AsyncMock()
    client.get = AsyncMock(side_effect=ConnectionError("down"))
    with pytest.raises(ConnectionError):
        await _edge_get_counted(client, "u")
    assert not any(k.startswith("yahoo/edge_options") for k in api_budget.snapshot())

    await _edge_get_counted(_edge_resp(200, {"status": "success"}), "u")
    snap = api_budget.snapshot()
    assert sum(v for k, v in snap.items() if k.startswith("yahoo/edge_options")) == 1


@pytest.mark.asyncio
async def test_yahoo_429_counted_in_budget_for_edge_and_direct(
    _yahoo_clean: Any,
) -> None:
    from services import api_budget
    from services.market_data_service import call_yf
    from services.market_data_service.options import _edge_get_counted

    api_budget.reset_for_tests()
    with pytest.raises(Exception):
        await _edge_get_counted(_edge_resp(429), "u")
    assert api_budget.snapshot()["yahoo/edge_options/429"] == 1

    _ygate()._cd_until = 0.0

    def history() -> None:
        raise Exception("Too Many Requests")

    with pytest.raises(Exception):
        await call_yf(history)
    assert api_budget.snapshot()["yahoo/history/429"] == 1


def test_mark_yahoo_ok_does_not_reset_for_request_sent_before_429(
    _yahoo_clean: Any,
) -> None:
    """429 之前送出、之後才成功的請求不得重置退避；冷卻中也一律不重置。"""
    from services.market_data_service import (
        mark_yahoo_ok,
        mark_yahoo_rate_limited,
    )

    clock = [1000.0]
    with patch.object(rate_gate, "_clock", lambda: clock[0]):
        mark_yahoo_rate_limited()  # t=1000，退避 60
        assert _ygate()._backoff == 60.0
        clock[0] = 1100.0  # 冷卻已過
        mark_yahoo_ok(999.0)  # 請求在 429 之前送出
        assert _ygate()._backoff == 60.0
        mark_yahoo_ok(1000.0)  # 與 429 同時刻：不算「晚於」
        assert _ygate()._backoff == 60.0
        mark_yahoo_ok(1050.0)  # 429 之後送出：重置
        assert _ygate()._backoff == 0.0
        # 冷卻中一律不重置
        clock[0] = 1200.0
        mark_yahoo_rate_limited()
        clock[0] = 1210.0
        mark_yahoo_ok(1205.0)
        assert _ygate()._backoff == 60.0


@pytest.mark.asyncio
async def test_call_yf_in_cooldown_does_not_call_func(_yahoo_clean: Any) -> None:
    from services.market_data_service import YahooRateLimitedError, call_yf

    _ygate().trip(retry_after=60)
    func = MagicMock(return_value=1)
    with pytest.raises(YahooRateLimitedError):
        await call_yf(func)
    func.assert_not_called()


@pytest.mark.asyncio
async def test_cooldown_started_while_queued_fails_queued_requests(
    _yahoo_clean: Any,
) -> None:
    """排隊期間才開始冷卻：閘門讓佇列中的請求以冷卻例外失敗，不送出 edge 請求、
    也不呼叫 yfinance，且不消耗配額。"""
    import asyncio

    from services.market_data_service import (
        YahooRateLimitedError,
        call_yf,
        edge_get_yahoo,
    )

    gate = _ygate()
    held = [await gate.acquire() for _ in range(gate.policy.bg_concurrency)]
    granted_before = len(gate._state().window)

    client = _edge_resp(200, {"status": "success"})
    func = MagicMock(return_value=1)
    t_edge = asyncio.create_task(edge_get_yahoo(client, "u", "edge_history"))
    t_yf = asyncio.create_task(call_yf(func))
    for _ in range(5):
        await asyncio.sleep(0)
    assert gate.queue_depth("background") == 2

    gate.trip(retry_after=60)  # 排隊中冷卻開始
    with pytest.raises(YahooRateLimitedError):
        await asyncio.wait_for(t_edge, 2)
    with pytest.raises(YahooRateLimitedError):
        await asyncio.wait_for(t_yf, 2)
    client.get.assert_not_called()
    func.assert_not_called()
    assert len(gate._state().window) == granted_before
    for t in held:
        gate.release(t)


@pytest.mark.asyncio
async def test_yahoo_slot_maps_gate_errors(_yahoo_clean: Any) -> None:
    """冷卻 → YahooRateLimitedError；排隊逾時／佇列滿載 → YahooEdgeBusyError（暫時性，不冷卻）。"""
    import asyncio
    from dataclasses import replace
    from unittest.mock import patch as _patch

    from services.market_data_service import (
        YahooEdgeBusyError,
        YahooRateLimitedError,
        yahoo_slot,
    )

    # 冷卻
    _ygate().trip(retry_after=30)
    with pytest.raises(YahooRateLimitedError):
        async with yahoo_slot():
            pass
    rate_gate.reset_for_tests()

    # 排隊逾時與佇列滿載：以極短 max_wait 與深度 1 的政策重建 yahoo 閘門
    tight = replace(
        rate_gate.POLICIES["yahoo"],
        max_concurrency=1,
        background_concurrency=1,
        max_wait_background=0.05,
        max_queue_depth_background=1,
    )
    with _patch.dict(rate_gate.POLICIES, {"yahoo": tight}):
        rate_gate.reset_for_tests()
        gate = _ygate()
        held = await gate.acquire()
        with pytest.raises(YahooEdgeBusyError):  # 逾時
            async with yahoo_slot():
                pass
        waiter = asyncio.create_task(gate.acquire())
        for _ in range(5):
            await asyncio.sleep(0)
        with pytest.raises(YahooEdgeBusyError):  # 佇列已滿
            async with yahoo_slot():
                pass
        gate.release(held)
        gate.release(await asyncio.wait_for(waiter, 1))
        assert not gate.in_cooldown()  # 暫時性失敗不啟動冷卻
    rate_gate.reset_for_tests()


@pytest.mark.asyncio
async def test_edge_get_yahoo_returns_parsed_json_once(_yahoo_clean: Any) -> None:
    from services.market_data_service import edge_get_yahoo

    client = _edge_resp(200, {"status": "success", "data": [1]})
    res = await edge_get_yahoo(client, "u", "edge_history")
    assert res.data == {"status": "success", "data": [1]}
    assert res.response.json.call_count == 1


@pytest.mark.asyncio
async def test_edge_timeout_is_busy_but_connect_error_propagates(
    _yahoo_clean: Any,
) -> None:
    import httpx

    from services.market_data_service import (
        YahooEdgeBusyError,
        edge_get_yahoo,
        is_yahoo_rate_limited,
    )

    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(YahooEdgeBusyError):
        await edge_get_yahoo(client, "u", "edge_history")
    assert is_yahoo_rate_limited() is False

    client.get = AsyncMock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(httpx.ConnectError):
        await edge_get_yahoo(client, "u", "edge_history")


@pytest.mark.asyncio
async def test_edge_timeout_history_returns_empty_without_direct(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import get_history_df, is_yahoo_rate_limited
    import httpx

    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    ticker = MagicMock()
    ticker.ticker = "AAPL"
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
        patch("services.market_data_service.yf.Ticker", return_value=ticker),
        patch(
            "services.market_data_service.quote._direct_yf_history",
            new_callable=AsyncMock,
        ) as m_direct,
    ):
        df = await get_history_df("AAPL", period="1y", interval="1d")
    assert df.empty
    m_direct.assert_not_called()
    assert is_yahoo_rate_limited() is False


@pytest.mark.asyncio
async def test_edge_connect_error_history_falls_back_to_direct(
    _yahoo_clean: Any,
) -> None:
    from services.market_data_service import get_history_df
    import httpx

    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("down"))
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client
    ticker = MagicMock()
    ticker.ticker = "AAPL"
    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
        patch("services.market_data_service.yf.Ticker", return_value=ticker),
        patch(
            "services.market_data_service.quote._direct_yf_history",
            new_callable=AsyncMock,
            return_value=_ohlcv_df(),
        ) as m_direct,
    ):
        df = await get_history_df("AAPL", period="1y", interval="1d")
    assert not df.empty
    m_direct.assert_called_once()


@pytest.mark.asyncio
async def test_retry_once_does_not_retry_edge_busy(_yahoo_clean: Any) -> None:
    from services.market_data_service import YahooEdgeBusyError
    from services.market_data_service.options import _retry_once

    calls = 0

    async def _fn() -> None:
        nonlocal calls
        calls += 1
        raise YahooEdgeBusyError("busy")

    with pytest.raises(YahooEdgeBusyError):
        await _retry_once(_fn, delay=0)
    assert calls == 1


@pytest.mark.asyncio
async def test_options_edge_busy_does_not_fall_back_to_direct(
    _yahoo_clean: Any,
) -> None:
    """期權到期日／期權鏈：edge 忙碌（503 或逾時）不重試、不降級本地直連。"""
    import httpx

    from services.market_data_service import options as opt

    for side_effect, resp_client in (
        (httpx.ReadTimeout("slow"), None),
        (None, _edge_resp(503, {"status": "busy"})),
    ):
        if resp_client is None:
            client = AsyncMock()
            client.get = AsyncMock(side_effect=side_effect)
        else:
            client = resp_client
        cls = MagicMock()
        cls.return_value.__aenter__.return_value = client
        with (
            patch("config.TUNNEL_URL", "http://edge-node:8000"),
            patch("httpx.AsyncClient", cls),
            patch.object(opt, "call_yf", new_callable=AsyncMock) as m_yf,
            patch(
                "services.edge_cache_client.get_cached_option_chain",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            assert await opt._fetch_option_expiries_uncached("AAPL", time.time()) == []
            assert (
                await opt._fetch_option_chain_raw("AAPL", "2026-10-16", force_live=True)
                is None
            )
        m_yf.assert_not_called()
        assert client.get.await_count == 2  # 到期日、期權鏈各一次，無重試


@pytest.mark.asyncio
async def test_stale_cache_not_used_for_live_daily_periods(_yahoo_clean: Any) -> None:
    from services.market_data_service import _history_cache, get_history_df

    now = time.time()
    _history_cache[("^VIX", "5d", "1d")] = (_ohlcv_df(), now - 3600)
    _history_cache[("^VIX", "1mo", "1d")] = (_ohlcv_df(), now - 3600)
    with patch(
        "services.market_data_service.history._safe_yf_history",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert (await get_history_df("^VIX", period="5d", interval="1d")).empty
        assert not (await get_history_df("^VIX", period="1mo", interval="1d")).empty


@pytest.mark.asyncio
async def test_direct_yf_history_gate_busy_returns_none_without_repair_retry(
    _yahoo_clean: Any,
) -> None:
    """Yahoo 閘門排隊逾時／滿載：直連 K 線回 None，不以 repair=False 再排隊一輪，也不啟動冷卻。"""
    from services.market_data_service import YahooEdgeBusyError, is_yahoo_rate_limited
    from services.market_data_service.quote import _direct_yf_history

    with patch(
        "services.market_data_service.quote.call_yf",
        new_callable=AsyncMock,
        side_effect=YahooEdgeBusyError("gate busy"),
    ) as m_call:
        assert await _direct_yf_history(MagicMock(), period="1y") is None
    assert m_call.await_count == 1
    assert is_yahoo_rate_limited() is False


@pytest.mark.parametrize(
    ("tz", "start", "interval", "expected"),
    [
        # 芝加哥盤中：轉為美東
        ("America/Chicago", "2026-12-02 08:30", "15m", "2026-12-02 09:30"),
        # 芝加哥日線：日期與時刻維持不變
        ("America/Chicago", "2026-12-02 00:00", "1d", "2026-12-02 00:00"),
        # 已是紐約時區的盤中：不變
        ("America/New_York", "2026-12-02 09:30", "15m", "2026-12-02 09:30"),
    ],
)
@pytest.mark.asyncio
async def test_history_tz_index_is_naive_eastern(
    _yahoo_clean: Any, tz: str, start: str, interval: str, expected: str
) -> None:
    import pandas as pd

    from services.market_data_service import get_history_df

    raw = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [103.0],
            "Low": [99.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.DatetimeIndex([pd.Timestamp(start, tz=tz)]),
    )
    with patch(
        "services.market_data_service.history._safe_yf_history",
        new_callable=AsyncMock,
        return_value=raw,
    ):
        df = await get_history_df("^VIX", period="5d", interval=interval)
    assert df.index.tz is None
    assert df.index[0] == pd.Timestamp(expected)


@pytest.mark.asyncio
async def test_prepost_edge_url_and_direct_kwargs(_yahoo_clean: Any) -> None:
    """prepost=True 時 Edge URL 附帶 prepost=true、直連傳 prepost=True；預設不帶。"""
    import pandas as pd

    from services.market_data_service import _fetch_history_via_edge
    from services.market_data_service.quote import _direct_yf_history

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "success", "data": []}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    cls = MagicMock()
    cls.return_value.__aenter__.return_value = client

    with (
        patch("config.TUNNEL_URL", "http://edge-node:8000"),
        patch("httpx.AsyncClient", cls),
    ):
        await _fetch_history_via_edge("AAPL", period="2d", interval="5m")
        url_default = client.get.call_args_list[0].args[0]
        assert "prepost" not in url_default

        await _fetch_history_via_edge("AAPL", period="2d", interval="5m", prepost=True)
        url_prepost = client.get.call_args_list[1].args[0]
        assert "prepost=true" in url_prepost

    mock_df = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5]},
        index=pd.to_datetime(["2026-10-11 21:05"]),
    )
    mock_ticker = MagicMock()
    mock_ticker.history = MagicMock(
        side_effect=[mock_df, RuntimeError("repair fail"), mock_df]
    )

    await _direct_yf_history(mock_ticker, period="2d", interval="5m")
    mock_ticker.history.assert_called_with(
        period="2d", auto_adjust=True, repair=True, interval="5m"
    )

    await _direct_yf_history(mock_ticker, period="2d", interval="5m", prepost=True)
    mock_ticker.history.assert_any_call(
        period="2d", auto_adjust=True, repair=True, interval="5m", prepost=True
    )
    mock_ticker.history.assert_any_call(
        period="2d", auto_adjust=True, repair=False, interval="5m", prepost=True
    )


@pytest.mark.asyncio
async def test_get_history_df_prepost_isolated_cache_key(_yahoo_clean: Any) -> None:
    """get_history_df(..., prepost=True) 使用獨立 4-tuple 快取鍵且與 prepost=False 隔離。"""
    import pandas as pd

    from services.market_data_service import _history_cache, get_history_df

    rth_df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [101.0],
            "Low": [99.0],
            "Close": [100.5],
            "Volume": [1000],
        },
        index=pd.DatetimeIndex(
            [pd.Timestamp("2026-10-09 15:45", tz="America/New_York")]
        ),
    )
    ext_df = pd.DataFrame(
        {
            "Open": [102.0],
            "High": [103.0],
            "Low": [101.5],
            "Close": [102.5],
            "Volume": [200],
        },
        index=pd.DatetimeIndex(
            [pd.Timestamp("2026-10-11 21:05", tz="America/New_York")]
        ),
    )

    with patch(
        "services.market_data_service.history._safe_yf_history",
        new_callable=AsyncMock,
        side_effect=[rth_df, ext_df],
    ) as m_safe:
        got_rth = await get_history_df("AAPL", period="5d", interval="15m")
        got_ext = await get_history_df(
            "AAPL", period="5d", interval="15m", prepost=True
        )

    assert m_safe.await_count == 2
    assert float(got_rth["Close"].iloc[0]) == 100.5
    assert float(got_ext["Close"].iloc[0]) == 102.5
    assert got_ext.index.tz is None
    assert got_ext.index[0] == pd.Timestamp("2026-10-11 21:05")
    assert ("AAPL", "5d", "15m") in _history_cache
    assert ("AAPL", "5d", "15m", True) in _history_cache


@pytest.mark.asyncio
async def test_get_quote_include_extended_uses_5m_prepost_when_finnhub_stale() -> None:
    """延長時段 include_extended=True：Finnhub 時間戳陳舊時轉向 yfinance 5m prepost，
    並以官方日線 pc 計算 d/dp，寫入隔離的 __ext 快取。"""
    import pandas as pd
    import services.market_data_service as mds

    mds.clear_quote_cache()
    daily_df = pd.DataFrame(
        {
            "Open": [198.0, 199.0],
            "High": [201.0, 202.0],
            "Low": [197.0, 198.0],
            "Close": [199.0, 200.0],
        },
        index=pd.DatetimeIndex(["2026-10-08", "2026-10-09"], tz="America/New_York"),
    )
    ext_5m_df = pd.DataFrame(
        {
            "Open": [203.0],
            "High": [205.5],
            "Low": [202.5],
            "Close": [205.0],
        },
        index=pd.DatetimeIndex(
            [pd.Timestamp("2026-10-11 21:10", tz="America/New_York")]
        ),
    )

    stale_finnhub = {"c": 200.0, "t": time.time() - 7200}
    safe_calls: list[dict[str, Any]] = []

    async def _fake_safe(_ticker: Any, **kwargs: Any) -> pd.DataFrame:
        safe_calls.append(kwargs)
        if kwargs.get("prepost"):
            return ext_5m_df
        return daily_df

    with (
        patch(
            "services.market_data_service.is_finnhub_rate_limited", return_value=False
        ),
        patch(
            "services.market_data_service._execute_api_call",
            new_callable=AsyncMock,
            return_value=stale_finnhub,
        ),
        patch("services.market_data_service.quote.is_market_open", return_value=False),
        patch(
            "services.market_data_service.quote.is_equity_23x5_open", return_value=True
        ),
        patch(
            "services.market_data_service.quote._safe_yf_history",
            side_effect=_fake_safe,
        ),
    ):
        ext_q = await mds.get_quote("AAPL", include_extended=True)
        # 預設 include_extended=False 行為不變（盤外接受 Finnhub 最後成交）
        std_q = await mds.get_quote("AAPL")

    assert ext_q["c"] == 205.0
    assert ext_q["pc"] == 200.0
    assert ext_q["d"] == 5.0
    assert ext_q["dp"] == 2.5
    assert ext_q["t"] == int(
        pd.Timestamp("2026-10-11 21:10", tz="America/New_York").timestamp()
    )
    assert safe_calls == [
        {"period": "5d", "auto_adjust": False},
        {"period": "2d", "interval": "5m", "prepost": True},
    ]
    assert std_q == stale_finnhub
    assert "AAPL__ext" in mds._quote_cache
    assert "AAPL" in mds._quote_cache
    mds.clear_quote_cache()


@pytest.mark.asyncio
async def test_get_quote_include_extended_accepts_fresh_finnhub_and_daily_fallback() -> (
    None
):
    """延長時段：Finnhub 時間戳新鮮時直接採用；5m 無資料時退回日線收盤。"""
    import pandas as pd
    import services.market_data_service as mds

    mds.clear_quote_cache()
    fresh_finnhub = {"c": 204.25, "t": time.time() - 30}
    with (
        patch(
            "services.market_data_service.is_finnhub_rate_limited", return_value=False
        ),
        patch(
            "services.market_data_service._execute_api_call",
            new_callable=AsyncMock,
            return_value=fresh_finnhub,
        ),
        patch("services.market_data_service.quote.is_market_open", return_value=False),
        patch(
            "services.market_data_service.quote.is_equity_23x5_open", return_value=True
        ),
        patch(
            "services.market_data_service.get_yfinance_quote", new_callable=AsyncMock
        ) as m_yf,
    ):
        res = await mds.get_quote("MSFT", include_extended=True)
    assert res == fresh_finnhub
    m_yf.assert_not_called()

    # 5m prepost 為空時，get_yfinance_quote(..., include_extended=True) 退回日線收盤
    daily_df = pd.DataFrame(
        {
            "Open": [98.0, 99.0],
            "High": [101.0, 102.0],
            "Low": [97.0, 98.0],
            "Close": [99.0, 101.0],
        },
        index=pd.DatetimeIndex(["2026-10-08", "2026-10-09"], tz="America/New_York"),
    )
    with patch(
        "services.market_data_service.quote._safe_yf_history",
        new_callable=AsyncMock,
        side_effect=[daily_df, pd.DataFrame()],
    ):
        fallback_q = await mds.get_yfinance_quote("MSFT", include_extended=True)
    assert fallback_q["c"] == 101.0
    assert fallback_q["pc"] == 99.0
    assert fallback_q["d"] == 2.0
    mds.clear_quote_cache()


def test_invalidate_quote_cache_evicts_standard_and_extended() -> None:
    """invalidate_quote_cache 同時清除一般鍵與 __ext 鍵，不影響其他標的。"""
    from services.market_data_service import _quote_cache, invalidate_quote_cache

    _quote_cache.clear()
    _quote_cache["AAPL"] = ({"c": 100.0}, time.time() + 60)
    _quote_cache["AAPL__ext"] = ({"c": 101.0}, time.time() + 60)
    _quote_cache["NVDA__ext"] = ({"c": 200.0}, time.time() + 60)

    invalidate_quote_cache(" $aapl ")
    assert "AAPL" not in _quote_cache
    assert "AAPL__ext" not in _quote_cache
    assert "NVDA__ext" in _quote_cache
    _quote_cache.clear()


async def _fetch_failure_with_cached_intraday(expiry_offset: float) -> Any:
    """互動 `force_refresh` 抓取失敗，快取到期時間為現在 + offset。"""
    from services.market_data_service import get_history_df, mark_interactive_request
    from services.market_data_service.caches import _history_cache

    _history_cache[("AAPL", "5d", "15m")] = (_ohlcv_df(), time.time() + expiry_offset)
    with (
        patch(
            "services.market_data_service.history._safe_yf_history",
            new_callable=AsyncMock,
            return_value=None,
        ) as m_fetch,
        mark_interactive_request(),
    ):
        df = await get_history_df(
            "AAPL", period="5d", interval="15m", force_refresh=True
        )
    m_fetch.assert_awaited_once()
    return df


@pytest.mark.asyncio
async def test_interactive_intraday_fetch_failure_returns_unexpired_cache(
    _yahoo_clean: Any,
) -> None:
    df = await _fetch_failure_with_cached_intraday(600)
    assert df.equals(_ohlcv_df())


@pytest.mark.asyncio
async def test_interactive_intraday_fetch_failure_ignores_expired_cache(
    _yahoo_clean: Any,
) -> None:
    df = await _fetch_failure_with_cached_intraday(-1)
    assert df.empty


_FP_WARNING = "期權鏈 OI/IV 指紋與上次抓取完全相同"
_FP_CHAIN = {
    "calls": [{"strike": 150.0, "openInterest": 10, "impliedVolatility": 0.3}],
    "puts": [],
}


@pytest.mark.asyncio
async def test_option_chain_fingerprint_skips_warning_on_same_edge_snapshot() -> None:
    """60 秒後重讀同一份 edge 快照不警告；換成新快照且內容相同才警告。"""
    from services.market_data_service import options as opt

    opt._option_chain_cache.clear()
    opt._option_chain_fingerprint_cache.clear()
    edge = AsyncMock(
        side_effect=[
            {"data": _FP_CHAIN, "age_seconds": 600.0},
            {"data": _FP_CHAIN, "age_seconds": 660.0},
            {"data": _FP_CHAIN, "age_seconds": 30.0},
        ]
    )
    clock = MagicMock(return_value=1_000_000.0)
    with (
        patch("services.edge_cache_client.get_cached_option_chain", edge),
        patch.object(opt.time, "time", clock),
        patch.object(opt.logger, "warning") as warn,
    ):
        for now in (1_000_000.0, 1_000_061.0):
            clock.return_value = now
            assert await opt.get_option_chain("FPA", "2026-06-19", prune_pct=None)
        assert not any(_FP_WARNING in c.args[0] for c in warn.call_args_list)

        clock.return_value = 1_000_122.0
        assert await opt.get_option_chain("FPA", "2026-06-19", prune_pct=None)
        assert any(_FP_WARNING in c.args[0] for c in warn.call_args_list)
    assert edge.await_count == 3


@pytest.mark.asyncio
async def test_option_chain_fingerprint_still_warns_on_live_fetch() -> None:
    """即時抓取回傳相同 OI/IV 時仍應警告。"""
    import pandas as pd
    from services.market_data_service import options as opt

    opt._option_chain_cache.clear()
    opt._option_chain_fingerprint_cache.clear()

    async def _raw(*_args: object) -> object:
        return opt.OptionChainData(
            calls=pd.DataFrame(_FP_CHAIN["calls"]),
            puts=pd.DataFrame(),
            underlying={},
        )

    with (
        patch.object(opt, "_fetch_option_chain_raw", _raw),
        patch.object(opt.logger, "warning") as warn,
    ):
        for _ in range(2):
            assert await opt.get_option_chain(
                "FPB", "2026-06-19", prune_pct=None, force_live=True
            )
    assert any(_FP_WARNING in c.args[0] for c in warn.call_args_list)
