"""推播引擎卡片（P0／P1／P2／排程）的 Discord Embed 建構。

資料來自 market_analysis/push_engine/card_payload.py；本模組只負責版面，
一律使用 NexusEmbed，並以 UTC+8 頁尾取代預設的 UTC 時間戳。
"""

from typing import Sequence

from cogs.embed_builders._core import (
    _COLOR_ERROR,
    _COLOR_INFO,
    _COLOR_SUCCESS,
    _COLOR_WARNING,
    NexusEmbed,
)
from market_analysis.push_engine.card_payload import (
    P0CardPayload,
    P1CardPayload,
    P2CardPayload,
    ScheduleCardPayload,
)
from ui.panel_renderer import truncate_with_boundary

_FIELD_SAFE_LIMIT = 1000
_TITLE_LIMIT = 256
_P1_ITEM_NAMES: tuple[str, ...] = (
    "1️⃣ 標的與階段",
    "2️⃣ 資金調度",
    "3️⃣ 硬停損單規格",
    "4️⃣ 實算盈虧比與最大虧損",
    "5️⃣ 合規確認標籤",
    "6️⃣ 微觀結構與委託單調校",
)
_P1_CC_ITEM_NAMES: tuple[str, ...] = (
    "1️⃣ 標的與動作",
    "2️⃣ 原因",
    "3️⃣ 先撤停損",
    "4️⃣ 備註",
    "5️⃣ 合規檢核",
    "6️⃣ 微結構",
)


def _bullets(lines: Sequence[str]) -> str:
    return "\n".join(f"• {t}" for t in lines)


def _title(text: str) -> str:
    return truncate_with_boundary(text, _TITLE_LIMIT)


def _finish(embed: NexusEmbed, footer: str) -> NexusEmbed:
    embed.set_footer(text=footer)
    # 只顯示 UTC+8 頁尾，清除預設的 UTC 時間戳
    embed.timestamp = None
    return embed


def apply_mode_label(embed: NexusEmbed, label: str) -> NexusEmbed:
    """在標題前加上模式前綴（原地修改並回傳同一物件）；重複套用不疊加。"""
    old = embed.title or ""
    if old.startswith(label):
        return embed
    if not old:
        embed.title = label
        return embed
    embed.title = (
        f"{label} {truncate_with_boundary(old, _TITLE_LIMIT - len(label) - 1)}"
    )
    return embed


def build_push_p0_embed(payload: P0CardPayload) -> NexusEmbed:
    """P0 緊急風控卡（紅）：紅字為描述首行。"""
    parts: list[str] = []
    if payload.red_line:
        parts.append(f"🔴 **{payload.red_line}**")
    if payload.lines:
        parts.append(_bullets(payload.lines))
    description = truncate_with_boundary("\n".join(parts), 4000) or "（無詳細內容）"
    embed = NexusEmbed(
        title=_title(payload.title), description=description, color=_COLOR_ERROR
    )
    return _finish(embed, payload.footer)


def build_push_p1_embed(payload: P1CardPayload) -> NexusEmbed:
    """P1 准入買點／CC 賣出卡（綠）：六項各一欄。"""
    is_cc = payload.kind == "P1_CC"
    names = _P1_CC_ITEM_NAMES if is_cc else _P1_ITEM_NAMES
    description = f"🔴 **{payload.red_line}**" if payload.red_line else None
    embed = NexusEmbed(
        title=_title(payload.title),
        description=description,
        color=_COLOR_SUCCESS,
    )
    for name, value in zip(names, payload.items):
        embed.add_field(
            name=name,
            value=truncate_with_boundary(value, _FIELD_SAFE_LIMIT),
            inline=False,
        )
    return _finish(embed, payload.footer)


def build_push_p2_embed(payload: P2CardPayload) -> NexusEmbed:
    """P2 逼近觀察卡（黃）：僅提示、不下單。"""
    description = (
        truncate_with_boundary(_bullets(payload.lines), 4000) or "（無詳細內容）"
    )
    embed = NexusEmbed(
        title=_title(payload.title), description=description, color=_COLOR_WARNING
    )
    return _finish(embed, payload.footer)


def build_push_schedule_embed(payload: ScheduleCardPayload) -> NexusEmbed:
    """排程卡（資訊藍）。"""
    description = truncate_with_boundary(_bullets(payload.lines), 4000)
    embed = NexusEmbed(
        title=_title(payload.title), description=description, color=_COLOR_INFO
    )
    return _finish(embed, payload.footer)
