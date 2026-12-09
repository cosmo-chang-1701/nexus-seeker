import threading
from datetime import datetime, tzinfo
from typing import Any, Self
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading.portfolio_monitor import PortfolioMonitorCog
from cogs.trading.pre_market import PreMarketCog


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_uses_helpers() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(  # type: ignore
        return_value=[
            {
                "uid": 1,
                "type": "PROFIT_LOCK",
                "symbol": "AAPL",
                "pnl_pct": 180,
                "dte": 5,
                "reason": "Delta 已接近 1.0",
            },
            {"uid": 2, "type": "GAMMA_FRAGILITY", "net_gamma": -25.5, "threshold": -20},
        ]
    )
    embed1 = object()
    embed2 = object()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "cogs.trading.portfolio_monitor.create_profit_lock_alert_embed",
            return_value=embed1,
        ) as mock_profit,
        patch(
            "cogs.trading.portfolio_monitor.create_gamma_fragility_embed",
            return_value=embed2,
        ) as mock_gamma,
    ):
        await cog.monitor_real_portfolio_task()

    mock_profit.assert_called_once()
    mock_gamma.assert_called_once()
    assert bot.queue_dm.await_args_list[0].kwargs == {"embed": embed1}
    assert bot.queue_dm.await_args_list[1].kwargs == {"embed": embed2}


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_skips_when_memory_unsafe() -> None:
    """當 is_memory_safe() 回傳 False（RAM+Swap 水位 > 85%）時，
    monitor_real_portfolio_task 應該直接跳過本輪審計，不呼叫
    audit_real_portfolio_risk 或發送任何 DM。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=False),
    ):
        await cog.monitor_real_portfolio_task()

    cog.trading_service.audit_real_portfolio_risk.assert_not_called()
    bot.queue_dm.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.slow
async def test_monitor_real_portfolio_task_no_rollover_dm_when_no_trigger() -> None:
    """補足動態轉倉引擎後的硬性要求：三個場景 (再平衡/機會成本/保證金防禦)
    皆未觸發時，即便持倉非空，也絕不發送任何轉倉相關 DM。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(
        return_value=None
    )  # 無 UnifiedTerminalCog -> 跳過 radar 抓取

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
    ):
        await cog.monitor_real_portfolio_task()

    cog.rollover_engine.check_satellite_rebalancing.assert_awaited_once()
    cog.rollover_engine.evaluate_margin_defense.assert_awaited_once()
    bot.queue_dm.assert_not_called()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_omits_unset_target_allocation_pct() -> None:
    """
    target_allocation_pct 目前無 DB 欄位持久化、也無 /settings UI 可設定。
    持倉本身沒有明確數值時，餵給 rollover_engine 的 asset dict 不應強行塞入
    預設值 (曾為 0.0)，否則 check_satellite_rebalancing 既有的
    asset.get("target_allocation_pct", max_alloc) fallback 永遠不會生效，
    導致常規減倉誤判為近乎全清倉。
    """
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
        # 刻意不設定 target_allocation_pct，模擬真實生產資料形狀
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
    ):
        await cog.monitor_real_portfolio_task()

    cog.rollover_engine.check_satellite_rebalancing.assert_awaited_once()
    await_args = cog.rollover_engine.check_satellite_rebalancing.await_args
    assert await_args is not None
    portfolio_assets = await_args.args[1]
    assert len(portfolio_assets) == 1
    assert "target_allocation_pct" not in portfolio_assets[0]


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_force_live_gex_refresh_overrides_stale_cache() -> (
    None
):
    """微觀結構出場決策矩陣：SATELLITE 持倉標的的 GEX 錨點應強制即時刷新
    (force_live=True)，即使既有雷達快取完全缺席 (此測試 terminal_cog=None，
    模擬雷達快取未命中的情境)，新鮮的 call_wall/put_wall/net_gex 仍應透過
    force_live 刷新結果餵給 check_satellite_rebalancing，而非留空退回 0.0。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    fresh_gex_data = {
        "spot": 250.0,
        "net_gex": -1_000_000.0,
        "call_wall": 260.0,
        "put_wall": 240.0,
        "gex_profile": {},
    }

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new_callable=AsyncMock,
            return_value=fresh_gex_data,
        ) as mock_fresh_gex,
    ):
        await cog.monitor_real_portfolio_task()

    # 除了本測試關注的 NVDA 持倉刷新外，其餘未 mock 的引擎方法 (Scenario 5
    # Covered Call Overlay 等) 也可能各自獨立呼叫同一個函式查詢大盤 SPY 訊號
    # (例如 get_spx_capped_from_above_signal())，故僅驗證「有沒有針對 NVDA
    # 以 force_live=True 呼叫過」，不要求是唯一一次呼叫。
    mock_fresh_gex.assert_any_await("NVDA", force_live=True)

    cog.rollover_engine.check_satellite_rebalancing.assert_awaited_once()
    await_args = cog.rollover_engine.check_satellite_rebalancing.await_args
    assert await_args is not None
    portfolio_assets = await_args.args[1]
    assert len(portfolio_assets) == 1
    assert portfolio_assets[0]["put_wall"] == 240.0
    assert portfolio_assets[0]["call_wall"] == 260.0
    assert portfolio_assets[0]["gex_profile_data"]["net_gex"] == -1_000_000.0


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_margin_defense_excludes_scenario3_flags() -> (
    None
):
    """
    Scenario 4 (槓桿與保證金防禦) 呼叫時傳入的 already_flagged_symbols 必須涵蓋
    Scenario 3 (核心衛星再平衡) 已標記過的標的，避免同一標的同一輪次收到
    互相矛盾的清倉指令。
    """
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[{"symbol": "NVDA", "action": "REDUCE"}]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
    ):
        await cog.monitor_real_portfolio_task()

    cog.rollover_engine.evaluate_margin_defense.assert_awaited_once()
    await_args = cog.rollover_engine.evaluate_margin_defense.await_args
    assert await_args is not None
    assert await_args.kwargs["already_flagged_symbols"] == {("NVDA", "SPOT")}


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_hold_only_flags_do_not_suppress_later_scenarios() -> (
    None
):
    """
    修正回歸測試：Scenario 3 若僅回傳 HOLD 安心防守卡（無實際賣出/減碼動作），
    不應被計入 already_flagged，否則會 silently 阻擋同一標的在同一輪次收到
    後續情境的評估，或 Scenario 4 保證金強制平倉警報。
    """
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    # Scenario 3 僅回傳 HOLD（無實際動作），不應被視為「已標記」
    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[{"symbol": "NVDA", "action": "HOLD"}]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
    ):
        await cog.monitor_real_portfolio_task()

    # Scenario 4 呼叫時傳入的 already_flagged_symbols 同樣不應包含僅 HOLD 的 NVDA
    margin_call = cog.rollover_engine.evaluate_margin_defense.await_args
    assert margin_call is not None
    assert margin_call.kwargs["already_flagged_symbols"] == set()


@pytest.mark.asyncio
async def test_pre_market_risk_monitor_triggers_pre_warm() -> None:
    bot = MagicMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PreMarketCog(bot)

    with (
        patch(
            "cogs.trading.pre_market.market_time.nyse_calendar.schedule",
            return_value=SimpleNamespace(empty=False),
        ),
        patch.object(cog, "_pre_warm_all_targets") as mock_pre_warm,
    ):
        await cog.pre_market_risk_monitor()
        # Since it's created as a task, we need to let the event loop run a bit or assert it was called.
        # However, asyncio.create_task wraps the coroutine. We can just patch `asyncio.create_task` directly if needed,
        # but mocking the method itself is simpler.
        # When mocked, _pre_warm_all_targets() returns a MagicMock, which is fine for create_task.
        mock_pre_warm.assert_called_once()


@pytest.mark.asyncio
async def test_monitor_vtr_task_uses_ditm_helper() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.monitor_vtr_and_calculate_hedging = AsyncMock(  # type: ignore
        return_value=[
            {
                "uid": 1,
                "trade_info": {
                    "symbol": "TSLA",
                    "status": "CLOSED",
                    "pnl": 1250.0,
                    "tags": ["DITM", "exit_reason:Delta 接近 1.0"],
                },
                "hedge": {"action": "賣出 10 股 SPY", "gap": 10},
                "current_total_delta": 25.0,
                "spy_price": 500.0,
                "user_capital": 100000.0,
            }
        ]
    )
    embed = object()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch(
            "cogs.trading.portfolio_monitor.create_option_defense_alert_embed",
            return_value=embed,
        ) as mock_builder,
    ):
        await cog.monitor_vtr_task()

    mock_builder.assert_called_once()
    kwargs = mock_builder.call_args.kwargs
    assert kwargs["is_live"] is False
    assert kwargs["symbol"] == "TSLA"
    assert kwargs["action_taken"] == "已平倉 (Closed)"
    assert kwargs["exposure_pct"] == 12.5
    bot.queue_dm.assert_awaited_once_with(1, embed=embed)


@pytest.mark.asyncio
async def test_monitor_vtr_task_uses_settlement_helper_for_non_ditm() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.monitor_vtr_and_calculate_hedging = AsyncMock(  # type: ignore
        return_value=[
            {
                "uid": 1,
                "trade_info": {
                    "symbol": "QQQ",
                    "status": "ROLLED",
                    "pnl": 420.0,
                    "tags": [],
                },
                "hedge": {"action": "買入 3 股 SPY", "gap": 3},
                "current_total_delta": 10.0,
                "spy_price": 500.0,
                "user_capital": 100000.0,
                "regime": "Balanced",
                "target_delta": 8.0,
            }
        ]
    )
    embed = object()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch(
            "cogs.trading.portfolio_monitor.create_option_defense_alert_embed",
            return_value=embed,
        ) as mock_builder,
    ):
        await cog.monitor_vtr_task()

    mock_builder.assert_called_once()
    kwargs = mock_builder.call_args.kwargs
    assert kwargs["is_live"] is False
    assert kwargs["status_icon"] == "🔄"
    assert kwargs["symbol"] == "QQQ"
    assert kwargs["regime"] == "Balanced"
    bot.queue_dm.assert_awaited_once_with(1, embed=embed)


@pytest.mark.asyncio
async def test_sync_edge_watchlist_syncs_deduped_symbols_and_priority() -> None:
    """15 分鐘巡邏應 best-effort 同步全體去重後的自選標的與持倉 priority 給 edge。"""
    import config
    from cogs.trading.scheduler import _sync_edge_watchlist

    with (
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch(
            "database.get_all_watchlist",
            return_value=[(1, "AAPL", 1), (1, "NVDA", 1), (2, "AAPL", 1)],
        ),
        patch(
            "database.get_all_portfolio",
            return_value=[(1, "x", "tsla"), (2, "y", "")],
        ),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols", new_callable=AsyncMock
        ) as mock_sync,
    ):
        await _sync_edge_watchlist()

    mock_sync.assert_awaited_once()
    assert mock_sync.await_args is not None
    assert set(mock_sync.await_args.args[0]) == {"AAPL", "NVDA"}
    assert mock_sync.await_args.args[1] == ["TSLA"]


@pytest.mark.asyncio
async def test_sync_edge_watchlist_noop_without_edge_url() -> None:
    """未設定 edge URL 時不做任何事（連 DB 都不讀）。"""
    import config
    from cogs.trading.scheduler import _sync_edge_watchlist

    with (
        patch.object(config, "TUNNEL_URL", "", create=True),
        patch("database.get_all_watchlist") as mock_watch,
        patch(
            "services.edge_cache_client.sync_watchlist_symbols", new_callable=AsyncMock
        ) as mock_sync,
    ):
        await _sync_edge_watchlist()

    mock_watch.assert_not_called()
    mock_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_edge_watchlist_survives_edge_failure() -> None:
    """edge 同步失敗只記錄 warning，不往外拋。"""
    import config
    from cogs.trading.scheduler import _sync_edge_watchlist

    with (
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch("database.get_all_watchlist", return_value=[(1, "AAPL", 1)]),
        patch("database.get_all_portfolio", return_value=[]),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols",
            new_callable=AsyncMock,
            side_effect=RuntimeError("edge unreachable"),
        ),
    ):
        await _sync_edge_watchlist()


@pytest.mark.asyncio
async def test_monitor_vtr_task_handles_missing_trade_info() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.monitor_vtr_and_calculate_hedging = AsyncMock(  # type: ignore
        return_value=[
            {
                "uid": 1,
                "type": "TRANSITION_SUGGESTION",
                "symbol": "AAPL",
                "pnl_pct": 10.0,
                "pnl_usd": 100.0,
                "transition_result": {},
                "stock_price": 175.0,
            },
            {
                "uid": 2,
                "trade_info": {
                    "symbol": "TSLA",
                    "status": "CLOSED",
                    "pnl": 1250.0,
                    "tags": ["DITM", "exit_reason:Delta 接近 1.0"],
                },
                "hedge": {"action": "賣出 10 股 SPY", "gap": 10},
                "current_total_delta": 25.0,
                "spy_price": 500.0,
                "user_capital": 100000.0,
            },
        ]
    )
    embed = object()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch(
            "cogs.trading.portfolio_monitor.create_option_defense_alert_embed",
            return_value=embed,
        ) as mock_builder,
    ):
        await cog.monitor_vtr_task()

    # Verify only the valid trade (uid 2) triggered an alert and queued a DM
    mock_builder.assert_called_once()
    bot.queue_dm.assert_awaited_once_with(2, embed=embed)


@pytest.mark.asyncio
async def test_dispatch_order_telemetry_alignment_alert_success() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    mock_orders = [
        {
            "id": 100,
            "user_id": 1,
            "symbol": "AAPL",
            "quantity": 10.0,
            "order_type": "LIMIT",
            "limit_price": 150.0,
            "side": "BUY",
        }
    ]

    mock_alignment_item = {
        "symbol": "AAPL",
        "order_id": 100,
        "order_type": "LIMIT",
        "price_label": "掛單限價",
        "current_price": 150.0,
        "original_qty": 10,
        "suggested_price": 145.0,
        "suggested_qty": 8,
        "is_size_down": True,
        "holding_type_label": "LEVERAGED",
        "holding_shares": 0,
        "holding_status": "空倉待命",
        "avg_cost": 0.0,
        "live_price": 152.0,
        "gain_loss_pct": 0.0,
        "put_wall": 140.0,
        "wall_dist_pct": 7.89,
        "wall_status": "上方緩衝",
        "skew_val": 1.2,
        "skew_pct": 50.0,
        "skew_status": "平穩",
        "iv_val": 35.0,
        "iv_rank": 30.0,
        "iv_status": "Normal",
        "proximity_pct": 1.31,
        "radar_status": "偏離擴大",
        "system_status_flag": "TELEMETRY ACTIVE",
        "system_instruction_directive": "通過實時防線，維持紀律掛單。",
        "is_premarket": False,
        "iv_source": "LIVE_IV",
        "side": "BUY",
    }

    mock_embed = object()

    with (
        patch("database.orders.get_all_active_orders", return_value=mock_orders),
        patch(
            "services.calendar_service.calendar_service.get_high_impact_events",
            new=AsyncMock(return_value=[]),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_user_holdings", return_value=[]),
        patch("database.get_user_portfolio", return_value=[]),
        patch(
            "services.order_telemetry_service.resolve_holding_type_and_rows",
            return_value=("LEVERAGED", {}),
        ),
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(return_value=([mock_alignment_item], False)),
        ),
        patch(
            "cogs.trading.telemetry.create_telemetry_alignment_embeds",
            return_value=[mock_embed],
        ) as mock_embed_builder,
    ):
        from cogs.trading.telemetry import _dispatch_order_telemetry_alignment_alert

        await _dispatch_order_telemetry_alignment_alert(bot)

    mock_embed_builder.assert_called_once_with(
        [mock_alignment_item],
        truncated=False,
        include_apply_button_hint=False,
        scheduled_mode=True,
    )
    bot.queue_dm.assert_awaited_once_with(1, embed=mock_embed)


@pytest.mark.asyncio
async def test_telemetry_alignment_skips_when_memory_unsafe() -> None:
    from cogs.trading.telemetry import TelemetryMonitorCog

    bot = MagicMock()
    bot._is_leader_instance = True
    cog = TelemetryMonitorCog(bot)
    with (
        patch("market_time.is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=False),
        patch(
            "cogs.trading.telemetry._dispatch_order_telemetry_alignment_alert",
            new=AsyncMock(),
        ) as mock_dispatch,
    ):
        await cog.monitor_order_telemetry_alignment_task.coro(cog)
    mock_dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_telemetry_alignment_skips_sell_orders() -> None:
    bot = MagicMock()
    buy_order = {
        "id": 1,
        "user_id": 42,
        "symbol": "AAPL",
        "quantity": 10.0,
        "order_type": "LIMIT",
        "limit_price": 100.0,
        "side": "BUY",
    }
    sell_order = {
        "id": 2,
        "user_id": 42,
        "symbol": "AAPL",
        "quantity": 5.0,
        "order_type": "LIMIT",
        "limit_price": 105.0,
        "side": "SELL",
    }
    with (
        patch(
            "database.orders.get_all_active_orders",
            return_value=[buy_order, sell_order],
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_user_holdings", return_value=[]),
        patch("database.get_user_portfolio", return_value=[]),
        patch(
            "services.order_telemetry_service.collect_macro_event_dates",
            new=AsyncMock(return_value=set()),
        ),
        patch(
            "services.order_telemetry_service.resolve_holding_type_and_rows",
            return_value=("SPOT", {}),
        ),
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(return_value=([], False)),
        ) as mock_build,
    ):
        from cogs.trading.telemetry import (
            _dispatch_order_telemetry_alignment_alert,
        )

        await _dispatch_order_telemetry_alignment_alert(bot)
    mock_build.assert_awaited_once()
    assert mock_build.await_args is not None
    passed_orders = mock_build.await_args.kwargs["orders"]
    assert len(passed_orders) == 1
    assert passed_orders[0]["id"] == 1

    # When only SELL orders exist, build_telemetry_alignment_items is NOT called
    with (
        patch(
            "database.orders.get_all_active_orders",
            return_value=[sell_order],
        ),
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(return_value=([], False)),
        ) as mock_build_sell,
    ):
        await _dispatch_order_telemetry_alignment_alert(bot)
    mock_build_sell.assert_not_called()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_dispatches_covered_call_overlay_embed() -> (
    None
):
    """Phase C 回歸鎖定：evaluate_covered_call_overlay 產生的 instruction
    (is_covered_call_overlay=True) 必須經由專屬的 create_covered_call_overlay_embed
    推播，而非誤用 create_dynamic_rollover_embed (該函式的 is_hold 判斷會將
    sell_ratio==0 的本情境誤渲染為「安全續抱、無需任何手動操作」)。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "VOO",
        "metadata": "{}",
        "quantity": 500.0,
        "avg_cost": 470.0,
    }

    overlay_instruction = {
        "symbol": "VOO",
        "action": "HOLD",
        "sell_ratio": 0.0,
        "target_core": "VOO",
        "reason": "test reason",
        "suggested_strategy": "Covered Call (STO)",
        "scenario": "CORE_DEPLOYMENT",
        "is_manual_override_required": False,
        "cash_impact": "$350",
        "limit_price": 465.0,
        "strike": "$465.00C",
        "expiry": "2026-09-18",
        "direction": "STO",
        "is_covered_call_overlay": True,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_covered_call_overlay = AsyncMock(  # type: ignore
        return_value=[overlay_instruction]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore

    overlay_embed = object()
    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch(
            "cogs.trading.portfolio_monitor.create_covered_call_overlay_embed",
            return_value=overlay_embed,
        ) as mock_overlay_embed,
        patch(
            "cogs.trading.portfolio_monitor.create_dynamic_rollover_embed"
        ) as mock_rotation_embed,
    ):
        await cog.monitor_real_portfolio_task()

    cog.rollover_engine.evaluate_covered_call_overlay.assert_awaited_once()
    mock_overlay_embed.assert_called_once()
    mock_overlay_embed.assert_called_once_with(
        symbol="VOO",
        reason="test reason",
        strike="$465.00C",
        expiry="2026-09-18",
        cash_impact="$350",
        trigger_condition_text=None,
        is_manual_override_required=False,
    )
    mock_rotation_embed.assert_not_called()
    bot.queue_dm.assert_awaited_once_with(1, embed=overlay_embed)


def _mock_all_rollover_scenarios(cog: PortfolioMonitorCog) -> None:
    """所有測試共用：預設全部六大情境 + Covered Call Profit Lock 回傳空結果，
    測試僅需覆寫關心的特定情境 mock，避免真實引擎邏輯在測試環境意外執行
    (例如 evaluate_macro_top_escape_defense 的總經資料抓取)。"""
    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[]
    )
    cog.rollover_engine.evaluate_covered_call_overlay = AsyncMock(  # type: ignore
        return_value=[]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(return_value=[])  # type: ignore
    cog.rollover_engine.evaluate_macro_top_escape_defense = AsyncMock(  # type: ignore
        return_value=[]
    )
    cog.rollover_engine.evaluate_covered_call_profit_lock = AsyncMock(  # type: ignore
        return_value=[]
    )


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_options_ingestion_gate_off_skips_option_trades() -> (
    None
):
    """config.ENABLE_OPTIONS_ROLLOVER_INGESTION 為 False（預設值）時，
    不應呼叫 get_all_trade_positions，且進入動態轉倉引擎的 portfolio_assets
    不應包含任何 OPTIONS_CONTRACT 部位——僅現貨持倉應流入評估迴圈。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    mock_check_satellite = AsyncMock(return_value=[])
    cog.rollover_engine.check_satellite_rebalancing = mock_check_satellite  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    mock_get_trade_positions = MagicMock(
        return_value=[
            {
                "user_id": 1,
                "symbol": "AAPL",
                "quantity": 1.0,
                "opt_type": "call",
                "expiry": "2026-01-16",
                "strike": 150.0,
            }
        ]
    )

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("config.ENABLE_OPTIONS_ROLLOVER_INGESTION", False),
        patch("database.portfolio.get_all_trade_positions", mock_get_trade_positions),
    ):
        await cog.monitor_real_portfolio_task()

    mock_get_trade_positions.assert_not_called()
    mock_check_satellite.assert_awaited_once()
    await_args = mock_check_satellite.await_args
    assert await_args is not None
    portfolio_assets = await_args.args[1]
    assert all(a.get("instrument_type") != "OPTIONS_CONTRACT" for a in portfolio_assets)


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_options_ingestion_gate_on_splits_long_and_short_call_trades() -> (
    None
):
    """config.ENABLE_OPTIONS_ROLLOVER_INGESTION 為 True 時，多頭期權部位
    (quantity>0) 應併入 check_satellite_rebalancing 的 portfolio_assets，
    空頭 CALL 與 PUT 部位 (quantity<0, opt_type in ("call", "put")) 應併入
    evaluate_covered_call_profit_lock 的 short_positions。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    mock_check_satellite = AsyncMock(return_value=[])
    cog.rollover_engine.check_satellite_rebalancing = mock_check_satellite  # type: ignore
    mock_profit_lock = AsyncMock(return_value=[])
    cog.rollover_engine.evaluate_covered_call_profit_lock = mock_profit_lock  # type: ignore

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    long_call = {
        "user_id": 1,
        "symbol": "AAPL",
        "quantity": 1.0,
        "opt_type": "call",
        "expiry": "2026-01-16",
        "strike": 150.0,
        "entry_price": 5.0,
    }
    short_call = {
        "user_id": 1,
        "symbol": "VOO",
        "quantity": -1.0,
        "opt_type": "call",
        "expiry": "2026-02-20",
        "strike": 480.0,
        "entry_price": 2.5,
    }
    short_put = {
        "user_id": 1,
        "symbol": "TSLA",
        "quantity": -1.0,
        "opt_type": "put",
        "expiry": "2026-03-20",
        "strike": 200.0,
        "entry_price": 3.0,
    }

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("config.ENABLE_OPTIONS_ROLLOVER_INGESTION", True),
        patch(
            "database.portfolio.get_all_trade_positions",
            return_value=[long_call, short_call, short_put],
        ),
        patch(
            "market_analysis.portfolio.get_option_chain_mid_iv",
            new_callable=AsyncMock,
            return_value=(4.5, 0.35, 4.4, 4.6),
        ),
    ):
        await cog.monitor_real_portfolio_task()

    check_call_args = mock_check_satellite.await_args
    assert check_call_args is not None
    portfolio_assets = check_call_args.args[1]
    option_symbols = {
        a["symbol"]
        for a in portfolio_assets
        if a.get("instrument_type") == "OPTIONS_CONTRACT"
    }
    assert option_symbols == {"AAPL"}

    profit_lock_call = mock_profit_lock.await_args
    assert profit_lock_call is not None
    short_positions = profit_lock_call.args[1]
    assert len(short_positions) == 2
    assert {p["symbol"] for p in short_positions} == {"VOO", "TSLA"}


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_options_dry_run_suppresses_dm_but_logs_audit_trail() -> (
    None
):
    """config.OPTIONS_ROLLOVER_DRY_RUN 為 True（預設值）時，instrument_type
    =="OPTIONS" 的指令不應觸發 DM 推播，但 dedup key 與
    database.log_rollover_instruction 審計軌跡仍應正常寫入——期權轉倉是
    尚未經過生產流量驗證的新分支，dry-run 期間僅記錄不推播。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    options_instruction = {
        "symbol": "NVDA",
        "action": "LIQUIDATE",
        "sell_ratio": 1.0,
        "target_core": "VOO",
        "reason": "test reason",
        "scenario": "SATELLITE_REBALANCE",
        "instrument_type": "OPTIONS",
    }
    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[options_instruction]
    )

    log_mock = AsyncMock()
    save_kv_mock = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", save_kv_mock),
        patch("database.log_rollover_instruction", log_mock),
        patch("config.OPTIONS_ROLLOVER_DRY_RUN", True),
    ):
        await cog.monitor_real_portfolio_task()

    bot.queue_dm.assert_not_called()
    log_mock.assert_awaited_once()
    log_call = log_mock.await_args
    assert log_call is not None
    assert log_call.kwargs["symbol"] == "NVDA"
    assert log_call.kwargs["scenario"] == "SATELLITE_REBALANCE"
    assert log_call.kwargs["action"] == "LIQUIDATE"
    assert log_call.kwargs["delivery_status"] == "DRY_RUN"
    save_kv_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_options_dry_run_off_sends_dm_for_options() -> (
    None
):
    """config.OPTIONS_ROLLOVER_DRY_RUN 為 False 時，期權轉倉指令應正常推播
    DM——證明 dry-run 開關雙向都有效，而非「期權轉倉恆被跳過」的假陽性。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    options_instruction = {
        "symbol": "NVDA",
        "action": "LIQUIDATE",
        "sell_ratio": 1.0,
        "target_core": "VOO",
        "reason": "test reason",
        "scenario": "SATELLITE_REBALANCE",
        "instrument_type": "OPTIONS",
    }
    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[options_instruction]
    )

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch("config.OPTIONS_ROLLOVER_DRY_RUN", False),
    ):
        await cog.monitor_real_portfolio_task()

    bot.queue_dm.assert_awaited_once()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_macro_put_bypasses_options_dry_run_and_keys_by_tier() -> (
    None
):
    """逃頂保護性 Put 是 opt-in 的純告知，OPTIONS_ROLLOVER_DRY_RUN=True 時仍應
    推播；dedup key 納入 macro_tier，同日由 WATCH 升級至 CRITICAL 不會被
    WATCH 已寫入的 key 擋下。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    from cogs.trading.portfolio_monitor import ny_tz as _ny_tz
    from datetime import datetime as _datetime

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    cog.rollover_engine.evaluate_macro_top_escape_defense = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "SPY",
                "action": "BUY_PROTECTIVE_PUT",
                "sell_ratio": 0.0,
                "target_core": "SPY",
                "reason": "test reason",
                "suggested_strategy": "BUY 3 × SPY PUT",
                "scenario": "MACRO_TOP_ESCAPE_DEFENSE",
                "instrument_type": "OPTIONS",
                "macro_tier": "CRITICAL",
            }
        ]
    )

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }
    today_str = _datetime.now(_ny_tz).strftime("%Y%m%d")
    base_key = (
        f"rollover_alert_1_SPY_OPTIONS_MACRO_TOP_ESCAPE_DEFENSE_"
        f"BUY_PROTECTIVE_PUT_{today_str}"
    )
    watch_key = f"{base_key}_WATCH"
    save_kv_mock = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "database.get_kv_cache",
            side_effect=lambda key: 1 if key == watch_key else None,
        ),
        patch("database.save_kv_cache", save_kv_mock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch("config.OPTIONS_ROLLOVER_DRY_RUN", True),
    ):
        await cog.monitor_real_portfolio_task()

    bot.queue_dm.assert_awaited_once()
    saved_keys = [c.args[0] for c in save_kv_mock.await_args_list]
    assert f"{base_key}_CRITICAL" in saved_keys


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_advisory_does_not_shield_margin_defense() -> (
    None
):
    """多頭現貨一律走顧問路徑後，ADVISORY 告知卡不得讓保證金防禦跳過該標的
    （與 HOLD 卡同理：告知不能蓋掉強制平倉防禦）；實際減碼指令仍要排除。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    margin_mock = AsyncMock(return_value=[])
    cog.rollover_engine.evaluate_margin_defense = margin_mock  # type: ignore
    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "ADVISORY",
                "sell_ratio": 0.0,
                "target_core": "NVDA",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
            },
            {
                "symbol": "TSLA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
            },
        ]
    )

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
    ):
        await cog.monitor_real_portfolio_task()

    margin_call = margin_mock.await_args
    assert margin_call is not None
    flagged = margin_call.kwargs["already_flagged_symbols"]
    assert ("NVDA", "SPOT") not in flagged
    assert ("TSLA", "SPOT") in flagged


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_notif_key_routes_margin_defense_vs_default() -> (
    None
):
    """MARGIN_DEFENSE 情境的通知開關應查詢 "defense_margin_call"
    （帳戶生存等級警訊，獨立於例行轉倉靜音設定），一般再平衡情境查詢
    "defense_option_rollover"（完整對照見 test_rollover_channel_routing.py）。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
            }
        ]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "SPY",
                "action": "LIQUIDATE",
                "sell_ratio": 1.0,
                "target_core": "CASH",
                "reason": "test reason",
                "scenario": "MARGIN_DEFENSE",
            }
        ]
    )

    notif_mock = MagicMock(return_value=True)

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", notif_mock),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
    ):
        await cog.monitor_real_portfolio_task()

    call_args_list = [c.args for c in notif_mock.call_args_list]
    assert (1, "defense_margin_call") in call_args_list
    assert (1, "defense_option_rollover") in call_args_list


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_dedup_suppresses_second_dm_same_day() -> (
    None
):
    """同一使用者、標的、情境、動作，當日已發送過（database.get_kv_cache
    回傳真值）時，不應再次推播 DM，也不應重複寫入 dedup key 或審計軌跡——
    現行測試皆固定 mock get_kv_cache 回傳 None，從未驗證過 dedup 真的生效。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    from cogs.trading.portfolio_monitor import ny_tz as _ny_tz
    from datetime import datetime as _datetime

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
            }
        ]
    )

    today_str = _datetime.now(_ny_tz).strftime("%Y%m%d")
    expected_dedup_key = (
        f"rollover_alert_1_NVDA_SPOT_SATELLITE_REBALANCE_REDUCE_{today_str}"
    )

    save_kv_mock = AsyncMock()
    log_mock = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "database.get_kv_cache",
            side_effect=lambda key: 1 if key == expected_dedup_key else None,
        ),
        patch("database.save_kv_cache", save_kv_mock),
        patch("database.log_rollover_instruction", log_mock),
    ):
        await cog.monitor_real_portfolio_task()

    bot.queue_dm.assert_not_called()
    save_kv_mock.assert_not_called()
    log_mock.assert_not_called()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_kv_dedup_reads_off_event_loop() -> None:
    """轉倉警報與 Covered Call 解鎖的去重預查屬同步 SQLite 讀取，
    須離開 event loop 執行緒。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
            }
        ]
    )

    loop_thread = threading.get_ident()
    reads: list[tuple[str, int]] = []

    def _kv(key: str) -> None:
        reads.append((key, threading.get_ident()))
        return None

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", side_effect=_kv),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
    ):
        await cog.monitor_real_portfolio_task()

    for prefix in ("rollover_alert_1_NVDA_", "cc_unlock_1_NVDA_"):
        threads = [ident for key, ident in reads if key.startswith(prefix)]
        assert threads, f"未讀取 {prefix} 開頭的去重鍵: {reads}"
        assert loop_thread not in threads, f"{prefix} 仍在 event loop 執行緒讀取"


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_holdings_and_trades_read_off_event_loop() -> (
    None
):
    """全體現貨持倉與期權部位的讀取屬同步 SQLite 讀取，
    須離開 event loop 執行緒。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore[method-assign]
    _mock_all_rollover_scenarios(cog)

    loop_thread = threading.get_ident()
    reads: list[tuple[str, int]] = []

    def _holdings() -> list[dict[str, Any]]:
        reads.append(("holdings", threading.get_ident()))
        return []

    def _trades() -> list[dict[str, Any]]:
        reads.append(("trades", threading.get_ident()))
        return []

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("config.ENABLE_OPTIONS_ROLLOVER_INGESTION", True),
        patch("database.holdings.get_all_holdings", side_effect=_holdings),
        patch("database.portfolio.get_all_trade_positions", side_effect=_trades),
    ):
        await cog.monitor_real_portfolio_task()

    assert sorted(name for name, _ in reads) == ["holdings", "trades"]
    for name, ident in reads:
        assert ident != loop_thread, f"{name} 仍在 event loop 執行緒讀取"


