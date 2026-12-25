"""單元測試：全帳戶個股 5 檔硬頂的非同步檢查 (services.stock_slot_service)。"""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

import market_time
from cogs.trading import push_engine_ch1, push_engine_dry_run
from database import push_engine_state as push_state
from database.connection import execute_write_async
from market_analysis.push_engine.position_tiers import (
    CODE_BUY_AND_HOLD_SYMBOL,
    REASON_BUY_AND_HOLD_SYMBOL,
    REASON_SLOT_CAP,
)
from services import stock_slot_service
from services.stock_slot_service import check_stock_slot

_USER = 916001
_OTHER = 916002
_FIVE = ("AAPL", "AMD", "AMZN", "GOOG", "META")


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Any:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id IN (?, ?)", (_USER, _OTHER))
        db_conn.execute(
            "DELETE FROM push_engine_entry_cards WHERE user_id IN (?, ?)",
            (_USER, _OTHER),
        )
        db_conn.execute(
            "DELETE FROM wall_break_events WHERE id IN "
            "(SELECT event_id FROM wall_break_t1_sent WHERE user_id IN (?, ?))",
            (_USER, _OTHER),
        )
        db_conn.execute(
            "DELETE FROM wall_break_t1_sent WHERE user_id IN (?, ?)", (_USER, _OTHER)
        )
        db_conn.commit()

    _clean()
    yield
    _clean()


def _add(
    db_conn: Any,
    symbol: str,
    user_id: int = _USER,
    metadata: str = json.dumps({"quantity": 5, "avg_cost": 10}),
    buy_and_hold: int = 0,
) -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata, buy_and_hold) "
        "VALUES (?, ?, 'HOLDING', ?, ?)",
        (user_id, symbol, metadata, buy_and_hold),
    )
    db_conn.commit()


async def _card(symbol: str, days_ago: int = 1, user_id: int = _USER) -> None:
    today = datetime.now(market_time.ny_tz).date()
    await push_state.record_entry_card(
        user_id,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol=symbol,
            channel=push_state.CHANNEL_CH1,
            stage=1,
            sent_trade_date=(today - timedelta(days=days_ago)).isoformat(),
            source=push_state.SOURCE_ENGINE_P1,
        ),
    )


def _send(db_conn: Any, symbol: str | None, days_ago: int = 1) -> None:
    """寫入一筆 T+1 P1 實推紀錄；symbol 為 None 代表對不到事件的畸形列。"""
    today = datetime.now(market_time.ny_tz).date()
    day = (today - timedelta(days=days_ago)).isoformat()
    event_id = 916999
    if symbol is not None:
        cursor = db_conn.execute(
            "INSERT INTO wall_break_events (symbol, trade_date, direction, "
            "trigger_kind, bar_time, anchor_trade_date, old_wall, close, verdict, "
            "label, gates_json) VALUES (?, ?, 'BREAKOUT', 'CLOSE_BEYOND', ?, ?, "
            "100, 101, 'CANDIDATE', 'TRUE_BREAKOUT', '{}')",
            (symbol, day, f"{day} 10:00", day),
        )
        event_id = int(cursor.lastrowid)
    db_conn.execute(
        "INSERT INTO wall_break_t1_sent (event_id, user_id, tier, sent_et_date) "
        "VALUES (?, ?, 'P1', ?)",
        (event_id, _USER, day),
    )
    db_conn.commit()


async def test_no_holdings_allows() -> None:
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_five_unmarked_stocks_block_new_symbol(db_conn: Any) -> None:
    for symbol in _FIVE:
        _add(db_conn, symbol)
    decision = await check_stock_slot(_USER, "NVDA")
    assert not decision.allowed
    assert decision.reason == REASON_SLOT_CAP


