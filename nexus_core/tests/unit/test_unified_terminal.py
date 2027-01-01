from typing import Any
from collections.abc import Iterator
import asyncio
import socket
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
import sys
import os
import httpx
import pandas as pd
import discord

# Ensure we can import from nexus_core
sys.path.append(os.path.join(os.getcwd(), "nexus_core"))

from cogs.unified_terminal import (
    UnifiedTerminalCog,
    SymbolHubView,
    PortfolioHubView,
    PulseHubView,
    BatchScanPaginatedView,
)
from tests.unit.network_guard import NetworkGuard

_MAX_SWR_DRAIN_ROUNDS = 10
_SWR_DRAIN_TIMEOUT_SECONDS = 5.0


async def _drain_background_tasks(before: set[asyncio.Task[Any]]) -> None:
    """排空批次掃描衍生的 SWR 背景任務，避免寫入殘留到 teardown / 下一個測試。"""
    drain_rounds = 0
    async with asyncio.timeout(_SWR_DRAIN_TIMEOUT_SECONDS):
        while spawned := asyncio.all_tasks() - before:
            assert drain_rounds < _MAX_SWR_DRAIN_ROUNDS, f"背景任務未收斂：{spawned}"
            await asyncio.gather(*spawned)
            drain_rounds += 1


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot.polymarket_service = MagicMock()
    bot.polymarket_service.get_market_snapshot = AsyncMock(return_value=[])
    return bot


