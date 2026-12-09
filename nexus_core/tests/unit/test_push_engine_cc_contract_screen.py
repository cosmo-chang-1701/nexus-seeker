"""CC 開倉合約篩選。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest

from market_analysis.push_engine.cc_contract_screen import (
    CcCandidate,
    CcContractPick,
    cc_open_iv_floor_pct,
    select_cc_contract,
)

TODAY = date(2026, 12, 4)
BASE = CcCandidate(
    expiry=TODAY + timedelta(days=25),
    strike=110.0,
    opt_type="CALL",
    delta=0.22,
    iv_pct=55.0,
    bid=1.0,
    ask=1.1,
)


def _pick(*candidates: CcCandidate, **overrides: Any) -> CcContractPick:
    kwargs: dict[str, Any] = {
        "today": TODAY,
        "spot": 100.0,
        "call_wall": 110.0,
        "unlock_full_cc": True,
        "shares": 100.0,
    }
    kwargs.update(overrides)
    return select_cc_contract(candidates or (BASE,), **kwargs)


def test_accepts_and_reports_reason() -> None:
    pick = _pick(shares=250.0)
    assert pick.contract == BASE and pick.contracts == 2
    assert pick.reasons == (
        "選定 2026-12-29 $110.00C：DTE 25、Delta 0.22、IV 55.0%、距 CallWall $110.00 差 $0.00",
    )


@pytest.mark.parametrize(
    "overrides,text",
    [
        ({"unlock_full_cc": False}, "未解鎖完整 CC"),
        ({"shares": 99.0}, "持股 99 股不足 100 股"),
        ({"shares": float("nan")}, "持股數量缺值"),
        ({"shares": None}, "持股數量缺值"),
        ({"shares": True}, "持股數量缺值"),
        ({"spot": None}, "現價缺失或無效"),
        ({"spot": float("inf")}, "現價缺失或無效"),
        ({"call_wall": 0.0}, "CallWall 缺失或無效"),
        ({"call_wall": float("nan")}, "CallWall 缺失或無效"),
    ],
)
def test_rejects_inputs(overrides: dict[str, Any], text: str) -> None:
    pick = _pick(**overrides)
    assert pick.contract is None and pick.contracts == 0
    assert text in pick.reasons[0]


@pytest.mark.parametrize(
    "changes,accepted",
    [
        ({"delta": 0.199}, False),
        ({"delta": 0.20}, True),
        ({"delta": 0.25}, True),
        ({"delta": 0.251}, False),
        ({"delta": None}, False),
        ({"iv_pct": 44.9}, False),
        ({"iv_pct": 45.0}, True),
        ({"iv_pct": 85.0}, True),
        ({"iv_pct": 85.1}, False),
        ({"iv_pct": float("nan")}, False),
        ({"opt_type": "PUT"}, False),
        ({"opt_type": "call"}, True),
        ({"bid": 0.0}, False),
        ({"bid": None}, False),
        ({"ask": 0.9}, False),
        ({"ask": float("inf")}, False),
        ({"strike": float("nan")}, False),
    ],
)
def test_candidate_boundaries(changes: dict[str, Any], accepted: bool) -> None:
    pick = _pick(replace(BASE, **changes))
    assert (pick.contract is not None) is accepted
    if not accepted:
        assert "無合約同時符合" in pick.reasons[0]


def test_picks_closest_to_call_wall_then_dte_then_higher_strike() -> None:
    day30 = TODAY + timedelta(days=30)
    far = replace(BASE, strike=120.0, expiry=day30)
    near = replace(BASE, strike=111.0, expiry=day30)
    assert _pick(far, near).contract == near

    low = replace(BASE, strike=109.0, expiry=day30)
    assert _pick(low, near).contract == near

    shorter = replace(low, expiry=TODAY + timedelta(days=26))
    assert _pick(near, shorter).contract == shorter


@pytest.mark.parametrize(
    "days,accepted", [(24, False), (25, True), (35, True), (36, False)]
)
def test_cc_open_dte_25_35_boundaries(days: int, accepted: bool) -> None:
    pick = _pick(replace(BASE, expiry=TODAY + timedelta(days=days)))
    assert (pick.contract is not None) is accepted


@pytest.mark.parametrize(
    "vix,iv,accepted",
    [
        (19.9, 36.0, True),
        (19.9, 35.0, True),
        (19.9, 34.9, False),
        (20.0, 36.0, False),
        (20.0, 45.0, True),
        (20.0, 46.0, True),
        (None, 36.0, False),
        (None, 45.0, True),
        (float("nan"), 36.0, False),
        (float("inf"), 36.0, False),
        (True, 36.0, False),
        (0.0, 36.0, False),
        (-1.0, 36.0, False),
        (19.9, 85.1, False),
        (19.9, 85.0, True),
    ],
)
def test_cc_open_vix_floor_screen(vix: Any, iv: float, accepted: bool) -> None:
    pick = _pick(replace(BASE, iv_pct=iv), vix=vix)
    assert (pick.contract is not None) is accepted


@pytest.mark.parametrize(
    "vix,floor",
    [
        (19.9, 35.0),
        (20.0, 45.0),
        (35.0, 45.0),
        (None, 45.0),
        (float("nan"), 45.0),
        (float("inf"), 45.0),
        (True, 45.0),
        (0.0, 45.0),
        (-1.0, 45.0),
        ("19", 45.0),
    ],
)
def test_cc_open_vix_floor_pct_function(vix: Any, floor: float) -> None:
    assert cc_open_iv_floor_pct(vix) == floor


def test_cc_open_vix_floor_no_match_text() -> None:
    low = _pick(replace(BASE, iv_pct=30.0), vix=19.9).reasons[0]
    assert "DTE 25–35" in low and "IV 35%–85%" in low
    assert "VIX 19.90 < 20.0，IV 下限 35%" in low
    high = _pick(replace(BASE, iv_pct=30.0), vix=25.0).reasons[0]
    assert "IV 45%–85%" in high and "VIX 25.00 ≥ 20.0，IV 下限 45%" in high
    missing = _pick(replace(BASE, iv_pct=30.0)).reasons[0]
    assert "DTE 25–35" in missing and "IV 45%–85%" in missing
    assert "VIX 缺值或無效，採嚴格 IV 下限 45%" in missing
