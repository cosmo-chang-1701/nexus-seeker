"""配置政策純函式（market_analysis/regime_allocation.py）。"""

from __future__ import annotations

import itertools
import math
from datetime import date, timedelta
from typing import Any, Optional

import pytest

from market_analysis import regime_allocation as ra
from market_analysis.push_engine.capital_guard import CORE_BASE_INDEX_SYMBOLS
from market_analysis.regime_hysteresis import RegimeStateSnapshot

NAV = 100_000.0
BAD_NUMBERS: list[Any] = [None, math.nan, math.inf, -math.inf, True, False]

# 2026-03-02 為週一
MON = date(2026, 3, 2)


def day(index: int) -> date:
    """第 index 個交易日（0 起算，跳過週末）。"""
    weeks, rest = divmod(index, 5)
    return MON + timedelta(weeks=weeks, days=rest)


def state(
    regime: Any = "A",
    phase: Any = "A",
    *,
    prev: Any = "A",
    status: Any = "FRESH",
    as_of: date = MON,
) -> RegimeStateSnapshot:
    return RegimeStateSnapshot(status, regime, phase, prev, 0, as_of, as_of, ())


def zone(
    current: Optional[RegimeStateSnapshot],
    live: Any = "A",
    buffer: Any = 0.8,
    **overrides: Any,
) -> Optional[ra.Zone]:
    kwargs: dict[str, Any] = {
        "entry_aggressive": False,
        "vts": 0.9,
        "hy_tier": "NORMAL",
        "today": MON,
    }
    kwargs.update(overrides)
    return ra.resolve_allocation_zone(current, live, buffer, **kwargs)


def target(zone: Any = "CONSERVATIVE", **overrides: Any) -> ra.AllocationTarget:
    kwargs: dict[str, Any] = {
        "zone": zone,
        "tactical_buffer": False,
        "tactical_active": overrides.get("tactical_buffer") is True,
        "hy_available": True,
        "hy_tier": "NORMAL",
        "hy_hysteresis_locked": False,
        "valve_known": True,
        "valve_blocked": False,
        "valve_boxx_floor": None,
        "valve_core_refill": False,
        "valve_from_fault": False,
    }
    kwargs.update(overrides)
    return ra.resolve_allocation_target(**kwargs)


# 價格：SPY 500、QQQ 250、BOXX 100
def spy(value: float = 0.0, locked: Any = 0.0) -> ra.LegInput:
    return ra.LegInput("SPY", value / 500.0, 500.0, locked)


def qqq(value: float = 0.0, locked: Any = 0.0) -> ra.LegInput:
    return ra.LegInput("QQQ", value / 250.0, 250.0, locked)


def boxx(value: float = 0.0) -> ra.LegInput:
    return ra.LegInput("BOXX", value / 100.0, 100.0, 0.0)


def plan(tgt: ra.AllocationTarget, **overrides: Any) -> ra.RotationPlan:
    kwargs: dict[str, Any] = {
        "nav": NAV,
        "spendable_cash": 0.0,
        "boxx": boxx(),
        "spy": spy(),
        "qqq": qqq(),
    }
    kwargs.update(overrides)
    return ra.plan_core_rotation(tgt, **kwargs)


def orders(result: ra.RotationPlan) -> set[tuple[str, str, int]]:
    return {(o.side, o.symbol, o.shares) for o in result.orders}


def test_core_symbols_match_capital_guard() -> None:
    assert frozenset(ra.CORE_SYMBOLS) == CORE_BASE_INDEX_SYMBOLS


# ---------------------------------------------------------------------------
# 區間判定
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "buffer,expected",
    [
        (-0.36, None),
        (-0.35, "ALERT"),
        (-0.01, "ALERT"),
        (0.0, "HALF"),
        (0.49, "HALF"),
        (0.50, "CONSERVATIVE"),
        (2.0, "CONSERVATIVE"),
    ],
)
def test_zone_by_live_buffer(buffer: float, expected: Any) -> None:
    assert zone(state(), "A", buffer) == expected