@pytest.mark.asyncio
async def test_weekly_vtr_report_task_reads_watchlist_off_event_loop() -> None:
    """VTR 週報的全體觀察清單讀取屬同步 SQLite 讀取，
    須離開 event loop 執行緒。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    class _Friday(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            # 2026-11-27 為週五
            return cls(2026, 11, 27, 17, 5, tzinfo=tz)

    loop_thread = threading.get_ident()
    reads: list[int] = []

    def _watchlist() -> list[tuple[int, str, bool]]:
        reads.append(threading.get_ident())
        return [(1, "AAPL", True)]

    with (
        patch("datetime.datetime", _Friday),
        patch("database.get_all_watchlist", side_effect=_watchlist),
        patch("database.is_notification_enabled", return_value=False),
    ):
        await cog.weekly_vtr_report_task()

    assert len(reads) == 1, f"觀察清單應恰好讀取一次: {reads}"
    assert reads[0] != loop_thread, "觀察清單仍在 event loop 執行緒讀取"
    bot.queue_dm.assert_not_awaited()


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_covered_call_profit_lock_dedup_key_includes_strike_expiry() -> (
    None
):
    """同一標的但不同履約價/到期日的兩筆 Covered Call 權利金衰減停利指令，
    dedup key 必須各自獨立（納入 strike/expiry），不能讓其中一筆意外壓制
    另一筆——兩筆都應正常推播。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "AAPL",
        "metadata": "{}",
        "quantity": 200.0,
        "avg_cost": 140.0,
    }

    cog.rollover_engine.evaluate_covered_call_profit_lock = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "AAPL",
                "action": "LIQUIDATE",
                "sell_ratio": 1.0,
                "target_core": "AAPL",
                "reason": "test reason",
                "scenario": "COVERED_CALL_PROFIT_LOCK",
                "instrument_type": "OPTIONS",
                "is_covered_call_profit_lock": True,
                "entry_premium": 2.5,
                "current_premium": 0.4,
                "decay_pct": 0.84,
                "dte": 10,
                "strike": "$150.00C",
                "expiry": "2026-01-16",
            },
            {
                "symbol": "AAPL",
                "action": "LIQUIDATE",
                "sell_ratio": 1.0,
                "target_core": "AAPL",
                "reason": "test reason",
                "scenario": "COVERED_CALL_PROFIT_LOCK",
                "instrument_type": "OPTIONS",
                "is_covered_call_profit_lock": True,
                "entry_premium": 3.0,
                "current_premium": 0.5,
                "decay_pct": 0.83,
                "dte": 20,
                "strike": "$160.00C",
                "expiry": "2026-02-20",
            },
        ]
    )

    get_kv_mock = MagicMock(return_value=None)

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", get_kv_mock),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch(
            "cogs.trading.portfolio_monitor.create_covered_call_profit_lock_embed",
            return_value=object(),
        ),
        patch("config.OPTIONS_ROLLOVER_DRY_RUN", False),
    ):
        await cog.monitor_real_portfolio_task()

    dedup_keys = [c.args[0] for c in get_kv_mock.call_args_list]
    profit_lock_keys = [k for k in dedup_keys if "COVERED_CALL_PROFIT_LOCK" in k]
    assert len(profit_lock_keys) == 2
    assert len(set(profit_lock_keys)) == 2
    assert any("$150.00C" in k and "2026-01-16" in k for k in profit_lock_keys)
    assert any("$160.00C" in k and "2026-02-20" in k for k in profit_lock_keys)
    assert bot.queue_dm.await_count == 2


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_dispatches_covered_call_profit_lock_embed() -> (
    None
):
    """evaluate_covered_call_profit_lock 產生的指令
    (is_covered_call_profit_lock=True) 必須經由專屬的
    create_covered_call_profit_lock_embed 推播，而非誤用
    create_dynamic_rollover_embed。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "VOO",
        "metadata": "{}",
        "quantity": 500.0,
        "avg_cost": 470.0,
    }

    profit_lock_instruction = {
        "symbol": "VOO",
        "action": "LIQUIDATE",
        "sell_ratio": 1.0,
        "target_core": "VOO",
        "reason": "test reason",
        "scenario": "COVERED_CALL_PROFIT_LOCK",
        "instrument_type": "OPTIONS",
        "is_covered_call_profit_lock": True,
        "entry_premium": 2.50,
        "current_premium": 0.40,
        "decay_pct": 0.84,
        "dte": 10,
        "strike": "$465.00C",
        "expiry": "2026-01-16",
        "cash_impact": "$4,000",
    }
    cog.rollover_engine.evaluate_covered_call_profit_lock = AsyncMock(  # type: ignore
        return_value=[profit_lock_instruction]
    )

    profit_lock_embed = object()
    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch(
            "cogs.trading.portfolio_monitor.create_covered_call_profit_lock_embed",
            return_value=profit_lock_embed,
        ) as mock_profit_lock_embed,
        patch(
            "cogs.trading.portfolio_monitor.create_dynamic_rollover_embed"
        ) as mock_rotation_embed,
        patch("config.OPTIONS_ROLLOVER_DRY_RUN", False),
    ):
        await cog.monitor_real_portfolio_task()

    mock_profit_lock_embed.assert_called_once_with(
        symbol="VOO",
        reason="test reason",
        entry_premium=2.50,
        current_premium=0.40,
        decay_pct=0.84,
        btc_ratio=1.0,
        dte=10,
        strike="$465.00C",
        expiry="2026-01-16",
        cash_impact="$4,000",
    )
    mock_rotation_embed.assert_not_called()
    bot.queue_dm.assert_awaited_once_with(1, embed=profit_lock_embed)


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_invokes_macro_top_escape_defense() -> None:
    """Scenario 6 (宏觀逃頂前瞻防禦) 必須被實際掛進 monitor_real_portfolio_task
    的評估迴圈，且接收到的 already_flagged_symbols 應是 Scenario 3/4
    累積後的完整集合（在各情境中排最後一位，永遠享有最低優先權）。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[{"symbol": "NVDA", "action": "REDUCE"}]
    )
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(  # type: ignore
        return_value=[{"symbol": "AAPL", "action": "LIQUIDATE"}]
    )
    mock_macro_top_escape = AsyncMock(return_value=[])
    cog.rollover_engine.evaluate_macro_top_escape_defense = mock_macro_top_escape  # type: ignore

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
    ):
        await cog.monitor_real_portfolio_task()

    mock_macro_top_escape.assert_awaited_once()
    await_args = mock_macro_top_escape.await_args
    assert await_args is not None
    assert await_args.kwargs["already_flagged_symbols"] == {
        ("NVDA", "SPOT"),
        ("AAPL", "SPOT"),
    }


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_logs_rollover_instruction_with_correct_args() -> (
    None
):
    """database.log_rollover_instruction 必須以正確的
    user_id/symbol/scenario/action/sell_ratio/target_core/suggested_price/
    cash_impact 呼叫——釘死簽章，避免未來重構不小心漏改某個 kwarg。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
                "cash_impact": "$600",
            }
        ]
    )

    log_mock = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", log_mock),
    ):
        await cog.monitor_real_portfolio_task()

    log_mock.assert_awaited_once()
    log_await_args = log_mock.await_args
    assert log_await_args is not None
    call_kwargs = log_await_args.kwargs
    assert call_kwargs["user_id"] == 1
    assert call_kwargs["symbol"] == "NVDA"
    assert call_kwargs["scenario"] == "SATELLITE_REBALANCE"
    assert call_kwargs["action"] == "REDUCE"
    assert call_kwargs["sell_ratio"] == 0.3
    assert call_kwargs["target_core"] == "VOO"
    assert call_kwargs["suggested_price"] == "Market"
    assert call_kwargs["cash_impact"] == "$600"
    assert call_kwargs["delivery_status"] == "QUEUED"


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_logs_not_queued_when_notify_declines() -> (
    None
):
    """頻道通過派發預檢後才被關閉時 notify() 回傳 False，稽核列須記 NOT_QUEUED
    而非 QUEUED。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }

    cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
        return_value=[
            {
                "symbol": "NVDA",
                "action": "REDUCE",
                "sell_ratio": 0.3,
                "target_core": "VOO",
                "reason": "test reason",
                "scenario": "SATELLITE_REBALANCE",
                "cash_impact": "$600",
            }
        ]
    )

    log_mock = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.log_rollover_instruction", log_mock),
        patch(
            "cogs.trading.portfolio_monitor.notify",
            new_callable=AsyncMock,
            return_value=False,
        ),
    ):
        await cog.monitor_real_portfolio_task()

    log_mock.assert_awaited_once()
    log_await_args = log_mock.await_args
    assert log_await_args is not None
    assert log_await_args.kwargs["delivery_status"] == "NOT_QUEUED"


