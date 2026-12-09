from typing import Any
import asyncio
import logging
from zoneinfo import ZoneInfo
from typing import List

from cogs.embed_builder import create_proactive_event_alert_embed
import database
from database.cache import get_kv_cache_or_raise
from database import get_full_user_context
from services.calendar_service import calendar_service
from database.user_settings import get_all_user_ids

from services.market_data_service import get_quote
from services.notification_dispatcher import is_channel_enabled, notify_many

logger = logging.getLogger(__name__)
ny_tz = ZoneInfo("America/New_York")


def _extract_quote_price(quote: dict[str, Any], fallback: float = 500.0) -> float:
    for key in ("c", "current_price", "price"):
        value = quote.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return fallback


# 「賣方偏重 / 買方保護偏重」的每日 Theta 美元門檻。total_theta 自 PR #31 起為
# 真實每日美元值 (過去誤除以 365)；舊門檻 0.05 套在縮小 365 倍的數值上，實際
# 等同每日 $18.25。沿用同一有效門檻，避免單位修正後所有持期權帳戶被抬高一級。
_THETA_STATE_THRESHOLD_USD: float = 0.05 * 365


def _build_portfolio_risk_snapshot(
    user_context: Any,
    *,
    spy_price: float,
) -> dict[str, Any]:
    capital = max(float(getattr(user_context, "capital", 100000.0)), 1.0)
    risk_limit = max(float(getattr(user_context, "risk_limit", 15.0)), 1.0)
    total_delta = float(getattr(user_context, "total_weighted_delta", 0.0))
    total_theta = float(getattr(user_context, "total_theta", 0.0))
    total_gamma = float(getattr(user_context, "total_gamma", 0.0))
    total_vanna = float(getattr(user_context, "total_vanna", 0.0))

    heat_pct = abs(total_delta) * max(spy_price, 0.0) / capital * 100.0
    heat_ratio = heat_pct / risk_limit

    if total_theta > _THETA_STATE_THRESHOLD_USD:
        theta_state = "賣方偏重"
    elif total_theta < -_THETA_STATE_THRESHOLD_USD:
        theta_state = "買方保護偏重"
    else:
        theta_state = "Theta 中性"

    if total_gamma <= -20.0:
        gamma_state = "Gamma 脆弱"
    elif total_gamma < 0.0:
        gamma_state = "短 Gamma"
    else:
        gamma_state = "Gamma 穩定"

    abs_vanna = abs(total_vanna)
    if abs_vanna >= 10.0:
        vanna_state = "Vanna 敏感高"
    elif abs_vanna >= 3.0:
        vanna_state = "Vanna 敏感中"
    else:
        vanna_state = "Vanna 敏感低"

    if heat_ratio >= 1.0 or total_gamma <= -20.0:
        tier = "high"
    elif (
        heat_ratio >= 0.7
        or total_theta > _THETA_STATE_THRESHOLD_USD
        or abs_vanna >= 3.0
    ):
        tier = "medium"
    else:
        tier = "low"

    summary = (
        f"Heat `{heat_pct:.1f}% / {risk_limit:.1f}%` ｜ "
        f"{theta_state} ｜ {gamma_state} ｜ {vanna_state}"
    )
    return {
        "tier": tier,
        "heat_pct": round(heat_pct, 2),
        "risk_limit": risk_limit,
        "theta_state": theta_state,
        "gamma_state": gamma_state,
        "vanna_state": vanna_state,
        "summary": summary,
    }


def _build_event_nro_instruction(event: Any, risk_snapshot: dict[str, Any]) -> str:
    tte_hours = float(getattr(event, "tte_hours", 999.0) or 999.0)
    tier = str(risk_snapshot["tier"])
    theta_state = str(risk_snapshot["theta_state"])
    gamma_state = str(risk_snapshot["gamma_state"])
    vanna_state = str(risk_snapshot["vanna_state"])

    imminent = tte_hours <= 8.0
    near_term = tte_hours <= 24.0
    seller_bias = theta_state == "賣方偏重"
    gamma_fragile = gamma_state == "Gamma 脆弱"
    short_gamma = gamma_state in {"Gamma 脆弱", "短 Gamma"}
    vanna_sensitive = vanna_state in {"Vanna 敏感高", "Vanna 敏感中"}

    # Extract targeted subject for NRO personalization
    if getattr(event, "type", "") == "ECONOMIC":
        subject = getattr(event, "event", "經濟數據")
    else:
        subject = getattr(event, "symbol", "該標的")

    if getattr(event, "type", "") == "ECONOMIC":
        if imminent and (tier == "high" or gamma_fragile):
            return (
                f"【{subject}】巨集事件已逼近，先降 Beta-Weighted Delta、回補短 Gamma，"
                "避免新增賣方與高槓桿方向押注。"
            )
        if imminent and seller_bias:
            return (
                f"【{subject}】數據前 8 小時內先縮減賣方曝險，保留定義風險結構，"
                "必要時用保護性 Put / Debit Spread 緩衝。"
            )
        if near_term and vanna_sensitive:
            return (
                f"【{subject}】維持 Calendar Guard：提高 Vanna 權重、縮小方向押注，"
                "優先保留可快速調整的部位。"
            )
        return (
            f"【{subject}】事件前先控管方向曝險與倉位槓桿，避免新增裸賣方，"
            "待數據落地後再恢復常態部署。"
        )

    if imminent and seller_bias:
        return (
            f"【{subject}】財報臨近且組合偏賣方；優先回補短 Vega / Theta 收租倉，"
            "避免承受 IV Crush 與跳空雙重風險。"
        )
    if imminent and short_gamma:
        return (
            f"【{subject}】財報前短 Gamma 風險偏高；先降倉並改用定義風險結構，"
            "避免跳空放大損益。"
        )
    if near_term and tier == "high":
        return (
            f"【{subject}】啟動 Earnings Guard：降低總曝險與集中度，"
            "若保留方向判斷優先保護性 Put 或 Debit Spread。"
        )
    return (
        f"【{subject}】財報窗口已開啟；控制口數、避免堆疊裸賣方，"
        "若要保留方向觀點優先使用定義風險結構。"
    )


