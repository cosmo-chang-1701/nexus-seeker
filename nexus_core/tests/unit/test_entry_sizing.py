"""個股進場股數純規則測試。"""

from __future__ import annotations

import dataclasses
import itertools
import math
from typing import Any, Optional

import pytest

from market_analysis.push_engine import position_tiers
from market_analysis.push_engine.entry_sizing import (
    DAILY_STOP_ATR_MULTIPLE,
    DAILY_STOP_FLOOR_RATIO,
    SizedEntry,
    SizingLimits,
    compute_daily_stop,
    resolve_sizing_limits,
    size_entry,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)

NAN = float("nan")
INF = float("inf")
AGG = REGIME_PROFILE_AGGRESSIVE
CON = REGIME_PROFILE_CONSERVATIVE
OTHER = dataclasses.replace(CON, name="OTHER")  # type: ignore[arg-type]


def _limits(profile: Any = CON, **kw: Any) -> Optional[SizingLimits]:
    args: dict[str, Any] = {
        "hy_oas_tier": "NORMAL",
        "spx_buffer_pct": 2.0,
        "is_quad_witching": False,
    }
    args.update(kw)
    return resolve_sizing_limits(profile, **args)


@pytest.mark.parametrize(
    "profile,kw,batch,risk,single",
    [
        (AGG, {}, 8.0, 1.0, 25.0),
        (AGG, {"aggressive_formal": True}, 8.0, 1.0, 33.0),
        (AGG, {"is_quad_witching": True}, 4.0, 0.5, 25.0),
        (AGG, {"is_quad_witching": True, "aggressive_formal": True}, 4.0, 0.5, 33.0),
        (CON, {}, 4.0, 0.5, 15.0),
        (CON, {"aggressive_formal": True}, 4.0, 0.5, 15.0),
        (OTHER, {}, 4.0, 0.5, 15.0),
        (CON, {"is_quad_witching": True}, 2.5, 0.25, 15.0),
        (AGG, {"hy_oas_tier": "CAUTION"}, 4.0, 0.5, 6.0),
        (AGG, {"hy_oas_tier": "REDUCE", "aggressive_formal": True}, 4.0, 0.5, 6.0),
        (CON, {"hy_oas_tier": None}, 4.0, 0.5, 6.0),
        (AGG, {"hy_oas_tier": "CAUTION", "is_quad_witching": True}, 2.5, 0.25, 6.0),
        (AGG, {"spx_buffer_pct": 0.49}, 4.0, 0.5, 25.0),
        (AGG, {"spx_buffer_pct": 0.50}, 8.0, 1.0, 25.0),
    ],
)
def test_limits_table(
    profile: Any, kw: dict[str, Any], batch: float, risk: float, single: float
) -> None:
    got = _limits(profile, **kw)
    assert got is not None
    assert (got.batch_cap_pct, got.max_risk_pct, got.single_name_cap_pct) == (
        batch,
        risk,
        single,
    )
    assert got.halved is bool(got.halve_reasons)


@pytest.mark.parametrize(
    "kw",
    [
        {"hy_oas_tier": "SYSTEMIC"},
        {"spx_buffer_pct": None},
        {"spx_buffer_pct": NAN},
        {"spx_buffer_pct": INF},
    ],
)
def test_no_limits(kw: dict[str, Any]) -> None:
    assert _limits(**kw) is None


def test_halve_reasons() -> None:
    got = _limits(is_quad_witching=True, spx_buffer_pct=0.49)
    assert got is not None
    assert got.halve_reasons == ("四巫日", "SPX 緩衝 +0.49% < +0.50%")


@pytest.mark.parametrize(
    "channel_stop,atr,low,expected",
    [
        (94.0, 2.0, 90.0, 97.0),
        (90.0, 8.0, 88.0, 91.5),
        (97.0, 0.5, 90.0, 98.0),
        (98.5, 0.5, 90.0, 98.5),
        (90.0, 2.0, 100.0, None),
        (90.0, 0.01, 90.0, None),
    ],
)
def test_daily_stop(
    channel_stop: float, atr: float, low: float, expected: Optional[float]
) -> None:
    assert (
        compute_daily_stop(100.0, atr, low, channel_stop, min_width_pct=2.0) == expected
    )


