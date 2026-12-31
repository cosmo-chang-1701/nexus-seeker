"""DDP 去重加入分級：ddp_signals.tier 與 (symbol, fiscal_period, tier) 唯一索引。"""

import sqlite3

version = 121
description = "ddp_signals 新增 tier，去重改為 (symbol, fiscal_period, tier)（DDP 每財季每等級只推一次）"

# 全部邏輯放在 migrate_data：runner 遇 duplicate column 會視為成功並略過其後語句，
# 因此 ALTER 必須先檢查欄位是否存在。
# - tier 預設 'WATCHLIST'（凍結字面值）：舊資料列與藍綠部署重疊期的舊容器
#   （寫入時不帶 tier）仍受唯一索引限制。
# - 「已有同級或更高級則不寫入」由 DDPInspector.record_signal 的 SQL 判定，
#   唯一索引只擋同一等級的重複列。
sql = ""


def migrate_data(conn: sqlite3.Connection) -> None:
    """補齊 tier 欄位並改建唯一索引（可重複執行；由 runner commit）。"""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(ddp_signals)")}
    if "tier" not in columns:
        conn.execute(
            "ALTER TABLE ddp_signals ADD COLUMN tier TEXT NOT NULL DEFAULT 'WATCHLIST'"
        )
    conn.execute("DROP INDEX IF EXISTS idx_ddp_symbol_fiscal_period")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ddp_symbol_fiscal_period_tier "
        "ON ddp_signals(symbol, fiscal_period, tier)"
    )
