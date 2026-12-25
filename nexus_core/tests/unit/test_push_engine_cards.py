"""push_engine 卡片內容與 Embed 單元測試。"""

from __future__ import annotations

import dataclasses
import math
import re
from datetime import datetime, timezone
from typing import Any, Optional

import pytest

from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.push_engine_embeds import (
    build_push_p0_embed,
    build_push_p1_embed,
    build_push_p2_embed,
    build_push_schedule_embed,
)
from market_analysis.regime_allocation import EntryFundingPlan, RotationOrder
from market_analysis.push_engine.card_payload import (
    CC_CANCEL_STOP_LINE,
    ComplianceSnapshot,
    FundingInstruction,
    P1CardPayload,
    boxx_shares_to_fund,
    CardRefused,
    build_cc_sell_card,
    build_p0_card,
    build_p1_card,
    build_p2_card,
    build_regime_c_card,
    build_schedule_card,
)
from market_analysis.push_engine.channel4_catalyst_rebound import Ch4Evaluation
from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_TIME_STOP,
    MAX_PAIN_PREMIUM_EPS,
    EntryEvaluation,
    ExitDecision,
)
from market_analysis.push_engine.silence_gate import DAILY_CIRCUIT_BREAKER_MAX_TRADES

FOOTER_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC\+8$")
WINTER = datetime(2026, 11, 30, 20, 30, tzinfo=timezone.utc)  # UTC+8 12-01 04:30
SUMMER = datetime(2026, 7, 1, 20, 30, tzinfo=timezone.utc)  # UTC+8 07-02 04:30


def _plan(boxx_shares: int, price: float = 118.5) -> EntryFundingPlan:
    """只賣 BOXX 的籌資方案。"""
    sells = (RotationOrder("BOXX", "SELL", boxx_shares),) if boxx_shares else ()
    return EntryFundingPlan(True, 0.0, sells, boxx_shares * price, None, None, (), ())


def _eval(**over: Any) -> EntryEvaluation:
    base = EntryEvaluation(
        channel="RS_LEADER",
        symbol="BE",
        status="ENTRY",
        priority="P1",
        stage=1,
        target_shares=47,
        target_capital_pct=9.9,
        entry_price=201.5,
        stop_price=185.0,
        risk_per_share=16.5,
        reward_per_share=35.5,
        rr=2.15,
        max_loss_pct_nav=0.81,
        max_pain_premium_pct=19.4,
        breakout_wall=200.0,
        new_call_wall=235.0,
        reasons=(),
        notes=("逼近突破牆",),
        risk_basis="2.0×ATR_15m 達標",
    )
    return dataclasses.replace(base, **over)


def _funding() -> FundingInstruction:
    return FundingInstruction(plan=_plan(80), buy_shares=47, limit_price=201.5)


def _comp() -> ComplianceSnapshot:
    return ComplianceSnapshot(
        is_odd_lot=True,
        active_trades_today=1,
        has_long_stopout_today=False,
        stage0_count=0,
        rs_leader_count=0,
    )


def _p1(is_add_on: bool = False, **over: Any) -> P1CardPayload:
    return build_p1_card(
        _eval(**over),
        generated_at=WINTER,
        funding=_funding(),
        compliance=_comp(),
        nav=95_740.0,
        is_add_on=is_add_on,
    )


def test_boxx_shares_ceil() -> None:
    assert boxx_shares_to_fund(47 * 201.5, 118.5) == 80
    assert boxx_shares_to_fund(100.0, 50.0) == 2
    assert boxx_shares_to_fund(-1.0, 50.0) == 0
    assert boxx_shares_to_fund(0.0, 50.0) == 0
    for amount, price in [
        (100.0, 0.0),
        (100.0, -1.0),
        (math.nan, 50.0),
        (100.0, math.nan),
        (math.inf, 50.0),
    ]:
        with pytest.raises(CardRefused):
            boxx_shares_to_fund(amount, price)


