"""30D 滾動回撤守門推播 Embed。"""

from datetime import date
from typing import Optional

import discord

from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.alert_embeds.mdd_alerts import (
    KEPT_CASH_EQUIVALENTS_TEXT,
    create_mdd_red_embed,
    create_mdd_yellow_embed,
)
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
)
from market_analysis.mdd_guard import DrawdownReading
from market_analysis.regime_profile import REGIME_PROFILE_AGGRESSIVE

FIELD = ("🛡️ 30D 滾動回撤守門", "值", False)


def _reading(dd: float) -> DrawdownReading:
    return DrawdownReading("2026-12-01", dd, 1.0, 1.0 + dd, 100.0, 2, False)


def _liquidation(embed: discord.Embed) -> str:
    value = next(f.value for f in embed.fields if f.name == "📋 清倉清單")
    assert value is not None
    return value


def test_yellow_embed() -> None:
    embed = create_mdd_yellow_embed(_reading(-0.065), FIELD)
    assert embed.title is not None and embed.title.startswith("🟡 [P2]")
    assert embed.color == NexusEmbed(color=discord.Color.gold()).color
    text = embed.description or ""
    assert "30D 回撤 -6.50% 已觸及 -6.5% 黃燈門檻" in text
    assert "本系統僅提供建議，不會自動下單。" in text
    assert [f.name for f in embed.fields] == [FIELD[0]]


def test_red_embed() -> None:
    embed = create_mdd_red_embed(
        _reading(-0.09), date(2026, 12, 4), ["AAA：賣出 1 股"], FIELD
    )
    assert embed.title is not None and embed.title.startswith("🔴 [P0]")
    assert embed.color == NexusEmbed(color=discord.Color.red()).color
    text = embed.description or ""
    assert "立即清空 BOXX／BIL／SHV／SGOV 以外的所有部位" in text
    assert "至 2026-12-04 收盤" in text
    assert "本系統僅提供建議，不會自動下單。" in text
    assert _liquidation(embed) == "AAA：賣出 1 股"


def test_resend_never_claims_current_breach() -> None:
    readings: list[Optional[DrawdownReading]] = [None, _reading(-0.01)]
    for reading in readings:
        embed = create_mdd_red_embed(reading, date(2026, 12, 4), [], FIELD)
        text = embed.description or ""
        assert "曾觸及 -9.0% 紅燈門檻（補送通知）" in text
        assert _liquidation(embed) == "無 BOXX／BIL／SHV／SGOV 以外的部位"


def test_long_liquidation_list_keeps_whole_lines() -> None:
    lines = [f"SYM{i:03d}：賣出 100 股" for i in range(200)]
    value = _liquidation(create_mdd_red_embed(None, date(2026, 12, 4), lines, FIELD))
    *kept, tail = value.split("\n")
    assert kept == lines[: len(kept)]
    assert tail == f"…等 {200 - len(kept)} 項"
    assert len(value) <= 1024


def test_kept_cash_equivalents_text_matches_liquidation_filter() -> None:
    assert set(KEPT_CASH_EQUIVALENTS_TEXT.split("／")) == CASH_EQUIVALENT_SYMBOLS


def test_aggressive_yellow_and_red_embeds_include_dual_mode_guidance() -> None:
    yellow = create_mdd_yellow_embed(
        _reading(-0.102),
        FIELD,
        profile=REGIME_PROFILE_AGGRESSIVE,
        entry_profile=REGIME_PROFILE_AGGRESSIVE,
    )
    y_text = yellow.description or ""
    assert "-10.0% 黃燈門檻" in y_text
    assert (
        "核心底倉（SPY／QQQ）減半轉泊 BOXX，通道 4 既有部位立即清倉轉泊 BOXX。"
        in y_text
    )
    assert "由 40 股降為 20 股" in y_text and "槽位由 3 降為 2" in y_text

    red = create_mdd_red_embed(
        _reading(-0.141),
        date(2026, 12, 4),
        ["AAA：賣出 1 股"],
        FIELD,
        profile=REGIME_PROFILE_AGGRESSIVE,
    )
    r_text = red.description or ""
    assert "-14.0% 紅燈門檻" in r_text
    assert "積極模式強制退回保守模式並轉泊 100% BOXX，靜默鎖定 3 個交易日。" in r_text
