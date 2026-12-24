"""單元測試：v112 遷移（體制風控模式選擇欄位）。"""

from __future__ import annotations

import sqlite3

from database.core import get_migrations
from database.migrations import v112_add_regime_profile_mode_choice as mig


def test_v112_metadata_and_registered() -> None:
    assert mig.version == 112
    assert mig.description
    assert 112 in [m["version"] for m in get_migrations()]


def test_new_column_is_null_and_old_column_untouched() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY, "
            "regime_profile_mode TEXT DEFAULT 'LOCKED_CONSERVATIVE')"
        )
        conn.execute("INSERT INTO user_settings (user_id) VALUES (1)")
        conn.executescript(mig.sql)
        conn.execute("INSERT INTO user_settings (user_id) VALUES (2)")
        rows = conn.execute(
            "SELECT regime_profile_mode, regime_profile_mode_choice "
            "FROM user_settings ORDER BY user_id"
        ).fetchall()
        assert rows == [("LOCKED_CONSERVATIVE", None)] * 2
    finally:
        conn.close()
