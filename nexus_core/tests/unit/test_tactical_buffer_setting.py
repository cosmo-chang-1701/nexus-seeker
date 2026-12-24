"""user_settings.tactical_buffer 的寫入與嚴格讀取測試。"""

from __future__ import annotations

import sqlite3
from typing import Any
from unittest.mock import patch

import pytest

import database
from database.user_settings import get_tactical_buffer_strict

_UID = 114003


@pytest.fixture(autouse=True)
def _clean(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.commit()


def test_missing_row_and_null_read_as_off() -> None:
    assert get_tactical_buffer_strict(_UID) is False
    assert database.upsert_user_config(_UID, risk_limit=15.0)
    assert get_tactical_buffer_strict(_UID) is False


@pytest.mark.parametrize(
    "value,expected", [(True, True), (1, True), (False, False), (0, False)]
)
def test_accepted_values(value: object, expected: bool) -> None:
    assert database.upsert_user_config(_UID, tactical_buffer=value)
    assert get_tactical_buffer_strict(_UID) is expected


@pytest.mark.parametrize("value", [2, -1, 0.0, 1.0, "1", "off", None])
def test_other_values_keep_stored_value(value: object) -> None:
    assert database.upsert_user_config(_UID, tactical_buffer=True)
    database.upsert_user_config(_UID, tactical_buffer=value)
    assert get_tactical_buffer_strict(_UID) is True


@pytest.mark.parametrize("stored", [2, -1, 0.5, "x"])
def test_corrupt_stored_value_raises(db_conn: Any, stored: object) -> None:
    database.upsert_user_config(_UID, risk_limit=15.0)
    db_conn.execute(
        "UPDATE user_settings SET tactical_buffer = ? WHERE user_id = ?",
        (stored, _UID),
    )
    db_conn.commit()
    with pytest.raises(ValueError):
        get_tactical_buffer_strict(_UID)


def test_db_error_propagates() -> None:
    with patch(
        "database.user_settings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            get_tactical_buffer_strict(_UID)
