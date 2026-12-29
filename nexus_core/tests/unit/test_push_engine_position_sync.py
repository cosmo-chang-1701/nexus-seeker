"""持倉同步純規劃器（services.push_engine_position_sync）單元測試。"""

from __future__ import annotations

import ast
import pathlib
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from database.push_engine_state import (
    CHANNEL_CH1,
    CHANNEL_CH4,
    CHANNEL_STAGE0,
    SOURCE_ENGINE_P1,
    SOURCE_T1_P1,
    Ch4Meta,
    EnginePosition,
    EntryCard,
    T1P1Send,
)
from services import push_engine_position_sync as sync
from services.push_engine_position_sync import (
    HoldingSnapshot,
    SyncPlan,
    anchor_entry_trade_date,
    plan_position_sync,
)

ET = ZoneInfo("America/New_York")
HOLIDAY = date(2026, 12, 25)
MON = date(2026, 12, 7)
TUE = date(2026, 12, 8)
WED = date(2026, 12, 2)
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
SAT = date(2026, 12, 5)
NONCORE = frozenset({"BOXX", "SQQQ", "SH"})


def trading(d: date) -> bool:
    return d.weekday() < 5 and d != HOLIDAY


def at(d: date, hour: int = 11, minute: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=ET)


def card(
    card_id: int = 1,
    symbol: str = "NVDA",
    channel: str = CHANNEL_CH4,
    stage: int = 0,
    sent: date = THU,
    **kw: Any,
) -> EntryCard:
    base: dict[str, Any] = {
        "symbol": symbol,
        "channel": channel,
        "stage": stage,
        "sent_trade_date": sent.isoformat(),
        "source": SOURCE_ENGINE_P1,
        "ch4_path": "A" if channel == CHANNEL_CH4 else None,
        "entry_price": 50.0,
        "stop_price": 48.5,
        "call_wall_at_entry": 60.0,
        "put_wall_at_entry": 45.0,
        "breakout_wall": 55.0,
        "entry_low": 49.0,
        "id": card_id,
    }
    base.update(kw)
    return EntryCard(**base)


def holding(
    symbol: str = "NVDA",
    qty: Optional[float] = 30.0,
    avg: Optional[float] = 50.0,
    acquired: Optional[str] = THU.isoformat(),
) -> HoldingSnapshot:
    return HoldingSnapshot(symbol, qty, avg, acquired)


def position(**kw: Any) -> EnginePosition:
    base: dict[str, Any] = {
        "symbol": "NVDA",
        "channel": CHANNEL_CH4,
        "stage": None,
        "shares": 30.0,
        "avg_cost": 50.0,
        "capital_pct": None,
        "breakout_wall": 55.0,
        "opened_trade_date": THU.isoformat(),
        "ch4_path": "A",
        "stop_price": 48.5,
        "call_wall_at_entry": 60.0,
        "put_wall_at_entry": 45.0,
        "entry_low": 49.0,
        "source": SOURCE_ENGINE_P1,
        "entry_card_id": 1,
        "breakeven_notified_date": "2026-12-03",
    }
    base.update(kw)
    return EnginePosition(**base)


def plan(
    holdings: list[HoldingSnapshot],
    positions: Optional[list[EnginePosition]] = None,
    cards: Optional[list[EntryCard]] = None,
    now: Optional[datetime] = None,
    **kw: Any,
) -> SyncPlan:
    args: dict[str, Any] = {
        "existing_ch4_meta": frozenset(),
        "excluded_symbols": NONCORE,
        "now_et": now or at(THU),
        "is_trading_day": trading,
    }
    args.update(kw)
    return plan_position_sync(holdings, positions or [], cards or [], **args)


# ── anchor_entry_trade_date ────────────────────────────────────────────


def test_anchor_saturday_goes_back_to_friday() -> None:
    assert anchor_entry_trade_date(SAT.isoformat(), at(MON), trading) == FRI


