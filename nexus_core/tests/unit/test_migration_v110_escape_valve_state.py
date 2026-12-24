"""v110 escape_valve_state 遷移與 DAO 單元測試。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from database import core
from database.escape_valve_state import (
    load_escape_valve_state,
    load_escape_valve_state_or_fail_closed,
    save_escape_valve_state,
)
from database.migrations import v110_add_escape_valve_state as mig
from market_analysis.escape_valve import (
    FAIL_CLOSED_ESCAPE_VALVE_STATE,
    INITIAL_ESCAPE_VALVE_STATE,
)

_USER = 11001

_VALID: dict[str, object] = {
    "user_id": 1,
    "status": "INACTIVE",
    "triggered_by_hy_oas_red": 0,
    "required_cooldown_days": 3,
    "cooldown_days": 0,
    "stage1_hold_days": 0,
    "mdd_red_silence_days_remaining": 0,
    "last_eval_date": None,
    "near_limit_armed": 1,
    "red_light_armed": 1,
}


@pytest.fixture(autouse=True)
def clean_table(db_conn: Any) -> Any:
    db_conn.execute("DELETE FROM escape_valve_state")
    db_conn.commit()
    yield


def _insert(conn: sqlite3.Connection, **overrides: object) -> None:
    values = {**_VALID, **overrides}
    conn.execute(
        "INSERT INTO escape_valve_state ("
        "user_id, status, triggered_by_hy_oas_red, required_cooldown_days, "
        "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
        "last_eval_date, near_limit_armed, red_light_armed"
        ") VALUES ("
        ":user_id, :status, :triggered_by_hy_oas_red, :required_cooldown_days, "
        ":cooldown_days, :stage1_hold_days, :mdd_red_silence_days_remaining, "
        ":last_eval_date, :near_limit_armed, :red_light_armed)",
        values,
    )


def test_v110_metadata_and_contiguous() -> None:
    assert mig.version == 110
    assert mig.description
    versions = [m["version"] for m in core.get_migrations() if m["version"] >= 100]
    assert versions == list(range(100, 112))
    assert "INSERT" not in mig.sql.upper()


@pytest.mark.parametrize(
    "column,value",
    [
        ("status", "OFF"),
        ("triggered_by_hy_oas_red", 2),
        ("required_cooldown_days", 4),
        ("cooldown_days", -1),
        ("cooldown_days", "x"),
        ("stage1_hold_days", -1),
        ("mdd_red_silence_days_remaining", 4),
        ("last_eval_date", "bad"),
        ("near_limit_armed", 2),
        ("red_light_armed", None),
    ],
)
def test_v110_check_constraints(column: str, value: object) -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        _insert(conn)
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, user_id=2, **{column: value})
    finally:
        conn.close()


def _run_up_to(path: str, max_version: int) -> list[int]:
    subset = [m for m in core.MIGRATIONS if m["version"] <= max_version]
    with patch("config.DB_NAME", path), patch.object(core, "MIGRATIONS", subset):
        core.run_migrations()
    conn = sqlite3.connect(path)
    try:
        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'escape_valve_state'"
        ).fetchone()[0]
        top = conn.execute("SELECT MAX(version) FROM schema_versions").fetchone()[0]
    finally:
        conn.close()
    return [int(top), int(tables)]


@pytest.mark.slow
def test_v110_upgrade_from_v109(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    assert _run_up_to(path, 109) == [109, 0]
    assert _run_up_to(path, 110) == [110, 1]


@pytest.mark.slow
def test_v110_fresh_database(tmp_path: Path) -> None:
    assert _run_up_to(str(tmp_path / "fresh.db"), 110) == [110, 1]


@pytest.mark.asyncio
async def test_dao_roundtrip(db_conn: Any) -> None:
    assert load_escape_valve_state(_USER) is None
    state = replace(
        INITIAL_ESCAPE_VALVE_STATE,
        status="ACTIVE_COOLDOWN",
        triggered_by_hy_oas_red=True,
        required_cooldown_days=5,
        cooldown_days=5,
        stage1_hold_days=1,
        mdd_red_silence_days_remaining=2,
        last_eval_date=date(2026, 12, 1),
        near_limit_armed=False,
    )
    await save_escape_valve_state(_USER, state)
    assert load_escape_valve_state(_USER) == state
    assert load_escape_valve_state_or_fail_closed(_USER) == (state, True)


@pytest.mark.parametrize("status", ["INACTIVE", "RECOVERY_STAGE_1"])
def test_contradictory_silence_row_fails_closed(db_conn: Any, status: str) -> None:
    _insert(db_conn, user_id=_USER, status=status, mdd_red_silence_days_remaining=1)
    db_conn.commit()
    with pytest.raises(ValueError):
        load_escape_valve_state(_USER)
    assert load_escape_valve_state_or_fail_closed(_USER) == (
        FAIL_CLOSED_ESCAPE_VALVE_STATE,
        False,
    )


def test_fail_closed_on_missing_row_without_write_back(db_conn: Any) -> None:
    assert load_escape_valve_state_or_fail_closed(_USER) == (
        FAIL_CLOSED_ESCAPE_VALVE_STATE,
        False,
    )
    count = db_conn.execute("SELECT COUNT(*) FROM escape_valve_state").fetchone()[0]
    assert count == 0


def test_fail_closed_on_db_error() -> None:
    with patch(
        "database.escape_valve_state.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            load_escape_valve_state(_USER)
        assert load_escape_valve_state_or_fail_closed(_USER) == (
            FAIL_CLOSED_ESCAPE_VALVE_STATE,
            False,
        )