def _short_entry_instruction() -> dict:
    return {
        "symbol": "AAA",
        "action": "OPEN_SHORT",
        "sell_ratio": 0.0,
        "target_core": "AAA",
        "reason": "🐻 做空進場訊號",
        "suggested_strategy": "Long Put (輕度 OTM)",
        "structure_directive": "Long Put (輕度 OTM)",
        "scenario": "SHORT_ENTRY",
        "direction": "SHORT",
        "instrument_type": "SPOT",
        "limit_price": 100.0,
        "is_manual_override_required": False,
        "cash_impact": None,
        "entry_regime": None,
        "short_entry_plan": {
            "sub_mode": "區間內做空",
            "entry_price": 100.0,
            "stop_price": 105.5,
            "stop_price_structural": 104.5,
            "stop_price_exit_engine": 105.5,
            "target_price": 90.0,
            "reward_risk_ratio": 1.82,
            "risk_budget_usd": 500.0,
            "share_qty": 90,
            "notional_usd": 9000.0,
            "binding_constraint": "RISK_PCT",
            "vix_spot": 20.0,
            "vix_tier_name": "摩拳擦掌 (Ready)",
            "short_vix_multiplier": 1.0,
            "kelly_fraction": 0.01,
            "invalidation_note": None,
        },
    }


