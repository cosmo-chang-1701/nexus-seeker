version = 101
description = (
    "新增 T+1 結構數值快照欄位 (wall_break_events.t1_metrics_json) 與 OpEx 後重估清單表 "
    "(push_engine_opex_reeval)，以及 T+1 實推去重與每日 P1 上限紀錄表 (wall_break_t1_sent)"
)

sql = """
CREATE TABLE IF NOT EXISTS push_engine_opex_reeval (
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    week_key TEXT NOT NULL,            -- 該 ET 週的週五 ISO 日期
    flagged_trade_date TEXT NOT NULL,  -- 發出釘住卡的 ET 交易日
    weekly_call_wall REAL,
    ex_weekly_call_wall REAL,
    monthly_expiry TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING | ARCHIVED | DONE | EXPIRED
    result_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (mode, symbol, week_key)
);
CREATE INDEX IF NOT EXISTS idx_push_engine_opex_reeval_mode_status
    ON push_engine_opex_reeval (mode, status);
CREATE TABLE IF NOT EXISTS wall_break_t1_sent (
    event_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    tier TEXT NOT NULL,           -- 'P1' | 'P2' | 'FUND'
    sent_et_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (event_id, user_id, tier)
);
CREATE INDEX IF NOT EXISTS idx_wall_break_t1_sent_user_day
    ON wall_break_t1_sent (user_id, sent_et_date, tier);
-- ALTER 必須放最後：runner 遇 duplicate column 會視為成功並略過其後語句
ALTER TABLE wall_break_events ADD COLUMN t1_metrics_json TEXT;
"""
