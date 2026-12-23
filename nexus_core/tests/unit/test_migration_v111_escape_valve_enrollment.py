"""v111 escape_valve_enrollment 遷移與 DAO 單元測試。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from database import core
from database.escape_valve_state import (
    enroll_escape_valve_user,
    is_escape_valve_enrolled,
    list_escape_valve_user_ids,
    load_escape_valve_state,
    save_escape_valve_state,
)
from database.migrations import v111_escape_valve_enrollment as mig
from market_analysis.escape_valve import INITIAL_ESCAPE_VALVE_STATE

_USER = 11101

_STATE_SQL = (
    "INSERT INTO escape_valve_state ("
    "user_id, status, triggered_by_hy_oas_red, required_cooldown_days, "
    "cooldown_days, stage1_hold_days, mdd_red_silence_days_remaining, "
    "last_eval_date, near_limit_armed, red_light_armed"
    ") VALUES (?, ?, ?, ?, ?, 0, 0, NULL, ?, 1)"
)


@pytest.fixture(autouse=True)
def clean_tables(db_conn: Any) -> Any:
    db_conn.execute("DELETE FROM escape_valve_state")
    db_conn.execute("DELETE FROM escape_valve_enrollment")
    db_conn.commit()
    yield


def _migrate(path: str, max_version: int) -> None:
    subset = [m for m in core.MIGRATIONS if m["version"] <= max_version]
    with patch("config.DB_NAME", path), patch.object(core, "MIGRATIONS", subset):
        core.run_migrations()


def _query(path: str, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_v111_metadata_and_statement_order() -> None:
    assert mig.version == 111
    assert mig.description
    statements = [s.strip() for s in mig.sql.split(";") if s.strip()]
    assert [s.split()[0] for s in statements] == [
        "CREATE",
        "INSERT",
        "INSERT",
        "ALTER",
    ]


@pytest.mark.slow
def test_v111_upgrade_seeds_users_and_keeps_cooldown_row(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    _migrate(path, 110)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO portfolio (user_id, symbol, opt_type, strike, expiry, "
            "entry_price, quantity) VALUES (1, 'SPY', 'put', 1, '2027-01-15', 1, -1)"
        )
        conn.execute("INSERT INTO watchlist (user_id, symbol) VALUES (2, 'QQQ')")
        conn.execute("INSERT INTO watchlist (user_id, symbol) VALUES ('abc', 'QQQ')")
        conn.execute("INSERT INTO user_settings (user_id) VALUES (3)")
        conn.execute(
            "INSERT INTO assets (user_id, symbol, context_type) "
            "VALUES (4, 'SPY', 'WATCH')"
        )
        # 已有冷卻中的列：5 同時在來源表、6 只在狀態表
        conn.execute("INSERT INTO watchlist (user_id, symbol) VALUES (5, 'SPY')")
        for user_id in (5, 6):
            conn.execute(_STATE_SQL, (user_id, "ACTIVE_COOLDOWN", 1, 5, 2, 0))
        conn.commit()
    finally:
        conn.close()

    _migrate(path, 111)

    assert _query(path, "SELECT MAX(version) FROM schema_versions") == [(111,)]
    ids = [(1,), (2,), (3,), (4,), (5,), (6,)]
    assert _query(path, "SELECT user_id FROM escape_valve_state ORDER BY 1") == ids
    assert _query(path, "SELECT user_id FROM escape_valve_enrollment ORDER BY 1") == ids
    columns = (
        "status, triggered_by_hy_oas_red, required_cooldown_days, cooldown_days, "
        "stage1_hold_days, mdd_red_silence_days_remaining, last_eval_date, "
        "near_limit_armed, red_light_armed, retrigger_ref_mdd"
    )
    rows = _query(path, "SELECT " + columns + " FROM escape_valve_state ORDER BY 1")
    seeded = ("INACTIVE", 0, 3, 0, 0, 0, None, 1, 1, None)
    kept = ("ACTIVE_COOLDOWN", 1, 5, 2, 0, 0, None, 0, 1, None)
    assert rows == [kept] * 2 + [seeded] * 4


@pytest.mark.slow
def test_v111_fresh_database(tmp_path: Path) -> None:
    path = str(tmp_path / "fresh.db")
    _migrate(path, 111)
    assert _query(path, "SELECT MAX(version) FROM schema_versions") == [(111,)]
    assert _query(path, "SELECT COUNT(*) FROM escape_valve_enrollment") == [(0,)]
    assert _query(path, "SELECT retrigger_ref_mdd FROM escape_valve_state") == []


@pytest.mark.asyncio
async def test_enrollment_dao(db_conn: Any) -> None:
    assert not is_escape_valve_enrolled(_USER)
    assert list_escape_valve_user_ids() == []
    await enroll_escape_valve_user(_USER)
    await enroll_escape_valve_user(_USER)
    assert is_escape_valve_enrolled(_USER)
    assert list_escape_valve_user_ids() == [_USER]
    assert load_escape_valve_state(_USER) is None


def test_enrollment_reads_raise_on_db_error() -> None:
    with patch(
        "database.escape_valve_state.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            is_escape_valve_enrolled(_USER)
        with pytest.raises(sqlite3.OperationalError):
            list_escape_valve_user_ids()


@pytest.mark.asyncio
async def test_retrigger_ref_roundtrip(db_conn: Any) -> None:
    state = replace(
        INITIAL_ESCAPE_VALVE_STATE, near_limit_armed=False, retrigger_ref_mdd=-0.095
    )
    await save_escape_valve_state(_USER, state)
    assert load_escape_valve_state(_USER) == state


@pytest.mark.parametrize(
    "ref,near_armed",
    [(float("nan"), False), (float("-inf"), False), (0.01, False), (-0.05, True)],
)
@pytest.mark.asyncio
async def test_retrigger_ref_rejected_on_write(
    db_conn: Any, ref: float, near_armed: bool
) -> None:
    state = replace(
        INITIAL_ESCAPE_VALVE_STATE,
        near_limit_armed=near_armed,
        retrigger_ref_mdd=ref,
    )
    with pytest.raises(ValueError):
        await save_escape_valve_state(_USER, state)
    assert load_escape_valve_state(_USER) is None


@pytest.mark.parametrize(
    "ref,near_armed",
    [("x", 0), (float("-inf"), 0), (0.01, 0), (-0.05, 1)],
)
def test_retrigger_ref_rejected_on_read(
    db_conn: Any, ref: object, near_armed: int
) -> None:
    db_conn.execute(_STATE_SQL, (_USER, "INACTIVE", 0, 3, 0, near_armed))
    db_conn.execute(
        "UPDATE escape_valve_state SET retrigger_ref_mdd = ? WHERE user_id = ?",
        (ref, _USER),
    )
    db_conn.commit()
    with pytest.raises(ValueError):
        load_escape_valve_state(_USER)


@pytest.mark.parametrize("hy_red,required,valid", [(1, 3, False), (0, 5, True)])
def test_hy_red_and_required_days_consistency(
    db_conn: Any, hy_red: int, required: int, valid: bool
) -> None:
    db_conn.execute(_STATE_SQL, (_USER, "ACTIVE_COOLDOWN", hy_red, required, 0, 1))
    db_conn.commit()
    if valid:
        state = load_escape_valve_state(_USER)
        assert state is not None and state.required_cooldown_days == required
    else:
        with pytest.raises(ValueError):
            load_escape_valve_state(_USER)
