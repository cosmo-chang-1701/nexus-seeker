"""單元測試：驗證 nexus_core 各 Reddit 呼叫端的互動通道、重試守衛、離線程讀取與批次呼叫硬化。"""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.intelligence import IntelligenceCog
from cogs.trading.scheduler import SchedulerCog
from cogs.unified_terminal.symbol_view import SymbolHubView
from market_analysis.analyst_runners import sector_runner
from services import rate_gate, reddit_service


@pytest.mark.asyncio
async def test_btn_media_runs_in_interactive_lane_and_skips_tunnel_unset_retry(
    mock_interaction: Any,
) -> None:
    """btn_media 應在互動通道執行，且遇到靜態未配置 Tunnel 錯誤時不重抓 Reddit。"""
    view = SymbolHubView(symbol="NVDA", user_id=1, bot=MagicMock())
    view.base_data = {
        "symbol": "NVDA",
        "reddit_text": reddit_service.REDDIT_ERR_TUNNEL_UNSET,
        "reddit_posts": [],
        "reddit_sentiment_score": None,
    }
    observed_lanes: list[str] = []

    async def _fake_news(_symbol: str) -> list[dict[str, Any]]:
        observed_lanes.append(rate_gate.current_lane())
        return []

    with (
        patch(
            "services.news_service.fetch_recent_news_structured",
            side_effect=_fake_news,
        ),
        patch(
            "services.reddit_service.get_reddit_details",
            new_callable=AsyncMock,
        ) as mock_reddit,
    ):
        await view.btn_media.callback(mock_interaction)

    assert observed_lanes == ["interactive"]
    mock_reddit.assert_not_awaited()
    assert view.base_data["reddit_sentiment_score"] == "⚠️ 無法抓取 (未配置邊緣節點)"


@pytest.mark.asyncio
async def test_btn_media_rate_limit_cooldown_guards_retry(
    mock_interaction: Any,
) -> None:
    """429 冷卻期間點擊 btn_media 不重試；冷卻結束後應恢復重試並在互動通道執行。"""
    view = SymbolHubView(symbol="AAPL", user_id=1, bot=MagicMock())
    view.base_data = {
        "symbol": "AAPL",
        "reddit_text": reddit_service.REDDIT_ERR_RATE_LIMITED,
        "reddit_posts": [],
        "reddit_sentiment_score": "⚠️ 抓取失敗 (Reddit 上游限流)",
    }

    # 1. 閘門冷卻中 -> 不得重試
    rate_gate.get_gate("reddit").trip(retry_after=60.0)
    with (
        patch(
            "services.news_service.fetch_recent_news_structured",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "services.reddit_service.get_reddit_details",
            new_callable=AsyncMock,
        ) as mock_reddit_during_cooldown,
    ):
        await view.btn_media.callback(mock_interaction)

    mock_reddit_during_cooldown.assert_not_awaited()

    # 2. 冷卻結束 -> 應重試，且 news 與 reddit 皆在互動通道執行
    rate_gate.reset_for_tests()
    observed_lanes: list[str] = []
    retried_posts: list[dict[str, str]] = [
        {
            "subreddit": "stocks",
            "title": "AAPL rally beats expectations",
            "url": "https://reddit.com/r/stocks/1",
        }
    ]

    async def _fake_news(_symbol: str) -> list[dict[str, Any]]:
        observed_lanes.append(f"news:{rate_gate.current_lane()}")
        return []

    async def _fake_reddit(_symbol: str) -> tuple[str, list[dict[str, str]]]:
        observed_lanes.append(f"reddit:{rate_gate.current_lane()}")
        return ("[stocks] AAPL rally beats expectations", retried_posts)

    with (
        patch(
            "services.news_service.fetch_recent_news_structured",
            side_effect=_fake_news,
        ),
        patch(
            "services.reddit_service.get_reddit_details",
            side_effect=_fake_reddit,
        ) as mock_reddit_after_cooldown,
    ):
        await view.btn_media.callback(mock_interaction)

    assert mock_reddit_after_cooldown.call_count == 1
    assert set(observed_lanes) == {"news:interactive", "reddit:interactive"}
    assert view.base_data["reddit_posts"] == retried_posts
    assert view.base_data["reddit_sentiment_score"] == "🚀 樂觀 (Bullish)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_limit", "expected_limit"),
    [
        (-5, 1),
        (0, 1),
        (1, 1),
        (7, 7),
        (20, 20),
        (99, 20),
    ],
)
async def test_scan_reddit_uses_interactive_lane_and_clamps_limit(
    mock_interaction: Any,
    raw_limit: int,
    expected_limit: int,
) -> None:
    """/scan_reddit 應以互動通道呼叫 get_reddit_context，並將 limit 夾限於 [1, 20]。"""
    cog = IntelligenceCog(MagicMock())
    observed: list[tuple[str, int, str]] = []

    async def _fake_context(symbol: str, limit: int = 3) -> str:
        observed.append((symbol, limit, rate_gate.current_lane()))
        return "[stocks] TSLA breakout"

    with (
        patch(
            "services.reddit_service.get_reddit_context",
            side_effect=_fake_context,
        ),
        patch(
            "cogs.intelligence.create_reddit_scan_embed",
            return_value=MagicMock(),
        ) as mock_embed,
    ):
        scan_callback: Any = cog.scan_reddit.callback
        await scan_callback(cog, mock_interaction, symbol="tsla", limit=raw_limit)

    assert observed == [("TSLA", expected_limit, "interactive")]
    mock_embed.assert_called_once_with("TSLA", "[stocks] TSLA breakout")
    mock_interaction.followup.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_reddit_update_reads_watchlist_and_portfolio_off_loop() -> None:
    """daily_reddit_update 應於背景執行緒讀取自選與持倉，並以去重排序後的聯集呼叫批次端點。"""
    bot = MagicMock()
    bot._is_leader_instance = True
    cog = SchedulerCog(bot)

    main_thread_id = threading.get_ident()
    db_thread_ids: list[tuple[str, int]] = []

    def _fake_watchlist() -> list[tuple[int, str]]:
        db_thread_ids.append(("watchlist", threading.get_ident()))
        return [(1, "nvda"), (2, "AAPL"), (3, "")]

    def _fake_portfolio() -> list[tuple[Any, ...]]:
        db_thread_ids.append(("portfolio", threading.get_ident()))
        return [
            (1, 10, "tsla", "stock"),
            (2, 11, "NVDA", "option"),
            (3, 12, "", "stock"),
        ]

    with (
        patch("config.TUNNEL_URL", "http://localhost:8000"),
        patch("database.get_all_watchlist", side_effect=_fake_watchlist),
        patch("database.get_all_portfolio", side_effect=_fake_portfolio),
        patch(
            "services.reddit_service.get_reddit_context_batch",
            new_callable=AsyncMock,
            return_value={
                "AAPL": "[stocks] AAPL rally\n",
                "NVDA": None,
                "TSLA": "[stocks] TSLA surge\n",
            },
        ) as mock_batch,
        patch("database.cache.save_kv_cache", new_callable=AsyncMock) as mock_save,
    ):
        await cog.daily_reddit_update.coro(cog)

    assert len(db_thread_ids) == 2
    assert all(tid != main_thread_id for _, tid in db_thread_ids)
    mock_batch.assert_awaited_once_with(["AAPL", "NVDA", "TSLA"], limit_per_symbol=5)
    assert mock_save.await_count == 2
    mock_save.assert_any_await("reddit_sentiment_AAPL", "[stocks] AAPL rally\n")
    mock_save.assert_any_await("reddit_sentiment_TSLA", "[stocks] TSLA surge\n")


