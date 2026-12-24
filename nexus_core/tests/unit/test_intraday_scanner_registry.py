"""單元測試：盤中背景掃描註冊表、v109 遷移、持久化快取與非同步門控。"""

from __future__ import annotations

import ast
import inspect
import pathlib
import sqlite3
from typing import Any, get_args
from unittest.mock import patch

import pytest

import database
from database.core import get_migrations
from database.intraday_scanner_registry import (
    ALL_INTRADAY_SCANNER_KEYS,
    DEFAULT_INTRADAY_SCANNER_SETTINGS,
    EDGE_DEPENDENT_SCANNER_KEYS,
    INTRADAY_SCANNERS,
    INTRADAY_SCANNERS_BY_KEY,
    IntradayScannerKey,
    IntradayScannerMeta,
)
from database.intraday_scanners import (
    clear_intraday_scanner_settings_cache,
    get_intraday_scanner_settings_many,
    get_user_intraday_scanner_settings,
    is_intraday_scanner_enabled,
    set_all_user_intraday_scanner_settings,
    set_user_intraday_scanner_setting,
    set_user_intraday_scanner_settings_bulk,
)
from database.migrations import v109_add_intraday_scanner_settings as mig_v109
from services.intraday_scanner_gate import (
    filter_edge_sync_users,
    filter_scanner_users,
    format_intraday_scanners_summary,
    is_scanner_enabled,
    should_skip_scanner_cycle,
)

_CORE_ROOT = pathlib.Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Migration v109
# ---------------------------------------------------------------------------


def test_v109_migration_metadata_and_contiguous() -> None:
    """驗證 v109 遷移常數與版本連續性。"""
    assert mig_v109.version == 109
    assert mig_v109.description
    assert "CREATE TABLE IF NOT EXISTS user_intraday_scanner_settings" in mig_v109.sql
    assert "user_settings" not in mig_v109.sql

    versions = [m["version"] for m in get_migrations() if m["version"] >= 90]
    assert versions == list(range(90, max(versions) + 1))
    assert len(versions) == len(set(versions))
    assert max(versions) == 113


def test_v109_ddl_primary_key_default_and_check_constraint() -> None:
    """驗證 user_intraday_scanner_settings 主鍵、預設值與 enabled CHECK 約束。"""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig_v109.sql)
        pk_cols = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM pragma_table_info('user_intraday_scanner_settings') "
                "WHERE pk > 0 ORDER BY pk"
            ).fetchall()
        ]
        assert pk_cols == ["user_id", "scanner_key"]

        # 省略 enabled 時應預設為 1
        conn.execute(
            "INSERT INTO user_intraday_scanner_settings (user_id, scanner_key) "
            "VALUES (1001, 'push_engine')"
        )
        row = conn.execute(
            "SELECT enabled FROM user_intraday_scanner_settings "
            "WHERE user_id = 1001 AND scanner_key = 'push_engine'"
        ).fetchone()
        assert row == (1,)

        # 非 0/1 值必須被 CHECK 約束拒絕
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO user_intraday_scanner_settings (user_id, scanner_key, enabled) "
                "VALUES (1001, 'hedge_monitor', 2)"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Registry Invariants & Exports
# ---------------------------------------------------------------------------


