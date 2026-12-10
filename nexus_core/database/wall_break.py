"""wall_break.py — GEX 牆突破／跌破的錨點與事件存取層。

edge 約每 30 分鐘依當下現價重算 CallWall/PutWall，被突破的牆必須是穩定參照，故以
「前一交易日收盤牆」為錨點：管線每輪對 (symbol, 今日) upsert 當下看到的牆，當日最後
一輪即留下收盤牆；隔日以 `trade_date < today` 的最新一列作為錨點。

事件以 (symbol, trade_date, direction, trigger_kind) 唯一；次一交易日首輪掃描補寫
T+1 結算欄位，事件表同時是後續校準用的前向收集紀錄 (保留 180 天)。

所有寫入一律經 `database/connection.py` 的寫入佇列 (單一寫入者不變式)。資料表定義見
migrations/v097_add_wall_break_tables.py。
"""

import asyncio
import json
import logging
import sqlite3
from typing import Any, Mapping, Optional, Sequence

from database.connection import (
    execute_write_async,
    execute_write_many_async,
    execute_write_rowcount_async,
    get_read_connection,
)

logger = logging.getLogger(__name__)

# 可寫入欄位：不含 id / t1_* / created_at (由 DB 預設或 T+1 結算寫入)。
WALL_BREAK_EVENT_COLUMNS: tuple[str, ...] = (
    "symbol",
    "trade_date",
    "direction",
    "trigger_kind",
    "bar_time",
    "anchor_trade_date",
    "old_wall",
    "close",
    "verdict",
    "label",
    "gates_json",
    "old_wall_oi",
    "oi_expiry",
    "gex_expiry",
    "old_wall_gex",
)

_INSERT_EVENT_SQL = (
    f"INSERT OR IGNORE INTO wall_break_events ({', '.join(WALL_BREAK_EVENT_COLUMNS)}) "  # nosemgrep
    f"VALUES ({', '.join('?' for _ in WALL_BREAK_EVENT_COLUMNS)})"
)


T1_SEND_TIERS: tuple[str, ...] = ("P1", "P2", "FUND")

# 與 services/wall_break_service.py::T1_EXPIRED_VERDICT 同值（DB 層不匯入 service）。
_T1_EXPIRED_VERDICT = "EXPIRED"


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict[str, Any]:
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def _wall_or_none(value: Optional[float]) -> Optional[float]:
    """非正數或無法解析的牆價視為缺值。"""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


async def upsert_wall_anchor(
    symbol: str,
    trade_date: str,
    call_wall: Optional[float],
    put_wall: Optional[float],
    gex_expiry: Optional[str],
) -> bool:
    """寫入／覆蓋 (symbol, trade_date) 的牆。失敗回傳 False，不拋例外。"""
    try:
        await execute_write_async(
            """
            INSERT INTO wall_anchor (symbol, trade_date, call_wall, put_wall, gex_expiry)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(symbol, trade_date) DO UPDATE SET
                call_wall = excluded.call_wall,
                put_wall = excluded.put_wall,
                gex_expiry = excluded.gex_expiry,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                symbol.upper(),
                trade_date,
                _wall_or_none(call_wall),
                _wall_or_none(put_wall),
                gex_expiry,
            ),
        )
        return True
    except Exception as e:
        logger.error(f"[{symbol}] 牆錨點寫入失敗: {e}")
        return False


def get_latest_wall_anchor_before(
    symbol: str, trade_date: str
) -> Optional[dict[str, Any]]:
    """取 trade_date 之前 (不含) 最近一個交易日的牆。查無或失敗回傳 None。"""
    conn = None
    try:
        conn = get_read_connection()
        conn.row_factory = _dict_factory
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT symbol, trade_date, call_wall, put_wall, gex_expiry
            FROM wall_anchor
            WHERE symbol = ? AND trade_date < ?
            ORDER BY trade_date DESC
            LIMIT 1
            """,
            (symbol.upper(), trade_date),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"[{symbol}] 牆錨點讀取失敗: {e}")
        return None
    finally:
        if conn:
            conn.close()


async def insert_wall_break_event(event: Mapping[str, Any]) -> bool:
    """INSERT OR IGNORE 一筆事件。僅在新增成功時回傳 True；不拋例外。"""
    try:
        values = [event.get(col) for col in WALL_BREAK_EVENT_COLUMNS]
        values[0] = str(event.get("symbol") or "").upper()
        n = await execute_write_rowcount_async(_INSERT_EVENT_SQL, tuple(values))
        return n > 0
    except Exception as e:
        logger.error(f"[{event.get('symbol')}] 牆突破事件寫入失敗: {e}")
        return False


