"""兩級體制避險（反向 ETF 對沖）的 Discord 卡片建構。

無互動按鈕的獨立情境卡；資料來自 HedgePlan／InverseLeg
（market_analysis/dynamic_rollover/regime_hedge_sizing.py）。
"""

import discord
from typing import List, Sequence

from cogs.embed_builders._core import NexusEmbed
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    HEDGE_MODE_NET_DELTA_RANGE_PCT,
    MINUS3X_ETF_SYMBOLS,
    MINUS3X_MAX_SWING_TRADING_DAYS,
    MINUS3X_MIN_SWING_TRADING_DAYS,
    NET_DELTA_CEILING_PCT,
    NET_DELTA_FLOOR_PCT,
    STOP_SHORT_MAX_INVERSE_PCT,
    STOP_SHORT_SOXS_MAX_PCT,
    STOP_SHORT_SOXS_MIN_PCT,
    HedgePlan,
    InverseLeg,
)
from ui.panel_renderer import truncate_with_boundary

_FIELD_LIMIT = 1024
_FIELD_SAFE_LIMIT = 1000
_DESCRIPTION_REASON_LIMIT = 700
_MAX_NOTES = 10
_NOTE_LIMIT = 100

_MODE_TITLES = {
    "TIER1_PSQ": "🛡️ 第一級避險｜震盪市 PSQ／SH 局部對沖",
    "SHALLOW_NEG_GAMMA": "⚠️ 淺負 Gamma 區｜個股不因體制減碼（禁用 −3x）",
    "HEDGE": "🚨 第二級避險｜負 Gamma 踩踏・反向對沖",
    "STOP_SHORT": "🚨 第二級避險｜負 Gamma 踩踏・止損轉空",
    "EXIT_MINUS3X": "🛑 −3x 波段出場｜無條件次日平倉",
}

_FROZEN_TIER2_TITLE = "🚨 第二級避險｜負 Gamma 踩踏・清倉轉 BOXX（禁用 −3x）"

_STOP_MARKET_RULE = (
    "停損一律用 STOP MARKET（市價停損），禁用窄價差 STOP_LIMIT（跳空時可能不成交）"
)
_MINUS3X_SWING_EXIT_RULE = (
    f"⏳ −3x 僅限 {MINUS3X_MIN_SWING_TRADING_DAYS}–{MINUS3X_MAX_SWING_TRADING_DAYS} "
    "個交易日波段；若 VTS < 1.00 或 SPY 收復 Gamma Flip，須於次日無條件平倉"
)


def _safe(text: str) -> str:
    return truncate_with_boundary(text, _FIELD_SAFE_LIMIT)


def _pct(value: float) -> str:
    """帶號百分比，負號用全形減號「−」。"""
    return f"{value:+.0f}%".replace("-", "−")


def _is_frozen_tier2(plan: HedgePlan) -> bool:
    """第二級且 −3x 已凍結：不得顯示「止損轉空」標題或 −3x 上限。"""
    return plan.mode in ("HEDGE", "STOP_SHORT") and bool(plan.minus3x_frozen_reason)


def _title(plan: HedgePlan, is_preliminary: bool) -> str:
    if _is_frozen_tier2(plan):
        base = _FROZEN_TIER2_TITLE
    elif plan.mode in _MODE_TITLES:
        base = _MODE_TITLES[plan.mode]
    elif plan.tier >= 2:
        base = _MODE_TITLES["HEDGE"]
    else:
        base = _MODE_TITLES["TIER1_PSQ"]
    return f"⏳ 預警觀察｜{base}" if is_preliminary else base


