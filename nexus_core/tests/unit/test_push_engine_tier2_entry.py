"""單元測試：推播引擎 Tier 2 進場卡接線（push_engine_tier2）。

沿用 Tier 1 的 `Ch1Harness`；本檔另外 patch 日線、ATR／結構低點與持倉估值。每個「單獨不出卡」
案例都與快樂路徑只差一個條件。快照一律用預設值（`atr_1d=None`），ATR 來自股數資料載入器。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import market_time
import pytest

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_tier2 as tier2
import database
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.push_engine.position_tiers import PositionTier, StockHolding
from services import core_rotation_target_tracker as tracker
from services import stock_slot_service
from services.notification_dispatcher import notify as real_notify
from tests.unit.test_push_engine_ch2_ch3_wiring import _ch2_snapshot
from tests.unit.test_push_engine_dry_run import INPUTS_B, at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    _GREEN_HY,
    WED,
    Ch1Harness,
    N,
    c,
    evaluation,
    snapshot,
)
from tests.unit.test_tier2_signal import _bars, _matrix

__all__ = ["c", "h"]

T = "cogs.trading.push_engine_tier2"
DATE_TEXT = "2026-12-02"
PENDING_REASON = "已有待登記進場卡"
_REAL_RECORD_CARD = push_state.record_entry_card
_REAL_CLAIM = push_state.claim_active_trade
_REAL_RELEASE = push_state.release_active_trade
_REAL_DAILY_STATE = push_state.get_daily_state
NAV = 100000.0


def _key(symbol: str = "NVDA", user_id: int = 1) -> str:
    return f"push_live_tier2_p1_{user_id}_{symbol}_{DATE_TEXT}"


def _lot(
    symbol: str,
    tier: PositionTier = PositionTier.TIER2_HTF_PROBE,
    value: float = 100.0,
    risk: Optional[float] = 1.0,
) -> StockHolding:
    return StockHolding(
        symbol=symbol, tier=tier, quantity=1.0, market_value=value, open_risk=risk
    )


@dataclass
class T2:
    c: Ch1Harness
    holdings: Optional[tuple[StockHolding, ...]] = ()
    bars: Any = field(default_factory=_bars)
    sizing: EntrySizingInputs = field(
        default_factory=lambda: EntrySizingInputs(
            atr_1d=2.0, structural_low=96.0, is_quad_witching=False
        )
    )

    async def load_bars(self, symbol: str, trade_date: date) -> Any:
        return self.bars

    async def load_sizing(
        self, symbol: str, trade_date: date, *, need_daily: bool = True
    ) -> EntrySizingInputs:
        return self.sizing

    async def load_lots(self, user_id: int, price_of: Any) -> Any:
        return self.holdings

    def sends(self) -> list[str]:
        return [
            call.kwargs["dedup_key"]
            for call in self.c.base.mocks["notify"].await_args_list
            if str(call.kwargs.get("dedup_key", "")).startswith("push_live_tier2_")
        ]

    def rows(self) -> list[dict[str, Any]]:
        return self.c.base.log_entries(tier2.EVENT_TIER2)

    def reasons(self) -> str:
        return " ".join(str(r) for row in self.rows() for r in row["reasons"])

    def recorded(self) -> push_state.EntryCard:
        self.c.record_entry_card.assert_awaited_once()
        call = self.c.record_entry_card.await_args
        assert call is not None
        card: push_state.EntryCard = call.args[2]
        return card


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Generator[None, None, None]:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id = 1")
        db_conn.execute("DELETE FROM push_engine_entry_cards WHERE user_id = 1")
        db_conn.commit()

    _clean()
    yield
    _clean()


@pytest.fixture
def t(c: Ch1Harness) -> Generator[T2, None, None]:
    env = T2(c)
    c.snapshot_fields = {"psq_matrix": _matrix()}
    patches: list[Any] = [
        patch(f"{T}.load_tier2_daily_bars", side_effect=env.load_bars),
        patch(f"{T}.load_entry_sizing_inputs", side_effect=env.load_sizing),
        patch(f"{T}.load_valued_lots", side_effect=env.load_lots),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


async def _tick(t: T2, hour: int = 12, minute: int = 0) -> None:
    await t.c.base.new_cog().run_tick(at(WED, hour, minute))


def _assert_no_tier2(t: T2) -> None:
    assert t.sends() == []
    t.c.record_funding.assert_not_awaited()
    t.c.record_entry_card.assert_not_awaited()
    t.c.base.mocks["claim"].assert_not_awaited()


# ── 快樂路徑 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("regime", ["A", "B"])
async def test_tier2_card_sent_in_regime_a_and_b(t: T2, regime: str) -> None:
    if regime == "B":
        t.c.base.inputs = INPUTS_B
    assert snapshot("NVDA", at(WED, 12, 0)).atr_1d is None
    await _tick(t)

    assert t.sends() == [_key()]
    call = t.c.base.mocks["notify"].await_args
    assert call is not None
    assert call.args[1:] == (1, "push_engine_p1_entry")
    t.c.base.mocks["claim"].assert_awaited_once()
    t.c.record_funding.assert_awaited_once()

    card = t.recorded()
    assert (card.symbol, card.channel, card.stage) == ("NVDA", "CH1", 1)
    assert card.position_tier == "TIER2_HTF_PROBE"
    assert card.breakout_wall is None
    assert (card.entry_price, card.stop_price, card.target_shares) == (100.0, 97.0, 30)
    assert card.sent_trade_date == DATE_TEXT

    (row,) = t.rows()
    assert row["verdict"] == "WOULD_PUSH"
    assert row["channel"] == "CH1"
    assert row["regime"] == regime
    items = row["payload"]["card"]["items"]
    assert items[0] == "NVDA｜Tier 2 多週期回檔（單檔 ≤ 3.0%）｜P1｜買入 30 股"
    assert "STOP MARKET" in items[2] and "GTC_90" in items[2]
    assert (
        "成交後請於次一交易日前登記持股與均價；逾期登記不會追蹤 8/21 EMA 退場"
        in items[2]
    )
    assert "體制 B 禁止加碼" in items[4]


@pytest.mark.parametrize("regime", ["A", "B"])
async def test_used_budget_excludes_tier1_and_cross_tier_line_follows_regime(
    t: T2, regime: str
) -> None:
    if regime == "B":
        t.c.base.inputs = INPUTS_B
    t.holdings = (_lot("AAPL", PositionTier.TIER1_ATTACK, value=4000.0),)
    await _tick(t)
    item5 = t.rows()[0]["payload"]["card"]["items"][4]
    assert "Tier 2 名目已用 0.0%／剩餘 5.0%" in item5
    assert "個股槽位 1/8" in item5
    assert ("跨層 Open Risk" in item5) is (regime == "B")
    assert ("留存舊 Tier 1 市值 4.0%（上限 40%）" in item5) is (regime == "B")


async def test_breakout_subtype_uses_breakout_cap(t: T2) -> None:
    t.c.snapshot_fields = {"psq_matrix": _matrix(d={"green_dot": True})}
    await _tick(t)
    assert t.recorded().target_shares == 15
    assert (
        "Tier 2 高壓縮突破（單檔 ≤ 1.5%）" in t.rows()[0]["payload"]["card"]["items"][0]
    )


@pytest.mark.parametrize("fields", [{}, {"psq_matrix": None}])
async def test_no_matrix_or_no_signal_writes_nothing(
    t: T2, fields: dict[str, Any]
) -> None:
    t.c.snapshot_fields = fields or {"psq_matrix": _matrix(d3={}, d={})}
    await _tick(t)
    _assert_no_tier2(t)
    assert t.rows() == []


async def test_tail_window_does_not_evaluate_tier2(t: T2) -> None:
    await _tick(t, 15, 25)
    assert t.sends() == []
    assert t.rows() == []


# ── 與 Tier 1 的順序與額度 ─────────────────────────────────────────────
def _ch1_entry_for(symbol: str) -> Callable[..., Any]:
    def _evaluate(inputs: Any, regime: Any, now: datetime) -> Any:
        if inputs.symbol == symbol:
            return evaluation("ENTRY", entry_kind="STANDARD", symbol=symbol)
        return evaluation("VETOED", symbol=inputs.symbol)

    return _evaluate


async def test_two_qualifying_symbols_send_exactly_one_tier2_card(t: T2) -> None:
    t.c.watchlist = [(1, "AAPL", True), (1, "NVDA", True)]
    await _tick(t)
    assert t.sends() == [_key("AAPL")]
    t.c.base.mocks["claim"].assert_awaited_once()


async def test_each_user_gets_at_most_one_tier2_card(t: T2) -> None:
    t.c.watchlist = [(u, s, True) for u in (1, 2) for s in ("AAPL", "NVDA")]
    with patch(f"{N}.filter_scanner_users", new=AsyncMock(return_value=[1, 2])):
        await _tick(t)
    assert sorted(t.sends()) == [_key("AAPL", 1), _key("AAPL", 2)]


async def test_ch1_card_of_later_symbol_goes_first(t: T2) -> None:
    t.c.watchlist = [(1, "AAPL", True), (1, "NVDA", True)]
    with patch(f"{N}.evaluate_channel1", side_effect=_ch1_entry_for("NVDA")):
        await _tick(t)
    keys = [
        call.kwargs["dedup_key"] for call in t.c.base.mocks["notify"].await_args_list
    ]
    assert keys == [f"push_live_ch1_p1_1_NVDA_1_{DATE_TEXT}", _key("AAPL")]


async def test_quota_taken_by_ch1_blocks_tier2(t: T2) -> None:
    t.c.watchlist = [(1, "AAPL", True), (1, "NVDA", True)]
    used = 0

    async def _claim(user_id: int, mode: str, day: str, cap: int) -> bool:
        nonlocal used
        if used >= cap:
            return False
        used += 1
        return True

    def _daily(user_id: int, mode: str, day: str) -> push_state.DailyState:
        return push_state.DailyState(day, used, False)

    with (
        patch(f"{N}.evaluate_channel1", side_effect=_ch1_entry_for("NVDA")),
        patch.object(push_state, "claim_active_trade", side_effect=_claim),
        patch.object(push_state, "get_daily_state", side_effect=_daily),
    ):
        await _tick(t)

    assert t.sends() == []
    assert t.c.base.mocks["notify"].await_count == 1
    assert t.c.record_entry_card.await_count == 1
    assert {row["verdict"] for row in t.rows()} == {"SILENCED"}


async def test_tier2_exception_does_not_affect_ch1(t: T2) -> None:
    t.c.result = evaluation("ENTRY", entry_kind="STANDARD")
    with patch.object(
        tier2.Tier2EntryPhase,
        "evaluate_symbol",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ) as spy:
        await _tick(t)
    spy.assert_awaited()
    (row,) = t.c.ch1_rows()
    assert row["verdict"] == "WOULD_PUSH"
    t.c.base.mocks["notify"].assert_awaited_once()


# ── 單一條件不出卡 ────────────────────────────────────────────────────
def _hy(**over: Any) -> Any:
    return patch(
        "services.hy_oas_service.load_hy_oas_state",
        return_value=replace(_GREEN_HY, **over),
    )


@pytest.mark.parametrize(
    "state",
    [
        replace(_GREEN_HY, effective_tier="REDUCE"),
        replace(_GREEN_HY, hysteresis_locked=True),
        INITIAL_HY_OAS_STATE,
    ],
    ids=["not_green", "locked", "never_fetched"],
)
async def test_hy_blocks(t: T2, state: Any) -> None:
    with patch("services.hy_oas_service.load_hy_oas_state", return_value=state):
        await _tick(t)
    _assert_no_tier2(t)


@pytest.mark.parametrize("state", ["YELLOW", "UNKNOWN"])
async def test_mdd_blocks(t: T2, state: str) -> None:
    async def _level(user_id: int, tick: Any) -> Optional[str]:
        return None if state == "UNKNOWN" else state

    with patch(f"{T}._confirmed_mdd_level", side_effect=_level):
        await _tick(t)
    _assert_no_tier2(t)
    assert "MDD" in t.reasons()


async def test_escape_valve_blocks(t: T2) -> None:
    block = AsyncMock(return_value=type("B", (), {"reason": "逃生閥啟用"})())
    with patch("services.escape_valve_service.get_escape_valve_entry_block", new=block):
        await _tick(t)
    _assert_no_tier2(t)
    assert "逃生閥" in t.reasons()


async def test_stopout_today_blocks(t: T2) -> None:
    t.c.base.stopout = True
    await _tick(t)
    assert t.sends() == []
    t.c.record_entry_card.assert_not_awaited()
    assert "停損" in t.reasons()


def _set(name: str, value: Any) -> Callable[[T2], None]:
    def _apply(t: T2) -> None:
        setattr(t.c, name, value)

    return _apply


def _holdings(*lots: StockHolding) -> Callable[[T2], None]:
    def _apply(t: T2) -> None:
        t.holdings = lots

    return _apply


@pytest.mark.parametrize(
    ("apply", "reason"),
    [
        (_set("nav", None), "NAV"),
        (_set("held", 5.0), "已持有實際部位"),
        (_set("held", None), "實際持倉未知"),
        (_holdings(_lot("AAPL"), _lot("AMD")), "2/2"),
        (_holdings(_lot("AAPL", value=5000.0)), "5.0% 名目額度已用罄"),
        (_holdings(_lot("AAPL", risk=450.0)), "剩餘風險額度"),
        (_set("strict", WED + timedelta(days=2)), "財報隔離"),
        (_set("strict", RuntimeError("finnhub")), "財報日查詢失敗"),
        (_set("boxx_price", None), "BOXX"),
    ],
    ids=[
        "nav",
        "held",
        "held_unknown",
        "two_names",
        "name_budget",
        "risk_budget",
        "earnings",
        "earnings_failure",
        "funding",
    ],
)
async def test_single_condition_blocks(
    t: T2, apply: Callable[[T2], None], reason: str
) -> None:
    apply(t)
    await _tick(t)
    _assert_no_tier2(t)
    assert reason in t.reasons()


async def test_holdings_read_failure_blocks(t: T2) -> None:
    t.holdings = None
    await _tick(t)
    _assert_no_tier2(t)
    assert "狀態讀取失敗" in t.reasons()


async def test_unknown_macro_calendar_blocks(t: T2) -> None:
    t.c.base.month_known = False
    await _tick(t)
    _assert_no_tier2(t)
    assert "總經日曆未知" in t.reasons()


async def test_fomc_blocks(t: T2) -> None:
    event = {
        "event": "FOMC Interest Rate Decision",
        "event_time": at(WED, 14, 0).astimezone(timezone.utc).isoformat(),
        "country": "US",
    }
    with patch(
        "cogs.trading.push_engine_dry_run.read_macro_events_between",
        return_value=[event],
    ):
        await _tick(t)
    _assert_no_tier2(t)
    assert "FOMC" in t.reasons()


async def test_cpi_within_exempt_window_sends_with_flag(t: T2) -> None:
    event = {
        "event": "CPI",
        "event_time": at(WED, 14, 0).astimezone(timezone.utc).isoformat(),
        "country": "US",
    }
    with patch(
        "cogs.trading.push_engine_dry_run.read_macro_events_between",
        return_value=[event],
    ):
        await _tick(t)
    assert t.sends() == [_key()]
    assert "TIER2_MACRO_EXEMPT" in t.rows()[0]["payload"]["card"]["items"][4]


def _yesterday() -> str:
    return (datetime.now(market_time.ny_tz).date() - timedelta(days=1)).isoformat()


async def _pending_card(channel: str, tier: str, stage: int) -> None:
    await _REAL_RECORD_CARD(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol="NVDA",
            channel=channel,
            stage=stage,
            sent_trade_date=_yesterday(),
            source=push_state.SOURCE_ENGINE_P1,
            position_tier=tier,
        ),
    )


async def test_pending_card_blocks(t: T2) -> None:
    await _pending_card(push_state.CHANNEL_CH1, "TIER2_HTF_PROBE", 1)
    await _tick(t)
    _assert_no_tier2(t)
    assert PENDING_REASON in t.reasons()


async def test_pending_t1_send_blocks(t: T2) -> None:
    send = push_state.T1P1Send("NVDA", _yesterday(), None, None)
    with patch.object(push_state, "get_t1_p1_sends", return_value=[send]):
        await _tick(t)
    _assert_no_tier2(t)
    assert PENDING_REASON in t.reasons()


async def test_pending_unknown_blocks(t: T2) -> None:
    with patch(f"{T}.has_pending_card", new=AsyncMock(return_value=None)):
        await _tick(t)
    _assert_no_tier2(t)
    assert PENDING_REASON in t.reasons()


async def test_second_channel2_probe_with_pending_card_is_refused(
    c: Ch1Harness,
) -> None:
    await _pending_card(push_state.CHANNEL_STAGE0, "STAGE0_A", 0)
    c.base.inputs = INPUTS_B
    with patch(
        f"{N}.load_ch1_market_snapshot",
        new=AsyncMock(side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now)),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    c.base.mocks["notify"].assert_not_awaited()
    c.record_funding.assert_not_awaited()
    rows = c.base.log_entries(ch1.EVENT_CH2)
    assert [row["reasons"] for row in rows] == [[PENDING_REASON]]


async def test_pending_check_read_failure_refuses_probe(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    with (
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now)),
        ),
        patch(f"{N}.has_pending_card", new=AsyncMock(return_value=None)),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    c.base.mocks["notify"].assert_not_awaited()
    c.record_funding.assert_not_awaited()


async def _hang(*args: Any, **kwargs: Any) -> Any:
    await asyncio.sleep(30)


@pytest.mark.parametrize(
    "target",
    [
        f"{T}.load_tier2_daily_bars",
        f"{T}.load_entry_sizing_inputs",
        "services.calendar_service.calendar_service"
        ".lookup_next_earnings_date_strict",
        f"{T}.load_valued_lots",
        f"{T}.has_pending_card",
        f"{N}.load_account_snapshot",
    ],
)
async def test_any_timeout_blocks(t: T2, target: str) -> None:
    async def _account_hang(*args: Any, **kwargs: Any) -> Any:
        # 只卡住 Tier 2 的籌資快照（Tier 1 的首次快照不需 NAV）
        if kwargs.get("need_nav"):
            await asyncio.sleep(30)
        return await t.c._account(*args, **kwargs)

    calls = 0

    async def _second_call_hangs(symbol: str) -> None:
        # 財報查詢 Tier 1 先呼叫且沒有逾時保護，只卡住 Tier 2 的第二次呼叫
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.sleep(30)

    side_effect: Callable[..., Any] = _hang
    if target.endswith("load_account_snapshot"):
        side_effect = _account_hang
    elif target.endswith("lookup_next_earnings_date_strict"):
        side_effect = _second_call_hangs
    with (
        patch(target, side_effect=side_effect),
        patch(f"{T}.CH1_ACCOUNT_TIMEOUT_SECONDS", 0.3),
    ):
        await _tick(t)
    _assert_no_tier2(t)
    assert t.rows() != []


# ── 體制 B 與額度上限 ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("regime", "value", "sent"),
    [("A", 45000.0, True), ("B", 45000.0, False), ("B", 40000.0, True)],
)
async def test_legacy_tier1_value_cap_applies_in_regime_b(
    t: T2, regime: str, value: float, sent: bool
) -> None:
    if regime == "B":
        t.c.base.inputs = INPUTS_B
    t.holdings = (_lot("AAPL", PositionTier.TIER1_ATTACK, value=value),)
    await _tick(t)
    assert t.sends() == ([_key()] if sent else [])


@pytest.mark.parametrize("breakout", [False, True])
@pytest.mark.parametrize(
    ("atr", "low"), [(0.2, 99.9), (2.0, 96.0), (10.0, 50.0), (3.3333, 95.555)]
)
async def test_size_and_stop_stay_within_caps(
    t: T2, breakout: bool, atr: float, low: float
) -> None:
    if breakout:
        t.c.snapshot_fields = {"psq_matrix": _matrix(d={"green_dot": True})}
    t.sizing = replace(t.sizing, atr_1d=atr, structural_low=low)
    await _tick(t)
    card = t.recorded()
    entry, stop, shares = card.entry_price, card.stop_price, card.target_shares
    assert entry is not None and stop is not None and shares is not None
    notional = shares * entry
    single = 0.015 if breakout else 0.030
    assert notional <= NAV * single + 1e-6
    assert notional <= NAV * 0.05 + 1e-6
    assert shares * (entry - stop) <= NAV * 0.0025 + 1e-6
    assert entry * 0.02 - 0.01 <= entry - stop <= entry * 0.085 + 0.01


@pytest.mark.parametrize(
    ("value", "risk", "shares"),
    [(4000.0, 1.0, 10), (100.0, 400.0, 16)],
    ids=["total_notional", "total_risk"],
)
async def test_total_caps_bind(t: T2, value: float, risk: float, shares: int) -> None:
    t.holdings = (_lot("AAPL", value=value, risk=risk),)
    await _tick(t)
    assert t.recorded().target_shares == shares


async def test_structural_low_at_or_above_spot_blocks(t: T2) -> None:
    t.sizing = replace(t.sizing, structural_low=100.0)
    await _tick(t)
    _assert_no_tier2(t)
    assert "停損價" in t.reasons()


# ── 開關與帳本 ───────────────────────────────────────────────────────
async def test_channel_off_sends_nothing_and_holds_nothing(t: T2, db_conn: Any) -> None:
    """P1 頻道關閉：走真實的資金帳本、換倉額度與 `notify()`，事後不得留下任何認領。"""

    def _clean() -> None:
        db_conn.execute("DELETE FROM push_engine_daily_state WHERE user_id = 1")
        db_conn.execute(
            "DELETE FROM kv_cache WHERE key LIKE 'push_live_tier2_%' "
            "OR key LIKE 'core_rotation_funding_%'"
        )
        db_conn.commit()

    _clean()
    mocks = t.c.base.mocks
    t.c.record_funding.side_effect = tracker.record_funding_instruction
    t.c.release_funding.side_effect = tracker.release_funding_instruction
    mocks["claim"].side_effect = _REAL_CLAIM
    mocks["release"].side_effect = _REAL_RELEASE
    mocks["notify"].side_effect = real_notify
    t.c.base.bot.queue_dm = AsyncMock()
    with patch(
        "services.notification_dispatcher.is_channel_enabled",
        new=AsyncMock(return_value=False),
    ):
        await _tick(t)

    t.c.base.bot.queue_dm.assert_not_awaited()
    t.c.record_entry_card.assert_not_awaited()
    # 送卡前曾認領，未送達後全數撤銷
    t.c.record_funding.assert_awaited_once()
    t.c.release_funding.assert_awaited_once()
    mocks["claim"].assert_awaited_once()
    mocks["release"].assert_awaited_once()
    state = _REAL_DAILY_STATE(1, push_state.MODE_DRY_RUN, DATE_TEXT)
    assert state.active_trades_today == 0
    ledger = await tracker.load_funding_ledger(1, WED)
    assert not ledger.read_failed and ledger.legs == ()
    assert not database.get_kv_cache(_key())
    _clean()


@pytest.mark.parametrize(("failures", "errors"), [(1, 0), (2, 1)])
async def test_tier2_ledger_write_is_retried(
    t: T2, caplog: pytest.LogCaptureFixture, failures: int, errors: int
) -> None:
    effects: list[Any] = [RuntimeError("db")] * failures + [1]
    t.c.record_entry_card.side_effect = effects
    with caplog.at_level(logging.WARNING, logger=ch1.logger.name):
        await _tick(t)
    assert t.sends() == [_key()]
    assert t.c.record_entry_card.await_count == 2
    logged = [
        r for r in caplog.records if r.levelno == logging.ERROR and "帳本" in r.message
    ]
    assert len(logged) == errors


async def test_load_account_state(t: T2) -> None:
    cog = t.c.base.new_cog()
    captured: list[Any] = []

    async def _probe(tick: Any) -> None:
        captured.append(await tier2.load_tier2_account_state(cog, tick, 1))
        t.holdings = None
        captured.append(await tier2.load_tier2_account_state(cog, tick, 1))

    with patch.object(cog, "_phase_cc_sell", _probe):
        await cog.run_tick(at(WED, 12, 0))
    state, unreadable = captured
    assert unreadable is None
    assert state.holdings == ()
    assert (state.hy_tier, state.hy_oas_locked) == ("NORMAL", False)
    assert state.mdd_level == "NORMAL"
    assert state.escape_valve_status == "INACTIVE"
    assert state.has_long_stopout_today is False
    assert isinstance(state.daily_active_trades, int)


def test_stock_slot_service_exports_used_by_tier2() -> None:
    assert tier2.load_valued_lots is stock_slot_service.load_valued_lots
    assert tier2.has_pending_card is stock_slot_service.has_pending_card
