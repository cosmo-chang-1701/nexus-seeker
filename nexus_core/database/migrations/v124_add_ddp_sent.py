"""DDP 送達紀錄改為逐使用者：新增 ddp_sent 並以既有 ddp_signals 回填。"""

version = 124
description = "新增 ddp_sent（DDP 每位使用者每財季每等級只送一次），既有訊號視為已送達"

# 建表與回填須同進同退：只建表而未回填，部署後會重送所有舊訊號。
# 回填對象是遷移當下自選清單含該標的的使用者（DDP 收件人只來自自選清單）。
sql = """
BEGIN;
CREATE TABLE IF NOT EXISTS ddp_sent (
    user_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    fiscal_period TEXT NOT NULL,
    tier TEXT NOT NULL,
    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, symbol, fiscal_period, tier)
);
INSERT OR IGNORE INTO ddp_sent (user_id, symbol, fiscal_period, tier)
SELECT a.user_id, s.symbol, s.fiscal_period, s.tier
FROM ddp_signals AS s
JOIN assets AS a ON a.symbol = s.symbol AND a.context_type = 'WATCH'
WHERE s.fiscal_period IS NOT NULL;
COMMIT;
"""
