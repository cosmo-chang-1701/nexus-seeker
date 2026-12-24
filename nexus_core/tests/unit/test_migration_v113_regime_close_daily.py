"""v113 regime_close_daily 遷移測試。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from database import core
from database.migrations import v113_add_regime_close_daily as mig

_V111 = 111


def _run_up_to(path: str, max_version: int) -> tuple[int, int]:
    subset = [m for m in core.MIGRATIONS if m["version"] <= max_version]
    with patch("config.DB_NAME", path), patch.object(core, "MIGRATIONS", subset):
        core.run_migrations()
    conn = sqlite3.connect(path)
    try:
        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'regime_close_daily'"
        ).fetchone()[0]
        top = conn.execute("SELECT MAX(version) FROM schema_versions").fetchone()[0]
    finally:
        conn.close()
    return int(top), int(tables)


def test_v113_metadata_and_registered() -> None:
    assert mig.version == 113
    assert mig.description
    assert 113 in [m["version"] for m in core.get_migrations()]


@pytest.mark.slow
def test_v113_upgrade_from_v111_keeps_existing_rows(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    assert _run_up_to(path, _V111) == (_V111, 0)
    conn = sqlite3.connect(path)
    try:
        conn.execute("INSERT INTO escape_valve_enrollment (user_id) VALUES (1)")
        conn.commit()
        before = conn.execute("SELECT * FROM escape_valve_enrollment").fetchall()
    finally:
        conn.close()

    assert _run_up_to(path, 113) == (113, 1)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT * FROM escape_valve_enrollment").fetchall() == (
            before
        )
        # 不回填
        assert conn.execute("SELECT * FROM regime_close_daily").fetchall() == []
    finally:
        conn.close()


@pytest.mark.slow
def test_v113_fresh_database(tmp_path: Path) -> None:
    assert _run_up_to(str(tmp_path / "fresh.db"), 113) == (113, 1)


def test_v113_sql_is_rerunnable_and_constrained() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        conn.execute(
            "INSERT INTO regime_close_daily (trade_date, regime) "
            "VALUES ('2026-12-01', 'A')"
        )
        conn.executescript(mig.sql)
        rows = conn.execute(
            "SELECT trade_date, regime, spx_buffer_pct, vix, vts_ratio "
            "FROM regime_close_daily"
        ).fetchall()
        assert rows == [("2026-12-01", "A", None, None, None)]
        for bad in (("2026-12-02", "D"), ("2026-12-02", None), (None, "A")):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO regime_close_daily (trade_date, regime) VALUES (?, ?)",
                    bad,
                )
    finally:
        conn.close()
