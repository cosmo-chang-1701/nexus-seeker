"""單元測試：推播引擎新股輕倉事件例外階段接線（push_engine_ipo_event）。"""

from __future__ import annotations

import ast
import pathlib
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_ipo_event as ipo_mod
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import TIER_NORMAL
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.correlation_caps import blocked_room
from market_analysis.push_engine.position_tiers import PositionTier
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.regime_allocation import AllocationTarget
from services.core_rotation_service import UserAllocation
from services.core_rotation_target_tracker import FundingLedger
from services.dte5_wall_service import EntryWall
from services.ipo_event_inputs_service import IpoProfileMeta
from tests.unit.test_push_engine_dry_run import at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    c,
    ok_allocation,
)

__all__ = ["c", "h"]

P = "cogs.trading.push_engine_ipo_event"
DATE_TEXT = "2026-12-02"


def _regime_a(*, allow_channel1: bool = True) -> RegimeDecision:
    return RegimeDecision(
        regime="A",
        spx_buffer_pct=1.2,
        unlock_full_cc=False,
        allow_channel1=allow_channel1,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        hy_oas_tier=TIER_NORMAL,
    )


def _default_meta() -> IpoProfileMeta:
    return IpoProfileMeta(
        ipo_date=date(2026, 11, 10),
        listing_trading_days=17,
        market_cap_millions_usd=25_000.0,
        is_etf=False,
    )


@dataclass
class IpoRig:
    c: Ch1Harness
    meta: IpoProfileMeta
    rvol: Optional[float] = 2.0
    wall: EntryWall = EntryWall("OK", 106.0, (date(2026, 12, 18),))
    pending: bool = False

    def sends(self) -> list[str]:
        return [
            str(call.kwargs["dedup_key"])
            for call in self.c.base.mocks["notify"].await_args_list
            if str(call.kwargs.get("dedup_key", "")).startswith("push_live_ipo_event_")
        ]

    def configure_snapshot(self, **overrides: Any) -> None:
        fields: dict[str, Any] = {
            "spot": 100.0,
            "session_vwap": 99.0,
            "atr_15m": 1.0,
            "max_pain": None,
            "max_pain_degraded": True,
            "momentum": MomentumSnapshot(w=None, d3=None, d=None, m65=1.5),
        }
        fields.update(overrides)
        self.c.snapshot_fields = fields


async def _run_tick(
    rig: IpoRig,
    *,
    regime: Optional[RegimeDecision] = None,
) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    mock_meta = AsyncMock(return_value=rig.meta)
    mock_rvol = AsyncMock(return_value=rig.rvol)
    mock_wall = AsyncMock(return_value=rig.wall)
    patch_route = (
        patch("cogs.trading.push_engine_dry_run.route_regime", return_value=regime)
        if regime is not None
        else None
    )
    cog = rig.c.base.new_cog()
    with (
        patch(f"{P}.load_ipo_profile_meta", new=mock_meta),
        patch(f"{P}.load_ipo_rvol_15m", new=mock_rvol),
        patch(f"{P}.load_entry_call_wall", new=mock_wall),
        patch(f"{P}.has_pending_card", new=AsyncMock(return_value=rig.pending)),
    ):
        if patch_route is not None:
            with patch_route:
                await cog.run_tick(at(WED, 12, 0))
        else:
            await cog.run_tick(at(WED, 12, 0))
    return mock_meta, mock_rvol, mock_wall


async def test_happy_path_sends_p1_card_and_records_ledger(c: Ch1Harness) -> None:
    c.watchlist = [(1, "IPOX", True)]
    rig = IpoRig(c=c, meta=_default_meta())
    rig.configure_snapshot()
    mock_meta, mock_rvol, mock_wall = await _run_tick(rig)

    mock_meta.assert_awaited_once()
    mock_rvol.assert_awaited_once()
    mock_wall.assert_awaited_once()
    assert rig.sends() == [f"push_live_ipo_event_p1_1_IPOX_{DATE_TEXT}"]
    c.record_entry_card.assert_awaited_once()
    call = c.record_entry_card.await_args
    assert call is not None
    card: push_state.EntryCard = call.args[2]
    assert card.channel == push_state.CHANNEL_CH1
    assert card.stage == 1
    assert card.position_tier == PositionTier.TIER1_ATTACK.value
    assert card.symbol == "IPOX"
    assert card.breakout_wall == pytest.approx(106.0)
    rows = c.base.log_entries(ipo_mod.EVENT_IPO_LIGHT)
    assert rows and rows[-1]["verdict"] == "WOULD_PUSH"
    assert "IPO_LIGHT_EVENT" in rows[-1]["event_kind"]


