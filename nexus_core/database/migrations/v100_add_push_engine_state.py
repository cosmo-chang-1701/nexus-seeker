version = 100
description = (
    "新增推播引擎 v2.2 狀態表（每日計數、持倉通道、CC 旗標、冷卻、排程動作、乾跑決策日誌）；"
    "五張狀態表帶 mode（DRY_RUN | LIVE），乾跑決策日誌表不帶 mode；本輪僅寫入 DRY_RUN"
)

# 每日計數採惰性重置：trade_date 與當日 session_date 不同時，讀取端視為 0 / False。
# 時間欄位為 UTC 'YYYY-MM-DD HH:MM:SS'，trade_date 為 ET 'YYYY-MM-DD'。
sql = """
CREATE TABLE IF NOT EXISTS push_engine_daily_state (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    active_trades_today INTEGER NOT NULL DEFAULT 0,
    has_long_stopout_today INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, mode)
);

CREATE TABLE IF NOT EXISTS push_engine_positions (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    channel TEXT NOT NULL,
    stage INTEGER,
    shares REAL,
    avg_cost REAL,
    capital_pct REAL,
    breakout_wall REAL,
    opened_trade_date TEXT,
    opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, mode, symbol)
);

CREATE TABLE IF NOT EXISTS push_engine_cc_flags (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    has_active_cc INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, mode, symbol)
);

CREATE TABLE IF NOT EXISTS push_engine_cooldown (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    cooldown_key TEXT NOT NULL,
    signal_rank INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT NOT NULL,
    PRIMARY KEY (user_id, mode, cooldown_key)
);

CREATE TABLE IF NOT EXISTS push_engine_scheduled_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    reason TEXT,
    created_trade_date TEXT NOT NULL,
    execute_trade_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (user_id, mode, symbol, action_kind, execute_trade_date)
);
CREATE INDEX IF NOT EXISTS idx_push_engine_sched_mode_date_status
    ON push_engine_scheduled_actions (mode, execute_trade_date, status);

CREATE TABLE IF NOT EXISTS push_engine_dry_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    evaluated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    trade_date TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    channel TEXT,
    symbol TEXT,
    priority TEXT,
    regime TEXT,
    verdict TEXT NOT NULL,
    reasons_json TEXT,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_push_engine_dry_run_log_date
    ON push_engine_dry_run_log (trade_date);
CREATE INDEX IF NOT EXISTS idx_push_engine_dry_run_log_user_symbol_date
    ON push_engine_dry_run_log (user_id, symbol, trade_date);
"""
