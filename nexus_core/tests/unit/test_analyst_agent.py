from typing import Any
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import sys
import os
import discord

# Ensure we can import from nexus_core
sys.path.append(os.path.join(os.getcwd(), "nexus_core"))

from cogs.analyst_agent import AnalystAgent, SECTORS


def _runway_snapshot() -> Any:
    from database.withdrawal_runway import RunwaySnapshot

    return RunwaySnapshot(
        user_id=12345,
        as_of="2026-09-30",
        nav=100000.0,
        nav_date="2026-09-30",
        zero_years=4.8,
        gfc_years=3.8,
        dotcom_years=2.3,
        stress_years=2.3,
        capped=False,
        next_withdrawal=10000.0,
        boxx_value=0.0,
        boxx_payments=0,
        beta=1.3,
        beta_is_fallback=False,
        cpi_missing=False,
        next_date="2027-01-04",
    )


@pytest.mark.asyncio
async def test_run_sector_flow_report() -> None:
    # Mock bot
    bot = MagicMock()

    # Patch loops to prevent them from starting and failing due to missing discord environment
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    # Mock dependencies
    with (
        patch(
            "market_analysis.analyst_runners.sector_runner.get_macro_environment",
            new_callable=AsyncMock,
        ) as mock_macro,
        patch(
            "market_analysis.analyst_runners.sector_runner.get_quote",
            new_callable=AsyncMock,
        ) as mock_quote,
        patch(
            "market_analysis.analyst_runners.sector_runner.get_history_df",
            new_callable=AsyncMock,
        ) as mock_hist,
        patch(
            "market_analysis.analyst_runners.sector_runner.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.analyst_runners.sector_runner.SentimentEngine.detect_uoa",
            new_callable=AsyncMock,
        ) as mock_uoa,
        patch(
            "market_analysis.analyst_runners.sector_runner.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_max_pain,
        patch(
            "market_analysis.analyst_runners.sector_runner.generate_analyst_report",
            new_callable=AsyncMock,
        ) as mock_gen_report,
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_httpx_get,
    ):
        # Set up mock returns
        mock_macro.return_value = {"vix": 20.0}
        mock_quote.return_value = {"c": 500.0}

        # Mock history DF for sectors
        df = pd.DataFrame(
            {"Close": [100.0, 105.0], "Volume": [1000, 1200]},
            index=pd.to_datetime(["2024-01-01", "2024-01-02"]),
        )
        mock_hist.return_value = df

        mock_skew.return_value = {"skew": 5.0, "state": "WARNING"}
        mock_uoa.return_value = [{"symbol": "XLK"}]
        mock_max_pain.return_value = {"max_pain": 490.0}

        # Mock Polymarket response
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "question": "Test?",
                "outcomes": ["Yes", "No"],
                "outcomePrices": ["0.6", "0.4"],
            }
        ]
        mock_httpx_get.return_value = mock_resp

        mock_gen_report.return_value = "Generated Report Content"

        # Execute
        report = await agent.run_sector_flow_report()

        # Verify
        assert report.title == "📊 Nexus Seeker 收盤資金流向與板塊輪動報告"
        assert report.fields[0].name == "🌐 收盤市場快照"
        mock_gen_report.assert_called_once()

        # Check that it called get_history_df for all sectors
        assert mock_hist.call_count >= len(SECTORS)

        # Verify the structure of raw_data passed to generate_analyst_report
        args, kwargs = mock_gen_report.call_args
        raw_data = args[1]
        assert raw_data["vix"] == 20.0
        assert raw_data["spy_price"] == 500.0
        assert len(raw_data["sectors"]) == len(SECTORS)
        assert raw_data["sectors"][0]["symbol"] in SECTORS
        assert "pct_change" in raw_data["sectors"][0]
        assert "rel_vol" in raw_data["sectors"][0]
        assert raw_data["spy_max_pain"]["max_pain"] == 490.0


@pytest.mark.asyncio
async def test_post_market_loop_triggers_sector_report() -> None:
    # Mock bot
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    # Mock methods called in post_market_loop
    agent.dispatch_post_market_intelligence = AsyncMock()  # type: ignore

    # Mock timing functions to avoid sleeping
    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = "sometime"
        mock_sleep.return_value = 0.1

        # We need to break the while True loop in post_market_loop
        # Let's mock the while True by making it run once then raising an error we catch
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.post_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        # Verify dispatch_post_market_intelligence was called
        agent.dispatch_post_market_intelligence.assert_called_once()


