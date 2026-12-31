"""Report-type Discord embed builders for Nexus Seeker.

This module groups all report-oriented embed construction functions, including:
- Portfolio risk settlement reports (create_portfolio_report_embed)
- Virtual Trading Room (VTR) performance stats (build_vtr_stats_embed)
- Quantitative scan reports (build_scan_report)
- Davis Double Play detection reports (create_ddp_embed)
- Cheap volatility detection alerts (create_volatility_embed)
- Hedge effectiveness analysis fields (build_hedge_analysis_field)
- AI-generated post-market analysis (create_ai_analysis_embed)
- Next-day strategy reports (create_next_day_strategy_embed)

All embed rendering logic is centralized here; callers should only supply
pre-assembled data dicts / lists and receive a ready-to-send discord.Embed.
"""

from typing import Any
import discord
from cogs.embed_builders._core import NexusEmbed
import logging
import re

from datetime import date, datetime, timezone
from typing import List, Dict, Optional, Tuple

from market_analysis import ddp_rules
from market_analysis.hy_oas_throttle import (
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
)
from market_analysis.option_expiry_calendar import get_special_settlement_info

from cogs.embed_builders._ansi_utils import (
    _clean_ansi,
    _is_correlation_report_marker,
    _chunk_text_blocks,
    _truncate_with_boundary,
    _safe_float,
    _to_float_or_none,
    fmt_or_dash,
    _pad_string,
    _format_macro_report_ansi,
)
from cogs.embed_builders._embed_helpers import (
    _ANSI_0,
    _ANSI_G,
    _ANSI_W,
    _add_ansi_field_safely,
    _ansi_tree_lines,
    _safe_embed_field_value,
    _safe_embed_codeblock_value,
    _build_watchlist_style_panel,
    _report_embed_color,
    _parse_ai_report_sections,
    _parse_and_format_positions_table,
    format_runway_lines,
    get_ema_signal_ui,
)

logger = logging.getLogger(__name__)


def _prepend_hy_oas_description(
    description: str, hy_oas_state: Optional[HyOasState]
) -> str:
    if hy_oas_state is None:
        return description
    head_parts = [format_hy_oas_status_line(hy_oas_state)]
    flags = format_hy_oas_action_flags(hy_oas_state)
    if flags:
        head_parts.append(f"動作旗標：{'／'.join(flags)}")
    return "\n".join(head_parts) + f"\n{description}"


