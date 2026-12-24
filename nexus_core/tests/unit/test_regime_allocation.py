"""體制配置政策純函式（market_analysis/regime_allocation.py）。"""

from __future__ import annotations

import itertools
import math
from datetime import date, timedelta
from typing import Any, Optional

import pytest

from market_analysis import regime_allocation as ra
from market_analysis.push_engine.capital_guard import CORE_BASE_INDEX_SYMBOLS

NAV = 100_000.0
BAD_NUMBERS: list[Any] = [None, math.nan, math.inf, -math.inf, True, False]

# 2026-03-02 為週一
MON = date(2026, 3, 2)


def is_weekday(day: date) -> bool:
    return day.weekday() < 5


def day(index: int) -> date:
    """第 index 個交易日（0 起算，跳過週末）。"""
    weeks, rest = divmod(index, 5)
    return MON + timedelta(weeks=weeks, days=rest)


def close(index: int, regime: Any = "A", buffer: Any = 0.8) -> ra.RegimeClose:
    return ra.RegimeClose(day(index), regime, buffer, 15.0, 0.9)


def closes(spec: str) -> list[ra.RegimeClose]:
    """ "AAB-B"：每字元一個交易日，'-' 代表缺列，'U' 代表 UNKNOWN。"""
    return [
        close(i, "UNKNOWN" if ch == "U" else ch)
        for i, ch in enumerate(spec)
        if ch != "-"
    ]


def confirm(
    rows: list[ra.RegimeClose], last: int, c_dates: tuple[date, ...] = ()
) -> ra.ConfirmedRegime:
    return ra.confirm_regime(
        rows,
        latest_expected=day(last),
        is_trading_day=is_weekday,
        intraday_c_dates=c_dates,
    )


def critical(buffers: list[Any], last: Optional[int] = None) -> Optional[bool]:
    rows = [close(i, "A", b) for i, b in enumerate(buffers) if b != "-"]
    return ra.confirm_critical_zone(
        rows,
        latest_expected=day(len(buffers) - 1 if last is None else last),
        is_trading_day=is_weekday,
    )


def target(**overrides: Any) -> ra.AllocationTarget:
    kwargs: dict[str, Any] = {
        "regime": "A",
        "entry_aggressive": False,
        "spx_buffer_pct": 0.8,
        "critical_zone": False,
        "tactical_buffer": False,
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
# 體制確認
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec,regime,pending",
    [
        ("A", None, "A"),
        ("AA", "A", None),
        ("AAB", "A", "B"),
        ("AABB", "B", None),
        ("AAB-B", "A", "B"),
        ("AABUB", "A", "B"),
        ("AABAB", "A", "B"),
        ("AAC", "C", None),
        ("C", "C", None),
        ("CA", "C", "A"),
        ("CAA", "A", None),
        ("AAB-", "A", None),
        ("A-A", None, "A"),
    ],
)
def test_confirm_regime(spec: str, regime: Any, pending: Any) -> None:
    result = confirm(closes(spec), len(spec) - 1)
    assert (result.regime, result.pending) == (regime, pending)


def test_confirm_since_and_fresh() -> None:
    result = confirm(closes("AAAA"), 3)
    assert (result.since, result.fresh) == (day(1), True)
    assert confirm(closes("AAAU"), 3).fresh is False
    stale = confirm(closes("AAA"), 3)
    assert (stale.regime, stale.fresh) == ("A", False)


def test_confirm_adjacent_over_weekend() -> None:
    # day(4) 週五、day(5) 下週一
    assert confirm([close(4, "B"), close(5, "B")], 5).regime == "B"


def test_confirm_ignores_non_trading_and_future_rows() -> None:
    rows = closes("AA")
    rows.append(ra.RegimeClose(MON - timedelta(days=1), "C", 0.8, None, None))
    rows.append(close(2, "C"))
    assert confirm(rows, 1).regime == "A"
    assert confirm(rows, 2).regime == "C"


def test_confirm_duplicate_date_fails_closed() -> None:
    result = confirm(closes("AA") + [close(1, "A")], 1)
    assert result == ra.ConfirmedRegime(None, None, None, False)


def test_confirm_sorts_rows() -> None:
    assert confirm(list(reversed(closes("AABB"))), 3).regime == "B"


