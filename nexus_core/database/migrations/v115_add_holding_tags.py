"""持倉「長期持有」標記與引擎持倉／進場卡的部位層級欄位。"""

import sqlite3

version = 115
description = "新增 assets.buy_and_hold 與引擎持倉、進場卡的 position_tier 欄位"

# 全部邏輯放在 migrate_data：runner 遇 duplicate column 會視為成功並略過其後語句，
# 因此每個 ALTER 都必須先檢查欄位是否存在。
sql = ""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    return {str(row[0]) for row in rows}


def migrate_data(conn: sqlite3.Connection) -> None:
    """補齊缺少的欄位並回填既有部位層級（可重複執行；由 runner commit）。"""
    if "buy_and_hold" not in _columns(conn, "assets"):
        conn.execute(
            "ALTER TABLE assets ADD COLUMN buy_and_hold INTEGER NOT NULL DEFAULT 0"
        )
    if "position_tier" not in _columns(conn, "push_engine_positions"):
        conn.execute("ALTER TABLE push_engine_positions ADD COLUMN position_tier TEXT")
    if "position_tier" not in _columns(conn, "push_engine_entry_cards"):
        conn.execute(
            "ALTER TABLE push_engine_entry_cards ADD COLUMN position_tier TEXT"
        )

    # 回填值為凍結字面值，不引用程式碼中的常數
    conn.execute(
        "UPDATE push_engine_positions SET position_tier = "
        "CASE WHEN channel = 'STAGE0' THEN 'STAGE0_A' ELSE 'TIER1_ATTACK' END "
        "WHERE position_tier IS NULL"
    )
    conn.execute(
        "UPDATE push_engine_entry_cards SET position_tier = "
        "CASE WHEN channel = 'STAGE0' THEN 'STAGE0_A' ELSE 'TIER1_ATTACK' END "
        "WHERE position_tier IS NULL"
    )
