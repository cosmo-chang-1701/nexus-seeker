"""
cogs/trading/price_volume_alert_monitor.py

個股 15 分鐘價量突破警報背景排程器 (美股 23/5 交易時段於 :02/:17/:32/:47 執行)。
"""

import asyncio
import logging
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional

from discord.ext import commands, tasks

import database
import market_time
from services.notification_dispatcher import notify
from services.notification_dispatch_recorder import (
    DispatchRecord,
    flush_dispatch_records,
)
from database.price_volume_watch import (
    PriceVolumeWatch,
    WatchDirection,
    get_all_watches,
)
from market_analysis.price_volume_alert import (
    Confirmed15mBar,
    evaluate_watch_trigger,
    get_confirmed_15m_bar,
)
from cogs.embed_builders.alert_embeds import create_price_volume_alert_embed

logger = logging.getLogger(__name__)

# 觸發時間點：每小時 :02/:17/:32/:47（ET）。
# 為什麼：15m K 棒於 :00/:15/:30/:45 收盤，Yahoo 需約 1~2 分鐘定案，
# 配合 history_cache_expiry 的 bar 對齊快取（收盤 + 60 秒寬限），:02 起即可讀到
# 已定案的 K 棒；同時與 :00 巡邏、:05 持倉監控錯開，避免同一瞬間搶 Yahoo 預算。
_pv_alert_times: list[time] = [
    time(hour=h, minute=m, tzinfo=market_time.ny_tz)
    for h in range(24)
    for m in (2, 17, 32, 47)
]


def _now_et() -> datetime:
    return datetime.now(market_time.ny_tz)


def _is_evaluable_session_bar(
    bar: Confirmed15mBar, *, include_extended: bool = False
) -> bool:
    """K 棒是否為當前評估時窗內的有效已收盤棒。

    - 常規／收盤後模式（`include_extended=False`）：
      - 前一場次的棒（如 09:32 讀到昨日 15:45 棒）一律跳過：收盤棒已在收盤後
        16:02 評估過，隔日早上不得再產生過期警報。
      - 起始時間在今日收盤時刻（含）之後的列（如 yfinance 偶爾回傳的 16:00 列）
        不是常規盤收盤棒，同樣跳過。
    - 23/5 延長／夜盤模式（`include_extended=True`）：
      - 必須屬於與目前相同的 23/5 交易日（`get_23x5_session_date` 相等），
        避免跨午夜夜盤被拆日或誤收前一場次的棒。
      - 嚴格新鮮度檢查：`15 分鐘 <= (now - bar_time) <= 45 分鐘`，避免無夜盤
        成交的冷門股拿數小時前的舊棒觸發過期警報。
    """
    bar_time = bar.bar_time
    now_et = _now_et()
    if include_extended:
        if market_time.get_23x5_session_date(
            bar_time
        ) != market_time.get_23x5_session_date(now_et):
            return False
        now_naive = now_et.replace(tzinfo=None)
        bar_naive = (
            bar_time
            if bar_time.tzinfo is None
            else bar_time.astimezone(market_time.ny_tz).replace(tzinfo=None)
        )
        bar_age = now_naive - bar_naive
        return timedelta(minutes=15) <= bar_age <= timedelta(minutes=45)

    if bar_time.date() != now_et.date():
        return False
    try:
        schedule = market_time.nyse_calendar.schedule(
            start_date=now_et.date(), end_date=now_et.date()
        )
        if schedule.empty:
            return False
        close_et = (
            schedule.iloc[0]["market_close"]
            .tz_convert(market_time.ny_tz)
            .to_pydatetime()
        )
    except Exception as e:
        logger.warning(f"📊 [價量監測] 取得今日收盤時刻失敗，略過該棒: {e}")
        return False
    return bool(bar_time.replace(tzinfo=market_time.ny_tz) < close_et)


