"""30D 滾動回撤守門的黃燈 [P2] / 紅燈 [P0] 推播。

`reading` 為 None 或當下回撤已回到門檻之上時，代表本則是先前未送達的補送通知。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional, Sequence

import discord

from cogs.embed_builders._core import NexusEmbed
from market_analysis.mdd_guard import (
    MDD_EPS,
    MDD_RED_DD,
    MDD_YELLOW_DD,
    DrawdownReading,
)

_LIQUIDATION_FIELD_LIMIT = 1000
_ADVISORY_ONLY = "本系統僅提供建議，不會自動下單。"


def _trigger_line(
    reading: Optional[DrawdownReading], threshold: float, label: str, outcome: str
) -> str:
    gate = f"{threshold * 100:.1f}% {label}門檻"
    if reading is not None and reading.dd <= threshold + MDD_EPS:
        return f"30D 回撤 {reading.dd * 100:.2f}% 已觸及 {gate}，{outcome}。"
    return f"30D 回撤曾觸及 {gate}（補送通知），{outcome}。"


def _liquidation_text(lines: Sequence[str]) -> str:
    if not lines:
        return "無非 BOXX 部位"
    full = "\n".join(lines)
    if len(full) <= _LIQUIDATION_FIELD_LIMIT:
        return full
    kept: list[str] = []
    length = 0
    for line in lines:
        added = len(line) + (1 if kept else 0)
        if length + added > _LIQUIDATION_FIELD_LIMIT:
            break
        kept.append(line)
        length += added
    return "\n".join([*kept, f"…等 {len(lines) - len(kept)} 項"])


def create_mdd_yellow_embed(
    reading: Optional[DrawdownReading], report_field: tuple[str, str, bool]
) -> discord.Embed:
    description = [
        _trigger_line(
            reading, MDD_YELLOW_DD, "黃燈", "進入黃燈降檔冷卻（YELLOW_COOLDOWN）"
        ),
        "通道 1 第一段試單由 30% 降為 15%（慢牛豁免同為 15%），通道 1 並行槽位由 2 降為 1。",
        "解除條件：收盤淨值指數回到 30D 峰值。",
        _ADVISORY_ONLY,
    ]
    embed = NexusEmbed(
        title="🟡 [P2] 30D 滾動回撤黃燈：降檔冷卻",
        description="\n".join(description),
        color=discord.Color.gold(),
        timestamp=datetime.now(timezone.utc),
    )
    name, value, inline = report_field
    embed.add_field(name=name, value=value, inline=inline)
    return embed


def create_mdd_red_embed(
    reading: Optional[DrawdownReading],
    lock_until: date,
    liquidation_lines: Sequence[str],
    report_field: tuple[str, str, bool],
) -> discord.Embed:
    description = [
        _trigger_line(reading, MDD_RED_DD, "紅燈", "觸發紅燈強制靜默（RED_LOCKOUT）"),
        "立即清空所有非 BOXX 部位（先買回／賣出平倉期權，再賣出現股），資金全數轉回 BOXX。",
        f"紅燈鎖定 3 個交易日（至 {lock_until.isoformat()} 收盤），"
        "期間封鎖所有新倉推播（通道 1／2／3 與 -3x 買入）。",
        "第 4 個交易日自動轉入黃燈降檔冷卻；"
        f"紅燈須待 30D 回撤回升至 {MDD_RED_DD * 100:.1f}% 以上才重新武裝。",
        _ADVISORY_ONLY,
    ]
    embed = NexusEmbed(
        title="🔴 [P0] 30D 滾動回撤紅燈：立即清倉回 100% BOXX",
        description="\n".join(description),
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="📋 清倉清單", value=_liquidation_text(liquidation_lines), inline=False
    )
    name, value, inline = report_field
    embed.add_field(name=name, value=value, inline=inline)
    return embed
