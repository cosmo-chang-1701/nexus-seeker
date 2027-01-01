"""單元測試：長期持有標記的指令、清單 embed 與多選面板。"""

from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest

from cogs.embed_builder import create_holdings_embed
from cogs.terminal import TerminalCog
from cogs.terminal.holdings import load_buy_and_hold_candidates, load_stock_slot_count
from cogs.unified_terminal.buy_and_hold_view import (
    BuyAndHoldSelectView,
    open_buy_and_hold_panel,
)
from cogs.unified_terminal.portfolio_view import PortfolioHubView
from database.holdings import get_holding_slot_rows_strict, set_buy_and_hold_flags
from market_analysis.push_engine.position_tiers import MAX_STOCK_SLOTS
from market_analysis.portfolio import refresh_portfolio_greeks

_USER = 916001


@pytest.fixture(autouse=True)
def clean_assets(db_conn: Any) -> Any:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id = ?", (_USER,))
        db_conn.commit()

    _clean()
    yield
    _clean()


@pytest.fixture
def interaction() -> Any:
    mock = MagicMock()
    mock.user.id = _USER
    mock.response.defer = AsyncMock()
    mock.response.send_message = AsyncMock()
    mock.response.edit_message = AsyncMock()
    mock.followup.send = AsyncMock()
    mock.edit_original_response = AsyncMock()
    return mock


def _insert(db_conn: Any, symbol: str, metadata: str = '{"quantity": 5}') -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'HOLDING', ?)",
        (_USER, symbol, metadata),
    )
    db_conn.commit()


def _marked() -> dict[str, bool]:
    return {r.symbol: r.buy_and_hold for r in get_holding_slot_rows_strict(_USER)}


async def _add(interaction: Any, quantity: float = 10, **kwargs: Any) -> str:
    cog = TerminalCog(MagicMock())
    await cog.add_holding.callback(  # type: ignore
        cog,  # type: ignore
        interaction,
        symbol="NVDA",
        quantity=quantity,
        avg_cost=100.0,
        **kwargs,
    )
    return str(interaction.followup.send.call_args.kwargs["embed"].description)


async def _edit(interaction: Any, **kwargs: Any) -> str:
    cog = TerminalCog(MagicMock())
    await cog.edit_holding.callback(  # type: ignore
        cog,  # type: ignore
        interaction,
        symbol="NVDA",
        **kwargs,
    )
    return str(interaction.followup.send.call_args.kwargs["embed"].description)


def test_command_option_is_last() -> None:
    for command in (TerminalCog.add_holding, TerminalCog.edit_holding):
        parameters = command.parameters
        assert parameters[-1].name == "buy_and_hold"
        assert f"{MAX_STOCK_SLOTS} 檔上限" in parameters[-1].description
        assert len(parameters) <= 25


@pytest.mark.asyncio
async def test_add_and_edit_persist_marker_across_greeks_refresh(
    interaction: Any, mock_market_data: Any
) -> None:
    assert "已標記" in await _add(interaction, buy_and_hold=True)
    await refresh_portfolio_greeks(_USER)
    assert _marked() == {"NVDA": True}

    # 未指定則維持原狀
    await _add(interaction, quantity=12)
    await _edit(interaction, avg_cost=90.0)
    assert _marked() == {"NVDA": True}

    assert "已取消" in await _edit(interaction, buy_and_hold=False)
    assert _marked() == {"NVDA": False}
    await _edit(interaction, buy_and_hold=True)
    await refresh_portfolio_greeks(_USER)
    assert _marked() == {"NVDA": True}


@pytest.mark.asyncio
async def test_zero_quantity_clears_marker_and_readd_counts(
    interaction: Any, mock_market_data: Any
) -> None:
    await _add(interaction, buy_and_hold=True)
    assert "已清除" in await _edit(interaction, quantity=0.0, buy_and_hold=True)
    assert _marked() == {"NVDA": False}

    # 已出清的列即使殘留標記，重新登錄也會清除
    await set_buy_and_hold_flags(_USER, {"NVDA": True})
    assert "重新建倉" in await _add(interaction)
    assert _marked() == {"NVDA": False}
    assert await load_stock_slot_count(_USER) == 1


@pytest.mark.asyncio
async def test_marker_only_edit_on_closed_row_stays_unmarked(
    interaction: Any, db_conn: Any, mock_market_data: Any
) -> None:
    _insert(db_conn, "NVDA", '{"quantity": 0}')
    await _edit(interaction, buy_and_hold=True)
    assert _marked() == {"NVDA": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [{"return_value": 0}, {"side_effect": OSError}])
async def test_marker_write_failure_is_reported(
    interaction: Any, mock_market_data: Any, failure: dict[str, Any]
) -> None:
    with patch(
        "cogs.terminal.holdings.set_buy_and_hold_flags",
        new_callable=AsyncMock,
        **failure,
    ):
        assert "寫入失敗" in await _add(interaction, buy_and_hold=True)
        title = interaction.followup.send.call_args.kwargs["embed"].title
        assert "部分成功" in title


