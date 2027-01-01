"""Tier 1 三機制（慢牛豁免、回踩切入、即期釘住）的 P1／P2 卡片測試。"""

from __future__ import annotations

import dataclasses
import math
from datetime import date, datetime, timezone
from typing import Any

import pytest

from market_analysis.regime_allocation import EntryFundingPlan, RotationOrder
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    P1CardPayload,
    P2CardPayload,
    build_p1_card,
    build_p2_card,
)
from market_analysis.push_engine.ch1_mechanisms import (
    PinNoiseResult,
    RetestPlan,
    empty_pin_result,
)
from market_analysis.push_engine.common import EntryEvaluation

NOW = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)


def _boxx_plan(boxx_shares: int, price: float = 118.5) -> EntryFundingPlan:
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
        target_shares=30,
        target_capital_pct=None,
        entry_price=100.0,
        stop_price=98.0,
        risk_per_share=2.0,
        reward_per_share=1.3,
        rr=0.65,
        max_loss_pct_nav=None,
        max_pain_premium_pct=5.0,
        breakout_wall=None,
        new_call_wall=106.0,
        reasons=(),
        entry_kind="STANDARD",
    )
    return dataclasses.replace(base, **over)


def _watch(**over: Any) -> EntryEvaluation:
    base: dict[str, Any] = {
        "status": "WATCH",
        "priority": "P2",
        "target_shares": 0,
        "entry_price": None,
        "stop_price": None,
        "entry_kind": None,
    }
    base.update(over)
    return _eval(**base)


def _p1(nav: float = 100_000.0, **over: Any) -> P1CardPayload:
    return build_p1_card(
        _eval(**over),
        generated_at=NOW,
        funding=FundingInstruction(
            plan=_boxx_plan(26), buy_shares=30, limit_price=100.0
        ),
        compliance=ComplianceSnapshot(
            is_odd_lot=True,
            active_trades_today=0,
            has_long_stopout_today=False,
            stage0_count=0,
            rs_leader_count=0,
        ),
        nav=nav,
        is_add_on=False,
    )


def _plan(**over: Any) -> RetestPlan:
    base = RetestPlan(
        stage=1,
        prev_call_wall=100.0,
        current_call_wall=106.0,
        floor=97.5,
        failure_line=97.1,
        mid=98.75,
        upside_pct=7.34,
        risk_per_share=2.0,
        rr=3.625,
        threshold=1.2,
        in_zone=False,
        live_reward=None,
        live_risk=None,
        live_rr=None,
        live_stop=None,
    )
    return dataclasses.replace(base, **over)


def _pin(**over: Any) -> PinNoiseResult:
    base = PinNoiseResult(
        status="NOISE",
        weekly_call_wall=101.0,
        weekly_expiry=date(2026, 12, 4),
        weekly_dte=0,
        weekly_oi_share=0.62,
        weekly_gex_share=None,
        ex_weekly_call_wall=108.0,
        ex_weekly_upside_pct=8.0,
        monthly_expiry=date(2026, 12, 18),
        reasons=(),
    )
    return dataclasses.replace(base, **over)


def _text(card: P1CardPayload | P2CardPayload) -> str:
    body = card.items if isinstance(card, P1CardPayload) else card.lines
    return "\n".join((card.title, *body))


