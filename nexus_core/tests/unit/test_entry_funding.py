"""進場資金調度純函式（regime_allocation.plan_entry_funding）。"""

from __future__ import annotations

import itertools
import math
from typing import Any, Optional

from market_analysis import regime_allocation as ra

NAV = 100_000.0
BAD_NUMBERS: list[Any] = [None, math.nan, math.inf, -math.inf, True, False, -1.0]


def target(
    floor: float = 0.0, *, ok: bool = True, allow_core_sell: bool = True
) -> ra.AllocationTarget:
    return ra.AllocationTarget(
        ok=ok,
        boxx_floor=floor,
        boxx_tolerance=0.05,
        allow_core_buy=True,
        allow_core_sell=allow_core_sell,
        stock_first=False,
        reasons=(),
    )


def leg(
    symbol: str, value: float, price: float, locked: Optional[float] = 0.0
) -> ra.LegInput:
    return ra.LegInput(symbol, value / price, price, locked)


def fund(
    buy: Any,
    *,
    floor: float = 0.0,
    cash: Any = 0.0,
    locked_cash: Any = 0.0,
    gap: Any = 0.0,
    nav: Any = NAV,
    boxx: float = 0.0,
    spy: float = 0.0,
    qqq: float = 0.0,
    spy_locked: Optional[float] = 0.0,
    qqq_locked: Optional[float] = 0.0,
    allocation: Optional[ra.AllocationTarget] = None,
    legs: Optional[dict[str, ra.LegInput]] = None,
) -> ra.EntryFundingPlan:
    positions = {
        "boxx": leg("BOXX", boxx, 100.0),
        "spy": leg("SPY", spy, 500.0, spy_locked),
        "qqq": leg("QQQ", qqq, 250.0, qqq_locked),
    }
    positions.update(legs or {})
    return ra.plan_entry_funding(
        allocation or target(floor),
        nav=nav,
        spendable_cash=cash,
        locked_cash=locked_cash,
        collateral_gap_usd=gap,
        buy_usd=buy,
        **positions,
    )


def sells(plan: ra.EntryFundingPlan) -> list[tuple[str, int]]:
    assert all(order.side == "SELL" for order in plan.sells)
    return [(order.symbol, order.shares) for order in plan.sells]


def assert_refused(plan: ra.EntryFundingPlan) -> None:
    assert plan.ok is False
    assert plan.sells == ()
    assert plan.cash_usd == 0.0
    assert plan.sell_usd == 0.0
    assert plan.boxx_pct_after is None
    assert plan.reserve_pct_after is None
    assert plan.reasons


def test_entry_funding_order() -> None:
    plan = fund(5_000.0, cash=1_000.0, boxx=2_000.0, spy=60_000.0, qqq=37_000.0)
    assert plan.ok
    assert plan.cash_usd == 1_000.0
    assert sells(plan) == [("BOXX", 20), ("SPY", 4)]
    assert plan.sell_usd == 4_000.0
    assert plan.boxx_pct_after == 0.0
    assert plan.reserve_pct_after == 0.0
    assert plan.cc_locked == ()


def test_entry_funding_floor_respected() -> None:
    held: dict[str, Any] = {
        "floor": 0.20,
        "cash": 5_000.0,
        "boxx": 20_000.0,
        "spy": 40_000.0,
        "qqq": 35_000.0,
    }
    plan = fund(5_000.0, **held)
    assert plan.ok
    assert (plan.cash_usd, sells(plan)) == (5_000.0, [])
    assert plan.reserve_pct_after == 20.0

    plan = fund(6_000.0, **held)
    assert plan.ok
    assert (plan.cash_usd, sells(plan)) == (5_000.0, [("SPY", 2)])
    assert plan.boxx_pct_after == 20.0
    assert plan.reserve_pct_after == 20.0


def test_entry_funding_below_floor() -> None:
    plan = fund(5_000.0, floor=0.20, boxx=10_000.0, spy=50_000.0, qqq=40_000.0)
    assert_refused(plan)
    assert plan.reasons == ("BOXX 低於下限，須先完成核心輪動",)

    plan = fund(
        5_000.0, floor=0.20, cash=500.0, boxx=19_000.0, spy=50_000.0, qqq=30_000.0
    )
    assert plan.ok
    assert (plan.cash_usd, sells(plan)) == (0.0, [("SPY", 10)])


def test_entry_funding_collateral() -> None:
    plan = fund(5_000.0, floor=0.20, locked_cash=20_000.0, boxx=5_000.0, spy=75_000.0)
    assert plan.ok
    assert (plan.cash_usd, sells(plan)) == (0.0, [("BOXX", 50)])
    assert plan.reserve_pct_after == 20.0

    # 擔保現金永遠不得動用
    assert_refused(fund(5_000.0, locked_cash=20_000.0))