def test_p1_spec_examples_exact() -> None:
    card = _p1()
    items = card.items
    assert len(items) == 6
    assert items[1] == (
        "賣出 BOXX 80 股 → 限價買入 BE 47 股 @ $201.50" "（下單後請先更新持股與現金）"
    )
    assert items[2] == (
        "成交後 30 秒內掛 STOP MARKET @ $185.00（距離 −8.19%／2.0×ATR_15m 達標）"
    )
    assert items[3] == "R/R = 2.15 : 1 ｜ 單筆最大止損 $775.50 (0.81%)"
    assert items[4] == (
        "零股禁開 CC / 禁開 -3x ｜ 熔斷 1/3 ｜ 情境 未知 ｜ 通道 4 保留額度：未知 ｜ 同日停損鎖：False ｜ 第 0 段持有 0/2 ｜ "
        "通道 3 持有 0/1 ｜ Max Pain 乖離 +19.4% (≤25% PASS)"
    )
    assert (
        items[5] == "現價 $201.50 / 原突破牆 $200 / 新頂牆 $235 ｜ 尾盤防守線鎖定 $200"
    )
    assert card.title == "[P1 准入買點] BE"


def test_p1_add_on_note_and_no_risk_basis() -> None:
    card = _p1(is_add_on=True, risk_basis=None)
    items = card.items
    assert items[5].endswith("先撤舊單再合併掛單一張最新總股數 STOP MARKET")
    assert items[2].endswith("（距離 −8.19%）")
    assert len(items) == 6


def test_p1_missing_values_never_render_nan() -> None:
    card = _p1(
        rr=None,
        max_loss_pct_nav=math.nan,
        max_pain_premium_pct=math.nan,
        breakout_wall=None,
        new_call_wall=math.nan,
    )
    text = "\n".join(card.items).lower()
    assert "nan" not in text
    assert "缺值" in text
    assert len(card.items) == 6


@pytest.mark.parametrize(
    "over",
    [
        {"entry_price": None},
        {"stop_price": None},
        {"entry_price": math.nan},
        {"stop_price": math.inf},
        {"stop_price": 210.0},
        {"target_shares": 0},
        {"status": "WATCH"},
        {"priority": None},
        {"priority": "P2"},
    ],
)
def test_p1_fail_closed(over: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _p1(**over)


def test_p1_funding_zero_boxx_and_invalid() -> None:
    zero = dataclasses.replace(_funding(), plan=_plan(0))
    card = build_p1_card(
        _eval(),
        generated_at=WINTER,
        funding=zero,
        compliance=_comp(),
        nav=1.0,
        is_add_on=False,
    )
    assert card.items[1].startswith("使用現金 $0.00 → 限價買入")
    bad = dataclasses.replace(_funding(), plan=dataclasses.replace(_plan(80), ok=False))
    with pytest.raises(ValueError):
        build_p1_card(
            _eval(),
            generated_at=WINTER,
            funding=bad,
            compliance=_comp(),
            nav=1.0,
            is_add_on=False,
        )


def test_p1_loss_pct_falls_back_to_nav() -> None:
    card = build_p1_card(
        _eval(max_loss_pct_nav=None),
        generated_at=WINTER,
        funding=_funding(),
        compliance=_comp(),
        nav=95_740.0,
        is_add_on=False,
    )
    assert card.items[3].endswith("$775.50 (0.81%)")


def _decision(red: Optional[str] = "全數出清，立即市價賣出") -> ExitDecision:
    return ExitDecision(
        symbol="BE",
        action="EXIT_ALL",
        priority="P0",
        should_act=True,
        reasons=("跌破 Gamma Flip",),
        notes=("備註 A",),
        red_line=red,
    )


def test_p0_red_line_first_and_footer() -> None:
    card = build_p0_card(_decision(), WINTER)
    assert card.footer == "2026-12-01 04:30 UTC+8"
    assert card.red_line == "全數出清，立即市價賣出"
    embed = build_push_p0_embed(card)
    assert embed.description is not None
    first = embed.description.splitlines()[0]
    assert "全數出清，立即市價賣出" in first
    assert "跌破 Gamma Flip" in embed.description
    assert card.title.startswith("[P0 緊急風控]")


def test_p0_without_red_line() -> None:
    card = build_p0_card(_decision(None), WINTER)
    embed = build_push_p0_embed(card)
    assert embed.description is not None
    assert embed.description.startswith("• ")


def test_regime_c_red_first_and_nan_cleaned() -> None:
    card = build_regime_c_card("分支 A", ["現價 nan", "第二行"], "紅字警示", SUMMER)
    embed = build_push_p0_embed(card)
    assert embed.description is not None
    assert embed.description.splitlines()[0].endswith("紅字警示**")
    assert "nan" not in embed.description.lower()
    assert card.title.startswith("[P0 緊急風控]")


def test_footers_winter_and_summer() -> None:
    assert build_p0_card(_decision(), WINTER).footer == "2026-12-01 04:30 UTC+8"
    assert build_p0_card(_decision(), SUMMER).footer == "2026-07-02 04:30 UTC+8"
    assert FOOTER_RE.match(build_p0_card(_decision(), SUMMER).footer)


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValueError):
        build_p0_card(_decision(), datetime(2026, 12, 1, 4, 30))


