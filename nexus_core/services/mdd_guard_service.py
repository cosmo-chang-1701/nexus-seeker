"""30D 滾動回撤守門服務：唯讀介面（推播攔截、戰報）與收盤 / 盤中判定推播。

推播不得遺失：狀態機在轉換時寫入 `pending_push` 並隨狀態先存檔，只有 `notify()`
回傳 True 才清除；否則下一次盤中或收盤評估重送。系統只提供建議，不下單。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import replace
from datetime import date, datetime
from typing import Any, Mapping, Optional

import database
import market_time
from cogs.embed_builders.alert_embeds.mdd_alerts import (
    create_mdd_red_embed,
    create_mdd_yellow_embed,
)
from database.holdings import _strict_quantity, get_holding_quantities_strict
from database.mdd_guard_state import (
    list_mdd_user_ids,
    list_trade_metadata,
    load_mdd_state,
    save_mdd_state,
)
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
)
from market_analysis.mdd_guard import (
    EVENT_RED_RELEASED,
    EVENT_YELLOW_RELEASED,
    INITIAL_MDD_STATE,
    MDD_WINDOW_SIZE,
    PENDING_RED,
    PENDING_YELLOW,
    STATE_RED,
    STATE_YELLOW,
    DrawdownReading,
    MddState,
    MddTransition,
    MddView,
    effective_view,
    eod_reading,
    evaluate_mdd,
    format_mdd_report_field,
    intraday_reading,
    previous_trading_day,
)
from services.notification_dispatcher import is_channel_enabled, notify

logger = logging.getLogger(__name__)

_MARKET_CLOSE_HOUR_ET = 16


def _today_et() -> date:
    return datetime.now(market_time.ny_tz).date()


def _load_view_sync(user_id: int, today: date) -> MddView:
    return effective_view(
        load_mdd_state(user_id) or INITIAL_MDD_STATE,
        today,
        market_time.is_nyse_trading_day,
    )


async def get_effective_mdd_view(
    user_id: int, today_et: Optional[date] = None
) -> MddView:
    return await asyncio.to_thread(_load_view_sync, user_id, today_et or _today_et())


async def is_red_lockout_active(user_id: int, today_et: Optional[date] = None) -> bool:
    """紅燈鎖定中回 True；任何讀取失敗一律視為鎖定（fail-closed）。"""
    try:
        view = await get_effective_mdd_view(user_id, today_et)
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} 狀態讀取失敗，視為紅燈鎖定: {e}")
        return True
    return view.state == STATE_RED


def _latest_closed_trading_day(today: date) -> date:
    """`today` 當下最近一個已收盤的交易日。"""
    now = datetime.now(market_time.ny_tz)
    closed_today = today < now.date() or (
        today == now.date() and now.hour >= _MARKET_CLOSE_HOUR_ET
    )
    if closed_today and market_time.is_nyse_trading_day(today):
        return today
    return previous_trading_day(today, market_time.is_nyse_trading_day)


def _load_reading_sync(
    user_id: int, today: date
) -> tuple[Optional[DrawdownReading], bool, date]:
    from services.downside_risk_service import load_mdd_snapshots

    snaps = [
        s
        for s in load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1)
        if s.date <= today.isoformat()
    ]
    cash_unset = bool(snaps) and snaps[-1].cash_unset and not snaps[-1].ok
    reading = eod_reading(snaps, today, market_time.is_nyse_trading_day)
    return reading, cash_unset, _latest_closed_trading_day(today)


async def build_mdd_report_field(
    user_id: int, today_et: Optional[date] = None
) -> tuple[str, str, bool]:
    """戰報欄位；永不拋例外。"""
    today = today_et or _today_et()
    view: Optional[MddView] = None
    try:
        view = await get_effective_mdd_view(user_id, today)
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} 狀態讀取失敗: {e}")
    reading: Optional[DrawdownReading] = None
    cash_unset = False
    latest_closed: Optional[date] = None
    try:
        reading, cash_unset, latest_closed = await asyncio.to_thread(
            _load_reading_sync, user_id, today
        )
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} NAV 快照讀取失敗: {e}")
    return format_mdd_report_field(
        view, reading, cash_unset=cash_unset, latest_closed_date=latest_closed
    )


# ---------------------------------------------------------------------------
# 清倉清單
# ---------------------------------------------------------------------------

_LIQUIDATION_READ_FAILED = "持倉讀取失敗：請自行檢查並清空所有非 BOXX 部位"
_QTY_EPS = 1e-9


def _option_line(
    symbol: str, raw_metadata: Optional[str], today: date
) -> Optional[str]:
    """單一期權部位的清倉指示；已到期或口數為 0 回 None。缺值一律列出。"""
    try:
        meta = json.loads(raw_metadata or "")
    except ValueError:
        meta = None
    if not isinstance(meta, dict):
        return f"{symbol}：期權資料毀損，口數缺值，請自行核對"
    expiry = meta.get("expiry")
    try:
        if date.fromisoformat(str(expiry)) < today:
            return None
    except ValueError:
        pass  # 到期日無法判讀時仍列出
    strike = meta.get("strike")
    opt_type = str(meta.get("opt_type") or "").upper() or "類型缺值"
    strike_text = (
        f"${strike:g}"
        if isinstance(strike, (int, float))
        and not isinstance(strike, bool)
        and math.isfinite(strike)
        else "履約價缺值"
    )
    label = f"{symbol} {expiry or '到期日缺值'} {strike_text} {opt_type}"
    qty = _strict_quantity(raw_metadata)
    if qty is None:
        return f"{label}：口數缺值，請自行核對"
    if qty < 0:
        return f"{label}：買回平倉 {abs(qty):g} 口"
    if qty > 0:
        return f"{label}：賣出平倉 {qty:g} 口"
    return None


def _liquidation_lines_sync(user_id: int, today: date) -> list[str]:
    lines: list[str] = []
    for symbol, raw_metadata in list_trade_metadata(user_id):
        line = _option_line(symbol, raw_metadata, today)
        if line is not None:
            lines.append(line)
    for symbol, qty in sorted(get_holding_quantities_strict(user_id).items()):
        if symbol in CASH_EQUIVALENT_SYMBOLS:
            continue
        if qty is None:
            lines.append(f"{symbol}：持股數量缺值（請自行確認並清倉）")
        elif qty > _QTY_EPS:
            lines.append(f"{symbol}：賣出 {qty:g} 股")
        elif qty < -_QTY_EPS:
            lines.append(f"{symbol}：買回回補 {abs(qty):g} 股（空頭部位）")
    return lines


async def _liquidation_lines(user_id: int, today: Optional[date] = None) -> list[str]:
    try:
        return await asyncio.to_thread(
            _liquidation_lines_sync, user_id, today or _today_et()
        )
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 持倉讀取失敗: {e}")
        return [_LIQUIDATION_READ_FAILED]


# ---------------------------------------------------------------------------
# 判定與推播
# ---------------------------------------------------------------------------


def _job_allowed(bot: Any) -> bool:
    if not getattr(bot, "_is_leader_instance", True):
        return False
    from services.llm_service import is_memory_safe

    if not is_memory_safe():
        logger.warning("[MddGuard] 記憶體水位過高，跳過本輪回撤守門判定。")
        return False
    return True


async def _dispatch_events(
    bot: Any,
    user_id: int,
    transition: MddTransition,
    reading: Optional[DrawdownReading],
    today_et: date,
) -> None:
    """送出 `pending_push` 所指的通知（含先前未送達者）。

    呼叫前 `transition.state` 必須已存檔。燈號已不符 `pending_push` 或去重旗標已存在
    時清除旗標而不送；頻道關閉時保留旗標。過期的紅燈鎖定絕不發出清倉訊息。
    """
    for event in transition.events:
        if event in (EVENT_YELLOW_RELEASED, EVENT_RED_RELEASED):
            logger.info(f"[MddGuard] uid={user_id} {event}")
    state = transition.state
    pending = state.pending_push
    if pending not in (PENDING_YELLOW, PENDING_RED):
        return
    delivered_state = replace(state, pending_push=None)
    try:
        view = await asyncio.to_thread(
            effective_view, state, today_et, market_time.is_nyse_trading_day
        )
        if view.state != (STATE_RED if pending == PENDING_RED else STATE_YELLOW):
            logger.warning(
                f"[MddGuard] uid={user_id} 燈號已為 {view.state}，放棄未送達的 {pending} 通知"
            )
            await save_mdd_state(user_id, delivered_state)
            return
        if not await is_channel_enabled(user_id, "risk_portfolio_downside"):
            return
        if pending == PENDING_RED:
            # view 為紅燈時 effective_view 已保證觸發日與解除日存在
            trigger = state.red_lockout_trigger_date
            assert trigger is not None
            dedup = f"mdd_guard_red_{user_id}_{trigger:%Y%m%d}"
        else:
            dedup = f"mdd_guard_yellow_{user_id}_{today_et:%Y%m%d}"
        if await asyncio.to_thread(database.get_kv_cache, dedup):
            await save_mdd_state(user_id, delivered_state)
            return
        report_field = format_mdd_report_field(view, reading)
        if pending == PENDING_RED:
            assert state.red_lockout_until is not None
            embed = create_mdd_red_embed(
                reading,
                state.red_lockout_until,
                await _liquidation_lines(user_id, today_et),
                report_field,
            )
        else:
            embed = create_mdd_yellow_embed(reading, report_field)
        if await notify(
            bot, user_id, "risk_portfolio_downside", embed=embed, dedup_key=dedup
        ):
            await save_mdd_state(user_id, delivered_state)
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 推播失敗，保留待下次重送: {e}")


async def _load_previous_state(user_id: int) -> MddState:
    """讀取失敗直接拋出：呼叫端略過該使用者，不得以 INITIAL 覆寫。"""
    return await asyncio.to_thread(load_mdd_state, user_id) or INITIAL_MDD_STATE


def _eod_reading_sync(user_id: int, trading_date: date) -> Optional[DrawdownReading]:
    from services.downside_risk_service import load_mdd_snapshots

    date_str = trading_date.isoformat()
    snaps = [
        s
        for s in load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1)
        if s.date <= date_str
    ]
    # 本日列缺漏或不完整時不得以前一日讀值轉換狀態
    if not snaps or snaps[-1].date != date_str or not snaps[-1].ok:
        return None
    return eod_reading(snaps, trading_date, market_time.is_nyse_trading_day)


async def run_mdd_eod_job(bot: Any, trading_date: date) -> None:
    """16:15 ET：NAV 快照寫入後判定回撤燈號。"""
    if not _job_allowed(bot):
        return
    from services.downside_risk_service import get_users_with_positions

    try:
        holders = await asyncio.to_thread(get_users_with_positions)
        tracked = await asyncio.to_thread(list_mdd_user_ids)
    except Exception as e:
        logger.error(f"[MddGuard] 使用者清單讀取失敗: {e}")
        return
    for uid in sorted(set(holders) | set(tracked)):
        try:
            try:
                reading = await asyncio.to_thread(_eod_reading_sync, uid, trading_date)
            except Exception as e:
                # 讀值缺漏仍需推進鎖定期與重送未送達的通知
                logger.error(f"[MddGuard] uid={uid} NAV 快照讀取失敗: {e}")
                reading = None
            prev = await _load_previous_state(uid)
            transition = await asyncio.to_thread(
                evaluate_mdd,
                prev,
                reading,
                trading_date,
                eod=True,
                is_trading_day=market_time.is_nyse_trading_day,
            )
            await save_mdd_state(uid, transition.state)
            await _dispatch_events(bot, uid, transition, reading, trading_date)
        except Exception as e:
            logger.error(f"[MddGuard] 收盤判定 uid={uid} 失敗: {e}")


def _intraday_reading_sync(
    user_id: int, quotes: Mapping[str, tuple[float, float]], today: date
) -> Optional[DrawdownReading]:
    from services.downside_risk_service import load_mdd_snapshots

    return intraday_reading(
        load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1),
        quotes,
        today.isoformat(),
        CASH_EQUIVALENT_SYMBOLS,
        market_time.is_nyse_trading_day,
    )


async def run_mdd_intraday_checks(
    bot: Any,
    quotes: Mapping[str, tuple[float, float]],
    now_et: Optional[datetime] = None,
) -> None:
    """盤中判定；`quotes[sym] = (現價, 報價源的前收)`。可獨立呼叫。"""
    if not _job_allowed(bot):
        return
    if not await asyncio.to_thread(market_time.is_market_open):
        return
    from services.downside_risk_service import get_users_with_positions

    if now_et is None:
        today = _today_et()
    else:
        aware = now_et.utcoffset() is not None
        today = (now_et.astimezone(market_time.ny_tz) if aware else now_et).date()
    try:
        uids = await asyncio.to_thread(get_users_with_positions)
    except Exception as e:
        logger.error(f"[MddGuard] 使用者清單讀取失敗: {e}")
        return
    for uid in uids:
        try:
            try:
                reading = await asyncio.to_thread(
                    _intraday_reading_sync, uid, quotes, today
                )
            except Exception as e:
                logger.error(f"[MddGuard] uid={uid} 盤中讀值失敗: {e}")
                reading = None
            prev = await _load_previous_state(uid)
            if reading is None and prev.pending_push is None:
                continue
            transition = await asyncio.to_thread(
                evaluate_mdd,
                prev,
                reading,
                today,
                eod=False,
                is_trading_day=market_time.is_nyse_trading_day,
            )
            if transition.changed:
                await save_mdd_state(uid, transition.state)
            await _dispatch_events(bot, uid, transition, reading, today)
        except Exception as e:
            logger.error(f"[MddGuard] 盤中判定 uid={uid} 失敗: {e}")
