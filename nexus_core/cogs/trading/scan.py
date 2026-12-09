"""
cogs/trading/scan.py

盤中市場掃描邏輯：_run_market_scan_logic、_should_send_alert。
推播僅有兩類：DDP（戴維斯雙擊，alpha_market_signals）與高 IV 事件風險警告
（defense_gamma_fragility）。
"""

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from discord.ext import commands

import database
from services import mdd_guard_service
from services.notification_dispatcher import is_channel_enabled, notify
from services.trading_service import TradingService

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


class MarketScanCog(commands.Cog):
    """盤中市場掃描邏輯（DDP 與高 IV 事件風險警告）。"""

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

            # 自動掃描每日每標的只推一次：DDP 由季度財報驅動、高 IV 風險在盤中也鮮少
            # 翻轉，過去條件成立期間每 15 分鐘重發同一則 embed。DDP 另以財季
            # 去重（ddp_signals）；管理員強制掃描的 DDP／IV 只回覆管理員本人。
            today_str = datetime.now(ny_tz).strftime("%Y%m%d")
            replied = False

            # MDD 紅燈鎖定中的使用者不收開倉類推播（每輪每人只讀一次）
            red: dict[int, bool] = {}

            async def _red(uid: int) -> bool:
                if uid not in red:
                    red[uid] = await mdd_guard_service.is_red_lockout_active(uid)
                return red[uid]

            # 🚀 1. 執行 DDP 掃描 (Davis Double Play)
            all_watchlists = database.get_all_watchlist()
            symbols_all = sorted(list(set(row[1] for row in all_watchlists)))
            if symbols_all:
                ddp_results = await self.trading_service.run_ddp_scan(symbols_all)
                for report in ddp_results:
                    from cogs.embed_builder import create_ddp_embed

                    embed = create_ddp_embed(report)
                    sym = report["symbol"]

                    if not is_auto:
                        # 強制掃描：只回覆觸發的管理員，不寫 ddp_signals（不消耗財季推播名額）
                        if triggered_by:
                            await triggered_by.send(embed=embed)
                            replied = True
                        continue

                    # 先篩出實際會收到的使用者；無人可收時不寫財季去重，之後仍可推播
                    recipients: list[int] = []
                    for uid, watch_sym, _ in all_watchlists:
                        if watch_sym != sym:
                            continue
                        if not await is_channel_enabled(uid, "alpha_market_signals"):
                            continue
                        ctx = database.get_full_user_context(uid)
                        if getattr(ctx, "load_failed", False) is True:
                            logger.error(
                                f"[Scan] 使用者 {uid} 帳戶資料讀取失敗，略過 DDP 警報"
                            )
                            continue
                        if await _red(uid):
                            continue
                        if await self._should_send_alert(
                            uid, sym, ctx.option_alert_mode
                        ):
                            recipients.append(uid)
                    if not recipients:
                        continue

                    # 自動掃描：同一標的同一財季只推一次（record_signal 回 True 才推）
                    if not await self.trading_service.ddp_inspector.record_signal(
                        report
                    ):
                        continue

                    for uid in recipients:
                        await notify(
                            self.bot,
                            uid,
                            "alpha_market_signals",
                            embed=embed,
                            dedup_key=f"ddp_alert_{uid}_{sym}_{today_str}",
                        )

            # 🚀 2. 執行 IV 掃描：自動掃描只推高 IV 事件風險警告（IV crush，左尾防護）
            uids = sorted(list(set(row[0] for row in all_watchlists)))
            if not is_auto:
                # 強制掃描只掃管理員自己的自選，結果只回覆管理員本人
                uids = [triggered_by.id] if triggered_by else []
            for uid in uids:
                # 先查開關再掃描：IV 掃描本身要抓期權鏈，頻道關閉者不必付這個成本
                if is_auto and not await is_channel_enabled(
                    uid, "defense_gamma_fragility"
                ):
                    continue
                user_context = database.get_full_user_context(uid)
                if getattr(user_context, "load_failed", False) is True:
                    logger.error(
                        f"[Scan] 使用者 {uid} 帳戶資料讀取失敗，略過 IV 掃描警報"
                    )
                    continue
                user_watch = [row[1] for row in all_watchlists if row[0] == uid]
                vol_results = await self.trading_service.run_iv_opportunity_scan(
                    user_watch, uid
                )
                for report in vol_results:
                    from cogs.embed_builder import create_volatility_embed

                    if not is_auto:
                        await triggered_by.send(embed=create_volatility_embed(report))
                        replied = True
                        continue
                    if not report.get("is_high_risk_vol"):
                        continue
                    if not await self._should_send_alert(
                        uid, report["symbol"], user_context.option_alert_mode
                    ):
                        continue
                    strategy = report.get("strategy", "IV")
                    await notify(
                        self.bot,
                        uid,
                        "defense_gamma_fragility",
                        embed=create_volatility_embed(report),
                        dedup_key=f"iv_alert_{uid}_{report['symbol']}_{strategy}_{today_str}",
                    )

            if not is_auto and triggered_by and not replied:
                await triggered_by.send(
                    "📭 **本次掃描未發現符合條件的訊號或觀察清單為空。**"
                )

        except Exception as e:
            logger.error(f"掃描邏輯執行錯誤: {e}")


async def setup(bot: Any) -> None:
    await bot.add_cog(MarketScanCog(bot))
