"""
cogs/trading/scan.py

盤中市場掃描邏輯：_run_market_scan_logic、_should_send_alert。
推播僅有 DDP（戴維斯雙擊，alpha_market_signals）。
"""

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from discord.ext import commands

import database
from services import escape_valve_service, mdd_guard_service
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

    async def _run_market_scan_logic(
        self, is_auto: Any = True, triggered_by: Any = None
    ) -> None:
        """共用的掃描核心邏輯，協調 Service 計算與 Discord 訊息發送。"""
        try:
            if not is_auto and triggered_by:
                await triggered_by.send("🔍 **開始掃描標的...**")

            # 自動掃描每日每標的只推一次（DDP 另以財季去重 ddp_signals）；
            # 管理員強制掃描的 DDP 只回覆管理員本人。
            today_str = datetime.now(ny_tz).strftime("%Y%m%d")
            replied = False

            # MDD 紅燈鎖定或逃生閥封鎖中的使用者不收開倉類推播（每輪每人只讀一次）
            locked: dict[int, bool] = {}

            async def _locked(uid: int) -> bool:
                if uid not in locked:
                    locked[uid] = (
                        await mdd_guard_service.is_red_lockout_active(uid)
                        or await escape_valve_service.get_escape_valve_entry_block(uid)
                        is not None
                    )
                return locked[uid]

            # 🚀 1. 執行 DDP 掃描 (Davis Double Play)
            all_watchlists = database.get_all_watchlist()
            if not is_auto:
                # 強制掃描：保留全量標的掃描並僅回覆觸發的管理員（不寫 ddp_signals）
                symbols_all = sorted({row[1] for row in all_watchlists})
                if symbols_all:
                    ddp_results = await self.trading_service.run_ddp_scan(symbols_all)
                    for report in ddp_results:
                        from cogs.embed_builder import create_ddp_embed

                        embed = create_ddp_embed(report)
                        if triggered_by:
                            await triggered_by.send(embed=embed)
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
                        if await _locked(uid):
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
                    for report in ddp_results:
                        from cogs.embed_builder import create_ddp_embed

                        sym = report["symbol"]
                        recipients = eligible_recipients_by_symbol.get(sym, [])
                        if not recipients:
                            continue

                        # 自動掃描：同一標的同一財季只推一次（record_signal 回 True 才推）
                        if not await self.trading_service.ddp_inspector.record_signal(
                            report
                        ):
                            continue

                        embed = create_ddp_embed(report)
                        for uid in recipients:
                            await notify(
                                self.bot,
                                uid,
                                "alpha_market_signals",
                                embed=embed,
                                dedup_key=f"ddp_alert_{uid}_{sym}_{today_str}",
                            )

            if not is_auto and triggered_by and not replied:
                await triggered_by.send(
                    "📭 **本次掃描未發現符合條件的訊號或觀察清單為空。**"
                )

        except Exception as e:
            logger.error(f"掃描邏輯執行錯誤: {e}")


async def setup(bot: Any) -> None:
    await bot.add_cog(MarketScanCog(bot))
