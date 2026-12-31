"""/x「🔐 進場檢核」頁籤沿用主面板 🚦 判定：阻擋時拿掉綠勾並加註觀察名單。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.embed_builders import portfolio_embeds as pe
from cogs.embed_builders.alert_embeds import create_media_sentiment_embed
from cogs.embed_builders._x_track_gate import (
    IV_FAILED_NOTE,
    TEXT_IV_HEDGE_WARNING,
    TEXT_IV_OPTION_HALT,
    TrackGateVerdict,
)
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


def _squeeze(
    status: str, gate_note: Optional[str], iv_failed: bool = False
) -> discord.Embed:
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
        iv_failed=iv_failed,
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
@pytest.mark.parametrize("iv_failed", [True, False])
async def test_tab_callback_passes_note_only_when_blocked(
    blocked: bool, iv_failed: bool
) -> None:
    verdict = TrackGateVerdict(
        blocked=blocked,
        reasons=("非農 1.7d",) if blocked else (),
        label="⏸ 觀察名單" if blocked else "✅ 追蹤名單",
        momentum_reason=None,
        iv_failed=iv_failed,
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
    assert builder.call_args.kwargs.get("iv_failed", False) is iv_failed


def test_squeeze_tab_iv_failed_keeps_spot_verdict() -> None:
    plain = _squeeze("ENTRY", None)
    embed = _squeeze("ENTRY", None, iv_failed=True)
    assert embed.description == IV_FAILED_NOTE
    assert embed.color == plain.color == discord.Color.green()
    assert [f.value for f in embed.fields] == [f.value for f in plain.fields]
    # 阻擋時判定行本身已含徽章，不重複
    assert _squeeze("ENTRY", _NOTE, iv_failed=True).description == _NOTE


@pytest.mark.parametrize(
    "strategy, directive",
    [("LEFT_SIDE", "輕度 ITM/ATM Call 買進"), ("SHORT_SIDE", "Long Put (輕度 OTM)")],
)
def test_entry_rules_tab_iv_failed_halts_option_suggestion(
    strategy: str, directive: str
) -> None:
    embed = create_entry_rules_embed(
        "NET",
        True,
        [f"條件六✅：IVR=20.0% -> {directive}"],
        trading_strategy=strategy,
        structure_directive=directive,
        iv_failed=True,
    )
    # 📖 欄位是靜態規則定義，不算當下建議
    text = "\n".join(
        str(f.value) for f in embed.fields if str(f.name).startswith(("🔐", "🎯"))
    )
    assert embed.description == IV_FAILED_NOTE
    assert directive not in text
    assert text.count(TEXT_IV_OPTION_HALT) == 2
    assert "✅ 全數通過" in text


def _panel(iv_source: str, ivr: float = 45.0) -> str:
    data = _live_data(iv_rank=ivr)
    data["iv_data"].iv_source = iv_source
    data["iv_data"].iv_rank = ivr
    with patch.object(pe, "_cached_earnings_within_14d", return_value=False):
        return _text(_render(data, INTRADAY, True))


@pytest.mark.parametrize("iv_source", ["STORED_IV", "HV_PROXY"])
def test_main_panel_iv_failed_halts_sell_put(iv_source: str) -> None:
    text = _panel(iv_source)
    assert f"賣 Put (16Δ): {TEXT_IV_OPTION_HALT}" in text
    assert "賣 Put (16Δ): ✅" not in text
    # 現貨擠壓判定不受影響
    assert "🟢 可進場 T2" in text
    assert "賣 Put (16Δ): ✅ 3 口" in _panel("LIVE_IV")


def test_main_panel_iv_failed_drops_option_seller_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # IVR 95 本身即觸發賣 Put 禁令；先驗禁令下不建議賣方，再放行驗 IV 失敗文案
    assert "期權賣方策略保護" not in _panel("LIVE_IV", ivr=95.0)
    monkeypatch.setattr(pe, "evaluate_sell_put_block", lambda **_k: [])
    assert "期權賣方策略保護" in _panel("LIVE_IV", ivr=95.0)
    failed = _panel("HV_PROXY", ivr=95.0)
    assert "期權賣方策略保護" not in failed
    assert "建議縮小部位（停開新單腿期權）" in failed


def _media(poly: str, skew: float, iv_failed: bool) -> str:
    embed = create_media_sentiment_embed(
        "NET", polymarket_summary=poly, skew_percentile=skew, iv_failed=iv_failed
    )
    return _text(embed)


@pytest.mark.parametrize(
    "poly, skew, spot_text, option_text",
    [
        ("🔴 偏空", 5.0, "可評估逢低分批接刀", None),
        ("🟢 看多", 50.0, "現貨續抱", "平值單腿 Call"),
    ],
)
def test_media_tab_iv_failed_halts_option_clause_only(
    poly: str, skew: float, spot_text: str, option_text: str | None
) -> None:
    normal = _media(poly, skew, False)
    assert spot_text in normal and TEXT_IV_OPTION_HALT not in normal
    assert "賣出 Put" not in normal
    if option_text:
        assert option_text in normal
    failed = _media(poly, skew, True)
    assert spot_text in failed and TEXT_IV_OPTION_HALT in failed
    assert "賣出 Put" not in failed
    if option_text:
        assert option_text not in failed


@pytest.mark.parametrize(
    "poly, skew, hedge_text",
    [
        ("🟢 看多", 95.0, "建立保護性賣權"),
        ("🔴 偏空", 95.0, "配置保護性頭寸"),
    ],
)
def test_media_tab_iv_failed_keeps_hedge_with_warning(
    poly: str, skew: float, hedge_text: str
) -> None:
    assert TEXT_IV_HEDGE_WARNING not in _media(poly, skew, False)
    failed = _media(poly, skew, True)
    assert f"{hedge_text}（{TEXT_IV_HEDGE_WARNING}）" in failed
    assert TEXT_IV_OPTION_HALT not in failed


@pytest.mark.asyncio
@pytest.mark.parametrize("iv_failed", [True, False])
@pytest.mark.parametrize("button", ["btn_hedge", "btn_media"])
async def test_hedge_and_media_tabs_follow_stored_verdict(
    button: str, iv_failed: bool
) -> None:
    view = SymbolHubView(symbol="NET", user_id=123, bot=MagicMock())
    view.base_data = {
        "symbol": "NET",
        "polymarket_summary": "🟢 看多",
        "track_gate_verdict": TrackGateVerdict(
            blocked=False,
            reasons=(),
            label="✅ 追蹤名單",
            momentum_reason=None,
            iv_failed=iv_failed,
        ),
    }
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()

    with patch(
        "cogs.unified_terminal.symbol_view.news_service.fetch_recent_news_structured",
        new=AsyncMock(return_value=[]),
    ):
        await getattr(view, button).callback(interaction)

    text = _text(interaction.edit_original_response.call_args.kwargs["embed"])
    if button == "btn_hedge":
        assert "Protective Put" in text
        assert (TEXT_IV_HEDGE_WARNING in text) is iv_failed
    else:
        assert (TEXT_IV_OPTION_HALT in text) is iv_failed
