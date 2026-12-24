"""新增每日收盤體制紀錄表（供日後「連續 2 個收盤」確認）。"""

version = 113
description = "新增 regime_close_daily 表（每個 NYSE 交易日的收盤體制紀錄）"

# 刻意寫死字面值（遷移是凍結快照）。runner 用 executescript，語句須可重跑；不回填。
sql = """
CREATE TABLE IF NOT EXISTS regime_close_daily (
    trade_date TEXT NOT NULL PRIMARY KEY,
    regime TEXT NOT NULL CHECK (regime IN ('A', 'B', 'C', 'UNKNOWN')),
    spx_buffer_pct REAL,
    vix REAL,
    vts_ratio REAL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
