from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Optional

import pytest

from market_analysis.push_engine import long_call_exits as m
from market_analysis.push_engine.common import MAX_PAIN_MAX_PREMIUM_PCT
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.long_call_exits import (
    LongCallPositionInputs,
    evaluate_long_call_exit,
    is_add_or_roll_down_allowed,
    next_first_round_window,
)

# 基準：損益 0%、DTE 90、無任何觸發（每個測試只隔離一條規則）
BASE = LongCallPositionInputs(
    entry_premium=10.0,
    mark_premium=10.0,
    contracts=3,
    dte=90,
    rth_close=100.0,
    invalidation_line=90.0,
    call_wall=200.0,
    spot=100.0,
    max_pain=100.0,
    d_momentum=1.0,
    partial_taken=False,
)


def _mark(pnl: float) -> float:
    return 10.0 * (1 + pnl / 100.0)


def _run(inp: LongCallPositionInputs) -> m.LongCallExitDecision:
    return evaluate_long_call_exit(inp)


# ---- 常數 ----
def test_max_pain_hot_constant_matches_ch1() -> None:
    assert m.LONG_CALL_MAX_PAIN_HOT_PREMIUM_PCT == MAX_PAIN_MAX_PREMIUM_PCT["CH1"]


def test_range_constants() -> None:
    assert m.LONG_CALL_HARD_STOP_PCT == -40.0
    assert m.LONG_CALL_HARD_STOP_FLOOR_PCT == -50.0
    assert m.LONG_CALL_PARTIAL_TP_PCT == 50.0
    assert m.LONG_CALL_PARTIAL_TP_UPPER_PCT == 80.0
    assert m.LONG_CALL_FULL_TP_PCT == 100.0


# ---- 基準 ----
def test_base_hold() -> None:
    d = _run(BASE)
    assert d.action == "HOLD" and d.contracts_to_close == 0
    assert not d.schedule_next_first_round


# ---- 硬停損 ----
def test_hard_stop_at_minus_40_triggers() -> None:
    d = _run(replace(BASE, mark_premium=6.0))
    assert d.action == "CLOSE_ALL" and d.contracts_to_close == 3
    assert d.schedule_next_first_round


def test_hard_stop_minus_39_9_not_triggered() -> None:
    d = _run(replace(BASE, mark_premium=6.01))
    assert d.action == "HOLD"


def test_hard_stop_floor_note() -> None:
    d = _run(replace(BASE, mark_premium=5.0))
    assert any("不得再延後" in r for r in d.reasons)
    d2 = _run(replace(BASE, mark_premium=6.0))
    assert not any("不得再延後" in r for r in d2.reasons)


# ---- 結構失效 ----
def test_structure_break_triggers_and_schedules() -> None:
    d = _run(replace(BASE, rth_close=89.9))
    assert d.action == "CLOSE_ALL" and d.schedule_next_first_round


def test_structure_equal_line_not_triggered() -> None:
    assert _run(replace(BASE, rth_close=90.0)).action == "HOLD"


def test_structure_missing_close_unknown() -> None:
    d = _run(replace(BASE, rth_close=None))
    assert d.action == "UNKNOWN" and any("結構失效" in r for r in d.reasons)


def test_structure_missing_line_unknown() -> None:
    assert _run(replace(BASE, invalidation_line=None)).action == "UNKNOWN"


# ---- 時間停損 ----
def test_time_stop_dte_21_unconditional() -> None:
    d = _run(replace(BASE, dte=21, mark_premium=_mark(90), d_momentum=5.0))
    assert d.action == "CLOSE_ALL"


def test_time_stop_dte_22_soft_triggers_when_below_tp() -> None:
    assert _run(replace(BASE, dte=22, mark_premium=_mark(10))).action == "CLOSE_ALL"


def test_time_stop_dte_30_soft_triggers() -> None:
    assert _run(replace(BASE, dte=30, mark_premium=_mark(10))).action == "CLOSE_ALL"


def test_time_stop_dte_31_not_triggered() -> None:
    assert _run(replace(BASE, dte=31, mark_premium=_mark(10))).action == "HOLD"


def test_soft_time_stop_momentum_nonpositive_triggers() -> None:
    d = _run(replace(BASE, dte=25, mark_premium=_mark(60), d_momentum=0.0, contracts=1))
    assert d.action == "CLOSE_ALL"


