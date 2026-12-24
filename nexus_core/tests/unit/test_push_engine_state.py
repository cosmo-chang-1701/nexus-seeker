"""推播引擎 v2.2 狀態表（v100）與 CRUD 單元測試。"""

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest

from database.core import get_migrations
from database.migrations import v100_add_push_engine_state as mig_v100
from database.push_engine_state import (
    ACTION_BREAKDOWN_EXECUTE,
    ACTION_CH4_TIME_STOP,
    ACTION_MINUS3X_LIQUIDATE,
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_EXECUTED,
    ACTION_STATUS_PENDING,
    ACTION_STATUS_REMINDED,
    CHANNEL_CH1,
    CHANNEL_CH4,
    CHANNEL_RS_LEADER,
    CHANNEL_STAGE0,
    MODE_DRY_RUN,
    MODE_LIVE,
    OPEX_REEVAL_STATUSES,
    Ch4Meta,
    DryRunLogEntry,
    EnginePosition,
    add_opex_reeval_item,
    archive_opex_reeval_week,
    ch4_position,
    complete_opex_reeval_item,
    expire_opex_reeval_items,
    get_actions_for_date,
    get_active_sto_caps,
    get_cc_flags,
    get_ch4_meta,
    get_confirmed_sto_caps,
    get_cooldown,
    get_daily_state,
    get_dry_run_log,
    get_latest_action,
    get_engine_positions,
    has_long_stopout_any_mode,
    get_open_actions_before,
    get_opex_reeval_items,
    has_open_action,
    get_pending_oi_sto_caps,
    increment_active_trades,
    log_dry_run,
    mark_long_stopout,
    remove_ch4_meta,
    remove_engine_position,
    rs_leader_position,
    schedule_action,
    set_cc_flag,
    set_cooldown,
    stage0_active_tickers,
    unlock_weekly_sto_caps,
    update_action_reason,
    update_action_status,
    upsert_ch4_meta,
    upsert_engine_position,
    upsert_sto_cap,
)
from market_analysis.push_engine.sto_cap import (
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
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
    "DELETE FROM push_engine_sto_caps",
    "DELETE FROM push_engine_ch4_meta",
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
    assert max(versions) == 112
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
async def test_long_stopout_any_mode_reads_both_namespaces() -> None:
    assert has_long_stopout_any_mode(1, "2026-12-01") is False
    await increment_active_trades(1, MODE_DRY_RUN, "2026-12-01")
    assert has_long_stopout_any_mode(1, "2026-12-01") is False
    await mark_long_stopout(1, MODE_LIVE, "2026-12-01")
    assert has_long_stopout_any_mode(1, "2026-12-01") is True
    # 他人與他日不受影響
    assert has_long_stopout_any_mode(2, "2026-12-01") is False
    assert has_long_stopout_any_mode(1, "2026-12-02") is False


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


def test_ch4_position_and_constants() -> None:
    assert CHANNEL_CH4 == "CH4"
    assert ACTION_CH4_TIME_STOP == "CH4_TIME_STOP"
    assert ch4_position([_pos("AMD", CHANNEL_STAGE0)]) is None
    pos = ch4_position(
        [
            _pos("TSLA", CHANNEL_CH4, avg_cost=300.0),
            _pos("NVDA", CHANNEL_CH4, avg_cost=120.0),
            _pos("AMD", CHANNEL_CH1),
        ]
    )
    assert pos is not None and pos.symbol == "NVDA" and pos.channel == CHANNEL_CH4


@pytest.mark.asyncio
async def test_sto_cap_crud_queries_and_weekly_unlock() -> None:
    pltr_pin = create_intraday_sto_cap(
        "pltr", "2026-12-04", 70.0, 0, 800, 500, "2026-12-04"
    )
    pltr_intra = create_intraday_sto_cap(
        "pltr", "2026-12-11", 75.0, 4, 600, 500, "2026-12-07"
    )
    net_prov = create_intraday_sto_cap(
        "net", "2026-12-18", 400.0, 14, 1500, 1000, "2026-12-04"
    )
    arm_pending = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "arm", "2026-12-24", 185.0, 20, 4000, 1200, "2026-12-04"
        ),
        post_market_is_sto=True,
    )
    nvda_confirmed = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "nvda", "2026-12-24", 150.0, 20, 2000, 1000, "2026-12-03"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2200,
        confirmed_trade_date="2026-12-04",
    )

    for rec in (pltr_pin, pltr_intra, net_prov, arm_pending, nvda_confirmed):
        await upsert_sto_cap(MODE_DRY_RUN, rec)

    assert len(get_active_sto_caps(MODE_DRY_RUN)) == 5
    assert [r.symbol for r in get_active_sto_caps(MODE_DRY_RUN, symbol="pltr")] == [
        "PLTR",
        "PLTR",
    ]
    assert [r.symbol for r in get_pending_oi_sto_caps(MODE_DRY_RUN)] == ["ARM"]
    confirmed = get_confirmed_sto_caps(MODE_DRY_RUN)
    assert len(confirmed) == 1
    assert confirmed[0].symbol == "NVDA"
    assert confirmed[0].oi_delta == 1200
    assert confirmed[0].confirmed_trade_date == "2026-12-04"
    assert get_active_sto_caps(MODE_LIVE) == []

    # 週五收盤只解鎖 DTE <= 4，保留 DTE >= 5
    unlocked = await unlock_weekly_sto_caps(MODE_DRY_RUN)
    assert unlocked == 2
    remaining = get_active_sto_caps(MODE_DRY_RUN)
    assert [r.symbol for r in remaining] == ["ARM", "NET", "NVDA"]
    assert get_active_sto_caps(MODE_DRY_RUN, symbol="PLTR") == []

    # NET 盤後轉 BTO 解除
    net_cleared = review_sto_cap_post_market(net_prov, post_market_is_sto=False)
    await upsert_sto_cap(MODE_DRY_RUN, net_cleared)
    assert [r.symbol for r in get_active_sto_caps(MODE_DRY_RUN)] == ["ARM", "NVDA"]

    # 重複解鎖已無短週期項目
    assert await unlock_weekly_sto_caps(MODE_DRY_RUN) == 0


