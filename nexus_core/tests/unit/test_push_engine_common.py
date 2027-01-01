"""push_engine.common 單元測試。"""

import dataclasses
from datetime import date, timedelta
from typing import Any, Optional

import pytest

from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_MACRO_KEEP,
    CH4_ACTION_TIME_STOP,
    CH4_EARNINGS_LOCK_DAYS,
    CH4_MAX_ACTIVE,
    CH4_GAP_SHOCK_PCT,
    CH4_MAX_PAIN_MAX_DEVIATION_PCT,
    CH4_STOP_MAX_PCT,
    EARNINGS_LOCK_DAYS,
    GEX_MAX_AGE_MINUTES,
    MAX_PAIN_MAX_PREMIUM_PCT,
    Channel,
    DataQuality,
    EntryEvaluation,
    ExitDecision,
    MomentumSnapshot,
    WatchKind,
    ch4_breakeven_trigger_pct,
    evaluate_common_vetoes,
    gap_shock_loss_pct_of_nav,
    max_loss_pct_of_nav,
    max_pain_deviation_from_price_pct,
    max_pain_premium_pct,
    momentum_from_matrix,
    risk_reward_ratio,
    shares_for_capital_pct,
)
from market_analysis.dynamic_rollover.regime_hedge_sizing import EARNINGS_ISOLATION_DAYS
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.squeeze_entry.timeframes import TimeframeState

TODAY = date(2026, 12, 2)
GOOD = DataQuality(
    max_pain_degraded=False,
    using_cached_data=False,
    gex_age_minutes=10.0,
    micro_15m_available=True,
)


def _tf(key: str, value: float, color: str) -> TimeframeState:
    return TimeframeState(
        timeframe=key,
        squeeze_level="Normal",
        is_squeezing=False,
        momentum_value=value,
        momentum_color=color,
        green_dot=False,
        green_dot_bars_ago=None,
        turbo=False,
        squeeze_range_low=None,
        sma_20=1.0,
        last_close=1.0,
        bar_ts="2026-12-02",
    )


def _veto(
    channel: Channel = "CH1",
    *,
    spot: float = 100.0,
    max_pain: Optional[float] = 100.0,
    earnings: Optional[date] = None,
    quality: DataQuality = GOOD,
) -> "tuple[bool, tuple[str, ...]]":
    r = evaluate_common_vetoes(
        channel,
        spot=spot,
        max_pain=max_pain,
        earnings_date=earnings,
        today_et=TODAY,
        quality=quality,
    )
    return r.passed, r.reasons


def test_constants() -> None:
    assert EARNINGS_LOCK_DAYS == EARNINGS_ISOLATION_DAYS == 2
    assert GEX_MAX_AGE_MINUTES == 30.0
    assert MAX_PAIN_MAX_PREMIUM_PCT == {"CH1": 15.0, "STAGE0": 15.0, "RS_LEADER": 25.0}
    assert CH4_MAX_ACTIVE == 1
    assert CH4_MAX_PAIN_MAX_DEVIATION_PCT == 18.0
    assert CH4_ACTION_BREAKEVEN_LOCK == "CH4_BREAKEVEN_LOCK"
    assert CH4_ACTION_TIME_STOP == "CH4_TIME_STOP"
    assert CH4_ACTION_LIQUIDATE == "LIQUIDATE_CH4"
    assert CH4_ACTION_MACRO_FLATTEN == "CH4_MACRO_FLATTEN"


def test_ch4_macro_keep_action_constant() -> None:
    assert CH4_ACTION_MACRO_KEEP == "CH4_MACRO_KEEP"


def test_gap_shock_constants_and_values() -> None:
    assert CH4_STOP_MAX_PCT == 8.5
    assert CH4_GAP_SHOCK_PCT == 15.0
    assert gap_shock_loss_pct_of_nav(3_000.0, 100_000.0) == pytest.approx(0.45)
    assert gap_shock_loss_pct_of_nav(5_000.0, 100_000.0) == pytest.approx(0.75)
    assert gap_shock_loss_pct_of_nav(0.0, 100_000.0) == 0.0
    assert gap_shock_loss_pct_of_nav(1_000.0, 50_000.0, 20.0) == pytest.approx(0.4)


