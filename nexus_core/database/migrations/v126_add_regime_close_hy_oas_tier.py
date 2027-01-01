"""每日收盤體制紀錄新增當日生效的 HY OAS 層級（舊列為 NULL）。"""

version = 126
description = "regime_close_daily 新增 hy_oas_tier"

sql = """
BEGIN;
ALTER TABLE regime_close_daily ADD COLUMN hy_oas_tier TEXT;
COMMIT;
"""
