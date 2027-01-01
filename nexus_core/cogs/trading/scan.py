"""
cogs/trading/scan.py

盤中市場掃描邏輯：_run_market_scan_logic、_should_send_alert。
推播僅有 DDP（戴維斯雙擊，alpha_market_signals）。
"""

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from discord.ext import commands

import database
from database import ddp_sent
from market_analysis import ddp_rules
from market_analysis.ddp_inspector import tier_covered
from services import ddp_lock_service
from services.intraday_scanner_gate import is_scanner_enabled
from services.notification_dispatcher import is_channel_enabled, notify
from services.trading_service import TradingService

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


class MarketScanCog(commands.Cog):
    """盤中市場掃描邏輯（DDP）。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.trading_service = TradingService(bot)
        # 已入列但送達紀錄寫入失敗的 (uid, symbol, 財季, 等級)；僅存於本行程
        self._unrecorded_sent: set[tuple[int, str, str, str]] = set()

    async def _should_send_alert(self, uid: int, symbol: str, alert_mode: int) -> bool:
        """
        根據使用者的警報模式與標的是否在持倉中，決定是否發送通知。
        0=OFF, 1=ALL, 2=PORTFOLIO_ONLY
        """
        if alert_mode == 0:
            return False
        if alert_mode == 1:
            return True
        if alert_mode == 2:
            return database.is_symbol_in_portfolio(uid, symbol)
        return True

    async def _push_ddp(
        self,
        report: dict[str, Any],
        recipients: list[tuple[int, ddp_rules.DdpEntryLock]],
        level: str,
        today_str: str,
    ) -> None:
        """每位使用者每標的每財季每等級只送一次，且送過高等級後不再送低等級。

        卡片實際入列才記為已送（頻道關閉不消耗）；送達紀錄讀取失敗不發送。
        `ddp_signals` 僅保存訊號歷史，不作為推播閘門。
        """
        if not recipients:
            return
        await self.trading_service.ddp_inspector.record_signal(report, level)

        from cogs.embed_builder import create_ddp_embed

        sym = report["symbol"]
        period = str(report.get("fiscal_period") or "")
        for uid, lock in recipients:
            try:
                sent_tiers = await asyncio.to_thread(
                    ddp_sent.get_sent_tiers, uid, sym, period
                )
            except Exception as e:
                logger.error(f"[Scan] 使用者 {uid} {sym} DDP 送達紀錄讀取失敗: {e}")
                continue
            sent_tiers |= {
                tier
                for u, s, p, tier in self._unrecorded_sent
                if (u, s, p) == (uid, sym, period)
            }
            if tier_covered(sent_tiers, level):
                continue
            # 旗標含財季：同日換季時，舊財季的旗標不得被當成新財季已送
            dedup_key = f"ddp_alert_{uid}_{sym}_{level}_{today_str}_{period}"
            try:
                queued = await notify(
                    self.bot,
                    uid,
                    "alpha_market_signals",
                    embed=create_ddp_embed(report, lock),
                    dedup_key=dedup_key,
                )
                # 未入列但旗標已存在：先前已入列而送達紀錄未寫成，補記
                if not queued:
                    queued = bool(
                        await asyncio.to_thread(database.get_kv_cache, dedup_key)
                    )
            except TimeoutError:
                # 寫入佇列逾時結果不明（可能稍後提交），視為已入列避免重送
                logger.error(f"[Scan] 使用者 {uid} {sym} DDP 入列逾時")
                queued = True
            except Exception as e:
                logger.error(f"[Scan] 使用者 {uid} {sym} DDP 推播失敗: {e}")
                continue
            if not queued:
                continue
            try:
                await ddp_sent.mark_sent(uid, sym, period, level)
            except Exception as e:
                self._unrecorded_sent.add((uid, sym, period, level))
                logger.error(f"[Scan] 使用者 {uid} {sym} DDP 送達紀錄寫入失敗: {e}")

    async def _push_auto_ddp(
        self,
        ddp_results: list[dict[str, Any]],
        recipients_by_symbol: dict[str, list[int]],
        today_str: str,
    ) -> None:
        """依等級與進場狀態鎖分流推播。

        觀察級只給帳戶未封鎖者；啟動級分別送封鎖卡與啟動卡，
        解除封鎖後訊號仍成立時可補送啟動卡。
        """
        # 帳戶鎖每輪每人、大盤體制每輪只查一次
        account_locks: dict[int, ddp_rules.DdpEntryLock] = {}
        regime: Optional[str] = None

        for report in ddp_results:
            # 日線缺失或過期的降級結果不記錄、不推播
            if report.get("technicals_ok") is False:
                continue
            recipients = recipients_by_symbol.get(report["symbol"], [])
            if not recipients:
                continue

            for uid in recipients:
                if uid not in account_locks:
                    account_locks[uid] = await ddp_lock_service.get_account_entry_lock(
                        uid
                    )

            if report.get("tier") != ddp_rules.ACTIONABLE:
                await self._push_ddp(
                    report,
                    [
                        (uid, account_locks[uid])
                        for uid in recipients
                        if not account_locks[uid].account_blocked
                    ],
                    ddp_rules.WATCHLIST,
                    today_str,
                )
                continue

            if regime is None:
                regime = await ddp_lock_service.get_ddp_regime()
            locks = [
                (uid, ddp_lock_service.apply_regime(account_locks[uid], regime))
                for uid in recipients
            ]
            await self._push_ddp(
                report,
                [item for item in locks if item[1].locked],
                ddp_rules.ACTIONABLE_LOCKED,
                today_str,
            )
            await self._push_ddp(
                report,
                [item for item in locks if not item[1].locked],
                ddp_rules.ACTIONABLE,
                today_str,
            )

    async def _reply_forced_ddp(
        self, ddp_results: list[dict[str, Any]], triggered_by: Any
    ) -> None:
        """強制掃描結果只回覆呼叫者，狀態鎖以呼叫者帳戶查詢。"""
        from cogs.embed_builder import create_ddp_embed

        lock: Optional[ddp_rules.DdpEntryLock] = None
        for report in ddp_results:
            if lock is None and report.get("tier") == ddp_rules.ACTIONABLE:
                lock = await ddp_lock_service.get_ddp_entry_lock(triggered_by.id)
            await triggered_by.send(embed=create_ddp_embed(report, lock))

    async def _run_market_scan_logic(
        self, is_auto: Any = True, triggered_by: Any = None
    ) -> None:
        """共用的掃描核心邏輯，協調 Service 計算與 Discord 訊息發送。"""
        try:
            if not is_auto and triggered_by:
                await triggered_by.send("🔍 **開始掃描標的...**")

            # 自動掃描每日每標的只推一次（DDP 另以使用者＋財季＋等級去重 ddp_sent）；
            # 管理員強制掃描的 DDP 只回覆管理員本人。
            today_str = datetime.now(ny_tz).strftime("%Y%m%d")
            replied = False

            # 🚀 1. 執行 DDP 掃描 (Davis Double Play)
            all_watchlists = database.get_all_watchlist()
            if not is_auto:
                # 強制掃描：保留全量標的掃描並僅回覆觸發的管理員（不寫 ddp_signals／ddp_sent）
                symbols_all = sorted({row[1] for row in all_watchlists})
                if symbols_all:
                    ddp_results = await self.trading_service.run_ddp_scan(symbols_all)
                    if ddp_results and triggered_by:
                        await self._reply_forced_ddp(ddp_results, triggered_by)
                        replied = True
            else:
                # 自動掃描：先篩選出實際符合資格的收件人與標的，無人可收的標的直接略過掃描
                user_context_cache: dict[int, Any] = {}
                user_eligible_cache: dict[int, bool] = {}
                eligible_recipients_by_symbol: dict[str, list[int]] = {}

                for uid, watch_sym, _ in all_watchlists:
                    if uid not in user_eligible_cache:
                        if not await is_scanner_enabled(uid, "market_macro_ddp"):
                            user_eligible_cache[uid] = False
                            continue
                        if not await is_channel_enabled(uid, "alpha_market_signals"):
                            user_eligible_cache[uid] = False
                            continue
                        ctx = database.get_full_user_context(uid)
                        if getattr(ctx, "load_failed", False) is True:
                            logger.error(
                                f"[Scan] 使用者 {uid} 帳戶資料讀取失敗，略過 DDP 警報"
                            )
                            user_eligible_cache[uid] = False
                            continue
                        user_context_cache[uid] = ctx
                        user_eligible_cache[uid] = True

                    if not user_eligible_cache[uid]:
                        continue

                    ctx = user_context_cache[uid]
                    if await self._should_send_alert(
                        uid, watch_sym, ctx.option_alert_mode
                    ):
                        sym_recipients = eligible_recipients_by_symbol.setdefault(
                            watch_sym, []
                        )
                        if uid not in sym_recipients:
                            sym_recipients.append(uid)

                if eligible_recipients_by_symbol:
                    ddp_results = await self.trading_service.run_ddp_scan(
                        sorted(eligible_recipients_by_symbol)
                    )
                    await self._push_auto_ddp(
                        ddp_results, eligible_recipients_by_symbol, today_str
                    )

            if not is_auto and triggered_by and not replied:
                await triggered_by.send(
                    "📭 **本次掃描未發現符合條件的訊號或觀察清單為空。**"
                )

        except Exception as e:
            logger.error(f"掃描邏輯執行錯誤: {e}")


async def setup(bot: Any) -> None:
    await bot.add_cog(MarketScanCog(bot))