def test_registry_invariants_and_discord_limits() -> None:
    """驗證 10 個掃描項目唯一性、預設開啟、Edge 集合與 Discord SelectOption 長度限制。"""
    expected_keys = (
        "market_macro_ddp",
        "intraday_watchlist_pipeline",
        "portfolio_risk_monitor",
        "push_engine",
        "cc_close_scheduler",
        "minus3x_live_scheduler",
        "order_telemetry",
        "vtr_monitor",
        "hedge_monitor",
        "wti_oil_monitor",
    )
    assert len(INTRADAY_SCANNERS) == 10
    assert len(INTRADAY_SCANNERS) <= 25
    assert ALL_INTRADAY_SCANNER_KEYS == expected_keys
    assert len(set(ALL_INTRADAY_SCANNER_KEYS)) == 10
    assert set(ALL_INTRADAY_SCANNER_KEYS) == set(get_args(IntradayScannerKey))
    assert set(INTRADAY_SCANNERS_BY_KEY.keys()) == set(expected_keys)

    for meta in INTRADAY_SCANNERS:
        assert isinstance(meta, IntradayScannerMeta)
        assert meta.default is True
        assert DEFAULT_INTRADAY_SCANNER_SETTINGS[meta.key] is True
        assert 1 <= len(meta.label) <= 100
        assert 1 <= len(meta.description) <= 100
        assert len(meta.schedule) >= 1

    assert EDGE_DEPENDENT_SCANNER_KEYS == frozenset(
        {
            "market_macro_ddp",
            "intraday_watchlist_pipeline",
            "portfolio_risk_monitor",
            "push_engine",
        }
    )


def test_registry_is_pure_stdlib_leaf_module() -> None:
    """註冊表僅能匯入標準函式庫，不得依賴專案內部模組以免循環匯入。"""
    path = _CORE_ROOT / "database" / "intraday_scanner_registry.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "database",
        "services",
        "cogs",
        "market_analysis",
        "models",
        "ui",
        "risk_engine",
        "calibration",
        "config",
    }
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert not (imported_roots & forbidden_roots)


def test_database_package_reexports() -> None:
    """確認 database/__init__.py 完整重新匯出註冊表與 CRUD 函式。"""
    expected_exports = (
        "ALL_INTRADAY_SCANNER_KEYS",
        "DEFAULT_INTRADAY_SCANNER_SETTINGS",
        "EDGE_DEPENDENT_SCANNER_KEYS",
        "INTRADAY_SCANNERS",
        "INTRADAY_SCANNERS_BY_KEY",
        "IntradayScannerKey",
        "IntradayScannerMeta",
        "clear_intraday_scanner_settings_cache",
        "get_intraday_scanner_settings_many",
        "get_user_intraday_scanner_settings",
        "is_intraday_scanner_enabled",
        "set_all_user_intraday_scanner_settings",
        "set_user_intraday_scanner_setting",
        "set_user_intraday_scanner_settings_bulk",
    )
    for name in expected_exports:
        assert hasattr(database, name)
        assert name in database.__all__


# ---------------------------------------------------------------------------
# Persistence & Cache
# ---------------------------------------------------------------------------


def test_default_all_enabled_for_new_user(db_conn: Any) -> None:
    """未寫入任何資料的新使用者，全部 10 項掃描預設為 True。"""
    uid = 88001
    settings = get_user_intraday_scanner_settings(uid)
    assert len(settings) == 10
    for key in ALL_INTRADAY_SCANNER_KEYS:
        assert settings[key] is True
        assert is_intraday_scanner_enabled(uid, key) is True

    # 未知 key 防禦性預設為 True
    assert is_intraday_scanner_enabled(uid, "nonexistent_scanner") is True


def test_single_bulk_and_all_toggle_crud(db_conn: Any) -> None:
    """測試單筆更新、原子批次更新、一鍵全開/全關與未知 key 忽略。"""
    uid = 88002

    # 單筆關閉
    set_user_intraday_scanner_setting(uid, "vtr_monitor", False)
    assert is_intraday_scanner_enabled(uid, "vtr_monitor") is False
    assert is_intraday_scanner_enabled(uid, "push_engine") is True

    # 單筆未知 key 不寫入也不報錯
    set_user_intraday_scanner_setting(uid, "unknown_key", False)
    assert is_intraday_scanner_enabled(uid, "vtr_monitor") is False

    # 原子批次更新（含未知 key 會被忽略）
    set_user_intraday_scanner_settings_bulk(
        uid,
        {
            "vtr_monitor": True,
            "order_telemetry": False,
            "wti_oil_monitor": False,
            "bogus_key": False,
        },
    )
    settings = get_user_intraday_scanner_settings(uid)
    assert settings["vtr_monitor"] is True
    assert settings["order_telemetry"] is False
    assert settings["wti_oil_monitor"] is False
    assert "bogus_key" not in settings

    # 全為未知 key 的批次更新為 no-op
    set_user_intraday_scanner_settings_bulk(uid, {"bogus_key": False})

    # 一鍵全部關閉
    set_all_user_intraday_scanner_settings(uid, False)
    assert all(val is False for val in get_user_intraday_scanner_settings(uid).values())

    # 一鍵全部開啟
    set_all_user_intraday_scanner_settings(uid, True)
    assert all(val is True for val in get_user_intraday_scanner_settings(uid).values())