@pytest.mark.parametrize("spec", ["AAA", "AA-"])
def test_intraday_c_history_overrides_row(spec: str) -> None:
    assert confirm(closes(spec), 2, (day(2),)).regime == "C"
    assert confirm(closes(spec), 2, ()).regime == "A"


def test_live_c_then_live_a_same_day_stays_c() -> None:
    today = day(2)
    first = confirm(closes("AA"), 1)
    assert ra.resolve_action_regime(first, "C") == "C"
    later = confirm(closes("AA"), 1, (today,))
    assert (later.regime, later.since, later.fresh) == ("C", today, True)
    assert ra.resolve_action_regime(later, "A") == "C"
    assert ra.resolve_action_regime(first, "A") == "A"


@pytest.mark.parametrize(
    "confirmed,fresh,live,expected",
    [
        ("A", True, "A", "A"),
        ("A", True, "C", "C"),
        ("A", False, "C", "C"),
        ("A", True, "B", None),
        ("B", True, "A", "B"),
        ("B", True, "B", "B"),
        ("C", True, "A", "C"),
        ("A", False, "A", None),
        ("A", True, "UNKNOWN", None),
        ("A", True, None, None),
        (None, True, "A", None),
    ],
)
def test_resolve_action_regime(
    confirmed: Any, fresh: bool, live: Any, expected: Any
) -> None:
    state = ra.ConfirmedRegime(confirmed, None, None, fresh)
    assert ra.resolve_action_regime(state, live) == expected


@pytest.mark.parametrize(
    "buffers,expected",
    [
        ([0.49], None),
        ([0.49, 0.49], True),
        ([0.50, 0.50], False),
        ([0.49, 0.51, 0.49], None),
        ([0.8, 0.8, 0.49], False),
        ([0.8, 0.8, 0.49, 0.51, 0.49], False),
        ([0.8, 0.8, 0.49, 0.49], True),
        ([0.49, 0.49, 0.8], True),
        ([0.49, 0.49, 0.8, 0.8], False),
        ([0.8, 0.8, 0.49, "-", 0.49], False),
    ],
)
def test_confirm_critical_zone(buffers: list[Any], expected: Optional[bool]) -> None:
    assert critical(buffers) is expected


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_critical_zone_bad_buffer(bad: Any) -> None:
    assert critical([0.49, 0.49, bad]) is None
    assert critical([0.8, 0.8, 0.49, bad, 0.49]) is False


def test_critical_zone_stale_or_duplicate() -> None:
    assert critical([0.49, 0.49], last=2) is None
    rows = [close(0, "A", 0.4), close(1, "A", 0.4), close(1, "A", 0.4)]
    assert (
        ra.confirm_critical_zone(
            rows, latest_expected=day(1), is_trading_day=is_weekday
        )
        is None
    )


def run_days(regimes: str, buffers: list[float]) -> list[set[tuple[str, str, int]]]:
    """逐日收盤推進；盤中體制取當日收盤值，持倉隨指令更新。"""
    rows = [close(i, r, b) for i, (r, b) in enumerate(zip(regimes, buffers))]
    held = {"SPY": 100.0, "QQQ": 200.0, "BOXX": 0.0}
    prices = {"SPY": 500.0, "QQQ": 250.0, "BOXX": 100.0}
    cash = 0.0
    log: list[set[tuple[str, str, int]]] = []
    for i, row in enumerate(rows):
        state = confirm(rows[: i + 1], i)
        zone = ra.confirm_critical_zone(
            rows[: i + 1], latest_expected=day(i), is_trading_day=is_weekday
        )
        tgt = target(
            regime=ra.resolve_action_regime(state, row.regime),
            spx_buffer_pct=row.spx_buffer_pct,
            critical_zone=zone,
        )
        legs = {s.lower(): ra.LegInput(s, held[s], prices[s], 0.0) for s in held}
        result = plan(tgt, spendable_cash=cash, **legs)
        for order in result.orders:
            sign = 1 if order.side == "BUY" else -1
            held[order.symbol] += sign * order.shares
            cash -= sign * order.shares * prices[order.symbol]
        log.append(orders(result))
    return log


def test_flapping_buffer_produces_no_order() -> None:
    assert not any(run_days("AAA", [0.49, 0.51, 0.49]))
    assert not any(run_days("AAAAA", [0.8, 0.8, 0.49, 0.51, 0.49]))


