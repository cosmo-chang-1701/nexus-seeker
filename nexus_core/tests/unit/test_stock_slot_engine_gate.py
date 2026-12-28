"""單元測試：推播引擎四個通道的進場卡受全帳戶個股 5 檔硬頂限制。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from database import push_engine_state as push_state
from market_analysis.push_engine.position_tiers import (
    REASON_BUY_AND_HOLD_SYMBOL,
    REASON_SLOT_CAP,
)
from services import stock_slot_service
from tests.unit.test_push_engine_ch1_add_on import AddOnEnv, add_on
from tests.unit.test_push_engine_ch2_ch3_wiring import _ch3_entry_snapshot
from tests.unit.test_push_engine_dry_run import (
    INPUTS_B,
    INPUTS_C,
    Harness,
    at,
    h,
    stock_row,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    N,
    c,
    run,
)
from tests.unit.test_push_engine_entry_card_ledger import _drive

__all__ = ["c", "h"]

_FIVE = ("AAPL", "AMD", "AMZN", "GOOG", "META")
_CHANNELS = ["CH1", "STAGE0", "RS_LEADER", "CH4"]
_EVENTS = {
    "CH1": ch1.EVENT_CH1,
    "STAGE0": ch1.EVENT_CH2,
    "RS_LEADER": ch1.EVENT_CH3,
    "CH4": ch1.EVENT_CH4,
}
_UNKNOWN_REASON = "持倉讀取失敗，不開新倉"


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Any:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id = 1")
        db_conn.execute("DELETE FROM push_engine_entry_cards WHERE user_id = 1")
        db_conn.commit()

    _clean()
    yield
    _clean()


def _hold(db_conn: Any, *symbols: str, buy_and_hold: bool = False) -> None:
    for symbol in symbols:
        db_conn.execute(
            "INSERT INTO assets "
            "(user_id, symbol, context_type, metadata, buy_and_hold) "
            "VALUES (1, ?, 'HOLDING', ?, ?)",
            (
                symbol,
                json.dumps({"quantity": 5, "avg_cost": 10}),
                1 if buy_and_hold else 0,
            ),
        )
    db_conn.commit()


def _holdings_read_fails() -> Any:
    return patch.object(
        stock_slot_service,
        "get_holding_slot_rows_strict",
        side_effect=RuntimeError("db down"),
    )


async def _send(c: Ch1Harness, channel: str) -> None:
    if channel != "RS_LEADER":
        await _drive(c, channel)
        return
    c.base.inputs = INPUTS_B

    async def _load(sym: str, now: Any, **kw: Any) -> Any:
        return replace(_ch3_entry_snapshot(sym, now), put_wall=90.0, intraday_low=101.0)

    with patch(f"{N}.load_ch1_market_snapshot", new=AsyncMock(side_effect=_load)):
        await c.base.new_cog().run_tick(at(WED, 12, 0))


def _logged_reasons(c: Ch1Harness, channel: str) -> str:
    return " ".join(
        str(reason)
        for row in c.base.log_entries(_EVENTS[channel])
        for reason in row["reasons"]
    )


def _assert_blocked(c: Ch1Harness, channel: str, reason: str) -> None:
    c.base.mocks["notify"].assert_not_awaited()
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    assert reason in _logged_reasons(c, channel)


def _sent_card(c: Ch1Harness) -> push_state.EntryCard:
    c.base.mocks["notify"].assert_awaited_once()
    c.record_funding.assert_awaited_once()
    c.record_entry_card.assert_awaited_once()
    call = c.record_entry_card.await_args
    assert call is not None
    card: push_state.EntryCard = call.args[2]
    return card


@pytest.mark.parametrize("channel", _CHANNELS)
async def test_five_counted_holdings_block_card(
    c: Ch1Harness, db_conn: Any, channel: str
) -> None:
    _hold(db_conn, *_FIVE)
    await _send(c, channel)
    assert REASON_SLOT_CAP == "BLOCKED: 全帳戶個股已達 5/5 硬頂"
    _assert_blocked(c, channel, REASON_SLOT_CAP)


@pytest.mark.parametrize("channel", _CHANNELS)
async def test_buy_and_hold_holding_frees_a_slot(
    c: Ch1Harness, db_conn: Any, channel: str
) -> None:
    _hold(db_conn, *_FIVE[:4])
    _hold(db_conn, _FIVE[4], buy_and_hold=True)
    await _send(c, channel)
    card = _sent_card(c)
    assert card.channel == channel
    assert card.position_tier == push_state.default_position_tier(channel)
    assert card.position_tier is not None


@pytest.mark.parametrize("channel", _CHANNELS)
async def test_holdings_read_failure_blocks_card(c: Ch1Harness, channel: str) -> None:
    with _holdings_read_fails():
        await _send(c, channel)
    _assert_blocked(c, channel, _UNKNOWN_REASON)


async def test_ch4_buy_and_hold_candidate_is_blocked(
    c: Ch1Harness, db_conn: Any
) -> None:
    _hold(db_conn, "NVDA", buy_and_hold=True)
    await _send(c, "CH4")
    assert REASON_BUY_AND_HOLD_SYMBOL.startswith("BLOCKED: 標的已標記長期持有")
    _assert_blocked(c, "CH4", REASON_BUY_AND_HOLD_SYMBOL)


@pytest.mark.parametrize(
    ("held", "sent"),
    [(_FIVE, False), ((*_FIVE[:4], "NVDA"), True)],
)
async def test_add_position_also_calls_slot_check(
    c: Ch1Harness, db_conn: Any, held: tuple[str, ...], sent: bool
) -> None:
    _hold(db_conn, *held)
    with (
        add_on(c, AddOnEnv()),
        patch(f"{N}.check_stock_slot", wraps=ch1.check_stock_slot) as spy,
    ):
        await run(c, WED, 11, 45)
    spy.assert_awaited_once_with(1, "NVDA")
    if sent:
        assert _sent_card(c).stage == 2
    else:
        _assert_blocked(c, "CH1", REASON_SLOT_CAP)


@pytest.mark.parametrize("slot_check_fails", [False, True])
async def test_exit_card_not_gated_by_slot_cap(
    h: Harness, db_conn: Any, slot_check_fails: bool
) -> None:
    _hold(db_conn, *_FIVE)
    h.holdings[1] = [stock_row("AAPL", 150.0)]
    h.portfolio[1] = []
    h.inputs = INPUTS_C
    if slot_check_fails:
        with _holdings_read_fails():
            await h.new_cog().run_tick(at(WED, 11, 0))
    else:
        await h.new_cog().run_tick(at(WED, 11, 0))
    exits = h.log_entries("EXIT")
    assert [row["verdict"] for row in exits] == ["WOULD_PUSH"]
    h.mocks["notify"].assert_awaited()
