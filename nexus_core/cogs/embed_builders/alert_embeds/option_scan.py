"""Option Scan（選擇權掃描報告）Embed 建構函式。"""

from typing import Any

import discord

from cogs.embed_builders._embed_helpers import (
    _ANSI_0,
    _ANSI_W,
    _build_embed_base,
    _add_vix_battle_status_field,
    _add_market_overview_fields,
    _add_volatility_fields,
    _add_sentiment_fields,
    _add_trend_and_support_fields,
    _add_performance_and_kelly_fields,
    _add_earnings_fields,
    _add_covered_call_fields,
    _add_expected_move_fields,
    _add_liquidity_fields,
    _add_risk_optimization_fields,
    _add_ai_verification_fields,
    _add_ansi_field_safely,
    _ansi_tree_lines,
    add_news_field,
)


def create_scan_embed(data: Any, user_capital: Any = 100000.0):  # type: ignore
    strategy = data.get("strategy", "UNKNOWN")
    stock_cost = data.get("stock_cost", 0.0)

    embed, is_covered = _build_embed_base(data, strategy, stock_cost)
    # 賣 Put 禁令：下列任何合約／口數／下單建議欄位一律不輸出
    put_blocked = strategy == "STO_PUT" and bool(data.get("sell_put_block_reasons"))

    # VIX tier color override
    vix_color = data.get("vix_tier_color") or (
        data.get("vix_battle_status", {}).get("color_hex")
    )
    if vix_color and not put_blocked:
        embed.color = discord.Color(vix_color)

    # Render UI fields (VIX Battle Status first)
    _add_vix_battle_status_field(embed, data)

    # 🚀 整合 Gap & Fill 狀態 (New Engine)
    gap = data.get("gap_status")
    if gap:
        from market_analysis.gap_analysis import GapStatus

        status_emoji = {
            GapStatus.GAP_HOLDING: "🟢 持續跳空 (Holding)",
            GapStatus.PARTIAL_FILL: "🟡 部分回補 (Filling)",
            GapStatus.FULL_FILL: "🔴 完全回補 (Filled)",
            GapStatus.NO_GAP: "⚪ 無跳空",
        }.get(gap.current_fill_status, "⚪ N/A")

        support_tag = " | 🛡️ 支撐已確認" if gap.is_support_confirmed else ""
        is_up = gap.gap_size > 0
        gap_c = "\u001b[1;32m" if is_up else "\u001b[1;31m"
        w, z = _ANSI_W, _ANSI_0
        gap_rows = [
            f"{'🟢' if is_up else '🔴'} {'向上跳空 (UP-GAP)' if is_up else '向下跳空 (DOWN-GAP)'}: "
            f"{gap_c}{gap.gap_pct:+.2f}% (${gap.gap_size:+.2f}){z}",
            f"狀態: {status_emoji}{support_tag}",
            f"區間: {w}${gap.gap_zone[0]:.2f} - ${gap.gap_zone[1]:.2f}{z}",
        ]
        _add_ansi_field_safely(
            embed, "📈 Gap & Fill 跳空監控", _ansi_tree_lines(gap_rows)
        )

    _add_market_overview_fields(embed, data)
    _add_volatility_fields(embed, data, "" if put_blocked else strategy)
    _add_sentiment_fields(embed, data)
    _add_trend_and_support_fields(embed, data)
    if not put_blocked:
        _add_performance_and_kelly_fields(embed, data, user_capital)
        _add_earnings_fields(embed, data, strategy)

    if is_covered:
        _add_covered_call_fields(embed, data, stock_cost)

    if not put_blocked:
        _add_expected_move_fields(embed, data, strategy, is_covered)
        _add_liquidity_fields(embed, data)

    # 🚀 執行優化回饋顯示
    _add_risk_optimization_fields(embed, data, user_capital)

    add_news_field(embed, data.get("news_text"))
    # 禁賣時不顯示 AI「交易批准」；否決仍照常揭露
    if not put_blocked or data.get("ai_decision") == "VETO":
        _add_ai_verification_fields(embed, data)

    # 🚀 AlertFilter 推播理由 (僅在條件式過濾觸發時顯示)
    alert_reason = data.get("alert_reason")
    if alert_reason:
        _add_ansi_field_safely(
            embed,
            "📢 推播觸發條件",
            [f" {ln}" for ln in str(alert_reason).split("\n")],
        )

    vix_spot = data.get("vix_spot") or (
        data.get("vix_battle_status", {}).get("vix_spot")
    )
    vix_emoji = data.get("vix_tier_emoji") or (
        data.get("vix_battle_status", {}).get("emoji", "")
    )
    vix_name = data.get("vix_tier_name") or (
        data.get("vix_battle_status", {}).get("name", "")
    )
    vix_footer = f" | VIX: {vix_spot:.1f} {vix_emoji} {vix_name}" if vix_spot else ""
    spy_ref = data.get("spy_price")
    spy_label = f"${float(spy_ref):.1f}" if spy_ref else "--"
    if not vix_spot and ("vix_battle_status" in data or "vix_spot" in data):
        vix_footer = " | VIX: --"
    embed.set_footer(text=f"風控引擎 • 基準 SPY: {spy_label}{vix_footer}")
    return embed
