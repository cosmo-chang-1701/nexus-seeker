"""進場幾何葉節點：SPCX 驗收、邊界、fail-closed 與路由。"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Optional

import pytest

from market_analysis.push_engine import entry_geometry as eg
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

SPCX_PROFILE: dict[float, float] = {146.0: 2.0e7, 144.0: -1.0e7}
BAD: tuple[Optional[float], ...] = (None, math.nan, math.inf, -math.inf)


def _hard_cap(strike: float, expiry: str = "2026-12-31") -> StoCapRecord:
    rec = create_intraday_sto_cap("T", expiry, strike, 14, 1000, 100, "2026-12-15")
    rec = review_sto_cap_post_market(rec, post_market_is_sto=True)
    rec = verify_sto_cap_next_day_oi(rec, next_day_oi=2000)
    assert rec.is_hard_cap
    return rec


def _preview(channel: eg.StopChannel = "CH4", **kw: Any) -> eg.ChannelPreview:
    args: dict[str, Any] = {
        "spot": 100.0,
        "atr_15m": 1.0,
        "invalidation_line": 99.0,
        "call_wall": 110.0,
        "sto_records": (),
    }
    args.update(kw)
    return eg.preview_channel(channel, **args)


def test_spcx_acceptance() -> None:
    assert eg.near_support_invalidation(SPCX_PROFILE, 149.02, 0.96) is None
    p = eg.preview_channel(
        "CH4",
        spot=149.02,
        atr_15m=0.96,
        invalidation_line=None,
        call_wall=150.0,
        sto_records=(),
    )
    assert p.stop is not None and p.first_wall is not None
    assert p.stop.stop_price == 145.29
    assert round(p.stop.width_pct, 2) == 2.50
    assert p.stop.basis == "MIN_PCT"
    assert p.first_wall.rr is not None
    assert round(p.first_wall.rr, 2) == 0.26
    assert round(p.first_wall.room_pct, 2) == 0.66
    assert p.passed_geometry is False
    assert "通道 4 首牆 R/R 0.26x < 1.00x" in p.reasons
    assert "上方空間 0.66% < 2.0%" in p.reasons


@pytest.mark.parametrize(
    ("channel", "line", "width"),
    [("CH1", 92.0, 8.0), ("CH4", 91.5, 8.5)],
)
def test_width_exactly_at_cap_passes(
    channel: eg.StopChannel, line: float, width: float
) -> None:
    g = eg.channel_stop_geometry(
        channel, spot=100.0, atr_15m=1.0, invalidation_line=line
    )
    assert g is not None
    assert g.width_pct == pytest.approx(width)
    assert g.too_wide is False
    assert g.basis == "SUPPORT"


@pytest.mark.parametrize(("channel", "line"), [("CH1", 90.88), ("CH4", 90.88)])
def test_too_wide_keeps_numbers(channel: eg.StopChannel, line: float) -> None:
    p = _preview(channel, invalidation_line=line, call_wall=130.0)
    assert p.stop is not None and p.first_wall is not None
    assert p.stop.too_wide is True
    assert p.stop.stop_price == pytest.approx(90.88)
    assert p.stop.width_pct == pytest.approx(9.12)
    assert p.first_wall.rr == pytest.approx(30.0 / 9.12)
    assert p.passed_geometry is False
    cap = "8.0" if channel == "CH1" else "8.5"
    assert p.reasons == (f"停損寬度 9.12% > {cap}%",)


def test_room_exactly_at_minimum() -> None:
    # 停損用 2.5% 下限時 R/R 會低於 1.00，只檢查空間原因不出現
    at = _preview(call_wall=102.0)
    assert not any(r.startswith("上方空間") for r in at.reasons)
    below = _preview(call_wall=101.99)
    assert "上方空間 1.99% < 2.0%" in below.reasons
    ch1 = _preview("CH1", call_wall=101.5)
    assert not any(r.startswith("上方空間") for r in ch1.reasons)


def test_rr_exactly_one_passes() -> None:
    p = _preview(call_wall=102.5)
    assert p.first_wall is not None and p.first_wall.rr == pytest.approx(1.0)
    assert p.passed_geometry is True
    assert p.reasons == ()
    below = _preview(call_wall=102.49)
    assert below.passed_geometry is False
    assert len(below.reasons) == 1 and "R/R" in below.reasons[0]


def test_wall_below_spot_has_no_rr() -> None:
    p = _preview(call_wall=99.0)
    assert p.first_wall is not None and p.first_wall.rr is None
    assert p.passed_geometry is False
    assert "通道 4 首牆 R/R 無法計算（fail-closed）" in p.reasons


def test_ex_weekly_only_above_spot() -> None:
    assert _preview(ex_weekly_call_wall=99.0).ex_weekly is None
    assert _preview(ex_weekly_call_wall=100.0).ex_weekly is None
    assert _preview(ex_weekly_call_wall=math.nan).ex_weekly is None
    hit = _preview(ex_weekly_call_wall=120.0).ex_weekly
    assert hit is not None and hit.wall == 120.0
    assert hit.rr == pytest.approx(8.0)


@pytest.mark.parametrize("bad", [*BAD, 0.0, -1.0])
def test_bad_inputs_fail_closed(bad: Optional[float]) -> None:
    for key in ("spot", "atr_15m", "call_wall"):
        for channel in ("CH1", "CH4"):
            p = _preview(channel, **{key: bad})
            assert p.passed_geometry is False, (key, channel)
            assert p.reasons
    assert (
        eg.channel_stop_geometry("CH4", spot=bad, atr_15m=1.0, invalidation_line=None)
        is None
    )
    assert (
        eg.channel_stop_geometry("CH4", spot=100.0, atr_15m=bad, invalidation_line=None)
        is None
    )
    assert eg.first_wall_rr(bad, 1.0, 110.0) is None
    assert eg.first_wall_rr(100.0, bad, 110.0) is None
    assert eg.first_wall_rr(100.0, 1.0, bad) is None
    assert eg.room_pct(bad, 110.0) is None
    assert eg.room_pct(100.0, bad) is None
    assert eg.effective_ceiling(bad, (), 100.0) is None
    assert eg.effective_ceiling(110.0, (), bad) is None
    assert eg.near_support_invalidation({99.0: 1.0}, bad, 1.0) is None
    assert eg.near_support_invalidation({99.0: 1.0}, 100.0, bad) is None


@pytest.mark.parametrize("bad", BAD)
def test_bad_invalidation_line(bad: Optional[float]) -> None:
    ch1 = _preview("CH1", invalidation_line=bad)
    assert ch1.stop is None and ch1.passed_geometry is False
    assert "結構失效線缺失（Tier 1 fail-closed）" in ch1.reasons
    ch4 = _preview("CH4", invalidation_line=bad)
    assert ch4.stop is not None and ch4.stop.basis == "MIN_PCT"


def test_missing_atr_reason_and_ceiling_still_computed() -> None:
    p = _preview(atr_15m=None)
    assert p.stop is None
    assert p.ceiling == 110.0
    assert p.first_wall is not None and p.first_wall.rr is None
    assert "ATR15 缺失（fail-closed）" in p.reasons


def test_near_support_skips_non_finite() -> None:
    profile = {math.nan: 1.0, 99.5: math.inf, 99.2: math.nan, 99.0: 1.0}
    assert eg.near_support_invalidation(profile, 100.0, 1.0) == 98.5


def test_effective_ceiling_sto_cap_and_as_of() -> None:
    cap = _hard_cap(105.0, "2026-12-15")
    assert eg.effective_ceiling(110.0, (cap,), 100.0) == 105.0
    assert eg.effective_ceiling(103.0, (cap,), 100.0) == 103.0
    assert eg.effective_ceiling(110.0, (cap,), 100.0, as_of=date(2026, 12, 15)) == 105.0
    assert eg.effective_ceiling(110.0, (cap,), 100.0, as_of=date(2026, 12, 16)) == 110.0


def _ch1_line(**kw: Any) -> Optional[float]:
    args: dict[str, Any] = {
        "profile": {95.0: -1.0},
        "spot": 100.0,
        "atr_15m": 1.0,
        "put_wall": 95.0,
        "atr_1d": 4.0,
    }
    args.update(kw)
    profile = args.pop("profile")
    return eg.ch1_structure_invalidation(profile, **args)


def test_ch1_invalidation_near_support_wins() -> None:
    assert _ch1_line(profile={99.0: 1.0, 95.0: -1.0}) == 98.5


def test_ch1_invalidation_far_putwall_fallback() -> None:
    assert _ch1_line() == 94.0
    # 近端支撐存在但 ATR15 缺失：近端線無法計算，改用 PutWall 備援
    assert _ch1_line(profile={99.0: 1.0, 95.0: -1.0}, atr_15m=None) == 94.0


@pytest.mark.parametrize("strike", [98.0, 97.5, 97.0])
def test_ch1_invalidation_gap_between_2_and_3_pct(strike: float) -> None:
    assert _ch1_line(profile={strike: -1.0}, put_wall=strike) is None


@pytest.mark.parametrize(
    "override",
    [
        {"profile": {95.0: 1.0}},
        {"profile": {95.0: 0.0}},
        {"profile": {95.0: math.nan}},
        {"profile": {95.0: -math.inf}},
        {"profile": {}},
        {"put_wall": 100.0},
        {"put_wall": 105.0, "profile": {105.0: -1.0}},
        {"put_wall": 0.0, "profile": {0.0: -1.0}},
        *({"put_wall": v} for v in BAD),
        *({"atr_1d": v} for v in (*BAD, 0.0, -1.0)),
        *({"spot": v} for v in (*BAD, 0.0)),
    ],
)
def test_ch1_invalidation_fail_closed(override: dict[str, Any]) -> None:
    assert _ch1_line(**override) is None


def test_stage1_momentum() -> None:
    base: dict[str, Optional[float]] = {"w": 1.0, "d3": 1.0, "d": 1.0, "m65": 1.0}
    assert eg.ch1_stage1_momentum_ok(**base) is True
    for key in base:
        for bad in (*BAD, 0.0, -1.0):
            assert eg.ch1_stage1_momentum_ok(**{**base, key: bad}) is False


@pytest.mark.parametrize(
    ("d", "m65", "m15", "spot", "vwap", "a", "b"),
    [
        (1.0, 1.0, 1.0, 101.0, 100.0, True, True),
        (1.0, -1.0, 1.0, 101.0, 100.0, True, False),
        (-1.0, 1.0, 1.0, 101.0, 100.0, False, True),
        (1.0, 1.0, -1.0, 101.0, 100.0, False, False),
        (1.0, 1.0, 1.0, 100.0, 100.0, True, True),
        (1.0, 1.0, 1.0, 99.99, 100.0, False, False),
        (None, 1.0, 1.0, 101.0, 100.0, False, True),
        (1.0, math.nan, 1.0, 101.0, 100.0, True, False),
        (1.0, 1.0, None, 101.0, 100.0, False, False),
        (1.0, 1.0, 1.0, None, 100.0, False, False),
        (1.0, 1.0, 1.0, 101.0, None, False, False),
        (1.0, 1.0, 1.0, 101.0, 0.0, False, False),
        (1.0, 1.0, 1.0, 101.0, math.nan, False, False),
    ],
)
def test_ch4_momentum_truth_table(
    d: Optional[float],
    m65: Optional[float],
    m15: Optional[float],
    spot: Optional[float],
    vwap: Optional[float],
    a: bool,
    b: bool,
) -> None:
    paths = eg.ch4_momentum_paths(d=d, m65=m65, m15=m15, spot=spot, session_vwap=vwap)
    assert (paths.path_a, paths.path_b) == (a, b)
    assert bool(paths.reasons) is not (a and b)


def test_path_b_ignores_negative_w_and_d3() -> None:
    assert not eg.ch1_stage1_momentum_ok(w=-5.0, d3=-3.0, d=-1.0, m65=1.0)
    paths = eg.ch4_momentum_paths(
        d=-1.0, m65=1.0, m15=1.0, spot=101.0, session_vwap=100.0
    )
    assert paths.path_b is True


def _route(**kw: Any) -> Optional[eg.StopChannel]:
    args: dict[str, Any] = {
        "regime": "A",
        "allow_channel1": True,
        "allow_channel4": True,
        "spot": 100.0,
        "gamma_flip": 95.0,
        "ch1_momentum_ok": True,
        "ch1_preview": _preview("CH1"),
    }
    args.update(kw)
    return eg.select_route(**args)


def test_select_route() -> None:
    assert _preview("CH1").passed_geometry
    assert _route() == "CH1"
    assert _route(regime="B_SHALLOW") == "CH4"
    assert _route(allow_channel1=False) == "CH4"
    assert _route(ch1_momentum_ok=False) == "CH4"
    assert _route(ch1_preview=None) == "CH4"
    assert _route(ch1_preview=_preview("CH1", call_wall=101.0)) == "CH4"
    assert _route(ch1_preview=_preview("CH4")) == "CH4"
    assert _route(regime="B_SHALLOW", allow_channel4=False) is None
    assert _route(spot=95.0) is None
    assert _route(spot=94.0) is None
    for bad in (*BAD, 0.0):
        assert _route(spot=bad) is None
        assert _route(gamma_flip=bad) is None


@pytest.mark.parametrize(
    ("flip", "d", "hit"),
    [
        (101.0, 25.0, True),
        (101.49, 20.01, True),
        (101.5, 25.0, False),
        (100.0, 25.0, False),
        (99.0, 25.0, False),
        (101.0, 20.0, False),
        (101.0, None, False),
        (101.0, math.nan, False),
        (101.0, math.inf, False),
        (None, 25.0, False),
        (math.nan, 25.0, False),
    ],
)
def test_pre_flip_watch(flip: Optional[float], d: Optional[float], hit: bool) -> None:
    res = eg.pre_flip_watch(spot=100.0, effective_gamma_flip=flip, d_momentum=d)
    assert (res is not None) is hit


@pytest.mark.parametrize("spot", BAD)
def test_pre_flip_watch_bad_spot(spot: Optional[float]) -> None:
    assert (
        eg.pre_flip_watch(spot=spot, effective_gamma_flip=101.0, d_momentum=25.0)
        is None
    )


@pytest.mark.parametrize(
    ("d", "d_color", "d_prev", "green_dot", "expected"),
    [
        (1.0, None, None, False, True),
        (-5.0, "Golden", None, False, True),
        (-5.0, None, -8.0, False, True),
        (-5.0, None, math.nan, False, False),
        (-5.0, None, -2.0, False, False),
        (-5.0, None, None, True, False),
        (math.nan, "Golden", -8.0, True, False),
        (None, "Golden", -8.0, True, False),
        (math.inf, None, None, True, False),
        (0.0, "Golden", -8.0, True, False),
        (2.0, None, None, True, True),
    ],
)
def test_ch4_path_a_daily_momentum(
    d: Optional[float],
    d_color: Optional[str],
    d_prev: Optional[float],
    green_dot: bool,
    expected: bool,
) -> None:
    paths = eg.ch4_momentum_paths(
        d=d,
        m65=1.0,
        m15=1.0,
        spot=101.0,
        session_vwap=100.0,
        d_color=d_color,
        d_prev=d_prev,
        d_green_dot=green_dot,
    )
    assert paths.path_a is expected
    assert paths.path_b is True
    assert ("路徑 A：日線 D 未大於 0、未由負收斂轉強或缺失" in paths.reasons) is (
        not expected
    )