@pytest.fixture
def _offline_symbol_hub_externals() -> Iterator[None]:
    """單標的深度分析鏈上、各測試未自行替換的外部資料源，一律回傳離線時的降級值。"""
    with (
        patch(
            "market_analysis.volume_profile.calculate_volume_profile",
            return_value=None,
        ),
        patch(
            "services.market_data_service.get_all_option_expiries",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "services.calendar_service.calendar_service.get_symbol_catalysts",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="UNKNOWN",
        ),
        patch(
            "market_analysis.index_microstructure.fetch_core_macro_metrics",
            new_callable=AsyncMock,
            return_value={"_is_fallback": True},
        ),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.usefixtures("_offline_symbol_hub_externals")
async def test_symbol_hub_command(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "services.market_data_service.validate_symbol", new_callable=AsyncMock
        ) as mock_val,
        patch(
            "services.market_data_service.get_spy_history_df", new_callable=AsyncMock
        ) as mock_spy_hist,
        patch(
            "services.market_data_service.get_macro_environment", new_callable=AsyncMock
        ) as mock_macro,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch("market_math.analyze_symbol", new_callable=AsyncMock) as mock_analyze,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
            new_callable=AsyncMock,
        ) as mock_pcr,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps",
            new_callable=AsyncMock,
        ) as mock_uoa,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
        patch(
            "market_analysis.ddp_inspector.DDPInspector.inspect_symbol",
            new_callable=AsyncMock,
        ) as mock_ddp,
        patch(
            "services.polymarket_service.PolymarketService.get_market_snapshot",
            new_callable=AsyncMock,
        ) as mock_poly,
        patch("database.get_full_user_context") as mock_user_ctx,
    ):
        mock_val.return_value = True
        mock_spy_hist.return_value = pd.DataFrame({"Close": [500.0]})
        mock_macro.return_value = {"vix": 15.0}
        mock_quote.return_value = {
            "c": 120.0,
            "dp": 1.5,
            "d": 1.8,
            "o": 119.0,
            "h": 121.0,
            "l": 118.0,
            "pc": 118.2,
        }

        mock_analyze.return_value = {
            "symbol": "NVDA",
            "price": 120.0,
            "hv_rank": 40.0,
        }
        mock_skew.return_value = {"skew": 5.0}
        mock_skew_p.return_value = 85.0
        mock_mp.return_value = {"max_pain": 115.0}
        mock_pcr.return_value = {"pcr": 0.8, "state": "正常"}
        mock_uoa.return_value = ([], [])

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 35.0
        mock_iv_metrics.iv_percentile = 38.0
        mock_iv_metrics.current_iv = 0.45
        mock_iv_metrics.expected_move_weekly = 5.0
        mock_iv_metrics.iv_status = "Normal"
        mock_iv_metrics.is_premarket = False
        mock_iv.return_value = mock_iv_metrics

        mock_hist.return_value = pd.DataFrame({"Close": [100.0, 105.0]})
        mock_ddp.return_value = {"is_ddp": True}
        poly_market = MagicMock()
        poly_market.question = "Will NVDA exceed $130?"
        poly_market.tokens = [{"outcome": "Yes", "price": "0.65"}]
        mock_poly.return_value = [poly_market]

        mock_ctx = MagicMock()
        mock_ctx.capital = 100000.0
        mock_user_ctx.return_value = mock_ctx

        await cog.symbol_hub.callback(cog, mock_interaction, symbol="NVDA")  # type: ignore

        assert mock_interaction.followup.send.called
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], SymbolHubView)
        embed = kwargs["embed"]
        assert "標的分析中心: NVDA" in embed.title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        # was: test_symbol_hub_command_tolerates_string_expected_move_context
        {
            "symbol": "DDOG",
            "analyze_price": 120.0,
            "skew": {"skew": 5.0},
            "max_pain": {"max_pain": 115.0},
            "iv_rank": 35.0,
            "iv_percentile": 38.0,
            "current_iv": 0.45,
            "em_return": {
                "reference_price": "--",
                "expected_move_weekly": "--",
                "expected_move_lower": 0.0,
                "expected_move_upper": 0.0,
            },
            "is_ddp": False,
        },
        # was: test_symbol_hub_command_tolerates_non_dict_expected_move_and_string_iv
        {
            "symbol": "NVDA",
            "analyze_price": 120.0,
            "skew": {"skew": 5.0},
            "max_pain": {"max_pain": 115.0},
            "iv_rank": "--",
            "iv_percentile": "--",
            "current_iv": "--",
            "em_return": "--",
            "is_ddp": False,
        },
        # was: test_symbol_hub_command_tolerates_string_max_pain_payload
        {
            "symbol": "NVDA",
            "analyze_price": "120.0",
            "skew": {"skew": "--"},
            "max_pain": {"max_pain": "--"},
            "iv_rank": "--",
            "iv_percentile": "--",
            "current_iv": "--",
            "em_return": "--",
            "is_ddp": True,
        },
    ],
    ids=[
        "string_expected_move_context",
        "non_dict_expected_move_and_string_iv",
        "string_max_pain_payload",
    ],
)
@pytest.mark.slow
@pytest.mark.usefixtures("_offline_symbol_hub_externals")
async def test_symbol_hub_command_tolerates_malformed_payloads(  # type: ignore
    mock_interaction: Any, mock_bot: Any, case: dict[str, Any]
):
    """驗證 symbol_hub 對各種降級/畸形資料型別（字串 sentinel、非 dict 結構）皆不崩潰。"""
    cog = UnifiedTerminalCog(mock_bot)
    symbol = case["symbol"]

    with (
        patch(
            "services.market_data_service.validate_symbol", new_callable=AsyncMock
        ) as mock_val,
        patch(
            "services.market_data_service.get_spy_history_df", new_callable=AsyncMock
        ) as mock_spy_hist,
        patch(
            "services.market_data_service.get_macro_environment", new_callable=AsyncMock
        ) as mock_macro,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch("market_math.analyze_symbol", new_callable=AsyncMock) as mock_analyze,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
            new_callable=AsyncMock,
        ) as mock_pcr,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps",
            new_callable=AsyncMock,
        ) as mock_uoa,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_expected_move",
            new_callable=AsyncMock,
        ) as mock_em,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
        patch(
            "market_analysis.ddp_inspector.DDPInspector.inspect_symbol",
            new_callable=AsyncMock,
        ) as mock_ddp,
        patch(
            "services.polymarket_service.PolymarketService.get_market_snapshot",
            new_callable=AsyncMock,
        ) as mock_poly,
        patch("database.get_full_user_context") as mock_user_ctx,
    ):
        mock_val.return_value = True
        mock_spy_hist.return_value = pd.DataFrame({"Close": [500.0]})
        mock_macro.return_value = {"vix": 15.0}
        mock_quote.return_value = {
            "c": 120.0,
            "dp": 1.5,
            "d": 1.8,
            "o": 119.0,
            "h": 121.0,
            "l": 118.0,
            "pc": 118.2,
        }

        mock_analyze.return_value = {
            "symbol": symbol,
            "price": case["analyze_price"],
            "hv_rank": 40.0,
        }
        mock_skew.return_value = case["skew"]
        mock_skew_p.return_value = 85.0
        mock_mp.return_value = case["max_pain"]
        mock_pcr.return_value = {"pcr": 0.8, "state": "正常"}
        mock_uoa.return_value = ([], [])

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = case["iv_rank"]
        mock_iv_metrics.iv_percentile = case["iv_percentile"]
        mock_iv_metrics.current_iv = case["current_iv"]
        mock_iv_metrics.expected_move_weekly = "--"
        mock_iv_metrics.iv_status = "Normal"
        mock_iv_metrics.is_premarket = False
        mock_iv.return_value = mock_iv_metrics

        mock_em.return_value = case["em_return"]

        mock_hist.return_value = pd.DataFrame({"Close": [100.0, 105.0]})
        mock_ddp.return_value = {"is_ddp": case["is_ddp"]}
        mock_poly.return_value = []

        mock_ctx = MagicMock()
        mock_ctx.capital = 100000.0
        mock_user_ctx.return_value = mock_ctx

        await cog.symbol_hub.callback(cog, mock_interaction, symbol=symbol)  # type: ignore

        assert mock_interaction.followup.send.called
        _, kwargs = mock_interaction.followup.send.call_args
        embed = kwargs["embed"]
        assert f"標的分析中心: {symbol}" in embed.title


@pytest.mark.asyncio
async def test_portfolio_hub_command(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "services.trading_service.TradingService.get_portfolio_pnl",
            new_callable=AsyncMock,
        ) as mock_pnl,
        patch(
            "services.market_data_service.get_macro_environment", new_callable=AsyncMock
        ) as mock_macro,
        patch("database.get_full_user_context") as mock_user_ctx,
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={},
        ),
    ):
        mock_pnl.return_value = {"trades": [], "total_unrealized_pnl": 0.0}
        mock_macro.return_value = {"vix": 18.0}

        mock_ctx = MagicMock()
        mock_ctx.capital = 112511.0
        mock_ctx.total_theta = 50.0
        mock_ctx.monthly_expense = 1500.0
        mock_ctx.cash_reserve = 5000.0
        mock_ctx.is_professional_mode = False  # Spectator Mode
        mock_ctx.total_weighted_delta = 10.0
        mock_ctx.total_vanna = 2.0

        mock_user_ctx.return_value = mock_ctx

        await cog.portfolio_hub.callback(cog, mock_interaction)  # type: ignore

        mock_interaction.followup.send.assert_called_once()
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], PortfolioHubView)
        embed = kwargs["embed"]
        assert "Nexus 交易員戰略看板" in embed.title
        # 模式文字已移除（is_professional_mode 無任何設定入口）
        assert "觀戰模式" not in embed.fields[0].value
        assert "實戰模式" not in embed.fields[0].value
        assert [f.name for f in embed.fields] == [
            "🏁 提領跑道 (Withdrawal Runway)",
            "🛡️ 組合風險精算 (NRO Integrity)",
        ]


