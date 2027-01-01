"""單元測試：Tier 2 進場卡版面（`build_p1_card` 的 TIER2_BREAKOUT／TIER2_PULLBACK）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from cogs.embed_builders.push_engine_embeds import build_push_p1_embed
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    P1CardPayload,
    Tier2Compliance,
    build_p1_card,
    correlation_parts,
)
from market_analysis.push_engine.common import EntryEvaluation, EntryKind
from market_analysis.push_engine.correlation_caps import CorrelationRoom
from market_analysis.regime_allocation import EntryFundingPlan

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=ZoneInfo("America/New_York"))
REGISTRATION = "成交後請於次一交易日前登記持股與均價；逾期登記不會追蹤 8/21 EMA 退場"


def _tier2(**over: Any) -> Tier2Compliance:
    values: dict[str, Any] = {
        "used_pct": 1.0,
        "remaining_pct": 4.0,
        "names": 1,
        "max_names": 2,
        "open_risk_pct": 0.1,
        "max_risk_pct": 0.45,
        "positive_periods": ("W", "3D"),
        "warnings": ("WARNING: DTE ≤ 2 佔比缺失，不以末日牆計算停利與 R/R",),
        "flags": ("TIER2_MACRO_EXEMPT",),
    }
    values.update(over)
    return Tier2Compliance(**values)


def _evaluation(kind: EntryKind, **over: Any) -> EntryEvaluation:
    base = EntryEvaluation(
        channel="CH1",
        symbol="NVDA",
        status="ENTRY",
        priority="P1",
        stage=1,
        target_shares=30,
        target_capital_pct=3.0,
        entry_price=100.0,
        stop_price=97.0,
        risk_per_share=3.0,
        reward_per_share=None,
        rr=None,
        max_loss_pct_nav=0.09,
        max_pain_premium_pct=None,
        breakout_wall=None,
        new_call_wall=None,
        reasons=("Tier 2 訊號成立",),
        risk_basis="Tier 2 停損",
        entry_kind=kind,
        ema_21=98.5,
    )
    return replace(base, **over)


def _card(
    evaluation: EntryEvaluation,
    tier2: Optional[Tier2Compliance] = None,
    correlation: Optional[CorrelationRoom] = None,
) -> P1CardPayload:
    plan = EntryFundingPlan(True, 3000.0, (), 0.0, 40.0, 40.0, (), ())
    return build_p1_card(
        evaluation,
        generated_at=NOW,
        funding=FundingInstruction(plan, evaluation.target_shares, 100.0),
        compliance=ComplianceSnapshot(
            is_odd_lot=True,
            active_trades_today=0,
            has_long_stopout_today=False,
            stage0_count=0,
            rs_leader_count=0,
            mdd_level="NORMAL",
            cash_scenario="A",
            ch4_reserve_available=True,
            tier2=_tier2() if tier2 is None else tier2,
            correlation=correlation,
        ),
        nav=100000.0,
        is_add_on=False,
    )


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        ("TIER2_BREAKOUT", "Tier 2 高壓縮突破（單檔 ≤ 1.5%）"),
        ("TIER2_PULLBACK", "Tier 2 多週期回檔（單檔 ≤ 3.0%）"),
    ],
)
def test_tier2_card_items(kind: EntryKind, label: str) -> None:
    item1, item2, item3, item4, item5, item6 = _card(_evaluation(kind)).items
    assert item1 == f"NVDA｜{label}｜P1｜買入 30 股"
    assert "限價買入 NVDA 30 股" in item2
    assert "STOP MARKET" in item3 and "GTC_90" in item3 and "$97.00" in item3
    assert REGISTRATION in item3
    assert item4.startswith("R/R 不適用（不以末日牆計停利）")
    assert "缺值" not in item4
    assert "$90.00 (0.09%)" in item4
    for text in (
        "Tier 2 名目已用 1.0%／剩餘 4.0%",
        "現有 1/2 檔",
        "開放風險 0.10%／0.45%",
        "正向週期 W／3D",
        "WARNING: DTE ≤ 2 佔比缺失",
        "TIER2_MACRO_EXEMPT",
        "體制 B 禁止加碼",
    ):
        assert text in item5
    for text in (
        "Max Pain",
        "Tier 1 槽位",
        "第 0 段持有",
        "RS 龍頭零股持有",
        "可評估 CC",
    ):
        assert text not in item5
    assert item6 == "現價 $100.00 / 停損價 $97.00 / 21 EMA $98.50"


@pytest.mark.parametrize("cross_tier", [False, True], ids=["normal", "cross_tier"])
def test_slot_line_by_cross_tier(cross_tier: bool) -> None:
    card = _card(
        _evaluation("TIER2_PULLBACK"),
        _tier2(
            stock_slots=3,
            cross_tier=cross_tier,
            cross_tier_risk_pct=0.85,
            legacy_tier1_mv_pct=10.0,
        ),
    )
    item5 = card.items[4]
    assert "Tier 2 名目已用 1.0%／剩餘 4.0%" in item5
    assert "個股槽位 3/8" in item5 and "/5" not in item5
    extra = "｜跨層 Open Risk 0.85%／1.00%｜留存舊 Tier 1 市值 10.0%（上限 40%）"
    assert (extra in item5) is cross_tier
    assert ("跨層" in item5) is cross_tier


def test_tier2_embed_is_not_truncated() -> None:
    room = CorrelationRoom(
        ok=True,
        reasons=(),
        remaining_usd=12000.0,
        theme="Semiconductors",
        theme_count=2,
        theme_pct=0.38,
        sector="Technology",
        sector_pct=0.63,
    )
    card = _card(
        _evaluation("TIER2_BREAKOUT"),
        _tier2(
            stock_slots=8,
            cross_tier=True,
            cross_tier_risk_pct=0.85,
            legacy_tier1_mv_pct=40.0,
        ),
        room,
    )
    embed = build_push_p1_embed(card)
    assert [field.value for field in embed.fields] == list(card.items)
    item5 = embed.fields[4].value or ""
    assert "個股槽位 8/8｜跨層 Open Risk 0.85%／1.00%" in item5
    for part in correlation_parts(room):
        assert part in item5
    assert correlation_parts(room)


def test_macro_exempt_flag_only_when_used() -> None:
    card = _card(_evaluation("TIER2_PULLBACK"), _tier2(flags=(), warnings=()))
    assert "TIER2_MACRO_EXEMPT" not in card.items[4]
    assert "體制 B 禁止加碼" in card.items[4]


def test_tier2_card_refused_without_ema_or_budget_info() -> None:
    with pytest.raises(CardRefused):
        _card(_evaluation("TIER2_PULLBACK", ema_21=None))
    evaluation = _evaluation("TIER2_PULLBACK")
    plan = EntryFundingPlan(True, 3000.0, (), 0.0, 40.0, 40.0, (), ())
    with pytest.raises(CardRefused):
        build_p1_card(
            evaluation,
            generated_at=NOW,
            funding=FundingInstruction(plan, 30, 100.0),
            compliance=ComplianceSnapshot(
                is_odd_lot=True,
                active_trades_today=0,
                has_long_stopout_today=False,
                stage0_count=0,
                rs_leader_count=0,
            ),
            nav=100000.0,
            is_add_on=False,
        )