async def _run_short_entry_cycle(dry_run: bool) -> tuple[Any, ...]:
    import time as _time

    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    bot._latest_radar_data_cache = {"AAA": {"quote": {"c": 100.0}}}
    bot._latest_radar_cache_time = _time.time()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)
    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    cog.rollover_engine._find_best_short_target = AsyncMock(return_value="AAA")  # type: ignore
    cog.rollover_engine.evaluate_short_entry_opportunity = AsyncMock(  # type: ignore
        return_value=[_short_entry_instruction()]
    )

    short_embed = object()
    notif_keys: list[str] = []

    def _notif(uid: int, key: str) -> bool:
        notif_keys.append(key)
        return True

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[]),
        patch("database.get_user_ids_by_trading_strategy", return_value=[7]),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new_callable=AsyncMock,
            return_value=20.0,
        ),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", side_effect=_notif),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch(
            "database.log_rollover_instruction", new_callable=AsyncMock
        ) as mock_audit,
        patch(
            "cogs.trading.portfolio_monitor.create_short_entry_embed",
            return_value=short_embed,
        ) as mock_short_embed,
        patch(
            "cogs.trading.portfolio_monitor.create_dynamic_rollover_embed"
        ) as mock_rotation_embed,
        patch("cogs.trading.portfolio_monitor.config.SHORT_ENTRY_DRY_RUN", dry_run),
    ):
        await cog.monitor_real_portfolio_task()
    return (
        cog,
        bot,
        short_embed,
        notif_keys,
        mock_audit,
        mock_short_embed,
        mock_rotation_embed,
    )


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_short_entry_for_user_without_holdings() -> (
    None
):
    """做空／動態使用者即使沒有任何持倉也必須被評估；SHORT_ENTRY 指令走專屬
    embed (不得以 Buy Shares／BTO 渲染、不掛 RolloverActionView)，通知頻道為
    alpha_market_signals。"""
    (
        cog,
        bot,
        short_embed,
        notif_keys,
        mock_audit,
        mock_short_embed,
        mock_rotation_embed,
    ) = await _run_short_entry_cycle(dry_run=False)

    cog.rollover_engine._find_best_short_target.assert_awaited_once()
    target_call = cog.rollover_engine._find_best_short_target.await_args
    assert target_call is not None
    assert len(target_call.args) == 2 and not target_call.kwargs
    cog.rollover_engine.evaluate_short_entry_opportunity.assert_awaited_once()
    args = cog.rollover_engine.evaluate_short_entry_opportunity.await_args
    assert args is not None
    assert args.args[0] == 7
    assert args.args[2] == 20.0  # 嚴格抓取的 VIX
    mock_short_embed.assert_called_once()
    mock_rotation_embed.assert_not_called()
    assert "alpha_short_entry" in notif_keys
    assert not hasattr(short_embed, "_view")
    bot.queue_dm.assert_awaited_once_with(7, embed=short_embed)
    mock_audit.assert_awaited_once()
    assert mock_audit.await_args.kwargs["suggested_price"] == "$100.00 (限價放空)"


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_short_entry_dry_run_audits_without_dm() -> (
    None
):
    (
        _cog,
        bot,
        _embed,
        _keys,
        mock_audit,
        _short_embed,
        _rotation,
    ) = await _run_short_entry_cycle(dry_run=True)
    bot.queue_dm.assert_not_awaited()
    mock_audit.assert_awaited_once()