@pytest.mark.asyncio
@pytest.mark.slow
async def test_pulse_hub_command(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "services.calendar_service.calendar_service.get_portfolio_events",
            new_callable=AsyncMock,
        ) as mock_events,
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "services.calendar_service.calendar_service.prefetch_monthly_macro_cache",
            new_callable=AsyncMock,
        ),
        patch(
            "market_analysis.index_microstructure.fetch_core_macro_metrics",
            new_callable=AsyncMock,
            return_value={"_is_fallback": True},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_gex_metrics",
            new_callable=AsyncMock,
            return_value={},
        ),
    ):
        mock_events.return_value = []

        await cog.pulse_hub.callback(cog, mock_interaction)  # type: ignore

        mock_interaction.followup.send.assert_called_once()
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], PulseHubView)
        # 逾時停用按鈕需要可編輯原始回應的互動
        assert kwargs["view"].last_interaction is mock_interaction


@pytest.mark.asyncio
async def test_pulse_hub_command_error_sends_followup(  # type: ignore
    mock_interaction: Any, mock_bot: Any
):
    """資料層拋例外時不得讓使用者卡在「思考中」，且不外洩原始例外字串。"""
    cog = UnifiedTerminalCog(mock_bot)

    with patch(
        "cogs.unified_terminal.cog.get_macro_overview_data",
        new_callable=AsyncMock,
        side_effect=RuntimeError("secret db path /app/data"),
    ):
        await cog.pulse_hub.callback(cog, mock_interaction)  # type: ignore

    mock_interaction.response.defer.assert_awaited_once()
    mock_interaction.followup.send.assert_awaited_once()
    _, kwargs = mock_interaction.followup.send.call_args
    assert kwargs["ephemeral"] is True
    assert "view" not in kwargs
    description = kwargs["embed"].description or ""
    assert "secret db path" not in description
    assert "市場情報中心" in description


@pytest.mark.asyncio
async def test_pulse_hub_command_embed_error_sends_followup(  # type: ignore
    mock_interaction: Any, mock_bot: Any
):
    """Embed 建構失敗同樣須回覆錯誤訊息。"""
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "cogs.unified_terminal.cog.get_macro_overview_data",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "cogs.unified_terminal.cog.build_market_macro_overview_embed",
            side_effect=ValueError("bad"),
        ),
    ):
        await cog.pulse_hub.callback(cog, mock_interaction)  # type: ignore

    mock_interaction.followup.send.assert_awaited_once()
    _, kwargs = mock_interaction.followup.send.call_args
    assert kwargs["embed"].title.startswith("❌")


@pytest.mark.asyncio
async def test_macro_overview_stale_cache_expires_under_memory_pressure() -> None:
    """記憶體降級時僅回退使用 TTL 內的快取；逾期須重新計算，不得無限期提供舊數據。"""
    from cogs.unified_terminal import utils as ut

    cache: dict[str, Any] = {}
    fresh_payload = {"spx": 5000.0, "is_degraded": False, "served_stale_cache": False}

    with (
        patch.object(ut, "_macro_overview_cache", cache),
        patch.object(ut, "is_memory_safe", return_value=False),
        patch.object(ut, "_cache_clock") as mock_clock,
        patch("database.get_kv_cache", return_value=None),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            side_effect=Exception("offline"),
        ),
        patch("database.calendar_cache.get_macro_events_between", return_value=[]),
        patch(
            "services.calendar_service.calendar_service.prefetch_monthly_macro_cache",
            new_callable=AsyncMock,
        ),
        patch(
            "market_analysis.index_microstructure.fetch_core_macro_metrics",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_gex_metrics",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new_callable=AsyncMock,
            side_effect=Exception("offline"),
        ),
    ):
        # TTL 內：直接回退快取並附上年齡
        cache["overview_7"] = (1000.0, fresh_payload)
        mock_clock.return_value = 1000.0 + 120.0
        hit = await ut.get_macro_overview_data(7)
        assert hit["served_stale_cache"] is True
        assert hit["spx"] == 5000.0
        assert hit["stale_cache_age_seconds"] == pytest.approx(120.0)
        # 回傳副本，不得污染快取本體
        assert "stale_cache_age_seconds" not in fresh_payload

        # 逾期：重新計算（離線 → spx 為 None），且以新時間戳回寫快取
        mock_clock.return_value = 1000.0 + ut._MACRO_OVERVIEW_STALE_MAX_AGE_SECONDS + 1
        miss = await ut.get_macro_overview_data(7)
        assert miss["served_stale_cache"] is False
        assert miss["is_degraded"] is True
        assert miss["spx"] is None
        cached_at, _ = cache["overview_7"]
        assert cached_at == mock_clock.return_value


