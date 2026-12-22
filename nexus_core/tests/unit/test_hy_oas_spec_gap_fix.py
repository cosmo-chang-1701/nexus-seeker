"""HY OAS 規格缺口修補測試：HY−IG 1M、SYSTEMIC 優先追蹤抑制、狀態正規化與積極解鎖。"""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

import pytest

from cogs.embed_builders.market_embeds import (
    _coerce_hy_oas_state,
    _format_hy_oas_risk_lines,
)
from market_analysis import x_guards as g
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
)
from market_analysis.push_engine.router import route_regime

_OBS_DATE = date(2026, 12, 18)
_ALL_TIERS: tuple[HyOasTier, ...] = (
    TIER_NORMAL,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
)
_STALE_AGE_SECONDS = 3600.0


def _state(
    tier: HyOasTier = TIER_NORMAL,
    *,
    hysteresis_locked: bool = False,
    hy_oas: float = 400.0,
    hy_oas_1m: float = 50.0,
    ig_oas: float = 85.0,
    ig_oas_1m: float = 15.0,
    hy_ig_spread_1m: Optional[float] = 35.0,
) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=None,
        consecutive_breach_days=0,
        hysteresis_locked=hysteresis_locked,
        recovery_streak_days=0,
        last_fred_date=_OBS_DATE,
        hy_oas=hy_oas,
        hy_oas_1m=hy_oas_1m,
        ig_oas=ig_oas,
        ig_oas_1m=ig_oas_1m,
        hy_ig_spread=hy_oas - ig_oas,
        hy_ig_spread_1m=hy_ig_spread_1m,
        vts_ratio=0.95,
        reason="測試判定依據",
    )


def _metrics_line(state: HyOasState) -> str:
    return _format_hy_oas_risk_lines(state, {})[1]


# ---------------------------------------------------------------------------
# Gap A：HY−IG 須含 1M
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", _ALL_TIERS)
def test_throttle_block_shows_hy_ig_1m_for_every_tier(tier: HyOasTier) -> None:
    line = _metrics_line(_state(tier))
    assert "HY−IG 315 bps (1M +35)" in line
    assert "HY OAS 400 bps (1M +50)" in line
    assert "IG OAS 85 bps (1M +15)" in line
    assert line.endswith("｜2026-12-18")


@pytest.mark.parametrize("tier", _ALL_TIERS)
def test_throttle_block_shows_negative_hy_ig_1m(tier: HyOasTier) -> None:
    line = _metrics_line(_state(tier, hy_ig_spread_1m=-12.0))
    assert "HY−IG 315 bps (1M -12)" in line


def test_throttle_block_shows_fractional_hy_ig_1m() -> None:
    line = _metrics_line(_state(hy_ig_spread_1m=12.5))
    assert "HY−IG 315 bps (1M +12.5)" in line


@pytest.mark.parametrize("tier", _ALL_TIERS)
def test_throttle_block_hy_ig_1m_none_uses_placeholder(tier: HyOasTier) -> None:
    line = _metrics_line(_state(tier, hy_ig_spread_1m=None))
    assert "HY−IG 315 bps (1M --)" in line


def _credit(
    hy_bps: Any = 340,
    hy_chg: Any = 12,
    ig_bps: Any = 95,
    ig_chg: Any = 3,
    ig_obs: str = "2026-12-18",
) -> dict[str, Any]:
    return {
        "hy": {"bps": hy_bps, "change_1m_bps": hy_chg, "obs_date": "2026-12-18"},
        "ig": {"bps": ig_bps, "change_1m_bps": ig_chg, "obs_date": ig_obs},
    }


def test_fallback_line_derives_hy_ig_1m_from_both_sides() -> None:
    (line,) = _format_hy_oas_risk_lines(None, _credit())
    assert "HY−IG 245 (1M +9)" in line
    assert "HY 340 (1M +12)" in line
    assert "IG 95 (1M +3)" in line
    assert line.endswith("｜2026-12-18）")