# ---------------------------------------------------------------------------
# 兩級體制避險 (REGIME_HEDGE) 接線
# ---------------------------------------------------------------------------


def _regime_hedge_instruction(tier: int) -> dict:
    mode = "TIER1_PSQ" if tier == 1 else "HEDGE"
    return {
        "symbol": "PORTFOLIO",
        "action": f"HEDGE_TIER{tier}",
        "sell_ratio": 0.0,
        "target_core": "PSQ" if tier == 1 else "SQQQ",
        "reason": "體制避險測試",
        "scenario": "REGIME_HEDGE",
        "instrument_type": "SPOT",
        "hedge_tier": tier,
        "is_preliminary": False,
        "market_regime": "NORMAL" if tier == 1 else "SHORT_GAMMA_CRITICAL",
        "hedge_plan": SimpleNamespace(
            tier=tier, mode=mode, liquidate_symbols=("NVDA",) if tier == 2 else ()
        ),
    }


async def _run_regime_hedge_cycle(
    *,
    hedge_instructions: list[dict],
    margin_instructions: list[dict] | None = None,
    tier1_dry_run: bool = True,
    with_short_entry: bool = False,
    hedge_side_effect: Exception | None = None,
    satellite_instructions: list[dict] | None = None,
    embed_mocks: dict[str, Any] | None = None,
) -> tuple[Any, AsyncMock, AsyncMock, Any]:
    """跑一輪 monitor_real_portfolio_task，回傳 (cog, notify mock, save_kv mock, 逃頂防禦 mock)。"""
    import time as _time

    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    bot._latest_radar_data_cache = {"AAA": {"quote": {"c": 100.0}}}
    bot._latest_radar_cache_time = _time.time()

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)
    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore
    _mock_all_rollover_scenarios(cog)
    cog.rollover_engine.evaluate_margin_defense = AsyncMock(  # type: ignore
        return_value=margin_instructions or []
    )
    cog.rollover_engine.evaluate_regime_hedge = AsyncMock(  # type: ignore
        return_value=hedge_instructions, side_effect=hedge_side_effect
    )
    if satellite_instructions is not None:
        cog.rollover_engine.check_satellite_rebalancing = AsyncMock(  # type: ignore
            return_value=satellite_instructions
        )
    if with_short_entry:
        cog.rollover_engine._find_best_short_target = AsyncMock(return_value="AAA")  # type: ignore
        cog.rollover_engine.evaluate_short_entry_opportunity = AsyncMock(  # type: ignore
            return_value=[]
        )

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 10.0,
        "avg_cost": 200.0,
    }
    notify_mock = AsyncMock(return_value=True)
    save_kv = AsyncMock()

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.holdings.get_all_holdings", return_value=[holding]),
        patch(
            "database.get_user_ids_by_trading_strategy",
            return_value=[1] if with_short_entry else [],
        ),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new_callable=AsyncMock,
            return_value=20.0,
        ),
        patch("database.watchlist.get_user_watchlist", return_value=[]),
        patch(
            "market_analysis.trading_orchestration.recommend_covered_calls",
            new_callable=AsyncMock,
            return_value={"recommendations": []},
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", save_kv),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch("cogs.trading.portfolio_monitor.notify", notify_mock),
        patch(
            "cogs.trading.portfolio_monitor.create_regime_hedge_embed",
            return_value=SimpleNamespace(),
        ) as regime_embed_mock,
        patch(
            "cogs.trading.portfolio_monitor.create_dynamic_rollover_embed",
            return_value=SimpleNamespace(),
        ) as rollover_embed_mock,
        patch(
            "cogs.trading.portfolio_monitor.config.REGIME_HEDGE_TIER1_DRY_RUN",
            tier1_dry_run,
        ),
    ):
        await cog.monitor_real_portfolio_task()
    if embed_mocks is not None:
        embed_mocks["regime"] = regime_embed_mock
        embed_mocks["rollover"] = rollover_embed_mock
    macro_mock: Any = cog.rollover_engine.evaluate_macro_top_escape_defense
    return cog, notify_mock, save_kv, macro_mock