def test_anchor_missing_before_open_is_previous_trading_day() -> None:
    assert anchor_entry_trade_date(None, at(MON, 8, 0), trading) == FRI


def test_anchor_future_date_falls_back() -> None:
    assert anchor_entry_trade_date("2026-12-20", at(THU), trading) == THU


def test_anchor_garbage_and_non_string_fall_back() -> None:
    assert anchor_entry_trade_date("not-a-date", at(THU), trading) == THU
    assert anchor_entry_trade_date(12345, at(THU), trading) == THU


def test_anchor_uses_first_ten_chars_and_skips_holiday() -> None:
    assert anchor_entry_trade_date(
        "2026-12-25 10:00:00", at(date(2026, 12, 28)), trading
    ) == date(2026, 12, 24)


# ── 建立持倉 ───────────────────────────────────────────────────────────


def test_new_ch4_holding_maps_all_fields_and_meta() -> None:
    result = plan([holding()], cards=[card()])
    assert result.upserts == (
        EnginePosition(
            symbol="NVDA",
            channel=CHANNEL_CH4,
            stage=None,
            shares=30.0,
            avg_cost=50.0,
            capital_pct=None,
            breakout_wall=55.0,
            opened_trade_date=THU.isoformat(),
            ch4_path="A",
            stop_price=48.5,
            call_wall_at_entry=60.0,
            put_wall_at_entry=45.0,
            entry_low=49.0,
            source=SOURCE_ENGINE_P1,
            entry_card_id=1,
            position_tier="TIER1_ATTACK",
        ),
    )
    assert result.new_ch4_meta == (
        Ch4Meta(symbol="NVDA", stop_price=48.5, breakeven_locked=False),
    )
    assert result.consumed_card_ids == (1,)
    assert result.unattributed == ()


@pytest.mark.parametrize(
    "card_tier,expected",
    [("TIER2_HTF_PROBE", "TIER2_HTF_PROBE"), (None, "TIER1_ATTACK")],
)
def test_new_position_takes_card_tier_or_channel_default(
    card_tier: Optional[str], expected: str
) -> None:
    result = plan([holding()], cards=[card(position_tier=card_tier)])
    assert [p.position_tier for p in result.upserts] == [expected]


def test_card_sent_previous_trading_day_is_attributed() -> None:
    result = plan([holding(acquired=THU.isoformat())], cards=[card(sent=WED)])
    assert [p.symbol for p in result.upserts] == ["NVDA"]


def test_card_two_trading_days_before_is_unattributed() -> None:
    result = plan(
        [holding(acquired=FRI.isoformat())],
        cards=[card(sent=WED)],
        now=at(FRI),
    )
    assert result.upserts == ()
    assert result.unattributed == ("NVDA",)
    assert result.consumed_card_ids == ()


def test_saturday_acquired_anchors_to_friday_and_friday_card_attributed() -> None:
    result = plan(
        [holding(acquired=SAT.isoformat())],
        cards=[card(sent=FRI)],
        now=at(MON),
    )
    assert len(result.upserts) == 1
    assert result.upserts[0].opened_trade_date == FRI.isoformat()


def test_missing_acquired_at_monday_premarket_anchors_previous_friday() -> None:
    result = plan(
        [holding(acquired=None)],
        cards=[card(sent=FRI)],
        now=at(MON, 8, 0),
    )
    assert len(result.upserts) == 1
    assert result.upserts[0].opened_trade_date == FRI.isoformat()


def test_acquired_before_card_date_is_unattributed() -> None:
    result = plan([holding(acquired=WED.isoformat())], cards=[card(sent=THU)])
    assert result.upserts == ()
    assert result.unattributed == ("NVDA",)


def test_future_acquired_uses_fallback_anchor() -> None:
    result = plan([holding(acquired="2027-01-05")], cards=[card(sent=THU)])
    assert len(result.upserts) == 1
    assert result.upserts[0].opened_trade_date == THU.isoformat()


