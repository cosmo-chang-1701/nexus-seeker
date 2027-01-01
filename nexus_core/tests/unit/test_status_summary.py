"""戰報與總經面板的體制、曝險、停損摘要行。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs import analyst_agent as mod
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.market_embeds import (
    build_market_macro_overview_embed,
    pin_field_to_front,
)
from database.push_engine_state import DailyState
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import STATE_NORMAL, MddView
from market_analysis.push_engine.correlation_caps import GroupWeight
from market_analysis.push_engine.position_tiers import (
    PositionTier,
    SlotCounts,
    StockHolding,
)
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.regime_hysteresis import RegimeStateSnapshot
from market_analysis.spx_flip_buffer import (
    BufferSnapshot,
    resolve_effective_buffer,
    snapshot_from_prices,
)
from services.stop_reconciliation_service import StopAnomaly, StopReconciliation
from tests.unit.macro_overview_helpers import run_macro_overview

UID = 7


def _agent() -> mod.AnalystAgent:
    with patch("discord.ext.tasks.Loop.start"):
        return mod.AnalystAgent(MagicMock())


def _state(status: str = "FRESH", streak: int = 1) -> RegimeStateSnapshot:
    day = date(2026, 12, 22)
    return RegimeStateSnapshot(
        status,  # type: ignore[arg-type]
        "A",
        "A",
        "A",
        streak,
        day,
        day,
        (),
    )


def _decision(
    regime: str, phase: str | None, zone: str | None = None
) -> RegimeDecision:
    return RegimeDecision(
        regime=regime,  # type: ignore[arg-type]
        spx_buffer_pct=-0.2,
        unlock_full_cc=False,
        allow_channel1=False,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        phase=phase,  # type: ignore[arg-type]
        regime_b_zone=zone,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("regime", "phase", "zone", "head"),
    [
        ("A", "A", None, "體制 A"),
        ("A", "A_HALF", None, "體制 A 縮半區"),
        ("A", "AB_ALERT", None, "體制 A 遲滯警戒態"),
        ("B", "B_HOLD", "SHALLOW", "體制 B（緩衝未達 +0.50%）"),
        ("B", "B_PENDING", "SHALLOW", "體制 B（待收盤確認）"),
        ("B", "B", "DEEP", "體制 B 深負"),
        ("C", "C", None, "體制 C"),
    ],
)
def test_regime_line_for_each_phase(
    regime: str, phase: str, zone: str | None, head: str
) -> None:
    line = mod._format_regime_line(_decision(regime, phase, zone), _state())
    assert line == f"大盤體制：{head}｜有效緩衝 -0.20%｜連續收在 Flip 下方 1 日"


def test_regime_line_streak_unknown_when_not_fresh() -> None:
    line = mod._format_regime_line(_decision("A", "A"), _state("STALE"))
    assert line.endswith("連續收在 Flip 下方 未知")


def _inputs(*, mismatch: bool) -> MarketRegimeInputs:
    panels = {"即時報價": snapshot_from_prices(606.0, 600.0, None, None)}
    if mismatch:
        panels["GEX 快照"] = snapshot_from_prices(601.2, 600.0, None, None)
    return MarketRegimeInputs(
        regime="NORMAL",
        vix=16.0,
        vts_ratio=0.9,
        spy_spot=606.0,
        gamma_flip=600.0,
        computed_at=1_000.0,
        buffer=resolve_effective_buffer(panels),
    )


_HY_NORMAL = replace(INITIAL_HY_OAS_STATE, last_fred_date=date(2026, 12, 22))


def _as_alert(decision: RegimeDecision, **_: Any) -> RegimeDecision:
    return replace(decision, phase="AB_ALERT", cross_tier_gate=True)


@pytest.fixture
def reads() -> Iterator[SimpleNamespace]:
    view = MddView(STATE_NORMAL, STATE_NORMAL, True, None, 0, -0.01, date(2026, 12, 22))
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=view),
        ),
        patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "database.push_engine_state.has_long_stopout_any_mode", return_value=False
        ),
        patch(
            "database.push_engine_state.get_daily_state",
            return_value=DailyState("2026-12-23", 0, False),
        ),
        patch(
            "services.stock_slot_service.load_valued_lots",
            new=AsyncMock(return_value=()),
        ) as lots,
        patch(
            "services.account_snapshot.load_account_snapshot",
            new=AsyncMock(return_value=SimpleNamespace(nav=100_000.0)),
        ),
        patch(
            "services.stock_slot_service.load_slot_counts",
            new=AsyncMock(return_value=SlotCounts(0, 0, 0)),
        ) as slots,
        patch(
            "services.stock_correlation_service.load_group_weights",
            new=AsyncMock(return_value=()),
        ) as groups,
        patch(
            "cogs.analyst_agent.load_regime_state",
            new=AsyncMock(return_value=_state()),
        ),
        patch(
            "cogs.analyst_agent.apply_live_regime_state",
            new=AsyncMock(side_effect=lambda decision, **_: decision),
        ) as apply,
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            new=AsyncMock(return_value=_inputs(mismatch=False)),
        ) as inputs,
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            mod.AnalystAgent,
            "_load_hy_oas_safe",
            new=AsyncMock(return_value=_HY_NORMAL),
        ),
        patch.object(
            mod.AnalystAgent,
            "_build_shared_target_lines",
            new=AsyncMock(return_value=["配置目標：x"]),
        ),
    ):
        yield SimpleNamespace(
            lots=lots, slots=slots, groups=groups, apply=apply, inputs=inputs
        )


async def _lines() -> list[str]:
    field = await _agent()._build_regime_status_field(UID)
    assert field is not None
    assert len(field[1]) <= 1024
    return field[1].split("\n")


@pytest.mark.asyncio
async def test_buffer_note_is_first_line_only_on_mismatch(
    reads: SimpleNamespace,
) -> None:
    assert not (await _lines())[0].startswith("⚠️")
    reads.inputs.return_value = _inputs(mismatch=True)
    lines = await _lines()
    assert lines[0].startswith("⚠️ 各面板 GEX Flip 緩衝不一致")
    assert any("有效緩衝 +0.20%" in line for line in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        (SlotCounts(5, 2, 0), "個股槽位 7/8"),
        (SlotCounts(6, 2, 0), "個股槽位 8/8（已滿，暫停新開個股）"),
    ],
)
async def test_slot_line(
    reads: SimpleNamespace, counts: SlotCounts, expected: str
) -> None:
    reads.slots.return_value = counts
    assert expected in await _lines()


@pytest.mark.asyncio
async def test_cross_tier_only_when_gated_and_unknown(
    reads: SimpleNamespace,
) -> None:
    assert not any(line.startswith("跨層") for line in await _lines())
    reads.apply.side_effect = _as_alert
    reads.lots.return_value = None
    lines = await _lines()
    assert "跨層 Open Risk 未知（暫停新開 Tier 2）" in lines
    assert "留存舊 Tier 1 市值 未知（暫停新開 Tier 2）" in lines


@pytest.mark.asyncio
async def test_alert_state_closes_tier2_on_cross_tier_limit(
    reads: SimpleNamespace,
) -> None:
    heavy = StockHolding(
        "NVDA", PositionTier.TIER1_ATTACK, 10.0, 50_000.0, open_risk=0.0
    )
    reads.lots.return_value = (heavy,)
    assert any(line.startswith("Tier 2：開放") for line in await _lines())
    reads.apply.side_effect = _as_alert
    lines = await _lines()
    assert any(line.startswith("Tier 2：關閉（0%）｜") for line in lines)
    assert "留存舊 Tier 1 市值 50.0%（上限 40%）" in lines


_DRIFTED = GroupWeight("THEME", "Semiconductors", 2, 0.54, True, True)
_SECTOR = GroupWeight("SECTOR", "Technology", 2, 0.54, False, False)


@pytest.mark.asyncio
async def test_group_lines_and_drift_wording(reads: SimpleNamespace) -> None:
    reads.groups.return_value = (_DRIFTED, _SECTOR)
    lines = await _lines()
    assert "主題 半導體 2/4 檔 54.0%（漂移超限，鎖定新開與加碼，不需減碼）" in lines
    assert "板塊 資訊科技 2 檔 54.0%" in lines
    assert not any("減碼建議" in line for line in lines)


def test_group_lines_limits_and_unavailable() -> None:
    themes = [GroupWeight("THEME", f"T{i}", 1, i / 100, False, False) for i in range(5)]
    sectors = [
        GroupWeight("SECTOR", f"S{i}", 1, i / 100, False, False) for i in range(4)
    ]
    lines = mod._format_group_lines([*themes, *sectors])
    assert [line.split()[1] for line in lines] == ["T4", "T3", "T2", "S3", "S2"]
    assert mod._format_group_lines(None) == ["主題／板塊資料暫不可用"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["groups", "lots", "slots"])
async def test_single_read_failure_keeps_other_lines(
    reads: SimpleNamespace, source: str
) -> None:
    getattr(reads, source).side_effect = RuntimeError("boom")
    lines = await _lines()
    assert any(line.startswith("大盤體制：") for line in lines)
    assert any(line.startswith("Tier 2：") for line in lines)
    assert any(line.startswith("個股槽位") for line in lines)
    if source == "groups":
        assert "主題／板塊資料暫不可用" in lines


def test_budget_trims_group_lines_only() -> None:
    head = ["大盤體制：x", "y" * 960]
    groups = [f"主題 {i} " + "z" * 20 for i in range(5)]
    value = mod._join_within_budget(head, groups)
    assert len(value) <= 1022
    assert value.startswith("\n".join(head))
    assert groups[0] in value and groups[-1] not in value


def _anomalies(*, ok: bool = True, count: int = 1) -> StopReconciliation:
    from market_analysis.push_engine.gap_stop import P0_STOP_KINDS

    kind = sorted(P0_STOP_KINDS, key=str)[0]
    items = tuple(
        StopAnomaly(f"S{i}", kind, 10.0, 10.0, 0.0, False) for i in range(count)
    )
    return StopReconciliation(ok, items)


@pytest.mark.asyncio
async def test_stop_field_hidden_shown_and_unconfirmed() -> None:
    agent = _agent()
    target = "services.stop_reconciliation_service.load_stop_reconciliation"
    with patch(target, new=AsyncMock(return_value=StopReconciliation(True, ()))):
        assert await agent._build_stop_field(UID) is None
    with patch(target, new=AsyncMock(return_value=_anomalies())):
        shown = await agent._build_stop_field(UID)
    assert shown is not None and shown[0] == "🚨 停損單核對" and "S0" in shown[1]
    with patch(target, new=AsyncMock(side_effect=RuntimeError("boom"))):
        failed = await agent._build_stop_field(UID)
    assert failed is not None and "無法確認" in failed[0]


def _texts(embed: discord.Embed) -> list[str]:
    return [str(f.name) for f in embed.fields]


@pytest.mark.parametrize("filler", [10, 5700])
def test_stop_field_is_first_and_untruncated(filler: int) -> None:
    body = NexusEmbed(title="t")
    for i in range(6):
        body.add_field(name=f"f{i}", value="x" * max(1, filler // 6), inline=False)
    field = ("🚨 停損單核對", "停" * 900, False)
    pages = pin_field_to_front([body], field)
    assert _texts(pages[0])[0] == field[0]
    assert pages[0].to_dict()["fields"][0]["value"] == field[1]
    assert all(len(page) <= 6000 for page in pages)
    assert len(pages) == (1 if filler == 10 else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pre", "post"])
async def test_dispatch_pins_stop_field_first(kind: str) -> None:
    agent = _agent()
    field = ("🚨 停損單核對", "S0", False)
    status = ("🧭 雙模態體制與核心輪動", "大盤體制：x", False)
    agent._build_stop_field = AsyncMock(return_value=field)  # type: ignore[method-assign]
    agent._build_regime_status_field = AsyncMock(return_value=status)  # type: ignore[method-assign]
    agent._fetch_macro_data = AsyncMock(return_value={})  # type: ignore[method-assign]
    agent.run_fomc_escape_window_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"sectors": [], "spy_price": None}
    )
    body = NexusEmbed(title="t")
    body.add_field(name="other", value="v", inline=False)
    notify_one, notify_pages = AsyncMock(), AsyncMock()
    with (
        patch("cogs.analyst_agent.notify", new=notify_one),
        patch("cogs.analyst_agent.notify_many", new=notify_pages),
        patch("cogs.analyst_agent.database") as db,
        patch("cogs.analyst_agent.get_last_completed_trading_date"),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch("cogs.analyst_agent.get_hy_oas_state", new=AsyncMock()),
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            new=AsyncMock(),
        ),
        patch("services.trading_service.TradingService") as service,
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            new=AsyncMock(return_value=(None, False)),
        ),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new=AsyncMock(return_value=("m", "v", False)),
        ),
        patch(
            "services.downside_risk_service.get_downside_snapshots",
            new=AsyncMock(side_effect=RuntimeError("none")),
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed", return_value=body),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed",
            return_value=[body],
        ),
    ):
        service.return_value.get_pre_market_alerts_data = AsyncMock(return_value={})
        service.return_value.get_after_market_report_data = AsyncMock(return_value={})
        db.get_all_user_ids.return_value = [UID]
        db.get_latest_watch_candidates.return_value = []
        db.get_full_user_context.return_value.enable_analyst_agent = False
        if kind == "pre":
            await agent.dispatch_pre_market_briefing()
            assert notify_one.await_args is not None
            sent = notify_one.await_args.kwargs["embed"]
        else:
            await agent.dispatch_post_market_intelligence()
            assert notify_pages.await_args is not None
            sent = notify_pages.await_args.args[3][0]
    assert _texts(sent)[0] == field[0]


@pytest.mark.asyncio
async def test_pre_market_stop_field_overflow_keeps_p0_and_regime_line() -> None:
    agent = _agent()
    stop_field = ("🚨 停損單核對", "停" * 900, False)
    regime_text = "大盤體制：體制 A｜有效緩衝 -0.20%｜連續收在 Flip 下方 1 日"
    regime_field = ("🧭 雙模態體制與核心輪動", regime_text, False)
    agent._build_stop_field = AsyncMock(return_value=stop_field)  # type: ignore[method-assign]
    agent._build_regime_status_field = AsyncMock(return_value=regime_field)  # type: ignore[method-assign]
    agent._fetch_macro_data = AsyncMock(return_value={})  # type: ignore[method-assign]
    agent.run_fomc_escape_window_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    body = NexusEmbed(title="t")
    for i in range(6):
        body.add_field(name=f"f{i}", value="x" * 920, inline=False)
    body.add_field(name=regime_field[0], value=regime_field[1], inline=False)
    notify_one = AsyncMock()
    with (
        patch("cogs.analyst_agent.notify", new=notify_one),
        patch("cogs.analyst_agent.database") as db,
        patch("cogs.analyst_agent.get_last_completed_trading_date"),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch("cogs.analyst_agent.get_hy_oas_state", new=AsyncMock()),
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            new=AsyncMock(),
        ),
        patch("services.trading_service.TradingService") as service,
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new=AsyncMock(return_value=("m", "v", False)),
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed", return_value=body),
    ):
        service.return_value.get_pre_market_alerts_data = AsyncMock(return_value={})
        db.get_all_user_ids.return_value = [UID]
        db.get_latest_watch_candidates.return_value = []
        db.get_full_user_context.return_value.enable_analyst_agent = False
        await agent.dispatch_pre_market_briefing()
    sent_pages = [call.kwargs["embed"] for call in notify_one.await_args_list]
    assert len(sent_pages) == 2
    assert all(len(page) <= 6000 for page in sent_pages)
    assert sent_pages[0].to_dict()["fields"][0]["name"] == stop_field[0]
    assert sent_pages[0].to_dict()["fields"][0]["value"] == stop_field[1]
    body_fields = sent_pages[1].to_dict()["fields"]
    assert body_fields[-1]["name"] == regime_field[0]
    assert body_fields[-1]["value"] == regime_text


def _panel(**extra: Any) -> dict[str, Any]:
    return {
        "spx": 6060.0,
        "spy_spot": 606.0,
        "spy_gamma_flip": 600.0,
        "gamma_flip_line": 6000.0,
        "vix": 16.0,
        **extra,
    }


def _panel_text(data: dict[str, Any]) -> str:
    embed = build_market_macro_overview_embed(data)
    return "\n".join(str(f.value) for f in embed.fields)


def test_panel_uses_engine_buffer() -> None:
    inputs = _inputs(mismatch=True)
    assert inputs.buffer is not None
    engine = route_regime(606.0, 600.0, 16.0, 0.9, None, buffer=inputs.buffer)
    assert engine.spx_buffer_pct == pytest.approx(0.2)
    text = _panel_text(_panel(engine_buffer=inputs.buffer))
    assert "緩衝 +0.20%)" in text
    assert "已採最小值 +0.20%" in text
    assert "單一來源" not in text


def test_panel_marks_single_source_without_engine_buffer() -> None:
    empty = resolve_effective_buffer({"x": BufferSnapshot(None, None, None)})
    for value in (None, empty):
        text = _panel_text(_panel(engine_buffer=value))
        assert "緩衝 +1.00%，單一來源)" in text
        assert "已採最小值" not in text


def test_panel_zone_follows_engine_buffer() -> None:
    negative = resolve_effective_buffer(
        {"即時報價": snapshot_from_prices(597.0, 600.0, None, None)}
    )
    assert "淺負 Gamma 區" in _panel_text(_panel(engine_buffer=negative))
    assert "淺負 Gamma 區" not in _panel_text(_panel())


def test_panel_triple_lock_follows_engine_deep_breakdown() -> None:
    deep = resolve_effective_buffer(
        {"即時報價": snapshot_from_prices(591.0, 600.0, None, None)}
    )
    embed = build_market_macro_overview_embed(
        _panel(vix=24.0, vts_ratio=1.05, engine_buffer=deep)
    )
    text = "\n".join(str(f.value) for f in embed.fields)
    assert embed.color == discord.Color.red()
    assert "CRITICAL｜深層破位三重硬鎖" in text
    assert "低於 Flip -1.50% > 1.0%" in text
    assert "深層破位預警" not in text
    assert "三重硬鎖未全成立" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_overview_carries_engine_buffer(fail: bool) -> None:
    inputs = _inputs(mismatch=False)
    source = AsyncMock(
        return_value=inputs, side_effect=RuntimeError("boom") if fail else None
    )
    with patch(
        "market_analysis.index_microstructure.get_market_regime_inputs", new=source
    ):
        from cogs.unified_terminal.utils import _engine_buffer

        assert await _engine_buffer() == (None if fail else inputs.buffer)
    data, _ = await run_macro_overview({}, {})
    assert data["engine_buffer"] is None
