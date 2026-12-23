"""新增極端防禦逃生閥的每位使用者狀態表（escape_valve_state）。"""

version = 110
description = "新增 escape_valve_state 表（極端防禦逃生閥狀態）"

# 刻意寫死字面值：遷移必須是當下的凍結快照，不從程式匯入。不寫入任何資料列。
sql = """
CREATE TABLE IF NOT EXISTS escape_valve_state (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('INACTIVE','ACTIVE_COOLDOWN','RECOVERY_STAGE_1')),
    triggered_by_hy_oas_red INTEGER NOT NULL CHECK (triggered_by_hy_oas_red IN (0, 1)),
    required_cooldown_days INTEGER NOT NULL CHECK (required_cooldown_days IN (3, 5)),
    cooldown_days INTEGER NOT NULL CHECK (typeof(cooldown_days) = 'integer' AND cooldown_days >= 0),
    stage1_hold_days INTEGER NOT NULL CHECK (typeof(stage1_hold_days) = 'integer' AND stage1_hold_days >= 0),
    mdd_red_silence_days_remaining INTEGER NOT NULL CHECK (mdd_red_silence_days_remaining IN (0, 1, 2, 3)),
    last_eval_date TEXT CHECK (last_eval_date IS NULL OR last_eval_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    near_limit_armed INTEGER NOT NULL CHECK (near_limit_armed IN (0, 1)),
    red_light_armed INTEGER NOT NULL CHECK (red_light_armed IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP CHECK (length(updated_at) > 0)
);
"""
