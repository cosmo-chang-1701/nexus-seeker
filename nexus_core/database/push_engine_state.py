"""推播引擎 v2.2 狀態（Appendix A）CRUD。

涵蓋每日計數（active_trades_today / has_long_stopout_today）、持倉通道
（CH1 / STAGE0 / RS_LEADER）、備兌買權旗標、冷卻、排程動作佇列與乾跑決策日誌。

- 所有表皆帶 `mode`（`DRY_RUN` | `LIVE`），本輪僅寫入 `DRY_RUN`。
- 每日計數惰性重置：呼叫端傳入 ET `session_date`；已存列的 `trade_date` 不同時，
  讀取回 0 / False，寫入以 UPSERT 同步重置另一欄位。
- 寫入一律經 `database.connection` 的單一寫入者；讀取使用 `get_read_connection()`。
- 標的一律以大寫儲存。時間為 UTC 'YYYY-MM-DD HH:MM:SS'，交易日為 ET 'YYYY-MM-DD'。
- 既有資料來源（僅供參照，本模組不使用）：持倉 `avg_cost`／`acquired_at`
  （`database/holdings.py`）、STOP 委託（v038 active_orders）。
"""

import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from database.connection import (
    execute_write_async,
    execute_write_rowcount_async,
    get_read_connection,
)

logger = logging.getLogger(__name__)

MODE_DRY_RUN = "DRY_RUN"
MODE_LIVE = "LIVE"

CHANNEL_CH1 = "CH1"
CHANNEL_STAGE0 = "STAGE0"
CHANNEL_RS_LEADER = "RS_LEADER"

ACTION_MINUS3X_LIQUIDATE = "MINUS3X_LIQUIDATE"
ACTION_BREAKDOWN_EXECUTE = "BREAKDOWN_EXECUTE"
ACTION_CC_CLOSE = "CC_CLOSE"

ACTION_STATUS_PENDING = "PENDING"
ACTION_STATUS_REMINDED = "REMINDED"
ACTION_STATUS_EXECUTED = "EXECUTED"
ACTION_STATUS_CANCELLED = "CANCELLED"

OPEX_REEVAL_STATUSES = ("PENDING", "ARCHIVED", "DONE", "EXPIRED")

_UTC_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class DailyState:
    """單一使用者當日計數（已套用惰性重置）。"""

    trade_date: str
    active_trades_today: int
    has_long_stopout_today: bool


@dataclass(frozen=True)
class EnginePosition:
    """引擎持倉（依通道分類）。"""

    symbol: str
    channel: str
    stage: Optional[int]
    shares: Optional[float]
    avg_cost: Optional[float]
    capital_pct: Optional[float]
    breakout_wall: Optional[float]
    opened_trade_date: Optional[str]


@dataclass(frozen=True)
class CooldownEntry:
    """冷卻紀錄；`until_utc` 為帶 UTC 時區的到期時間。"""

    cooldown_key: str
    rank: int
    until_utc: datetime


@dataclass(frozen=True)
class ScheduledAction:
    """排程動作（待於 execute_trade_date 執行或提醒）。"""

    id: int
    user_id: int
    symbol: str
    action_kind: str
    reason: Optional[str]
    created_trade_date: str
    execute_trade_date: str
    status: str


@dataclass(frozen=True)
class DryRunLogEntry:
    """乾跑決策日誌輸入。"""

    trade_date: str
    event_kind: str
    verdict: str
    reasons: tuple[str, ...]
    user_id: Optional[int] = None
    channel: Optional[str] = None
    symbol: Optional[str] = None
    priority: Optional[str] = None
    regime: Optional[str] = None
    payload: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class OpexReevalItem:
    """OpEx 後重估清單項目。"""

    mode: str
    symbol: str
    week_key: str
    flagged_trade_date: str
    weekly_call_wall: Optional[float]
    ex_weekly_call_wall: Optional[float]
    monthly_expiry: Optional[str]
    status: str
    result_json: Optional[str]


