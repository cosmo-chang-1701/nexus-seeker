"""單元測試：進場股數的主題／板塊額度、Tier 2 跨層門檻與遲滯警戒態接線。

相關性額度走真實的 `check_correlation_room`，只替換持倉估值與分類兩個讀取來源。
"""

from __future__ import annotations

import math
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Optional, cast
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from cogs.trading import push_engine_tier2 as tier2
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import TIER_CAUTION
from market_analysis.push_engine.correlation_caps import (
    CorrelationLot,
    CorrelationRoom,
    evaluate_correlation_room,
)
from market_analysis.push_engine.entry_sizing import SizingLimits, size_entry
from market_analysis.push_engine.position_tiers import (
    PositionTier,
    StockHolding,
    size_tier2_order,
)
from market_analysis.push_engine.regime_overlay import apply_regime_state
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.regime_hysteresis import RegimeStateSnapshot
from market_analysis.spx_flip_buffer import BufferResolution
from market_analysis.wall_break_entry import (
    evaluate_t1_entry_gates,
    plan_t1_funding,
)
from services import wall_break_entry_service as t1_service
from services.stock_classification_service import StockClassification
from services.stock_correlation_service import check_correlation_room
from tests.unit.test_push_engine_ch1_add_on import AddOnEnv, add_on
from tests.unit.test_push_engine_ch2_ch3_wiring import _ch3_entry_snapshot
from tests.unit.test_push_engine_dry_run import (
    INPUTS_B,
    M,
    at,
    h,
    regime_inputs,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    _GREEN_HY,
    WED,
    Ch1Harness,
    N,
    c,
    evaluation,
    run,
)
from tests.unit.test_push_engine_entry_card_ledger import _drive
from tests.unit.test_push_engine_tier2_entry import T2, _lot, _tick, clean_rows, t
from tests.unit.test_wall_break_entry import (
    STRUCTURE,
    account,
    card_for,
    gate,
    inputs,
    regime,
)

__all__ = ["c", "clean_rows", "h", "t"]

_S = "services.stock_correlation_service"
NAV = 100000.0
SEMIS = ("AMD", "AVGO", "TSM", "MU", "NVDA")
THEME_LABEL = "細分主題剩餘額度"
SECTOR_LABEL = "GICS 大板塊剩餘額度"


def _held(symbol: str, value: float, quantity: Optional[float] = 1.0) -> StockHolding:
    return StockHolding(
        symbol=symbol,
        tier=PositionTier.TIER1_ATTACK,
        quantity=quantity,
        market_value=value,
        open_risk=0.0,
    )


@dataclass
class Book:
    """相關性服務看到的持倉與分類；`cards` 為本輪已記帳的進場卡。"""

    lots: Optional[list[StockHolding]] = field(default_factory=list)
    classified: bool = True
    cards: list[push_state.EntryCard] = field(default_factory=list)

    async def load(self, user_id: int, price_of: Any) -> Any:
        if self.lots is None:
            return None
        pending = [
            _held(card.symbol, card.target_shares * card.entry_price, None)
            for card in self.cards
            if card.target_shares is not None and card.entry_price is not None
        ]
        return (*self.lots, *pending)

    async def classify(self, symbols: Any) -> dict[str, StockClassification]:
        if not self.classified:
            return {}
        result: dict[str, StockClassification] = {}
        for symbol in symbols:
            theme = "Semiconductors" if symbol in SEMIS else f"Theme-{symbol}"
            result[symbol] = StockClassification(symbol, theme, "Technology", "STATIC")
        return result


