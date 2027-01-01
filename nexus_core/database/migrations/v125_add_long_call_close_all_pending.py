"""Long Call 全數平倉卡因 P0 頻道關閉而未送出時的待補發紀錄（跨重啟保留）。"""

version = 125
description = (
    "push_engine_long_call_state 新增 close_all_pending_at／reason／next_round"
)

# 三欄須同進同退：遷移執行器遇 duplicate column 會標記成功，半套用就永遠缺欄
sql = """
BEGIN;
ALTER TABLE push_engine_long_call_state ADD COLUMN close_all_pending_at TEXT;
ALTER TABLE push_engine_long_call_state ADD COLUMN close_all_pending_reason TEXT;
ALTER TABLE push_engine_long_call_state ADD COLUMN close_all_pending_next_round INTEGER;
COMMIT;
"""
