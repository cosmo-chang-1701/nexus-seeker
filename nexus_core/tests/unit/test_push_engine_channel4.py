"""通道 4（催化劑反彈戰術零股）純函式評估器與動態排序單元測試。

涵蓋五大驗收情境與所有邊界／fail-closed 條件：
1. TSLA：日線擠壓「⚪ 解除」且 W／3D < 0 豁免進場。
2. PLTR／NET／ARM：STO 短週期雜訊與盤中暫定警示不阻擋進場；兩階段確認後才成硬封頂。
3. PANW／NET：VWAP 硬鎖、高價龍頭 `[高價龍頭跨通道銜接]` 排序加權與嚴禁併入 Tier 1。
4. 體制 B 深／淺分區、Ch2+Ch3 22% 壓縮通道 4 至 ≤ 3%、體制 C 與 MDD 阻擋。
5. MU 與 CBRS 精確 $0.01 Tick 停損與股數算術、> 8.5% 放棄與總經黑窗縮窗豁免。
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any

import pytest

from market_analysis.push_engine.capital_guard import can_merge_ch4_into_ch1
from market_analysis.hy_oas_throttle import TIER_CAUTION, tier_badge
from market_analysis.push_engine.channel4_catalyst_rebound import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_TIME_STOP,
    CH4_BREAKEVEN_TRIGGER_GAIN_PCT,
    CH4_DUAL_RESONANCE_MIN_RR,
    CH4_HIGH_PRICE_BRIDGE_BONUS,
    CH4_MAX_ACTIVE,
    CatalystEvidence,
    Ch4Inputs,
    Ch4ScoreInputs,
    evaluate_channel4,
    rank_ch4_candidates,
    score_ch4_candidate,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.push_engine.silence_gate import (
    Ch4MacroExemptionInputs,
    MacroEvent,
    evaluate_ch4_macro_overnight_flatten,
)
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs
from market_analysis.push_engine.sto_cap import (
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
FLIP = 10000.0
GOOD_QUALITY = DataQuality(
    max_pain_degraded=False,
    using_cached_data=False,
    gex_age_minutes=5.0,
    micro_15m_available=True,
)
VALID_CATALYST = CatalystEvidence(
    tier1_bank_upgrade=True,
    catalyst_summary="Tier-1 投行調升評等與目標價",
)
REGIME_A: RegimeDecision = route_regime(FLIP * 1.02, FLIP, 15.0, 0.9, False)
REGIME_B_SHALLOW: RegimeDecision = route_regime(FLIP * 0.995, FLIP, 18.0, 0.95, False)
REGIME_B_DEEP: RegimeDecision = route_regime(FLIP * 0.985, FLIP, 18.0, 0.95, False)
REGIME_B_DEEP_VTS_INV: RegimeDecision = route_regime(
    FLIP * 0.985, FLIP, 18.0, 1.05, False
)
REGIME_C: RegimeDecision = route_regime(FLIP * 0.98, FLIP, 25.0, 1.15, False)


def _weekday(d: date) -> bool:
    return d.weekday() < 5


_base_inputs = base_ch4_inputs


def test_ch4_exported_constants() -> None:
    assert CH4_MAX_ACTIVE == 1
    assert CH4_BREAKEVEN_TRIGGER_GAIN_PCT == 2.5
    assert CH4_DUAL_RESONANCE_MIN_RR == 1.0
    assert CH4_ACTION_BREAKEVEN_LOCK == "CH4_BREAKEVEN_LOCK"
    assert CH4_ACTION_TIME_STOP == "CH4_TIME_STOP"
    assert CH4_ACTION_LIQUIDATE == "LIQUIDATE_CH4"
    assert CH4_ACTION_MACRO_FLATTEN == "CH4_MACRO_FLATTEN"


# ---------- 驗收情境 1：TSLA「⚪ 解除」與 W／3D 豁免 ----------
def test_acceptance_scenario_1_tsla_release_and_w_d3_exempt() -> None:
    tsla_golden = _base_inputs(
        symbol="TSLA",
        spot=350.0,
        session_vwap=346.0,
        stock_gamma_flip=340.0,
        call_wall=380.0,
        max_pain=330.0,
        atr_15m=4.0,
        momentum=MomentumSnapshot(
            w=-14.0,
            d3=-6.5,
            d=-1.2,
            d_prev=-2.4,
            d_color="Golden",
            m15=0.65,
            d_green_dot=True,
            d_squeeze_status="⚪ 解除",
        ),
        catalyst=CatalystEvidence(ddp_double_hit=True),
    )
    res = evaluate_channel4(tsla_golden, REGIME_A, NOW_ET)
    assert res.status == "ENTRY"
    assert res.channel == "CH4"
    assert res.priority == "P1"
    assert res.allow_covered_call is False
    assert res.allow_inverse_3x is False
    assert res.target_shares > 0
    assert any("解除" in n for n in res.notes)

    # 即使無綠點且 W/3D < 0，只要負軸金黃收斂 + 15m > 0 亦放行
    tsla_converging = replace(
        tsla_golden,
        momentum=replace(tsla_golden.momentum, d_green_dot=False),
    )
    res_conv = evaluate_channel4(tsla_converging, REGIME_A, NOW_ET)
    assert res_conv.status == "ENTRY"
    assert res_conv.allow_covered_call is False
    assert res_conv.allow_inverse_3x is False

    # 15m <= 0 或日線動能未達標則否決
    res_bad_m15 = evaluate_channel4(
        replace(tsla_golden, momentum=replace(tsla_golden.momentum, m15=0.0)),
        REGIME_A,
        NOW_ET,
    )
    assert res_bad_m15.status == "VETOED"
    assert res_bad_m15.allow_covered_call is False
    assert res_bad_m15.allow_inverse_3x is False


# ---------- 驗收情境 2：PLTR / NET / ARM STO 封頂分桶與兩階段確認 ----------
def test_acceptance_scenario_2_sto_cap_pltr_net_arm() -> None:
    # PLTR：DTE=2 WEEKLY_PIN_NOISE 永不阻擋 Ch4，只附註記與狀態
    pltr_noise = create_intraday_sto_cap(
        "PLTR", "2026-12-05", 70.0, 2, 3500, 1000, "2026-12-03"
    )
    res_pltr = evaluate_channel4(
        _base_inputs(
            symbol="PLTR",
            spot=69.5,
            session_vwap=68.0,
            stock_gamma_flip=65.0,
            call_wall=75.0,
            max_pain=65.0,
            atr_15m=1.0,
            sto_cap_records=(pltr_noise,),
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_pltr.status == "ENTRY"
    assert res_pltr.sto_cap_status == "WEEKLY_PIN_NOISE"
    assert res_pltr.sto_cap_strike == 70.0
    assert any("不阻擋通道 4 進場" in n for n in res_pltr.notes)

    # DTE=3..4 INTRAWEEK_PRESSURE 亦不阻擋
    intraweek = create_intraday_sto_cap(
        "PLTR", "2026-12-07", 70.0, 4, 3000, 1000, "2026-12-03"
    )
    res_intra = evaluate_channel4(
        _base_inputs(
            symbol="PLTR",
            spot=69.5,
            session_vwap=68.0,
            stock_gamma_flip=65.0,
            call_wall=75.0,
            max_pain=65.0,
            atr_15m=1.0,
            sto_cap_records=(intraweek,),
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_intra.status == "ENTRY"
    assert res_intra.sto_cap_status == "INTRAWEEK_PRESSURE"

    # NET：盤中 DTE >= 5 PROVISIONAL_CAP_WARNING 不阻擋 Ch4
    net_prov = create_intraday_sto_cap(
        "NET", "2026-12-19", 115.0, 16, 2500, 800, "2026-12-03"
    )
    res_net = evaluate_channel4(
        _base_inputs(
            symbol="NET",
            spot=114.0,
            session_vwap=112.0,
            stock_gamma_flip=105.0,
            call_wall=125.0,
            max_pain=108.0,
            atr_15m=1.5,
            sto_cap_records=(net_prov,),
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_net.status == "ENTRY"
    assert res_net.sto_cap_status == "PROVISIONAL_CAP_WARNING"
    assert res_net.sto_cap_strike == 115.0

    # ARM：階段 2a PENDING_NEXT_DAY_OI 不阻擋；階段 2b CONFIRMED_HARD_CAP 才拉低天花板
    arm_intraday = create_intraday_sto_cap(
        "ARM", "2026-12-24", 185.0, 20, 4000, 1200, "2026-12-03"
    )
    arm_pending = review_sto_cap_post_market(arm_intraday, post_market_is_sto=True)
    res_arm_pending = evaluate_channel4(
        _base_inputs(
            symbol="ARM",
            spot=182.0,
            session_vwap=180.0,
            stock_gamma_flip=175.0,
            call_wall=195.0,
            max_pain=170.0,
            atr_15m=2.5,
            sto_cap_records=(arm_pending,),
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_arm_pending.status == "ENTRY"
    assert res_arm_pending.sto_cap_status == "PENDING_NEXT_DAY_OI"

    arm_confirmed = verify_sto_cap_next_day_oi(
        arm_pending, next_day_oi=2400, confirmed_trade_date="2026-12-04"
    )
    res_arm_blocked_room = evaluate_channel4(
        _base_inputs(
            symbol="ARM",
            spot=182.0,
            session_vwap=180.0,
            stock_gamma_flip=175.0,
            call_wall=195.0,
            max_pain=170.0,
            atr_15m=2.5,
            sto_cap_records=(arm_confirmed,),
        ),
        REGIME_A,
        NOW_ET,
    )
    # 185.0 壓低天花板，空間 (185 - 182)/182 = 1.65% < 2.0% -> VETOED
    assert res_arm_blocked_room.status == "VETOED"
    assert res_arm_blocked_room.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert res_arm_blocked_room.sto_cap_strike == 185.0
    assert any("上方有效空間" in r for r in res_arm_blocked_room.reasons)


# ---------- 驗收情境 3：PANW / NET VWAP、高價龍頭跨通道銜接與 Ch1 轉正邊界 ----------
def test_acceptance_scenario_3_panw_net_vwap_bridge_and_merge_ban() -> None:
    nav = 95_316.71
    # NET 低於 VWAP -> VETOED
    net_below_vwap = _base_inputs(
        symbol="NET",
        spot=112.0,
        nav=nav,
        session_vwap=112.5,
        stock_gamma_flip=108.0,
        call_wall=120.0,
        max_pain=105.0,
        atr_15m=1.5,
    )
    res_net = evaluate_channel4(net_below_vwap, REGIME_A, NOW_ET)
    assert res_net.status == "VETOED"
    assert res_net.session_vwap == pytest.approx(112.5)
    assert any("VWAP" in r for r in res_net.reasons)
    assert res_net.allow_covered_call is False
    assert res_net.allow_inverse_3x is False

    # PANW 高價龍頭 (> $450 / 百股超過單一個股上限) + 月選 BTO Call DTE >= 14 -> [高價龍頭跨通道銜接]
    panw_entry = _base_inputs(
        symbol="PANW",
        spot=460.0,
        nav=nav,
        session_vwap=455.0,
        stock_gamma_flip=445.0,
        call_wall=490.0,
        max_pain=440.0,
        atr_15m=5.0,
        has_monthly_bto_call_dte14=False,
        monthly_bto_call_dte=21,
    )
    res_panw = evaluate_channel4(panw_entry, REGIME_A, NOW_ET)
    assert res_panw.status == "ENTRY"
    assert res_panw.high_price_bridge is True
    assert any("[高價龍頭跨通道銜接]" in n for n in res_panw.notes)

    # DTE < 14 不觸發高價龍頭跨通道銜接
    res_panw_short_dte = evaluate_channel4(
        replace(panw_entry, monthly_bto_call_dte=13), REGIME_A, NOW_ET
    )
    assert res_panw_short_dte.status == "ENTRY"
    assert res_panw_short_dte.high_price_bridge is False
    assert not any("[高價龍頭跨通道銜接]" in n for n in res_panw_short_dte.notes)

    # 動態排序：相同動能與空間下，PANW 取得 +25 分加權且優先於 NET
    mom = MomentumSnapshot(d=1.5, d_color="LightBlue", m15=0.5, d_green_dot=True)
    score_net = Ch4ScoreInputs(
        symbol="NET",
        spot=112.0,
        nav=nav,
        call_wall=120.0,
        momentum=mom,
        catalyst=VALID_CATALYST,
        has_monthly_bto_call_dte14=True,
    )
    score_panw = Ch4ScoreInputs(
        symbol="PANW",
        spot=460.0,
        nav=nav,
        call_wall=492.85,
        momentum=mom,
        catalyst=VALID_CATALYST,
        monthly_bto_call_dte=21,
    )
    ranked = rank_ch4_candidates([score_net, score_panw])
    assert [s.symbol for s in ranked] == ["PANW", "NET"]
    assert ranked[0].high_price_bridge is True
    assert ranked[0].high_price_bridge_bonus == pytest.approx(
        CH4_HIGH_PRICE_BRIDGE_BONUS
    )
    assert "[高價龍頭跨通道銜接]" in ranked[0].notes
    assert ranked[1].high_price_bridge is False
    assert ranked[1].high_price_bridge_bonus == 0.0

    # PANW 即使 W > 0 與 3D > 0 且獲利，仍嚴禁併入 Tier 1
    can_merge, merge_reasons = can_merge_ch4_into_ch1(
        spot=460.0,
        nav=nav,
        regime="A",
        w=2.0,
        d3=1.5,
        avg_cost=440.0,
        single_name_cap_pct=25.0,
    )
    assert can_merge is False
    assert any("25% NAV" in r for r in merge_reasons)


# ---------- 驗收情境 4：體制 B 深/淺、22% 壓縮至 <= 3%、體制 C 與 MDD 阻擋 ----------
def test_acceptance_scenario_4_regime_b_compression_and_blocks() -> None:
    # 體制 B 淺負且 Ch2+Ch3 已用 22% ($22,000 / $100,000) -> Ch4 壓縮至 <= 3% ($3,000)
    res_b_shallow = evaluate_channel4(
        _base_inputs(
            symbol="NVDA",
            spot=140.0,
            nav=100_000.0,
            session_vwap=138.0,
            stock_gamma_flip=135.0,
            call_wall=155.0,
            max_pain=135.0,
            atr_15m=2.0,
            current_non_boxx_equity=22_000.0,
        ),
        REGIME_B_SHALLOW,
        NOW_ET,
    )
    assert res_b_shallow.status == "ENTRY"
    assert res_b_shallow.target_capital_pct is not None
    assert res_b_shallow.target_capital_pct <= 3.0 + 1e-9
    # 21 * 140 = 2,940 (2.94%)
    assert res_b_shallow.target_shares == 21
    assert res_b_shallow.target_capital_pct == pytest.approx(2.94)

    # 體制 B 深負且 VTS <= 1.00 -> 開放減半零股額度（<= 4.0% NAV 名目、<= 0.20% NAV 風險）
    res_b_deep_ok = evaluate_channel4(
        _base_inputs(
            symbol="SPCX",
            spot=100.0,
            nav=100_000.0,
            atr_15m=2.0,
            session_vwap=99.0,
            stock_gamma_flip=95.0,
            call_wall=110.0,
            max_pain=98.0,
            current_non_boxx_equity=0.0,
        ),
        REGIME_B_DEEP,
        NOW_ET,
    )
    assert res_b_deep_ok.status == "ENTRY"
    assert res_b_deep_ok.ch4_reduced_sizing is True
    assert res_b_deep_ok.target_shares == 40
    assert res_b_deep_ok.target_capital_pct is not None
    assert res_b_deep_ok.target_capital_pct <= 4.0 + 1e-9
    assert res_b_deep_ok.max_loss_pct_nav is not None
    assert res_b_deep_ok.max_loss_pct_nav <= 0.20 + 1e-9
    assert any("減半零股額度" in n for n in res_b_deep_ok.notes)
    assert res_b_deep_ok.allow_covered_call is False
    assert res_b_deep_ok.allow_inverse_3x is False

    # 體制 B 深負且 VTS > 1.00 -> 封鎖新倉
    res_b_deep_inv = evaluate_channel4(_base_inputs(), REGIME_B_DEEP_VTS_INV, NOW_ET)
    assert res_b_deep_inv.status == "BLOCKED"
    assert res_b_deep_inv.allow_covered_call is False
    assert res_b_deep_inv.allow_inverse_3x is False
    assert any("VTS" in r for r in res_b_deep_inv.reasons)

    # 體制 C -> 封鎖新倉
    res_c = evaluate_channel4(_base_inputs(), REGIME_C, NOW_ET)
    assert res_c.status == "BLOCKED"

    # MDD <= -6.5% 或 黃／紅燈 -> 封鎖新倉
    assert (
        evaluate_channel4(_base_inputs(rolling_30d_mdd=-0.065), REGIME_A, NOW_ET).status
        == "BLOCKED"
    )
    for lvl in ("YELLOW_COOLDOWN", "RED_LOCKOUT"):
        assert (
            evaluate_channel4(_base_inputs(mdd_level=lvl), REGIME_A, NOW_ET).status
            == "BLOCKED"
        )

    # 體制路由因 MDD 關閉通道 4 新倉（即使 Ch4Inputs.rolling_30d_mdd=None），理由不得自相矛盾
    reg_a_mdd_blocked = route_regime(
        FLIP * 1.02, FLIP, 15.0, 0.9, False, rolling_30d_mdd=-0.065
    )
    assert reg_a_mdd_blocked.regime == "A"
    assert reg_a_mdd_blocked.allow_channel4 is False
    res_a_mdd_router = evaluate_channel4(
        _base_inputs(rolling_30d_mdd=None), reg_a_mdd_blocked, NOW_ET
    )
    assert res_a_mdd_router.status == "BLOCKED"
    assert any("MDD" in r or "風險閘門" in r for r in res_a_mdd_router.reasons)
    assert not any("僅體制 A 與體制 B 淺負" in r for r in res_a_mdd_router.reasons)

    reg_b_shallow_mdd_blocked = route_regime(
        FLIP * 0.995, FLIP, 18.0, 0.95, False, rolling_30d_mdd=-0.065
    )
    assert reg_b_shallow_mdd_blocked.regime == "B"
    assert reg_b_shallow_mdd_blocked.regime_b_zone == "SHALLOW"
    assert reg_b_shallow_mdd_blocked.allow_channel4 is False
    res_b_mdd_router = evaluate_channel4(
        _base_inputs(rolling_30d_mdd=None), reg_b_shallow_mdd_blocked, NOW_ET
    )
    assert res_b_mdd_router.status == "BLOCKED"
    assert any("MDD" in r or "風險閘門" in r for r in res_b_mdd_router.reasons)
    assert not any("僅體制 A 與體制 B 淺負" in r for r in res_b_mdd_router.reasons)

    # 已持有 1 檔通道 4 部位 -> 封鎖
    res_active = evaluate_channel4(
        _base_inputs(ch4_active_ticker="TSLA"), REGIME_A, NOW_ET
    )
    assert res_active.status == "BLOCKED"
    assert any("TSLA" in r for r in res_active.reasons)


# ---------- 驗收情境 5：MU 與 CBRS 精確停損與股數、> 8.5% 放棄與總經黑窗 ----------
def test_acceptance_scenario_5_mu_and_cbrs_exact_sizing_and_stop() -> None:
    nav = 95_316.71

    # MU: entry=770.13, ATR_15m=9.02 -> stop_distance=19.25325 -> 19.25
    # stop_price=750.88, shares=7, nominal=$5,390.91 (5.66%), max_loss=$134.75 (0.14%)
    mu_res = evaluate_channel4(
        _base_inputs(
            symbol="MU",
            spot=770.13,
            nav=nav,
            atr_15m=9.02,
            session_vwap=765.0,
            stock_gamma_flip=750.0,
            call_wall=820.0,
            max_pain=740.0,
            current_non_boxx_equity=0.0,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert mu_res.status == "ENTRY"
    assert mu_res.stop_price == 750.88
    assert mu_res.target_shares == 7
    assert mu_res.entry_price == 770.13
    assert round(mu_res.target_shares * mu_res.entry_price, 2) == 5390.91
    assert mu_res.target_capital_pct == pytest.approx(5390.91 / nav * 100.0)
    assert round(mu_res.target_capital_pct or 0.0, 2) == 5.66
    assert (
        round(mu_res.target_shares * (mu_res.entry_price - mu_res.stop_price), 2)
        == 134.75
    )
    assert mu_res.max_loss_pct_nav == pytest.approx(134.75 / nav * 100.0)
    assert round(mu_res.max_loss_pct_nav or 0.0, 2) == 0.14
    assert mu_res.allow_covered_call is False
    assert mu_res.allow_inverse_3x is False

    # CBRS: entry=130.52, ATR_15m=2.23 -> stop_distance=3.345 -> 3.35
    # stop_price=127.17, shares=43, nominal=$5,612.36 (5.89%), max_loss=$144.05 (0.15%)
    cbrs_res = evaluate_channel4(
        _base_inputs(
            symbol="CBRS",
            spot=130.52,
            nav=nav,
            atr_15m=2.23,
            session_vwap=129.0,
            stock_gamma_flip=125.0,
            call_wall=140.0,
            max_pain=124.0,
            current_non_boxx_equity=0.0,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert cbrs_res.status == "ENTRY"
    assert cbrs_res.stop_price == 127.17
    assert cbrs_res.target_shares == 43
    assert cbrs_res.entry_price == 130.52
    assert round(cbrs_res.target_shares * cbrs_res.entry_price, 2) == 5612.36
    assert cbrs_res.target_capital_pct == pytest.approx(5612.36 / nav * 100.0)
    assert round(cbrs_res.target_capital_pct or 0.0, 2) == 5.89
    assert (
        round(cbrs_res.target_shares * (cbrs_res.entry_price - cbrs_res.stop_price), 2)
        == 144.05
    )
    assert cbrs_res.max_loss_pct_nav == pytest.approx(144.05 / nav * 100.0)
    assert round(cbrs_res.max_loss_pct_nav or 0.0, 2) == 0.15
    assert cbrs_res.allow_covered_call is False
    assert cbrs_res.allow_inverse_3x is False


def test_stop_distance_near_gex_and_over_8_5pct_abandon() -> None:
    # 近端正 GEX 失效線主導停損（5.0% <= 8.5%）
    res_gex = evaluate_channel4(
        _base_inputs(
            spot=100.0,
            session_vwap=99.0,
            stock_gamma_flip=94.0,
            call_wall=110.0,
            max_pain=95.0,
            atr_15m=1.0,
            near_pos_gex_invalidation_line=95.0,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_gex.status == "ENTRY"
    assert res_gex.stop_price == 95.0

    # 停損寬度 8.505% > 8.5% -> VETOED 放棄訊號
    res_wide_atr = evaluate_channel4(
        _base_inputs(
            spot=100.0,
            session_vwap=99.0,
            stock_gamma_flip=94.0,
            call_wall=110.0,
            max_pain=95.0,
            atr_15m=5.67,  # 1.5 * 5.67 = 8.505 > 8.5
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_wide_atr.status == "VETOED"
    assert any("超過上限 8.5%" in r for r in res_wide_atr.reasons)

    res_wide_gex = evaluate_channel4(
        _base_inputs(
            spot=100.0,
            session_vwap=99.0,
            stock_gamma_flip=90.0,
            call_wall=110.0,
            max_pain=95.0,
            atr_15m=1.0,
            near_pos_gex_invalidation_line=91.49,  # 8.51% > 8.5%
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_wide_gex.status == "VETOED"
    assert any("超過上限 8.5%" in r for r in res_wide_gex.reasons)

    # 量化前 raw = 1.5 * 0.5715 = 0.85725 <= 0.85765 (8.5%)；
    # ROUND_HALF_UP 至 $0.01 後 effective_risk = 0.86 (8.52%) > 8.5% -> 必須否決
    res_post_quant_over = evaluate_channel4(
        _base_inputs(
            spot=10.09,
            session_vwap=10.0,
            stock_gamma_flip=9.5,
            call_wall=11.0,
            max_pain=9.8,
            atr_15m=0.5715,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_post_quant_over.status == "VETOED"
    assert any("超過上限 8.5%" in r for r in res_post_quant_over.reasons)


def _width_inputs(line: float) -> Ch4Inputs:
    return _base_inputs(
        spot=100.0,
        session_vwap=99.0,
        stock_gamma_flip=90.0,
        call_wall=110.0,
        max_pain=95.0,
        atr_15m=1.0,
        near_pos_gex_invalidation_line=line,
    )


def test_ch4_width_7_5_passes_and_shrinks() -> None:
    res = evaluate_channel4(_width_inputs(92.5), REGIME_A, NOW_ET)
    assert res.status == "ENTRY"
    assert res.stop_price == 92.5
    assert res.target_shares == 40  # 名目上限可買 60 股，被 0.30% NAV 風險項縮減
    assert res.max_loss_pct_nav is not None
    assert res.max_loss_pct_nav <= 0.30 + 1e-9
    assert any("−15% 跳空壓力" in n and "0.60% NAV" in n for n in res.notes)
    assert any("限縮股數" in n for n in res.notes)


def test_ch4_width_8_5_boundary_passes() -> None:
    res = evaluate_channel4(_width_inputs(91.5), REGIME_A, NOW_ET)
    assert res.status == "ENTRY"
    assert res.target_shares == 35
    assert res.max_loss_pct_nav is not None
    assert res.max_loss_pct_nav <= 0.30 + 1e-9


def test_ch4_width_8_6_rejected() -> None:
    res = evaluate_channel4(_width_inputs(91.4), REGIME_A, NOW_ET)
    assert res.status == "VETOED"
    assert any("停損寬度 8.60% 超過上限 8.5%" in r for r in res.reasons)


def test_macro_blackout_exemption_and_tail_flatten_wiring() -> None:
    nfp_utc = datetime(2026, 12, 4, 8, 30, tzinfo=ET_TZ).astimezone(timezone.utc)
    nfp_event = (MacroEvent("Nonfarm Payrolls", nfp_utc, "US"),)
    ok_ex = Ch4MacroExemptionInputs(
        hours_to_earnings=96.0,
        rvol_15m=1.5,
        avg_daily_dollar_volume=800_000_000.0,
        rolling_30d_mdd=-0.01,
    )

    # T-48h～T-8h 未提供豁免或日曆未知 -> BLOCKED
    res_no_ex = evaluate_channel4(
        _base_inputs(macro_events=nfp_event, macro_exemption=None),
        REGIME_A,
        NOW_ET,
    )
    assert res_no_ex.status == "BLOCKED"
    assert (
        evaluate_channel4(_base_inputs(calendar_known=False), REGIME_A, NOW_ET).status
        == "BLOCKED"
    )

    # T-48h～T-8h 豁免通過 -> ENTRY 且帶出 macro_close_deadline_utc8
    res_ok = evaluate_channel4(
        _base_inputs(
            symbol="MU",
            spot=770.13,
            nav=95_316.71,
            atr_15m=9.02,
            session_vwap=765.0,
            stock_gamma_flip=750.0,
            call_wall=820.0,
            max_pain=740.0,
            macro_events=nfp_event,
            macro_exemption=ok_ex,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert res_ok.status == "ENTRY"
    assert res_ok.macro_close_deadline_utc8 == "2026-12-04 04:20–04:40 UTC+8（冬令）"

    # 尾盤未鎖保本 -> evaluate_ch4_macro_overnight_flatten 觸發 P0 平倉
    thu_tail = datetime(2026, 12, 3, 15, 30, tzinfo=ET_TZ).astimezone(timezone.utc)
    assert res_ok.entry_price is not None and res_ok.stop_price is not None
    flatten = evaluate_ch4_macro_overnight_flatten(
        "MU",
        now_utc=thu_tail,
        entry_price=res_ok.entry_price,
        stop_price=res_ok.stop_price,
        events=nfp_event,
        calendar_known=True,
        is_trading_day=_weekday,
    )
    assert flatten.should_act is True
    assert flatten.priority == "P0"
    assert flatten.action == CH4_ACTION_MACRO_FLATTEN


def test_common_vetoes_and_fail_closed_edges() -> None:
    # Max Pain 偏離邊界 18.0%：(100 - 82) / 100 = 18.0% 放行；81.9 -> 18.1% 否決
    ok_mp = evaluate_channel4(
        _base_inputs(
            spot=100.0,
            session_vwap=98.0,
            stock_gamma_flip=95.0,
            call_wall=110.0,
            max_pain=82.0,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert ok_mp.status == "ENTRY"
    assert ok_mp.max_pain_premium_pct == pytest.approx(18.0)

    bad_mp = evaluate_channel4(
        _base_inputs(
            spot=100.0,
            session_vwap=98.0,
            stock_gamma_flip=95.0,
            call_wall=110.0,
            max_pain=81.9,
        ),
        REGIME_A,
        NOW_ET,
    )
    assert bad_mp.status == "VETOED"
    assert any("18.0%" in r for r in bad_mp.reasons)

    # 缺少催化劑且無 65m > 0 雙週期共振、日線動能（路徑 A）亦不成立、非正 Gamma、
    # 預算不足 1 股、無效數值 -> VETOED
    assert (
        evaluate_channel4(
            _base_inputs(
                catalyst=CatalystEvidence(),
                momentum=MomentumSnapshot(
                    d=-1.2, d_color="LightBlue", m65=None, m15=0.4
                ),
            ),
            REGIME_A,
            NOW_ET,
        ).status
        == "VETOED"
    )
    assert (
        evaluate_channel4(
            _base_inputs(
                catalyst=CatalystEvidence(),
                momentum=MomentumSnapshot(
                    d=-1.2, d_color="LightBlue", m65=0.0, m15=0.4
                ),
            ),
            REGIME_A,
            NOW_ET,
        ).status
        == "VETOED"
    )
    assert (
        evaluate_channel4(
            _base_inputs(spot=190.0, stock_gamma_flip=190.0), REGIME_A, NOW_ET
        ).status
        == "VETOED"
    )
    assert (
        evaluate_channel4(
            _base_inputs(current_non_boxx_equity=60_000.0), REGIME_A, NOW_ET
        ).status
        == "VETOED"
    )
    # 體制 A 持有核心指數 SPY/QQQ（$60k 中佔 $50k）不得排擠通道 4 衛星進場
    assert (
        evaluate_channel4(
            _base_inputs(current_non_boxx_equity=60_000.0, core_index_equity=50_000.0),
            REGIME_A,
            NOW_ET,
        ).status
        == "ENTRY"
    )
    assert (
        evaluate_channel4(
            _base_inputs(current_non_boxx_equity=None), REGIME_A, NOW_ET
        ).status
        == "VETOED"
    )
    for bad_val in (math.nan, math.inf, -1.0, 0.0):
        r = evaluate_channel4(_base_inputs(spot=bad_val), REGIME_A, NOW_ET)
        assert r.status == "VETOED"
        assert r.allow_covered_call is False and r.allow_inverse_3x is False

    # naive datetime 拒絕
    with pytest.raises(ValueError):
        evaluate_channel4(_base_inputs(), REGIME_A, datetime(2026, 12, 3, 12, 0))


def test_score_ch4_candidate_bad_inputs_and_tiebreak() -> None:
    mom = MomentumSnapshot(d=1.0, m15=0.5)
    s_a = Ch4ScoreInputs(
        symbol="BBB",
        spot=None,
        nav=100_000.0,
        call_wall=None,
        momentum=mom,
        rvol_15m=math.nan,
    )
    s_b = replace(s_a, symbol="AAA")
    ranked = rank_ch4_candidates([s_a, s_b])
    assert [s.symbol for s in ranked] == ["AAA", "BBB"]
    assert score_ch4_candidate(s_a).high_price_bridge is False


def test_ch4_dual_resonance_path_and_rr_boundaries() -> None:
    # W < 0、3D < 0、D < 0、無催化劑，但 65m > 0 且 15m > 0、站上 Flip 與 VWAP、R/R >= 1.00x -> ENTRY
    dual_mom = MomentumSnapshot(w=-2.0, d3=-1.5, d=-0.8, m65=0.35, m15=0.15)
    ok_res = evaluate_channel4(
        _base_inputs(
            symbol="SPCX",
            spot=100.0,
            nav=100_000.0,
            atr_15m=2.0,  # risk = 3.0, stop = 97.0
            session_vwap=100.0,  # spot == session_vwap 放行
            stock_gamma_flip=99.9,
            call_wall=103.0,  # reward = 3.0 -> R/R == 1.00x 邊界
            max_pain=98.0,
            momentum=dual_mom,
            catalyst=CatalystEvidence(),
        ),
        REGIME_B_DEEP,
        NOW_ET,
    )
    assert ok_res.status == "ENTRY"
    assert ok_res.entry_kind == "CH4_DUAL_RESONANCE"
    assert ok_res.ch4_reduced_sizing is True
    assert ok_res.rr == pytest.approx(1.0)
    assert ok_res.allow_covered_call is False
    assert ok_res.allow_inverse_3x is False
    assert any("短線雙週期反轉共振" in n for n in ok_res.notes)

    # R/R = 0.99x (< 1.00x) -> VETOED
    bad_rr = evaluate_channel4(
        _base_inputs(
            symbol="SPCX",
            spot=100.0,
            nav=100_000.0,
            atr_15m=2.0,
            session_vwap=99.0,
            stock_gamma_flip=95.0,
            call_wall=102.97,  # reward = 2.97, risk = 3.0 -> R/R = 0.99x
            max_pain=98.0,
            momentum=dual_mom,
            catalyst=CatalystEvidence(),
        ),
        REGIME_B_DEEP,
        NOW_ET,
    )
    assert bad_rr.status == "VETOED"
    assert any("R/R" in r for r in bad_rr.reasons)
    assert bad_rr.allow_covered_call is False
    assert bad_rr.allow_inverse_3x is False

    # 65m <= 0 / None / NaN 無催化劑 -> VETOED
    for bad_m65 in (0.0, -0.1, None, math.nan):
        r = evaluate_channel4(
            _base_inputs(
                spot=100.0,
                atr_15m=2.0,
                session_vwap=99.0,
                stock_gamma_flip=95.0,
                call_wall=110.0,
                max_pain=98.0,
                momentum=MomentumSnapshot(
                    w=-2.0, d3=-1.5, d=-0.8, m65=bad_m65, m15=0.2
                ),
                catalyst=CatalystEvidence(),
            ),
            REGIME_A,
            NOW_ET,
        )
        assert r.status == "VETOED"
        assert r.allow_covered_call is False
        assert r.allow_inverse_3x is False

    # 65m > 0 且 15m > 0 但低於 Flip 或低於 VWAP -> VETOED
    assert (
        evaluate_channel4(
            _base_inputs(
                spot=100.0,
                atr_15m=2.0,
                session_vwap=99.0,
                stock_gamma_flip=100.0,
                call_wall=110.0,
                max_pain=98.0,
                momentum=dual_mom,
                catalyst=CatalystEvidence(),
            ),
            REGIME_A,
            NOW_ET,
        ).status
        == "VETOED"
    )
    assert (
        evaluate_channel4(
            _base_inputs(
                spot=100.0,
                atr_15m=2.0,
                session_vwap=100.1,
                stock_gamma_flip=95.0,
                call_wall=110.0,
                max_pain=98.0,
                momentum=dual_mom,
                catalyst=CatalystEvidence(),
            ),
            REGIME_A,
            NOW_ET,
        ).status
        == "VETOED"
    )


def test_score_green_dot_with_missing_d_gets_no_momentum_points() -> None:
    base = Ch4ScoreInputs(
        symbol="AAA",
        spot=None,
        nav=100_000.0,
        call_wall=None,
        momentum=MomentumSnapshot(d=None),
    )
    green = replace(base, momentum=MomentumSnapshot(d=None, d_green_dot=True))
    # 只有綠點加成 5.0，不得再加日線動能合格的 15.0
    assert score_ch4_candidate(green).base_score == pytest.approx(
        score_ch4_candidate(base).base_score + 5.0
    )


def test_path_a_breakeven_note_mentions_current_mode() -> None:
    res = evaluate_channel4(
        _base_inputs(
            momentum=MomentumSnapshot(d=1.2, m65=-0.5, m15=0.4, d_green_dot=True)
        ),
        REGIME_A,
        NOW_ET,
    )
    note = next(n for n in res.notes if "路徑 A" in n)
    assert (
        "且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖（保本門檻依出場檢查當下的模式判定）"
        in note
    )


@pytest.mark.parametrize("regime", [REGIME_A, REGIME_B_DEEP])
def test_ch4_unavailable_hy_note_has_no_badge(regime: RegimeDecision) -> None:
    def _run(available: bool) -> Any:
        return evaluate_channel4(
            _base_inputs(),
            regime,
            NOW_ET,
            hy_oas_tier=TIER_CAUTION,
            hy_oas_hysteresis_locked=True,
            hy_oas_available=available,
        )

    unavailable, real = _run(False), _run(True)
    assert real.status == "ENTRY"
    assert tier_badge(TIER_CAUTION) in "\n".join(real.notes)
    text = "\n".join((*unavailable.notes, *unavailable.reasons))
    assert "HY OAS 資料不可用（保守處理）" in text
    assert tier_badge(TIER_CAUTION) not in text
    assert (unavailable.status, unavailable.target_shares) == (
        real.status,
        real.target_shares,
    )
