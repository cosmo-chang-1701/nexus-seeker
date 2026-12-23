"""推播卡片標題的模式前綴。"""

from __future__ import annotations

from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.push_engine_embeds import apply_mode_label
from cogs.trading.push_engine_dry_run import EVENT_EXIT, PushEngineDryRunCog
from market_analysis.push_engine.silence_gate import SignalRequest
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
    profile_mode_label,
)

from tests.unit.test_push_engine_dry_run import WED, Harness, _tick_at, at, h

__all__ = ["h"]


@pytest.mark.parametrize(
    "profile,label",
    [
        (REGIME_PROFILE_AGGRESSIVE, "[積極模式 16.0%]"),
        (REGIME_PROFILE_CONSERVATIVE, "[保守模式 10.0%]"),
        (None, "[保守模式 10.0%]"),
    ],
)
def test_profile_mode_label(profile: Optional[RegimeRiskProfile], label: str) -> None:
    assert profile_mode_label(profile) == label


def test_apply_mode_label_prefixes_once() -> None:
    label = "[保守模式 10.0%]"
    embed = NexusEmbed(title="標題")
    assert apply_mode_label(embed, label) is embed
    apply_mode_label(embed, label)
    assert embed.title == f"{label} 標題"


def test_apply_mode_label_respects_title_limit() -> None:
    embed = NexusEmbed(title="x")
    embed.title = "長" * 300
    apply_mode_label(embed, "[積極模式 16.0%]")
    assert embed.title is not None
    assert len(embed.title) <= 256
    assert embed.title.startswith("[積極模式 16.0%] ")


def test_apply_mode_label_empty_title() -> None:
    assert (
        apply_mode_label(NexusEmbed(), "[保守模式 10.0%]").title == "[保守模式 10.0%]"
    )


async def _emit(cog: PushEngineDryRunCog, hour: int, request: SignalRequest) -> None:
    tick = await _tick_at(cog, at(WED, hour, 0))
    await cog._gate_and_record(
        tick,
        1,
        request,
        event_kind=EVENT_EXIT,
        reasons=("測試",),
        payload={},
        embed=NexusEmbed(title="卡片"),
        notif_channel="push_engine_p1_entry",
    )


_P1 = SignalRequest("P1", "NEW_POSITION", "AAPL", "CH1")
_P0 = SignalRequest("P0", "EXIT", "AAPL", "CH1")


async def test_p1_uses_entry_profile(h: Harness) -> None:
    with patch.object(
        PushEngineDryRunCog,
        "_entry_profile",
        new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
    ):
        await _emit(h.new_cog(), 12, _P1)
    title = h.mocks["notify"].await_args.kwargs["embed"].title
    assert title == "[積極模式 16.0%] 卡片"


async def test_p0_uses_guard_profile(h: Harness) -> None:
    with (
        patch.object(
            PushEngineDryRunCog, "_guard_profile", new=AsyncMock(return_value=None)
        ),
        patch.object(
            PushEngineDryRunCog,
            "_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
    ):
        await _emit(h.new_cog(), 12, _P0)
    title = h.mocks["notify"].await_args.kwargs["embed"].title
    assert title == "[保守模式 10.0%] 卡片"


async def test_profile_failure_still_sends_with_conservative_label(
    h: Harness,
) -> None:
    with patch.object(
        PushEngineDryRunCog,
        "_entry_profile",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await _emit(h.new_cog(), 12, _P1)
    h.mocks["notify"].assert_awaited_once()
    title = h.mocks["notify"].await_args.kwargs["embed"].title
    assert title == "[保守模式 10.0%] 卡片"


async def test_silenced_decision_does_not_resolve_label(h: Harness) -> None:
    with (
        patch.object(
            PushEngineDryRunCog, "_entry_profile", new_callable=AsyncMock
        ) as entry,
        patch.object(
            PushEngineDryRunCog, "_guard_profile", new_callable=AsyncMock
        ) as guard,
    ):
        await _emit(h.new_cog(), 8, _P1)
    entry.assert_not_awaited()
    guard.assert_not_awaited()
    h.mocks["notify"].assert_not_called()


def test_reminder_deadline_note_text_pinned() -> None:
    from datetime import datetime
    from unittest.mock import MagicMock
    from zoneinfo import ZoneInfo

    from cogs.trading import push_engine_dry_run as dry_mod
    from database import push_engine_state as push_state

    expected = "今日 10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後執行"
    assert dry_mod._REMINDER_DEADLINE_NOTE == expected

    action = push_state.ScheduledAction(
        id=1,
        user_id=7,
        symbol="SQQQ",
        action_kind=push_state.ACTION_MINUS3X_LIQUIDATE,
        reason="r",
        created_trade_date="2026-12-03",
        execute_trade_date="2026-12-04",
        status="PENDING",
    )
    now_et = datetime(2026, 12, 4, 9, 55, tzinfo=ZoneInfo("America/New_York"))
    tick = MagicMock()
    tick.now_et = now_et
    card = PushEngineDryRunCog._action_card_payload(tick, action, "預執行提醒")
    assert any(expected in line for line in card.lines)