def _finite_or_none(value: Optional[float]) -> Optional[float]:
    """非有限值 (NaN／inf) 視為缺值。"""
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _format_utc(dt: datetime) -> str:
    """轉成 UTC 'YYYY-MM-DD HH:MM:SS'；無時區者視為 UTC。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(_UTC_FMT)


def _parse_utc(text: str) -> datetime:
    """解析 UTC 'YYYY-MM-DD HH:MM:SS' 為帶時區 datetime。"""
    return datetime.strptime(text, _UTC_FMT).replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 純函式輔助
# ---------------------------------------------------------------------------


def stage0_active_tickers(positions: Sequence[EnginePosition]) -> list[str]:
    """回傳 STAGE0 通道的標的清單（排序、去重）。"""
    return sorted({p.symbol for p in positions if p.channel == CHANNEL_STAGE0})


def rs_leader_position(
    positions: Sequence[EnginePosition],
) -> Optional[EnginePosition]:
    """回傳 RS_LEADER 通道的持倉；同時只允許一檔，多筆時取標的字母序第一檔。"""
    leaders = sorted(
        (p for p in positions if p.channel == CHANNEL_RS_LEADER),
        key=lambda p: p.symbol,
    )
    return leaders[0] if leaders else None


# ---------------------------------------------------------------------------
# 讀取（同步）
# ---------------------------------------------------------------------------


def get_daily_state(user_id: int, mode: str, session_date: str) -> DailyState:
    """讀取當日計數；存列的 trade_date 不等於 session_date 時視為 0 / False。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT trade_date, active_trades_today, has_long_stopout_today
            FROM push_engine_daily_state
            WHERE user_id = ? AND mode = ?
            """,
            (user_id, mode),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] != session_date:
        return DailyState(session_date, 0, False)
    return DailyState(session_date, int(row[1]), bool(row[2]))


def get_engine_positions(user_id: int, mode: str) -> list[EnginePosition]:
    """讀取使用者全部引擎持倉（依標的排序）。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, channel, stage, shares, avg_cost, capital_pct,
                   breakout_wall, opened_trade_date
            FROM push_engine_positions
            WHERE user_id = ? AND mode = ?
            ORDER BY symbol
            """,
            (user_id, mode),
        ).fetchall()
    finally:
        conn.close()
    return [
        EnginePosition(
            symbol=r[0],
            channel=r[1],
            stage=r[2],
            shares=r[3],
            avg_cost=r[4],
            capital_pct=r[5],
            breakout_wall=r[6],
            opened_trade_date=r[7],
        )
        for r in rows
    ]


def get_cc_flags(user_id: int, mode: str) -> dict[str, bool]:
    """讀取各標的是否有進行中的備兌買權。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, has_active_cc FROM push_engine_cc_flags
            WHERE user_id = ? AND mode = ?
            """,
            (user_id, mode),
        ).fetchall()
    finally:
        conn.close()
    return {str(r[0]): bool(r[1]) for r in rows}


def get_cooldown(user_id: int, mode: str, key: str) -> Optional[CooldownEntry]:
    """讀取單一冷卻紀錄；不存在回 None（不判斷是否已過期）。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT cooldown_key, signal_rank, cooldown_until
            FROM push_engine_cooldown
            WHERE user_id = ? AND mode = ? AND cooldown_key = ?
            """,
            (user_id, mode, key),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return CooldownEntry(str(row[0]), int(row[1]), _parse_utc(str(row[2])))


def get_actions_for_date(
    mode: str,
    execute_trade_date: str,
    statuses: Sequence[str] = (ACTION_STATUS_PENDING,),
) -> list[ScheduledAction]:
    """讀取指定執行日、指定狀態的排程動作（依 id 排序）。"""
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(
            f"""
            SELECT id, user_id, symbol, action_kind, reason,
                   created_trade_date, execute_trade_date, status
            FROM push_engine_scheduled_actions
            WHERE mode = ? AND execute_trade_date = ?
              AND status IN ({placeholders})
            ORDER BY id
            """,  # nosec B608 — 佔位符數量由 statuses 長度產生，值仍參數化
            (mode, execute_trade_date, *statuses),
        ).fetchall()
    finally:
        conn.close()
    return [
        ScheduledAction(
            id=int(r[0]),
            user_id=int(r[1]),
            symbol=str(r[2]),
            action_kind=str(r[3]),
            reason=r[4],
            created_trade_date=str(r[5]),
            execute_trade_date=str(r[6]),
            status=str(r[7]),
        )
        for r in rows
    ]


def get_dry_run_log(
    trade_date: str,
    user_id: Optional[int] = None,
    limit: int = 200,
    event_kinds: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
    """讀取乾跑決策日誌（新到舊）；reasons／payload 已還原為 Python 物件。"""
    if event_kinds is not None and not event_kinds:
        return []
    query = """
        SELECT id, user_id, evaluated_at, trade_date, event_kind, channel, symbol,
               priority, regime, verdict, reasons_json, payload_json
        FROM push_engine_dry_run_log
        WHERE trade_date = ?
    """
    params: list[Any] = [trade_date]
    if user_id is not None:
        query += " AND user_id = ?"
        params.append(user_id)
    if event_kinds is not None:
        placeholders = ",".join("?" for _ in event_kinds)
        query += f" AND event_kind IN ({placeholders})"
        params.extend(event_kinds)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    conn = get_read_connection()
    try:
        conn.row_factory = sqlite3.Row
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(query, tuple(params)).fetchall()  # nosec B608 — 佔位符數量由 event_kinds 長度產生，值仍參數化
    finally:
        conn.close()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        reasons_json = item.pop("reasons_json")
        payload_json = item.pop("payload_json")
        item["reasons"] = json.loads(reasons_json) if reasons_json else []
        item["payload"] = json.loads(payload_json) if payload_json else None
        results.append(item)
    return results


def get_opex_reeval_items(mode: str, statuses: Sequence[str]) -> list[OpexReevalItem]:
    """讀取指定模式與狀態的 OpEx 重估項目（依 week_key、symbol 排序）。

    讀取失敗拋出例外。
    """
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(
            f"""
            SELECT mode, symbol, week_key, flagged_trade_date, weekly_call_wall,
                   ex_weekly_call_wall, monthly_expiry, status, result_json
            FROM push_engine_opex_reeval
            WHERE mode = ? AND status IN ({placeholders})
            ORDER BY week_key, symbol
            """,  # nosec B608 — 佔位符數量由 statuses 長度產生，值仍參數化
            (mode, *statuses),
        ).fetchall()
    finally:
        conn.close()
    return [
        OpexReevalItem(
            mode=str(r[0]),
            symbol=str(r[1]),
            week_key=str(r[2]),
            flagged_trade_date=str(r[3]),
            weekly_call_wall=r[4],
            ex_weekly_call_wall=r[5],
            monthly_expiry=r[6],
            status=str(r[7]),
            result_json=r[8],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 寫入（async，經單一寫入者）
# ---------------------------------------------------------------------------


async def increment_active_trades(user_id: int, mode: str, session_date: str) -> None:
    """當日進行中交易數 +1；跨日時重置為 1 並清除停損旗標。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_daily_state
            (user_id, mode, trade_date, active_trades_today,
             has_long_stopout_today, updated_at)
        VALUES (?, ?, ?, 1, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode) DO UPDATE SET
            active_trades_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN active_trades_today + 1 ELSE 1 END,
            has_long_stopout_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN has_long_stopout_today ELSE 0 END,
            trade_date = excluded.trade_date,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, session_date),
    )