@pytest.mark.asyncio
async def test_sector_runner_deep_research_uses_single_batch_and_fallbacks() -> None:
    """run_deep_research 在有 TUNNEL_URL 時應只打一次批次抓取，None 或例外時回退為「無法獲取」。"""
    sample_df = pd.DataFrame({"Close": [100.0, 110.0]})

    # 1. 成功批次回傳 + 部分標的值為 None
    with (
        patch("config.TUNNEL_URL", "http://localhost:8000"),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_history_df",
            new_callable=AsyncMock,
            return_value=sample_df,
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.fetch_recent_news",
            new_callable=AsyncMock,
            return_value="Mock news",
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_reddit_context_batch",
            new_callable=AsyncMock,
            return_value={
                "SMH": "[stocks] SMH bullish\n",
                "XLK": None,
                "XLF": "過去 24 小時內無相關討論。",
            },
        ) as mock_batch,
        patch(
            "market_analysis.analyst_runners.sector_runner.generate_analyst_report",
            new_callable=AsyncMock,
            return_value="Report OK",
        ) as mock_report,
    ):
        result = await sector_runner.run_deep_research()

    assert result == "Report OK"
    mock_batch.assert_awaited_once_with(["SMH", "XLK", "XLF"])
    sector_analysis = mock_report.call_args[0][1]["sector_analysis"]
    assert (
        sector_analysis["Semiconductors"]["reddit_sentiment"]
        == "[stocks] SMH bullish\n"
    )
    assert sector_analysis["Technology"]["reddit_sentiment"] == "無法獲取"
    assert (
        sector_analysis["Financials"]["reddit_sentiment"]
        == "過去 24 小時內無相關討論。"
    )

    # 2. 批次抓取拋出例外時，各板塊皆安全回退為「無法獲取」
    with (
        patch("config.TUNNEL_URL", "http://localhost:8000"),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_history_df",
            new_callable=AsyncMock,
            return_value=sample_df,
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.fetch_recent_news",
            new_callable=AsyncMock,
            return_value="Mock news",
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_reddit_context_batch",
            new_callable=AsyncMock,
            side_effect=RuntimeError("batch failed"),
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.generate_analyst_report",
            new_callable=AsyncMock,
            return_value="Report Fallback",
        ) as mock_report_err,
    ):
        result_err = await sector_runner.run_deep_research()

    assert result_err == "Report Fallback"
    sector_analysis_err = mock_report_err.call_args[0][1]["sector_analysis"]
    for sector_name in ("Semiconductors", "Technology", "Financials"):
        assert sector_analysis_err[sector_name]["reddit_sentiment"] == "無法獲取"

    # 3. TUNNEL_URL 未配置時不呼叫批次函式，保留略過訊息
    with (
        patch("config.TUNNEL_URL", ""),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_history_df",
            new_callable=AsyncMock,
            return_value=sample_df,
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.fetch_recent_news",
            new_callable=AsyncMock,
            return_value="Mock news",
        ),
        patch(
            "market_analysis.analyst_runners.sector_runner.get_reddit_context_batch",
            new_callable=AsyncMock,
        ) as mock_batch_unset,
        patch(
            "market_analysis.analyst_runners.sector_runner.generate_analyst_report",
            new_callable=AsyncMock,
            return_value="Report No Tunnel",
        ) as mock_report_unset,
    ):
        result_unset = await sector_runner.run_deep_research()

    assert result_unset == "Report No Tunnel"
    mock_batch_unset.assert_not_awaited()
    sector_analysis_unset = mock_report_unset.call_args[0][1]["sector_analysis"]
    for sector_name in ("Semiconductors", "Technology", "Financials"):
        assert (
            sector_analysis_unset[sector_name]["reddit_sentiment"]
            == "未配置 TUNNEL_URL，略過 Reddit 情緒。"
        )
