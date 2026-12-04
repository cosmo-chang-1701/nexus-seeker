"""單元測試：v102 遷移（30D 滾動回撤守門狀態表）。"""

from __future__ import annotations

import sqlite3

import pytest

from database.migrations import v082_add_portfolio_nav_daily as mig_v082
from database.migrations import v097_add_wall_break_tables as mig_v097
from database.migrations import v100_add_push_engine_state as mig_v100
from database.migrations import v101_add_t1_metrics_and_opex_reeval as mig_v101
from database.migrations import v102_add_mdd_guard_state as mig


def test_v102_metadata() -> None:
    assert mig.version == 102
    assert mig.description
    assert "mdd_guard_state" in mig.sql


def test_v102_ddl_primary_key_and_check() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        for m in (mig_v082, mig_v097, mig_v100, mig_v101, mig):
            conn.executescript(m.sql)
        pk = conn.execute(
            "SELECT name FROM pragma_table_info('mdd_guard_state') WHERE pk > 0"
        ).fetchall()
        assert pk == [("user_id",)]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO mdd_guard_state (user_id, state) VALUES (1, 'FOO')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO mdd_guard_state (user_id, state, pending_push) "
                "VALUES (1, 'NORMAL', 'FOO')"
            )
    finally:
        conn.close()
