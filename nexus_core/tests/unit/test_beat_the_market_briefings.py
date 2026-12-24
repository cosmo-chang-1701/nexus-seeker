"""Beat-the-Market 雙模態分級、獨立開關、核心輪動與投組 Beta 簡報整合測試。"""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.analyst_agent import AnalystAgent
from cogs.embed_builders.order_embeds.post_market_intelligence import (
    build_post_market_intelligence_embed,
)
from cogs.embed_builders.order_embeds.pre_market_briefing import (
    build_pre_market_briefing_embed,
)
from market_analysis.hy_oas_throttle import TIER_REDUCE, HyOasState
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from models.quant import MacroRiskMetrics
from services.account_snapshot import AccountSnapshot
from services.escape_valve_service import EscapeValveBlock

_MACRO_BASE: dict[str, Any] = {
    "vix": 16.5,
    "vix_change": -0.3,
    "dxy": 102.0,
    "tnx": 4.25,
    "tnx_change_bps": -1.5,
    "us2y": 4.05,
    "us2y_date": "2026-12-18",
    "curve_spread": 0.20,
    "curve_date": "2026-12-18",
}


def _make_agent() -> AnalystAgent:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        return AnalystAgent(bot)


def _snapshot(
    *,
    boxx_shares: float | None = 200.0,
    boxx_price: float | None = 110.0,
    cash: float | None = 15_000.0,
    core_index_equity: float | None = 0.0,
    red_line: float = 13_000.0,
) -> AccountSnapshot:
    return AccountSnapshot(
        nav=100_000.0,
        boxx_shares=boxx_shares,
        boxx_price=boxx_price,
        held_qty={},
        red_line=red_line,
        unknown_reasons=(),
        non_boxx_equity=0.0,
        cash=cash,
        core_index_equity=core_index_equity,
    )


def _selector(
    *,
    entry: str = "CONSERVATIVE",
    guard: str = "CONSERVATIVE",
    last_regime: str | None = "A",
) -> ProfileSelectorState:
    return ProfileSelectorState(
        entry_profile=entry,  # type: ignore[arg-type]
        guard_profile=guard,  # type: ignore[arg-type]
        upgrade_streak=3 if entry == "AGGRESSIVE" else 0,
        last_observed_trade_date=date(2026, 12, 18),
        reason_code="ACTIVE",
        last_regime=last_regime,
    )


# ── Embed backward compatibility & safe rendering ────────────────────────


def test_pre_market_embed_omitting_regime_status_fields_backward_compatible() -> None:
    embed_default = build_pre_market_briefing_embed(_MACRO_BASE)
    embed_none = build_pre_market_briefing_embed(_MACRO_BASE, regime_status_fields=None)
    assert [f.name for f in embed_default.fields] == [f.name for f in embed_none.fields]


def test_post_market_embed_omitting_regime_status_fields_backward_compatible() -> None:
    embeds_default = build_post_market_intelligence_embed([])
    embeds_none = build_post_market_intelligence_embed([], regime_status_fields=None)
    assert [f.name for f in embeds_default[0].fields] == [
        f.name for f in embeds_none[0].fields
    ]


@pytest.mark.parametrize(
    ("mode_text", "switches_text"),
    [
        ("保守模式 10.0%", "積極權益：已解鎖／CC 開倉：封鎖"),
        ("積極模式 16.0%", "積極權益：已解鎖／CC 開倉：已解鎖"),
    ],
)
def test_embeds_render_regime_status_fields_and_truncate_safely(
    mode_text: str, switches_text: str
) -> None:
    long_note = "BOXX <-> SPY/QQQ 保留安全提領紅線 $13,000；" + ("細項說明" * 300)
    field_val = f"{mode_text}\n{switches_text}\n{long_note}"
    fields = [("🧭 雙模態體制與核心輪動", field_val, False)]

    pre = build_pre_market_briefing_embed(
        _MACRO_BASE,
        mdd_fields=[("🛡️ 30D 滾動回撤守門", "30D 回撤：-1.0%", False)],
        regime_status_fields=fields,
    )
    pre_field = next(f for f in pre.fields if f.name == "🧭 雙模態體制與核心輪動")
    assert mode_text in str(pre_field.value)
    assert switches_text in str(pre_field.value)
    assert "$13,000" in str(pre_field.value)
    assert len(str(pre_field.value)) <= 1024

    post_embeds = build_post_market_intelligence_embed([], regime_status_fields=fields)
    post_fields = [f for emb in post_embeds for f in emb.fields]
    post_field = next(f for f in post_fields if f.name == "🧭 雙模態體制與核心輪動")
    assert mode_text in str(post_field.value)
    assert switches_text in str(post_field.value)
    assert "$13,000" in str(post_field.value)
    assert len(str(post_field.value)) <= 1024


