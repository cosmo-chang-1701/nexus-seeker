"""巨觀環境掃描與宏觀逃頂（流動性狀態＋逃頂評分）Embed 建構函式。"""

import discord

from datetime import datetime, timezone
from typing import Any, List, Optional

from cogs.embed_builders._ansi_utils import (
    _pad_string,
    _positive_float_or_none,
    _to_float_or_none,
    _truncate_with_boundary,
    fmt_or_dash,
)
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders._embed_helpers import (
    _add_ansi_field_safely,
    _ansi_tree_lines,
    _safe_embed_codeblock_value,
    _safe_embed_field_value,
    fedwatch_source_note,
)


def create_macro_scan_embed(
    macro_data: dict, alerts: Optional[List[Any]] = None
) -> discord.Embed:
    """建立巨觀環境與隔夜市場掃描 Embed (繁體中文)"""
    base_color = discord.Color.red() if alerts else discord.Color.blue()

    # 指數／殖利率水位不可能 <= 0；舊上游以 0.0 代表缺值，一併視為缺失
    dxy = _positive_float_or_none(macro_data.get("dxy"))
    tnx = _positive_float_or_none(macro_data.get("tnx"))
    # 2Y／利差來自已儲存的 FRED 觀測，缺值僅顯示 `--`，不影響降級判定
    us2y = _positive_float_or_none(macro_data.get("us2y"))
    spread = _to_float_or_none(macro_data.get("curve_spread"))
    from market_analysis.analyst_runners.macro_runner import format_obs_date

    us2y_md = format_obs_date(macro_data.get("us2y_date")) if us2y is not None else ""
    curve_md = (
        format_obs_date(macro_data.get("curve_date")) if spread is not None else ""
    )
    us2y_label = f"US2Y {us2y_md} 2Y" if us2y_md else "US2Y 2Y 公債"
    vix = _positive_float_or_none(macro_data.get("vix"))
    tnx_change = _to_float_or_none(macro_data.get("tnx_change_bps"))
    vix_change = _to_float_or_none(macro_data.get("vix_change"))
    degraded = dxy is None or tnx is None or vix is None
    embed = NexusEmbed(
        title="🌍 巨觀環境與隔夜市場掃描 (Macro Scan)"
        + (" [降級模式]" if degraded else ""),
        color=base_color,
        timestamp=datetime.now(timezone.utc),
    )

    # Consolidate into monospace table；VIX 缺值時不做燈號判斷
    if vix is None:
        vix_emoji = "--"
    else:
        vix_emoji = "🔥" if vix > 25 else ("⚠️" if vix > 20 else "🟢")

    lines = ["```ansi"]
    headers = ["指標", "數值", "變動 / 備註"]
    widths = [14, 8, 18]
    lines.append(
        " | ".join(
            _pad_string(h, w, "left" if i == 0 else "right")
            for i, (h, w) in enumerate(zip(headers, widths))
        )
    )
    lines.append("-" * (sum(widths) + 3 * (len(widths) - 1)))

    # 1. DXY
    lines.append(
        f"{_pad_string('DXY 美元指數', widths[0])} | {_pad_string(fmt_or_dash(dxy), widths[1], 'right')} | {_pad_string('-', widths[2], 'right')}"
    )
    # 2. TNX
    lines.append(
        f"{_pad_string('TNX 10Y 公債', widths[0])} | {_pad_string(fmt_or_dash(tnx, '.2f', suffix='%', placeholder='--%'), widths[1], 'right')} | {_pad_string(fmt_or_dash(tnx_change, '+.1f', suffix=' bps'), widths[2], 'right')}"
    )
    # 3. US2Y
    lines.append(
        f"{_pad_string(us2y_label, widths[0])} | {_pad_string(fmt_or_dash(us2y, '.2f', suffix='%', placeholder='--%'), widths[1], 'right')} | {_pad_string((curve_md + ' ' if curve_md else '') + '利差 ' + fmt_or_dash(spread, '+.2f', suffix='%', placeholder='--%'), widths[2], 'right')}"
    )
    # 4. VIX
    if vix is None:
        vix_color_start = "\u001b[1;30m"
    else:
        vix_color_start = (
            "\u001b[0;31m"
            if vix > 25
            else ("\u001b[0;33m" if vix > 20 else "\u001b[0;32m")
        )
    vix_change_str = fmt_or_dash(vix_change, "+.2f")
    vix_note = f"{vix_change_str} ({vix_emoji})"
    vix_note_colored = f"{vix_color_start}{vix_change_str}\u001b[0m ({vix_emoji})"
    vix_val_str = fmt_or_dash(vix)
    lines.append(
        f"{_pad_string('VIX 恐慌指數', widths[0])} | {_pad_string(vix_val_str, widths[1], 'right')} | {_pad_string(vix_note, widths[2], 'right').replace(vix_note, vix_note_colored)}"
    )
    lines.append("```")

    embed.add_field(name="🌍 巨觀數據指標", value="\n".join(lines), inline=False)

    # 結論與警示
    if alerts:
        alert_text = "\n".join([f"• {a}" for a in alerts])
        embed.add_field(
            name="🚨 風險警示 (Macro Alerts)", value=alert_text, inline=False
        )
    elif degraded:
        # 缺值時不得宣稱「全數合規」
        embed.add_field(
            name="⚠️ 巨觀狀態",
            value="部分總經數據缺失（以 `--` 標示），無法判定巨觀狀態，請稍後重試。",
            inline=False,
        )
    else:
        from market_analysis.analyst_runners.macro_runner import (
            build_macro_healthy_status,
        )

        macro_status_text = build_macro_healthy_status(macro_data)
        embed.add_field(
            name="✅ 巨觀狀態",
            value=macro_status_text,
            inline=False,
        )

    embed.set_footer(text="Global Macro Intelligence")
    return embed


