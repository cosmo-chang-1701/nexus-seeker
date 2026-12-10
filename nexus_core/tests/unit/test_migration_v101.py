"""單元測試：v101 遷移（T+1 結構數值欄位、OpEx 重估清單、T+1 推送紀錄）。"""

from __future__ import annotations

import sqlite3

from database.core import get_migrations
from database.migrations import v097_add_wall_break_tables as mig_v097
from database.migrations import v100_add_push_engine_state as mig_v100
from database.migrations import v101_add_t1_metrics_and_opex_reeval as mig


def test_v101_metadata() -> None:
    assert mig.version == 101
    assert mig.description
    assert "t1_metrics_json" in mig.sql
    assert "push_engine_opex_reeval" in mig.sql
    assert "wall_break_t1_sent" in mig.sql


def test_migrations_from_v090_are_contiguous() -> None:
    versions = [m["version"] for m in get_migrations() if m["version"] >= 90]
    assert versions == list(range(90, max(versions) + 1))
    assert max(versions) == 105


def _primary_key(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,)
    ).fetchall()
    return [r[0] for r in rows]


def test_v101_ddl_executes_after_v097_v100() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig_v097.sql)
        conn.executescript(mig_v100.sql)
        conn.executescript(mig.sql)
        columns = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM pragma_table_info('wall_break_events')"
            )
        }
        assert "t1_metrics_json" in columns
        assert _primary_key(conn, "push_engine_opex_reeval") == [
            "mode",
            "symbol",
            "week_key",
        ]
        assert _primary_key(conn, "wall_break_t1_sent") == [
            "event_id",
            "user_id",
            "tier",
        ]
    finally:
        conn.close()
