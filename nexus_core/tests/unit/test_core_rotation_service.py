"""單元測試：services/core_rotation_service.py。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Optional

import market_time
import pytest
from database.connection import execute_write_async
from database.core_rotation_state import CoreRotationRecord
from database.escape_valve_state import (
    load_escape_valve_state,
    save_escape_valve_state,
)
from market_analysis import index_microstructure
from market_analysis.escape_valve import (
    FAIL_CLOSED_ESCAPE_VALVE_STATE,
    INITIAL_ESCAPE_VALVE_STATE,
    STATUS_ACTIVE_COOLDOWN,
    STATUS_RECOVERY_STAGE_1,
    EscapeValveObservation,
    EscapeValveState,
    evaluate_escape_valve_eod,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_NORMAL,
    HyOasState,
)
from market_analysis.mdd_guard import (
    STATE_NORMAL,
    STATE_RED,
    STATE_YELLOW,
    MddView,
)
from market_analysis.regime_allocation import RegimeClose
from market_analysis.regime_hysteresis import replay_regime_state, unreadable_state
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    ProfileSelectorState,
)
from services import account_snapshot as snapshot_mod
from services import core_rotation_service as mod
from services import regime_state_service
from services.account_snapshot import AccountSnapshot, RotationLeg
from services.escape_valve_service import EscapeValveBlock
from services.tactical_buffer_trigger_service import TacticalTrigger

UID = 990077
TODAY = date(2026, 12, 23)
LATEST = date(2026, 12, 22)
NOW = datetime(2026, 12, 23, 10, 5, tzinfo=market_time.ny_tz)


def _ts(moment: datetime = NOW) -> int:
    return int(moment.timestamp())


def _closes(regime: str, buffer: Optional[float] = None) -> list[RegimeClose]:
    """兩個收盤；未給緩衝時體制 B 收在 Flip 下方、其餘在上方。"""
    if buffer is None:
        buffer = -0.8 if regime == "B" else 0.8
    return [
        RegimeClose(day, regime, buffer, 15.0, 0.9)  # type: ignore[arg-type]
        for day in (date(2026, 12, 21), LATEST)
    ]


def _legs(
    boxx: float = 1000.0,
    spy: float = 0.0,
    qqq: float = 0.0,
    *,
    locked: float = 0.0,
    price_time: Optional[int] = None,
) -> dict[str, RotationLeg]:
    stamp = _ts() if price_time is None else price_time
    return {
        "BOXX": RotationLeg("BOXX", boxx, 100.0, stamp, 0.0),
        "SPY": RotationLeg("SPY", spy, 500.0, stamp, locked),
        "QQQ": RotationLeg("QQQ", qqq, 400.0, stamp, locked),
    }


def _snapshot(
    *,
    nav: Optional[float] = 100_000.0,
    cash: Optional[float] = 0.0,
    collateral: Optional[float] = 0.0,
    legs: Optional[dict[str, RotationLeg]] = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        nav=nav,
        boxx_shares=None,
        boxx_price=None,
        held_qty={},
        unknown_reasons=(),
        cash=cash,
        rotation_legs=_legs() if legs is None else legs,
        short_put_collateral=collateral,
    )


def _profile(
    entry: str = "CONSERVATIVE", observed: date = LATEST
) -> ProfileSelectorState:
    return ProfileSelectorState(
        entry_profile=entry,  # type: ignore[arg-type]
        guard_profile="CONSERVATIVE",
        upgrade_streak=0,
        last_observed_trade_date=observed,
        reason_code="",
        last_regime="A",
    )


@dataclass
class Sources:
    """各資料來源的假實作；欄位為 Exception 時讀取即拋出。"""

    closes: Any = field(default_factory=lambda: _closes("B"))
    c_dates: Any = field(default_factory=frozenset)
    record: Any = None
    mdd: Any = STATE_NORMAL
    last_dd: Any = -0.01
    eval_date: Any = LATEST
    ok_snapshot: Any = LATEST
    eod_reading: Any = True
    flat: Any = False
    hy: Any = field(default_factory=lambda: (_hy_state(), True))
    block: Any = None
    valve: Any = None
    profile: Any = field(default_factory=lambda: (PROFILE_MODE_AUTO, _profile(), True))
    tactical: Any = False
    # 開關開啟時預設宏觀條件成立
    trigger: Any = field(
        default_factory=lambda: TacticalTrigger(True, ("測試條件",), ())
    )
    lots: Any = ()
    # 即時體制輸入；None 表示讀不到
    inputs: Any = None
    snapshot: Any = field(default_factory=_snapshot)


def _hy_state(observed: Optional[date] = LATEST) -> HyOasState:
    return replace(INITIAL_HY_OAS_STATE, last_fred_date=observed)


def _give(value: Any) -> Any:
    if isinstance(value, BaseException):
        raise value
    return value


@pytest.fixture
def src(monkeypatch: pytest.MonkeyPatch) -> Sources:
    sources = Sources()

    async def _mdd(user_id: int, today: date) -> MddView:
        state = _give(sources.mdd)
        return MddView(state, state, True, None, 0, sources.last_dd, sources.eval_date)

    async def _ok_snapshot(user_id: int, today: date) -> Any:
        return _give(sources.ok_snapshot)

    async def _eod(user_id: int, trading_date: date) -> Any:
        return _give(sources.eod_reading)

    async def _flat(user_id: int, today: date) -> Any:
        return _give(sources.flat)

    async def _hy() -> Any:
        return _give(sources.hy)

    async def _block(user_id: int) -> Any:
        return _give(sources.block)

    async def _profile_inputs(user_id: int) -> Any:
        return _give(sources.profile)

    async def _state(now: Any = None) -> Any:
        try:
            closes = _give(sources.closes)
            c_dates = _give(sources.c_dates)
        except Exception:
            return unreadable_state("體制收盤紀錄讀取失敗")
        return replay_regime_state(
            closes,
            latest_expected=date.fromisoformat(
                market_time.get_last_completed_trading_date(now)
            ),
            is_trading_day=market_time.is_nyse_trading_day,
            intraday_c_dates=c_dates,
        )

    async def _trigger(now: Any) -> Any:
        return _give(sources.trigger)

    async def _lots(user_id: int, price_of: Any) -> Any:
        return _give(sources.lots)

    async def _inputs() -> Any:
        return _give(sources.inputs)

    monkeypatch.setattr(index_microstructure, "get_market_regime_inputs", _inputs)

    async def _snap(bot: Any, user_id: int, **kwargs: Any) -> Any:
        assert kwargs == {"need_rotation_legs": True, "today": TODAY}
        return _give(sources.snapshot)

    fakes = {
        "load_regime_state": _state,
        "load_tactical_trigger": _trigger,
        "load_valued_lots": _lots,
        "load_latest_core_rotation": lambda uid: _give(sources.record),
        "get_effective_mdd_view": _mdd,
        "last_ok_snapshot_date": _ok_snapshot,
        "has_eod_reading": _eod,
        "is_account_flat_strict": _flat,
        "get_hy_oas_state_strict": _hy,
        "get_escape_valve_entry_block": _block,
        "load_escape_valve_state": lambda uid: _give(sources.valve),
        "load_effective_inputs": _profile_inputs,
        "get_tactical_buffer_strict": lambda uid: _give(sources.tactical),
        "load_account_snapshot": _snap,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(mod, name, fake)
    monkeypatch.setattr(
        market_time, "get_last_completed_trading_date", lambda now: LATEST.isoformat()
    )
    return sources


async def _decide(
    live: Any = "B",
    buffer: Optional[float] = 0.8,
    *,
    now: datetime = NOW,
    clock: Optional[datetime] = None,
    vts: Optional[float] = 0.9,
) -> mod.CoreRotationDecision:
    market = await mod.load_rotation_market_context(
        live_regime=live, spx_buffer_pct=buffer, now=now
    )
    market = replace(market, vts_ratio=vts)
    at = clock or now
    return await mod.decide_core_rotation(None, UID, market=market, clock=lambda: at)


def _orders(decision: mod.CoreRotationDecision) -> list[tuple[str, str, int]]:
    if decision.plan is None:
        return []
    return [(o.symbol, o.side, o.shares) for o in decision.plan.orders]


def _core(decision: mod.CoreRotationDecision, side: str) -> float:
    prices = {"SPY": 500.0, "QQQ": 400.0}
    return sum(
        shares * prices[symbol]
        for symbol, order_side, shares in _orders(decision)
        if order_side == side and symbol in prices
    )


def _stale(symbol: str, price_time: Optional[int]) -> AccountSnapshot:
    legs = _legs()
    legs[symbol] = replace(legs[symbol], price_time=price_time)
    return _snapshot(legs=legs)


def _missing(symbol: str, **changes: Any) -> AccountSnapshot:
    legs = _legs()
    legs[symbol] = replace(legs[symbol], **changes)
    return _snapshot(legs=legs)


_BOOM = RuntimeError("boom")


@pytest.mark.parametrize(
    "name,value",
    [
        ("closes", _BOOM),
        ("c_dates", _BOOM),
        ("record", _BOOM),
        ("mdd", _BOOM),
        ("mdd", "毀損值"),
        ("hy", (HY_OAS_UNAVAILABLE_STATE, False)),
        ("hy", (HY_OAS_UNAVAILABLE_STATE, True)),
        ("hy", _BOOM),
        ("block", EscapeValveBlock("讀取失敗", True)),
        ("block", _BOOM),
        ("valve", _BOOM),
        ("profile", (PROFILE_MODE_LOCKED, None, False)),
        ("profile", _BOOM),
        ("tactical", _BOOM),
        ("snapshot", _BOOM),
        ("snapshot", OverflowError("int too large")),
        ("snapshot", _snapshot(nav=None)),
        ("snapshot", _snapshot(cash=None)),
        ("snapshot", _snapshot(collateral=None)),
        ("snapshot", replace(_snapshot(), rotation_legs=None)),
        ("snapshot", _missing("BOXX", quantity=None)),
        ("snapshot", _missing("SPY", price=None)),
        ("snapshot", _stale("BOXX", None)),
        ("snapshot", _stale("SPY", None)),
        ("snapshot", _stale("QQQ", None)),
        ("snapshot", _stale("BOXX", _ts() - mod.QUOTE_MAX_AGE_SECONDS - 1)),
        ("snapshot", _stale("SPY", _ts() - mod.QUOTE_MAX_AGE_SECONDS - 1)),
        ("snapshot", _stale("QQQ", _ts() + 61)),
    ],
)
async def test_any_source_failure_yields_no_orders(
    src: Sources, name: str, value: Any
) -> None:
    # 積極模式需讀得到進場模式，故一併以體制 A 驗證
    for regime in ("B", "A"):
        src.closes = _closes(regime)
        setattr(src, name, value)
        decision = await _decide(regime)
        if name == "profile" and regime == "B":
            continue  # 進場模式只影響體制 A
        assert decision.status in ("INSUFFICIENT_DATA", "HOLD")
        assert _orders(decision) == []
        assert decision.plan is None


async def test_b_confirmed_sells_boxx_and_buys_core(src: Sources) -> None:
    decision = await _decide("B")
    assert decision.status == "READY"
    orders = _orders(decision)
    assert ("BOXX", "SELL") in [(s, side) for s, side, _ in orders]
    assert {s for s, side, _ in orders if side == "BUY"} == {"SPY", "QQQ"}
    assert all(isinstance(shares, int) and shares > 0 for _, _, shares in orders)
    assert decision.target_key == "B|core_first|0|B"


async def test_live_c_without_history_targets_thirty_percent(src: Sources) -> None:
    src.closes = []
    src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=125))
    decision = await _decide("C", None)
    assert decision.status == "READY"
    assert decision.target is not None and decision.target.boxx_floor == 0.30
    assert _core(decision, "SELL") > 0
    assert {s for s, _, _ in _orders(decision)} <= {"SPY", "QQQ", "BOXX"}


async def test_confirmed_a_live_b_holds(src: Sources) -> None:
    src.closes = _closes("A")
    decision = await _decide("B", -0.5)
    assert decision.status == "HOLD" and _orders(decision) == []


async def test_single_close_confirms_and_stale_or_unknown_holds(
    src: Sources,
) -> None:
    src.closes = _closes("B")[1:]
    assert (await _decide("B")).status == "READY"
    assert (await _decide("UNKNOWN")).status == "INSUFFICIENT_DATA"
    src.closes = _closes("B")[:1]
    assert (await _decide("B")).status == "INSUFFICIENT_DATA"


async def test_half_zone_holds_without_buying_core(src: Sources) -> None:
    src.closes = _closes("A")
    src.snapshot = _snapshot(legs=_legs(boxx=200, spy=100, qqq=75))
    decision = await _decide("A", 0.3)
    assert decision.status == "NO_ACTION"
    assert _orders(decision) == []


async def test_aggressive_never_sells_core(src: Sources) -> None:
    src.closes = _closes("A")
    src.profile = (PROFILE_MODE_AUTO, _profile("AGGRESSIVE"), True)
    src.snapshot = _snapshot(legs=_legs(boxx=200, spy=100, qqq=75))
    decision = await _decide("A", 1.5)
    assert decision.target is not None and decision.target.zone == "AGGRESSIVE"
    assert _core(decision, "SELL") == 0 and _core(decision, "BUY") > 0
    # VTS 未知即退回保守
    unknown = await _decide("A", 1.5, vts=None)
    assert unknown.target is not None and unknown.target.zone == "CONSERVATIVE"


async def test_fully_locked_is_cc_blocked_and_repeat_only_after_sent(
    src: Sources,
) -> None:
    src.closes = _closes("A")
    src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=100, locked=100))
    decision = await _decide("C", 1.5)
    assert decision.status == "CC_BLOCKED" and _orders(decision) == []
    assert decision.target_key is not None

    record = CoreRotationRecord(
        UID, LATEST, decision.target_key, "C", "SENT", True, None
    )
    src.record = record
    assert (await _decide("C", 1.5)).status == "HOLD"
    src.record = replace(record, status="CLAIMED")
    assert (await _decide("C", 1.5)).status == "CC_BLOCKED"


async def test_record_dated_today_holds(src: Sources) -> None:
    src.record = CoreRotationRecord(UID, TODAY, "k", "B", "CLAIMED", False, None)
    assert (await _decide("B")).status == "HOLD"


async def test_mdd_red_holds_and_yellow_blocks_buys(src: Sources) -> None:
    src.mdd = STATE_RED
    assert (await _decide("B")).status == "HOLD"
    src.mdd = STATE_YELLOW
    decision = await _decide("B")
    assert decision.status == "NO_ACTION" and _core(decision, "BUY") == 0


async def test_stale_selector_only_matters_in_regime_a(src: Sources) -> None:
    stale = _profile(observed=date(2026, 12, 21))
    src.profile = (PROFILE_MODE_AUTO, stale, True)
    assert (await _decide("B")).status == "READY"
    src.closes = _closes("A")
    assert (await _decide("A")).status == "INSUFFICIENT_DATA"
    # 固定保守或尚無狀態列視為非積極
    src.profile = (PROFILE_MODE_LOCKED, stale, True)
    assert (await _decide("A")).status == "READY"
    src.profile = (PROFILE_MODE_AUTO, None, True)
    assert (await _decide("A")).status == "READY"


async def test_collateral_above_cash_blocks_core_buys(src: Sources) -> None:
    src.snapshot = _snapshot(cash=10_000.0, collateral=20_000.0)
    decision = await _decide("B")
    assert decision.status == "NO_ACTION" and _core(decision, "BUY") == 0


async def test_quote_age_uses_clock_after_snapshot(src: Sources) -> None:
    later = NOW + timedelta(seconds=mod.QUOTE_MAX_AGE_SECONDS + 1)
    assert (await _decide("B", clock=later)).status == "INSUFFICIENT_DATA"
    edge = NOW + timedelta(seconds=mod.QUOTE_MAX_AGE_SECONDS)
    assert (await _decide("B", clock=edge)).status == "READY"


async def test_valve_stage1_refills_only_in_first_window(src: Sources) -> None:
    src.valve = replace(INITIAL_ESCAPE_VALVE_STATE, status=STATUS_RECOVERY_STAGE_1)
    src.block = EscapeValveBlock("第 1 階", False)
    inside = await _decide("B")
    assert inside.status == "READY" and _core(inside, "BUY") > 0
    later = NOW.replace(hour=11, minute=0)
    src.snapshot = _snapshot(legs=_legs(price_time=_ts(later)))
    outside = await _decide("B", now=later)
    assert outside.status == "NO_ACTION" and _core(outside, "BUY") == 0


async def test_valve_spx_buffer_is_passed_as_decimal(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Optional[float]] = []
    real = mod.resolve_escape_valve_policy

    def _spy(state: EscapeValveState, **kwargs: Any) -> Any:
        seen.append(kwargs["spx_buffer"])
        return real(state, **kwargs)

    monkeypatch.setattr(mod, "resolve_escape_valve_policy", _spy)
    src.valve = FAIL_CLOSED_ESCAPE_VALVE_STATE
    src.block = EscapeValveBlock("冷卻", False)
    await _decide("B", 0.8)
    assert seen == [pytest.approx(0.008)]


async def test_valve_silence_holds(src: Sources) -> None:
    src.valve = replace(
        FAIL_CLOSED_ESCAPE_VALVE_STATE, mdd_red_silence_days_remaining=2
    )
    src.block = EscapeValveBlock("靜默", False)
    assert (await _decide("B")).status == "HOLD"


async def test_valve_block_disables_aggressive(src: Sources) -> None:
    src.closes = _closes("A")
    src.profile = (PROFILE_MODE_AUTO, _profile("AGGRESSIVE"), True)
    legs = _legs(boxx=100, spy=100, qqq=100)  # BOXX 1 萬、核心 9 萬

    src.snapshot = _snapshot(legs=legs)
    src.valve = replace(FAIL_CLOSED_ESCAPE_VALVE_STATE, triggered_by_hy_oas_red=True)
    src.block = EscapeValveBlock("冷卻", False)
    cooldown = await _decide("A", 1.5)
    assert cooldown.status == "READY"
    assert cooldown.target is not None and not cooldown.target.stock_first
    assert 0 < _core(cooldown, "SELL") <= 30_000

    # 逼近上限封鎖：狀態列仍為 INACTIVE（或尚無列）
    for state in (INITIAL_ESCAPE_VALVE_STATE, None):
        src.valve = state
        src.block = EscapeValveBlock("逼近上限", False)
        near = await _decide("A", 1.5)
        assert near.status == "NO_ACTION"
        assert _core(near, "SELL") == 0 and _core(near, "BUY") == 0


async def test_fault_rebuilt_valve_never_sells_core(
    src: Sources, monkeypatch: pytest.MonkeyPatch, db_conn: Any
) -> None:
    state, _ = evaluate_escape_valve_eod(
        FAIL_CLOSED_ESCAPE_VALVE_STATE,
        EscapeValveObservation(
            trade_date=LATEST,
            guard_mode="CONSERVATIVE",
            rolling_30d_mdd=-0.01,
            hy_tier=TIER_NORMAL,
            hy_oas_locked=False,
            hy_oas_not_making_5d_high=True,
            spx_buffer=0.02,
            vts=0.9,
        ),
    )
    assert state.status == STATUS_ACTIVE_COOLDOWN
    assert state != FAIL_CLOSED_ESCAPE_VALVE_STATE
    await save_escape_valve_state(UID, state)
    monkeypatch.setattr(mod, "load_escape_valve_state", load_escape_valve_state)
    try:
        src.block = EscapeValveBlock("冷卻", False)
        src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=125))
        decision = await _decide("B")
        assert decision.target is not None
        assert not decision.target.allow_core_sell
        assert _core(decision, "SELL") == 0 and _core(decision, "BUY") == 0
    finally:
        await execute_write_async(
            "DELETE FROM escape_valve_state WHERE user_id = ?", (UID,)
        )


async def test_context_uses_real_last_completed_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, date] = {}

    def _closes_fake(*, until: date, limit: int) -> list[RegimeClose]:
        calls["until"] = until
        return _closes("B")

    def _c_fake(*, since: date) -> frozenset[date]:
        calls["since"] = since
        return frozenset()

    monkeypatch.setattr(regime_state_service, "load_regime_closes", _closes_fake)
    monkeypatch.setattr(regime_state_service, "load_regime_intraday_c", _c_fake)
    regime_state_service.clear_regime_state_cache()
    market = await mod.load_rotation_market_context(
        live_regime="B", spx_buffer_pct=0.8, now=NOW
    )
    assert market.ok and market.latest_expected == LATEST
    assert calls == {"until": LATEST, "since": date(2026, 12, 21)}
    assert type(calls["until"]) is date

    naive = await mod.load_rotation_market_context(
        live_regime="B", spx_buffer_pct=0.8, now=NOW.replace(tzinfo=None)
    )
    assert not naive.ok
    regime_state_service.clear_regime_state_cache()


async def test_cancelled_propagates(src: Sources) -> None:
    src.hy = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _decide("B")


async def test_huge_option_quantity_is_insufficient(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真實快照函式遇到荒謬口數會拋例外，服務須接住。"""
    metadata = json.dumps(
        {"opt_type": "call", "quantity": -1e308, "expiry": "2027-01-15"}
    )

    async def _snap(*args: Any, **kwargs: Any) -> Any:
        snapshot_mod._cc_locked_shares("SPY", [("SPY", metadata)], TODAY)
        raise AssertionError("應已拋出例外")

    monkeypatch.setattr(mod, "load_account_snapshot", _snap)
    decision = await _decide("B")
    assert decision.status == "INSUFFICIENT_DATA"
    assert decision.reasons == ("帳戶快照讀取失敗",)