@pytest.mark.parametrize(
    "buffer,vts,tier,mode,expected",
    [
        (1.00, 0.9, "NORMAL", True, "CONSERVATIVE"),
        (1.01, 0.9, "NORMAL", True, "AGGRESSIVE"),
        (1.01, 1.00, "NORMAL", True, "AGGRESSIVE"),
        (1.01, 1.01, "NORMAL", True, "CONSERVATIVE"),
        (1.01, None, "NORMAL", True, "CONSERVATIVE"),
        (1.01, 0.9, "CAUTION", True, "CONSERVATIVE"),
        (1.01, 0.9, None, True, "CONSERVATIVE"),
        (1.01, 0.9, "NORMAL", False, "CONSERVATIVE"),
        (1.01, 0.9, "NORMAL", None, "CONSERVATIVE"),
    ],
)
def test_zone_aggressive(
    buffer: float, vts: Any, tier: Any, mode: Any, expected: str
) -> None:
    assert (
        zone(state(), "A", buffer, vts=vts, hy_tier=tier, entry_aggressive=mode)
        == expected
    )


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_zone_bad_buffer(bad: Any) -> None:
    assert zone(state(), "A", bad) is None
    assert ra.compute_spx_levels_from_flip(bad) is None


def test_zone_alert_phase_and_deep_break() -> None:
    alert = state("A", "AB_ALERT")
    assert zone(alert, "A", 0.8) == "ALERT"
    assert zone(alert, "B", -0.5) is None


@pytest.mark.parametrize(
    "current,live,expected",
    [
        (state("B", "B"), "A", "B"),
        (state("B", "B"), "B", "B"),
        # 前日 C、今日非 C
        (state("C", "C", as_of=MON - timedelta(days=1)), "A", "B"),
        (state("A", "A", prev="C"), "A", "B"),
        # 當日 C
        (state("C", "C"), "A", "C"),
        (state("A", "A"), "C", "C"),
        (state("A", "A", status="STALE"), "C", "C"),
        (None, "C", "C"),
        (state("A", "A", status="STALE"), "A", None),
        (state("B", "B", status="EMPTY"), "B", None),
        (state("A", "A"), "UNKNOWN", None),
        (state("A", "A"), None, None),
        (None, "A", None),
    ],
)
def test_zone_by_state(
    current: Optional[RegimeStateSnapshot], live: Any, expected: Any
) -> None:
    assert zone(current, live) == expected


def test_levels_from_flip() -> None:
    levels = ra.compute_spx_levels_from_flip(600.0)
    assert levels == pytest.approx((603.0, 606.0))
    assert ra.compute_spx_levels_from_flip(0.0) is None


# ---------------------------------------------------------------------------
# 配置目標
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,overrides,floor,upper,hard,buy",
    [
        ("CONSERVATIVE", {}, 0.0, 0.05, 0.0, True),
        ("HALF", {}, 0.15, 0.25, 0.0, True),
        ("ALERT", {}, 0.15, 0.25, 0.0, True),
        ("B", {}, 0.0, 0.0, 0.0, True),
        ("AGGRESSIVE", {}, 0.0, 0.0, 0.0, True),
        ("C", {}, 0.30, 0.30, 0.30, True),
        ("CONSERVATIVE", {"tactical_buffer": True}, 0.15, 0.25, 0.0, True),
        ("B", {"tactical_buffer": True}, 0.15, 0.25, 0.0, True),
        ("AGGRESSIVE", {"tactical_buffer": True}, 0.0, 0.0, 0.0, True),
        ("C", {"tactical_buffer": True}, 0.30, 0.30, 0.30, True),
        ("B", {"hy_tier": "CAUTION"}, 0.20, 0.20, 0.20, True),
        ("B", {"hy_tier": "REDUCE"}, 0.20, 0.20, 0.20, True),
        ("B", {"hy_hysteresis_locked": True}, 0.20, 0.20, 0.20, True),
        (
            "B",
            {"hy_tier": "CAUTION", "tactical_buffer": True},
            0.20,
            0.20,
            0.20,
            True,
        ),
        ("AGGRESSIVE", {"hy_tier": "CAUTION"}, 0.20, 0.20, 0.20, True),
        ("HALF", {"hy_tier": "CAUTION"}, 0.20, 0.25, 0.20, True),
        ("C", {"hy_tier": "CAUTION"}, 0.30, 0.30, 0.30, True),
        ("HALF", {"hy_tier": "SYSTEMIC"}, 0.40, 0.40, 0.40, False),
    ],
)
def test_target_table(
    name: str,
    overrides: dict[str, Any],
    floor: float,
    upper: float,
    hard: float,
    buy: bool,
) -> None:
    result = target(name, **overrides)
    assert result.ok is True
    assert result.boxx_floor == pytest.approx(floor)
    assert result.boxx_upper == pytest.approx(upper)
    assert result.hard_floor == pytest.approx(hard)
    assert result.allow_core_buy is buy
    assert result.allow_core_sell is True
    assert result.stock_first is False