@pytest.mark.asyncio
async def test_ch4_meta_crud_and_isolation() -> None:
    assert get_ch4_meta(1, MODE_DRY_RUN, "nvda") is None
    await upsert_ch4_meta(
        1,
        MODE_DRY_RUN,
        Ch4Meta(
            symbol="nvda",
            stop_price=118.5,
            breakeven_locked=True,
            high_price_bridge=135.0,
            catalyst_summary="財報後跳空延續",
        ),
    )
    got = get_ch4_meta(1, MODE_DRY_RUN, "NVDA")
    assert got == Ch4Meta(
        symbol="NVDA",
        stop_price=118.5,
        breakeven_locked=True,
        high_price_bridge=135.0,
        catalyst_summary="財報後跳空延續",
    )
    assert get_ch4_meta(2, MODE_DRY_RUN, "NVDA") is None
    assert get_ch4_meta(1, MODE_LIVE, "NVDA") is None

    # 非有限浮點數寫入時轉 NULL
    await upsert_ch4_meta(
        1,
        MODE_DRY_RUN,
        Ch4Meta(
            symbol="NVDA",
            stop_price=float("nan"),
            breakeven_locked=False,
            high_price_bridge=float("inf"),
            catalyst_summary=None,
        ),
    )
    updated = get_ch4_meta(1, MODE_DRY_RUN, "nvda")
    assert updated == Ch4Meta(
        symbol="NVDA",
        stop_price=None,
        breakeven_locked=False,
        high_price_bridge=None,
        catalyst_summary=None,
    )

    assert await remove_ch4_meta(1, MODE_DRY_RUN, "nvda") == 1
    assert await remove_ch4_meta(1, MODE_DRY_RUN, "nvda") == 0
    assert get_ch4_meta(1, MODE_DRY_RUN, "NVDA") is None


@pytest.mark.asyncio
async def test_get_latest_action_returns_newest(db_conn: Any) -> None:
    assert get_latest_action(1, "LIVE", "NVDA 2027-01-15 C150", "CC_CLOSE") is None
    for exec_day in ("2026-12-03", "2026-12-04"):
        await schedule_action(
            1, "LIVE", "NVDA 2027-01-15 C150", "CC_CLOSE", exec_day, exec_day, exec_day
        )
    await schedule_action(
        2,
        "LIVE",
        "NVDA 2027-01-15 C150",
        "CC_CLOSE",
        "other",
        "2026-12-05",
        "2026-12-05",
    )

    latest = get_latest_action(1, "LIVE", "NVDA 2027-01-15 C150", "CC_CLOSE")

    assert latest is not None
    assert latest.execute_trade_date == "2026-12-04"
    assert latest.user_id == 1
    assert get_latest_action(1, "DRY", "NVDA 2027-01-15 C150", "CC_CLOSE") is None


@pytest.mark.asyncio
async def test_has_open_action_by_user_mode_kind_and_status(db_conn: Any) -> None:
    kind = ACTION_MINUS3X_LIQUIDATE
    assert has_open_action(1, MODE_LIVE, kind) is False  # 空表為 False（讀取成功）

    await schedule_action(1, MODE_LIVE, "SQQQ", kind, "r", "2026-12-03", "2026-12-04")
    assert has_open_action(1, MODE_LIVE, kind) is True
    assert has_open_action(2, MODE_LIVE, kind) is False  # 其他使用者
    assert has_open_action(1, MODE_DRY_RUN, kind) is False  # 其他模式
    assert has_open_action(1, MODE_LIVE, ACTION_CH4_TIME_STOP) is False  # 其他種類

    [action] = get_actions_for_date(MODE_LIVE, "2026-12-04")
    await update_action_status(action.id, ACTION_STATUS_REMINDED)
    assert has_open_action(1, MODE_LIVE, kind) is True  # REMINDED 仍未結案
    await update_action_status(action.id, "EXECUTED")
    assert has_open_action(1, MODE_LIVE, kind) is False
    await update_action_status(action.id, ACTION_STATUS_CANCELLED)
    assert has_open_action(1, MODE_LIVE, kind) is False


