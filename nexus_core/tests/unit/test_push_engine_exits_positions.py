"""持倉出場規則（exits_positions）單元測試：每個邊界含「恰好等於」與「剛好不足」。"""

from __future__ import annotations

import math
from typing import Optional

import pytest

from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_TIME_STOP,
    Channel,
    ExitDecision,
)
from market_analysis.push_engine.exits_positions import (
    CH4_ACTION_TRAILING_STOP,
    CH4_BREAKEVEN_TRIGGER_GAIN_PCT,
    CH4_TRAILING_SMA_WINDOW,
    PRICE_EPS,
    StopOrderView,
    compute_sma_10,
    detect_long_stop_touches,
    evaluate_ch4_breakeven_lock,
    evaluate_ch4_regime_or_mdd_exit,
    evaluate_ch4_time_stop,
    evaluate_ch4_trailing_stop,
    evaluate_post_close_breakdown,
    evaluate_rs_leader_regime_exit,
    evaluate_stage0_time_stop,
    evaluate_tail_confirmation,
    is_ch4_profit_protected,
)
from market_analysis.push_engine.router import Regime, route_regime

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
        "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後無條件砍倉",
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
    regime_c = route_regime(9800.0, 10000.0, 25.0, 1.15, False)
    decisions = [
        _tail(90.0, put_wall=100.0),
        evaluate_rs_leader_regime_exit("X", "C"),
        _s0(5),
        _bd(1, 90.0),
        evaluate_ch4_breakeven_lock("MU", 100.0, 103.0, 97.0, 110.0, atr_1d=0.1),
        evaluate_ch4_time_stop("MU", 3, False, False),
        evaluate_ch4_regime_or_mdd_exit("MU", regime_c),
    ]
    assert all(d.priority == "P0" for d in decisions if d.should_act)
    assert all(d.should_act for d in decisions)


# ---------- 通道 4 保本鎖定（+2.5% 或第一 CallWall → +0.2%） ----------
def test_ch4_breakeven_lock_triggers_on_gain_or_call_wall() -> None:
    assert CH4_BREAKEVEN_TRIGGER_GAIN_PCT == 2.5

    # 漲幅剛好 +2.5%（100 -> 102.5）觸發上移 STOP MARKET 至 100.20
    d_gain = evaluate_ch4_breakeven_lock("MU", 100.0, 102.5, 97.0, 110.0, atr_1d=0.1)
    assert d_gain.should_act is True
    assert d_gain.priority == "P0"
    assert d_gain.action == CH4_ACTION_BREAKEVEN_LOCK
    assert d_gain.red_line == "STOP MARKET 100.20"
    assert any("100.20" in r for r in d_gain.reasons)

    # 漲幅 +2.49% 且未觸及 CallWall -> 不動作
    d_hold = evaluate_ch4_breakeven_lock("MU", 100.0, 102.49, 97.0, 110.0, atr_1d=0.1)
    assert d_hold.should_act is False

    # 漲幅僅 +1.0%，但現價觸及第一 CallWall 101.0 -> 觸發（含 current_stop_price=None）
    d_wall = evaluate_ch4_breakeven_lock("CBRS", 100.0, 101.0, None, 101.0, atr_1d=0.1)
    assert d_wall.should_act is True
    assert d_wall.action == CH4_ACTION_BREAKEVEN_LOCK

    # 四捨五入驗證：130.52 * 1.002 = 130.78104 -> 130.78
    d_cbrs = evaluate_ch4_breakeven_lock(
        "CBRS", 130.52, 134.50, 127.17, 140.0, atr_1d=0.1
    )
    assert d_cbrs.should_act is True
    assert d_cbrs.red_line == "STOP MARKET 130.78"

    # 若停損已鎖在 >= +0.2%（100.20 或 130.78），不再重複觸發
    assert not evaluate_ch4_breakeven_lock(
        "MU", 100.0, 105.0, 100.20, 110.0, atr_1d=0.1
    ).should_act
    assert not evaluate_ch4_breakeven_lock(
        "CBRS", 130.52, 136.0, 130.78, 140.0, atr_1d=0.1
    ).should_act
    # 低於 +0.2%（100.19）仍須觸發
    assert evaluate_ch4_breakeven_lock(
        "MU", 100.0, 105.0, 100.19, 110.0, atr_1d=0.1
    ).should_act