def _cc_decision(**over: Any) -> ExitDecision:
    base = ExitDecision(
        symbol="BE",
        action="CC_SELL",
        priority="P1",
        should_act=True,
        reasons=("逼近頂牆",),
        notes=(),
    )
    return dataclasses.replace(base, **over)


def _build_cc(decision: ExitDecision) -> P1CardPayload:
    return build_cc_sell_card(
        decision,
        generated_at=WINTER,
        compliance=dataclasses.replace(_comp(), is_odd_lot=False),
        spot=201.5,
        call_wall=235.0,
    )


def test_cc_sell_card_uses_decision_red_line() -> None:
    text = "下單前必先撤銷該批百股之 STOP MARKET 硬停損單，嚴守一券一用"
    assert _build_cc(_cc_decision(red_line=text)).red_line == text
    assert _build_cc(_cc_decision(red_line=None)).red_line == CC_CANCEL_STOP_LINE


def test_cc_sell_card_requires_exact_action() -> None:
    for action in ("SELL_CC", "CC_CLOSE"):
        with pytest.raises(CardRefused):
            _build_cc(_cc_decision(action=action))
    assert _build_cc(_cc_decision(action="CC_SELL")).kind == "P1_CC"


def test_cc_sell_card() -> None:
    comp = dataclasses.replace(_comp(), is_odd_lot=False)
    card = build_cc_sell_card(
        _cc_decision(),
        generated_at=WINTER,
        compliance=comp,
        spot=201.5,
        call_wall=235.0,
    )
    assert len(card.items) == 6
    assert card.red_line == "先撤該批百股 STOP MARKET"
    assert card.items[2].startswith("先撤該批百股 STOP MARKET")
    assert card.title == "[P1 CC 賣出] BE"
    embed = build_push_p1_embed(card)
    assert embed.description is not None
    assert embed.description.startswith("🔴")
    with pytest.raises(ValueError):
        build_cc_sell_card(
            _cc_decision(),
            generated_at=WINTER,
            compliance=_comp(),
            spot=201.5,
            call_wall=None,
        )
    with pytest.raises(ValueError):
        build_cc_sell_card(
            _cc_decision(),
            generated_at=WINTER,
            compliance=comp,
            spot=math.nan,
            call_wall=None,
        )
    nan_wall = build_cc_sell_card(
        _cc_decision(),
        generated_at=WINTER,
        compliance=comp,
        spot=201.5,
        call_wall=math.nan,
    )
    assert "nan" not in nan_wall.items[5].lower()


def test_p2_and_schedule_cards() -> None:
    p2 = build_p2_card(_eval(status="WATCH"), WINTER)
    assert p2.title == "[P2 逼近觀察] BE"
    assert p2.lines == ("逼近突破牆",)
    empty = build_p2_card(_eval(status="WATCH", notes=(), reasons=()), WINTER)
    assert empty.lines == ("無補充說明",)
    sched = build_schedule_card("[排程] BOXX 歸集", ["賣出 BOXX 10 股"], SUMMER)
    assert sched.title == "[排程] BOXX 歸集"
    assert sched.to_dict()["tier"] == "SCHEDULE"


def test_to_dict_shapes() -> None:
    assert _p1().to_dict()["tier"] == "P1"
    assert len(_p1().to_dict()["items"]) == 6
    assert build_p0_card(_decision(), WINTER).to_dict()["tier"] == "P0"
    assert build_p2_card(_eval(status="WATCH"), WINTER).to_dict()["tier"] == "P2"