# ── _build_regime_status_field behaviour ─────────────────────────────────


@pytest.mark.asyncio
async def test_build_regime_status_field_scenario_a_and_conservative_tier() -> None:
    """情境 (a)：SPX 緩衝 +1.20%（積極權益已解鎖），但 CC 開倉受衰退封鎖；保守模式 10.0%。"""
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime="A",
        vix=18.0,
        vts_ratio=0.92,
        spy_spot=607.2,
        gamma_flip=600.0,
        computed_at=1_000.0,
    )
    sel = _selector(entry="CONSERVATIVE", guard="CONSERVATIVE", last_regime="A")

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            new=AsyncMock(return_value=(PROFILE_MODE_LOCKED, sel, True)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=_snapshot()),
        ),
    ):
        field = await agent._build_regime_status_field(101)

    assert field is not None
    name, value, inline = field
    assert inline is False
    assert "體制" in name
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "[保守模式 10.0%]" in value
    assert "積極權益：已解鎖／CC 開倉：封鎖" in value
    assert "BOXX <-> SPY/QQQ" in value
    assert "$13,000" in value
    # BOXX 22,000 + cash 15,000 - red_line 13,000 = $24,000 可泊入核心
    assert "$24,000" in value


@pytest.mark.asyncio
async def test_build_regime_status_field_aggressive_mode_and_b_to_a_rotation() -> None:
    """積極模式 16.0% + 體制 B → A 核心輪動（BOXX → SPY/QQQ）並守住 $13,000 紅線。"""
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.88,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=1_000.0,
    )
    sel = _selector(entry="AGGRESSIVE", guard="AGGRESSIVE", last_regime="B")

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            new=AsyncMock(return_value=(PROFILE_MODE_AUTO, sel, True)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=_snapshot(red_line=18_000.0)),
        ),
    ):
        field = await agent._build_regime_status_field(102)

    assert field is not None
    _, value, _ = field
    assert "積極模式 MDD ≤ 16.0%" in value
    assert "[積極模式 16.0%]" in value
    assert "積極權益：已解鎖／CC 開倉：已解鎖" in value
    assert _PENDING_LINE in value
    assert "體制 B → A 確認" not in value
    assert "$13,000" in value
    assert "$18,000" in value


@pytest.mark.asyncio
async def test_build_regime_status_field_a_to_b_withdrawal_rotation() -> None:
    """收盤時體制 A、簡報時體制 B（含守門遲滯提示）：不顯示撤回 BOXX 的方向與金額。"""
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime="B",
        vix=20.0,
        vts_ratio=0.95,
        spy_spot=596.0,
        gamma_flip=600.0,
        computed_at=1_000.0,
    )
    sel = _selector(entry="CONSERVATIVE", guard="AGGRESSIVE", last_regime="A")

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            new=AsyncMock(return_value=(PROFILE_MODE_AUTO, sel, True)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=_snapshot(core_index_equity=12_500.0)),
        ),
    ):
        field = await agent._build_regime_status_field(103)

    assert field is not None
    _, value, _ = field
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "守門遲滯維持 16.0%" in value
    assert "積極權益：未解鎖／CC 開倉：封鎖" in value
    assert _PENDING_LINE in value.split("\n")
    assert "撤回 BOXX" not in value
    assert "$12,500" not in value
    assert "$13,000" in value