@pytest.mark.parametrize("symbol", ["BOXX", "SQQQ", "SH"])
def test_non_core_holdings_never_create_positions(symbol: str) -> None:
    result = plan([holding(symbol)], cards=[card(symbol=symbol)])
    assert result.upserts == ()
    assert result.unattributed == ()
    assert result.consumed_card_ids == ()


def test_zero_avg_cost_becomes_none_never_zero() -> None:
    result = plan([holding(avg=0.0)], cards=[card()])
    assert result.upserts[0].avg_cost is None


def test_nan_avg_cost_becomes_none() -> None:
    result = plan([holding(avg=float("nan"))], cards=[card()])
    assert result.upserts[0].avg_cost is None


def test_later_sent_date_wins_then_higher_id() -> None:
    older = card(card_id=5, sent=WED, stop_price=40.0)
    newer = card(card_id=2, sent=THU, stop_price=41.0)
    result = plan([holding(acquired=THU.isoformat())], cards=[older, newer])
    assert result.upserts[0].entry_card_id == 2
    same_a = card(card_id=3, sent=THU, stop_price=42.0)
    same_b = card(card_id=9, sent=THU, stop_price=43.0)
    result = plan([holding()], cards=[same_a, same_b])
    assert result.upserts[0].entry_card_id == 9


def test_existing_ch4_meta_is_not_recreated() -> None:
    result = plan([holding()], cards=[card()], existing_ch4_meta=frozenset({"NVDA"}))
    assert len(result.upserts) == 1
    assert result.new_ch4_meta == ()


def test_stage0_and_ch1_stage_mapping() -> None:
    s0 = plan(
        [holding("AMD")],
        cards=[card(symbol="AMD", channel=CHANNEL_STAGE0, stage=0)],
    )
    assert s0.upserts[0].stage == 0
    c1 = plan(
        [holding("AMD")],
        cards=[card(symbol="AMD", channel=CHANNEL_CH1, stage=2)],
    )
    assert c1.upserts[0].stage == 2


def test_symbols_are_case_normalised() -> None:
    result = plan([holding("nvda")], cards=[card(symbol="nvda")])
    assert [p.symbol for p in result.upserts] == ["NVDA"]


def test_protective_stop_applies_to_new_position_and_meta() -> None:
    result = plan(
        [holding(avg=50.0)],
        cards=[card()],
        protective_stops={"NVDA": 50.2},
    )
    assert result.upserts[0].stop_price == 50.2
    assert result.new_ch4_meta == (
        Ch4Meta(symbol="NVDA", stop_price=50.2, breakeven_locked=True),
    )


# ── 既有持倉 ───────────────────────────────────────────────────────────


def test_share_decrease_keeps_every_other_field() -> None:
    existing = position(shares=30.0)
    result = plan([holding(qty=20.0)], [existing], known_cards={1: card(card_id=1)})
    assert result.upserts == (replace(existing, shares=20.0),)
    kept = result.upserts[0]
    assert kept.entry_card_id == 1
    assert kept.stop_price == 48.5
    assert kept.breakeven_notified_date == "2026-12-03"


def test_avg_cost_change_updates_and_missing_avg_keeps_existing() -> None:
    existing = position()
    changed = plan([holding(avg=51.0)], [existing])
    assert changed.upserts == (replace(existing, avg_cost=51.0),)
    kept = plan([holding(qty=20.0, avg=0.0)], [existing])
    assert kept.upserts == (replace(existing, shares=20.0),)


def test_absent_holding_removes() -> None:
    result = plan([], [position()])
    assert result.removals == ("NVDA",)


def test_zero_quantity_removes() -> None:
    assert plan([holding(qty=0.0)], [position()]).removals == ("NVDA",)