def test_two_closes_each_way_switch_once() -> None:
    # 持倉 SPY $50,000、QQQ $50,000；第 4 日賣 $15,000 核心，第 7 日買回
    log = run_days("AAAAAAAA", [0.8, 0.8, 0.4, 0.4, 0.4, 0.8, 0.8, 0.8])
    active = [i for i, entry in enumerate(log) if entry]
    assert active == [3, 6]
    assert log[3] == {("SELL", "SPY", 15), ("SELL", "QQQ", 30), ("BUY", "BOXX", 150)}
    assert log[6] == {("SELL", "BOXX", 150), ("BUY", "SPY", 15), ("BUY", "QQQ", 30)}


def test_breakdown_to_b_does_not_sell_then_rebuy() -> None:
    # 第 4 日臨界區確認、B 尚待確認：不得以體制 A 賣核心
    assert not any(run_days("AAABB", [0.8, 0.8, 0.4, -1.0, -1.0]))


# ---------------------------------------------------------------------------
# Gamma Flip 緩衝
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "buffer,vts,tier,expected",
    [
        (0.49, 0.9, "NORMAL", "CRITICAL"),
        (0.50, 0.9, "NORMAL", "CONSERVATIVE"),
        (1.00, 0.9, "NORMAL", "CONSERVATIVE"),
        (1.01, 0.9, "NORMAL", "AGGRESSIVE"),
        (1.01, 1.00, "NORMAL", "AGGRESSIVE"),
        (1.01, 1.01, "NORMAL", "CONSERVATIVE"),
        (1.01, 0.9, "CAUTION", "CONSERVATIVE"),
        (1.01, 0.9, None, "CONSERVATIVE"),
    ],
)
def test_classify_buffer(buffer: float, vts: float, tier: Any, expected: str) -> None:
    assert ra.classify_spx_flip_buffer(buffer, vts=vts, hy_tier=tier) == expected


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_classify_bad_inputs(bad: Any) -> None:
    assert ra.classify_spx_flip_buffer(bad, vts=0.9, hy_tier="NORMAL") == "UNKNOWN"
    assert ra.classify_spx_flip_buffer(2.0, vts=bad, hy_tier="NORMAL") == "CONSERVATIVE"
    assert ra.compute_spx_levels_from_flip(bad) is None


def test_levels_from_flip() -> None:
    levels = ra.compute_spx_levels_from_flip(600.0)
    assert levels == pytest.approx((603.0, 606.0))
    assert ra.compute_spx_levels_from_flip(0.0) is None


# ---------------------------------------------------------------------------
# 配置目標
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides,floor,buy,stock_first",
    [
        ({}, 0.0, True, False),
        ({"critical_zone": True}, 0.15, True, False),
        ({"tactical_buffer": True}, 0.15, True, False),
        ({"entry_aggressive": True}, 0.0, False, True),
        ({"entry_aggressive": True, "critical_zone": True}, 0.0, False, True),
        ({"entry_aggressive": True, "tactical_buffer": True}, 0.15, False, True),
        ({"regime": "B"}, 0.0, True, False),
        ({"regime": "B", "critical_zone": True}, 0.0, True, False),
        ({"regime": "B", "tactical_buffer": True}, 0.15, True, False),
        ({"regime": "B", "entry_aggressive": True}, 0.0, True, False),
        ({"regime": "C"}, 0.30, True, False),
        ({"regime": "C", "tactical_buffer": True}, 0.30, True, False),
        ({"hy_tier": "CAUTION"}, 0.20, True, False),
        ({"hy_tier": "REDUCE"}, 0.20, True, False),
        ({"hy_hysteresis_locked": True}, 0.20, True, False),
        ({"entry_aggressive": True, "hy_tier": "CAUTION"}, 0.20, True, False),
        ({"hy_tier": "SYSTEMIC"}, 0.40, False, False),
        ({"regime": "C", "hy_tier": "CAUTION"}, 0.30, True, False),
    ],
)
def test_target_table(
    overrides: dict[str, Any], floor: float, buy: bool, stock_first: bool
) -> None:
    result = target(**overrides)
    assert result.ok is True
    assert result.boxx_floor == floor
    assert result.boxx_tolerance == (0.10 if floor == 0 else 0.05)
    assert result.allow_core_buy is buy
    assert result.allow_core_sell is True
    assert result.stock_first is stock_first


