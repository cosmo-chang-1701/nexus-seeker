"""core_rotation_daily 與 regime_intraday_c 的 DAO 測試。"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any
from unittest.mock import patch

import pytest

from database.core_rotation_state import (
    CoreRotationRecord,
    claim_core_rotation,
    load_latest_core_rotation,
    load_regime_intraday_c,
    mark_core_rotation_sent,
    release_core_rotation,
    save_regime_intraday_c,
)

_USER = 114001
_OTHER = 114002
_DAY = date(2026, 12, 1)
_NEXT = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def clean_tables(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM core_rotation_daily")
    db_conn.execute("DELETE FROM regime_intraday_c")
    db_conn.commit()


async def _claim(user_id: int = _USER, day: date = _DAY) -> bool:
    return await claim_core_rotation(
        user_id, day, target_key="B:100", regime="B", blocked=False
    )


def _record(**overrides: Any) -> CoreRotationRecord:
    values: dict[str, Any] = {
        "user_id": _USER,
        "trade_date": _DAY,
        "target_key": "B:100",
        "regime": "B",
        "status": "CLAIMED",
        "blocked": False,
        "plan_json": None,
    }
    values.update(overrides)
    return CoreRotationRecord(**values)


@pytest.mark.asyncio
async def test_claim_is_once_per_user_and_day() -> None:
    assert await _claim() is True
    assert (
        await claim_core_rotation(
            _USER, _DAY, target_key="C:70", regime="C", blocked=True
        )
        is False
    )
    assert load_latest_core_rotation(_USER) == _record()
    assert await _claim(user_id=_OTHER) is True
    assert await _claim(day=_NEXT) is True


@pytest.mark.asyncio
async def test_latest_record_roundtrip() -> None:
    assert load_latest_core_rotation(_USER) is None
    assert await claim_core_rotation(
        _USER,
        _NEXT,
        target_key="C:70",
        regime="C",
        blocked=True,
        plan_json='{"a": 1}',
    )
    assert await _claim()
    assert load_latest_core_rotation(_USER) == _record(
        trade_date=_NEXT,
        target_key="C:70",
        regime="C",
        blocked=True,
        plan_json='{"a": 1}',
    )


@pytest.mark.asyncio
async def test_release_removes_claimed_only() -> None:
    assert await _claim()
    await release_core_rotation(_USER, _DAY)
    assert load_latest_core_rotation(_USER) is None

    assert await _claim()
    await mark_core_rotation_sent(_USER, _DAY)
    await release_core_rotation(_USER, _DAY)
    assert load_latest_core_rotation(_USER) == _record(status="SENT")


@pytest.mark.asyncio
async def test_claim_write_error_propagates() -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await claim_core_rotation(
            _USER,
            _DAY,
            target_key="X",
            regime="X",  # type: ignore[arg-type]
            blocked=False,
        )


@pytest.mark.parametrize(
    "column,value",
    [
        ("trade_date", "bad"),
        ("trade_date", "20261201"),
        ("regime", "UNKNOWN"),
        ("status", "DONE"),
        ("blocked", 2),
        ("blocked", "x"),
    ],
)
def test_corrupt_rotation_row_raises(db_conn: Any, column: str, value: object) -> None:
    row: dict[str, object] = {
        "user_id": _USER,
        "trade_date": _DAY.isoformat(),
        "target_key": "B:100",
        "regime": "B",
        "status": "SENT",
        "blocked": 0,
        column: value,
    }
    db_conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        db_conn.execute(
            "INSERT INTO core_rotation_daily "
            "(user_id, trade_date, target_key, regime, status, blocked) "
            "VALUES (:user_id, :trade_date, :target_key, :regime, :status, :blocked)",
            row,
        )
        db_conn.commit()
    finally:
        db_conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(ValueError):
        load_latest_core_rotation(_USER)


@pytest.mark.asyncio
async def test_intraday_c_idempotent_and_since(db_conn: Any) -> None:
    assert load_regime_intraday_c(since=_DAY) == frozenset()
    await save_regime_intraday_c(_DAY)
    db_conn.execute(
        "UPDATE regime_intraday_c SET first_seen_at = ?", ("2026-12-01 14:00:00",)
    )
    db_conn.commit()
    await save_regime_intraday_c(_DAY)
    await save_regime_intraday_c(_NEXT)

    first = db_conn.execute(
        "SELECT first_seen_at FROM regime_intraday_c WHERE trade_date = ?",
        (_DAY.isoformat(),),
    ).fetchone()[0]
    assert first == "2026-12-01 14:00:00"
    assert load_regime_intraday_c(since=_DAY) == frozenset({_DAY, _NEXT})
    assert load_regime_intraday_c(since=_NEXT) == frozenset({_NEXT})


@pytest.mark.parametrize("stored", ["", "1/12/2026", "bad"])
def test_corrupt_intraday_c_date_raises(db_conn: Any, stored: str) -> None:
    db_conn.execute("INSERT INTO regime_intraday_c (trade_date) VALUES (?)", (stored,))
    db_conn.commit()
    with pytest.raises(ValueError):
        load_regime_intraday_c(since=_DAY)


def test_db_errors_propagate() -> None:
    with patch(
        "database.core_rotation_state.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            load_latest_core_rotation(_USER)
        with pytest.raises(sqlite3.OperationalError):
            load_regime_intraday_c(since=_DAY)


@pytest.mark.asyncio
async def test_datetime_trade_date_rejected(db_conn: Any) -> None:
    stamp = datetime(2026, 12, 1, 9, 30)
    with pytest.raises(TypeError):
        await _claim(day=stamp)
    with pytest.raises(TypeError):
        await mark_core_rotation_sent(_USER, stamp)
    with pytest.raises(TypeError):
        await release_core_rotation(_USER, stamp)
    with pytest.raises(TypeError):
        await save_regime_intraday_c(stamp)
    for table_count in (
        db_conn.execute("SELECT COUNT(*) FROM core_rotation_daily").fetchone(),
        db_conn.execute("SELECT COUNT(*) FROM regime_intraday_c").fetchone(),
    ):
        assert table_count[0] == 0
