"""使用者面向的建議文案僅限單腿（現股／單腿期權／觀望），不得推薦多腿結構。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders._embed_helpers import _add_strategy_upgrade_fields
from cogs.embed_builders.alert_embeds.sentiment_feeds import (
    create_media_sentiment_embed,
)
from cogs.embed_builders.portfolio_embeds import (
    _ENTRY_RULES_DETAIL_LEFT,
    _ENTRY_RULES_DETAIL_SHORT,
)
from cogs.embed_builders.rollover_embeds import create_short_entry_embed
from market_analysis.insight_generator import compute_realtime_insights
from market_analysis.intraday_pipeline.events import _build_watchlist_event_summary
from market_analysis.intraday_pipeline.skew_commentary import (
    _SKEW_PCR_DIVERGENCE_WARNING,
)
from market_analysis.option_guidance import (
    build_watchlist_option_plan,
    derive_watchlist_option_guidance,
)
from models.execution import ExecutionDecision, MarketCondition
from models.schemas import WatchlistTacticalPlan
from services.event_monitor import _build_event_nro_instruction
from services.execution_router import ExecutionRouter
from services.llm_service import generate_analyst_report
from tests.unit.test_watchlist_monitoring import _sample_metrics

_MULTI_LEG_TERMS = ("Spread", "價差", "Collar", "領口", "定義風險", "跨式", "勒式")


def _assert_single_leg(text: str) -> None:
    for term in _MULTI_LEG_TERMS:
        assert term not in text


def _tactical() -> WatchlistTacticalPlan:
    return WatchlistTacticalPlan(
        scenario="premium-harvest",
        sddm_route="SHIELD (全面防禦中)",
        dynamic_grid_step=4.65,
        action_guideline="test",
        alert_level="yellow",
    )


def test_guidance_low_ivr_recommends_single_leg_call_only() -> None:
    text = derive_watchlist_option_guidance(
        _sample_metrics(iv_rank=10.0, iv_percentile=10.0), _tactical()
    )
    assert "單腿買入看漲期權 (Long Call)" in text
    _assert_single_leg(text)


@pytest.mark.parametrize("has_position", [True, False])
def test_guidance_high_ivr_never_suggests_multi_leg(has_position: bool) -> None:
    text = derive_watchlist_option_guidance(
        _sample_metrics(iv_rank=85.0, iv_percentile=85.0),
        _tactical(),
        has_position=has_position,
    )
    _assert_single_leg(text)
    if has_position:
        assert "Covered Call" in text
    else:
        # 未持股時不以裸賣等更激進的單腿取代原價差建議
        assert "建議觀望" in text
        assert "CSP" not in text
        assert "Cash-Secured Put" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "iv_rank,iv_percentile", [(85.0, 50.0), (50.0, 85.0), (95.0, 95.0)]
)
async def test_high_ivr_unheld_plan_is_zero_contract_wait(
    iv_rank: float, iv_percentile: float
) -> None:
    with patch(
        "market_analysis.strategy.find_best_contract", new_callable=AsyncMock
    ) as mock_find:
        plan = await build_watchlist_option_plan(
            _sample_metrics(iv_rank=iv_rank, iv_percentile=iv_percentile),
            _tactical(),
            capital=100000.0,
            risk_limit=15.0,
            has_position=False,
        )
    assert plan is not None
    assert plan.strategy_name.startswith("WAIT")
    assert plan.suggested_contracts == 0
    assert plan.max_risk_amount == 0.0
    assert plan.legs == []
    assert "觀望" in plan.rationale
    assert plan.stock_action is not None and "觀望" in plan.stock_action
    _assert_single_leg(plan.rationale)
    mock_find.assert_not_awaited()


@pytest.mark.asyncio
async def test_high_ivr_held_plan_keeps_covered_call() -> None:
    with patch(
        "market_analysis.strategy.find_best_contract", new_callable=AsyncMock
    ) as mock_find:
        mock_find.return_value = {"strike": 140.0, "expiry": "2026-06-26", "mid": 4.15}
        plan = await build_watchlist_option_plan(
            _sample_metrics(iv_rank=85.0),
            _tactical(),
            capital=100000.0,
            risk_limit=15.0,
            has_position=True,
        )
    assert plan is not None
    assert "Covered Call" in plan.strategy_name
    assert len(plan.legs) == 1


@pytest.mark.parametrize(
    "risk_mode,earnings_tte,macro_tte",
    [("event-lock", 36.0, None), ("macro-guard", None, 12.0)],
)
def test_event_summary_is_single_leg(
    risk_mode: str, earnings_tte: float | None, macro_tte: float | None
) -> None:
    text = _build_watchlist_event_summary(
        "NVDA",
        "2026-05-24",
        earnings_tte,
        "CPI" if macro_tte is not None else None,
        macro_tte,
        risk_mode,  # type: ignore[arg-type]
    )
    assert "觀望" in text
    _assert_single_leg(text)


@pytest.mark.parametrize("event_type", ["ECONOMIC", "EARNINGS"])
@pytest.mark.parametrize("tte_hours", [4.0, 12.0, 48.0])
@pytest.mark.parametrize("theta_state", ["賣方偏重", "中性"])
@pytest.mark.parametrize("gamma_state", ["短 Gamma", "中性"])
@pytest.mark.parametrize("tier", ["high", "low"])
def test_event_instruction_is_single_leg(
    event_type: str,
    tte_hours: float,
    theta_state: str,
    gamma_state: str,
    tier: str,
) -> None:
    event = SimpleNamespace(
        type=event_type, event="CPI", symbol="NVDA", tte_hours=tte_hours
    )
    text = _build_event_nro_instruction(
        event,
        {
            "tier": tier,
            "theta_state": theta_state,
            "gamma_state": gamma_state,
            "vanna_state": "Vanna 敏感低",
        },
    )
    _assert_single_leg(text)


def test_router_overextended_reason_never_suggests_naked_or_spread() -> None:
    decision = ExecutionRouter().evaluate_market(
        MarketCondition(
            vix=15.0,
            skew_percent=0.02,
            asset_price=115.0,
            ma20=100.0,
            atr_14=2.0,
            rsi_14=70.0,
            uoa_detected=False,
            relative_strength=1.5,
        )
    )
    assert isinstance(decision, ExecutionDecision)
    assert decision.decision_type == "SPEAR"
    assert "僅限已持股者考慮價外 Covered Call" in decision.trigger_reason
    assert "未持股者觀望" in decision.trigger_reason
    _assert_single_leg(decision.trigger_reason)


def test_insight_call_dominant_below_pain_has_no_spread() -> None:
    text = compute_realtime_insights(
        {
            "symbol": "TEST",
            "spot": 88.0,
            "max_pain": 100.0,
            "iv_rank": 40.0,
            "gex_status": "POSITIVE",
            "uoa_calls_vol": 900.0,
            "uoa_puts_vol": 100.0,
        }
    )
    assert "Bull Put" not in text
    assert "Spread" not in text


def test_media_resonance_guide_is_single_leg() -> None:
    embed = create_media_sentiment_embed(
        "NVDA", polymarket_summary="🟢 看多", skew_percentile=50.0
    )
    text = "\n".join(str(field.value) for field in embed.fields)
    assert "做多期權僅考慮平值單腿 Call" in text
    assert "牛市價差" not in text


@pytest.mark.asyncio
async def test_analyst_prompt_forbids_multi_leg_recommendations() -> None:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.parsed.report_content = "ok"
    with patch(
        "services.llm_service.llm_parse",
        new_callable=AsyncMock,
        return_value=response,
    ) as mock_parse:
        await generate_analyst_report("test_report", {})

    prompt = mock_parse.call_args.kwargs["messages"][0]["content"]
    assert "MANDATORY SINGLE-LEG RULE" in prompt
    assert "Never recommend a naked short call" in prompt
    assert "跨式、勒式或中性對沖" not in prompt
    assert "defined-risk spreads" not in prompt


def test_entry_rule_details_have_no_multi_leg_advice() -> None:
    for lines in (_ENTRY_RULES_DETAIL_LEFT, _ENTRY_RULES_DETAIL_SHORT):
        _assert_single_leg("\n".join(lines))


def test_strategy_upgrade_adds_no_field() -> None:
    embed = MagicMock()
    _add_strategy_upgrade_fields(embed, {"suggested_hedge_strike": 150.0}, "BTO_CALL")
    embed.add_field.assert_not_called()


def test_skew_divergence_warning_is_single_leg() -> None:
    _assert_single_leg(_SKEW_PCR_DIVERGENCE_WARNING)
    assert "觀望" in _SKEW_PCR_DIVERGENCE_WARNING


@pytest.mark.parametrize(
    "directive,stand_aside",
    [
        ("期權觀望 (IVR 過高，不買 Long Put；嚴禁裸賣 Call)", True),
        ("期權觀望 (IVR 資料不足，不買 Long Put；嚴禁裸賣 Call)", True),
        ("Long Put (輕度 OTM)", False),
        (None, False),
    ],
)
def test_short_entry_sizing_follows_directive(
    directive: str | None, stand_aside: bool
) -> None:
    embed = create_short_entry_embed("AAA", "r", {"sub_mode": "x"}, directive)
    sizing = next(str(f.value) for f in embed.fields if "倉位" in str(f.name))
    assert ("期權觀望，僅以現股表達" in sizing) is stand_aside
    assert ("權利金總額" in sizing) is not stand_aside