def test_tactical_needs_switch_and_condition() -> None:
    assert target(tactical_buffer=True, tactical_active=False).boxx_floor == 0.0
    assert target(tactical_buffer=False, tactical_active=True).boxx_floor == 0.0


@pytest.mark.parametrize("name", ["CONSERVATIVE", "B", "C"])
def test_valve_blocked(name: str) -> None:
    blocked = target(name, valve_blocked=True, valve_boxx_floor=0.4)
    assert (blocked.boxx_floor, blocked.allow_core_buy) == (0.4, False)
    assert blocked.allow_core_sell is True
    refill = target(
        name,
        valve_blocked=True,
        valve_boxx_floor=0.4,
        valve_core_refill=True,
    )
    assert refill.allow_core_buy is True


def test_valve_recovery_overrides_hold_zone() -> None:
    result = target(
        "HALF",
        valve_blocked=True,
        valve_boxx_floor=0.3,
        valve_core_refill=True,
        valve_recovery=True,
    )
    assert (result.boxx_floor, result.boxx_upper) == pytest.approx((0.3, 0.3))
    assert result.recovery is True


def test_valve_refill_never_overrides_systemic() -> None:
    result = target(
        hy_tier="SYSTEMIC",
        valve_blocked=True,
        valve_boxx_floor=0.3,
        valve_core_refill=True,
    )
    assert result.allow_core_buy is False
    assert result.boxx_floor == 0.40


def test_valve_floor_ignored_when_not_blocked() -> None:
    assert target(valve_boxx_floor=0.9).boxx_floor == 0.0


def test_valve_from_fault_never_sells() -> None:
    fault = target(
        "C",
        valve_blocked=True,
        valve_boxx_floor=0.4,
        valve_core_refill=True,
        valve_from_fault=True,
    )
    assert (fault.ok, fault.allow_core_buy, fault.allow_core_sell) == (
        True,
        False,
        False,
    )
    result = plan(fault, spy=spy(50_000), qqq=qqq(50_000))
    assert orders(result) == set()


@pytest.mark.parametrize(
    "overrides",
    [
        {"zone": None},
        {"zone": "UNKNOWN"},
        {"hy_available": False},
        {"hy_tier": None},
        {"hy_tier": "bogus"},
        {"hy_hysteresis_locked": None},
        {"hy_hysteresis_locked": 0},
        {"valve_known": False},
        {"valve_blocked": None},
        {"tactical_buffer": None},
    ],
)
def test_target_refused(overrides: dict[str, Any]) -> None:
    result = target(**overrides)
    assert result.ok is False
    assert result.reasons
    assert result.allow_core_buy is False
    assert result.allow_core_sell is False
    assert plan(result, spy=spy(50_000), boxx=boxx(50_000)).orders == ()


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_target_bad_numbers(bad: Any) -> None:
    assert target(valve_blocked=True, valve_boxx_floor=bad).ok is False


@pytest.mark.parametrize("floor", [-0.1, 1.1])
def test_valve_floor_out_of_range(floor: float) -> None:
    assert target(valve_blocked=True, valve_boxx_floor=floor).ok is False


# ---------------------------------------------------------------------------
# 輪動單
# ---------------------------------------------------------------------------


def test_a_conservative_within_band_no_orders() -> None:
    result = plan(target(), boxx=boxx(5_000), spy=spy(47_500), qqq=qqq(47_500))
    assert (result.ok, result.orders) == (True, ())


