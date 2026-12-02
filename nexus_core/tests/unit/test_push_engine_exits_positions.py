"""持倉出場規則（exits_positions）單元測試：每個邊界含「恰好等於」與「剛好不足」。"""

from __future__ import annotations

import math
from typing import Optional

import pytest

from market_analysis.push_engine.common import Channel, ExitDecision
from market_analysis.push_engine.exits_positions import (
    PRICE_EPS,
    StopOrderView,
    detect_long_stop_touches,
    evaluate_post_close_breakdown,
    evaluate_rs_leader_regime_exit,
    evaluate_stage0_time_stop,
    evaluate_tail_confirmation,
)
from market_analysis.push_engine.router import Regime

BAD_PRICES: list[Optional[float]] = [None, math.nan, math.inf, -math.inf, 0.0, -1.0]


def _tail(
    close: Optional[float],
    put_wall: Optional[float] = None,
    breakout: Optional[float] = None,
    mom: Optional[float] = None,
    channel: Channel = "RS_LEADER",
) -> ExitDecision:
    return evaluate_tail_confirmation("NVDA", channel, close, put_wall, breakout, mom)


# ---------- 尾盤確認 ----------
def test_tail_putwall_break_triggers() -> None:
    d = _tail(99.0, put_wall=100.0)
    assert d.should_act and d.priority == "P0" and d.action == "ROTATE_TO_BOXX"
    assert any("PutWall" in r for r in d.reasons)
    assert any("執行主動輪出轉泊 BOXX" in r for r in d.reasons)
    assert d.notes == ()


def test_tail_putwall_close_equal_does_not_trigger() -> None:
    d = _tail(100.0, put_wall=100.0)
    assert not d.should_act


def test_tail_putwall_within_eps_does_not_trigger() -> None:
    d = _tail(100.0 - PRICE_EPS / 10, put_wall=100.0)
    assert not d.should_act


def test_tail_putwall_just_beyond_eps_triggers() -> None:
    d = _tail(100.0 - 2 * PRICE_EPS, put_wall=100.0)
    assert d.should_act


def test_tail_breakout_wall_only_rs_leader() -> None:
    assert _tail(95.0, breakout=100.0, channel="RS_LEADER").should_act
    d = _tail(95.0, breakout=100.0, channel="CH1")
    assert not d.should_act


def test_tail_breakout_wall_boundaries() -> None:
    assert not _tail(100.0, breakout=100.0).should_act
    assert not _tail(100.0 - PRICE_EPS / 10, breakout=100.0).should_act
    d = _tail(99.99, breakout=100.0)
    assert d.should_act and any("突破牆" in r for r in d.reasons)


def test_tail_either_alone_triggers_and_both_reported() -> None:
    d = _tail(90.0, put_wall=100.0, breakout=95.0)
    assert d.should_act
    assert any("PutWall" in r for r in d.reasons)
    assert any("突破牆" in r for r in d.reasons)
    # 只破突破牆、未破 PutWall
    d2 = _tail(98.0, put_wall=95.0, breakout=100.0)
    assert d2.should_act and not any("PutWall" in r for r in d2.reasons)


def test_tail_momentum_note_boundaries() -> None:
    assert _tail(90.0, put_wall=100.0, mom=-0.01).notes == ("動能加速轉空",)
    assert _tail(90.0, put_wall=100.0, mom=0.0).notes == ()
    assert _tail(90.0, put_wall=100.0, mom=0.01).notes == ()
    assert _tail(90.0, put_wall=100.0, mom=math.nan).notes == ()
    assert _tail(90.0, put_wall=100.0, mom=None).notes == ()


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_tail_bad_close_fail_closed(bad: Optional[float]) -> None:
    d = _tail(bad, put_wall=100.0, breakout=100.0)
    assert not d.should_act and d.reasons


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_tail_bad_walls_ignored(bad: Optional[float]) -> None:
    d = _tail(50.0, put_wall=bad, breakout=bad)
    assert not d.should_act and d.reasons


# ---------- 體制 C ----------
def test_regime_c_liquidates() -> None:
    d = evaluate_rs_leader_regime_exit("NVDA", "C")
    assert d.should_act and d.priority == "P0" and d.action == "LIQUIDATE_ODD_LOT"


@pytest.mark.parametrize("regime", ["A", "B", "UNKNOWN"])
def test_regime_non_c_no_action(regime: Regime) -> None:
    d = evaluate_rs_leader_regime_exit("NVDA", regime)
    assert not d.should_act and d.reasons


# ---------- 第 0 段 ----------
def _s0(
    days: Optional[int],
    touched: bool = False,
    vol_bo: bool = False,
    reclaimed: bool = False,
    pnl: Optional[float] = 1.0,
) -> ExitDecision:
    return evaluate_stage0_time_stop("AAPL", days, touched, vol_bo, reclaimed, pnl)


def test_stage0_five_days_exits() -> None:
    d = _s0(5)
    assert d.should_act and d.priority == "P0" and d.action == "TAKE_PROFIT_TO_BOXX"
    assert "達 5 日時間停損" in d.reasons[0]


def test_stage0_four_days_without_touch_holds() -> None:
    assert not _s0(4).should_act


def test_stage0_day3_touch_without_volume_exits() -> None:
    d = _s0(3, touched=True)
    assert d.should_act and "提前獲利了結" in d.reasons[0]


