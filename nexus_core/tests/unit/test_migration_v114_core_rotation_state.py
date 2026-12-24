"""v114 核心輪動狀態遷移測試。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from database import core
from database.migrations import v114_add_core_rotation_state as mig
from database.user_settings import get_tactical_buffer_strict

_TABLES = ("core_rotation_daily", "regime_intraday_c")


def _run_up_to(path: str, max_version: int) -> int:
    subset = [m for m in core.MIGRATIONS if m["version"] <= max_version]
    with patch("config.DB_NAME", path), patch.object(core, "MIGRATIONS", subset):
        core.run_migrations()
    conn = sqlite3.connect(path)
    try:
        return int(
            conn.execute("SELECT MAX(version) FROM schema_versions").fetchone()[0]
        )
    finally:
        conn.close()


def _tables(path: str) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN (?, ?) ORDER BY name",
            _TABLES,
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


def test_v114_metadata_and_alter_is_last() -> None:
    assert mig.version == 114
    assert mig.description
    statements = [s.strip() for s in mig.sql.split(";") if s.strip()]
    assert statements[-1].startswith("ALTER TABLE user_settings")
    assert "INSERT" not in mig.sql.upper()


def test_v114_create_statements_are_rerunnable() -> None:
    creates = mig.sql.split("ALTER TABLE")[0]
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(creates)
        conn.executescript(creates)
    finally:
        conn.close()


@pytest.mark.slow
def test_v114_upgrade_keeps_rows_and_reads_off(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    assert _run_up_to(path, 113) == 113
    assert _tables(path) == []

    conn = sqlite3.connect(path)
    try:
        for user_id in (1, 2):
            conn.execute(
                "INSERT INTO user_settings (user_id, capital, risk_limit) "
                "VALUES (?, ?, ?)",
                (user_id, 1000.0, 15.0),
            )
        conn.commit()
    finally:
        conn.close()

    assert _run_up_to(path, 114) == 114
    assert _tables(path) == list(_TABLES)

    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(
            "SELECT user_id, capital, risk_limit, tactical_buffer "
            "FROM user_settings ORDER BY user_id"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [(1, 1000.0, 15.0, None), (2, 1000.0, 15.0, None)]
    with patch("config.DB_NAME", path):
        assert get_tactical_buffer_strict(1) is False


@pytest.mark.slow
def test_v114_fresh_database(tmp_path: Path) -> None:
    path = str(tmp_path / "fresh.db")
    assert _run_up_to(path, 114) == 114
    assert _tables(path) == list(_TABLES)