@pytest.mark.asyncio
async def test_regime_hedge_skipped_when_margin_defense_active() -> None:
    """本輪有真實保證金赤字（MARGIN_DEFENSE 非 HOLD）時不評估兩級避險。"""
    margin_ins = [
        {
            "symbol": "SPY",
            "action": "LIQUIDATE",
            "sell_ratio": 1.0,
            "target_core": "CASH",
            "reason": "test",
            "scenario": "MARGIN_DEFENSE",
        }
    ]
    cog, _notify, _kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(2)],
        margin_instructions=margin_ins,
    )
    cog.rollover_engine.evaluate_margin_defense.assert_awaited_once()
    cog.rollover_engine.evaluate_regime_hedge.assert_not_awaited()


@pytest.mark.asyncio
async def test_regime_hedge_evaluated_when_margin_defense_is_hold_only() -> None:
    """MARGIN_DEFENSE 僅 HOLD（無真實動作）時仍須評估兩級避險，並帶入 already_flagged。"""
    margin_ins = [
        {
            "symbol": "SPY",
            "action": "HOLD",
            "sell_ratio": 0.0,
            "target_core": "CASH",
            "reason": "test",
            "scenario": "MARGIN_DEFENSE",
        }
    ]
    cog, _notify, _kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[], margin_instructions=margin_ins
    )
    cog.rollover_engine.evaluate_regime_hedge.assert_awaited_once()
    kwargs = cog.rollover_engine.evaluate_regime_hedge.await_args.kwargs
    assert "already_flagged_symbols" in kwargs


