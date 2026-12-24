"""market_analysis/mdd_guard.py 純邏輯測試。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta
from typing import Mapping, Optional
from unittest.mock import patch

import pytest

from market_analysis import mdd_guard as g
from services import downside_risk_service as dsvc
from services import mdd_guard_service as svc


def weekday(d: date) -> bool:
    return d.weekday() < 5


def holiday_aware(d: date) -> bool:
    return d.weekday() < 5 and d != date(2026, 11, 26)


T = date(2026, 12, 1)


def reading(dd: float) -> g.DrawdownReading:
    return g.DrawdownReading("2026-12-01", dd, 1.0, 1.0 + dd, 100_000.0, 2, False)


def ev(
    prev: g.MddState, dd: Optional[float], day: date = T, eod: bool = True
) -> g.MddTransition:
    return g.evaluate_mdd(
        prev,
        None if dd is None else reading(dd),
        day,
        eod=eod,
        is_trading_day=weekday,
    )


def yellow() -> g.MddState:
    return ev(g.INITIAL_MDD_STATE, -0.07).state


def red() -> g.MddState:
    return ev(g.INITIAL_MDD_STATE, -0.09).state


def test_yellow_entry_boundary() -> None:
    t = ev(g.INITIAL_MDD_STATE, -0.065)
    assert t.state.state == g.STATE_YELLOW
    assert t.events == (g.EVENT_YELLOW_ENTERED,)
    assert t.state.pending_push == "YELLOW"
    assert ev(g.INITIAL_MDD_STATE, -0.0649).state.state == g.STATE_NORMAL


def test_yellow_hold_and_release() -> None:
    assert ev(yellow(), -0.01).state.state == g.STATE_YELLOW
    released = ev(yellow(), 0.0)
    assert released.state.state == g.STATE_NORMAL
    assert released.events == (g.EVENT_YELLOW_RELEASED,)
    assert released.state.pending_push is None
    assert ev(yellow(), 0.0, eod=False).state.state == g.STATE_YELLOW


def test_red_entry_boundary() -> None:
    t = ev(g.INITIAL_MDD_STATE, -0.09)
    assert t.state.state == g.STATE_RED
    assert t.events == (g.EVENT_RED_ENTERED,)
    assert t.state.red_lockout_until == date(2026, 12, 4)
    assert t.state.red_lockout_remaining_trading_days == 3
    assert t.state.pending_push == "RED"
    assert ev(g.INITIAL_MDD_STATE, -0.0899).state.state == g.STATE_YELLOW


@pytest.mark.parametrize("day,remaining", [(1, 3), (2, 3), (3, 2), (4, 1)])
def test_effective_view_during_lockout(day: int, remaining: int) -> None:
    view = g.effective_view(red(), date(2026, 12, day), weekday)
    assert view.state == g.STATE_RED
    assert view.remaining_trading_days == remaining


def test_effective_view_after_lockout_and_corrupt() -> None:
    view = g.effective_view(red(), date(2026, 12, 7), weekday)
    assert (view.state, view.red_armed, view.red_lockout_until) == (
        g.STATE_YELLOW,
        False,
        None,
    )
    assert view.remaining_trading_days == 0
    with pytest.raises(ValueError):
        g.effective_view(replace(red(), red_lockout_until=None), T, weekday)


def test_holiday_lockout() -> None:
    t = g.evaluate_mdd(
        g.INITIAL_MDD_STATE,
        reading(-0.095),
        date(2026, 11, 25),
        eod=True,
        is_trading_day=holiday_aware,
    )
    assert t.state.red_lockout_until == date(2026, 12, 1)


def test_red_release_rearm_and_reentry() -> None:
    released = ev(red(), -0.095, date(2026, 12, 7))
    assert released.events == (g.EVENT_RED_RELEASED,)
    assert released.state.state == g.STATE_YELLOW
    assert released.state.red_armed is False
    assert released.state.pending_push == "RED"
    armed = ev(released.state, -0.089, date(2026, 12, 8))
    assert armed.state.red_armed is True
    assert armed.state.state == g.STATE_YELLOW
    again = ev(armed.state, -0.092, date(2026, 12, 9))
    assert again.state.state == g.STATE_RED
    assert again.events == (g.EVENT_RED_ENTERED,)


def test_red_release_straight_to_normal_keeps_pending_red() -> None:
    t = ev(red(), 0.0, date(2026, 12, 7))
    assert t.events == (g.EVENT_RED_RELEASED, g.EVENT_YELLOW_RELEASED)
    assert t.state.state == g.STATE_NORMAL
    assert t.state.pending_push == "RED"
    assert ev(t.state, -0.07, date(2026, 12, 8)).state.pending_push == "RED"


@pytest.mark.parametrize(
    "prev,dd,day",
    [
        (g.INITIAL_MDD_STATE, -0.095, T),
        (g.INITIAL_MDD_STATE, -0.07, T),
        (
            g.MddState(g.STATE_RED, False, T, date(2026, 12, 4), 3, 1.0, -0.095, T),
            -0.095,
            date(2026, 12, 7),
        ),
    ],
)
def test_eod_idempotent(prev: g.MddState, dd: float, day: date) -> None:
    first = ev(prev, dd, day)
    second = ev(first.state, dd, day)
    assert second.state == first.state
    assert second.events == ()
    assert second.changed is False


def test_intraday_never_releases() -> None:
    t = ev(red(), 0.0, date(2026, 12, 7), eod=False)
    assert t.state == red()
    assert t.events == ()


def test_no_reading_and_non_finite_reading() -> None:
    for dd in (None, math.nan):
        t = ev(yellow(), dd, date(2026, 12, 2))
        assert t.state.state == g.STATE_YELLOW
        assert t.events == ()
        assert t.state.last_eval_trade_date == date(2026, 12, 2)


def snap(
    day: str,
    base: Optional[str] = None,
    returns: Optional[Mapping[str, float]] = None,
    shares: Optional[Mapping[str, float]] = None,
    closes: Optional[Mapping[str, float]] = None,
    nav: float = 10_000.0,
    ok: bool = True,
) -> g.MddSnapshot:
    return g.MddSnapshot(
        date=day,
        nav=nav,
        shares={"A": 100.0} if shares is None else shares,
        closes={"A": 100.0} if closes is None else closes,
        ok=ok,
        base_date=base,
        returns=returns or {},
    )


def pair(**second: object) -> list[g.MddSnapshot]:
    cur = snap("2026-12-01", "2026-11-30", {"A": 0.0})
    return [snap("2026-11-30"), replace(cur, **second)]  # type: ignore[arg-type]


@pytest.mark.parametrize("nav", [20_000.0, 1.0, 12_345.0])
def test_cash_flows_are_not_returns(nav: float) -> None:
    """入金 / 提領 / 改現金只改 NAV，不改股價 → dd 0.0、無轉換。"""
    r = g.eod_reading(pair(nav=nav), T, weekday)
    assert r is not None and r.dd == 0.0
    t = g.evaluate_mdd(g.INITIAL_MDD_STATE, r, T, eod=True, is_trading_day=weekday)
    assert t.events == () and t.state.state == g.STATE_NORMAL


def test_real_price_drop() -> None:
    r = g.eod_reading(pair(returns={"A": -0.05}), T, weekday)
    assert r is not None and r.dd == pytest.approx(-0.05)


@pytest.mark.parametrize(
    "rows",
    [
        [snap("2026-11-30", nav=0.0), snap("2026-12-01", "2026-11-30", {"A": 0.0})],
        pair(base_date="2026-11-27"),
        pair(returns={}),
        pair(returns={"A": math.nan}),
        pair(returns={"A": -1.0}),
        [snap("2026-11-30", closes={}), pair()[1]],
    ],
)
def test_index_fails_closed(rows: list[g.MddSnapshot]) -> None:
    assert g.nav_index_series(rows) is None
    assert g.eod_reading(rows, T, weekday) is None


def test_not_ok_rows_ignored_and_single_row_insufficient() -> None:
    assert g.nav_index_series([]) is None
    assert g.eod_reading([snap("2026-12-01")], T, weekday) is None
    rows = pair(returns={"A": -0.02})
    rows.insert(1, snap("2026-11-30", ok=False, nav=1.0))
    r = g.eod_reading(rows, T, weekday)
    assert r is not None and r.dd == pytest.approx(-0.02)


def test_window_is_counted_in_trading_days() -> None:
    start = g.window_start(T, weekday)
    assert g.trading_days_between(start - timedelta(days=1), T, weekday) == 30
    before = g.previous_trading_day(start, weekday)
    rows = [
        snap(before.isoformat()),
        snap(start.isoformat(), before.isoformat(), {"A": -0.5}),
        snap("2026-12-01", start.isoformat(), {"A": -0.01}),
    ]
    r = g.eod_reading(rows, T, weekday)
    assert r is not None
    assert r.window_values == 2
    assert r.dd == pytest.approx(-0.01)


def test_rolling_drawdown() -> None:
    assert g.rolling_drawdown([1.0]) is None
    assert g.rolling_drawdown([1.0, 0.0]) is None
    assert g.rolling_drawdown([1.0, math.inf]) is None
    assert g.rolling_drawdown([1.0, 2.0, 1.0]) == (-0.5, 2.0)


def intraday(
    quotes: Mapping[str, tuple[float, float]],
    shares: Mapping[str, float],
    day: str = "2026-12-01",
) -> Optional[g.DrawdownReading]:
    closes = {s: 1.0 for s in shares}
    rows = [snap("2026-11-30", shares=shares, closes=closes, nav=100.0)]
    return g.intraday_reading(rows, quotes, day, frozenset({"BOXX"}), weekday)


def test_intraday_coverage() -> None:
    quotes = {"A": (0.9, 1.0)}
    assert intraday(quotes, {"A": 79.0, "B": 21.0}) is None
    assert intraday(quotes, {"A": 80.0, "B": 20.0}) is not None
    r = intraday(quotes, {"A": 50.0, "BOXX": 50.0})
    assert r is not None
    assert r.dd == pytest.approx(-0.05)
    assert r.current_nav == pytest.approx(95.0)
    assert r.intraday is True


def test_intraday_requires_previous_trading_day_base() -> None:
    assert intraday({"A": (1.0, 1.0)}, {"A": 1.0}, day="2026-12-02") is None


@pytest.mark.parametrize("ratio", [2, 10])
def test_split_gives_zero_drawdown(ratio: int) -> None:
    eod = g.eod_reading(pair(closes={"A": 100.0 / ratio}), T, weekday)
    assert eod is not None and eod.dd == 0.0
    live = intraday({"A": (100.0 / ratio, 100.0 / ratio)}, {"A": 100.0})
    assert live is not None and live.dd == 0.0


def view(state: str = g.STATE_NORMAL, remaining: int = 0) -> g.MddView:
    return g.MddView(state, state, True, None, remaining, None)


def test_report_field_example() -> None:
    r = g.DrawdownReading("2026-12-01", -0.0213, 1.0, 0.9787, 97_870.0, 5, False)
    name, value, inline = g.format_mdd_report_field(view(), r)
    assert name == "🛡️ 30D 滾動回撤守門"
    assert inline is False
    assert value.split("\n") == [
        "30D 回撤：-2.13%",
        "30D 峰值淨值：$100,000.00",
        "距 -6.5% 黃燈安全空間：+4.37%",
        "距 -9.0% 紅燈安全空間：+6.87%",
        "目前 MDD 等級：正常",
        "資料日期：2026-12-01（收盤）",
    ]
    stale = g.format_mdd_report_field(view(), r, latest_closed_date=date(2026, 12, 2))
    assert stale[1].endswith("資料日期：2026-12-01（收盤）（資料過舊）")


def test_report_field_variants() -> None:
    lines = g.format_mdd_report_field(None, None)[1].split("\n")
    assert lines == [
        "30D 回撤：資料不足（NAV 快照少於 2 筆）",
        "30D 峰值淨值：資料不足（NAV 快照少於 2 筆）",
        "距 -6.5% 黃燈安全空間：資料不足（NAV 快照少於 2 筆）",
        "距 -9.0% 紅燈安全空間：資料不足（NAV 快照少於 2 筆）",
        "目前 MDD 等級：讀取失敗（新倉推播暫停，fail-closed）",
    ]
    unset = g.format_mdd_report_field(view(), None, cash_unset=True)[1]
    assert unset.endswith("目前 MDD 等級：現金儲備未設定，MDD 守門停用")
    assert g.mdd_level_label(view(g.STATE_YELLOW)) == "黃燈降檔 首段 15 股・單槽"
    assert g.mdd_level_label(view(g.STATE_RED, 2)) == "紅燈鎖定（剩 2 個交易日）"


# ---------------------------------------------------------------------------
# 零部位視為回到峰值（僅黃燈）
# ---------------------------------------------------------------------------

CASH_EQ = frozenset({"BOXX", "BIL", "SHV", "SGOV"})
YELLOW_STATE = replace(g.INITIAL_MDD_STATE, state=g.STATE_YELLOW)


def flat_reading(dd: float, yellow_dd: Optional[float] = 0.0) -> g.DrawdownReading:
    return replace(reading(dd), yellow_dd=yellow_dd)


def evf(
    prev: g.MddState,
    r: Optional[g.DrawdownReading],
    eod: bool = True,
    flat_account: bool = False,
    day: date = T,
) -> g.MddTransition:
    return g.evaluate_mdd(
        prev,
        r,
        day,
        eod=eod,
        is_trading_day=weekday,
        flat_account=flat_account,
    )


def test_flat_netted_options_are_not_flat() -> None:
    rows = pair(shares={}, closes={}, open_options=True)
    assert not g.is_flat_snapshot(rows[-1], CASH_EQ)
    r = g.eod_reading(rows, T, weekday, cash_equivalents=CASH_EQ)
    assert r is not None and r.yellow_dd is None


@pytest.mark.parametrize(
    ("shares", "expected"),
    [
        ({}, True),
        ({"BOXX": 5.0, "SGOV": 2.0}, True),
        ({"A": 0.0, "BIL": 3.0}, True),
        ({"boxx": 1.0}, True),
        ({"A": -1.0}, False),
        ({"A": math.nan}, False),
        ({"BOXX": math.nan}, False),
    ],
)
def test_flat_snapshot_definition(shares: Mapping[str, float], expected: bool) -> None:
    assert g.is_flat_snapshot(snap("2026-12-01", shares=shares), CASH_EQ) is expected


def test_flat_last_row_zeroes_yellow_dd_only() -> None:
    rows = pair(returns={"A": -0.06}, shares={}, closes={})
    plain = g.eod_reading(rows, T, weekday)
    r = g.eod_reading(rows, T, weekday, cash_equivalents=CASH_EQ)
    assert plain is not None and r is not None
    assert plain.yellow_dd is None and r.yellow_dd == 0.0
    assert r.dd == plain.dd == pytest.approx(-0.06)


def test_flat_base_then_reentry_measures_from_flat_row() -> None:
    rows = [
        snap("2026-11-27"),
        snap("2026-11-30", "2026-11-27", {"A": -0.06}, shares={}, closes={}),
        snap("2026-12-01", "2026-11-30"),
        snap("2026-12-02", "2026-12-01", {"A": -0.01}),
    ]
    day = date(2026, 12, 2)
    r = g.eod_reading(rows, day, weekday, cash_equivalents=CASH_EQ)
    assert r is not None
    assert r.yellow_dd == pytest.approx(-0.01)
    assert r.dd == pytest.approx(0.94 * 0.99 - 1.0)
    held = [rows[0], replace(rows[1], shares={"A": 100.0}, closes={"A": 100.0})]
    none = g.eod_reading(held, date(2026, 11, 30), weekday, cash_equivalents=CASH_EQ)
    assert none is not None and none.yellow_dd is None


def test_flat_intraday_base_zeroes_yellow_dd() -> None:
    rows = pair(returns={"A": -0.06}, shares={}, closes={})
    r = g.intraday_reading(rows, {}, "2026-12-02", CASH_EQ, weekday)
    assert r is not None
    assert r.yellow_dd == 0.0 and r.dd == pytest.approx(-0.06)


def test_flat_yellow_dd_does_not_block_red() -> None:
    t = evf(g.INITIAL_MDD_STATE, flat_reading(-0.095))
    assert t.state.state == g.STATE_RED and t.events == (g.EVENT_RED_ENTERED,)


def test_flat_yellow_dd_prevents_yellow_reentry() -> None:
    t = evf(g.INITIAL_MDD_STATE, flat_reading(-0.08))
    assert t.state.state == g.STATE_NORMAL and t.events == ()


def test_flat_yellow_release_keeps_red_armed() -> None:
    t = evf(YELLOW_STATE, flat_reading(-0.08))
    assert t.state.state == g.STATE_NORMAL and t.state.red_armed is True
    assert t.events == (g.EVENT_YELLOW_RELEASED,)


def test_flat_yellow_release_beyond_red_stays_disarmed() -> None:
    r = flat_reading(-0.095)
    t = evf(replace(YELLOW_STATE, red_armed=False), r)
    assert t.state.state == g.STATE_NORMAL and t.state.red_armed is False
    again = evf(t.state, r)
    assert again.state.state == g.STATE_NORMAL and again.events == ()


def test_flat_account_without_reading_releases_yellow() -> None:
    prev = replace(
        YELLOW_STATE,
        red_armed=False,
        last_dd=-0.08,
        peak_index=1.1,
        pending_push=g.PENDING_YELLOW,
    )
    t = evf(prev, None, flat_account=True)
    assert t.events == (g.EVENT_YELLOW_RELEASED,)
    assert t.state == replace(
        prev, state=g.STATE_NORMAL, pending_push=None, last_eval_trade_date=T
    )


def test_flat_account_does_not_release_otherwise() -> None:
    held = evf(YELLOW_STATE, None, flat_account=False)
    assert held.state.state == g.STATE_YELLOW and held.events == ()
    intraday = evf(YELLOW_STATE, None, eod=False, flat_account=True)
    assert intraday.state == YELLOW_STATE
    red = evf(g.INITIAL_MDD_STATE, reading(-0.095)).state
    locked = evf(red, None, flat_account=True, day=date(2026, 12, 2))
    assert locked.state.state == g.STATE_RED and locked.events == ()


def test_effective_view_carries_eval_date() -> None:
    normal = ev(g.INITIAL_MDD_STATE, -0.01).state
    assert g.effective_view(normal, T, weekday).last_eval_trade_date == T
    assert g.effective_view(red(), T, weekday).last_eval_trade_date == T
    expired = g.effective_view(red(), date(2026, 12, 7), weekday)
    assert (expired.state, expired.last_eval_trade_date) == (g.STATE_YELLOW, T)
    never = g.effective_view(g.INITIAL_MDD_STATE, T, weekday)
    assert never.last_eval_trade_date is None


def _row(day: str, ok: bool) -> g.MddSnapshot:
    return g.MddSnapshot(date=day, nav=1.0, shares={}, closes={}, ok=ok)


@pytest.mark.asyncio
async def test_last_ok_snapshot_date() -> None:
    rows = [
        _row("2026-11-27", True),
        _row("2026-11-30", True),
        _row("2026-12-01", False),
        _row("2026-12-02", True),
    ]
    with patch.object(dsvc, "load_mdd_snapshots", return_value=rows):
        assert await svc.last_ok_snapshot_date(1, T) == date(2026, 11, 30)
        assert await svc.last_ok_snapshot_date(1, date(2026, 11, 26)) is None
    with patch.object(dsvc, "load_mdd_snapshots", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            await svc.last_ok_snapshot_date(1, T)


@pytest.mark.asyncio
async def test_account_flat_strict() -> None:
    with patch.object(svc, "_liquidation_lines_sync", return_value=[]):
        assert await svc.is_account_flat_strict(1, T) is True
    with patch.object(svc, "_liquidation_lines_sync", return_value=["SPY"]):
        assert await svc.is_account_flat_strict(1, T) is False
    with patch.object(svc, "_liquidation_lines_sync", side_effect=RuntimeError("boom")):
        assert await svc.is_account_flat_strict(1, T) is False