async def mark_long_stopout(user_id: int, mode: str, session_date: str) -> None:
    """標記當日已有多方停損；跨日時重置計數為 0。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_daily_state
            (user_id, mode, trade_date, active_trades_today,
             has_long_stopout_today, updated_at)
        VALUES (?, ?, ?, 0, 1, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode) DO UPDATE SET
            active_trades_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN active_trades_today ELSE 0 END,
            has_long_stopout_today = 1,
            trade_date = excluded.trade_date,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, session_date),
    )


async def upsert_engine_position(
    user_id: int, mode: str, position: EnginePosition
) -> None:
    """新增或更新引擎持倉；更新時保留原 opened_at。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_positions
            (user_id, mode, symbol, channel, stage, shares, avg_cost, capital_pct,
             breakout_wall, opened_trade_date, opened_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode, symbol) DO UPDATE SET
            channel = excluded.channel,
            stage = excluded.stage,
            shares = excluded.shares,
            avg_cost = excluded.avg_cost,
            capital_pct = excluded.capital_pct,
            breakout_wall = excluded.breakout_wall,
            opened_trade_date = excluded.opened_trade_date,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            user_id,
            mode,
            position.symbol.upper(),
            position.channel,
            position.stage,
            position.shares,
            position.avg_cost,
            position.capital_pct,
            position.breakout_wall,
            position.opened_trade_date,
        ),
    )


async def remove_engine_position(user_id: int, mode: str, symbol: str) -> int:
    """移除引擎持倉，回傳刪除筆數。"""
    return await execute_write_rowcount_async(
        "DELETE FROM push_engine_positions "
        "WHERE user_id = ? AND mode = ? AND symbol = ?",
        (user_id, mode, symbol.upper()),
    )


