"""WTI 原油價格警報背景監控器。

獨立於美股交易時段，每 30 分鐘執行一次 CL=F 報價抓取與閾值評估。
支援絕對價格閾值 (上限/下限) 與百分比波動觸發。
深夜靜默保護 (03:00–04:00 ET 每日維護窗) 防止打擾；CL=F 週末與平日維護休市時段不抓取。
"""

import asyncio
import logging
from datetime import time, datetime
from typing import Any, Optional

from discord.ext import commands, tasks

import database
from database.wti_config import get_wti_config
import market_time
from services.intraday_scanner_gate import (
    filter_scanner_users,
    should_skip_scanner_cycle,
)
from services.notification_dispatcher import is_channel_enabled, notify
from market_analysis.wti_analysis import (
    WtiAlertType,
    analyze_wti,
)
from cogs.embed_builders.alert_embeds import create_wti_alert_embed

logger = logging.getLogger(__name__)

# 靜默時段 (ET): 03:00 – 04:00（對齊美股 23/5 每日結算維護空窗）
QUIET_HOUR_START: int = 3
QUIET_HOUR_END: int = 4

# 30 分鐘輪詢時間點 (每小時 :00 和 :30)
_wti_scan_times: list[time] = [
    time(hour=h, minute=m, tzinfo=market_time.ny_tz) for h in range(24) for m in (0, 30)
]


# 30 分鐘波動基準的最大年齡（秒）：45 分鐘 = 30 分鐘輪詢週期 + 15 分鐘寬限。
# 為什麼：跨休市（週末、平日維護）後基準價停留在休市前，超過此年齡就不是
# 「30 分鐘前」的價格，拿來算波動會把整段休市價差誤判成 30 分鐘暴漲暴跌。
_PREV_PRICE_MAX_AGE_SECONDS: float = 45 * 60.0


def _is_cl_weekend_closed(now_et: datetime) -> bool:
    """CL=F 休市判斷（ET）：週末休市與平日維護休市皆為 True。

    為什麼：CME 原油期貨週五 17:00 ET 收盤、週日 18:00 ET 重開，另每個週一至
    週四 17:00–18:00 ET 為維護休市；休市期間抓取只會回傳同一筆價格，白燒 Yahoo 預算。
    """
    wd = now_et.weekday()  # 週一=0 ... 週日=6
    if wd <= 3 and now_et.hour == 17:
        return True
    if wd == 4:
        return now_et.hour >= 17
    if wd == 5:
        return True
    if wd == 6:
        return now_et.hour < 18
    return False


