"""單元測試：全帳戶個股 8 檔硬頂的非同步檢查 (services.stock_slot_service)。"""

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
from database.orders import add_active_order
from market_analysis.push_engine.position_tiers import (
    CODE_BUY_AND_HOLD_SYMBOL,
    CODE_TIER2_UPGRADE_REQUIRED,
    REASON_BUY_AND_HOLD_SYMBOL,
    REASON_SLOT_CAP,
    CrossTierRisk,
    PositionTier,
    SlotCounts,
    evaluate_cross_tier_risk,
    rank_weakest_tier1,
    tier2_remaining_budget,
)
from services import stock_slot_service
from services.stock_slot_service import (
    check_stock_slot,
    has_pending_card,
    load_slot_counts,
    load_valued_lots,
)

_TIER1 = PositionTier.TIER1_ATTACK
_TIER2 = PositionTier.TIER2_HTF_PROBE
_PROBE = PositionTier.STAGE0_PROBE

_USER = 916001
_OTHER = 916002
_FULL = ("AAPL", "AMD", "AMZN", "GOOG", "META", "MSFT", "CRM", "ORCL")


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Any:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id IN (?, ?)", (_USER, _OTHER))
        db_conn.execute(
            "DELETE FROM active_orders WHERE user_id IN (?, ?)", (_USER, _OTHER)
        )
        db_conn.execute(
            "DELETE FROM push_engine_entry_cards WHERE user_id IN (?, ?)",
            (_USER, _OTHER),
        )
        db_conn.execute(
            "DELETE FROM push_engine_positions WHERE user_id IN (?, ?)",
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


async def _card(
    symbol: str,
    days_ago: int = 1,
    user_id: int = _USER,
    tier: str | None = None,
    channel: str = push_state.CHANNEL_CH1,
    entry_price: float | None = None,
    stop_price: float | None = None,
    target_shares: int | None = None,
    stage: int | None = None,
) -> None:
    today = datetime.now(market_time.ny_tz).date()
    await push_state.record_entry_card(
        user_id,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol=symbol,
            channel=channel,
            stage=(
                stage
                if stage is not None
                else 1
                if channel == push_state.CHANNEL_CH1
                else 0
            ),
            sent_trade_date=(today - timedelta(days=days_ago)).isoformat(),
            source=push_state.SOURCE_ENGINE_P1,
            position_tier=tier,
            entry_price=entry_price,
            stop_price=stop_price,
            target_shares=target_shares,
        ),
    )


async def _position(
    symbol: str,
    tier: str | None = None,
    channel: str = push_state.CHANNEL_CH1,
    avg_cost: float | None = 100.0,
    stop_price: float | None = None,
    entry_card_id: int | None = None,
) -> None:
    await push_state.upsert_engine_position(
        _USER,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol=symbol,
            channel=channel,
            stage=1 if channel == push_state.CHANNEL_CH1 else 0,
            shares=5,
            avg_cost=avg_cost,
            capital_pct=None,
            breakout_wall=None,
            opened_trade_date=None,
            stop_price=stop_price,
            entry_card_id=entry_card_id,
            position_tier=tier,
        ),
    )


async def _price(symbol: str) -> float | None:
    return 110.0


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


async def test_eight_unmarked_stocks_block_new_symbol(db_conn: Any) -> None:
    for symbol in _FULL:
        _add(db_conn, symbol)
    decision = await check_stock_slot(_USER, "NVDA")
    assert not decision.allowed
    assert decision.reason == REASON_SLOT_CAP