@pytest.mark.asyncio
async def test_build_regime_status_field_graceful_degradation_when_inputs_missing() -> (
    None
):
    """市場輸入或帳戶快照缺失／例外時不得拋出例外，須優雅降級並保留 $13,000 紅線。"""
    agent = _make_agent()

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(side_effect=RuntimeError("network down")),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(side_effect=RuntimeError("macro down")),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(side_effect=RuntimeError("snap down")),
        ),
    ):
        field = await agent._build_regime_status_field(104)

    assert field is not None
    _, value, _ = field
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "積極權益：未評估／CC 開倉：未評估" in value
    assert "BOXX <-> SPY/QQQ" in value
    assert "市場或帳戶快照缺失" in value
    assert "$13,000" in value


# ── Pre-market & post-market dispatch integration ────────────────────────


@pytest.mark.asyncio
async def test_pre_market_dispatch_passes_regime_status_fields() -> None:
    agent = _make_agent()
    agent._fetch_macro_data = AsyncMock(return_value=_MACRO_BASE)  # type: ignore[method-assign]
    agent.run_fomc_escape_window_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    mdd_field = ("🛡️ 30D 滾動回撤守門", "正常", False)
    status_field = ("🧭 雙模態體制與核心輪動", "保守模式 10.0%", False)
    agent._build_regime_status_field = AsyncMock(return_value=status_field)  # type: ignore[method-assign]

    with (
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            new_callable=AsyncMock,
        ),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch(
            "services.trading_service.TradingService.get_pre_market_alerts_data",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch("database.get_latest_watch_candidates", return_value=[]),
        patch(
            "cogs.analyst_agent.get_last_completed_trading_date",
            return_value="2026-12-18",
        ),
        patch("database.get_all_user_ids", return_value=[77]),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new_callable=AsyncMock,
            return_value=mdd_field,
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed") as mock_build,
        patch("cogs.analyst_agent.notify", new_callable=AsyncMock),
    ):
        await agent.dispatch_pre_market_briefing()

    assert mock_build.call_args.kwargs["regime_status_fields"] == [status_field]


@pytest.mark.asyncio
async def test_post_market_dispatch_passes_regime_status_and_portfolio_beta() -> None:
    agent = _make_agent()
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "vix": 16.0,
            "vix_tier_name": "Normal",
            "spy_price": 600.0,
            "sectors": [],
            "poly_events": [],
            "spy_max_pain": {},
        }
    )
    status_field = ("🧭 雙模態體制與核心輪動", "積極模式 16.0%", False)
    agent._build_regime_status_field = AsyncMock(return_value=status_field)  # type: ignore[method-assign]

    metrics = MacroRiskMetrics(
        net_exposure_dollars=5000.0,
        exposure_pct=5.0,
        total_beta_delta=8.3,
        gamma_threshold=1.0,
        theta_yield=0.2,
        portfolio_heat=10.0,
        portfolio_heat_limit=30.0,
        total_gamma=0.2,
        total_theta=12.0,
        total_margin_used=8000.0,
        portfolio_beta=1.12,
    )
    user_reports = {
        77: {
            "report_lines": [],
            "hedge_analysis": {},
            "risk_metrics": metrics.model_dump(),
            "positions": [],
            "report_failed": False,
        }
    }
    ctx = SimpleNamespace(enable_analyst_agent=True)

    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            new_callable=AsyncMock,
            return_value=user_reports,
        ),
        patch("database.get_all_user_ids", return_value=[77]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=ctx),
        patch("cogs.analyst_agent.is_memory_safe", return_value=True),
        patch(
            "cogs.analyst_agent.generate_analyst_report",
            new_callable=AsyncMock,
            return_value="ok",
        ) as mock_gen,
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            new_callable=AsyncMock,
            return_value=(None, False),
        ),
        patch(
            "services.downside_risk_service.get_downside_snapshots",
            new_callable=AsyncMock,
            return_value=([], []),
        ),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new_callable=AsyncMock,
            return_value=("🛡️ 30D 滾動回撤守門", "正常", False),
        ),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed",
            return_value=[],
        ) as mock_build,
        patch("cogs.analyst_agent.notify_many", new_callable=AsyncMock),
    ):
        await agent.dispatch_post_market_intelligence()

    raw_data = mock_gen.call_args.args[1]
    agg = raw_data["aggregate_risk_metrics"]
    assert agg["portfolio_beta"] == 1.12
    assert agg["portfolio_beta_target_band"] == "1.05x-1.15x"
    assert mock_build.call_args.kwargs["regime_status_fields"] == [status_field]


