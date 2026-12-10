"""單元測試：v105 遷移（體制風控模式欄位與參數組選擇器狀態表）。"""

from __future__ import annotations

import sqlite3

import pytest

from database.core import get_migrations
from database.migrations import v105_add_regime_profile as mig


def _migrated() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO user_settings (user_id) VALUES (1)")
    conn.executescript(mig.sql)
    return conn


def test_v105_metadata_and_registered() -> None:
    assert mig.version == 105
    assert mig.description
    assert 105 in [m["version"] for m in get_migrations()]


def test_existing_and_new_rows_default_to_locked() -> None:
    conn = _migrated()
    try:
        conn.execute("INSERT INTO user_settings (user_id) VALUES (2)")
        rows = conn.execute(
            "SELECT regime_profile_mode FROM user_settings ORDER BY user_id"
        ).fetchall()
        assert rows == [("LOCKED_CONSERVATIVE",), ("LOCKED_CONSERVATIVE",)]
    finally:
        conn.close()


def test_duplicate_column_still_creates_state_table() -> None:
    # runner 遇 duplicate column 會標記 v105 已套用，故建表必須排在 ALTER 之前
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE user_settings "
            "(user_id INTEGER PRIMARY KEY, regime_profile_mode TEXT)"
        )
        with pytest.raises(sqlite3.OperationalError, match="duplicate column"):
            conn.executescript(mig.sql)
        assert conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'regime_profile_state'"
        ).fetchone() == ("regime_profile_state",)
    finally:
        conn.close()


def test_state_table_defaults() -> None:
    conn = _migrated()
    try:
        conn.execute(
            "INSERT INTO regime_profile_state "
            "(user_id, entry_profile, guard_profile, reason_code) "
            "VALUES (1, 'CONSERVATIVE', 'AGGRESSIVE', 'GUARD_HOLD')"
        )
        row = conn.execute(
            "SELECT upgrade_streak, last_observed_trade_date, last_regime, "
            "updated_at IS NOT NULL FROM regime_profile_state"
        ).fetchone()
        assert row == (0, None, None, 1)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "entry,guard,streak,reason",
    [
        ("BOGUS", "CONSERVATIVE", 0, ""),
        ("CONSERVATIVE", "BOGUS", 0, ""),
        ("CONSERVATIVE", "CONSERVATIVE", -1, ""),
        (None, "CONSERVATIVE", 0, ""),
        ("CONSERVATIVE", "CONSERVATIVE", 0, None),
    ],
)
def test_state_table_constraints(
    entry: str | None, guard: str, streak: int, reason: str | None
) -> None:
    conn = _migrated()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO regime_profile_state (user_id, entry_profile, "
                "guard_profile, upgrade_streak, reason_code) VALUES (1, ?, ?, ?, ?)",
                (entry, guard, streak, reason),
            )
    finally:
        conn.close()
