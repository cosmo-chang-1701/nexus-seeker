version = 105
description = (
    "新增 user_settings.regime_profile_mode（體制風控模式，預設固定基準）"
    "與 regime_profile_state 參數組選擇器狀態表"
)

# 刻意寫死字面值：遷移必須是當下的凍結快照，不從程式匯入。
# 預設 LOCKED_CONSERVATIVE，既有使用者遷移後行為不變，須在 /settings 主動改選。
sql = """
CREATE TABLE IF NOT EXISTS regime_profile_state (
    user_id INTEGER PRIMARY KEY,
    entry_profile TEXT NOT NULL CHECK (entry_profile IN ('CONSERVATIVE','AGGRESSIVE')),
    guard_profile TEXT NOT NULL CHECK (guard_profile IN ('CONSERVATIVE','AGGRESSIVE')),
    upgrade_streak INTEGER NOT NULL DEFAULT 0 CHECK (upgrade_streak >= 0),
    last_observed_trade_date TEXT,
    reason_code TEXT NOT NULL,
    last_regime TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- ALTER 必須放最後：runner 遇 duplicate column 會視為成功並略過其後語句
ALTER TABLE user_settings ADD COLUMN regime_profile_mode TEXT DEFAULT 'LOCKED_CONSERVATIVE';
"""
