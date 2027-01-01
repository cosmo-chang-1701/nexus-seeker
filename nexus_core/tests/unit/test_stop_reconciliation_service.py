"""停損單股數核對服務與 Holdings 清單置頂。"""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.terminal.holdings import attach_stop_reconciliation, list_holdings_impl
from cogs.unified_terminal.portfolio_view import PortfolioHubView
from database.holdings import HoldingSlotRow
from market_analysis.push_engine.gap_stop import StopAuditKind
from services.stop_reconciliation_service import (
    StopAnomaly,
    StopReconciliation,
    format_stop_reconciliation,
    load_stop_reconciliation,
)

S = "services.stop_reconciliation_service"
NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)


class Data:
    def __init__(self) -> None:
        self.held: dict[str, Optional[float]] = {}
        self.orders: list[dict[str, Any]] = []
        self.portfolio: list[tuple[Any, ...]] = []
        self.slots: list[HoldingSlotRow] = []


@pytest.fixture
def data() -> Generator[Data, None, None]:
    d = Data()
    with (
        patch(f"{S}.get_holding_quantities_strict", side_effect=lambda u: d.held),
        patch(f"{S}.get_user_active_orders", side_effect=lambda u: d.orders),
        patch(f"{S}.get_user_portfolio", side_effect=lambda u: d.portfolio),
        patch(f"{S}.get_holding_slot_rows_strict", side_effect=lambda u: d.slots),
    ):
        yield d


def order(symbol: str = "NVDA", qty: float = 60.0, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": symbol,
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "stop_price": 90.0,
        "quantity": qty,
        "created_at": "2026-12-01 00:00:00",
    }
    row.update(extra)
    return row


async def kinds(data: Data) -> list[tuple[str, StopAuditKind]]:
    result = await load_stop_reconciliation(1, now=NOW)
    assert result.ok
    return [(a.symbol, a.kind) for a in result.anomalies]


@pytest.mark.parametrize(
    ("held", "quantities", "kind"),
    [
        (60.0, [60.0], None),
        (60.0, [100.0], StopAuditKind.OVER_QUANTITY),
        (60.0, [40.0], StopAuditKind.UNDER_QUANTITY),
        (60.0, [], StopAuditKind.MISSING),
        (60.0, [30.0, 30.0], StopAuditKind.MULTIPLE_ORDERS),
        (None, [100.0], StopAuditKind.ORPHAN),
    ],
)
async def test_anomaly_kinds(
    data: Data,
    held: Optional[float],
    quantities: list[float],
    kind: Optional[StopAuditKind],
) -> None:
    data.held = {} if held is None else {"NVDA": held}
    data.orders = [order(qty=q) for q in quantities]
    assert await kinds(data) == ([] if kind is None else [("NVDA", kind)])


@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "BOXX"])
async def test_excluded_symbols_on_both_sides(data: Data, symbol: str) -> None:
    data.held = {symbol: 60.0}
    assert await kinds(data) == []
    data.held, data.orders = {}, [order(symbol)]
    assert await kinds(data) == []


async def test_covered_call_reduces_required(data: Data) -> None:
    data.held = {"NVDA": 200.0}
    data.portfolio = [(1, "NVDA", "call", 120.0, "2027-01-15", 1.0, -1, 1.0, 0, 0)]
    data.orders = [order(qty=100.0)]
    assert await kinds(data) == []
    data.orders = [order(qty=200.0)]
    result = await load_stop_reconciliation(1, now=NOW)
    assert result.anomalies[0].kind is StopAuditKind.OVER_QUANTITY
    text = format_stop_reconciliation(result)
    assert text is not None and "已扣除備兌 100 股" in text


async def test_order_read_failure_differs_from_no_order(data: Data) -> None:
    data.held = {"NVDA": 60.0}
    none_result = await load_stop_reconciliation(1, now=NOW)
    assert none_result.ok and none_result.anomalies
    with patch(f"{S}.get_user_active_orders", side_effect=RuntimeError("db")):
        failed = await load_stop_reconciliation(1, now=NOW)
    assert failed == StopReconciliation(False, ())
    assert format_stop_reconciliation(failed) == "⚠️ 停損單核對失敗，請手動確認"


