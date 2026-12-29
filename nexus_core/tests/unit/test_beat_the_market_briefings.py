"""Beat-the-Market 雙模態分級、獨立開關、核心輪動與投組 Beta 簡報整合測試。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import config
from cogs.analyst_agent import AnalystAgent
from cogs.embed_builders.order_embeds.post_market_intelligence import (
    build_post_market_intelligence_embed,
)
from cogs.embed_builders.order_embeds.pre_market_briefing import (
    build_pre_market_briefing_embed,
)
from database.holdings import HoldingSlotRow
from database.push_engine_state import DailyState
from market_analysis.escape_valve import STATUS_ACTIVE_COOLDOWN
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import STATE_NORMAL, STATE_YELLOW, MddView
from market_analysis.push_engine.position_tiers import (
    PositionTier,
    SlotCounts,
    StockHolding,
)
from market_analysis.regime_allocation import (
    AllocationTarget,
    ConfirmedRegime,
    RegimeClose,
    RegimeName,
)
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from market_time import ny_tz
from models.quant import MacroRiskMetrics
from services.core_rotation_service import RotationMarketContext, UserAllocation
from services.escape_valve_service import EscapeValveBlock
from services.stock_slot_service import load_valued_lots as _REAL_LOAD_VALUED_LOTS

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


_PRE_MARKET = datetime(2026, 12, 23, 9, 0, tzinfo=ny_tz)
_POST_MARKET = datetime(2026, 12, 23, 16, 15, tzinfo=ny_tz)
_TODAY = date(2026, 12, 23)


def _market(
    *,
    confirmed: str | None = "A",
    live: str | None = "A",
    pending: str | None = None,
    fresh: bool = True,
    now: datetime = _PRE_MARKET,
    latest_expected: date = date(2026, 12, 22),
) -> RotationMarketContext:
    return RotationMarketContext(
        True,
        (),
        live,  # type: ignore[arg-type]
        1.2,
        ConfirmedRegime(confirmed, None, pending, fresh),  # type: ignore[arg-type]
        False,
        latest_expected,
        now,
    )


def _allocation(
    *,
    regime: str = "A",
    floor: float = 0.0,
    stock_first: bool = False,
    allow_buy: bool = True,
    pending: bool = False,
) -> UserAllocation:
    target = AllocationTarget(
        True, floor, 0.05, allow_buy and not stock_first, True, stock_first, ()
    )
    return UserAllocation(
        "OK",
        regime,  # type: ignore[arg-type]
        target,
        "key",
        pending,
        None,
        (),
    )


def _not_ok_allocation(*reasons: str) -> UserAllocation:
    return UserAllocation("INSUFFICIENT_DATA", None, None, None, False, None, reasons)


@pytest.fixture(autouse=True)
def shared_target() -> Any:
    """共用配置目標的預設替身；個別測試改 `return_value`。"""
    with (
        patch(
            "services.core_rotation_service.load_live_market_context",
            new=AsyncMock(return_value=_market()),
        ) as market,
        patch(
            "services.core_rotation_service.resolve_user_allocation",
            new=AsyncMock(return_value=_allocation()),
        ) as allocation,
    ):
        yield SimpleNamespace(market=market, allocation=allocation)


def _mdd_view(
    state: str = STATE_NORMAL,
    *,
    last_dd: float | None = -0.01,
    evaluated: date | None = date(2026, 12, 22),
) -> MddView:
    return MddView(state, state, True, None, 0, last_dd, evaluated)


@pytest.fixture(autouse=True)
def tier2_reads() -> Any:
    """Tier 2 狀態行的讀取替身（預設全部健康、空手）；個別測試改回傳值或例外。"""
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=_mdd_view()),
        ) as mdd,
        patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            new=AsyncMock(return_value=None),
        ) as valve,
        patch(
            "database.push_engine_state.has_long_stopout_any_mode",
            return_value=False,
        ) as stopout,
        patch(
            "database.push_engine_state.get_daily_state",
            return_value=DailyState("2026-12-23", 0, False),
        ) as daily,
        patch(
            "services.stock_slot_service.load_valued_lots",
            new=AsyncMock(return_value=()),
        ) as lots,
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=SimpleNamespace(nav=100_000.0)),
        ) as account,
        patch(
            "services.stock_slot_service.load_slot_counts",
            new=AsyncMock(return_value=SlotCounts(0, 0, 0)),
        ) as slots,
    ):
        yield SimpleNamespace(
            mdd=mdd,
            valve=valve,
            stopout=stopout,
            daily=daily,
            lots=lots,
            account=account,
            slots=slots,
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
    ):
        field = await agent._build_regime_status_field(101)

    assert field is not None
    name, value, inline = field
    assert inline is False
    assert "體制" in name
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "[保守模式 10.0%]" in value
    assert "積極權益：已解鎖／CC 開倉：封鎖" in value
    assert "配置目標：BOXX ≥ 0%、其餘 SPY／QQQ 各半" in value.split("\n")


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
    ):
        field = await agent._build_regime_status_field(102)

    assert field is not None
    _, value, _ = field
    assert "積極模式 MDD ≤ 16.0%" in value
    assert "[積極模式 16.0%]" in value
    assert "積極權益：已解鎖／CC 開倉：已解鎖" in value
    assert "輪動卡：由推播引擎發送" in value.split("\n")
    assert "體制 B → A 確認" not in value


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
    ):
        field = await agent._build_regime_status_field(103)

    assert field is not None
    _, value, _ = field
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "守門遲滯維持 16.0%" in value
    assert "積極權益：未解鎖／CC 開倉：封鎖" in value
    assert "撤回 BOXX" not in value


@pytest.mark.asyncio
async def test_build_regime_status_field_graceful_degradation_when_inputs_missing(
    shared_target: SimpleNamespace,
) -> None:
    """市場輸入、設定或配置目標解析例外時不得拋出例外，須優雅降級。"""
    agent = _make_agent()
    shared_target.market.side_effect = RuntimeError("market down")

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
    ):
        field = await agent._build_regime_status_field(104)

    assert field is not None
    _, value, _ = field
    assert "保守模式 MDD ≤ 10.0%" in value
    assert "積極權益：未評估／CC 開倉：未評估" in value
    assert "配置目標：資料不足" in value.split("\n")
    assert "BOXX ≥" not in value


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


# ── 共用配置目標 ─────────────────────────────────────────────────────────


async def _field_value(
    *,
    gamma_flip: float | None = 600.0,
    hy_state: HyOasState | None = None,
) -> str:
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime="A",
        vix=16.0,
        vts_ratio=0.90,
        spy_spot=612.0,
        gamma_flip=gamma_flip,
        computed_at=1_000.0,
    )
    sel = _selector(last_regime="A")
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
    ):
        field = await agent._build_regime_status_field(105, hy_state=hy_state)
    assert field is not None
    return field[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allocation", "expected"),
    [
        (
            _allocation(stock_first=True),
            "配置目標：BOXX ≥ 0%、其餘個股優先、SPY／QQQ 出清",
        ),
        (
            _allocation(regime="B", floor=0.2),
            "配置目標：BOXX ≥ 20%、其餘 SPY／QQQ 各半",
        ),
        (_allocation(regime="C", floor=0.3), "配置目標：SPY／QQQ 70%、BOXX 30%"),
        (_allocation(regime="C", floor=0.4), "配置目標：SPY／QQQ 60%、BOXX 40%"),
        (
            _allocation(floor=0.15, allow_buy=False),
            "配置目標：BOXX ≥ 15%、其餘 SPY／QQQ 各半（暫停買進 SPY／QQQ）",
        ),
    ],
    ids=["aggressive", "regime_b", "regime_c", "higher_floor", "buy_paused"],
)
async def test_regime_field_shows_shared_target(
    shared_target: SimpleNamespace, allocation: UserAllocation, expected: str
) -> None:
    shared_target.allocation.return_value = allocation
    lines = (await _field_value()).split("\n")
    assert expected in lines
    assert "收盤確認體制：A（盤中 A）" in lines
    assert shared_target.allocation.await_args.args == (105,)
    assert (
        shared_target.allocation.await_args.kwargs["market"]
        is shared_target.market.return_value
    )


@pytest.mark.asyncio
async def test_regime_field_unknown_allocation_shows_no_floor(
    shared_target: SimpleNamespace,
) -> None:
    shared_target.allocation.return_value = _not_ok_allocation(
        "HY OAS 狀態讀取失敗", "第二原因"
    )
    value = await _field_value()
    assert "配置目標：資料不足（HY OAS 狀態讀取失敗）" in value.split("\n")
    assert "BOXX ≥" not in value
    assert "第二原因" not in value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "expected"),
    [
        (
            _market(confirmed="A", live="B"),
            "收盤確認體制：A（盤中 B）｜待收盤確認",
        ),
        (
            _market(confirmed="B", live="B", pending="A"),
            "收盤確認體制：B（盤中 B）｜待收盤確認",
        ),
        (_market(confirmed="A", live="C"), "收盤確認體制：A（盤中 C）"),
        (
            _market(confirmed="A", live="UNKNOWN", fresh=False),
            "收盤確認體制：未知（盤中 未知）",
        ),
    ],
    ids=["live_differs", "one_close", "live_c", "unknown"],
)
async def test_regime_field_pending_confirmation(
    shared_target: SimpleNamespace, market: RotationMarketContext, expected: str
) -> None:
    shared_target.market.return_value = market
    assert expected in (await _field_value()).split("\n")


_NOT_WRITTEN_LINE = "今日收盤體制尚未寫入，下一交易日 10:00 依最新收盤判定"


@pytest.mark.asyncio
async def test_regime_field_post_market_before_and_after_eod_write(
    shared_target: SimpleNamespace,
) -> None:
    shared_target.market.return_value = _market(
        now=_POST_MARKET, latest_expected=_TODAY
    )
    rows = [RegimeClose(date(2026, 12, 22), "A", 1.2, 16.0, 0.9)]
    with patch(
        "cogs.analyst_agent.load_regime_closes", side_effect=lambda **_: list(rows)
    ):
        before = await _field_value()
        rows.append(RegimeClose(_TODAY, "A", 1.2, 16.0, 0.9))
        after = await _field_value()
    assert _NOT_WRITTEN_LINE in before.split("\n")
    assert _NOT_WRITTEN_LINE not in after


@pytest.mark.asyncio
async def test_regime_field_pre_market_has_no_eod_note() -> None:
    with patch("cogs.analyst_agent.load_regime_closes") as loader:
        value = await _field_value()
    assert _NOT_WRITTEN_LINE not in value
    loader.assert_not_called()


@pytest.mark.asyncio
async def test_regime_field_has_no_red_line() -> None:
    value = await _field_value()
    for text in ("安全提領", "$13,000", "核心輪動（BOXX"):
        assert text not in value
    # 不得出現股數（「個股槽位」字樣除外）
    assert re.search(r"\d\s*股", value) is None


@pytest.mark.asyncio
async def test_regime_field_buffer_zones_with_spy_levels() -> None:
    zones = "緩衝分區：< +0.50% 臨界｜+0.50%～+1.00% 保守｜> +1.00% 積極"
    value = await _field_value()
    assert f"{zones}（SPY 分界 $603.00／$606.00）" in value.split("\n")
    unknown = await _field_value(gamma_flip=None)
    assert zones in unknown.split("\n")


@pytest.mark.asyncio
async def test_regime_field_kill_switch_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "CORE_ROTATION_CARDS_ENABLED", False)
    lines = (await _field_value()).split("\n")
    assert "輪動卡已暫停" in lines
    assert "輪動卡：由推播引擎發送" not in lines


@pytest.mark.asyncio
async def test_regime_field_within_1024(shared_target: SimpleNamespace) -> None:
    hy_state = HyOasState(
        effective_tier=TIER_SYSTEMIC,
        raw_tier=TIER_SYSTEMIC,
        pending_tier=TIER_SYSTEMIC,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=4,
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
    shared_target.market.return_value = _market(
        confirmed="A", live="B", now=_POST_MARKET, latest_expected=_TODAY
    )
    shared_target.allocation.return_value = _not_ok_allocation(
        "回撤資料未評估或已過期（最近一次有效讀值：2026-12-01）"
    )
    with patch("cogs.analyst_agent.load_regime_closes", return_value=[]):
        value = await _field_value(hy_state=hy_state)
    assert _NOT_WRITTEN_LINE in value
    assert "緩衝分區" in value
    assert len(value) <= 1024


# ── Tier 2 狀態行與個股槽位 ──────────────────────────────────────────────


def _hy(tier: HyOasTier = TIER_NORMAL, *, locked: bool = False) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=None,
        consecutive_breach_days=0,
        hysteresis_locked=locked,
        recovery_streak_days=0,
        last_fred_date=date(2026, 12, 22),
        hy_oas=350.0,
        hy_oas_1m=10.0,
        ig_oas=100.0,
        ig_oas_1m=5.0,
        hy_ig_spread=250.0,
        hy_ig_spread_1m=5.0,
        vts_ratio=0.9,
        reason="測試狀態",
    )


async def _tier2_lines(
    *, spy: float = 607.2, hy_state: HyOasState | None = None, regime: str = "A"
) -> list[str]:
    """以指定即時體制組裝欄位並回傳逐行內容。"""
    from market_analysis.push_engine import router

    real = router.route_regime

    def _route(*args: Any, **kwargs: Any) -> Any:
        return replace(real(*args, **kwargs), regime=cast(RegimeName, regime))

    with patch("market_analysis.push_engine.router.route_regime", side_effect=_route):
        value = await _field_value(hy_state=hy_state or _hy())
    assert len(value) <= 1024
    return value.split("\n")


def _tier2_line(lines: list[str]) -> str:
    return next(line for line in lines if line.startswith("Tier 2："))


_REGIME_B_NOTE = "體制 B｜SPY/QQQ 底倉（HY OAS 🟢 開放 Tier 2 ≤ 5%）"


@pytest.mark.asyncio
async def test_tier2_lines_follow_regime_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TIER2_ENTRY_CARDS_ENABLED", True)
    lines = await _tier2_lines()
    index = next(i for i, line in enumerate(lines) if line.startswith("大盤體制："))
    assert lines[index + 1].startswith("Tier 2：開放 ≤ 5%")
    assert "只記錄" not in lines[index + 1]
    assert lines[index + 2] == "個股槽位 0/5"
    assert _REGIME_B_NOTE not in lines


@pytest.mark.asyncio
async def test_tier2_regime_b_open_adds_note_and_flag_off_is_record_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TIER2_ENTRY_CARDS_ENABLED", False)
    lines = await _tier2_lines(regime="B")
    assert _REGIME_B_NOTE in lines
    assert _tier2_line(lines).startswith("Tier 2：開放")
    assert _tier2_line(lines).endswith("（只記錄，未發卡）")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("regime", "hy_state"),
    [
        ("B", _hy(TIER_CAUTION)),
        ("B", _hy(TIER_REDUCE)),
        ("B", _hy(TIER_SYSTEMIC)),
        ("B", _hy(locked=True)),
        ("B", HY_OAS_UNAVAILABLE_STATE),
        ("B", INITIAL_HY_OAS_STATE),
        ("C", _hy()),
        ("UNKNOWN", _hy()),
    ],
    ids=[
        "yellow",
        "orange",
        "red",
        "locked",
        "hy_unknown",
        "hy_never_fetched",
        "regime_c",
        "no_regime",
    ],
)
async def test_tier2_closed_by_market_state(regime: str, hy_state: HyOasState) -> None:
    lines = await _tier2_lines(regime=regime, hy_state=hy_state)
    line = _tier2_line(lines)
    assert line.startswith("Tier 2：關閉（0%）｜")
    assert line.split("｜", 1)[1] not in ("", "N/A")
    assert _REGIME_B_NOTE not in lines


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "value", "reason"),
    [
        ("mdd", _mdd_view(STATE_YELLOW), "MDD"),
        ("mdd", _mdd_view(last_dd=None), "MDD"),
        ("mdd", _mdd_view(evaluated=None), "MDD"),
        ("valve", EscapeValveBlock("啟用中", False), "逃生閥"),
        ("stopout", True, "多單停損"),
        ("daily", DailyState("2026-12-23", 3, False), "主動交易"),
        ("account", SimpleNamespace(nav=None), "NAV"),
        ("lots", None, "持倉讀取失敗"),
    ],
    ids=[
        "mdd_yellow",
        "mdd_no_dd",
        "mdd_never_evaluated",
        "valve_active",
        "stopout",
        "daily_limit",
        "no_nav",
        "no_holdings",
    ],
)
async def test_tier2_closed_by_account_state(
    tier2_reads: SimpleNamespace, source: str, value: Any, reason: str
) -> None:
    getattr(tier2_reads, source).return_value = value
    line = _tier2_line(await _tier2_lines())
    assert line.startswith("Tier 2：關閉（0%）｜")
    assert reason in line


def test_tier2_valve_status_constant_is_not_inactive() -> None:
    from market_analysis.escape_valve import STATUS_INACTIVE

    assert STATUS_ACTIVE_COOLDOWN != STATUS_INACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["mdd", "valve", "stopout", "daily", "lots", "account"]
)
async def test_tier2_single_read_failure_closes_and_keeps_field(
    tier2_reads: SimpleNamespace, source: str
) -> None:
    getattr(tier2_reads, source).side_effect = RuntimeError("boom")
    lines = await _tier2_lines()
    assert _tier2_line(lines).startswith("Tier 2：關閉（0%）｜")
    assert "個股槽位 0/5" in lines
    assert any(line.startswith("緩衝分區") for line in lines)
    assert any(line.startswith("配置目標") for line in lines)


@pytest.mark.asyncio
async def test_tier2_read_timeout_closes(
    tier2_reads: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _hang(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(5)

    monkeypatch.setattr("cogs.analyst_agent._TIER2_READ_TIMEOUT_SECONDS", 0.01)
    tier2_reads.account.side_effect = _hang
    assert "NAV" in _tier2_line(await _tier2_lines())


@pytest.mark.asyncio
async def test_tier2_buy_and_hold_without_price_stays_open(
    tier2_reads: SimpleNamespace,
) -> None:
    tier2_reads.lots.side_effect = _REAL_LOAD_VALUED_LOTS
    with (
        patch(
            "services.stock_slot_service.get_holding_slot_rows_strict",
            return_value=[HoldingSlotRow("NVDA", 10.0, True)],
        ),
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={}),
        ),
    ):
        line = _tier2_line(await _tier2_lines())
    assert line.startswith("Tier 2：開放")


@pytest.mark.asyncio
async def test_tier2_unpriced_holding_closes(tier2_reads: SimpleNamespace) -> None:
    tier2_reads.lots.return_value = (
        StockHolding("NVDA", PositionTier.TIER1_ATTACK, 10.0, None),
    )
    assert "市值缺失" in _tier2_line(await _tier2_lines())


@pytest.mark.asyncio
async def test_slot_line_full(tier2_reads: SimpleNamespace) -> None:
    tier2_reads.slots.return_value = SlotCounts(3, 2, 0)
    assert "個股槽位 5/5（已滿，暫停新開個股）" in await _tier2_lines()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "raise"])
async def test_slot_line_unknown(tier2_reads: SimpleNamespace, failure: str) -> None:
    if failure == "none":
        tier2_reads.slots.return_value = None
    else:
        tier2_reads.slots.side_effect = RuntimeError("boom")
    assert "個股槽位 未知" in await _tier2_lines()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hy_state",
    [
        replace(
            _hy(TIER_SYSTEMIC, locked=True),
            pending_tier=TIER_SYSTEMIC,
            consecutive_breach_days=1,
            recovery_streak_days=4,
            hy_oas=465.0,
            hy_oas_1m=82.0,
        ),
        _hy(),
    ],
    ids=["systemic", "open_regime_b"],
)
async def test_tier2_longest_field_within_1024(
    shared_target: SimpleNamespace,
    tier2_reads: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    hy_state: HyOasState,
) -> None:
    monkeypatch.setattr(config, "TIER2_ENTRY_CARDS_ENABLED", False)
    tier2_reads.slots.return_value = SlotCounts(3, 2, 0)
    shared_target.market.return_value = _market(
        confirmed="A", live="B", now=_POST_MARKET, latest_expected=_TODAY
    )
    shared_target.allocation.return_value = _not_ok_allocation(
        "回撤資料未評估或已過期（最近一次有效讀值：2026-12-01）"
    )
    with patch("cogs.analyst_agent.load_regime_closes", return_value=[]):
        lines = await _tier2_lines(regime="B", hy_state=hy_state)
    assert _NOT_WRITTEN_LINE in lines
    assert "個股槽位 5/5（已滿，暫停新開個股）" in lines
    assert lines[-1].startswith("緩衝分區")
