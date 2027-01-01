"""30D 滾動回撤守門的黃燈 [P2] / 紅燈 [P0] 推播。

`reading` 為 None 或當下回撤已回到門檻之上時，代表本則是先前未送達的補送通知。

`profile` 決定燈號門檻（守門參數組），`entry_profile` 決定倉位文字（新進場參數組）；
兩者在降檔遲滯期間可能不同。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional, Sequence

import discord

from cogs.embed_builders._core import NexusEmbed
from market_analysis.mdd_guard import MDD_EPS, DrawdownReading
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

KEPT_CASH_EQUIVALENTS_TEXT = "BOXX／BIL／SHV／SGOV"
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
        return f"無 {KEPT_CASH_EQUIVALENTS_TEXT} 以外的部位"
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
    reading: Optional[DrawdownReading],
    report_field: tuple[str, str, bool],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    entry_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> discord.Embed:
    stage1 = entry_profile.ch1_stage_shares[0]
    yellow_stage1 = entry_profile.ch1_yellow_stage1_shares
    description = [
        _trigger_line(
            reading,
            profile.mdd_yellow_dd,
            "黃燈",
            "進入黃燈降檔冷卻（YELLOW_COOLDOWN）",
        ),
        f"Tier 1 第一段試單由 {stage1} 股降為 {yellow_stage1} 股"
        f"（慢牛豁免同為 {yellow_stage1} 股；"
        f"三段合計一手 {sum(entry_profile.ch1_stage_shares)} 股），Tier 1 並行槽位由 "
        f"{entry_profile.ch1_max_slots} 降為 {entry_profile.ch1_yellow_slots}。",
        "解除條件：收盤淨值指數回到 30D 峰值（期間曾出清者自出清日起算）；"
        f"收盤時已無 {KEPT_CASH_EQUIVALENTS_TEXT} 以外的任何部位，也視為回到峰值。",
        _ADVISORY_ONLY,
    ]
    if profile.name == "AGGRESSIVE":
        description.insert(
            1,
            "核心底倉（SPY／QQQ）減半轉泊 BOXX，通道 4 既有部位立即清倉轉泊 BOXX。",
        )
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
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> discord.Embed:
    red_dd = profile.mdd_red_dd
    description = [
        _trigger_line(reading, red_dd, "紅燈", "觸發紅燈強制靜默（RED_LOCKOUT）"),
        f"立即清空 {KEPT_CASH_EQUIVALENTS_TEXT} 以外的所有部位"
        "（先買回／賣出平倉期權，再賣出現股），清倉資金轉回 BOXX。",
        f"紅燈鎖定 3 個交易日（至 {lock_until.isoformat()} 收盤），"
        "期間封鎖所有新倉推播（Tier 1／第 0 段探針／RS 龍頭零股與 -3x 買入）。",
        "第 4 個交易日自動轉入黃燈降檔冷卻"
        f"（屆時已無 {KEPT_CASH_EQUIVALENTS_TEXT} 以外的部位則直接解除）；"
        f"紅燈須待 30D 回撤回升至 {red_dd * 100:.1f}% 以上才重新武裝。",
        _ADVISORY_ONLY,
    ]
    if profile.name == "AGGRESSIVE":
        description.insert(
            1,
            "積極模式強制退回保守模式並轉泊 100% BOXX，靜默鎖定 3 個交易日。",
        )
    embed = NexusEmbed(
        title="🔴 [P0] 30D 滾動回撤紅燈：立即清倉，資金轉回 BOXX",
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
