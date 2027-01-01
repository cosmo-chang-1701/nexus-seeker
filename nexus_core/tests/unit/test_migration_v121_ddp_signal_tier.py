"""單元測試：v121 遷移（ddp_signals 新增 tier，去重改含等級）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import config
from database import core
from database.migrations import v025_add_ddp_signals as mig_v025
from database.migrations import v096_ddp_signal_fiscal_period as mig_v096
from database.migrations import v121_ddp_signal_tier as mig

_OLD_INDEX = "idx_ddp_symbol_fiscal_period"
_NEW_INDEX = "idx_ddp_symbol_fiscal_period_tier"
_INSERT = "INSERT INTO ddp_signals (symbol, fiscal_period) VALUES (?, ?)"
_INSERT_TIER = "INSERT INTO ddp_signals (symbol, fiscal_period, tier) VALUES (?, ?, ?)"
_SELECT = "SELECT symbol, fiscal_period, tier FROM ddp_signals ORDER BY symbol"


def _v120_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(mig_v025.sql)
    conn.executescript(mig_v096.sql)
    conn.execute(_INSERT, ("NVDA", "2026-07-26"))
    conn.execute(_INSERT, ("OLD", None))
    conn.commit()
    return conn


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {str(r[1]) for r in conn.execute("PRAGMA index_list(ddp_signals)")}


def _assert_migrated(conn: sqlite3.Connection) -> None:
    assert conn.execute(_SELECT).fetchall() == [
        ("NVDA", "2026-07-26", "WATCHLIST"),
        ("OLD", None, "WATCHLIST"),
    ]
    assert _OLD_INDEX not in _indexes(conn)
    assert _NEW_INDEX in _indexes(conn)


def test_v121_migration_metadata() -> None:
    assert mig.version == 121
    assert "tier" in mig.description
    assert mig.sql == ""
    versions = [m["version"] for m in core.get_migrations()]
    assert versions.count(121) == 1


def test_v121_keeps_old_rows_reruns_and_dedups_per_tier() -> None:
    conn = _v120_conn()
    try:
        mig.migrate_data(conn)
        conn.commit()
        _assert_migrated(conn)
        mig.migrate_data(conn)
        conn.commit()
        _assert_migrated(conn)

        # 舊容器（寫入時不帶 tier）仍被去重
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_INSERT, ("NVDA", "2026-07-26"))
        # 不同等級可並存
        conn.execute(_INSERT_TIER, ("NVDA", "2026-07-26", "ACTIONABLE"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_INSERT_TIER, ("NVDA", "2026-07-26", "ACTIONABLE"))
    finally:
        conn.close()


def test_v121_column_present_with_old_index() -> None:
    """欄位已加但舊索引仍在（中斷於 ALTER 之後）：重跑須完成換索引。"""
    conn = _v120_conn()
    try:
        conn.execute(
            "ALTER TABLE ddp_signals ADD COLUMN tier TEXT NOT NULL DEFAULT 'WATCHLIST'"
        )
        assert _OLD_INDEX in _indexes(conn)
        mig.migrate_data(conn)
        conn.commit()
        _assert_migrated(conn)
    finally:
        conn.close()


def test_upgrade_from_v120_through_runner(tmp_path: Path) -> None:
    db_path = str(tmp_path / "upgrade.db")
    before = [m for m in core.get_migrations() if m["version"] <= 120]
    with patch.object(config, "DB_NAME", db_path):
        with patch.object(core, "MIGRATIONS", before):
            core.run_migrations()
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(_INSERT, ("NVDA", "2026-07-26"))
            conn.execute(_INSERT, ("OLD", None))
            conn.commit()
            core.run_migrations()

            assert conn.execute(
                "SELECT MAX(version) FROM schema_versions"
            ).fetchone() == (123,)
            _assert_migrated(conn)
        finally:
            conn.close()