class WtiMonitorCog(commands.Cog, name="WtiMonitorCog"):
    """WTI 原油價格警報背景排程器。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.wti_oil_monitor.start()

    async def cog_unload(self) -> None:
        self.wti_oil_monitor.cancel()

    @tasks.loop(time=_wti_scan_times)
    async def wti_oil_monitor(self) -> None:
        """每 30 分鐘 WTI 油價監控主循環。"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return

        now_et = datetime.now(market_time.ny_tz)

        # CL=F 休市保護（週末＋平日 17:00–18:00 ET 維護）：休市期間不抓取
        if _is_cl_weekend_closed(now_et):
            logger.debug("🛢️ [WTI Monitor] CL=F 休市中，跳過掃描")
            return

        if await should_skip_scanner_cycle("wti_oil_monitor"):
            logger.info(
                "🛢️ [WTI Monitor] 所有使用者皆已關閉 wti_oil_monitor，跳過本輪報價抓取與評估。"
            )
            return

        try:
            # 靜默時段 (03:00 – 04:00 ET)：仍更新報價與 30 分鐘基準，但不評估、不推播
            if QUIET_HOUR_START <= now_et.hour < QUIET_HOUR_END:
                logger.debug(
                    f"🛢️ [WTI Monitor] 靜默時段 ({now_et.hour:02d}:{now_et.minute:02d} ET)，僅更新快取不推播"
                )
                await self._refresh_wti_price()
                return
            await self._evaluate_wti_alerts()
        except Exception as e:
            logger.error(f"🛢️ [WTI Monitor] 執行失敗: {e}", exc_info=True)

    @wti_oil_monitor.before_loop
    async def before_wti_monitor(self) -> None:
        await self.bot.wait_until_ready()
        logger.info(
            "🛢️ WTI 油價監控器已啟動，每 30 分鐘執行一次 (全天候，03:00-04:00 ET 靜默)。"
        )

    async def _refresh_wti_price(
        self,
    ) -> Optional[tuple[float, Optional[float], Optional[float]]]:
        """抓取 CL=F 報價並更新 macro_wti / macro_wti_prev_30m 快取。

        Returns:
            (現價, 新鮮的 30 分鐘前基準價或 None, 30 分鐘波動% 或 None)；報價無效回傳 None。
        """
        from services.market_data_service import get_quote

        wti_quote = await get_quote("CL=F")
        if not isinstance(wti_quote, dict) or wti_quote.get("c", 0.0) <= 0.0:
            logger.warning("🛢️ [WTI Monitor] CL=F 報價抓取失敗或無效")
            return None

        current_price = float(wti_quote["c"])
        logger.info(f"🛢️ [WTI Monitor] CL=F 現價: ${current_price:.2f}")

        # 同步 SQLite 讀取不得在 event loop 執行，改走 to_thread。
        prev_price_raw, prev_age = await asyncio.to_thread(
            database.get_kv_cache_with_age, "macro_wti_prev_30m"
        )
        # 基準缺失、年齡未知或過舊（跨休市）視為無基準 (None)，絕不以 0.0 代替。
        fresh_prev: Optional[float] = None
        if (
            prev_price_raw is not None
            and prev_age is not None
            and prev_age <= _PREV_PRICE_MAX_AGE_SECONDS
        ):
            fresh_prev = float(prev_price_raw)
        pct_change: Optional[float] = None
        if fresh_prev is not None and fresh_prev > 0.0:
            pct_change = (current_price - fresh_prev) / fresh_prev * 100.0

        # 更新前次價格快取與宏觀快取
        await database.save_kv_cache("macro_wti_prev_30m", current_price)
        await database.save_kv_cache("macro_wti", current_price)
        return current_price, fresh_prev, pct_change

    async def _evaluate_wti_alerts(self) -> None:
        """評估所有用戶的 WTI 閾值並觸發警報。"""
        refreshed = await self._refresh_wti_price()
        if refreshed is None:
            return
        current_price, fresh_prev, pct_change = refreshed

        # 3. 遍歷所有已開啟 WTI 監控之用戶，評估觸發條件
        today_str = market_time.get_23x5_session_date().strftime("%Y%m%d")
        uids: list[int] = await asyncio.to_thread(database.get_all_user_ids)
        enabled_uids = await filter_scanner_users(uids, "wti_oil_monitor")

        for uid in enabled_uids:
            if not await is_channel_enabled(uid, "alpha_wti_oil"):
                continue

            config = await get_wti_config(uid)
            alerts_to_send: list[tuple[WtiAlertType, float]] = []

            # 絕對價格上限檢查
            if config.upper_price is not None and current_price >= config.upper_price:
                alerts_to_send.append((WtiAlertType.UPPER_BREACH, config.upper_price))

            # 絕對價格下限檢查
            if config.lower_price is not None and current_price <= config.lower_price:
                alerts_to_send.append((WtiAlertType.LOWER_BREACH, config.lower_price))

            # 百分比波動檢查 (30 分鐘)
            if (
                pct_change is not None
                and abs(pct_change) >= config.pct_change_threshold
            ):
                alert_type = (
                    WtiAlertType.PCT_SURGE
                    if pct_change > 0
                    else WtiAlertType.PCT_PLUNGE
                )
                alerts_to_send.append((alert_type, config.pct_change_threshold))

            if not alerts_to_send:
                continue

            # 4. 取得用戶自選清單和持倉 (用於關聯股標記)
            user_watchlist: list[str] = []
            user_holdings: list[str] = []
            try:
                user_watchlist_raw = database.get_user_watchlist(uid)
                user_watchlist = [sym for sym, _ in user_watchlist_raw]
                if hasattr(database, "get_user_holding_symbols"):
                    user_holdings = database.get_user_holding_symbols(uid)
            except Exception as e:
                logger.debug(f"讀取使用者自選/持倉失敗 (uid: {uid}): {e}")

            # 5. 對每個觸發的警報類型進行分析與發送 (含 KV Cache 每日去重)
            for alert_type, threshold in alerts_to_send:
                cache_key = f"wti_alert_{uid}_{today_str}_{alert_type.value}"
                if database.get_kv_cache(cache_key):
                    continue  # 每日每類型只觸發一次，避免震盪重複洗版

                try:
                    analysis = await analyze_wti(
                        price=current_price,
                        alert_type=alert_type,
                        threshold_value=threshold,
                        pct_change_30min=pct_change,
                        prev_price_30m=fresh_prev,
                        user_watchlist=user_watchlist,
                        user_holdings=user_holdings,
                    )

                    embed = create_wti_alert_embed(analysis)
                    queued = await notify(
                        self.bot,
                        uid,
                        "alpha_wti_oil",
                        embed=embed,
                        dedup_key=cache_key,
                    )

                    status = (
                        "已排入 DM 佇列"
                        if queued
                        else "未入列（非 leader、頻道關閉或今日已送）"
                    )
                    logger.warning(
                        f"🛢️ [WTI Alert] {alert_type.value} 警報{status}，使用者 {uid} "
                        f"(現價: ${current_price:.2f}, 閾值: {threshold})"
                    )
                except Exception as e:
                    logger.error(
                        f"🛢️ [WTI Alert] 發送失敗 (uid: {uid}, type: {alert_type.value}): {e}"
                    )


async def setup(bot: Any) -> None:
    await bot.add_cog(WtiMonitorCog(bot))