def test_macro_overview_embed_discloses_stale_cache_age() -> None:
    """回退快取時 Embed 須揭露資料年齡（Embed 時間戳是當下，否則會被誤讀為即時）。"""
    from cogs.embed_builders.market_embeds import build_market_macro_overview_embed

    embed = build_market_macro_overview_embed(
        {
            "is_degraded": True,
            "served_stale_cache": True,
            "stale_cache_age_seconds": 600.0,
        }
    )
    notice = next(f.value for f in embed.fields if f.name == "⚠️ 系統降級警告")
    assert "約 10 分鐘前之快取" in str(notice)


@pytest.mark.asyncio
async def test_symbol_hub_command_no_params(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    with patch(
        "cogs.embed_builders.scan_embeds.build_unified_radar_panel_embed"
    ) as mock_build_embed:
        mock_build_embed.return_value = discord.Embed(title="Panel Embed")
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=None,
        )

    assert mock_interaction.followup.send.called
    _, kwargs = mock_interaction.followup.send.call_args
    assert "view" in kwargs
    from cogs.unified_terminal.radar_view import UnifiedRadarView

    assert isinstance(kwargs["view"], UnifiedRadarView)


@pytest.mark.asyncio
async def test_symbol_hub_batch_scan_holdings(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    # 模擬 scan_type Choice
    mock_choice = MagicMock()
    mock_choice.value = "HOLDINGS"

    # 模擬持倉
    mock_holding = MagicMock()
    mock_holding.symbol = "AAPL"

    with (
        patch("services.asset_manager.AssetManager.get_assets") as mock_get_assets,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
    ):
        mock_get_assets.return_value = [mock_holding]
        mock_quote.return_value = {"c": 150.0, "dp": 1.2}

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 30.0
        mock_iv_metrics.expected_move_weekly = 4.5
        mock_iv.return_value = mock_iv_metrics

        mock_skew.return_value = {"skew": 1.1}
        mock_mp.return_value = {"max_pain": 145.0, "distance_pct": 3.4}
        mock_skew_p.return_value = 75.0

        before = asyncio.all_tasks()
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=mock_choice,
        )
        await _drain_background_tasks(before)

        assert mock_interaction.followup.send.called
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], BatchScanPaginatedView)
        embed = kwargs["embed"]
        assert "現貨持倉批次量化雷達 (Holdings)" in embed.title


@pytest.mark.asyncio
async def test_symbol_hub_batch_scan_all(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    # 模擬 scan_type Choice
    mock_choice = MagicMock()
    mock_choice.value = "ALL"

    # 模擬持倉、掛單、期權
    mock_holding = MagicMock()
    mock_holding.symbol = "AAPL"

    mock_order = {"symbol": "TSLA"}
    mock_portfolio = (
        1,
        "NVDA",
        "call",
        120.0,
        "2026-06-19",
        2.5,
        1,
        118.0,
        0.5,
        -0.05,
        0.01,
        "SPECULATIVE",
    )

    with (
        patch("services.asset_manager.AssetManager.get_assets") as mock_get_assets,
        patch("database.orders.get_user_active_orders") as mock_get_orders,
        patch("database.portfolio.get_user_portfolio") as mock_get_portfolio,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
    ):
        mock_get_assets.return_value = [mock_holding]
        mock_get_orders.return_value = [mock_order]
        mock_get_portfolio.return_value = [mock_portfolio]

        mock_quote.return_value = {"c": 150.0, "dp": 1.2}

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 30.0
        mock_iv_metrics.expected_move_weekly = 4.5
        mock_iv.return_value = mock_iv_metrics

        mock_skew.return_value = {"skew": 1.1}
        mock_mp.return_value = {"max_pain": 145.0, "distance_pct": 3.4}
        mock_skew_p.return_value = 75.0

        before = asyncio.all_tasks()
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=mock_choice,
        )
        await _drain_background_tasks(before)

        assert mock_interaction.followup.send.called
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], BatchScanPaginatedView)
        embed = kwargs["embed"]
        assert "核心 AI 暨持倉批次量化雷達 (ALL)" in embed.title


@pytest.mark.asyncio
async def test_symbol_hub_batch_scan_watchlist(mock_interaction: Any, mock_bot: Any):  # type: ignore
    cog = UnifiedTerminalCog(mock_bot)

    # 模擬 scan_type Choice
    mock_choice = MagicMock()
    mock_choice.value = "WATCHLIST"

    with (
        patch("database.get_user_watchlist") as mock_get_watchlist,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
    ):
        mock_get_watchlist.return_value = [("AAPL", 1)]
        mock_quote.return_value = {"c": 150.0, "dp": 1.2}

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 30.0
        mock_iv_metrics.expected_move_weekly = 4.5
        mock_iv.return_value = mock_iv_metrics

        mock_skew.return_value = {"skew": 1.1}
        mock_mp.return_value = {"max_pain": 145.0, "distance_pct": 3.4}
        mock_skew_p.return_value = 75.0

        before = asyncio.all_tasks()
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=mock_choice,
        )
        await _drain_background_tasks(before)

        assert mock_interaction.followup.send.called
        _, kwargs = mock_interaction.followup.send.call_args
        assert "view" in kwargs
        assert isinstance(kwargs["view"], BatchScanPaginatedView)
        embed = kwargs["embed"]
        assert "自選標的批次量化雷達 (Watchlist)" in embed.title


