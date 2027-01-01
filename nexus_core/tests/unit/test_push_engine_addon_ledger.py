"""加碼卡帳本：層級保留與 Tier 1 加碼卡讀取。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from database.connection import execute_write_async
from database.push_engine_state import (
    CHANNEL_CH1,
    CHANNEL_STAGE0,
    MODE_DRY_RUN,
    MODE_LIVE,
    EntryCard,
    get_ch1_add_on_cards,
    get_unconsumed_entry_cards,
    mark_entry_card_consumed,
    record_entry_card,
)


@pytest.fixture(autouse=True)
async def _clean(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM push_engine_entry_cards")
    yield
    await execute_write_async("DELETE FROM push_engine_entry_cards")


def _card(**over: Any) -> EntryCard:
    base = EntryCard(
        symbol="NVDA",
        channel=CHANNEL_CH1,
        stage=1,
        sent_trade_date="2026-12-01",
        stop_price=95.0,
        position_tier="TIER1_ATTACK",
    )
    return replace(base, **over)


def _stored() -> list[EntryCard]:
    return get_unconsumed_entry_cards(1, MODE_DRY_RUN, "2026-01-01")


async def test_none_tier_keeps_stored_tier_and_consumed_at(db_conn: Any) -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    card_id = _stored()[0].id
    assert card_id is not None
    await mark_entry_card_consumed(card_id)
    await record_entry_card(1, MODE_DRY_RUN, _card(position_tier=None, stop_price=96.0))
    row = db_conn.execute(
        "SELECT position_tier, stop_price, consumed_at FROM push_engine_entry_cards"
    ).fetchone()
    assert (row[0], row[1]) == ("TIER1_ATTACK", 96.0)
    assert row[2] is not None


async def test_non_null_tier_still_overwrites() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    await record_entry_card(1, MODE_DRY_RUN, _card(position_tier="TIER2_HTF_PROBE"))
    assert [c.position_tier for c in _stored()] == ["TIER2_HTF_PROBE"]


async def test_add_on_reader_filters_and_orders() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card(stage=2))  # id 不大於門檻
    threshold = _stored()[0].id
    assert threshold is not None
    await record_entry_card(1, MODE_DRY_RUN, _card(sent_trade_date="2026-12-02"))
    await record_entry_card(
        1, MODE_DRY_RUN, _card(stage=2, sent_trade_date="2026-12-02")
    )
    await record_entry_card(
        1, MODE_DRY_RUN, _card(stage=3, sent_trade_date="2026-12-03")
    )
    await record_entry_card(1, MODE_DRY_RUN, _card(stage=2, symbol="AMD"))
    await record_entry_card(2, MODE_DRY_RUN, _card(stage=3))
    await record_entry_card(1, MODE_LIVE, _card(stage=3))
    await record_entry_card(
        1,
        MODE_DRY_RUN,
        _card(channel=CHANNEL_STAGE0, stage=0, position_tier="STAGE0_A"),
    )
    consumed = next(c for c in _stored() if c.symbol == "NVDA" and c.stage == 3)
    assert consumed.id is not None
    await mark_entry_card_consumed(consumed.id)

    cards = get_ch1_add_on_cards(1, MODE_DRY_RUN, " nvda ", threshold)
    assert [(c.stage, c.sent_trade_date) for c in cards] == [
        (3, "2026-12-03"),
        (2, "2026-12-02"),
    ]
    assert cards[0].consumed_at is not None


def test_add_on_reader_raises_on_read_failure() -> None:
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("db"),
    ):
        with pytest.raises(RuntimeError):
            get_ch1_add_on_cards(1, MODE_DRY_RUN, "NVDA", 0)
