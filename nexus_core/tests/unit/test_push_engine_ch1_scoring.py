"""push_engine.ch1_scoring 單元測試。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional

import pytest

from market_analysis.push_engine.ch1_scoring import (
    Ch1ScoreInputs,
    is_high_option_liquidity,
    rank_ch1_candidates,
    score_ch1_candidate,
)
from market_analysis.push_engine.common import MomentumSnapshot

MOM = MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0)
ZZZ = Ch1ScoreInputs("ZZZ", 200.0, 210.0, MOM, 1.0, True)
AAA = Ch1ScoreInputs("AAA", 300.0, 315.0, MOM, 1.0, True)


def test_mid_price_ranks_first() -> None:
    ranked = rank_ch1_candidates([AAA, ZZZ])
    assert [s.symbol for s in ranked] == ["ZZZ", "AAA"]
    assert [s.score for s in ranked] == pytest.approx([85.0, 65.0])
    assert ranked[0].base_score == pytest.approx(65.0)
    assert ranked[0].mid_price_bonus == 20.0 and ranked[0].mid_price


def test_tie_breaks_by_symbol() -> None:
    ranked = rank_ch1_candidates([replace(AAA, symbol="BBB"), AAA])
    assert [s.symbol for s in ranked] == ["AAA", "BBB"]


@pytest.mark.parametrize("liquidity", [None, False])
def test_no_bonus_without_liquidity(liquidity: Optional[bool]) -> None:
    s = score_ch1_candidate(replace(ZZZ, option_liquidity_high=liquidity))
    assert s.mid_price_bonus == 0.0 and s.score == pytest.approx(65.0)


@pytest.mark.parametrize(
    ("spot", "bonus"), [(150.0, 20.0), (265.0, 20.0), (149.99, 0.0), (265.01, 0.0)]
)
def test_band_edges(spot: float, bonus: float) -> None:
    assert score_ch1_candidate(replace(ZZZ, spot=spot)).mid_price_bonus == bonus


def test_room_clamped() -> None:
    assert score_ch1_candidate(replace(ZZZ, call_wall=400.0)).base_score == 80.0
    assert score_ch1_candidate(replace(ZZZ, call_wall=190.0)).base_score == 50.0


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, -1.0])
def test_invalid_inputs_score_zero(bad: Any) -> None:
    s = score_ch1_candidate(replace(ZZZ, spot=bad))
    assert s.base_score == pytest.approx(50.0) and s.mid_price_bonus == 0.0
    assert score_ch1_candidate(replace(ZZZ, call_wall=bad)).base_score == 50.0
    assert score_ch1_candidate(replace(ZZZ, net_gex=bad)).base_score == 55.0
    momentum = MomentumSnapshot(w=bad, d3=1.0, d=1.0, m65=1.0)
    assert score_ch1_candidate(replace(ZZZ, momentum=momentum)).base_score == 55.0


def test_option_liquidity() -> None:
    assert is_high_option_liquidity(0.95, 1.05) is True
    assert is_high_option_liquidity(0.94, 1.06) is False


@pytest.mark.parametrize(
    ("bid", "ask"),
    [
        (None, 1.0),
        (1.0, None),
        (float("nan"), 1.0),
        (True, 1.0),
        (-0.1, 1.0),
        (0.0, 0.0),
        (1.1, 1.0),
    ],
)
def test_option_liquidity_unknown(bid: Any, ask: Any) -> None:
    assert is_high_option_liquidity(bid, ask) is None