def test_embeds_are_nexus_embed_with_utc8_footer() -> None:
    p1 = _p1()
    p0 = build_p0_card(_decision(), WINTER)
    p2 = build_p2_card(_eval(status="WATCH"), WINTER)
    sched = build_schedule_card("[排程] BOXX 歸集", ["x"], WINTER)
    pairs: list[tuple[str, NexusEmbed]] = [
        (p0.footer, build_push_p0_embed(p0)),
        (p1.footer, build_push_p1_embed(p1)),
        (p2.footer, build_push_p2_embed(p2)),
        (sched.footer, build_push_schedule_embed(sched)),
    ]
    for footer, embed in pairs:
        assert isinstance(embed, NexusEmbed)
        assert FOOTER_RE.match(footer)
        assert embed.footer.text is not None
        assert embed.footer.text.endswith(footer)
        assert embed.timestamp is None
        for f in embed.fields:
            assert f.value is not None and len(f.value) <= 1024


def test_p1_embed_has_six_fields() -> None:
    embed = build_push_p1_embed(_p1())
    assert len(embed.fields) == 6
    assert embed.title == "[P1 准入買點] BE"


def test_p1_buy_shares_mismatch_refused() -> None:
    for shares in (46, 48):
        bad = dataclasses.replace(_funding(), buy_shares=shares)
        with pytest.raises(CardRefused):
            build_p1_card(
                _eval(),
                generated_at=WINTER,
                funding=bad,
                compliance=_comp(),
                nav=95_740.0,
                is_add_on=False,
            )


def test_p1_invalid_funding_inputs_refused() -> None:
    for over in (
        {"limit_price": math.nan},
        {"plan": dataclasses.replace(_plan(80), cash_usd=math.nan)},
        {"buy_shares": 0},
    ):
        bad = dataclasses.replace(_funding(), **over)
        with pytest.raises(CardRefused):
            build_p1_card(
                _eval(),
                generated_at=WINTER,
                funding=bad,
                compliance=_comp(),
                nav=95_740.0,
                is_add_on=False,
            )


def test_p1_kind_and_field_labels() -> None:
    card = _p1()
    assert card.kind == "P1_ENTRY"
    embed = build_push_p1_embed(card)
    assert [f.name for f in embed.fields][2:] == [
        "3️⃣ 硬停損單規格",
        "4️⃣ 實算盈虧比與最大虧損",
        "5️⃣ 合規確認標籤",
        "6️⃣ 微觀結構與委託單調校",
    ]
    comp = dataclasses.replace(_comp(), is_odd_lot=False)
    cc = build_cc_sell_card(
        _cc_decision(), generated_at=WINTER, compliance=comp, spot=201.5, call_wall=None
    )
    assert cc.kind == "P1_CC"
    assert build_push_p1_embed(cc).fields[2].name == "3️⃣ 先撤停損"


def test_whole_lot_text_and_breaker_denominator() -> None:
    comp = dataclasses.replace(_comp(), is_odd_lot=False)
    card = build_p1_card(
        _eval(),
        generated_at=WINTER,
        funding=_funding(),
        compliance=comp,
        nav=95_740.0,
        is_add_on=False,
    )
    assert card.items[4].startswith("整股：可評估 CC ｜ 熔斷 1/")
    assert f"熔斷 1/{DAILY_CIRCUIT_BREAKER_MAX_TRADES}" in card.items[4]


def test_max_pain_eps_boundary_is_pass() -> None:
    card = _p1(max_pain_premium_pct=25.0 + MAX_PAIN_PREMIUM_EPS / 2)
    assert "PASS" in card.items[4]
    card = _p1(max_pain_premium_pct=25.5)
    assert "FAIL" in card.items[4]


def test_p0_refuses_non_p0_or_not_actionable() -> None:
    with pytest.raises(CardRefused):
        build_p0_card(dataclasses.replace(_decision(), priority="P1"), WINTER)
    with pytest.raises(CardRefused):
        build_p0_card(dataclasses.replace(_decision(), should_act=False), WINTER)


def test_p2_refuses_non_watch() -> None:
    with pytest.raises(CardRefused):
        build_p2_card(_eval(status="ENTRY"), WINTER)


