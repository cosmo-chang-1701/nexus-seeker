"""
cogs/trading/scan.py

NRO 盤中市場掃描邏輯：_run_market_scan_logic、_should_send_alert、_update_macro_state。
MarketScanCog 持有 signal_cooldowns 與 prev_macro_state 跨輪次狀態。
"""

import asyncio
from typing import Any, Dict
import time as _time
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands

import database
from database.notification_channels import NotificationKey
from services import mdd_guard_service
from services.notification_dispatcher import is_channel_enabled, notify, notify_many
from services.trading_service import TradingService
from services.alert_filter import should_send_priority_alert
from cogs.embed_builder import (
    create_scan_embed,
    create_info_embed,
    create_rehedge_embed,
)

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


class MarketScanCog(commands.Cog):
    """NRO 盤中市場掃描邏輯與狀態持有。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.trading_service = TradingService(bot)
        self.signal_cooldowns: Dict[str, Any] = {}
        self.COOLDOWN_HOURS = 4
        self.prev_macro_state: Dict[str, float] = {}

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

    def _update_macro_state(self, user_results: Dict[int, list]) -> None:
        """
        從本輪掃描結果中提取宏觀環境快照 (VIX)，
        存入 prev_macro_state 供下一輪 AlertFilter 比對變動幅度。
        """
        for alerts_data in user_results.values():
            for data in alerts_data:
                vix = data.get("macro_vix")
                if vix is not None:
                    self.prev_macro_state["vix"] = vix
                    logger.debug(f"[MacroState] 快照已更新: VIX={vix:.2f}")
                    return

    async def _run_market_scan_logic(
        self, is_auto: Any = True, triggered_by: Any = None
    ) -> None:
        """共用的掃描核心邏輯，協調 Service 計算與 Discord 訊息發送。"""
        try:
            if not is_auto and triggered_by:
                await triggered_by.send("🔍 **開始掃描標的...**")

            # 自動掃描每日每標的只推一次：DDP 由季度財報驅動、IV 優勢在盤中也鮮少
            # 翻轉，過去條件成立期間每 15 分鐘重發同一則 embed。DDP 另以財季
            # 去重（ddp_signals）；管理員強制掃描的 DDP／IV 只回覆管理員本人。
            today_str = datetime.now(ny_tz).strftime("%Y%m%d")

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
                        continue

                    # 收件人全部紅燈鎖定時不寫財季去重，解除後仍可推播
                    recipients = [u for u, s, _ in all_watchlists if s == sym]
                    if recipients and all([await _red(u) for u in recipients]):
                        continue

                    # 自動掃描：同一標的同一財季只推一次（record_signal 回 True 才推）
                    if not await self.trading_service.ddp_inspector.record_signal(
                        report
                    ):
                        continue

                    for uid, watch_sym, _ in all_watchlists:
                        if watch_sym == sym:
                            if not await is_channel_enabled(
                                uid, "alpha_market_signals"
                            ):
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
                                await notify(
                                    self.bot,
                                    uid,
                                    "alpha_market_signals",
                                    embed=embed,
                                    dedup_key=f"ddp_alert_{uid}_{sym}_{today_str}",
                                )

            # 🚀 2. 執行 IV 優勢掃描 (Volatility Strategist)
            uids = sorted(list(set(row[0] for row in all_watchlists)))
            if not is_auto:
                # 強制掃描只掃管理員自己的自選，結果只回覆管理員本人
                uids = [triggered_by.id] if triggered_by else []
            for uid in uids:
                # 先查開關再掃描：IV 掃描本身要抓期權鏈，兩個頻道都關閉的使用者
                # 不必付這個成本。IV 優勢（廉價期權）屬情報；高 IV 事件風險警告
                # （IV crush）屬左尾防護，兩者分流。
                if is_auto:
                    iv_opportunity_on = await is_channel_enabled(
                        uid, "alpha_market_signals"
                    )
                    iv_risk_on = await is_channel_enabled(
                        uid, "defense_gamma_fragility"
                    )
                    if not (iv_opportunity_on or iv_risk_on):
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
                    if await self._should_send_alert(
                        uid, report["symbol"], user_context.option_alert_mode
                    ):
                        from cogs.embed_builder import create_volatility_embed

                        embed = create_volatility_embed(report)
                        strategy = report.get("strategy", "IV")
                        iv_channel: NotificationKey = (
                            "defense_gamma_fragility"
                            if report.get("is_high_risk_vol")
                            else "alpha_market_signals"
                        )
                        if not is_auto:
                            await triggered_by.send(embed=embed)
                            continue
                        if iv_channel == "alpha_market_signals" and await _red(uid):
                            continue
                        await notify(
                            self.bot,
                            uid,
                            iv_channel,
                            embed=embed,
                            dedup_key=f"iv_alert_{uid}_{report['symbol']}_{strategy}_{today_str}",
                        )

            # 🚀 3. 執行標準 NRO 掃描
            user_results = await self.trading_service.run_market_scan(
                is_auto=is_auto,
                triggered_by_id=triggered_by.id if triggered_by else None,
            )

            if not user_results:
                if not is_auto and triggered_by:
                    await triggered_by.send(
                        "📭 **本次掃描未發現符合策略的交易機會或觀察清單為空。**"
                    )
                return

            now = datetime.now(ny_tz)
            for uid, alerts_data in user_results.items():
                user_cooldowns = self.signal_cooldowns.setdefault(str(uid), {})
                valid_alerts = []

                user_context = database.get_full_user_context(uid)
                if getattr(user_context, "load_failed", False) is True:
                    logger.error(
                        f"[Scan] 使用者 {uid} 帳戶資料讀取失敗，略過該使用者的掃描警報與 VTR 進場"
                    )
                    continue
                for data in alerts_data:
                    sym = data["symbol"]
                    ai_decision = data.get("ai_decision", "APPROVE")
                    alert_type = data.get("alert_type", "OPTION")
                    cooldown_key = f"{sym}_{alert_type}"

                    if ai_decision == "VETO":
                        continue

                    if is_auto:
                        last_sent_time = user_cooldowns.get(cooldown_key)
                        if last_sent_time:
                            time_diff = (now - last_sent_time).total_seconds()
                            if time_diff < (self.COOLDOWN_HOURS * 3600):
                                continue

                    if alert_type == "OPTION":
                        last_alert_state = database.get_watchlist_alert_state(uid, sym)
                        is_priority, reason = await should_send_priority_alert(
                            data, self.prev_macro_state, last_alert_state
                        )

                        if is_auto and not is_priority:
                            logger.info(f"⏭️ 標的 {sym} 未達優先通知門檻，已過濾。")
                            continue

                        for sig in data.get("ema_signals", []):
                            if sig.get("type") == "CROSSOVER":
                                await asyncio.to_thread(
                                    database.update_watchlist_alert_state,
                                    uid,
                                    sym,
                                    direction=sig["direction"],
                                    price=data.get("price", 0.0),
                                    timestamp=int(_time.time()),
                                )
                                break

                        if reason:
                            data["alert_reason"] = reason

                        if await self._should_send_alert(
                            uid, sym, user_context.option_alert_mode
                        ):
                            valid_alerts.append(data)

                            exec_decision = data.get("execution_decision")
                            if exec_decision and not (is_auto and await _red(uid)):
                                from cogs.embed_builders import (
                                    create_execution_decision_embed,
                                )

                                await notify(
                                    self.bot,
                                    uid,
                                    "alpha_option_scan",
                                    embed=create_execution_decision_embed(
                                        exec_decision
                                    ),
                                )

                        if is_auto:
                            user_cooldowns[cooldown_key] = now
                            if user_context.enable_vtr:
                                await self.trading_service.execute_vtr_auto_entry(data)

                if valid_alerts:
                    title = (
                        "📡 **【盤中動態掃描】NRO 風控已介入判定：**"
                        if is_auto
                        else "⚡ **【管理員強制掃描】風險模擬結果：**"
                    )
                    scan_embeds = [create_info_embed(title="掃描通知", message=title)]
                    # Re-hedge 是持倉 Delta 再平衡建議（左尾防護），與 NRO 期權掃描
                    # 分屬不同頻道：使用者關掉期權掃描雜訊時不應連帶失去對沖建議。
                    rehedge_embeds: list[discord.Embed] = []
                    user_capital = user_context.capital
                    for data in valid_alerts:
                        # 單則組裝失敗只略過該則，不影響同批其他警報
                        try:
                            scan_embeds.append(create_scan_embed(data, user_capital))

                            rehedge_info = data.get("rehedge_info")
                            if rehedge_info:
                                rehedge_embeds.append(
                                    create_rehedge_embed(rehedge_info)
                                )
                        except Exception as build_err:
                            logger.error(
                                f"掃描警報 embed 組裝失敗 "
                                f"(uid={uid}, symbol={data.get('symbol')}): {build_err}"
                            )
                    if not (is_auto and await _red(uid)):
                        await notify_many(
                            self.bot, uid, "alpha_option_scan", scan_embeds
                        )
                    await notify_many(
                        self.bot, uid, "defense_hedge_advice", rehedge_embeds
                    )

            self._update_macro_state(user_results)

        except Exception as e:
            logger.error(f"掃描邏輯執行錯誤: {e}")


async def setup(bot: Any) -> None:
    await bot.add_cog(MarketScanCog(bot))
