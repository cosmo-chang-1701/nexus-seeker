from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd
import pytest

from market_analysis.psq_engine import _fast_ema
from market_analysis.push_engine.position_tiers import Tier2Subtype
from market_analysis.push_engine.tier2_signal import (
    Tier2DailyBars,
    ema_series,
    evaluate_tier2_signal,
    is_tier2_positive,
)
from market_analysis.squeeze_entry.timeframes import PsqMatrix, TimeframeState

LAST_DAY = date(2026, 12, 28)


def _state(tf: str, **over: Any) -> TimeframeState:
    values: dict[str, Any] = {
        "timeframe": tf,
        "squeeze_level": "Release",
        "is_squeezing": False,
        "momentum_value": 1.0,
        "momentum_color": "DarkBlue",
        "green_dot": False,
        "green_dot_bars_ago": None,
        "turbo": False,
        "squeeze_range_low": None,
        "sma_20": 100.0,
        "last_close": 100.0,
        "bar_ts": f"{LAST_DAY.isoformat()} 00:00:00",
    }
    values.update(over)
    return TimeframeState(**values)


def _matrix(
    w: Optional[dict[str, Any]] = None,
    d3: Optional[dict[str, Any]] = None,
    d: Optional[dict[str, Any]] = None,
) -> PsqMatrix:
    """預設 W 與 3D 正向（Turbo）、D 不正向但動能 > 0。"""
    return {
        "W": _state("W", **({"turbo": True} if w is None else w)),
        "3D": _state("3D", **({"turbo": True} if d3 is None else d3)),
        "D": _state("D", **(d or {})),
    }


def _bars(closes: Optional[list[float]] = None) -> Tier2DailyBars:
    values = closes if closes is not None else [100.0] * 70
    dates = tuple(LAST_DAY - timedelta(days=i) for i in range(len(values) - 1, -1, -1))
    return Tier2DailyBars(
        dates=dates, closes=tuple(values), lows=tuple(None for _ in values)
    )


def _evaluate(matrix: PsqMatrix, **over: Any) -> Any:
    args: dict[str, Any] = {"bars": _bars(), "atr_1d": 2.0, "spot": 101.0}
    args.update(over)
    return evaluate_tier2_signal(matrix, **args)


def test_squeeze_without_positive_momentum_is_not_positive() -> None:
    for momentum in (0.0, -1.0):
        state = _state("D", is_squeezing=True, momentum_value=momentum)
        assert is_tier2_positive(state) is False
    assert is_tier2_positive(_state("D", is_squeezing=True)) is True


def test_green_dot_or_turbo_alone_is_positive() -> None:
    assert is_tier2_positive(_state("D", green_dot=True, momentum_value=-1.0))
    assert is_tier2_positive(_state("D", turbo=True, momentum_value=-1.0))


def test_positive_unknown_on_missing_data() -> None:
    assert is_tier2_positive(None) is None
    assert is_tier2_positive(_state("D", momentum_value=float("nan"))) is None


def test_one_positive_no_signal_two_positives_signal() -> None:
    signal, reason = _evaluate(_matrix(d3={}))
    assert signal is None and reason
    signal, reason = _evaluate(_matrix())
    assert signal is not None and reason == ""
    assert (signal.w_positive, signal.d3_positive, signal.d_positive) == (
        True,
        True,
        False,
    )
    assert signal.daily_close == 100.0
    assert signal.ema_21 == 100.0
    assert signal.atr_1d == 2.0


@pytest.mark.parametrize("missing", ["W", "3D", "D"])
def test_any_missing_higher_timeframe_no_signal(missing: str) -> None:
    matrix = _matrix(d={"turbo": True})
    del matrix[missing]
    signal, reason = _evaluate(matrix)
    assert signal is None and reason


@pytest.mark.parametrize(
    "over",
    [
        {"bars": None},
        {"atr_1d": None},
        {"atr_1d": float("nan")},
        {"spot": None},
        {"spot": 0.0},
        {"bars": _bars([100.0] * 62)},
    ],
)
def test_missing_inputs_no_signal(over: dict[str, Any]) -> None:
    signal, reason = _evaluate(_matrix(), **over)
    assert signal is None and reason


def test_missing_matrix_no_signal() -> None:
    signal, reason = evaluate_tier2_signal(None, bars=_bars(), atr_1d=2.0, spot=101.0)
    assert signal is None and reason


def test_d_bar_date_mismatch_no_signal() -> None:
    signal, reason = _evaluate(_matrix(d={"bar_ts": "2026-12-24 00:00:00"}))
    assert signal is None and reason


@pytest.mark.parametrize(
    "last_close,usable",
    [(100.09, True), (99.91, True), (100.11, False), (99.89, False)],
)
def test_d_close_must_match_daily_close(last_close: float, usable: bool) -> None:
    signal = _evaluate(_matrix(d={"last_close": last_close}))[0]
    assert (signal is not None) is usable


def test_ema_boundary() -> None:
    assert _evaluate(_matrix(), spot=100.0)[0] is not None
    assert _evaluate(_matrix(), spot=99.999)[0] is None
    below = _bars([100.0] * 69 + [99.999])
    assert _evaluate(_matrix(), bars=below)[0] is None


def test_pullback_conditions() -> None:
    signal = _evaluate(_matrix())[0]
    assert signal is not None
    assert signal.subtype is Tier2Subtype.MTF_PS_PULLBACK
    assert _evaluate(_matrix(), spot=102.0)[0] is not None
    assert _evaluate(_matrix(), spot=102.001)[0] is None
    red = _matrix(w={"turbo": True, "momentum_color": "Red"})
    assert _evaluate(red)[0] is None
    weak = _matrix(d={"momentum_value": 0.0})
    assert _evaluate(weak)[0] is None


def test_both_subtypes_true_is_breakout() -> None:
    signal = _evaluate(_matrix(d={"green_dot": True}))[0]
    assert signal is not None
    assert signal.subtype is Tier2Subtype.HIGH_COMPRESSION_BREAKOUT


def test_t2_squeeze_is_breakout_even_above_pullback_range() -> None:
    squeeze = {"is_squeezing": True}
    matrix = _matrix(
        w=squeeze, d3=squeeze, d={"is_squeezing": True, "momentum_color": "LightBlue"}
    )
    signal = _evaluate(matrix, spot=110.0)[0]
    assert signal is not None
    assert signal.subtype is Tier2Subtype.HIGH_COMPRESSION_BREAKOUT


def test_t1_squeeze_is_not_breakout() -> None:
    matrix = _matrix(d={"is_squeezing": True})
    matrix["15m"] = _state("15m", green_dot=True)
    signal = _evaluate(matrix)[0]
    assert signal is not None
    assert signal.subtype is Tier2Subtype.MTF_PS_PULLBACK
    assert _evaluate(matrix, spot=110.0)[0] is None


def test_ema_series_matches_psq_engine() -> None:
    closes = [100.0 + (i % 13) * 1.7 - (i % 5) * 0.9 for i in range(120)]
    ours = ema_series(closes, 21)
    assert ours is not None
    reference = _fast_ema(pd.Series(closes), 21).iloc[20:]
    assert len(ours) == len(reference)
    assert ours == pytest.approx(list(reference), abs=1e-9)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -1.0])
def test_ema_series_rejects_invalid_close(bad: float) -> None:
    assert ema_series([100.0] * 62 + [bad], 21) is None


def test_ema_series_requires_warmup() -> None:
    assert ema_series([100.0] * 62, 21) is None
    assert ema_series([100.0] * 63, 21) is not None