@pytest.fixture
def book(c: Ch1Harness) -> Generator[Book, None, None]:
    env = Book()
    patches: list[Any] = [
        patch(f"{N}.check_correlation_room", new=check_correlation_room),
        patch(f"{_S}.load_valued_lots", side_effect=env.load),
        patch(f"{_S}.load_classifications", side_effect=env.classify),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


def _theme_room(remaining_usd: float) -> list[StockHolding]:
    """半導體主題只剩 `remaining_usd`（板塊仍寬鬆）。"""
    return [_held("AMD", NAV * 0.50 - remaining_usd)]


def _sector_room(remaining_usd: float) -> list[StockHolding]:
    """科技板塊只剩 `remaining_usd`（候選主題仍寬鬆）。"""
    return [_held("AAPL", NAV * 0.75 - remaining_usd)]


def _sent_cards(c: Ch1Harness) -> list[push_state.EntryCard]:
    return [call.args[2] for call in c.record_entry_card.await_args_list]


def _notional(card: push_state.EntryCard) -> float:
    assert card.target_shares is not None and card.entry_price is not None
    return card.target_shares * card.entry_price


def _all_reasons(c: Ch1Harness) -> str:
    return " ".join(
        str(reason)
        for event in (ch1.EVENT_CH1, ch1.EVENT_CH2, ch1.EVENT_CH3, ch1.EVENT_CH4)
        for row in c.base.log_entries(event)
        for reason in row["reasons"]
    )


def _card_texts(c: Ch1Harness, event: str) -> str:
    rows = [r for r in c.base.log_entries(event) if "card" in r["payload"]]
    return " ".join(str(item) for item in rows[-1]["payload"]["card"]["items"])


_EVENTS = {
    "CH1": ch1.EVENT_CH1,
    "STAGE0": ch1.EVENT_CH2,
    "RS_LEADER": ch1.EVENT_CH3,
    "CH4": ch1.EVENT_CH4,
}


async def _send(c: Ch1Harness, channel: str) -> None:
    if channel != "RS_LEADER":
        await _drive(c, channel)
        return
    if c.base.inputs is None or c.base.inputs.spy_spot == 505.0:
        c.base.inputs = INPUTS_B

    async def _load(sym: str, now: Any, **kw: Any) -> Any:
        return replace(_ch3_entry_snapshot(sym, now), put_wall=90.0, intraday_low=101.0)

    with (
        patch.object(ch1, "CH3_NEW_ENTRIES_ENABLED", True),
        patch(f"{N}.load_ch1_market_snapshot", new=AsyncMock(side_effect=_load)),
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))


@contextmanager
def close_state(
    name: str, phase: str, **decision_over: Any
) -> Iterator[list[RegimeDecision]]:
    """讓 `tick.regime_decision` 經過收盤體制狀態套用。"""
    state = RegimeStateSnapshot(
        "FRESH",
        cast(Any, name),
        cast(Any, phase),
        None,
        0,
        None,
        None,
        (),
    )
    seen: list[RegimeDecision] = []

    def _route(*args: Any, **kwargs: Any) -> RegimeDecision:
        decision = apply_regime_state(
            route_regime(*args, **kwargs), state, vts_ratio=args[3]
        )
        decision = replace(decision, **decision_over)
        seen.append(decision)
        return decision

    with patch(f"{M}.route_regime", side_effect=_route):
        yield seen


# ── 股數規則 ─────────────────────────────────────────────────────────
def _room(
    lots: list[tuple[str, float, str, str]], symbol: str = "NVDA"
) -> CorrelationRoom:
    return evaluate_correlation_room(
        [CorrelationLot(s, v, theme, sector) for s, v, theme, sector in lots],
        symbol=symbol,
        theme="Semiconductors",
        sector="Technology",
        nav=NAV,
    )


_WIDE = SizingLimits(25.0, 5.0, 25.0, False, ())


@pytest.mark.parametrize(
    ("lots", "shares", "label"),
    [
        ([("AMD", 33000.0, "Semiconductors", "Technology")], 170, THEME_LABEL),
        (
            [
                ("AMD", 33000.0, "Semiconductors", "Technology"),
                ("AAPL", 30000.0, "Consumer Electronics", "Technology"),
            ],
            120,
            SECTOR_LABEL,
        ),
    ],
    ids=["theme", "sector"],
)
def test_size_entry_compressed_by_tighter_group(
    lots: list[tuple[str, float, str, str]], shares: int, label: str
) -> None:
    room = _room(lots)
    assert room.ok

    def _size(remaining: Optional[float]) -> Any:
        return size_entry(
            legacy_shares=1000,
            entry=100.0,
            stop=99.0,
            nav=NAV,
            held_qty=0.0,
            limits=_WIDE,
            correlation_remaining_usd=remaining,
            correlation_label=ch1.correlation_label(room),
        )

    sized = _size(room.remaining_usd)
    assert (sized.shares, sized.bottleneck) == (shares, "correlation")
    assert label in sized.note
    unrestricted = _size(None)
    assert unrestricted.shares == 250
    assert "correlation" not in unrestricted.candidates


@pytest.mark.parametrize("remaining", [math.nan, math.inf, -1.0, 0.0])
def test_size_entry_invalid_room_is_zero_shares(remaining: float) -> None:
    sized = size_entry(
        legacy_shares=30,
        entry=100.0,
        stop=97.0,
        nav=NAV,
        held_qty=0.0,
        limits=_WIDE,
        correlation_remaining_usd=remaining,
        correlation_label=THEME_LABEL,
    )
    assert sized.shares == 0
    assert sized.reasons == (f"{THEME_LABEL}不足 1 股",)


