"""輪動決策強化：受阻重送、BOXX 鎖定、補買下限、安全檢查與卡片輸入。"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import replace
from typing import Any, Optional

import pytest
from database.core_rotation_state import CoreRotationRecord
from market_analysis import regime_allocation as ra
from market_analysis.mdd_guard import STATE_RED
from market_analysis.regime_profile import PROFILE_MODE_AUTO

from services import core_rotation_service as mod
from tests.unit import test_core_rotation_service as base
from tests.unit import test_entry_funding as funding

# 沿用決策服務測試的假資料來源
src = base.src

NAV = 100_000.0


async def _blocked_record(src: base.Sources) -> CoreRotationRecord:
    """兩腿皆遭 CC 鎖定的已送出紀錄。"""
    src.closes = base._closes("A")
    src.profile = (PROFILE_MODE_AUTO, base._profile("AGGRESSIVE"), True)
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=100, locked=100))
    card = await base._decide("A", 1.5)
    assert card.status == "CC_BLOCKED" and card.target_key is not None
    record = CoreRotationRecord(
        base.UID, base.LATEST, card.target_key, "A", "SENT", True, card.plan_json
    )
    src.record = record
    return record


def _edit_plan(record: CoreRotationRecord, **changes: Any) -> CoreRotationRecord:
    assert record.plan_json is not None
    data = json.loads(record.plan_json)
    data.update(changes)
    return replace(record, plan_json=json.dumps(data))


async def test_blocked_repeat_direction_change_resends(src: base.Sources) -> None:
    record = await _blocked_record(src)
    src.record = _edit_plan(
        record, orders=[{"symbol": "SPY", "side": "BUY", "shares": 1}]
    )
    assert (await base._decide("A", 1.5)).status == "CC_BLOCKED"


async def test_blocked_repeat_one_cc_closed_resends(src: base.Sources) -> None:
    await _blocked_record(src)
    legs = base._legs(boxx=0, spy=100, qqq=100, locked=100)
    legs["SPY"] = replace(legs["SPY"], cc_locked_shares=0.0)
    src.snapshot = base._snapshot(legs=legs)
    decision = await base._decide("A", 1.5)
    assert decision.status == "READY"
    assert base._orders(decision) == [("SPY", "SELL", 100)]


async def test_blocked_repeat_quantity_change_resends(src: base.Sources) -> None:
    await _blocked_record(src)
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=90, qqq=100, locked=100))
    assert (await base._decide("A", 1.5)).status == "CC_BLOCKED"


async def test_blocked_repeat_unchanged_holds(src: base.Sources) -> None:
    record = await _blocked_record(src)
    held = await base._decide("A", 1.5)
    assert held.status == "HOLD" and held.plan is None
    assert held.previous_trade_date == record.trade_date


async def test_blocked_repeat_unknown_sellable_is_not_a_change(
    src: base.Sources,
) -> None:
    record = await _blocked_record(src)
    legs = base._legs(boxx=0, spy=100, qqq=100, locked=100)
    legs = {s: replace(leg, cc_locked_shares=None) for s, leg in legs.items()}
    src.snapshot = base._snapshot(legs=legs)
    assert (await base._decide("A", 1.5)).status == "HOLD"

    # 上次未知、本次已知：視為變動
    src.record = _edit_plan(record, sellable={"BOXX": None, "SPY": None, "QQQ": None})
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=100, locked=100))
    assert (await base._decide("A", 1.5)).status == "CC_BLOCKED"


async def test_unparseable_previous_plan_holds_and_warns(
    src: base.Sources, caplog: pytest.LogCaptureFixture
) -> None:
    record = await _blocked_record(src)
    src.record = replace(record, plan_json="{")
    with caplog.at_level(logging.WARNING, logger=mod.__name__):
        decision = await base._decide("A", 1.5)
    assert decision.status == "HOLD"
    warnings = [r.getMessage() for r in caplog.records if r.name == mod.__name__]
    assert len(warnings) == 1
    assert str(base.UID) in warnings[0] and record.trade_date.isoformat() in warnings[0]


async def test_plan_json_v1_is_migrated(src: base.Sources) -> None:
    record = await _blocked_record(src)
    assert record.plan_json is not None
    data = json.loads(record.plan_json)
    assert data["v"] == 2
    assert data["sellable"] == {"BOXX": 0, "SPY": 0, "QQQ": 0}
    assert data["blocked"] == ["SPY", "QQQ"]

    old = json.dumps(
        {"v": 1, "quantities": data["quantities"], "orders": data["orders"]}
    )
    parsed = mod.parse_plan_json(old)
    assert parsed is not None
    assert parsed.sellable is None and parsed.blocked is None

    src.record = replace(record, plan_json=old)
    assert (await base._decide("A", 1.5)).status == "HOLD"
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=90, qqq=100, locked=100))
    assert (await base._decide("A", 1.5)).status == "CC_BLOCKED"

    for bad in (
        {**data, "sellable": {"BOXX": 0, "SPY": 0}},
        {**data, "sellable": {"BOXX": 0, "SPY": -1, "QQQ": 0}},
        {**data, "sellable": {"BOXX": 0, "SPY": True, "QQQ": 0}},
        {**data, "blocked": ["NVDA"]},
        {**data, "blocked": None},
        {**data, "v": 3},
    ):
        assert mod.parse_plan_json(json.dumps(bad)) is None
    unknown = {**data, "sellable": {"BOXX": None, "SPY": 0, "QQQ": 0}}
    assert mod.parse_plan_json(json.dumps(unknown)) is not None


async def test_collateral_gap_none_when_not_computed(src: base.Sources) -> None:
    src.mdd = STATE_RED
    early = await base._decide("B")
    assert early.status == "HOLD"
    assert early.collateral_gap_usd is None and early.account is None

    src.mdd = "NORMAL"
    done = await base._decide("B")
    assert done.status == "READY" and done.collateral_gap_usd == 0.0
    assert done.account is not None and done.account.nav == NAV
    assert done.account.quantities == {"BOXX": 1000.0, "SPY": 0.0, "QQQ": 0.0}
    assert "DecisionAccount" not in repr(done)


async def test_mdd_read_failure_is_insufficient(src: base.Sources) -> None:
    src.mdd = RuntimeError("boom")
    assert (await base._decide("B")).status == "INSUFFICIENT_DATA"
    for state in (STATE_RED, "毀損值"):
        src.mdd = state
        assert (await base._decide("B")).status == "HOLD"


# ---------------------------------------------------------------------------
# BOXX 鎖定
# ---------------------------------------------------------------------------


def _target(
    floor: float = 0.0, *, stock_first: bool = False, ok: bool = True
) -> ra.AllocationTarget:
    return ra.AllocationTarget(
        ok=ok,
        boxx_floor=floor,
        boxx_tolerance=0.05,
        allow_core_buy=True,
        allow_core_sell=True,
        stock_first=stock_first,
        reasons=(),
    )


def _leg(
    symbol: str, quantity: float, price: float = 100.0, locked: Optional[float] = 0.0
) -> ra.LegInput:
    return ra.LegInput(symbol, quantity, price, locked)


def _rotate(boxx_locked: Optional[float], *, stock_first: bool) -> ra.RotationPlan:
    return ra.plan_core_rotation(
        _target(0.0, stock_first=stock_first),
        nav=NAV,
        spendable_cash=0.0,
        boxx=_leg("BOXX", 400, locked=boxx_locked),
        spy=_leg("SPY", 0, 500.0),
        qqq=_leg("QQQ", 0, 400.0),
    )


def _boxx_sold(result: ra.RotationPlan) -> int:
    return sum(
        o.shares for o in result.orders if o.symbol == "BOXX" and o.side == "SELL"
    )


@pytest.mark.parametrize("stock_first", [False, True])
def test_boxx_lock_caps_rotation_sell(stock_first: bool) -> None:
    assert _boxx_sold(_rotate(0.0, stock_first=stock_first)) == 400
    capped = _rotate(300.0, stock_first=stock_first)
    # 買核心路徑只賣出整股買單所需的部分（上限 100 股）
    assert _boxx_sold(capped) == (100 if stock_first else 98)
    assert capped.cc_blocked == ()
    assert any("BOXX" in reason for reason in capped.reasons)


@pytest.mark.parametrize("stock_first", [False, True])
def test_boxx_lock_unknown_sells_nothing(stock_first: bool) -> None:
    result = _rotate(None, stock_first=stock_first)
    assert result.orders == ()
    assert any("鎖定股數未知" in reason for reason in result.reasons)


def test_entry_funding_honours_boxx_lock() -> None:
    def run(locked: Optional[float], spy: float) -> ra.EntryFundingPlan:
        return funding.fund(
            5_000.0,
            spy=spy,
            legs={"boxx": _leg("BOXX", 100, locked=locked)},
        )

    partial = run(70.0, 60_000.0)
    assert partial.ok
    assert funding.sells(partial) == [("BOXX", 30), ("SPY", 4)]
    assert partial.cc_locked == (("BOXX", 20),)

    unknown = run(None, 0.0)
    funding.assert_refused(unknown)
    assert unknown.cc_locked == (("BOXX", 50),)


def test_entry_funding_unknown_boxx_lock_refuses_despite_core() -> None:
    plan = funding.fund(
        5_000.0, spy=60_000.0, legs={"boxx": _leg("BOXX", 100, locked=None)}
    )
    funding.assert_refused(plan)
    assert plan.cc_locked == (("BOXX", 50),)
    assert any("鎖定股數未知" in reason for reason in plan.reasons)


def test_entry_funding_rejects_invalid_floor() -> None:
    for floor in (math.nan, math.inf, -0.01, 1.01):
        funding.assert_refused(funding.fund(100.0, floor=floor, cash=50_000.0))


def test_entry_funding_min_trade_boundary_1000() -> None:
    def run(boxx_value: float) -> ra.EntryFundingPlan:
        return funding.fund(
            500.0,
            floor=0.3,
            spy=60_000.0,
            legs={"boxx": _leg("BOXX", boxx_value, 1.0)},
        )

    funding.assert_refused(run(29_000.0))
    assert run(29_001.0).ok


# ---------------------------------------------------------------------------
# 補買下限
# ---------------------------------------------------------------------------


def _sweep(
    *,
    boxx: float = 0.0,
    cash: Optional[float] = 0.0,
    locked: Optional[float] = 0.0,
    min_action: Optional[float] = 1_000.0,
    target: Optional[ra.AllocationTarget] = None,
) -> Optional[ra.RotationOrder]:
    return ra.plan_boxx_sweep(
        target or _target(0.3),
        nav=NAV,
        spendable_cash=cash,
        locked_cash=locked,
        boxx=_leg("BOXX", boxx),
        min_action_usd=min_action,
    )


def test_sweep_buys_only_up_to_floor() -> None:
    assert _sweep(boxx=200, cash=50_000.0) == ra.RotationOrder("BOXX", "BUY", 100)
    assert _sweep(boxx=295, cash=50_000.0) is None
    assert _sweep(boxx=400, cash=50_000.0) is None
    assert _sweep(cash=50_000.0, target=_target(0.3, ok=False)) is None
    assert _sweep(cash=None) is None
    assert _sweep(cash=50_000.0, locked=None) is None
    assert _sweep(cash=50_000.0, min_action=None) is None
    assert _sweep(cash=math.nan) is None


def test_sweep_never_uses_collateral_cash() -> None:
    assert _sweep(cash=0.0, locked=20_000.0) is None
    assert _sweep(cash=3_000.0, locked=10_000.0) == ra.RotationOrder("BOXX", "BUY", 30)


async def test_sweep_only_on_no_action(src: base.Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(
        cash=30_000.0, legs=base._legs(boxx=0, spy=70, qqq=87.5)
    )
    idle = await base._decide("C")
    assert idle.status == "NO_ACTION" and base._orders(idle) == []
    assert idle.sweep == ra.RotationOrder("BOXX", "BUY", 300)
    assert idle.plan_json is None

    src.closes = base._closes("B")
    src.snapshot = base._snapshot()
    ready = await base._decide("B")
    assert ready.status == "READY" and ready.sweep is None


# ---------------------------------------------------------------------------
# 安全檢查
# ---------------------------------------------------------------------------


def _violations(
    *orders: ra.RotationOrder,
    cash: Optional[float] = 0.0,
    spy_locked: Optional[float] = 0.0,
) -> tuple[str, ...]:
    return ra.rotation_plan_violations(
        ra.RotationPlan(True, orders, (), ()),
        boxx=_leg("BOXX", 100),
        spy=_leg("SPY", 10, 500.0, spy_locked),
        qqq=_leg("QQQ", 10, 400.0),
        spendable_cash=cash,
    )


def test_plan_violations_detected() -> None:
    order = ra.RotationOrder
    assert _violations(order("SPY", "SELL", 10), order("BOXX", "BUY", 50)) == ()
    assert _violations(order("BOXX", "BUY", 1), cash=100.0) == ()
    assert _violations(order("NVDA", "SELL", 1))
    assert _violations(order("SPY", "SELL", 0))
    assert _violations(order("SPY", "SELL", 1.5))  # type: ignore[arg-type]
    assert _violations(order("SPY", "SELL", 11))
    assert _violations(order("SPY", "SELL", 6), order("SPY", "SELL", 5))
    assert _violations(order("SPY", "SELL", 1), spy_locked=None)
    assert _violations(order("SPY", "SELL", 5), spy_locked=6.0)
    assert _violations(order("BOXX", "BUY", 2), cash=100.0)
    assert _violations(order("BOXX", "BUY", 1), cash=None)
    assert _violations(order("BOXX", "BUY", 1), order("BOXX", "SELL", 1))


async def test_violation_becomes_insufficient(
    src: base.Sources,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = ra.RotationPlan(
        True, (ra.RotationOrder("SPY", "SELL", 5),), (), ("SPY 有 5 股",)
    )
    monkeypatch.setattr(mod, "plan_core_rotation", lambda *a, **kw: bad)
    with caplog.at_level(logging.ERROR, logger=mod.__name__):
        decision = await base._decide("B")
    assert decision.status == "INSUFFICIENT_DATA" and decision.plan is None
    assert decision.plan_json is None and decision.sweep is None
    assert "5 股" not in "".join(decision.reasons)
    assert [r for r in caplog.records if r.levelno == logging.ERROR]
