"""建倉日與單日主動額度以美股交易日（ET）歸屬。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from cogs.terminal.holdings import add_holding_impl
from database import push_engine_state as push_state
from database.holdings import get_user_holdings
from market_time import ny_tz

TPE = timezone(timedelta(hours=8))
MODE = push_state.MODE_DRY_RUN


async def _register(
    interaction: Any, symbol: str, instant: datetime, acquired_at: Optional[str] = None
) -> str:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: Optional[tzinfo] = None) -> "_Frozen":
            # 未指定時區時模擬台灣時間的主機
            local = instant.astimezone(tz or TPE)
            if tz is None:
                local = local.replace(tzinfo=None)
            return cls.fromisoformat(local.isoformat())

    with (
        patch("cogs.terminal.holdings.datetime", _Frozen),
        patch(
            "services.market_data_service.validate_symbol",
            new=AsyncMock(return_value=True),
        ),
        patch("market_analysis.portfolio.refresh_portfolio_greeks", new=AsyncMock()),
    ):
        await add_holding_impl(interaction, symbol, 1.0, 100.0, acquired_at=acquired_at)
    rows = get_user_holdings(interaction.user.id)
    return str(next(r for r in rows if r["symbol"] == symbol)["acquired_at"])


@pytest.mark.parametrize(
    ("before", "after", "et_day", "next_day"),
    [
        (
            datetime(2026, 12, 23, 23, 50, tzinfo=TPE),
            datetime(2026, 12, 24, 0, 10, tzinfo=TPE),
            "2026-12-23",
            "2026-12-24",
        ),
        (
            datetime(2026, 7, 15, 23, 50, tzinfo=TPE),
            datetime(2026, 7, 16, 0, 10, tzinfo=TPE),
            "2026-07-15",
            "2026-07-16",
        ),
    ],
)
async def test_taipei_midnight_stays_on_one_et_day(
    mock_interaction: Any,
    db_conn: Any,
    before: datetime,
    after: datetime,
    et_day: str,
    next_day: str,
) -> None:
    for symbol, instant in (("AAPL", before), ("MSFT", after)):
        day = await _register(mock_interaction, symbol, instant)
        assert day == et_day
        # 額度鍵為 tick 的 ET 日期
        assert day == instant.astimezone(ny_tz).date().isoformat()
        assert await push_state.claim_active_trade(1, MODE, day, 3)
    assert push_state.get_daily_state(1, MODE, et_day).active_trades_today == 2
    assert push_state.get_daily_state(1, MODE, next_day).active_trades_today == 0


async def test_weekend_keeps_et_calendar_day_and_user_input(
    mock_interaction: Any, db_conn: Any
) -> None:
    saturday = datetime(2026, 12, 27, 1, 0, tzinfo=TPE)
    assert await _register(mock_interaction, "NVDA", saturday) == "2026-12-26"
    typed = await _register(mock_interaction, "AMD", saturday, "2024-03-15")
    assert typed == "2024-03-15"