class PriceVolumeAlertMonitorCog(commands.Cog, name="PriceVolumeAlertMonitorCog"):
    """個股 15 分鐘價量突破警報背景排程器。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.price_volume_alert_monitor.start()

    async def cog_unload(self) -> None:
        self.price_volume_alert_monitor.cancel()

    @tasks.loop(time=_pv_alert_times)
    async def price_volume_alert_monitor(self) -> None:
        """價量突破監控主循環 (:02/:17/:32/:47 ET)，於美股 23/5 交易時段與收盤後 15 分鐘內執行。"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        # 收盤後 16:02（半日市 13:02）仍以常規模式評估最後一根 15:45/12:45 收盤棒；
        # 盤前、盤後延長與夜盤（排除每日 03:00–04:00 維護及週末休市）改走 23/5 延長模式。
        is_rth = bool(market_time.is_market_open())
        is_post_close = (not is_rth) and market_time.is_within_post_close_window()
        is_extended_23x5 = (
            (not is_rth) and (not is_post_close) and market_time.is_equity_23x5_open()
        )
        if not (is_rth or is_post_close or is_extended_23x5):
            return

        try:
            await self._evaluate_price_volume_alerts(include_extended=is_extended_23x5)
        except Exception as e:
            logger.error(f"📊 [價量監測] 執行失敗: {e}", exc_info=True)
        finally:
            await flush_dispatch_records()

    @price_volume_alert_monitor.before_loop
    async def before_price_volume_alert_monitor(self) -> None:
        await self.bot.wait_until_ready()
        logger.info(
            "📊 個股 15 分鐘價量突破警報監控器已啟動，於美股 23/5 交易時段 :02/:17/:32/:47 (ET) 執行。"
        )

    async def _evaluate_price_volume_alerts(
        self, include_extended: bool = False
    ) -> None:
        """評估所有使用者的價量監測設定並觸發警報。"""
        all_watches: List[PriceVolumeWatch] = get_all_watches()
        if not all_watches:
            return

        unique_symbols: set[str] = {w.symbol for w in all_watches}
        bar_cache: Dict[str, Optional[Confirmed15mBar]] = {}
        sem = asyncio.Semaphore(3)

        async def _fetch_one_bar(sym: str) -> tuple[str, Optional[Confirmed15mBar]]:
            async with sem:
                try:
                    bar = (
                        await get_confirmed_15m_bar(sym, include_extended=True)
                        if include_extended
                        else await get_confirmed_15m_bar(sym)
                    )
                    return sym, bar
                except Exception as ex:
                    logger.error(f"📊 [價量監測] 取得 {sym} 已收盤 15m K 棒失敗: {ex}")
                    return sym, None

        fetched_bars = await asyncio.gather(
            *[_fetch_one_bar(s) for s in sorted(unique_symbols)]
        )
        for s, bar in fetched_bars:
            bar_cache[s] = bar

        for watch in all_watches:
            bar = bar_cache.get(watch.symbol)
            if bar is None:
                continue

            if not database.is_notification_enabled(
                watch.user_id, "alpha_price_volume_watch"
            ):
                continue

            if not _is_evaluable_session_bar(bar, include_extended=include_extended):
                continue

            if not evaluate_watch_trigger(
                bar, watch.target_price, watch.direction, watch.volume_multiplier
            ):
                continue

            # 去重鍵使用 23/5 交易日歸屬日期（常規盤等同 K 棒日曆日；跨午夜夜盤
            # 20:00–24:00 ET 歸屬至隔日交易日，避免跨日拆成兩個去重鍵）。
            bar_date_str = market_time.get_23x5_session_date(bar.bar_time).strftime(
                "%Y%m%d"
            )
            cache_key = (
                f"price_volume_alert_{watch.user_id}_{watch.symbol}_{bar_date_str}"
            )
            if database.get_kv_cache(cache_key):
                continue  # 每個交易日每標的只觸發一次，避免震盪重複洗版

            try:
                embed = create_price_volume_alert_embed(watch, bar)
                # 向上突破以「1 單位進場」、向下跌破以「持倉出場」衡量照做的效果
                queued = await notify(
                    self.bot,
                    watch.user_id,
                    "alpha_price_volume_watch",
                    embed=embed,
                    dedup_key=cache_key,
                    record=DispatchRecord(
                        symbol=watch.symbol,
                        signal_kind=(
                            "ENTRY"
                            if watch.direction == WatchDirection.ABOVE
                            else "EXIT"
                        ),
                        scenario="PRICE_VOLUME_BREAKOUT",
                        action=watch.direction.value.upper(),
                        price=bar.close,
                    ),
                )

                status = (
                    "已排入 DM 佇列"
                    if queued
                    else "未入列（非 leader、頻道關閉或今日已送）"
                )
                logger.warning(
                    f"📊 [價量監測] {watch.symbol} 警報{status}，使用者 {watch.user_id} "
                    f"(收盤: ${bar.close:.2f}, 目標: ${watch.target_price:.2f}, "
                    f"方向: {watch.direction.value})"
                )
            except Exception as e:
                logger.error(
                    f"📊 [價量監測] 發送失敗 (uid: {watch.user_id}, symbol: {watch.symbol}): {e}"
                )


async def setup(bot: Any) -> None:
    await bot.add_cog(PriceVolumeAlertMonitorCog(bot))
