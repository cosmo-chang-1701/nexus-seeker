"""HY OAS 黃燈（CAUTION）強制保守：狀態機鎖定、5 日恢復、缺值與下游路由。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
import market_time
from database.mdd_guard_state import load_mdd_state
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis import regime_profile as rp
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    HyOasObservation,
    HyOasState,
    HyOasTier,
    classify_raw_tier,
    effective_throttle_tier,
    evaluate_hy_oas_throttle,
    resolve_throttle_caps,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import STATE_RED
from market_analysis.push_engine.router import _apply_hy_oas_overlay, route_regime
from services import downside_risk_service, mdd_guard_service
from tests.unit.test_hy_oas_service_wiring import _seed_nav

_D0 = date(2026, 12, 1)
_FLIP = 10000.0


def _obs(
    offset: int,
    hy: Optional[float],
    hy_1m: Optional[float],
    *,
    vts: float = 0.90,
) -> HyOasObservation:
    return HyOasObservation(
        hy_oas=hy,
        hy_oas_1m=hy_1m,
        ig_oas=95.0,
        ig_oas_1m=2.0,
        as_of_date=_D0 + timedelta(days=offset),
        vts_ratio=vts,
    )


def _caution_state() -> HyOasState:
    state = evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(0, 430.0, 10.0))
    state = evaluate_hy_oas_throttle(state, _obs(1, 430.0, 10.0))
    assert state.effective_tier == TIER_CAUTION
    return state


def _run(state: HyOasState, start: int, count: int, hy: float) -> HyOasState:
    for offset in range(start, start + count):
        state = evaluate_hy_oas_throttle(state, _obs(offset, hy, 10.0))
    return state


def test_confirmed_caution_locks_and_needs_five_recovery_days() -> None:
    state = _caution_state()
    assert state.hysteresis_locked is True

    for offset in range(2, 6):
        state = evaluate_hy_oas_throttle(state, _obs(offset, 390.0, 10.0))
        assert state.effective_tier == TIER_CAUTION
        assert state.hysteresis_locked is True
        assert state.recovery_streak_days == offset - 1
        assert resolve_throttle_caps(state).flag_withdraw_core_to_boxx is False
    state = evaluate_hy_oas_throttle(state, _obs(6, 390.0, 10.0))
    assert state.effective_tier == TIER_NORMAL
    assert state.hysteresis_locked is False


def test_one_month_change_of_40_resets_caution_recovery() -> None:
    state = _run(_caution_state(), 2, 3, 390.0)
    assert state.recovery_streak_days == 3
    state = evaluate_hy_oas_throttle(state, _obs(5, 390.0, 40.0))
    assert state.effective_tier == TIER_CAUTION
    assert state.hysteresis_locked is True
    assert state.recovery_streak_days == 0


def test_recovered_but_still_caution_holds_at_five_until_normal() -> None:
    state = _run(_caution_state(), 2, 7, 422.0)
    assert state.effective_tier == TIER_CAUTION
    assert state.hysteresis_locked is True
    assert state.recovery_streak_days == 5

    released = evaluate_hy_oas_throttle(state, _obs(9, 390.0, 10.0))
    assert released.effective_tier == TIER_NORMAL
    assert released.hysteresis_locked is False

    broken = evaluate_hy_oas_throttle(state, _obs(9, 430.0, 10.0))
    assert broken.recovery_streak_days == 0


def test_reduce_steps_down_to_locked_caution_after_five_days() -> None:
    state = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(0, 460.0, 80.0, vts=1.05)
    )
    state = _run(state, 1, 4, 422.0)
    assert state.effective_tier == TIER_REDUCE
    state = _run(state, 5, 1, 422.0)
    assert state.effective_tier == TIER_CAUTION
    assert state.hysteresis_locked is True


@pytest.mark.parametrize("same_day", [False, True])
def test_legacy_unlocked_caution_row_is_treated_as_locked(same_day: bool) -> None:
    legacy = replace(_caution_state(), hysteresis_locked=False, recovery_streak_days=3)
    offset = 1 if same_day else 2
    state = evaluate_hy_oas_throttle(legacy, _obs(offset, 390.0, 10.0))
    assert state.effective_tier == TIER_CAUTION
    assert state.hysteresis_locked is True
    assert state.recovery_streak_days == (0 if same_day else 1)


@pytest.mark.parametrize("missing", [None, float("nan")])
def test_missing_1m_is_not_green(missing: Optional[float]) -> None:
    assert classify_raw_tier(320.0, missing) is None
    assert classify_raw_tier(460.0, missing) == TIER_REDUCE


@pytest.mark.parametrize("missing", [None, float("nan")])
def test_missing_1m_resets_recovery_while_locked(missing: Optional[float]) -> None:
    state = _run(_caution_state(), 2, 3, 390.0)
    after = evaluate_hy_oas_throttle(state, _obs(5, 320.0, missing))
    assert after.effective_tier == TIER_CAUTION
    assert after.hysteresis_locked is True
    assert after.recovery_streak_days == 0
    # 同一觀測日的缺值重抓不得洗掉已累計的天數
    assert evaluate_hy_oas_throttle(state, _obs(4, 320.0, missing)) == state


def test_missing_1m_keeps_previous_normal_state() -> None:
    assert (
        evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(0, 320.0, None))
        == INITIAL_HY_OAS_STATE
    )


def test_effective_tier_keeps_locked_caution() -> None:
    assert effective_throttle_tier(TIER_CAUTION, True) == TIER_CAUTION
    assert effective_throttle_tier(TIER_NORMAL, True) == TIER_REDUCE
    assert effective_throttle_tier(None, True) == TIER_REDUCE


@pytest.mark.parametrize("locked", [False, True])
def test_router_caution_blocks_aggressive_equity_only(locked: bool) -> None:
    spot = _FLIP * 1.02
    normal = route_regime(spot, _FLIP, 15.0, 0.90, False, hy_oas_tier=TIER_NORMAL)
    caution = route_regime(
        spot,
        _FLIP,
        15.0,
        0.90,
        False,
        hy_oas_tier=TIER_CAUTION,
        hy_oas_hysteresis_locked=locked,
    )
    assert caution.unlock_aggressive_equity is False
    assert caution.unlock_full_cc is normal.unlock_full_cc
    assert caution.allow_channel1 is normal.allow_channel1
    assert caution.allow_channel4 is normal.allow_channel4
    assert any("HY OAS" in reason for reason in caution.reasons)


@pytest.mark.parametrize("vts", [1.05, None])
def test_overlay_caution_blocks_channel4_on_inverted_or_unknown_vts(
    vts: Optional[float],
) -> None:
    base = route_regime(_FLIP * 1.02, _FLIP, 15.0, 0.90, False)
    assert base.allow_channel4 is True
    decision = _apply_hy_oas_overlay(
        base,
        vts_ratio=vts,
        hy_oas_tier=TIER_CAUTION,
        hy_oas_hysteresis_locked=True,
    )
    assert decision.allow_channel4 is False


def _aggressive() -> rp.ProfileSelectorState:
    return replace(
        rp.INITIAL_SELECTOR_STATE,
        entry_profile="AGGRESSIVE",
        guard_profile="AGGRESSIVE",
    )


def _profile_obs(
    day: int,
    *,
    tier: HyOasTier = TIER_CAUTION,
    last_dd: float = -0.08,
    regime: str = "A",
    buffer_pct: float = 2.0,
    mdd_state: str = "NORMAL",
    vts: Optional[float] = 0.90,
) -> rp.ProfileObservation:
    return rp.ProfileObservation(
        trade_date=date(2026, 3, day),
        regime=regime,
        spx_buffer_pct=buffer_pct,
        # 黃燈時路由疊加必定為 False
        unlock_aggressive_equity=tier == TIER_NORMAL,
        mdd_state=mdd_state,
        last_dd=last_dd,
        unlock_full_cc=True,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=tier != TIER_NORMAL,
        vts_ratio=vts,
    )


def _select(
    state: rp.ProfileSelectorState,
    obs: rp.ProfileObservation,
    mode: str = rp.PROFILE_MODE_AUTO,
) -> rp.ProfileSelectorState:
    return rp.select_regime_profile(
        state, obs, mode=mode, is_trading_day=lambda d: d.weekday() < 5
    )


@pytest.mark.parametrize("last_dd", [-0.08, -0.03])
def test_caution_only_downgrade_never_changes_guard(last_dd: float) -> None:
    state = _aggressive()
    for day in (5, 6):
        state = _select(state, _profile_obs(day, last_dd=last_dd))
        assert state.entry_profile == "CONSERVATIVE"
        assert state.guard_profile == "AGGRESSIVE"
        assert state.reason_code == rp.REASON_HY_OAS_LOCKED

    effective = rp.effective_entry_profile(
        state,
        mode=rp.PROFILE_MODE_AUTO,
        live_regime="A",
        live_unlock_aggressive_equity=True,
        hy_oas_tier=TIER_CAUTION,
    )
    assert effective is rp.REGIME_PROFILE_CONSERVATIVE


def test_guard_survives_debounce_after_caution_ends() -> None:
    state = _select(_aggressive(), _profile_obs(5, last_dd=-0.03))
    for day in (6, 9):
        state = _select(state, _profile_obs(day, tier=TIER_NORMAL, last_dd=-0.03))
        assert state.entry_profile == "CONSERVATIVE"
        assert state.guard_profile == "AGGRESSIVE"
        assert state.reason_code == rp.REASON_HY_CAUTION_CARRY
    state = _select(state, _profile_obs(10, tier=TIER_NORMAL, last_dd=-0.03))
    assert state.entry_profile == "AGGRESSIVE"
    assert state.guard_profile == "AGGRESSIVE"


@pytest.mark.parametrize(
    ("overrides", "mode"),
    [
        ({"regime": "B"}, rp.PROFILE_MODE_AUTO),
        ({"buffer_pct": 0.5}, rp.PROFILE_MODE_AUTO),
        ({}, rp.PROFILE_MODE_LOCKED),
    ],
)
def test_independent_reason_still_releases_guard_under_caution(
    overrides: dict[str, Any], mode: str
) -> None:
    state = _select(
        _aggressive(), _profile_obs(5, last_dd=-0.03, **overrides), mode=mode
    )
    assert state.guard_profile == "CONSERVATIVE"


@pytest.mark.parametrize(
    ("vts", "last_dd", "guard", "reason"),
    [
        (1.05, -0.03, "CONSERVATIVE", rp.REASON_HY_OAS_LOCKED),
        (1.05, -0.08, "AGGRESSIVE", rp.REASON_GUARD_HOLD),
        (None, -0.03, "CONSERVATIVE", rp.REASON_HY_OAS_LOCKED),
        (float("nan"), -0.03, "CONSERVATIVE", rp.REASON_HY_OAS_LOCKED),
        (None, -0.08, "AGGRESSIVE", rp.REASON_GUARD_HOLD),
        (0.90, -0.03, "AGGRESSIVE", rp.REASON_HY_OAS_LOCKED),
    ],
)
def test_vts_inversion_is_independent_release_reason_under_caution(
    vts: Optional[float], last_dd: float, guard: str, reason: str
) -> None:
    state = _select(_aggressive(), _profile_obs(5, last_dd=last_dd, vts=vts))
    assert state.entry_profile == "CONSERVATIVE"
    assert state.guard_profile == guard
    assert state.reason_code == reason


@pytest.mark.parametrize(
    ("tier", "regime", "mode"),
    [
        (TIER_NORMAL, "B", rp.PROFILE_MODE_AUTO),
        (TIER_REDUCE, "A", rp.PROFILE_MODE_AUTO),
        (TIER_NORMAL, "A", rp.PROFILE_MODE_LOCKED),
    ],
)
def test_caution_carry_state_is_still_releasable(
    tier: HyOasTier, regime: str, mode: str
) -> None:
    carried = replace(
        _aggressive(),
        entry_profile="CONSERVATIVE",
        reason_code=rp.REASON_HY_CAUTION_CARRY,
    )
    state = _select(
        carried,
        _profile_obs(5, tier=tier, regime=regime, last_dd=-0.03),
        mode=mode,
    )
    assert state.guard_profile == "CONSERVATIVE"


@pytest.mark.asyncio
@pytest.mark.parametrize("vts", [1.05, 0.90, None])
async def test_fetch_regime_observation_passes_raw_vts(vts: Optional[float]) -> None:
    inputs = (
        None
        if vts is None
        else MarketRegimeInputs(
            regime="A",
            vix=15.0,
            vts_ratio=vts,
            spy_spot=612.0,
            gamma_flip=600.0,
            computed_at=0.0,
        )
    )
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
    ):
        observation = await mdd_guard_service._fetch_regime_observation(
            hy_oas_tier=TIER_CAUTION, hy_oas_hysteresis_locked=True
        )
    assert observation.vts_ratio == vts
    assert observation.unlock_aggressive_equity is not True


@pytest.mark.asyncio
async def test_mdd_eod_job_caution_does_not_create_red_at_conservative_red_line(
    db_conn: Any,
) -> None:
    uid = 905777
    days = [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
    db_conn.execute("DELETE FROM regime_profile_state WHERE user_id = ?", (uid,))
    db_conn.execute("DELETE FROM portfolio_nav_daily WHERE user_id = ?", (uid,))
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (uid,))
    db_conn.commit()
    database.upsert_user_config(uid, regime_profile_mode=rp.PROFILE_MODE_AUTO)
    await save_profile_state(uid, replace(_aggressive(), reason_code="ACTIVE"))
    _seed_nav(db_conn, dict(zip(days, (0.0, -0.03, -0.095))), uid=uid)

    caution = replace(
        INITIAL_HY_OAS_STATE, effective_tier=TIER_CAUTION, hysteresis_locked=True
    )
    bot = MagicMock()
    bot._is_leader_instance = True
    inputs = MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.90,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=0.0,
    )
    with (
        patch.object(
            mdd_guard_service,
            "refresh_and_evaluate_hy_oas",
            AsyncMock(return_value=caution),
        ),
        patch.object(mdd_guard_service, "notify", AsyncMock(return_value=True)),
        patch.object(
            downside_risk_service, "get_users_with_positions", return_value=[uid]
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
    ):
        await mdd_guard_service.run_mdd_eod_job(bot, days[1])
        selector = load_profile_state(uid)
        assert selector is not None
        assert selector.entry_profile == "CONSERVATIVE"
        assert selector.guard_profile == "AGGRESSIVE"
        await mdd_guard_service.run_mdd_eod_job(bot, days[2])

    mdd = load_mdd_state(uid)
    assert mdd is not None
    assert mdd.state != STATE_RED