@pytest.mark.parametrize(
    "notional,nav",
    [
        (None, 100_000.0),
        (1_000.0, None),
        (True, 100_000.0),
        (1_000.0, True),
        (float("nan"), 100_000.0),
        (1_000.0, float("inf")),
        (-1.0, 100_000.0),
        (1_000.0, 0.0),
        (1_000.0, -5.0),
    ],
)
def test_gap_shock_invalid_inputs_return_none(notional: Any, nav: Any) -> None:
    assert gap_shock_loss_pct_of_nav(notional, nav) is None


def test_all_clear_passes() -> None:
    assert _veto() == (True, ())


@pytest.mark.parametrize(
    "offset,vetoed", [(0, True), (1, True), (2, True), (3, False), (-1, False)]
)
def test_earnings_window(offset: int, vetoed: bool) -> None:
    passed, reasons = _veto(earnings=TODAY + timedelta(days=offset))
    assert passed is (not vetoed)
    assert bool(reasons) is vetoed


def test_earnings_unknown_passes_with_note() -> None:
    r = evaluate_common_vetoes(
        "CH1",
        spot=100.0,
        max_pain=100.0,
        earnings_date=None,
        today_et=TODAY,
        quality=GOOD,
    )
    assert r.passed is True
    assert r.reasons == ()
    assert r.notes == ("財報日未知，放行（請自行確認）",)


def test_known_earnings_no_note() -> None:
    r = evaluate_common_vetoes(
        "CH1",
        spot=100.0,
        max_pain=100.0,
        earnings_date=TODAY + timedelta(days=10),
        today_et=TODAY,
        quality=GOOD,
    )
    assert r.notes == ()


@pytest.mark.parametrize(
    "channel,spot,mp",
    [("CH1", 20.8, 17.68), ("STAGE0", 22.0, 18.7), ("RS_LEADER", 1.60, 1.28)],
)
def test_exact_boundary_float_noise_passes(
    channel: Channel, spot: float, mp: float
) -> None:
    assert _veto(channel, spot=spot, max_pain=mp)[0] is True


def test_invalid_spot_reason() -> None:
    passed, reasons = _veto(spot=float("nan"))
    assert passed is False
    assert reasons == ("資料否決：現價無效",)


@pytest.mark.parametrize(
    "channel,mp_pct,vetoed",
    [
        ("CH1", 15.0, False),
        ("CH1", 15.01, True),
        ("STAGE0", 15.0, False),
        ("STAGE0", 15.01, True),
        ("RS_LEADER", 25.0, False),
        ("RS_LEADER", 25.01, True),
        ("RS_LEADER", 19.4, False),
    ],
)
def test_max_pain_thresholds(channel: Channel, mp_pct: float, vetoed: bool) -> None:
    # RS_LEADER 以 Max Pain（100）為分母，其餘以現價（100）為分母
    if channel == "RS_LEADER":
        passed, reasons = _veto(channel, spot=100.0 + mp_pct)
    else:
        passed, reasons = _veto(channel, spot=100.0, max_pain=100.0 - mp_pct)
    assert passed is (not vetoed)
    if vetoed:
        assert "Max Pain 正乖離" in reasons[0]


def test_max_pain_reason_text() -> None:
    _, reasons = _veto("CH1", spot=100.0, max_pain=80.6)
    assert reasons == ("Max Pain 正乖離 +19.4%（Tier 1 上限 15.0%）",)


def test_max_pain_missing_and_degraded() -> None:
    assert _veto(max_pain=None)[0] is False
    assert _veto(max_pain=0.0)[0] is False
    degraded = dataclasses.replace(GOOD, max_pain_degraded=True)
    assert _veto(quality=degraded)[0] is False


