version = 112
description = (
    "新增 user_settings.regime_profile_mode_choice（體制風控模式選擇，NULL = 自動切換）"
)

# 刻意寫死字面值（遷移是凍結快照）。可為 NULL、無預設、不回填：
# v105 的 regime_profile_mode 保留原樣且不再讀取，回滾舊版程式仍可運作。
sql = """
ALTER TABLE user_settings ADD COLUMN regime_profile_mode_choice TEXT;
"""