# ---------------------------------------------------------------------------
# 資料新鮮度、擔保金、忽略卡
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "observed,fresh",
    [
        (None, False),
        (TODAY + timedelta(days=1), False),
        (date(2026, 12, 16), False),  # 落後 4 個交易日
        (date(2000, 1, 3), False),
        (date(2026, 12, 17), True),  # 落後 3 個交易日
    ],
)
async def test_hy_unobserved_or_stale_is_insufficient(
    src: Sources, observed: Optional[date], fresh: bool
) -> None:
    src.hy = (_hy_state(observed), True)
    decision = await _decide("B")
    assert decision.status == ("READY" if fresh else "INSUFFICIENT_DATA")
    assert (decision.plan is not None) == fresh


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"last_dd": None}, "INSUFFICIENT_DATA"),
        ({"last_dd": float("nan")}, "INSUFFICIENT_DATA"),
        ({"eval_date": None}, "INSUFFICIENT_DATA"),
        ({"eval_date": TODAY + timedelta(days=1)}, "INSUFFICIENT_DATA"),
        ({"eval_date": date(2026, 12, 18)}, "INSUFFICIENT_DATA"),  # 落後 2 日
        ({"eval_date": date(2026, 12, 21)}, "READY"),  # 落後 1 日
        # 評估日新鮮但沿用舊讀值
        ({"ok_snapshot": date(2026, 12, 18)}, "INSUFFICIENT_DATA"),
        ({"ok_snapshot": None}, "INSUFFICIENT_DATA"),
        ({"ok_snapshot": TODAY + timedelta(days=1)}, "INSUFFICIENT_DATA"),
        # 當日快照 ok 但只有一筆，收盤算不出回撤
        ({"ok_snapshot": TODAY, "eod_reading": False}, "INSUFFICIENT_DATA"),
        ({"ok_snapshot": TODAY, "eod_reading": False, "flat": True}, "READY"),
        # 從未評估：零部位放行，有部位不放行
        ({"last_dd": None, "eval_date": None, "flat": True}, "READY"),
        ({"last_dd": None, "eval_date": None}, "INSUFFICIENT_DATA"),
        ({"ok_snapshot": _BOOM, "flat": True}, "INSUFFICIENT_DATA"),
        ({"eod_reading": _BOOM, "flat": True}, "INSUFFICIENT_DATA"),
        ({"flat": _BOOM, "last_dd": None}, "INSUFFICIENT_DATA"),
        ({"mdd": STATE_RED, "eval_date": None, "last_dd": None}, "HOLD"),
    ],
)
async def test_mdd_unobserved_or_stale_is_insufficient(
    src: Sources, changes: dict[str, Any], expected: str
) -> None:
    for name, value in changes.items():
        setattr(src, name, value)
    decision = await _decide("B")
    assert decision.status == expected
    assert (decision.plan is not None) == (expected == "READY")


