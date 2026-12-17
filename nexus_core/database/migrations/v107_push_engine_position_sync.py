import sqlite3

version = 107
description = (
    "推播引擎持倉同步：新增 P1 進場卡帳本並為 push_engine_positions 補齊進場欄位"
)

# CHECK 列舉值與欄位清單為凍結字面值，不引用程式碼中的常數
sql = """
CREATE TABLE IF NOT EXISTS push_engine_entry_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('DRY_RUN','LIVE')),
    symbol TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('CH1','STAGE0','RS_LEADER','CH4')),
    stage INTEGER NOT NULL DEFAULT 0 CHECK (stage BETWEEN 0 AND 3),
    ch4_path TEXT CHECK (ch4_path IS NULL OR ch4_path IN ('A','B','C')),
    source TEXT NOT NULL DEFAULT 'ENGINE_P1' CHECK (source IN ('ENGINE_P1','T1_P1')),
    entry_price REAL,
    stop_price REAL,
    target_shares INTEGER,
    call_wall_at_entry REAL,
    put_wall_at_entry REAL,
    breakout_wall REAL,
    entry_low REAL,
    sent_trade_date TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (user_id, mode, symbol, channel, stage, sent_trade_date)
);
CREATE INDEX IF NOT EXISTS idx_push_engine_entry_cards_open
    ON push_engine_entry_cards (user_id, mode, consumed_at, sent_trade_date);
"""

_POSITION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ch4_path", "TEXT"),
    ("stop_price", "REAL"),
    ("call_wall_at_entry", "REAL"),
    ("put_wall_at_entry", "REAL"),
    ("entry_low", "REAL"),
    ("source", "TEXT"),
    ("entry_card_id", "INTEGER"),
    ("breakeven_notified_date", "TEXT"),
)


def migrate_data(conn: sqlite3.Connection) -> None:
    """為 push_engine_positions 補齊缺少的進場欄位（可重複執行；由 runner commit）。

    ALTER 不放在 `sql`：runner 遇 duplicate column 會視為成功並略過其後語句。
    """
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(push_engine_positions)")
    }
    for name, decl in _POSITION_COLUMNS:
        if name not in existing:
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            conn.execute(f"ALTER TABLE push_engine_positions ADD COLUMN {name} {decl}")