def _canonical_factor_key(name: str) -> str:
    """將多因子監測與逃頂評分中的同一指標歸一化，避免重複顯示。"""
    upper = name.upper()
    if "FEDWATCH" in upper or "FOMC" in upper:
        return "fedwatch"
    if "VIX" in upper or "VTS" in upper or "恐慌期限" in name:
        return "vts"
    if "SPY GEX" in upper or "大盤微觀" in name:
        return "spy_gex"
    if "CPI" in upper or "WTI" in upper or "通膨" in name:
        return "cpi_wti"
    if "FEAR & GREED" in upper or "F&G" in upper or "市場情緒" in name:
        return "fear_greed"
    if "衛星持倉" in name:
        return "satellite_euphoria"
    return name.strip().lower()


def _summarize_escape_factor_counts(factors: list[tuple[str, str]]) -> str:
    """統計逃頂因子的觸發、常態與資料不足項數（不重複列出因子明細）。"""
    triggered = 0
    normal = 0
    unknown = 0
    for _name, val in factors:
        if "🚨" in val or "⚠️" in val:
            triggered += 1
        elif "🟢" in val:
            normal += 1
        else:
            unknown += 1
    parts: list[str] = [f"🚨 觸發 {triggered} 項", f"🟢 常態 {normal} 項"]
    if unknown:
        parts.append(f"⚪ 資料不足 {unknown} 項")
    return f"因子統計：{'｜'.join(parts)}（共 {len(factors)} 項）"


def create_fomc_escape_window_embed(
    direction: str,
    reason: str,
    is_fallback: bool = False,
    tier_title: str | None = None,
    tactical_directive: str | None = None,
    factors_summary: list[tuple[str, str]] | None = None,
    top_escape_score: int | None = None,
    top_escape_tier: str | None = None,
    top_escape_factors: list[tuple[str, str]] | None = None,
    fedwatch_source: str | None = None,
    prob_stale: bool = False,
) -> discord.Embed:
    """建立宏觀流動性狀態與逃頂評分 Embed (繁體中文)

    direction 為流動性狀態：收縮（紅）／寬鬆（綠）／均衡（金）。
    """
    if direction == "收縮":
        color = discord.Color.red()
    elif direction == "寬鬆":
        color = discord.Color.green()
    else:
        color = discord.Color.gold()

    title_text = "🧭 宏觀逃頂：總經流動性狀態與逃頂評分 (Macro Escape Matrix)"
    if is_fallback:
        title_text += " [歷史快取/備援]"
    if prob_stale:
        title_text += " [資料過期]"
    embed = NexusEmbed(title=title_text, color=color)

    # 1. 矩陣狀態
    if tier_title:
        embed.add_field(
            name="🧭 宏觀流動性狀態",
            value=_safe_embed_field_value(f"**{tier_title}**", "⚪ 未知狀態"),
            inline=False,
        )

    # 2. 多因子看板 (ANSI format)：合併監測因子與逃頂獨有因子，每項僅呈現一次
    merged_factors: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for name, val in (factors_summary or []) + (top_escape_factors or []):
        key = _canonical_factor_key(name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged_factors.append((name, val))

    if merged_factors:
        factor_rows: list[str] = [
            _truncate_with_boundary(
                f"{name.replace('**', '')}: {val.replace('**', '')}", 900
            )
            for name, val in merged_factors
        ]
        tree_lines = _ansi_tree_lines(factor_rows)
        source_note = fedwatch_source_note(fedwatch_source)
        if source_note:
            tree_lines.extend(["", f" {source_note.replace('**', '')}"])
        _add_ansi_field_safely(embed, "📊 多因子監測結果", tree_lines)

    # 3. 宏觀逃頂綜合評分 (Top-Escape Composite Score)：使用獨立前綴 🛡️，僅顯示分級總分與摘要計數
    if top_escape_tier is not None:
        score_text = (
            f"{top_escape_score} 分" if top_escape_score is not None else "-- 分"
        )
        score_rows: list[str] = [
            _truncate_with_boundary(
                f"{top_escape_tier.replace('**', '')} (綜合 {score_text})", 900
            )
        ]
        if top_escape_factors:
            score_rows.append(_summarize_escape_factor_counts(top_escape_factors))
        _add_ansi_field_safely(
            embed,
            "🛡️ 宏觀逃頂綜合評分 (Top-Escape Composite Score)",
            _ansi_tree_lines(score_rows),
        )

    if tactical_directive:
        clean_directive = tactical_directive.replace("**", "").strip()
        embed.add_field(
            name="🎯 戰術行動指引",
            value=_safe_embed_codeblock_value(
                f"└─ {clean_directive}", "└─ 暫無戰術行動指引", lang="ansi"
            ),
            inline=False,
        )

    clean_reason = reason.replace("**", "").strip()
    embed.add_field(
        name="💡 推演邏輯與風控分析",
        value=_safe_embed_codeblock_value(
            f"└─ {clean_reason}", "└─ 暫無推演分析", lang="ansi"
        ),
        inline=False,
    )

    embed.set_footer(text="Risk Engine | 宏觀流動性狀態與逃頂評分")
    return embed
