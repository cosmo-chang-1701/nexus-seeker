"""
cogs/trading/telemetry.py

委託單 Telemetry 對齊警報排程 (盤中每 30 分鐘)。
"""

from typing import Any, Mapping
import asyncio
import hashlib
import logging

from discord.ext import tasks, commands

import database
import market_time
from services.intraday_scanner_gate import filter_scanner_users
from services.notification_dispatcher import is_channel_enabled, notify_many
from cogs.embed_builder import create_telemetry_alignment_embeds

logger = logging.getLogger(__name__)


_ACTIVE_TELEMETRY_SESSIONS = ("REGULAR", "PRE_MARKET", "AFTER_HOURS", "OVERNIGHT")


def _is_order_active_in_session(order: Mapping[str, Any], session: str) -> bool:
    """依目前交易時段與委託單效期（DAY / EXT_DAY / NIGHT / GTC_90）過濾活躍委託單。"""
    if session == "REGULAR":
        return True
    validity = str(order.get("validity") or "DAY").upper()
    if session in ("PRE_MARKET", "AFTER_HOURS"):
        return validity in ("EXT_DAY", "GTC_90")
    if session == "OVERNIGHT":
        return validity in ("NIGHT", "GTC_90")
    return False


class TelemetryMonitorCog(commands.Cog):
    """委託單 Telemetry 對齊警報獨立 Cog。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.monitor_order_telemetry_alignment_task.start()

    async def cog_unload(self) -> None:
        self.monitor_order_telemetry_alignment_task.cancel()

    @tasks.loop(minutes=30)
    async def monitor_order_telemetry_alignment_task(self) -> None:
        """每 30 分鐘依 23/5 時段與效期推播委託單 Telemetry 對齊警報（需於 /notif_settings 手動開啟）"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        is_rth = bool(market_time.is_market_open())
        session = "REGULAR" if is_rth else market_time.get_equity_session()
        if session not in _ACTIVE_TELEMETRY_SESSIONS:
            return

        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning(
                "🌌 [委託單 Telemetry 對齊] 記憶體水位過高 (RAM > 85%)，跳過本次排程。"
            )
            return

        try:
            await _dispatch_order_telemetry_alignment_alert(self.bot, session=session)
        except Exception as e:
            logger.error(f"委託單 Telemetry 對齊警報執行錯誤: {e}")

    @monitor_order_telemetry_alignment_task.before_loop
    async def before_monitor_order_telemetry_alignment_task(self) -> None:
        await self.bot.wait_until_ready()


async def _dispatch_order_telemetry_alignment_alert(
    bot: Any,
    *,
    session: str = "REGULAR",
) -> None:
    """獨立的委託單 Telemetry 對齊警報發送邏輯，可供其他模組呼叫。"""
    if session not in _ACTIVE_TELEMETRY_SESSIONS:
        return

    from database.orders import get_all_active_orders
    from services.order_telemetry_service import (
        build_telemetry_alignment_items,
        collect_macro_event_dates,
        resolve_holding_type_and_rows,
    )

    all_orders = await asyncio.to_thread(get_all_active_orders)
    if not all_orders:
        return

    orders_by_uid: dict[int, list[dict[str, Any]]] = {}
    for o in all_orders:
        if str(o.get("side") or "BUY").upper() == "SELL":
            continue
        if not _is_order_active_in_session(o, session):
            continue
        uid = int(o.get("user_id") or 0)
        if uid <= 0:
            continue
        orders_by_uid.setdefault(uid, []).append(o)

    if not orders_by_uid:
        return

    # 先過濾已開啟掃描器與推播頻道的使用者，無人符合時不需抓取總經事件日曆
    scanner_enabled_uids = await filter_scanner_users(
        list(orders_by_uid), "order_telemetry"
    )
    eligible_uids = [
        uid
        for uid in scanner_enabled_uids
        if await is_channel_enabled(uid, "telemetry_orders")
    ]
    if not eligible_uids:
        return

    macro_event_dates = await collect_macro_event_dates()

    for uid in eligible_uids:
        orders = orders_by_uid[uid]

        user_holdings = await asyncio.to_thread(database.get_user_holdings, uid)
        user_trades = await asyncio.to_thread(database.get_user_portfolio, uid)
        holding_type, holding_map = resolve_holding_type_and_rows(
            holdings=user_holdings, trades=user_trades
        )

        build_kwargs: dict[str, Any] = {
            "user_id": uid,
            "orders": orders,
            "holding_type": holding_type,
            "holding_map": holding_map,
            "macro_event_dates": macro_event_dates,
        }
        if session != "REGULAR":
            build_kwargs["include_extended"] = True
        alignment_items, truncated = await build_telemetry_alignment_items(
            **build_kwargs
        )

        filtered_items = []
        for item in alignment_items:
            if item.get("alignment_available") is False:
                continue
            changed = item.get("suggestion_changed")
            if changed is None:
                changed = abs(
                    float(item["suggested_price"]) - float(item["current_price"])
                ) >= 0.01 or int(item["suggested_qty"]) != int(item["original_qty"])
            if changed:
                filtered_items.append(item)

        if not filtered_items:
            continue

        embeds = create_telemetry_alignment_embeds(
            filtered_items,
            truncated=truncated,
            include_apply_button_hint=False,
            scheduled_mode=True,
        )
        # 同一組建議（掛單 × 建議價 × 建議量）當日只推一次；過去條件成立期間
        # 每 30 分鐘重發相同內容。建議價或量一有變動就是新的簽章、正常推播。
        signature = hashlib.sha256(
            repr(
                sorted(
                    (
                        str(item.get("order_id", item.get("symbol", ""))),
                        round(float(item["suggested_price"]), 2),
                        int(item["suggested_qty"]),
                    )
                    for item in filtered_items
                )
            ).encode("utf-8")
        ).hexdigest()[:12]
        today_str = market_time.get_23x5_session_date().strftime("%Y%m%d")
        await notify_many(
            bot,
            uid,
            "telemetry_orders",
            embeds,
            dedup_key=f"telemetry_align_{uid}_{today_str}_{signature}",
        )


async def setup(bot: Any) -> None:
    await bot.add_cog(TelemetryMonitorCog(bot))
