"""新增正式期單檔上限開關欄位 user_settings.formal_single_name_cap。"""

version = 116
description = "新增 user_settings.formal_single_name_cap"

# 可為 NULL、無預設、不回填：NULL 代表關閉。
sql = """
ALTER TABLE user_settings ADD COLUMN formal_single_name_cap INTEGER;
"""