def _build_event_alert_payload(
    event: Any,
    risk_snapshot: dict[str, Any],
) -> dict[str, str | float]:
    if getattr(event, "type", "") == "ECONOMIC":
        event_name = getattr(event, "event", "未知事件")
        name = f"🔴 經濟數據: {event_name}"
    else:
        name = f"📊 財報預警: {getattr(event, 'symbol', '未知標的')}"
    return {
        "name": name,
        "tte_hours": float(getattr(event, "tte_hours", 0.0) or 0.0),
        "risk_status": str(risk_snapshot["summary"]),
        "instruction": _build_event_nro_instruction(event, risk_snapshot),
    }


class EventMonitor:
    """
    Background monitor for NYSE Dynamic Scheduler.
    Detects upcoming high-impact events and pushes proactive alerts.
    """

    def __init__(self, bot: Any):
        self.bot = bot

    def is_leader(self) -> bool:
        """只有明確為 leader 的實例才會檢查並推播事件預警。"""
        return getattr(self.bot, "_is_leader_instance", False) is True

    @staticmethod
    def _dedup_suffix(uid: int, e: Any) -> str:
        """單一事件持久化去重鍵 `event_cal_alert_` 之後的部分（重啟、藍綠部署後仍有效）。"""
        if e.type == "ECONOMIC":
            event_id = getattr(e, "event", "unknown")
            event_date = getattr(e, "time", "unknown")
        else:
            event_id = getattr(e, "symbol", "unknown")
            event_date = getattr(e, "date", "unknown")
        return f"{uid}_{e.type}_{event_id}_{event_date}"

    async def check_upcoming_events(self) -> bool:
        """
        Scan all users' portfolios for upcoming high-impact events.

        回傳是否實際執行了檢查；非 leader 實例回傳 False（呼叫端可稍後重試）。
        """
        if not self.is_leader():
            logger.info("[EventMonitor] 非 leader 實例，略過事件預警檢查。")
            return False

        user_ids = await asyncio.to_thread(get_all_user_ids)

        for uid in user_ids:
            try:
                # 0. 先查開關：關閉的使用者不抓事件、也不標記去重。過去是先把事件標記為
                #    「已提醒」、到 _send_event_alert 才查開關，靜音期間的事件因此永久
                #    遺失——使用者重新開啟後也不會收到仍在 48 小時內的事件。
                if not await is_channel_enabled(uid, "defense_event_calendar"):
                    continue

                # 1. Fetch events affecting this user
                events = await calendar_service.get_portfolio_events(uid, days=3)

                # 2. Filter for events within the next 48 hours that haven't been alerted
                critical_events = []
                pending_keys: list[str] = []
                for e in events:
                    if not (0 < e.tte_hours < 48.0):
                        continue

                    alert_key = f"event_cal_alert_{self._dedup_suffix(uid, e)}"
                    try:
                        already = await asyncio.to_thread(
                            get_kv_cache_or_raise, alert_key
                        )
                    except Exception as read_err:
                        # 讀取失敗不等於「未提醒」：本輪略過此事件，避免重複轟炸
                        logger.warning(
                            f"讀取事件去重旗標失敗，本輪略過 {alert_key}: {read_err}"
                        )
                        continue
                    if already:
                        continue
                    critical_events.append(e)
                    pending_keys.append(alert_key)

                # 只有實際入列後才標記，避免送出失敗的事件被當成已提醒
                if critical_events and await self._send_event_alert(
                    uid, critical_events
                ):
                    for alert_key in pending_keys:
                        await database.save_kv_cache(alert_key, 1)

            except Exception as e:
                logger.error(f"Error checking events for user {uid}: {e}")
        return True

    async def _send_event_alert(self, user_id: int, events: List[Any]) -> bool:
        """
        Send a proactive hedging alert based on upcoming events.

        回傳是否實際入列（頻道關閉時為 False）。
        """
        if not await is_channel_enabled(user_id, "defense_event_calendar"):
            logger.info(
                f"使用者 {user_id} 已關閉 defense_event_calendar，略過經濟/財報事件警報。"
            )
            return False
        user_context = await asyncio.to_thread(get_full_user_context, user_id)
        if getattr(user_context, "load_failed", False) is True:
            # 佔位的零 Greeks 會讓警報顯示「熱度 0% / Gamma 穩定」，寧可不發。
            logger.error(f"使用者 {user_id} 帳戶資料讀取失敗，略過事件預警")
            return False
        try:
            spy_quote = await get_quote("SPY")
            spy_price = _extract_quote_price(spy_quote)
        except Exception as e:
            logger.warning(f"取得 SPY 報價失敗，事件預警改用預設價格: {e}")
            spy_price = 500.0

        risk_snapshot = _build_portfolio_risk_snapshot(
            user_context,
            spy_price=spy_price,
        )
        event_payloads = [
            _build_event_alert_payload(event, risk_snapshot) for event in events
        ]
        embeds = create_proactive_event_alert_embed(event_payloads)
        return await notify_many(
            self.bot, user_id, "defense_event_calendar", list(embeds)
        )