@pytest.mark.parametrize("field", ["entry", "atr_1d", "low", "channel_stop", "width"])
@pytest.mark.parametrize("bad", [None, NAN, INF, 0.0, -1.0])
def test_daily_stop_invalid(field: str, bad: Any) -> None:
    args: dict[str, Any] = {
        "entry": 100.0,
        "atr_1d": 2.0,
        "low": 90.0,
        "channel_stop": 94.0,
        "width": 2.0,
    }
    args[field] = bad
    assert (
        compute_daily_stop(
            args["entry"],
            args["atr_1d"],
            args["low"],
            args["channel_stop"],
            min_width_pct=args["width"],
        )
        is None
    )


def test_daily_stop_rounds_up_to_cent_below_entry() -> None:
    assert compute_daily_stop(100.0, 2.0, 90.0, 98.004, min_width_pct=2.0) == 98.01
    # 進位後不低於進場價
    assert compute_daily_stop(100.0, 2.0, 90.0, 99.995, min_width_pct=2.0) is None
    assert compute_daily_stop(100.0, 2.0, 90.0, 100.0, min_width_pct=2.0) is None


def test_constants_pinned_to_tier2() -> None:
    assert DAILY_STOP_ATR_MULTIPLE == position_tiers.TIER2_STOP_ATR_MULTIPLE
    assert DAILY_STOP_FLOOR_RATIO == position_tiers.TIER2_STOP_FLOOR_RATIO


def _size(limits: Optional[SizingLimits] = None, **kw: Any) -> SizedEntry:
    args: dict[str, Any] = {
        "legacy_shares": 30,
        "entry": 100.0,
        "stop": 98.0,
        "nav": 100_000.0,
        "held_qty": 0.0,
        "limits": limits if limits is not None else _limits(),
    }
    args.update(kw)
    return size_entry(**args)


def test_size_legacy_and_batch() -> None:
    got = _size()
    assert (got.shares, got.bottleneck) == (30, "legacy")
    assert got.candidates == {
        "legacy": 30,
        "risk": 250,
        "batch": 40,
        "single_name": 150,
    }
    assert got.reasons == ()
    for text in ("30", "250", "40", "150", "原通道股數"):
        assert text in got.note
    got = _size(nav=50_000.0)
    assert (got.shares, got.bottleneck) == (20, "batch")


def test_size_halved_note() -> None:
    got = _size(_limits(is_quad_witching=True))
    assert got.shares == 25
    assert "半額：四巫日" in got.note


def test_size_single_name_and_cap_reached() -> None:
    limits = _limits(hy_oas_tier="CAUTION")
    got = _size(limits, held_qty=30, legacy_shares=40)
    assert (got.shares, got.bottleneck) == (30, "single_name")
    for held in (60, -60, 90):
        got = _size(limits, held_qty=held, legacy_shares=40)
        assert got.shares == 0
        assert got.reasons


def test_size_float_floor() -> None:
    got = _size(legacy_shares=100, nav=99_999.99999999975)
    assert got.candidates["batch"] == 40


@pytest.mark.parametrize(
    "kw",
    [
        {"legacy_shares": None},
        {"legacy_shares": -1},
        {"entry": None},
        {"entry": NAN},
        {"stop": None},
        {"stop": 100.0},
        {"nav": INF},
        {"nav": 0.0},
        {"held_qty": None},
        {"held_qty": NAN},
    ],
)
def test_size_unknown_inputs(kw: dict[str, Any]) -> None:
    got = _size(**kw)
    assert got.shares == 0
    assert got.reasons
    assert "無法計算股數" in got.note


def test_size_without_limits() -> None:
    got = size_entry(
        legacy_shares=30,
        entry=100.0,
        stop=98.0,
        nav=100_000.0,
        held_qty=0.0,
        limits=None,
    )
    assert got.shares == 0
    assert got.reasons


def test_size_never_exceeds_legacy() -> None:
    for legacy, entry, width, nav, held, profile, tier in itertools.product(
        (0, 1, 30, 1000),
        (3.0, 100.0, 777.7),
        (0.001, 0.02, 0.5),
        (1_000.0, 50_000.0, 5_000_000.0),
        (0.0, 10.0, -10.0),
        (AGG, CON),
        ("NORMAL", "REDUCE"),
    ):
        got = _size(
            _limits(profile, hy_oas_tier=tier),
            legacy_shares=legacy,
            entry=entry,
            stop=entry * (1 - width),
            nav=nav,
            held_qty=held,
        )
        assert 0 <= got.shares <= legacy
        assert math.isfinite(got.shares)
        assert got.shares >= 1 or got.reasons