@pytest.mark.parametrize(
    "change",
    [
        {"using_cached_data": True},
        {"gex_age_minutes": None},
        {"gex_age_minutes": 30.01},
        {"micro_15m_available": False},
    ],
)
def test_data_vetoes(change: dict[str, Any]) -> None:
    passed, reasons = _veto(quality=dataclasses.replace(GOOD, **change))
    assert passed is False
    assert len(reasons) == 1


def test_gex_age_boundary_passes() -> None:
    assert _veto(quality=dataclasses.replace(GOOD, gex_age_minutes=30.0))[0] is True


def test_returns_every_reason() -> None:
    bad = DataQuality(True, True, None, False)
    passed, reasons = _veto("CH1", max_pain=None, earnings=TODAY, quality=bad)
    assert passed is False
    assert len(reasons) == 5  # Max Pain 降級與缺失互斥，只記一條


def test_premium_in_result() -> None:
    r = evaluate_common_vetoes(
        "CH1",
        spot=110.0,
        max_pain=100.0,
        earnings_date=None,
        today_et=TODAY,
        quality=GOOD,
    )
    assert r.max_pain_premium_pct == pytest.approx(100.0 / 11.0)
    assert r.max_pain_limit_pct == 15.0
    assert max_pain_premium_pct(100.0, None) is None
    assert max_pain_premium_pct(90.0, 100.0) == pytest.approx(-10.0)


def test_momentum_from_matrix_full() -> None:
    m = momentum_from_matrix(
        {
            "W": _tf("W", 1.0, "LightBlue"),
            "3D": _tf("3D", 2.0, "LightBlue"),
            "D": _tf("D", 3.0, "LightBlue"),
            "65m": _tf("65m", -4.0, "Red"),
        }
    )
    assert (m.w, m.d3, m.d, m.m65, m.d_color) == (1.0, 2.0, 3.0, -4.0, "LightBlue")
    assert m.all_positive("w", "d3", "d")
    assert not m.all_positive("w", "m65")
    assert m.d_expanding


def test_momentum_from_matrix_missing_keys() -> None:
    m = momentum_from_matrix({"W": _tf("W", 1.0, "DarkBlue")})
    assert m.w == 1.0
    assert m.d3 is None and m.d is None and m.m65 is None and m.d_color is None
    assert not m.all_positive("w", "d")
    assert not m.d_expanding
    assert momentum_from_matrix({}) == MomentumSnapshot(None, None, None, None, None)


def test_d_expanding_requires_positive_and_lightblue() -> None:
    assert not MomentumSnapshot(d=1.0, d_color="DarkBlue").d_expanding
    assert not MomentumSnapshot(d=-1.0, d_color="Golden").d_expanding
    assert not MomentumSnapshot(d=-1.0, d_color="LightBlue").d_expanding


def test_all_positive_no_fields_false() -> None:
    assert not MomentumSnapshot(w=1.0).all_positive()


def test_shares_for_capital_pct() -> None:
    assert shares_for_capital_pct(100_000.0, 5.0, 33.0) == 151
    assert shares_for_capital_pct(100.0, 1.0, 500.0) == 0
    assert shares_for_capital_pct(0.0, 5.0, 10.0) == 0
    assert shares_for_capital_pct(1000.0, -1.0, 10.0) == 0
    assert shares_for_capital_pct(1000.0, 5.0, 0.0) == 0
    assert shares_for_capital_pct(float("nan"), 5.0, 10.0) == 0


def test_risk_reward_ratio() -> None:
    assert risk_reward_ratio(6.0, 2.0) == pytest.approx(3.0)
    assert risk_reward_ratio(6.0, 0.0) is None
    assert risk_reward_ratio(6.0, -1.0) is None
    assert risk_reward_ratio(0.0, 2.0) is None
    assert risk_reward_ratio(-1.0, 2.0) is None