@pytest.mark.asyncio
async def test_pre_market_loop_skips_if_already_dispatched_today() -> None:
    """若今日（目標交易日）已發送過盤前報告，pre_market_loop 應略過執行不重複發送。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_pre_market_briefing = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 9, 0, tzinfo=ZoneInfo("America/New_York"))
    agent._last_pre_market_date = target_dt.date()

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        mock_sleep.return_value = 0.0
        # 第一次 sleep 為初始等待，第二次 sleep(60) 略過時拋出中斷迴圈
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.pre_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_pre_market_briefing.assert_not_called()


@pytest.mark.asyncio
async def test_pre_market_loop_dispatches_once_and_records_date() -> None:
    """正常觸發盤前報告後，應記錄目標日期於 _last_pre_market_date。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_pre_market_briefing = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 9, 0, tzinfo=ZoneInfo("America/New_York"))

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        mock_sleep.return_value = 0.0
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.pre_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_pre_market_briefing.assert_called_once()
        assert agent._last_pre_market_date == target_dt.date()


@pytest.mark.asyncio
async def test_pre_market_loop_sleep_verification_rem_sleep() -> None:
    """若喚醒後剩餘秒數仍大於 2 秒（如跨 DST 提前喚醒），應進入防禦 while 迴圈補睡至到達目標。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_pre_market_briefing = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 9, 0, tzinfo=ZoneInfo("America/New_York"))

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        # 初始 sleep 10s，喚醒後檢查仍差 5s，補睡後檢查差 0s
        mock_sleep.side_effect = [10.0, 5.0, 0.0]
        mock_async_sleep.side_effect = [None, None, Exception("Stop loop")]

        try:
            await agent.pre_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        assert mock_async_sleep.call_args_list[0][0][0] == 10.0
        assert mock_async_sleep.call_args_list[1][0][0] == 5.0
        agent.dispatch_pre_market_briefing.assert_called_once()
        assert agent._last_pre_market_date == target_dt.date()


@pytest.mark.asyncio
async def test_post_market_loop_skips_if_already_dispatched_today() -> None:
    """若今日（目標交易日）已發送過盤後報告，post_market_loop 應略過執行不重複發送。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_post_market_intelligence = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 16, 15, tzinfo=ZoneInfo("America/New_York"))
    agent._last_post_market_date = target_dt.date()

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        mock_sleep.return_value = 0.0
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.post_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_post_market_intelligence.assert_not_called()