@pytest.mark.asyncio
async def test_regime_hedge_liquidate_symbols_flow_into_macro_top_escape_flagged() -> (
    None
):
    """第二級要清倉的標的須併入逃頂防禦的 already_flagged，避免同輪矛盾指令。"""
    _cog, _notify, _kv, macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(2)]
    )
    macro.assert_awaited_once()
    flagged = macro.await_args.kwargs["already_flagged_symbols"]
    assert ("NVDA", "SPOT") in flagged


@pytest.mark.asyncio
async def test_regime_hedge_tier1_dry_run_does_not_notify() -> None:
    """第一級＋預設旗標：不推播，但去重鍵仍寫入。"""
    _cog, notify_mock, save_kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(1)], tier1_dry_run=True
    )
    notify_mock.assert_not_awaited()
    keys = [c.args[0] for c in save_kv.await_args_list]
    assert any(
        k.startswith("rollover_alert_1_PORTFOLIO_SPOT_REGIME_HEDGE_HEDGE_TIER1_")
        and k.endswith("_T1_TIER1_PSQ_FINAL")
        for k in keys
    )


@pytest.mark.asyncio
async def test_regime_hedge_tier1_flag_off_notifies() -> None:
    """旗標關閉後第一級照常推播（確認乾跑閘門確實由旗標控制）。"""
    _cog, notify_mock, _kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(1)], tier1_dry_run=False
    )
    notify_mock.assert_awaited_once()
    assert notify_mock.await_args is not None
    assert notify_mock.await_args.args[2] == "defense_margin_call"