def test_max_loss_pct_of_nav() -> None:
    assert max_loss_pct_of_nav(100, 50.0, 48.0, 10_000.0) == pytest.approx(2.0)
    assert max_loss_pct_of_nav(0, 50.0, 48.0, 10_000.0) == 0.0
    assert max_loss_pct_of_nav(100, 50.0, 48.0, 0.0) == 0.0
    assert max_loss_pct_of_nav(100, 50.0, 52.0, 10_000.0) == 0.0
    assert max_loss_pct_of_nav(100, 50.0, 48.0, float("nan")) == 0.0


def test_exit_decision_defaults() -> None:
    d = ExitDecision("NVDA", "HOLD", "P3", False, ())
    assert d.notes == ()
    assert d.red_line is None
    assert d.schedule_next_day is False


def test_entry_evaluation_defaults_and_frozen() -> None:
    e = EntryEvaluation(
        channel="CH1",
        symbol="NVDA",
        status="WATCH",
        priority="P2",
        stage=None,
        target_shares=0,
        target_capital_pct=None,
        entry_price=None,
        stop_price=None,
        risk_per_share=None,
        reward_per_share=None,
        rr=None,
        max_loss_pct_nav=None,
        max_pain_premium_pct=None,
        breakout_wall=None,
        new_call_wall=None,
        reasons=(),
    )
    assert e.notes == () and e.risk_basis is None
    assert e.session_vwap is None
    assert e.high_price_bridge is False
    assert e.allow_covered_call is None
    assert e.allow_inverse_3x is None
    assert e.sto_cap_status is None
    assert e.sto_cap_strike is None
    assert e.macro_close_deadline_utc8 is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        e.symbol = "X"  # type: ignore[misc]


def test_max_pain_deviation_from_price_pct_and_ch4_veto() -> None:
    assert max_pain_deviation_from_price_pct(100.0, 82.0) == pytest.approx(18.0)
    assert max_pain_deviation_from_price_pct(120.0, 100.0) == pytest.approx(
        16.6666666667
    )
    assert max_pain_premium_pct(120.0, 100.0) == pytest.approx(20.0)
    assert max_pain_deviation_from_price_pct(0.0, 100.0) is None
    assert max_pain_deviation_from_price_pct(-10.0, 100.0) is None
    assert max_pain_deviation_from_price_pct(100.0, 0.0) is None
    assert max_pain_deviation_from_price_pct(100.0, None) is None
    assert max_pain_deviation_from_price_pct(float("nan"), 100.0) is None

    # 現價 120 / MP 100：以 MP 為分母 +20%，以現價為分母 +16.67% ≤ 18% → CH4 放行
    ok = evaluate_common_vetoes(
        "CH4",
        spot=120.0,
        max_pain=100.0,
        earnings_date=None,
        today_et=TODAY,
        quality=GOOD,
    )
    assert ok.passed is True
    assert ok.max_pain_premium_pct == pytest.approx(16.6666666667)

    # 邊界 18.0% 放行、18.1% 否決
    edge_ok = _veto("CH4", spot=100.0, max_pain=82.0)
    assert edge_ok == (True, ())
    bad_passed, bad_reasons = _veto("CH4", spot=100.0, max_pain=81.9)
    assert bad_passed is False
    assert bad_reasons == ("Max Pain 正乖離 +18.1%（通道 4 上限 18.0%）",)

    zero_spot = _veto("CH4", spot=0.0, max_pain=100.0)
    assert zero_spot == (False, ("資料否決：現價無效",))