def test_cc_refuses_bad_source() -> None:
    comp = dataclasses.replace(_comp(), is_odd_lot=False)
    for over in ({"priority": "P0"}, {"should_act": False}, {"action": "EXIT_ALL"}):
        with pytest.raises(CardRefused):
            build_cc_sell_card(
                _cc_decision(**over),
                generated_at=WINTER,
                compliance=comp,
                spot=201.5,
                call_wall=None,
            )


def test_card_refused_is_value_error_but_naive_datetime_is_not_refused() -> None:
    assert issubclass(CardRefused, ValueError)
    with pytest.raises(ValueError) as exc:
        build_p0_card(_decision(), datetime(2026, 12, 1, 4, 30))
    assert not isinstance(exc.value, CardRefused)


def test_embed_title_truncated_and_empty_p0_description() -> None:
    long_card = build_schedule_card("標" * 400, ["x"], WINTER)
    assert len(build_push_schedule_embed(long_card).title or "") <= 256
    empty = build_p0_card(_decision(None), WINTER)
    empty = dataclasses.replace(empty, lines=())
    embed = build_push_p0_embed(empty)
    assert embed.description == "（無詳細內容）"


def test_ch4_p1_six_items_and_all_fields_gap_shock() -> None:
    ev = EntryEvaluation(
        channel="CH4",
        symbol="NVDA",
        status="ENTRY",
        priority="P1",
        stage=None,
        target_shares=10,
        target_capital_pct=5.2,
        entry_price=500.0,
        stop_price=475.0,
        risk_per_share=25.0,
        reward_per_share=40.0,
        rr=1.6,
        max_loss_pct_nav=0.25,
        max_pain_premium_pct=12.0,
        breakout_wall=None,
        new_call_wall=530.0,
        reasons=(),
        risk_basis="15m 催化突破結構停損",
        session_vwap=495.5,
        high_price_bridge=True,
        allow_covered_call=False,
        allow_inverse_3x=False,
        sto_cap_status="PROVISIONAL_CAP_WARNING",
        sto_cap_strike=520.0,
        macro_close_deadline_utc8="2026-12-08 04:20–04:40 UTC+8",
    )
    funding = FundingInstruction(plan=_plan(43), buy_shares=10, limit_price=500.0)
    # 即使 caller 未標記 is_odd_lot，通道 4 合規欄仍必須強制顯示零股禁開 CC / 禁開 -3x
    comp = dataclasses.replace(_comp(), is_odd_lot=False, ch4_count=0)
    card = build_p1_card(
        ev,
        generated_at=WINTER,
        funding=funding,
        compliance=comp,
        nav=100_000.0,
        is_add_on=False,
    )
    assert len(card.items) == 6
    assert (
        "NVDA｜通道 4（<= 6.0%／T+3）｜P1｜買入 10 股｜[高價龍頭跨通道銜接]"
        == card.items[0]
    )
    assert card.items[1] == (
        "賣出 BOXX 43 股 → 限價買入 NVDA 10 股 @ $500.00" "（下單後請先更新持股與現金）"
    )
    assert "STOP MARKET @ $475.00" in card.items[2]
    assert "−5.00%" in card.items[2]
    assert "<= 8.5%" in card.items[2]
    assert "R/R = 1.60 : 1" in card.items[3]
    assert "$250.00 (0.25%，上限 <= 0.30% NAV)" in card.items[3]
    assert "−15% 跳空損失 $750.00（0.75% NAV）" in card.items[3]
    assert "零股禁開 CC / 禁開 -3x" in card.items[4]
    assert "通道 4 持有 0/1" in card.items[4]
    assert "Max Pain 偏離 +12.0% (≤18% PASS)" in card.items[4]
    assert "[高價龍頭跨通道銜接]" in card.items[4]
    assert "總經尾盤淨空截止 2026-12-08 04:20–04:40 UTC+8" in card.items[4]
    assert "現價 $500.00 / Session VWAP $495.50 / 上檔壓力牆 $530" in card.items[5]
    assert "PROVISIONAL_CAP_WARNING" in card.items[5]
    assert "@ $520" in card.items[5]

    embed = build_push_p1_embed(card)
    assert isinstance(embed, NexusEmbed)
    assert len(embed.fields) == 6
    assert embed.timestamp is None
    assert FOOTER_RE.match(card.footer)
    assert card.footer == "2026-12-01 04:30 UTC+8"
    assert (embed.footer.text or "").endswith(card.footer)


