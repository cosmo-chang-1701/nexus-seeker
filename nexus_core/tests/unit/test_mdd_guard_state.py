"""database/mdd_guard_state.py 讀寫測試。"""

from datetime import date
from typing import Any

import pytest

from database.mdd_guard_state import load_mdd_state, save_mdd_state
from market_analysis.mdd_guard import MddState


@pytest.mark.asyncio
async def test_round_trip(db_conn: Any) -> None:
    assert load_mdd_state(5001) is None
    state = MddState(
        "RED_LOCKOUT",
        False,
        date(2026, 12, 1),
        date(2026, 12, 4),
        3,
        1.2,
        -0.05,
        date(2026, 12, 1),
        "RED",
    )
    await save_mdd_state(5001, state)
    assert load_mdd_state(5001) == state


def test_corrupt_row_raises(db_conn: Any) -> None:
    db_conn.execute(
        "INSERT OR REPLACE INTO mdd_guard_state (user_id, state) "
        "VALUES (5002, 'RED_LOCKOUT')"
    )
    db_conn.commit()
    with pytest.raises(ValueError):
        load_mdd_state(5002)
