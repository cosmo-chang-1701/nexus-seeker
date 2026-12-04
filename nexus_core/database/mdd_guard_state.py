"""mdd_guard_state（30D 滾動回撤守門狀態）的讀寫。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from database.connection import execute_write_async, get_read_connection
from market_analysis.mdd_guard import (
    MDD_STATES,
    PENDING_RED,
    PENDING_YELLOW,
    STATE_RED,
    MddState,
)


def _parse_date(raw: Optional[str]) -> Optional[date]:
    return None if raw is None else date.fromisoformat(raw)


def _iso(value: Optional[date]) -> Optional[str]:
    return None if value is None else value.isoformat()


def load_mdd_state(user_id: int) -> Optional[MddState]:
    """查無列回傳 None；資料毀損拋 ValueError（呼叫端 fail-closed）。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT state, red_armed, red_lockout_trigger_date, red_lockout_until, "
            "red_lockout_remaining_trading_days, peak_index, last_dd, "
            "last_eval_trade_date, pending_push FROM mdd_guard_state "
            "WHERE user_id = ?",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    state, armed, trigger, until, remaining, peak, last_dd, last_eval, pending = row
    if state not in MDD_STATES:
        raise ValueError(f"未知的 MDD 狀態: {state!r}")
    if armed not in (0, 1):
        raise ValueError(f"MDD red_armed 值異常: {armed!r}")
    if pending not in (None, PENDING_YELLOW, PENDING_RED):
        raise ValueError(f"MDD pending_push 值異常: {pending!r}")
    if state == STATE_RED and (trigger is None or until is None):
        raise ValueError("紅燈鎖定狀態缺少觸發日或解除日")
    return MddState(
        state=state,
        red_armed=bool(armed),
        red_lockout_trigger_date=_parse_date(trigger),
        red_lockout_until=_parse_date(until),
        red_lockout_remaining_trading_days=int(remaining),
        peak_index=None if peak is None else float(peak),
        last_dd=None if last_dd is None else float(last_dd),
        last_eval_trade_date=_parse_date(last_eval),
        pending_push=pending,
    )


async def save_mdd_state(user_id: int, state: MddState) -> None:
    await execute_write_async(
        "INSERT OR REPLACE INTO mdd_guard_state (user_id, state, red_armed, "
        "red_lockout_trigger_date, red_lockout_until, "
        "red_lockout_remaining_trading_days, peak_index, last_dd, "
        "last_eval_trade_date, pending_push, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (
            user_id,
            state.state,
            int(state.red_armed),
            _iso(state.red_lockout_trigger_date),
            _iso(state.red_lockout_until),
            state.red_lockout_remaining_trading_days,
            state.peak_index,
            state.last_dd,
            _iso(state.last_eval_trade_date),
            state.pending_push,
        ),
    )
