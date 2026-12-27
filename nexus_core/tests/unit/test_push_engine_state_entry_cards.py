"""推播引擎持倉進場欄位與 P1 進場卡帳本（v107）CRUD 單元測試。"""

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from database import push_engine_state
from database.push_engine_state import (
    CHANNEL_CH1,
    CHANNEL_CH4,
    CHANNEL_STAGE0,
    MODE_DRY_RUN,
    MODE_LIVE,
    SOURCE_T1_P1,
    EnginePosition,
    EntryCard,
    T1P1Send,
    get_cc_flags,
    get_entry_card_keys,
    get_entry_cards_by_id,
    get_engine_positions,
    get_t1_p1_sends,
    get_unconsumed_entry_cards,
    insert_entry_card_if_absent,
    mark_entry_card_consumed,
    record_entry_card,
    remove_cc_flag,
    set_cc_flag,
    unconsume_entry_card,
    upsert_engine_position,
)

_CLEAN_STATEMENTS = (
    "DELETE FROM push_engine_positions",
    "DELETE FROM push_engine_cc_flags",
    "DELETE FROM push_engine_entry_cards",
    "DELETE FROM wall_break_t1_sent",
    "DELETE FROM wall_break_events",
)

_SINCE = "2026-12-01"


@pytest.fixture(autouse=True)
def clean_tables(db_conn: Any) -> Any:
    cursor = db_conn.cursor()
    for statement in _CLEAN_STATEMENTS:
        cursor.execute(statement)
    db_conn.commit()
    yield


def _card(**overrides: Any) -> EntryCard:
    card = EntryCard(
        symbol="NVDA",
        channel=CHANNEL_CH4,
        stage=0,
        sent_trade_date="2026-12-02",
        ch4_path="B",
        entry_price=100.0,
        stop_price=95.0,
        target_shares=10,
        call_wall_at_entry=110.0,
        put_wall_at_entry=90.0,
        breakout_wall=99.0,
        entry_low=98.0,
    )
    return replace(card, **overrides)


def _cards(since: str = _SINCE) -> list[EntryCard]:
    return get_unconsumed_entry_cards(1, MODE_DRY_RUN, since)


def _ledger_count(db_conn: Any) -> int:
    row = db_conn.execute("SELECT COUNT(*) FROM push_engine_entry_cards").fetchone()
    return int(row[0])


def _full_position() -> EnginePosition:
    return EnginePosition(
        symbol="NVDA",
        channel=CHANNEL_CH4,
        stage=0,
        shares=10.0,
        avg_cost=100.0,
        capital_pct=5.0,
        breakout_wall=99.0,
        opened_trade_date="2026-12-01",
        ch4_path="C",
        stop_price=95.0,
        call_wall_at_entry=110.0,
        put_wall_at_entry=90.0,
        entry_low=98.0,
        source=SOURCE_T1_P1,
        entry_card_id=7,
        breakeven_notified_date="2026-12-03",
    )


@pytest.mark.asyncio
async def test_position_new_fields_roundtrip() -> None:
    position = _full_position()
    await upsert_engine_position(1, MODE_DRY_RUN, position)
    assert get_engine_positions(1, MODE_DRY_RUN) == [position]


@pytest.mark.asyncio
async def test_legacy_positional_position_reads_new_fields_as_none() -> None:
    legacy = EnginePosition("AMD", CHANNEL_CH1, 1, 5.0, 100.0, 2.0, 99.0, "2026-12-01")
    await upsert_engine_position(1, MODE_DRY_RUN, legacy)
    (stored,) = get_engine_positions(1, MODE_DRY_RUN)
    assert stored == legacy
    assert (
        stored.ch4_path,
        stored.stop_price,
        stored.call_wall_at_entry,
        stored.put_wall_at_entry,
        stored.entry_low,
        stored.source,
        stored.entry_card_id,
        stored.breakeven_notified_date,
    ) == (None,) * 8


