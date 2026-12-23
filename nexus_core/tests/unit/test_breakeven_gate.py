"""保本停損上移必要條件（+1R 或 1.0×ATR(1D)）純函式。"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from market_analysis.breakeven_gate import BreakevenGate, can_move_breakeven_stop


def _gate(
    price: Any = 103.5,
    stop: Any = 96.0,
    atr: Any = 5.0,
    entry: Any = 100.0,
) -> BreakevenGate:
    return can_move_breakeven_stop(
        entry_price=entry, current_price=price, initial_stop=stop, atr_1d=atr
    )


def test_below_both_thresholds_blocks_with_values() -> None:
    g = _gate()
    assert not g.allowed
    assert g.reason.startswith("未達 +1R 或 1.0×ATR(1D)，維持初始停損")
    assert "+0.88R" in g.reason and "+0.70×ATR(1D)" in g.reason


def test_one_r_boundary_allows() -> None:
    assert _gate(price=104.0).allowed


def test_one_atr_alone_allows() -> None:
    g = _gate(price=103.0, stop=90.0, atr=3.0)
    assert g.allowed
    assert g.unrealized_r == pytest.approx(0.3)


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), 0.0, -1.0, True])
def test_invalid_atr_is_unavailable(bad: Optional[float]) -> None:
    g = _gate(atr=bad)
    assert g.gain_atr_multiple is None
    assert not g.allowed


@pytest.mark.parametrize(
    "bad", [None, float("nan"), float("inf"), 0.0, True, 100.0, 101.0]
)
def test_invalid_stop_or_non_positive_risk_is_unavailable(bad: Any) -> None:
    g = _gate(price=110.0, stop=bad, atr=None)
    assert g.unrealized_r is None
    assert not g.allowed


@pytest.mark.parametrize("field", ["entry", "price"])
@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), 0.0, True])
def test_invalid_entry_or_price_blocks(field: str, bad: Any) -> None:
    assert not _gate(**{field: bad}).allowed


def test_short_side_mirrors_long() -> None:
    def short(price: float) -> BreakevenGate:
        return can_move_breakeven_stop(
            entry_price=100.0,
            current_price=price,
            initial_stop=104.0,
            atr_1d=None,
            side="SHORT",
        )

    assert short(96.0).allowed
    assert not short(96.5).allowed