@pytest.mark.asyncio
async def test_symbol_hub_batch_scan_watchlist_many_pages_single_followup(
    mock_interaction: Any, mock_bot: Any
) -> None:
    """大量自選股（產生超過 5-6 頁）應只送出一次 followup，並將所有分頁
    封裝進單一則訊息的 BatchScanPaginatedView，而不是逐頁分別呼叫
    interaction.followup.send() 撞上 Discord 40094 (maximum number of
    follow up messages)。"""
    cog = UnifiedTerminalCog(mock_bot)

    mock_choice = MagicMock()
    mock_choice.value = "WATCHLIST"

    # 55 個標的 -> chunk_size=10 -> 6 頁，遠超過舊版曾經在此撞牆的頁數 (7)
    watchlist_symbols = [(f"SYM{i}", i) for i in range(55)]

    with (
        patch("database.get_user_watchlist") as mock_get_watchlist,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            # _fetch_sym_radar_data_fast_raw 在 UOA/Squeeze 快取未命中時會 fallback
            # 呼叫真實的 detect_uoa / get_history_df 網路請求；55 個標的在測試沙箱
            # 無網路環境下會逐一等待逾時，需 mock 掉以避免測試掛起。
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa",
            new_callable=AsyncMock,
        ) as mock_uoa,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist_df,
        patch(
            # 測試 DB 為 SQLite shared-cache 記憶體模式，背景 _revalidate_uoa 的
            # 55 筆寫入會與併發 _load_symbol_caches 讀取在 kv_cache 上碰撞鎖表。
            "database.cache.save_kv_cache",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
    ):
        mock_get_watchlist.return_value = watchlist_symbols
        mock_quote.return_value = {"c": 150.0, "dp": 1.2}
        mock_uoa.return_value = []
        mock_hist_df.return_value = None

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 30.0
        mock_iv_metrics.expected_move_weekly = 4.5
        mock_iv.return_value = mock_iv_metrics

        mock_skew.return_value = {"skew": 1.1}
        mock_mp.return_value = {"max_pain": 145.0, "distance_pct": 3.4}
        mock_skew_p.return_value = 75.0

        before = asyncio.all_tasks()
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=mock_choice,
        )
        await _drain_background_tasks(before)

    total_pages = 6

    # 不管有幾頁，都只呼叫一次 followup.send，翻頁改由使用者點擊 View 上的
    # ◀/▶ 按鈕就地編輯同一則訊息，因此完全不會撞上 followup 訊息數量上限。
    assert mock_interaction.followup.send.call_count == 1

    _, kwargs = mock_interaction.followup.send.call_args
    assert isinstance(kwargs["view"], BatchScanPaginatedView)
    assert len(kwargs["view"].embeds) == total_pages
    assert kwargs["embed"] is kwargs["view"].embeds[0]


@pytest.mark.asyncio
async def test_batch_scan_swr_background_tasks_stay_offline(
    mock_interaction: Any,
    mock_bot: Any,
    _offline_swr_revalidation: dict[str, AsyncMock],
    _no_outbound_network: NetworkGuard,
) -> None:
    """批次掃描快速路徑衍生的三個 SWR 背景任務跑完後，不得發出任何對外請求。"""
    cog = UnifiedTerminalCog(mock_bot)

    mock_choice = MagicMock()
    mock_choice.value = "WATCHLIST"

    with (
        patch("database.get_user_watchlist") as mock_get_watchlist,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_indicator_percentile"
        ) as mock_skew_p,
        patch(
            "httpx.AsyncClient.send",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("測試不得連網"),
        ) as mock_http_send,
    ):
        # 三種快取都存在 SQLite，conftest 的 `clean_db` 每個測試清空資料表，
        # 所以此處必定未命中（與代號無關）。
        mock_get_watchlist.return_value = [("ZZSWR", 1)]
        mock_quote.return_value = {"c": 150.0, "dp": 1.2}

        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 30.0
        mock_iv_metrics.expected_move_weekly = 4.5
        mock_iv.return_value = mock_iv_metrics

        mock_skew.return_value = {"skew": 1.1}
        mock_mp.return_value = {"max_pain": 145.0, "distance_pct": 3.4}
        mock_skew_p.return_value = 75.0

        before = asyncio.all_tasks()
        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=mock_choice,
        )
        # 背景任務可能再衍生任務，持續排空到沒有新任務為止。
        # 輪數上限擋不住單一卡住的任務，另以整體逾時保護。
        await _drain_background_tasks(before)

    for mock in _offline_swr_revalidation.values():
        mock.assert_awaited()
    mock_http_send.assert_not_called()
    assert _no_outbound_network.attempts == []


