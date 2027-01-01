"""v2.2 體制路由器單元測試。"""

from __future__ import annotations

from typing import Optional

import pytest

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    TIER1_PSQ_MAX_PCT,
    TIER1_PSQ_MIN_PCT,
)
from market_analysis.push_engine.router import (
    CH4_MDD_CLOSE_THRESHOLD,
    CH4_MDD_RED_THRESHOLD,
    compute_spx_buffer_pct,
    is_channel4_force_liquidate,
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
    assert not (d.allow_minus3x or d.allow_inverse_etf)
    assert "不建議任何 −3x" in d.reasons[0]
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
    # 積極權益解鎖：SPX 緩衝 > +1.0% 且 VTS <= 1.00，與 CC 開倉阻塞無關
    assert (
        route_regime(_spot(1.0), FLIP, 15.0, 0.95, False).unlock_aggressive_equity
        is False
    )
    assert (
        route_regime(_spot(1.01), FLIP, 15.0, 1.00, True).unlock_aggressive_equity
        is True
    )
    assert (
        route_regime(_spot(1.2), FLIP, 15.0, 1.001, False).unlock_aggressive_equity
        is False
    )
    assert (
        route_regime(_spot(1.2), FLIP, 15.0, None, False).unlock_aggressive_equity
        is False
    )
    assert (
        route_regime(
            _spot(1.2), FLIP, 15.0, float("nan"), False
        ).unlock_aggressive_equity
        is False
    )


@pytest.mark.parametrize("blocked", [True, None])
def test_unlock_false_when_cc_blocked_or_unknown(blocked: Optional[bool]) -> None:
    d = route_regime(_spot(3.0), FLIP, 15.0, 0.9, blocked)
    assert d.regime == "A"
    assert d.unlock_full_cc is False
    assert d.unlock_aggressive_equity is True


def test_regime_b_c_unknown_always_clear_both_unlocks() -> None:
    b = route_regime(_spot(-0.5), FLIP, 15.0, 0.9, False)
    c = route_regime(_spot(-1.5), FLIP, 25.0, 1.1, False)
    u = route_regime(None, FLIP, 15.0, 0.9, False)
    for d in (b, c, u):
        assert d.unlock_full_cc is False
        assert d.unlock_aggressive_equity is False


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


def test_ch4_regime_routing_shallow_vs_deep_and_mdd() -> None:
    assert CH4_MDD_CLOSE_THRESHOLD == -0.065
    assert CH4_MDD_RED_THRESHOLD == -0.09

    # 體制 A：MDD 健康時放行通道 4；MDD <= -6.5% 或黃／紅燈時封鎖通道 4（Tier 1 不受影響）
    a_ok = route_regime(
        _spot(1.0), FLIP, 15.0, 0.9, False, rolling_30d_mdd=-0.0649, mdd_level="NORMAL"
    )
    assert a_ok.regime == "A"
    assert a_ok.allow_channel4 is True
    assert a_ok.regime_b_zone is None

    a_mdd = route_regime(_spot(1.0), FLIP, 15.0, 0.9, False, rolling_30d_mdd=-0.065)
    assert a_mdd.allow_channel1 is True
    assert a_mdd.allow_channel4 is False

    a_yellow = route_regime(
        _spot(1.0), FLIP, 15.0, 0.9, False, mdd_level="YELLOW_COOLDOWN"
    )
    assert a_yellow.allow_channel4 is False

    # 體制 B 淺負區（-1.0% <= buffer < 0%）：VTS <= 1.00 允許通道 4 全額新倉；VTS > 1.00 封鎖
    b_shallow = route_regime(_spot(-1.0), FLIP, 30.0, 0.95, False)
    assert b_shallow.regime == "B"
    assert b_shallow.regime_b_zone == "SHALLOW"
    assert b_shallow.allow_channel4 is True
    assert b_shallow.ch4_reduced_sizing is False

    b_shallow_vts_inv = route_regime(_spot(-1.0), FLIP, 30.0, 1.2, False)
    assert b_shallow_vts_inv.regime == "B"
    assert b_shallow_vts_inv.regime_b_zone == "SHALLOW"
    assert b_shallow_vts_inv.allow_channel4 is False
    assert b_shallow_vts_inv.ch4_reduced_sizing is False

    a_vts_inv = route_regime(_spot(1.0), FLIP, 15.0, 1.01, False)
    assert a_vts_inv.regime == "A"
    assert a_vts_inv.allow_channel1 is True
    assert a_vts_inv.allow_channel4 is False
    assert a_vts_inv.ch4_reduced_sizing is False

    b_shallow_mdd = route_regime(
        _spot(-0.5), FLIP, 18.0, 0.9, False, rolling_30d_mdd=-0.065
    )
    assert b_shallow_mdd.regime == "B"
    assert b_shallow_mdd.regime_b_zone == "SHALLOW"
    assert b_shallow_mdd.allow_channel4 is False
    assert b_shallow_mdd.ch4_reduced_sizing is False

    # 體制 B 深負區（buffer < -1.0% 且未達 C 三鎖）：
    # - VTS <= 1.00 且 MDD 健康 -> 開放減半零股額度（ch4_reduced_sizing=True）
    # - VTS > 1.00（如 VIX < 22 但 VTS 期限倒掛）-> 封鎖通道 4 新倉
    b_deep_ok = route_regime(_spot(-1.01), FLIP, 18.0, 1.0, False)
    assert b_deep_ok.regime == "B"
    assert b_deep_ok.regime_b_zone == "DEEP"
    assert b_deep_ok.allow_channel4 is True
    assert b_deep_ok.ch4_reduced_sizing is True
    assert (
        b_deep_ok.allow_channel2
        and b_deep_ok.allow_channel3
        and b_deep_ok.allow_inverse_etf
    )

    b_deep_vts_inv = route_regime(_spot(-1.01), FLIP, 21.9, 1.001, False)
    assert b_deep_vts_inv.regime == "B"
    assert b_deep_vts_inv.regime_b_zone == "DEEP"
    assert b_deep_vts_inv.allow_channel4 is False
    assert b_deep_vts_inv.ch4_reduced_sizing is False
    assert (
        b_deep_vts_inv.allow_channel2
        and b_deep_vts_inv.allow_channel3
        and b_deep_vts_inv.allow_inverse_etf
    )

    b_deep_mdd = route_regime(
        _spot(-1.01), FLIP, 18.0, 0.96, False, rolling_30d_mdd=-0.065
    )
    assert b_deep_mdd.regime == "B"
    assert b_deep_mdd.regime_b_zone == "DEEP"
    assert b_deep_mdd.allow_channel4 is False
    assert b_deep_mdd.ch4_reduced_sizing is False

    # 體制 C 與 UNKNOWN：封鎖通道 4
    c_dec = route_regime(_spot(-1.5), FLIP, 22.5, 1.1, False)
    assert c_dec.allow_channel4 is False
    assert c_dec.ch4_reduced_sizing is False
    assert c_dec.regime_b_zone is None
    u_dec = route_regime(None, FLIP, 20.0, 1.0, False)
    assert u_dec.allow_channel4 is False
    assert u_dec.ch4_reduced_sizing is False
    assert u_dec.regime_b_zone is None


def test_vts_boundary_blocks_ch4() -> None:
    # VTS == 1.00 不算倒掛；VTS == 1.001（> 1.00）在 A / B SHALLOW / B DEEP 皆封鎖通道 4
    assert route_regime(_spot(1.0), FLIP, 15.0, 1.0, False).allow_channel4 is True
    assert route_regime(_spot(1.0), FLIP, 15.0, 1.001, False).allow_channel4 is False
    assert route_regime(_spot(-0.5), FLIP, 18.0, 1.0, False).allow_channel4 is True
    assert route_regime(_spot(-0.5), FLIP, 18.0, 1.001, False).allow_channel4 is False
    deep_ok = route_regime(_spot(-1.5), FLIP, 18.0, 1.0, False)
    assert deep_ok.allow_channel4 is True and deep_ok.ch4_reduced_sizing is True
    deep_bad = route_regime(_spot(-1.5), FLIP, 18.0, 1.001, False)
    assert deep_bad.allow_channel4 is False and deep_bad.ch4_reduced_sizing is False
    # NaN VTS 在 A／SHALLOW 封鎖通道 4（fail-closed），在 DEEP 則為 UNKNOWN
    assert (
        route_regime(_spot(1.0), FLIP, 15.0, float("nan"), False).allow_channel4
        is False
    )
    assert (
        route_regime(_spot(-1.5), FLIP, 18.0, float("nan"), False).regime == "UNKNOWN"
    )


def test_is_channel4_force_liquidate() -> None:
    b_deep = route_regime(_spot(-1.5), FLIP, 21.0, 1.2, False)
    assert b_deep.regime_b_zone == "DEEP"
    # 深負體制 B 但 MDD 健康 → 僅封鎖新倉、不強制平倉
    liq_deep, reasons_deep = is_channel4_force_liquidate(
        b_deep, rolling_30d_mdd=-0.0649, mdd_level="NORMAL"
    )
    assert liq_deep is False
    assert reasons_deep == ()

    # 體制 C → 立即 P0 強平
    c_dec = route_regime(_spot(-1.5), FLIP, 22.5, 1.1, False)
    liq_c, reasons_c = is_channel4_force_liquidate(c_dec, rolling_30d_mdd=-0.01)
    assert liq_c is True and reasons_c

    # 30 日 MDD <= -6.5% 或 <= -9.0% 或黃／紅燈 → 立即 P0 強平
    a_ok = route_regime(_spot(1.0), FLIP, 15.0, 0.9, False)
    assert is_channel4_force_liquidate(a_ok, rolling_30d_mdd=-0.065)[0] is True
    assert is_channel4_force_liquidate(a_ok, rolling_30d_mdd=-0.09)[0] is True
    assert is_channel4_force_liquidate(a_ok, mdd_level="YELLOW_COOLDOWN")[0] is True
    assert is_channel4_force_liquidate(a_ok, mdd_level="RED_LOCKOUT")[0] is True
