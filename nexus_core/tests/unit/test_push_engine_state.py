"""推播引擎 v2.2 狀態表（v100）與 CRUD 單元測試。"""

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest

from database.core import get_migrations
from database.migrations import v100_add_push_engine_state as mig_v100
from database.push_engine_state import (
    ACTION_BREAKDOWN_EXECUTE,
    ACTION_MINUS3X_LIQUIDATE,
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_PENDING,
    ACTION_STATUS_REMINDED,
    CHANNEL_CH1,
    CHANNEL_RS_LEADER,
    CHANNEL_STAGE0,
    MODE_DRY_RUN,
    MODE_LIVE,
    OPEX_REEVAL_STATUSES,
    DryRunLogEntry,
    EnginePosition,
    add_opex_reeval_item,
    archive_opex_reeval_week,
    complete_opex_reeval_item,
    expire_opex_reeval_items,
    get_actions_for_date,
    get_cc_flags,
    get_cooldown,
    get_daily_state,
    get_dry_run_log,
    get_engine_positions,
    get_opex_reeval_items,
    increment_active_trades,
    log_dry_run,
    mark_long_stopout,
    remove_engine_position,
    rs_leader_position,
    schedule_action,
    set_cc_flag,
    set_cooldown,
    stage0_active_tickers,
    update_action_status,
    upsert_engine_position,
)

_TABLES = (
    "push_engine_daily_state",
    "push_engine_positions",
    "push_engine_cc_flags",
    "push_engine_cooldown",
    "push_engine_scheduled_actions",
    "push_engine_dry_run_log",
)

_CLEAN_STATEMENTS = (
    "DELETE FROM push_engine_daily_state",
    "DELETE FROM push_engine_positions",
    "DELETE FROM push_engine_cc_flags",
    "DELETE FROM push_engine_cooldown",
    "DELETE FROM push_engine_scheduled_actions",
    "DELETE FROM push_engine_dry_run_log",
    "DELETE FROM push_engine_opex_reeval",
)


@pytest.fixture(autouse=True)
def clean_tables(db_conn: Any) -> Any:
    cursor = db_conn.cursor()
    for statement in _CLEAN_STATEMENTS:
        cursor.execute(statement)
    db_conn.commit()
    yield


def _pos(symbol: str, channel: str, **kw: Any) -> EnginePosition:
    return EnginePosition(
        symbol=symbol,
        channel=channel,
        stage=kw.get("stage"),
        shares=kw.get("shares"),
        avg_cost=kw.get("avg_cost"),
        capital_pct=kw.get("capital_pct"),
        breakout_wall=kw.get("breakout_wall"),
        opened_trade_date=kw.get("opened_trade_date"),
    )


def test_migration_v100_present_and_contiguous() -> None:
    assert mig_v100.version == 100
    assert mig_v100.description
    versions = [m["version"] for m in get_migrations() if m["version"] >= 90]
    assert versions == list(range(90, max(versions) + 1))
    assert max(versions) == 102
    for table in _TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in mig_v100.sql


