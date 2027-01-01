"""DDP 逐使用者送達紀錄（`ddp_sent`，遷移 v124）。

讀取失敗直接拋出，由呼叫端視為未知而不發送；寫入一律經單一寫入者。
"""

from database.connection import execute_write_rowcount_async, get_read_connection


def get_sent_tiers(user_id: int, symbol: str, fiscal_period: str) -> set[str]:
    """使用者在該標的該財季已收到（已入列）的等級。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            "SELECT tier FROM ddp_sent "
            "WHERE user_id = ? AND symbol = ? AND fiscal_period = ?",
            (user_id, symbol, fiscal_period),
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


async def mark_sent(user_id: int, symbol: str, fiscal_period: str, tier: str) -> None:
    """記錄已入列的卡片；重複寫入忽略。"""
    await execute_write_rowcount_async(
        "INSERT OR IGNORE INTO ddp_sent (user_id, symbol, fiscal_period, tier) "
        "VALUES (?, ?, ?, ?)",
        (user_id, symbol, fiscal_period, tier),
    )