async def test_put_collateral_counts_toward_floor(src: Sources) -> None:
    src.closes = _closes("C")
    src.snapshot = _snapshot(
        cash=30_000.0, collateral=30_000.0, legs=_legs(boxx=0, spy=70, qqq=87.5)
    )
    decision = await _decide("C")
    assert decision.status == "NO_ACTION" and _orders(decision) == []
    assert decision.collateral_gap_usd == 0.0


async def test_collateral_gap_reported(src: Sources) -> None:
    src.snapshot = _snapshot(cash=10_000.0, collateral=23_456.0)
    decision = await _decide("B")
    assert decision.collateral_gap_usd == pytest.approx(13_456.0)
    assert _core(decision, "BUY") == 0
    assert decision.reasons
    text = "".join(decision.reasons)
    for amount in ("13456", "13,456", "23456", "23,456"):
        assert amount not in text


async def test_min_action_none_is_insufficient(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "resolve_min_trade_usd", lambda nav: None)
    decision = await _decide("B")
    assert decision.status == "INSUFFICIENT_DATA" and decision.plan is None


async def _sent_record(src: Sources) -> CoreRotationRecord:
    """以目前來源產生一張卡，回傳其已送出的紀錄。"""
    card = await _decide("B")
    assert card.status == "READY" and card.target_key is not None
    return CoreRotationRecord(
        UID, LATEST, card.target_key, "B", "SENT", False, card.plan_json
    )


