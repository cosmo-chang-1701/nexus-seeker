"""Long Call 持倉狀態（`push_engine_long_call_state`）的讀寫。

同一使用者、模式、合約最多一列未結案（`PENDING` 或 `OPEN`）。

- 讀取失敗直接拋出，由呼叫端視為未知，不得當成「沒有部位」。
- 缺值一律保持 None，不補 0。
- 寫入前拒收非有限值與非正數（`ValueError`）。
- `invalidation_line` 只在建列時寫入，本模組沒有任何更新它的語句。
- 寫入一律經 `database.connection` 的單一寫入者。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from database.connection import (
    execute_write_rowcount_async,
    get_read_connection,
)

SOURCE_CARD = "CARD"
SOURCE_OBSERVED = "OBSERVED"

STATUS_PENDING = "PENDING"
STATUS_OPEN = "OPEN"
STATUS_CLOSED = "CLOSED"

_ON_OPEN_CONFLICT = (
    "ON CONFLICT(user_id, mode, contract) WHERE status != 'CLOSED' DO NOTHING"
)


@dataclass(frozen=True)
class LongCallState:
    id: int
    user_id: int
    mode: str
    contract: str
    underlying: str
    expiry: str
    strike: float
    source: str
    status: str
    sent_trade_date: Optional[str]
    card_contracts: Optional[int]
    card_premium: Optional[float]  # 每股
    invalidation_line: Optional[float]
    line_source: Optional[str]
    initial_contracts: Optional[int]
    partial_notified_date: Optional[str]
    created_at: str
    updated_at: str
    # 全數平倉指示首次確認送達日與原因（部位仍登記時每日提醒；結案即失效）
    close_all_sent_date: Optional[str] = None
    close_all_reason: Optional[str] = None
    # 全數平倉卡因 P0 頻道關閉未送出：原觸發時間（ISO）、原因、是否排次日首輪窗
    close_all_pending_at: Optional[str] = None
    close_all_pending_reason: Optional[str] = None
    close_all_pending_next_round: bool = False


def _price(value: float, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} 必須為有限正數")
    return number


def _contracts(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必須為正整數")
    return value


def _iso_date(value: str, name: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必須為 YYYY-MM-DD") from exc


def _text(value: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{name} 不得為空")
    return text


def _opt_str(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def _opt_int(value: Any) -> Optional[int]:
    return None if value is None else int(value)


def _opt_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def get_open_long_calls(user_id: Optional[int], mode: str) -> list[LongCallState]:
    """未結案列（`PENDING`、`OPEN`），依 id 排序；`user_id` 為 None 時取全部使用者。"""
    query = (
        "SELECT id, user_id, mode, contract, underlying, expiry, strike, source, "
        "status, sent_trade_date, card_contracts, card_premium, invalidation_line, "
        "line_source, initial_contracts, partial_notified_date, created_at, "
        "updated_at, close_all_sent_date, close_all_reason, close_all_pending_at, "
        "close_all_pending_reason, close_all_pending_next_round "
        "FROM push_engine_long_call_state "
        "WHERE mode = ? AND status != ? AND (? IS NULL OR user_id = ?) ORDER BY id"
    )
    conn = get_read_connection()
    try:
        rows = conn.execute(query, (mode, STATUS_CLOSED, user_id, user_id)).fetchall()
    finally:
        conn.close()
    return [
        LongCallState(
            id=int(row[0]),
            user_id=int(row[1]),
            mode=str(row[2]),
            contract=str(row[3]),
            underlying=str(row[4]),
            expiry=str(row[5]),
            strike=float(row[6]),
            source=str(row[7]),
            status=str(row[8]),
            sent_trade_date=_opt_str(row[9]),
            card_contracts=_opt_int(row[10]),
            card_premium=_opt_float(row[11]),
            invalidation_line=_opt_float(row[12]),
            line_source=_opt_str(row[13]),
            initial_contracts=_opt_int(row[14]),
            partial_notified_date=_opt_str(row[15]),
            created_at=str(row[16]),
            updated_at=str(row[17]),
            close_all_sent_date=_opt_str(row[18]),
            close_all_reason=_opt_str(row[19]),
            close_all_pending_at=_opt_str(row[20]),
            close_all_pending_reason=_opt_str(row[21]),
            close_all_pending_next_round=bool(row[22]),
        )
        for row in rows
    ]


async def add_pending_card(
    user_id: int,
    mode: str,
    contract: str,
    underlying: str,
    expiry: str,
    strike: float,
    *,
    sent_trade_date: str,
    card_contracts: int,
    card_premium: float,
    invalidation_line: Optional[float],
    line_source: Optional[str],
) -> bool:
    """新增 `PENDING` 卡；同合約已有未結案列時不寫入、不覆蓋，回傳 False。

    `invalidation_line` 與 `line_source` 須同時有值或同時為 None。
    """
    if (invalidation_line is None) != (line_source is None):
        raise ValueError("invalidation_line 與 line_source 須同時提供")
    line = (
        None
        if invalidation_line is None
        else _price(invalidation_line, "invalidation_line")
    )
    count = await execute_write_rowcount_async(
        "INSERT INTO push_engine_long_call_state (user_id, mode, contract, "
        "underlying, expiry, strike, source, status, sent_trade_date, "
        "card_contracts, card_premium, invalidation_line, line_source, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        f"CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) {_ON_OPEN_CONFLICT}",
        (
            user_id,
            mode,
            _text(contract, "contract"),
            _text(underlying, "underlying").upper(),
            _iso_date(expiry, "expiry"),
            _price(strike, "strike"),
            SOURCE_CARD,
            STATUS_PENDING,
            _iso_date(sent_trade_date, "sent_trade_date"),
            _contracts(card_contracts, "card_contracts"),
            _price(card_premium, "card_premium"),
            line,
            line_source,
        ),
    )
    return count == 1


async def add_observed_position(
    user_id: int,
    mode: str,
    contract: str,
    underlying: str,
    expiry: str,
    strike: float,
    *,
    initial_contracts: int,
) -> bool:
    """新增無卡部位（`OBSERVED`、`OPEN`、無失效線）；已有未結案列時回傳 False。"""
    count = await execute_write_rowcount_async(
        "INSERT INTO push_engine_long_call_state (user_id, mode, contract, "
        "underlying, expiry, strike, source, status, initial_contracts, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
        f"CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) {_ON_OPEN_CONFLICT}",
        (
            user_id,
            mode,
            _text(contract, "contract"),
            _text(underlying, "underlying").upper(),
            _iso_date(expiry, "expiry"),
            _price(strike, "strike"),
            SOURCE_OBSERVED,
            STATUS_OPEN,
            _contracts(initial_contracts, "initial_contracts"),
        ),
    )
    return count == 1


async def delete_pending_card(user_id: int, mode: str, contract: str) -> int:
    """刪除未送達的 `PENDING` 卡（不動 `OPEN`／`CLOSED`）；回傳影響筆數。"""
    return await execute_write_rowcount_async(
        "DELETE FROM push_engine_long_call_state "
        "WHERE user_id = ? AND mode = ? AND contract = ? "
        "AND source = ? AND status = ?",
        (user_id, mode, contract.strip(), SOURCE_CARD, STATUS_PENDING),
    )


async def mark_open(
    state_id: int,
    initial_contracts: int,
    *,
    contract: Optional[str] = None,
    expiry: Optional[str] = None,
    strike: Optional[float] = None,
) -> int:
    """`PENDING` 轉 `OPEN` 並記初始口數；回傳影響筆數。

    實際登記的合約與卡片不同時，傳入 `contract`／`expiry`／`strike` 覆寫
    （None 表示沿用原值）；失效線一律沿用。
    """
    return await execute_write_rowcount_async(
        "UPDATE push_engine_long_call_state SET status = ?, initial_contracts = ?, "
        "contract = COALESCE(?, contract), expiry = COALESCE(?, expiry), "
        "strike = COALESCE(?, strike), updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND status = ?",
        (
            STATUS_OPEN,
            _contracts(initial_contracts, "initial_contracts"),
            None if contract is None else _text(contract, "contract"),
            None if expiry is None else _iso_date(expiry, "expiry"),
            None if strike is None else _price(strike, "strike"),
            state_id,
            STATUS_PENDING,
        ),
    )


async def record_partial_notified(state_id: int, trade_date: str) -> int:
    """記錄分批止盈日（僅 `OPEN` 且尚未記錄者，保留首次日期）；回傳影響筆數。"""
    return await execute_write_rowcount_async(
        "UPDATE push_engine_long_call_state SET partial_notified_date = ?, "
        "updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND status = ? AND partial_notified_date IS NULL",
        (_iso_date(trade_date, "trade_date"), state_id, STATUS_OPEN),
    )


async def record_close_all_sent(state_id: int, trade_date: str, reason: str) -> int:
    """記錄全數平倉指示首次送達日與原因（僅未結案且尚未記錄者）；回傳影響筆數。

    同一語句清除待補發紀錄：任何全數平倉指示送達即涵蓋。
    """
    return await execute_write_rowcount_async(
        "UPDATE push_engine_long_call_state SET close_all_sent_date = ?, "
        "close_all_reason = ?, close_all_pending_at = NULL, "
        "close_all_pending_reason = NULL, close_all_pending_next_round = NULL, "
        "updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND status != ? AND close_all_sent_date IS NULL",
        (_iso_date(trade_date, "trade_date"), reason, state_id, STATUS_CLOSED),
    )


async def record_close_all_pending(
    state_id: int, triggered_at: str, reason: str, next_round: bool
) -> int:
    """記錄因頻道關閉而未送出的全數平倉卡（保留首次觸發）；回傳影響筆數。

    僅限本模組出卡（`CARD`）、未結案、尚未送達任何全數平倉指示的列。
    """
    return await execute_write_rowcount_async(
        "UPDATE push_engine_long_call_state SET close_all_pending_at = ?, "
        "close_all_pending_reason = ?, close_all_pending_next_round = ?, "
        "updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND source = ? AND status != ? "
        "AND close_all_pending_at IS NULL AND close_all_sent_date IS NULL",
        (
            _text(triggered_at, "triggered_at"),
            reason,
            int(next_round),
            state_id,
            SOURCE_CARD,
            STATUS_CLOSED,
        ),
    )


async def close_long_call(state_id: int) -> int:
    """結案；回傳影響筆數。"""
    return await execute_write_rowcount_async(
        "UPDATE push_engine_long_call_state SET status = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status != ?",
        (STATUS_CLOSED, state_id, STATUS_CLOSED),
    )