def create_portfolio_report_embed(  # type: ignore
    report_lines: Any,
    hedge_analysis: Any = None,
    runway: Any = None,
    runway_stale: bool = False,
    report_date: Optional[date | str] = None,
    hy_oas_state: Optional[HyOasState] = None,
):
    """將盤後持倉結算資料渲染為欄位化、ANSI 友善的結算報告。"""
    special_info = get_special_settlement_info(report_date)
    if not report_lines:
        empty_desc = (
            "```ansi\n 📅 系統狀態: 無持倉資料\n └─ 目前無持倉部位，亦無風險數據。\n```"
        )
        if special_info is not None:
            empty_desc = f"{empty_desc}\n🏷️ {special_info.formatted_label}"
        empty_desc = _prepend_hy_oas_description(empty_desc, hy_oas_state)
        embed = NexusEmbed(
            title="📊 Nexus Seeker 盤後風險結算報告",
            description=empty_desc,
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="盤後風險結算報告")
        return embed

    correlation_text: Optional[str] = None
    macro_text = "目前無宏觀風險數據。"
    correlation_index = -1
    for i, line in enumerate(report_lines):
        if _is_correlation_report_marker(line):
            correlation_index = i
            break
    if correlation_index != -1:
        correlation_text = "\n".join(
            line.strip() for line in report_lines[correlation_index:] if line.strip()
        )
    head_lines = (
        report_lines[:correlation_index] if correlation_index != -1 else report_lines
    )
    positions_list: List[str] = []
    macro_lines: List[str] = []
    for line in head_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if "成本:" in stripped and "動作:" in stripped:
            positions_list.append(stripped)
        else:
            macro_lines.append(stripped)
    if macro_lines:
        macro_text = "\n".join(macro_lines)

    runway_lines = format_runway_lines(runway, stale=runway_stale)
    positions_text = (
        _parse_and_format_positions_table(positions_list, runway_lines)
        if positions_list
        else "目前無持倉部位。"
    )

    summary_text = ""
    table_part = positions_text
    if "財務摘要 (Financial Summary)" in positions_text:
        table_part, tail = positions_text.split("財務摘要 (Financial Summary)", 1)
        summary_text = f"財務摘要 (Financial Summary){tail}"

    debit_cost_val = "$0.00 USD"
    credit_cash_val = "$0.00 USD"
    pnl_val_str = "$0.00 USD"
    extra_fin_lines: List[str] = []
    if summary_text:
        for sline in summary_text.split("\n"):
            sline = sline.strip()
            if "缺現價" in sline or "零 bid" in sline:
                cleaned = sline.replace("`*`", "").replace("`", "")
                cleaned = cleaned.replace("**", "").lstrip("* ").strip()
                if cleaned:
                    extra_fin_lines.append(f" • {cleaned}")
        debit_match = re.search(r"Debit Cost.*:\s*(.*)", summary_text)
        credit_match = re.search(r"Credit Cash.*:\s*(.*)", summary_text)
        pnl_match = re.search(r"Unrealized PnL.*:\s*(.*)", summary_text)
        if debit_match:
            debit_cost_val = _clean_ansi(debit_match.group(1).strip())
        if credit_match:
            credit_cash_val = _clean_ansi(credit_match.group(1).strip())
        if pnl_match:
            pnl_val_str = _clean_ansi(pnl_match.group(1).strip())

    embed_color = _report_embed_color(macro_text)
    description = "由 Nexus Seeker 風險引擎生成之每日持倉結算與風險控管摘要。"
    if special_info is not None:
        description = f"{description}\n🏷️ {special_info.formatted_label}"
    description = _prepend_hy_oas_description(description, hy_oas_state)
    embed = NexusEmbed(
        title="📊 Nexus Seeker 盤後風險結算報告",
        description=description,
        color=embed_color,
        timestamp=datetime.now(timezone.utc),
    )

    _add_ansi_field_safely(
        embed,
        "🏁 提領跑道 (Withdrawal Runway)",
        _ansi_tree_lines([f"{_ANSI_W}{ln}{_ANSI_0}" for ln in runway_lines]),
    )

    # 1. 資金與實質暴露 (Financial Summary) 獨立欄位
    debit_cost_clean = debit_cost_val.replace("`", "").replace("**", "").strip()
    credit_cash_clean = credit_cash_val.replace("`", "").replace("**", "").strip()
    pnl_val_clean = pnl_val_str.replace("`", "").replace("**", "").strip()

    pnl_num = 0.0
    pnl_num_match = re.search(r"([+-]?)\s*\$\s*([\d,]+(?:\.\d+)?)", pnl_val_clean)
    if pnl_num_match:
        pnl_num = float(pnl_num_match.group(2).replace(",", ""))
        if pnl_num_match.group(1) == "-":
            pnl_num = -pnl_num
    pnl_color = (
        "\u001b[1;32m"
        if pnl_num > 0
        else "\u001b[1;31m"
        if pnl_num < 0
        else "\u001b[1;37m"
    )

    financial_lines = [
        f" • 實質暴露 (Debit Cost)   : {debit_cost_clean}",
        f" • 收取權利金 (Credit Cash) : {credit_cash_clean}",
        f" • 未實現損益 (Unrealized PnL): {pnl_color}{pnl_val_clean}\u001b[0m",
        *extra_fin_lines,
    ]
    embed.add_field(
        name="💰 資金與實質暴露 (Financial Summary)",
        value=_safe_embed_codeblock_value(
            "\n".join(financial_lines), " • 無財務暴露數據。", lang="ansi"
        ),
        inline=False,
    )

    # 2. 持倉區塊：維持 ANSI 呈現與欄位 chunking（單一 embed 模式）
    if positions_list and table_part.strip():
        blocks = [b.strip() for b in table_part.strip().split("\n\n") if b.strip()]
        transformed_blocks = []
        for block in blocks:
            lines = [line.strip() for line in block.split("\n") if line.strip()]
            if not lines:
                continue

            heading = lines[0].replace("**", "").replace("🔹 ", "").strip()
            heading_colored = f"\u001b[1;36m{heading}\u001b[0m"

            ansi_lines = [f" {heading_colored}"]
            for raw_line in lines[1:]:
                clean_line = re.sub(r"^[\-\*\•\s]+", "", raw_line).strip()
                clean_line = clean_line.replace("`", "").replace("*", "")
                ansi_lines.append(f" • {clean_line}")
            transformed_blocks.append("\n".join(ansi_lines))

        chunks = _chunk_text_blocks(transformed_blocks, max_len=1000)
        for i, chunk in enumerate(chunks):
            field_name = (
                f"📊 持倉明細 (Positions) ({i + 1}/{len(chunks)})"
                if len(chunks) > 1
                else "📊 持倉明細 (Positions)"
            )
            embed.add_field(
                name=field_name,
                value=_safe_embed_codeblock_value(
                    chunk, " • 目前無持倉部位。", lang="ansi"
                ),
                inline=False,
            )
    else:
        embed.add_field(
            name="📊 持倉明細 (Positions)",
            value="```ansi\n • 目前無持倉部位。\n```",
            inline=False,
        )

    # 3. 🌐 【宏觀風險與資金水位報告】
    macro_formatted = _format_macro_report_ansi(macro_text)
    macro_chunks = _chunk_text_blocks([macro_formatted], max_len=1000)
    for i, chunk in enumerate(macro_chunks):
        field_name = (
            f"🌐 【宏觀風險與資金水位報告】 ({i + 1}/{len(macro_chunks)})"
            if len(macro_chunks) > 1
            else "🌐 【宏觀風險與資金水位報告】"
        )
        embed.add_field(
            name=field_name,
            value=_safe_embed_codeblock_value(
                chunk, " • 目前無宏觀風險數據。", lang="ansi"
            ),
            inline=False,
        )

    # 3b. 🕸️ 【非系統性集中風險 (板塊連動性)】
    if correlation_text:
        correlation_formatted = _format_macro_report_ansi(correlation_text)
        correlation_chunks = _chunk_text_blocks([correlation_formatted], max_len=1000)
        for i, chunk in enumerate(correlation_chunks):
            field_name = (
                f"🕸️ 【非系統性集中風險 (板塊連動性)】 ({i + 1}/{len(correlation_chunks)})"
                if len(correlation_chunks) > 1
                else "🕸️ 【非系統性集中風險 (板塊連動性)】"
            )
            embed.add_field(
                name=field_name,
                value=_safe_embed_codeblock_value(
                    chunk, " • 目前無板塊相關性數據。", lang="ansi"
                ),
                inline=False,
            )

    # 4. 🛡️ 對沖績效歸因 (Hedge Attribution) [Dynamic Gating]
    if isinstance(hedge_analysis, dict) and hedge_analysis:
        ha_net_pnl = _safe_float(hedge_analysis.get("net_pnl"), 0.0)
        ha_alpha_pnl = _safe_float(hedge_analysis.get("alpha_contribution"), 0.0)
        ha_hedge_pnl = _safe_float(hedge_analysis.get("hedge_contribution"), 0.0)
        ha_effectiveness = _safe_float(hedge_analysis.get("effectiveness"), 0.0)
        ha_hedge_ratio = _safe_float(hedge_analysis.get("hedge_ratio"), 0.0)
        ha_status = str(hedge_analysis.get("status") or "OPTIMAL")
        ha_dynamic_tau = hedge_analysis.get("dynamic_tau")
        ha_unpriced = int(_safe_float(hedge_analysis.get("unpriced_count"), 0.0))
        ha_uncosted = int(_safe_float(hedge_analysis.get("uncosted_count"), 0.0))

        has_active_hedge = (
            ha_hedge_ratio > 0.0
            or ha_hedge_pnl != 0.0
            or bool(hedge_analysis.get("has_hedge"))
        )

        hedge_lines: List[str] = []
        if has_active_hedge:
            status_desc = {
                "OPTIMAL": "OPTIMAL (對沖結構健康)",
                "OVER_HEDGED": "OVER_HEDGED (過度對沖/拖累Alpha)",
                "UNDER_HEDGED": "UNDER_HEDGED (對沖不足/需防下行)",
            }.get(ha_status, ha_status)
            ha_status_color = (
                "\033[1;32m"
                if ha_status == "OPTIMAL"
                else "\033[1;33m"
                if ha_status == "OVER_HEDGED"
                else "\033[1;31m"
            )
            ha_alpha_color = "\033[1;32m" if ha_alpha_pnl >= 0 else "\033[1;31m"
            ha_hedge_color = "\033[1;32m" if ha_hedge_pnl >= 0 else "\033[1;31m"
            ha_net_color = "\033[1;32m" if ha_net_pnl >= 0 else "\033[1;31m"
            hedge_lines = [
                f" Alpha 選股 PnL   : {ha_alpha_color}${ha_alpha_pnl:+,.2f}\033[0m",
                f" 對沖避險 PnL     : {ha_hedge_color}${ha_hedge_pnl:+,.2f}\033[0m",
                f" 淨損益 (Net PnL)  : {ha_net_color}${ha_net_pnl:+,.2f}\033[0m",
                " --------------------------------------------------",
                f" 對沖比率 (Hedge Ratio)  : {ha_hedge_ratio:.2%}",
                f" 對沖有效性 (Effectiveness): {ha_effectiveness * 100:.1f}%",
                f" 對沖狀態 : {ha_status_color}{status_desc}\033[0m",
            ]
            if ha_dynamic_tau is not None:
                hedge_lines.append(
                    f" 動態 Tau (τ)      : {_safe_float(ha_dynamic_tau, 0.0):.4f}"
                )
        if ha_unpriced > 0:
            hedge_lines.append(f" ⚠️ {ha_unpriced} 筆缺報價，未計入損益")
        if ha_uncosted > 0:
            hedge_lines.append(f" ℹ️ {ha_uncosted} 筆現貨未填成本，未計入損益")

        if hedge_lines:
            embed.add_field(
                name="🛡️ 對沖績效歸因（真實部位・建倉至今累計）",
                value=_safe_embed_codeblock_value(
                    "\n".join(hedge_lines), " • 暫無對沖績效數據。", lang="ansi"
                ),
                inline=False,
            )

    embed.set_footer(text="盤後風險結算報告")
    return embed


