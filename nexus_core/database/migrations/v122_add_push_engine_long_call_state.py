"""Long Call 持倉狀態（出卡待登記 → 持有 → 結案）。"""

version = 122
description = "新增 push_engine_long_call_state（Long Call 進出場狀態）"

sql = """
CREATE TABLE IF NOT EXISTS push_engine_long_call_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    contract TEXT NOT NULL,
    underlying TEXT NOT NULL,
    expiry TEXT NOT NULL,
    strike REAL NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('CARD', 'OBSERVED')),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'OPEN', 'CLOSED')),
    sent_trade_date TEXT,
    card_contracts INTEGER,
    card_premium REAL,
    invalidation_line REAL,
    line_source TEXT,
    initial_contracts INTEGER,
    partial_notified_date TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_long_call_state_open
    ON push_engine_long_call_state (user_id, mode, contract)
    WHERE status != 'CLOSED';
"""