def test_has_open_action_rejects_unknown_mode_and_propagates_read_failure() -> None:
    with pytest.raises(ValueError):
        has_open_action(1, "PAPER", ACTION_MINUS3X_LIQUIDATE)
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("db down"),
    ):
        with pytest.raises(RuntimeError):
            has_open_action(1, MODE_LIVE, ACTION_MINUS3X_LIQUIDATE)


@pytest.mark.asyncio
async def test_has_open_action_min_execute_date_bounds_stale_rows(db_conn: Any) -> None:
    kind = ACTION_MINUS3X_LIQUIDATE
    await schedule_action(1, MODE_LIVE, "SQQQ", kind, "r", "2026-11-18", "2026-11-19")

    assert has_open_action(1, MODE_LIVE, kind) is True  # 無下限：任何年齡都算
    assert has_open_action(1, MODE_LIVE, kind, "2026-11-19") is True  # 下限含當日
    assert has_open_action(1, MODE_LIVE, kind, "2026-11-20") is False  # 更舊者不計入
    assert has_open_action(2, MODE_LIVE, kind, "2026-11-01") is False


@pytest.mark.asyncio
async def test_get_open_actions_before_has_no_age_cap(db_conn: Any) -> None:
    kind = ACTION_MINUS3X_LIQUIDATE
    for symbol, exec_day in (("SQQQ", "2026-01-05"), ("SPXU", "2026-12-03")):
        await schedule_action(1, MODE_LIVE, symbol, kind, "r", "2026-01-02", exec_day)
    await schedule_action(1, MODE_LIVE, "SOXS", kind, "r", "2026-12-03", "2026-12-04")
    await schedule_action(
        2, MODE_DRY_RUN, "SQQQ", kind, "r", "2026-01-02", "2026-01-05"
    )
    await schedule_action(
        1, MODE_LIVE, "SQQQ", ACTION_CH4_TIME_STOP, "r", "2026-01-02", "2026-01-06"
    )
    [done] = [
        a for a in get_actions_for_date(MODE_LIVE, "2026-12-03") if a.symbol == "SPXU"
    ]
    await update_action_status(done.id, ACTION_STATUS_CANCELLED)  # 已結案不列入

    rows = get_open_actions_before(MODE_LIVE, kind, "2026-12-04")

    assert [(r.symbol, r.execute_trade_date) for r in rows] == [("SQQQ", "2026-01-05")]
    assert [
        r.symbol for r in get_open_actions_before(MODE_LIVE, kind, "2026-12-05")
    ] == [
        "SQQQ",
        "SOXS",
    ]


def test_get_open_actions_before_validates_mode_and_propagates_read_failure() -> None:
    with pytest.raises(ValueError):
        get_open_actions_before("PAPER", ACTION_MINUS3X_LIQUIDATE, "2026-12-04")
    with patch(
        "database.push_engine_state.get_read_connection",
        side_effect=RuntimeError("db down"),
    ):
        with pytest.raises(RuntimeError):
            get_open_actions_before(MODE_LIVE, ACTION_MINUS3X_LIQUIDATE, "2026-12-04")


@pytest.mark.parametrize(
    "status", [ACTION_STATUS_REMINDED, ACTION_STATUS_EXECUTED, ACTION_STATUS_CANCELLED]
)
async def test_update_action_reason_only_touches_pending(
    db_conn: Any, status: str
) -> None:
    for symbol in ("AAA", "BBB"):
        await schedule_action(
            1,
            MODE_LIVE,
            symbol,
            ACTION_CH4_TIME_STOP,
            "old",
            "2026-12-03",
            "2026-12-04",
        )
    rows = get_actions_for_date(MODE_LIVE, "2026-12-04")
    pending_id, closed_id = rows[0].id, rows[1].id
    await update_action_status(closed_id, status)

    assert await update_action_reason(pending_id, "new") == 1
    assert await update_action_reason(closed_id, "new") == 0

    stored = get_actions_for_date(
        MODE_LIVE, "2026-12-04", (ACTION_STATUS_PENDING, status)
    )
    assert [(a.reason, a.status) for a in stored] == [
        ("new", ACTION_STATUS_PENDING),
        ("old", status),
    ]
