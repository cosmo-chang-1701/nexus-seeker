"""
cogs/trading/after_market.py

盤後結算報告排程 (16:15 ET) 及共用 pipeline 邏輯。
"""

import asyncio
from typing import Any
import logging
from datetime import datetime, time
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks, commands

import database
import market_time
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE, HyOasState
from market_analysis.option_expiry_calendar import get_special_settlement_info
from services.hy_oas_service import get_hy_oas_state
from services.notification_dispatcher import notify
from services.trading_service import TradingService
from cogs.embed_builder import create_portfolio_report_embed

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


class AfterMarketCog(commands.Cog):
    """盤後結算報告排程與 pipeline。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.trading_service = TradingService(bot)
        self.dynamic_after_market_report.start()

    async def cog_unload(self) -> None:
        self.dynamic_after_market_report.cancel()

    @tasks.loop(time=time(hour=16, minute=15, tzinfo=ny_tz))
    async def dynamic_after_market_report(self) -> None:
        """16:15：持倉結算與防禦維護（盤後報告統一由 AnalystAgent.dispatch_post_market_intelligence 發送）"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        now_ny = datetime.now(ny_tz)
        today = now_ny.date()

        schedule = market_time.nyse_calendar.schedule(start_date=today, end_date=today)
        if schedule.empty:
            return

        logger.info("Starting dynamic_after_market_report maintenance task.")

        try:
            purged_rows = await asyncio.to_thread(database.purge_old_cache, days=30)
            logger.info(
                f"🧹 financials_cache 清理完成，刪除 {purged_rows} 筆 30 天前資料"
            )
        except Exception as e:
            logger.warning(f"financials_cache 清理失敗: {e}")

        # 情緒指標日級規範快照：把今天的盤中最後一筆觀測寫入 252 交易日母體。
        # 純 DB 重採樣、不抓網路（收盤後期權鏈報價不可靠）；半日市以行事曆的
        # 實際收盤時刻為界，因此 16:15 單一時點即可涵蓋。
        try:
            from market_analysis.sentiment.canonical_history import (
                snapshot_trading_day,
            )

            await snapshot_trading_day(today.strftime("%Y-%m-%d"))
        except Exception as e:
            logger.error(f"情緒指標日級快照失敗: {e}")

        # 投組下行風險：重建模擬報酬序列、寫入 NAV 快照 (portfolio_nav_daily)、
        # 以完整日線判定回撤階梯與 CVaR 預算（services/downside_risk_service.py）
        try:
            from services.downside_risk_service import run_daily_downside_job

            await run_daily_downside_job(self.bot, today)
        except Exception as e:
            logger.error(f"投組下行風險收盤檢查失敗: {e}")

        # 30D 滾動回撤守門：須在 NAV 快照寫入之後（services/mdd_guard_service.py）
        try:
            from services.mdd_guard_service import run_mdd_eod_job

            await run_mdd_eod_job(self.bot, today)
        except Exception as e:
            logger.error(f"MDD 守門收盤判定失敗: {e}")

        # 總經訊號乾跑記錄：計算候選總經指標與三態判定，只寫入 macro_signal_log /
        # macro_regime_log，不推播、不影響任何建議（services/macro_signal_service.py）
        try:
            from services.macro_signal_service import run_macro_signal_job

            await run_macro_signal_job(self.bot, today)
        except Exception as e:
            logger.error(f"總經訊號乾跑記錄失敗: {e}")

        # 提領跑道：須在 NAV 快照（下行風險任務）與 CPI 觀測（總經任務）之後；
        # 寫入快照後推播壓力跑道警示與提領提醒（services/withdrawal_runway_service.py）
        try:
            from services.withdrawal_runway_service import run_withdrawal_runway_job

            await run_withdrawal_runway_job(self.bot, today)
        except Exception as e:
            logger.error(f"提領跑道快照計算失敗: {e}")

        # 配置偏離提醒：順序：須在提領跑道快照之後（扣除下次提領預留需讀當日跑道快照）；
        # 固定比例、不擇時（services/allocation_drift_service.py）
        try:
            from services.allocation_drift_service import run_allocation_drift_job

            await run_allocation_drift_job(self.bot, today)
        except Exception as e:
            logger.error(f"配置偏離提醒檢查失敗: {e}")

    @dynamic_after_market_report.before_loop
    async def before_dynamic_after_market_report(self) -> None:
        await self.bot.wait_until_ready()

    async def _run_after_market_report_pipeline(
        self, dry_run: bool = False, triggered_by: Any = None
    ) -> Any:
        """共用盤後報告流程：支援排程與手動 dry-run。"""
        if not dry_run:
            analyst_cog = self.bot.get_cog("AnalystAgent")
            if analyst_cog and hasattr(
                analyst_cog, "dispatch_post_market_intelligence"
            ):
                await analyst_cog.dispatch_post_market_intelligence()
                return {
                    "users_total": len(database.get_all_user_ids()),
                    "users_queued": len(database.get_all_user_ids()),
                    "users_skipped": 0,
                    "users_failed": 0,
                    "errors": [],
                }
        today_ny = datetime.now(ny_tz).date()
        special_info = get_special_settlement_info(today_ny)

        mode = "DRY-RUN" if dry_run else "SEND"
        stats: dict[str, Any] = {
            "users_total": 0,
            "users_queued": 0,
            "users_skipped": 0,
            "users_failed": 0,
            "errors": [],
        }
        if special_info is not None:
            stats["special_settlement_tag"] = special_info.formatted_label
            logger.info(
                f"[AfterMarketReport] Special settlement date={today_ny.isoformat()} "
                f"tag={special_info.formatted_label}"
            )

        logger.info(f"[AfterMarketReport] Start pipeline mode={mode}")

        try:
            user_reports = await self.trading_service.get_after_market_report_data()
        except Exception:
            logger.exception("盤後報告資料彙整失敗，本輪略過發送。")
            return stats

        stats["users_total"] = len(user_reports)
        logger.info(
            f"[AfterMarketReport] mode={mode}, users_total={stats['users_total']}"
        )

        hy_state: HyOasState = INITIAL_HY_OAS_STATE
        try:
            hy_state = await get_hy_oas_state()
        except Exception as e:
            logger.warning(f"[AfterMarketReport] 讀取 HY OAS 節流狀態失敗: {e}")

        for uid, data in user_reports.items():
            if data.get("report_failed"):
                # 結算失敗不可渲染成「無持倉資料」(fail-open)
                stats["users_failed"] += 1
                stats["errors"].append(f"report_failed: uid={uid}")
                logger.error(f"盤後報告結算失敗，略過發送，uid={uid}")
                continue
            report_lines = data.get("report_lines", [])
            hedge_analysis = data.get("hedge_analysis", {})
            runway = data.get("runway")
            runway_stale = bool(data.get("runway_stale", False))

            try:
                embed = create_portfolio_report_embed(
                    report_lines,
                    hedge_analysis,
                    runway,
                    runway_stale,
                    report_date=today_ny,
                    hy_oas_state=hy_state,
                )
            except Exception:
                stats["users_failed"] += 1
                err = f"embed_build_failed: uid={uid}"
                stats["errors"].append(err)
                logger.exception(f"建立盤後報告 Embed 失敗，uid={uid}")
                continue

            # 依欄位名稱統計（首欄為提領跑道，次欄為財務摘要，位置不固定）
            def _chars(prefix: str) -> int:
                return sum(
                    len(f.value or "")
                    for f in embed.fields
                    if (f.name or "").startswith(prefix)
                )

            position_chars = _chars("📊 持倉明細")
            macro_chars = _chars("🌐")
            hedge_chars = _chars("🛡️")
            logger.info(
                f"[AfterMarketReport] uid={uid}, mode={mode}, lines={len(report_lines)}, "
                f"fields={len(embed.fields)}, chars=({position_chars},{macro_chars},{hedge_chars})"
            )

            if dry_run:
                stats["users_skipped"] += 1
                continue

            try:
                user = await self.bot.fetch_user(uid)
            except discord.NotFound:
                stats["users_skipped"] += 1
                logger.warning(f"盤後報告略過：找不到用戶 uid={uid}")
                continue
            except discord.Forbidden:
                stats["users_skipped"] += 1
                logger.warning(f"盤後報告略過：無權限讀取用戶 uid={uid}")
                continue
            except Exception:
                stats["users_failed"] += 1
                err = f"fetch_user_failed: uid={uid}"
                stats["errors"].append(err)
                logger.exception(f"盤後報告 fetch_user 失敗，uid={uid}")
                continue

            if not user:
                stats["users_skipped"] += 1
                logger.warning(f"盤後報告略過：fetch_user 回傳空值，uid={uid}")
                continue

            try:
                if await notify(self.bot, uid, "briefing_post_market", embed=embed):
                    stats["users_queued"] += 1
                    logger.info(f"盤後風險結算報告已排入 DM 佇列，uid={uid}")
                else:
                    logger.info(
                        f"盤後風險結算報告未入列（非 leader、頻道關閉或今日已送），uid={uid}"
                    )
            except discord.Forbidden:
                stats["users_skipped"] += 1
                logger.warning(f"無法發送私訊給用戶 {uid}")
            except Exception as e:
                stats["users_failed"] += 1
                err = f"queue_dm_failed: uid={uid}, err={e}"
                stats["errors"].append(err)
                logger.error(f"發送盤後報告失敗，uid={uid}：{e}")

        if stats["errors"]:
            logger.warning(
                f"[AfterMarketReport] mode={mode}, errors={stats['errors'][:10]}"
            )

        logger.info(
            f"[AfterMarketReport] Finished mode={mode}, "
            f"users_total={stats['users_total']}, users_queued={stats['users_queued']}, "
            f"users_skipped={stats['users_skipped']}, users_failed={stats['users_failed']}"
        )

        if triggered_by and stats["errors"]:
            await triggered_by.send(
                "⚠️ force_after_report 已完成，但有錯誤。\n"
                f"錯誤摘要: `{'; '.join(stats['errors'][:5])}`"
            )
        return stats


async def setup(bot: Any) -> None:
    await bot.add_cog(AfterMarketCog(bot))