async def set_cc_flag(user_id: int, mode: str, symbol: str, active: bool) -> None:
    """設定標的的備兌買權旗標。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_cc_flags
            (user_id, mode, symbol, has_active_cc, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode, symbol) DO UPDATE SET
            has_active_cc = excluded.has_active_cc,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, symbol.upper(), 1 if active else 0),
    )


async def set_cooldown(
    user_id: int, mode: str, key: str, rank: int, until_utc: datetime
) -> None:
    """設定冷卻（覆寫既有紀錄）。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_cooldown
            (user_id, mode, cooldown_key, signal_rank, cooldown_until)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, mode, cooldown_key) DO UPDATE SET
            signal_rank = excluded.signal_rank,
            cooldown_until = excluded.cooldown_until
        """,
        (user_id, mode, key, rank, _format_utc(until_utc)),
    )


async def schedule_action(
    user_id: int,
    mode: str,
    symbol: str,
    action_kind: str,
    reason: Optional[str],
    created_trade_date: str,
    execute_trade_date: str,
) -> bool:
    """排入動作（INSERT OR IGNORE）；已存在相同唯一鍵時回 False。"""
    rowcount = await execute_write_rowcount_async(
        """
        INSERT OR IGNORE INTO push_engine_scheduled_actions
            (user_id, mode, symbol, action_kind, reason,
             created_trade_date, execute_trade_date)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            mode,
            symbol.upper(),
            action_kind,
            reason,
            created_trade_date,
            execute_trade_date,
        ),
    )
    return rowcount > 0


async def update_action_status(action_id: int, status: str) -> int:
    """更新排程動作狀態，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_scheduled_actions
        SET status = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (status, action_id),
    )


async def log_dry_run(entry: DryRunLogEntry) -> bool:
    """寫入乾跑決策日誌；成功回 True，失敗只記 log 並回 False，不中斷主流程。"""
    try:
        await execute_write_async(
            """
            INSERT INTO push_engine_dry_run_log
                (user_id, trade_date, event_kind, channel, symbol, priority,
                 regime, verdict, reasons_json, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.user_id,
                entry.trade_date,
                entry.event_kind,
                entry.channel,
                entry.symbol.upper() if entry.symbol else None,
                entry.priority,
                entry.regime,
                entry.verdict,
                json.dumps(list(entry.reasons), ensure_ascii=False),
                (
                    json.dumps(dict(entry.payload), ensure_ascii=False, default=str)
                    if entry.payload is not None
                    else None
                ),
            ),
        )
        return True
    except Exception as e:
        logger.error(
            f"寫入推播引擎乾跑日誌失敗 (event={entry.event_kind}, symbol={entry.symbol}): {e}"
        )
        return False


async def add_opex_reeval_item(
    mode: str,
    symbol: str,
    week_key: str,
    flagged_trade_date: str,
    weekly_call_wall: Optional[float],
    ex_weekly_call_wall: Optional[float],
    monthly_expiry: Optional[str],
) -> bool:
    """加入 OpEx 重估清單；新增回 True、已存在回 False。寫入錯誤拋出。"""
    if mode not in (MODE_DRY_RUN, MODE_LIVE):
        raise ValueError(f"未知的 mode: {mode}")
    rowcount = await execute_write_rowcount_async(
        """
        INSERT OR IGNORE INTO push_engine_opex_reeval
            (mode, symbol, week_key, flagged_trade_date, weekly_call_wall,
             ex_weekly_call_wall, monthly_expiry)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mode,
            symbol.upper(),
            week_key,
            flagged_trade_date,
            _finite_or_none(weekly_call_wall),
            _finite_or_none(ex_weekly_call_wall),
            monthly_expiry,
        ),
    )
    return rowcount > 0


async def archive_opex_reeval_week(mode: str, week_key: str) -> int:
    """將該週 PENDING 項目改為 ARCHIVED，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'ARCHIVED', updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND week_key = ? AND status = 'PENDING'
        """,
        (mode, week_key),
    )


async def complete_opex_reeval_item(
    mode: str, symbol: str, week_key: str, result_json: str
) -> int:
    """將 ARCHIVED 項目改為 DONE 並寫入結果，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'DONE', result_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND symbol = ? AND week_key = ? AND status = 'ARCHIVED'
        """,
        (result_json, mode, symbol.upper(), week_key),
    )


async def expire_opex_reeval_items(mode: str, before_week_key: str) -> int:
    """將早於 before_week_key 的未完成項目改為 EXPIRED，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'EXPIRED', updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND week_key < ? AND status IN ('PENDING', 'ARCHIVED')
        """,
        (mode, before_week_key),
    )