def get_wall_break_event(
    symbol: str, trade_date: str, direction: str, trigger_kind: str
) -> Optional[dict[str, Any]]:
    conn = None
    try:
        conn = get_read_connection()
        conn.row_factory = _dict_factory
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT * FROM wall_break_events
            WHERE symbol = ? AND trade_date = ? AND direction = ? AND trigger_kind = ?
            """,
            (symbol.upper(), trade_date, direction, trigger_kind),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"[{symbol}] 牆突破事件讀取失敗: {e}")
        return None
    finally:
        if conn:
            conn.close()


def get_pending_t1_events(symbol: str, before_trade_date: str) -> list[dict[str, Any]]:
    """尚未做 T+1 結算的收盤突破事件 (僅 CLOSE_BEYOND、且事件日早於 before_trade_date)。

    t1_verdict 可能值：CONFIRMED | FAKE | UNDETERMINED | EXPIRED（逾期未結算，僅紀錄）。
    """
    conn = None
    try:
        conn = get_read_connection()
        conn.row_factory = _dict_factory
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT * FROM wall_break_events
            WHERE symbol = ? AND trigger_kind = 'CLOSE_BEYOND'
              AND t1_verdict IS NULL AND trade_date < ?
            ORDER BY trade_date, id
            """,
            (symbol.upper(), before_trade_date),
        )
        return list(cursor.fetchall())
    except Exception as e:
        logger.error(f"[{symbol}] 待結算牆突破事件讀取失敗: {e}")
        return []
    finally:
        if conn:
            conn.close()


async def save_wall_break_t1(
    event_id: int,
    t1_trade_date: str,
    t1_verdict: str,
    t1_label: str,
    t1_gates_json: str,
) -> bool:
    """寫入 T+1 結算。僅在尚未結算時更新；實際更新一列才回傳 True。"""
    try:
        n = await execute_write_rowcount_async(
            """
            UPDATE wall_break_events
            SET t1_trade_date = ?, t1_verdict = ?, t1_label = ?,
                t1_gates_json = ?, t1_checked_at = CURRENT_TIMESTAMP
            WHERE id = ? AND t1_verdict IS NULL
            """,
            (t1_trade_date, t1_verdict, t1_label, t1_gates_json, int(event_id)),
        )
        return n == 1
    except Exception as e:
        logger.error(f"牆突破 T+1 結算寫入失敗 (id={event_id}): {e}")
        return False


async def expire_stale_pending_t1_events(before_trade_date: str) -> int:
    """將事件日早於 before_trade_date、仍未結算的收盤突破事件標為 EXPIRED。

    回傳實際更新列數；失敗回傳 0。t1_trade_date 維持 NULL (從未做過結算掃描)。
    """
    try:
        n = await execute_write_rowcount_async(
            """
            UPDATE wall_break_events
            SET t1_verdict = ?, t1_label = '逾期未結算（未再掃描）',
                t1_gates_json = ?, t1_checked_at = CURRENT_TIMESTAMP
            WHERE t1_verdict IS NULL AND trigger_kind = 'CLOSE_BEYOND'
              AND trade_date < ?
            """,
            (
                _T1_EXPIRED_VERDICT,
                json.dumps({"reason": "stale_sweep"}),
                before_trade_date,
            ),
        )
        return max(0, int(n))
    except Exception as e:
        logger.error(f"牆突破逾期未結算標記失敗: {e}")
        return 0


async def save_wall_break_t1_metrics(event_id: int, metrics_json: str) -> bool:
    """寫入 T+1 結構數值快照。實際更新一列才回傳 True；失敗不拋例外。"""
    try:
        n = await execute_write_rowcount_async(
            "UPDATE wall_break_events SET t1_metrics_json = ? WHERE id = ?",
            (metrics_json, int(event_id)),
        )
        return n == 1
    except Exception as e:
        logger.error(f"牆突破 T+1 結構數值寫入失敗 (id={event_id}): {e}")
        return False


def get_t1_confirmed_breakouts(symbol: str, t1_trade_date: str) -> list[dict[str, Any]]:
    """指定 T+1 結算日已確認的收盤突破事件。讀取失敗拋出例外 (不得視為無事件)。"""
    conn = get_read_connection()
    try:
        conn.row_factory = _dict_factory
        rows = conn.execute(
            """
            SELECT * FROM wall_break_events
            WHERE symbol = ? AND t1_trade_date = ? AND t1_verdict = 'CONFIRMED'
              AND direction = 'BREAKOUT' AND trigger_kind = 'CLOSE_BEYOND'
            ORDER BY id
            """,
            (symbol.upper(), t1_trade_date),
        ).fetchall()
        return list(rows)
    finally:
        conn.close()