def test_p1_slow_bull_label_and_tag_and_loss() -> None:
    card = _p1(entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    assert "右側第一段慢牛豁免建倉（30 股）" in card.items[0]
    assert "單筆最大止損 $60.00 (0.06%)" in card.items[3]
    assert "慢牛豁免" in card.items[4]
    assert len(card.items) == 6


def test_p1_slow_bull_refused_without_nav() -> None:
    with pytest.raises(CardRefused, match="總資產未知"):
        _p1(nav=math.nan, entry_kind="SLOW_BULL_EXEMPT")


@pytest.mark.parametrize("stage", [None, 2, 3])
def test_p1_slow_bull_requires_stage_1(stage: int | None) -> None:
    with pytest.raises(CardRefused, match="第 1 段"):
        _p1(entry_kind="SLOW_BULL_EXEMPT", stage=stage)


def test_p1_retest_label_and_tag() -> None:
    card = _p1(entry_kind="RETEST")
    assert "右側回踩舊 CallWall 限價切入（第 1 段）" in card.items[0]
    assert card.items[4].endswith(" ｜ 回踩切入")


def test_p1_pin_noise_ex_weekly_inline() -> None:
    card = _p1(pin_noise=_pin())
    assert "Ex-Weekly 月線頂牆 $108（2026-12-18）" in card.items[5]


def test_p1_pin_unknown_inline() -> None:
    card = _p1(pin_noise=empty_pin_result("UNKNOWN", "釘住資料過期"))
    assert card.items[5].endswith(" ｜ 即期釘住資料未知")


def test_p1_standard_unchanged() -> None:
    card = _p1()
    assert card.items[0] == "BE｜Tier 1｜第 1 段｜P1｜買入 30 股"
    assert card.items[4].endswith("(≤15% PASS) ｜ MDD 等級：缺值")
    assert card.items[5] == "現價 $100.00 / 原突破牆 缺值 / 新頂牆 $106"


def test_p2_retest_ambush_lines() -> None:
    card = build_p2_card(_watch(watch_kind="RETEST_AMBUSH", retest=_plan()), NOW)
    assert card.title == "[P2 回踩埋伏預熱] BE"
    assert card.lines == (
        "BE｜Tier 1｜第 1 段｜回踩埋伏預熱（不追高）",
        "回踩建議限價區 $97.50–$100.00（預估 R/R 3.62，門檻 1.20）",
        "預估回踩後距新 CallWall $106 空間 +7.34%",
        "支撐失效線 $97.10（跌破即取消埋伏）",
        "價格實質回踩進入區間且未破失效線、重算 R/R 達標後，"
        "升級 P1「右側回踩舊 CallWall 限價切入」",
    )


def test_p2_retest_missing_plan_refused() -> None:
    with pytest.raises(CardRefused):
        build_p2_card(_watch(watch_kind="RETEST_AMBUSH", retest=None), NOW)


@pytest.mark.parametrize(
    "field", ["floor", "prev_call_wall", "failure_line", "rr", "threshold"]
)
def test_p2_retest_non_finite_key_field_refused(field: str) -> None:
    plan = _plan(**{field: math.nan})
    with pytest.raises(CardRefused):
        build_p2_card(_watch(watch_kind="RETEST_AMBUSH", retest=plan), NOW)


@pytest.mark.parametrize(
    "over",
    [
        {"rr": 1.19, "threshold": 1.2},
        {"floor": 100.5, "prev_call_wall": 100.0},
        {"failure_line": 97.5, "floor": 97.5},
        {"failure_line": 97.6, "floor": 97.5},
    ],
)
def test_p2_retest_invariant_violations_refused(over: dict[str, Any]) -> None:
    with pytest.raises(CardRefused):
        build_p2_card(_watch(watch_kind="RETEST_AMBUSH", retest=_plan(**over)), NOW)


def test_p2_pin_noise_lines() -> None:
    card = build_p2_card(_watch(watch_kind="PIN_NOISE", pin_noise=_pin()), NOW)
    assert card.title == "[P2 即期週選釘住觀察] BE"
    assert card.lines == (
        "BE｜Tier 1｜第 1 段｜即期週選釘住觀察（阻擋追高）",
        "當週即期 CallWall $101（DTE 0｜OI 佔比 62.0%｜GEX 佔比 缺值）",
        "剔除週選後月線真實 CallWall $108（空間 +8.00%｜目標月線 2026-12-18）",
        "週五即期釘住雜訊 → 已列入下週一 OpEx 後重估",
    )


@pytest.mark.parametrize("pin", [None, _pin(status="CLEAN"), _pin(status="UNKNOWN")])
def test_p2_pin_noise_requires_noise_status(pin: PinNoiseResult | None) -> None:
    with pytest.raises(CardRefused):
        build_p2_card(_watch(watch_kind="PIN_NOISE", pin_noise=pin), NOW)


def test_p2_generic_watch_unchanged() -> None:
    card = build_p2_card(_watch(notes=("逼近突破牆",)), NOW)
    assert card.title == "[P2 逼近觀察] BE"
    assert card.lines == ("逼近突破牆",)


def test_no_nan_text_in_any_card() -> None:
    bad_pin = _pin(
        weekly_call_wall=math.nan,
        weekly_dte=None,
        weekly_oi_share=math.inf,
        weekly_gex_share=math.nan,
        ex_weekly_call_wall=math.nan,
        ex_weekly_upside_pct=math.inf,
        monthly_expiry=None,
    )
    cards: list[P1CardPayload | P2CardPayload] = [
        _p1(pin_noise=bad_pin),
        build_p2_card(_watch(watch_kind="PIN_NOISE", pin_noise=bad_pin), NOW),
        build_p2_card(
            _watch(
                watch_kind="RETEST_AMBUSH",
                retest=_plan(current_call_wall=math.nan, upside_pct=math.inf),
            ),
            NOW,
        ),
        build_p2_card(_watch(notes=("現價 nan／上限 inf",)), NOW),
    ]
    for card in cards:
        text = _text(card)
        assert "nan" not in text.lower()
        assert "inf" not in text.lower()
        assert "缺值" in text


@pytest.mark.parametrize(
    "status",
    [
        "WEEKLY_PIN_NOISE",
        "INTRAWEEK_PRESSURE",
        "PROVISIONAL_CAP_WARNING",
        "CONFIRMED_HARD_CAP",
    ],
)
def test_ch1_p1_inline_sto_cap_badge(status: str) -> None:
    card = _p1(sto_cap_status=status, sto_cap_strike=110.0)
    assert status in card.items[5]
    assert "@ $110" in card.items[5]
    assert card.items[5].startswith("現價 $100.00 / 原突破牆 缺值 / 新頂牆 $106")


def test_ch1_p2_sto_provisional_cap_card() -> None:
    card = build_p2_card(
        _watch(
            watch_kind="STO_PROVISIONAL_CAP",
            sto_cap_status="PROVISIONAL_CAP_WARNING",
            sto_cap_strike=112.0,
        ),
        NOW,
    )
    assert card.title == "[P2 盤中 STO 暫時壓制警示] BE"
    text = _text(card)
    assert "Tier 1" in text
    assert "PROVISIONAL_CAP_WARNING" in text
    assert "$112" in text


def test_p1_slow_bull_uses_target_shares_when_sized() -> None:
    over: dict[str, Any] = {
        "entry_kind": "SLOW_BULL_EXEMPT",
        "slow_bull_exempt": True,
        "target_shares": 12,
    }
    funding = FundingInstruction(plan=_boxx_plan(11), buy_shares=12, limit_price=100.0)
    compliance = ComplianceSnapshot(
        is_odd_lot=True,
        active_trades_today=0,
        has_long_stopout_today=False,
        stage0_count=0,
        rs_leader_count=0,
    )

    def card(**extra: Any) -> P1CardPayload:
        return build_p1_card(
            _eval(**over, **extra),
            generated_at=NOW,
            funding=funding,
            compliance=compliance,
            nav=100_000.0,
            is_add_on=False,
        )

    assert "慢牛豁免建倉（30 股）" in card().items[0]
    sized = card(sizing_note="建議股數 12")
    assert "慢牛豁免建倉（12 股）" in sized.items[0]
    assert sized.items[3].endswith("｜ 建議股數 12")
