"""新增盤中體制 C 日期、核心輪動每日紀錄表與戰術緩衝設定欄位。"""

version = 114
description = (
    "新增 regime_intraday_c、core_rotation_daily 表與 user_settings.tactical_buffer"
)

# 刻意寫死字面值（遷移是凍結快照）。runner 用 executescript，中途失敗時前面的
# 語句已生效：兩個 CREATE 可重跑，不可重跑的 ALTER 必須放最後。
# tactical_buffer 可為 NULL、無預設、不回填：NULL 代表關閉。
sql = """
CREATE TABLE IF NOT EXISTS regime_intraday_c (
    trade_date TEXT NOT NULL PRIMARY KEY,
    first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS core_rotation_daily (
    user_id INTEGER NOT NULL,
    trade_date TEXT NOT NULL,
    target_key TEXT NOT NULL,
    regime TEXT NOT NULL CHECK (regime IN ('A', 'B', 'C')),
    status TEXT NOT NULL CHECK (status IN ('CLAIMED', 'SENT')),
    blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1)),
    plan_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, trade_date)
);

ALTER TABLE user_settings ADD COLUMN tactical_buffer INTEGER;
"""