async def test_ignored_card_not_resent(src: Sources) -> None:
    record = await _sent_record(src)
    src.record = record
    held = await _decide("B")
    assert held.status == "HOLD" and held.plan is None and held.plan_json is None

    for unreadable in (None, "", "{", '{"v": 2}', "[" * 100_000):
        src.record = replace(record, plan_json=unreadable)
        assert (await _decide("B")).status == "HOLD"

    for changed in (
        replace(record, target_key="B|core_first|20"),
        replace(record, trade_date=date(2026, 12, 18)),  # 早於本次確認起日
        replace(record, status="CLAIMED"),
    ):
        src.record = changed
        assert (await _decide("B")).status == "READY"

    src.record = record
    market = await mod.load_rotation_market_context(
        live_regime="B", spx_buffer_pct=0.8, now=NOW
    )
    changed_target = await mod.decide_core_rotation(
        None, UID, market=market, clock=lambda: NOW, target_changed_since=True
    )
    assert changed_target.status == "READY"

    # 同方向但持股已變（使用者已行動）
    src.snapshot = _snapshot(legs=_legs(boxx=900))
    assert (await _decide("B")).status == "READY"


async def test_ignored_card_direction_change_is_resent(src: Sources) -> None:
    record = await _sent_record(src)
    assert record.plan_json is not None
    data = json.loads(record.plan_json)
    for order in data["orders"]:
        order["side"] = "SELL" if order["side"] == "BUY" else "BUY"
    src.record = replace(record, plan_json=json.dumps(data))
    assert (await _decide("B")).status == "READY"