@pytest.mark.asyncio
async def test_position_conflict_updates_fields_keeps_opened_at(db_conn: Any) -> None:
    await upsert_engine_position(1, MODE_DRY_RUN, _full_position())
    db_conn.execute(
        "UPDATE push_engine_positions SET opened_at = '2000-01-01 00:00:00'"
    )
    db_conn.commit()
    updated = replace(
        _full_position(),
        ch4_path="A",
        stop_price=96.0,
        call_wall_at_entry=111.0,
        put_wall_at_entry=91.0,
        entry_low=97.0,
        source="ENGINE_P1",
        entry_card_id=8,
        breakeven_notified_date="2026-12-04",
    )
    await upsert_engine_position(1, MODE_DRY_RUN, updated)
    assert get_engine_positions(1, MODE_DRY_RUN) == [updated]
    row = db_conn.execute("SELECT opened_at FROM push_engine_positions").fetchone()
    assert row[0] == "2000-01-01 00:00:00"


@pytest.mark.asyncio
async def test_position_non_finite_stop_is_null() -> None:
    position = replace(_full_position(), stop_price=float("nan"))
    await upsert_engine_position(1, MODE_DRY_RUN, position)
    (stored,) = get_engine_positions(1, MODE_DRY_RUN)
    assert stored.stop_price is None


@pytest.mark.asyncio
async def test_position_invalid_ch4_path_writes_nothing() -> None:
    with pytest.raises(ValueError, match="ch4_path"):
        await upsert_engine_position(
            1, MODE_DRY_RUN, replace(_full_position(), ch4_path="D")
        )
    assert get_engine_positions(1, MODE_DRY_RUN) == []


@pytest.mark.asyncio
async def test_record_entry_card_roundtrip_and_upsert() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card(symbol=" nvda "))
    (first,) = _cards()
    assert first == _card(id=first.id)
    changed = _card(
        ch4_path="C",
        source=SOURCE_T1_P1,
        entry_price=101.0,
        stop_price=96.0,
        target_shares=11,
        call_wall_at_entry=111.0,
        put_wall_at_entry=91.0,
        breakout_wall=100.0,
        entry_low=97.0,
    )
    await record_entry_card(1, MODE_DRY_RUN, changed)
    assert _cards() == [replace(changed, id=first.id)]


@pytest.mark.asyncio
async def test_record_entry_card_keeps_consumed_at(db_conn: Any) -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    (card,) = _cards()
    assert card.id is not None
    await mark_entry_card_consumed(card.id)
    await record_entry_card(1, MODE_DRY_RUN, _card(stop_price=96.0))
    row = db_conn.execute(
        "SELECT consumed_at, stop_price FROM push_engine_entry_cards"
    ).fetchone()
    assert row[0] is not None
    assert row[1] == 96.0
    assert _cards() == []


@pytest.mark.asyncio
async def test_insert_entry_card_if_absent_leaves_existing_row() -> None:
    assert await insert_entry_card_if_absent(1, MODE_DRY_RUN, _card()) is True
    assert (
        await insert_entry_card_if_absent(1, MODE_DRY_RUN, _card(stop_price=1.0))
        is False
    )
    (card,) = _cards()
    assert card.stop_price == 95.0


@pytest.mark.asyncio
async def test_unconsumed_cards_filtering_and_order() -> None:
    for symbol, sent in (
        ("OLD", "2026-11-30"),
        ("AAA", "2026-12-01"),
        ("BBB", "2026-12-03"),
        ("CCC", "2026-12-03"),
        ("GONE", "2026-12-04"),
    ):
        await record_entry_card(
            1, MODE_DRY_RUN, _card(symbol=symbol, sent_trade_date=sent)
        )
    await record_entry_card(1, MODE_LIVE, _card(symbol="LIVE"))
    await record_entry_card(2, MODE_DRY_RUN, _card(symbol="OTHER"))
    gone = next(c for c in _cards() if c.symbol == "GONE")
    assert gone.id is not None
    await mark_entry_card_consumed(gone.id)
    assert [c.symbol for c in _cards()] == ["CCC", "BBB", "AAA"]


@pytest.mark.asyncio
async def test_mark_consumed_only_once() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    (card,) = _cards()
    assert card.id is not None
    assert await mark_entry_card_consumed(card.id) == 1
    assert await mark_entry_card_consumed(card.id) == 0


@pytest.mark.asyncio
async def test_unconsume_entry_card() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    (card,) = _cards()
    assert card.id is not None
    assert await unconsume_entry_card(card.id) == 0
    await mark_entry_card_consumed(card.id)
    assert await unconsume_entry_card(card.id) == 1
    assert _cards() == [card]
    assert await unconsume_entry_card(card.id + 1000) == 0


