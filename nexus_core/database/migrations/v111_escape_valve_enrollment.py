"""新增逃生閥納入名單、為既有使用者補 INACTIVE 狀態列、新增回撤基準欄位。"""

version = 111
description = "新增 escape_valve_enrollment 表、補既有使用者狀態列與 retrigger_ref_mdd"

# 刻意寫死字面值（遷移是凍結快照）。runner 用 executescript，中途失敗時前面的
# 語句已生效：各語句皆可重跑，不可重跑的 ALTER 必須放最後。
# user_id 只收整數：非整數值寫入 INTEGER PRIMARY KEY 會讓整個遷移失敗。
sql = """
CREATE TABLE IF NOT EXISTS escape_valve_enrollment (
    user_id INTEGER PRIMARY KEY,
    enrolled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT OR IGNORE INTO escape_valve_state (
    user_id, status, triggered_by_hy_oas_red, required_cooldown_days,
    cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining,
    last_eval_date, near_limit_armed, red_light_armed
)
SELECT user_id, 'INACTIVE', 0, 3, 0, 0, 0, NULL, 1, 1
FROM (
    SELECT user_id FROM portfolio
    UNION SELECT user_id FROM watchlist
    UNION SELECT user_id FROM user_settings
    UNION SELECT user_id FROM assets
)
WHERE typeof(user_id) = 'integer';

INSERT OR IGNORE INTO escape_valve_enrollment (user_id)
SELECT user_id FROM escape_valve_state;

ALTER TABLE escape_valve_state ADD COLUMN retrigger_ref_mdd REAL;
"""
