"""通道 4 保本鎖觸發門檻依路徑：純函式 trigger_gain_pct 覆寫。"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from market_analysis.push_engine.common import ExitDecision
from market_analysis.push_engine.exits_positions import (
    _BREAKDOWN_NOTE,
    evaluate_ch4_breakeven_lock,
)


def _lock(
    price: float, trigger: Optional[float], wall: Optional[float] = None
) -> ExitDecision:
    return evaluate_ch4_breakeven_lock(
        "MU", 100.0, price, 97.0, wall, trigger_gain_pct=trigger, atr_1d=0.5
    )


def test_trigger_3_holds_below_threshold() -> None:
    d = _lock(102.9, 3.0)
    assert not d.should_act


def test_trigger_3_acts_at_threshold_with_reason() -> None:
    d = _lock(103.0, 3.0)
    assert d.should_act
    assert any("+3.0%" in r for r in d.reasons)


def test_trigger_none_keeps_profile_default() -> None:
    assert _lock(102.5, None).should_act
    assert not _lock(102.4, None).should_act


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -1.0, True])
def test_invalid_trigger_falls_back_to_profile(bad: Any) -> None:
    assert _lock(102.5, bad).should_act
    assert not _lock(102.4, bad).should_act


def test_wall_touch_still_acts_below_path_trigger() -> None:
    d = _lock(101.0, 3.0, wall=101.0)
    assert d.should_act
    assert any("CallWall" in r for r in d.reasons)


def test_breakdown_note_has_both_utc8_annotations() -> None:
    assert "09:55 ET（冬令 22:55／夏令 21:55 UTC+8）" in _BREAKDOWN_NOTE
    assert "10:00 ET（冬令 23:00／夏令 22:00 UTC+8）" in _BREAKDOWN_NOTE