def test_entry_funding_locked_legs() -> None:
    plan = fund(5_000.0, spy=60_000.0, qqq=37_000.0, spy_locked=120.0)
    assert plan.ok
    assert sells(plan) == [("QQQ", 20)]
    assert plan.cc_locked == (("SPY", 10),)

    plan = fund(5_000.0, spy=60_000.0, qqq=37_000.0, spy_locked=None, qqq_locked=None)
    assert_refused(plan)
    assert plan.cc_locked == (("SPY", 10), ("QQQ", 20))

    # 僅能籌到部分款項時整份拒絕
    plan = fund(5_000.0, cash=1_000.0, spy=60_000.0, spy_locked=118.0)
    assert_refused(plan)
    assert plan.cc_locked == (("SPY", 6),)


def test_entry_funding_no_core_sell() -> None:
    held: dict[str, Any] = {"cash": 1_000.0, "boxx": 2_000.0, "spy": 60_000.0}
    plan = fund(5_000.0, allocation=target(allow_core_sell=False), **held)
    assert_refused(plan)
    assert plan.cc_locked == ()

    plan = fund(3_000.0, allocation=target(allow_core_sell=False), **held)
    assert plan.ok
    assert sells(plan) == [("BOXX", 20)]


def test_entry_funding_short_leg() -> None:
    plan = fund(5_000.0, spy=-60_000.0, qqq=37_000.0)
    assert plan.ok
    assert sells(plan) == [("QQQ", 20)]
    assert plan.cc_locked == ()

    assert_refused(fund(5_000.0, spy=-60_000.0))


def test_entry_funding_invalid_inputs() -> None:
    held: dict[str, Any] = {"cash": 10_000.0, "boxx": 10_000.0, "spy": 40_000.0}
    assert fund(5_000.0, **held).ok
    for bad in BAD_NUMBERS:
        assert_refused(fund(bad, **held))
        for name in ("nav", "cash", "locked_cash"):
            assert_refused(fund(5_000.0, **{**held, name: bad}))
    assert_refused(fund(0.0, **held))
    assert_refused(fund(5_000.0, **{**held, "nav": 0.0}))
    assert_refused(fund(5_000.0, allocation=target(ok=False), **held))

    for name, symbol in (("boxx", "BOXX"), ("spy", "SPY"), ("qqq", "QQQ")):
        for bad in [None, math.nan, math.inf, -math.inf, True]:
            broken = ra.LegInput(symbol, bad, 100.0, 0.0)
            assert_refused(fund(5_000.0, legs={name: broken}, **held))
        for bad in [*BAD_NUMBERS, 0.0]:
            broken = ra.LegInput(symbol, 10.0, bad, 0.0)
            assert_refused(fund(5_000.0, legs={name: broken}, **held))
    assert_refused(fund(5_000.0, **{**held, "boxx": -100.0}))


def test_entry_funding_collateral_gap() -> None:
    held: dict[str, Any] = {"cash": 10_000.0}
    for bad in BAD_NUMBERS:
        assert_refused(fund(5_000.0, gap=bad, **held))
    plan = fund(5_000.0, gap=0.01, **held)
    assert_refused(plan)
    assert plan.reasons == ("Short Put 擔保金未足額，暫停進場",)


def test_entry_funding_invariant_grid() -> None:
    boxx_price, spy_price, qqq_price = 117.43, 612.87, 531.19
    funded = 0
    for floor, cash, locked_cash, boxx_qty, spy_qty, spy_lock, buy in itertools.product(
        (0.0, 0.15, 0.30),
        (0.0, 1_234.56, 20_000.01),
        (0.0, 7_777.77),
        (0.0, 3.5, 250.0),
        (-10.0, 0.0, 88.8),
        (None, 0.0, 50.0),
        (99.99, 4_321.09, 30_000.0),
    ):
        qqq_qty, qqq_lock = 41.3, 7.0
        plan = fund(
            buy,
            floor=floor,
            cash=cash,
            locked_cash=locked_cash,
            legs={
                "boxx": ra.LegInput("BOXX", boxx_qty, boxx_price),
                "spy": ra.LegInput("SPY", spy_qty, spy_price, spy_lock),
                "qqq": ra.LegInput("QQQ", qqq_qty, qqq_price, qqq_lock),
            },
        )
        if not plan.ok:
            assert plan.sells == ()
            continue
        funded += 1
        assert plan.cash_usd + plan.sell_usd >= buy - 0.01
        assert 0.0 <= plan.cash_usd <= cash
        limits = {
            "BOXX": boxx_qty,
            "SPY": 0.0 if spy_lock is None else spy_qty - spy_lock,
            "QQQ": qqq_qty - qqq_lock,
        }
        for symbol, shares in sells(plan):
            assert 0 < shares <= limits[symbol]
        start = boxx_qty * boxx_price + cash + locked_cash
        if start >= floor * NAV:
            assert plan.reserve_pct_after is not None
            assert plan.reserve_pct_after >= floor * 100 - 1e-6
    assert funded > 0