@pytest.mark.parametrize("regime", ["A", "B", "C"])
def test_valve_blocked(regime: str) -> None:
    blocked = target(regime=regime, valve_blocked=True, valve_boxx_floor=0.4)
    assert (blocked.boxx_floor, blocked.allow_core_buy) == (0.4, False)
    assert blocked.allow_core_sell is True
    refill = target(
        regime=regime,
        valve_blocked=True,
        valve_boxx_floor=0.4,
        valve_core_refill=True,
    )
    assert refill.allow_core_buy is True


def test_valve_refill_never_overrides_systemic_or_aggressive() -> None:
    common: dict[str, Any] = {
        "valve_blocked": True,
        "valve_boxx_floor": 0.1,
        "valve_core_refill": True,
    }
    assert target(hy_tier="SYSTEMIC", **common).allow_core_buy is False
    assert target(entry_aggressive=True, **common).allow_core_buy is False


def test_valve_floor_ignored_when_not_blocked() -> None:
    assert target(valve_boxx_floor=0.9).boxx_floor == 0.0


def test_valve_from_fault_never_sells() -> None:
    fault = target(
        regime="C",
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
    aggressive = target(entry_aggressive=True, valve_from_fault=True)
    held = plan(aggressive, boxx=boxx(20_000), spy=spy(40_000), qqq=qqq(40_000))
    assert orders(held) == set()


@pytest.mark.parametrize(
    "overrides",
    [
        {"regime": None},
        {"regime": "UNKNOWN"},
        {"hy_available": False},
        {"hy_tier": None},
        {"hy_tier": "bogus"},
        {"hy_hysteresis_locked": None},
        {"hy_hysteresis_locked": 0},
        {"valve_known": False},
        {"valve_blocked": None},
        {"critical_zone": None},
        {"entry_aggressive": None},
        {"tactical_buffer": None},
        {"regime": "B", "tactical_buffer": None},
        {"regime": "C", "tactical_buffer": None},
    ],
)
def test_target_refused(overrides: dict[str, Any]) -> None:
    result = target(**overrides)
    assert result.ok is False
    assert result.reasons
    assert result.allow_core_buy is False
    assert result.allow_core_sell is False
    assert plan(result, spy=spy(50_000), boxx=boxx(50_000)).orders == ()


def test_unknown_a_inputs_do_not_block_b() -> None:
    result = target(
        regime="B", spx_buffer_pct=None, critical_zone=None, entry_aggressive=None
    )
    assert result.ok is True


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_target_bad_numbers(bad: Any) -> None:
    assert target(spx_buffer_pct=bad).ok is False
    assert target(valve_blocked=True, valve_boxx_floor=bad).ok is False


@pytest.mark.parametrize("floor", [-0.1, 1.1])
def test_valve_floor_out_of_range(floor: float) -> None:
    assert target(valve_blocked=True, valve_boxx_floor=floor).ok is False


# ---------------------------------------------------------------------------
# 輪動單
# ---------------------------------------------------------------------------


def test_a_conservative_within_band_no_orders() -> None:
    result = plan(target(), boxx=boxx(8_000), spy=spy(46_000), qqq=qqq(46_000))
    assert (result.ok, result.orders) == (True, ())


def test_a_conservative_boxx_above_band_sold_to_zero() -> None:
    result = plan(target(), boxx=boxx(12_000), spy=spy(44_000), qqq=qqq(44_000))
    # 賣 $12,000 BOXX，各買 $6,000
    assert orders(result) == {
        ("SELL", "BOXX", 120),
        ("BUY", "SPY", 12),
        ("BUY", "QQQ", 24),
    }


def test_a_critical_sells_15k_of_core() -> None:
    tgt = target(spx_buffer_pct=0.49, critical_zone=True)
    result = plan(tgt, spy=spy(50_000), qqq=qqq(50_000))
    # SPY $7,500、QQQ $7,500
    assert orders(result) == {
        ("SELL", "SPY", 15),
        ("SELL", "QQQ", 30),
        ("BUY", "BOXX", 150),
    }


def test_a_exact_boundary_no_orders() -> None:
    zone = critical([0.50, 0.50])
    tgt = target(spx_buffer_pct=0.50, critical_zone=zone)
    assert plan(tgt, spy=spy(50_000), qqq=qqq(50_000)).orders == ()


def test_b_deploys_boxx_into_core_only() -> None:
    result = plan(target(regime="B"), boxx=boxx(40_000))
    assert orders(result) == {
        ("SELL", "BOXX", 400),
        ("BUY", "SPY", 40),
        ("BUY", "QQQ", 80),
    }


def test_c_half_core_sells_30k() -> None:
    # 賣 SPY $15,000（30 股）、QQQ $15,000（60 股），買 BOXX $30,000（300 股）
    result = plan(target(regime="C"), spy=spy(25_000), qqq=qqq(25_000))
    assert orders(result) == {
        ("SELL", "SPY", 30),
        ("SELL", "QQQ", 60),
        ("BUY", "BOXX", 300),
    }
    assert result.reasons == ()


def test_c_small_core_sells_all_and_reports() -> None:
    # 核心僅 $10,000（SPY 10 股、QQQ 20 股），全賣後買 BOXX $10,000（100 股）
    result = plan(target(regime="C"), spy=spy(5_000), qqq=qqq(5_000))
    assert orders(result) == {
        ("SELL", "SPY", 10),
        ("SELL", "QQQ", 20),
        ("BUY", "BOXX", 100),
    }
    assert any("無法達到" in r for r in result.reasons)


def test_c_unknown_lock_sells_nothing() -> None:
    # 欲賣 SPY $15,000（30 股）、QQQ $15,000（60 股）皆受阻
    result = plan(
        target(regime="C"),
        spy=spy(25_000, locked=None),
        qqq=qqq(25_000, locked=None),
    )
    assert result.orders == ()
    assert result.cc_blocked == (("SPY", 30), ("QQQ", 60))
    assert any("先平倉 CC" in r for r in result.reasons)


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, -1.0])
def test_invalid_lock_is_unknown(bad: Any) -> None:
    result = plan(target(regime="C"), spy=spy(25_000, locked=bad), qqq=qqq(25_000))
    # SPY 30 股（$15,000）受阻；只賣 QQQ $15,000，買 BOXX $15,000
    assert orders(result) == {("SELL", "QQQ", 60), ("BUY", "BOXX", 150)}
    assert result.cc_blocked == (("SPY", 30),)


