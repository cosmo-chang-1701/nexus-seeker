version = 102
description = "新增 30D 滾動回撤守門狀態表 mdd_guard_state"

# pending_push：尚未送達的燈號推播（NULL / 'YELLOW' / 'RED'），送達後才由 runtime 清除。
sql = """
CREATE TABLE IF NOT EXISTS mdd_guard_state (
    user_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('NORMAL', 'YELLOW_COOLDOWN', 'RED_LOCKOUT')),
    red_armed INTEGER NOT NULL DEFAULT 1 CHECK (red_armed IN (0, 1)),
    red_lockout_trigger_date TEXT,
    red_lockout_until TEXT,
    red_lockout_remaining_trading_days INTEGER NOT NULL DEFAULT 0,
    peak_index REAL,
    last_dd REAL,
    last_eval_trade_date TEXT,
    pending_push TEXT CHECK (pending_push IN ('YELLOW', 'RED')),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
