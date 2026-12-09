"""
tests/unit/test_cc_sell_call_daily_dedup.py

「賣出備兌買權」建議每位使用者/標的/日最多一次：cc_unlock 與 Covered Call
Overlay 兩條路徑共用 cc_unlock_{uid}_{SYM}_{YYYYMMDD} (ET) 去重鍵。
"""

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import market_time
from cogs.trading.portfolio_monitor import PortfolioMonitorCog

_OVERLAY: dict[str, Any] = {
    "symbol": "VOO",
    "action": "HOLD",
    "sell_ratio": 0.0,
    "target_core": "VOO",
    "reason": "test reason",
    "scenario": "CORE_DEPLOYMENT",
    "strike": "$465.00C",
    "expiry": "2026-09-18",
    "is_covered_call_overlay": True,
}


def _cc_key() -> str:
    return f"cc_unlock_1_VOO_{datetime.now(market_time.ny_tz).strftime('%Y%m%d')}"


async def _run_cycle(
    *,
    recommendations: list[dict[str, Any]],
    channel_enabled: bool = True,
) -> tuple[Any, dict[str, Any], Any, Any]:
    """執行一輪持倉審計，回傳 (bot, kv 儲存, unlock embed, overlay embed)。"""
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)

    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore[method-assign]
    engine: Any = cog.rollover_engine
    engine.check_satellite_rebalancing = AsyncMock(return_value=[])
    engine.evaluate_covered_call_overlay = AsyncMock(return_value=[dict(_OVERLAY)])
    engine.evaluate_margin_defense = AsyncMock(return_value=[])
    engine.evaluate_regime_hedge = AsyncMock(return_value=[])
    engine.evaluate_macro_top_escape_defense = AsyncMock(return_value=[])
    engine.evaluate_covered_call_profit_lock = AsyncMock(return_value=[])

    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "VOO",
        "metadata": "{}",
        "quantity": 500.0,
        "avg_cost": 470.0,
    }
    store: dict[str, Any] = {}

    async def _save(key: str, value: Any) -> None:
        store[key] = value

    unlock_embed = discord.Embed(title="unlock")
    overlay_embed = discord.Embed(title="overlay")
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
            return_value={"recommendations": recommendations},
        ),
        patch("database.is_notification_enabled", return_value=channel_enabled),
        patch("database.get_kv_cache", side_effect=store.get),
        patch("database.save_kv_cache", side_effect=_save),
        patch("database.log_rollover_instruction", new_callable=AsyncMock),
        patch(
            "cogs.embed_builder.create_covered_call_unlock_embed",
            return_value=unlock_embed,
        ),
        patch(
            "cogs.trading.portfolio_monitor.create_covered_call_overlay_embed",
            return_value=overlay_embed,
        ),
    ):
        await cog.monitor_real_portfolio_task()

    return bot, store, unlock_embed, overlay_embed


@pytest.mark.asyncio
async def test_overlay_skipped_after_cc_unlock_same_day() -> None:
    bot, store, unlock_embed, _ = await _run_cycle(recommendations=[{"strike": 465.0}])

    assert _cc_key() in store
    bot.queue_dm.assert_awaited_once_with(1, embed=unlock_embed)


@pytest.mark.asyncio
async def test_queued_overlay_writes_cc_unlock_key() -> None:
    bot, store, _, overlay_embed = await _run_cycle(recommendations=[])

    bot.queue_dm.assert_awaited_once_with(1, embed=overlay_embed)
    assert store[_cc_key()] == 1


@pytest.mark.asyncio
async def test_channel_off_does_not_write_cc_unlock_key() -> None:
    bot, store, _, _ = await _run_cycle(recommendations=[], channel_enabled=False)

    bot.queue_dm.assert_not_awaited()
    assert _cc_key() not in store


@pytest.mark.asyncio
async def test_not_queued_overlay_does_not_write_cc_unlock_key() -> None:
    with patch(
        "cogs.trading.portfolio_monitor.notify",
        new_callable=AsyncMock,
        return_value=False,
    ) as mock_notify:
        _, store, _, _ = await _run_cycle(recommendations=[])

    mock_notify.assert_awaited_once()
    assert _cc_key() not in store
