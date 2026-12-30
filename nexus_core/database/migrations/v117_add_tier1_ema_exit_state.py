"""Tier 1 日線 8／21 EMA 出場所需的持久狀態：啟用日、21 EMA 提醒段落與豁免確認日。"""

import sqlite3

version = 117
description = (
    "新增 push_engine_rule_activation 與 push_engine_positions 的 "
    "ema21_reminder_streak_start、ema21_exempt_through"
)

# CHECK 列舉值與欄位清單為凍結字面值，不引用程式碼中的常數
sql = """
CREATE TABLE IF NOT EXISTS push_engine_rule_activation (
    mode TEXT NOT NULL CHECK (mode IN ('DRY_RUN','LIVE')),
    rule_key TEXT NOT NULL,
    activated_trade_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (mode, rule_key)
);
"""


def migrate_data(conn: sqlite3.Connection) -> None:
    """補齊缺少的欄位（可重複執行；由 runner commit）。

    ALTER 不放在 `sql`：runner 遇 duplicate column 會視為成功並略過其後語句。
    """
    existing = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(push_engine_positions)")
    }
    for name in ("ema21_reminder_streak_start", "ema21_exempt_through"):
        if name not in existing:
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            conn.execute(f"ALTER TABLE push_engine_positions ADD COLUMN {name} TEXT")