def test_a_conservative_boxx_above_upper_converted_in_batch() -> None:
    result = plan(target(), boxx=boxx(12_000), spy=spy(44_000), qqq=qqq(44_000))
    # 可轉 $7,000、指令取 50%：各腿 $1,750 以內
    assert orders(result) == {
        ("SELL", "BOXX", 33),
        ("BUY", "SPY", 3),
        ("BUY", "QQQ", 7),
    }
    assert result.batch_kind == "STANDARD"
    assert (result.convertible_usd, result.batch_min_usd, result.batch_usd) == (
        pytest.approx((7_000.0, 2_310.0, 3_500.0))
    )


def test_half_zone_never_sells_core() -> None:
    result = plan(target("HALF"), spy=spy(50_000), qqq=qqq(50_000))
    assert (result.ok, result.orders) == (True, ())


def test_b_deploys_boxx_into_core_only() -> None:
    result = plan(target("B"), boxx=boxx(40_000))
    assert orders(result) == {
        ("SELL", "BOXX", 200),
        ("BUY", "SPY", 20),
        ("BUY", "QQQ", 40),
    }


def test_c_half_core_sells_30k() -> None:
    # 賣 SPY $15,000（30 股）、QQQ $15,000（60 股），買 BOXX $30,000（300 股）
    result = plan(target("C"), spy=spy(25_000), qqq=qqq(25_000))
    assert orders(result) == {
        ("SELL", "SPY", 30),
        ("SELL", "QQQ", 60),
        ("BUY", "BOXX", 300),
    }
    assert result.reasons == ()


def test_c_small_core_sells_all_and_reports() -> None:
    # 核心僅 $10,000（SPY 10 股、QQQ 20 股），全賣後買 BOXX $10,000（100 股）
    result = plan(target("C"), spy=spy(5_000), qqq=qqq(5_000))
    assert orders(result) == {
        ("SELL", "SPY", 10),
        ("SELL", "QQQ", 20),
        ("BUY", "BOXX", 100),
    }
    assert any("無法達到" in r for r in result.reasons)


def test_c_unknown_lock_sells_nothing() -> None:
    # 欲賣 SPY $15,000（30 股）、QQQ $15,000（60 股）皆受阻
    result = plan(
        target("C"),
        spy=spy(25_000, locked=None),
        qqq=qqq(25_000, locked=None),
    )
    assert result.orders == ()
    assert result.cc_blocked == (("SPY", 30), ("QQQ", 60))
    assert any("先平倉 CC" in r for r in result.reasons)


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, -1.0])
def test_invalid_lock_is_unknown(bad: Any) -> None:
    result = plan(target("C"), spy=spy(25_000, locked=bad), qqq=qqq(25_000))
    # SPY 30 股（$15,000）受阻；只賣 QQQ $15,000，買 BOXX $15,000
    assert orders(result) == {("SELL", "QQQ", 60), ("BUY", "BOXX", 150)}
    assert result.cc_blocked == (("SPY", 30),)


def test_partial_lock_not_moved_to_other_leg() -> None:
    # SPY 僅 10 股（$5,000）可賣；QQQ 仍只賣 $15,000，買 BOXX $20,000
    result = plan(target("C"), spy=spy(25_000, locked=40.0), qqq=qqq(25_000))
    assert orders(result) == {
        ("SELL", "SPY", 10),
        ("SELL", "QQQ", 60),
        ("BUY", "BOXX", 200),
    }
    assert result.cc_blocked == (("SPY", 20),)


def test_aggressive_parks_idle_into_core_without_selling_core() -> None:
    result = plan(
        target("AGGRESSIVE"), boxx=boxx(20_000), spy=spy(40_000), qqq=qqq(40_000)
    )
    assert orders(result) == {
        ("SELL", "BOXX", 100),
        ("BUY", "SPY", 10),
        ("BUY", "QQQ", 20),
    }


def test_negative_leg_not_netted() -> None:
    result = plan(target("B"), boxx=boxx(40_000), spy=spy(-5_000))
    # QQQ 至多用一半批次 $10,000；BOXX 只賣所需
    assert orders(result) == {("SELL", "BOXX", 100), ("BUY", "QQQ", 40)}
    assert any("SPY" in r for r in result.reasons)