@pytest.mark.asyncio
async def test_post_market_loop_dispatches_once_and_records_date() -> None:
    """正常觸發盤後報告後，應記錄目標日期於 _last_post_market_date。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_post_market_intelligence = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 16, 15, tzinfo=ZoneInfo("America/New_York"))

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        mock_sleep.return_value = 0.0
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.post_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_post_market_intelligence.assert_called_once()
        assert agent._last_post_market_date == target_dt.date()


@pytest.mark.asyncio
async def test_post_market_loop_sleep_verification_rem_sleep() -> None:
    """若喚醒後剩餘秒數仍大於 2 秒（如跨 DST 提前喚醒），應進入防禦 while 迴圈補睡至到達目標。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_post_market_intelligence = AsyncMock()  # type: ignore

    target_dt = datetime(2026, 11, 2, 16, 15, tzinfo=ZoneInfo("America/New_York"))

    with (
        patch("cogs.analyst_agent.get_next_market_target_time") as mock_target,
        patch("cogs.analyst_agent.get_sleep_seconds") as mock_sleep,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_target.return_value = target_dt
        # 初始 sleep 10s，喚醒後檢查仍差 5s，補睡後檢查差 0s
        mock_sleep.side_effect = [10.0, 5.0, 0.0]
        mock_async_sleep.side_effect = [None, None, Exception("Stop loop")]

        try:
            await agent.post_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        assert mock_async_sleep.call_args_list[0][0][0] == 10.0
        assert mock_async_sleep.call_args_list[1][0][0] == 5.0
        agent.dispatch_post_market_intelligence.assert_called_once()
        assert agent._last_post_market_date == target_dt.date()


@pytest.mark.asyncio
async def test_pre_market_loop_skips_when_target_is_none() -> None:
    """當 get_next_market_target_time 回傳 None 時，pre_market_loop 應記錄警告並略過發送。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_pre_market_briefing = AsyncMock()  # type: ignore

    with (
        patch("cogs.analyst_agent.get_next_market_target_time", return_value=None),
        patch("cogs.analyst_agent.get_sleep_seconds", return_value=3600.0),
        patch("cogs.analyst_agent.logger.warning") as mock_warning,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.pre_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_pre_market_briefing.assert_not_called()
        assert agent._last_pre_market_date is None
        mock_warning.assert_called_once()
        assert "未取得市場目標時間" in mock_warning.call_args[0][0]


@pytest.mark.asyncio
async def test_post_market_loop_skips_when_target_is_none() -> None:
    """當 get_next_market_target_time 回傳 None 時，post_market_loop 應記錄警告並略過發送。"""
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent.dispatch_post_market_intelligence = AsyncMock()  # type: ignore

    with (
        patch("cogs.analyst_agent.get_next_market_target_time", return_value=None),
        patch("cogs.analyst_agent.get_sleep_seconds", return_value=3600.0),
        patch("cogs.analyst_agent.logger.warning") as mock_warning,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        mock_async_sleep.side_effect = [None, Exception("Stop loop")]

        try:
            await agent.post_market_loop()
        except Exception as e:
            if str(e) != "Stop loop":
                raise e

        agent.dispatch_post_market_intelligence.assert_not_called()
        assert agent._last_post_market_date is None
        mock_warning.assert_called_once()
        assert "未取得市場目標時間" in mock_warning.call_args[0][0]


@pytest.mark.asyncio
async def test_run_next_day_strategy_success() -> None:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent._fetch_macro_data = AsyncMock(return_value={"vix": 14.5})  # type: ignore

    with (
        patch(
            "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
            new_callable=AsyncMock,
        ) as mock_vts,
        patch(
            "market_analysis.analyst_runners.strategy_runner.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
    ):
        mock_vts.return_value = {
            "vts_ratio": 0.85,
            "vts_state": "Contango",
            "vix_front": 14.5,
            "vix_back": 17.06,
        }
        mock_skew.return_value = {"skew": 6.5, "state": "⚠️ 預警性對沖 (Put 昂貴)"}

        report = await agent.run_next_day_strategy()

        assert "14.50" in report
        assert "0.850" in report
        assert "Contango" in report
        assert "17.06" in report
        assert "6.5%" in report
        assert "⚠️ 預警性對沖" in report
        assert "⚠️ 市場處於休眠期 (Dormant)。強制拒絕所有 STO 訊號。" in report


@pytest.mark.asyncio
async def test_run_next_day_strategy_failure_fallbacks() -> None:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    agent._fetch_macro_data = AsyncMock(return_value={"vix": 20.0})  # type: ignore

    with (
        patch(
            "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
            new_callable=AsyncMock,
        ) as mock_vts,
        patch(
            "market_analysis.analyst_runners.strategy_runner.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
    ):
        mock_vts.side_effect = Exception("VTS failed")
        mock_skew.side_effect = Exception("Skew failed")

        report = await agent.run_next_day_strategy()

        assert "20.00" in report
        assert "取得失敗 (Using Default)" in report


@pytest.mark.asyncio
async def test_run_premarket_earnings_sorting_and_filtering() -> Any:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    # Calculate dates dynamically relative to current NY time
    from market_time import ny_tz

    today = datetime.now(ny_tz).date()

    mock_watchlist = [(1, "SYM_A", 1), (1, "SYM_B", 1), (1, "SYM_C", 1)]
    mock_portfolio = [(1, 123, "SYM_D")]

    # SYM_D is 1 day away (valid, index 0 after sort)
    # SYM_A is 2 days away (valid, index 1 after sort)
    # SYM_C is 5 days away (valid, index 2 after sort)
    # SYM_B is 15 days away (invalid, filtered out)
    # SYM_E has no earnings info (invalid, filtered out)
    mock_earnings = {
        "SYM_A": MagicMock(date=(today + timedelta(days=2)).strftime("%Y-%m-%d")),
        "SYM_B": MagicMock(date=(today + timedelta(days=15)).strftime("%Y-%m-%d")),
        "SYM_C": MagicMock(date=(today + timedelta(days=5)).strftime("%Y-%m-%d")),
        "SYM_D": MagicMock(date=(today + timedelta(days=1)).strftime("%Y-%m-%d")),
        "SYM_E": None,
    }

    with (
        patch(
            "market_analysis.analyst_runners.earnings_runner.get_all_watchlist",
            return_value=mock_watchlist,
        ) as mock_get_wl,
        patch(
            "market_analysis.analyst_runners.earnings_runner.database.get_all_portfolio",
            return_value=mock_portfolio,
        ) as mock_get_pf,
        patch(
            "services.calendar_service.calendar_service.get_symbol_earnings_batch",
            new_callable=AsyncMock,
        ) as mock_get_batch,
        patch(
            "market_analysis.analyst_runners.earnings_runner.fetch_recent_news",
            new_callable=AsyncMock,
        ) as mock_fetch_news,
        patch(
            "market_analysis.analyst_runners.earnings_runner.generate_analyst_report",
            new_callable=AsyncMock,
        ) as mock_gen_report,
        patch(
            "market_analysis.analyst_runners.earnings_runner.create_earnings_report_embed"
        ) as mock_create_embed,
        patch(
            "market_analysis.analyst_runners.earnings_runner.evaluate_watchlist_symbol",
            new_callable=AsyncMock,
        ) as mock_eval_symbol,
        patch(
            "market_analysis.analyst_runners.earnings_runner.SentimentEngine.calculate_pcr",
            new_callable=AsyncMock,
        ) as mock_calc_pcr,
        patch(
            "market_analysis.analyst_runners.earnings_runner.market_data_service.get_company_profile",
            new_callable=AsyncMock,
        ) as mock_get_profile,
    ):
        mock_get_batch.return_value = mock_earnings
        mock_fetch_news.return_value = "News content"
        mock_gen_report.return_value = "Report generated"
        mock_create_embed.return_value = discord.Embed(
            title="📊 Nexus Seeker 盤前財報與估值調整"
        )

        # Define mock metrics for SYM_A to test successful data enrichment
        mock_eval = MagicMock()
        mock_eval.metrics = MagicMock(
            current_price=150.0,
            rsi_14=62.0,
            pe_ratio=25.0,
            bias_ma20=0.05,
            iv_rank=85.0,
            option_skew=-0.02,
            option_skew_state="Bullish",
            beta=1.1,
            relative_strength_spy=1.05,
            buy_zone_status="Buy Zone",
            sell_zone_status="Hold",
        )

        async def mock_eval_side_effect(symbol: Any):  # type: ignore
            if symbol == "SYM_A":
                return mock_eval
            return None

        mock_eval_symbol.side_effect = mock_eval_side_effect
        mock_calc_pcr.return_value = {"pcr": 1.2, "state": "偏向空頭"}
        mock_get_profile.return_value = {"finnhubIndustry": "Semiconductors"}

        # Execute
        await agent.run_premarket_earnings()

        # Assertions
        mock_get_wl.assert_called_once()
        mock_get_pf.assert_called_once()

        # Verify get_symbol_earnings_batch was called with all symbols (order doesn't matter since it is a set)
        called_symbols = mock_get_batch.call_args[0][0]
        assert set(called_symbols) == {"SYM_A", "SYM_B", "SYM_C", "SYM_D"}

        # Verify evaluate_watchlist_symbol and calculate_pcr were called in parallel ONLY for top deep scan symbols (days_left <= 2: SYM_D, SYM_A)
        assert mock_eval_symbol.call_count == 2
        eval_calls = [c[0][0] for c in mock_eval_symbol.call_args_list]
        assert set(eval_calls) == {"SYM_D", "SYM_A"}

        assert mock_calc_pcr.call_count == 2

        # Verify get_company_profile was called for all 3 sorted symbols (deep + light scan)
        assert mock_get_profile.call_count == 3

        # Verify generate_analyst_report was called with sorted list (max 10) and only within 14 days
        args, kwargs = mock_gen_report.call_args
        raw_data = args[1]

        # Check analyzed_symbols count (total 4 unique symbols)
        assert raw_data["analyzed_symbols"] == 4

        # Check upcoming_earnings is filtered and sorted (top 10 closest)
        upcoming = list(raw_data["upcoming_earnings"].keys())
        assert len(upcoming) == 3
        # Should be ordered by closeness: SYM_D (1 day), SYM_A (2 days), SYM_C (5 days)
        assert upcoming == ["SYM_D", "SYM_A", "SYM_C"]

        # Check data enrichment for SYM_A (successful deep scan fetch)
        a_metrics = raw_data["upcoming_earnings"]["SYM_A"][0]
        assert a_metrics["current_price"] == 150.0
        assert a_metrics["rsi_14"] == 62.0
        assert a_metrics["pe_ratio"] == 25.0
        assert a_metrics["bias_ma20"] == 0.05
        assert a_metrics["iv_rank"] == 85.0
        assert a_metrics["option_skew"] == -0.02
        assert a_metrics["pcr"] == 1.2
        assert a_metrics["sector"] == "Semiconductors"

        # Check data enrichment for SYM_D (graceful deep scan fallback)
        d_metrics = raw_data["upcoming_earnings"]["SYM_D"][0]
        assert d_metrics["current_price"] == 0.0
        assert d_metrics["rsi_14"] == 50.0
        assert d_metrics["pe_ratio"] is None
        assert d_metrics["bias_ma20"] == 0.0
        assert d_metrics["pcr"] == 1.2
        assert d_metrics["sector"] == "Semiconductors"

        # Check data enrichment for SYM_C (successful light scan)
        c_metrics = raw_data["upcoming_earnings"]["SYM_C"][0]
        assert c_metrics["current_price"] == 0.0
        assert c_metrics["rsi_14"] == 50.0
        assert c_metrics["pe_ratio"] is None
        assert c_metrics["bias_ma20"] == 0.0
        assert c_metrics["pcr"] == 0.0  # PCR skipped for light scan
        assert c_metrics["sector"] == "Semiconductors"

        # Check sentiment scan targets (top 2 closest: SYM_D, SYM_A)
        assert mock_fetch_news.call_count == 2

        news_calls = [c[0][0] for c in mock_fetch_news.call_args_list]
        assert set(news_calls) == {"SYM_D", "SYM_A"}


@pytest.mark.asyncio
async def test_dispatch_post_market_intelligence_runway_fallback() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    # Mock gather_sector_rotation_data
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore
        return_value={
            "vix": 15.0,
            "vix_tier_name": "Low",
            "spy_price": 500.0,
            "sectors": [],
            "poly_events": [],
            "spy_max_pain": {"max_pain": 500.0},
        }
    )

    user_ctx = MagicMock()
    user_ctx.enable_analyst_agent = True
    user_ctx.capital = 100000.0
    user_ctx.cash_reserve = 60000.0
    user_ctx.monthly_expense = 3000.0
    user_ctx.total_theta = 0.0  # daily theta

    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            new_callable=AsyncMock,
        ) as mock_get_data,
        patch("database.get_all_user_ids", return_value=[12345]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=user_ctx),
        patch(
            "cogs.analyst_agent.generate_analyst_report", new_callable=AsyncMock
        ) as mock_gen_report,
        patch("cogs.analyst_agent.is_memory_safe", return_value=True),
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            new_callable=AsyncMock,
            return_value=(_runway_snapshot(), False),
        ),
    ):
        # Empty dict from ts.get_after_market_report_data
        mock_get_data.return_value = {}
        mock_gen_report.return_value = "Mocked AI Commentary"

        await agent.dispatch_post_market_intelligence()

        # Check that it fetched empty and fallback was applied
        args, kwargs = mock_gen_report.call_args
        raw_data = args[1]
        # 盤後資料缺漏時，退回讀取最新的提領跑道快照
        runway = raw_data["aggregate_risk_metrics"]["withdrawal_runway"]
        assert runway["stress_years"] == 2.3
        assert runway["zero_return_years"] == 4.8

        # Check queue_dm was called with the build embed containing "600"
        assert bot.queue_dm.await_count == 1
        assert bot.queue_dm.await_args is not None
        sent_embed = bot.queue_dm.await_args.kwargs["embed"]
        embed_content = str(sent_embed.description) + "".join(
            [f.name + f.value for f in sent_embed.fields]
        )
        assert "壓力跑道 2.3 年" in embed_content


@pytest.mark.asyncio
async def test_post_market_intelligence_dispatch_memory_gate_triggered() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    # Mock gather_sector_rotation_data（未 mock 時會對板塊 ETF 發出真實網路請求）
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore
        return_value={
            "sectors": [],
            "vix": 15.0,
            "vix_tier_name": "NORMAL",
            "spy_price": 500.0,
            "poly_events": [],
            "spy_max_pain": {"max_pain": 490.0},
        }
    )

    user_ctx = MagicMock()
    user_ctx.enable_analyst_agent = True
    user_ctx.capital = 100000.0
    user_ctx.cash_reserve = 60000.0
    user_ctx.monthly_expense = 3000.0
    user_ctx.total_theta = 0.0

    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            new_callable=AsyncMock,
        ) as mock_get_data,
        patch("database.get_all_user_ids", return_value=[12345]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=user_ctx),
        patch(
            "cogs.analyst_agent.generate_analyst_report", new_callable=AsyncMock
        ) as mock_gen_report,
        patch("cogs.analyst_agent.is_memory_safe", return_value=False),
    ):
        mock_get_data.return_value = {}

        await agent.dispatch_post_market_intelligence()

        # When memory is unsafe, generate_analyst_report should NOT be called
        mock_gen_report.assert_not_called()

        # Check queue_dm was called with the embed containing Memory Gate warning
        assert bot.queue_dm.await_count == 1
        assert bot.queue_dm.await_args is not None
        sent_embed = bot.queue_dm.await_args.kwargs["embed"]
        embed_content = str(sent_embed.description) + "".join(
            [f.name + f.value for f in sent_embed.fields]
        )
        assert "[Memory Gate]" in embed_content
        assert "系統記憶體使用率高於 85%" in embed_content


@pytest.mark.asyncio
async def test_run_fomc_escape_window_analysis_liquidity_state() -> None:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)

    user_ctx = MagicMock()
    user_ctx.enable_macro_top_escape_defense = False

    # Case 1: Hawkish / Tightening (prob = 0.85 > 0.70, negative gamma critical)
    with (
        patch(
            "database.cache.get_fedwatch_probability_fresh",
            return_value=(0.85, False),
        ),
        patch("database.user_settings.get_full_user_context", return_value=user_ctx),
        patch(
            "cogs.embed_builder.create_fomc_escape_window_embed"
        ) as mock_create_embed,
        patch("database.cache.get_kv_cache", return_value=None),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="SHORT_GAMMA_CRITICAL",
        ),
        patch(
            "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
            new_callable=AsyncMock,
            return_value={"vts_ratio": 1.05, "vts_state": "Backwardation"},
        ),
    ):
        await agent.run_fomc_escape_window_analysis(12345)

        mock_create_embed.assert_called_once()
        kwargs = mock_create_embed.call_args.kwargs
        assert kwargs["direction"] == "收縮"
        assert "🚨 收縮警戒" in kwargs["tier_title"]
        assert "收縮" in kwargs["reason"]
        assert "shift_days" not in kwargs and "adjusted_start" not in kwargs

    # Case 2: Dovish / Expansion (prob = 0.35 <= 0.40, cool inflation, positive gamma)
    with (
        patch(
            "database.cache.get_fedwatch_probability_fresh",
            return_value=(0.35, False),
        ),
        patch("database.user_settings.get_full_user_context", return_value=user_ctx),
        patch(
            "cogs.embed_builder.create_fomc_escape_window_embed"
        ) as mock_create_embed,
        patch(
            "database.cache.get_kv_cache",
            side_effect=lambda k: (
                70.0
                if k == "macro_wti"
                else (0.0 if k == "macro_cpi_deviation" else None)
            ),
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
        patch(
            "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
            new_callable=AsyncMock,
            return_value={"vts_ratio": 0.82, "vts_state": "Contango"},
        ),
    ):
        await agent.run_fomc_escape_window_analysis(12345)

        mock_create_embed.assert_called_once()
        kwargs = mock_create_embed.call_args.kwargs
        assert kwargs["direction"] == "寬鬆"
        assert "🟢 寬鬆擴張" in kwargs["tier_title"]
        assert "寬鬆" in kwargs["reason"]

    # Case 3: Neutral Balance (prob = 0.55)
    with (
        patch(
            "database.cache.get_fedwatch_probability_fresh",
            return_value=(0.55, False),
        ),
        patch("database.user_settings.get_full_user_context", return_value=user_ctx),
        patch(
            "cogs.embed_builder.create_fomc_escape_window_embed"
        ) as mock_create_embed,
        patch("database.cache.get_kv_cache", return_value=None),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
        patch(
            "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
            new_callable=AsyncMock,
            return_value={"vts_ratio": 0.92, "vts_state": "Contango"},
        ),
    ):
        await agent.run_fomc_escape_window_analysis(12345)

        mock_create_embed.assert_called_once()
        kwargs = mock_create_embed.call_args.kwargs
        assert kwargs["direction"] == "均衡"
        assert "🟡 中性平衡" in kwargs["tier_title"]


def test_get_all_portfolio_includes_holdings() -> None:
    """Verify that get_all_portfolio returns both TRADE and HOLDING assets."""
    from database.portfolio import get_all_portfolio
    import json

    with (
        patch("database.portfolio.archive_expired_portfolio_records"),
        patch("sqlite3.connect") as mock_conn,
    ):
        mock_cursor = mock_conn.return_value.cursor.return_value

        # First execute: HOLDING
        # Second execute: TRADE
        mock_cursor.fetchall.side_effect = [
            [
                (
                    1,
                    1001,
                    "NVDA",
                    json.dumps(
                        {"quantity": 10.0, "avg_cost": 120.0, "weighted_delta": 5.0}
                    ),
                )
            ],
            [
                (
                    1001,
                    2,
                    "AAPL",
                    json.dumps(
                        {
                            "opt_type": "call",
                            "strike": 200.0,
                            "expiry": "2026-09-18",
                            "entry_price": 5.0,
                            "quantity": 1.0,
                            "stock_cost": 0.0,
                        }
                    ),
                )
            ],
        ]

        results = get_all_portfolio()
        assert len(results) == 2
        trade_syms = [r[2] for r in results]
        assert "NVDA" in trade_syms
        assert "AAPL" in trade_syms
        nvda_row = next(r for r in results if r[2] == "NVDA")
        assert nvda_row[3] == "stock"
        assert nvda_row[5] == "PERPETUAL"
        assert nvda_row[7] == 10.0


def test_get_all_trade_positions_trade_only_no_archive_side_effect(
    db_conn: Any,
) -> None:
    """database.portfolio.get_all_trade_positions()：只回傳 TRADE (不含
    HOLDING)，且刻意不觸發 archive_expired_portfolio_records() (該歸檔副作用
    由同一輪次先呼叫的 get_all_portfolio() 負責，避免重複全表掃描)。"""
    from database.portfolio import add_portfolio_record, get_all_trade_positions
    from database.holdings import add_holding

    user_id = 987654321
    add_holding(user_id, "NVDA", 10.0, 120.0)
    add_portfolio_record(
        user_id, "AAPL", "call", 200.0, "2036-06-19", 5.0, 1.0, 0.0, 0.5, -0.1, 0.01
    )

    with patch("database.portfolio.archive_expired_portfolio_records") as mock_archive:
        results = get_all_trade_positions()

    mock_archive.assert_not_called()

    symbols = [r["symbol"].upper() for r in results]
    assert "AAPL" in symbols
    assert "NVDA" not in symbols

    aapl_row = next(r for r in results if r["symbol"].upper() == "AAPL")
    assert aapl_row["opt_type"] == "call"
    assert aapl_row["strike"] == 200.0
    assert aapl_row["expiry"] == "2036-06-19"
    assert aapl_row["quantity"] == 1.0
    assert aapl_row["category"] == "SPECULATIVE"


_MACRO_FRED: dict[str, Any] = {
    "us2y": 4.1,
    "us2y_date": "2026-12-02",
    "curve_spread": 0.9,
    "curve_date": "2026-12-02",
}
_MACRO_ZERO_FALLBACK: dict[str, Any] = {
    "vix": 0.0,
    "vix_change": 0.0,
    "dxy": 0.0,
    "tnx": 0.0,
    "tnx_change_bps": 0.0,
    **_MACRO_FRED,
}
_NAN = float("nan")


def _macro_hist(columns: dict[str, list[float]]) -> pd.DataFrame:
    rows = len(next(iter(columns.values())))
    index = pd.date_range("2026-12-01", periods=rows, freq="D")
    return pd.DataFrame(
        {("Close", symbol): values for symbol, values in columns.items()},
        index=index,
    )


async def _run_fetch_macro(call_yf: AsyncMock) -> dict[str, Any]:
    from market_analysis.analyst_runners import macro_runner

    with (
        patch.object(
            macro_runner,
            "fetch_fred_yields",
            new=AsyncMock(return_value=dict(_MACRO_FRED)),
        ),
        patch.object(macro_runner.market_data_service, "call_yf", new=call_yf),
    ):
        return await macro_runner.fetch_macro_data()


@pytest.mark.asyncio
async def test_fetch_macro_data_staggered_sessions() -> None:
    hist = _macro_hist(
        {
            "^VIX": [_NAN, 19.80, 20.43],
            "DX-Y.NYB": [_NAN, 104.50, 104.88],
            "^TNX": [5.000, 5.054, _NAN],
        }
    )
    result = await _run_fetch_macro(AsyncMock(return_value=hist))

    assert result == {
        "vix": 20.43,
        "vix_change": 0.63,
        "dxy": 104.88,
        "tnx": 5.05,
        "tnx_change_bps": 5.4,
        **_MACRO_FRED,
    }


@pytest.mark.asyncio
async def test_fetch_macro_data_single_valid_value() -> None:
    hist = _macro_hist(
        {
            "^VIX": [_NAN, 20.43],
            "DX-Y.NYB": [_NAN, 104.88],
            "^TNX": [5.054, _NAN],
        }
    )
    result = await _run_fetch_macro(AsyncMock(return_value=hist))

    assert result == {
        "vix": 20.43,
        "vix_change": 0.0,
        "dxy": 104.88,
        "tnx": 5.05,
        "tnx_change_bps": 0.0,
        **_MACRO_FRED,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_column", [False, True])
async def test_fetch_macro_data_no_valid_values(missing_column: bool) -> None:
    columns = {"^VIX": [_NAN, _NAN], "DX-Y.NYB": [_NAN, _NAN]}
    if not missing_column:
        columns["^TNX"] = [_NAN, _NAN]
    result = await _run_fetch_macro(AsyncMock(return_value=_macro_hist(columns)))

    assert pd.isna(result.pop("vix"))
    assert result == {
        "vix_change": 0.0,
        "dxy": 0.0,
        "tnx": 0.0,
        "tnx_change_bps": 0.0,
        **_MACRO_FRED,
    }


@pytest.mark.asyncio
async def test_fetch_macro_data_empty_or_error_fallback() -> None:
    empty = await _run_fetch_macro(AsyncMock(return_value=pd.DataFrame()))
    failed = await _run_fetch_macro(AsyncMock(side_effect=RuntimeError("boom")))

    assert empty == _MACRO_ZERO_FALLBACK
    assert failed == _MACRO_ZERO_FALLBACK


@pytest.mark.asyncio
async def test_fetch_macro_data_single_call_with_5d_period() -> None:
    from market_analysis.analyst_runners import macro_runner

    hist = _macro_hist({"^VIX": [20.0], "DX-Y.NYB": [104.0], "^TNX": [5.0]})

    async def _invoke(func: Any, **_: Any) -> Any:
        return func()

    call_yf = AsyncMock(side_effect=_invoke)
    with patch.object(macro_runner.yf, "Tickers") as mock_tickers:
        mock_tickers.return_value.history.return_value = hist
        result = await _run_fetch_macro(call_yf)

    assert call_yf.await_count == 1
    mock_tickers.return_value.history.assert_called_once_with(period="5d")
    assert _MACRO_FRED.items() <= result.items()


@pytest.mark.asyncio
@pytest.mark.parametrize("downside_fails", [False, True])
async def test_post_market_downside_fields_include_mdd_field(
    downside_fails: bool,
) -> None:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore
        return_value={"sectors": []}
    )
    user_ctx = MagicMock()
    user_ctx.enable_analyst_agent = False
    mdd_field = ("🛡️ 30D 滾動回撤守門", "值", False)
    snapshots = AsyncMock(return_value=(None, None))
    if downside_fails:
        snapshots.side_effect = RuntimeError("boom")

    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch("database.get_all_user_ids", return_value=[12345]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=user_ctx),
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            new_callable=AsyncMock,
            return_value=(None, False),
        ),
        patch("services.downside_risk_service.get_downside_snapshots", snapshots),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new_callable=AsyncMock,
            return_value=mdd_field,
        ),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed",
            return_value=[],
        ) as mock_build,
        patch("cogs.analyst_agent.notify_many", new_callable=AsyncMock),
    ):
        await agent.dispatch_post_market_intelligence()

    assert mock_build.call_args.kwargs["downside_fields"][-1] == mdd_field


@pytest.mark.asyncio
async def test_pre_market_dispatch_passes_mdd_fields() -> None:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)
    agent._fetch_macro_data = AsyncMock(return_value={})  # type: ignore
    agent.run_fomc_escape_window_analysis = AsyncMock(  # type: ignore
        return_value=None
    )
    mdd_field = ("🛡️ 30D 滾動回撤守門", "值", False)

    with (
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            new_callable=AsyncMock,
        ),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch(
            "services.trading_service.TradingService.get_pre_market_alerts_data",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch("database.get_latest_watch_candidates", return_value=[]),
        patch(
            "cogs.analyst_agent.get_last_completed_trading_date",
            return_value="2026-12-03",
        ),
        patch("database.get_all_user_ids", return_value=[12345]),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new_callable=AsyncMock,
            return_value=mdd_field,
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed") as mock_build,
        patch("cogs.analyst_agent.notify", new_callable=AsyncMock),
    ):
        await agent.dispatch_pre_market_briefing()

    assert mock_build.call_args.kwargs["mdd_fields"] == [mdd_field]


@pytest.mark.parametrize(
    "guard_name,entry_name,expected",
    [
        ("AGGRESSIVE", "CONSERVATIVE", True),
        ("CONSERVATIVE", "AGGRESSIVE", False),
        ("AGGRESSIVE", "AGGRESSIVE", False),
        ("CONSERVATIVE", "CONSERVATIVE", False),
    ],
)
@pytest.mark.asyncio
async def test_guard_hold_note_only_for_aggressive_guard(
    guard_name: str, entry_name: str, expected: bool
) -> None:
    from market_analysis.regime_profile import (
        REGIME_PROFILE_AGGRESSIVE,
        REGIME_PROFILE_CONSERVATIVE,
    )
    from services.core_rotation_service import RotationMarketContext, UserAllocation

    no_market = RotationMarketContext(
        False,
        ("測試",),
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 12, 23, tzinfo=ZoneInfo("America/New_York")),
    )
    no_allocation = UserAllocation(
        "INSUFFICIENT_DATA", None, None, None, False, None, ("測試",)
    )
    profiles = {
        "AGGRESSIVE": REGIME_PROFILE_AGGRESSIVE,
        "CONSERVATIVE": REGIME_PROFILE_CONSERVATIVE,
    }
    inputs = ("auto", None, True)
    load = AsyncMock(return_value=inputs)
    guard = AsyncMock(return_value=profiles[guard_name])
    entry = AsyncMock(return_value=profiles[entry_name])
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(MagicMock())
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=None),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=False),
        ),
        patch("services.regime_profile_service.load_effective_inputs", load),
        patch("services.regime_profile_service.get_guard_profile", guard),
        patch("services.regime_profile_service.get_entry_profile", entry),
        patch(
            "services.core_rotation_service.load_live_market_context",
            AsyncMock(return_value=no_market),
        ),
        patch(
            "services.core_rotation_service.resolve_user_allocation",
            AsyncMock(return_value=no_allocation),
        ),
        patch.object(agent, "_load_hy_oas_safe", AsyncMock()) as hy,
    ):
        hy.return_value = MagicMock(effective_tier="NORMAL", hysteresis_locked=False)
        field = await agent._build_regime_status_field(1)

    assert field is not None
    assert ("守門遲滯維持" in field[1]) is expected
    load.assert_awaited_once_with(1)
    assert guard.await_args is not None and entry.await_args is not None
    assert guard.await_args.kwargs["inputs"] is inputs
    assert entry.await_args.kwargs["inputs"] is inputs