def test_partial_lock_not_moved_to_other_leg() -> None:
    # SPY 僅 10 股（$5,000）可賣；QQQ 仍只賣 $15,000，買 BOXX $20,000
    result = plan(target(regime="C"), spy=spy(25_000, locked=40.0), qqq=qqq(25_000))
    assert orders(result) == {
        ("SELL", "SPY", 10),
        ("SELL", "QQQ", 60),
        ("BUY", "BOXX", 200),
    }
    assert result.cc_blocked == (("SPY", 20),)


def test_aggressive_sells_all_core_keeps_cash() -> None:
    # 賣 SPY $50,000（100 股）、QQQ $50,000（200 股），款項留現金
    tgt = target(entry_aggressive=True)
    result = plan(tgt, spy=spy(50_000), qqq=qqq(50_000))
    assert orders(result) == {("SELL", "SPY", 100), ("SELL", "QQQ", 200)}


def test_aggressive_tactical_keeps_15k_in_boxx() -> None:
    # 賣出 $100,000，其中 $15,000（150 股）買 BOXX
    tgt = target(entry_aggressive=True, tactical_buffer=True)
    result = plan(tgt, spy=spy(50_000), qqq=qqq(50_000))
    assert orders(result) == {
        ("SELL", "SPY", 100),
        ("SELL", "QQQ", 200),
        ("BUY", "BOXX", 150),
    }


def test_aggressive_reports_locked_shares() -> None:
    # 只賣 SPY 70 股（$35,000）；SPY 30 股、QQQ 200 股受阻
    tgt = target(entry_aggressive=True)
    result = plan(tgt, spy=spy(50_000, locked=30.0), qqq=qqq(50_000, locked=None))
    assert orders(result) == {("SELL", "SPY", 70)}
    assert result.cc_blocked == (("SPY", 30), ("QQQ", 200))
    assert all("先平倉 CC" in r for r in result.reasons)


@pytest.mark.parametrize(
    "value,expected",
    [(10_000, set()), (12_000, {("SELL", "BOXX", 120)})],
)
def test_aggressive_boxx_band(value: float, expected: set[Any]) -> None:
    result = plan(target(entry_aggressive=True), boxx=boxx(value))
    assert orders(result) == expected