def _summary(rows: list[dict[str, Any]], slot_count: Optional[int]) -> str:
    embed = create_holdings_embed(rows, 100000.0, slot_count)
    assert all(len(str(f.value)) <= 1024 for f in embed.fields)
    return "".join(str(f.value) for f in embed.fields)


def _row(symbol: str, marked: bool = False, quantity: float = 1) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quantity": quantity,
        "avg_cost": 10.0,
        "current_price": 10.0,
        "buy_and_hold": marked,
    }


@pytest.mark.asyncio
async def test_embed_slot_count_with_marked_excluded_short_and_missing(
    db_conn: Any,
) -> None:
    _insert(db_conn, "AAA")
    _insert(db_conn, "SHORTY", '{"quantity": -5}')
    _insert(db_conn, "NOQTY", "{}")
    _insert(db_conn, "SPY")
    _insert(db_conn, "HELD")
    await set_buy_and_hold_flags(_USER, {"HELD": True})

    count = await load_stock_slot_count(_USER)
    assert count == 3
    text = _summary([_row("AAA"), _row("HELD", True)], count)
    assert "3/8" in text
    assert "已滿" not in text
    assert "長期持有" in text and "HELD" in text


def test_embed_full_unknown_and_long_marked_list() -> None:
    assert "(已滿,暫停新開個股)" in _summary([_row("AAA")], MAX_STOCK_SLOTS)
    assert "未知" in _summary([_row("AAA")], None)
    text = _summary([_row(f"SY{i:03d}", True) for i in range(200)], 0)
    assert "200" in text and "…另" in text


@pytest.mark.asyncio
async def test_slot_count_read_failure_is_unknown() -> None:
    with patch(
        "cogs.terminal.holdings.get_holding_slot_rows_strict", side_effect=OSError
    ):
        assert await load_stock_slot_count(_USER) is None


def _select(view: BuyAndHoldSelectView) -> Any:
    return next(c for c in view.children if isinstance(c, discord.ui.Select))


@pytest.mark.asyncio
async def test_paging_submit_only_changes_current_page(
    interaction: Any, db_conn: Any
) -> None:
    symbols = [f"S{i:02d}" for i in range(30)]
    for symbol in symbols:
        _insert(db_conn, symbol)
    _insert(db_conn, "SPY")
    _insert(db_conn, "GONE", '{"quantity": 0}')
    await set_buy_and_hold_flags(_USER, {"S00": True})

    candidates = await load_buy_and_hold_candidates(_USER)
    assert [s for s, _ in candidates] == symbols
    view = BuyAndHoldSelectView(_USER, candidates)
    select = _select(view)
    assert len(select.options) == 25 and select.min_values == 0
    assert [o.value for o in select.options if o.default] == ["S00"]

    next_button = [c for c in view.children if isinstance(c, discord.ui.Button)][1]
    await next_button.callback(interaction)
    select = _select(view)
    assert [o.value for o in select.options] == symbols[25:]
    with patch.object(
        discord.ui.Select, "values", new_callable=PropertyMock, return_value=["S27"]
    ):
        await select.callback(interaction)

    assert {s for s, m in _marked().items() if m} == {"S00", "S27"}
    assert view.page == 1
    assert len([c for c in view.children if c.row == 1]) <= 5


@pytest.mark.asyncio
async def test_submit_write_failure_is_reported(interaction: Any, db_conn: Any) -> None:
    _insert(db_conn, "NVDA")
    view = BuyAndHoldSelectView(_USER, [("NVDA", False)])
    with patch(
        "cogs.unified_terminal.buy_and_hold_view.set_buy_and_hold_flags",
        new_callable=AsyncMock,
        side_effect=OSError,
    ):
        await _choose(view, interaction, ["NVDA"])
    assert (
        "未完全寫入" in interaction.followup.send.call_args.kwargs["embed"].description
    )


@pytest.mark.asyncio
async def test_panel_empty_and_hub_button(interaction: Any) -> None:
    await open_buy_and_hold_panel(interaction, _USER)
    kwargs = interaction.followup.send.call_args.kwargs
    assert kwargs["ephemeral"] is True and "view" not in kwargs
    assert "無需標記" in kwargs["embed"].description

    hub = PortfolioHubView(user_id=_USER, bot=MagicMock())
    rows = [c.row for c in hub.children]
    assert rows.count(1) == 1 and len(rows) == 6
    await hub.btn_buy_and_hold.callback(interaction)
    interaction.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
    interaction.edit_original_response.assert_not_awaited()


async def _choose(
    view: BuyAndHoldSelectView, interaction: Any, values: list[str]
) -> None:
    with patch.object(
        discord.ui.Select, "values", new_callable=PropertyMock, return_value=values
    ):
        await _select(view).callback(interaction)


def _notice(interaction: Any) -> str:
    kwargs = interaction.edit_original_response.call_args.kwargs
    return str(kwargs["embed"].description)


def _errors(interaction: Any) -> str:
    return "".join(
        str(c.kwargs["embed"].description)
        for c in interaction.followup.send.call_args_list
    )