def test_negative_quantity_removes_tracked_and_never_creates() -> None:
    assert plan([holding(qty=-10.0)], [position()]).removals == ("NVDA",)
    created = plan([holding(qty=-10.0)], cards=[card()])
    assert created.upserts == ()
    assert created.unattributed == ()


@pytest.mark.parametrize("qty", [None, float("nan")])
def test_unknown_quantity_is_skipped_without_change(qty: Optional[float]) -> None:
    result = plan([holding(qty=qty)], [position()])
    assert result.skipped_unknown == ("NVDA",)
    assert result.is_empty
    created = plan([holding(qty=qty)], cards=[card()])
    assert created.upserts == ()
    assert created.consumed_card_ids == ()


def test_ch1_add_on_raises_stage_and_consumes_card() -> None:
    existing = position(
        channel=CHANNEL_CH1, stage=1, shares=30.0, ch4_path=None, entry_card_id=1
    )
    stage2 = card(card_id=7, channel=CHANNEL_CH1, stage=2, sent=THU)
    result = plan([holding(qty=70.0)], [existing], cards=[stage2])
    assert len(result.upserts) == 1
    assert result.upserts[0].stage == 2
    assert result.upserts[0].shares == 70.0
    assert result.consumed_card_ids == (7,)
    assert result.upserts[0].breakeven_notified_date is None


@pytest.mark.parametrize(
    ("tier", "expected"),
    [
        ("TIER2_HTF_PROBE", "TIER1_ATTACK"),
        ("TIER1_ATTACK", "TIER1_ATTACK"),
        ("STAGE0_A", "STAGE0_A"),
    ],
)
def test_consumed_add_on_card_upgrades_only_tier2(tier: str, expected: str) -> None:
    existing = position(channel=CHANNEL_CH1, stage=1, ch4_path=None, position_tier=tier)
    stage2 = card(card_id=7, channel=CHANNEL_CH1, stage=2, sent=THU)
    (updated,) = plan([holding(qty=70.0)], [existing], cards=[stage2]).upserts
    assert (updated.stage, updated.position_tier) == (2, expected)


@pytest.mark.parametrize(
    "cards",
    [
        [],
        [card(card_id=7, channel=CHANNEL_CH1, stage=1, sent=THU)],
        [card(card_id=7, channel=CHANNEL_CH1, stage=2, sent=WED - timedelta(days=7))],
    ],
)
def test_tier2_share_increase_without_add_on_card_stays_tier2(
    cards: list[EntryCard],
) -> None:
    existing = position(
        channel=CHANNEL_CH1, stage=1, ch4_path=None, position_tier="TIER2_HTF_PROBE"
    )
    result = plan([holding(qty=70.0)], [existing], cards=cards)
    (updated,) = result.upserts
    assert (updated.shares, updated.stage) == (70.0, 1)
    assert updated.position_tier == "TIER2_HTF_PROBE"
    assert result.consumed_card_ids == ()


def test_ch1_share_increase_without_stage_advance_keeps_breakeven_date() -> None:
    existing = position(channel=CHANNEL_CH1, stage=1, ch4_path=None)
    result = plan([holding(qty=70.0)], [existing], cards=[])
    assert result.upserts[0].stage == 1
    assert result.upserts[0].breakeven_notified_date == "2026-12-03"


@pytest.mark.parametrize(
    ("source", "wall"), [(SOURCE_T1_P1, None), (SOURCE_ENGINE_P1, 60.0)]
)
def test_new_position_call_wall_depends_on_card_source(
    source: str, wall: Optional[float]
) -> None:
    result = plan(
        [holding()], cards=[card(channel=CHANNEL_CH1, stage=1, source=source)]
    )
    assert result.upserts[0].call_wall_at_entry == wall
    assert result.upserts[0].stop_price == 48.5


