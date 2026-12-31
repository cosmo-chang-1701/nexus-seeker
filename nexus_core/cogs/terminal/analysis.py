"""量化掃描、部位轉換模擬與 VTR（虛擬交易室）績效查詢指令邏輯。"""

from datetime import datetime
from typing import Any, Optional
import asyncio
import logging

import discord

import database
import market_math
from market_time import ny_tz
from services import market_data_service
from cogs.embed_builder import (
    create_error_embed,
    create_info_embed,
    create_scan_embed,
    create_transition_simulation_embed,
)

logger = logging.getLogger(__name__)


async def _sell_put_block_reasons(symbol: str, result: dict[str, Any]) -> list[str]:
    """`/scan` 的 STO_PUT 賣 Put 禁令：IVR／GEX 走 /x 同一組服務，讀取失敗視為未知。

    讀到的 IVR 寫回 `result["iv_rank"]`，讓情緒指標欄位與禁令原因一致。
    """
    from cogs.embed_builders.market_embeds import _radar_earnings_within_window
    from cogs.embed_builders.portfolio_embeds import (
        _cached_earnings_within_14d,
        _session_phase,
    )
    from market_analysis.index_microstructure import fetch_symbol_gex_metrics
    from market_analysis.sell_put_guard import evaluate_sell_put_block
    from market_analysis.sentiment_engine import SentimentEngine

    iv_metrics: Any = None
    try:
        iv_metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(
            symbol, force_refresh=True
        )
    except Exception as e:
        logger.warning(f"手動掃描 IVR 抓取失敗，視為未知 ({symbol}): {e}")
    gex: Any = None
    try:
        gex = await fetch_symbol_gex_metrics(symbol, force_live=True)
    except Exception as e:
        logger.warning(f"手動掃描 GEX 抓取失敗，視為未知 ({symbol}): {e}")

    ivr = getattr(iv_metrics, "iv_rank", None)
    # IV 抓取失敗時 IVR 視為未知（語意同 `_x_track_gate._iv_failed`，#386）
    iv_source = getattr(iv_metrics, "iv_source", None)
    if iv_source in ("UNAVAILABLE", "HV_PROXY", None) or (
        iv_source == "STORED_IV" and _session_phase(datetime.now(ny_tz)) == "盤中"
    ):
        ivr = None
    if ivr is not None:
        result["iv_rank"] = ivr
    days = result.get("earnings_days")
    dte_er = days if days is not None and days >= 0 else None
    earnings = (
        _radar_earnings_within_window({"dte_er": dte_er}, iv_metrics)
        or bool(getattr(iv_metrics, "has_earnings_event", False))
        or await asyncio.to_thread(_cached_earnings_within_14d, symbol)
    )
    # 現價取標的分析價與 GEX 快照價的較低者（跌破牆／Flip 從嚴認定）
    spots: list[float] = []
    for raw in (result.get("price"), (gex or {}).get("spot")):
        try:
            value = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value > 0:
            spots.append(value)
    return evaluate_sell_put_block(
        gex=gex,
        spot=min(spots) if spots else None,
        ivr=ivr,
        earnings_within_window=earnings,
    )