# ── 四個進場來源 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("channel", ["CH1", "STAGE0", "RS_LEADER", "CH4"])
@pytest.mark.parametrize("restricted", [True, False], ids=["restricted", "free"])
async def test_channel_shares_compressed_by_theme(
    c: Ch1Harness, book: Book, channel: str, restricted: bool
) -> None:
    book.lots = _theme_room(450.0) if restricted else []
    await _send(c, channel)

    (card,) = _sent_cards(c)
    text = _card_texts(c, _EVENTS[channel])
    assert "細分主題 半導體" in text and "/4 檔" in text and "板塊 資訊科技" in text
    assert "/5" not in text
    if restricted:
        assert _notional(card) <= 450.0
        assert THEME_LABEL in text
    else:
        assert _notional(card) > 450.0
        assert THEME_LABEL not in text


async def test_sector_bottleneck_is_labelled(c: Ch1Harness, book: Book) -> None:
    book.lots = _sector_room(1000.0)
    await _send(c, "CH1")
    (card,) = _sent_cards(c)
    assert card.target_shares == 10
    assert SECTOR_LABEL in _card_texts(c, ch1.EVENT_CH1)


@pytest.mark.parametrize("channel", ["CH1", "STAGE0", "RS_LEADER", "CH4"])
async def test_full_theme_blocks_new_symbol(
    c: Ch1Harness, book: Book, channel: str
) -> None:
    book.lots = [_held(s, 100.0) for s in SEMIS[:4]]
    await _send(c, channel)
    c.record_entry_card.assert_not_awaited()
    c.record_funding.assert_not_awaited()
    assert "已達 4/4 檔" in _all_reasons(c)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("classification", "細分主題／板塊資料未知"),
        ("holdings", "持倉讀取失敗，不開新倉"),
        ("value", "持倉市值未知"),
    ],
)
async def test_unknown_data_blocks_card(
    c: Ch1Harness, book: Book, failure: str, reason: str
) -> None:
    if failure == "classification":
        book.classified = False
    elif failure == "holdings":
        book.lots = None
    else:
        book.lots = [replace(_held("AMD", 1.0), market_value=None)]
    await _send(c, "CH1")
    c.record_entry_card.assert_not_awaited()
    assert reason in _all_reasons(c)


# ── 送出前再驗與快取 ─────────────────────────────────────────────────
def _fixed_room(remaining: float) -> CorrelationRoom:
    return CorrelationRoom(
        True, (), remaining, "Semiconductors", 0, 0.0, "Technology", 0.0
    )


_BLOCKED = CorrelationRoom(False, ("測試額度阻擋",), 0.0, None, 0, None, None, None)


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        (_fixed_room(500.0), f"{THEME_LABEL}不足，送出前再驗未通過"),
        (_BLOCKED, "測試額度阻擋"),
        (_fixed_room(50000.0), None),
    ],
    ids=["shrunk", "blocked", "unchanged"],
)
async def test_room_is_rechecked_before_send(
    c: Ch1Harness, second: CorrelationRoom, reason: Optional[str]
) -> None:
    check = AsyncMock(side_effect=[_fixed_room(50000.0), second])
    with patch(f"{N}.check_correlation_room", new=check):
        await _send(c, "CH1")
    assert check.await_count == 2
    if reason is None:
        c.record_entry_card.assert_awaited_once()
        return
    c.record_entry_card.assert_not_awaited()
    c.record_funding.assert_not_awaited()
    assert reason in _all_reasons(c)


async def test_same_theme_cards_in_one_tick_stay_within_cap(
    c: Ch1Harness, book: Book
) -> None:
    c.watchlist = [(1, "AMD", True), (1, "NVDA", True)]
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    book.lots = [_held("MU", NAV * 0.50 - 4000.0)]

    async def _record(user_id: int, mode: str, card: push_state.EntryCard) -> int:
        book.cards.append(card)
        return len(book.cards)

    c.record_entry_card.side_effect = _record
    await run(c, WED, 11, 45)

    cards = _sent_cards(c)
    assert [card.target_shares for card in cards] == [30, 10]
    assert sum(_notional(card) for card in cards) <= 4000.0


