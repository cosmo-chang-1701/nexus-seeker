"""/x「🔐 進場檢核」頁籤沿用主面板 🚦 判定：阻擋時拿掉綠勾並加註觀察名單。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.embed_builders._x_track_gate import TrackGateVerdict
from cogs.embed_builders.portfolio_embeds import create_entry_rules_embed
from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
from cogs.unified_terminal.symbol_view import SymbolHubView
from tests.unit.test_x_panel_occam_layout import (
    INTRADAY,
    _event,
    _live_data,
    _render,
)

_NOTE = "🚦 判定: ⏸ 觀察名單（阻擋：非農 1.7d）"


def _text(embed: discord.Embed) -> str:
    return "\n".join([embed.description or ""] + [str(f.value) for f in embed.fields])


def _squeeze(status: str, gate_note: Optional[str]) -> discord.Embed:
    result = SimpleNamespace(
        status=status,
        tier=2,
        size_pct=1.5,
        triggers=["D Green Dot"],
        squeeze_count=3,
        resistance_warning=None,
    )
    return create_squeeze_entry_embed(
        "NET",
        SimpleNamespace(result=result, matrix={}, resistance=None),
        passed=status == "ENTRY",
        reason="ok",
        entry_price=101.0,
        stop_loss=95.0,
        gate_note=gate_note,
    )


def test_squeeze_tab_blocked_removes_green_check() -> None:
    embed = _squeeze("ENTRY", _NOTE)
    text = _text(embed)
    assert embed.description == _NOTE
    assert "判定: ⏸ 進場訊號（全局判定：觀察名單）" in text
    assert "✅ 建議建倉" not in text
    assert "部位上限: 總資產 1.5%" in text and "建議部位" not in text
    assert "參考停損: $95.00" in text
    # NexusEmbed 會把顏色換成自家色盤，故比對未通過卡片而非原始色值
    assert embed.color != discord.Color.green()
    assert embed.color == _squeeze("WATCH", None).color


def test_squeeze_tab_and_push_unchanged_without_note() -> None:
    embed = _squeeze("ENTRY", None)
    text = _text(embed)
    assert not embed.description
    assert "✅ 建議建倉" in text
    assert "建議部位: 總資產 1.5%" in text
    assert "觀察名單" not in text
    assert embed.color == discord.Color.green()


def test_squeeze_tab_non_entry_status_kept_with_note() -> None:
    embed = _squeeze("WATCH", _NOTE)
    assert embed.description == _NOTE
    assert "👀 觀察中" in _text(embed)


@pytest.mark.parametrize(
    "passed, note, expected",
    [
        (True, _NOTE, "⏸ 全數通過（全局判定：觀察名單）"),
        (True, None, "✅ 全數通過"),
        (False, _NOTE, "❌ 未全數通過"),
    ],
)
def test_entry_rules_tab_overall_mark(
    passed: bool, note: Optional[str], expected: str
) -> None:
    embed = create_entry_rules_embed(
        "NET", passed, ["條件一✅：x"], trading_strategy="LEFT_SIDE", gate_note=note
    )
    overall = next(line for line in _text(embed).splitlines() if "綜合判定" in line)
    assert expected in overall
    assert (embed.description or None) == note


@pytest.mark.parametrize(
    "over, blocked",
    [({}, False), ({"catalysts": [_event("非農就業人數", 40.0)]}, True)],
)
def test_main_panel_stores_its_verdict(over: dict[str, Any], blocked: bool) -> None:
    data = _live_data(**over)
    main = _render(data, INTRADAY, True)
    verdict = data["track_gate_verdict"]
    assert verdict.blocked is blocked
    assert verdict.line() == main.description


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_tab_callback_passes_note_only_when_blocked(blocked: bool) -> None:
    verdict = TrackGateVerdict(
        blocked=blocked,
        reasons=("非農 1.7d",) if blocked else (),
        label="⏸ 觀察名單" if blocked else "✅ 追蹤名單",
        momentum_reason=None,
    )
    view = SymbolHubView(symbol="NET", user_id=123, bot=MagicMock())
    view.base_data = {"symbol": "NET", "price": 101.0, "track_gate_verdict": verdict}
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()
    advice = SimpleNamespace(
        squeeze=None,
        passed=True,
        reason="ok",
        entry_price=None,
        stop_loss=None,
        regime=None,
    )
    with patch(
        "cogs.unified_terminal.symbol_view.database.get_full_user_context",
        return_value=SimpleNamespace(trading_strategy="RIGHT_SIDE"),
    ), patch(
        "market_analysis.intraday_pipeline.entry_advisor._evaluate_squeeze_long",
        new=AsyncMock(return_value=advice),
    ), patch(
        "cogs.unified_terminal.symbol_view.create_squeeze_entry_embed",
        return_value=MagicMock(spec=discord.Embed),
    ) as builder:
        await view.btn_entry_rules.callback(interaction)

    assert builder.call_args.kwargs["gate_note"] == (
        verdict.line() if blocked else None
    )