async def manual_scan_impl(interaction: discord.Interaction, symbol: str) -> Any:
    await interaction.response.defer(ephemeral=True)
    user_id, symbol = interaction.user.id, symbol.upper()

    # 🚀 驗證標的合法性
    if not await market_data_service.validate_symbol(symbol):
        return await interaction.followup.send(
            embed=create_error_embed(
                f"**無效的標的代號**: `{symbol}`。請輸入正確的美股代號。",
                title="系統錯誤",
            ),
            ephemeral=True,
        )

    # 🚀 獲取用戶現貨成本 (如果有)
    from services.asset_manager import AssetManager
    from models.asset import ContextType

    manager = AssetManager()
    assets = manager.get_assets(user_id, ContextType.HOLDING)
    stock_cost = next(
        (float(a.metadata.get("avg_cost", 0.0)) for a in assets if a.symbol == symbol),
        0.0,
    )

    from market_analysis.risk_engine import MacroContext, build_macro_context

    # SPY / VIX 未知時為 None（不補 670 / 18.0 / 22.0 備援常數）。
    spy_price: Optional[float] = None
    macro_data: Optional[MacroContext] = None
    df_spy: Any = None
    try:
        spy_task = market_data_service.get_spy_history_df("1y")
        macro_task = market_data_service.get_macro_environment()
        df_spy, macro_raw = await asyncio.gather(spy_task, macro_task)
        spy_price = (
            float(df_spy["Close"].iloc[-1])
            if df_spy is not None and not df_spy.empty
            else None
        )
        macro_data = build_macro_context(macro_raw)
    except Exception as e:
        logger.warning(f"手動掃描基準資料 (SPY/VIX) 抓取失敗，視為未知: {e}")
        df_spy = None
    vix_now = macro_data.vix if macro_data is not None else None

    result = await market_math.analyze_symbol(
        symbol, stock_cost, df_spy, spy_price, vix_spot=vix_now
    )
    is_option_valid = bool(result)
    if not result:
        result = {"symbol": symbol, "stock_cost": stock_cost}

    # 🚀 執行 Gap & Fill 跳空分析 (New)
    try:
        from market_analysis.gap_analysis import GapAnalyzer

        df_gap = await market_data_service.get_history_df(
            symbol, period="5d", interval="1d"
        )
        if not df_gap.empty and len(df_gap) >= 2:
            gap_metrics = GapAnalyzer.analyze_gap(df_gap)
            if gap_metrics:
                result["gap_status"] = gap_metrics
    except Exception as gap_e:
        logger.warning(f"手動掃描 Gap 分析失敗 for {symbol}: {gap_e}")

    df_hist_1d = await market_data_service.get_history_df(
        symbol, period="1y", interval="1d"
    )
    from market_analysis.psq_engine import analyze_psq
    from cogs.embed_builder import create_psq_embed

    psq_result = analyze_psq(df_hist_1d, vix_spot=vix_now)
    if psq_result:
        result["psq_result"] = psq_result

    embeds_to_send = []
    if is_option_valid:
        from services import llm_service, news_service
        from market_analysis.risk_engine import (
            is_cash_secured_put_strategy,
            load_available_collateral,
            optimize_position_risk,
        )
        from market_analysis.sentiment_engine import SentimentEngine

        news_text = await news_service.fetch_recent_news(symbol)

        # 並行獲取期權情緒指標
        skew_task = SentimentEngine.calculate_skew(symbol)
        pcr_task = SentimentEngine.calculate_pcr(symbol)
        uoa_task = SentimentEngine.detect_uoa(symbol)

        skew_data, pcr_data, uoa_list = await asyncio.gather(
            skew_task, pcr_task, uoa_task
        )
        pcr_val = pcr_data.get("pcr")  # 缺值為 None，不補 0.8
        skew_val = skew_data.get("skew", 0.0)

        ai_verdict = await llm_service.evaluate_trade_risk(
            symbol, result.get("strategy", ""), news_text
        )
        result.update(
            {
                "news_text": news_text,
                "ai_decision": ai_verdict.get("decision", "APPROVE"),
                "ai_reasoning": ai_verdict.get("reasoning", "無資料"),
                "vix": vix_now,
                "oil": macro_data.oil_price if macro_data is not None else None,
                "pcr": pcr_val,
                "skew": skew_val,
                "uoa_list": uoa_list,
            }
        )

        user_context = database.get_full_user_context(user_id)
        if getattr(user_context, "load_failed", False) is True:
            # 帳戶資料讀取失敗：不以佔位資金定倉，fail closed 為 0 口 + 警示。
            from models.quant import OptimizationResult
            from database.user_settings import USER_CONTEXT_LOAD_FAILED_WARNING

            opt_res = OptimizationResult(
                suggested_contracts=0,
                exposure_pct=0.0,
                warnings=[USER_CONTEXT_LOAD_FAILED_WARNING],
            )
            result["nro_warnings"] = opt_res.warnings
        else:
            available_collateral, collateral_warning = await load_available_collateral(
                user_id, float(getattr(user_context, "cash_reserve", 0.0) or 0.0)
            )
            _strike = float(result.get("strike") or 0.0)
            _ref_px = float(result.get("price") or 0.0)
            collateral_per_contract = (
                _strike * 100.0 if _strike > 0 else _ref_px * 100.0
            )
            # SPY 未知時 spy_price 傳 0.0：optimize_position_risk 對 spy_price<=0
            # 直接回傳 0 口 (fail-closed)，不以 670 換算曝險。
            opt_res = optimize_position_risk(
                current_delta=user_context.total_weighted_delta,
                unit_weighted_delta=result.get("weighted_delta", 0.0),
                user_capital=user_context.capital,
                spy_price=spy_price if spy_price is not None else 0.0,
                stock_iv=result.get("iv", 0.15),
                strategy=result.get("strategy", ""),
                macro_data=macro_data,
                risk_limit=user_context.risk_limit,
                vix_spot=vix_now,
                pcr=pcr_val,
                skew=skew_val,
                vix_unknown=macro_data is None,
                collateral_per_contract=(
                    collateral_per_contract if collateral_per_contract > 0 else None
                ),
                available_collateral=available_collateral,
            )
            if collateral_warning and is_cash_secured_put_strategy(
                result.get("strategy", "")
            ):
                opt_res.warnings.append(collateral_warning)
            if spy_price is None:
                opt_res.warnings.append("SPY 現價資料不足：不提供建議口數")
            if opt_res.warnings:
                result["nro_warnings"] = opt_res.warnings

        # 賣 Put 禁令：僅 STO_PUT；成立時一律 0 口，曝險回到既有部位。
        exposure_unknown = False
        if result.get("strategy") == "STO_PUT":
            block_reasons = await _sell_put_block_reasons(symbol, result)
            if block_reasons:
                from database.user_settings import USER_CONTEXT_LOAD_FAILED_WARNING
                from models.quant import OptimizationResult

                load_failed = getattr(user_context, "load_failed", False) is True
                capital = float(getattr(user_context, "capital", 0.0) or 0.0)
                exposure = 0.0
                if not load_failed and spy_price is not None and capital > 0:
                    delta = abs(user_context.total_weighted_delta)
                    exposure = delta * spy_price / capital * 100
                else:
                    exposure_unknown = True
                block_warnings = (
                    [USER_CONTEXT_LOAD_FAILED_WARNING] if load_failed else []
                )
                if spy_price is None:
                    block_warnings.append("SPY 現價資料不足：不提供建議口數")
                opt_res = OptimizationResult(
                    suggested_contracts=0,
                    exposure_pct=exposure,
                    warnings=block_warnings,
                )
                result["sell_put_block_reasons"] = block_reasons
                result["nro_warnings"] = opt_res.warnings

        # 兩個分支共用：以 opt_res 寫回倉位欄位並產生 scan embed。
        result.update(
            {
                "projected_exposure_pct": round(opt_res.exposure_pct, 2),
                "safe_qty": opt_res.suggested_contracts,
                "hedge_spy": opt_res.suggested_hedge_spy,
                "spy_price": spy_price,
                "risk_limit": user_context.risk_limit,
            }
        )
        if exposure_unknown:
            result["projected_exposure_pct"] = None  # 未知不得以 0.0% 呈現
        embeds_to_send.append(create_scan_embed(result, user_context.capital))

    if psq_result:
        result["price"] = df_hist_1d["Close"].iloc[-1] if not df_hist_1d.empty else 0.0
        embeds_to_send.append(create_psq_embed(result))

    if embeds_to_send:
        await interaction.followup.send(embeds=embeds_to_send)
    else:
        await interaction.followup.send(
            embed=create_info_embed(
                title="系統資訊", message=f" 目前 `{symbol}` 查無有效訊號。"
            )
        )