def test_fallback_line_negative_hy_ig_1m() -> None:
    (line,) = _format_hy_oas_risk_lines(None, _credit(hy_chg=-5, ig_chg=4))
    assert "HY−IG 245 (1M -9)" in line


@pytest.mark.parametrize(
    "credit",
    [
        _credit(hy_chg=None),
        _credit(ig_chg=None),
        _credit(hy_chg=None, ig_chg=None),
        _credit(ig_obs="2026-12-17"),
    ],
)
def test_fallback_line_hy_ig_1m_placeholder_when_not_derivable(
    credit: dict[str, Any],
) -> None:
    (line,) = _format_hy_oas_risk_lines(None, credit)
    assert "(1M --)" in line.split("｜HY−IG")[1]


def test_fallback_line_without_ig_side_does_not_crash() -> None:
    (line,) = _format_hy_oas_risk_lines(None, {"hy": _credit()["hy"], "ig": None})
    assert "HY−IG -- (1M --)" in line


# ---------------------------------------------------------------------------
# Gap B：SYSTEMIC 抑制優先追蹤
# ---------------------------------------------------------------------------


def _regime_a(
    hy_oas_state: Optional[HyOasState], *, stale: Optional[float] = None
) -> g.MacroState:
    return g.macro_state_from_decision(
        route_regime(100.85, 100.0, 15.0, 0.9, None),
        stale_age_seconds=stale,
        hy_oas_state=hy_oas_state,
    )


@pytest.mark.parametrize("tier", [TIER_NORMAL, TIER_CAUTION, TIER_REDUCE])
def test_priority_allowed_in_live_regime_a_below_systemic(tier: HyOasTier) -> None:
    state = _regime_a(_state(tier))
    assert state.regime == "A"
    assert g.macro_allows_priority(state) is True


def test_priority_allowed_when_hy_oas_state_absent() -> None:
    assert g.macro_allows_priority(_regime_a(None)) is True


def test_priority_suppressed_under_systemic() -> None:
    state = _regime_a(_state(TIER_SYSTEMIC))
    assert state.regime == "A"
    assert g.macro_allows_priority(state) is False


@pytest.mark.parametrize("tier", [*_ALL_TIERS, None])
def test_priority_denied_for_stale_snapshot_regardless_of_tier(
    tier: Optional[HyOasTier],
) -> None:
    hy_state = _state(tier) if tier is not None else None
    assert (
        g.macro_allows_priority(_regime_a(hy_state, stale=_STALE_AGE_SECONDS)) is False
    )


@pytest.mark.parametrize(
    ("spot", "vix", "vts"),
    [(99.6, 15.0, 0.9), (98.68, 15.0, 0.9), (98.2, 25.0, 1.05)],
)
def test_priority_still_denied_in_regime_b_and_c(
    spot: float, vix: float, vts: float
) -> None:
    decision = route_regime(spot, 100.0, vix, vts, None)
    for hy_state in (None, _state(TIER_NORMAL), _state(TIER_SYSTEMIC)):
        state = g.macro_state_from_decision(decision, hy_oas_state=hy_state)
        assert g.macro_allows_priority(state) is False


def test_macro_override_active_semantics_unchanged() -> None:
    assert g.macro_override_active(_regime_a(_state(TIER_SYSTEMIC))) is True
    for tier in (TIER_NORMAL, TIER_CAUTION, TIER_REDUCE):
        assert g.macro_override_active(_regime_a(_state(tier))) is False
    assert g.macro_override_active(_regime_a(None)) is False
    assert g.macro_override_active(g.UNKNOWN_MACRO) is False
    regime_c = g.macro_state_from_decision(route_regime(98.2, 100.0, 25.0, 1.05, None))
    assert g.macro_override_active(regime_c) is True


# ---------------------------------------------------------------------------
# Gap C：_coerce_hy_oas_state 數值防護
# ---------------------------------------------------------------------------


