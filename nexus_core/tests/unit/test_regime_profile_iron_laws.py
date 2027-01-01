"""鐵律不變式：基準與擴張兩組參數下，五條鐵律都必須成立。"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from datetime import date, datetime, time

import pytest

from market_analysis.push_engine import capital_guard as cg
from market_analysis.push_engine import channel1_right_side as c1
from market_analysis.push_engine import channel4_catalyst_rebound as c4
from market_analysis.push_engine import exits_hedge_cc, router, silence_gate
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

PROFILES = pytest.mark.parametrize(
    "profile",
    [REGIME_PROFILE_CONSERVATIVE, REGIME_PROFILE_AGGRESSIVE],
    ids=lambda p: p.name,
)
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
QUALITY = DataQuality(False, False, 5.0, True)
SESSION = silence_gate.SessionContext(True, time(9, 30), time(16, 0))


def _regime_a(profile: RegimeRiskProfile) -> router.RegimeDecision:
    return router.route_regime(
        10200.0, 10000.0, 15.0, 0.9, False, guard_profile=profile
    )


def _ch1_add(
    *,
    spot: float,
    held_stage: int,
    held_shares: int,
    stage1_avg_cost: float | None = None,
    total_avg_cost: float | None = None,
) -> c1.Ch1Inputs:
    return c1.Ch1Inputs(
        symbol="NVDA",
        spot=spot,
        session_vwap=spot - 1.0,
        atr_15m=2.0,
        call_wall=106.0,
        sto_cap_price=None,
        structure_invalidation=106.0,
        stock_gamma_flip=95.0,
        skew_percentile=50.0,
        call_wall_reanchored_up=False,
        uoa_call_sweep_ladder=True,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=108.0,
        earnings_date=date(2026, 12, 20),
        quality=QUALITY,
        held_stage=held_stage,
        held_shares=held_shares,
        original_call_wall=106.0,
        new_call_wall=125.0,
        volume_breakout=True,
        old_wall_flipped_to_support=True,
        stage1_avg_cost=stage1_avg_cost,
        total_avg_cost=total_avg_cost,
        merged_stop_price=total_avg_cost,
    )


# ---------- 鐵律：只在浮盈時加碼 ----------
@PROFILES
def test_stage2_requires_gain_over_stage1_cost(profile: RegimeRiskProfile) -> None:
    inputs = _ch1_add(
        spot=110.0,
        held_stage=1,
        held_shares=profile.ch1_stage_shares[0],
        stage1_avg_cost=109.5,  # ×1.01 = 110.595 > 現價
    )
    r = c1.evaluate_channel1(inputs, _regime_a(profile), NOON, profile=profile)
    assert r.status == "VETOED" and r.target_shares == 0
    assert "1→2 鎖：現價須 ≥ 第一段均價 ×1.01 或 +0.5×ATR15" in r.reasons


@PROFILES
@pytest.mark.parametrize("avg", [112.0, 113.0])
def test_stage3_requires_spot_above_total_cost(
    profile: RegimeRiskProfile, avg: float
) -> None:
    inputs = _ch1_add(
        spot=112.0,
        held_stage=2,
        held_shares=sum(profile.ch1_stage_shares[:2]),
        total_avg_cost=avg,
    )
    r = c1.evaluate_channel1(inputs, _regime_a(profile), NOON, profile=profile)
    assert r.status == "VETOED" and r.target_shares == 0
    assert "2→3 鎖：現價須高於總均價（或均價缺失）" in r.reasons


@PROFILES
@pytest.mark.parametrize("spot", [99.0, 100.0])
def test_ch4_never_merges_into_ch1_without_gain(
    profile: RegimeRiskProfile, spot: float
) -> None:
    allowed, reasons = cg.can_merge_ch4_into_ch1(
        spot=spot,
        nav=100_000.0,
        regime=_regime_a(profile).regime,
        w=1.0,
        d3=1.0,
        avg_cost=100.0,
        single_name_cap_pct=15.0,
    )
    assert allowed is False
    assert reasons == ("現價未高於持倉均價，禁止併入 Tier 1",)


# ---------- 鐵律：時段、每日熔斷、停損後不反手 ----------
def _gate(
    kind: silence_gate.SignalKind,
    now: datetime,
    daily: silence_gate.DailyCounters,
) -> silence_gate.GateDecision:
    return silence_gate.evaluate_silence_gate(
        silence_gate.SignalRequest(priority="P1", kind=kind, symbol="NVDA"),
        now,
        SESSION,
        (),
        True,
        daily,
        None,
    )


@pytest.mark.parametrize("hour", [8, 16, 20])
def test_new_position_blocked_outside_regular_session(hour: int) -> None:
    now = datetime(2026, 12, 2, hour, 0, tzinfo=ET_TZ)
    decision = _gate("NEW_POSITION", now, silence_gate.DailyCounters(0, False))
    assert not decision.allowed
    assert "非正規交易時段" in decision.reasons


def test_daily_circuit_breaker_blocks_fourth_trade() -> None:
    decision = _gate("NEW_POSITION", NOON, silence_gate.DailyCounters(3, False))
    assert not decision.allowed
    assert "每日 3 筆熔斷" in decision.reasons


def test_long_stopout_blocks_minus3x_buy() -> None:
    decision = _gate("MINUS3X_BUY", NOON, silence_gate.DailyCounters(0, True))
    assert not decision.allowed
    assert "今日多單已停損，−3x 買入鎖定" in decision.reasons


# ---------- 鐵律：體制 B 不開 −3x ----------
@PROFILES
@pytest.mark.parametrize("spot", [9950.0, 9850.0])
def test_regime_b_never_allows_minus3x(profile: RegimeRiskProfile, spot: float) -> None:
    decision = router.route_regime(
        spot, 10000.0, 18.0, 0.95, False, guard_profile=profile
    )
    assert decision.regime == "B"
    assert decision.allow_minus3x is False


# ---------- 鐵律：零股不開 Covered Call ----------
@PROFILES
@pytest.mark.parametrize("catalyst", [True, False])
def test_ch4_never_allows_covered_call(
    profile: RegimeRiskProfile, catalyst: bool
) -> None:
    inputs = c4.Ch4Inputs(
        symbol="TEST",
        spot=200.0,
        nav=100_000.0,
        atr_15m=8.0,
        session_vwap=198.0,
        stock_gamma_flip=190.0,
        call_wall=220.0,
        near_pos_gex_invalidation_line=None,
        momentum=MomentumSnapshot(d=1.2, d_color="LightBlue", m15=0.4),
        max_pain=195.0,
        earnings_date=date(2027, 1, 20),
        quality=QUALITY,
        catalyst=c4.CatalystEvidence(tier1_bank_upgrade=catalyst),
        current_non_boxx_equity=0.0,
        core_index_equity=0.0,
        rolling_30d_mdd=-0.01,
        mdd_level="NORMAL",
    )
    r = c4.evaluate_channel4(
        inputs,
        _regime_a(profile),
        NOON,
        profile=profile,
        guard_profile=profile,
    )
    # 無催化劑時由路徑 A（日線動能）准入；兩條路徑皆受零股禁令約束
    assert r.status == "ENTRY", r.reasons
    assert r.allow_covered_call is False
    assert r.allow_inverse_3x is False


# ---------- 鐵律函式不得接受參數組 ----------
@pytest.mark.parametrize(
    "func",
    [
        silence_gate.evaluate_silence_gate,
        cg.can_merge_ch4_into_ch1,
        c1._check_stage2,
        c1._check_stage3,
        exits_hedge_cc.evaluate_cc_sell,
    ],
    ids=lambda f: f.__name__,
)
def test_iron_law_functions_take_no_profile(func: Callable[..., object]) -> None:
    parameters = inspect.signature(func).parameters
    assert not {"profile", "guard_profile"} & set(parameters)