async def _assert_rejected(
    db_conn: Any, card: EntryCard, mode: str = MODE_DRY_RUN
) -> None:
    with pytest.raises(ValueError):
        await record_entry_card(1, mode, card)
    with pytest.raises(ValueError):
        await insert_entry_card_if_absent(1, mode, card)
    assert _ledger_count(db_conn) == 0


@pytest.mark.asyncio
async def test_rejects_unknown_mode(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(), mode="PAPER")


@pytest.mark.asyncio
async def test_rejects_blank_symbol(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(symbol="  "))


@pytest.mark.asyncio
async def test_rejects_unknown_channel(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(channel="ETF", ch4_path=None))


@pytest.mark.parametrize("stage", [True, 1.0])
@pytest.mark.asyncio
async def test_rejects_non_int_stage(db_conn: Any, stage: Any) -> None:
    # CH1 的 True／1.0 落在 1–3 範圍內，僅型別規則能擋下
    await _assert_rejected(
        db_conn, _card(channel=CHANNEL_CH1, ch4_path=None, stage=stage)
    )


@pytest.mark.parametrize("stage", [0, 4])
@pytest.mark.asyncio
async def test_rejects_ch1_stage_out_of_range(db_conn: Any, stage: int) -> None:
    await _assert_rejected(
        db_conn, _card(channel=CHANNEL_CH1, ch4_path=None, stage=stage)
    )


@pytest.mark.asyncio
async def test_rejects_non_zero_stage_outside_ch1(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(stage=1))


@pytest.mark.asyncio
async def test_rejects_ch4_path_outside_ch4(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(channel=CHANNEL_STAGE0, ch4_path="A"))


@pytest.mark.asyncio
async def test_rejects_unknown_ch4_path(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(ch4_path="D"))


@pytest.mark.asyncio
async def test_rejects_unknown_source(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(source="X"))


@pytest.mark.asyncio
async def test_rejects_unparsable_sent_date(db_conn: Any) -> None:
    await _assert_rejected(db_conn, _card(sent_trade_date="2026-13-01"))


@pytest.mark.parametrize("shares", [-1, 1.5, True])
@pytest.mark.asyncio
async def test_rejects_bad_target_shares(db_conn: Any, shares: Any) -> None:
    await _assert_rejected(db_conn, _card(target_shares=shares))


@pytest.mark.asyncio
async def test_card_non_finite_floats_are_null() -> None:
    nan = float("nan")
    inf = float("inf")
    await record_entry_card(
        1,
        MODE_DRY_RUN,
        _card(
            entry_price=nan,
            stop_price=inf,
            call_wall_at_entry=nan,
            put_wall_at_entry=-inf,
            breakout_wall=nan,
            entry_low=inf,
        ),
    )
    (card,) = _cards()
    assert (
        card.entry_price,
        card.stop_price,
        card.call_wall_at_entry,
        card.put_wall_at_entry,
        card.breakout_wall,
        card.entry_low,
    ) == (None,) * 6


def _add_event(db_conn: Any, event_id: int, symbol: str) -> None:
    db_conn.execute(
        "INSERT INTO wall_break_events (id, symbol, trade_date, direction, "
        "trigger_kind, bar_time, anchor_trade_date, old_wall, close, verdict, "
        "label, gates_json) VALUES (?, ?, '2026-12-01', 'BREAKOUT', "
        "'CLOSE_BEYOND', '2026-12-01 10:00', '2026-11-30', 100.0, 101.0, "
        "'CANDIDATE', 'TRUE_BREAKOUT', '{}')",
        (event_id, symbol),
    )
    db_conn.commit()


def _add_sent(
    db_conn: Any, event_id: int, tier: str, sent: str, user_id: int = 1
) -> None:
    db_conn.execute(
        "INSERT INTO wall_break_t1_sent (event_id, user_id, tier, sent_et_date) "
        "VALUES (?, ?, ?, ?)",
        (event_id, user_id, tier, sent),
    )
    db_conn.commit()