def test_ch4_breakeven_lock_call_wall_rolled_down_below_breakeven_holds() -> None:
    # CallWall 下移且現價低於進場價／保本目標（100.20）：不得誤觸發高於現價的 STOP MARKET
    d_below_entry = evaluate_ch4_breakeven_lock(
        "MU", 100.0, 98.0, 95.0, 97.0, atr_1d=0.1
    )
    assert d_below_entry.should_act is False
    assert any("保本目標 100.20" in r for r in d_below_entry.reasons)
    assert not any("未觸及第一 CallWall" in r for r in d_below_entry.reasons)

    # CallWall 介於進場價與保本目標之間（100.00），現價 100.10 <= 100.20：不動作
    d_between = evaluate_ch4_breakeven_lock(
        "MU", 100.0, 100.10, 95.0, 100.00, atr_1d=0.1
    )
    assert d_between.should_act is False
    assert any("保本目標 100.20" in r for r in d_between.reasons)

    # 現價恰好等於保本目標 100.20：仍未嚴格高於，不動作；高於容差（100.21）才觸發
    assert (
        evaluate_ch4_breakeven_lock(
            "MU", 100.0, 100.20, 95.0, 100.00, atr_1d=0.1
        ).should_act
        is False
    )
    d_above = evaluate_ch4_breakeven_lock("MU", 100.0, 100.21, 95.0, 100.00, atr_1d=0.1)
    assert d_above.should_act is True
    assert d_above.priority == "P0"
    assert d_above.red_line == "STOP MARKET 100.20"


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_ch4_breakeven_lock_bad_inputs_fail_closed(bad: Optional[float]) -> None:
    assert not evaluate_ch4_breakeven_lock(
        "MU", bad, 105.0, 97.0, 110.0, atr_1d=0.1
    ).should_act
    assert not evaluate_ch4_breakeven_lock(
        "MU", 100.0, bad, 97.0, 110.0, atr_1d=0.1
    ).should_act
    if bad is not None:
        assert not evaluate_ch4_breakeven_lock(
            "MU", 100.0, 105.0, bad, 110.0, atr_1d=0.1
        ).should_act


# ---------- 通道 4 T+3 時間停損 ----------
def test_ch4_time_stop_boundaries_and_schedule() -> None:
    d = evaluate_ch4_time_stop("MU", 3, broke_resistance=False, breakeven_locked=False)
    assert d.should_act is True
    assert d.priority == "P0"
    assert d.action == CH4_ACTION_TIME_STOP
    assert d.schedule_next_day is True
    assert any("22:55" in n and "21:55" in n for n in d.notes)
    assert any("23:00–23:15" in n and "22:00–22:15" in n for n in d.notes)

    assert not evaluate_ch4_time_stop("MU", 2, False, False).should_act
    assert not evaluate_ch4_time_stop("MU", 3, True, False).should_act
    assert not evaluate_ch4_time_stop("MU", 3, False, True).should_act
    assert not evaluate_ch4_time_stop("MU", None, False, False).should_act
    assert not evaluate_ch4_time_stop("MU", -1, False, False).should_act