def build_vtr_stats_embed(
    user_name: str,
    stats: dict,
    attribution_lines: Optional[List[str]] = None,
    downside_fields: Optional[List[Tuple[str, str, bool]]] = None,
) -> discord.Embed:
    """
    建構 VTR 績效統計 Embed 面板，含對沖效能歸因。
    """
    # 根據勝率決定顏色
    win_rate = stats.get("win_rate", 0)
    if win_rate >= 60:
        color = discord.Color.green()  # 綠色 (Success)
        status_icon = "🟢"
    elif win_rate >= 40:
        color = discord.Color.gold()  # 黃色 (Warning)
        status_icon = "🟡"
    else:
        color = discord.Color.red()  # 紅色 (Danger)
        status_icon = "🔴"

    embed = NexusEmbed(
        title="📈 Nexus Seeker | 虛擬交易室 (VTR) 績效總結",
        description=f"{status_icon} 使用者: **{user_name}** 的系統歸因分析",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    # 績效統計指標 table
    pnl = stats.get("total_pnl", 0.0)
    pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"
    avg_pnl = stats.get("avg_pnl", 0.0)
    avg_pnl_str = f"+${avg_pnl:.2f}" if avg_pnl >= 0 else f"-${abs(avg_pnl):.2f}"

    if win_rate >= 60:
        win_color = "\033[0;32m"
    elif win_rate >= 40:
        win_color = "\033[0;33m"
    else:
        win_color = "\033[0;31m"

    pnl_color = "\033[0;32m" if pnl >= 0 else "\033[0;31m"
    avg_pnl_color = "\033[0;32m" if avg_pnl >= 0 else "\033[0;31m"

    vtr_lines = ["```ansi"]
    headers = ["績效指標", "數據值"]
    widths = [14, 18]
    vtr_lines.append(" | ".join(_pad_string(h, w) for h, w in zip(headers, widths)))
    vtr_lines.append("-" * (sum(widths) + 3))

    vtr_lines.append(
        f"{_pad_string('總結算次數', widths[0])} | {_pad_string(str(stats.get('total_trades', 0)), widths[1])}"
    )

    win_rate_val = f"{win_rate}%"
    vtr_lines.append(
        f"{_pad_string('勝率', widths[0])} | {_pad_string(win_rate_val, widths[1]).replace(win_rate_val, f'{win_color}{win_rate_val}\033[0m')}"
    )

    vtr_lines.append(
        f"{_pad_string('累計總損益', widths[0])} | {_pad_string(pnl_str, widths[1]).replace(pnl_str, f'{pnl_color}{pnl_str}\033[0m')}"
    )

    vtr_lines.append(
        f"{_pad_string('平均單筆損益', widths[0])} | {_pad_string(avg_pnl_str, widths[1]).replace(avg_pnl_str, f'{avg_pnl_color}{avg_pnl_str}\033[0m')}"
    )
    vtr_lines.append("```")

    embed.add_field(name="📊 VTR 績效指標", value="\n".join(vtr_lines), inline=False)

    # 對沖歸因報告
    if attribution_lines:
        attr_text = "\n".join(attribution_lines)
        attr_text = _truncate_with_boundary(attr_text, 1024)
        embed.add_field(name="🛡️ 對沖效能與自我進化", value=attr_text, inline=False)

    # 真實投組的下行風險快照（Sortino 為主、MDD / CVaR 為輔），與 VTR 虛擬績效對照
    for name, value, inline in downside_fields or []:
        embed.add_field(name=name, value=value, inline=inline)

    embed.set_footer(text="Sandbox Engine | 數據包含已平倉之虛擬部位")

    return embed


def build_scan_report(result: Dict[str, Any]) -> Any:
    """
    量化掃描報告Embed，整合 Greeks, NRO 與 EMA 訊號。
    """
    ai_decision = result.get("ai_decision", "SKIP")
    color = (
        discord.Color.green()
        if ai_decision == "APPROVE"
        else (discord.Color.red() if ai_decision == "VETO" else discord.Color.blue())
    )

    embed = NexusEmbed(
        title=f"📡 量化掃描報告: {result['symbol']}",
        description=f"策略: `{result.get('strategy', 'N/A')}` | 履約價: `${result.get('strike', 'N/A')}` | 到期日: `{result.get('target_date', 'N/A')}`",
        color=color,
    )

    # 1. Greeks 區塊 (從 result 中提取)
    g_delta = result.get("delta")
    g_theta = result.get("theta")
    g_gamma = result.get("gamma")
    g_iv = result.get("iv")

    greeks_lines = ["```ansi"]
    g_headers = ["希臘字母", "數據值"]
    g_widths = [14, 18]
    greeks_lines.append(
        " | ".join(_pad_string(h, w) for h, w in zip(g_headers, g_widths))
    )
    greeks_lines.append("-" * (sum(g_widths) + 3))

    greeks_lines.append(
        f"{_pad_string('Delta', g_widths[0])} | {_pad_string(fmt_or_dash(g_delta, '+.3f'), g_widths[1])}"
    )
    greeks_lines.append(
        f"{_pad_string('Theta', g_widths[0])} | {_pad_string(fmt_or_dash(g_theta, '+.4f'), g_widths[1])}"
    )
    greeks_lines.append(
        f"{_pad_string('Gamma', g_widths[0])} | {_pad_string(fmt_or_dash(g_gamma, '+.6f'), g_widths[1])}"
    )
    greeks_lines.append(
        f"{_pad_string('IV (隱含波動率)', g_widths[0])} | {_pad_string(fmt_or_dash(g_iv, '.1%', placeholder='--%'), g_widths[1])}"
    )
    greeks_lines.append("```")
    greeks_info = "\n".join(greeks_lines)
    embed.add_field(name="🧬 Greeks 希臘字母", value=greeks_info, inline=False)

    # 2. NRO 風控區塊
    safe_qty = result.get("safe_qty", 0)
    projected = _to_float_or_none(result.get("projected_exposure_pct"))
    risk_limit = _to_float_or_none(result.get("risk_limit", 15.0))

    # 曝險或紅線缺值時不做超限判定（不上紅／綠）
    if projected is None or risk_limit is None:
        proj_color = "\033[1;30m"
    else:
        proj_color = "\033[0;31m" if projected > risk_limit else "\033[0;32m"
    proj_str = fmt_or_dash(projected, "+.1f", suffix="%", placeholder="--%")

    nro_lines = ["```ansi"]
    n_headers = ["風控項目", "數據值"]
    n_widths = [14, 18]
    nro_lines.append(" | ".join(_pad_string(h, w) for h, w in zip(n_headers, n_widths)))
    nro_lines.append("-" * (sum(n_widths) + 3))

    nro_lines.append(
        f"{_pad_string('建議口數', n_widths[0])} | {_pad_string(f'{safe_qty} 口', n_widths[1])}"
    )
    nro_lines.append(
        f"{_pad_string('預期總曝險', n_widths[0])} | {_pad_string(proj_str, n_widths[1]).replace(proj_str, f'{proj_color}{proj_str}\033[0m')}"
    )
    nro_lines.append(
        f"{_pad_string('曝險風控紅線', n_widths[0])} | {_pad_string(fmt_or_dash(risk_limit, '.1f', suffix='%', placeholder='--%'), n_widths[1])}"
    )
    nro_lines.append("```")
    nro_info = "\n".join(nro_lines)
    embed.add_field(name="🛡️ NRO 風控判定", value=nro_info, inline=False)

    # 3. 🚀 整合 EMA 訊號區塊
    ema_lines = get_ema_signal_ui(result.get("ema_signals", []), ansi=True)
    _add_ansi_field_safely(embed, "📈 趨勢與指標動態", ema_lines)

    # 4. 加上宏觀背景燈號 (VIX/Oil)
    vix = _to_float_or_none(result.get("macro_vix", result.get("vix")))
    oil = _to_float_or_none(result.get("macro_oil", result.get("oil")))
    if vix is None:
        vix_status = "⚪"
    else:
        vix_status = "🔴" if vix > 25 else "🟢"
    vix_text = "--" if vix is None else f"{vix:g}"
    oil_text = fmt_or_dash(oil, "g", prefix="$")

    embed.set_footer(
        text=f"環境感知: VIX {vix_text} {vix_status} | WTI {oil_text} | 基準 SPY: {fmt_or_dash(result.get('spy_price'), '.1f', prefix='$')}"
    )

    return embed


_DDP_MISSING = "資料不足"
_DDP_BAR_WIDTH = 12
_DDP_WIDTHS = (24, 20)
_DDP_RISK_UNKNOWN = "風控狀態未知"
_DDP_LOCKED_NOTICE = "封鎖期間不得進場。"
_DDP_GUIDANCE_WATCHLIST = (
    "後續路由：交估值框架做 Reverse DCF 錯殺檢驗（對應第 0 段 A），禁直接追價。"
)
_DDP_GUIDANCE_ACTIONABLE = (
    "後續路由：下單前須通過微觀硬鎖（DTE >= 5 牆體／遠期 Max Pain／財報鎖）。"
)


def _draw_pe_rank_bar(rank: float) -> str:
    """P/E 分位長條；格位與分位門檻同源（pe_bar_position）。"""
    pos = ddp_rules.pe_bar_position(rank, _DDP_BAR_WIDTH)
    bar = "=" * pos + "o" + "-" * (_DDP_BAR_WIDTH - 1 - pos)
    return f"Low [{bar}] High"


def _ddp_signed_pct(ratio: Optional[float]) -> str:
    """小數比率轉帶正負號的百分比；缺值顯示資料不足。"""
    if ratio is None:
        return _DDP_MISSING
    return fmt_or_dash(ratio * 100, "+.1f", suffix="%", placeholder=_DDP_MISSING)


def _ddp_row(label: str, value: str, color: str = "") -> str:
    cell = _pad_string(value, _DDP_WIDTHS[1])
    if color:
        cell = cell.replace(value, f"{color}{value}\033[0m")
    return f"{_pad_string(label, _DDP_WIDTHS[0])} | {cell}"


def _ddp_lock_reasons(lock: Optional[ddp_rules.DdpEntryLock]) -> List[str]:
    if lock is None:
        return [_DDP_RISK_UNKNOWN]
    reasons = list(lock.reasons)
    if not reasons:
        if lock.account_blocked:
            reasons.append("帳戶風控封鎖")
        if lock.regime_c:
            reasons.append("大盤體制 C")
    if lock.unknown:
        reasons.append(_DDP_RISK_UNKNOWN)
    return reasons


def _ddp_metric_table(report: Dict[str, Any]) -> str:
    curr_pe = _to_float_or_none(report.get("current_pe"))
    pe_mean = _to_float_or_none(report.get("pe_mean_3y"))
    rank = _to_float_or_none(report.get("pe_percentile_rank"))
    growth = _to_float_or_none(report.get("eps_growth"))
    fwd_growth = _to_float_or_none(report.get("forward_eps_growth"))
    fwd_pe = _to_float_or_none(report.get("forward_pe"))
    peg = _to_float_or_none(report.get("peg"))
    score = _to_float_or_none(report.get("confidence_score"))

    lines = ["```ansi"]
    lines.append(_ddp_row("DDP 量化指標", "數據值"))
    lines.append("-" * (sum(_DDP_WIDTHS) + 3))

    lines.append(_ddp_row("估值口徑", str(report.get("pe_basis") or _DDP_MISSING)))
    lines.append(
        _ddp_row("當前 P/E", fmt_or_dash(curr_pe, ".2f", placeholder=_DDP_MISSING))
    )
    lines.append(
        _ddp_row(
            "3 年 P/E 中位數 (3Y)",
            fmt_or_dash(pe_mean, ".2f", placeholder=_DDP_MISSING),
        )
    )
    lines.append(
        _ddp_row(
            "3 年 P/E 分位",
            fmt_or_dash(rank, ".0f", prefix="P", placeholder=_DDP_MISSING),
        )
    )

    # 本益比 <= 0（虧損）或中位數缺值時回歸空間無意義，不上色
    if curr_pe is None or pe_mean is None or curr_pe <= 0:
        lines.append(_ddp_row("本益比估值回歸空間", "N/A", "\033[1;30m"))
    else:
        upside = (pe_mean / curr_pe - 1) * 100
        upside_str = f"+{upside:.1f}%" if upside >= 0 else f"{upside:.1f}%"
        color = "\033[0;32m" if upside >= 0 else "\033[0;31m"
        lines.append(_ddp_row("本益比估值回歸空間", upside_str, color))

    lines.append(
        _ddp_row(
            "估值壓縮位階 (P/E Bar)",
            _DDP_MISSING if rank is None else _draw_pe_rank_bar(rank),
        )
    )

    peg_str = fmt_or_dash(peg, ".2f", placeholder=_DDP_MISSING)
    peg_result = ddp_rules.compute_peg(fwd_pe, fwd_growth)
    if peg is not None and peg_result is not None:
        peg_str = f"{peg_str}（{peg_result.label}）"
    lines.append(_ddp_row("PEG", peg_str))

    growth_str = _ddp_signed_pct(growth)
    basis = str(report.get("eps_yoy_basis") or "")
    if growth is not None and basis.startswith("淨利"):
        growth_str += "（淨利口徑）"
    elif growth is not None and basis.startswith("基本"):
        growth_str += "（基本 EPS）"
    growth_color = ""
    if growth is not None:
        growth_color = "\033[0;32m" if growth >= 0 else "\033[0;31m"
    lines.append(_ddp_row("歷史 EPS YoY", growth_str, growth_color))
    lines.append(_ddp_row("前瞻 EPS 成長率", _ddp_signed_pct(fwd_growth)))

    if score is None:
        lines.append(_ddp_row("DDP 信心評分", _DDP_MISSING))
    else:
        # 與 ACTIONABLE 門檻比較的是一位小數分數，不可四捨五入成整數
        color = (
            "\033[0;32m"
            if score >= 70
            else ("\033[0;33m" if score >= 50 else "\033[0;31m")
        )
        lines.append(_ddp_row("DDP 信心評分", f"{score:g}/100", color))

    if report.get("is_cyclical"):
        pb = fmt_or_dash(report.get("price_to_book"), ".2f", placeholder=_DDP_MISSING)
        pb_rank = _to_float_or_none(report.get("price_to_book_rank"))
        if pb_rank is not None:
            pb = f"{pb}（P{pb_rank:.0f}）"
        lines.append(_ddp_row("P/B（歷史位階）", pb))
        lines.append(
            _ddp_row(
                "EV/Sales（現值）",
                fmt_or_dash(report.get("ev_to_sales"), ".2f", placeholder=_DDP_MISSING),
            )
        )

    lines.append("```")
    return "\n".join(lines)


def _ddp_score_rows(report: Dict[str, Any]) -> List[str]:
    components: Dict[str, float] = report.get("score_components") or {}
    penalties: Dict[str, float] = report.get("penalties") or {}
    if not components:
        return []
    gains = "｜".join(
        f"{name} {round(value, 1):g}" for name, value in components.items()
    )
    if "結構" not in components:
        gains += "（前四項 ×100/85）"
    total = round(sum(penalties.values()), 1)
    deduction = f"{total:g}（明細見風險提示）" if penalties else "無"
    return [f"主要加分: {gains}", f"扣分合計: {deduction}"]


def _ddp_risk_rows(report: Dict[str, Any]) -> List[str]:
    rows = [str(warning) for warning in report.get("warnings") or []]
    penalties: Dict[str, float] = report.get("penalties") or {}
    rows += [f"扣分: {name} {value:g}" for name, value in penalties.items()]
    degraded = report.get("degraded_fields") or []
    if degraded:
        rows.append(f"資料降級: {'、'.join(str(item) for item in degraded)}")
    return rows


def _ddp_logic_rows(report: Dict[str, Any]) -> List[str]:
    growth = _to_float_or_none(report.get("eps_growth"))
    rank = _to_float_or_none(report.get("pe_percentile_rank"))
    rvol = _to_float_or_none(report.get("rvol"))
    growth_str = fmt_or_dash(
        None if growth is None else growth * 100,
        ".1f",
        suffix="%",
        placeholder=_DDP_MISSING,
    )
    rank_str = fmt_or_dash(rank, ".0f", prefix="P", placeholder=_DDP_MISSING)
    fwd_str = fmt_or_dash(report.get("forward_pe"), ".2f", placeholder=_DDP_MISSING)
    rvol_str = fmt_or_dash(rvol, ".2f", suffix="x", placeholder="")
    label = ddp_rules.rvol_label(rvol)
    return [
        f"1. 盈餘動能: 歷史 EPS YoY {_ANSI_W}{growth_str}{_ANSI_0}（門檻 >= 15%）。",
        f"2. 估值壓縮: TTM P/E 分位 {rank_str}（門檻 <= 25 分位）。",
        f"3. 前瞻預期: Forward P/E {_ANSI_W}{fwd_str}{_ANSI_0} > 0 且 < TTM P/E。",
        "4. 盈餘品質: 最新一季營業現金流 > 0。",
        "5. 動能確認: 營收成長加速"
        + (
            f" {_ANSI_G}(+營業利益率升){_ANSI_0}"
            if report.get("has_margin_bonus")
            else ""
        )
        + "。",
        "6. 市場資金: RVOL "
        + (f"{_ANSI_W}{rvol_str}{_ANSI_0} ({label})" if rvol_str else label)
        + "。",
    ]


def create_ddp_embed(
    report: Dict[str, Any], lock: Optional[ddp_rules.DdpEntryLock] = None
) -> discord.Embed:
    """建構 Davis Double Play (DDP) v2.0 Embed。

    分級只讀 report["tier"]（缺值視為觀察）。啟動卡僅在有傳入未鎖定的 lock 時出現，
    其餘 ACTIONABLE 一律為封鎖卡。
    """
    sym = report["symbol"]
    actionable = report.get("tier") == ddp_rules.ACTIONABLE
    locked = actionable and (lock is None or lock.locked)

    if locked:
        title = f"🔒 [系統封鎖中・僅供紀錄] 戴維斯雙擊啟動 (DDP) | {sym}"
        description = "訊號達 **啟動 (ACTIONABLE)** 等級，但進場狀態鎖生效，僅供紀錄。"
        color = discord.Color.orange()
    elif actionable:
        title = f"🚀 警報：Nexus 戴維斯雙擊啟動 (DDP) | {sym}"
        description = (
            "偵測到標的符合 **Davis Double Play (DDP)** 啟動條件："
            "基本面、估值壓縮與右側趨勢、量能、相對強弱同步成立。"
        )
        color = discord.Color.green()
    else:
        title = f"👀 觀察：Nexus 戴維斯雙擊觀察池 (DDP) | {sym}"
        description = "基本面與估值壓縮達標，尚未符合啟動條件，僅列入觀察。"
        color = discord.Color.blue()

    embed = NexusEmbed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    if locked:
        _add_ansi_field_safely(
            embed, "🔒 封鎖原因", _ansi_tree_lines(_ddp_lock_reasons(lock))
        )

    embed.add_field(
        name="📊 DDP 量化指標", value=_ddp_metric_table(report), inline=False
    )

    score_rows = _ddp_score_rows(report)
    if score_rows:
        _add_ansi_field_safely(embed, "🧮 評分摘要", _ansi_tree_lines(score_rows))

    risk_rows = _ddp_risk_rows(report)
    if risk_rows:
        _add_ansi_field_safely(embed, "⚠️ 風險提示", _ansi_tree_lines(risk_rows))

    _add_ansi_field_safely(
        embed, "🧐 量化篩選邏輯", _ansi_tree_lines(_ddp_logic_rows(report))
    )

    guidance = _DDP_GUIDANCE_ACTIONABLE if actionable else _DDP_GUIDANCE_WATCHLIST
    if locked:
        guidance = f"{_DDP_LOCKED_NOTICE}\n{guidance}"
    embed.add_field(name="🧭 下游指引", value=guidance, inline=False)

    embed.set_footer(text="Quantitative Research | 戴維斯雙擊引擎 v2.0")
    return embed


def create_volatility_embed(report: Dict[str, Any]) -> discord.Embed:
    """建構波動率優勢偵測 (Cheap Volatility) 預警 Embed"""
    sym = report["symbol"]
    price = report["price"]
    iv = report["iv"]
    iv_p = report["iv_p"]
    hv = report["hv"]
    status = report["status"]
    strategy = report["strategy"]
    trigger_logic = report["trigger_logic"]
    days_to_earnings = report["days_to_earnings"]
    stop_loss = report["stop_loss"]
    daily_theta = report["daily_theta"]
    runway_impact = report["runway_impact"]

    # 決定顏色 (Buy Signal = Green, Watchlist Alert = Yellow)
    color = discord.Color.green() if status == "波動率極低" else discord.Color.gold()

    embed = NexusEmbed(
        title=f"🚨 警報：Nexus 波動率優勢 (廉價選擇權) | {sym}",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    # Field 1: [Symbol] 戰略評估
    v1_headers = ["評估指標", "數據值"]
    v1_widths = [20, 20]
    val1_lines = ["```ansi"]
    val1_lines.append(
        " | ".join(_pad_string(h, w) for h, w in zip(v1_headers, v1_widths))
    )
    val1_lines.append("-" * (sum(v1_widths) + 3))
    val1_lines.append(
        f"{_pad_string('當前價格 (Price)', v1_widths[0])} | {_pad_string(f'${price:.2f}', v1_widths[1])}"
    )
    val1_lines.append(
        f"{_pad_string('IV / IV Rank', v1_widths[0])} | {_pad_string(f'{iv}% ({iv_p}%)', v1_widths[1])}"
    )
    val1_lines.append(
        f"{_pad_string('HV20 (20 日)', v1_widths[0])} | {_pad_string(f'{hv}%', v1_widths[1])}"
    )
    status_colored = (
        f"\033[0;32m{status}\033[0m"
        if status == "波動率極低"
        else f"\033[0;33m{status}\033[0m"
    )
    val1_lines.append(
        f"{_pad_string('目前狀態 (Status)', v1_widths[0])} | {_pad_string(status, v1_widths[1]).replace(status, status_colored)}"
    )
    val1_lines.append("```")
    val1 = "\n".join(val1_lines)
    embed.add_field(name=f"🔍 {sym} 戰略評估", value=val1, inline=False)

    # Field 2: 買入時機分析
    catalyst = (
        f"距離財報 {days_to_earnings} 天" if days_to_earnings <= 90 else "無近期財報"
    )
    val2_lines = ["```ansi"]
    val2_lines.append(f"建議策略 (Strategy): {strategy}")
    val2_lines.append(f"觸發邏輯 (Trigger) : {trigger_logic}")
    val2_lines.append(f"催化因子 (Catalyst): {catalyst}")
    val2_lines.append("```")
    val2 = "\n".join(val2_lines)
    embed.add_field(name="🎯 買入時機分析", value=val2, inline=False)

    # Field 3: 風險管理 (NRO)
    v3_headers = ["風控指標", "評估數據"]
    v3_widths = [22, 18]
    val3_lines = ["```ansi"]
    val3_lines.append(
        " | ".join(_pad_string(h, w) for h, w in zip(v3_headers, v3_widths))
    )
    val3_lines.append("-" * (sum(v3_widths) + 3))

    val3_lines.append(
        f"{_pad_string('建議停損 (Stop Loss)', v3_widths[0])} | {_pad_string(f'${stop_loss:.2f}', v3_widths[1])}"
    )

    theta_str = f"-${daily_theta:.2f}/day"
    val3_lines.append(
        f"{_pad_string('Theta/日(30DTE每口)', v3_widths[0])} | {_pad_string(theta_str, v3_widths[1]).replace(theta_str, f'\033[0;31m{theta_str}\033[0m')}"
    )

    runway_str = f"{runway_impact} 天"
    val3_lines.append(
        f"{_pad_string('預估跑道影響', v3_widths[0])} | {_pad_string(runway_str, v3_widths[1])}"
    )
    val3_lines.append("```")
    val3 = "\n".join(val3_lines)
    embed.add_field(name="🛡️ 風險管理 (NRO)", value=val3, inline=False)

    embed.set_footer(text="Volatility Strategist Agent v1.0 | 專注廉價波動率偵測")
    return embed


def build_hedge_analysis_field(embed: Any, analysis: Any):  # type: ignore
    """
    在 embed 中加入對沖分析區塊。
    """
    if not isinstance(analysis, dict):
        embed.add_field(
            name="🛡️ 對沖有效性診斷",
            value=_safe_embed_field_value(
                "目前無法取得對沖分析資料。", "目前無法取得對沖分析資料。"
            ),
            inline=False,
        )
        return

    status = str(analysis.get("status", "UNKNOWN"))
    status_emoji = "✅" if status == "OPTIMAL" else "⚠️"
    effectiveness = _to_float_or_none(analysis.get("effectiveness"))
    alpha_contribution = analysis.get("alpha_contribution")
    hedge_contribution = analysis.get("hedge_contribution")
    hedge_ratio = analysis.get("hedge_ratio")
    net_pnl = analysis.get("net_pnl")

    # 決定有效性評價（缺值時跳過判定）
    if effectiveness is None:
        eff_text = "⚪ 無法判定"
    elif effectiveness >= 0.8:
        eff_text = "🎯 精準"
    elif effectiveness >= 0.6:
        eff_text = "⚖️ 適中"
    else:
        eff_text = "🌪️ 偏差"

    rows = [
        f"🔹 個股 Alpha 損益 : {_ANSI_W}{fmt_or_dash(alpha_contribution, prefix='$')}{_ANSI_0}",
        f"🔸 對沖 Beta 損益  : {_ANSI_W}{fmt_or_dash(hedge_contribution, prefix='$')}{_ANSI_0}",
        f"📊 對沖比率 (HR)   : {_ANSI_W}{fmt_or_dash(hedge_ratio, '.2%', placeholder='--%')}{_ANSI_0} {status_emoji}",
        f"🧩 對沖有效性 (ES) : {_ANSI_W}{fmt_or_dash(effectiveness, '.2%', placeholder='--%')}{_ANSI_0} ({eff_text})",
        f"🏁 最終淨損益      : {_ANSI_W}{fmt_or_dash(net_pnl, prefix='$')}{_ANSI_0}",
    ]
    _add_ansi_field_safely(embed, "🛡️ 對沖有效性診斷", _ansi_tree_lines(rows))


def create_ai_analysis_embed(
    ai_report_text: str, title: str = "📊 Nexus Seeker 盤後 AI 深度分析"
) -> discord.Embed:
    """
    將 AI 產出的盤後深度分析轉換為 Discord Embed 格式。
    參考盤後風險結算報告風格。
    """
    embed = NexusEmbed(
        title=title,
        color=_report_embed_color(ai_report_text),
        timestamp=datetime.now(timezone.utc),
    )

    sections = _parse_ai_report_sections(ai_report_text)
    if sections:
        for header, content in sections:
            embed.add_field(
                name=header,
                value=_safe_embed_field_value(content, "無詳細資訊"),
                inline=False,
            )
    else:
        embed.description = _truncate_with_boundary(ai_report_text, 4000)

    embed.set_footer(text="AI Analyst v1.0 | 智慧投研管線")
    return embed


def create_next_day_strategy_embed(strategy_text: str) -> discord.Embed:
    """
    將次日策略制定報告轉換為 Discord Embed 格式。
    參考盤後風險結算報告風格。
    """
    embed_color = discord.Color.blue()
    if "🚨" in strategy_text or "🆘" in strategy_text:
        embed_color = discord.Color.red()
    elif "⚠️" in strategy_text:
        embed_color = discord.Color.orange()

    embed = NexusEmbed(
        title="🎯 Nexus Seeker 次日策略制定",
        color=embed_color,
        timestamp=datetime.now(timezone.utc),
    )

    # 策略報告通常包含 VIX 資訊與戰術建議
    # 嘗試切分 **標題**:
    sections = re.split(r"\n(?=\*\*[^*]+\*\*[:：])", strategy_text)

    if len(sections) > 1:
        # 第一部分可能是時間標題行，放在 description
        first_part = sections[0].strip()
        # 移除時間標題與分隔線
        first_part = re.sub(r"\*\*.*次日策略制定\*\*", "", first_part)
        first_part = re.sub(r"-{10,}", "", first_part).strip()

        if first_part:
            embed.description = first_part

        # 處理後續欄位
        for section in sections[1:]:
            section = section.strip()
            if not section:
                continue

            lines = section.split("\n", 1)
            header = (
                lines[0].replace("**", "").replace(":", "").replace("：", "").strip()
            )
            content = lines[1].strip() if len(lines) > 1 else "無內容"

            panel = _build_watchlist_style_panel(
                f"{header} (Next-Day Strategy)",
                content,
                width=45,
                empty_msg="無詳細資訊",
            )
            embed.add_field(
                name=header,
                value=_safe_embed_codeblock_value(panel, "無詳細資訊", lang="ansi"),
                inline=False,
            )
    else:
        # 移除標題行後放入欄位 (全部內容也用文字面板呈現)
        clean_text = re.sub(r"\*\*.*次日策略制定\*\*", "", strategy_text)
        clean_text = re.sub(r"-{10,}", "", clean_text).strip()
        embed.description = "以下為次日策略摘要，建議依序閱讀各區塊。"
        panel = _build_watchlist_style_panel(
            "🎯 次日策略摘要 (Next-Day Summary)",
            clean_text,
            width=45,
            empty_msg="無詳細資訊",
        )
        embed.add_field(
            name="🎯 次日策略摘要",
            value=_safe_embed_codeblock_value(panel, "無詳細資訊", lang="ansi"),
            inline=False,
        )

    embed.set_footer(text="Strategy Engine v1.0 | 戰鬥階級系統")
    return embed
