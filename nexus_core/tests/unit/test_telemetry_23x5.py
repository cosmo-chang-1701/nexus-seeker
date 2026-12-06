"""單元測試：cogs/trading/telemetry.py 的 23/5 時段分流、委託單效期過濾與交易歸屬日去重。"""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading.telemetry import (
    TelemetryMonitorCog,
    _dispatch_order_telemetry_alignment_alert,
    _is_order_active_in_session,
)


@pytest.mark.parametrize(
    ("validity", "session", "expected"),
    [
        ("DAY", "REGULAR", True),
        ("DAY", "PRE_MARKET", False),
        ("DAY", "AFTER_HOURS", False),
        ("DAY", "OVERNIGHT", False),
        (None, "PRE_MARKET", False),
        ("EXT_DAY", "REGULAR", True),
        ("EXT_DAY", "PRE_MARKET", True),
        ("EXT_DAY", "AFTER_HOURS", True),
        ("EXT_DAY", "OVERNIGHT", False),
        ("NIGHT", "REGULAR", True),
        ("NIGHT", "PRE_MARKET", False),
        ("NIGHT", "AFTER_HOURS", False),
        ("NIGHT", "OVERNIGHT", True),
        ("GTC_90", "REGULAR", True),
        ("GTC_90", "PRE_MARKET", True),
        ("GTC_90", "AFTER_HOURS", True),
        ("GTC_90", "OVERNIGHT", True),
        ("GTC_90", "MAINTENANCE", False),
        ("GTC_90", "CLOSED", False),
        ("DAY", "MAINTENANCE", False),
        ("DAY", "CLOSED", False),
    ],
)
def test_is_order_active_in_session_matrix(
    validity: str | None, session: str, expected: bool
) -> None:
    order: dict[str, Any] = {"validity": validity} if validity is not None else {}
    assert _is_order_active_in_session(order, session) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_rth", "equity_session", "should_dispatch", "expected_session"),
    [
        (True, "REGULAR", True, "REGULAR"),
        (False, "PRE_MARKET", True, "PRE_MARKET"),
        (False, "AFTER_HOURS", True, "AFTER_HOURS"),
        (False, "OVERNIGHT", True, "OVERNIGHT"),
        (False, "MAINTENANCE", False, None),
        (False, "CLOSED", False, None),
    ],
)
async def test_monitor_order_telemetry_alignment_task_23x5_routing(
    is_rth: bool,
    equity_session: str,
    should_dispatch: bool,
    expected_session: str | None,
) -> None:
    bot = MagicMock()
    bot._is_leader_instance = True
    with patch("discord.ext.tasks.Loop.start"):
        cog = TelemetryMonitorCog(bot)

    with (
        patch("cogs.trading.telemetry.market_time.is_market_open", return_value=is_rth),
        patch(
            "cogs.trading.telemetry.market_time.get_equity_session",
            return_value=equity_session,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "cogs.trading.telemetry._dispatch_order_telemetry_alignment_alert",
            new=AsyncMock(),
        ) as mock_dispatch,
    ):
        await cog.monitor_order_telemetry_alignment_task.coro(cog)

    if should_dispatch:
        mock_dispatch.assert_awaited_once_with(bot, session=expected_session)
    else:
        mock_dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_filters_by_session_validity_and_uses_23x5_session_date() -> (
    None
):
    bot = MagicMock()
    orders = [
        {
            "id": 1,
            "user_id": 7,
            "symbol": "AAPL",
            "quantity": 10.0,
            "order_type": "LIMIT",
            "limit_price": 150.0,
            "side": "BUY",
            "validity": "DAY",
        },
        {
            "id": 2,
            "user_id": 7,
            "symbol": "MSFT",
            "quantity": 5.0,
            "order_type": "LIMIT",
            "limit_price": 400.0,
            "side": "BUY",
            "validity": "EXT_DAY",
        },
        {
            "id": 3,
            "user_id": 7,
            "symbol": "NVDA",
            "quantity": 4.0,
            "order_type": "LIMIT",
            "limit_price": 120.0,
            "side": "BUY",
            "validity": "NIGHT",
        },
        {
            "id": 4,
            "user_id": 7,
            "symbol": "SPY",
            "quantity": 2.0,
            "order_type": "LIMIT",
            "limit_price": 550.0,
            "side": "BUY",
            "validity": "GTC_90",
        },
    ]

    sample_items = [
        {
            "order_id": 3,
            "symbol": "NVDA",
            "suggested_price": 118.0,
            "current_price": 120.0,
            "suggested_qty": 4,
            "original_qty": 4,
            "alignment_available": True,
            "suggestion_changed": True,
        }
    ]
    mock_embed = object()

    with (
        patch("database.orders.get_all_active_orders", return_value=orders),
        patch(
            "services.order_telemetry_service.collect_macro_event_dates",
            new=AsyncMock(return_value=set()),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_user_holdings", return_value=[]),
        patch("database.get_user_portfolio", return_value=[]),
        patch(
            "services.order_telemetry_service.resolve_holding_type_and_rows",
            return_value=("SPOT", {}),
        ),
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(return_value=(sample_items, False)),
        ) as mock_build,
        patch(
            "cogs.trading.telemetry.create_telemetry_alignment_embeds",
            return_value=[mock_embed],
        ),
        patch(
            "cogs.trading.telemetry.market_time.get_23x5_session_date",
            return_value=date(2026, 12, 7),
        ),
        patch(
            "cogs.trading.telemetry.notify_many",
            new=AsyncMock(return_value=True),
        ) as mock_notify_many,
    ):
        await _dispatch_order_telemetry_alignment_alert(bot, session="OVERNIGHT")

    mock_build.assert_awaited_once()
    assert mock_build.await_args is not None
    build_kwargs = mock_build.await_args.kwargs
    assert build_kwargs["include_extended"] is True
    assert [o["id"] for o in build_kwargs["orders"]] == [3, 4]
    mock_notify_many.assert_awaited_once()
    assert mock_notify_many.await_args is not None
    assert mock_notify_many.await_args.kwargs["dedup_key"].startswith(
        "telemetry_align_7_20261207_"
    )


@pytest.mark.asyncio
async def test_dispatch_skips_when_no_orders_match_extended_session_validity() -> None:
    bot = MagicMock()
    day_only_order = [
        {
            "id": 10,
            "user_id": 7,
            "symbol": "AAPL",
            "quantity": 10.0,
            "order_type": "LIMIT",
            "limit_price": 150.0,
            "side": "BUY",
            "validity": "DAY",
        }
    ]

    with (
        patch("database.orders.get_all_active_orders", return_value=day_only_order),
        patch(
            "services.order_telemetry_service.collect_macro_event_dates",
            new=AsyncMock(return_value=set()),
        ),
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(),
        ) as mock_build,
    ):
        await _dispatch_order_telemetry_alignment_alert(bot, session="AFTER_HOURS")

    mock_build.assert_not_awaited()
