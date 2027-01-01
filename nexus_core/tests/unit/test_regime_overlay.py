"""收盤體制狀態套用到盤中路由結果的測試。"""

from __future__ import annotations

from datetime import date
from typing import Optional

import pytest

from market_analysis.hy_oas_throttle import HyOasTier
from market_analysis.push_engine.regime_overlay import apply_regime_state
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.regime_hysteresis import (
    RegimePhase,
    RegimeStateSnapshot,
    StateStatus,
)
from market_analysis.regime_allocation import RegimeName

FLIP = 10000.0
DAY = date(2026, 12, 1)


def _decision(
    buffer: float, vts: float = 0.9, hy: Optional[HyOasTier] = "NORMAL"
) -> RegimeDecision:
    return route_regime(
        FLIP * (1 + buffer / 100), FLIP, 30.0, vts, False, hy_oas_tier=hy
    )


def _state(
    regime: Optional[RegimeName],
    phase: Optional[RegimePhase],
    status: StateStatus = "FRESH",
) -> RegimeStateSnapshot:
    return RegimeStateSnapshot(status, regime, phase, None, 0, DAY, DAY, ())


def _apply(
    buffer: float,
    state: RegimeStateSnapshot,
    vts: float = 0.9,
    hy: Optional[HyOasTier] = "NORMAL",
) -> RegimeDecision:
    return apply_regime_state(_decision(buffer, vts, hy), state, vts_ratio=vts)


def _assert_alert(decision: RegimeDecision) -> None:
    assert (decision.regime, decision.phase) == ("A", "AB_ALERT")
    assert decision.hysteresis_alert and decision.cross_tier_gate
    assert not decision.allow_channel1
    assert not decision.allow_channel3
    assert not decision.allow_inverse_etf
    assert not decision.unlock_aggressive_equity
    assert decision.regime_b_zone is None


def _assert_hold(decision: RegimeDecision) -> None:
    assert (decision.regime, decision.phase) == ("B", "B_HOLD")
    assert decision.regime_b_zone == "SHALLOW"
    assert decision.cross_tier_gate
    assert not decision.allow_channel1
    assert not decision.allow_channel3
    assert not decision.allow_inverse_etf
    assert not decision.unlock_aggressive_equity
    assert not decision.unlock_full_cc


@pytest.mark.parametrize(
    "buffer,phase", [(0.25, "A_HALF"), (0.4999, "A_HALF"), (0.50, "A")]
)
def test_state_a_intraday_a(buffer: float, phase: str) -> None:
    result = _apply(buffer, _state("A", "A"))
    assert (result.regime, result.phase) == ("A", phase)
    assert result.allow_channel1 is True
    assert result.cross_tier_gate is False


def test_state_a_intraday_micro_break_is_alert() -> None:
    base = _decision(-0.10)
    assert base.allow_channel3 is True
    result = _apply(-0.10, _state("A", "A_HALF"))
    _assert_alert(result)
    assert result.allow_channel2 == base.allow_channel2
    assert result.allow_channel4 == base.allow_channel4
    assert len(result.reasons) == len(base.reasons) + 1


@pytest.mark.parametrize(
    "buffer,vts,hy",
    [
        (-0.36, 0.9, "NORMAL"),
        (-0.10, 1.05, "NORMAL"),
        (-0.10, 0.9, "CAUTION"),
        (-0.10, 0.9, None),
    ],
)
@pytest.mark.parametrize("phase", ["A", "AB_ALERT"])
def test_state_a_intraday_breach_waits_for_close(
    buffer: float, vts: float, hy: Optional[HyOasTier], phase: RegimePhase
) -> None:
    base = _decision(buffer, vts, hy)
    result = _apply(buffer, _state("A", phase), vts, hy)
    assert (result.regime, result.phase) == ("B", "B_PENDING")
    assert result.cross_tier_gate
    assert result.allow_channel3 == base.allow_channel3
    assert "待收盤確認" in result.reasons[-1]


def test_alert_state_persists_when_price_recovers() -> None:
    result = _apply(2.0, _state("A", "AB_ALERT"))
    _assert_alert(result)


@pytest.mark.parametrize("regime,phase", [("B", "B"), ("B", "B_HOLD"), ("C", "C")])
def test_state_b_never_upgrades_intraday(
    regime: RegimeName, phase: RegimePhase
) -> None:
    _assert_hold(_apply(2.0, _state(regime, phase)))
    intraday_b = _apply(-0.5, _state(regime, phase))
    assert (intraday_b.regime, intraday_b.phase) == ("B", "B")
    assert intraday_b.cross_tier_gate
    assert intraday_b.allow_channel2 == _decision(-0.5).allow_channel2


def test_empty_state() -> None:
    empty = _state(None, None, "EMPTY")
    assert _apply(0.50, empty).allow_channel1 is True
    _assert_hold(_apply(0.4999, empty))


def test_stale_state() -> None:
    stale_a = _state("A", "A", "STALE")
    kept = _apply(2.0, stale_a)
    assert (kept.regime, kept.allow_channel1) == ("A", True)
    assert _decision(2.0).unlock_aggressive_equity is True
    assert kept.unlock_aggressive_equity is False
    _assert_hold(_apply(0.3, stale_a))
    _assert_hold(_apply(2.0, _state("B", "B", "STALE")))
    _assert_hold(_apply(2.0, _state(None, None, "STALE")))


def test_unreadable_state() -> None:
    result = _apply(2.0, _state(None, None, "UNREADABLE"))
    _assert_hold(result)
    assert "體制收盤紀錄讀取失敗" in result.reasons[-1]


def test_intraday_c_and_unknown_pass_through() -> None:
    crisis = _decision(-2.0, vts=1.1)
    result = apply_regime_state(crisis, _state("A", "A"), vts_ratio=1.1)
    assert (result.regime, result.phase) == ("C", "C")
    unknown = route_regime(None, None, 15.0, 0.9, False)
    assert apply_regime_state(unknown, _state("A", "A"), vts_ratio=0.9) == unknown
