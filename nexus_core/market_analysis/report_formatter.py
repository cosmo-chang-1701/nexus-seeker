from typing import List, Dict, Any, Optional, Union
from market_analysis.hy_oas_throttle import (
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
)
from models.quant import (
    PORTFOLIO_BETA_TARGET_MAX,
    PORTFOLIO_BETA_TARGET_MIN,
    MacroRiskMetrics,
)

# Discord/Telegram 排版優化常數
ZWS = "\u200b"  # 零寬空格
EMPTY_LINE = f"{ZWS}\n"


def format_macro_risk_report(
    metrics: Union[MacroRiskMetrics, Dict[str, Any]],
    spy_price: float,
    hy_oas_state: Optional[HyOasState] = None,
) -> List[str]:
    """
    將宏觀風險指標格式化為文字報告。
    """
    lines = ["🌐 **【宏觀風險與資金水位報告】**", EMPTY_LINE]
    if hy_oas_state is not None:
        lines.append(
            f"🔹 **HY OAS 曝險降速:** {format_hy_oas_status_line(hy_oas_state)}\n"
        )
        flags = format_hy_oas_action_flags(hy_oas_state)
        if flags:
            lines.append(f" └─ 動作旗標: {'／'.join(flags)}\n")
        lines.append(EMPTY_LINE)

    # 支援 Pydantic 模型與傳統 Dict
    if isinstance(metrics, MacroRiskMetrics):
        exposure_pct = metrics.exposure_pct
        net_exposure_dollars = metrics.net_exposure_dollars
        total_beta_delta = metrics.total_beta_delta
        total_gamma = metrics.total_gamma
        gamma_threshold = metrics.gamma_threshold
        theta_yield = metrics.theta_yield
        total_theta = metrics.total_theta
        portfolio_heat = metrics.portfolio_heat
        total_margin_used = metrics.total_margin_used
        total_vega = metrics.total_vega
        total_vanna = metrics.total_vanna
        portfolio_beta = metrics.portfolio_beta
    else:
        exposure_pct = metrics["exposure_pct"]
        net_exposure_dollars = metrics["net_exposure_dollars"]
        total_beta_delta = metrics["total_beta_delta"]
        total_gamma = metrics["total_gamma"]
        gamma_threshold = metrics["gamma_threshold"]
        theta_yield = metrics["theta_yield"]
        total_theta = metrics["total_theta"]
        portfolio_heat = metrics["portfolio_heat"]
        total_margin_used = metrics["total_margin_used"]
        total_vega = metrics.get("total_vega", 0.0)
        total_vanna = metrics.get("total_vanna", 0.0)
        portfolio_beta = metrics.get("portfolio_beta", 0.0)

    DELTA_THRESHOLD_PCT = 15.0

    if exposure_pct > DELTA_THRESHOLD_PCT:
        delta_status = (
            f"🚨 **多頭曝險過高** (`{exposure_pct:.1f}%` > {DELTA_THRESHOLD_PCT}%)"
        )
        # Actually, let's just use the metrics we have
        advice = "   🛡️ **對沖指令:** 系統多頭部位過重，建議執行 Beta 對沖。"
    elif exposure_pct < -DELTA_THRESHOLD_PCT:
        delta_status = (
            f"🚨 **空頭曝險過高** (`{abs(exposure_pct):.1f}%` > {DELTA_THRESHOLD_PCT}%)"
        )
        advice = "   🛡️ **對沖指令:** 系統空頭部位過重，建議執行 Beta 對沖。"
    else:
        delta_status = f"✅ **風險中性** (`{abs(exposure_pct):.1f}%` 內)"
        advice = "   👉 目前系統性曝險在安全範圍，無需執行對沖。"

    lines.append(
        f"🔹 **淨 SPY Delta 曝險:** `${net_exposure_dollars:,.0f}` (等效 `{total_beta_delta:+.1f}` 股)\n"
    )
    lines.append(f" └─ {delta_status}\n{advice}\n")
    lines.append(
        f"🔹 **整體投組 Beta:** `{portfolio_beta:.2f}x`（目標區間 "
        f"{PORTFOLIO_BETA_TARGET_MIN:.2f}x–{PORTFOLIO_BETA_TARGET_MAX:.2f}x）\n"
    )
    lines.append(EMPTY_LINE)

    # Gamma
    if total_gamma < -gamma_threshold:
        gamma_status = "🚨 **脆性警告 (Negative Gamma)**"
        g_msg = "   👉 下行加速度風險極大，建議買入 OTM Put 注入正 Gamma。"
    elif total_gamma > gamma_threshold:
        gamma_status = "🛡️ **反脆弱 (Positive Gamma)**"
        g_msg = "   👉 波動越劇烈對帳戶越有利 (買方優勢)。"
    else:
        gamma_status = "✅ **Gamma 中性**"
        g_msg = "   👉 非線性風險受控，帳戶淨值曲線變動平滑。"

    lines.append(f"🔹 **組合淨 Gamma:** `{total_gamma:+.2f}`\n")
    lines.append(f" └─ {gamma_status}\n{g_msg}\n")
    lines.append(EMPTY_LINE)

    # Theta
    theta_status = "✅ 現金流健康"
    if abs(total_theta) < 0.005:
        theta_status = "➖ 無 Theta 部位 (現貨或無選擇權)"
    elif total_theta < 0:
        theta_status = "📉 **時間價值流失** (淨買方部位，每日支付 Theta)"
    elif theta_yield < 0.05:
        theta_status = "⚠️ **收益率過低** (資金利用率不足)"
    elif theta_yield > 0.30:
        theta_status = "🔥 **過度收租** (暗示承擔了極高的尾部風險)"

    lines.append(
        f"🔹 **每日預期 Theta:** `${total_theta:+.2f}` (`{theta_yield:.3f}%`)\n"
    )
    lines.append(f" └─ {theta_status}\n")
    lines.append(EMPTY_LINE)

    # Heat
    heat_status = "✅ 水位正常"
    if portfolio_heat > 50.0:
        heat_status = "🆘 **強烈警告** (Heat > 50%，極易觸發保證金追繳)"
    elif portfolio_heat > 30.0:
        heat_status = "⚠️ **水位警戒** (已達常規滿水位，停止新進場部位)"

    lines.append(
        f"🔹 **資金熱度 (Heat):** `${total_margin_used:,.2f}` (`{portfolio_heat:.1f}%`)\n"
    )
    lines.append(f" └─ {heat_status}\n")
    lines.append(EMPTY_LINE)

    # Vega & Vanna
    lines.append(f"🔹 **組合淨 Vega:** `${total_vega:+.2f}` / IV +1 點\n")
    lines.append(" └─ IV 上升 1 個百分點時的估計損益。\n")
    lines.append(f"🔹 **組合淨 Vanna:** `{total_vanna / 100:+.2f}` 股 / IV +1 點\n")
    lines.append(" └─ IV 上升 1 個百分點時，SPY 等效 Delta 的變動 (Hidden Delta)。\n")

    return lines


