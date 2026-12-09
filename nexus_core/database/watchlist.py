from typing import Any
import sqlite3
import json

from database.connection import (
    execute_write,
    execute_write_rowcount,
    get_read_connection,
)


# ==========================================
# 觀察清單 (Watchlist) CRUD (綁定 user_id)
# ==========================================
def add_watchlist_symbol(user_id: Any, symbol: Any):  # type: ignore
    """將標的加入觀察清單"""
    try:
        execute_write(
            "INSERT INTO assets (user_id, symbol, context_type, metadata) VALUES (?, ?, 'WATCH', ?)",
            (user_id, symbol.upper(), json.dumps({})),
        )
        return True
    except sqlite3.IntegrityError:
        return False  # 該使用者已加入過該標的


def get_user_watchlist(user_id: Any):  # type: ignore
    """取得特定使用者的觀察清單"""
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT symbol, metadata FROM assets WHERE user_id = ? AND context_type = 'WATCH'",
            (user_id,),
        )
        rows = []
        for sym, meta_json in cursor.fetchall():
            rows.append((sym, True))
        return rows
    finally:
        conn.close()


def get_user_watchlist_by_symbol(user_id: Any, symbol: Any):  # type: ignore
    """取得特定使用者的單一觀察標的"""
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT symbol, metadata FROM assets WHERE user_id = ? AND symbol = ? AND context_type = 'WATCH'",
            (user_id, symbol.upper()),
        )
        rows = []
        for sym, meta_json in cursor.fetchall():
            rows.append((sym, True))
        return rows
    finally:
        conn.close()


def get_all_watchlist() -> Any:
    """取得全站所有觀察清單 (供背景排程使用)"""
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT user_id, symbol, metadata FROM assets WHERE context_type = 'WATCH'"
        )
        rows = []
        for uid, sym, meta_json in cursor.fetchall():
            rows.append((uid, sym, True))
        return rows  # 格式: [(user_id, symbol, True), ...]
    finally:
        conn.close()


def delete_watchlist_symbol(user_id: Any, symbol: Any):  # type: ignore
    """將標的從觀察清單移除"""
    return (
        execute_write_rowcount(
            "DELETE FROM assets WHERE user_id = ? AND symbol = ? AND context_type = 'WATCH'",
            (user_id, symbol.upper()),
        )
        > 0
    )


def set_user_watchlist(user_id: Any, symbols: list[str]) -> tuple[int, list[str]]:
    """以原子操作覆蓋特定使用者的觀察清單 (WATCH)"""
    from services.asset_manager import AssetManager

    manager = AssetManager()
    return manager.set_watchlist(int(user_id), symbols)