def test_ch4_p1_without_bridge_and_max_pain_fail_and_nan_safe() -> None:
    ev = _eval(
        channel="CH4",
        symbol="AMD",
        stage=None,
        target_shares=20,
        entry_price=150.0,
        stop_price=144.0,
        rr=math.nan,
        max_loss_pct_nav=None,
        max_pain_premium_pct=18.5,
        breakout_wall=None,
        new_call_wall=math.nan,
        session_vwap=math.nan,
        high_price_bridge=False,
        sto_cap_status=None,
        macro_close_deadline_utc8=None,
    )
    funding = FundingInstruction(plan=_plan(26), buy_shares=20, limit_price=150.0)
    card = build_p1_card(
        ev,
        generated_at=SUMMER,
        funding=funding,
        compliance=_comp(),
        nav=100_000.0,
        is_add_on=False,
    )
    assert len(card.items) == 6
    assert "[高價龍頭跨通道銜接]" not in card.items[0]
    assert "[高價龍頭跨通道銜接]" not in card.items[4]
    assert "總經尾盤淨空截止" not in card.items[4]
    assert "Max Pain 偏離 +18.5% (≤18% FAIL)" in card.items[4]
    assert "現價 $150.00 / Session VWAP 缺值 / 上檔壓力牆 缺值" == card.items[5]
    text = "\n".join(card.items).lower()
    assert "nan" not in text
    assert "inf" not in text


@pytest.mark.parametrize("nav", [0.0, math.nan])
def test_ch4_p1_invalid_nav_gap_shock_shows_missing(nav: float) -> None:
    ev = _eval(
        channel="CH4",
        symbol="AMD",
        stage=None,
        target_shares=20,
        entry_price=150.0,
        stop_price=144.0,
        max_loss_pct_nav=None,
    )
    funding = FundingInstruction(plan=_plan(26), buy_shares=20, limit_price=150.0)
    card = build_p1_card(
        ev,
        generated_at=WINTER,
        funding=funding,
        compliance=_comp(),
        nav=nav,
        is_add_on=False,
    )
    assert "（缺值 NAV）" in card.items[3]
    assert "nan" not in "\n".join(card.items).lower()


@pytest.mark.parametrize(
    "status",
    [
        "WEEKLY_PIN_NOISE",
        "INTRAWEEK_PRESSURE",
        "PROVISIONAL_CAP_WARNING",
        "CONFIRMED_HARD_CAP",
    ],
)
def test_sto_cap_status_badges_distinguished(status: str) -> None:
    ev = _eval(
        channel="CH4",
        stage=None,
        entry_price=100.0,
        stop_price=96.0,
        target_shares=20,
        session_vwap=99.0,
        sto_cap_status=status,
        sto_cap_strike=105.0,
    )
    funding = FundingInstruction(plan=_plan(17), buy_shares=20, limit_price=100.0)
    card = build_p1_card(
        ev,
        generated_at=WINTER,
        funding=funding,
        compliance=_comp(),
        nav=100_000.0,
        is_add_on=False,
    )
    assert status in card.items[5]
    assert "@ $105" in card.items[5]


def test_sto_cap_status_badges_all_have_distinct_labels() -> None:
    statuses = (
        "WEEKLY_PIN_NOISE",
        "INTRAWEEK_PRESSURE",
        "PROVISIONAL_CAP_WARNING",
        "CONFIRMED_HARD_CAP",
    )
    rendered = []
    for status in statuses:
        card = _p1(sto_cap_status=status, sto_cap_strike=240.0)
        rendered.append(card.items[5].split(" ｜ STO ")[1])
    assert len(set(rendered)) == 4