def test_ch1_add_on_ignores_non_higher_stage_and_unchanged_shares() -> None:
    existing = position(channel=CHANNEL_CH1, stage=2, ch4_path=None)
    same = card(card_id=7, channel=CHANNEL_CH1, stage=2)
    assert plan([holding(qty=70.0)], [existing], cards=[same]).consumed_card_ids == ()
    stage3 = card(card_id=8, channel=CHANNEL_CH1, stage=3)
    flat = plan([holding(qty=30.0)], [existing], cards=[stage3])
    assert flat.consumed_card_ids == ()


def test_idempotent_after_apply() -> None:
    cards = [card()]
    first = plan([holding()], cards=cards)
    created = list(first.upserts)
    metas = {m.symbol: m for m in first.new_ch4_meta}
    remaining = [c for c in cards if c.id not in first.consumed_card_ids]
    second = plan(
        [holding()],
        created,
        remaining,
        existing_ch4_meta=frozenset(metas),
        ch4_meta_by_symbol=metas,
    )
    assert second.is_empty


# ── 停損更新 ───────────────────────────────────────────────────────────


def _meta(stop: float, locked: bool = False) -> Ch4Meta:
    return Ch4Meta(
        symbol="NVDA",
        stop_price=stop,
        breakeven_locked=locked,
        high_price_bridge=77.0,
        catalyst_summary="催化劑",
    )


def test_protective_stop_raises_stop_and_locks_only_at_breakeven() -> None:
    existing = position(stop_price=48.5)
    below = plan(
        [holding()],
        [existing],
        protective_stops={"NVDA": 50.0},
        existing_ch4_meta=frozenset({"NVDA"}),
        ch4_meta_by_symbol={"NVDA": _meta(48.5)},
    )
    assert below.upserts[0].stop_price == 50.0
    assert below.new_ch4_meta[0].stop_price == 50.0
    assert below.new_ch4_meta[0].breakeven_locked is False  # 50.0 < 50.1
    at_line = plan(
        [holding()],
        [existing],
        protective_stops={"NVDA": 50.1},
        existing_ch4_meta=frozenset({"NVDA"}),
        ch4_meta_by_symbol={"NVDA": _meta(48.5)},
    )
    assert at_line.new_ch4_meta[0].breakeven_locked is True
    assert at_line.new_ch4_meta[0].high_price_bridge == 77.0
    assert at_line.new_ch4_meta[0].catalyst_summary == "催化劑"


def test_removing_order_unlocks_and_restores_card_stop() -> None:
    existing = position(stop_price=50.1)
    result = plan(
        [holding()],
        [existing],
        known_cards={1: card(card_id=1, stop_price=48.5, consumed_at="x")},
        existing_ch4_meta=frozenset({"NVDA"}),
        ch4_meta_by_symbol={"NVDA": _meta(50.1, locked=True)},
    )
    assert result.upserts[0].stop_price == 48.5
    assert result.new_ch4_meta[0].stop_price == 48.5
    assert result.new_ch4_meta[0].breakeven_locked is False


def test_missing_card_keeps_current_stop() -> None:
    existing = position(stop_price=47.0)
    result = plan([holding()], [existing])
    assert result.upserts == ()


def test_no_lock_without_avg_cost() -> None:
    existing = position(avg_cost=None, stop_price=48.5)
    result = plan(
        [holding(avg=None)],
        [existing],
        protective_stops={"NVDA": 60.0},
        existing_ch4_meta=frozenset({"NVDA"}),
        ch4_meta_by_symbol={"NVDA": _meta(48.5)},
    )
    assert result.new_ch4_meta[0].breakeven_locked is False


# ── 進場日更正與移除時撤銷消化 ─────────────────────────────────────────


def test_acquired_at_change_reanchors_opened_trade_date() -> None:
    existing = position(opened_trade_date=THU.isoformat())
    result = plan([holding(acquired=WED.isoformat())], [existing])
    assert result.upserts == (replace(existing, opened_trade_date=WED.isoformat()),)