def test_stage0_day2_touch_holds() -> None:
    assert not _s0(2, touched=True).should_act


def test_stage0_touch_with_volume_breakout_holds() -> None:
    assert not _s0(4, touched=True, vol_bo=True).should_act


def test_stage0_reclaim_in_profit_defers_early_exit_with_note() -> None:
    d = _s0(4, touched=True, reclaimed=True, pnl=0.01)
    assert not d.should_act
    assert d.notes == ("提示併入右側第一段",)


def test_stage0_reclaim_pnl_exactly_zero_is_not_profit() -> None:
    d = _s0(4, touched=True, reclaimed=True, pnl=0.0)
    assert d.should_act and d.notes == ()


@pytest.mark.parametrize("pnl", [None, math.nan, -math.inf, -1.0])
def test_stage0_reclaim_bad_pnl_not_profit(pnl: Optional[float]) -> None:
    d = _s0(4, touched=True, reclaimed=True, pnl=pnl)
    assert d.should_act and d.notes == ()


def test_stage0_reclaim_at_five_days_still_exits_with_note() -> None:
    d = _s0(5, reclaimed=True, pnl=2.0)
    assert d.should_act and d.notes == ("提示併入右側第一段",)


@pytest.mark.parametrize("days", [None, -1])
def test_stage0_bad_days_fail_closed(days: Optional[int]) -> None:
    d = _s0(days, touched=True)
    assert not d.should_act and d.reasons


# ---------- 盤後破底 ----------
def _bd(
    days: Optional[int], close: Optional[float], low: Optional[float] = 100.0
) -> ExitDecision:
    return evaluate_post_close_breakdown("TSLA", "CH1", days, close, low)


def test_breakdown_triggers_and_schedules() -> None:
    d = _bd(2, 99.0)
    assert d.should_act and d.priority == "P0" and d.schedule_next_day
    assert d.action == "BREAKDOWN_EXECUTE"
    assert d.notes == (
        "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET 開盤穩定後無條件砍倉",
    )


def test_breakdown_close_equal_swing_low_no_trigger() -> None:
    assert not _bd(2, 100.0).should_act
    assert not _bd(2, 100.0 - PRICE_EPS / 10).should_act


def test_breakdown_just_beyond_eps_triggers() -> None:
    assert _bd(2, 100.0 - 2 * PRICE_EPS).should_act


def test_breakdown_entry_age_boundaries() -> None:
    assert _bd(5, 99.0).should_act
    d = _bd(6, 99.0)
    assert not d.should_act and not d.schedule_next_day
    assert _bd(0, 99.0).should_act


@pytest.mark.parametrize("channel", ["CH1", "STAGE0", "RS_LEADER"])
def test_breakdown_all_channels(channel: Channel) -> None:
    assert evaluate_post_close_breakdown("X", channel, 1, 9.0, 10.0).should_act


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_breakdown_bad_prices_fail_closed(bad: Optional[float]) -> None:
    assert not _bd(2, bad).should_act
    assert not _bd(2, 99.0, bad).should_act


@pytest.mark.parametrize("days", [None, -1])
def test_breakdown_bad_age_fail_closed(days: Optional[int]) -> None:
    d = _bd(days, 99.0)
    assert not d.should_act and d.reasons


# ---------- STOP 觸價 ----------
def test_stop_touch_boundaries() -> None:
    stops = [
        StopOrderView(1, "A", 100.0),
        StopOrderView(2, "B", 100.0),
        StopOrderView(3, "C", 100.0),
        StopOrderView(4, "D", 100.0),
    ]
    prices = {"A": 100.0, "B": 99.99, "C": 100.01, "D": 100.0 + PRICE_EPS / 10}
    assert detect_long_stop_touches(stops, prices) == ((1, "A"), (2, "B"), (4, "D"))


def test_stop_touch_just_above_beyond_eps_not_touched() -> None:
    stops = [StopOrderView(1, "A", 100.0)]
    assert detect_long_stop_touches(stops, {"A": 100.0 + 2 * PRICE_EPS}) == ()


def test_stop_touch_missing_price_and_dedupe() -> None:
    stops = [
        StopOrderView(1, "A", 100.0),
        StopOrderView(1, "A", 105.0),
        StopOrderView(1, "Z", 100.0),
    ]
    assert detect_long_stop_touches(stops, {"A": 90.0}) == ((1, "A"),)


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_stop_touch_bad_inputs_skipped(bad: Optional[float]) -> None:
    prices_bad: dict[str, float] = {"A": bad} if bad is not None else {}
    assert detect_long_stop_touches([StopOrderView(1, "A", 100.0)], prices_bad) == ()
    assert (
        detect_long_stop_touches(
            [StopOrderView(1, "A", bad if bad is not None else math.nan)], {"A": 1.0}
        )
        == ()
    )


def test_stop_touch_empty() -> None:
    assert detect_long_stop_touches([], {}) == ()


def test_all_acting_decisions_are_p0() -> None:
    decisions = [
        _tail(90.0, put_wall=100.0),
        evaluate_rs_leader_regime_exit("X", "C"),
        _s0(5),
        _bd(1, 90.0),
    ]
    assert all(d.priority == "P0" for d in decisions if d.should_act)
    assert all(d.should_act for d in decisions)
