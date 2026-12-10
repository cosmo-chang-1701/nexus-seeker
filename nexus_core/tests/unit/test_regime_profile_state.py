"""單元測試：regime_profile_state 讀寫。"""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest

from database.regime_profile_state import (
    list_profile_state_user_ids,
    load_profile_state,
    save_profile_state,
)
from market_analysis.regime_profile import INITIAL_SELECTOR_STATE, ProfileSelectorState

_UID = 105001


@pytest.fixture(autouse=True)
def _clean_state(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM regime_profile_state")
    db_conn.commit()


def test_missing_row_returns_none() -> None:
    assert load_profile_state(_UID) is None
    assert list_profile_state_user_ids() == []


@pytest.mark.asyncio
async def test_round_trip_and_replace() -> None:
    state = ProfileSelectorState(
        entry_profile="AGGRESSIVE",
        guard_profile="AGGRESSIVE",
        upgrade_streak=3,
        last_observed_trade_date=date(2026, 12, 9),
        reason_code="ACTIVE",
        last_regime="A",
    )
    await save_profile_state(_UID, state)
    assert load_profile_state(_UID) == state

    await save_profile_state(_UID, INITIAL_SELECTOR_STATE)
    assert load_profile_state(_UID) == INITIAL_SELECTOR_STATE
    assert list_profile_state_user_ids() == [_UID]


@pytest.mark.parametrize(
    "row",
    [
        ("BOGUS", "CONSERVATIVE", 0, None, "", None),
        ("CONSERVATIVE", None, 0, None, "", None),
        ("CONSERVATIVE", "CONSERVATIVE", -1, None, "", None),
        ("CONSERVATIVE", "CONSERVATIVE", "x", None, "", None),
        ("CONSERVATIVE", "CONSERVATIVE", 0, "not-a-date", "", None),
        ("CONSERVATIVE", "CONSERVATIVE", 0, 20261209, "", None),
        ("CONSERVATIVE", "CONSERVATIVE", 0, None, None, None),
        ("CONSERVATIVE", "CONSERVATIVE", 0, None, "", 1),
    ],
)
def test_corrupt_row_raises_value_error(row: tuple[object, ...]) -> None:
    # 以沒有 CHECK 約束的替身表模擬毀損資料
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE regime_profile_state (user_id, entry_profile, guard_profile, "
        "upgrade_streak, last_observed_trade_date, reason_code, last_regime)"
    )
    conn.execute(
        "INSERT INTO regime_profile_state VALUES (?, ?, ?, ?, ?, ?, ?)", (_UID, *row)
    )
    with patch("database.regime_profile_state.get_read_connection", return_value=conn):
        with pytest.raises(ValueError):
            load_profile_state(_UID)


@pytest.mark.parametrize("reader", ["load", "list"])
def test_db_error_propagates(reader: str) -> None:
    with patch(
        "database.regime_profile_state.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            if reader == "load":
                load_profile_state(_UID)
            else:
                list_profile_state_user_ids()