async def test_marked_stock_frees_a_slot(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    _add(db_conn, _FIVE[4], buy_and_hold=1)
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_excluded_symbols_do_not_count(db_conn: Any) -> None:
    for symbol in (*_FIVE[:4], "SPY", "QQQ", "BOXX", "TQQQ"):
        _add(db_conn, symbol)
    await _card("SPY")
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_malformed_metadata_counts_as_held(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    _add(db_conn, _FIVE[4], metadata="not-json")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP


async def test_held_buy_and_hold_symbol_blocked_with_free_slots(
    db_conn: Any,
) -> None:
    _add(db_conn, "NVDA", buy_and_hold=1)
    decision = await check_stock_slot(_USER, "NVDA")
    assert not decision.allowed
    assert decision.code == CODE_BUY_AND_HOLD_SYMBOL
    assert decision.reason == REASON_BUY_AND_HOLD_SYMBOL


async def test_other_user_has_no_effect(db_conn: Any) -> None:
    for symbol in _FIVE:
        _add(db_conn, symbol, user_id=_OTHER)
    await _card("TSM", user_id=_OTHER)
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_unconsumed_card_occupies_slot(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    await _card("TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP
    assert (await check_stock_slot(_USER, "TSM")).allowed


async def test_card_for_zero_quantity_row_occupies_slot(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": 0}))
    await _card("TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP


async def test_card_for_held_symbol_is_not_double_counted(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    await _card(_FIVE[0])
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_consumed_card_does_not_count(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    await _card("TSM")
    await execute_write_async(
        "UPDATE push_engine_entry_cards SET consumed_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ?",
        (_USER,),
    )
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_own_card_cannot_become_sixth_stock(db_conn: Any) -> None:
    for symbol in _FIVE:
        _add(db_conn, symbol)
    await _card("TSM")
    decision = await check_stock_slot(_USER, " tsm ")
    assert not decision.allowed
    assert decision.reason == REASON_SLOT_CAP


async def test_unmirrored_t1_send_occupies_slot(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    _send(db_conn, "TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP
    assert (await check_stock_slot(_USER, "TSM")).allowed


async def test_mirrored_consumed_t1_send_does_not_count(db_conn: Any) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    _send(db_conn, "TSM")
    await _card("TSM")
    await execute_write_async(
        "UPDATE push_engine_entry_cards SET consumed_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ?",
        (_USER,),
    )
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_malformed_t1_send_blocks(db_conn: Any) -> None:
    _send(db_conn, None)
    decision = await check_stock_slot(_USER, "NVDA")
    assert not decision.allowed
    assert decision.code == "BLOCK_HOLDINGS_UNKNOWN"


def test_entry_card_mode_matches_engine() -> None:
    assert stock_slot_service._ENTRY_CARD_MODE == push_engine_ch1.MODE
    assert stock_slot_service._ENTRY_CARD_MODE == push_engine_dry_run.MODE


@pytest.mark.parametrize(("days_ago", "allowed"), [(4, False), (5, True)])
async def test_card_lookback_window(db_conn: Any, days_ago: int, allowed: bool) -> None:
    for symbol in _FIVE[:4]:
        _add(db_conn, symbol)
    await _card("TSM", days_ago=days_ago)
    assert (await check_stock_slot(_USER, "NVDA")).allowed is allowed


@pytest.mark.parametrize(
    "target",
    [
        "services.stock_slot_service.get_holding_slot_rows_strict",
        "services.stock_slot_service.push_state.get_unconsumed_entry_cards",
        "services.stock_slot_service.push_state.get_entry_card_keys",
        "services.stock_slot_service.push_state.get_t1_p1_sends",
    ],
)
async def test_read_failure_blocks(target: str) -> None:
    with patch(target, side_effect=sqlite3.OperationalError("boom")):
        decision = await check_stock_slot(_USER, "NVDA")
    assert not decision.allowed
    assert decision.code == "BLOCK_HOLDINGS_UNKNOWN"


async def test_cancellation_is_not_swallowed() -> None:
    with patch.object(
        stock_slot_service.asyncio, "to_thread", side_effect=asyncio.CancelledError
    ):
        with pytest.raises(asyncio.CancelledError):
            await check_stock_slot(_USER, "NVDA")
