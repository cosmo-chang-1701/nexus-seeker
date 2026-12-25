"""推播引擎純函式的參數組接線：基準組輸出逐字不變、擴張組數值與綁定邊界。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime, timezone
from itertools import product
from typing import Any, Callable, Optional

import pytest

from cogs.trading.push_engine_dry_run import _has_stop_market_protection
from market_analysis.regime_allocation import (
    AllocationTarget,
    EntryFundingPlan,
    LegInput,
    plan_entry_funding,
)
from market_analysis.push_engine import capital_guard as cg
from market_analysis.push_engine import channel1_right_side as c1
from market_analysis.push_engine import channel2_stage0 as c2
from market_analysis.push_engine import channel3_rs_leader as c3
from market_analysis.push_engine import channel4_catalyst_rebound as c4
from market_analysis.push_engine import exits_positions as ex
from market_analysis.push_engine import router as rt
from market_analysis.push_engine import silence_gate as sg
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import (
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_MACRO_KEEP,
    DataQuality,
    ExitDecision,
    MomentumSnapshot,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE as AGG,
    REGIME_PROFILE_CONSERVATIVE as CON,
    RegimeRiskProfile,
)

QUALITY = DataQuality(False, False, 5.0, True)
REGIME_A = rt.route_regime(10200.0, 10000.0, 15.0, 0.9, False)
REGIME_B = rt.route_regime(9950.0, 10000.0, 18.0, 0.95, False)
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
TAIL = datetime(2026, 12, 2, 15, 25, tzinfo=ET_TZ)
CPI = (sg.MacroEvent("CPI", datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc), "US"),)
NFP = (
    sg.MacroEvent(
        "Nonfarm Payrolls",
        datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc),
        "US",
    ),
)
CPI_T_MINUS_24H = datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc)
EVE_TAIL = datetime(2026, 12, 3, 15, 30, tzinfo=ET_TZ).astimezone(timezone.utc)


def _ch1(**kw: Any) -> c1.Ch1Inputs:
    base = c1.Ch1Inputs(
        symbol="NVDA",
        spot=100.0,
        session_vwap=99.0,
        atr_15m=0.8,
        call_wall=106.0,
        sto_cap_price=None,
        structure_invalidation=97.0,
        stock_gamma_flip=95.0,
        skew_percentile=50.0,
        call_wall_reanchored_up=False,
        uoa_call_sweep_ladder=True,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=99.0,
        earnings_date=date(2026, 12, 20),
        quality=QUALITY,
    )
    return replace(base, **kw)


def _ch1_stage2(held: int) -> c1.Ch1Inputs:
    return _ch1(
        spot=110.0,
        original_call_wall=106.0,
        new_call_wall=120.0,
        structure_invalidation=106.0,
        volume_breakout=True,
        old_wall_flipped_to_support=True,
        held_stage=1,
        held_shares=held,
        stage1_avg_cost=100.0,
        max_pain=108.0,
    )


def _ch1_stage3(held: int) -> c1.Ch1Inputs:
    return replace(
        _ch1_stage2(held),
        spot=112.0,
        held_stage=2,
        total_avg_cost=104.0,
        merged_stop_price=105.0,
        max_pain=110.0,
    )


def _ch2(**kw: Any) -> c2.Ch2Inputs:
    base = c2.Ch2Inputs(
        symbol="AAA",
        spot=100.0,
        nav=100_000.0,
        prev_close=106.0,
        today_open=105.0,
        intraday_low=96.0,
        atr_1d=4.0,
        touched_support=True,
        support_label="季線",
        upper_target=115.0,
        lvn_lower_edge=None,
        session_vwap=99.0,
        tail_reversal_candle=True,
        momentum=MomentumSnapshot(w=1.0),
        weekly_rsi=None,
        is_fundamental_blowup=False,
        max_pain=100.0,
        earnings_date=date(2027, 1, 20),
        quality=QUALITY,
        rs_leader_pct=0.0,
        boxx_shares=1000.0,
        boxx_price=100.0,
        open_stop_loss_pcts=(),
    )
    return replace(base, **kw)


def _ch3(**kw: Any) -> c3.Ch3Inputs:
    base = c3.Ch3Inputs(
        symbol="NVDA",
        spot=105.0,
        session_vwap=99.0,
        nav=100_000.0,
        atr_15m=0.5,
        original_call_wall=100.0,
        new_call_wall=110.0,
        volume_breakout=True,
        momentum=MomentumSnapshot(w=1.0, d3=1.0, d=1.0),
        max_pain=100.0,
        earnings_date=date(2027, 1, 20),
        quality=QUALITY,
        rs_leader_active_ticker=None,
        stage0_pcts=(),
        boxx_shares=1000.0,
        boxx_price=100.0,
        open_stop_loss_pcts=(),
    )
    return replace(base, **kw)


def _ch4(**kw: Any) -> c4.Ch4Inputs:
    base = c4.Ch4Inputs(
        symbol="TEST",
        spot=200.0,
        nav=100_000.0,
        atr_15m=8.0,
        session_vwap=198.0,
        stock_gamma_flip=190.0,
        call_wall=220.0,
        near_pos_gex_invalidation_line=None,
        momentum=MomentumSnapshot(w=1.0, d3=1.0, d=1.2, d_color="LightBlue", m15=0.4),
        max_pain=195.0,
        earnings_date=date(2027, 1, 20),
        quality=QUALITY,
        catalyst=c4.CatalystEvidence(tier1_bank_upgrade=True),
        current_non_boxx_equity=0.0,
        rolling_30d_mdd=-0.01,
        mdd_level="NORMAL",
    )
    return replace(base, **kw)


def _flatten(**kw: Any) -> ExitDecision:
    args: dict[str, Any] = {
        "now_utc": EVE_TAIL,
        "entry_price": 100.0,
        "stop_price": 95.0,
        "events": NFP,
        "calendar_known": True,
        "is_trading_day": lambda d: d.weekday() < 5,
        "rolling_30d_mdd": -0.01,
        "position_notional": 3000.0,
        "account_nav": 100_000.0,
    }
    args.update(kw)
    return sg.evaluate_ch4_macro_overnight_flatten("T", **args)


def _exemption(mdd: float) -> sg.Ch4MacroExemptionInputs:
    return sg.Ch4MacroExemptionInputs(100.0, 1.5, 1e9, mdd)


# ---------- 基準組逐字不變（字串擷取自改動前版本） ----------
def _fund(
    boxx_shares: Any, boxx_price: Any, nav: Any, floor: float
) -> Callable[[float], EntryFundingPlan]:
    """以真實籌資規則組出 `fund`：無現金、只可動用 BOXX 下限以上部分。"""
    target = AllocationTarget(True, floor, 0.0, True, True, False, ())

    def fund(buy_usd: float) -> EntryFundingPlan:
        return plan_entry_funding(
            target,
            nav=nav,
            spendable_cash=0.0,
            locked_cash=0.0,
            collateral_gap_usd=0.0,
            buy_usd=buy_usd,
            boxx=LegInput("BOXX", boxx_shares, boxx_price, 0.0),
            spy=LegInput("SPY", 0.0, 600.0, 0.0),
            qqq=LegInput("QQQ", 0.0, 500.0, 0.0),
        )

    return fund


def test_baseline_capital_guard_strings() -> None:
    def reasons(boxx_shares: float) -> tuple[str, ...]:
        return cg.evaluate_regime_a_capital(
            spot=100.0,
            nav=100_000.0,
            fund=_fund(boxx_shares, 100.0, 100_000.0, 0.40),
            slots_used=0,
            mdd_level="NORMAL",
        ).reasons

    assert reasons(420.0) == (
        "可動用資金不足，無法籌足整筆買進款",
        "可改以 20 股建倉",
    )
    assert reasons(300.0) == (
        "BOXX 低於下限，須先完成核心輪動",
        "無可建倉股數",
    )
    assert cg.check_regime_b_cap(
        (6.0, 6.0),
        10.0,
        6.0,
        boxx_after_pct=70.0,
        existing_stop_loss_pcts=(0.5, 0.5, 0.5),
        candidate_stop_loss_pct=0.2,
    ).reasons == (
        "體制 B 雙軌曝險上限：新增後合計 28.00% 超過 22%"
        "（通道2 12.00%・通道3 10.00%・本筆 6.00%）",
        "體制 B 買進後 BOXX 佔比 70.00% 低於 78% 下限",
        "體制 B 停損虧損合計 1.70% NAV 超過 1.4% 上限",
    )
    assert cg.regime_b_line(18.0, 2, 2, 1, 1) == (
        "體制 B 雙軌曝險 18.0% / 22%（通道2: 2/2・通道3: 1/1）"
    )


def test_baseline_router_and_channel_strings() -> None:
    assert rt.is_channel4_force_liquidate(
        REGIME_A, rolling_30d_mdd=-0.07, mdd_level="NORMAL"
    ) == (
        True,
        ("30 日滾動 MDD -7.00% ≤ -6.5%：通道 4 既有部位立即 P0 清倉轉泊 BOXX",),
    )
    topup = _ch1(held_stage=0, held_shares=30, stage0_avg_cost=98.0)
    assert c1.evaluate_channel1(topup, REGIME_A, NOON).reasons == (
        "第 0 段持股已達 30 股，無需補齊",
    )
    full = _ch2(active_stage0=(("X", 3.0), ("Y", 3.0)))
    assert c2.evaluate_channel2(full, REGIME_B, TAIL).reasons == (
        "第 0 段持有標的已達 2 檔，自動靜音",
    )
    small = _ch2(nav=1_000.0, boxx_shares=10.0)
    assert c2.evaluate_channel2(small, REGIME_B, TAIL).reasons == (
        "部位否決：受單筆 6%／總 12%／虧損 0.2% NAV 上限，可買股數 < 1",
    )


def test_baseline_channel3_strings() -> None:
    p2_note = (
        "若 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後放量突破且新 CallWall 上移、"
        "停損寬度 ≤ 10%，將自動升級為通道 3 P1"
    )
    risk_notes = (
        "單檔上限 10% NAV、最多持有 1 檔",
        "零股不得開 CC／−3x，且不得向下攤平",
    )
    assert c3._P2_NOTE == p2_note
    assert c3._RISK_NOTES == risk_notes
    assert c3.evaluate_channel3(_ch3(), REGIME_B, NOON).notes == risk_notes
    watch = _ch3(spot=99.0, volume_breakout=False)
    assert c3.evaluate_channel3(watch, REGIME_B, NOON).notes == (p2_note,)
    assert c3.evaluate_channel3(_ch3(atr_15m=6.0), REGIME_B, NOON).reasons == (
        "停損寬度 11.43% 超過上限 10.0%",
    )
    tiny = _ch3(nav=500.0, boxx_shares=5.0)
    assert c3.evaluate_channel3(tiny, REGIME_B, NOON).reasons == (
        "可買股數為 0（NAV 不足以滿足 10% 資金與 1% 風險上限）",
    )


def test_baseline_channel4_strings() -> None:
    result = c4.evaluate_channel4(_ch4(), REGIME_A, NOON)
    assert (result.status, result.target_shares) == ("ENTRY", 25)
    assert result.notes == (
        "路徑 A（日線動能）准入：D > 0、綠點或由負收斂轉強，且 15m > 0，"
        "站上 Flip 與 Session VWAP（不要求 65m 與催化劑）；浮盈 +3.0% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖（保本門檻依出場檢查當下的模式判定）",
        "催化劑標註：Tier-1 投行升評（僅標註，不作准入條件）",
        "停損寬度 6.00%：0.30% NAV 風險預算限縮股數為 25 股（名目上限可買 30 股）",
        "−15% 跳空壓力：25 股 × $200.00 × 15% = $750.00（0.75% NAV）",
        "零股催化反彈部位嚴禁開立 Covered Call（CC）或買入 −3x 反向槓桿 ETF",
    )
    assert result.reasons == (
        "通道 4 日線動能（路徑 A）進場：D > 0、綠點或由負收斂轉強，且 15m > 0、"
        "正 Gamma 站上 VWAP、有效空間與 R/R 達標（停損 $188.00、25 股）",
    )


def test_baseline_exit_strings() -> None:
    assert ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 101.0, 95.0, None, atr_1d=0.1
    ).reasons == (
        "通道 4 尚未達保本鎖定條件（浮盈 +1.00% < +2.5%，且未觸及第一 CallWall）",
    )
    assert ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 104.0, 95.0, None, atr_1d=4.0
    ).reasons == (
        "通道 4 帳面浮盈 +4.00% ≥ +2.5%",
        "浮盈已達保本下限（目前 +1.00×ATR(1D)）",
        "建議將 STOP MARKET 上移至 100.20（+0.2% 保本鎖），或部分獲利了結轉泊 BOXX",
    )
    assert ex.evaluate_ch4_time_stop("T", 2, False, False).reasons == (
        "通道 4 持有 2 交易日，未達 T+3 時間停損",
    )
    assert ex.evaluate_ch4_time_stop("T", 3, True, False).reasons == (
        "通道 4 已突破上方阻力，免除 T+3 時間停損",
    )
    assert ex.evaluate_ch4_time_stop("T", 3, False, True).reasons == (
        "通道 4 已鎖定保本停損（+0.2%），免除 T+3 時間停損",
    )
    assert ex.evaluate_ch4_time_stop("T", 3, False, False).reasons == (
        "通道 4 持有達 T+3 交易日（≥ T+3），未突破阻力且未鎖定保本停損，"
        "觸發時間停損清倉轉泊 BOXX",
    )


def test_baseline_silence_gate_strings() -> None:
    assert sg.evaluate_ch4_macro_blackout(
        CPI, CPI_T_MINUS_24H, True, _exemption(-0.03)
    ).reasons == (
        "總經 Tier-1 通道 4 黑窗（T-48h～T-8h 未豁免）：CPI（30 日滾動 MDD 須 > -2.5%）",
    )
    assert _flatten().reasons == (
        "低風險例外：30 日滾動 MDD −1.00%（> −2.00%）且 −15% 跳空損失 0.45% NAV"
        "（< 0.50%），保留原 STOP MARKET @ $95.00，不執行總經前夕平倉（Nonfarm Payrolls）",
    )
    assert _flatten(rolling_30d_mdd=-0.03, position_notional=5000.0).reasons == (
        "總經 Tier-1 事件前最後正規尾盤確認（04:20–04:40 UTC+8（冬令））："
        "Nonfarm Payrolls 將於下一交易日開盤窗口前／內登場，且未鎖定保本停損，執行 P0 平倉",
        "低風險例外未成立：30 日 MDD −3.00% ≤ −2.00%；−15% 跳空損失 0.75% NAV ≥ 0.50%",
    )


# ---------- 體制 A：槽位、BOXX 下限、段位 ----------
def test_expanded_ch1_limits() -> None:
    assert cg.ch1_limits("NORMAL", profile=AGG) == cg.Ch1Limits(40, 3)
    assert cg.ch1_limits("YELLOW_COOLDOWN", profile=AGG) == cg.Ch1Limits(20, 2)
    assert cg.ch1_limits("RED_LOCKOUT", profile=AGG) == cg.Ch1Limits(0, 0)
    assert cg.ch1_limits(None, profile=AGG) is None


def test_expanded_regime_a_capital_slots_and_boxx_floor() -> None:
    def check(
        profile: RegimeRiskProfile, boxx: float, used: int, floor: float = 0.20
    ) -> cg.RegimeACheck:
        return cg.evaluate_regime_a_capital(
            spot=100.0,
            nav=100_000.0,
            fund=_fund(boxx, 100.0, 100_000.0, floor),
            slots_used=used,
            mdd_level="NORMAL",
            profile=profile,
        )

    ok = check(AGG, 300.0, 2)
    assert ok.allowed and ok.buy_shares == 40 and ok.slots_max == 3
    assert not check(CON, 300.0, 2).allowed
    assert not check(AGG, 300.0, 3).allowed
    low = check(AGG, 220.0, 0)
    assert low.suggested_max_shares == 20
    assert low.reasons == (
        "可動用資金不足，無法籌足整筆買進款",
        "可改以 20 股建倉",
    )


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (_ch1(), 40),
        (_ch1_stage2(40), 35),
        (_ch1_stage3(75), 25),
        (_ch1(held_stage=0, held_shares=30, stage0_avg_cost=98.0), 10),
    ],
)
def test_expanded_ch1_stage_shares(inputs: c1.Ch1Inputs, expected: int) -> None:
    r = c1.evaluate_channel1(inputs, REGIME_A, NOON, profile=AGG)
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == expected


def test_cross_profile_add_on_capped_at_cumulative_target() -> None:
    r = c1.evaluate_channel1(_ch1_stage2(40), REGIME_A, NOON, profile=CON)
    assert r.status == "ENTRY" and r.target_shares == 30


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (_ch1_stage2(30), 40),
        (_ch1_stage3(70), 30),
        (_ch1_stage2(15), 40),
    ],
)
def test_baseline_add_on_unchanged(inputs: c1.Ch1Inputs, expected: int) -> None:
    r = c1.evaluate_channel1(inputs, REGIME_A, NOON)
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == expected


def test_add_on_zero_target_is_not_entry() -> None:
    r = c1.evaluate_channel1(_ch1_stage2(75), REGIME_A, NOON)
    assert r.status == "VETOED" and r.target_shares == 0
    assert r.reasons == ("持股已達第 2 段累計目標 70 股，無需加碼",)


def test_any_profile_sequence_never_exceeds_one_lot() -> None:
    profiles = (CON, AGG)
    for p1, p2, p3 in product(profiles, repeat=3):
        for first in (p1.ch1_stage_shares[0], p1.ch1_yellow_stage1_shares):
            held = first
            for stage_inputs, profile in ((_ch1_stage2, p2), (_ch1_stage3, p3)):
                r = c1.evaluate_channel1(
                    stage_inputs(held), REGIME_A, NOON, profile=profile
                )
                held += r.target_shares
            assert held <= 100


# ---------- 通道 2 ----------
def test_expanded_stage0_loss_cap() -> None:
    # 停損寬度 7.88%（≤ 8% 上限）；NAV 2 萬使各組虧損上限綁定
    wide = _ch2(intraday_low=94.0, upper_target=140.0, nav=20_000.0, boxx_shares=200.0)
    base = c2.evaluate_channel2(wide, REGIME_B, TAIL)
    expanded = c2.evaluate_channel2(wide, REGIME_B, TAIL, profile=AGG)
    assert base.target_shares == 5
    assert expanded.target_shares == 8
    assert expanded.max_loss_pct_nav is not None
    assert 0.20 < expanded.max_loss_pct_nav <= 0.35
    small = _ch2(nav=1_000.0, boxx_shares=10.0)
    assert c2.evaluate_channel2(small, REGIME_B, TAIL, profile=AGG).reasons == (
        "部位否決：受單筆 6%／總 15%／虧損 0.35% NAV 上限，可買股數 < 1",
    )


def test_expanded_stage0_total_cap_never_binds() -> None:
    held = _ch2(
        nav=10_000.0,
        boxx_shares=100.0,
        intraday_low=99.0,
        active_stage0=(("X", AGG.stage0_max_single_pct),),
        open_stop_loss_pcts=(0.0,),
    )
    r = c2.evaluate_channel2(held, REGIME_B, TAIL, profile=AGG)
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 6  # 單檔 6% 綁定，剩餘合計額度 9% 未綁定
    assert AGG.stage0_max_tickers * AGG.stage0_max_single_pct < 15.0


# ---------- 通道 3 ----------
@pytest.mark.parametrize(
    ("atr", "shares"),
    [
        (3.5, 150),  # 寬度 7.0% < 7.33%：15% 資金上限綁定
        (3.7, 148),  # 寬度 7.4% > 7.33%：1.1% 虧損上限綁定
    ],
)
def test_expanded_rs_binding_boundary(atr: float, shares: int) -> None:
    inputs = _ch3(spot=100.0, original_call_wall=95.0, atr_15m=atr)
    r = c3.evaluate_channel3(inputs, REGIME_B, NOON, profile=AGG)
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == shares
    assert r.notes[0] == "單檔上限 15% NAV、最多持有 1 檔"


def test_expanded_rs_strings_and_width_limit() -> None:
    wide = _ch3(spot=100.0, original_call_wall=95.0, atr_15m=3.8)
    assert c3.evaluate_channel3(wide, REGIME_B, NOON, profile=AGG).reasons == (
        "停損寬度 7.60% 超過上限 7.5%",
    )
    assert c3.evaluate_channel3(wide, REGIME_B, NOON).status == "ENTRY"
    watch = _ch3(spot=99.0, volume_breakout=False)
    note = c3.evaluate_channel3(watch, REGIME_B, NOON, profile=AGG).notes[0]
    assert "停損寬度 ≤ 7.5%" in note
    tiny = _ch3(nav=500.0, boxx_shares=5.0)
    assert c3.evaluate_channel3(tiny, REGIME_B, NOON, profile=AGG).reasons == (
        "可買股數為 0（NAV 不足以滿足 15% 資金與 1.1% 風險上限）",
    )


# ---------- 體制 B 合併上限與權益預算 ----------
def test_regime_b_dual_track_cap_keeps_expanded_ch4_total_unbound() -> None:
    assert AGG.regime_b_max_total_pct == 22.0
    assert (
        AGG.regime_b_max_total_pct + AGG.ch4_max_nominal_pct
        < AGG.regime_b_with_ch4_max_total_pct
    )
    budget = cg.available_equity_budget("B", 100_000.0, 22_000.0, profile=AGG)
    assert budget is not None
    assert budget > 100_000.0 * AGG.ch4_max_nominal_pct / 100.0


def test_expanded_equity_budget() -> None:
    assert cg.available_equity_budget(
        "A", 100_000.0, 0.0, profile=AGG
    ) == pytest.approx(80_000.0)
    assert cg.available_equity_budget(
        "B", 100_000.0, 0.0, profile=AGG
    ) == pytest.approx(35_000.0)
    assert cg.available_equity_budget("C", 100_000.0, 0.0, profile=AGG) == 0.0


# ---------- 通道 4 倉位 ----------
@pytest.mark.parametrize(
    ("profile", "stop", "shares"),
    [
        (AGG, 94.1, 100),  # 寬度 5.9% < 6.0%：10% 名目綁定
        (AGG, 93.9, 98),  # 寬度 6.1%：0.60% 風險綁定
        (CON, 95.1, 60),  # 寬度 4.9% < 5.0%：6% 名目綁定
        (CON, 94.9, 58),  # 寬度 5.1%：0.30% 風險綁定
    ],
)
def test_ch4_nominal_binding_boundary(
    profile: RegimeRiskProfile, stop: float, shares: int
) -> None:
    sizing = cg.compute_ch4_shares(100_000.0, 100.0, stop, 1e9, profile=profile)
    assert sizing.shares == shares


def test_expanded_channel4_entry_and_budget() -> None:
    r = c4.evaluate_channel4(_ch4(atr_15m=10.0), REGIME_A, NOON, profile=AGG)
    assert (r.status, r.target_shares) == ("ENTRY", 40)
    assert r.notes[2] == (
        "停損寬度 7.50%：0.60% NAV 風險預算限縮股數為 40 股（名目上限可買 50 股）"
    )
    held = _ch4(current_non_boxx_equity=30_000.0)
    assert c4.evaluate_channel4(held, REGIME_B, NOON).status == "VETOED"
    expanded = c4.evaluate_channel4(held, REGIME_B, NOON, profile=AGG)
    assert (expanded.status, expanded.target_shares) == ("ENTRY", 25)


# ---------- 通道 4 出場 ----------
def test_expanded_breakeven_and_time_stop() -> None:
    assert not ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 102.49, 95.0, None, atr_1d=0.1
    ).should_act
    base_hit = ex.evaluate_ch4_breakeven_lock("T", 100.0, 102.5, 95.0, None, atr_1d=0.1)
    assert base_hit.should_act
    assert base_hit.reasons[0] == "通道 4 帳面浮盈 +2.50% ≥ +2.5%"
    hit = ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 102.5, 95.0, None, profile=AGG, atr_1d=0.1
    )
    assert hit.should_act
    assert hit.reasons[0] == "通道 4 帳面浮盈 +2.50% ≥ +2.5%"
    custom = replace(CON, ch4_breakeven_trigger_gain_pct=3.5)
    assert not ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 103.0, 95.0, None, profile=custom, atr_1d=0.1
    ).should_act
    assert ex.evaluate_ch4_breakeven_lock(
        "T", 100.0, 103.5, 95.0, None, profile=custom, atr_1d=0.1
    ).should_act
    day3 = ex.evaluate_ch4_time_stop("T", 3, False, False, profile=AGG)
    assert not day3.should_act
    assert day3.reasons == ("通道 4 持有 3 交易日，未達 T+4 時間停損",)
    assert ex.evaluate_ch4_time_stop("T", 4, False, False, profile=AGG).should_act


# ---------- MDD 門檻跟隨 guard_profile ----------
def test_force_liquidate_follows_guard_profile() -> None:
    def exit_for(dd: float, guard: RegimeRiskProfile) -> bool:
        return ex.evaluate_ch4_regime_or_mdd_exit(
            "T", REGIME_A, rolling_30d_mdd=dd, guard_profile=guard
        ).should_act

    assert exit_for(-0.065, CON) is True
    assert exit_for(-0.09, AGG) is False
    assert exit_for(-0.10, AGG) is True
    liquidate, reasons = rt.is_channel4_force_liquidate(
        REGIME_A, rolling_30d_mdd=-0.102, guard_profile=AGG
    )
    assert liquidate
    assert reasons == (
        "30 日滾動 MDD -10.20% ≤ -10.0%：通道 4 既有部位立即 P0 清倉轉泊 BOXX",
    )


def test_route_and_entry_follow_guard_profile() -> None:
    def route(guard: RegimeRiskProfile) -> rt.RegimeDecision:
        return rt.route_regime(
            10200.0,
            10000.0,
            15.0,
            0.9,
            False,
            rolling_30d_mdd=-0.08,
            guard_profile=guard,
        )

    assert route(CON).allow_channel4 is False
    assert route(AGG).allow_channel4 is True
    inputs = _ch4(rolling_30d_mdd=-0.08)
    assert c4.evaluate_channel4(inputs, route(AGG), NOON).status == "BLOCKED"
    r = c4.evaluate_channel4(inputs, route(AGG), NOON, guard_profile=AGG)
    assert r.status == "ENTRY", r.reasons


# ---------- 總經例外 ----------
@pytest.mark.parametrize(("mdd", "allowed"), [(-0.044, True), (-0.045, False)])
def test_expanded_blackout_exemption(mdd: float, allowed: bool) -> None:
    result = sg.evaluate_ch4_macro_blackout(
        CPI, CPI_T_MINUS_24H, True, _exemption(mdd), profile=AGG
    )
    assert result.allowed is allowed
    if not allowed:
        assert "30 日滾動 MDD 須 > -4.5%" in result.reasons[0]


def test_channel4_passes_profile_to_blackout() -> None:
    inputs = _ch4(macro_events=CPI, macro_exemption=_exemption(-0.03))
    now = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
    assert c4.evaluate_channel4(inputs, REGIME_A, now).status == "BLOCKED"
    r = c4.evaluate_channel4(inputs, REGIME_A, now, profile=AGG)
    assert r.status == "ENTRY", r.reasons


def test_expanded_macro_keep_low_risk_thresholds() -> None:
    keep = _flatten(rolling_30d_mdd=-0.034, position_notional=4900.0, profile=AGG)
    assert keep.action == CH4_ACTION_MACRO_KEEP and not keep.should_act
    assert "（> −3.50%）" in keep.reasons[0] and "（< 0.75%）" in keep.reasons[0]
    flat = _flatten(rolling_30d_mdd=-0.035, position_notional=5000.0, profile=AGG)
    assert flat.action == CH4_ACTION_MACRO_FLATTEN and flat.should_act
    assert flat.reasons[1] == (
        "低風險例外未成立：30 日 MDD −3.50% ≤ −3.50%；−15% 跳空損失 0.75% NAV ≥ 0.75%"
    )


def _gain_case(**kw: Any) -> ExitDecision:
    args: dict[str, Any] = {
        "rolling_30d_mdd": -0.05,
        "current_price": 101.5,
        "stop_market_protected": True,
        "profile": AGG,
    }
    args.update(kw)
    return _flatten(**args)


def test_expanded_gain_keep_branch() -> None:
    keep = _gain_case()
    assert keep.action == CH4_ACTION_MACRO_KEEP and not keep.should_act
    assert keep.reasons == (
        "浮盈例外：浮盈 +1.50%（≥ +1.50%）且已掛 STOP MARKET @ $95.00，"
        "不執行總經前夕平倉（Nonfarm Payrolls）",
    )


@pytest.mark.parametrize(
    "override",
    [
        {"current_price": 101.49},
        {"current_price": None},
        {"current_price": math.nan},
        {"current_price": math.inf},
        {"current_price": True},
        {"current_price": 0.0},
        {"current_price": -101.5},
        {"stop_market_protected": None},
        {"stop_market_protected": False},
        {"stop_market_protected": 1},
        {"stop_market_protected": "yes"},
        {"profile": CON},
        {"profile": CON, "current_price": 200.0},
    ],
)
def test_gain_keep_branch_fail_closed(override: dict[str, Any]) -> None:
    result = _gain_case(**override)
    assert result.action == CH4_ACTION_MACRO_FLATTEN
    assert result.priority == "P0" and result.should_act


_STOP_NOW = datetime(2026, 12, 4, 20, 25, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("created_at", "protected"),
    [
        ("2026-11-24 20:25:00", True),  # 10 天
        ("2026-09-05 20:25:00", True),  # 恰 90 天
        ("2026-09-04 20:25:00", False),  # 91 天
        (None, False),
        ("", False),
        ("not-a-date", False),
    ],
)
def test_gtc90_stop_protection_expires_after_90_days(
    created_at: Optional[str], protected: bool
) -> None:
    order: dict[str, Any] = {
        "symbol": "NVDA",
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "stop_price": 96.0,
        "quantity": 20.0,
        "created_at": created_at,
    }
    assert (
        _has_stop_market_protection([order], "NVDA", 20.0, now_utc=_STOP_NOW)
        is protected
    )
