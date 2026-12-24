"""regime_intraday_c（盤中體制 C 日期）與 core_rotation_daily（輪動每日紀錄）的讀寫。

讀取一律嚴格：DB 例外直接拋出、毀損值拋出 ValueError，不以 None 或空集合代替。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Optional

from database.connection import (
    execute_write_async,
    execute_write_rowcount_async,
    get_read_connection,
)

RotationRegime = Literal["A", "B", "C"]
RotationStatus = Literal["CLAIMED", "SENT"]

_REGIMES: tuple[RotationRegime, ...] = ("A", "B", "C")
_STATUSES: tuple[RotationStatus, ...] = ("CLAIMED", "SENT")


@dataclass(frozen=True)
class CoreRotationRecord:
    user_id: int
    trade_date: date
    target_key: str
    regime: RotationRegime
    status: RotationStatus
    blocked: bool
    plan_json: Optional[str]


def _date_text(trade_date: object) -> str:
    # datetime 是 date 的子類，isoformat 會帶時間而繞過每日一筆的主鍵
    if isinstance(trade_date, datetime) or not isinstance(trade_date, date):
        raise TypeError(f"trade_date 型別異常: {type(trade_date).__name__}")
    return trade_date.isoformat()


def _parse_date(raw: object) -> date:
    if not isinstance(raw, str):
        raise ValueError(f"trade_date 值異常: {raw!r}")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"trade_date 日期格式異常: {raw!r}") from exc
    # 僅接受 YYYY-MM-DD，其他寫法會讓字串排序失準
    if parsed.isoformat() != raw:
        raise ValueError(f"trade_date 日期格式異常: {raw!r}")
    return parsed


def _parse_regime(raw: object) -> RotationRegime:
    for regime in _REGIMES:
        if raw == regime:
            return regime
    raise ValueError(f"regime 值異常: {raw!r}")


def _parse_status(raw: object) -> RotationStatus:
    for status in _STATUSES:
        if raw == status:
            return status
    raise ValueError(f"status 值異常: {raw!r}")


def _parse_blocked(raw: object) -> bool:
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    raise ValueError(f"blocked 值異常: {raw!r}")


async def claim_core_rotation(
    user_id: int,
    trade_date: date,
    *,
    target_key: str,
    regime: RotationRegime,
    blocked: bool,
    plan_json: Optional[str] = None,
) -> bool:
    """原子認領使用者當日的輪動紀錄；回傳 False 代表當日已有紀錄。

    寫入失敗一律拋出，呼叫端須 fail-closed（不推播）。
    """
    rowcount = await execute_write_rowcount_async(
        "INSERT INTO core_rotation_daily "
        "(user_id, trade_date, target_key, regime, status, blocked, plan_json) "
        "VALUES (?, ?, ?, ?, 'CLAIMED', ?, ?) "
        "ON CONFLICT(user_id, trade_date) DO NOTHING",
        (
            user_id,
            _date_text(trade_date),
            target_key,
            regime,
            int(blocked),
            plan_json,
        ),
    )
    return rowcount == 1


async def mark_core_rotation_sent(user_id: int, trade_date: date) -> None:
    """將認領紀錄標記為已送出。"""
    await execute_write_async(
        "UPDATE core_rotation_daily "
        "SET status = 'SENT', updated_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ? AND trade_date = ?",
        (user_id, _date_text(trade_date)),
    )


async def release_core_rotation(user_id: int, trade_date: date) -> None:
    """退回尚未送出的認領；已送出的紀錄不刪除。"""
    await execute_write_async(
        "DELETE FROM core_rotation_daily "
        "WHERE user_id = ? AND trade_date = ? AND status = 'CLAIMED'",
        (user_id, _date_text(trade_date)),
    )


def load_latest_core_rotation(user_id: int) -> Optional[CoreRotationRecord]:
    """讀取使用者 trade_date 最新的輪動紀錄；查無紀錄回傳 None。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT trade_date, target_key, regime, status, blocked, plan_json "
            "FROM core_rotation_daily WHERE user_id = ? "
            "ORDER BY trade_date DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()

    if row is None:
        return None
    trade_date, target_key, regime, status, blocked, plan_json = row
    if not isinstance(target_key, str):
        raise ValueError(f"target_key 值異常: {target_key!r}")
    if plan_json is not None and not isinstance(plan_json, str):
        raise ValueError(f"plan_json 值異常: {plan_json!r}")
    return CoreRotationRecord(
        user_id=user_id,
        trade_date=_parse_date(trade_date),
        target_key=target_key,
        regime=_parse_regime(regime),
        status=_parse_status(status),
        blocked=_parse_blocked(blocked),
        plan_json=plan_json,
    )


async def save_regime_intraday_c(trade_date: date) -> None:
    """記錄盤中出現體制 C 的日期；重複寫入保留首次時間。"""
    await execute_write_async(
        "INSERT INTO regime_intraday_c (trade_date) VALUES (?) "
        "ON CONFLICT(trade_date) DO NOTHING",
        (_date_text(trade_date),),
    )


def load_regime_intraday_c(*, since: date) -> frozenset[date]:
    """讀取 `since`（含）以後出現過盤中體制 C 的日期。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        # 不在 SQL 端以日期過濾：毀損值可能排在 since 之前而被靜默略過
        cur.execute("SELECT trade_date FROM regime_intraday_c")
        rows = cur.fetchall()
    finally:
        conn.close()

    parsed = (_parse_date(row[0]) for row in rows)
    return frozenset(day for day in parsed if day >= since)