def test_batch_read_and_cache_hit_and_invalidation(db_conn: Any) -> None:
    """驗證快取命中、寫入失效、批次查詢去重與多使用者隔離。"""
    set_user_intraday_scanner_setting(101, "push_engine", False)
    set_user_intraday_scanner_setting(102, "hedge_monitor", False)

    # 首次讀取走 DB 並填充快取
    clear_intraday_scanner_settings_cache()
    batch = get_intraday_scanner_settings_many([101, 102, 101, 103])
    assert set(batch.keys()) == {101, 102, 103}
    assert batch[101]["push_engine"] is False
    assert batch[101]["hedge_monitor"] is True
    assert batch[102]["hedge_monitor"] is False
    assert all(v is True for v in batch[103].values())

    # 再次讀取必須命中快取，不再開啟 DB 連線
    with patch(
        "database.intraday_scanners.get_read_connection",
        side_effect=AssertionError("不應在快取命中時存取 DB"),
    ):
        assert is_intraday_scanner_enabled(101, "push_engine") is False
        cached_batch = get_intraday_scanner_settings_many([101, 102, 103])
        assert cached_batch[102]["hedge_monitor"] is False

    # 寫入單筆會失效該使用者快取（101 失效，102 仍可走快取）
    set_user_intraday_scanner_setting(101, "push_engine", True)
    assert is_intraday_scanner_enabled(101, "push_engine") is True


def test_db_read_error_falls_back_without_caching(db_conn: Any) -> None:
    """DB 讀取失敗時應回傳預設值且不寫入快取，下次恢復時可正確讀回。"""
    uid = 88003
    set_user_intraday_scanner_setting(uid, "wti_oil_monitor", False)
    clear_intraday_scanner_settings_cache(uid)

    with patch(
        "database.intraday_scanners.get_read_connection",
        side_effect=RuntimeError("read failed"),
    ):
        single = get_user_intraday_scanner_settings(uid)
        assert single == DEFAULT_INTRADAY_SCANNER_SETTINGS
        many = get_intraday_scanner_settings_many([uid])
        assert many[uid] == DEFAULT_INTRADAY_SCANNER_SETTINGS

    # 若失敗時沒寫入快取，恢復正常後應讀回實際的 False
    assert is_intraday_scanner_enabled(uid, "wti_oil_monitor") is False


def test_clean_db_resets_cache(db_conn: Any) -> None:
    """conftest.clean_db 清理資料表時須一併清除模組層級的掃描設定快取。"""
    from tests.conftest import clean_db

    set_user_intraday_scanner_setting(77701, "cc_close_scheduler", False)
    assert is_intraday_scanner_enabled(77701, "cc_close_scheduler") is False

    cleanup = inspect.unwrap(clean_db)(db_conn)
    next(cleanup)
    try:
        assert is_intraday_scanner_enabled(77701, "cc_close_scheduler") is True
    finally:
        cleanup.close()