def test_negative_leg_not_netted() -> None:
    result = plan(target(regime="B"), boxx=boxx(40_000), spy=spy(-5_000))
    # QQQ 至多用一半預算 $20,000；BOXX 只賣所需
    assert orders(result) == {("SELL", "BOXX", 200), ("BUY", "QQQ", 80)}
    assert any("SPY" in r for r in result.reasons)


def test_negative_leg_shortfall_sells_half() -> None:
    result = plan(target(regime="C"), spy=spy(-5_000), qqq=qqq(50_000))
    # 缺口 $30,000 只承擔一半：賣 QQQ $15,000（60 股），買 BOXX 150 股
    assert orders(result) == {("SELL", "QQQ", 60), ("BUY", "BOXX", 150)}


def test_shortfall_with_cash_buys_boxx_with_both() -> None:
    # 缺口 $20,000：賣 SPY／QQQ 各 $10,000，連同現金 $10,000 買 BOXX $30,000
    result = plan(
        target(regime="C"),
        spendable_cash=10_000,
        spy=spy(25_000),
        qqq=qqq(25_000),
    )
    assert orders(result) == {
        ("SELL", "SPY", 20),
        ("SELL", "QQQ", 40),
        ("BUY", "BOXX", 300),
    }


def test_aggressive_tactical_cash_only_buys_boxx() -> None:
    # 現金 $20,000、無核心：只買 BOXX $15,000（150 股）
    tgt = target(entry_aggressive=True, tactical_buffer=True)
    result = plan(tgt, spendable_cash=20_000)
    assert orders(result) == {("BUY", "BOXX", 150)}


def test_shortfall_uneven_prices_never_overspends() -> None:
    prices = {"SPY": 731.37, "QQQ": 613.89, "BOXX": 117.43}
    cash = 1_234.0
    result = plan(
        target(regime="C"),
        spendable_cash=cash,
        boxx=ra.LegInput("BOXX", 0.0, prices["BOXX"], 0.0),
        spy=ra.LegInput("SPY", 40.0, prices["SPY"], 0.0),
        qqq=ra.LegInput("QQQ", 50.0, prices["QQQ"], 0.0),
    )
    # 賣 SPY $13,896.03、QQQ $14,119.47，買 BOXX $29,240.07
    assert orders(result) == {
        ("SELL", "SPY", 19),
        ("SELL", "QQQ", 23),
        ("BUY", "BOXX", 249),
    }
    buys = sum(o.shares * prices[o.symbol] for o in result.orders if o.side == "BUY")
    sells = sum(o.shares * prices[o.symbol] for o in result.orders if o.side == "SELL")
    assert buys <= cash + sells


def test_aggressive_short_leg_sells_only_long_leg() -> None:
    # SPY 空頭不下單；QQQ $50,000（200 股）全賣，款項留現金
    result = plan(target(entry_aggressive=True), spy=spy(-5_000), qqq=qqq(50_000))
    assert orders(result) == {("SELL", "QQQ", 200)}
    assert any("SPY" in r for r in result.reasons)