# ── 金字塔加碼 ───────────────────────────────────────────────────────
async def _run_add_on(c: Ch1Harness) -> None:
    with add_on(c, AddOnEnv()):
        await run(c, WED, 11, 45)


@pytest.mark.parametrize("restricted", [True, False], ids=["restricted", "free"])
async def test_add_on_compressed_but_allowed_in_full_theme(
    c: Ch1Harness, book: Book, restricted: bool
) -> None:
    """主題已 4/4 檔：既有標的仍可加碼，只受權重限制。"""
    nvda = _held("NVDA", 3120.0, 30.0)
    small = [_held(s, 100.0) for s in ("AVGO", "TSM", "MU")]
    used = 3120.0 + 300.0
    other = NAV * 0.50 - used - 1000.0 if restricted else 100.0
    book.lots = [nvda, *small, _held("AMD", other)]
    await _run_add_on(c)

    (card,) = _sent_cards(c)
    assert card.stage == 2
    if restricted:
        assert _notional(card) <= 1000.0
    else:
        assert _notional(card) > 1000.0


@pytest.mark.parametrize(
    ("phase", "sent"), [("AB_ALERT", False), ("A", True)], ids=["alert", "a"]
)
async def test_alert_blocks_add_on(c: Ch1Harness, phase: str, sent: bool) -> None:
    with close_state("A", phase):
        await _run_add_on(c)
    assert c.record_entry_card.await_count == int(sent)


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"hysteresis_alert": True}, ch1.ALERT_BLOCK_REASON),
        ({"allow_channel1": False}, "目前體制未開放 Tier 1，不加碼"),
    ],
)
async def test_check_add_on_refuses_explicitly(
    over: dict[str, Any], reason: str
) -> None:
    decision = replace(route_regime(505.0, 500.0, 18.0, 0.9, False), **over)
    result = await ch1._check_add_on(
        cast(Any, None),
        1,
        "NVDA",
        (),
        30.0,
        cast(Any, None),
        104.0,
        [],
        cast(Any, None),
        decision,
    )
    assert result == (None, (reason,))
    assert ch1.ALERT_BLOCK_REASON == "A→B 遲滯警戒態，暫停新開 Tier 1 與加碼"


# ── 遲滯警戒態的新倉 ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("phase", "sent"), [("AB_ALERT", False), ("A", True)], ids=["alert", "a"]
)
async def test_alert_blocks_new_tier1(c: Ch1Harness, phase: str, sent: bool) -> None:
    with close_state("A", phase) as seen:
        await _send(c, "CH1")
    assert seen and seen[-1].hysteresis_alert is (not sent)
    assert c.record_entry_card.await_count == int(sent)


@pytest.mark.parametrize(
    ("name", "phase", "sent"),
    [("A", "A", False), ("B", "B", True)],
    ids=["alert", "close_b"],
)
async def test_alert_blocks_rs_leader(
    c: Ch1Harness, name: str, phase: str, sent: bool
) -> None:
    """盤中微破（緩衝 -0.2%）：收盤 A 進入警戒態擋下 RS Leader，收盤 B 則放行。"""
    c.base.inputs = regime_inputs(499.0, 500.0)
    with close_state(name, phase) as seen:
        await _send(c, "RS_LEADER")
    assert seen and seen[-1].hysteresis_alert is (not sent)
    assert c.record_entry_card.await_count == int(sent)


# ── Tier 2 跨層門檻 ──────────────────────────────────────────────────
def _legacy_risk_lot() -> StockHolding:
    """舊 Tier 1 未保本風險 0.85% NAV：跨層只剩 0.15%。"""
    return _lot("AAPL", PositionTier.TIER1_ATTACK, value=10000.0, risk=850.0)


@pytest.mark.parametrize(
    ("name", "phase", "budget", "shares", "cross"),
    [
        ("B", "B", 150.0, 25, True),
        ("A", "AB_ALERT", 150.0, 25, True),
        ("A", "A", 450.0, 30, False),
    ],
    ids=["close_b", "alert", "a"],
)
async def test_tier2_budget_through_tick_regime_decision(
    t: T2, name: str, phase: str, budget: float, shares: int, cross: bool
) -> None:
    t.holdings = (_legacy_risk_lot(),)
    t.sizing = replace(t.sizing, atr_1d=4.0, structural_low=90.0)
    with (
        close_state(name, phase),
        patch(f"{tier2.__name__}.size_tier2_order", wraps=size_tier2_order) as size,
    ):
        await _tick(t)

    assert size.call_args.kwargs["remaining_risk"] == pytest.approx(budget)
    card = t.recorded()
    assert card.stop_price == 94.0
    assert card.target_shares == shares
    item5 = t.rows()[0]["payload"]["card"]["items"][4]
    assert "個股槽位 1/8" in item5 and "/5" not in item5
    assert "Tier 2 開放風險 0.00%／0.45%" in item5
    line = "跨層 Open Risk 0.85%／1.00%｜留存舊 Tier 1 市值 10.0%（上限 40%）"
    assert (line in item5) is cross