def _delta_field(plan: HedgePlan) -> str:
    lines = [
        f"{plan.net_delta_before_pct:+.1f}% → {plan.net_delta_after_pct:+.1f}%",
        f"守門區間 {_pct(NET_DELTA_FLOOR_PCT)}～{_pct(NET_DELTA_CEILING_PCT)}"
        "｜融資使用率 0.0%（現金帳戶）",
    ]
    if not plan.within_guard:
        lines.append("⚠️ 超出守門區間")
    if _is_frozen_tier2(plan):
        lines.append("不新增 −3x 反向 ETF，清倉資金泊入 BOXX")
    elif plan.mode == "HEDGE":
        lo, hi = HEDGE_MODE_NET_DELTA_RANGE_PCT
        lines.append(f"目標 {hi:.0f}%～{_pct(lo)}")
    elif plan.mode == "STOP_SHORT":
        lines.append(
            f"SQQQ／SPXU 上限 {STOP_SHORT_MAX_INVERSE_PCT:.0f}% NAV（60% 泊入 BOXX）；"
            f"SOXS 上限 {STOP_SHORT_SOXS_MIN_PCT:.0f}%–{STOP_SHORT_SOXS_MAX_PCT:.0f}% NAV"
        )
    elif plan.mode == "SHALLOW_NEG_GAMMA":
        lines.append(
            "淺負 Gamma 區（0%～−1.0%）：個股不因大盤體制減碼（結構失效者除外），"
            "資金依體制配置目標；至多 −1x PSQ／SH，嚴禁 −3x"
        )
    elif plan.mode == "EXIT_MINUS3X":
        lines.append("−3x 部位無條件次日平倉，收回資金全數泊入 BOXX")
    elif plan.tier == 1:
        lines.append("僅允許 PSQ／SH（−1x），SQQQ／SPXU／SOXS 封鎖")
    return _safe("\n".join(lines))


def _leg_line(leg: InverseLeg, nav: float, is_preliminary: bool) -> str:
    if is_preliminary:
        pct = leg.target_value / nav * 100.0 if nav > 0 else 0.0
        line = f"{leg.symbol} 約 ${leg.target_value:,.0f}（{pct:.0f}% NAV）"
    elif leg.reference_price <= 0 or leg.shares <= 0:
        line = (
            f"買進 {leg.symbol} 股數待確認（約 ${leg.target_value:,.0f}，參考價缺失）"
            f"｜STOP MARKET 觸發價待確認（−{leg.stop_pct:.1f}%）"
        )
    else:
        line = (
            f"買進 {leg.symbol} {leg.shares} 股（約 ${leg.target_value:,.0f}，"
            f"參考價 ${leg.reference_price:.2f}）｜STOP MARKET 觸發 "
            f"${leg.stop_trigger_price:.2f}（−{leg.stop_pct:.1f}%）"
        )
    if leg.earnings_reduced:
        syms = "、".join(leg.earnings_symbols)
        line += f"（財報隔離 ×0.5：{syms}）"
    return line