def test_soft_time_stop_pnl_ok_momentum_ok_holds() -> None:
    d = _run(replace(BASE, dte=25, mark_premium=_mark(60), d_momentum=1.0, contracts=1))
    assert d.action == "HOLD"


def test_soft_time_stop_momentum_missing_uses_pnl_and_lists_reason() -> None:
    d = _run(replace(BASE, dte=25, mark_premium=_mark(10), d_momentum=None))
    assert d.action == "CLOSE_ALL"
    assert any("D 動能缺值" in r for r in d.reasons)


def test_dte_missing_unknown() -> None:
    assert _run(replace(BASE, dte=None)).action == "UNKNOWN"


# ---- 分批止盈 ----
def test_partial_tp_one_contract_no_split() -> None:
    d = _run(replace(BASE, contracts=1, mark_premium=_mark(50)))
    assert d.action == "HOLD" and d.contracts_to_close == 0


def test_partial_tp_two_contracts() -> None:
    d = _run(replace(BASE, contracts=2, mark_premium=_mark(50)))
    assert d.action == "CLOSE_HALF" and d.contracts_to_close == 1


def test_partial_tp_three_contracts() -> None:
    d = _run(replace(BASE, contracts=3, mark_premium=_mark(50)))
    assert d.action == "CLOSE_HALF" and d.contracts_to_close == 1


def test_partial_tp_below_threshold() -> None:
    assert _run(replace(BASE, mark_premium=_mark(49.9))).action == "HOLD"


def test_partial_tp_already_taken() -> None:
    d = _run(replace(BASE, mark_premium=_mark(60), partial_taken=True))
    assert d.action == "HOLD"


def test_partial_tp_upper_note() -> None:
    d = _run(replace(BASE, mark_premium=_mark(80)))
    assert d.action == "CLOSE_HALF" and any("區間上端" in r for r in d.reasons)
    d2 = _run(replace(BASE, mark_premium=_mark(60)))
    assert not any("區間上端" in r for r in d2.reasons)


# ---- 全數止盈 ----
def test_full_tp_100() -> None:
    d = _run(replace(BASE, mark_premium=_mark(100)))
    assert d.action == "CLOSE_ALL" and d.contracts_to_close == 3


def test_full_tp_just_below_100_is_half() -> None:
    assert _run(replace(BASE, mark_premium=_mark(99.0))).action == "CLOSE_HALF"


def test_call_wall_touch() -> None:
    d = _run(replace(BASE, spot=200.0, max_pain=200.0))
    assert d.action == "CLOSE_ALL"


def test_call_wall_not_touched() -> None:
    assert _run(replace(BASE, spot=199.9, max_pain=199.0)).action == "HOLD"


def test_max_pain_hot_triggers() -> None:
    assert _run(replace(BASE, spot=115.0, max_pain=100.0)).action == "CLOSE_ALL"


def test_max_pain_just_below_hot() -> None:
    assert _run(replace(BASE, spot=114.9, max_pain=100.0)).action == "HOLD"


def test_max_pain_none_not_triggered_but_unknown() -> None:
    d = _run(replace(BASE, spot=150.0, max_pain=None))
    assert d.action == "UNKNOWN"


def test_call_wall_none_unknown() -> None:
    assert _run(replace(BASE, call_wall=None)).action == "UNKNOWN"


@pytest.mark.parametrize("bad", [0.0, -1.0])
def test_nonpositive_spot_unknown_on_both_wall_and_max_pain(bad: float) -> None:
    d = _run(replace(BASE, spot=bad))
    assert d.action == "UNKNOWN"
    assert any("CallWall" in r and "無法判定" in r for r in d.reasons)
    assert any("Max Pain" in r and "無法判定" in r for r in d.reasons)


@pytest.mark.parametrize("bad", [0.0, -1.0])
def test_nonpositive_call_wall_unknown(bad: float) -> None:
    d = _run(replace(BASE, call_wall=bad))
    assert d.action == "UNKNOWN"
    assert any("CallWall" in r and "無法判定" in r for r in d.reasons)


@pytest.mark.parametrize("bad", [None, 0, -1, True])
def test_close_all_without_contracts_explains_zero(bad: Optional[int]) -> None:
    d = _run(replace(BASE, contracts=bad, dte=21))
    assert d.action == "CLOSE_ALL" and d.contracts_to_close == 0
    assert any("建議平倉口數為 0 口" in r for r in d.reasons)