# ---------- 通道 4 體制 C / MDD 強制清倉與體制 B 深負免強平 ----------
def test_ch4_regime_or_mdd_exit_rules() -> None:
    flip = 10000.0
    reg_a = route_regime(flip * 1.02, flip, 15.0, 0.9, False)
    reg_b_shallow = route_regime(flip * 0.995, flip, 18.0, 0.95, False)
    reg_b_deep = route_regime(flip * 0.985, flip, 18.0, 0.95, False)
    reg_b_deep_inv = route_regime(flip * 0.985, flip, 18.0, 1.05, False)
    reg_c = route_regime(flip * 0.98, flip, 25.0, 1.15, False)
    reg_unknown = route_regime(None, flip, 18.0, 0.95, False)

    # 體制 C -> 立即 P0 清倉轉泊 BOXX
    d_c = evaluate_ch4_regime_or_mdd_exit("MU", reg_c)
    assert d_c.should_act is True and d_c.priority == "P0"
    assert d_c.action == CH4_ACTION_LIQUIDATE

    # 30 日 MDD <= -6.5% 或黃／紅燈 -> P0 清倉
    d_mdd = evaluate_ch4_regime_or_mdd_exit("MU", reg_a, rolling_30d_mdd=-0.065)
    assert d_mdd.should_act is True and d_mdd.action == CH4_ACTION_LIQUIDATE
    assert not evaluate_ch4_regime_or_mdd_exit(
        "MU", reg_a, rolling_30d_mdd=-0.0649, mdd_level="NORMAL"
    ).should_act

    for lvl in ("YELLOW_COOLDOWN", "RED_LOCKOUT"):
        d_lvl = evaluate_ch4_regime_or_mdd_exit("MU", reg_b_shallow, mdd_level=lvl)
        assert d_lvl.should_act is True and d_lvl.action == CH4_ACTION_LIQUIDATE

    # 體制 B 深負且 MDD 健康（無論 VTS 是否倒掛）-> 續抱免強平
    d_deep_hold = evaluate_ch4_regime_or_mdd_exit(
        "MU", reg_b_deep, rolling_30d_mdd=-0.02, mdd_level="NORMAL"
    )
    assert d_deep_hold.should_act is False
    assert "免強平" in d_deep_hold.reasons[0]
    assert "封鎖通道 4 新倉" not in d_deep_hold.reasons[0]

    d_deep_inv_hold = evaluate_ch4_regime_or_mdd_exit(
        "MU", reg_b_deep_inv, rolling_30d_mdd=-0.02, mdd_level="NORMAL"
    )
    assert d_deep_inv_hold.should_act is False
    assert "免強平" in d_deep_inv_hold.reasons[0]
    assert "封鎖通道 4 新倉" in d_deep_inv_hold.reasons[0]

    # 體制未知且 MDD 健康 -> 不強平
    assert not evaluate_ch4_regime_or_mdd_exit("MU", reg_unknown).should_act


# ---------- 通道 4 10MA 計算與保本保護狀態 ----------
def test_compute_sma_10_and_fail_closed_cases() -> None:
    assert CH4_TRAILING_SMA_WINDOW == 10
    # 超過 10 筆時只取最後 10 筆，且採 ROUND_HALF_UP 至 $0.01
    closes_12 = [50.0, 50.0] + [10.0] * 9 + [10.05]
    # sum = 90 + 10.05 = 100.05 -> / 10 = 10.005 -> 10.01
    assert compute_sma_10(closes_12) == 10.01

    # 少於 10 筆 -> None
    assert compute_sma_10([100.0] * 9) is None
    assert compute_sma_10([]) is None

    # 最近 10 筆含 NaN / inf / 0 / 負值 / bool -> None
    for bad in (math.nan, math.inf, -math.inf, 0.0, -5.0, True):
        series: list[float] = [100.0] * 9 + [bad]
        assert compute_sma_10(series) is None


def test_is_ch4_profit_protected_rules() -> None:
    assert is_ch4_profit_protected(True) is True
    assert (
        is_ch4_profit_protected(
            False, entry_price=100.0, current_stop_price=100.20, current_price=105.0
        )
        is True
    )
    # 即使現價回落低於 +2.5% 觸發線，但停損已鎖在 +0.2% 以上仍受保護
    assert (
        is_ch4_profit_protected(
            False, entry_price=100.0, current_stop_price=100.20, current_price=101.0
        )
        is True
    )
    # 浮盈達 +5% 但停損仍低於保本線（97.0 < 100.20）-> 尚未受保護
    assert (
        is_ch4_profit_protected(
            False, entry_price=100.0, current_stop_price=97.0, current_price=105.0
        )
        is False
    )
    # 缺值或無效數值 -> fail-closed False
    assert is_ch4_profit_protected(False) is False
    assert (
        is_ch4_profit_protected(
            False, entry_price=100.0, current_stop_price=100.20, current_price=math.nan
        )
        is False
    )
    assert (
        is_ch4_profit_protected(False, entry_price=math.nan, current_stop_price=100.20)
        is False
    )


