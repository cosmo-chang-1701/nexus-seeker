"""推播卡片與 CC 開倉篩選依體制風險參數組（基準／擴張）導出文字的測試。

基準版字串為改動前擷取的完整輸出，逐字寫死以 `==` 比對。
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
from typing import Any, Optional

import pytest

from market_analysis.regime_allocation import EntryFundingPlan, RotationOrder
from market_analysis.push_engine.card_payload import (
    _BAD_TOKEN_RE,
    ComplianceSnapshot,
    FundingInstruction,
    build_cc_sell_card,
    build_p0_card,
    build_p1_card,
    build_p2_card,
    build_regime_c_card,
    build_schedule_card,
)
from market_analysis.push_engine.cc_contract_screen import (
    CcCandidate,
    CcContractPick,
    select_cc_contract,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_TIME_STOP,
    EntryEvaluation,
    ExitDecision,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

NOW = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 4)
FOOTER = "2026-12-05 01:00 UTC+8"
BASE = REGIME_PROFILE_CONSERVATIVE
WIDE = REGIME_PROFILE_AGGRESSIVE

_FUNDING_LINE = (
    "賣出 BOXX 34 股 → 限價買入 BE 20 股 @ $200.00" "（下單後請先更新持股與現金）"
)
_STOP_LINE = "成交後 30 秒內掛 STOP MARKET @ $190.00（距離 −5.00%）"
_RR_LINE = "R/R = 2.00 : 1 ｜ 單筆最大止損 $200.00 (0.20%)"
_MICRO_LINE = "現價 $200.00 / 原突破牆 $198 / 新頂牆 $220 ｜ 尾盤防守線鎖定 $198"
_COMPLIANCE_HEAD = (
    "零股禁開 CC / 禁開 -3x ｜ 熔斷 0/3 ｜ 情境 未知 ｜ 通道 4 保留額度：未知 ｜ 同日停損鎖：False ｜ "
    "第 0 段持有 1/1 ｜ RS 龍頭零股持有 0/1"
)

Specs = dict[str, tuple[str, ...]]

BASELINE: Specs = {
    "ch1_yellow": (
        "BE｜Tier 1｜右側第一段慢牛豁免建倉（15 股）｜P1｜買入 20 股",
        _FUNDING_LINE,
        _STOP_LINE,
        _RR_LINE,
        _COMPLIANCE_HEAD + " ｜ Max Pain 乖離 +5.0% (≤15% PASS) ｜ "
        "MDD 等級：黃燈降檔 首段 15 股・單槽 ｜ Tier 1 槽位 0/1 ｜ "
        "中價位效率標的（$150–$265） ｜ BOXX＋現金 55.0%（下限 ≥ 40%） ｜ "
        "整組計 1 筆主動交易 ｜ 慢牛豁免",
        _MICRO_LINE,
    ),
    "ch1_normal": (
        "BE｜Tier 1｜右側第一段慢牛豁免建倉（30 股）｜P1｜買入 20 股",
        _FUNDING_LINE,
        _STOP_LINE,
        _RR_LINE,
        _COMPLIANCE_HEAD + " ｜ Max Pain 乖離 +5.0% (≤15% PASS) ｜ "
        "MDD 等級：正常 ｜ Tier 1 槽位 0/1 ｜ "
        "中價位效率標的（$150–$265） ｜ BOXX＋現金 55.0%（下限 ≥ 40%） ｜ "
        "整組計 1 筆主動交易 ｜ 慢牛豁免",
        _MICRO_LINE,
    ),
    "stage0": (
        "BE｜第 0 段 A（超跌反轉｜軌道 2A）｜P1｜買入 20 股",
        _FUNDING_LINE,
        _STOP_LINE,
        _RR_LINE,
        _COMPLIANCE_HEAD + " ｜ Max Pain 乖離 +5.0% (≤15% PASS) ｜ "
        "體制 B 雙軌曝險 12.0% / 22%（第 0 段探針: 1/1・RS 龍頭零股: 0/1） ｜ "
        "BOXX＋現金 55.0%（下限 ≥ 40%） ｜ 整組計 1 筆主動交易",
        _MICRO_LINE,
    ),
    "ch4": (
        "BE｜通道 4（<= 6.0%／T+3）｜P1｜買入 20 股",
        _FUNDING_LINE,
        "成交後 30 秒內掛 STOP MARKET @ $190.00（距離 −5.00%｜停損寬度 <= 8.5%）",
        "R/R = 2.00 : 1 ｜ 單筆最大止損 $200.00 (0.20%，上限 <= 0.30% NAV)"
        " ｜ −15% 跳空損失 $600.00（0.60% NAV）",
        _COMPLIANCE_HEAD + " ｜ 通道 4 持有 0/1 ｜ Max Pain 偏離 +5.0% (≤18% PASS) ｜ "
        "BOXX＋現金 55.0%（下限 ≥ 40%） ｜ 整組計 1 筆主動交易",
        "現價 $200.00 / Session VWAP 缺值 / 上檔壓力牆 $220 ｜ 尾盤防守線鎖定 $198",
    ),
    "cc_sell": (
        "BE｜動作：CC_SELL｜P1",
        "原因：逼近頂牆",
        "先撤該批百股 STOP MARKET，再賣出該批百股的 Covered Call",
        "備註：無",
        "整股：可評估 CC ｜ 熔斷 0/3 ｜ 情境 未知 ｜ 通道 4 保留額度：未知 ｜ 同日停損鎖：False ｜ 第 0 段持有 1/1 ｜ RS 龍頭零股持有 0/1",
        "現價 $200.00 / Call 牆 $220",
    ),
    "p2_sto": (
        "BE｜通道 4（<= 6.0%／T+3）｜PROVISIONAL_CAP_WARNING（盤中 STO 暫定封頂警示）",
        "盤中偵測履約價 $210 出現 STO Call 賣方壓制訊號",
        "不直接阻擋當下進場：待盤後（16:15 ET，冬令 05:15／夏令 04:15 UTC+8）方向確認及次日開盤前 OI 增量兩階段驗證",
        "備註",
    ),
}

BASELINE_P0: dict[str, tuple[str, str]] = {
    CH4_ACTION_BREAKEVEN_LOCK: (
        "[P0 緊急風控] BE｜通道 4 保本鎖定",
        "浮盈達標且達 +1R 或 1.0×ATR(1D)，將 STOP MARKET 上移至保本鎖定價（+0.2%）",
    ),
    CH4_ACTION_TIME_STOP: (
        "[P0 緊急風控] BE｜通道 4 T+3 時間停損",
        "通道 4 持有達 T+3 時間停損上限，立即市價全數出清轉泊 BOXX",
    ),
    CH4_ACTION_LIQUIDATE: (
        "[P0 緊急風控] BE｜通道 4 強制清倉",
        "體制 C 或 30 日 MDD 觸及 −6.5% 強制清倉，立即市價全數出清轉泊 BOXX",
    ),
    CH4_ACTION_MACRO_FLATTEN: (
        "[P0 緊急風控] BE｜通道 4 總經前夕尾盤平倉",
        "總經 Tier-1 事件前最後正規尾盤未保本，立即市價全數出清轉泊 BOXX",
    ),
}


def _plan(boxx_shares: int, price: float = 118.5) -> EntryFundingPlan:
    """只賣 BOXX 的籌資方案。"""
    sells = (RotationOrder("BOXX", "SELL", boxx_shares),) if boxx_shares else ()
    return EntryFundingPlan(True, 0.0, sells, boxx_shares * price, None, None, (), ())


def _eval(**over: Any) -> EntryEvaluation:
    base = EntryEvaluation(
        channel="CH1",
        symbol="BE",
        status="ENTRY",
        priority="P1",
        stage=1,
        target_shares=20,
        target_capital_pct=None,
        entry_price=200.0,
        stop_price=190.0,
        risk_per_share=10.0,
        reward_per_share=20.0,
        rr=2.0,
        max_loss_pct_nav=0.2,
        max_pain_premium_pct=5.0,
        breakout_wall=198.0,
        new_call_wall=220.0,
        reasons=(),
        entry_kind="SLOW_BULL_EXEMPT",
    )
    return dataclasses.replace(base, **over)


def _comp(**over: Any) -> ComplianceSnapshot:
    base = ComplianceSnapshot(
        is_odd_lot=True,
        active_trades_today=0,
        has_long_stopout_today=False,
        stage0_count=1,
        rs_leader_count=0,
        mdd_level="YELLOW_COOLDOWN",
        ch1_slots_used=0,
        ch1_slots_max=1,
        reserve_after_pct=55.0,
        boxx_floor_pct=40.0,
        mid_price=True,
        regime_b_total_pct=12.0,
        ch2_count=1,
        ch3_count=0,
    )
    return dataclasses.replace(base, **over)


def _p0_decision(action: str) -> ExitDecision:
    return ExitDecision(
        symbol="BE",
        action=action,
        priority="P0",
        should_act=True,
        reasons=("原因",),
        notes=(),
    )


def _p1_items(
    ev: EntryEvaluation,
    comp: ComplianceSnapshot,
    kwargs: dict[str, RegimeRiskProfile],
) -> tuple[str, ...]:
    return build_p1_card(
        ev,
        generated_at=NOW,
        funding=FundingInstruction(plan=_plan(34), buy_shares=20, limit_price=200.0),
        compliance=comp,
        nav=100_000.0,
        is_add_on=False,
        **kwargs,
    ).items


def _cards(profile: Optional[RegimeRiskProfile]) -> Specs:
    """各卡片本文；profile 為 None 時完全不傳 profile／guard_profile。"""
    kw: dict[str, RegimeRiskProfile] = (
        {} if profile is None else {"profile": profile, "guard_profile": profile}
    )
    cc = ExitDecision(
        symbol="BE",
        action="CC_SELL",
        priority="P1",
        should_act=True,
        reasons=("逼近頂牆",),
        notes=(),
    )
    sto = _eval(
        channel="CH4",
        status="WATCH",
        priority="P2",
        watch_kind="STO_PROVISIONAL_CAP",
        sto_cap_strike=210.0,
        notes=("備註",),
    )
    return {
        "ch1_yellow": _p1_items(_eval(), _comp(), kw),
        "ch1_normal": _p1_items(_eval(), _comp(mdd_level="NORMAL"), kw),
        "stage0": _p1_items(_eval(channel="STAGE0", entry_kind=None), _comp(), kw),
        "ch4": _p1_items(
            _eval(channel="CH4", entry_kind=None, stage=None), _comp(), kw
        ),
        "cc_sell": build_cc_sell_card(
            cc,
            generated_at=NOW,
            compliance=_comp(
                is_odd_lot=False, reserve_after_pct=None, boxx_floor_pct=None
            ),
            spot=200.0,
            call_wall=220.0,
            **kw,
        ).items,
        "p2_sto": build_p2_card(sto, NOW, **kw).lines,
    }


@pytest.mark.parametrize("profile", [None, BASE])
def test_baseline_card_text_unchanged(profile: Optional[RegimeRiskProfile]) -> None:
    assert _cards(profile) == BASELINE


@pytest.mark.parametrize("action", list(BASELINE_P0))
def test_baseline_p0_text_unchanged(action: str) -> None:
    implicit = build_p0_card(_p0_decision(action), NOW)
    explicit = build_p0_card(
        _p0_decision(action), NOW, profile=BASE, guard_profile=BASE
    )
    assert implicit == explicit
    assert (implicit.title, implicit.red_line) == BASELINE_P0[action]
    assert implicit.lines == ("原因",)
    assert implicit.footer == FOOTER


def test_baseline_regime_c_and_schedule_unchanged() -> None:
    assert build_regime_c_card("分支", ["行"], "紅字", NOW) == build_regime_c_card(
        "分支", ["行"], "紅字", NOW, profile=BASE, guard_profile=BASE
    )
    assert build_schedule_card("[排程] 標題", ["行"], NOW) == build_schedule_card(
        "[排程] 標題", ["行"], NOW, profile=BASE, guard_profile=BASE
    )


def test_expanded_card_text() -> None:
    cards = _cards(WIDE)
    assert cards["ch4"][0] == "BE｜通道 4（<= 10.0%／T+4）｜P1｜買入 20 股"
    assert "上限 <= 0.60% NAV" in cards["ch4"][3]
    assert "右側第一段慢牛豁免建倉（20 股）｜P1｜買入 20 股" in cards["ch1_yellow"][0]
    assert "MDD 等級：黃燈降檔 首段 20 股・2 槽" in cards["ch1_yellow"][4]
    # 下限取自配置目標，與參數組無關
    assert "下限 ≥ 40%" in cards["ch1_yellow"][4]
    assert "慢牛豁免建倉（40 股）" in cards["ch1_normal"][0]
    assert "MDD 等級：正常" in cards["ch1_normal"][4]
    assert cards["stage0"][4] == BASELINE["stage0"][4]
    assert cards["p2_sto"][0].startswith("BE｜通道 4（<= 10.0%／T+4）｜")


def test_expanded_p0_text() -> None:
    time_stop = build_p0_card(
        _p0_decision(CH4_ACTION_TIME_STOP), NOW, profile=WIDE, guard_profile=WIDE
    )
    assert time_stop.title == "[P0 緊急風控] BE｜通道 4 T+4 時間停損"
    assert time_stop.red_line == (
        "通道 4 持有達 T+4 時間停損上限，立即市價全數出清轉泊 BOXX"
    )
    liquidate = build_p0_card(
        _p0_decision(CH4_ACTION_LIQUIDATE), NOW, profile=WIDE, guard_profile=WIDE
    )
    assert liquidate.red_line == (
        "體制 C 或 30 日 MDD 觸及 −10.0% 強制清倉，立即市價全數出清轉泊 BOXX"
    )


def test_p0_threshold_follows_guard_profile_not_entry_profile() -> None:
    """降檔遲滯：進場已回基準、守門仍為擴張時兩者各自取值。"""
    liquidate = build_p0_card(
        _p0_decision(CH4_ACTION_LIQUIDATE), NOW, profile=BASE, guard_profile=WIDE
    )
    assert "−10.0%" in (liquidate.red_line or "")
    liquidate = build_p0_card(
        _p0_decision(CH4_ACTION_LIQUIDATE), NOW, profile=WIDE, guard_profile=BASE
    )
    assert "−6.5%" in (liquidate.red_line or "")
    time_stop = build_p0_card(
        _p0_decision(CH4_ACTION_TIME_STOP), NOW, profile=BASE, guard_profile=WIDE
    )
    assert "T+3" in time_stop.title


@pytest.mark.parametrize("profile", [BASE, WIDE])
def test_cards_never_contain_nan_or_inf(profile: RegimeRiskProfile) -> None:
    texts = [line for body in _cards(profile).values() for line in body]
    for action in BASELINE_P0:
        card = build_p0_card(
            _p0_decision(action), NOW, profile=profile, guard_profile=profile
        )
        texts += [card.title, card.red_line or "", *card.lines]
    assert not [t for t in texts if _BAD_TOKEN_RE.search(t)]


def _pick(delta: float, profile: Optional[RegimeRiskProfile]) -> CcContractPick:
    candidate = CcCandidate(
        expiry=date(2027, 1, 3),
        strike=220.0,
        opt_type="CALL",
        delta=delta,
        iv_pct=55.0,
        bid=1.0,
        ask=1.2,
    )
    kw: dict[str, RegimeRiskProfile] = {} if profile is None else {"profile": profile}
    return select_cc_contract(
        [candidate],
        today=TODAY,
        spot=200.0,
        call_wall=220.0,
        unlock_full_cc=True,
        shares=100.0,
        vix=22.0,
        **kw,
    )


@pytest.mark.parametrize("profile", [None, BASE])
def test_cc_screen_baseline_delta_band(profile: Optional[RegimeRiskProfile]) -> None:
    accepted = _pick(0.22, profile)
    assert accepted.contracts == 1
    assert accepted.reasons == (
        "選定 2027-01-03 $220.00C：DTE 30、Delta 0.22、IV 55.0%、"
        "距 CallWall $220.00 差 $0.00",
    )
    rejected = _pick(0.27, profile)
    assert rejected.contract is None
    assert rejected.reasons == (
        "無合約同時符合 DTE 25–35、Delta 0.20–0.25、IV 45%–85%"
        "（VIX 22.00 ≥ 20.0，IV 下限 45%）與單腳 Call 條件",
    )


def test_cc_screen_expanded_delta_band() -> None:
    assert _pick(0.27, WIDE).contracts == 1
    rejected = _pick(0.22, WIDE)
    assert rejected.contract is None
    assert "Delta 0.25–0.30、" in rejected.reasons[0]