def test_negative_leg_shortfall_sells_half() -> None:
    result = plan(target("C"), spy=spy(-5_000), qqq=qqq(50_000))
    # 缺口 $30,000 只承擔一半：賣 QQQ $15,000（60 股），買 BOXX 150 股
    assert orders(result) == {("SELL", "QQQ", 60), ("BUY", "BOXX", 150)}


def test_shortfall_with_cash_buys_boxx_with_both() -> None:
    # 缺口 $20,000：賣 SPY／QQQ 各 $10,000，連同現金 $10,000 買 BOXX $30,000
    result = plan(
        target("C"),
        spendable_cash=10_000,
        spy=spy(25_000),
        qqq=qqq(25_000),
    )
    assert orders(result) == {
        ("SELL", "SPY", 20),
        ("SELL", "QQQ", 40),
        ("BUY", "BOXX", 300),
    }


def test_shortfall_uneven_prices_never_overspends() -> None:
    prices = {"SPY": 731.37, "QQQ": 613.89, "BOXX": 117.43}
    cash = 1_234.0
    result = plan(
        target("C"),
        spendable_cash=cash,
        boxx=ra.LegInput("BOXX", 0.0, prices["BOXX"], 0.0),
        spy=ra.LegInput("SPY", 40.0, prices["SPY"], 0.0),
        qqq=ra.LegInput("QQQ", 50.0, prices["QQQ"], 0.0),
    )
    # 兩腿賣後相等：賣 SPY $13,164.66、QQQ $14,733.36，買 BOXX $29,122.64
    assert orders(result) == {
        ("SELL", "SPY", 18),
        ("SELL", "QQQ", 24),
        ("BUY", "BOXX", 248),
    }
    buys = sum(o.shares * prices[o.symbol] for o in result.orders if o.side == "BUY")
    sells = sum(o.shares * prices[o.symbol] for o in result.orders if o.side == "SELL")
    assert buys <= cash + sells


@pytest.mark.parametrize("name", ["CONSERVATIVE", "B", "C"])
def test_valve_blocked_no_core_buy(name: str) -> None:
    tgt = target(name, valve_blocked=True, valve_boxx_floor=0.4)
    result = plan(tgt, spendable_cash=50_000, boxx=boxx(50_000))
    assert not any(o.side == "BUY" and o.symbol != "BOXX" for o in result.orders)
    allowed = target(
        name,
        valve_blocked=True,
        valve_boxx_floor=0.4,
        valve_core_refill=True,
    )
    refilled = plan(allowed, spendable_cash=50_000, boxx=boxx(50_000))
    assert any(o.side == "BUY" and o.symbol != "BOXX" for o in refilled.orders)


def test_hy_unavailable_no_orders() -> None:
    result = plan(target(hy_available=False), boxx=boxx(50_000))
    assert (result.ok, result.orders) == (False, ())


def test_cash_used_first_and_floor_kept() -> None:
    # 水位 30%：BOXX $20,000 + 現金 $30,000，可轉 $20,000、本次 $10,000
    result = plan(target("C"), spendable_cash=30_000, boxx=boxx(20_000))
    assert orders(result) == {("BUY", "SPY", 10), ("BUY", "QQQ", 20)}


def test_equalises_core_values_without_selling() -> None:
    # 可轉 $20,000、本次 $10,000 全買市值較低的 QQQ（40 股）
    result = plan(target(), spendable_cash=25_000, spy=spy(60_000), qqq=qqq(20_000))
    assert orders(result) == {("BUY", "QQQ", 40)}


@pytest.mark.parametrize("cash,count", [(1_996.0, 0), (2_000.0, 2)])
def test_min_trade_skips_small_orders(cash: float, count: int) -> None:
    # 兩腿各半：$499 一腿低於 $500 即略過；$1,000 時 SPY 1 股、QQQ 2 股
    assert len(plan(target("B"), spendable_cash=cash).orders) == count


def test_small_boxx_sale_skipped_and_buys_fit_cash() -> None:
    # 本次批次僅需賣 BOXX $300：不賣 BOXX，只用現金
    tgt = ra.AllocationTarget(True, 0.0, 0.0, True, True, False, ())
    result = plan(tgt, spendable_cash=1_700, boxx=boxx(2_300))
    # 現金 $1,700：SPY $500（1 股）、QQQ $750（3 股）
    assert orders(result) == {("BUY", "SPY", 1), ("BUY", "QQQ", 3)}


