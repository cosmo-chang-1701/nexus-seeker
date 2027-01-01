"""極端防禦逃生閥狀態變化通知。

只陳述新倉限制與仍運作的功能，不含任何出場指示；紅燈清倉由 MDD 守門的卡片負責。
"""

from __future__ import annotations

from datetime import datetime, timezone

import discord

from cogs.embed_builders._core import NexusEmbed
from market_analysis.escape_valve import (
    EVENT_ENTER_COOLDOWN,
    EVENT_ENTER_STAGE_1,
    EVENT_HY_OAS_ESCALATION,
    EVENT_P0_RED_CLEAR,
    EVENT_P0_REVERT,
    EVENT_UNLOCKED,
)

_PAUSED_TEXT = (
    "積極進場、順勢加碼、通道 4、第 0 段試單、新 Long Call、2 倍 ETF 與其他新倉"
)
_WORKING_TEXT = "停損與出場警示、30D 回撤守門、持倉監控與戰報照常運作"
_NO_EXIT_NOTE = (
    "本通知只限制新倉，既有部位不因本通知變動。本系統僅提供建議，不會自動下單。"
)
_UNLOCKED_HEADER = "[極端防禦逃生閥｜已解除]"
_STAGE1_PAUSED_TEXT = (
    "積極進場、順勢加碼、通道 4、第 0 段試單、新 Long Call、2 倍 ETF；"
    "SPY／QQQ 核心回補可能於首輪限價窗以核心輪動卡呈現"
    "（HY OAS 🟢／🟡 且 SPY 未跌破 Gamma Flip）"
)

_CARDS: dict[str, tuple[str, str, discord.Color]] = {
    EVENT_ENTER_COOLDOWN: (
        "🟠 逃生閥啟動：新倉進入冷卻",
        "30D 回撤逼近上限或 HY OAS 進入系統性紅燈。",
        discord.Color.orange(),
    ),
    EVENT_HY_OAS_ESCALATION: (
        "🔴 逃生閥升級：HY OAS 系統性紅燈",
        "冷卻天數延長為 5 日並重新計算。",
        discord.Color.red(),
    ),
    EVENT_P0_RED_CLEAR: (
        "🔴 逃生閥靜默：30D 回撤位於紅燈線以下",
        "進入紅燈靜默期，之後接續冷卻。",
        discord.Color.red(),
    ),
    EVENT_ENTER_STAGE_1: (
        "🟡 逃生閥進入第 1 階恢復",
        "冷卻條件已達成，進入恢復觀察；核心回補以標頭的配置目標為上限。",
        discord.Color.gold(),
    ),
    EVENT_P0_REVERT: (
        "🟠 逃生閥退回冷卻",
        "恢復觀察期間條件轉壞，冷卻重新計算。",
        discord.Color.orange(),
    ),
    EVENT_UNLOCKED: (
        "🟢 逃生閥解除",
        "恢復條件全部達成。",
        discord.Color.green(),
    ),
}

CARD_EVENTS: frozenset[str] = frozenset(_CARDS)


def neutral_header(silence_days: int, header_prefix: str) -> str:
    """靜默期改用中性標頭：政策原標頭帶有出場字樣，不得出現在卡片與封鎖原因。"""
    if silence_days > 0:
        return f"[極端防禦逃生閥｜紅燈靜默・暫停新倉（剩餘 {silence_days} 日）]"
    return header_prefix


def create_escape_valve_embed(event: str, header_prefix: str) -> discord.Embed:
    """`header_prefix` 取自政策解析；解除後政策無標頭，改用固定標頭。"""
    title, cause, color = _CARDS[event]
    lines = [header_prefix or _UNLOCKED_HEADER, cause]
    if event == EVENT_UNLOCKED:
        lines.append("逃生閥不再限制新倉；其他風控閘門照常適用。")
        lines.append("SPY／QQQ 核心回補可能於首輪限價窗以核心輪動卡呈現。")
    elif event == EVENT_ENTER_STAGE_1:
        lines.append(f"暫停：{_STAGE1_PAUSED_TEXT}。")
    else:
        lines.append(f"暫停：{_PAUSED_TEXT}。")
    lines.append(f"照常：{_WORKING_TEXT}。")
    lines.append(_NO_EXIT_NOTE)
    return NexusEmbed(
        title=title,
        description="\n".join(lines),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