# ---------------------------------------------------------------------------
# Async Gate Helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate_is_enabled_and_filter_users_preserves_order_and_dedup(
    db_conn: Any,
) -> None:
    """測試 is_scanner_enabled 與 filter_scanner_users 的去重及順序保留。"""
    set_user_intraday_scanner_setting(20, "market_macro_ddp", False)

    assert await is_scanner_enabled(10, "market_macro_ddp") is True
    assert await is_scanner_enabled(20, "market_macro_ddp") is False

    assert await filter_scanner_users([], "market_macro_ddp") == []
    filtered = await filter_scanner_users([30, 10, 20, 10, 30, 40], "market_macro_ddp")
    assert filtered == [30, 10, 40]


@pytest.mark.asyncio
async def test_should_skip_scanner_cycle_variants(db_conn: Any) -> None:
    """測試 should_skip_scanner_cycle 的空清單、全體預設載入、全關與混合作業。"""
    # 明確傳入空清單
    assert (
        await should_skip_scanner_cycle(
            "vtr_monitor", user_ids=[], skip_when_no_users=False
        )
        is False
    )
    assert (
        await should_skip_scanner_cycle(
            "vtr_monitor", user_ids=[], skip_when_no_users=True
        )
        is True
    )

    # 全部關閉 → 應略過
    set_user_intraday_scanner_setting(1, "vtr_monitor", False)
    set_user_intraday_scanner_setting(2, "vtr_monitor", False)
    assert await should_skip_scanner_cycle("vtr_monitor", user_ids=[1, 2]) is True

    # 至少一人開啟 → 不應略過
    set_user_intraday_scanner_setting(2, "vtr_monitor", True)
    assert await should_skip_scanner_cycle("vtr_monitor", user_ids=[1, 2]) is False

    # user_ids=None 時會自動呼叫 database.get_all_user_ids()
    with patch("database.get_all_user_ids", return_value=[1, 2]):
        assert await should_skip_scanner_cycle("vtr_monitor") is False

    set_user_intraday_scanner_setting(2, "vtr_monitor", False)
    with patch("database.get_all_user_ids", return_value=[1, 2]):
        assert await should_skip_scanner_cycle("vtr_monitor") is True

    with patch("database.get_all_user_ids", return_value=[]):
        assert (
            await should_skip_scanner_cycle("vtr_monitor", skip_when_no_users=True)
            is True
        )


@pytest.mark.asyncio
async def test_filter_edge_sync_users(db_conn: Any) -> None:
    """僅當使用者開啟至少一項 uses_edge 掃描時才需要同步 Edge 連線。"""
    assert await filter_edge_sync_users([]) == set()

    # UID 1：關掉全部 4 個 Edge 依賴掃描，但保留非 Edge 掃描 → 不需要 Edge
    set_user_intraday_scanner_settings_bulk(
        1, {k: False for k in EDGE_DEPENDENT_SCANNER_KEYS}
    )
    # UID 2：關掉其中 3 個，保留 push_engine → 仍需要 Edge
    set_user_intraday_scanner_settings_bulk(
        2,
        {
            "market_macro_ddp": False,
            "intraday_watchlist_pipeline": False,
            "portfolio_risk_monitor": False,
            "push_engine": True,
        },
    )
    # UID 3：未設定（預設全開）→ 需要 Edge
    result = await filter_edge_sync_users([1, 2, 3, 2])
    assert result == {2, 3}


def test_format_intraday_scanners_summary() -> None:
    """驗證 /settings 摘要文案（全開／全關／部分開啟）。"""
    all_on: dict[str, bool] = {k: True for k in ALL_INTRADAY_SCANNER_KEYS}
    assert format_intraday_scanners_summary(all_on) == "🟢 全開 (10/10)"

    all_off: dict[str, bool] = {k: False for k in ALL_INTRADAY_SCANNER_KEYS}
    assert format_intraday_scanners_summary(all_off) == "🔴 全部關閉 (0/10)"

    partial: dict[str, bool] = dict(all_on)
    partial["vtr_monitor"] = False
    partial["order_telemetry"] = False
    assert format_intraday_scanners_summary(partial) == "🟡 8/10 開啟（已關閉 2 項）"
