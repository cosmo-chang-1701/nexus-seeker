"""單元測試：v124 遷移（ddp_sent 建表與回填）。"""

from __future__ import annotations

import sqlite3

import pytest

from database.migrations import v124_add_ddp_sent as mig

_SELECT = "SELECT user_id, symbol, fiscal_period, tier FROM ddp_sent ORDER BY 1, 2, 4"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE ddp_signals (symbol TEXT, fiscal_period TEXT, tier TEXT);"
        "CREATE TABLE assets (user_id INTEGER, symbol TEXT, context_type TEXT);"
        "INSERT INTO ddp_signals VALUES ('AAA','2026-07-26','WATCHLIST'),"
        "('AAA','2026-07-26','ACTIONABLE'),('AAA',NULL,'WATCHLIST');"
        "INSERT INTO assets VALUES (1,'AAA','WATCH'),(2,'AAA','TRADE'),"
        "(3,'BBB','WATCH');"
    )
    return conn


def test_v124_backfills_watchers_and_is_idempotent() -> None:
    conn = _conn()
    expected = [
        (1, "AAA", "2026-07-26", "ACTIONABLE"),
        (1, "AAA", "2026-07-26", "WATCHLIST"),
    ]
    for _ in range(2):
        conn.executescript(mig.sql)
        assert conn.execute(_SELECT).fetchall() == expected
    conn.close()


def test_v124_failed_backfill_leaves_no_table() -> None:
    conn = sqlite3.connect(":memory:")
    with pytest.raises(sqlite3.OperationalError):
        conn.executescript(mig.sql)
    conn.rollback()
    assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
    conn.close()
