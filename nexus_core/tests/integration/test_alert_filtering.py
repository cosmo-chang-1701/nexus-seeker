from typing import Any
import pytest
from unittest.mock import AsyncMock
from cogs.trading.scan import MarketScanCog


@pytest.mark.asyncio
async def test_alert_filtering_logic(mock_interaction: Any, db_conn: Any):  # type: ignore
    bot = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    bot.queue_dm = AsyncMock()
    cog = MarketScanCog(bot)

    user_id = 12345
    symbol_in_port = "AAPL"
    symbol_not_in_port = "TSLA"

    # 1. Setup portfolio and watchlist
    from database.portfolio import add_portfolio_record
    from database.watchlist import add_watchlist_symbol
    from database.user_settings import upsert_user_config

    # Add AAPL to portfolio
    add_portfolio_record(
        user_id, symbol_in_port, "call", 150, "2036-06-19", 5.0, 1, 150.0
    )
    # Add TSLA to watchlist only
    add_watchlist_symbol(user_id, symbol_not_in_port)

    # Case A: Mode = 1 (ALL)
    upsert_user_config(user_id, option_alert_mode=1)
    assert await cog._should_send_alert(user_id, symbol_in_port, 1) is True
    assert await cog._should_send_alert(user_id, symbol_not_in_port, 1) is True

    # Case B: Mode = 2 (PORTFOLIO_ONLY)
    upsert_user_config(user_id, option_alert_mode=2)
    assert await cog._should_send_alert(user_id, symbol_in_port, 2) is True
    assert await cog._should_send_alert(user_id, symbol_not_in_port, 2) is False

    # Case C: Mode = 0 (OFF)
    upsert_user_config(user_id, option_alert_mode=0)
    assert await cog._should_send_alert(user_id, symbol_in_port, 0) is False
    assert await cog._should_send_alert(user_id, symbol_not_in_port, 0) is False
