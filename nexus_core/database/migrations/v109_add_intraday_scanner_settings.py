"""新增 user_intraday_scanner_settings 資料表（盤中背景掃描排程開關）。"""

version = 109
description = "新增 user_intraday_scanner_settings 資料表（盤中背景掃描排程開關）"

# 刻意寫死字面值：遷移必須是當下的凍結快照，不從程式匯入。
sql = """
CREATE TABLE IF NOT EXISTS user_intraday_scanner_settings (
    user_id INTEGER NOT NULL,
    scanner_key TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, scanner_key)
);
"""
