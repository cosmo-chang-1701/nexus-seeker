version = 104
description = (
    "移除已下線推播頻道的使用者設定列：heartbeat_symbol_deep、alpha_option_scan、"
    "alpha_polymarket、briefing_weekly_vtr、vtr_virtual_trades，以及指向它們的舊別名列 "
    "weekly_vtr_report、polymarket_whale_alert、polymarket_prob_shift_alert"
)

# 五個頻道的推播來源（個股深度心跳、NRO 期權掃描、Polymarket 巨鯨、VTR 週報與虛擬交易通知）
# 已全數移除，註冊表與 LEGACY_KEY_ALIASES 也不再列出它們。殘留列不會被讀取
# （_merge_rows 會略過未知 key），但保留只會讓 user_notification_settings 帶著無意義的資料，
# 故一次清掉；三個舊別名鍵（v061 前的舊列）一併刪除。
# 刻意寫死 key 字面值：遷移必須是當下的凍結快照，不從註冊表匯入。
# alpha_market_signals 仍保留（僅剩 DDP 推播），不在刪除之列。
sql = """
DELETE FROM user_notification_settings
WHERE notification_key IN (
    'heartbeat_symbol_deep',
    'alpha_option_scan',
    'alpha_polymarket',
    'briefing_weekly_vtr',
    'vtr_virtual_trades',
    'weekly_vtr_report',
    'polymarket_whale_alert',
    'polymarket_prob_shift_alert'
);
"""
