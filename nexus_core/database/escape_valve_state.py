"""escape_valve_state（逃生閥每位使用者狀態）與 escape_valve_enrollment 的讀寫。"""

from __future__ import annotations

import logging
import math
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


def _parse_retrigger_ref(raw: object, near_limit_armed: bool) -> Optional[float]:
    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw > 0
    ):
        raise ValueError(f"retrigger_ref_mdd 值異常: {raw!r}")
    if near_limit_armed:
        raise ValueError(f"retrigger_ref_mdd 與逼近上限武裝狀態矛盾: {raw!r}")
    return float(raw)


def load_escape_valve_state(user_id: int) -> Optional[EscapeValveState]:
    """查無列回傳 None；資料毀損拋出 ValueError；DB 例外直接拋出。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT status, triggered_by_hy_oas_red, required_cooldown_days, "
            "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
            "last_eval_date, near_limit_armed, red_light_armed, retrigger_ref_mdd "
            "FROM escape_valve_state WHERE user_id = ?",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()

    if row is None:
        return None

    (
        status,
        hy_red,
        required,
        cooldown,
        stage1,
        silence,
        last_eval,
        near,
        red,
        ref,
    ) = row
    required_days = _parse_non_negative_int(required, "required_cooldown_days")
    if required_days not in (COOLDOWN_DAYS_DEFAULT, COOLDOWN_DAYS_HY_OAS_RED):
        raise ValueError(f"required_cooldown_days 值異常: {required!r}")
    silence_days = _parse_non_negative_int(silence, "mdd_red_silence_days_remaining")
    if silence_days > RED_SILENCE_DAYS:
        raise ValueError(f"mdd_red_silence_days_remaining 值異常: {silence!r}")
    parsed_status = _parse_status(status)
    if silence_days > 0 and parsed_status != STATUS_ACTIVE_COOLDOWN:
        raise ValueError(f"靜默倒數與狀態矛盾: {status!r}／{silence!r}")
    hy_red_flag = _parse_bool_int(hy_red, "triggered_by_hy_oas_red")
    if hy_red_flag and required_days != COOLDOWN_DAYS_HY_OAS_RED:
        raise ValueError(f"HY OAS 紅燈與冷卻天數矛盾: {required!r}")
    near_armed = _parse_bool_int(near, "near_limit_armed")

    return EscapeValveState(
        status=parsed_status,
        triggered_by_hy_oas_red=hy_red_flag,
        required_cooldown_days=required_days,
        cooldown_days=_parse_non_negative_int(cooldown, "cooldown_days"),
        stage1_hold_days=_parse_non_negative_int(stage1, "stage1_hold_days"),
        mdd_red_silence_days_remaining=silence_days,
        last_eval_date=_parse_optional_date(last_eval, "last_eval_date"),
        near_limit_armed=near_armed,
        red_light_armed=_parse_bool_int(red, "red_light_armed"),
        retrigger_ref_mdd=_parse_retrigger_ref(ref, near_armed),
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
    # SQLite 會把 NaN 存成 NULL，必須在寫入前擋下
    ref = _parse_retrigger_ref(state.retrigger_ref_mdd, state.near_limit_armed)
    await execute_write_async(
        "INSERT OR REPLACE INTO escape_valve_state ("
        "user_id, status, triggered_by_hy_oas_red, required_cooldown_days, "
        "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
        "last_eval_date, near_limit_armed, red_light_armed, retrigger_ref_mdd, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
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
            ref,
        ),
    )


def is_escape_valve_enrolled(user_id: int) -> bool:
    """是否已納入逃生閥；DB 例外直接拋出（不得當成未納入）。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM escape_valve_enrollment WHERE user_id = ?", (user_id,)
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


def list_escape_valve_user_ids() -> list[int]:
    """所有已納入的使用者；DB 例外直接拋出（不得當成空清單）。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM escape_valve_enrollment ORDER BY user_id")
        return [int(row[0]) for row in cur.fetchall()]
    finally:
        conn.close()


async def enroll_escape_valve_user(user_id: int) -> None:
    """納入使用者（重複呼叫無作用）；不建立狀態列。"""
    await execute_write_async(
        "INSERT OR IGNORE INTO escape_valve_enrollment (user_id) VALUES (?)",
        (user_id,),
    )