def _raw(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "effective_tier": TIER_NORMAL,
        "consecutive_breach_days": 2,
        "recovery_streak_days": 3,
        "hy_oas": 400.0,
        "hy_oas_1m": 50.0,
        "ig_oas": 85.0,
        "ig_oas_1m": 15.0,
        "hy_ig_spread": 315.0,
        "hy_ig_spread_1m": 35.0,
        "vts_ratio": 0.95,
    }
    base.update(over)
    return base


def test_coerce_hy_oas_state_valid_counts_pass_through() -> None:
    st = _coerce_hy_oas_state(_raw())
    assert st is not None
    assert (st.consecutive_breach_days, st.recovery_streak_days) == (2, 3)
    assert st.hy_ig_spread_1m == 35.0


@pytest.mark.parametrize(
    "bad",
    [float("nan"), float("inf"), float("-inf"), True, False, "3", None, [1], -4, -2.5],
)
def test_coerce_hy_oas_state_bad_counts_fall_back_to_zero(bad: Any) -> None:
    st = _coerce_hy_oas_state(
        _raw(consecutive_breach_days=bad, recovery_streak_days=bad)
    )
    assert st is not None
    assert st.consecutive_breach_days == 0
    assert st.recovery_streak_days == 0


def test_coerce_hy_oas_state_float_counts_truncate() -> None:
    st = _coerce_hy_oas_state(
        _raw(consecutive_breach_days=2.9, recovery_streak_days=4.0)
    )
    assert st is not None
    assert (st.consecutive_breach_days, st.recovery_streak_days) == (2, 4)


_FLOAT_FIELDS = (
    "hy_oas",
    "hy_oas_1m",
    "ig_oas",
    "ig_oas_1m",
    "hy_ig_spread",
    "hy_ig_spread_1m",
    "vts_ratio",
)


@pytest.mark.parametrize("field", _FLOAT_FIELDS)
@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), True, 10**400, "abc", None]
)
def test_coerce_hy_oas_state_bad_floats_become_none(field: str, bad: Any) -> None:
    st = _coerce_hy_oas_state(_raw(**{field: bad}))
    assert st is not None
    assert getattr(st, field) is None


# ---------------------------------------------------------------------------
# Gap D：不允許積極模式時 unlock_aggressive_equity 必為 False
# ---------------------------------------------------------------------------


def _unlock_decision() -> Any:
    decision = route_regime(101.2, 100.0, 21.0, 0.95, True)
    assert decision.unlock_aggressive_equity is True
    return decision


@pytest.mark.parametrize("tier", [TIER_REDUCE, TIER_SYSTEMIC, TIER_CAUTION])
def test_unlock_aggressive_equity_false_when_throttle_forbids_aggressive(
    tier: HyOasTier,
) -> None:
    macro = g.macro_state_from_decision(
        _unlock_decision(), vix=21.0, vts_ratio=0.95, hy_oas_state=_state(tier)
    )
    assert macro.unlock_aggressive_equity is False


def test_unlock_aggressive_equity_false_for_hysteresis_locked_normal() -> None:
    macro = g.macro_state_from_decision(
        _unlock_decision(),
        vix=21.0,
        vts_ratio=0.95,
        hy_oas_state=_state(TIER_NORMAL, hysteresis_locked=True),
    )
    assert macro.unlock_aggressive_equity is False


def test_unlock_aggressive_equity_kept_for_normal_and_none() -> None:
    for hy_state in (None, _state(TIER_NORMAL)):
        macro = g.macro_state_from_decision(
            _unlock_decision(), vix=21.0, vts_ratio=0.95, hy_oas_state=hy_state
        )
        assert macro.unlock_aggressive_equity is True


def test_unlock_aggressive_equity_false_decision_stays_false() -> None:
    decision = route_regime(98.2, 100.0, 25.0, 1.05, None)
    assert decision.unlock_aggressive_equity is False
    for hy_state in (None, _state(TIER_NORMAL)):
        macro = g.macro_state_from_decision(decision, hy_oas_state=hy_state)
        assert macro.unlock_aggressive_equity is False
