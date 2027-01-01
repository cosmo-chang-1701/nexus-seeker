"""Long Call 全數平倉指示送達紀錄（部位仍在登記中時每日提醒）。"""

version = 123
description = "push_engine_long_call_state 新增 close_all_sent_date／close_all_reason"

# 兩欄須同進同退：遷移執行器遇 duplicate column 會標記成功，半套用就永遠缺欄
sql = """
BEGIN;
ALTER TABLE push_engine_long_call_state ADD COLUMN close_all_sent_date TEXT;
ALTER TABLE push_engine_long_call_state ADD COLUMN close_all_reason TEXT;
COMMIT;
"""
