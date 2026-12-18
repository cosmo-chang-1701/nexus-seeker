"""單元測試：v107 遷移（P1 進場卡帳本與持倉進場欄位）。"""

from __future__ import annotations

import sqlite3

import pytest

from database.core import get_migrations
from database.migrations import v100_add_push_engine_state as mig_v100
from database.migrations import v107_push_engine_position_sync as mig

_NEW_COLUMNS = (
    "ch4_path",
    "stop_price",
    "call_wall_at_entry",
    "put_wall_at_entry",
    "entry_low",
    "source",
    "entry_card_id",
    "breakeven_notified_date",
)


def _migrated() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(mig_v100.sql)
    conn.executescript(mig.sql)
    mig.migrate_data(conn)
    return conn


def _columns(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("PRAGMA table_info(push_engine_positions)").fetchall()
    return [str(r[1]) for r in rows]


def _insert(conn: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "channel": "CH4",
        "stage": 0,
        "ch4_path": "A",
        "source": "ENGINE_P1",
    }
    values.update(overrides)
    conn.execute(
        "INSERT INTO push_engine_entry_cards (user_id, mode, symbol, channel, "
        "stage, ch4_path, source, sent_trade_date) "
        "VALUES (1, 'DRY_RUN', 'NVDA', ?, ?, ?, ?, '2026-12-01')",
        (values["channel"], values["stage"], values["ch4_path"], values["source"]),
    )


def test_v107_metadata_and_registered() -> None:
    assert mig.version == 107
    assert mig.description
    assert 107 in [m["version"] for m in get_migrations()]
    assert "ALTER TABLE" not in mig.sql.upper()


def test_table_index_and_columns_exist() -> None:
    conn = _migrated()
    try:
        names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()
        }
        assert "push_engine_entry_cards" in names
        assert "idx_push_engine_entry_cards_open" in names
        assert set(_NEW_COLUMNS) <= set(_columns(conn))
    finally:
        conn.close()


def test_migrate_data_is_idempotent() -> None:
    conn = _migrated()
    try:
        before = _columns(conn)
        mig.migrate_data(conn)
        assert _columns(conn) == before
    finally:
        conn.close()


@pytest.mark.parametrize(
    "column,value",
    [("channel", "ETF"), ("ch4_path", "D"), ("source", "X"), ("stage", 4)],
)
def test_check_constraints(column: str, value: object) -> None:
    conn = _migrated()
    try:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            _insert(conn, **{column: value})
    finally:
        conn.close()


def test_unique_key_rejects_duplicate() -> None:
    conn = _migrated()
    try:
        _insert(conn)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert(conn)
    finally:
        conn.close()


def test_partially_precreated_columns_complete_migration() -> None:
    # 模擬先前中斷的執行：只有前三個進場欄位已存在
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig_v100.sql)
        conn.execute("ALTER TABLE push_engine_positions ADD COLUMN ch4_path TEXT")
        conn.execute("ALTER TABLE push_engine_positions ADD COLUMN stop_price REAL")
        conn.execute(
            "ALTER TABLE push_engine_positions ADD COLUMN call_wall_at_entry REAL"
        )
        before = _columns(conn)
        assert "entry_low" not in before
        conn.executescript(mig.sql)
        mig.migrate_data(conn)
        after = _columns(conn)
        # migrate_data 補上其餘欄位，且不重複新增既有欄位
        assert set(before) < set(after)
        assert set(_NEW_COLUMNS) <= set(after)
        assert len(after) == len(set(after))
        full = _migrated()
        try:
            assert sorted(after) == sorted(_columns(full))
        finally:
            full.close()
        assert conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'push_engine_entry_cards'"
        ).fetchone() == ("push_engine_entry_cards",)
    finally:
        conn.close()