@pytest.mark.asyncio
async def test_batch_scan_warning_button_callback(mock_interaction: Any, mock_bot: Any):  # type: ignore
    from cogs.unified_terminal import BatchScanWarningButton

    cog = UnifiedTerminalCog(mock_bot)
    cog._run_warning_symbols_hub = AsyncMock()

    # Case 1: No message or embeds
    btn = BatchScanWarningButton(cog, mock_bot)
    mock_interaction.message = None
    await btn.callback(mock_interaction)

    assert mock_interaction.response.send_message.called
    _, kwargs = mock_interaction.response.send_message.call_args
    assert "無法讀取當前訊息" in kwargs["embed"].description

    # Case 2: Embed has warnings
    mock_interaction.response.send_message.reset_mock()
    mock_interaction.followup.send.reset_mock()
    mock_interaction.response.edit_message.reset_mock()
    mock_interaction.edit_original_response.reset_mock()

    mock_msg = MagicMock()
    mock_embed = MagicMock()
    mock_field = MagicMock()
    mock_field.name = "💡 即時聯動警示 (Real-time Insights)"
    mock_field.value = "```ansi\nAAPL\n• 🚀 價格接近下緣\n\nTSLA\n• ⚠️ 籌碼面異常\n```"
    mock_embed.fields = [mock_field]
    mock_embed.description = "```ansi\n```"
    mock_msg.embeds = [mock_embed]
    mock_interaction.message = mock_msg

    # Mock the button's view
    mock_view = MagicMock()
    mock_view.children = [btn]
    mock_view.is_finished.return_value = False
    btn._view = mock_view

    await btn.callback(mock_interaction)

    # Verify disabled states were set and original message was updated
    assert btn.disabled is False  # Restored in finally block
    assert mock_interaction.response.edit_message.called
    assert mock_interaction.edit_original_response.called

    # 所有警示標的交給單一 hub（單一 followup 訊息逐檔換頁），按鈕本身不送 followup
    cog._run_warning_symbols_hub.assert_awaited_once_with(
        mock_interaction, ["AAPL", "TSLA"], mock_interaction.user.id
    )
    mock_interaction.followup.send.assert_not_called()

    # Case 3: Embed has no warnings
    cog._run_warning_symbols_hub.reset_mock()
    mock_interaction.followup.send.reset_mock()
    mock_field.value = (
        "```ansi\n• ✨ 所有標的當前價格與 Max Pain 及波動邊界皆無極端異常偏離。\n```"
    )
    await btn.callback(mock_interaction)
    assert mock_interaction.followup.send.called
    _, kwargs = mock_interaction.followup.send.call_args
    assert "當前訊息的「即時聯動警示」中沒有列出任何標的" in kwargs["embed"].description
    cog._run_warning_symbols_hub.assert_not_called()


