version = 106
description = (
    "移除已退役自選標的推播頻道的使用者設定列：advisory_entry_signal、"
    "alpha_price_volume_watch、alpha_wall_break"
)

# 三個頻道的推播來源（進場顧問、價量突破警報、GEX 牆突破）已由統一推播引擎取代並移除，
# 註冊表不再列出它們。殘留列不會被讀取，但保留只會讓設定表帶著無意義的資料，故一次清掉。
# 刻意寫死 key 字面值：遷移必須是當下的凍結快照，不從註冊表匯入。
# defense_gamma_fragility 與 alpha_market_signals (DDP) 仍保留，不在刪除之列。
sql = """
DELETE FROM user_notification_settings
WHERE notification_key IN (
    'advisory_entry_signal',
    'alpha_price_volume_watch',
    'alpha_wall_break'
);
"""
