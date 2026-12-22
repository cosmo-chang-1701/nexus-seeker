"""盤前綜合宏觀與自選股報告 Embed 建構函式。"""

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

import discord
from cogs.embed_builders._ansi_utils import (
    _pad_string,
    _positive_float_or_none,
    _to_float_or_none,
    fmt_or_dash,
)
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders._embed_helpers import (
    _safe_embed_codeblock_value,
    _safe_embed_field_value,
)
from market_analysis.hy_oas_throttle import HyOasState, format_hy_oas_summary_lines


def build_pre_market_briefing_embed(
    macro_data: dict,
    alerts: list[Any] | None = None,
    earnings_alerts: list[dict[str, Any]] | None = None,
    scanned_symbols: list[str] | None = None,
    warning_days: int = 2,
    fundamental_candidates: Sequence[Any] | None = None,
    fundamental_expected_date: str | None = None,
    mdd_fields: Sequence[tuple[str, str, bool]] | None = None,
    regime_status_fields: Sequence[tuple[str, str, bool]] | None = None,
    hy_oas_state: HyOasState | None = None,
) -> discord.Embed:
    """建立盤前綜合宏觀與自選股報告 Embed (🌅 盤前綜合宏觀與自選股報告)

    `fundamental_expected_date`：基本面候選名單應有的名單日（前一個已收盤交易日，YYYY-MM-DD）。
    名單日早於它（20:00 排程漏跑或失敗）時不展示過期名單，只標註最新名單日。
    """
    has_portfolio_earnings = any(
        item.get("is_portfolio", False) for item in (earnings_alerts or [])
    )

    # 1. 精準計算動態標題後綴與邊框色彩
    if alerts and has_portfolio_earnings:
        base_color = discord.Color.red()
        status_suffix = " [🚨 雙重高危風控警戒]"
    elif alerts:
        base_color = discord.Color.red()
        status_suffix = " [⚠️ 宏觀風控警報觸發]"
    elif has_portfolio_earnings:
        base_color = discord.Color.red()
        status_suffix = " [⚠️ 持倉標的財報高危]"
    elif earnings_alerts:
        base_color = discord.Color.orange()
        status_suffix = " [👀 自選清單財報預警]"
    else:
        base_color = discord.Color.blue()
        status_suffix = " [✅ 總經平穩・無即期財報]"

    # 總經數據缺值（None／<=0）時不得宣稱「總經平穩」，標題改標降級
    dxy = _positive_float_or_none(macro_data.get("dxy"))
    tnx = _positive_float_or_none(macro_data.get("tnx"))
    # 2Y／利差來自已儲存的 FRED 觀測，缺值僅顯示 `--`，不影響降級判定
    us2y = _positive_float_or_none(macro_data.get("us2y"))
    spread = _to_float_or_none(macro_data.get("curve_spread"))
    from market_analysis.analyst_runners.macro_runner import format_obs_date

    us2y_md = format_obs_date(macro_data.get("us2y_date")) if us2y is not None else ""
    curve_md = format_obs_date(macro_data.get("curve_date"))
    us2y_label = f"US2Y {us2y_md} 2Y" if us2y_md else "US2Y 2Y 公債"
    vix = _positive_float_or_none(macro_data.get("vix"))
    tnx_change = _to_float_or_none(macro_data.get("tnx_change_bps"))
    vix_change = _to_float_or_none(macro_data.get("vix_change"))
    macro_degraded = dxy is None or tnx is None or vix is None
    if macro_degraded:
        degraded_tag = "[盤前數據未更新/降級模式]"
        if status_suffix == " [✅ 總經平穩・無即期財報]":
            status_suffix = f" {degraded_tag}"
        else:
            status_suffix += f" {degraded_tag}"

    embed = NexusEmbed(
        title=f"🌅 報告：盤前綜合宏觀與自選股{status_suffix}",
        color=base_color,
        timestamp=datetime.now(timezone.utc),
    )
    # 嚴格遵循 AGENTS.md：零散 Markdown 清理 (Zero loose markdown noise in body)
    embed.description = None

    if hy_oas_state is not None:
        hy_summary = "\n".join(
            f" {line}" for line in format_hy_oas_summary_lines(hy_oas_state)
        )
        embed.add_field(
            name="🧭 HY OAS 曝險降速狀態",
            value=_safe_embed_codeblock_value(hy_summary, "無數據", lang="ansi"),
            inline=False,
        )

    # 1. 巨觀數據指標 ANSI 控制台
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

    lines.append(
        f"{_pad_string('DXY 美元指數', widths[0])} | {_pad_string(fmt_or_dash(dxy), widths[1], 'right')} | {_pad_string('-', widths[2], 'right')}"
    )
    lines.append(
        f"{_pad_string('TNX 10Y 公債', widths[0])} | {_pad_string(fmt_or_dash(tnx, '.2f', suffix='%', placeholder='--%'), widths[1], 'right')} | {_pad_string(fmt_or_dash(tnx_change, '+.1f', suffix=' bps'), widths[2], 'right')}"
    )
    spread_note = (
        (f"{curve_md} " if curve_md else "")
        + "利差 "
        + fmt_or_dash(spread, "+.2f", suffix="%", placeholder="--%")
    )
    lines.append(
        f"{_pad_string(us2y_label, widths[0])} | {_pad_string(fmt_or_dash(us2y, '.2f', suffix='%', placeholder='--%'), widths[1], 'right')} | {_pad_string(spread_note, widths[2], 'right')}"
    )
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

    embed.add_field(
        name="🌍 巨觀數據指標",
        value=_safe_embed_field_value("\n".join(lines), "無數據"),
        inline=False,
    )

    # 2. 宏觀風險警示 / 宏觀狀態 (全 ANSI 包裹)
    if alerts:
        alert_lines = ["```ansi", " ⚠️ 風控警報觸發項目:"]
        for idx, a in enumerate(alerts):
            prefix = "  ├─ " if idx < len(alerts) - 1 else "  └─ "
            alert_lines.append(f"{prefix}\u001b[1;31m{a}\u001b[0m")
        alert_lines.append("```")
        embed.add_field(
            name="🚨 宏觀風險警示 (Macro Alerts)",
            value=_safe_embed_field_value("\n".join(alert_lines), "無警示"),
            inline=False,
        )
    elif macro_degraded:
        # 缺值時跳過所有「平穩／合規」判定
        embed.add_field(
            name="⚠️ 宏觀狀態",
            value=_safe_embed_field_value(
                "```ansi\n 部分總經數據缺失（以 `--` 標示），無法判定宏觀狀態\n```",
                "數據缺失",
            ),
            inline=False,
        )
    else:
        assert vix is not None and tnx is not None and dxy is not None
        vix_chg = fmt_or_dash(vix_change, "+.2f")
        if vix < 15.0:
            vol_status = f"\u001b[1;32mVIX {vix:.2f} ({vix_chg})\u001b[0m 低於 15，注意權利金較薄"
        elif vix <= 20.0:
            vol_status = (
                f"\u001b[1;32mVIX {vix:.2f} ({vix_chg})\u001b[0m 介於 15–20 常態區間"
            )
        else:
            vol_status = (
                f"\u001b[1;33mVIX {vix:.2f} ({vix_chg})\u001b[0m 高於 20，位階偏高"
            )

        if spread is None:
            spread_txt = (
                "10Y−2Y 利差 2Y 無資料"
                if us2y is None
                else "利差無資料（10Y 未入庫或與 2Y 無同日資料）"
            )
        else:
            on = f"，{curve_md}" if curve_md else ""
            spread_txt = f"10Y−2Y 利差 {spread:+.2f}%{on}"
        bond_status = f"\u001b[1;36m10Y {tnx:.2f}% ({fmt_or_dash(tnx_change, '+.1f', suffix=' bps')})\u001b[0m {spread_txt}"
        fx_class = "≤ 103 溫和" if dxy <= 103.0 else "103–105 偏強"
        fx_status = f"\u001b[1;37mDXY {dxy:.2f}\u001b[0m {fx_class}"
        guide_status = (
            "\u001b[1;32m未觸發總經警示\u001b[0m，維持既有持有計畫；權利金較薄，留意合約安全邊際"
            if vix < 15.0
            else "\u001b[1;32m未觸發總經警示\u001b[0m，維持既有持有計畫"
        )

        status_lines = [
            "```ansi",
            f" 📈 波動率環境 : {vol_status}",
            f" 🏦 公債與利差 : {bond_status}",
            f" 💵 美元與匯率 : {fx_status}",
            f" 🛡️ 操盤指引   : {guide_status}",
            "```",
        ]
        embed.add_field(
            name="✅ 宏觀狀態",
            value=_safe_embed_field_value("\n".join(status_lines), "正常"),
            inline=False,
        )

    # 3. 自選股財報雷達 (全 ANSI 包裹，依 10 檔一批分欄位)
    if earnings_alerts:
        chunk_size = 10
        chunks = [
            earnings_alerts[i : i + chunk_size]
            for i in range(0, len(earnings_alerts), chunk_size)
        ]
        total_chunks = len(chunks)
        for chunk_idx, chunk in enumerate(chunks, start=1):
            block_lines = ["```ansi"]
            for idx, item in enumerate(chunk):
                sym = item["symbol"]
                e_date = item["earnings_date"]
                days = item["days_left"]
                if item.get("is_portfolio", False):
                    tag = "\u001b[1;31m[持倉高風險]\u001b[0m"
                    sym_styled = f"\u001b[1;31m💎 {sym}\u001b[0m"
                    days_styled = f"\u001b[1;31m倒數 {days} 天\u001b[0m"
                else:
                    tag = "\u001b[0;33m[觀察清單]\u001b[0m"
                    sym_styled = f"\u001b[1;33m👀 {sym}\u001b[0m"
                    days_styled = f"\u001b[1;33m倒數 {days} 天\u001b[0m"

                block_lines.append(f" {sym_styled} {tag}")
                block_lines.append(f"  └─ 📅 財報日: {e_date} │ {days_styled}")
                if idx < len(chunk) - 1:
                    block_lines.append("")
            block_lines.append("```")

            field_name = "🚨 自選股財報季雷達預警 (Earnings Radar)"
            if total_chunks > 1:
                field_name += f" (第 {chunk_idx}/{total_chunks} 批)"
            embed.add_field(
                name=field_name,
                value=_safe_embed_field_value("\n".join(block_lines), "無預警"),
                inline=False,
            )
    else:
        scanned_list = ", ".join(scanned_symbols) if scanned_symbols else "無"
        safe_lines = [
            "```ansi",
            f" 🎯 已掃描標的 : {scanned_list}",
            f" 🛡️ 風控評定   : \u001b[1;32m近 {warning_days} 日內無財報發布風險，安全過關！\u001b[0m",
            "```",
        ]
        embed.add_field(
            name="✅ 自選股財報季雷達",
            value=_safe_embed_field_value("\n".join(safe_lines), "安全過關"),
            inline=False,
        )

    # 4. 基本面次日焦點候選名單（標註名單日；過期名單不展示）
    if fundamental_candidates:
        list_date = str(getattr(fundamental_candidates[0], "trading_date", "") or "")
        is_stale = bool(
            fundamental_expected_date
            and list_date
            and list_date < fundamental_expected_date
        )
        active_candidates = [
            c
            for c in fundamental_candidates
            if getattr(c, "status", "") in ("CANDIDATE", "WATCH")
        ]
        field_name = f"📋 基本面次日焦點候選（名單日 {list_date or '未知'}）"
        if is_stale:
            embed.add_field(
                name=field_name,
                value=_safe_embed_field_value(
                    f"⚠️ 最新名單日 {list_date} 早於前一交易日 {fundamental_expected_date}"
                    "（20:00 估值排程未完成），過期名單不展示。",
                    "無候選",
                ),
                inline=False,
            )
        elif active_candidates:
            cand_lines = ["```ansi"]
            for c in active_candidates[:5]:
                sym = getattr(c, "symbol", "")
                rk = getattr(c, "rank", 0)
                st = getattr(c, "status", "WATCH")
                st_color = "\u001b[1;32m" if st == "CANDIDATE" else "\u001b[0;33m"
                st_zh = "優先候選" if st == "CANDIDATE" else "觀察"
                tag = f"{st_color}[{st_zh} #{rk}]\u001b[0m"
                cand_lines.append(f" 🎯 {sym} {tag}")
            cand_lines.append("```")
            embed.add_field(
                name=field_name,
                value=_safe_embed_field_value("\n".join(cand_lines), "無候選"),
                inline=False,
            )

    for name, value, inline in mdd_fields or ():
        embed.add_field(name=name, value=value, inline=inline)

    for name, value, inline in regime_status_fields or ():
        embed.add_field(
            name=name,
            value=_safe_embed_field_value(value, "無體制狀態資料"),
            inline=inline,
        )

    embed.set_footer(text="盤前綜合簡報")
    return embed