def format_correlation_report(
    high_corr_pairs: Optional[List[tuple]], symbol_count: int
) -> List[str]:
    """
    格式化相關性報告。
    """
    lines = ["🕸️ **【非系統性集中風險 (板塊連動性)】**", EMPTY_LINE]
    lines.append(
        f"🔹 **板塊相關性掃描:** 目標 `{symbol_count}` 檔 (60 個交易日 Pearson 係數)\n"
    )

    if high_corr_pairs is None:
        lines.append("   ⚪ **資料不足，未評估**：無法取得足夠的共同交易日報酬。\n")
    elif high_corr_pairs:
        lines.append("   🚨 **高度正相關警告:** 發現板塊重疊曝險！\n")
        for sym1, sym2, rho in high_corr_pairs:
            lines.append(f"      ⚠️ `{sym1}` & `{sym2}` (ρ = {rho:.2f})\n")
        lines.append(
            "   👉 **經理人建議:** 若發生整體利空，將引發 Gamma 同步擴張，建議適度降載。\n"
        )
    else:
        lines.append(
            "   ✅ **分散性良好:** 未發現 ρ > 0.75 的重疊曝險，非系統性風險受控。\n"
        )
    lines.append(EMPTY_LINE)
    return lines


def format_position_report(
    symbol: str,
    expiry: str,
    strike: float,
    opt_type: str,
    cc_tag: str,
    entry_price: float,
    current_price: Optional[float],
    pnl_pct: Optional[float],
    dte: int,
    spx_weighted_delta: Optional[float],
    status: str,
    quantity: float = 1.0,
    iv: Optional[float] = None,
    iv_rank: Optional[float] = None,
    price_note: str = "",
) -> str:
    """
    格式化單一持倉報告。

    未知值 (None) 一律顯示 `--`：報價缺失時不顯示 ±100% 損益、IVR 未知時不
    顯示 0.0%、SPY 未知時不顯示 Beta-Delta。`price_note` 標示報價來源 (例如
    「ask/2 估」)。
    """
    pnl_icon = (
        "⚪"
        if pnl_pct is None
        else "🟢"
        if pnl_pct > 0
        else "🔴"
        if pnl_pct < 0
        else "⚪"
    )
    direction = "STO" if quantity < 0 else "BTO"
    opt_type_upper = opt_type.upper()
    price_str = (
        f"${current_price:.2f}{price_note}"
        if current_price is not None
        else "-- (報價缺失)"
    )
    pnl_str = f"{pnl_pct * 100:+.2f}%" if pnl_pct is not None else "--"
    delta_str = f"{spx_weighted_delta:+.2f}" if spx_weighted_delta is not None else "--"
    iv_str = f"{iv * 100:.1f}%" if iv is not None and iv > 0 else "--"
    ivr_str = f"{iv_rank:.1f}%" if iv_rank is not None else "--"
    return (
        f"🔹 **{symbol}** ｜ `{expiry}` ｜ `${strike}` **{opt_type_upper}**{cc_tag}\n"
        f"├─ 💰 成本: `${entry_price:.2f}` ｜ 📈 現價: `{price_str}`\n"
        f"├─ {pnl_icon} 損益: **{pnl_str}**\n"
        f"├─ ⏳ DTE: `{dte}` 天 ｜ 秤⚖️ SPY Δ: `{delta_str}`\n"
        f"├─ ⚙️ 方向: `{direction}` ｜ 📦 數量: `{quantity}`\n"
        f"├─ 📊 IV/IVR: `{iv_str}/{ivr_str}`\n"
        f"└─ 🎯 動作: {status}\n"
    )
