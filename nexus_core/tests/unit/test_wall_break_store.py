"""單元測試：database/wall_break.py（牆錨點與突破事件存取層）。"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from database.connection import execute_write_async, get_read_connection
from database.wall_break import (
    WALL_BREAK_EVENT_COLUMNS,
    _t1_sent_exists,
    all_users_sent_t1_p1,
    claim_t1_send,
    count_t1_p1_sent,
    expire_stale_pending_t1_events,
    get_latest_wall_anchor_before,
    get_pending_t1_events,
    get_t1_confirmed_breakouts,
    get_wall_break_event,
    has_t1_sent,
    insert_wall_break_event,
    purge_stale_wall_break,
    release_t1_send,
    save_wall_break_t1,
    save_wall_break_t1_metrics,
    upsert_wall_anchor,
)


@pytest.fixture(autouse=True)
async def _clean_tables(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM wall_anchor")
    await execute_write_async("DELETE FROM wall_break_events")
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    yield
    await execute_write_async("DELETE FROM wall_anchor")
    await execute_write_async("DELETE FROM wall_break_events")
    await execute_write_async("DELETE FROM wall_break_t1_sent")


def _event(**over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "symbol": "nvda",
        "trade_date": "2026-10-29",
        "direction": "BREAKOUT",
        "trigger_kind": "CLOSE_BEYOND",
        "bar_time": "2026-10-29 10:00",
        "anchor_trade_date": "2026-10-28",
        "old_wall": 100.0,
        "close": 101.5,
        "verdict": "CANDIDATE",
        "label": "TRUE_BREAKOUT",
        "gates_json": "{}",
    }
    ev.update(over)
    return ev


def test_columns_exclude_system_fields() -> None:
    assert "id" not in WALL_BREAK_EVENT_COLUMNS
    assert "created_at" not in WALL_BREAK_EVENT_COLUMNS
    assert not any(c.startswith("t1_") for c in WALL_BREAK_EVENT_COLUMNS)


async def test_upsert_then_overwrite() -> None:
    assert await upsert_wall_anchor("nvda", "2026-10-28", 110.0, 90.0, "2026-10-30")
    assert await upsert_wall_anchor("NVDA", "2026-10-28", 112.0, 91.0, "2026-10-30")
    row = get_latest_wall_anchor_before("nvda", "2026-10-29")
    assert row is not None
    assert row["symbol"] == "NVDA"
    assert row["call_wall"] == 112.0
    assert row["put_wall"] == 91.0
    assert row["gex_expiry"] == "2026-10-30"


async def test_latest_before_skips_same_day() -> None:
    await upsert_wall_anchor("NVDA", "2026-10-26", 100.0, 80.0, None)
    await upsert_wall_anchor("NVDA", "2026-10-27", 101.0, 81.0, None)
    await upsert_wall_anchor("NVDA", "2026-10-29", 999.0, 1.0, None)
    row = get_latest_wall_anchor_before("NVDA", "2026-10-29")
    assert row is not None and row["trade_date"] == "2026-10-27"
    assert get_latest_wall_anchor_before("NVDA", "2026-10-26") is None
    assert get_latest_wall_anchor_before("AMD", "2026-10-29") is None


async def test_non_positive_walls_stored_null() -> None:
    await upsert_wall_anchor("NVDA", "2026-10-28", 0.0, -5.0, None)
    row = get_latest_wall_anchor_before("NVDA", "2026-10-29")
    assert row is not None
    assert row["call_wall"] is None and row["put_wall"] is None


async def test_insert_or_ignore() -> None:
    assert await insert_wall_break_event(_event()) is True
    assert await insert_wall_break_event(_event(close=105.0)) is False
    row = get_wall_break_event("NVDA", "2026-10-29", "BREAKOUT", "CLOSE_BEYOND")
    assert row is not None
    assert row["close"] == 101.5 and row["symbol"] == "NVDA"
    assert row["old_wall_oi"] is None
    assert (
        get_wall_break_event("NVDA", "2026-10-29", "BREAKDOWN", "CLOSE_BEYOND") is None
    )


async def test_pending_filters() -> None:
    await insert_wall_break_event(_event(trade_date="2026-10-27"))
    await insert_wall_break_event(
        _event(trade_date="2026-10-27", trigger_kind="WICK_REJECT")
    )
    await insert_wall_break_event(_event(trade_date="2026-10-29"))
    await insert_wall_break_event(_event(trade_date="2026-10-28"))
    settled = get_wall_break_event("NVDA", "2026-10-28", "BREAKOUT", "CLOSE_BEYOND")
    assert settled is not None
    assert await save_wall_break_t1(settled["id"], "2026-10-29", "FAKE", "X", "{}")
    pending = get_pending_t1_events("nvda", "2026-10-29")
    assert [(p["trade_date"], p["trigger_kind"]) for p in pending] == [
        ("2026-10-27", "CLOSE_BEYOND")
    ]
    assert get_pending_t1_events("AMD", "2026-10-29") == []


async def test_save_t1_only_once() -> None:
    await insert_wall_break_event(_event())
    row = get_wall_break_event("NVDA", "2026-10-29", "BREAKOUT", "CLOSE_BEYOND")
    assert row is not None
    assert await save_wall_break_t1(row["id"], "2026-10-30", "CONFIRMED", "A", "{}")
    assert not await save_wall_break_t1(row["id"], "2026-10-30", "FAKE", "B", "{}")
    row = get_wall_break_event("NVDA", "2026-10-29", "BREAKOUT", "CLOSE_BEYOND")
    assert row is not None
    assert row["t1_verdict"] == "CONFIRMED" and row["t1_checked_at"] is not None


async def test_purge_stale() -> None:
    await upsert_wall_anchor("NVDA", "2000-01-01", 1.0, 1.0, None)
    await upsert_wall_anchor("NVDA", "2999-01-01", 1.0, 1.0, None)
    await insert_wall_break_event(_event(trade_date="2026-10-01"))
    await insert_wall_break_event(_event(trade_date="2026-10-02"))
    await execute_write_async(
        "UPDATE wall_break_events SET created_at = datetime('now', '-200 days')"
        " WHERE trade_date = '2026-10-01'"
    )
    assert await purge_stale_wall_break() == 2
    conn = get_read_connection()
    try:
        a = conn.execute("SELECT COUNT(*) FROM wall_anchor").fetchone()[0]
        e = conn.execute("SELECT COUNT(*) FROM wall_break_events").fetchone()[0]
    finally:
        conn.close()
    assert (a, e) == (1, 1)


async def _settled(
    verdict: str = "CONFIRMED", t1_date: str = "2026-10-30", **over: Any
) -> int:
    ev = _event(**over)
    assert await insert_wall_break_event(ev)
    row = get_wall_break_event(
        ev["symbol"], ev["trade_date"], ev["direction"], ev["trigger_kind"]
    )
    assert row is not None
    assert await save_wall_break_t1(row["id"], t1_date, verdict, "X", "{}")
    return int(row["id"])


async def test_save_t1_metrics_roundtrip() -> None:
    event_id = await _settled()
    payload = '{"call_wall": 110.0, "備註": "測試"}'
    assert await save_wall_break_t1_metrics(event_id, payload) is True
    rows = get_t1_confirmed_breakouts("nvda", "2026-10-30")
    assert [(r["id"], r["t1_metrics_json"]) for r in rows] == [(event_id, payload)]


async def test_save_t1_metrics_missing_event_returns_false() -> None:
    assert await save_wall_break_t1_metrics(999999, "{}") is False


async def test_get_t1_confirmed_breakouts_filters() -> None:
    wanted = await _settled()
    await _settled(trade_date="2026-10-28", direction="BREAKDOWN")
    await _settled(verdict="FAKE", trade_date="2026-10-27")
    await _settled(t1_date="2026-10-31", trade_date="2026-10-26")
    await _settled(trade_date="2026-10-25", trigger_kind="WICK_REJECT")
    await _settled(symbol="AMD")
    rows = get_t1_confirmed_breakouts("NVDA", "2026-10-30")
    assert [r["id"] for r in rows] == [wanted]


def test_get_t1_confirmed_breakouts_read_failure_raises() -> None:
    with patch(
        "database.wall_break.get_read_connection", side_effect=RuntimeError("boom")
    ):
        with pytest.raises(RuntimeError):
            get_t1_confirmed_breakouts("NVDA", "2026-10-30")


async def test_claim_t1_send_first_claimed_then_already() -> None:
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "CLAIMED"
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "ALREADY"
    assert count_t1_p1_sent(7, "2026-10-30") == 1


async def test_claim_t1_send_invalid_tier_raises() -> None:
    with pytest.raises(ValueError):
        await claim_t1_send(1, 7, "P3", "2026-10-30", 2)


async def test_claim_t1_p1_daily_cap_2() -> None:
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "CLAIMED"
    assert await claim_t1_send(2, 7, "P1", "2026-10-30", 2) == "CLAIMED"
    assert await claim_t1_send(3, 7, "P1", "2026-10-30", 2) == "CAP"
    # 已認領者即使已達上限仍回 ALREADY
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "ALREADY"
    assert count_t1_p1_sent(7, "2026-10-30") == 2
    # 上限依使用者與日期分開計算
    assert await claim_t1_send(3, 8, "P1", "2026-10-30", 2) == "CLAIMED"
    assert await claim_t1_send(3, 7, "P1", "2026-10-31", 2) == "CLAIMED"


async def test_claim_t1_p2_not_capped() -> None:
    for event_id in (1, 2, 3):
        assert await claim_t1_send(event_id, 7, "P2", "2026-10-30", 2) == "CLAIMED"
    assert count_t1_p1_sent(7, "2026-10-30") == 0


async def test_claim_t1_send_db_error_raises() -> None:
    with patch(
        "database.wall_break.execute_write_rowcount_async",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError):
            await claim_t1_send(1, 7, "P1", "2026-10-30", 2)


def test_count_t1_p1_sent_read_failure_raises() -> None:
    with patch(
        "database.wall_break.get_read_connection", side_effect=RuntimeError("boom")
    ):
        with pytest.raises(RuntimeError):
            count_t1_p1_sent(7, "2026-10-30")


async def test_purge_removes_old_t1_sent() -> None:
    await claim_t1_send(1, 7, "P2", "2026-01-01", 2)
    await claim_t1_send(2, 7, "P2", "2026-10-30", 2)
    await execute_write_async(
        "UPDATE wall_break_t1_sent SET created_at = datetime('now', '-200 days')"
        " WHERE event_id = 1"
    )
    assert await purge_stale_wall_break() == 1
    conn = get_read_connection()
    try:
        ids = [r[0] for r in conn.execute("SELECT event_id FROM wall_break_t1_sent")]
    finally:
        conn.close()
    assert ids == [2]


async def test_claim_t1_send_offloads_exists_check_to_thread() -> None:
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "CLAIMED"
    with patch(
        "database.wall_break.asyncio.to_thread",
        new=AsyncMock(return_value=True),
    ) as to_thread:
        assert await claim_t1_send(1, 7, "P1", "2026-10-30", 2) == "ALREADY"
    to_thread.assert_awaited_once_with(_t1_sent_exists, 1, 7, "P1")


async def test_has_t1_sent_and_release_t1_send() -> None:
    assert has_t1_sent(1, 7, "P1") is False
    assert await claim_t1_send(1, 7, "P1", "2026-10-30", 1) == "CLAIMED"
    assert has_t1_sent(1, 7, "P1") is True
    assert has_t1_sent(1, 7, "P2") is False
    assert count_t1_p1_sent(7, "2026-10-30") == 1

    assert await release_t1_send(1, 7, "P1") is True
    assert await release_t1_send(1, 7, "P1") is False
    assert has_t1_sent(1, 7, "P1") is False
    assert count_t1_p1_sent(7, "2026-10-30") == 0
    assert await claim_t1_send(2, 7, "P1", "2026-10-30", 1) == "CLAIMED"

    with pytest.raises(ValueError):
        has_t1_sent(1, 7, "P3")
    with pytest.raises(ValueError):
        await release_t1_send(1, 7, "P3")


async def test_all_users_sent_t1_p1() -> None:
    assert all_users_sent_t1_p1(1, []) is True
    assert all_users_sent_t1_p1(1, [7, 8]) is False

    await claim_t1_send(1, 7, "P1", "2026-10-30", 2)
    await claim_t1_send(1, 8, "P2", "2026-10-30", 2)
    assert all_users_sent_t1_p1(1, [7]) is True
    assert all_users_sent_t1_p1(1, [7, 8]) is False

    await claim_t1_send(1, 8, "P1", "2026-10-30", 2)
    assert all_users_sent_t1_p1(1, [7, 8, 7]) is True


async def test_expire_stale_pending_t1_events() -> None:
    await insert_wall_break_event(_event(trade_date="2026-10-20"))
    # 恰為截止日：條件為嚴格早於，不得標記
    await insert_wall_break_event(_event(trade_date="2026-10-22"))
    await insert_wall_break_event(_event(trade_date="2026-10-28"))
    await insert_wall_break_event(
        _event(trade_date="2026-10-20", trigger_kind="WICK_REJECT")
    )
    await _settled(trade_date="2026-10-19", t1_date="2026-10-20")

    assert await expire_stale_pending_t1_events("2026-10-22") == 1

    def _row(trade_date: str, kind: str = "CLOSE_BEYOND") -> dict[str, Any]:
        row = get_wall_break_event("NVDA", trade_date, "BREAKOUT", kind)
        assert row is not None
        return row

    old = _row("2026-10-20")
    assert old["t1_verdict"] == "EXPIRED"
    assert old["t1_label"] == "逾期未結算（未再掃描）"
    assert old["t1_gates_json"] == '{"reason": "stale_sweep"}'
    assert old["t1_checked_at"] is not None
    assert old["t1_trade_date"] is None
    assert _row("2026-10-22")["t1_verdict"] is None
    assert _row("2026-10-28")["t1_verdict"] is None
    assert _row("2026-10-20", "WICK_REJECT")["t1_verdict"] is None
    settled = _row("2026-10-19")
    assert (settled["t1_verdict"], settled["t1_label"]) == ("CONFIRMED", "X")
    pending = get_pending_t1_events("NVDA", "2026-10-29")
    assert [p["trade_date"] for p in pending] == ["2026-10-22", "2026-10-28"]


async def test_expire_stale_pending_t1_events_write_failure_returns_zero() -> None:
    with patch(
        "database.wall_break.execute_write_rowcount_async",
        side_effect=RuntimeError("boom"),
    ):
        assert await expire_stale_pending_t1_events("2026-10-22") == 0
