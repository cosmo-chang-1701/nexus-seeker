"""Dual-mode MDD（保守 10.0% vs 積極 16.0%）與「積極權益解鎖 vs CC 開倉封鎖」獨立雙開關測試。"""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from cogs.embed_builders.alert_embeds.mdd_alerts import (
    create_mdd_red_embed,
    create_mdd_yellow_embed,
)
from market_analysis import mdd_guard as g
from market_analysis import regime_profile as rp
from market_analysis.push_engine import capital_guard as cg
from market_analysis.push_engine import channel1_right_side as c1
from market_analysis.push_engine import channel4_catalyst_rebound as c4
from market_analysis.push_engine import exits_hedge_cc
from market_analysis.push_engine.cc_contract_screen import (
    CcCandidate,
    select_cc_contract,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import (
    is_channel4_force_liquidate,
    route_regime,
)
from market_analysis.trading_orchestration import evaluate_recession_warning
from services import wall_break_entry_service as wbes

MON = date(2026, 12, 7)
TUE = date(2026, 12, 8)
WED = date(2026, 12, 9)
THU = date(2026, 12, 10)
FLIP = 10000.0
NOON = datetime(2026, 12, 10, 12, 0, tzinfo=ET_TZ)
FIELD = (g.MDD_FIELD_NAME, "欄位", False)


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def _reading(dd: float, day: date = THU) -> g.DrawdownReading:
    return g.DrawdownReading(day.isoformat(), dd, 1.0, 1.0 + dd, 100_000.0, 2, False)


# ── Scenario (a): 積極權益解鎖（+1.2% / VTS 0.95）與 CC 衰退警告封鎖（US10Y 4.6% & VIX 21）獨立 ──


@pytest.mark.asyncio
async def test_scenario_a_equity_unlocks_while_cc_blocked_by_recession_warning() -> (
    None
):
    recession = evaluate_recession_warning(sahm_rule=0.2, us10y=4.6, vix=21.0)
    assert recession.is_warning is True
    assert recession.cc_unlock_allowed is False

    # 體制 A：SPX buffer = +1.2%，VTS = 0.95，CC 因衰退警告被擋
    decision = route_regime(
        spot=FLIP * 1.012,
        gamma_flip=FLIP,
        vix=21.0,
        vts_ratio=0.95,
        cc_open_blocked=not recession.cc_unlock_allowed,
    )
    assert decision.regime == "A"
    assert decision.unlock_aggressive_equity is True
    assert decision.unlock_full_cc is False

    # 1. 選擇器連續 3 個交易日升檔為 AGGRESSIVE，並即時生效
    state = rp.INITIAL_SELECTOR_STATE
    for day in (MON, TUE, WED):
        obs = rp.ProfileObservation(
            trade_date=day,
            regime=decision.regime,
            spx_buffer_pct=decision.spx_buffer_pct,
            unlock_aggressive_equity=decision.unlock_aggressive_equity,
            mdd_state=g.STATE_NORMAL,
            last_dd=-0.01,
            unlock_full_cc=decision.unlock_full_cc,
        )
        state = rp.select_regime_profile(
            state, obs, mode=rp.PROFILE_MODE_AUTO, is_trading_day=_is_weekday
        )
    assert state.entry_profile == "AGGRESSIVE"

    entry = rp.effective_entry_profile(
        state,
        mode=rp.PROFILE_MODE_AUTO,
        live_regime=decision.regime,
        live_unlock_aggressive_equity=decision.unlock_aggressive_equity,
        live_unlock_full_cc=decision.unlock_full_cc,
    )
    assert entry == rp.REGIME_PROFILE_AGGRESSIVE

    # 2. T+1 准入卡資料層直接依 unlock_aggressive_equity 放行積極參數組
    with patch.object(
        wbes.regime_profile_service,
        "load_effective_inputs",
        new=AsyncMock(return_value=(rp.PROFILE_MODE_AUTO, state, True)),
    ):
        loaded = await wbes._load_entry_profile(1, decision)
    assert loaded == rp.REGIME_PROFILE_AGGRESSIVE

    # 3. 通道 1 第三段加碼只看 unlock_aggressive_equity，不受 CC 封鎖影響
    stage3 = c1.Ch1Inputs(
        symbol="NVDA",
        spot=112.0,
        session_vwap=111.0,
        atr_15m=0.8,
        call_wall=106.0,
        sto_cap_price=None,
        structure_invalidation=106.0,
        stock_gamma_flip=95.0,
        skew_percentile=50.0,
        call_wall_reanchored_up=False,
        uoa_call_sweep_ladder=True,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=110.0,
        earnings_date=date(2026, 12, 28),
        quality=DataQuality(False, False, 5.0, True),
        original_call_wall=106.0,
        new_call_wall=120.0,
        volume_breakout=True,
        old_wall_flipped_to_support=True,
        held_stage=2,
        held_shares=75,
        total_avg_cost=104.0,
        merged_stop_price=105.0,
    )
    ch1_res = c1.evaluate_channel1(stage3, decision, NOON, profile=entry)
    assert ch1_res.status == "ENTRY"
    assert ch1_res.target_shares == 25

    # 4. Covered Call 開倉仍嚴格受 unlock_full_cc=False 封鎖
    cand = CcCandidate(
        expiry=date(2027, 1, 9),
        strike=220.0,
        opt_type="CALL",
        delta=0.27,
        iv_pct=55.0,
        bid=1.0,
        ask=1.2,
    )
    cc_pick = select_cc_contract(
        [cand],
        today=THU,
        spot=200.0,
        call_wall=220.0,
        unlock_full_cc=decision.unlock_full_cc,
        shares=100.0,
        vix=21.0,
        profile=entry,
    )
    assert cc_pick.contract is None and cc_pick.contracts == 0
    cc_sell = exits_hedge_cc.evaluate_cc_sell(
        "NVDA", decision.unlock_full_cc, 100.0, 218.0, 220.0
    )
    assert cc_sell.action == "HOLD" and not cc_sell.should_act


# ── Scenario (b): Aggressive MDD -9.0% / -10.2% / -14.1% 狀態與警示驗證 ──


def test_scenario_b_aggressive_mdd_9pct_10_2pct_14_1pct() -> None:
    agg = rp.REGIME_PROFILE_AGGRESSIVE
    thresholds = g.thresholds_for(agg)
    assert thresholds == g.MddThresholds(-0.100, -0.140)
    assert agg.mdd_design_target_dd == -0.160
    assert agg.ch1_yellow_slots == 2
    assert agg.ch1_yellow_stage1_shares == 20

    # (b1) -9.0%：維持 NORMAL，不進黃燈，Ch4 不清倉
    t_normal = g.evaluate_mdd(
        g.INITIAL_MDD_STATE,
        _reading(-0.090),
        THU,
        eod=True,
        is_trading_day=_is_weekday,
        thresholds=thresholds,
    )
    assert t_normal.state.state == g.STATE_NORMAL
    regime_a_9pct = route_regime(
        FLIP * 1.02,
        FLIP,
        15.0,
        0.9,
        False,
        rolling_30d_mdd=-0.090,
        mdd_level=t_normal.state.state,
        guard_profile=agg,
    )
    assert regime_a_9pct.allow_channel4 is True
    liq_9pct, _ = is_channel4_force_liquidate(
        regime_a_9pct,
        rolling_30d_mdd=-0.090,
        mdd_level=t_normal.state.state,
        guard_profile=agg,
    )
    assert liq_9pct is False

    # (b2) -10.2%：觸發 YELLOW_COOLDOWN，Ch1 20 股 / 2 槽，Ch4 強制清倉，黃燈 embed 含核心底倉減半＋Ch4 清倉指引
    t_yellow = g.evaluate_mdd(
        g.INITIAL_MDD_STATE,
        _reading(-0.102),
        THU,
        eod=True,
        is_trading_day=_is_weekday,
        thresholds=thresholds,
    )
    assert t_yellow.state.state == g.STATE_YELLOW
    limits = cg.ch1_limits(g.STATE_YELLOW, profile=agg)
    assert limits == cg.Ch1Limits(stage1_shares=20, max_slots=2)
    assert rp.yellow_level_label(agg) == "黃燈降檔 首段 20 股・2 槽"

    liq_102, _ = is_channel4_force_liquidate(
        regime_a_9pct,
        rolling_30d_mdd=-0.102,
        mdd_level=t_yellow.state.state,
        guard_profile=agg,
    )
    assert liq_102 is True
    ch4_inputs = c4.Ch4Inputs(
        symbol="AMD",
        spot=100.0,
        nav=100_000.0,
        atr_15m=1.0,
        session_vwap=99.0,
        stock_gamma_flip=92.0,
        call_wall=115.0,
        near_pos_gex_invalidation_line=95.0,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=108.0,
        earnings_date=date(2026, 12, 28),
        quality=DataQuality(False, False, 5.0, True),
        catalyst=c4.CatalystEvidence(tier1_bank_upgrade=True),
        current_non_boxx_equity=10_000.0,
        rolling_30d_mdd=-0.102,
        mdd_level=t_yellow.state.state,
    )
    ch4_res = c4.evaluate_channel4(
        ch4_inputs,
        route_regime(
            FLIP * 1.02,
            FLIP,
            15.0,
            0.9,
            False,
            rolling_30d_mdd=-0.102,
            mdd_level=t_yellow.state.state,
            guard_profile=agg,
        ),
        NOON,
        profile=agg,
        guard_profile=agg,
    )
    assert ch4_res.status == "BLOCKED"

    yellow_embed = create_mdd_yellow_embed(
        _reading(-0.102),
        FIELD,
        profile=agg,
        entry_profile=agg,
    )
    y_desc = yellow_embed.description or ""
    assert "-10.0% 黃燈門檻" in y_desc
    assert (
        "核心底倉（SPY／QQQ）減半轉泊 BOXX，通道 4 既有部位立即清倉轉泊 BOXX。"
        in y_desc
    )
    assert "由 40 股降為 20 股" in y_desc and "槽位由 3 降為 2" in y_desc

    # (b3) -14.1%：觸發 RED_LOCKOUT（3 個交易日），選擇器退回 CONSERVATIVE，紅燈 embed 含退回保守＋100% BOXX 指引
    t_red = g.evaluate_mdd(
        g.INITIAL_MDD_STATE,
        _reading(-0.141),
        THU,
        eod=True,
        is_trading_day=_is_weekday,
        thresholds=thresholds,
    )
    assert t_red.state.state == g.STATE_RED
    assert t_red.state.red_lockout_until == date(2026, 12, 15)
    assert t_red.state.red_lockout_until is not None
    red_view = g.effective_view(t_red.state, THU, _is_weekday)
    assert red_view.remaining_trading_days == 3

    aggressive_state = rp.ProfileSelectorState(
        entry_profile="AGGRESSIVE",
        guard_profile="AGGRESSIVE",
        upgrade_streak=3,
        last_observed_trade_date=WED,
        reason_code=rp.REASON_ACTIVE,
        last_regime="A",
    )
    reverted = rp.select_regime_profile(
        aggressive_state,
        rp.ProfileObservation(
            trade_date=THU,
            regime="A",
            spx_buffer_pct=1.5,
            unlock_aggressive_equity=True,
            mdd_state=g.STATE_RED,
            last_dd=-0.141,
            unlock_full_cc=False,
        ),
        mode=rp.PROFILE_MODE_AUTO,
        is_trading_day=_is_weekday,
    )
    assert reverted.entry_profile == "CONSERVATIVE"
    assert reverted.guard_profile == "AGGRESSIVE"

    red_embed = create_mdd_red_embed(
        _reading(-0.141),
        t_red.state.red_lockout_until,
        ["NVDA：賣出 40 股"],
        FIELD,
        profile=agg,
    )
    r_desc = red_embed.description or ""
    assert "-14.0% 紅燈門檻" in r_desc
    assert "積極模式強制退回保守模式並轉泊 100% BOXX，靜默鎖定 3 個交易日。" in r_desc


def test_conservative_and_ch4_keep_thresholds_unchanged() -> None:
    con = rp.REGIME_PROFILE_CONSERVATIVE
    agg = rp.REGIME_PROFILE_AGGRESSIVE
    assert (con.mdd_yellow_dd, con.mdd_red_dd, con.mdd_design_target_dd) == (
        -0.065,
        -0.090,
        -0.100,
    )
    assert (
        con.ch4_exempt_min_rolling_30d_mdd,
        con.ch4_macro_keep_min_rolling_30d_mdd,
    ) == (
        -0.025,
        -0.020,
    )
    assert (
        agg.ch4_exempt_min_rolling_30d_mdd,
        agg.ch4_macro_keep_min_rolling_30d_mdd,
    ) == (
        -0.045,
        -0.035,
    )