async def test_unblocked_card_is_sent_again(src: Sources) -> None:
    src.closes = _closes("A")
    src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=100, locked=100))
    blocked = await _decide("C", 1.5)
    assert blocked.status == "CC_BLOCKED" and blocked.target_key is not None
    record = CoreRotationRecord(
        UID, LATEST, blocked.target_key, "C", "SENT", True, blocked.plan_json
    )
    src.record = record
    src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=100))
    assert (await _decide("C", 1.5)).status == "READY"

    # 受阻重複：目標曾改變或紀錄早於確認起日時不抑制
    src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=100, locked=100))
    assert (await _decide("C", 1.5)).status == "HOLD"
    src.record = replace(record, trade_date=date(2026, 12, 18))
    assert (await _decide("C", 1.5)).status == "CC_BLOCKED"
    src.record = record
    market = await mod.load_rotation_market_context(
        live_regime="C", spx_buffer_pct=1.5, now=NOW
    )
    changed = await mod.decide_core_rotation(
        None, UID, market=market, clock=lambda: NOW, target_changed_since=True
    )
    assert changed.status == "CC_BLOCKED"


async def test_plan_json_round_trip(src: Sources) -> None:
    for spy, qqq in ((0.0, 0.0), (-10.0, 25.0)):
        src.snapshot = _snapshot(
            nav=123_456.0, cash=7_890.0, legs=_legs(boxx=1000, spy=spy, qqq=qqq)
        )
        decision = await _decide("B")
        assert decision.status == "READY" and decision.plan_json is not None
        parsed = mod.parse_plan_json(decision.plan_json)
        assert parsed is not None
        assert parsed.quantities == {"BOXX": 1000.0, "SPY": spy, "QQQ": qqq}
        assert parsed.orders == {(s, side) for s, side, _ in _orders(decision)}
        data = json.loads(decision.plan_json)
        assert set(data) == {"v", "quantities", "sellable", "blocked", "orders"}
        assert all(set(o) == {"symbol", "side", "shares"} for o in data["orders"])
        for secret in ("123456", "7890", "500.0", "400.0"):
            assert secret not in decision.plan_json


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "null",
        "[]",
        '{"v": true, "quantities": {"BOXX": 1, "SPY": 1, "QQQ": 1}, "orders": []}',
        '{"v": 1, "quantities": {"BOXX": 1, "SPY": 1}, "orders": []}',
        '{"v": 1, "quantities": {"BOXX": NaN, "SPY": 1, "QQQ": 1}, "orders": []}',
        '{"v": 1, "quantities": {"BOXX": "1", "SPY": 1, "QQQ": 1}, "orders": []}',
        '{"v": 1, "quantities": {"BOXX": 1, "SPY": 1, "QQQ": 1}, "orders": {}}',
        '{"v": 1, "quantities": {"BOXX": 1, "SPY": 1, "QQQ": 1},'
        ' "orders": [{"symbol": "SPY", "side": "HOLD", "shares": 1}]}',
    ],
)
def test_plan_json_rejects_malformed(raw: Optional[str]) -> None:
    assert mod.parse_plan_json(raw) is None


async def test_future_dated_record_holds(src: Sources) -> None:
    src.record = CoreRotationRecord(
        UID, TODAY + timedelta(days=5), "k", "B", "SENT", False, None
    )
    decision = await _decide("B")
    assert decision.status == "HOLD" and decision.plan is None


async def test_valve_not_inactive_without_block_is_treated_as_active(
    src: Sources,
) -> None:
    src.valve = replace(FAIL_CLOSED_ESCAPE_VALVE_STATE, triggered_by_hy_oas_red=True)
    src.block = None
    decision = await _decide("B")
    assert decision.target is not None and decision.target.boxx_floor > 0
    assert _core(decision, "BUY") == 0