def test_t1_p1_sends_filters_tier_date_and_user(db_conn: Any) -> None:
    for event_id, symbol in enumerate(("old", "amd", "nvda", "tsm", "msft"), start=1):
        _add_event(db_conn, event_id, symbol)
    _add_sent(db_conn, 1, "P1", "2026-11-30")
    _add_sent(db_conn, 2, "P1", "2026-12-01")
    _add_sent(db_conn, 3, "P1", "2026-12-02")
    _add_sent(db_conn, 4, "P2", "2026-12-02")
    _add_sent(db_conn, 5, "P1", "2026-12-02", user_id=2)
    assert get_t1_p1_sends(1, _SINCE) == [
        T1P1Send("NVDA", "2026-12-02", 100.0, 101.0),
        T1P1Send("AMD", "2026-12-01", 100.0, 101.0),
    ]


def test_t1_p1_sends_missing_event_raises(db_conn: Any) -> None:
    _add_sent(db_conn, 99, "P1", "2026-12-02")
    with pytest.raises(ValueError, match="對不到事件"):
        get_t1_p1_sends(1, _SINCE)


def test_t1_p1_sends_skip_unknown_drops_unresolvable_rows(db_conn: Any) -> None:
    _add_event(db_conn, 1, "nvda")
    _add_sent(db_conn, 1, "P1", "2026-12-02")
    _add_sent(db_conn, 99, "P1", "2026-12-03")
    assert get_t1_p1_sends(1, _SINCE, skip_unknown=True) == [
        T1P1Send("NVDA", "2026-12-02", 100.0, 101.0),
    ]
    with pytest.raises(ValueError, match="對不到事件"):
        get_t1_p1_sends(1, _SINCE)


def test_t1_p1_sends_skip_unknown_warns_once_per_user_day(
    db_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    push_engine_state._T1_MALFORMED_WARNED.clear()
    _add_sent(db_conn, 99, "P1", "2026-12-03")
    with caplog.at_level("WARNING", logger="database.push_engine_state"):
        for _ in range(3):
            assert get_t1_p1_sends(1, "2026-11-20", skip_unknown=True) == []
    first = [r for r in caplog.records if "對不到事件標的" in r.getMessage()]
    assert len(first) == 1
    # 另一個起算日視為新的（使用者, 日）而再記一次
    get_t1_p1_sends(1, "2026-11-21", skip_unknown=True)
    again = [r for r in caplog.records if "對不到事件標的" in r.getMessage()]
    assert len(again) == 2
    assert again[0].exc_info is None


def test_t1_p1_sends_skip_unknown_still_raises_on_read_failure() -> None:
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("讀取失敗"),
    ):
        with pytest.raises(RuntimeError, match="讀取失敗"):
            get_t1_p1_sends(1, _SINCE, skip_unknown=True)


def test_unconsumed_cards_read_failure_propagates() -> None:
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("讀取失敗"),
    ):
        with pytest.raises(RuntimeError, match="讀取失敗"):
            _cards()


def test_t1_p1_sends_read_failure_propagates() -> None:
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("讀取失敗"),
    ):
        with pytest.raises(RuntimeError, match="讀取失敗"):
            get_t1_p1_sends(1, _SINCE)


@pytest.mark.asyncio
async def test_remove_cc_flag() -> None:
    await set_cc_flag(1, MODE_DRY_RUN, "nvda", True)
    await set_cc_flag(1, MODE_DRY_RUN, "amd", True)
    assert await remove_cc_flag(1, MODE_DRY_RUN, "nvda") == 1
    assert get_cc_flags(1, MODE_DRY_RUN) == {"AMD": True}
    assert await remove_cc_flag(1, MODE_DRY_RUN, "nvda") == 0


@pytest.mark.asyncio
async def test_get_entry_cards_by_id_includes_consumed() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    await record_entry_card(1, MODE_DRY_RUN, _card(symbol="AMD"))
    await record_entry_card(2, MODE_DRY_RUN, _card(symbol="TSM"))
    cards = {c.symbol: c for c in _cards()}
    (tsm,) = get_unconsumed_entry_cards(2, MODE_DRY_RUN, _SINCE)
    assert tsm.id is not None
    assert get_entry_cards_by_id(1, MODE_DRY_RUN, [tsm.id]) == {}
    nvda_id, amd_id = cards["NVDA"].id, cards["AMD"].id
    assert nvda_id is not None and amd_id is not None
    await mark_entry_card_consumed(nvda_id)
    found = get_entry_cards_by_id(1, MODE_DRY_RUN, [nvda_id, amd_id, 99999])
    assert set(found) == {nvda_id, amd_id}
    assert found[nvda_id].consumed_at is not None
    assert found[amd_id].consumed_at is None
    assert get_entry_cards_by_id(1, MODE_LIVE, [nvda_id]) == {}
    assert get_entry_cards_by_id(1, MODE_DRY_RUN, []) == {}


