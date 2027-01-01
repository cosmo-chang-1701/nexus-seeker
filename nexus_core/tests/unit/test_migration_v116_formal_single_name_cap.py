"""單元測試：v116 遷移（user_settings.formal_single_name_cap）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import config
import database.core as core
from database.migrations import v116_add_formal_single_name_cap as mig


def test_v116_metadata_and_registered() -> None:
    assert mig.version == 116
    assert mig.description
    assert mig.sql.strip() == (
        "ALTER TABLE user_settings ADD COLUMN formal_single_name_cap INTEGER;"
    )
    assert 116 in [m["version"] for m in core.get_migrations()]


def test_upgrade_from_v115_keeps_rows_as_off(tmp_path: Path) -> None:
    db_path = str(tmp_path / "upgrade.db")
    before = [m for m in core.get_migrations() if m["version"] <= 115]
    with patch.object(config, "DB_NAME", db_path):
        with patch.object(core, "MIGRATIONS", before):
            core.run_migrations()
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO user_settings (user_id) VALUES (1)")
            conn.commit()
            core.run_migrations()

            assert conn.execute(
                "SELECT MAX(version) FROM schema_versions"
            ).fetchone() == (126,)
            assert conn.execute(
                "SELECT user_id, formal_single_name_cap FROM user_settings"
            ).fetchall() == [(1, None)]
        finally:
            conn.close()