async def test_ab_alert_and_prefilter_skip_profile_lookup(c: Ch1Harness) -> None:
    c.watchlist = [(1, "IPOX", True)]
    rig = IpoRig(c=c, meta=_default_meta())
    rig.configure_snapshot()
    # AB_ALERT: regime=="A" 但 allow_channel1=False
    mock_meta, _, mock_wall = await _run_tick(
        rig, regime=_regime_a(allow_channel1=False)
    )
    mock_meta.assert_not_awaited()
    mock_wall.assert_not_awaited()
    assert rig.sends() == []

    # 有 W 動能 -> 一般成熟股票，不可查 profile
    rig.configure_snapshot(momentum=MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.5))
    mock_meta, _, mock_wall = await _run_tick(rig)
    mock_meta.assert_not_awaited()
    mock_wall.assert_not_awaited()

    # 65m <= 0 -> 不查 profile
    rig.configure_snapshot(momentum=MomentumSnapshot(w=None, m65=-0.1))
    mock_meta, _, mock_wall = await _run_tick(rig)
    mock_meta.assert_not_awaited()
    mock_wall.assert_not_awaited()


async def test_does_not_load_wall_when_rvol_below_threshold(c: Ch1Harness) -> None:
    c.watchlist = [(1, "IPOX", True)]
    rig = IpoRig(c=c, meta=_default_meta(), rvol=1.2)
    rig.configure_snapshot()
    _, mock_rvol, mock_wall = await _run_tick(rig)
    mock_rvol.assert_awaited_once()
    mock_wall.assert_not_awaited()
    assert rig.sends() == []


async def test_multi_user_loads_wall_only_once(c: Ch1Harness) -> None:
    c.watchlist = [(1, "IPOX", True), (2, "IPOX", True)]
    rig = IpoRig(c=c, meta=_default_meta())
    rig.configure_snapshot()
    _, _, mock_wall = await _run_tick(rig)
    mock_wall.assert_awaited_once()
    assert set(rig.sends()) == {
        f"push_live_ipo_event_p1_1_IPOX_{DATE_TEXT}",
        f"push_live_ipo_event_p1_2_IPOX_{DATE_TEXT}",
    }


async def test_refuses_when_holding_pending_correlation_or_funding_fails(
    c: Ch1Harness,
) -> None:
    c.watchlist = [(1, "IPOX", True)]
    rig = IpoRig(c=c, meta=_default_meta())
    rig.configure_snapshot()

    # 1. 已持有部位
    c.held = 10.0
    _, _, mock_wall = await _run_tick(rig)
    mock_wall.assert_not_awaited()
    assert rig.sends() == []

    # 2. 已有待登記進場卡
    c.held = 0.0
    rig_pending = IpoRig(c=c, meta=_default_meta(), pending=True)
    rig_pending.configure_snapshot()
    _, _, mock_wall = await _run_tick(rig_pending)
    mock_wall.assert_not_awaited()
    assert rig_pending.sends() == []

    # 3. 主題／板塊額度耗盡
    c.room = blocked_room("板塊額度已滿")
    _, _, mock_wall = await _run_tick(rig)
    mock_wall.assert_not_awaited()
    assert rig.sends() == []

    # 4. 籌資方案失敗（BOXX 下限 100% 且不允許賣核心）
    c.room = replace(c.room, ok=True, reasons=(), remaining_usd=None)
    blocked_target = AllocationTarget(True, 100.0, 0.1, False, False, False, ())
    c.allocation = UserAllocation(
        "OK",
        "A",
        blocked_target,
        "A|blocked",
        False,
        None,
        (),
        funding_ledger=FundingLedger(),
    )
    _, _, mock_wall = await _run_tick(rig)
    assert rig.sends() == []
    c.allocation = ok_allocation()


def test_push_engine_ipo_event_has_no_forbidden_tokens() -> None:
    text = pathlib.Path(ipo_mod.__file__).read_text(encoding="utf-8")
    assert "# type: ignore" not in text
    assert "# noqa" not in text
    assert "MODE_LIVE" not in text
    assert "queue_dm" not in text
    names: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                names.add(alias.name.split(".")[-1])
    assert "queue_dm" not in names
    assert "MODE_LIVE" not in names