@pytest.mark.asyncio
async def test_regime_hedge_tier2_notifies_margin_call_channel() -> None:
    """第二級不受第一級乾跑旗標影響，推播到 defense_margin_call。"""
    embeds: dict[str, Any] = {}
    ins = _regime_hedge_instruction(2)
    _cog, notify_mock, save_kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[ins], tier1_dry_run=True, embed_mocks=embeds
    )
    notify_mock.assert_awaited_once()
    assert notify_mock.await_args is not None
    assert notify_mock.await_args.args[2] == "defense_margin_call"
    embeds["regime"].assert_called_once_with(
        ins["hedge_plan"],
        market_regime=ins["market_regime"],
        is_preliminary=False,
        reason=ins["reason"],
    )
    embeds["rollover"].assert_not_called()
    sent_embed = notify_mock.await_args.kwargs["embed"]
    assert sent_embed is embeds["regime"].return_value
    assert not hasattr(sent_embed, "_view")
    assert any("_T2_HEDGE_FINAL" in c.args[0] for c in save_kv.await_args_list)


@pytest.mark.asyncio
async def test_regime_hedge_tier2_suppresses_short_entry() -> None:
    """第二級進行中，SHORT_ENTRY 以 suppress_reason=REGIME_HEDGE 被抑制。"""
    cog, _notify, _kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(2)], with_short_entry=True
    )
    cog.rollover_engine.evaluate_short_entry_opportunity.assert_awaited_once()
    kwargs = cog.rollover_engine.evaluate_short_entry_opportunity.await_args.kwargs
    assert kwargs["suppress_reason"] == "REGIME_HEDGE"


@pytest.mark.asyncio
async def test_regime_hedge_tier1_does_not_suppress_short_entry() -> None:
    """第一級（局部對沖）不抑制 SHORT_ENTRY。"""
    cog, _notify, _kv, _macro = await _run_regime_hedge_cycle(
        hedge_instructions=[_regime_hedge_instruction(1)], with_short_entry=True
    )
    kwargs = cog.rollover_engine.evaluate_short_entry_opportunity.await_args.kwargs
    assert kwargs["suppress_reason"] is None


@pytest.mark.asyncio
async def test_regime_hedge_exception_does_not_break_other_scenarios() -> None:
    """evaluate_regime_hedge 拋例外：該輪視為無避險建議，其他情境照常處理且不拋出。"""
    sat_ins = [
        {
            "symbol": "NVDA",
            "action": "REDUCE",
            "sell_ratio": 0.3,
            "target_core": "VOO",
            "reason": "test reason",
            "scenario": "SATELLITE_REBALANCE",
        }
    ]
    _cog, notify_mock, _kv, macro = await _run_regime_hedge_cycle(
        hedge_instructions=[],
        hedge_side_effect=RuntimeError("boom"),
        satellite_instructions=sat_ins,
    )
    notify_mock.assert_awaited_once()
    macro.assert_awaited_once()
    assert macro.await_args.kwargs["already_flagged_symbols"] == {("NVDA", "SPOT")}
