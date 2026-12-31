"""Tier 1 空間耗盡與日線 8 EMA 連續跌破天數的持久狀態（汰弱排序用）。"""

import sqlite3

version = 119
description = (
    "新增 push_engine_positions 的 space_exhausted_streak、space_last_eval_date、"
    "space_notified_date、ema8_below_streak、ema8_eval_date"
)

sql = ""

# 欄位名與型別為凍結字面值
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("space_exhausted_streak", "INTEGER"),
    ("space_last_eval_date", "TEXT"),
    ("space_notified_date", "TEXT"),
    ("ema8_below_streak", "INTEGER"),
    ("ema8_eval_date", "TEXT"),
)


def migrate_data(conn: sqlite3.Connection) -> None:
    """補齊缺少的欄位（可重複執行；由 runner commit）。"""
    existing = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(push_engine_positions)")
    }
    for name, column_type in _COLUMNS:
        if name not in existing:
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            conn.execute(
                f"ALTER TABLE push_engine_positions ADD COLUMN {name} {column_type}"
            )