@pytest.mark.parametrize(
    ("action", "expected_title_part", "reason"),
    [
        (
            CH4_ACTION_TIME_STOP,
            "通道 4 T+3 時間停損",
            "通道 4 持有滿 T+3 交易日，觸發時間停損",
        ),
        (
            CH4_ACTION_LIQUIDATE,
            "通道 4 強制清倉",
            "30 日滾動 MDD -7.00% <= -6.5%／體制 C，強制清倉轉泊 BOXX",
        ),
        (
            CH4_ACTION_MACRO_FLATTEN,
            "通道 4 總經前夕尾盤平倉",
            "總經 Tier-1 事件前最後正規尾盤確認，未鎖定保本停損，執行 P0 平倉",
        ),
    ],
)
def test_ch4_p0_cards_render_cleanly_to_nexus_embed(
    action: str, expected_title_part: str, reason: str
) -> None:
    decision = ExitDecision(
        symbol="NVDA",
        action=action,
        priority="P0",
        should_act=True,
        reasons=(reason,),
        notes=("轉泊 BOXX",),
        red_line=None,
    )
    card = build_p0_card(decision, WINTER)
    assert expected_title_part in card.title
    assert card.red_line is not None
    assert FOOTER_RE.match(card.footer)
    embed = build_push_p0_embed(card)
    assert isinstance(embed, NexusEmbed)
    assert embed.timestamp is None
    assert (embed.footer.text or "").endswith(card.footer)
    assert embed.description is not None
    assert embed.description.startswith("🔴")
    assert reason in embed.description
    assert "nan" not in embed.description.lower()
    assert "inf" not in embed.description.lower()


def test_p2_sto_provisional_cap_card_and_refusals() -> None:
    ev = _eval(
        channel="CH4",
        status="WATCH",
        priority="P2",
        watch_kind="STO_PROVISIONAL_CAP",
        sto_cap_status="PROVISIONAL_CAP_WARNING",
        sto_cap_strike=220.0,
        notes=("盤中出現大額 STO Call",),
    )
    card = build_p2_card(ev, SUMMER)
    assert card.title == "[P2 盤中 STO 暫時壓制警示] BE"
    joined = "\n".join(card.lines)
    assert "PROVISIONAL_CAP_WARNING" in joined
    assert "$220" in joined
    assert "不直接阻擋" in joined
    assert "盤後" in joined and "次日" in joined
    embed = build_push_p2_embed(card)
    assert isinstance(embed, NexusEmbed)
    assert embed.timestamp is None
    assert FOOTER_RE.match(card.footer)
    assert card.footer == "2026-07-02 04:30 UTC+8"
    assert (embed.footer.text or "").endswith(card.footer)

    nan_card = build_p2_card(
        _eval(
            status="WATCH",
            priority="P2",
            watch_kind="STO_PROVISIONAL_CAP",
            sto_cap_status=None,
            sto_cap_strike=math.nan,
            notes=(),
            reasons=(),
        ),
        WINTER,
    )
    nan_text = "\n".join(nan_card.lines).lower()
    assert "nan" not in nan_text
    assert "inf" not in nan_text
    assert "缺值" in nan_text

    with pytest.raises(CardRefused):
        build_p2_card(
            _eval(
                status="WATCH",
                priority="P2",
                watch_kind="STO_PROVISIONAL_CAP",
                sto_cap_status="CONFIRMED_HARD_CAP",
            ),
            WINTER,
        )


def test_ch4_p1_dual_resonance_and_reduced_sizing_card() -> None:
    ev = _eval(
        channel="CH4",
        symbol="SPCX",
        stage=None,
        target_shares=40,
        target_capital_pct=4.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_share=5.0,
        reward_per_share=6.0,
        rr=1.2,
        max_loss_pct_nav=0.20,
        max_pain_premium_pct=2.0,
        breakout_wall=None,
        new_call_wall=106.0,
        session_vwap=99.0,
        entry_kind="CH4_DUAL_RESONANCE",
        ch4_reduced_sizing=True,
    )
    funding = FundingInstruction(plan=_plan(35), buy_shares=40, limit_price=100.0)
    card = build_p1_card(
        ev,
        generated_at=WINTER,
        funding=funding,
        compliance=dataclasses.replace(_comp(), is_odd_lot=True, ch4_count=0),
        nav=100_000.0,
        is_add_on=False,
    )
    assert "通道 4（<= 4.0%／T+3）" in card.items[0]
    assert "上限 <= 0.20% NAV" in card.items[3]
    assert "短線雙週期反轉共振" in card.items[4]
    assert "體制 B 深負減半額度" in card.items[4]
    text = "\n".join(card.items).lower()
    assert "nan" not in text
    assert "inf" not in text


