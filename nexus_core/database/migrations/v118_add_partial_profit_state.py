"""Tier 1 部分停利建議所需的持久狀態：每段部位生命週期只建議一次。"""

import sqlite3

version = 118
description = "新增 push_engine_positions 的 partial_profit_notified_date"

sql = ""


def migrate_data(conn: sqlite3.Connection) -> None:
    """補齊缺少的欄位（可重複執行；由 runner commit）。"""
    existing = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(push_engine_positions)")
    }
    if "partial_profit_notified_date" not in existing:
        conn.execute(
            "ALTER TABLE push_engine_positions "
            "ADD COLUMN partial_profit_notified_date TEXT"
        )
