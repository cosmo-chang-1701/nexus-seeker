"""單元測試：現貨持倉的長期持有標記 (assets.buy_and_hold)。"""

import json
import sqlite3
from typing import Any
from unittest.mock import patch

import pytest

from database.connection import execute_write_many_async
from database.holdings import (
    HoldingSlotRow,
    get_holding_slot_rows_strict,
    set_buy_and_hold_flags,
)
from models.asset import ContextType
from services.asset_manager import AssetManager

_USER = 915001
_OTHER = 915002


@pytest.fixture(autouse=True)
def clean_assets(db_conn: Any) -> Any:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id IN (?, ?)", (_USER, _OTHER))
        db_conn.commit()

    _clean()
    yield
    _clean()


def _add(
    db_conn: Any,
    user_id: int,
    symbol: str,
    context_type: str = "HOLDING",
    metadata: str = '{"quantity": 5, "avg_cost": 10}',
) -> int:
    cursor = db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, ?, ?)",
        (user_id, symbol, context_type, metadata),
    )
    db_conn.commit()
    return int(cursor.lastrowid)


def _flag(db_conn: Any, asset_id: int) -> int:
    row = db_conn.execute(
        "SELECT buy_and_hold FROM assets WHERE id = ?", (asset_id,)
    ).fetchone()
    return int(row[0])


def test_slot_rows_default_false_and_unknown_quantity(db_conn: Any) -> None:
    _add(db_conn, _USER, "NVDA")
    _add(db_conn, _USER, "AMD", metadata="{}")
    _add(db_conn, _USER, "TSM", "WATCH")

    assert get_holding_slot_rows_strict(_USER) == [
        HoldingSlotRow("AMD", None, False),
        HoldingSlotRow("NVDA", 5.0, False),
    ]


def test_slot_rows_only_stored_one_is_true(db_conn: Any) -> None:
    for symbol, value in (("AAA", 1), ("BBB", 2), ("CCC", 0)):
        asset_id = _add(db_conn, _USER, symbol)
        db_conn.execute(
            "UPDATE assets SET buy_and_hold = ? WHERE id = ?", (value, asset_id)
        )
    db_conn.commit()

    rows = get_holding_slot_rows_strict(_USER)

    assert [r.buy_and_hold for r in rows] == [True, False, False]


def test_slot_rows_db_error_propagates() -> None:
    with patch(
        "database.holdings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            get_holding_slot_rows_strict(_USER)


@pytest.mark.asyncio
async def test_set_flags_only_touches_own_holding_rows(db_conn: Any) -> None:
    nvda = _add(db_conn, _USER, "NVDA")
    amd = _add(db_conn, _USER, "AMD")
    watch = _add(db_conn, _USER, "NVDA", "WATCH")
    trade = _add(db_conn, _USER, "NVDA", "TRADE")
    other = _add(db_conn, _OTHER, "NVDA")

    affected = await set_buy_and_hold_flags(_USER, {"nvda": True, "AMD": True})

    assert affected == 2
    assert [_flag(db_conn, i) for i in (nvda, amd)] == [1, 1]
    assert [_flag(db_conn, i) for i in (watch, trade, other)] == [0, 0, 0]

    assert await set_buy_and_hold_flags(_USER, {"AMD": False}) == 1
    assert [_flag(db_conn, i) for i in (nvda, amd)] == [1, 0]


@pytest.mark.asyncio
async def test_set_flags_empty_mapping_writes_nothing() -> None:
    with patch("database.holdings.execute_write_many_async") as write:
        assert await set_buy_and_hold_flags(_USER, {}) == 0
    write.assert_not_called()


@pytest.mark.asyncio
async def test_flag_survives_metadata_rewrites(db_conn: Any) -> None:
    asset_id = _add(db_conn, _USER, "NVDA")
    await set_buy_and_hold_flags(_USER, {"NVDA": True})
    manager = AssetManager()

    asset = manager.get_asset_by_id(_USER, asset_id)
    assert asset is not None
    assert asset.context_type == ContextType.HOLDING
    assert asset.buy_and_hold is True
    asset.metadata = {"quantity": 7, "avg_cost": 11}
    assert manager.update_asset(asset)
    assert _flag(db_conn, asset_id) == 1

    # refresh_portfolio_greeks 使用的 metadata 改寫語句
    await execute_write_many_async(
        [
            (
                "UPDATE assets SET metadata = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                [(json.dumps({"quantity": 7, "avg_cost": 11}), asset_id)],
                True,
            )
        ]
    )
    assert _flag(db_conn, asset_id) == 1
