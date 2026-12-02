"""v2.2 體制路由器單元測試。"""

from __future__ import annotations

from typing import Optional

import pytest

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    TIER1_PSQ_MAX_PCT,
    TIER1_PSQ_MIN_PCT,
)
from market_analysis.push_engine.router import (
    compute_spx_buffer_pct,
    route_regime,
)

FLIP = 10000.0


def _spot(buffer_pct: float) -> float:
    return FLIP * (1.0 + buffer_pct / 100.0)


def test_buffer_computation() -> None:
    buf = compute_spx_buffer_pct(_spot(2.0), FLIP)
    assert buf is not None and buf == pytest.approx(2.0)
    assert compute_spx_buffer_pct(None, FLIP) is None
    assert compute_spx_buffer_pct(100.0, 0.0) is None
    assert compute_spx_buffer_pct(float("nan"), FLIP) is None
    assert compute_spx_buffer_pct(True, FLIP) is None


def test_exact_minus_one_is_b() -> None:
    d = route_regime(_spot(-1.0), FLIP, 30.0, 1.2, False)
    assert d.regime == "B"


def test_below_minus_one_with_triple_lock_is_c() -> None:
    d = route_regime(_spot(-1.01), FLIP, 22.0, 1.01, False)
    assert d.regime == "C"
    assert d.allow_minus3x and d.allow_inverse_etf
    assert not (d.allow_channel1 or d.allow_channel2 or d.allow_channel3)
    assert d.unlock_full_cc is False
    assert d.minus1x_band_pct is None
    assert d.reasons and "體制 C" in d.reasons[0]


def test_vts_exactly_one_is_b() -> None:
    d = route_regime(_spot(-2.0), FLIP, 30.0, 1.0, False)
    assert d.regime == "B"


def test_vix_below_threshold_is_b() -> None:
    d = route_regime(_spot(-2.0), FLIP, 21.9, 1.2, False)
    assert d.regime == "B"


def test_buffer_zero_is_a() -> None:
    d = route_regime(FLIP, FLIP, 15.0, 0.9, False)
    assert d.regime == "A"
    assert d.unlock_full_cc is False


def test_unlock_boundaries() -> None:
    assert route_regime(_spot(1.5), FLIP, 15.0, 0.9, False).unlock_full_cc is False
    assert route_regime(_spot(1.51), FLIP, 15.0, 0.9, False).unlock_full_cc is True


@pytest.mark.parametrize("blocked", [True, None])
def test_unlock_false_when_cc_blocked_or_unknown(blocked: Optional[bool]) -> None:
    d = route_regime(_spot(3.0), FLIP, 15.0, 0.9, blocked)
    assert d.regime == "A"
    assert d.unlock_full_cc is False


def test_permission_flags_a() -> None:
    d = route_regime(_spot(3.0), FLIP, 15.0, 0.9, False)
    assert d.allow_channel1 is True
    assert not (d.allow_channel2 or d.allow_channel3)
    assert not (d.allow_minus3x or d.allow_inverse_etf)
    assert d.minus1x_band_pct is None


def test_permission_flags_b() -> None:
    d = route_regime(_spot(-0.5), FLIP, 15.0, 0.9, False)
    assert d.regime == "B"
    assert d.allow_channel2 and d.allow_channel3
    assert not d.allow_channel1
    assert not d.allow_minus3x
    assert d.allow_inverse_etf
    assert d.minus1x_band_pct == (TIER1_PSQ_MIN_PCT, TIER1_PSQ_MAX_PCT)


@pytest.mark.parametrize(
    "spot,flip",
    [(None, FLIP), (FLIP, None), (FLIP, 0.0), (-1.0, FLIP), (float("nan"), FLIP)],
)
def test_unknown_when_buffer_missing(
    spot: Optional[float], flip: Optional[float]
) -> None:
    d = route_regime(spot, flip, 30.0, 1.5, False)
    assert d.regime == "UNKNOWN"
    assert d.spx_buffer_pct is None
    assert not (
        d.allow_channel1
        or d.allow_channel2
        or d.allow_channel3
        or d.allow_minus3x
        or d.allow_inverse_etf
        or d.unlock_full_cc
    )


@pytest.mark.parametrize(
    "vix,vts",
    [(None, 1.2), (30.0, None), (float("nan"), 1.2), (30.0, float("nan")), (True, 1.2)],
)
def test_unknown_when_deep_and_vix_vts_missing(
    vix: Optional[float], vts: Optional[float]
) -> None:
    d = route_regime(_spot(-2.0), FLIP, vix, vts, False)
    assert d.regime == "UNKNOWN"
    assert d.spx_buffer_pct is not None
    assert not (
        d.allow_channel1
        or d.allow_channel2
        or d.allow_channel3
        or d.allow_minus3x
        or d.allow_inverse_etf
        or d.unlock_full_cc
    )


def test_shallow_with_missing_vix_still_b_and_a() -> None:
    assert route_regime(_spot(-0.5), FLIP, None, None, False).regime == "B"
    assert route_regime(_spot(0.5), FLIP, None, None, False).regime == "A"


def test_nan_vix_in_shallow_zone_is_b() -> None:
    d = route_regime(_spot(-0.5), FLIP, float("nan"), 1.5, None)
    assert d.regime == "B"


def test_reasons_contain_used_numbers() -> None:
    c = route_regime(_spot(-1.01), FLIP, 22.0, 1.01, False)
    assert "-1.01%" in c.reasons[0]
    a = route_regime(_spot(2.0), FLIP, 15.0, 0.9, False)
    assert "+2.00%" in a.reasons[0]
    b = route_regime(_spot(-0.5), FLIP, 15.0, 0.9, False)
    assert "-0.50%" in b.reasons[0]