async def transition_sim_impl(
    interaction: discord.Interaction,
    symbol: str,
    current_option_pnl: float,
    target_cc_strike: float,
    target_cc_premium: float,
) -> Any:
    await interaction.response.defer(ephemeral=True)
    symbol = symbol.upper()

    try:
        quote = await market_data_service.get_quote(symbol)
        current_price = quote.get("c", 0.0) if quote else 0.0

        if current_price <= 0:
            return await interaction.followup.send(
                embed=create_error_embed(
                    f"無法獲取 `{symbol}` 即時報價。", title="系統錯誤"
                ),
                ephemeral=True,
            )

        from market_analysis.pro_management import simulate_pro_transition

        res = simulate_pro_transition(
            current_option_pnl=current_option_pnl,
            current_stock_price=current_price,
            target_cc_strike=target_cc_strike,
            target_cc_premium=target_cc_premium,
        )

        embed = create_transition_simulation_embed(
            symbol=symbol,
            current_price=current_price,
            initial_pnl=res.initial_pnl,
            additional_capital_required=res.additional_capital_required,
            adjusted_cost_basis=res.adjusted_cost_basis,
            target_cc_strike=target_cc_strike,
            target_cc_premium=target_cc_premium,
            projected_aroc=res.projected_aroc,
            capital_efficiency_gain=res.capital_efficiency_gain,
        )
        await interaction.followup.send(embed=embed)

    except Exception as e:
        logger.error(f"Transition Simulation failed: {e}")
        await interaction.followup.send(
            embed=create_error_embed(
                "模擬執行失敗，請檢查輸入數據。", title="系統錯誤"
            ),
            ephemeral=True,
        )


