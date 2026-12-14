"""GEX 牆突破 T+1 確認推播 Embed。

僅渲染 T+1 CONFIRMED 突破進場與觀察卡片 (`create_wall_break_t1_entry_embed`)。
"""

from typing import Sequence

import discord

from cogs.embed_builders._core import NexusEmbed
from market_analysis.wall_break_entry import T1Card

_FIELD_VALUE_MAX = 1024


def _plain_field(lines: Sequence[str]) -> str:
    """純文字欄位值；超過 Discord 上限時截斷並補「…」。"""
    text = "\n".join(lines)
    if len(text) <= _FIELD_VALUE_MAX:
        return text
    return text[: _FIELD_VALUE_MAX - 1] + "…"


def create_wall_break_t1_entry_embed(card: T1Card) -> NexusEmbed:
    embed = NexusEmbed(
        title=card.title,
        description="\n".join(card.header_lines),
        color=discord.Color.green() if card.tier == "P1" else discord.Color.gold(),
    )
    sections = [
        (card.structure_title, card.structure_lines),
        (card.body_title, card.body_lines),
    ]
    if card.unlock_title is not None:
        sections.append((card.unlock_title, card.unlock_lines))
    for name, lines in sections:
        embed.add_field(name=name, value=_plain_field(lines), inline=False)
    embed.set_footer(text=card.footer)
    return embed