def test_shrunk_buys_sell_only_needed_boxx() -> None:
    result = plan(
        target("B"),
        boxx=boxx(40_000),
        spy=ra.LegInput("SPY", 0.0, 9_000.0, 0.0),
    )
    # SPY 1 股 $9,000 + QQQ $10,000 = $19,000
    assert orders(result) == {
        ("SELL", "BOXX", 190),
        ("BUY", "SPY", 1),
        ("BUY", "QQQ", 40),
    }


def test_float_error_does_not_drop_a_share() -> None:
    tgt = ra.AllocationTarget(True, 0.3 - 1e-13, 0.05, True, True, False, ())
    result = plan(tgt, spy=spy(25_000), qqq=qqq(25_000))
    assert ("BUY", "BOXX", 300) in orders(result)


@pytest.mark.parametrize("bad", BAD_NUMBERS + [-1.0])
def test_plan_bad_account_numbers(bad: Any) -> None:
    for field in ("nav", "spendable_cash", "min_trade_usd"):
        result = plan(target(), boxx=boxx(50_000), **{field: bad})
        assert (result.ok, result.orders) == (False, ()), field
        assert result.reasons


def test_plan_zero_nav_refused() -> None:
    assert plan(target(), nav=0.0).ok is False


@pytest.mark.parametrize("bad", BAD_NUMBERS)
@pytest.mark.parametrize(
    "name,symbol", [("boxx", "BOXX"), ("spy", "SPY"), ("qqq", "QQQ")]
)
def test_plan_bad_leg(bad: Any, name: str, symbol: str) -> None:
    for leg in (
        ra.LegInput(symbol, bad, 100.0, 0.0),
        ra.LegInput(symbol, 10.0, bad, 0.0),
        ra.LegInput(symbol, 10.0, 0.0, 0.0),
        ra.LegInput(symbol, 10.0, -1.0, 0.0),
        ra.LegInput("NVDA", 10.0, 100.0, 0.0),
    ):
        result = plan(target(), **{name: leg})
        assert (result.ok, result.orders) == (False, ())


def test_negative_boxx_refused() -> None:
    assert plan(target(), boxx=boxx(-100)).ok is False


# ---------------------------------------------------------------------------
# 最低行動金額、受阻不重送
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "nav,expected",
    [(20_000.0, 500.0), (300_000.0, 3_000.0), (0.0, None), (-1.0, None)]
    + [(bad, None) for bad in BAD_NUMBERS],
)
def test_resolve_min_trade_usd(nav: Any, expected: Optional[float]) -> None:
    assert ra.resolve_min_trade_usd(nav) == expected


def test_min_action_applies_to_total_not_leg() -> None:
    nav = 300_000.0
    action = ra.resolve_min_trade_usd(nav)
    # 缺口 $5,700（下限 30% = $90,000）分兩腿各 $2,850 仍賣出
    floor = ra.AllocationTarget(True, 0.3, 0.05, True, True, False, ())
    result = plan(
        floor,
        nav=nav,
        boxx=boxx(84_300),
        spy=ra.LegInput("SPY", 1_000.0, 50.0, 0.0),
        qqq=ra.LegInput("QQQ", 1_000.0, 50.0, 0.0),
        min_action_usd=action,
    )
    assert orders(result) == {
        ("SELL", "SPY", 57),
        ("SELL", "QQQ", 57),
        ("BUY", "BOXX", 57),
    }

    # 整份缺口 $2,900 低於 $3,000：不動作
    small = plan(
        floor,
        nav=nav,
        boxx=boxx(87_100),
        spy=spy(50_000),
        qqq=qqq(50_000),
        min_action_usd=action,
    )
    assert small.orders == ()


@pytest.mark.parametrize("cash,traded", [(2_999.0, False), (3_000.0, True)])
def test_min_action_on_spare_budget(cash: float, traded: bool) -> None:
    result = plan(target("B"), spendable_cash=cash, min_action_usd=3_000.0)
    assert bool(result.orders) is traded


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, -1.0])
def test_plan_bad_min_action(bad: Any) -> None:
    result = plan(target(), boxx=boxx(50_000), min_action_usd=bad)
    assert (result.ok, result.orders) == (False, ())


