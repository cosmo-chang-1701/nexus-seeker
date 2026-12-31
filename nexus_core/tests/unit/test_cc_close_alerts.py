"""CC 平倉預告／執行卡片單元測試。"""

from typing import Optional

import discord
import pytest

from cogs.embed_builders.alert_embeds.cc_close_alerts import (
    create_cc_close_execution_embed,
    create_cc_close_reminder_embed,
)

_WARNING = "平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單"


def _cards(
    profit: Optional[float], reasons: tuple[str, ...]
) -> tuple[discord.Embed, discord.Embed]:
    reminder = create_cc_close_reminder_embed(
        underlying="NVDA",
        expiry="2027-01-15",
        strike=1500.0,
        contracts=2.0,
        profit_pct=profit,
        reasons=reasons,
        reminder_label="22:55 UTC+8（冬令）",
        execution_label="23:00–23:15 UTC+8（冬令）",
    )
    execution = create_cc_close_execution_embed(
        underlying="NVDA",
        expiry="2027-01-15",
        strike=1500.0,
        contracts=2.0,
        profit_pct=profit,
        reasons=reasons,
        execution_label="23:00–23:15 UTC+8（冬令）",
    )
    return reminder, execution


@pytest.mark.parametrize("index", [0, 1])
def test_card_has_stop_warning_and_fixed_lines(index: int) -> None:
    card = _cards(50.0, ("獲利 50.0% ≥ 50%",))[index]
    text = card.description or ""

    assert text.splitlines()[0] == f"🔴 **{_WARNING}**"
    assert "NVDA 2027-01-15 $1,500.00 CALL × 2 口" in text
    assert "嚴禁 Roll Down 凹單" in text
    assert "本系統僅提供建議，不會自動下單。" in text
    assert "獲利 50.0% ≥ 50%" in (card.title or "")


@pytest.mark.parametrize("index", [0, 1])
def test_card_shows_actual_reason_and_missing_profit(index: int) -> None:
    card = _cards(None, ("DTE 10 ≤ 14",))[index]
    text = card.description or ""

    assert "DTE 10 ≤ 14" in (card.title or "")
    assert "觸發依據：DTE 10 ≤ 14" in text
    assert "缺值" in text
    assert "0.0%" not in text
    assert "50%" not in text + (card.title or "")


@pytest.mark.parametrize("unevaluated", [False, True])
def test_pin_risk_note_only_when_unevaluated(unevaluated: bool) -> None:
    card = create_cc_close_execution_embed(
        underlying="NVDA",
        expiry="2027-01-15",
        strike=1500.0,
        contracts=1.0,
        profit_pct=None,
        reasons=("DTE 2 ≤ 14",),
        execution_label="23:00–23:15 UTC+8（冬令）",
        pin_unevaluated=unevaluated,
    )

    assert ("Pin Risk 未評估" in (card.description or "")) is unevaluated


def test_pin_risk_reason_is_emphasised_on_both_cards() -> None:
    for card in _cards(50.0, ("DTE 3 ≤ 14", "Pin Risk 執行日 DTE 2，價距 0.10%")):
        text = card.description or ""
        assert "Pin Risk" in (card.title or "")
        assert text.splitlines()[1].startswith("⚠️ **Pin Risk")