async def test_holdings_read_failure_never_reports_orphan(data: Data) -> None:
    data.orders = [order()]
    with patch(f"{S}.get_holding_quantities_strict", side_effect=RuntimeError("db")):
        assert await load_stop_reconciliation(1, now=NOW) == StopReconciliation(
            False, ()
        )


async def test_unknown_contracts_mark_unconfirmed_but_keep_orphan(data: Data) -> None:
    data.held = {"NVDA": 60.0}
    data.orders = [order("AMD")]
    with patch(f"{S}.get_user_portfolio", side_effect=RuntimeError("db")):
        result = await load_stop_reconciliation(1, now=NOW)
    assert not result.ok
    assert [a.kind for a in result.anomalies] == [StopAuditKind.ORPHAN]


async def test_text_orders_p0_before_long_term_missing(data: Data) -> None:
    data.held = {"AAPL": 10.0, "NVDA": 60.0}
    data.orders = [order(qty=100.0)]
    data.slots = [HoldingSlotRow("AAPL", 10.0, True)]
    text = format_stop_reconciliation(await load_stop_reconciliation(1, now=NOW))
    assert text is not None
    assert text.startswith(
        "[P0] NVDA｜超掛：持倉 60 股／應掛 60 股／委託 100 股（差 +40）"
    )
    assert "\n[P2] AAPL｜漏掛" in text


def test_format_overflow_lists_remaining_symbols() -> None:
    anomalies = tuple(
        StopAnomaly(f"S{i:02d}", StopAuditKind.MISSING, 10.0, 10.0, 0.0, False)
        for i in range(40)
    )
    text = format_stop_reconciliation(StopReconciliation(True, anomalies))
    assert text is not None and len(text) <= 1000
    assert "另有" in text and "S39" in text
    assert format_stop_reconciliation(StopReconciliation(True, ())) is None


async def test_holdings_list_puts_anomaly_first(
    data: Data, mock_interaction: Any
) -> None:
    data.orders = [order()]
    with patch("services.asset_manager.AssetManager.get_assets", return_value=[]):
        await list_holdings_impl(mock_interaction)
    embed = mock_interaction.followup.send.call_args.kwargs["embed"]
    assert "停損單核對" in embed.fields[0].name
    assert "殘留單" in embed.fields[0].value


@pytest.mark.parametrize("entry", ["list_holdings", "btn_holdings"])
async def test_both_entries_put_anomaly_before_holdings(
    data: Data, mock_interaction: Any, entry: str
) -> None:
    data.held = {"NVDA": 60.0}
    data.orders = [order(qty=100.0)]
    asset = MagicMock(id=1, symbol="NVDA", metadata={"quantity": 60, "avg_cost": 90})
    context = MagicMock(capital=100000)
    with (
        patch("services.asset_manager.AssetManager.get_assets", return_value=[asset]),
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": 100.0}),
        ),
        patch("cogs.terminal.holdings.get_full_user_context", return_value=context),
        patch("database.get_full_user_context", return_value=context),
    ):
        if entry == "list_holdings":
            await list_holdings_impl(mock_interaction)
            embed = mock_interaction.followup.send.call_args.kwargs["embed"]
        else:
            view = PortfolioHubView(user_id=1, bot=MagicMock())
            await view.btn_holdings.callback(mock_interaction)
            call = mock_interaction.edit_original_response.call_args
            embed = call.kwargs["embed"]
    assert len(embed.fields) > 1
    assert "停損單核對" in embed.fields[0].name
    assert "[P0] NVDA｜超掛" in embed.fields[0].value


async def test_no_anomaly_adds_no_field(data: Data) -> None:
    import discord

    embed = discord.Embed(title="x")
    embed.add_field(name="持倉", value="v")
    await attach_stop_reconciliation(embed, 1)
    assert len(embed.fields) == 1
    with patch(
        "cogs.terminal.holdings.load_stop_reconciliation",
        new=AsyncMock(return_value=StopReconciliation(False, ())),
    ):
        await attach_stop_reconciliation(embed, 1)
    assert "核對失敗" in (embed.fields[0].value or "")
    assert embed.fields[1].name == "持倉"