@pytest.mark.asyncio
async def test_get_entry_card_keys_includes_consumed() -> None:
    await record_entry_card(1, MODE_DRY_RUN, _card())
    await record_entry_card(
        1,
        MODE_DRY_RUN,
        _card(
            symbol="amd",
            channel=CHANNEL_CH1,
            stage=1,
            ch4_path=None,
            sent_trade_date="2026-12-03",
        ),
    )
    await record_entry_card(
        1, MODE_DRY_RUN, _card(symbol="OLD", sent_trade_date="2026-11-30")
    )
    await record_entry_card(2, MODE_DRY_RUN, _card(symbol="TSM"))
    (nvda,) = [c for c in _cards() if c.symbol == "NVDA"]
    assert nvda.id is not None
    await mark_entry_card_consumed(nvda.id)
    assert get_entry_card_keys(1, MODE_DRY_RUN, _SINCE) == {
        ("NVDA", CHANNEL_CH4, 0, "2026-12-02"),
        ("AMD", CHANNEL_CH1, 1, "2026-12-03"),
    }
    assert get_entry_card_keys(1, MODE_LIVE, _SINCE) == set()


@pytest.mark.asyncio
async def test_position_tier_round_trips_on_positions_and_cards(db_conn: Any) -> None:
    position = replace(_full_position(), position_tier="TIER2_HTF_PROBE")
    await upsert_engine_position(1, MODE_DRY_RUN, position)
    assert get_engine_positions(1, MODE_DRY_RUN) == [position]

    await upsert_engine_position(
        1, MODE_DRY_RUN, replace(position, position_tier="STAGE0_B")
    )
    assert get_engine_positions(1, MODE_DRY_RUN)[0].position_tier == "STAGE0_B"

    await record_entry_card(1, MODE_DRY_RUN, _card(position_tier="STAGE0_A"))
    assert _cards()[0].position_tier == "STAGE0_A"
    await record_entry_card(1, MODE_DRY_RUN, _card(position_tier="STAGE0_B"))
    card = _cards()[0]
    assert card.position_tier == "STAGE0_B"
    assert card.id is not None
    by_id = get_entry_cards_by_id(1, MODE_DRY_RUN, [card.id])
    assert by_id[card.id].position_tier == "STAGE0_B"


@pytest.mark.asyncio
async def test_missing_position_tier_is_stored_as_null(db_conn: Any) -> None:
    await upsert_engine_position(1, MODE_DRY_RUN, _full_position())
    await insert_entry_card_if_absent(1, MODE_DRY_RUN, _card())
    assert get_engine_positions(1, MODE_DRY_RUN)[0].position_tier is None
    assert _cards()[0].position_tier is None


@pytest.mark.asyncio
async def test_unknown_position_tier_is_rejected(db_conn: Any) -> None:
    with pytest.raises(ValueError, match="position_tier"):
        await upsert_engine_position(
            1, MODE_DRY_RUN, replace(_full_position(), position_tier="X")
        )
    with pytest.raises(ValueError, match="position_tier"):
        await record_entry_card(1, MODE_DRY_RUN, _card(position_tier="X"))
    with pytest.raises(ValueError, match="position_tier"):
        await insert_entry_card_if_absent(1, MODE_DRY_RUN, _card(position_tier="X"))
    assert get_engine_positions(1, MODE_DRY_RUN) == []
    assert _ledger_count(db_conn) == 0


def test_default_position_tier_by_channel() -> None:
    assert push_engine_state.default_position_tier(CHANNEL_STAGE0) == "STAGE0_A"
    assert push_engine_state.default_position_tier(CHANNEL_CH1) == "TIER1_ATTACK"
    assert push_engine_state.default_position_tier(CHANNEL_CH4) == "TIER1_ATTACK"