@pytest.mark.parametrize("regime", ["A", "B", "C"])
def test_valve_blocked_no_core_buy(regime: str) -> None:
    tgt = target(regime=regime, valve_blocked=True, valve_boxx_floor=0.4)
    result = plan(tgt, spendable_cash=50_000, boxx=boxx(50_000))
    assert not any(o.side == "BUY" and o.symbol != "BOXX" for o in result.orders)
    allowed = target(
        regime=regime,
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
    # 下限 30%：BOXX $20,000 + 現金 $30,000，僅 $20,000 現金可用
    # SPY $10,000（20 股）、QQQ $10,000（40 股）
    result = plan(target(regime="C"), spendable_cash=30_000, boxx=boxx(20_000))
    assert orders(result) == {("BUY", "SPY", 20), ("BUY", "QQQ", 40)}


def test_equalises_core_values_without_selling() -> None:
    # 現金 $10,000 全買市值較低的 QQQ（40 股）
    result = plan(target(), spendable_cash=10_000, spy=spy(60_000), qqq=qqq(20_000))
    assert orders(result) == {("BUY", "QQQ", 40)}


@pytest.mark.parametrize("cash,count", [(998.0, 0), (1_000.0, 2)])
def test_min_trade_skips_small_orders(cash: float, count: int) -> None:
    # 兩腿各半：$499 一腿低於 $500 即略過；$1,000 時 SPY 1 股、QQQ 2 股
    assert len(plan(target(), spendable_cash=cash).orders) == count


def test_small_boxx_sale_skipped_and_buys_fit_cash() -> None:
    # BOXX 超出下限僅需賣 $300：不賣 BOXX，只用現金
    tgt = ra.AllocationTarget(True, 0.0, 0.0, True, True, False, ())
    result = plan(tgt, spendable_cash=1_700, boxx=boxx(300))
    # 現金 $1,700：SPY $500（1 股）、QQQ $750（3 股）
    assert orders(result) == {("BUY", "SPY", 1), ("BUY", "QQQ", 3)}


def test_shrunk_buys_sell_only_needed_boxx() -> None:
    result = plan(
        target(regime="B"),
        boxx=boxx(20_000),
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
# 臨界區未確認、最低行動金額、受阻不重送
# ---------------------------------------------------------------------------


def test_critical_buffer_unconfirmed_blocks_core_buy() -> None:
    blocked = target(spx_buffer_pct=0.49)
    assert (blocked.ok, blocked.allow_core_buy, blocked.allow_core_sell) == (
        True,
        False,
        True,
    )
    assert blocked.boxx_floor == 0.0
    assert any("暫停買進" in r for r in blocked.reasons)
    assert plan(blocked, spendable_cash=10_000).orders == ()
    assert plan(blocked, boxx=boxx(40_000)).orders == ()

    boundary = target(spx_buffer_pct=0.50)
    assert (boundary.allow_core_buy, boundary.reasons) == (True, ())
    assert plan(boundary, spendable_cash=10_000).orders

    assert target(regime="B", spx_buffer_pct=0.49).allow_core_buy is True
    aggressive = target(spx_buffer_pct=0.49, entry_aggressive=True)
    assert aggressive == target(entry_aggressive=True)
    confirmed = target(spx_buffer_pct=0.49, critical_zone=True)
    assert confirmed.allow_core_buy is True
    assert ("BUY", "BOXX", 150) in orders(
        plan(confirmed, spy=spy(50_000), qqq=qqq(50_000))
    )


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
    # 積極模式出清：QQQ $2,900 一腿仍賣出
    sold = plan(
        target(entry_aggressive=True),
        nav=nav,
        qqq=ra.LegInput("QQQ", 29.0, 100.0, 0.0),
        min_action_usd=action,
    )
    assert orders(sold) == {("SELL", "QQQ", 29)}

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
    result = plan(target(), spendable_cash=cash, min_action_usd=3_000.0)
    assert bool(result.orders) is traded


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, -1.0])
def test_plan_bad_min_action(bad: Any) -> None:
    result = plan(target(), boxx=boxx(50_000), min_action_usd=bad)
    assert (result.ok, result.orders) == (False, ())


def test_allocation_target_key() -> None:
    base = ra.allocation_target_key("A", target())
    assert base == ra.allocation_target_key("A", target(spx_buffer_pct=0.9))
    assert base != ra.allocation_target_key("B", target(regime="B"))
    assert base != ra.allocation_target_key("A", target(tactical_buffer=True))
    assert base != ra.allocation_target_key("A", target(entry_aggressive=True))


def test_blocked_rotation_not_repeated() -> None:
    tgt = target(regime="C")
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
    other = ra.allocation_target_key("B", target(regime="B"))
    assert repeat(other, True, locked) is False


# ---------------------------------------------------------------------------
# 擔保現金計入 BOXX 下限、未理會的卡片
# ---------------------------------------------------------------------------


def test_locked_cash_counts_toward_floor() -> None:
    result = plan(
        target(regime="C"), locked_cash=30_000, spy=spy(35_000), qqq=qqq(35_000)
    )
    assert (result.ok, result.orders) == (True, ())


def test_locked_cash_partial_shortfall() -> None:
    result = plan(
        target(regime="C"), locked_cash=10_000, spy=spy(45_000), qqq=qqq(45_000)
    )
    assert orders(result) == {
        ("SELL", "SPY", 20),
        ("SELL", "QQQ", 40),
        ("BUY", "BOXX", 200),
    }


