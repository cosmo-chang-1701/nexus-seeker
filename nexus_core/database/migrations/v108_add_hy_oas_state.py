"""新增 HY OAS 節流閥單例狀態表（hy_oas_state）。"""

version = 108
description = "新增 hy_oas_state 單例狀態表（HY OAS 三段式曝險節流閥）"

# 刻意寫死字面值：遷移必須是當下的凍結快照，不從程式匯入。
sql = """
CREATE TABLE IF NOT EXISTS hy_oas_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    effective_tier TEXT NOT NULL CHECK (effective_tier IN ('NORMAL','CAUTION','REDUCE','SYSTEMIC')),
    raw_tier TEXT NOT NULL CHECK (raw_tier IN ('NORMAL','CAUTION','REDUCE','SYSTEMIC')),
    pending_tier TEXT CHECK (pending_tier IS NULL OR pending_tier IN ('NORMAL','CAUTION','REDUCE','SYSTEMIC')),
    consecutive_breach_days INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_breach_days >= 0),
    hysteresis_locked INTEGER NOT NULL DEFAULT 0 CHECK (hysteresis_locked IN (0, 1)),
    recovery_streak_days INTEGER NOT NULL DEFAULT 0 CHECK (recovery_streak_days >= 0),
    last_fred_date TEXT,
    hy_oas REAL,
    hy_oas_1m REAL,
    ig_oas REAL,
    ig_oas_1m REAL,
    hy_ig_spread REAL,
    hy_ig_spread_1m REAL,
    vts_ratio REAL,
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