async def test_tier2_alert_closed_on_hy_caution(t: T2) -> None:
    t.holdings = (_legacy_risk_lot(),)
    caution = replace(_GREEN_HY, effective_tier=TIER_CAUTION)
    with (
        close_state("A", "AB_ALERT"),
        patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=caution)),
    ):
        await _tick(t)
    assert t.sends() == []


@pytest.mark.parametrize("restricted", [True, False], ids=["restricted", "free"])
async def test_tier2_shares_compressed_by_theme(
    t: T2, book: Book, restricted: bool
) -> None:
    book.lots = _theme_room(500.0) if restricted else []
    await _tick(t)
    card = t.recorded()
    item5 = t.rows()[0]["payload"]["card"]["items"][4]
    assert "細分主題 半導體" in item5 and "/4 檔" in item5
    assert card.target_shares == (5 if restricted else 30)
    assert (f"股數受{THEME_LABEL}限制" in item5) is restricted


async def test_tier2_full_theme_has_no_card(t: T2, book: Book) -> None:
    book.lots = [_held(s, 100.0) for s in SEMIS[:4]]
    await _tick(t)
    assert t.sends() == []
    assert "已達 4/4 檔" in t.reasons()


# ── T+1 ──────────────────────────────────────────────────────────────
def test_t1_shares_compressed_by_theme() -> None:
    decision = evaluate_t1_entry_gates(inputs())
    free, _ = plan_t1_funding(decision, account())
    assert free is not None and decision.spot is not None
    room = _fixed_room(1000.0)
    funding, reasons = plan_t1_funding(decision, account(correlation=room))
    assert funding is not None, reasons
    assert funding.target_shares == math.floor(1000.0 / round(decision.spot, 2))
    assert funding.target_shares < free.target_shares
    assert THEME_LABEL in funding.sizing_note
    card = card_for(acc=account(correlation=room))
    assert "細分主題 半導體 0/4 檔・0.0%／50%｜板塊 資訊科技 0.0%／75%" in " ".join(
        card.body_lines
    )


@pytest.mark.parametrize(
    ("room", "reason"),
    [(None, "主題／板塊額度未知（fail-closed）"), (_BLOCKED, "測試額度阻擋")],
)
def test_t1_blocked_or_unknown_room_stays_p2(
    room: Optional[CorrelationRoom], reason: str
) -> None:
    card = card_for(acc=account(correlation=room))
    assert card.tier == "P2" and card.funding is None
    assert any(reason in line for line in card.body_lines)


async def test_t1_room_timeout_is_blocked() -> None:
    with patch.object(
        t1_service,
        "check_correlation_room",
        new=AsyncMock(side_effect=TimeoutError()),
    ):
        room = await t1_service._load_correlation(1, "NVDA", NAV)
    assert not room.ok and room.remaining_usd == 0.0


# ── 緩衝提示與備援路由 ───────────────────────────────────────────────
_PANELS = (("總經", 1.0), ("個股", 0.6))
_NOTE = "各面板 GEX Flip 緩衝不一致"


@pytest.mark.parametrize("applied", [True, False])
async def test_buffer_note_on_entry_card_first_line(
    c: Ch1Harness, applied: bool
) -> None:
    with close_state("A", "A", buffer_fail_safe_applied=applied, panel_buffers=_PANELS):
        await _send(c, "CH1")
    (row,) = [r for r in c.ch1_rows() if "card" in r["payload"]]
    red_line = row["payload"]["card"]["red_line"]
    assert (red_line is not None and _NOTE in red_line) is applied
    assert str(row["payload"]["card"]).count(_NOTE) == int(applied)


def test_buffer_note_on_t1_card_first_line() -> None:
    decision = replace(regime(), buffer_fail_safe_applied=True, panel_buffers=_PANELS)
    card = card_for(inputs(regime=decision))
    assert card.tier == "P1" and STRUCTURE.symbol in card.title
    assert _NOTE in card.header_lines[0]
    assert _NOTE not in card_for().header_lines[0]


