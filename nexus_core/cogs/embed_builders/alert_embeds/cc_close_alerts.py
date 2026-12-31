"""Covered Call 次交易日平倉推播（09:55 ET 預告、10:00 ET 執行）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Optional

import discord

from cogs.embed_builders._core import NexusEmbed
from market_analysis.push_engine.exits_hedge_cc import (
    CC_PIN_RISK_LABEL,
    CC_STOP_RESTORE_WARNING,
)

_NO_ROLL_DOWN = "嚴禁 Roll Down 凹單"
_ADVISORY_ONLY = "本系統僅提供建議，不會自動下單。"
_PIN_RISK_EMPHASIS = (
    "⚠️ **Pin Risk（前一交易日掃描）：現價貼近履約價且殘值偏高，"
    "價內指派風險高，務必於本次執行時窗內買回平倉**"
)
_PIN_RISK_UNEVALUATED = (
    "Pin Risk 未評估（缺現價、期權報價或進場權利金），其他觸發依據照常執行"
)


def _pin_lines(reasons: Sequence[str], pin_unevaluated: bool) -> list[str]:
    if any(reason.startswith(CC_PIN_RISK_LABEL) for reason in reasons):
        return [_PIN_RISK_EMPHASIS]
    return [_PIN_RISK_UNEVALUATED] if pin_unevaluated else []


def _profit_text(profit_pct: Optional[float]) -> str:
    return "缺值" if profit_pct is None else f"{profit_pct:.1f}%"


def _build(title: str, color: discord.Color, lines: list[str]) -> NexusEmbed:
    return NexusEmbed(
        title=title,
        description="\n".join(
            [
                f"🔴 **{CC_STOP_RESTORE_WARNING}**",
                *lines,
                _NO_ROLL_DOWN,
                _ADVISORY_ONLY,
            ]
        ),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )


def create_cc_close_reminder_embed(
    *,
    underlying: str,
    expiry: str,
    strike: float,
    contracts: float,
    profit_pct: Optional[float],
    reasons: Sequence[str],
    reminder_label: str,
    execution_label: str,
    pin_unevaluated: bool = False,
) -> NexusEmbed:
    """09:55 ET 平倉預告卡。"""
    trigger = "、".join(reasons)
    return _build(
        f"⏰ [P0 預告] {underlying} Covered Call 平倉提醒（{trigger}）",
        discord.Color.orange(),
        [
            *_pin_lines(reasons, pin_unevaluated),
            f"合約：{underlying} {expiry} ${strike:,.2f} CALL × {contracts:g} 口",
            f"前一交易日收盤獲利：{_profit_text(profit_pct)}",
            f"觸發依據：{trigger}（硬性全額平倉）",
            f"執行時窗：{execution_label}（本提醒 {reminder_label}）",
        ],
    )


def create_cc_close_execution_embed(
    *,
    underlying: str,
    expiry: str,
    strike: float,
    contracts: float,
    profit_pct: Optional[float],
    reasons: Sequence[str],
    execution_label: str,
    pin_unevaluated: bool = False,
) -> NexusEmbed:
    """10:00–10:15 ET 平倉執行卡。"""
    trigger = "、".join(reasons)
    return _build(
        f"🔴 [P0 執行] {underlying} Covered Call 買回平倉（BTC）｜{trigger}",
        discord.Color.red(),
        [
            *_pin_lines(reasons, pin_unevaluated),
            "立即以限價買回平倉（BTC）："
            f"{underlying} {expiry} ${strike:,.2f} CALL × {contracts:g} 口",
            f"執行時窗：{execution_label}",
            f"觸發依據：{trigger}（前一交易日收盤獲利 {_profit_text(profit_pct)}）",
        ],
    )