async def _view(db_conn: Any, *symbols: str) -> BuyAndHoldSelectView:
    for symbol in symbols:
        _insert(db_conn, symbol)
    return BuyAndHoldSelectView(_USER, await load_buy_and_hold_candidates(_USER))


@pytest.mark.asyncio
async def test_stale_panel_does_not_reapply_cleared_markers(
    interaction: Any, db_conn: Any
) -> None:
    for symbol in ("AAA", "BBB", "CCC"):
        _insert(db_conn, symbol)
    await set_buy_and_hold_flags(_USER, {"AAA": True, "BBB": True})
    view = BuyAndHoldSelectView(_USER, await load_buy_and_hold_candidates(_USER))

    # 面板開啟後：AAA 出清、BBB 在別處取消標記
    db_conn.execute(
        "UPDATE assets SET metadata = ?, buy_and_hold = 0 "
        "WHERE user_id = ? AND symbol = 'AAA'",
        ('{"quantity": 0}', _USER),
    )
    db_conn.commit()
    await set_buy_and_hold_flags(_USER, {"BBB": False})

    await _choose(view, interaction, ["AAA", "BBB", "CCC"])
    assert _marked() == {"AAA": False, "BBB": False, "CCC": True}
    assert "已儲存" in _notice(interaction)
    interaction.followup.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_symbol_no_longer_held_is_skipped(
    interaction: Any, db_conn: Any
) -> None:
    view = await _view(db_conn, "AAA", "BBB")
    db_conn.execute(
        "UPDATE assets SET metadata = ? WHERE user_id = ? AND symbol = 'AAA'",
        ('{"quantity": 0}', _USER),
    )
    db_conn.commit()

    await _choose(view, interaction, ["AAA", "BBB"])
    assert _marked() == {"AAA": False, "BBB": True}
    assert "已略過: AAA" in _errors(interaction)
    assert "已儲存" not in _notice(interaction)


@pytest.mark.asyncio
async def test_empty_change_set_is_success_without_write(
    interaction: Any, db_conn: Any
) -> None:
    view = await _view(db_conn, "AAA")
    with patch(
        "cogs.unified_terminal.buy_and_hold_view.set_buy_and_hold_flags",
        new_callable=AsyncMock,
    ) as mock_write:
        await _choose(view, interaction, [])
    mock_write.assert_not_awaited()
    assert "已儲存" in _notice(interaction)
    interaction.followup.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_write_is_reported(interaction: Any, db_conn: Any) -> None:
    view = await _view(db_conn, "AAA", "BBB")
    with patch(
        "cogs.unified_terminal.buy_and_hold_view.set_buy_and_hold_flags",
        new_callable=AsyncMock,
        return_value=1,
    ):
        await _choose(view, interaction, ["AAA", "BBB"])
    assert "未完全寫入" in _errors(interaction)
    assert "已儲存" not in _notice(interaction)


@pytest.mark.asyncio
async def test_reload_failure_before_write_writes_nothing(
    interaction: Any, db_conn: Any
) -> None:
    view = await _view(db_conn, "AAA")
    with patch(
        "cogs.unified_terminal.buy_and_hold_view.load_buy_and_hold_candidates",
        new_callable=AsyncMock,
        side_effect=OSError,
    ):
        await _choose(view, interaction, ["AAA"])
    assert _marked() == {"AAA": False}
    assert "未寫入任何標記" in _errors(interaction)


@pytest.mark.asyncio
async def test_reload_failure_after_write_closes_panel(
    interaction: Any, db_conn: Any
) -> None:
    view = await _view(db_conn, "AAA")
    with patch(
        "cogs.unified_terminal.buy_and_hold_view.load_buy_and_hold_candidates",
        new_callable=AsyncMock,
        side_effect=[[("AAA", False)], OSError],
    ):
        await _choose(view, interaction, ["AAA"])
    assert _marked() == {"AAA": True}
    assert "重新開啟面板" in _errors(interaction)
    interaction.edit_original_response.assert_awaited_once_with(view=None)
    assert view.is_finished()


@pytest.mark.asyncio
async def test_edit_reopening_closed_row_clears_leftover_marker(
    interaction: Any, db_conn: Any, mock_market_data: Any
) -> None:
    _insert(db_conn, "NVDA", '{"quantity": 0}')
    await set_buy_and_hold_flags(_USER, {"NVDA": True})
    await _edit(interaction, avg_cost=90.0)
    assert _marked() == {"NVDA": True}  # 仍為 0 股，未重新建倉

    assert "重新建倉" in await _edit(interaction, quantity=5.0)
    assert _marked() == {"NVDA": False}


@pytest.mark.asyncio
async def test_edit_marker_write_failure_is_reported(
    interaction: Any, db_conn: Any, mock_market_data: Any
) -> None:
    _insert(db_conn, "NVDA")
    with patch(
        "cogs.terminal.holdings.set_buy_and_hold_flags",
        new_callable=AsyncMock,
        return_value=0,
    ):
        assert "寫入失敗" in await _edit(interaction, buy_and_hold=True)
    assert "部分成功" in interaction.followup.send.call_args.kwargs["embed"].title
