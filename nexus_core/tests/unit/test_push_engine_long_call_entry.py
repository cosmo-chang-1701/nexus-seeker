"""Long Call 第 1 批進場接線：快樂路徑、逐一缺值、進場窗、額度、待登記卡與送達判定。

沿用 `test_push_engine_dry_run` 的 Harness；狀態表與額度認領用測試資料庫的真實讀寫，
市場資料與帳戶以替身提供。缺值案例一律只比快樂路徑多改一個條件。
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Generator
from datetime import date, datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import long_call_state as lcs
from database import push_engine_state as push_state
from database.notifications import set_user_notification_setting
from market_analysis.hy_oas_throttle import TIER_NORMAL, HyOasState
from market_analysis.mdd_guard import MddView
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.long_call_contract_screen import LongCallCandidate
from market_analysis.push_engine.silence_gate import SignalRequest
from market_analysis.regime_profile import REGIME_PROFILE_AGGRESSIVE
from services.account_snapshot import AccountSnapshot
from services.core_rotation_target_tracker import FundingLedger, FundingLeg
from services.dte5_wall_service import EntryWall
from services.long_call_inputs_service import MomentumPair
from services.notification_dispatcher import (
    is_channel_enabled as real_is_channel_enabled,
)
from services.notification_dispatcher import notify as real_notify
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    at,
    h,
    regime_inputs,
)

__all__ = ["h"]

pytestmark = pytest.mark.slow

M = "cogs.trading.push_engine_dry_run"
L = "cogs.trading.push_engine_long_call"
MODE = push_state.MODE_DRY_RUN
P1 = "push_engine_p1_entry"
THANKSGIVING_HALF_DAY = date(2026, 12, 24)
EXPIRY = date(2027, 3, 19)
CODE = "NVDA 2027-03-19 C105"
_REAL_CLAIM = push_state.claim_active_trade
_REAL_RELEASE = push_state.release_active_trade
_REAL_DAILY = push_state.get_daily_state
_REAL_ADD = lcs.add_pending_card


def candidate(**over: Any) -> LongCallCandidate:
    values: dict[str, Any] = {
        "expiry": EXPIRY,
        "strike": 105.0,
        "opt_type": "CALL",
        "delta": 0.55,
        "bid": 7.8,
        "ask": 8.0,
    }
    values.update(over)
    return LongCallCandidate(**values)


class Entry:
    """進場所需的全部外部資料；預設值為快樂路徑。"""

    def __init__(self, harness: Harness) -> None:
        self.h = harness
        self.now = at(WED, 10, 47, 30)
        self.clock: Optional[datetime] = None
        self.watch: list[tuple[int, str, bool]] = [(1, "NVDA", True)]
        self.rows: Any = []
        self.snap: dict[str, Any] = {}
        self.snap_error: Optional[Exception] = None
        self.snap_delay = 0.0
        self.ivr_delay = 0.0
        self.cash_by_user: dict[int, float] = {}
        self.quote_day: Optional[date] = None
        self.earnings: Any = date(2027, 2, 24)
        self.ivr: Optional[float] = 30.0
        self.momentum = MomentumPair(-0.5, -1.0)
        self.wall = EntryWall("OK", 120.0, (date(2026, 12, 11),))
        self.candidates: Any = (candidate(),)
        # "SAME" 代表即時報價與快照選約相同
        self.live: Any = "SAME"
        self.max_pain: dict[str, Any] = {
            "max_pain": 100.0,
            "is_degraded": False,
            "circuit_breaker_triggered": False,
            "is_stale": False,
        }
        self.nav: Optional[float] = 100_000.0
        self.cash: Optional[float] = 50_000.0
        self.collateral: Optional[float] = 0.0
        self.held_qty: dict[str, Optional[float]] = {}
        self.account_error: Optional[Exception] = None
        self.ledger = FundingLedger()
        self.mdd_level: Optional[str] = "NORMAL"
        self.last_dd: Optional[float] = -0.01
        self.hy_available = True
        self.loads: list[str] = []
        self.accounts = 0

    # ── 替身 ──
    def read_rows(self) -> list[dict[str, Any]]:
        if isinstance(self.rows, Exception):
            raise self.rows
        return list(self.rows)

    async def quote(self, symbol: str) -> dict[str, float]:
        day = self.quote_day or self.now.date()
        return {
            "c": 100.0,
            "t": datetime.combine(day, self.now.timetz()).timestamp(),
        }

    async def snapshot(
        self, symbol: str, now_et: datetime, **kwargs: Any
    ) -> Ch1MarketSnapshot:
        self.loads.append(symbol)
        if self.snap_error is not None:
            raise self.snap_error
        values: dict[str, Any] = {
            "symbol": symbol,
            "now_et": now_et,
            "spot": 100.0,
            "atr_15m": 1.0,
            "atr_1d": 2.0,
            "call_wall": 130.0,
            "put_wall": 90.0,
            "gex_profile": {90.0: -1e6, 110.0: 5e5, 130.0: 9e5},
            "net_gex": 4e5,
            "gex_age_minutes": 5.0,
            "gex_is_stale": False,
            "stock_gamma_flip": 92.0,
            "structure_invalidation": 95.0,
            "prev_call_wall": None,
            "retest_old_wall": None,
            "volume_breakout": False,
            "momentum": MomentumSnapshot(m65=1.0),
            "max_pain": 100.0,
            "max_pain_degraded": False,
            "earnings_date": None,
            "pin_payload_present": False,
            "pin": None,
            "monthly_target": None,
            "data_gaps": (),
            "skew_percentile": 50.0,
            "prev_close": 99.0,
        }
        # 比照正式載入：未要求計算 Skew 時沒有百分位（沿用快取值由呼叫端補上）
        if not kwargs.get("include_skew"):
            values["skew_percentile"] = None
        values.update(self.snap)
        if self.snap_delay:
            await asyncio.sleep(self.snap_delay)
        return Ch1MarketSnapshot(**values)

    async def lookup_earnings(self, symbol: str) -> Optional[date]:
        if isinstance(self.earnings, Exception):
            raise self.earnings
        value: Optional[date] = self.earnings
        return value

    async def load_ivr(self, symbol: str) -> Optional[float]:
        if self.ivr_delay:
            await asyncio.sleep(self.ivr_delay)
        return self.ivr

    async def load_momentum(self, *_: Any) -> MomentumPair:
        return self.momentum

    async def load_wall(self, *_: Any) -> EntryWall:
        return self.wall

    async def load_candidates(self, *_: Any) -> Any:
        return self.candidates

    async def load_live(
        self, symbol: str, spot: float, today: date, expiry: date, strike: float
    ) -> Optional[LongCallCandidate]:
        if self.live != "SAME":
            value: Optional[LongCallCandidate] = self.live
            return value
        return next(
            (c for c in self.candidates if c.expiry == expiry and c.strike == strike),
            None,
        )

    async def pain(self, symbol: str, **_: Any) -> dict[str, Any]:
        return dict(self.max_pain)

    async def account(self, bot: Any, user_id: int, **_: Any) -> AccountSnapshot:
        self.accounts += 1
        if self.account_error is not None:
            raise self.account_error
        return AccountSnapshot(
            nav=self.nav,
            boxx_shares=0.0,
            boxx_price=115.0,
            held_qty=self.held_qty,
            unknown_reasons=(),
            cash=self.cash_by_user.get(user_id, self.cash),
            short_put_collateral=self.collateral,
        )

    async def load_ledger(self, *_: Any) -> FundingLedger:
        return self.ledger

    async def mdd(self, *_: Any) -> Optional[str]:
        return self.mdd_level

    async def mdd_view(self, *_: Any) -> MddView:
        return MddView(
            state="NORMAL",
            stored_state="NORMAL",
            red_armed=True,
            red_lockout_until=None,
            remaining_trading_days=0,
            last_dd=self.last_dd,
        )

    async def hy(self) -> HyOasState:
        return HyOasState(
            effective_tier=TIER_NORMAL,
            raw_tier=TIER_NORMAL,
            pending_tier=None,
            consecutive_breach_days=0,
            hysteresis_locked=False,
            recovery_streak_days=0,
            last_fred_date=self.now.date(),
            data_available=self.hy_available,
        )

    def real_clock(self) -> datetime:
        return self.clock or self.now

    # ── 操作與觀察 ──
    async def tick(
        self,
        cog: PushEngineDryRunCog,
        hour: int = 10,
        minute: int = 47,
        day: date = WED,
    ) -> None:
        self.now = at(day, hour, minute, 30)
        await cog.run_tick(self.now)

    async def run(self) -> PushEngineDryRunCog:
        cog = self.h.new_cog()
        await self.tick(cog)
        return cog

    def dms(self) -> list[str]:
        texts = []
        for call in self.h.mocks["notify"].await_args_list:
            if call.args[2] != P1:
                continue
            embed = call.kwargs["embed"]
            fields = "\n".join(str(f.value) for f in embed.fields)
            texts.append(f"{embed.title}\n{fields}")
        return texts

    def reasons(self) -> str:
        return "｜".join(
            reason
            for r in self.h.log_entries("LONG_CALL_ENTRY")
            for reason in r["reasons"]
        )


def states(user_id: int = 1) -> list[lcs.LongCallState]:
    return lcs.get_open_long_calls(user_id, MODE)


def assert_no_card(m: Entry) -> None:
    assert m.dms() == []
    assert states() == []
    m.h.mocks["claim"].assert_not_awaited()


@pytest.fixture
def m(h: Harness) -> Generator[Entry, None, None]:
    entry = Entry(h)
    h.mocks["quote"].side_effect = entry.quote
    patches = [
        patch(f"{L}.get_all_watchlist", side_effect=lambda: list(entry.watch)),
        patch(f"{L}.get_trade_positions_strict", side_effect=entry.read_rows),
        patch(
            "cogs.trading.push_engine_ch1.load_ch1_market_snapshot",
            side_effect=entry.snapshot,
        ),
        patch(
            "services.calendar_service.calendar_service."
            "lookup_next_earnings_date_strict",
            side_effect=entry.lookup_earnings,
        ),
        patch(f"{L}.load_ivr", side_effect=entry.load_ivr),
        patch(f"{L}.load_daily_momentum_pair", side_effect=entry.load_momentum),
        patch(f"{L}.load_entry_call_wall", side_effect=entry.load_wall),
        patch(f"{L}.load_entry_candidates", side_effect=entry.load_candidates),
        patch(f"{L}.load_live_candidate", side_effect=entry.load_live),
        patch(f"{L}.get_unified_max_pain", side_effect=entry.pain),
        patch(
            f"{L}.market_data_service.get_all_option_expiries",
            new=AsyncMock(return_value=["2026-12-31", "2027-01-08"]),
        ),
        patch(f"{L}.load_account_snapshot", side_effect=entry.account),
        patch(f"{L}.load_funding_ledger", side_effect=entry.load_ledger),
        patch(f"{L}._confirmed_mdd_level", side_effect=entry.mdd),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            side_effect=entry.mdd_view,
        ),
        patch(f"{M}.get_hy_oas_state", side_effect=entry.hy),
        patch(f"{L}._clock_now", side_effect=entry.real_clock),
        patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=True)),
    ]
    for p in patches:
        p.start()
    try:
        yield entry
    finally:
        for p in reversed(patches):
            p.stop()


# ── 快樂路徑 ─────────────────────────────────────────────────────────
async def test_happy_path_sends_one_card(m: Entry) -> None:
    cog = await m.run()
    (text,) = m.dms()
    assert "P1 Long Call 進場" in text and "NVDA 2027-03-19 C105" in text
    assert "/add_trade" in text and "個股 Gamma Flip" in text
    (row,) = states()
    assert (row.contract, row.status, row.source) == (CODE, "PENDING", "CARD")
    assert (row.invalidation_line, row.line_source) == (92.0, "FLIP")
    assert (row.card_contracts, row.card_premium) == (1, 8.0)
    assert row.sent_trade_date == WED.isoformat()
    m.h.mocks["claim"].assert_awaited_once()
    call = m.h.mocks["notify"].await_args
    assert call is not None
    assert call.kwargs["dedup_key"] == f"push_live_long_call_entry_1_NVDA_{WED}"
    # 下一輪與重啟後都不重送
    await m.tick(cog, 10, 52)
    await m.tick(m.h.new_cog(), 10, 57)
    assert len(m.dms()) == 1 and len(states()) == 1


async def test_structure_line_used_when_flip_above_spot(m: Entry) -> None:
    m.snap = {"stock_gamma_flip": 101.0}
    await m.run()
    (row,) = states()
    assert (row.invalidation_line, row.line_source) == (95.0, "STRUCTURE")


async def test_reversal_basis_needs_momentum(m: Entry) -> None:
    m.snap = {"net_gex": -1.0}
    await m.run()
    assert len(m.dms()) == 1


# ── 缺值：每例只比快樂路徑多改一個條件 ─────────────────────────────
NAN = math.nan
MISSING: dict[str, dict[str, Any]] = {
    "snapshot_error": {"snap_error": RuntimeError("x")},
    "spot_none": {"snap": {"spot": None}},
    "spot_nan": {"snap": {"spot": NAN}},
    "quote_not_today": {"quote_day": WED - timedelta(days=1)},
    "gex_stale": {"snap": {"gex_is_stale": True}},
    "gex_age_none": {"snap": {"gex_age_minutes": None}},
    "gex_age_nan": {"snap": {"gex_age_minutes": NAN}},
    "gex_age_31": {"snap": {"gex_age_minutes": 31.0}},
    "prev_close_none": {"snap": {"prev_close": None}},
    "skew_none": {"snap": {"skew_percentile": None}},
    "skew_nan": {"snap": {"skew_percentile": NAN}},
    "skew_high": {"snap": {"skew_percentile": 86.0}},
    "earnings_error": {"earnings": RuntimeError("x")},
    "earnings_unknown": {"earnings": None},
    "earnings_near": {"earnings": date(2026, 12, 10)},
    "no_line": {"snap": {"stock_gamma_flip": None, "structure_invalidation": None}},
    "put_wall_line_only": {
        "snap": {"stock_gamma_flip": None, "invalidation_from_put_wall": True}
    },
    "call_wall_none": {"snap": {"call_wall": None}},
    "ivr_none": {"ivr": None},
    "ivr_nan": {"ivr": NAN},
    "ivr_high": {"ivr": 60.0},
    "net_gex_none": {"snap": {"net_gex": None}},
    "net_gex_nan": {"snap": {"net_gex": NAN}},
    "entry_wall_missing": {"wall": EntryWall("MISSING")},
    "entry_wall_thin": {"wall": EntryWall("THIN")},
    "swamp_unknown": {"snap": {"gex_profile": {}}},
    "candidates_unreadable": {"candidates": None},
    "candidates_empty": {"candidates": ()},
    "delta_none": {"candidates": (candidate(delta=None),)},
    "bid_nan": {"candidates": (candidate(bid=NAN),)},
    "max_pain_none": {"max_pain": {"max_pain": None}},
    "max_pain_nan": {
        "max_pain": {
            "max_pain": NAN,
            "is_degraded": False,
            "circuit_breaker_triggered": False,
            "is_stale": False,
        }
    },
    "max_pain_breaker": {
        "max_pain": {
            "max_pain": 100.0,
            "is_degraded": False,
            "circuit_breaker_triggered": True,
            "is_stale": False,
        }
    },
    "exit_max_pain_hot": {
        "max_pain": {
            "max_pain": 80.0,
            "is_degraded": False,
            "circuit_breaker_triggered": False,
            "is_stale": False,
        }
    },
    "exit_at_call_wall": {"snap": {"call_wall": 100.0}},
    "exit_hard_stop_spread": {"candidates": (candidate(bid=1.0),)},
    "account_error": {"account_error": RuntimeError("x")},
    "nav_none": {"nav": None},
    "nav_nan": {"nav": NAN},
    "cash_none": {"cash": None},
    "cash_nan": {"cash": NAN},
    "collateral_none": {"collateral": None},
    "cash_scenario_a": {"cash": 5_000.0},
    "ledger_unreadable": {"ledger": FundingLedger(read_failed=True)},
    "ledger_unreflected": {
        "ledger": FundingLedger((FundingLeg("c", "BOXX", "SELL", 10.0, 100.0),))
    },
    "mdd_unknown": {"mdd_level": None},
    "drawdown_unknown": {"last_dd": None},
    "hy_unavailable": {"hy_available": False},
    "positions_unreadable": {"rows": RuntimeError("x")},
}


@pytest.mark.parametrize("case", sorted(MISSING))
async def test_missing_input_means_no_card(m: Entry, case: str) -> None:
    for key, value in MISSING[case].items():
        setattr(m, key, value)
    await m.run()
    assert_no_card(m)


async def test_momentum_missing_blocks_reversal(m: Entry) -> None:
    m.snap = {"net_gex": -1.0}
    m.momentum = MomentumPair(None, None)
    await m.run()
    assert_no_card(m)


@pytest.mark.parametrize("vts", [None, NAN, 1.01], ids=["none", "nan", "inverted"])
async def test_vts_unknown_or_inverted_blocks(m: Entry, vts: Optional[float]) -> None:
    m.h.inputs = regime_inputs(505.0, 500.0, vts=vts)
    await m.run()
    assert_no_card(m)
    assert m.loads == []


async def test_regime_unknown_means_no_card(m: Entry) -> None:
    m.h.inputs = None
    await m.run()
    assert_no_card(m)
    assert m.loads == []


@pytest.mark.parametrize("value", [RuntimeError("x"), True])
async def test_stopout_blocks(m: Entry, value: Any) -> None:
    m.h.stopout = value
    await m.run()
    assert_no_card(m)


async def test_guard_profile_unreadable(m: Entry) -> None:
    with patch.object(
        PushEngineDryRunCog, "_guard_profile", new=AsyncMock(return_value=None)
    ):
        await m.run()
    assert_no_card(m)


async def test_state_read_failure_is_not_empty(m: Entry) -> None:
    with patch.object(lcs, "get_open_long_calls", side_effect=RuntimeError("x")):
        await m.run()
    assert m.dms() == [] and m.loads == []
    m.h.mocks["claim"].assert_not_awaited()


@pytest.mark.parametrize(
    "row",
    [
        {"symbol": "AMD", "opt_type": "CALL", "quantity": 1, "user_id": None},
        {"symbol": "AMD", "opt_type": "CALL", "quantity": None, "user_id": 1},
    ],
    ids=["orphan", "unparsed"],
)
async def test_unparsable_position_rows_block(m: Entry, row: dict[str, Any]) -> None:
    m.rows = [row]
    await m.run()
    assert_no_card(m)


def _position(symbol: str, qty: int = 1, premium: float = 5.0) -> dict[str, Any]:
    return {
        "id": 1,
        "user_id": 1,
        "symbol": symbol,
        "opt_type": "CALL",
        "strike": 100.0,
        "expiry": "2027-03-19",
        "entry_price": premium,
        "quantity": qty,
        "category": "SPECULATIVE",
    }


@pytest.mark.parametrize("qty", [1, -1], ids=["long_call", "short_call"])
async def test_existing_call_on_symbol_blocks_without_loading(
    m: Entry, qty: int
) -> None:
    m.rows = [_position("NVDA", qty)]
    with patch.object(
        PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard
    ):  # 檔數上限 2，排除檔數造成的封鎖
        await m.run()
    assert m.dms() == [] and m.loads == []


# ── 進場窗、半日市、黑窗、旗標 ───────────────────────────────────
@pytest.mark.parametrize("hour,minute", [(10, 42), (11, 17)])
async def test_outside_window_loads_nothing(m: Entry, hour: int, minute: int) -> None:
    with patch(f"{L}.get_all_watchlist") as watch:
        await m.tick(m.h.new_cog(), hour, minute)
    watch.assert_not_called()
    assert m.accounts == 0 and m.loads == []
    assert_no_card(m)


async def test_last_tick_of_window_sends(m: Entry) -> None:
    await m.tick(m.h.new_cog(), 11, 12)
    assert len(m.dms()) == 1


async def test_real_clock_past_window_sends_nothing(m: Entry) -> None:
    m.clock = at(WED, 11, 15, 0)
    await m.run()
    assert_no_card(m)


async def test_half_day_sends_nothing(m: Entry) -> None:
    await m.tick(m.h.new_cog(), day=THANKSGIVING_HALF_DAY)
    assert_no_card(m)
    assert m.loads == [] and "半日市" in m.reasons()


async def test_macro_blackout_sends_nothing(m: Entry) -> None:
    event = {
        "event": "FOMC Interest Rate Decision",
        "event_time": "2026-12-02T19:00:00+00:00",
        "country": "US",
    }
    with patch(f"{M}.read_macro_events_between", return_value=[event]):
        await m.run()
    assert_no_card(m)
    assert m.loads == [] and "黑窗" in m.reasons()


@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
async def test_notif_settings_is_the_only_switch(m: Entry, enabled: bool) -> None:
    """真實 `notify()`、頻道設定與額度認領：關閉時不送、不占額度、不留待登記列。"""
    set_user_notification_setting(1, P1, enabled)
    m.h.bot.queue_dm = AsyncMock()
    m.h.mocks["claim"].side_effect = _REAL_CLAIM
    m.h.mocks["release"].side_effect = _REAL_RELEASE
    with (
        patch(f"{M}.notify", new=real_notify),
        patch(f"{M}.is_channel_enabled", new=real_is_channel_enabled),
        patch.object(push_state, "get_daily_state", _REAL_DAILY),
    ):
        cog = await m.run()
        await m.tick(cog, 10, 52)
    assert m.h.bot.queue_dm.await_count == int(enabled)
    used = _REAL_DAILY(1, MODE, WED.isoformat()).active_trades_today
    assert used == int(enabled)
    assert len(states()) == int(enabled)


async def test_closed_market_gate_loads_no_symbol(m: Entry) -> None:
    m.mdd_level = "YELLOW"
    cog = await m.run()
    await m.tick(cog, 10, 52)
    assert m.loads == []
    assert len(m.h.log_entries("LONG_CALL_ENTRY")) == 1


# ── 額度：已登記＋待登記 ─────────────────────────────────────────
async def _aggressive_guard(*_: Any) -> Any:
    return REGIME_PROFILE_AGGRESSIVE


async def seed_pending(
    symbol: str, premium: float, sent: str = "2026-12-01", contracts: int = 1
) -> None:
    assert await lcs.add_pending_card(
        1,
        MODE,
        f"{symbol} 2027-03-19 C100",
        symbol,
        "2027-03-19",
        100.0,
        sent_trade_date=sent,
        card_contracts=contracts,
        card_premium=premium,
        invalidation_line=90.0,
        line_source="FLIP",
    )


@pytest.mark.parametrize(
    "pending,sent_card",
    [
        ([("AMD", 5.0)], True),  # 500／3000、1／2 檔
        ([("AMD", 25.0)], False),  # 剩 500，買不起一口 800
        ([("AMD", 1.0), ("MU", 1.0)], False),  # 2 檔已滿
    ],
    ids=["room", "premium", "count"],
)
async def test_pending_cards_count_against_budget(
    m: Entry, pending: list[tuple[str, float]], sent_card: bool
) -> None:
    for symbol, premium in pending:
        await seed_pending(symbol, premium)
    with patch.object(PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard):
        await m.run()
    assert bool(m.dms()) is sent_card


async def test_registered_premium_counts_against_budget(m: Entry) -> None:
    m.rows = [_position("AMD", premium=25.0)]
    with patch.object(PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard):
        await m.run()
    assert m.dms() == []


async def test_expired_pending_window_frees_budget(m: Entry) -> None:
    await seed_pending("AMD", 25.0, sent="2026-11-27")
    with patch.object(PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard):
        await m.run()
    assert len(m.dms()) == 1


async def test_pending_on_same_symbol_blocks(m: Entry) -> None:
    await seed_pending("NVDA", 1.0)
    with patch.object(PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard):
        await m.run()
    assert m.dms() == [] and m.loads == []


async def test_put_collateral_pushes_to_scenario_a(m: Entry) -> None:
    # 現金 50,000 扣除 Put 擔保後不足 NAV 6% 即為情境 A
    m.collateral = 45_000.0
    await m.run()
    assert_no_card(m)


# ── 單日額度 ─────────────────────────────────────────────────────
async def test_claim_blocks_later_non_ch4_new_position(m: Entry) -> None:
    m.h.mocks["claim"].side_effect = _REAL_CLAIM
    m.h.mocks["release"].side_effect = _REAL_RELEASE
    with patch.object(push_state, "get_daily_state", _REAL_DAILY):
        cog = await m.run()
        assert len(m.dms()) == 1
        session = await cog._load_session(WED)
        assert session is not None
        from cogs.trading.push_engine_dry_run import _Tick

        later = _Tick(now_et=at(WED, 11, 45), trade_date=WED, session=session)
        later.cash_scenarios[1] = "A"
        request = SignalRequest("P1", "NEW_POSITION", "AMD", "CH1")
        decision = await cog._gate(later, 1, request, commit_cooldown=False)
        assert not decision.allowed
        assert await cog._claim_trade(later, 1, "CH1") is False


async def test_claim_failure_leaves_no_pending(m: Entry) -> None:
    m.h.mocks["claim"].return_value = False
    await m.run()
    assert m.dms() == [] and states() == []


# ── 送達判定 ─────────────────────────────────────────────────────
async def test_not_queued_removes_pending_and_retries(m: Entry) -> None:
    m.h.mocks["notify"].return_value = False
    cog = await m.run()
    assert states() == []
    m.h.mocks["release"].assert_awaited_once()
    m.h.mocks["notify"].return_value = True
    await m.tick(cog, 10, 52)
    (row,) = states()
    assert row.status == "PENDING" and len(m.dms()) == 2


async def test_channel_off_removes_pending_for_the_day(m: Entry) -> None:
    m.h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        cog = await m.run()
        await m.tick(cog, 10, 52)
    assert states() == [] and len(m.dms()) == 1


async def test_unknown_delivery_keeps_pending(m: Entry) -> None:
    m.h.mocks["notify"].side_effect = RuntimeError("x")
    cog = await m.run()
    assert len(states()) == 1
    m.h.mocks["release"].assert_not_awaited()
    await m.tick(cog, 10, 52)
    assert len(m.dms()) == 1


async def test_log_failure_before_send_removes_pending(m: Entry) -> None:
    async def _fail(entry: push_state.DryRunLogEntry) -> bool:
        if entry.event_kind == "LONG_CALL_ENTRY":
            raise RuntimeError("x")
        return await m.h._log(entry)

    with patch.object(push_state, "log_dry_run", side_effect=_fail):
        await m.run()
    assert states() == [] and m.dms() == []


async def test_pending_write_failure_sends_nothing(m: Entry) -> None:
    with patch.object(
        lcs, "add_pending_card", new=AsyncMock(side_effect=RuntimeError("x"))
    ):
        await m.run()
    assert_no_card(m)


async def test_existing_open_row_is_never_deleted(m: Entry) -> None:
    with patch.object(lcs, "add_pending_card", new=AsyncMock(return_value=False)):
        with patch.object(lcs, "delete_pending_card", new=AsyncMock()) as delete:
            await m.run()
    delete.assert_not_awaited()
    assert m.dms() == []


# ── 輪轉與日誌 ───────────────────────────────────────────────────
async def test_one_card_per_user_per_tick(m: Entry) -> None:
    m.watch = [(1, "AMD", True), (1, "NVDA", True)]
    with patch.object(PushEngineDryRunCog, "_guard_profile", new=_aggressive_guard):
        await m.run()
    assert len(m.dms()) == 1 and len(states()) == 1


async def test_rotation_eight_per_tick_once_per_day(m: Entry) -> None:
    symbols = [f"S{i:02d}" for i in range(10)]
    m.watch = [(1, s, True) for s in symbols]
    m.ivr = 90.0  # 確定結論：本日不再評估
    cog = await m.run()
    assert m.loads == symbols[:8]
    await m.tick(cog, 10, 52)
    assert m.loads == symbols
    await m.tick(cog, 10, 57)
    assert m.loads == symbols
    assert len(m.h.log_entries("LONG_CALL_ENTRY")) == 10


async def test_load_failure_is_retried_and_logged_once(m: Entry) -> None:
    m.ivr = None
    cog = await m.run()
    await m.tick(cog, 10, 52)
    assert m.loads == ["NVDA", "NVDA"]
    assert len(m.h.log_entries("LONG_CALL_ENTRY")) == 1
    m.ivr = 30.0
    await m.tick(cog, 10, 57)
    assert len(m.dms()) == 1


async def test_excluded_symbols_are_not_evaluated(m: Entry) -> None:
    m.watch = [(1, "BOXX", True), (1, "SQQQ", True)]
    await m.run()
    assert m.loads == [] and m.accounts == 0


async def test_phase_runs_after_cc_sell(m: Entry) -> None:
    cog = m.h.new_cog()
    order: list[str] = []

    def _spy(name: str) -> Any:
        async def _run(tick: Any) -> None:
            order.append(name)

        return _run

    for name in [n for n in dir(cog) if n.startswith("_phase_")]:
        setattr(cog, name, _spy(name))
    await m.tick(cog)
    assert order[order.index("_phase_cc_sell") + 1] == "_phase_long_call_entry"


# ── Skew 快取：不得把缺值留給 Tier 1 或下一輪 ──────────────────────
def skew_entry(cog: PushEngineDryRunCog, symbol: str = "NVDA") -> Any:
    return cog._ch1._skew_cache.get(symbol)


@pytest.mark.parametrize("case", ["cut_off", "own_timeout", "error", "skewless"])
async def test_failed_snapshot_leaves_no_skew_and_retries(m: Entry, case: str) -> None:
    patches: list[Any] = []
    if case == "cut_off":
        m.snap_delay = 0.5
        patches = [patch(f"{L}.ENTRY_SNAPSHOT_TIMEOUT_SECONDS", 0.05)]
    elif case == "own_timeout":
        m.snap_delay = 0.5
        patches = [
            patch("cogs.trading.push_engine_ch1.CH1_SNAPSHOT_TIMEOUT_SECONDS", 0.05)
        ]
    elif case == "error":
        m.snap_error = RuntimeError("x")
    else:
        m.snap = {"skew_percentile": None}
    for p in patches:
        p.start()
    try:
        cog = await m.run()
    finally:
        for p in reversed(patches):
            p.stop()
    assert m.dms() == [] and m.loads == ["NVDA"]
    assert skew_entry(cog) is None
    m.snap_delay, m.snap_error, m.snap = 0.0, None, {}
    await m.tick(cog, 10, 52)
    assert len(m.dms()) == 1
    assert skew_entry(cog)[1] == 50.0


async def test_no_snapshot_started_without_enough_budget(m: Entry) -> None:
    with patch(f"{L}.ENTRY_PHASE_BUDGET_SECONDS", 30.0):
        cog = await m.run()
    assert m.loads == [] and skew_entry(cog) is None
    assert_no_card(m)
    assert "時限用盡" in m.reasons()


async def test_phase_budget_runs_out(m: Entry) -> None:
    m.watch = [(1, "NVDA", True), (1, "TSLA", True)]
    m.ivr_delay = 5.0
    with (
        patch(f"{L}.ENTRY_PHASE_BUDGET_SECONDS", 1.0),
        patch(f"{L}.ENTRY_SNAPSHOT_TIMEOUT_SECONDS", 0.5),
    ):
        cog = await m.run()
    assert m.loads == ["NVDA"]
    assert_no_card(m)
    assert "時限用盡" in m.reasons() and "IVR" not in m.reasons()
    # 時限中斷不算定案：下一輪照常評估
    m.ivr_delay = 0.0
    await m.tick(cog, 10, 52)
    assert len(m.dms()) == 1


# ── 日誌：可重試原因不得蓋掉定案原因 ─────────────────────────────
async def test_retryable_reason_does_not_hide_final_reason(m: Entry) -> None:
    m.ivr = None
    cog = await m.run()
    await m.tick(cog, 10, 52)
    m.ivr = 90.0
    await m.tick(cog, 10, 57)
    await m.tick(cog, 11, 2)
    rows = [r for r in m.h.log_entries("LONG_CALL_ENTRY") if r["symbol"] == "NVDA"]
    assert [r["reasons"] for r in rows] == [["IVR 缺值"], ["IVR 90 ≥ 60，權利金過貴"]]


# ── 使用者隔離 ───────────────────────────────────────────────────
@pytest.mark.parametrize("cash", [5_000.0, math.nan], ids=["scenario_a", "unknown"])
async def test_one_users_refusal_does_not_block_another(m: Entry, cash: float) -> None:
    m.h.user_ids = [1, 2]
    m.watch = [(1, "NVDA", True), (2, "NVDA", True)]
    m.cash_by_user = {1: cash}
    await m.run()
    assert m.h.mocks["notify"].await_args_list[-1].args[1] == 2
    assert len(m.dms()) == 1
    assert states(1) == [] and len(states(2)) == 1
    assert m.loads == ["NVDA"]


async def test_one_users_send_failure_does_not_block_another(m: Entry) -> None:
    m.h.user_ids = [1, 2]
    m.watch = [(1, "NVDA", True), (2, "NVDA", True)]

    async def _add(user_id: int, *args: Any, **kwargs: Any) -> bool:
        if user_id == 1:
            raise RuntimeError("x")
        return await _REAL_ADD(user_id, *args, **kwargs)

    with patch.object(lcs, "add_pending_card", side_effect=_add):
        await m.run()
    assert states(1) == [] and len(states(2)) == 1
    assert len(m.dms()) == 1


# ── 出卡前的即時報價 ─────────────────────────────────────────────────
async def test_card_uses_live_quote_and_shows_quote_time(m: Entry) -> None:
    m.live = candidate(bid=8.8, ask=9.0)
    await m.run()
    (text,) = m.dms()
    assert "限價 $9.00" in text and "即時報價時間" in text
    assert states()[0].card_premium == 9.0


@pytest.mark.parametrize(
    "live",
    [
        None,
        candidate(bid=None),
        candidate(bid=0.0),
        candidate(ask=None),
        candidate(bid=8.0, ask=7.0),
        candidate(delta=0.2),
        candidate(bid=20.0, ask=21.0),  # 超過單筆上限
    ],
)
async def test_bad_live_quote_means_no_card_and_retries(
    m: Entry, live: Optional[LongCallCandidate]
) -> None:
    m.live = live
    cog = await m.run()
    assert_no_card(m)
    m.live = "SAME"
    await m.tick(cog, 10, 52)
    assert len(m.dms()) == 1


async def test_live_quote_triggering_exit_rule_is_retryable(m: Entry) -> None:
    m.live = candidate(bid=1.0, ask=8.0)  # 以 mid 估值即觸發硬停損
    cog = await m.run()
    assert_no_card(m)
    m.live = "SAME"
    await m.tick(cog, 10, 52)
    assert len(m.dms()) == 1