def test_missing_or_bad_acquired_at_never_changes_opened_date() -> None:
    existing = position(opened_trade_date=WED.isoformat())
    for acquired in (None, "garbage", "2027-01-05"):
        result = plan([holding(acquired=acquired)], [existing])
        assert result.upserts == ()


def test_removal_inside_window_unconsumes_card() -> None:
    existing = position()
    known = {1: card(card_id=1, sent=THU, consumed_at="x")}
    result = plan([], [existing], known_cards=known, now=at(FRI))
    assert result.removals == ("NVDA",)
    assert result.unconsume_card_ids == (1,)


def test_removal_outside_window_keeps_card_consumed() -> None:
    existing = position()
    known = {1: card(card_id=1, sent=WED, consumed_at="x")}
    result = plan([], [existing], known_cards=known, now=at(FRI))
    assert result.removals == ("NVDA",)
    assert result.unconsume_card_ids == ()


def test_readd_after_unconsume_is_attributed_again() -> None:
    uncon = card(card_id=1, sent=THU)
    result = plan([holding(acquired=FRI.isoformat())], cards=[uncon], now=at(FRI))
    assert len(result.upserts) == 1


def test_module_does_not_import_cogs() -> None:
    path = pathlib.Path(sync.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("cogs")
        elif isinstance(node, ast.Import):
            assert all(not a.name.startswith("cogs") for a in node.names)


def test_new_ch4_position_recomputes_stale_existing_meta_on_creation() -> None:
    stale = Ch4Meta(
        symbol="NVDA",
        stop_price=10.0,
        breakeven_locked=True,
        high_price_bridge=77.0,
        catalyst_summary="舊催化劑",
    )
    result = plan(
        [holding()],
        cards=[card()],
        existing_ch4_meta=frozenset({"NVDA"}),
        ch4_meta_by_symbol={"NVDA": stale},
    )
    assert len(result.upserts) == 1
    assert result.new_ch4_meta == (
        Ch4Meta(
            symbol="NVDA",
            stop_price=48.5,
            breakeven_locked=False,
            high_price_bridge=77.0,
            catalyst_summary="舊催化劑",
        ),
    )


_PS = "services.push_engine_position_sync.push_state"


def _manager(**mocks: AsyncMock) -> MagicMock:
    manager = MagicMock()
    for name, mock in mocks.items():
        manager.attach_mock(mock, name)
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing", ["unconsume_entry_card", "remove_ch4_meta", "remove_cc_flag"]
)
async def test_apply_removal_failure_keeps_position_for_retry(failing: str) -> None:
    mocks = {
        name: AsyncMock(return_value=1)
        for name in (
            "unconsume_entry_card",
            "remove_ch4_meta",
            "remove_cc_flag",
            "remove_engine_position",
        )
    }
    mocks[failing] = AsyncMock(side_effect=RuntimeError("db"))
    manager = _manager(**mocks)
    plan_ = SyncPlan(removals=("NVDA",), unconsume_card_ids=(7,))
    with patch.multiple(_PS, **mocks):
        with pytest.raises(RuntimeError):
            await sync.apply_position_sync(1, "DRY_RUN", plan_)
    mocks["remove_engine_position"].assert_not_awaited()
    order = ["unconsume_entry_card", "remove_ch4_meta", "remove_cc_flag"]
    called = [c[0] for c in manager.mock_calls]
    assert called == order[: order.index(failing) + 1]