def test_ch4_time_stop_cancels_when_stop_locked_via_price_kwargs() -> None:
    d = evaluate_ch4_time_stop(
        "MU",
        3,
        broke_resistance=False,
        breakeven_locked=False,
        entry_price=100.0,
        current_price=104.0,
        current_stop_price=100.20,
    )
    assert d.should_act is False
    assert d.schedule_next_day is False
    assert "取消 T+3 時間停損" in d.reasons[0]
    assert "Session VWAP" in d.reasons[0] and "10MA" in d.reasons[0]

    # 基準無額外參數呼叫 breakeven_locked=True 時，保持原基準文案
    baseline = evaluate_ch4_time_stop("MU", 3, False, True)
    assert baseline.reasons == ("通道 4 已鎖定保本停損（+0.2%），免除 T+3 時間停損",)


def test_ch4_trailing_stop_floor_candidates_and_monotonic_guard() -> None:
    # 候選：保本 100.20、10MA 104.50、近端支撐 105.25 -> 取 105.25
    res = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=108.0,
        current_stop_price=100.20,
        breakeven_locked=False,
        sma_10=104.50,
        session_vwap=106.80,
        near_support=105.25,
    )
    assert res.raised is True
    assert res.suggested_stop_price == 105.25
    assert res.decision.should_act is True
    assert res.decision.priority == "P2"
    assert res.decision.action == CH4_ACTION_TRAILING_STOP
    assert res.decision.red_line == "STOP MARKET 105.25"

    # 若現有停損 106.00 已高於候選（105.25），不可下調
    hold = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=108.0,
        current_stop_price=106.00,
        breakeven_locked=True,
        sma_10=104.50,
        session_vwap=106.80,
        near_support=105.25,
    )
    assert hold.raised is False
    assert hold.suggested_stop_price == 106.00
    assert hold.decision.should_act is False
    assert hold.decision.red_line is None

    # 10MA >= 現價時不得採納為停損候選
    above = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=104.0,
        current_stop_price=100.20,
        breakeven_locked=True,
        sma_10=105.00,
        session_vwap=103.50,
    )
    assert above.raised is False
    assert above.suggested_stop_price == 100.20

    # 未鎖保本且現停損低於 +0.2% -> 不啟動移動止盈
    unprotected = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=108.0,
        current_stop_price=97.0,
        breakeven_locked=False,
        sma_10=104.50,
    )
    assert unprotected.raised is False
    assert unprotected.suggested_stop_price is None
    assert unprotected.decision.should_act is False


def test_sub_cent_candidate_is_excluded() -> None:
    # 保本價、10MA、近端支撐皆為正值但量化後為 0.00，不得成為停損候選
    res = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=0.001,
        current_price=1.0,
        current_stop_price=None,
        breakeven_locked=True,
        sma_10=0.004,
        near_support=0.004,
    )
    assert res.suggested_stop_price is None
    assert res.raised is False
    assert res.decision.should_act is False


# ---------- 保本鎖的 +1R／1.0×ATR(1D) 必要條件 ----------
def test_ch4_breakeven_lock_requires_one_r_or_one_atr() -> None:
    def lock(price: float) -> ExitDecision:
        return evaluate_ch4_breakeven_lock(
            "MU", 100.0, price, 96.0, None, initial_stop_price=96.0, atr_1d=5.0
        )

    below = lock(103.5)
    assert below.should_act is False
    assert "未達 +1R 或 1.0×ATR(1D)，維持初始停損" in below.reasons[0]
    hit = lock(104.0)
    assert hit.should_act is True
    assert any("+1.00R" in r for r in hit.reasons)
    assert "上移後即符合浮盈金字塔加碼條件 1" in hit.notes


def test_ch4_breakeven_lock_atr_item_alone_allows() -> None:
    d = evaluate_ch4_breakeven_lock(
        "MU", 100.0, 103.0, 90.0, None, initial_stop_price=90.0, atr_1d=3.0
    )
    assert d.should_act is True


def test_ch4_breakeven_lock_call_wall_still_needs_gate() -> None:
    d = evaluate_ch4_breakeven_lock(
        "MU", 100.0, 101.0, 96.0, 101.0, initial_stop_price=96.0, atr_1d=5.0
    )
    assert d.should_act is False


def test_ch4_breakeven_lock_defaults_to_blocked() -> None:
    assert not evaluate_ch4_breakeven_lock("MU", 100.0, 110.0, 96.0, None).should_act
