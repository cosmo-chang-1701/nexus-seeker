"""單元測試：T+1 准入卡的 MDD 降檔與資金規則接線。"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from database.connection import execute_write_async
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import (
    T1Card,
    build_t1_card,
    evaluate_t1_entry_gates,
    plan_t1_funding,
)
from services.wall_break_entry_service import build_t1_user_card
from tests.unit.test_wall_break_entry import (
    NOW,
    STRUCTURE,
    account,
    card_text,
    funding_sources,
    inputs,
    t1_snapshot,
)

_UID = 7
_MDD = "services.mdd_guard_service.get_effective_mdd_view"
_HELD = "services.wall_break_entry_service.get_holding_quantities_strict"
_SENT = "services.wall_break_entry_service._read_p1_symbols"


def _inputs_at(spot: float) -> Any:
    return inputs(
        spot=spot,
        new_call_wall=spot * 1.06,
        atr_15m=spot * 0.008,
        gamma_flip=spot * 0.95,
        pin_magnet=spot * 1.01,
        old_wall=spot * 0.99,
        max_pain=spot * 0.98,
    )


def _card(spot: float = 100.0, stage1: int = 30, **acc: Any) -> T1Card:
    decision = evaluate_t1_entry_gates(_inputs_at(spot))
    assert decision.all_passed
    funding, reasons = plan_t1_funding(decision, account(**acc))
    return build_t1_card(
        STRUCTURE,
        decision,
        funding,
        reasons,
        NOW,
        0,
        has_long_stopout_today=False,
        stage1_shares=stage1,
        shared_trades_today=0,
    )


def _blocked(card: T1Card, expected: str) -> None:
    assert card.tier == "P2"
    assert any(expected in line for line in card.body_lines), card.body_lines


def test_normal_one_slot_used_p1() -> None:
    card = _card(ch1_slots_used=1)
    assert card.tier == "P1"
    assert "右側第一段 30%" in card.title
    assert "30 股" in card.body_lines[0]
    for part in ("MDD 等級：正常", "Tier 1 槽位 2/2", "BOXX＋現金"):
        assert part in card.body_lines[4]


def test_slots_full_blocks() -> None:
    _blocked(_card(ch1_slots_used=2), "資金閘門：Tier 1 槽位已滿 2/2")


def test_boxx_floor_blocks_with_suggestion() -> None:
    card = _card(boxx_shares=540.0)
    _blocked(card, "可動用資金不足")
    _blocked(card, "可改以 20 股建倉")


def test_full_lot_over_conservative_cap_blocks() -> None:
    _blocked(_card(spot=225.15), "超過 15% 上限")


def test_full_lot_exact_conservative_cap_passes() -> None:
    assert _card(spot=225.0).tier == "P1"


def test_yellow_downsizes() -> None:
    card = _card(stage1=15, mdd_level="YELLOW_COOLDOWN")
    assert card.tier == "P1"
    assert "右側第一段 15%" in card.title
    assert "目標百股 15% = 15 股" in card.body_lines[0]
    assert "MDD 等級：黃燈降檔 首段 15 股・單槽" in card.body_lines[4]
    assert "Tier 1 槽位 1/1" in card.body_lines[4]


def test_yellow_single_slot_full() -> None:
    card = _card(stage1=15, mdd_level="YELLOW_COOLDOWN", ch1_slots_used=1)
    _blocked(card, "Tier 1 槽位已滿 1/1")
    assert "右側 15% 第一段（上限 15 股）" in card.unlock_lines[0]


@pytest.mark.parametrize(
    "acc,expected",
    [
        ({"mdd_level": "RED_LOCKOUT"}, "MDD 紅燈鎖定：禁止新倉"),
        ({"mdd_level": None}, "MDD 狀態未知（fail-closed）"),
        ({"ch1_slots_used": None}, "Tier 1 槽位數未知（fail-closed）"),
    ],
)
def test_mdd_and_slot_blocks(acc: dict[str, Any], expected: str) -> None:
    _blocked(_card(**acc), expected)


def test_mid_price_tag() -> None:
    tag = "中價位效率標的（$150–$265）"
    assert tag in card_text(_card(spot=200.0))
    other = _card(spot=300.0, nav=250000.0)
    assert other.tier == "P1" and tag not in card_text(other)


# ------------------------------------------------------------------ 服務接線


@pytest.fixture(autouse=True)
def _funding_sources() -> Any:
    with funding_sources():
        yield


@pytest.fixture
async def clean_db(db_conn: Any) -> Any:
    async def _clean() -> None:
        await execute_write_async("DELETE FROM wall_break_t1_sent")
        await execute_write_async("DELETE FROM wall_break_events")
        await execute_write_async("DELETE FROM assets WHERE user_id = ?", (_UID,))
        await execute_write_async(
            "DELETE FROM mdd_guard_state WHERE user_id = ?", (_UID,)
        )

    await _clean()
    yield
    await _clean()


async def _hold(*symbols: str) -> None:
    for symbol in symbols:
        await execute_write_async(
            "INSERT INTO assets (user_id, symbol, context_type, metadata) "
            "VALUES (?, ?, 'HOLDING', ?)",
            (_UID, symbol, '{"quantity": 30}'),
        )


async def _sent_p1(event_id: int, symbol: Optional[str]) -> None:
    if symbol is not None:
        await execute_write_async(
            "INSERT INTO wall_break_events "
            "(id, symbol, trade_date, direction, trigger_kind, bar_time, "
            "anchor_trade_date, old_wall, close, verdict, label, gates_json) VALUES "
            "(?, ?, '2026-11-20', 'BREAKOUT', 'CLOSE_BEYOND', 'x', "
            "'2026-11-19', 99.0, 100.0, 'CANDIDATE', 'x', '[]')",
            (event_id, symbol),
        )
    await execute_write_async(
        "INSERT INTO wall_break_t1_sent (event_id, user_id, tier, sent_et_date) "
        "VALUES (?, ?, 'P1', '2026-11-20')",
        (event_id, _UID),
    )


async def _service_card() -> T1Card:
    decision = evaluate_t1_entry_gates(inputs())
    snap = t1_snapshot({"ABC": 0.0})
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    return await build_t1_user_card(
        None,
        _UID,
        "ABC",
        {"trade_date": "2026-11-30", "old_wall": 99.0},
        metrics,
        decision,
        NOW,
        0,
        has_long_stopout_today=False,
        account=snap,
        shared_trades_today=0,
    )


async def test_service_no_mdd_row_is_normal_p1(clean_db: None) -> None:
    card = await _service_card()
    assert card.tier == "P1"
    assert "MDD 等級：正常" in card.body_lines[4]
    assert "Tier 1 槽位 1/2" in card.body_lines[4]


async def test_service_mdd_failure_fail_closed(clean_db: None) -> None:
    with patch(_MDD, new=AsyncMock(side_effect=RuntimeError("db"))):
        card = await _service_card()
    _blocked(card, "MDD 狀態未知（fail-closed）")


async def test_service_core_holdings_do_not_use_slots(clean_db: None) -> None:
    await _hold("AAA", "BBB", "CCC")
    card = await _service_card()
    assert card.tier == "P1"
    assert "Tier 1 槽位 1/2" in card.body_lines[4]


async def test_service_two_held_p1_symbols_block(clean_db: None) -> None:
    await _hold("AAA", "BBB")
    await _sent_p1(1, "AAA")
    await _sent_p1(2, "BBB")
    _blocked(await _service_card(), "Tier 1 槽位已滿 2/2")


async def test_service_sold_p1_symbol_frees_slot(clean_db: None) -> None:
    await _hold("AAA")
    await _sent_p1(1, "AAA")
    await _sent_p1(2, "BBB")
    card = await _service_card()
    assert card.tier == "P1"
    assert "Tier 1 槽位 2/2" in card.body_lines[4]


async def test_service_resent_symbol_counted_once(clean_db: None) -> None:
    await _hold("AAA")
    await _sent_p1(1, "AAA")
    await execute_write_async(
        "INSERT INTO wall_break_events "
        "(id, symbol, trade_date, direction, trigger_kind, bar_time, "
        "anchor_trade_date, old_wall, close, verdict, label, gates_json) VALUES "
        "(2, 'AAA', '2026-11-23', 'BREAKOUT', 'CLOSE_BEYOND', 'x', "
        "'2026-11-20', 99.0, 100.0, 'CANDIDATE', 'x', '[]')"
    )
    await _sent_p1(2, None)
    card = await _service_card()
    assert card.tier == "P1"
    assert "Tier 1 槽位 2/2" in card.body_lines[4]


async def test_service_orphan_record_with_holdings_unknown(clean_db: None) -> None:
    await _hold("AAA")
    await _sent_p1(99, None)
    _blocked(await _service_card(), "Tier 1 槽位數未知（fail-closed）")


@pytest.mark.parametrize("target", [_SENT, _HELD])
async def test_service_slot_read_failure_fail_closed(
    clean_db: None, target: str
) -> None:
    await _sent_p1(1, "AAA")
    with patch(target, side_effect=RuntimeError("db")):
        card = await _service_card()
    _blocked(card, "Tier 1 槽位數未知（fail-closed）")


_FULL = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH")


async def test_service_eight_counted_holdings_is_p2(clean_db: None) -> None:
    await _hold(*_FULL)
    card = await _service_card()
    _blocked(card, "全帳戶個股已達 8/8 硬頂")
    assert card.funding is None


async def test_service_seven_counted_holdings_is_p1(clean_db: None) -> None:
    await _hold(*_FULL[:7])
    assert (await _service_card()).tier == "P1"


async def test_service_buy_and_hold_holding_not_counted(clean_db: None) -> None:
    await _hold(*_FULL)
    await execute_write_async(
        "UPDATE assets SET buy_and_hold = 1 WHERE user_id = ? AND symbol = ?",
        (_UID, "EEE"),
    )
    assert (await _service_card()).tier == "P1"