@pytest.mark.asyncio
async def test_apply_removal_success_order() -> None:
    mocks = {
        name: AsyncMock(return_value=1)
        for name in (
            "upsert_engine_position",
            "upsert_ch4_meta",
            "mark_entry_card_consumed",
            "unconsume_entry_card",
            "remove_ch4_meta",
            "remove_cc_flag",
            "remove_engine_position",
        )
    }
    manager = _manager(**mocks)
    plan_ = SyncPlan(
        upserts=(
            EnginePosition(
                symbol="AAPL",
                channel=CHANNEL_CH4,
                stage=None,
                shares=1.0,
                avg_cost=1.0,
                capital_pct=None,
                breakout_wall=None,
                opened_trade_date="2026-12-03",
            ),
        ),
        new_ch4_meta=(Ch4Meta(symbol="AAPL", stop_price=1.0, breakeven_locked=False),),
        consumed_card_ids=(1,),
        unconsume_card_ids=(2,),
        removals=("NVDA",),
    )
    with patch.multiple(_PS, **mocks):
        await sync.apply_position_sync(1, "DRY_RUN", plan_)
    assert [c[0] for c in manager.mock_calls] == [
        "upsert_engine_position",
        "upsert_ch4_meta",
        "mark_entry_card_consumed",
        "unconsume_entry_card",
        "remove_ch4_meta",
        "remove_cc_flag",
        "remove_engine_position",
    ]


@pytest.mark.asyncio
async def test_mirror_cc_flags_skips_unchanged_flags() -> None:
    set_cc = AsyncMock()
    with patch.multiple(
        _PS,
        get_cc_flags=MagicMock(return_value={"NVDA": True, "AMD": False}),
        set_cc_flag=set_cc,
    ):
        await sync.mirror_cc_flags(
            1,
            "DRY_RUN",
            {"NVDA": True, "AMD": False, "TSM": True, "AAPL": False, "X": None},
            ["NVDA", "AMD", "TSM", "AAPL", "X"],
        )
    assert [(c.args[2], c.args[3]) for c in set_cc.await_args_list] == [
        ("TSM", True),
        ("AAPL", False),
    ]
    set_cc.reset_mock()
    with patch.multiple(
        _PS,
        get_cc_flags=MagicMock(return_value={"NVDA": True}),
        set_cc_flag=set_cc,
    ):
        await sync.mirror_cc_flags(1, "DRY_RUN", {"NVDA": False}, ["NVDA"])
    set_cc.assert_awaited_once()


@pytest.mark.asyncio
async def test_mirror_cc_flags_read_failure_writes_nothing() -> None:
    set_cc = AsyncMock()
    with patch.multiple(
        _PS,
        get_cc_flags=MagicMock(side_effect=RuntimeError("db")),
        set_cc_flag=set_cc,
    ):
        with pytest.raises(RuntimeError):
            await sync.mirror_cc_flags(1, "DRY_RUN", {"NVDA": True}, ["NVDA"])
    set_cc.assert_not_awaited()


def _send(symbol: str, sent: str) -> T1P1Send:
    return T1P1Send(symbol, sent, 10.0, 11.0)


@pytest.mark.asyncio
async def test_mirror_t1_sends_skips_existing_ledger_keys() -> None:
    insert = AsyncMock(return_value=True)
    get_keys = MagicMock(return_value={("NVDA", "CH1", 1, "2026-12-03")})
    with patch.multiple(
        _PS, get_entry_card_keys=get_keys, insert_entry_card_if_absent=insert
    ):
        await sync.mirror_t1_sends(
            1, "DRY_RUN", [_send("nvda", "2026-12-03"), _send("AMD", "2026-12-02")]
        )
    get_keys.assert_called_once_with(1, "DRY_RUN", "2026-12-02")
    assert [c.args[2].symbol for c in insert.await_args_list] == ["AMD"]
    assert insert.await_args_list[0].args[2].position_tier == "TIER1_ATTACK"


@pytest.mark.asyncio
async def test_mirror_t1_sends_read_failure_writes_nothing() -> None:
    insert = AsyncMock(return_value=True)
    with patch.multiple(
        _PS,
        get_entry_card_keys=MagicMock(side_effect=RuntimeError("db")),
        insert_entry_card_if_absent=insert,
    ):
        with pytest.raises(RuntimeError):
            await sync.mirror_t1_sends(1, "DRY_RUN", [_send("NVDA", "2026-12-03")])
    insert.assert_not_awaited()