# ── 逃生閥改寫輪動行 ─────────────────────────────────────────────────────

_PENDING_LINE = "核心輪動：新配置規則上線前暫不建議"
_VALVE_LINE = "逃生閥啟動：暫停轉泊核心指數，維持 BOXX"


async def _field_value(
    *,
    regime: str,
    spy_spot: float,
    last_regime: str,
    valve: str,
    core_index_equity: float = 0.0,
    hy_state: HyOasState | None = None,
) -> str:
    """valve：`on`／`off`／`read_failed`（讓真正的查詢函式讀取狀態失敗）。"""
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime=regime,
        vix=16.0,
        vts_ratio=0.90,
        spy_spot=spy_spot,
        gamma_flip=600.0,
        computed_at=1_000.0,
    )
    sel = _selector(last_regime=last_regime)
    valve_patch: AbstractContextManager[Any]
    if valve == "read_failed":
        valve_patch = patch(
            "services.escape_valve_service.load_escape_valve_state",
            side_effect=RuntimeError("db"),
        )
    else:
        block = EscapeValveBlock("逃生閥測試封鎖", False) if valve == "on" else None
        valve_patch = patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            new=AsyncMock(return_value=block),
        )

    with (
        valve_patch,
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            new=AsyncMock(return_value=(PROFILE_MODE_LOCKED, sel, True)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=_snapshot(core_index_equity=core_index_equity)),
        ),
    ):
        field = await agent._build_regime_status_field(105, hy_state=hy_state)
    assert field is not None
    return field[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("last_regime", ["A", "B"], ids=["parking", "to_core"])
@pytest.mark.parametrize("valve", ["on", "read_failed", "off"])
async def test_regime_field_entry_line_follows_escape_valve(
    last_regime: str, valve: str
) -> None:
    value = await _field_value(
        regime="A", spy_spot=612.0, last_regime=last_regime, valve=valve
    )
    lines = value.split("\n")
    if valve == "off":
        assert _VALVE_LINE not in value
        if last_regime == "B":
            assert _PENDING_LINE in lines
            assert "$24,000" not in value
            return
        assert any(
            line.startswith("核心輪動（BOXX <-> SPY/QQQ）：") and "$24,000" in line
            for line in lines
        )
    else:
        assert _VALVE_LINE in lines
        assert "$24,000" not in value
        assert any("$13,000" in line for line in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("valve", ["on", "read_failed"])
async def test_regime_field_core_to_boxx_unchanged_under_valve(valve: str) -> None:
    async def _value(mode: str) -> str:
        return await _field_value(
            regime="B",
            spy_spot=596.0,
            last_regime="A",
            valve=mode,
            core_index_equity=12_500.0,
        )

    value = await _value(valve)
    assert value == await _value("off")
    assert _PENDING_LINE in value and _VALVE_LINE not in value
    assert "$12,500" not in value


@pytest.mark.asyncio
async def test_regime_field_transition_under_hy_reduce_shows_pending_line() -> None:
    """體制切換且 HY OAS 實質減碼：輪動行不給金額，HY 動作旗標照常顯示。"""
    hy_state = HyOasState(
        effective_tier=TIER_REDUCE,
        raw_tier=TIER_REDUCE,
        pending_tier=None,
        consecutive_breach_days=3,
        hysteresis_locked=False,
        recovery_streak_days=0,
        last_fred_date=date(2026, 12, 1),
        hy_oas=465.0,
        hy_oas_1m=82.0,
        ig_oas=110.0,
        ig_oas_1m=12.0,
        hy_ig_spread=355.0,
        hy_ig_spread_1m=70.0,
        vts_ratio=0.92,
        reason="測試狀態",
    )
    value = await _field_value(
        regime="B",
        spy_spot=596.0,
        last_regime="A",
        valve="off",
        core_index_equity=12_500.0,
        hy_state=hy_state,
    )
    lines = value.split("\n")
    rotation = [line for line in lines if line.startswith("核心輪動")]
    assert rotation == [_PENDING_LINE]
    assert "$" not in rotation[0]
    assert any(
        line.startswith("HY OAS 動作旗標：") and "撤出 SPY／QQQ 轉回 BOXX" in line
        for line in lines
    )