@pytest.mark.asyncio
async def test_batch_scan_warning_button_many_symbols_single_hub_call(
    mock_interaction: Any, mock_bot: Any
) -> None:
    """警示標的再多，按鈕也只呼叫一次 hub，不逐檔／逐塊 followup（40094）。"""
    from cogs.unified_terminal import BatchScanWarningButton

    cog = UnifiedTerminalCog(mock_bot)
    cog._run_warning_symbols_hub = AsyncMock()

    btn = BatchScanWarningButton(cog, mock_bot)
    mock_msg = MagicMock()
    mock_embed = MagicMock()
    mock_field = MagicMock()
    mock_field.name = "💡 即時聯動警示 (Real-time Insights)"
    mock_field.value = (
        "```ansi\n" + "\n".join([f"• 🚀 SYM{i}: Test" for i in range(12)]) + "\n```"
    )
    mock_embed.fields = [mock_field]
    mock_embed.description = "```ansi\n```"
    mock_msg.embeds = [mock_embed]
    mock_interaction.message = mock_msg

    mock_view = MagicMock()
    mock_view.children = [btn]
    mock_view.is_finished.return_value = False
    btn._view = mock_view

    mock_interaction.followup.send.reset_mock()
    await btn.callback(mock_interaction)

    cog._run_warning_symbols_hub.assert_awaited_once()
    args = cog._run_warning_symbols_hub.call_args.args
    assert args[1] == [f"SYM{i}" for i in range(12)]
    mock_interaction.followup.send.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_single_symbol_data_raw_forces_live_option_data(  # type: ignore
    mock_bot: Any,
):
    """`_fetch_single_symbol_data_raw` 是 `/x symbol:`、批次掃描「⚡ 批次分析
    警示標的」按鈕與 SymbolHubView 分頁切換共用的唯一深度分析資料來源，呼叫端
    一律已透過 Discord defer 取得最長 15 分鐘的 followup 視窗。期權相關的
    Skew/PCR/UOA/Max Pain/IV/GEX 抓取必須明確帶上 force_live/force_refresh=True，
    保證略過 Edge Snapshot 與各自的記憶體/SQLite 快取層取得即時資料。"""
    from datetime import date, datetime, timedelta

    cog = UnifiedTerminalCog(mock_bot)
    # 動態計算一個必定落在「30 天內到期日」篩選窗口內的到期日，避免寫死日期
    # 隨測試執行的實際日期經過而漂移出窗口導致測試變得不穩定。
    target_expiry = (date.today() + timedelta(days=15)).strftime("%Y-%m-%d")

    with (
        patch(
            "services.market_data_service.get_spy_history_df", new_callable=AsyncMock
        ) as mock_spy_hist,
        patch(
            "services.market_data_service.get_macro_environment", new_callable=AsyncMock
        ) as mock_macro,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
        patch(
            "services.market_data_service.get_all_option_expiries",
            new_callable=AsyncMock,
        ) as mock_expiries,
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new_callable=AsyncMock,
        ) as mock_gex,
        patch("market_analysis.volume_profile.calculate_volume_profile") as mock_vp,
        patch(
            "market_analysis.ddp_inspector.DDPInspector.inspect_symbol",
            new_callable=AsyncMock,
        ) as mock_ddp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
        ) as mock_skew,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
            new_callable=AsyncMock,
        ) as mock_pcr,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps",
            new_callable=AsyncMock,
        ) as mock_uoa,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_max_pain",
            new_callable=AsyncMock,
        ) as mock_mp,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
        ) as mock_iv,
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_unified_max_pain",
            new_callable=AsyncMock,
        ) as mock_unified_mp,
        patch(
            "cogs.unified_terminal.symbol_deep_dive._evaluate_squeeze_for_panel",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "services.calendar_service.calendar_service.get_symbol_catalysts",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        mock_spy_hist.return_value = pd.DataFrame({"Close": [500.0]})
        mock_macro.return_value = {"vix": 15.0}
        mock_quote.return_value = {"c": 120.0}
        mock_hist.return_value = pd.DataFrame({"Close": [100.0, 105.0]})
        mock_expiries.return_value = [target_expiry]
        mock_gex.return_value = {"put_wall": 100.0}
        mock_vp.return_value = {"hvn": 0.0, "lvn": 0.0}
        mock_ddp.return_value = {"is_ddp": False}
        mock_skew.return_value = {"skew": 1.0}
        mock_pcr.return_value = {"pcr": 0.9}
        mock_uoa.return_value = ([], [])
        mock_mp.return_value = {"max_pain": 115.0}
        mock_unified_mp.return_value = {"max_pain": 115.0, "distance_pct": 0.0}
        mock_iv_metrics = MagicMock()
        mock_iv_metrics.iv_rank = 35.0
        mock_iv.return_value = mock_iv_metrics

        raw = await cog._fetch_single_symbol_data_raw("NVDA")

        # 擠壓／動能以最後一根日線計算，不得吃 6 小時日線快取（盤中會凍結在
        # 盤前預熱寫入的前一日收盤）；抓取時刻一併回傳供面板標示資料時間。
        mock_hist.assert_any_await(
            "NVDA", period="1y", interval="1d", force_refresh=True
        )
        assert isinstance(raw["df_hist_fetched_at"], datetime)
        assert "squeeze_eval" in raw and "ddp_reason" in raw
        mock_gex.assert_awaited_once_with("NVDA", force_live=True)
        mock_skew.assert_awaited_once_with("NVDA", force_live=True)
        mock_pcr.assert_awaited_once_with("NVDA", force_live=True)
        mock_uoa.assert_awaited_once_with("NVDA", force_live=True, strict=True)
        mock_mp.assert_awaited_once_with("NVDA", _retry=True)
        mock_iv.assert_awaited_once_with("NVDA", force_refresh=True)
        mock_unified_mp.assert_awaited_once_with(
            "NVDA", expiry=target_expiry, force_refresh=True
        )


@pytest.fixture(autouse=True)
def _no_credit_spread_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """信用利差抓取會連 FRED；此檔不測它，一律以空結果取代以避免任何網路呼叫。"""
    import cogs.unified_terminal.utils as _ut

    monkeypatch.setattr(
        _ut,
        "get_credit_spreads",
        AsyncMock(return_value={"hy": None, "ig": None}),
    )


@pytest.fixture(autouse=True)
def _offline_swr_revalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, AsyncMock]:
    """批次掃描快速路徑在快取缺失時會啟動 fire-and-forget 的 SWR 背景任務
    （market cache、UOA、Squeeze）；測試 DB 為空必定觸發，若不替換就會真的連網，
    測試結束時任務被取消而留下「coroutine was never awaited」警告。
    去重集合一併換新：任務在啟動前被取消不會執行 finally，鍵會殘留到後續測試。
    測試內自行 patch 的同名目標仍以測試自己的為準。"""
    import services.market_data_service as _mds
    from cogs.unified_terminal import radar_data
    from market_analysis.sentiment_engine import SentimentEngine

    mocks = {
        "market_cache": AsyncMock(return_value=None),
        "uoa": AsyncMock(return_value=[]),
        "history": AsyncMock(return_value=None),
    }
    monkeypatch.setattr(
        radar_data.RadarDataMixin,
        "_async_revalidate_market_cache",
        mocks["market_cache"],
    )
    monkeypatch.setattr(SentimentEngine, "detect_uoa", mocks["uoa"])
    monkeypatch.setattr(_mds, "get_history_df", mocks["history"])
    monkeypatch.setattr(radar_data, "_active_swr_tasks", set())
    return mocks


@pytest.fixture(autouse=True)
def _offline_batch_scan_externals(monkeypatch: pytest.MonkeyPatch) -> None:
    """批次掃描（/x scan_type:）在測試沙箱無網路時須隔離的外部資料邊界：
    宏觀狀態（會觸發 nexus-edge / FRED）、PSQ 多時間框架矩陣回補（會觸發
    1.5s 空資料重試）、RTH Session VWAP 統計與 edge GEX 背景快取
    （深度分析缺 pin_noise 時會讀取）。測試內自行 patch 的同名目標
    仍以測試自己的為準。"""
    from market_analysis import vwap_utils
    from market_analysis.squeeze_entry import timeframes as _tf
    from market_analysis.x_guards import UNKNOWN_MACRO
    from services import edge_cache_client, macro_state_service

    monkeypatch.setattr(
        macro_state_service,
        "get_shared_macro_state",
        AsyncMock(return_value=UNKNOWN_MACRO),
    )
    monkeypatch.setattr(
        _tf,
        "fetch_psq_matrix",
        AsyncMock(return_value=({}, None)),
    )
    monkeypatch.setattr(
        vwap_utils,
        "fetch_session_stats",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        edge_cache_client,
        "get_cached_gex",
        AsyncMock(return_value=None),
    )


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    """攔截所有對外連線；即使呼叫端吞掉例外，teardown 仍會讓測試失敗。"""
    guard = NetworkGuard()
    guard.install(monkeypatch)
    yield guard
    guard.assert_clean()


