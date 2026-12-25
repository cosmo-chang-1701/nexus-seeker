"""HY OAS 三段式曝險降速器於 /market、報告、簡報與 Push Engine 卡片之呈現測試。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import discord
import pytest

from cogs.embed_builders._core import _remap_color
from cogs.embed_builders.market_embeds import build_market_macro_overview_embed
from cogs.embed_builders.order_embeds.post_market_intelligence import (
    build_post_market_intelligence_embed,
)
from cogs.embed_builders.order_embeds.pre_market_briefing import (
    build_pre_market_briefing_embed,
)
from cogs.embed_builders.report_embeds import create_portfolio_report_embed
from market_analysis.regime_allocation import EntryFundingPlan, RotationOrder
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
)
from market_analysis.portfolio import PortfolioStatusOrchestrator
from market_analysis.push_engine.card_payload import (
    ComplianceSnapshot,
    FundingInstruction,
    build_cc_sell_card,
    build_p1_card,
)
from market_analysis.push_engine.common import EntryEvaluation, ExitDecision
from market_analysis.report_formatter import format_macro_risk_report

_OBS_DATE = date(2026, 12, 18)
_NOW = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)


def _plan(boxx_shares: int, price: float = 118.5) -> EntryFundingPlan:
    """只賣 BOXX 的籌資方案。"""
    sells = (RotationOrder("BOXX", "SELL", boxx_shares),) if boxx_shares else ()
    return EntryFundingPlan(True, 0.0, sells, boxx_shares * price, None, None, (), ())


def _state(
    tier: HyOasTier = TIER_NORMAL,
    *,
    pending_tier: Optional[HyOasTier] = None,
    consecutive_breach_days: int = 0,
    hysteresis_locked: bool = False,
    recovery_streak_days: int = 0,
    hy_oas: float = 340.0,
    hy_oas_1m: float = 12.0,
    ig_oas: float = 95.0,
    ig_oas_1m: float = 3.0,
    reason: str = "測試判定依據",
) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=pending_tier,
        consecutive_breach_days=consecutive_breach_days,
        hysteresis_locked=hysteresis_locked,
        recovery_streak_days=recovery_streak_days,
        last_fred_date=_OBS_DATE,
        hy_oas=hy_oas,
        hy_oas_1m=hy_oas_1m,
        ig_oas=ig_oas,
        ig_oas_1m=ig_oas_1m,
        hy_ig_spread=hy_oas - ig_oas,
        hy_ig_spread_1m=hy_oas_1m - ig_oas_1m,
        vts_ratio=0.95,
        reason=reason,
    )


def _macro_base(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "spx": 5900.0,
        "vix": 18.0,
        "us10y": 4.25,
        "gamma_flip_line": 5800.0,
        "spy_spot": 590.0,
        "spy_gamma_flip": 580.0,
        "wti": 72.0,
        "rrp": 250.0,
        "rrp_change_30d": 1.0,
        "fed_balance": 7.1,
        "cpi_nfp_calendar": "近期無重大數據",
        "fear_greed": 52.0,
        "uer": 4.1,
        "sahm_rule": 0.1,
        "payout_threshold": 13000.0,
        "short_gamma_critical": False,
        "recession_warning": False,
        "fedwatch_probability": 0.3,
        "fedwatch_details": {},
        "escape_win_status": "均衡",
        "gex_is_fallback": False,
        "gex_is_expired": False,
        "credit_spreads": {
            "hy": {"bps": 340, "change_1m_bps": 12, "obs_date": "2026-12-18"},
            "ig": {"bps": 95, "change_1m_bps": 3, "obs_date": "2026-12-18"},
        },
    }
    base.update(over)
    return base


def _risk_metrics() -> dict[str, Any]:
    return {
        "exposure_pct": 5.0,
        "net_exposure_dollars": 2500.0,
        "total_beta_delta": 5.0,
        "total_gamma": 0.1,
        "gamma_threshold": 1.0,
        "theta_yield": 0.1,
        "total_theta": 15.0,
        "portfolio_heat": 12.0,
        "total_margin_used": 6000.0,
        "total_vega": 8.0,
        "total_vanna": 100.0,
    }


def _risk_field_text(embed: discord.Embed) -> str:
    return str(
        next(f for f in embed.fields if f.name and "聯動風控引擎狀態" in f.name).value
        or ""
    )


def _liquidity_field_text(embed: discord.Embed) -> str:
    return str(
        next(f for f in embed.fields if f.name and "流動性與總經指標" in f.name).value
        or ""
    )


# ---------------------------------------------------------------------------
# /market 面板測試
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "expected_badge", "expected_color"),
    [
        (TIER_NORMAL, "🟢 常態區", discord.Color.green()),
        (TIER_CAUTION, "🟡 警戒降速", discord.Color.gold()),
        (TIER_REDUCE, "🟠 實質減碼", discord.Color.orange()),
        (TIER_SYSTEMIC, "🔴 系統性壓力", discord.Color.red()),
    ],
)
def test_market_embed_renders_all_four_tiers_and_color_escalation(
    tier: HyOasTier, expected_badge: str, expected_color: discord.Color
) -> None:
    st = _state(
        tier,
        hy_oas=560.0 if tier == TIER_SYSTEMIC else 460.0,
        hy_oas_1m=80.0,
        ig_oas=140.0,
        ig_oas_1m=20.0,
    )
    embed = build_market_macro_overview_embed(_macro_base(hy_oas_state=st))
    risk_val = _risk_field_text(embed)
    assert expected_badge in risk_val
    assert "HY OAS" in risk_val
    assert "IG OAS" in risk_val
    assert "HY−IG" in risk_val
    assert "2026-12-18" in risk_val
    assert embed.color == _remap_color(expected_color)
    assert len(risk_val) <= 1024
    assert len(embed) <= 6000


def test_market_embed_pending_and_recovery_countdown_and_flags() -> None:
    pending_st = _state(
        TIER_NORMAL,
        pending_tier=TIER_CAUTION,
        consecutive_breach_days=1,
        hy_oas=425.0,
        hy_oas_1m=62.0,
    )
    pending_text = _risk_field_text(
        build_market_macro_overview_embed(_macro_base(hy_oas_state=pending_st))
    )
    assert "🟢 常態區" in pending_text
    assert "連 1 日達標預警（待次日確認或交叉確認）" in pending_text

    locked_st = _state(
        TIER_REDUCE,
        hysteresis_locked=True,
        recovery_streak_days=3,
        hy_oas=410.0,
        hy_oas_1m=20.0,
    )
    locked_text = _risk_field_text(
        build_market_macro_overview_embed(_macro_base(hy_oas_state=locked_st))
    )
    assert "🟠 實質減碼" in locked_text
    assert "非對稱恢復倒數 3/5 日" in locked_text
    assert "退出 +2x ETF（QLD／SSO）" in locked_text
    assert "維持 BOXX ≥ 20%" in locked_text

    sys_text = _risk_field_text(
        build_market_macro_overview_embed(
            _macro_base(hy_oas_state=_state(TIER_SYSTEMIC, hy_oas=580.0))
        )
    )
    assert "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）" in sys_text


def test_market_embed_accepts_dict_state_and_fallback_preserves_liquidity_panel() -> (
    None
):
    dict_state = {
        "effective_tier": "CAUTION",
        "raw_tier": "CAUTION",
        "pending_tier": None,
        "consecutive_breach_days": 0,
        "hysteresis_locked": False,
        "recovery_streak_days": 0,
        "last_fred_date": "2026-12-18",
        "hy_oas": 430.0,
        "hy_oas_1m": 65.0,
        "ig_oas": 115.0,
        "ig_oas_1m": 10.0,
        "hy_ig_spread": 315.0,
    }
    emb_dict = build_market_macro_overview_embed(_macro_base(hy_oas_state=dict_state))
    risk_dict = _risk_field_text(emb_dict)
    assert "🟡 警戒降速" in risk_dict
    assert "退出 +2x ETF（QLD／SSO）" in risk_dict
    assert "2026-12-18" in risk_dict

    # 缺席 hy_oas_state 時從 credit_spreads 純呈現回退，且不破壞流動性欄位鄰接順序
    emb_fallback = build_market_macro_overview_embed(
        _macro_base(
            credit_spreads={
                "hy": {"bps": 465, "change_1m_bps": 80, "obs_date": "2026-12-18"},
                "ig": {"bps": 120, "change_1m_bps": 18, "obs_date": "2026-12-18"},
            }
        )
    )
    assert "🟠 實質減碼" in _risk_field_text(emb_fallback)
    liq_lines = _liquidity_field_text(emb_fallback).splitlines()
    idx_diff = next(i for i, ln in enumerate(liq_lines) if "HY−IG 利差差值" in ln)
    assert "IG OAS" in liq_lines[idx_diff - 1]
    assert "CP−T-Bill" in liq_lines[idx_diff + 1]

    # 無 credit_spreads 與無 hy_oas_state 時顯示資料不足（不得顯示綠燈）且守住樹狀尾節點
    emb_empty = build_market_macro_overview_embed(_macro_base(credit_spreads=None))
    empty_risk = _risk_field_text(emb_empty)
    assert "資料不足" in empty_risk
    assert "🟢 常態區" not in empty_risk
    assert "└─ 安全提領紅線" in empty_risk


def test_market_embed_worst_case_risk_field_length() -> None:
    st = _state(
        TIER_SYSTEMIC,
        pending_tier=TIER_SYSTEMIC,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=4,
        hy_oas=1999.9,
        hy_oas_1m=999.9,
        ig_oas=999.9,
        ig_oas_1m=500.0,
    )
    embed = build_market_macro_overview_embed(
        _macro_base(
            vix=15.4,
            us10y=5.23,
            wti=91.0,
            short_gamma_critical=True,
            recession_warning=True,
            recession_state="WARNING",
            recession_triggers=["薩姆規則 0.62 ≥ 0.50", "US10Y 5.23% > 4.5%"],
            hy_oas_state=st,
        )
    )
    assert len(_risk_field_text(embed)) <= 1024
    assert len(embed) <= 6000


# ---------------------------------------------------------------------------
# unified_terminal/utils.py 接線測試
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_utils_get_macro_overview_data_populates_and_degrades_hy_oas() -> None:
    from contextlib import ExitStack
    from cogs.unified_terminal.utils import get_macro_overview_data

    expected_state = _state(TIER_CAUTION, hy_oas=430.0)
    spreads = {
        "hy": {"bps": 430, "change_1m_bps": 65, "obs_date": "2026-12-18"},
        "ig": {"bps": 115, "change_1m_bps": 10, "obs_date": "2026-12-18"},
    }

    def _base_patches() -> list[Any]:
        kv: dict[str, Any] = {"macro_vts_ratio": 0.95}
        return [
            patch("cogs.unified_terminal.utils.is_memory_safe", return_value=True),
            patch("cogs.unified_terminal.utils._macro_overview_cache", {}),
            patch(
                "cogs.unified_terminal.utils.get_credit_spreads",
                new_callable=AsyncMock,
                return_value=spreads,
            ),
            patch("database.get_kv_cache", side_effect=kv.get),
            patch("database.save_kv_cache", new_callable=AsyncMock),
            patch(
                "database.cache.get_kv_cache_many",
                side_effect=lambda keys: {
                    k: (kv.get(k), 60.0) for k in keys if k in kv
                },
            ),
            patch(
                "services.market_data_service.get_quote",
                new_callable=AsyncMock,
                side_effect=Exception("offline"),
            ),
            patch("database.calendar_cache.get_macro_events_between", return_value=[]),
            patch(
                "services.calendar_service.calendar_service.prefetch_monthly_macro_cache",
                new_callable=AsyncMock,
            ),
            patch(
                "services.calendar_service.calendar_service.get_latest_fedwatch_info",
                return_value=(None, True, {}, False),
            ),
            patch(
                "market_analysis.index_microstructure.fetch_core_macro_metrics",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "market_analysis.index_microstructure.fetch_gex_metrics",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
                new_callable=AsyncMock,
                side_effect=Exception("offline"),
            ),
        ]

    with ExitStack() as stack:
        for p in _base_patches():
            stack.enter_context(p)
        mock_refresh = stack.enter_context(
            patch(
                "cogs.unified_terminal.utils.refresh_and_evaluate_hy_oas",
                new_callable=AsyncMock,
                return_value=expected_state,
            )
        )
        data = await get_macro_overview_data(99999)
    assert data["hy_oas_state"] == expected_state
    mock_refresh.assert_awaited_once()

    with ExitStack() as stack:
        for p in _base_patches():
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "cogs.unified_terminal.utils.refresh_and_evaluate_hy_oas",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db failure"),
            )
        )
        degraded = await get_macro_overview_data(99998)
    assert degraded["hy_oas_state"] is None


# ---------------------------------------------------------------------------
# report_formatter.py & portfolio.py 測試
# ---------------------------------------------------------------------------


def test_format_macro_risk_report_prepends_hy_oas_status_and_preserves_backward_compat() -> (
    None
):
    metrics = _risk_metrics()
    baseline = format_macro_risk_report(metrics, 500.0)
    assert baseline[0] == "🌐 **【宏觀風險與資金水位報告】**"
    assert "HY OAS" not in "".join(baseline)

    st = _state(
        TIER_REDUCE,
        pending_tier=TIER_SYSTEMIC,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=2,
        hy_oas=470.0,
        hy_oas_1m=85.0,
        ig_oas=125.0,
        ig_oas_1m=16.0,
    )
    lines = format_macro_risk_report(metrics, 500.0, hy_oas_state=st)
    assert lines[0] == "🌐 **【宏觀風險與資金水位報告】**"
    assert "🟠 實質減碼" in lines[2]
    assert "連 1 日達標預警（待次日確認或交叉確認）" in lines[2]
    assert "非對稱恢復倒數 2/5 日" in lines[2]
    assert "HY OAS 470 bps" in lines[2]
    assert "IG OAS 125 bps" in lines[2]
    assert "HY−IG 345 bps" in lines[2]
    assert "2026-12-18" in lines[2]
    assert "維持 BOXX ≥ 20%" in lines[3]

    # 送入 build_post_market_intelligence_embed 時不得出現「宏觀指標」假標題
    embeds = build_post_market_intelligence_embed(report_lines=lines)
    macro_field = next(
        str(f.value)
        for f in embeds[0].fields
        if f.name and "宏觀風險與資金水位報告" in f.name
    )
    assert "宏觀指標" not in macro_field
    assert "HY OAS 曝險降速" in macro_field


@pytest.mark.asyncio
async def test_portfolio_append_final_reports_loads_hy_oas_state() -> None:
    st = _state(TIER_CAUTION, hy_oas=425.0)
    orch = PortfolioStatusOrchestrator(100_000.0)
    orch.spy_price = 500.0

    with (
        patch(
            "market_analysis.portfolio.get_hy_oas_state",
            new_callable=AsyncMock,
            return_value=st,
        ),
        patch(
            "market_analysis.portfolio.analyze_sector_correlation_core",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        await orch._append_final_reports({"SPY": []})

    joined = "".join(orch.report_lines)
    assert "🟡 警戒降速" in joined
    assert "HY OAS 425 bps" in joined

    # get_hy_oas_state 例外時仍安全產出報告
    orch_err = PortfolioStatusOrchestrator(100_000.0)
    orch_err.spy_price = 500.0
    with (
        patch(
            "market_analysis.portfolio.get_hy_oas_state",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
        patch(
            "market_analysis.portfolio.analyze_sector_correlation_core",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        await orch_err._append_final_reports({"SPY": []})
    assert "淨 SPY Delta 曝險" in "".join(orch_err.report_lines)


# ---------------------------------------------------------------------------
# 盤前 / 盤後 / 舊版結算報告 Embed 測試
# ---------------------------------------------------------------------------


def test_pre_market_briefing_embed_renders_hy_oas_top_field() -> None:
    macro = {"vix": 16.5, "vix_change": -0.2, "dxy": 102.0, "tnx": 4.2}
    st = _state(
        TIER_SYSTEMIC,
        pending_tier=None,
        hysteresis_locked=True,
        recovery_streak_days=1,
        hy_oas=565.0,
        hy_oas_1m=130.0,
        ig_oas=155.0,
        ig_oas_1m=25.0,
    )
    embed = build_pre_market_briefing_embed(macro, hy_oas_state=st)
    assert embed.fields[0].name == "🧭 HY OAS 曝險降速狀態"
    top_val = str(embed.fields[0].value or "")
    assert "🔴 系統性壓力" in top_val
    assert "非對稱恢復倒數 1/5 日" in top_val
    assert "HY OAS 565 bps" in top_val
    assert "IG OAS 155 bps" in top_val
    assert "HY−IG 410 bps" in top_val
    assert "2026-12-18" in top_val
    assert "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）" in top_val
    assert len(top_val) <= 1024


def test_post_market_intelligence_and_portfolio_report_embeds_render_hy_oas() -> None:
    st = _state(
        TIER_CAUTION,
        pending_tier=TIER_REDUCE,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=4,
        hy_oas=452.0,
        hy_oas_1m=68.0,
        ig_oas=112.0,
        ig_oas_1m=12.0,
    )
    post_embeds = build_post_market_intelligence_embed([], hy_oas_state=st)
    desc = str(post_embeds[0].description or "")
    first_line = desc.splitlines()[0]
    assert "🟡 警戒降速" in first_line
    assert "連 1 日達標預警（待次日確認或交叉確認）" in first_line
    assert "非對稱恢復倒數 4/5 日" in first_line
    assert "HY OAS 452 bps" in first_line
    assert "IG OAS 112 bps" in first_line
    assert "HY−IG 340 bps" in first_line
    assert "2026-12-18" in first_line
    assert "退出 +2x ETF（QLD／SSO）" in desc
    assert post_embeds[0].fields[0].name == "🧭 HY OAS 曝險降速狀態"
    assert len(str(post_embeds[0].fields[0].value)) <= 1024

    report_embed = create_portfolio_report_embed([], hy_oas_state=st)
    rep_desc = str(report_embed.description or "")
    rep_first = rep_desc.splitlines()[0]
    assert "🟡 警戒降速" in rep_first
    assert "非對稱恢復倒數 4/5 日" in rep_first
    assert "HY OAS 452 bps" in rep_first
    assert "2026-12-18" in rep_first
    assert "退出 +2x ETF（QLD／SSO）" in rep_desc


def test_portfolio_report_embed_with_lines_prepends_hy_oas_description() -> None:
    st = _state(
        TIER_CAUTION,
        hysteresis_locked=True,
        recovery_streak_days=4,
        hy_oas=452.0,
        hy_oas_1m=40.0,
    )
    report_embed = create_portfolio_report_embed(
        ["📊 宏觀風險摘要：測試行"], hy_oas_state=st
    )
    rep_desc = str(report_embed.description or "")
    rep_first = rep_desc.splitlines()[0]
    assert "🟡 警戒降速" in rep_first
    assert "非對稱恢復倒數 4/5 日" in rep_first
    assert "HY OAS 452 bps" in rep_first
    assert "2026-12-18" in rep_first
    assert "由 Nexus Seeker 風險引擎生成之每日持倉結算與風險控管摘要。" in rep_desc
    assert rep_desc.index("HY OAS 452 bps") < rep_desc.index("由 Nexus Seeker")
    assert any(
        "宏觀風險摘要：測試行" in str(f.value or "") for f in report_embed.fields
    )


# ---------------------------------------------------------------------------
# Push Engine card_payload.py 合規列測試
# ---------------------------------------------------------------------------


def test_push_engine_compliance_line_renders_hy_oas_state() -> None:
    st = _state(
        TIER_REDUCE,
        pending_tier=TIER_SYSTEMIC,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=2,
        hy_oas=480.0,
        hy_oas_1m=90.0,
        ig_oas=130.0,
        ig_oas_1m=18.0,
    )
    comp = ComplianceSnapshot(
        is_odd_lot=True,
        active_trades_today=1,
        has_long_stopout_today=False,
        stage0_count=0,
        rs_leader_count=0,
        hy_oas_state=st,
    )
    ev = EntryEvaluation(
        channel="RS_LEADER",
        symbol="BE",
        status="ENTRY",
        priority="P1",
        stage=1,
        target_shares=20,
        target_capital_pct=5.0,
        entry_price=200.0,
        stop_price=190.0,
        risk_per_share=10.0,
        reward_per_share=25.0,
        rr=2.5,
        max_loss_pct_nav=0.2,
        max_pain_premium_pct=10.0,
        breakout_wall=198.0,
        new_call_wall=225.0,
        reasons=(),
        notes=("測試",),
        risk_basis="2.0×ATR",
    )
    funding = FundingInstruction(plan=_plan(34), buy_shares=20, limit_price=200.0)
    p1 = build_p1_card(
        ev,
        generated_at=_NOW,
        funding=funding,
        compliance=comp,
        nav=100_000.0,
        is_add_on=False,
    )
    compliance_item = p1.items[4]
    assert "HY OAS 🟠 實質減碼" in compliance_item
    assert "連 1 日達標預警" in compliance_item
    assert "恢復倒數 2/5 日" in compliance_item
    assert "HY OAS 480 bps" in compliance_item
    assert "IG OAS 130 bps" in compliance_item
    assert "HY−IG 350 bps" in compliance_item
    assert "2026-12-18" in compliance_item
    assert len(compliance_item) <= 1000

    cc_decision = ExitDecision(
        symbol="SPY",
        action="CC_SELL",
        priority="P1",
        should_act=True,
        reasons=("測試",),
        notes=(),
    )
    cc = build_cc_sell_card(
        cc_decision,
        generated_at=_NOW,
        compliance=ComplianceSnapshot(
            is_odd_lot=False,
            active_trades_today=0,
            has_long_stopout_today=False,
            stage0_count=0,
            rs_leader_count=0,
            hy_oas_state=_state(TIER_SYSTEMIC, hy_oas=575.0),
        ),
        spot=590.0,
        call_wall=605.0,
    )
    assert "HY OAS 🔴 系統性壓力" in cc.items[4]


def test_hy_oas_metrics_line_uses_leaf_glyph() -> None:
    text = _risk_field_text(
        build_market_macro_overview_embed(_macro_base(hy_oas_state=_state()))
    )
    line = next(ln for ln in text.splitlines() if "HY−IG" in ln)
    assert line.startswith(" │  └─ HY OAS ")