async def test_marked_stock_frees_a_slot(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    _add(db_conn, _FULL[7], buy_and_hold=1)
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_excluded_symbols_do_not_count(db_conn: Any) -> None:
    for symbol in (*_FULL[:7], "SPY", "QQQ", "BOXX", "TQQQ"):
        _add(db_conn, symbol)
    await _card("SPY")
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_malformed_metadata_counts_as_held(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    _add(db_conn, _FULL[7], metadata="not-json")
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
    for symbol in _FULL:
        _add(db_conn, symbol, user_id=_OTHER)
    await _card("TSM", user_id=_OTHER)
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_unconsumed_card_occupies_slot(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    await _card("TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP
    assert (await check_stock_slot(_USER, "TSM")).allowed


async def test_card_for_zero_quantity_row_occupies_slot(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": 0}))
    await _card("TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP


async def test_card_for_held_symbol_is_not_double_counted(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    await _card(_FULL[0])
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_consumed_card_does_not_count(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    await _card("TSM")
    await execute_write_async(
        "UPDATE push_engine_entry_cards SET consumed_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ?",
        (_USER,),
    )
    assert (await check_stock_slot(_USER, "NVDA")).allowed


async def test_own_card_cannot_become_ninth_stock(db_conn: Any) -> None:
    for symbol in _FULL:
        _add(db_conn, symbol)
    await _card("TSM")
    decision = await check_stock_slot(_USER, " tsm ")
    assert not decision.allowed
    assert decision.reason == REASON_SLOT_CAP


async def test_unmirrored_t1_send_occupies_slot(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
        _add(db_conn, symbol)
    _send(db_conn, "TSM")
    assert (await check_stock_slot(_USER, "NVDA")).reason == REASON_SLOT_CAP
    assert (await check_stock_slot(_USER, "TSM")).allowed


async def test_mirrored_consumed_t1_send_does_not_count(db_conn: Any) -> None:
    for symbol in _FULL[:7]:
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
    for symbol in _FULL[:7]:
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


@pytest.mark.parametrize("tier", [_TIER1, _TIER2, _PROBE])
async def test_ninth_name_blocked_for_every_tier(
    db_conn: Any, tier: PositionTier
) -> None:
    for symbol in _FULL:
        _add(db_conn, symbol)
    await _position(_FULL[6], tier="TIER2_HTF_PROBE")
    await _position(_FULL[7], tier="STAGE0_B")
    assert await load_slot_counts(_USER) == SlotCounts(tier1=6, tier2=1, probe=1)
    decision = await check_stock_slot(_USER, "NVDA", tier)
    assert not decision.allowed
    assert "8/8" in decision.reason


@pytest.mark.parametrize("held", [True, False])
async def test_single_probe_cap(db_conn: Any, held: bool) -> None:
    if held:
        _add(db_conn, "TSM")
        await _position("TSM", channel=push_state.CHANNEL_STAGE0)
    else:
        await _card("TSM", channel=push_state.CHANNEL_STAGE0)
    decision = await check_stock_slot(_USER, "NVDA", _PROBE)
    assert not decision.allowed
    assert "1/1" in decision.reason
    assert (await check_stock_slot(_USER, "NVDA", _TIER1)).allowed


async def test_held_symbol_without_position_uses_card_tier(db_conn: Any) -> None:
    _add(db_conn, "TSM")
    await _card("TSM", tier="STAGE0_A")
    assert not (await check_stock_slot(_USER, "NVDA", _PROBE)).allowed
    assert await load_slot_counts(_USER) == SlotCounts(tier1=0, tier2=0, probe=1)


async def test_t1_send_does_not_free_pending_probe_slot(db_conn: Any) -> None:
    await _card("TSM", tier="STAGE0_A", days_ago=2)
    _send(db_conn, "TSM")
    assert not (await check_stock_slot(_USER, "NVDA", _PROBE)).allowed


def test_unknown_tier_code_is_tier1() -> None:
    assert stock_slot_service._tier_from_code("???", "STAGE0") == _TIER1
    assert stock_slot_service._tier_from_code(None, "STAGE0") == _PROBE


async def test_held_tier2_requires_upgrade(db_conn: Any) -> None:
    _add(db_conn, "TSM")
    await _position("TSM", tier="TIER2_HTF_PROBE")
    decision = await check_stock_slot(_USER, "TSM")
    assert decision.code == CODE_TIER2_UPGRADE_REQUIRED
    assert (await check_stock_slot(_USER, "TSM", is_upgrade=True)).allowed


async def test_pending_tier2_card_requires_upgrade() -> None:
    await _card("TSM", tier="TIER2_HTF_PROBE")
    decision = await check_stock_slot(_USER, "TSM")
    assert not decision.allowed
    assert decision.code == CODE_TIER2_UPGRADE_REQUIRED
    assert (await check_stock_slot(_USER, "TSM", _TIER2)).allowed
    assert (await check_stock_slot(_USER, "TSM", is_upgrade=True)).allowed


@pytest.mark.parametrize(
    "target",
    [
        "services.stock_slot_service.push_state.get_engine_positions",
        "services.stock_slot_service.get_holding_slot_rows_strict",
    ],
)
async def test_tier_read_failure_is_unknown(target: str) -> None:
    with patch(target, side_effect=sqlite3.OperationalError("boom")):
        assert not (await check_stock_slot(_USER, "NVDA")).allowed
        assert await load_valued_lots(_USER, _price) is None
        assert await load_slot_counts(_USER) is None


async def test_valued_held_lot_uses_entry_card_stop(db_conn: Any) -> None:
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": 10}))
    await _card("TSM", stop_price=95.0)
    card = push_state.get_unconsumed_entry_cards(
        _USER, push_state.MODE_DRY_RUN, "2000-01-01"
    )[0]
    await _position("TSM", stop_price=95.0, entry_card_id=card.id)
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    (lot,) = lots
    assert (lot.market_value, lot.open_risk, lot.unrealized_r) == (1100.0, 50.0, 2.0)

    await _position("TSM", stop_price=105.0, entry_card_id=card.id)
    raised = await load_valued_lots(_USER, _price)
    assert raised is not None
    assert (raised[0].open_risk, raised[0].unrealized_r) == (0.0, 2.0)


async def test_valued_lots_missing_pieces(db_conn: Any) -> None:
    _add(db_conn, "TSM")
    _add(db_conn, "SPY")
    _add(db_conn, "AAPL", buy_and_hold=1)
    await _card("AMD", entry_price=50.0, stop_price=45.0, target_shares=4)
    await _card("AMZN")
    priced: list[str] = []

    async def _no_price(symbol: str) -> float | None:
        priced.append(symbol)
        return float("nan")

    lots = await load_valued_lots(_USER, _no_price)
    assert lots is not None
    assert priced == ["TSM"]
    values = {
        lot.symbol: (lot.market_value, lot.open_risk, lot.unrealized_r) for lot in lots
    }
    assert values["TSM"] == (None, None, None)
    assert values["AMD"] == (200.0, 20.0, None)
    assert values["AMZN"] == (None, None, None)


async def test_price_failure_is_unknown(db_conn: Any) -> None:
    _add(db_conn, "TSM")

    async def _boom(symbol: str) -> float | None:
        raise RuntimeError("boom")

    assert await load_valued_lots(_USER, _boom) is None


async def test_slot_counts_ignore_pending_records(db_conn: Any) -> None:
    _add(db_conn, "TSM")
    await _card("AMD")
    _send(db_conn, "AMZN")
    assert await load_slot_counts(_USER) == SlotCounts(tier1=1, tier2=0, probe=0)


async def test_has_pending_card() -> None:
    await _card("TSM")
    await _card("AMD", days_ago=5)
    assert await has_pending_card(_USER, " tsm ") is True
    assert await has_pending_card(_USER, "AMD") is False
    with patch.object(
        push_state,
        "get_unconsumed_entry_cards",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        assert await has_pending_card(_USER, "TSM") is None


async def test_mixed_card_tiers_keep_own_tier_when_valued() -> None:
    await _card(
        "TSM",
        channel=push_state.CHANNEL_STAGE0,
        tier="STAGE0_A",
        entry_price=10.0,
        target_shares=10,
    )
    await _card("TSM", tier="TIER1_ATTACK", entry_price=100.0, target_shares=20)
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    assert {(lot.tier, lot.market_value) for lot in lots} == {
        (_PROBE, 100.0),
        (_TIER1, 2000.0),
    }
    # 舊 Tier 1 市值不占 Tier 2 名目額度，改由跨層市值門檻計算
    assert tier2_remaining_budget(lots, 100_000.0, "B") == 100_000.0 * 0.05
    cross = evaluate_cross_tier_risk(lots, 100_000.0)
    assert cross.legacy_tier1_mv_pct == pytest.approx(0.021)
    # 進場檢查仍取受限最多者：探針槽位視為已占用
    assert not (await check_stock_slot(_USER, "NVDA", _PROBE)).allowed


async def test_held_fallback_prefers_tier1_over_probe_when_valued(
    db_conn: Any,
) -> None:
    _add(db_conn, "TSM")
    await _card("TSM", channel=push_state.CHANNEL_STAGE0, tier="STAGE0_A")
    await _card("TSM", tier="TIER1_ATTACK")
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    assert [lot.tier for lot in lots] == [_TIER1]
    assert await load_slot_counts(_USER) == SlotCounts(tier1=1, tier2=0, probe=0)
    assert not (await check_stock_slot(_USER, "NVDA", _PROBE)).allowed


async def test_marked_tier2_lot_is_priced(db_conn: Any) -> None:
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": 10}), buy_and_hold=1)
    await _position("TSM", tier="TIER2_HTF_PROBE", stop_price=95.0)
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    (lot,) = lots
    assert lot.buy_and_hold
    assert (lot.tier, lot.market_value, lot.open_risk) == (_TIER2, 1100.0, 50.0)


async def test_unmirrored_t1_send_has_unknown_value(db_conn: Any) -> None:
    _send(db_conn, "TSM")
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    (lot,) = lots
    assert (lot.symbol, lot.tier) == ("TSM", _TIER1)
    assert (lot.market_value, lot.open_risk, lot.unrealized_r) == (None, None, None)


async def test_short_position_has_no_risk_or_r(db_conn: Any) -> None:
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": -5}))
    await _position("TSM", stop_price=95.0)
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    (lot,) = lots
    assert (lot.market_value, lot.open_risk, lot.unrealized_r) == (-550.0, None, None)


async def test_has_pending_card_sees_unmirrored_t1_send(db_conn: Any) -> None:
    _send(db_conn, "TSM")
    _send(db_conn, "AMD", days_ago=5)
    assert await has_pending_card(_USER, "tsm") is True
    assert await has_pending_card(_USER, "AMD") is False
    with patch.object(
        push_state, "get_t1_p1_sends", side_effect=sqlite3.OperationalError("boom")
    ):
        assert await has_pending_card(_USER, "TSM") is None


async def test_pending_add_on_card_keeps_held_tier_and_counts_value(
    db_conn: Any,
) -> None:
    _add(db_conn, "TSM", metadata=json.dumps({"quantity": 10}))
    await _position("TSM", tier="TIER2_HTF_PROBE", stop_price=95.0)
    await _card(
        "TSM",
        tier="TIER1_ATTACK",
        stage=2,
        entry_price=100.0,
        stop_price=90.0,
        target_shares=4,
    )
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    held, add_on = lots
    assert (held.tier, add_on.tier) == (_TIER2, _TIER2)
    assert not held.pending_add_on
    assert add_on.pending_add_on
    assert (add_on.quantity, add_on.unrealized_r) == (None, None)
    assert (add_on.market_value, add_on.open_risk) == (400.0, 40.0)
    assert tier2_remaining_budget(lots, 100_000.0, "A") == pytest.approx(3_500.0)
    assert await load_slot_counts(_USER) == SlotCounts(tier1=0, tier2=1, probe=0)


async def test_pending_add_on_stop_above_entry_has_zero_risk(db_conn: Any) -> None:
    _add(db_conn, "TSM", buy_and_hold=1)
    await _card("TSM", stage=2, entry_price=100.0, stop_price=105.0, target_shares=4)
    await _card("TSM", stage=3, days_ago=2)
    lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    add_ons = [lot for lot in lots if lot.pending_add_on]
    assert [(a.market_value, a.open_risk) for a in add_ons] == [
        (400.0, 0.0),
        (None, None),
    ]
    assert all(a.buy_and_hold for a in add_ons)


async def test_weakness_flags_require_latest_completed_eval(db_conn: Any) -> None:
    """汰弱旗標只在評估日為最近已收盤交易日時給值。"""
    for symbol in ("AAPL", "AMD", "META"):
        _add(db_conn, symbol)
        await push_state.upsert_engine_position(
            _USER,
            push_state.MODE_DRY_RUN,
            push_state.EnginePosition(
                symbol=symbol,
                channel=push_state.CHANNEL_CH1,
                stage=1,
                shares=5.0,
                avg_cost=10.0,
                capital_pct=1.0,
                breakout_wall=None,
                opened_trade_date="2026-11-02",
            ),
        )
    db_conn.commit()
    mode = push_state.MODE_DRY_RUN
    await push_state.set_space_evaluation(_USER, mode, "META", 2, "2026-12-02")
    await push_state.set_ema8_below_streak(_USER, mode, "AMD", 2, "2026-12-02")
    await push_state.set_space_evaluation(_USER, mode, "AAPL", 5, "2026-12-01")

    async def _price(_symbol: str) -> float:
        return 12.0

    latest = "market_time.get_last_completed_trading_date"
    with patch(latest, return_value="2026-12-02"):
        lots = await load_valued_lots(_USER, _price)
    assert lots is not None
    flags = {
        lot.symbol: (lot.space_exhausted, lot.below_ema8_unreclaimed) for lot in lots
    }
    assert flags == {
        "AAPL": (None, None),
        "AMD": (None, True),
        "META": (True, None),
    }
    assert rank_weakest_tier1(lots) == ("META", "AMD", "AAPL")

    with patch(latest, side_effect=RuntimeError("calendar")):
        lots = await load_valued_lots(_USER, _price)
        decision = await check_stock_slot(_USER, "NVDA")
    assert lots is not None and decision.allowed
    assert all(lot.space_exhausted is None for lot in lots)


# ── 停損來源：引擎停損與實際委託單 ───────────────────────────────────
def _stop(
    symbol: str,
    stop_price: float,
    quantity: float = 10,
    validity: str = "GTC_90",
    order_type: str = "STOP",
    side: str = "SELL",
) -> int:
    return add_active_order(
        _USER,
        symbol,
        quantity,
        order_type,
        validity,
        side=side,
        stop_price=stop_price,
    )


def _held(db_conn: Any, symbol: str = "TSM") -> None:
    _add(db_conn, symbol, metadata=json.dumps({"quantity": 10, "avg_cost": 100.0}))


async def _open_risk() -> float | None:
    async def _quote(_symbol: str) -> float:
        return 110.0

    lots = await load_valued_lots(_USER, _quote)
    assert lots is not None
    (lot,) = lots
    return lot.open_risk


async def test_manual_holding_risk_from_single_covering_stop(db_conn: Any) -> None:
    _held(db_conn)
    assert await _open_risk() is None
    _stop("TSM", 95.0)
    assert await _open_risk() == pytest.approx(50.0)


async def test_locked_stop_has_zero_risk(db_conn: Any) -> None:
    _held(db_conn)
    _stop("TSM", 100.2)
    assert await _open_risk() == 0.0


@pytest.mark.parametrize(
    "orders",
    [
        [{"quantity": 9}],
        [{}, {}],
        [{"validity": "DAY"}],
        [{"order_type": "STOP_LIMIT"}],
        [{"side": "BUY"}],
        [{"stop_price": 0.0}],
    ],
    ids=["partial", "two", "day", "stop-limit", "buy", "no-price"],
)
async def test_unqualified_orders_leave_risk_unknown(
    db_conn: Any, orders: list[dict[str, Any]]
) -> None:
    _held(db_conn)
    for order in orders:
        _stop("TSM", **{"stop_price": 95.0, **order})
    assert await _open_risk() is None


async def test_expired_gtc_order_is_ignored(db_conn: Any) -> None:
    _held(db_conn)
    order_id = _stop("TSM", 95.0)
    await execute_write_async(
        "UPDATE active_orders SET created_at = datetime('now', '-91 days') "
        "WHERE id = ?",
        (order_id,),
    )
    assert await _open_risk() is None


@pytest.mark.parametrize(("order_stop", "risk"), [(90.0, 100.0), (97.0, 50.0)])
async def test_lower_of_engine_and_order_stop_wins(
    db_conn: Any, order_stop: float, risk: float
) -> None:
    _held(db_conn)
    await _position("TSM", stop_price=95.0)
    _stop("TSM", order_stop)
    assert await _open_risk() == pytest.approx(risk)


async def test_unqualified_orders_keep_engine_risk(db_conn: Any) -> None:
    _held(db_conn)
    await _position("TSM", stop_price=95.0)
    _stop("TSM", 90.0, quantity=5)
    _stop("TSM", 90.0, quantity=5)
    assert await _open_risk() == pytest.approx(50.0)


async def test_order_read_failure_is_not_no_order(db_conn: Any) -> None:
    """委託單讀取失敗：即使有引擎停損，風險也是未知並擋下跨層門檻；估值不整批失敗。"""
    _held(db_conn)
    _stop("TSM", 95.0)
    boom = patch.object(
        stock_slot_service,
        "get_user_active_orders",
        side_effect=sqlite3.OperationalError("boom"),
    )
    with boom:
        assert await _open_risk() is None

    await _position("TSM", stop_price=95.0)

    async def _cross() -> CrossTierRisk:
        async def _quote(_symbol: str) -> float:
            return 110.0

        lots = await load_valued_lots(_USER, _quote)
        assert lots is not None
        return evaluate_cross_tier_risk(lots, 100_000.0)

    assert (await _cross()).ok
    with boom:
        assert await _open_risk() is None
        blocked = await _cross()
    assert not blocked.ok
    assert blocked.reasons == ("未保本風險未知",)
    assert blocked.remaining_usd is None


async def test_average_cost_read_failure_leaves_manual_risk_unknown(
    db_conn: Any,
) -> None:
    _held(db_conn)
    _stop("TSM", 95.0)
    with patch.object(
        stock_slot_service, "get_user_holdings", side_effect=ValueError("bad json")
    ):
        assert await _open_risk() is None
