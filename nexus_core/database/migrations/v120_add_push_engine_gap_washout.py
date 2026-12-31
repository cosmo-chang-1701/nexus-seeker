"""盤前跳空洗盤追蹤狀態（暫撤停損 → 首根 15 分 K 確認 → 重掛稽核）。"""

version = 120
description = "新增 push_engine_gap_washout（盤前跳空洗盤追蹤狀態）"

sql = """
CREATE TABLE IF NOT EXISTS push_engine_gap_washout (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    trigger_price REAL NOT NULL,
    premarket_price REAL NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, mode, symbol)
);
"""