def test_allocation_target_key() -> None:
    base = ra.allocation_target_key("A", target())
    assert base == ra.allocation_target_key("A", target(tactical_active=True))
    assert base != ra.allocation_target_key("B", target("B"))
    assert base != ra.allocation_target_key("A", target(tactical_buffer=True))
    assert ra.allocation_target_key("A", target("HALF")) != ra.allocation_target_key(
        "A", target("ALERT")
    )


def test_blocked_rotation_not_repeated() -> None:
    tgt = target("C")
    key = ra.allocation_target_key("C", tgt)
    locked = plan(tgt, spy=spy(25_000, locked=None), qqq=qqq(25_000))
    short = plan(tgt, spy=spy(-5_000), qqq=qqq(50_000))
    clear = plan(tgt, spy=spy(25_000), qqq=qqq(25_000))
    assert (short.short_legs, clear.short_legs) == (("SPY",), ())

    def repeat(previous: Optional[str], was_blocked: bool, now: Any) -> bool:
        same = {(o.symbol, str(o.side)) for o in now.orders}
        cc = {symbol for symbol, _ in now.cc_blocked}
        return ra.is_repeat_of_blocked_rotation(
            previous_key=previous,
            previous_blocked=was_blocked,
            previous_quantities={},
            previous_orders=same,
            previous_sellable=None,
            previous_cc_blocked=cc,
            current_key=key,
            current_quantities={},
            current_sellable={},
            plan=now,
        )

    assert repeat(key, True, locked) is True
    assert repeat(key, True, short) is True
    assert repeat(key, True, clear) is False
    assert repeat(key, False, locked) is False
    assert repeat(None, True, locked) is False
    other = ra.allocation_target_key("B", target("B"))
    assert repeat(other, True, locked) is False


# ---------------------------------------------------------------------------
# 擔保現金計入 BOXX 下限、未理會的卡片
# ---------------------------------------------------------------------------


def test_locked_cash_counts_toward_floor() -> None:
    result = plan(target("C"), locked_cash=30_000, spy=spy(35_000), qqq=qqq(35_000))
    assert (result.ok, result.orders) == (True, ())


def test_locked_cash_partial_shortfall() -> None:
    result = plan(target("C"), locked_cash=10_000, spy=spy(45_000), qqq=qqq(45_000))
    assert orders(result) == {
        ("SELL", "SPY", 20),
        ("SELL", "QQQ", 40),
        ("BUY", "BOXX", 200),
    }


def test_locked_cash_excess_boxx_keeps_floor() -> None:
    result = plan(
        target("C"),
        locked_cash=20_000,
        boxx=boxx(40_000),
        spy=spy(20_000),
        qqq=qqq(20_000),
    )
    assert orders(result) == {
        ("SELL", "BOXX", 150),
        ("BUY", "SPY", 15),
        ("BUY", "QQQ", 30),
    }
    assert 40_000 - 150 * 100 + 20_000 >= 0.30 * NAV


def test_locked_cash_never_spent() -> None:
    prices = {"SPY": 500.0, "QQQ": 250.0, "BOXX": 100.0}
    values = (0.0, 5_000.0, 20_000.0, 40_000.0)
    for floor in (0.0, 0.15, 0.30, 0.40):
        for allow_buy in (False, True):
            tgt = ra.AllocationTarget(True, floor, 0.05, allow_buy, True, False, ())
            needed = floor * NAV
            for held, cash, locked, core in itertools.product(
                values, values, values, (0.0, 40_000.0)
            ):
                result = plan(
                    tgt,
                    spendable_cash=cash,
                    locked_cash=locked,
                    boxx=boxx(held),
                    spy=spy(core),
                    qqq=qqq(core),
                )
                bought = sum(
                    o.shares * prices[o.symbol]
                    for o in result.orders
                    if o.side == "BUY"
                )
                sold = sum(
                    o.shares * prices[o.symbol]
                    for o in result.orders
                    if o.side == "SELL"
                )
                assert bought <= cash + sold + 1e-6
                end_boxx = held + sum(
                    (1 if o.side == "BUY" else -1) * o.shares * prices["BOXX"]
                    for o in result.orders
                    if o.symbol == "BOXX"
                )
                if held + locked >= needed:
                    assert end_boxx + locked >= needed - 1e-6
                if held + cash + locked >= needed:
                    assert end_boxx + (cash + sold - bought) + locked >= needed - 1e-6


