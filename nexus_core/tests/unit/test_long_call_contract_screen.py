"""Long Call 選約篩選。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest

from market_analysis.push_engine import long_call_contract_screen as lcs
from market_analysis.push_engine.long_call_contract_screen import (
    LongCallCandidate,
    LongCallScreenResult,
    screen_long_call_candidates,
)

TODAY = date(2026, 12, 18)
BASE = LongCallCandidate(
    expiry=TODAY + timedelta(days=90),
    strike=100.0,
    opt_type="CALL",
    delta=0.55,
    bid=4.9,
    ask=5.0,
)


def _c(**kw: Any) -> LongCallCandidate:
    return replace(BASE, **kw)


def _dte(days: int) -> LongCallCandidate:
    return _c(expiry=TODAY + timedelta(days=days))


def _run(
    *cands: LongCallCandidate, cap: Any = 1000.0, **kw: Any
) -> LongCallScreenResult:
    kw.setdefault("dte5_call_wall", 120.0)
    kw.setdefault("has_overhead_neg_gamma_swamp", False)
    return screen_long_call_candidates(cands or (BASE,), TODAY, cap, **kw)


def test_accepts_base_with_contracts() -> None:
    r = _run(cap=1200.0)
    assert r.best is not None
    assert r.best.contracts == 2 and r.best.premium_total_usd == 1000.0
    assert r.best.dte == 90 and not r.best.deep_otm_exception
    assert r.rejected_reasons == ()


@pytest.mark.parametrize(
    "days,ok",
    [(44, False), (45, False), (59, False), (60, True), (120, True), (121, False)],
)
def test_dte_boundaries(days: int, ok: bool) -> None:
    assert (_run(_dte(days)).best is not None) is ok


def test_dte_below_hard_min_reason() -> None:
    r = _run(_dte(44))
    assert "一律淘汰" in r.rejected_reasons[0]


def test_dte_45_reason_not_recommended() -> None:
    assert "不推薦新倉" in _run(_dte(45)).rejected_reasons[0]


def test_dte_121_reason() -> None:
    assert "> 120" in _run(_dte(121)).rejected_reasons[0]


@pytest.mark.parametrize(
    "delta,ok",
    [(0.449, False), (0.45, True), (0.65, True), (0.651, False), (0.35, False)],
)
def test_delta_boundaries(delta: float, ok: bool) -> None:
    assert (_run(_c(delta=delta)).best is not None) is ok


def test_delta_030_boundary_not_deep_but_not_recommended() -> None:
    r = _run(_c(delta=0.30), allow_deep_otm_exception=True, nav=1_000_000.0)
    assert r.best is None and "不推薦" in r.rejected_reasons[0]


@pytest.mark.parametrize("opt", ["PUT", "P", "put"])
def test_put_excluded(opt: str) -> None:
    r = _run(_c(opt_type=opt))
    assert r.best is None and "非 Call" in r.rejected_reasons[0]


@pytest.mark.parametrize("delta", [-0.5, 0.0])
def test_non_positive_delta_invalid(delta: float) -> None:
    r = _run(_c(delta=delta), allow_deep_otm_exception=True, nav=1e9)
    assert r.best is None and "無效" in r.rejected_reasons[0]


def test_cap_exact_equal_premium_floating_point() -> None:
    r = _run(_c(ask=1.1, bid=1.0), cap=110.0)
    assert r.best is not None and r.best.contracts == 1
    assert r.best.premium_total_usd == pytest.approx(110.0)
    r3 = _run(_c(ask=1.1, bid=1.0), cap=330.0)
    assert r3.best is not None and r3.best.contracts == 3


@pytest.mark.parametrize("opt", ["call", "C", "Call", "c"])
def test_call_aliases_accepted(opt: str) -> None:
    assert _run(_c(opt_type=opt)).best is not None


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True])
def test_bad_delta_excluded(bad: Any) -> None:
    assert _run(_c(delta=bad)).best is None


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, 0.0, -1.0])
def test_bad_bid_excluded(bad: Any) -> None:
    assert _run(_c(bid=bad)).best is None


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, 0.0, -1.0])
def test_bad_ask_excluded(bad: Any) -> None:
    assert _run(_c(ask=bad)).best is None


def test_ask_below_bid_excluded() -> None:
    assert _run(_c(bid=5.1, ask=5.0)).best is None


def test_cap_too_small_zero_contracts() -> None:
    r = _run(cap=499.0)
    assert r.best is None
    assert r.rejected_reasons == (
        "2027-03-18 $100.00：單口權利金 $500.00 超過單筆上限 $499.00",
    )


@pytest.mark.parametrize("cap", [None, float("nan"), 0.0, -5.0, True, float("inf")])
def test_bad_cap_rejects_all(cap: Any) -> None:
    r = _run(cap=cap)
    assert r.best is None and r.ranked == () and "fail-closed" in r.rejected_reasons[0]


def test_ranking_by_delta_then_dte_then_ask() -> None:
    a = _c(delta=0.60, strike=95.0)
    b = _c(delta=0.55, expiry=TODAY + timedelta(days=70), strike=96.0)
    c = _c(delta=0.55, strike=97.0, ask=5.5, bid=5.4)
    d = _c(delta=0.55, strike=98.0)
    r = _run(a, b, c, d)
    assert [p.candidate.strike for p in r.ranked] == [98.0, 97.0, 96.0, 95.0]
    assert r.best is not None and r.best.candidate.strike == 98.0


def test_ranking_stable_for_ties() -> None:
    x, y = _c(strike=90.0), _c(strike=91.0)
    assert [p.candidate.strike for p in _run(x, y).ranked] == [90.0, 91.0]


# --- 深價外破例 ---
DEEP = _c(delta=0.29, bid=0.9, ask=1.0)


def test_deep_otm_rejected_by_default() -> None:
    r = _run(DEEP, nav=1_000_000.0)
    assert r.best is None and "深價外" in r.rejected_reasons[0]


def test_deep_otm_exception_accepted_within_nav_cap() -> None:
    r = _run(DEEP, cap=1000.0, nav=40_000.0, allow_deep_otm_exception=True)
    assert r.best is not None and r.best.deep_otm_exception
    assert r.best.contracts == 1 and "深價外破例" in r.best.reason


def test_deep_otm_contracts_limited_by_nav_cap() -> None:
    r = _run(DEEP, cap=1000.0, nav=100_000.0, allow_deep_otm_exception=True)
    assert r.best is not None and r.best.contracts == 2


def test_deep_otm_just_over_nav_cap_rejected() -> None:
    r = _run(DEEP, nav=39_999.0, allow_deep_otm_exception=True)
    assert r.best is None and "破例不成立" in r.rejected_reasons[0]


@pytest.mark.parametrize("nav", [None, float("nan"), float("inf"), 0.0, -1.0, True])
def test_deep_otm_bad_nav_rejected(nav: Any) -> None:
    r = _run(DEEP, nav=nav, allow_deep_otm_exception=True)
    assert r.best is None and "NAV 缺值或無效" in r.rejected_reasons[0]


def test_deep_otm_exception_flag_required() -> None:
    assert _run(DEEP, nav=1e9, allow_deep_otm_exception=False).best is None
    # 非布林的真值不得開啟破例
    assert _run(DEEP, nav=1e9, allow_deep_otm_exception=1).best is None


def test_premium_total_rounded_to_cents() -> None:
    # 1.1 × 100 × 3 在二進位浮點下會產生尾數
    r = _run(_c(bid=1.0, ask=1.1), cap=400.0)
    assert r.best is not None and r.best.contracts == 3
    assert r.best.premium_total_usd == 330.0


def test_deep_otm_still_bound_by_cap() -> None:
    r = _run(DEEP, cap=50.0, nav=1e9, allow_deep_otm_exception=True)
    assert r.best is None and "超過單筆上限" in r.rejected_reasons[0]


def test_deep_otm_ranked_after_normal(monkeypatch: pytest.MonkeyPatch) -> None:
    # 將目標 delta 移到深價外附近，使旗標（而非 delta 距離）成為決定排序的唯一因素
    monkeypatch.setattr(lcs, "LONG_CALL_DELTA_TARGET", 0.29)
    r = _run(DEEP, _c(delta=0.65, strike=80.0), nav=1e9, allow_deep_otm_exception=True)
    assert [p.deep_otm_exception for p in r.ranked] == [False, True]


# --- DTE 代碼與履約價上限 ---
def test_blocked_dte_under_45_code() -> None:
    r = _run(_dte(44))
    assert r.blocked_codes == ("BLOCKED_DTE_UNDER_45",)
    assert "BLOCKED_DTE_UNDER_45" in r.rejected_reasons[0]
    assert _run(_dte(45)).blocked_codes == ()
    mixed = _run(_dte(44), BASE)
    assert mixed.best is not None and mixed.blocked_codes == ("BLOCKED_DTE_UNDER_45",)


@pytest.mark.parametrize("wall,ok", [(100.0, True), (99.99, False), (101.0, True)])
def test_strike_against_dte5_call_wall(wall: float, ok: bool) -> None:
    r = _run(dte5_call_wall=wall)
    assert (r.best is not None) is ok
    if not ok:
        assert "履約價高於DTE≥5 CallWall" in r.rejected_reasons[0]


@pytest.mark.parametrize("swamp,ok", [(99.0, False), (100.0, True), (130.0, True)])
def test_strike_against_neg_gamma_swamp(swamp: float, ok: bool) -> None:
    r = _run(has_overhead_neg_gamma_swamp=True, neg_gamma_swamp_strike=swamp)
    assert (r.best is not None) is ok
    if not ok:
        assert "負 Gamma 泥淖" in r.rejected_reasons[0]


def test_swamp_does_not_relax_call_wall() -> None:
    r = _run(
        dte5_call_wall=99.0,
        has_overhead_neg_gamma_swamp=True,
        neg_gamma_swamp_strike=130.0,
    )
    assert r.best is None


@pytest.mark.parametrize(
    "kw",
    [
        {"dte5_call_wall": None},
        {"dte5_call_wall": float("nan")},
        {"dte5_call_wall": 0.0},
        {"dte5_call_wall": True},
        {"has_overhead_neg_gamma_swamp": None},
        {"has_overhead_neg_gamma_swamp": True},
        {"has_overhead_neg_gamma_swamp": True, "neg_gamma_swamp_strike": 0.0},
        {"neg_gamma_swamp_strike": 99.0},
    ],
)
def test_wall_inputs_fail_closed(kw: dict[str, Any]) -> None:
    r = _run(**kw)
    assert r.best is None and "fail-closed" in r.rejected_reasons[0]


def test_wall_inputs_default_to_unknown() -> None:
    assert screen_long_call_candidates((BASE,), TODAY, 1000.0).best is None
