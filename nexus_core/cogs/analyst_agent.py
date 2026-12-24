"""Analyst Agent Cog — scheduling orchestration and DM dispatch.

Business logic for each report domain lives in the runner sub-modules under
``market_analysis/analyst_runners/``.  This cog owns:
  - Task loop scheduling (pre-market, intraday, post-market)
  - dispatch_pre_market_briefing : orchestrates macro + earnings embed delivery
  - dispatch_post_market_intelligence : orchestrates sector + LLM post-market delivery
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

import database
import discord
from discord.ext import commands, tasks

# ── Runner sub-modules ────────────────────────────────────────────────────────
from market_analysis.analyst_runners import (
    earnings_runner,
    macro_runner,
    portfolio_runner,
    sector_runner,
    strategy_runner,
)

# Re-export SECTORS so existing tests and callers can still do
# ``from cogs.analyst_agent import SECTORS``
from market_analysis.analyst_runners.sector_runner import SECTORS  # noqa: F401
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
)
from market_analysis.option_expiry_calendar import get_special_settlement_info
from market_time import (
    get_last_completed_trading_date,
    get_next_market_target_time,
    get_sleep_seconds,
    ny_tz,
)
from services import escape_valve_service
from services.hy_oas_service import get_hy_oas_state
from services.llm_service import generate_analyst_report, is_memory_safe
from services.notification_dispatcher import notify, notify_many

logger = logging.getLogger(__name__)

# 逃生閥封鎖時取代「BOXX → 核心指數」建議的輪動行
_ESCAPE_VALVE_ROTATION_LINE = "逃生閥啟動：暫停轉泊核心指數，維持 BOXX"
# 體制切換的輪動方向與金額在新配置規則上線前不顯示（舊方向與新規則相反）
_CORE_ROTATION_PENDING_LINE = "核心輪動：新配置規則上線前暫不建議"


class AnalystAgent(commands.Cog):
    def __init__(self, bot: Any):
        self.bot = bot
        self._last_pre_market_date: date | None = None
        self._last_post_market_date: date | None = None
        self.pre_market_loop.start()
        self.post_market_loop.start()

    def cog_unload(self) -> None:  # type: ignore
        self.pre_market_loop.cancel()
        self.post_market_loop.cancel()

    # ──────────────────────────────────────────────────────────────────────────
    # Utility helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _get_tw_time_str(self) -> str:
        """Return current Taiwan time (UTC+8) as a formatted tag."""
        now_tw = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8)))
        return now_tw.strftime("[%H:%M UTC+8]")

    async def _fetch_macro_data(self) -> dict:
        """Thin wrapper around macro_runner.fetch_macro_data for test-mock compatibility."""
        return await macro_runner.fetch_macro_data()

    # ──────────────────────────────────────────────────────────────────────────
    # Scheduler loops
    # ──────────────────────────────────────────────────────────────────────────

    # ==========================================
    # 🚀 1. 盤前總覽：開盤前 30 分鐘啟動
    # ==========================================
    @tasks.loop(count=1)
    async def pre_market_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            target = get_next_market_target_time("open", offset_minutes=-30)
            sleep_secs = get_sleep_seconds(target)
            logger.info(
                f"🤖 [Analyst Pre-Market] 下次執行時間: {target} (倒數 {sleep_secs / 3600:.2f} 小時)"
            )
            await asyncio.sleep(sleep_secs)

            if target is None:
                logger.warning(
                    "🤖 [Analyst Pre-Market] 未取得市場目標時間，略過本次排程並重試。"
                )
                await asyncio.sleep(60)
                continue

            target_date: date | None = (
                target.date() if isinstance(target, datetime) else None
            )
            if target_date is not None and self._last_pre_market_date == target_date:
                logger.info(
                    f"🤖 [Analyst Pre-Market] 交易日 {target_date} 盤前報告已發送過，略過重複執行。"
                )
                await asyncio.sleep(60)
                continue

            while target is not None and (rem_secs := get_sleep_seconds(target)) > 2.0:
                logger.info(
                    f"🤖 [Analyst Pre-Market] 尚未到達目標時間 {target}，補睡 {rem_secs:.1f} 秒..."
                )
                await asyncio.sleep(rem_secs)

            try:
                if not getattr(self.bot, "_is_leader_instance", True):
                    await asyncio.sleep(30)
                    continue
                logger.info("🤖 [Analyst Pre-Market] 啟動盤前綜合宏觀與自選股報告...")
                await self.dispatch_pre_market_briefing()
                if target_date is not None:
                    self._last_pre_market_date = target_date
            except Exception as e:
                logger.error(f"Analyst Pre-Market loop error: {e}")

            await asyncio.sleep(60)

    # ==========================================
    # 🚀 3. 盤後策略：收盤後 15 分鐘啟動
    # ==========================================
    @tasks.loop(count=1)
    async def post_market_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            target = get_next_market_target_time("close", offset_minutes=15)
            sleep_secs = get_sleep_seconds(target)
            logger.info(
                f"🤖 [Analyst Post-Market] 下次執行時間: {target} (倒數 {sleep_secs / 3600:.2f} 小時)"
            )
            await asyncio.sleep(sleep_secs)

            if target is None:
                logger.warning(
                    "🤖 [Analyst Post-Market] 未取得市場目標時間，略過本次排程並重試。"
                )
                await asyncio.sleep(60)
                continue

            target_date: date | None = (
                target.date() if isinstance(target, datetime) else None
            )
            if target_date is not None and self._last_post_market_date == target_date:
                logger.info(
                    f"🤖 [Analyst Post-Market] 交易日 {target_date} 盤後報告已發送過，略過重複執行。"
                )
                await asyncio.sleep(60)
                continue

            while target is not None and (rem_secs := get_sleep_seconds(target)) > 2.0:
                logger.info(
                    f"🤖 [Analyst Post-Market] 尚未到達目標時間 {target}，補睡 {rem_secs:.1f} 秒..."
                )
                await asyncio.sleep(rem_secs)

            try:
                if not getattr(self.bot, "_is_leader_instance", True):
                    await asyncio.sleep(30)
                    continue
                logger.info(
                    "🤖 [Analyst Post-Market] 啟動盤後綜合風險與 AI 策略報告流程..."
                )
                await self.dispatch_post_market_intelligence()
                if target_date is not None:
                    self._last_post_market_date = target_date
            except Exception as e:
                logger.error(f"Analyst Post-Market loop error: {e}")

            await asyncio.sleep(60)

    # ──────────────────────────────────────────────────────────────────────────
    # Pre-market briefing
    # ──────────────────────────────────────────────────────────────────────────

    async def _load_hy_oas_safe(self) -> HyOasState:
        """讀取 HY OAS 節流閥狀態（永不拋例外）。"""
        try:
            return await get_hy_oas_state()
        except Exception as e:
            logger.warning(f"[AnalystAgent] 讀取 HY OAS 節流狀態失敗: {e}")
            return HY_OAS_UNAVAILABLE_STATE

    async def _build_regime_status_field(
        self, uid: int, *, hy_state: HyOasState | None = None
    ) -> tuple[str, str, bool] | None:
        """組裝 Beat-the-Market 雙模態、解鎖開關與核心基地輪動欄位（永不拋例外）。"""
        field_name = "🧭 雙模態體制與核心輪動"
        try:
            from market_analysis import index_microstructure, trading_orchestration
            from market_analysis.push_engine.capital_guard import (
                SAFETY_RED_LINE_USD,
                compute_core_parking_plan,
                evaluate_core_rotation,
            )
            from market_analysis.push_engine.router import (
                relabel_unavailable_hy,
                route_regime,
            )
            from market_analysis.regime_profile import (
                REGIME_PROFILE_CONSERVATIVE,
                format_unlock_switches,
                profile_mode_label,
            )
            from services import account_snapshot, regime_profile_service

            inputs: Any = None
            try:
                inputs = await index_microstructure.get_market_regime_inputs()
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 取得體制輸入失敗: {e}")

            cc_unlock: bool | None = None
            try:
                cc_unlock = bool(
                    await trading_orchestration.is_covered_call_unlock_allowed()
                )
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 取得 CC 解鎖狀態失敗: {e}")

            guard_profile = REGIME_PROFILE_CONSERVATIVE
            prev_regime: str | None = None
            # 體制設定只讀一次，守門與進場參數組共用
            profile_inputs: Any = None
            try:
                profile_inputs = await regime_profile_service.load_effective_inputs(uid)
                _, selector_state, read_ok = profile_inputs
                if read_ok and selector_state is not None:
                    prev_regime = selector_state.last_regime
                loaded_guard = await regime_profile_service.get_guard_profile(
                    uid, inputs=profile_inputs
                )
                if loaded_guard is not None:
                    guard_profile = loaded_guard
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 讀取體制設定失敗: {e}")

            resolved_hy_state = (
                hy_state if hy_state is not None else await self._load_hy_oas_safe()
            )
            decision = route_regime(
                inputs.spy_spot if inputs else None,
                inputs.gamma_flip if inputs else None,
                inputs.vix if inputs else None,
                inputs.vts_ratio if inputs else None,
                None if cc_unlock is None else (not cc_unlock),
                guard_profile=guard_profile,
                hy_oas_tier=resolved_hy_state.effective_tier,
                hy_oas_hysteresis_locked=resolved_hy_state.hysteresis_locked,
                hy_oas_available=resolved_hy_state.data_available,
            )

            entry_profile = REGIME_PROFILE_CONSERVATIVE
            try:
                entry_profile = await regime_profile_service.get_entry_profile(
                    uid,
                    live_regime=decision.regime,
                    live_unlock_aggressive_equity=decision.unlock_aggressive_equity,
                    inputs=profile_inputs,
                )
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 讀取進場參數組失敗: {e}")

            mode_tag = profile_mode_label(entry_profile)
            mode_zh = "積極模式" if entry_profile.name == "AGGRESSIVE" else "保守模式"
            target_pct = abs(entry_profile.mdd_design_target_dd) * 100.0
            mode_line = f"風控分級：{mode_zh} MDD ≤ {target_pct:.1f}% {mode_tag}"
            if (
                guard_profile.name == "AGGRESSIVE"
                and entry_profile.name != "AGGRESSIVE"
            ):
                guard_pct = abs(guard_profile.mdd_design_target_dd) * 100.0
                mode_line += f"（守門遲滯維持 {guard_pct:.1f}%）"

            if decision.regime == "UNKNOWN":
                regime_line = "大盤體制：未知（市場快照缺失，採保守防禦）"
                switches_line = f"解鎖開關：{format_unlock_switches(None, None)}"
            else:
                buf_str = (
                    f"{decision.spx_buffer_pct:+.2f}%"
                    if decision.spx_buffer_pct is not None
                    else "--"
                )
                zone_note = ""
                if decision.regime == "B" and decision.regime_b_zone is not None:
                    zone_note = (
                        "（淺負）"
                        if decision.regime_b_zone == "SHALLOW"
                        else "（深負）"
                    )
                regime_line = (
                    f"大盤體制：體制 {decision.regime}{zone_note}（SPX 緩衝 {buf_str}）"
                )
                switches_line = "解鎖開關：" + format_unlock_switches(
                    decision.unlock_aggressive_equity,
                    decision.unlock_full_cc,
                )

            snap: account_snapshot.AccountSnapshot | None = None
            try:
                snap = await account_snapshot.load_account_snapshot(
                    self.bot, uid, need_nav=True
                )
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 讀取帳戶快照失敗: {e}")

            red_line = (
                max(SAFETY_RED_LINE_USD, float(snap.red_line))
                if snap is not None and snap.red_line is not None
                else SAFETY_RED_LINE_USD
            )
            red_line_note = (
                f"安全提領紅線：保留 ${red_line:,.0f}（基準 $13,000 底線不動用）"
                if red_line > SAFETY_RED_LINE_USD + 1e-9
                else f"安全提領紅線：保留 ${SAFETY_RED_LINE_USD:,.0f}（不動用）"
            )

            boxx_value: float | None = None
            if (
                snap is not None
                and snap.boxx_shares is not None
                and snap.boxx_price is not None
            ):
                boxx_value = float(snap.boxx_shares) * float(snap.boxx_price)

            cash_value = snap.cash if snap is not None else None
            core_index_value = snap.core_index_equity if snap is not None else None
            vts_ratio = inputs.vts_ratio if inputs is not None else None

            if (
                decision.regime == "UNKNOWN"
                or snap is None
                or boxx_value is None
                or cash_value is None
            ):
                rotation_line = (
                    "核心輪動（BOXX <-> SPY/QQQ）：市場或帳戶快照缺失，"
                    "暫維持高水位 BOXX 與現金緩衝"
                )
            elif prev_regime in ("A", "B", "C") and prev_regime != decision.regime:
                rotation = evaluate_core_rotation(
                    prev_regime,
                    decision.regime,
                    decision.spx_buffer_pct,
                    vts_ratio,
                    boxx_value,
                    cash_value,
                    core_index_value,
                    red_line=red_line,
                    nav=snap.nav,
                    hy_oas_tier=resolved_hy_state.effective_tier,
                    hy_oas_hysteresis_locked=resolved_hy_state.hysteresis_locked,
                )
                rotation_line = _CORE_ROTATION_PENDING_LINE
                if rotation.direction == "BOXX_TO_CORE" and (
                    await escape_valve_service.get_escape_valve_entry_block(uid)
                    is not None
                ):
                    rotation_line = _ESCAPE_VALVE_ROTATION_LINE
            else:
                parking = compute_core_parking_plan(
                    decision.regime,
                    decision.spx_buffer_pct,
                    vts_ratio,
                    boxx_value,
                    cash_value,
                    red_line=red_line,
                    core_index_value=(
                        0.0 if core_index_value is None else core_index_value
                    ),
                    nav=snap.nav,
                    hy_oas_tier=resolved_hy_state.effective_tier,
                    hy_oas_hysteresis_locked=resolved_hy_state.hysteresis_locked,
                )
                parking_reason = relabel_unavailable_hy(
                    parking.reasons,
                    hy_oas_available=resolved_hy_state.data_available,
                )[0]
                rotation_line = f"核心輪動（BOXX <-> SPY/QQQ）：{parking_reason}"
                if parking.allowed and (
                    await escape_valve_service.get_escape_valve_entry_block(uid)
                    is not None
                ):
                    rotation_line = _ESCAPE_VALVE_ROTATION_LINE

            hy_lines = [
                f"HY OAS 降速器：{format_hy_oas_status_line(resolved_hy_state)}"
            ]
            action_flags = format_hy_oas_action_flags(resolved_hy_state)
            if action_flags:
                hy_lines.append(f"HY OAS 動作旗標：{'／'.join(action_flags)}")

            value = "\n".join(
                [
                    *hy_lines,
                    mode_line,
                    regime_line,
                    switches_line,
                    rotation_line,
                    red_line_note,
                ]
            )
            return field_name, value, False
        except Exception as e:
            logger.warning(f"[AnalystAgent] uid={uid} 組裝體制狀態欄位失敗: {e}")
            return None

    async def dispatch_pre_market_briefing(self) -> None:
        # 0. 盤前更新 FedWatch 數據
        try:
            from services.calendar_service import calendar_service

            await calendar_service.update_fedwatch_probability()
        except Exception as e:
            logger.warning(f"更新 FedWatch 概率失敗: {e}")

        # 1. 宏觀資料
        macro_data = await self._fetch_macro_data()
        macro_alerts = macro_runner.build_macro_alerts(macro_data)

        # 2. 財報預警資料
        warning_days = 14
        from services.trading_service import TradingService

        ts = TradingService(self.bot)
        user_earnings_data = await ts.get_pre_market_alerts_data(
            warning_days=warning_days
        )

        # 3. 引用基本面次日候選名單 (唯讀查詢，至多 10 檔)
        fundamental_candidates = await asyncio.to_thread(
            database.get_latest_watch_candidates, 10
        )
        # 名單應為前一個已收盤交易日 20:00 產出；較舊者視為過期（盤前簡報不展示）
        fundamental_expected_date: str | None = None
        try:
            fundamental_expected_date = await asyncio.to_thread(
                get_last_completed_trading_date
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[AnalystAgent] 無法推算前一交易日，候選名單不做過期判定: {e}"
            )

        hy_state = await self._load_hy_oas_safe()
        user_ids = database.get_all_user_ids()
        from cogs.embed_builder import build_pre_market_briefing_embed

        for uid in user_ids:
            if not database.is_notification_enabled(uid, "briefing_pre_market"):
                continue
            u_data = user_earnings_data.get(uid, {"alerts": [], "scanned_symbols": []})

            formatted_alerts = []
            for alert in u_data["alerts"]:
                e_date_str = (
                    alert["earnings_date"].strftime("%Y-%m-%d")
                    if isinstance(alert["earnings_date"], datetime)
                    or hasattr(alert["earnings_date"], "strftime")
                    else str(alert["earnings_date"])
                )
                formatted_alerts.append(
                    {
                        "symbol": alert["symbol"],
                        "is_portfolio": alert["is_portfolio"],
                        "earnings_date": e_date_str,
                        "days_left": alert["days_left"],
                    }
                )

            from services.mdd_guard_service import build_mdd_report_field

            mdd_field = await build_mdd_report_field(uid)
            status_field = await self._build_regime_status_field(uid, hy_state=hy_state)

            embed = build_pre_market_briefing_embed(
                macro_data=macro_data,
                alerts=macro_alerts,
                earnings_alerts=formatted_alerts,
                scanned_symbols=u_data["scanned_symbols"],
                warning_days=warning_days,
                fundamental_candidates=fundamental_candidates,
                fundamental_expected_date=fundamental_expected_date,
                mdd_fields=[mdd_field],
                regime_status_fields=(
                    [status_field] if status_field is not None else None
                ),
                hy_oas_state=hy_state,
            )
            await notify(self.bot, uid, "briefing_pre_market", embed=embed)

            # 宏觀逃頂簡報
            try:
                fomc_embed = await self.run_fomc_escape_window_analysis(uid)
                if fomc_embed:
                    await notify(self.bot, uid, "briefing_pre_market", embed=fomc_embed)
            except Exception as e:
                logger.error(f"推送宏觀逃頂簡報 Embed 失敗: {e}")

    # ──────────────────────────────────────────────────────────────────────────
    # Post-market intelligence
    # ──────────────────────────────────────────────────────────────────────────

    async def dispatch_post_market_intelligence(self) -> None:
        # 1. 清除舊快取
        try:
            purged_rows = await asyncio.to_thread(database.purge_old_cache, days=30)
            logger.info(
                f"🧹 financials_cache 清理完成，刪除 {purged_rows} 筆 30 天前資料"
            )
        except Exception as e:
            logger.warning(f"financials_cache 清理失敗: {e}")

        # 2. 板塊輪動資料 (run once for all users)
        sector_rotation_data = await self.gather_sector_rotation_data()

        # 3. 用戶投資組合風險指標
        from services.trading_service import TradingService

        ts = TradingService(self.bot)
        gather_failed = False
        try:
            user_reports = await ts.get_after_market_report_data()
        except Exception as e:
            logger.error(f"Error gathering after market report data: {e}")
            user_reports = {}
            gather_failed = True

        hy_state = await self._load_hy_oas_safe()
        user_ids = database.get_all_user_ids()
        today_ny = datetime.now(ny_tz).date()
        special_info = get_special_settlement_info(today_ny)
        from cogs.embed_builder import build_post_market_intelligence_embed

        for uid in user_ids:
            if not database.is_notification_enabled(uid, "briefing_post_market"):
                continue

            user_ctx = database.get_full_user_context(uid)

            u_report = user_reports.get(uid, {})
            report_failed = gather_failed or bool(u_report.get("report_failed"))
            report_lines = u_report.get("report_lines", [])
            hedge_analysis = u_report.get("hedge_analysis", {})
            runway = u_report.get("runway")
            runway_stale = bool(u_report.get("runway_stale", False))
            if runway is None:
                from services.withdrawal_runway_service import get_runway_display

                runway, runway_stale = await get_runway_display(uid)

            ai_commentary = None
            if user_ctx.enable_analyst_agent:
                # 4. 記憶體安全閘 (RAM + Swap 綜合使用率 < 85%)
                if not is_memory_safe():
                    logger.warning(
                        f"🚨 [Memory Gate] System memory unsafe (RAM+Swap >= 85%), "
                        f"AI Commentary suspended for user {uid}"
                    )
                    ai_commentary = (
                        "⚠️ [Memory Gate] 系統記憶體使用率高於 85%，"
                        "為確保系統穩定，盤後 AI 深度分析與歸因點評已暫停。"
                    )
                else:
                    from models.quant import (
                        PORTFOLIO_BETA_TARGET_MAX,
                        PORTFOLIO_BETA_TARGET_MIN,
                    )

                    spy_px = sector_rotation_data["spy_price"]
                    risk_metrics = u_report.get("risk_metrics") or {}
                    hedge = hedge_analysis or {}

                    def _hedge_val(key: str) -> Any:
                        val = hedge.get(key)
                        return round(float(val), 2) if val is not None else None

                    if report_failed:
                        report_status = "failed"
                    elif uid not in user_reports:
                        report_status = "no_positions"
                    else:
                        report_status = "ok"
                    macro_snapshot: dict[str, Any] = {
                        "vix": sector_rotation_data["vix"],
                        "vix_tier": sector_rotation_data["vix_tier_name"],
                        "spy_price": (
                            spy_px if spy_px is not None and spy_px > 0 else None
                        ),
                    }
                    if special_info is not None:
                        macro_snapshot["special_settlement_day"] = (
                            special_info.to_dict()
                        )
                    raw_data = {
                        "report_status": report_status,
                        "macro_snapshot": macro_snapshot,
                        "pnl_attribution_since_entry": {
                            "scope": hedge.get("scope"),
                            "total_net_pnl": _hedge_val("net_pnl"),
                            "alpha_selection_pnl": _hedge_val("alpha_contribution"),
                            "hedge_pnl": _hedge_val("hedge_contribution"),
                            "unpriced_count": hedge.get("unpriced_count"),
                            "uncosted_count": hedge.get("uncosted_count"),
                        },
                        "aggregate_risk_metrics": {
                            "total_theta": risk_metrics.get("total_theta"),
                            "total_beta_delta": risk_metrics.get("total_beta_delta"),
                            "net_delta_exposure_pct": risk_metrics.get("exposure_pct"),
                            "margin_heat_pct": risk_metrics.get("portfolio_heat"),
                            "total_margin_used": risk_metrics.get("total_margin_used"),
                            "portfolio_beta": risk_metrics.get("portfolio_beta"),
                            "portfolio_beta_target_band": (
                                f"{PORTFOLIO_BETA_TARGET_MIN:.2f}x-"
                                f"{PORTFOLIO_BETA_TARGET_MAX:.2f}x"
                            ),
                            "withdrawal_runway": (
                                {
                                    "stress_years": round(runway.stress_years, 1),
                                    "gfc_years": round(runway.gfc_years, 1),
                                    "dotcom_years": round(runway.dotcom_years, 1),
                                    "zero_return_years": round(runway.zero_years, 1),
                                    "capped_at_10y": runway.capped,
                                }
                                if runway is not None
                                else None
                            ),
                        },
                        "positions": list(u_report.get("positions") or [])[:20],
                        "sectors": sector_rotation_data["sectors"],
                        "poly_events": sector_rotation_data["poly_events"],
                        "spy_max_pain": sector_rotation_data["spy_max_pain"],
                    }
                    time_str = datetime.now().strftime("%Y-%m-%d")
                    report_type = f"{time_str} 盤後綜合風險與 AI 策略報告"
                    if special_info is not None:
                        report_type = f"{report_type} {special_info.formatted_label}"
                    try:
                        ai_commentary = await generate_analyst_report(
                            report_type, raw_data
                        )
                    except Exception as e:
                        logger.error(
                            f"Error generating analyst report for user {uid}: {e}"
                        )
                        ai_commentary = "⚠️ 無法生成 AI 報告分析。"

            downside_fields = None
            if report_failed:
                # 結算失敗：不帶對沖與下行欄位，避免出現 $+0.00 之類的假數字
                hedge_analysis = {}
            else:
                try:
                    from cogs.embed_builders.alert_embeds.downside_alerts import (
                        create_downside_snapshot_fields,
                    )
                    from services.downside_risk_service import (
                        get_downside_snapshots,
                    )

                    simulated, realized = await get_downside_snapshots(uid)
                    downside_fields = create_downside_snapshot_fields(
                        simulated, realized
                    )
                except Exception as e:
                    logger.warning(f"盤後戰報下行風險快照失敗 (uid={uid}): {e}")

                from services.mdd_guard_service import build_mdd_report_field

                downside_fields = [
                    *(downside_fields or []),
                    await build_mdd_report_field(uid),
                ]

            status_field = await self._build_regime_status_field(uid, hy_state=hy_state)
            embeds = build_post_market_intelligence_embed(
                report_lines=report_lines,
                hedge_analysis=hedge_analysis,
                runway=runway,
                runway_stale=runway_stale,
                sectors_data=sector_rotation_data["sectors"],
                ai_commentary=ai_commentary,
                downside_fields=downside_fields,
                report_failed=report_failed,
                report_date=today_ny,
                regime_status_fields=(
                    [status_field] if status_field is not None else None
                ),
                hy_oas_state=hy_state,
            )
            await notify_many(self.bot, uid, "briefing_post_market", embeds)

    # ──────────────────────────────────────────────────────────────────────────
    # Runner wrappers — thin delegates to runner sub-modules
    # ──────────────────────────────────────────────────────────────────────────

    async def run_macro_scan(self) -> Any:
        return await macro_runner.run_macro_scan()

    async def run_premarket_earnings(self) -> Any:
        return await earnings_runner.run_premarket_earnings()

    async def run_market_open_liquidity(self) -> Any:
        return await sector_runner.run_market_open_liquidity()

    async def run_deep_research(self) -> Any:
        return await sector_runner.run_deep_research()

    async def run_portfolio_hedging(self) -> Any:
        return await portfolio_runner.run_portfolio_hedging()

    async def run_postmarket_summary(self) -> Any:
        return await portfolio_runner.run_postmarket_summary()

    async def run_sector_flow_report(self) -> Any:
        return await sector_runner.run_sector_flow_report(self.bot)

    async def run_next_day_strategy(self) -> Any:
        return await strategy_runner.run_next_day_strategy(self._fetch_macro_data)

    async def run_fomc_escape_window_analysis(
        self, user_id: int
    ) -> discord.Embed | None:
        return await strategy_runner.run_fomc_escape_window_analysis(user_id)

    async def gather_sector_rotation_data(self) -> dict:
        return await sector_runner.gather_sector_rotation_data(self.bot)


async def setup(bot: Any):  # type: ignore
    await bot.add_cog(AnalystAgent(bot))
