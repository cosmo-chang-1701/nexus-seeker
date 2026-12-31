"""盤前跳空洗盤追蹤狀態（`push_engine_gap_washout`）的讀寫。

每位使用者、模式、標的一列；`RESOLVED` 以外的列皆視為進行中。
讀取失敗直接拋出，由呼叫端視為未知；寫入一律經單一寫入者。
"""

from __future__ import annotations

from dataclasses import dataclass

from database.connection import (
    execute_write_async,
    execute_write_rowcount_async,
    get_read_connection,
)

STATE_DETECTED = "DETECTED"
STATE_EXIT_ADVISED = "EXIT_ADVISED"
STATE_PENDING_REHANG = "PENDING_REHANG"
STATE_RESOLVED = "RESOLVED"


@dataclass(frozen=True)
class GapWashout:
    user_id: int
    mode: str
    symbol: str
    trade_date: str
    trigger_price: float
    premarket_price: float
    state: str


def get_open_washouts(user_id: int, mode: str) -> list[GapWashout]:
    """尚未結案的列（含先前交易日遺留者），依標的排序。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            "SELECT symbol, trade_date, trigger_price, premarket_price, state "
            "FROM push_engine_gap_washout "
            "WHERE user_id = ? AND mode = ? AND state != ? ORDER BY symbol",
            (user_id, mode, STATE_RESOLVED),
        ).fetchall()
    finally:
        conn.close()
    return [
        GapWashout(
            user_id=user_id,
            mode=mode,
            symbol=str(row[0]),
            trade_date=str(row[1]),
            trigger_price=float(row[2]),
            premarket_price=float(row[3]),
            state=str(row[4]),
        )
        for row in rows
    ]


async def save_detected(
    user_id: int,
    mode: str,
    symbol: str,
    trade_date: str,
    trigger_price: float,
    premarket_price: float,
) -> None:
    """寫入（或覆寫）一列 `DETECTED`。"""
    await execute_write_async(
        "INSERT INTO push_engine_gap_washout (user_id, mode, symbol, trade_date, "
        "trigger_price, premarket_price, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(user_id, mode, symbol) DO UPDATE SET "
        "trade_date = excluded.trade_date, "
        "trigger_price = excluded.trigger_price, "
        "premarket_price = excluded.premarket_price, "
        "state = excluded.state, updated_at = CURRENT_TIMESTAMP",
        (
            user_id,
            mode,
            symbol.upper(),
            trade_date,
            trigger_price,
            premarket_price,
            STATE_DETECTED,
        ),
    )


async def set_washout_state(user_id: int, mode: str, symbol: str, state: str) -> int:
    """更新狀態；回傳影響筆數。"""
    return await execute_write_rowcount_async(
        "UPDATE push_engine_gap_washout SET state = ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ? AND mode = ? AND symbol = ?",
        (state, user_id, mode, symbol.upper()),
    )
