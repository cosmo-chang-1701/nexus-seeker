"""30D 滾動回撤守門的唯讀服務介面（供推播攔截與戰報使用）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from typing import Optional

import market_time
from database.mdd_guard_state import load_mdd_state
from market_analysis.mdd_guard import (
    INITIAL_MDD_STATE,
    MDD_WINDOW_SIZE,
    STATE_RED,
    DrawdownReading,
    MddView,
    effective_view,
    eod_reading,
    format_mdd_report_field,
    previous_trading_day,
)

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
