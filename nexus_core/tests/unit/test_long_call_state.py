"""單元測試：v122 遷移、Long Call 狀態存取與嚴格部位讀取的 category。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

import config
from database import core
from database import long_call_state as lcs
from database import push_engine_state
from database.migrations import v122_add_push_engine_long_call_state as mig
from database.migrations import v123_add_long_call_close_all_sent as mig123
from database.migrations import v125_add_long_call_close_all_pending as mig125
from database.portfolio import get_trade_positions_strict

_TABLE = "push_engine_long_call_state"
_USER = 7
_MODE = "LIVE"
_CONTRACT = "NVDA 2027-03-19 200C"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[str]:
    path = str(tmp_path / "long_call.db")
    conn = sqlite3.connect(path)
    conn.executescript(mig.sql)
    conn.executescript(mig123.sql)
    conn.executescript(mig125.sql)
    conn.close()
    with patch.object(config, "DB_NAME", path):
        yield path


async def _add_card(**overrides: Any) -> bool:
    kwargs: dict[str, Any] = {
        "user_id": _USER,
        "mode": _MODE,
        "contract": _CONTRACT,
        "underlying": "nvda",
        "expiry": "2027-03-19",
        "strike": 200.0,
        "sent_trade_date": "2026-12-31",
        "card_contracts": 2,
        "card_premium": 12.5,
        "invalidation_line": 180.0,
        "line_source": "GAMMA_FLIP",
    }
    kwargs.update(overrides)
    return await lcs.add_pending_card(**kwargs)


def _only() -> lcs.LongCallState:
    rows = lcs.get_open_long_calls(_USER, _MODE)
    assert len(rows) == 1
    return rows[0]


def _count(path: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(
            conn.execute("SELECT COUNT(*) FROM push_engine_long_call_state").fetchone()[
                0
            ]
        )
    finally:
        conn.close()


def test_v122_metadata_and_rerun() -> None:
    assert mig.version == 122
    assert mig.description
    versions = [m["version"] for m in core.get_migrations()]
    assert versions.count(122) == 1
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        conn.executescript(mig.sql)
    finally:
        conn.close()


def test_upgrade_from_v121_through_runner(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    before = [m for m in core.get_migrations() if m["version"] <= 121]
    with patch.object(config, "DB_NAME", path):
        with patch.object(core, "MIGRATIONS", before):
            core.run_migrations()
        core.run_migrations()
        core.run_migrations()
        assert lcs.get_open_long_calls(None, _MODE) == []
        conn = sqlite3.connect(path)
        try:
            assert conn.execute(
                "SELECT MAX(version) FROM schema_versions"
            ).fetchone() == (max(m["version"] for m in core.get_migrations()),)
        finally:
            conn.close()


@pytest.mark.parametrize("column", ["source", "status"])
def test_check_constraints(db: str, column: str) -> None:
    values = {"source": "CARD", "status": "OPEN", column: "BOGUS"}
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {_TABLE} (user_id, mode, contract, underlying, "
                "expiry, strike, source, status, created_at, updated_at) "
                "VALUES (1, 'LIVE', 'c', 'X', '2027-01-15', 1.0, ?, ?, 't', 't')",
                (values["source"], values["status"]),
            )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_pending_card_roundtrip(db: str) -> None:
    assert await _add_card()
    row = _only()
    assert (row.source, row.status, row.underlying) == ("CARD", "PENDING", "NVDA")
    assert (row.sent_trade_date, row.card_contracts, row.card_premium) == (
        "2026-12-31",
        2,
        12.5,
    )
    assert (row.invalidation_line, row.line_source) == (180.0, "GAMMA_FLIP")
    assert row.initial_contracts is None
    assert row.partial_notified_date is None
    assert row.created_at and row.updated_at
    with pytest.raises(FrozenInstanceError):
        row.status = "OPEN"  # type: ignore[misc]


@pytest.mark.asyncio
async def test_missing_line_stays_none(db: str) -> None:
    assert await _add_card(invalidation_line=None, line_source=None)
    assert _only().invalidation_line is None


@pytest.mark.asyncio
async def test_duplicate_open_rejected_and_line_not_overwritten(db: str) -> None:
    assert await _add_card()
    assert not await _add_card(invalidation_line=150.0, line_source="OTHER")
    assert not await lcs.add_observed_position(
        _USER, _MODE, _CONTRACT, "NVDA", "2027-03-19", 200.0, initial_contracts=1
    )
    row = _only()
    assert (row.invalidation_line, row.line_source) == (180.0, "GAMMA_FLIP")

    assert await lcs.mark_open(row.id, 2) == 1
    assert not await _add_card(invalidation_line=150.0)
    assert _only().invalidation_line == 180.0
    assert _count(db) == 1

    # 不同使用者或模式不互相衝突
    assert await _add_card(user_id=_USER + 1)
    assert await _add_card(mode="DRY_RUN")


@pytest.mark.asyncio
async def test_unique_index_rejects_raw_duplicate(db: str) -> None:
    assert await _add_card()
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {_TABLE} (user_id, mode, contract, underlying, "
                "expiry, strike, source, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'NVDA', '2027-03-19', 200.0, 'OBSERVED', "
                "'OPEN', 't', 't')",
                (_USER, _MODE, _CONTRACT),
            )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_close_then_new_row_allowed(db: str) -> None:
    assert await _add_card()
    first = _only()
    assert await lcs.close_long_call(first.id) == 1
    assert await lcs.close_long_call(first.id) == 0
    assert lcs.get_open_long_calls(_USER, _MODE) == []
    assert await _add_card(invalidation_line=170.0)
    second = _only()
    assert second.id != first.id
    assert second.invalidation_line == 170.0
    assert _count(db) == 2


@pytest.mark.asyncio
async def test_delete_only_pending_card(db: str) -> None:
    assert await _add_card()
    assert await lcs.delete_pending_card(_USER, "DRY_RUN", _CONTRACT) == 0
    assert await lcs.delete_pending_card(_USER, _MODE, _CONTRACT) == 1
    assert _count(db) == 0

    assert await _add_card()
    assert await lcs.mark_open(_only().id, 2) == 1
    assert await lcs.delete_pending_card(_USER, _MODE, _CONTRACT) == 0
    assert _count(db) == 1


@pytest.mark.asyncio
async def test_mark_open_with_different_contract_keeps_line(db: str) -> None:
    assert await _add_card()
    row_id = _only().id
    other = "NVDA 2027-03-19 210C"
    assert await lcs.mark_open(row_id, 3, contract=other, strike=210.0) == 1
    row = _only()
    assert (row.status, row.initial_contracts) == ("OPEN", 3)
    assert (row.contract, row.strike, row.expiry) == (other, 210.0, "2027-03-19")
    assert (row.invalidation_line, row.line_source) == (180.0, "GAMMA_FLIP")
    # 已是 OPEN：初始口數不再被改寫
    assert await lcs.mark_open(row_id, 1) == 0
    assert _only().initial_contracts == 3


@pytest.mark.asyncio
async def test_observed_position_and_partial_date(db: str) -> None:
    assert await lcs.add_observed_position(
        _USER, _MODE, _CONTRACT, "NVDA", "2027-03-19", 200.0, initial_contracts=4
    )
    row = _only()
    assert (row.source, row.status, row.initial_contracts) == ("OBSERVED", "OPEN", 4)
    assert row.invalidation_line is None
    assert row.card_contracts is None
    assert row.card_premium is None
    assert await lcs.record_partial_notified(row.id, "2027-01-05") == 1
    assert await lcs.record_partial_notified(row.id, "2027-01-06") == 0
    assert _only().partial_notified_date == "2027-01-05"


@pytest.mark.asyncio
async def test_partial_date_not_recorded_for_pending(db: str) -> None:
    assert await _add_card()
    assert await lcs.record_partial_notified(_only().id, "2027-01-05") == 0


@pytest.mark.asyncio
async def test_get_open_for_all_users(db: str) -> None:
    assert await _add_card()
    assert await _add_card(user_id=_USER + 1)
    users = [r.user_id for r in lcs.get_open_long_calls(None, _MODE)]
    assert users == [_USER, _USER + 1]
    assert len(lcs.get_open_long_calls(_USER, _MODE)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"strike": float("nan")},
        {"strike": 0.0},
        {"card_premium": float("nan")},
        {"card_premium": float("inf")},
        {"card_contracts": 0},
        {"invalidation_line": float("nan")},
        {"invalidation_line": -1.0},
        {"line_source": None},
        {"sent_trade_date": ""},
        {"contract": "  "},
    ],
)
async def test_invalid_values_rejected(db: str, overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        await _add_card(**overrides)
    assert _count(db) == 0


def test_read_failure_raises_not_empty(tmp_path: Path) -> None:
    with patch.object(config, "DB_NAME", str(tmp_path / "no_table.db")):
        with pytest.raises(sqlite3.OperationalError):
            lcs.get_open_long_calls(_USER, _MODE)
    with patch.object(lcs, "get_read_connection", side_effect=RuntimeError("x")):
        with pytest.raises(RuntimeError):
            lcs.get_open_long_calls(None, _MODE)


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"category": "HEDGE"}, "HEDGE"),
        ({"opt_type": "call"}, None),
        ({"category": None}, None),
    ],
)
def test_strict_positions_category(
    tmp_path: Path, metadata: dict[str, Any], expected: Any
) -> None:
    path = str(tmp_path / "assets.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE assets (id INTEGER PRIMARY KEY, user_id INTEGER, "
        "symbol TEXT, context_type TEXT, metadata TEXT)"
    )
    conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (1, 'NVDA', 'TRADE', ?)",
        (json.dumps(metadata),),
    )
    conn.commit()
    conn.close()
    with patch.object(config, "DB_NAME", path):
        rows = get_trade_positions_strict()
    assert rows[0]["category"] == expected


def test_long_call_close_action_constant() -> None:
    assert push_engine_state.ACTION_LONG_CALL_CLOSE == "LONG_CALL_CLOSE"


@pytest.mark.asyncio
async def test_close_all_sent_recorded_once_and_not_on_closed(db: str) -> None:
    assert mig123.version == 123
    assert [m["version"] for m in core.get_migrations()].count(123) == 1
    assert await _add_card()
    row = _only()
    assert (row.close_all_sent_date, row.close_all_reason) == (None, None)
    assert await lcs.record_close_all_sent(row.id, "2027-01-04", "硬停損") == 1
    assert await lcs.record_close_all_sent(row.id, "2027-01-05", "其他") == 0
    row = _only()
    assert (row.close_all_sent_date, row.close_all_reason) == ("2027-01-04", "硬停損")
    await lcs.close_long_call(row.id)
    assert await lcs.record_close_all_sent(row.id, "2027-01-06", "x") == 0


def test_v123_is_atomic() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        broken = mig123.sql.replace("close_all_reason", "close_all_sent_date")
        with pytest.raises(sqlite3.OperationalError):
            conn.executescript(broken)
        conn.rollback()
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(push_engine_long_call_state)")
        }
        assert "close_all_sent_date" not in columns
        conn.executescript(mig123.sql)
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(push_engine_long_call_state)")
        }
        assert {"close_all_sent_date", "close_all_reason"} <= columns
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_close_all_pending_keeps_first_and_cleared_by_sent(db: str) -> None:
    assert mig125.version == 125
    assert [m["version"] for m in core.get_migrations()].count(125) == 1
    assert await _add_card()
    state_id = _only().id
    first = "2027-01-04T11:00:00-05:00"
    assert await lcs.record_close_all_pending(state_id, first, "硬停損", True) == 1
    assert await lcs.record_close_all_pending(state_id, "x", "其他", False) == 0
    row = _only()
    assert (row.close_all_pending_at, row.close_all_pending_reason) == (first, "硬停損")
    assert row.close_all_pending_next_round is True
    assert await lcs.record_close_all_sent(state_id, "2027-01-05", "硬停損") == 1
    assert _only().close_all_pending_at is None
    assert await lcs.record_close_all_pending(state_id, first, "硬停損", True) == 0


def test_v125_is_atomic() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        broken = mig125.sql.replace(
            "close_all_pending_next_round", "close_all_pending_at"
        )
        with pytest.raises(sqlite3.OperationalError):
            conn.executescript(broken)
        conn.rollback()
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(push_engine_long_call_state)")
        }
        assert "close_all_pending_at" not in columns
    finally:
        conn.close()