async def vtr_stats_impl(interaction: discord.Interaction) -> Any:
    await interaction.response.defer(ephemeral=True)
    try:
        from market_analysis.ghost_trader import GhostTrader
        from market_analysis.attribution import AttributionEngine

        # 0. 結算目前的對沖日誌 (歸因分析)
        await AttributionEngine.finalize_vtr_attribution(interaction.user.id)

        # 1. 獲取基礎統計
        stats = await GhostTrader.get_vtr_performance_stats(interaction.user.id)

        # 2. 獲取對沖歸因報告
        attr_lines = AttributionEngine.format_attribution_report(interaction.user.id)

        # 3. 建立 Embed
        from cogs.embed_builder import build_vtr_stats_embed

        embed = build_vtr_stats_embed(interaction.user.display_name, stats, attr_lines)

        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        logger.error(f"VTR Stats failed: {e}")
        await interaction.followup.send(
            embed=create_error_embed(f"無法獲取績效數據: {e}", title="操作失敗"),
            ephemeral=True,
        )


async def vtr_list_impl(interaction: discord.Interaction) -> Any:
    await interaction.response.defer(ephemeral=True)
    from database.virtual_trading import get_all_virtual_trades

    rows = get_all_virtual_trades(interaction.user.id)
    if not rows:
        return await interaction.followup.send(
            embed=create_info_embed(
                title="查無資料", message="📭 虛擬交易室目前無任何紀錄。"
            ),
            ephemeral=True,
        )

    msg = "👻 **【虛擬交易室 (VTR) 紀錄清單】**\n"
    for row in rows[:20]:  # 限制顯示最近 20 筆
        status_emoji = "🟢" if row["status"] == "OPEN" else "⚪"
        pnl_str = f" | PnL: `{row['pnl']:+.2f}`" if row["status"] != "OPEN" else ""
        msg += f"{status_emoji} `ID:{row['id']:02d}` | **{row['symbol']}** | ${row['strike']} {row['opt_type'].upper()} | {row['status']}{pnl_str}\n"

    if len(rows) > 20:
        msg += f"\n*(僅顯示最近 20 筆，總計 {len(rows)} 筆)*"

    await interaction.followup.send(
        embed=create_info_embed(title="系統資訊", message=msg), ephemeral=True
    )
