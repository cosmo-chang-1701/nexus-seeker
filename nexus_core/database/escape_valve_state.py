"""escape_valve_state（極端防禦逃生閥每位使用者狀態）的讀寫。"""

from __future__ import annotations

import logging
from datetime import date
from typing import Optional

from database.connection import execute_write_async, get_read_connection
from market_analysis.escape_valve import (
    COOLDOWN_DAYS_DEFAULT,
    COOLDOWN_DAYS_HY_OAS_RED,
    ESCAPE_VALVE_STATUSES,
    FAIL_CLOSED_ESCAPE_VALVE_STATE,
    RED_SILENCE_DAYS,
    STATUS_ACTIVE_COOLDOWN,
    EscapeValveState,
    EscapeValveStatus,
)

logger = logging.getLogger(__name__)


def _parse_status(raw: object) -> EscapeValveStatus:
    for status in ESCAPE_VALVE_STATUSES:
        if raw == status:
            return status
    raise ValueError(f"status 值異常: {raw!r}")


def _parse_non_negative_int(raw: object, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    return raw


def _parse_bool_int(raw: object, field_name: str) -> bool:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (0, 1):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    return raw == 1


def _parse_optional_date(raw: object, field_name: str) -> Optional[date]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} 日期格式異常: {raw!r}") from exc


def load_escape_valve_state(user_id: int) -> Optional[EscapeValveState]:
    """查無列回傳 None；資料毀損拋出 ValueError；DB 例外直接拋出。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT status, triggered_by_hy_oas_red, required_cooldown_days, "
            "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
            "last_eval_date, near_limit_armed, red_light_armed "
            "FROM escape_valve_state WHERE user_id = ?",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()

    if row is None:
        return None

    status, hy_red, required, cooldown, stage1, silence, last_eval, near, red = row
    required_days = _parse_non_negative_int(required, "required_cooldown_days")
    if required_days not in (COOLDOWN_DAYS_DEFAULT, COOLDOWN_DAYS_HY_OAS_RED):
        raise ValueError(f"required_cooldown_days 值異常: {required!r}")
    silence_days = _parse_non_negative_int(silence, "mdd_red_silence_days_remaining")
    if silence_days > RED_SILENCE_DAYS:
        raise ValueError(f"mdd_red_silence_days_remaining 值異常: {silence!r}")
    parsed_status = _parse_status(status)
    if silence_days > 0 and parsed_status != STATUS_ACTIVE_COOLDOWN:
        raise ValueError(f"靜默倒數與狀態矛盾: {status!r}／{silence!r}")

    return EscapeValveState(
        status=parsed_status,
        triggered_by_hy_oas_red=_parse_bool_int(hy_red, "triggered_by_hy_oas_red"),
        required_cooldown_days=required_days,
        cooldown_days=_parse_non_negative_int(cooldown, "cooldown_days"),
        stage1_hold_days=_parse_non_negative_int(stage1, "stage1_hold_days"),
        mdd_red_silence_days_remaining=silence_days,
        last_eval_date=_parse_optional_date(last_eval, "last_eval_date"),
        near_limit_armed=_parse_bool_int(near, "near_limit_armed"),
        red_light_armed=_parse_bool_int(red, "red_light_armed"),
    )


def load_escape_valve_state_or_fail_closed(
    user_id: int,
) -> tuple[EscapeValveState, bool]:
    """回傳（狀態, 是否讀取成功）。

    查無列、資料毀損或 DB 例外一律回傳失敗安全狀態與 False，且不寫回。
    """
    try:
        state = load_escape_valve_state(user_id)
    except Exception:
        logger.warning("讀取逃生閥狀態失敗 (user_id=%s)", user_id, exc_info=True)
        return FAIL_CLOSED_ESCAPE_VALVE_STATE, False
    if state is None:
        return FAIL_CLOSED_ESCAPE_VALVE_STATE, False
    return state, True


async def save_escape_valve_state(user_id: int, state: EscapeValveState) -> None:
    """以單一寫入佇列寫入或覆寫使用者的逃生閥狀態。"""
    last_date = state.last_eval_date
    await execute_write_async(
        "INSERT OR REPLACE INTO escape_valve_state ("
        "user_id, status, triggered_by_hy_oas_red, required_cooldown_days, "
        "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
        "last_eval_date, near_limit_armed, red_light_armed, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (
            user_id,
            state.status,
            int(state.triggered_by_hy_oas_red),
            state.required_cooldown_days,
            state.cooldown_days,
            state.stage1_hold_days,
            state.mdd_red_silence_days_remaining,
            None if last_date is None else last_date.isoformat(),
            int(state.near_limit_armed),
            int(state.red_light_armed),
        ),
    )