def test_momentum_snapshot_ch4_fields_and_release_invariant() -> None:
    d_release = dataclasses.replace(
        _tf("D", -0.5, "Golden"),
        green_dot=True,
        squeeze_level="⚪ 解除",
    )
    m = momentum_from_matrix({"D": d_release, "15m": _tf("15m", 0.8, "LightBlue")})
    assert m.m15 == 0.8
    assert m.d_green_dot is True
    assert m.d_squeeze_status == "⚪ 解除"
    assert m.all_positive("m15")
    assert m.d_converging_from_negative is True
    assert m.d_catalyst_momentum_ok is True

    # Release / ⚪ 解除 絕不被當成負向因子
    pos_release = MomentumSnapshot(d=1.2, d_squeeze_status="Release")
    assert pos_release.d_catalyst_momentum_ok is True
    pos_zh_release = MomentumSnapshot(d=1.2, d_squeeze_status="⚪ 解除")
    assert pos_zh_release.d_catalyst_momentum_ok is True

    # 負軸動能收斂：Golden 或 d > d_prev
    assert MomentumSnapshot(
        d=-0.4, d_prev=-0.8, d_color="Red"
    ).d_converging_from_negative
    assert not MomentumSnapshot(
        d=-0.8, d_prev=-0.4, d_color="Red"
    ).d_converging_from_negative
    assert not MomentumSnapshot(
        d=-0.8, d_prev=-0.4, d_color="Red"
    ).d_catalyst_momentum_ok
    assert not MomentumSnapshot(
        d=-0.8, d_color="Red", d_green_dot=True
    ).d_catalyst_momentum_ok
    assert not MomentumSnapshot(
        d=0.0, d_color="Red", d_green_dot=True
    ).d_catalyst_momentum_ok
    assert not MomentumSnapshot(
        d=float("nan"), d_green_dot=False
    ).d_catalyst_momentum_ok

    # WatchKind 包含 STO_PROVISIONAL_CAP
    wk: WatchKind = "STO_PROVISIONAL_CAP"
    assert wk == "STO_PROVISIONAL_CAP"


@pytest.mark.parametrize("offset", [0, 1, 2, 3])
def test_ch4_earnings_lock_covers_72h(offset: int) -> None:
    passed, reasons = _veto("CH4", earnings=TODAY + timedelta(days=offset))
    assert CH4_EARNINGS_LOCK_DAYS == 3
    assert passed is False
    assert reasons == (f"財報隔離：距財報 {offset} 天（≤ 3 天，通道 4 ≈ 72 小時內）",)


@pytest.mark.parametrize("offset", [4, -1])
def test_ch4_earnings_outside_lock_passes(offset: int) -> None:
    assert _veto("CH4", earnings=TODAY + timedelta(days=offset)) == (True, ())


@pytest.mark.parametrize("channel", ["CH1", "STAGE0", "RS_LEADER"])
def test_other_channels_keep_48h_lock(channel: Channel) -> None:
    assert _veto(channel, earnings=TODAY + timedelta(days=2)) == (
        False,
        ("財報隔離：距財報 2 天（≤ 2 天 ≈ 48 小時內）",),
    )
    assert _veto(channel, earnings=TODAY + timedelta(days=3)) == (True, ())


@pytest.mark.parametrize(
    ("path", "profile", "expected"),
    [
        ("A", REGIME_PROFILE_CONSERVATIVE, 3.0),
        ("B", REGIME_PROFILE_CONSERVATIVE, 2.5),
        ("C", REGIME_PROFILE_CONSERVATIVE, 2.5),
        (None, REGIME_PROFILE_CONSERVATIVE, 2.5),
        ("A", REGIME_PROFILE_AGGRESSIVE, 2.5),
        ("B", REGIME_PROFILE_AGGRESSIVE, 2.5),
        ("C", REGIME_PROFILE_AGGRESSIVE, 2.5),
        (None, REGIME_PROFILE_AGGRESSIVE, 2.5),
    ],
)
def test_ch4_breakeven_trigger_pct(
    path: Optional[str], profile: RegimeRiskProfile, expected: float
) -> None:
    assert ch4_breakeven_trigger_pct(path, profile) == expected


@pytest.mark.parametrize("d", [None, float("nan"), 0.0, -1.0])
def test_catalyst_momentum_green_dot_requires_positive_d(d: Optional[float]) -> None:
    assert MomentumSnapshot(d=d, d_green_dot=True).d_catalyst_momentum_ok is False
    assert MomentumSnapshot(d=1.0, d_green_dot=True).d_catalyst_momentum_ok is True


def test_entry_evaluation_sizing_note_is_last_and_defaults_none() -> None:
    fields = dataclasses.fields(EntryEvaluation)
    assert fields[-1].name == "sizing_note"
    assert fields[-1].default is None