def test_locked_cash_counts_toward_water_level() -> None:
    tgt = target(tactical_buffer=True)
    # BOXX $30,000、擔保 $10,000：水位 40%，超過上限 25% 的 $15,000 分批轉出
    result = plan(tgt, locked_cash=10_000, boxx=boxx(30_000))
    assert result.convertible_usd == pytest.approx(15_000)
    unlocked = plan(tgt, boxx=boxx(30_000))
    assert unlocked.convertible_usd == pytest.approx(5_000)


def test_floor_trim_reports_locked_core_shares() -> None:
    result = plan(target("C"), spy=spy(50_000, locked=80.0), qqq=qqq(50_000))
    assert orders(result) == {
        ("SELL", "SPY", 20),
        ("SELL", "QQQ", 60),
        ("BUY", "BOXX", 250),
    }
    assert result.cc_blocked == (("SPY", 10),)
    assert any("先平倉 CC" in r for r in result.reasons)


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, True, -1.0])
def test_locked_cash_invalid_refused(bad: Any) -> None:
    result = plan(target("C"), locked_cash=bad, spy=spy(50_000))
    assert (result.ok, result.orders) == (False, ())
    assert result.reasons == ("鎖定現金無效",)


def test_ignored_rotation_rules() -> None:
    held = {"BOXX": 100.0, "SPY": 50.0, "QQQ": 80.0}
    sells = {("SPY", "SELL"), ("BOXX", "BUY")}

    def ignored(**overrides: Any) -> bool:
        kwargs: dict[str, Any] = {
            "previous_key": "C|core_first|30",
            "previous_date": day(3),
            "previous_quantities": held,
            "previous_orders": sells,
            "current_key": "C|core_first|30",
            "current_quantities": held,
            "current_orders": set(sells),
            "confirmed_since": day(1),
            "target_changed_since": False,
        }
        kwargs.update(overrides)
        return ra.is_ignored_rotation(**kwargs)

    assert ignored() is True
    assert ignored(current_key="B|core_first|0") is False
    assert ignored(target_changed_since=True) is False
    assert ignored(confirmed_since=day(4)) is False
    assert ignored(confirmed_since=day(3)) is True
    assert ignored(confirmed_since=None) is True
    assert ignored(previous_quantities=None) is True
    assert ignored(previous_orders=None) is True
    assert ignored(previous_orders={("SPY", "BUY")}, current_orders=sells) is False
    assert (
        ignored(
            previous_orders={("QQQ", "BUY")},
            current_orders={("SPY", "BUY"), ("QQQ", "BUY")},
        )
        is True
    )
    assert (
        ignored(
            previous_orders={("SPY", "SELL"), ("QQQ", "SELL"), ("BOXX", "BUY")},
            current_orders=sells,
        )
        is True
    )
    assert (
        ignored(previous_orders={("BOXX", "SELL")}, current_orders={("BOXX", "BUY")})
        is False
    )
    for symbol in held:
        assert ignored(current_quantities={**held, symbol: held[symbol] - 1}) is False
    assert ignored(current_quantities={**held, "SPY": 50.0 + 1e-9}) is True
    assert ignored(current_quantities={"BOXX": 100.0}) is True
    assert ignored(previous_quantities={"BOXX": 100.0}) is True


@pytest.mark.parametrize(
    "cash,expected",
    [(1_700.0, set()), (1_900.0, {("BUY", "SPY", 1), ("BUY", "QQQ", 3)})],
)
def test_cash_only_fallback_respects_min_action(
    cash: float, expected: set[Any]
) -> None:
    tgt = ra.AllocationTarget(True, 0.0, 0.0, True, True, False, ())
    result = plan(tgt, spendable_cash=cash, boxx=boxx(300), min_action_usd=1_800.0)
    assert orders(result) == expected