def _state(name: str) -> RegimeStateSnapshot:
    return RegimeStateSnapshot(
        "FRESH", cast(Any, name), cast(Any, name), None, 0, None, None, ()
    )


_REGIME_STATE = "services.regime_state_service.load_regime_state"


def _buffered_inputs() -> Any:
    """SPY 現價／Flip 算出 +1%，跨面板解析值為 +0.2%（各面板不一致）。"""
    return replace(
        regime_inputs(505.0, 500.0),
        buffer=BufferResolution(0.2, True, _PANELS, "MIN"),
    )


@pytest.mark.parametrize("close", ["A", "B"])
async def test_t1_regime_applies_close_state_and_buffer(close: str) -> None:
    with (
        patch(
            f"{t1_service.__name__}.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=_buffered_inputs()),
        ),
        patch(_REGIME_STATE, new=AsyncMock(return_value=_state(close))),
    ):
        decision = await t1_service._load_regime("NVDA", at(WED, 12, 0))
    assert decision.regime == close
    assert decision.spx_buffer_pct == 0.2
    assert decision.buffer_fail_safe_applied


@pytest.mark.parametrize("close", ["A", "B"])
async def test_ch1_fallback_route_applies_close_state_and_buffer(
    c: Ch1Harness, close: str
) -> None:
    c.base.inputs = _buffered_inputs()
    # 停掉會先填入 `tick.regime_decision` 的階段，讓 Tier 1 走備援路由
    with (
        patch.object(mod.PushEngineDryRunCog, "_phase_regime", new=AsyncMock()),
        patch.object(mod.PushEngineDryRunCog, "_phase_core_rotation", new=AsyncMock()),
        patch(_REGIME_STATE, new=AsyncMock(return_value=_state(close))),
    ):
        await _send(c, "CH1")
    assert c.record_entry_card.await_count == int(close == "A")
    if close == "A":
        (row,) = [r for r in c.ch1_rows() if "card" in r["payload"]]
        assert _NOTE in row["payload"]["card"]["red_line"]


@pytest.mark.parametrize(
    ("phase", "buffer", "line", "unlock"),
    [
        (
            "AB_ALERT",
            0.2,
            "遲滯警戒態（SPX 緩衝 +0.20%），暫停新開 Tier 1",
            "下次收盤緩衝 ≥ 0%（解除遲滯警戒態）",
        ),
        (
            "AB_ALERT",
            -0.1,
            "遲滯警戒態（SPX 緩衝 -0.10%），暫停新開 Tier 1",
            "SPX 緩衝回到 ≥ 0%（前一收盤已為遲滯警戒態者，須待下次收盤）",
        ),
        (
            "B_HOLD",
            0.2,
            "需正規盤收盤緩衝 ≥ +0.50% 才回體制 A",
            "SPX 正規盤收盤緩衝 ≥ +0.50%（回體制 A）",
        ),
    ],
)
def test_t1_regime_gate_wording_follows_close_state(
    phase: str, buffer: float, line: str, unlock: str
) -> None:
    alert = phase == "AB_ALERT"
    decision = replace(
        regime("A" if alert else "B", buffer),
        phase=cast(Any, phase),
        hysteresis_alert=alert,
        allow_channel1=False,
    )
    gated = gate(evaluate_t1_entry_gates(inputs(regime=decision)), "regime")
    assert not gated.passed
    assert line in gated.lines[0]
    assert gated.unlock == unlock
    assert "需體制 A 且緩衝" not in gated.lines[0]


@pytest.mark.parametrize(
    ("name", "phase", "seen_phase"),
    [("A", "AB_ALERT", "AB_ALERT"), ("B", "B", "B_HOLD")],
    ids=["alert", "b_hold"],
)
async def test_tier2_evaluated_when_all_entry_channels_closed(
    t: T2, name: str, phase: str, seen_phase: str
) -> None:
    with (
        close_state(name, phase, allow_channel4=False) as seen,
        patch.object(ch1.Ch1DryRunPhases, "_ch3_symbol", new=AsyncMock()) as ch3_symbol,
    ):
        await _tick(t)

    decision = seen[-1]
    assert decision.phase == seen_phase and decision.cross_tier_gate
    assert not (
        decision.allow_channel1 or decision.allow_channel3 or decision.allow_channel4
    )
    assert t.recorded().position_tier == "TIER2_HTF_PROBE"
    ch3_symbol.assert_not_awaited()