@pytest.mark.parametrize(
    ("path_a", "expected", "absent"),
    [
        (True, "日線動能（路徑 A）", "雙週期"),
        (False, "短線雙週期反轉共振", "路徑 A"),
    ],
)
def test_ch4_p1_tag_follows_admission_path(
    path_a: bool, expected: str, absent: str
) -> None:
    base = _eval(
        channel="CH4",
        symbol="SPCX",
        stage=None,
        breakout_wall=None,
        entry_kind="CH4_DUAL_RESONANCE",
    )
    values = {f.name: getattr(base, f.name) for f in dataclasses.fields(base)}
    card = build_p1_card(
        Ch4Evaluation(**values, momentum_path_a=path_a),
        generated_at=WINTER,
        funding=_funding(),
        compliance=dataclasses.replace(_comp(), ch4_count=0),
        nav=100_000.0,
        is_add_on=False,
    )
    assert card.items[4].endswith(expected)
    assert absent not in "\n".join(card.items)


def test_ch4_p1_path_c_pead_tag() -> None:
    base = _eval(
        channel="CH4",
        symbol="SPCX",
        stage=None,
        breakout_wall=None,
        entry_kind="CH4_PEAD",
    )
    values = {f.name: getattr(base, f.name) for f in dataclasses.fields(base)}
    card = build_p1_card(
        Ch4Evaluation(**values, momentum_path_a=False, ch4_path="C"),
        generated_at=WINTER,
        funding=_funding(),
        compliance=dataclasses.replace(_comp(), ch4_count=0),
        nav=100_000.0,
        is_add_on=False,
    )
    assert card.items[4].endswith("財報後 PEAD 零股（路徑 C）")
    assert "雙週期" not in "\n".join(card.items)


def test_ch4_p0_breakeven_lock_card_preserves_red_line() -> None:
    decision = ExitDecision(
        symbol="SPCX",
        action=CH4_ACTION_BREAKEVEN_LOCK,
        priority="P0",
        should_act=True,
        reasons=("通道 4 帳面浮盈 +2.50% ≥ +2.5%",),
        notes=("STOP MARKET 上移目標：100.20",),
        red_line="STOP MARKET 100.20",
    )
    card = build_p0_card(decision, WINTER)
    assert card.title == "[P0 緊急風控] SPCX｜通道 4 保本鎖定"
    assert card.red_line == "STOP MARKET 100.20"
    embed = build_push_p0_embed(card)
    assert embed.description is not None and "STOP MARKET 100.20" in embed.description


def test_p1_rs_leader_without_stage_omits_stage_and_never_renders_undetermined() -> (
    None
):
    card = _p1(stage=None, channel="RS_LEADER")
    assert card.items[0] == "BE｜通道 3｜P1｜買入 47 股"
    assert "階段未定" not in "\n".join(card.items)


def test_p1_stage0_without_walls_renders_stop_and_rebound_target() -> None:
    ev = _eval(
        channel="STAGE0",
        stage=0,
        target_shares=15,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_share=5.0,
        reward_per_share=10.0,
        rr=2.0,
        max_loss_pct_nav=0.15,
        max_pain_premium_pct=-2.0,
        breakout_wall=None,
        new_call_wall=None,
        session_vwap=99.5,
    )
    funding = FundingInstruction(plan=_plan(13), buy_shares=15, limit_price=100.0)
    card = build_p1_card(
        ev,
        generated_at=WINTER,
        funding=funding,
        compliance=dataclasses.replace(
            _comp(), regime_b_total_pct=1.5, ch2_count=1, ch3_count=0
        ),
        nav=100_000.0,
        is_add_on=False,
    )
    assert card.items[0] == "BE｜通道 2｜第 0 段｜P1｜買入 15 股"
    assert "原突破牆" not in card.items[5]
    assert "新頂牆" not in card.items[5]
    assert (
        card.items[5]
        == "現價 $100.00 / 停損價 $95.00 / 反彈目標 $110.00 / Session VWAP $99.50"
    )