def test_locked_cash_excess_boxx_keeps_floor() -> None:
    result = plan(
        target(regime="C"),
        locked_cash=20_000,
        boxx=boxx(40_000),
        spy=spy(20_000),
        qqq=qqq(20_000),
    )
    assert orders(result) == {
        ("SELL", "BOXX", 300),
        ("BUY", "SPY", 30),
        ("BUY", "QQQ", 60),
    }
    assert 40_000 - 300 * 100 + 20_000 >= 0.30 * NAV


def test_locked_cash_aggressive_tactical() -> None:
    tgt = target(entry_aggressive=True, tactical_buffer=True)
    result = plan(tgt, spendable_cash=20_000, locked_cash=10_000)
    assert orders(result) == {("BUY", "BOXX", 50)}
    # BOXX $20,000、擔保 $10,000：只需留 $5,000
    held = plan(tgt, locked_cash=10_000, boxx=boxx(20_000))
    assert orders(held) == {("SELL", "BOXX", 150)}


def test_locked_cash_never_spent() -> None:
    prices = {"SPY": 500.0, "QQQ": 250.0, "BOXX": 100.0}
    values = (0.0, 5_000.0, 20_000.0, 40_000.0)
    for floor in (0.0, 0.15, 0.30, 0.40):
        for stock_first in (False, True):
            tgt = ra.AllocationTarget(
                True, floor, 0.05, not stock_first, True, stock_first, ()
            )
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


@pytest.mark.parametrize(
    "overrides,holdings,expected",
    [
        (
            {},
            {"boxx": boxx(12_000), "spy": spy(44_000), "qqq": qqq(44_000)},
            {("SELL", "BOXX", 120), ("BUY", "SPY", 12), ("BUY", "QQQ", 24)},
        ),
        (
            {"regime": "B"},
            {"boxx": boxx(40_000)},
            {("SELL", "BOXX", 400), ("BUY", "SPY", 40), ("BUY", "QQQ", 80)},
        ),
        (
            {"regime": "C"},
            {"spendable_cash": 10_000, "spy": spy(25_000), "qqq": qqq(25_000)},
            {("SELL", "SPY", 20), ("SELL", "QQQ", 40), ("BUY", "BOXX", 300)},
        ),
        (
            {"regime": "C"},
            {"spendable_cash": 30_000, "boxx": boxx(20_000)},
            {("BUY", "SPY", 20), ("BUY", "QQQ", 40)},
        ),
        (
            {"entry_aggressive": True},
            {"boxx": boxx(12_000), "spy": spy(44_000), "qqq": qqq(44_000)},
            {("SELL", "BOXX", 120), ("SELL", "SPY", 88), ("SELL", "QQQ", 176)},
        ),
        (
            {"entry_aggressive": True, "tactical_buffer": True},
            {"spendable_cash": 20_000},
            {("BUY", "BOXX", 150)},
        ),
        (
            {"entry_aggressive": True, "tactical_buffer": True},
            {"boxx": boxx(30_000), "spy": spy(35_000), "qqq": qqq(35_000)},
            {("SELL", "BOXX", 150), ("SELL", "SPY", 70), ("SELL", "QQQ", 140)},
        ),
        (
            {"regime": "B", "tactical_buffer": True},
            {"boxx": boxx(30_000), "spy": spy(35_000), "qqq": qqq(35_000)},
            {("SELL", "BOXX", 150), ("BUY", "SPY", 15), ("BUY", "QQQ", 30)},
        ),
    ],
)
def test_locked_cash_zero_is_unchanged(
    overrides: dict[str, Any], holdings: dict[str, Any], expected: set[Any]
) -> None:
    # 期望值取自加入 `locked_cash` 前的實作
    assert orders(plan(target(**overrides), **holdings)) == expected


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, True, -1.0])
def test_locked_cash_invalid_refused(bad: Any) -> None:
    result = plan(target(regime="C"), locked_cash=bad, spy=spy(50_000))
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
    "core,expected",
    [(2_500.0, {("SELL", "SPY", 5), ("BUY", "BOXX", 10)}), (0.0, set())],
)
def test_aggressive_tactical_topup_min_action_exempt(
    core: float, expected: set[Any]
) -> None:
    # BOXX 缺口 $1,000 低於最低行動金額 $3,000
    tgt = target(entry_aggressive=True, tactical_buffer=True)
    result = plan(
        tgt,
        spendable_cash=5_000,
        boxx=boxx(14_000),
        spy=spy(core),
        min_action_usd=3_000.0,
    )
    assert orders(result) == expected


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