def _engine_position(symbol: str, channel: str, shares: float | None) -> Any:
    from database.push_engine_state import EnginePosition

    return EnginePosition(
        symbol=symbol,
        channel=channel,
        stage=None,
        shares=shares,
        avg_cost=None,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date=None,
    )


@pytest.mark.asyncio
async def test_load_ch4_active_ticker_rules() -> None:
    from cogs.unified_terminal.symbol_deep_dive import _load_ch4_active_ticker
    from database import push_engine_state as state

    cases: list[tuple[list[Any], str | None]] = [
        ([_engine_position("AMD", state.CHANNEL_CH4, None)], "AMD"),
        ([_engine_position("AMD", state.CHANNEL_CH4, 10.0)], "AMD"),
        ([_engine_position("AMD", state.CHANNEL_CH4, 0.0)], None),
        ([], None),
        ([_engine_position("AMD", state.CHANNEL_STAGE0, 10.0)], None),
        ([_engine_position("AMD", state.CHANNEL_CH1, 10.0)], None),
    ]
    for positions, expected in cases:
        with patch.object(
            state, "get_engine_positions", return_value=positions
        ) as mock_get:
            assert await _load_ch4_active_ticker(7) == expected
        mock_get.assert_called_once_with(7, state.MODE_DRY_RUN)

    with patch.object(
        state, "get_engine_positions", side_effect=RuntimeError("boom")
    ) as mock_get:
        assert await _load_ch4_active_ticker(7) is None
    mock_get.assert_called_once_with(7, state.MODE_DRY_RUN)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_offline_symbol_hub_externals")
async def test_hub_page_carries_ch4_active_ticker(mock_bot: Any) -> None:
    from database import push_engine_state as state

    from market_analysis.x_guards import UNKNOWN_MACRO

    cog = UnifiedTerminalCog(mock_bot)
    raw: dict[str, Any] = {
        "df_spy": None,
        "macro_raw": None,
        "quote": {"c": 150.0, "dp": 1.2},
        "skew_data": None,
        "pcr_data": None,
        "uoa_data": [],
        "max_pain_data": None,
        "iv_metrics": None,
        "poly_markets": [],
        "ddp_report": None,
        "df_hist_1d": None,
    }
    with (
        patch(
            "services.market_data_service.validate_symbol",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 150.0, "dp": 1.2},
        ),
        patch(
            "services.market_data_service.get_history_df",
            new_callable=AsyncMock,
            return_value=pd.DataFrame(),
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_expected_move",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "cogs.unified_terminal.symbol_deep_dive.get_shared_macro_state",
            new_callable=AsyncMock,
            return_value=UNKNOWN_MACRO,
        ),
        patch(
            "cogs.unified_terminal.symbol_deep_dive.analyze_psq",
            return_value=None,
        ),
        patch(
            "market_math.analyze_symbol",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch.object(
            cog,
            "_fetch_single_symbol_data_raw",
            new_callable=AsyncMock,
            return_value=raw,
        ),
        patch.object(
            state,
            "get_engine_positions",
            return_value=[_engine_position("AMD", state.CHANNEL_CH4, 10.0)],
        ),
    ):
        page = await cog._build_symbol_hub_page("NVDA", 7)

    assert page.base_data is not None
    assert page.base_data["ch4_active_ticker"] == "AMD"


def test_network_guard_autouse_installed(
    _global_network_block: NetworkGuard,
) -> None:
    """不請求檔內 fixture 也必須已由嚴格守衛包在最外層，證明 autouse 生效。"""
    owner = getattr(socket.socket.connect, "_nexus_network_guard_owner", None)
    assert isinstance(owner, NetworkGuard)
    assert owner is not _global_network_block


def test_network_guard_blocks_socket_connect(
    _no_outbound_network: NetworkGuard,
) -> None:
    guard = _no_outbound_network
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        with pytest.raises(OSError, match="測試不得連網"):
            sock.connect(("192.0.2.1", 443))
        with pytest.raises(OSError, match="測試不得連網"):
            sock.connect_ex(("192.0.2.1", 443))

    assert len(guard.attempts) == 2
    assert all("192.0.2.1" in attempt for attempt in guard.attempts)
    guard.reset()


def test_network_guard_blocks_curl_cffi(
    _no_outbound_network: NetworkGuard,
) -> None:
    curl_requests = pytest.importorskip("curl_cffi.requests")

    guard = _no_outbound_network
    with curl_requests.Session() as session:
        with pytest.raises(OSError, match="測試不得連網"):
            session.get("https://example.invalid/")

    assert len(guard.attempts) == 1
    assert "https://example.invalid/" in guard.attempts[0]
    guard.reset()


def test_network_guard_assert_clean_fails_on_recorded_attempt(
    _no_outbound_network: NetworkGuard,
) -> None:
    """呼叫端吞掉 OSError 時，`assert_clean` 仍須失敗。"""
    guard = _no_outbound_network
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        try:
            sock.connect(("192.0.2.1", 443))
        except OSError:
            pass

    with pytest.raises(AssertionError):
        guard.assert_clean()
    guard.reset()


@pytest.fixture(autouse=True)
def _no_engine_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """引擎緩衝會觸發體制判定的抓取；此檔不測它，一律視為取不到。"""
    import cogs.unified_terminal.utils as _utils

    monkeypatch.setattr(_utils, "_engine_buffer", AsyncMock(return_value=None))