def test_tables_exist(db_conn: Any) -> None:
    names = {
        r[0]
        for r in db_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert set(_TABLES) <= names


@pytest.mark.asyncio
async def test_daily_state_defaults_and_lazy_reset() -> None:
    assert get_daily_state(1, MODE_DRY_RUN, "2026-12-01").active_trades_today == 0
    await increment_active_trades(1, MODE_DRY_RUN, "2026-12-01")
    await mark_long_stopout(1, MODE_DRY_RUN, "2026-12-01")
    s = get_daily_state(1, MODE_DRY_RUN, "2026-12-01")
    assert (s.active_trades_today, s.has_long_stopout_today) == (1, True)
    # 隔日讀取：惰性重置
    s2 = get_daily_state(1, MODE_DRY_RUN, "2026-12-02")
    assert (s2.active_trades_today, s2.has_long_stopout_today) == (0, False)


@pytest.mark.asyncio
async def test_increment_upsert_and_cross_date_reset() -> None:
    for _ in range(3):
        await increment_active_trades(1, MODE_DRY_RUN, "2026-12-01")
    await mark_long_stopout(1, MODE_DRY_RUN, "2026-12-01")
    assert get_daily_state(1, MODE_DRY_RUN, "2026-12-01").active_trades_today == 3
    # 跨日寫入：計數重置為 1、停損旗標清除
    await increment_active_trades(1, MODE_DRY_RUN, "2026-12-02")
    s = get_daily_state(1, MODE_DRY_RUN, "2026-12-02")
    assert (s.active_trades_today, s.has_long_stopout_today) == (1, False)
    # 跨日先標停損：計數重置為 0
    await mark_long_stopout(1, MODE_DRY_RUN, "2026-12-03")
    s3 = get_daily_state(1, MODE_DRY_RUN, "2026-12-03")
    assert (s3.active_trades_today, s3.has_long_stopout_today) == (0, True)


@pytest.mark.asyncio
async def test_positions_roundtrip_and_rs_leader_helper() -> None:
    await upsert_engine_position(
        1, MODE_DRY_RUN, _pos("nvda", CHANNEL_RS_LEADER, avg_cost=100.5)
    )
    await upsert_engine_position(1, MODE_DRY_RUN, _pos("amd", CHANNEL_STAGE0, stage=0))
    await upsert_engine_position(1, MODE_DRY_RUN, _pos("tsm", CHANNEL_STAGE0, stage=0))
    await upsert_engine_position(1, MODE_DRY_RUN, _pos("msft", CHANNEL_CH1, stage=2))
    positions = get_engine_positions(1, MODE_DRY_RUN)
    assert [p.symbol for p in positions] == ["AMD", "MSFT", "NVDA", "TSM"]
    assert stage0_active_tickers(positions) == ["AMD", "TSM"]
    leader = rs_leader_position(positions)
    assert leader is not None and leader.symbol == "NVDA" and leader.avg_cost == 100.5
    assert rs_leader_position([_pos("AMD", CHANNEL_STAGE0)]) is None

    # 更新同標的不新增列；移除
    await upsert_engine_position(1, MODE_DRY_RUN, _pos("amd", CHANNEL_CH1, stage=1))
    assert len(get_engine_positions(1, MODE_DRY_RUN)) == 4
    assert await remove_engine_position(1, MODE_DRY_RUN, "nvda") == 1
    assert rs_leader_position(get_engine_positions(1, MODE_DRY_RUN)) is None


@pytest.mark.asyncio
async def test_cc_flags() -> None:
    await set_cc_flag(1, MODE_DRY_RUN, "nvda", True)
    await set_cc_flag(1, MODE_DRY_RUN, "amd", True)
    await set_cc_flag(1, MODE_DRY_RUN, "amd", False)
    assert get_cc_flags(1, MODE_DRY_RUN) == {"NVDA": True, "AMD": False}


@pytest.mark.asyncio
async def test_cooldown_roundtrip_utc() -> None:
    assert get_cooldown(1, MODE_DRY_RUN, "k") is None
    until = datetime(2026, 12, 3, 14, 30, 5, tzinfo=timezone.utc)
    await set_cooldown(1, MODE_DRY_RUN, "k", 2, until)
    entry = get_cooldown(1, MODE_DRY_RUN, "k")
    assert entry is not None
    assert entry.rank == 2 and entry.until_utc == until
    assert entry.until_utc.utcoffset() == timedelta(0)
    # 覆寫
    await set_cooldown(1, MODE_DRY_RUN, "k", 5, until + timedelta(hours=1))
    entry2 = get_cooldown(1, MODE_DRY_RUN, "k")
    assert entry2 is not None and entry2.rank == 5


@pytest.mark.asyncio
async def test_schedule_dedup_and_status() -> None:
    args = (
        1,
        MODE_DRY_RUN,
        "nvda",
        ACTION_MINUS3X_LIQUIDATE,
        "跌破 -3x",
        "2026-12-01",
        "2026-12-02",
    )
    assert await schedule_action(*args) is True
    assert await schedule_action(*args) is False
    assert await schedule_action(
        1,
        MODE_DRY_RUN,
        "nvda",
        ACTION_BREAKDOWN_EXECUTE,
        None,
        "2026-12-01",
        "2026-12-02",
    )
    actions = get_actions_for_date(MODE_DRY_RUN, "2026-12-02")
    assert len(actions) == 2 and actions[0].symbol == "NVDA"
    assert actions[0].status == ACTION_STATUS_PENDING

    assert await update_action_status(actions[0].id, ACTION_STATUS_REMINDED) == 1
    assert len(get_actions_for_date(MODE_DRY_RUN, "2026-12-02")) == 1
    both = get_actions_for_date(
        MODE_DRY_RUN, "2026-12-02", (ACTION_STATUS_PENDING, ACTION_STATUS_REMINDED)
    )
    assert len(both) == 2
    await update_action_status(actions[0].id, ACTION_STATUS_CANCELLED)
    assert get_actions_for_date(MODE_DRY_RUN, "2026-12-02", ()) == []


@pytest.mark.asyncio
async def test_isolation_per_user_and_mode() -> None:
    await increment_active_trades(1, MODE_DRY_RUN, "2026-12-01")
    assert get_daily_state(2, MODE_DRY_RUN, "2026-12-01").active_trades_today == 0
    assert get_daily_state(1, MODE_LIVE, "2026-12-01").active_trades_today == 0

    await upsert_engine_position(1, MODE_DRY_RUN, _pos("AMD", CHANNEL_STAGE0))
    assert get_engine_positions(2, MODE_DRY_RUN) == []
    assert get_engine_positions(1, MODE_LIVE) == []

    await set_cc_flag(1, MODE_DRY_RUN, "AMD", True)
    assert get_cc_flags(1, MODE_LIVE) == {}

    await set_cooldown(
        1, MODE_DRY_RUN, "k", 1, datetime(2026, 12, 3, tzinfo=timezone.utc)
    )
    assert get_cooldown(2, MODE_DRY_RUN, "k") is None
    assert get_cooldown(1, MODE_LIVE, "k") is None

    await schedule_action(
        1,
        MODE_DRY_RUN,
        "AMD",
        ACTION_BREAKDOWN_EXECUTE,
        None,
        "2026-12-01",
        "2026-12-02",
    )
    assert get_actions_for_date(MODE_LIVE, "2026-12-02") == []


@pytest.mark.asyncio
async def test_dry_run_log_chinese_json_roundtrip() -> None:
    await log_dry_run(
        DryRunLogEntry(
            trade_date="2026-12-01",
            event_kind="ENTRY",
            verdict="否決",
            reasons=("風控三重鎖：當日已有停損", "冷卻中"),
            user_id=7,
            channel=CHANNEL_CH1,
            symbol="nvda",
            priority="P1",
            regime="偏多",
            payload={"說明": "測試", "px": 1.5},
        )
    )
    await log_dry_run(
        DryRunLogEntry(
            trade_date="2026-12-01", event_kind="SCAN", verdict="通過", reasons=()
        )
    )
    rows = get_dry_run_log("2026-12-01")
    assert len(rows) == 2
    row = next(r for r in rows if r["user_id"] == 7)
    assert row["reasons"] == ["風控三重鎖：當日已有停損", "冷卻中"]
    assert row["payload"] == {"說明": "測試", "px": 1.5}
    assert row["symbol"] == "NVDA" and row["regime"] == "偏多"
    assert row["evaluated_at"]
    assert len(get_dry_run_log("2026-12-01", user_id=7)) == 1
    assert get_dry_run_log("2026-12-02") == []
    assert len(get_dry_run_log("2026-12-01", limit=1)) == 1


@pytest.mark.asyncio
async def test_dry_run_log_event_kinds_filter_and_return_bool() -> None:
    ok1 = await log_dry_run(
        DryRunLogEntry(
            trade_date="2026-12-01", event_kind="REGIME", verdict="INFO", reasons=()
        )
    )
    ok2 = await log_dry_run(
        DryRunLogEntry(
            trade_date="2026-12-01", event_kind="CH1_ENTRY", verdict="INFO", reasons=()
        )
    )
    ok3 = await log_dry_run(
        DryRunLogEntry(
            trade_date="2026-12-01", event_kind="EXIT", verdict="WOULD_PUSH", reasons=()
        )
    )
    assert (ok1, ok2, ok3) == (True, True, True)
    filtered = get_dry_run_log("2026-12-01", event_kinds=("REGIME", "EXIT"))
    assert [r["event_kind"] for r in filtered] == ["EXIT", "REGIME"]
    assert get_dry_run_log("2026-12-01", event_kinds=()) == []

    with patch(
        "database.push_engine_state.execute_write_async",
        side_effect=RuntimeError("db write fail"),
    ):
        failed = await log_dry_run(
            DryRunLogEntry(
                trade_date="2026-12-01", event_kind="REGIME", verdict="INFO", reasons=()
            )
        )
    assert failed is False


async def _add_opex(
    symbol: str = "nvda", week_key: str = "2026-12-18", mode: str = MODE_DRY_RUN
) -> bool:
    return await add_opex_reeval_item(
        mode, symbol, week_key, "2026-12-16", 150.0, 155.0, "2026-12-18"
    )


@pytest.mark.asyncio
async def test_opex_add_is_idempotent() -> None:
    assert await _add_opex() is True
    assert await _add_opex() is False
    items = get_opex_reeval_items(MODE_DRY_RUN, OPEX_REEVAL_STATUSES)
    assert len(items) == 1
    item = items[0]
    assert (item.symbol, item.status, item.result_json) == ("NVDA", "PENDING", None)
    assert (item.weekly_call_wall, item.ex_weekly_call_wall) == (150.0, 155.0)


@pytest.mark.asyncio
async def test_opex_invalid_mode_raises() -> None:
    with pytest.raises(ValueError):
        await _add_opex(mode="PAPER")


@pytest.mark.asyncio
async def test_opex_nan_wall_stored_null() -> None:
    await add_opex_reeval_item(
        MODE_DRY_RUN,
        "AMD",
        "2026-12-18",
        "2026-12-16",
        float("nan"),
        float("inf"),
        None,
    )
    item = get_opex_reeval_items(MODE_DRY_RUN, ("PENDING",))[0]
    assert item.weekly_call_wall is None
    assert item.ex_weekly_call_wall is None


@pytest.mark.asyncio
async def test_opex_lifecycle() -> None:
    await _add_opex()
    args = (MODE_DRY_RUN, "nvda", "2026-12-18", '{"ok": true}')
    assert await complete_opex_reeval_item(*args) == 0
    assert get_opex_reeval_items(MODE_DRY_RUN, ("PENDING",))
    assert await archive_opex_reeval_week(MODE_DRY_RUN, "2026-12-18") == 1
    assert get_opex_reeval_items(MODE_DRY_RUN, ("ARCHIVED",))
    assert await complete_opex_reeval_item(*args) == 1
    done = get_opex_reeval_items(MODE_DRY_RUN, ("DONE",))
    assert [(i.symbol, i.result_json) for i in done] == [("NVDA", '{"ok": true}')]


@pytest.mark.asyncio
async def test_opex_expire_only_old_weeks() -> None:
    await _add_opex("AMD", "2026-12-04")
    await _add_opex("TSM", "2026-12-11")
    await archive_opex_reeval_week(MODE_DRY_RUN, "2026-12-11")
    await _add_opex("NVDA", "2026-12-18")
    assert await expire_opex_reeval_items(MODE_DRY_RUN, "2026-12-18") == 2
    items = get_opex_reeval_items(MODE_DRY_RUN, OPEX_REEVAL_STATUSES)
    assert [(i.symbol, i.status) for i in items] == [
        ("AMD", "EXPIRED"),
        ("TSM", "EXPIRED"),
        ("NVDA", "PENDING"),
    ]


@pytest.mark.asyncio
async def test_opex_expire_keeps_done() -> None:
    await _add_opex("AMD", "2026-12-04")
    await archive_opex_reeval_week(MODE_DRY_RUN, "2026-12-04")
    await complete_opex_reeval_item(MODE_DRY_RUN, "AMD", "2026-12-04", "{}")
    assert await expire_opex_reeval_items(MODE_DRY_RUN, "2026-12-18") == 0
    items = get_opex_reeval_items(MODE_DRY_RUN, OPEX_REEVAL_STATUSES)
    assert [(i.symbol, i.status) for i in items] == [("AMD", "DONE")]


def test_get_opex_items_read_failure_raises() -> None:
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError):
            get_opex_reeval_items(MODE_DRY_RUN, ("PENDING",))