def _t1_sent_exists(event_id: int, user_id: int, tier: str) -> bool:
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT 1 FROM wall_break_t1_sent
            WHERE event_id = ? AND user_id = ? AND tier = ?
            """,
            (event_id, user_id, tier),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


async def claim_t1_send(
    event_id: int, user_id: int, tier: str, sent_et_date: str, daily_p1_cap: int
) -> str:
    """原子地認領一次 T+1 實推。

    回傳 "CLAIMED"（可推送）、"ALREADY"（已認領過）或 "CAP"（當日 P1 已達上限）。
    DB 錯誤一律拋出，呼叫端不得因此放行。
    """
    if tier not in T1_SEND_TIERS:
        raise ValueError(f"未知的 T+1 推送層級: {tier}")
    if tier == "P1":
        # 上限判斷與寫入合為單一語句，於單一寫入者上原子完成
        n = await execute_write_rowcount_async(
            """
            INSERT OR IGNORE INTO wall_break_t1_sent
                (event_id, user_id, tier, sent_et_date)
            SELECT ?, ?, ?, ?
            WHERE (
                SELECT COUNT(*) FROM wall_break_t1_sent
                WHERE user_id = ? AND tier = 'P1' AND sent_et_date = ?
            ) < ?
            """,
            (
                event_id,
                user_id,
                tier,
                sent_et_date,
                user_id,
                sent_et_date,
                daily_p1_cap,
            ),
        )
    else:
        n = await execute_write_rowcount_async(
            """
            INSERT OR IGNORE INTO wall_break_t1_sent
                (event_id, user_id, tier, sent_et_date)
            VALUES (?, ?, ?, ?)
            """,
            (event_id, user_id, tier, sent_et_date),
        )
    if n == 1:
        return "CLAIMED"
    exists = await asyncio.to_thread(_t1_sent_exists, event_id, user_id, tier)
    return "ALREADY" if exists else "CAP"


def has_t1_sent(event_id: int, user_id: int, tier: str) -> bool:
    """是否已認領指定層級的 T+1 推送。讀取失敗拋出例外。"""
    if tier not in T1_SEND_TIERS:
        raise ValueError(f"未知的 T+1 推送層級: {tier}")
    return _t1_sent_exists(int(event_id), int(user_id), tier)


def all_users_sent_t1_p1(event_id: int, user_ids: Sequence[int]) -> bool:
    """是否所有指定使用者皆已認領該事件的 T+1 P1 推送。讀取失敗拋出例外。"""
    uid_set = {int(uid) for uid in user_ids}
    if not uid_set:
        return True
    placeholders = ",".join("?" for _ in uid_set)
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        row = conn.execute(
            f"""
            SELECT COUNT(DISTINCT user_id) FROM wall_break_t1_sent
            WHERE event_id = ? AND tier = 'P1' AND user_id IN ({placeholders})
            """,  # nosec B608 — 佔位符數量由 uid_set 長度產生，值仍參數化
            (int(event_id), *sorted(uid_set)),
        ).fetchone()
        return int(row[0]) >= len(uid_set)
    finally:
        conn.close()


async def release_t1_send(event_id: int, user_id: int, tier: str) -> bool:
    """釋放已認領但未實際入列的 T+1 推送紀錄；實際刪除一列才回傳 True。"""
    if tier not in T1_SEND_TIERS:
        raise ValueError(f"未知的 T+1 推送層級: {tier}")
    n = await execute_write_rowcount_async(
        """
        DELETE FROM wall_break_t1_sent
        WHERE event_id = ? AND user_id = ? AND tier = ?
        """,
        (int(event_id), int(user_id), tier),
    )
    return n > 0


def count_t1_p1_sent(user_id: int, sent_et_date: str) -> int:
    """使用者當日已認領的 P1 推送數。讀取失敗拋出例外 (不得視為 0)。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM wall_break_t1_sent
            WHERE user_id = ? AND tier = 'P1' AND sent_et_date = ?
            """,
            (user_id, sent_et_date),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


async def purge_stale_wall_break(
    anchor_retention_days: int = 14, event_retention_days: int = 180
) -> int:
    """保留期清理。回傳實際刪除的總列數；失敗回傳 0。"""
    try:
        counts = await execute_write_many_async(
            [
                (
                    "DELETE FROM wall_anchor WHERE trade_date < date('now', ?)",
                    (f"-{int(anchor_retention_days)} days",),
                ),
                (
                    "DELETE FROM wall_break_events WHERE created_at < datetime('now', ?)",
                    (f"-{int(event_retention_days)} days",),
                ),
                (
                    "DELETE FROM wall_break_t1_sent WHERE created_at < datetime('now', ?)",
                    (f"-{int(event_retention_days)} days",),
                ),
            ]
        )
        return max(0, sum(max(0, int(c)) for c in counts))
    except Exception as e:
        logger.error(f"wall_break 保留期清理失敗: {e}")
        return 0


__all__ = [
    "WALL_BREAK_EVENT_COLUMNS",
    "upsert_wall_anchor",
    "get_latest_wall_anchor_before",
    "insert_wall_break_event",
    "get_wall_break_event",
    "get_pending_t1_events",
    "save_wall_break_t1",
    "expire_stale_pending_t1_events",
    "purge_stale_wall_break",
    "save_wall_break_t1_metrics",
    "get_t1_confirmed_breakouts",
    "claim_t1_send",
    "has_t1_sent",
    "all_users_sent_t1_p1",
    "release_t1_send",
    "count_t1_p1_sent",
]