def test_close_all_with_contracts_has_no_zero_note() -> None:
    d = _run(replace(BASE, dte=21))
    assert not any("建議平倉口數為 0 口" in r for r in d.reasons)


# ---- 最嚴與缺值不壓制 ----
def test_most_severe_wins_all_reasons_listed() -> None:
    d = _run(replace(BASE, mark_premium=_mark(60), rth_close=80.0))
    assert d.action == "CLOSE_ALL" and len(d.reasons) >= 2
    assert any("分批止盈" in r for r in d.reasons)


def test_mark_missing_dte_21_still_close_all() -> None:
    d = _run(replace(BASE, mark_premium=None, dte=21))
    assert d.action == "CLOSE_ALL"


def test_mark_missing_structure_break_still_close_all() -> None:
    d = _run(replace(BASE, mark_premium=None, rth_close=80.0))
    assert d.action == "CLOSE_ALL" and d.schedule_next_first_round


def test_mark_missing_no_other_trigger_unknown() -> None:
    d = _run(replace(BASE, mark_premium=None, dte=90))
    assert d.action == "UNKNOWN" and d.contracts_to_close == 0
    assert any("權利金報價缺失，無法判定" in r for r in d.reasons)


def test_mark_missing_call_wall_still_triggers() -> None:
    d = _run(replace(BASE, mark_premium=None, spot=200.0))
    assert d.action == "CLOSE_ALL"


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_premium_unknown(bad: float) -> None:
    assert _run(replace(BASE, entry_premium=bad)).action == "UNKNOWN"
    assert _run(replace(BASE, mark_premium=bad)).action == "UNKNOWN"


def test_bool_premium_invalid() -> None:
    assert _run(replace(BASE, mark_premium=True)).action == "UNKNOWN"


# ---- 禁止攤平 ----
@pytest.mark.parametrize(
    "pnl,expected",
    [(-0.1, False), (None, False), (float("nan"), False), (0.0, True), (30.0, True)],
)
def test_add_or_roll_down(pnl: Optional[float], expected: bool) -> None:
    assert is_add_or_roll_down_allowed(pnl) is expected


# ---- 排程 ----
def _weekday(d: date) -> bool:
    return d.weekday() < 5


def test_schedule_winter_after_close() -> None:
    now = datetime(2026, 12, 17, 16, 30, tzinfo=ET_TZ)
    s, e = next_first_round_window(now, _weekday)
    assert s == datetime(2026, 12, 18, 10, 0, tzinfo=ET_TZ)
    assert e == datetime(2026, 12, 18, 10, 15, tzinfo=ET_TZ)
    assert s.astimezone(timezone.utc).hour == 15  # 23:00 UTC+8


def test_schedule_summer() -> None:
    now = datetime(2026, 7, 8, 16, 30, tzinfo=ET_TZ)
    s, _ = next_first_round_window(now, _weekday)
    assert s == datetime(2026, 7, 9, 10, 0, tzinfo=ET_TZ)
    assert s.astimezone(timezone.utc).hour == 14  # 22:00 UTC+8


def test_schedule_friday_to_monday() -> None:
    now = datetime(2026, 12, 18, 16, 30, tzinfo=ET_TZ)
    s, _ = next_first_round_window(now, _weekday)
    assert s.date() == date(2026, 12, 21)


def test_schedule_holiday_injected() -> None:
    now = datetime(2026, 12, 23, 16, 30, tzinfo=ET_TZ)
    s, _ = next_first_round_window(
        now, lambda d: _weekday(d) and d != date(2026, 12, 24)
    )
    assert s.date() == date(2026, 12, 25)


def test_schedule_utc_input_converted_to_et() -> None:
    now = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)  # ET 12/17 21:00
    s, _ = next_first_round_window(now, _weekday)
    assert s.date() == date(2026, 12, 18)


def test_schedule_naive_rejected() -> None:
    with pytest.raises(ValueError):
        next_first_round_window(datetime(2026, 12, 17, 16, 30), _weekday)


def test_schedule_no_trading_day_raises() -> None:
    now = datetime(2026, 12, 17, 16, 30, tzinfo=ET_TZ)
    with pytest.raises(ValueError):
        next_first_round_window(now, lambda d: False)
