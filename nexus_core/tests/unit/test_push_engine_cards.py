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
from market_analysis.push_engine.card_payload import (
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
from market_analysis.push_engine.common import (
    MAX_PAIN_PREMIUM_EPS,
    EntryEvaluation,
    ExitDecision,
)
from market_analysis.push_engine.silence_gate import DAILY_CIRCUIT_BREAKER_MAX_TRADES

FOOTER_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC\+8$")
WINTER = datetime(2026, 11, 30, 20, 30, tzinfo=timezone.utc)  # UTC+8 12-01 04:30
SUMMER = datetime(2026, 7, 1, 20, 30, tzinfo=timezone.utc)  # UTC+8 07-02 04:30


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
    return FundingInstruction(
        boxx_shares_to_sell=80, boxx_price=118.5, buy_shares=47, limit_price=201.5
    )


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
    assert items[1] == "賣出 BOXX 80 股 → 限價買入 BE 47 股 @ $201.50"
    assert items[2] == (
        "成交後 30 秒內掛 STOP MARKET @ $185.00（距離 −8.19%／2.0×ATR_15m 達標）"
    )
    assert items[3] == "R/R = 2.15 : 1 ｜ 單筆最大止損 $775.50 (0.81%)"
    assert items[4] == (
        "零股禁開 CC / 禁開 -3x ｜ 熔斷 1/2 ｜ 同日停損鎖：False ｜ 第 0 段持有 0/2 ｜ "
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
    zero = dataclasses.replace(_funding(), boxx_shares_to_sell=0)
    card = build_p1_card(
        _eval(),
        generated_at=WINTER,
        funding=zero,
        compliance=_comp(),
        nav=1.0,
        is_add_on=False,
    )
    assert card.items[1].startswith("無需賣出 BOXX")
    bad = dataclasses.replace(_funding(), boxx_price=math.nan)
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
        action="SELL_CC",
        priority="P1",
        should_act=True,
        reasons=("逼近頂牆",),
        notes=(),
    )
    return dataclasses.replace(base, **over)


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
    for over in ({"limit_price": math.nan}, {"boxx_price": 0.0}, {"buy_shares": 0}):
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