def create_regime_hedge_embed(
    plan: HedgePlan,
    *,
    market_regime: str,
    is_preliminary: bool,
    reason: str,
) -> discord.Embed:
    """產生兩級體制避險卡；is_preliminary 為預警觀察版（不列股數與觸發價）。"""
    color = discord.Color.red() if plan.tier >= 2 else discord.Color.orange()
    embed = NexusEmbed(title=_title(plan, is_preliminary), color=color)
    safe_reason = truncate_with_boundary(reason, _DESCRIPTION_REASON_LIMIT)
    embed.description = f"{safe_reason}\n\n大盤 Regime：**{market_regime[:100]}**"

    embed.add_field(name="等效淨 Delta", value=_delta_field(plan), inline=False)

    if plan.liquidate_symbols:
        shown = plan.liquidate_symbols[:20]
        text = "、".join(shown)
        if len(plan.liquidate_symbols) > len(shown):
            text += f" 等共 {len(plan.liquidate_symbols)} 檔"
        liq_body = f"{text}\n合計約 ${plan.liquidate_value:,.0f}"
        if plan.mode == "EXIT_MINUS3X":
            liq_body += f"\n{_MINUS3X_SWING_EXIT_RULE}"
        embed.add_field(
            name="無條件次日平倉（−3x）" if plan.mode == "EXIT_MINUS3X" else "清倉",
            value=_safe(liq_body),
            inline=False,
        )
    if plan.sell_for_funding_value > 0:
        embed.add_field(
            name="需減碼支應",
            value=_safe(
                f"約 ${plan.sell_for_funding_value:,.0f}\n"
                "現金帳戶零融資，買反向 ETF 的資金需由多頭減碼支應"
            ),
            inline=False,
        )

    has_minus3x_leg = any(
        leg.symbol.upper() in MINUS3X_ETF_SYMBOLS for leg in plan.legs
    )
    if plan.legs:
        rows: List[str] = [_leg_line(g, plan.nav, is_preliminary) for g in plan.legs]
        if has_minus3x_leg:
            rows.append(_MINUS3X_SWING_EXIT_RULE)
    elif plan.mode == "EXIT_MINUS3X":
        rows = ["本輪不新增反向 ETF（執行 −3x 次日無條件平倉並轉入 BOXX）"]
    else:
        rows = ["本輪不新增反向 ETF"]
    if not is_preliminary:
        rows.append(_STOP_MARKET_RULE)
    embed.add_field(name="反向 ETF 委託", value=_safe("\n".join(rows)), inline=False)

    embed.add_field(
        name="BOXX",
        value=f"${plan.boxx_target_value:,.0f}（0 Delta 現金等價物）",
        inline=False,
    )

    priority_note = getattr(plan, "core_hedge_priority_note", None)
    if priority_note:
        embed.add_field(
            name="核心部位對沖順位（≥100 股）",
            value=_safe(priority_note),
            inline=False,
        )

    if plan.minus3x_frozen_reason:
        embed.add_field(
            name="🧊 −3x 凍結",
            value=_safe(plan.minus3x_frozen_reason),
            inline=False,
        )

    frozen = plan.minus3x_frozen_reason
    deduped = list(dict.fromkeys(n for n in plan.notes if n))
    if frozen:
        # 🧊 欄位已顯示凍結原因，略過 sizing 放進 notes 的重複說明
        deduped = [n for n in deduped if frozen not in n]
    notes = deduped[:_MAX_NOTES]
    if notes:
        lines = [f"• {truncate_with_boundary(n, _NOTE_LIMIT)}" for n in notes]
        if len(deduped) > len(notes):
            lines.append(f"…（另 {len(deduped) - len(notes)} 則略）")
        embed.add_field(name="備註", value=_safe("\n".join(lines)), inline=False)

    if is_preliminary:
        embed.set_footer(
            text="盤前／開盤 30 分內 GEX 與 OI 為前一交易日快取；"
            "10:00 ET（台北 22:00／23:00 依夏令）期權鏈重算後推送確定版股數"
        )
    else:
        embed.set_footer(text="顧問建議，需手動下單")
    return embed


def create_plus2x_grace_embed(symbol: str, reasons: Sequence[str]) -> NexusEmbed:
    """+2x ETF 出場條件的上線寬限提醒卡：只告知已觸發的條件，不下任何賣出指示。"""
    embed = NexusEmbed(
        title=f"⏳ +2x ETF 出場條件提醒｜{symbol}", color=discord.Color.orange()
    )
    embed.description = (
        f"{symbol} 在本系統首次檢核時已符合 +2x ETF 出場條件。"
        "今日僅提醒，**不需下單**。"
    )
    embed.add_field(
        name="已觸發條件",
        value=_safe("\n".join(f"• {r}" for r in reasons)),
        inline=False,
    )
    embed.add_field(
        name="後續處理",
        value=(
            "下一個交易日若仍符合任一條件，才會推播出場指示卡。\n"
            "期間若 HY OAS 節流升至警戒以上，仍會立即推播出場卡。"
        ),
        inline=False,
    )
    embed.set_footer(text="顧問提醒，本卡不含任何下單指示")
    return embed
