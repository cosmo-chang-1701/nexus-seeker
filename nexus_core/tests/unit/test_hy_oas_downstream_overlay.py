"""HY OAS 三段式曝險節流閥下游疊加單元測試（體制、資金、+2x、通道 4、/x 防護）。"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import pytest

from market_analysis import regime_profile as rp
from market_analysis import x_guards as xg
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    HedgePosition,
    evaluate_plus2x_boost,
    evaluate_plus2x_exit,
)
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    tier_badge,
)
from market_analysis.push_engine.capital_guard import (
    available_equity_budget,
    compute_ch4_shares,
    compute_core_parking_plan,
    evaluate_core_rotation,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    Ch4PathCInputs,
    evaluate_channel4,
    evaluate_channel4_path_c,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import (
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_TIME_STOP,
    DataQuality,
    MomentumSnapshot,
)
from market_analysis.push_engine.exits_positions import (
    evaluate_ch4_regime_or_mdd_exit,
    evaluate_ch4_time_stop,
)
from market_analysis.push_engine.router import route_regime
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs

FLIP = 10000.0
NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
MON = date(2026, 3, 2)
TUE = date(2026, 3, 3)
WED = date(2026, 3, 4)
THU = date(2026, 3, 5)


def _spot(buffer_pct: float) -> float:
    return FLIP * (1.0 + buffer_pct / 100.0)


def _weekday(d: date) -> bool:
    return d.weekday() < 5


def _rp_obs(
    day: date,
    *,
    last_dd: float = -0.01,
    mdd_state: str = "NORMAL",
    regime: str = "A",
    hy_oas_tier: HyOasTier | None = None,
    hy_oas_hysteresis_locked: bool = False,
) -> rp.ProfileObservation:
    return rp.ProfileObservation(
        trade_date=day,
        regime=regime,
        spx_buffer_pct=2.0,
        unlock_aggressive_equity=True,
        mdd_state=mdd_state,
        last_dd=last_dd,
        unlock_full_cc=True,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
    )


def _aggressive_selector_state() -> rp.ProfileSelectorState:
    state = rp.INITIAL_SELECTOR_STATE
    for day in (MON, TUE, WED):
        state = rp.select_regime_profile(
            state,
            _rp_obs(day),
            mode=rp.PROFILE_MODE_AUTO,
            is_trading_day=_weekday,
        )
    assert state.entry_profile == "AGGRESSIVE"
    assert state.guard_profile == "AGGRESSIVE"
    return state


def _path_c_inputs(**overrides: Any) -> Ch4PathCInputs:
    defaults: dict[str, Any] = {
        "symbol": "NVDA",
        "spot": 500.0,
        "nav": 100_000.0,
        "atr_15m": 2.0,
        "session_vwap": 498.0,
        "stock_gamma_flip": 490.0,
        "near_pos_gex_invalidation_line": None,
        "momentum": MomentumSnapshot(m65=0.5, m15=0.4),
        "max_pain": 480.0,
        "quality": DataQuality(False, False, 5.0, True),
        "ex_weekly_call_wall": 530.0,
        "days_since_t0": 0,
        "t0_gap_pct": 5.0,
        "double_beat": True,
        "guidance_raised": True,
        "iv_crush_pct": 25.0,
        "ivr": None,
        "orb60_high": 495.0,
        "t0_body_mid": 480.0,
        "rvol_15m": 1.5,
        "has_new_uoa": False,
        "new_uoa_min_dte": None,
        "current_non_boxx_equity": 0.0,
        "core_index_equity": 0.0,
        "rolling_30d_mdd": -0.01,
        "mdd_level": "NORMAL",
    }
    defaults.update(overrides)
    return Ch4PathCInputs(**defaults)


def _hy_state(
    tier: HyOasTier,
    *,
    locked: bool = False,
    pending: HyOasTier | None = None,
    breach_days: int = 0,
    recovery_days: int = 0,
) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=pending,
        consecutive_breach_days=breach_days,
        hysteresis_locked=locked,
        recovery_streak_days=recovery_days,
        last_fred_date=date(2026, 12, 15),
        hy_oas=460.0 if tier != TIER_NORMAL else 350.0,
        hy_oas_1m=80.0 if tier != TIER_NORMAL else 10.0,
        ig_oas=110.0,
        ig_oas_1m=18.0,
        hy_ig_spread=350.0,
        hy_ig_spread_1m=62.0,
    )


# ── 1. regime_profile.py ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tier", "locked"),
    [
        (TIER_REDUCE, False),
        (TIER_SYSTEMIC, False),
        (TIER_NORMAL, True),
        (None, True),
    ],
)
def test_regime_profile_hy_oas_lock_forces_conservative_and_disables_guard_hold(
    tier: HyOasTier | None, locked: bool
) -> None:
    agg = _aggressive_selector_state()
    # 即使在回撤 -7%（原本會觸發 REASON_GUARD_HOLD 保留 AGGRESSIVE guard），HY OAS 鎖定仍強制雙雙鎖回 CONSERVATIVE
    downgraded = rp.select_regime_profile(
        agg,
        _rp_obs(
            THU,
            last_dd=-0.07,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        ),
        mode=rp.PROFILE_MODE_AUTO,
        is_trading_day=_weekday,
    )
    assert downgraded.entry_profile == "CONSERVATIVE"
    assert downgraded.guard_profile == "CONSERVATIVE"
    assert downgraded.upgrade_streak == 0
    assert downgraded.reason_code == rp.REASON_HY_OAS_LOCKED
    assert "HY OAS" in rp.reason_text(downgraded)

    guard = rp.guard_profile_of(downgraded)
    assert guard is rp.REGIME_PROFILE_CONSERVATIVE
    assert guard.mdd_design_target_dd == pytest.approx(-0.100)
    assert guard.mdd_yellow_dd == pytest.approx(-0.065)
    assert guard.mdd_red_dd == pytest.approx(-0.090)

    # 即時評估函式也強制返回 CONSERVATIVE
    eff = rp.effective_entry_profile(
        agg,
        mode=rp.PROFILE_MODE_AUTO,
        live_regime="A",
        live_unlock_aggressive_equity=True,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=locked,
    )
    assert eff is rp.REGIME_PROFILE_CONSERVATIVE


def test_regime_profile_normal_does_not_trigger_hy_oas_lock() -> None:
    agg = _aggressive_selector_state()
    for tier in (None, TIER_NORMAL):
        kept = rp.select_regime_profile(
            agg,
            _rp_obs(THU, hy_oas_tier=tier, hy_oas_hysteresis_locked=False),
            mode=rp.PROFILE_MODE_AUTO,
            is_trading_day=_weekday,
        )
        assert kept.entry_profile == "AGGRESSIVE"
        assert kept.guard_profile == "AGGRESSIVE"


# ── 2. router.py ────────────────────────────────────────────────────────


def test_router_hy_oas_overlay_reduce_and_systemic() -> None:
    # NORMAL 保持既有體制 A 路由；CAUTION 僅收掉積極權益解鎖
    a_norm = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False, hy_oas_tier=TIER_NORMAL)
    assert a_norm.regime == "A"
    assert a_norm.unlock_aggressive_equity is True
    assert a_norm.allow_channel1 is True
    assert a_norm.allow_channel4 is True
    assert a_norm.hy_oas_tier == TIER_NORMAL
    assert a_norm.suspected_regime_c is False

    a_caut = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False, hy_oas_tier=TIER_CAUTION)
    assert a_caut.hy_oas_tier == TIER_CAUTION
    assert a_caut.unlock_aggressive_equity is False
    assert a_caut.allow_channel4 is True
    assert a_caut.suspected_regime_c is False

    # REDUCE / hysteresis_locked：鎖定 unlock_aggressive_equity，VTS <= 1.00 時仍許 Ch4、VTS > 1.00 或未知時封鎖 Ch4
    a_red_ok = route_regime(
        _spot(2.0), FLIP, 15.0, 0.95, False, hy_oas_tier=TIER_REDUCE
    )
    assert a_red_ok.regime == "A"
    assert a_red_ok.unlock_aggressive_equity is False
    assert a_red_ok.allow_channel1 is True
    assert a_red_ok.allow_channel4 is True
    assert a_red_ok.hy_oas_tier == TIER_REDUCE
    assert a_red_ok.suspected_regime_c is False
    assert any("HY OAS" in r for r in a_red_ok.reasons)

    a_locked_vts_high = route_regime(
        _spot(2.0),
        FLIP,
        15.0,
        1.05,
        False,
        hy_oas_tier=TIER_NORMAL,
        hy_oas_hysteresis_locked=True,
    )
    assert a_locked_vts_high.hy_oas_tier == TIER_REDUCE
    assert a_locked_vts_high.unlock_aggressive_equity is False
    assert a_locked_vts_high.allow_channel4 is False

    a_red_vts_none = route_regime(
        _spot(2.0), FLIP, 15.0, None, False, hy_oas_tier=TIER_REDUCE
    )
    assert a_red_vts_none.allow_channel4 is False

    # SYSTEMIC：封鎖通道 1/2/3/4、關閉積極權益、標記 suspected_regime_c=True，保留原體制標籤
    sys_a = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False, hy_oas_tier=TIER_SYSTEMIC)
    assert sys_a.regime == "A"
    assert sys_a.allow_channel1 is False
    assert sys_a.allow_channel2 is False
    assert sys_a.allow_channel3 is False
    assert sys_a.allow_channel4 is False
    assert sys_a.unlock_aggressive_equity is False
    assert sys_a.suspected_regime_c is True
    assert sys_a.hy_oas_tier == TIER_SYSTEMIC

    sys_b = route_regime(
        _spot(-1.5), FLIP, 18.0, 0.95, False, hy_oas_tier=TIER_SYSTEMIC
    )
    assert sys_b.regime == "B"
    assert sys_b.allow_channel2 is False
    assert sys_b.allow_channel3 is False
    assert sys_b.allow_channel4 is False
    assert sys_b.ch4_reduced_sizing is False
    assert sys_b.suspected_regime_c is True

    # 體制 C 不因 HY OAS 覆蓋而改變；−3x／反向 ETF 一律不建議
    sys_c = route_regime(
        _spot(-1.5), FLIP, 25.0, 1.15, False, hy_oas_tier=TIER_SYSTEMIC
    )
    assert sys_c.regime == "C"
    assert sys_c.allow_minus3x is False
    assert sys_c.allow_inverse_etf is False
    assert sys_c.suspected_regime_c is True


# ── 3. capital_guard.py ─────────────────────────────────────────────────


def test_capital_guard_available_budget_and_ch4_shares_caps() -> None:
    # REDUCE 強制套用保守上限（A <= 60% 即 BOXX >= 40%；B <= 25% 即 BOXX >= 75%），忽略擴張版
    b_a = available_equity_budget(
        "A",
        100_000.0,
        20_000.0,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        core_index_equity=20_000.0,
        hy_oas_tier=TIER_REDUCE,
    )
    assert b_a == pytest.approx(60_000.0)  # 核心 20% 扣除後衛星為 0，餘 60%

    b_b = available_equity_budget(
        "B",
        100_000.0,
        10_000.0,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        core_index_equity=0.0,
        hy_oas_hysteresis_locked=True,
    )
    assert b_b == pytest.approx(15_000.0)  # 25% - 10% = 15%

    # SYSTEMIC 歸零（禁止所有新多單），但無效輸入仍 fail-closed 回 None
    assert (
        available_equity_budget(
            "A",
            100_000.0,
            0.0,
            profile=rp.REGIME_PROFILE_AGGRESSIVE,
            core_index_equity=0.0,
            hy_oas_tier=TIER_SYSTEMIC,
        )
        == 0.0
    )
    assert (
        available_equity_budget(
            "A", None, 0.0, core_index_equity=0.0, hy_oas_tier=TIER_SYSTEMIC
        )
        is None
    )

    # compute_ch4_shares：CAUTION / REDUCE / hysteresis_locked 強制 <= 6.0% 名目 / 0.30% 風險
    for tier, locked in (
        (TIER_CAUTION, False),
        (TIER_REDUCE, False),
        (TIER_NORMAL, True),
    ):
        # 緊停損（1% 寬度）：名目上限 6% ($6,000 / $200 = 30 股)，而非擴張版 10% (50 股)
        tight = compute_ch4_shares(
            100_000.0,
            200.0,
            198.0,
            50_000.0,
            profile=rp.REGIME_PROFILE_AGGRESSIVE,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert not tight.abandoned and tight.shares == 30
        assert tight.nominal_pct_nav <= 6.0 + 1e-9

        # 寬停損（8% 寬度）：風險上限 0.30% ($300 / $16 = 18 股)，而非擴張版 0.60% (37 股)
        wide = compute_ch4_shares(
            100_000.0,
            200.0,
            184.0,
            50_000.0,
            profile=rp.REGIME_PROFILE_AGGRESSIVE,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert not wide.abandoned and wide.shares == 18
        assert wide.risk_pct_nav <= 0.30 + 1e-9

    # SYSTEMIC fail-closed 放棄
    sys_ch4 = compute_ch4_shares(
        100_000.0,
        200.0,
        198.0,
        50_000.0,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        hy_oas_tier=TIER_SYSTEMIC,
    )
    assert sys_ch4.abandoned is True
    assert sys_ch4.shares == 0
    assert any("系統性壓力" in r for r in sys_ch4.reasons)


def test_core_parking_and_rotation_under_caution_reduce_systemic() -> None:
    # CAUTION 附 nav：core_index_value + parkable_amount 上限 <= 60% nav，餘額泊入 BOXX
    caution_with_nav = compute_core_parking_plan(
        "A",
        spx_buffer_pct=1.0,
        vts_ratio=0.90,
        boxx_value=67_000.0,
        cash=13_000.0,
        core_index_value=20_000.0,
        nav=100_000.0,
        hy_oas_tier=TIER_CAUTION,
    )
    assert caution_with_nav.allowed is True
    assert caution_with_nav.parkable_amount == pytest.approx(40_000.0)
    assert caution_with_nav.remaining_cash_buffer == pytest.approx(40_000.0)
    assert "50%–60%" in caution_with_nav.reasons[0]

    # CAUTION 省略 nav：以 core_index_value + base_parkable 的 60% 為上限
    caution_no_nav = compute_core_parking_plan(
        "A",
        spx_buffer_pct=1.0,
        vts_ratio=0.90,
        boxx_value=87_000.0,
        cash=13_000.0,
        core_index_value=0.0,
        hy_oas_tier=TIER_CAUTION,
    )
    assert caution_no_nav.allowed is True
    assert caution_no_nav.parkable_amount == pytest.approx(52_200.0)

    # CAUTION 若既已滿 60% 上限，不得再加碼核心
    caution_full = compute_core_parking_plan(
        "A",
        spx_buffer_pct=1.0,
        vts_ratio=0.90,
        boxx_value=30_000.0,
        cash=10_000.0,
        core_index_value=60_000.0,
        nav=100_000.0,
        hy_oas_tier=TIER_CAUTION,
    )
    assert caution_full.allowed is False
    assert caution_full.parkable_amount == 0.0

    # CAUTION 無效 nav fail-closed
    assert (
        compute_core_parking_plan(
            "A",
            spx_buffer_pct=1.0,
            vts_ratio=0.90,
            boxx_value=50_000.0,
            cash=10_000.0,
            nav=math.nan,
            hy_oas_tier=TIER_CAUTION,
        ).allowed
        is False
    )

    # REDUCE / SYSTEMIC / hysteresis_locked 禁止泊入核心，且有核心部位時強制 CORE_TO_BOXX（即使維持體制 A）
    for tier, locked in (
        (TIER_REDUCE, False),
        (TIER_SYSTEMIC, False),
        (TIER_NORMAL, True),
    ):
        plan = compute_core_parking_plan(
            "A",
            spx_buffer_pct=1.5,
            vts_ratio=0.90,
            boxx_value=50_000.0,
            cash=10_000.0,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert plan.allowed is False and plan.parkable_amount == 0.0

        rot_a_to_a = evaluate_core_rotation(
            "A",
            "A",
            spx_buffer_pct=1.5,
            vts_ratio=0.90,
            boxx_value=50_000.0,
            cash=10_000.0,
            core_index_value=35_000.0,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert rot_a_to_a.direction == "CORE_TO_BOXX"
        assert rot_a_to_a.amount == pytest.approx(35_000.0)
        assert rot_a_to_a.target_symbols == ("BOXX",)
        assert "撤出 SPY／QQQ 轉回 BOXX" in rot_a_to_a.reasons[0]

        # 即使 B -> A 也絕不發出 BOXX_TO_CORE
        rot_b_to_a = evaluate_core_rotation(
            "B",
            "A",
            spx_buffer_pct=1.5,
            vts_ratio=0.90,
            boxx_value=60_000.0,
            cash=10_000.0,
            core_index_value=0.0,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert rot_b_to_a.direction == "NONE"

    # CAUTION 下 B -> A 轉泊受 nav 60% 上限節流
    rot_caution = evaluate_core_rotation(
        "B",
        "A",
        spx_buffer_pct=1.5,
        vts_ratio=0.90,
        boxx_value=67_000.0,
        cash=13_000.0,
        core_index_value=20_000.0,
        nav=100_000.0,
        hy_oas_tier=TIER_CAUTION,
    )
    assert rot_caution.direction == "BOXX_TO_CORE"
    assert rot_caution.amount == pytest.approx(40_000.0)


# ── 4. regime_hedge_sizing.py ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("tier", "locked"),
    [
        (TIER_CAUTION, False),
        (TIER_REDUCE, False),
        (TIER_SYSTEMIC, False),
        (TIER_NORMAL, True),
    ],
)
def test_plus2x_boost_rejected_and_exit_triggered_under_hy_oas_throttle(
    tier: HyOasTier, locked: bool
) -> None:
    boost = evaluate_plus2x_boost(
        "QLD",
        nav=100_000.0,
        target_value=20_000.0,
        current_plus2x_value=0.0,
        positions=[HedgePosition("SPY", 50_000.0)],
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        regime="A",
        spx_buffer_pct=2.0,
        vts_ratio=0.88,
        has_stop_market=True,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=locked,
    )
    assert boost.allowed is False
    assert boost.approved_value == 0.0
    assert boost.max_allowed_value == 0.0
    assert any(
        "+2x ETF（QLD／SSO）上限收斂至 0%，鎖定純 1.0x Beta" in r for r in boost.reasons
    )

    ex = evaluate_plus2x_exit(
        "SSO",
        holding_trading_days=2,
        regime="A",
        spx_buffer_pct=2.0,
        vts_ratio=0.88,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=locked,
    )
    assert ex.should_exit is True
    assert any("退出 +2x ETF（QLD／SSO）" in r for r in ex.reasons)


# ── 5. channel4_catalyst_rebound.py ─────────────────────────────────────


def test_channel4_and_path_c_hy_oas_caps_and_systemic_block() -> None:
    reg_a = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False)

    # SYSTEMIC：標準與路徑 C 皆 BLOCKED
    sys_ev = evaluate_channel4(
        base_ch4_inputs(),
        reg_a,
        NOW_ET,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        guard_profile=rp.REGIME_PROFILE_AGGRESSIVE,
        hy_oas_tier=TIER_SYSTEMIC,
    )
    assert sys_ev.status == "BLOCKED"
    assert any("系統性壓力" in r for r in sys_ev.reasons)

    sys_c = evaluate_channel4_path_c(
        _path_c_inputs(),
        reg_a,
        NOW_ET,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        guard_profile=rp.REGIME_PROFILE_AGGRESSIVE,
        hy_oas_tier=TIER_SYSTEMIC,
    )
    assert sys_c.status == "BLOCKED"

    # CAUTION / REDUCE / hysteresis_locked：即使傳入 AGGRESSIVE，仍收斂為 <= 6.0% 名目 / 0.30% 風險
    for tier, locked in (
        (TIER_CAUTION, False),
        (TIER_REDUCE, False),
        (TIER_NORMAL, True),
    ):
        ev = evaluate_channel4(
            base_ch4_inputs(atr_15m=2.0),  # 停損 2.5% -> 名目綁定 6.0% (30 股)
            reg_a,
            NOW_ET,
            profile=rp.REGIME_PROFILE_AGGRESSIVE,
            guard_profile=rp.REGIME_PROFILE_AGGRESSIVE,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert ev.status == "ENTRY"
        assert ev.target_shares == 30
        assert ev.target_capital_pct is not None and ev.target_capital_pct <= 6.0 + 1e-9
        assert ev.max_loss_pct_nav is not None and ev.max_loss_pct_nav <= 0.30 + 1e-9
        assert any("HY OAS" in n for n in ev.notes)

        ev_c = evaluate_channel4_path_c(
            _path_c_inputs(),
            reg_a,
            NOW_ET,
            profile=rp.REGIME_PROFILE_AGGRESSIVE,
            guard_profile=rp.REGIME_PROFILE_AGGRESSIVE,
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
        )
        assert ev_c.status == "ENTRY"
        assert (
            ev_c.target_capital_pct is not None
            and ev_c.target_capital_pct <= 6.0 + 1e-9
        )
        assert (
            ev_c.max_loss_pct_nav is not None and ev_c.max_loss_pct_nav <= 0.30 + 1e-9
        )
        assert any("HY OAS" in n for n in ev_c.notes)


# ── 6. exits_positions.py ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tier", "locked"),
    [
        (TIER_CAUTION, False),
        (TIER_REDUCE, False),
        (TIER_SYSTEMIC, False),
        (TIER_NORMAL, True),
    ],
)
def test_exits_ch4_time_stop_t3_convergence_and_winner_protection(
    tier: HyOasTier, locked: bool
) -> None:
    # 未保本：即使擴張組（原本 T+4），仍於 T+3 收斂觸發時間停損
    unlocked = evaluate_ch4_time_stop(
        "NVDA",
        3,
        broke_resistance=False,
        breakeven_locked=False,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=locked,
    )
    assert unlocked.should_act is True
    assert unlocked.action == CH4_ACTION_TIME_STOP
    assert unlocked.schedule_next_day is True
    assert "T+3" in unlocked.reasons[0]

    # 已鎖保本贏家：取消時間停損，維持 Session VWAP / 10MA 移動止盈
    winner = evaluate_ch4_time_stop(
        "NVDA",
        5,
        broke_resistance=False,
        breakeven_locked=False,
        profile=rp.REGIME_PROFILE_AGGRESSIVE,
        entry_price=100.0,
        current_price=104.0,
        current_stop_price=100.20,
        hy_oas_tier=tier,
        hy_oas_hysteresis_locked=locked,
    )
    assert winner.should_act is False
    assert winner.schedule_next_day is False
    assert "Session VWAP" in winner.reasons[0] and "10MA" in winner.reasons[0]


def test_exits_ch4_caution_reduce_never_market_liquidate_and_never_weaken_c_mdd() -> (
    None
):
    reg_a = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False)
    reg_c = route_regime(_spot(-1.5), FLIP, 25.0, 1.15, False)

    # CAUTION / REDUCE / hysteresis_locked 不得對 Ch4（特別是已鎖保本贏家）發動市價強平
    for tier, locked in (
        (TIER_CAUTION, False),
        (TIER_REDUCE, False),
        (TIER_NORMAL, True),
    ):
        hold = evaluate_ch4_regime_or_mdd_exit(
            "NVDA",
            reg_a,
            rolling_30d_mdd=-0.01,
            mdd_level="NORMAL",
            hy_oas_tier=tier,
            hy_oas_hysteresis_locked=locked,
            breakeven_locked=False,
            entry_price=100.0,
            current_price=104.0,
            current_stop_price=100.20,
        )
        assert hold.should_act is False
        assert "Session VWAP" in hold.reasons[0] and "10MA" in hold.reasons[0]

    # 鐵律不削弱：體制 C 或 MDD 守門觸發時，即使已鎖保本且處於 CAUTION/REDUCE 仍立即強平
    liq_c = evaluate_ch4_regime_or_mdd_exit(
        "NVDA",
        reg_c,
        hy_oas_tier=TIER_CAUTION,
        breakeven_locked=True,
    )
    assert liq_c.should_act is True and liq_c.action == CH4_ACTION_LIQUIDATE

    liq_mdd = evaluate_ch4_regime_or_mdd_exit(
        "NVDA",
        reg_a,
        rolling_30d_mdd=-0.07,
        mdd_level="YELLOW_COOLDOWN",
        hy_oas_tier=TIER_REDUCE,
        breakeven_locked=True,
    )
    assert liq_mdd.should_act is True and liq_mdd.action == CH4_ACTION_LIQUIDATE


# ── 7. x_guards.py ──────────────────────────────────────────────────────


def test_x_guards_macro_state_hy_oas_badge_and_systemic_override() -> None:
    dec_a = route_regime(_spot(2.0), FLIP, 15.0, 0.90, False)

    # 連 1 日預警
    s_pending = _hy_state(TIER_NORMAL, pending=TIER_CAUTION, breach_days=1)
    m_pending = xg.macro_state_from_decision(
        dec_a,
        vix=15.0,
        vts_ratio=0.90,
        mdd_known=True,
        hy_oas_state=s_pending,
    )
    assert f"｜HY OAS {tier_badge(TIER_NORMAL)}" in m_pending.detail_label
    assert "連 1 日預警" in m_pending.detail_label
    assert xg.macro_override_active(m_pending) is False

    # REDUCE + 恢復倒數
    s_reduce = _hy_state(TIER_REDUCE, locked=True, recovery_days=3)
    m_reduce = xg.macro_state_from_decision(
        dec_a,
        vix=15.0,
        vts_ratio=0.90,
        mdd_known=True,
        hy_oas_state=s_reduce,
    )
    assert f"｜HY OAS {tier_badge(TIER_REDUCE)}" in m_reduce.detail_label
    assert "恢復 3/5 日" in m_reduce.detail_label
    assert xg.macro_override_active(m_reduce) is False

    # SYSTEMIC 覆寫 macro_override_active 為 True 並封鎖通道 1/4
    s_sys = _hy_state(TIER_SYSTEMIC, locked=True, recovery_days=0)
    m_sys = xg.macro_state_from_decision(
        dec_a,
        vix=15.0,
        vts_ratio=0.90,
        mdd_known=True,
        hy_oas_state=s_sys,
    )
    assert f"｜HY OAS {tier_badge(TIER_SYSTEMIC)}" in m_sys.detail_label
    assert xg.macro_override_active(m_sys) is True
    assert m_sys.allow_channel1 is False
    assert m_sys.allow_channel4 is False
