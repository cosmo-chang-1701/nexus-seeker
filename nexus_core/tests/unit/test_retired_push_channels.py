"""單元測試：已下線推播頻道（v104）不得殘留於註冊表、別名、預設情境與使用者設定。"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from database.core import get_migrations
from database.migrations import v104_remove_retired_push_channels as mig
from database.migrations import v106_retire_legacy_watchlist_channels as mig106
from database.notification_channels import (
    ALL_NOTIFICATION_KEYS,
    CHANNELS_BY_KEY,
    DEFAULT_NOTIFICATION_SETTINGS,
    NOTIFICATION_KEY_VALUES,
    PRESET_PROFILES,
    TRADING_MODULES,
)
from database.notifications import LEGACY_KEY_ALIASES

RETIRED_CHANNEL_KEYS = (
    "heartbeat_symbol_deep",
    "alpha_option_scan",
    "alpha_polymarket",
    "briefing_weekly_vtr",
    "vtr_virtual_trades",
)
RETIRED_ALIAS_KEYS = (
    "weekly_vtr_report",
    "polymarket_whale_alert",
    "polymarket_prob_shift_alert",
)
ALL_RETIRED = RETIRED_CHANNEL_KEYS + RETIRED_ALIAS_KEYS


@pytest.mark.parametrize("key", RETIRED_CHANNEL_KEYS)
def test_retired_keys_absent_from_registry(key: str) -> None:
    assert key not in ALL_NOTIFICATION_KEYS
    assert key not in NOTIFICATION_KEY_VALUES
    assert key not in CHANNELS_BY_KEY
    assert key not in DEFAULT_NOTIFICATION_SETTINGS


@pytest.mark.parametrize("key", RETIRED_CHANNEL_KEYS)
def test_retired_keys_absent_from_presets_and_ui_modules(key: str) -> None:
    for name, profile in PRESET_PROFILES.items():
        assert key not in profile, name
    for module in TRADING_MODULES.values():
        assert key not in module["items"]


@pytest.mark.parametrize("key", ALL_RETIRED)
def test_retired_keys_absent_from_aliases(key: str) -> None:
    assert key not in LEGACY_KEY_ALIASES
    assert key not in LEGACY_KEY_ALIASES.values()


def test_alias_targets_are_live_channels() -> None:
    """is_notification_enabled 對未知 key 回傳 True：任何別名都必須落在現行頻道上。"""
    for alias, target in LEGACY_KEY_ALIASES.items():
        assert target in CHANNELS_BY_KEY, (alias, target)


def test_alpha_market_signals_stays_and_is_ddp_only() -> None:
    assert "alpha_market_signals" in ALL_NOTIFICATION_KEYS
    label = TRADING_MODULES["intel_intraday"]["items"]["alpha_market_signals"]
    assert "DDP" in label
    assert "廉價期權" not in label
    # 仍保留的別名，其目標頻道仍存在
    for alias in ("ddp_alert", "volatility_alert", "radar_alpha_signals"):
        assert LEGACY_KEY_ALIASES[alias] == "alpha_market_signals"


def test_v104_exports_contract_attributes() -> None:
    assert mig.version == 104
    assert isinstance(mig.description, str) and mig.description
    assert (
        isinstance(mig.sql, str) and "DELETE FROM user_notification_settings" in mig.sql
    )
    assert any(m["version"] == 104 for m in get_migrations())


def test_v104_sql_freezes_all_eight_literals() -> None:
    for key in ALL_RETIRED:
        assert f"'{key}'" in mig.sql, key


def test_v104_deletes_retired_rows_and_keeps_others(db_conn: Any) -> None:
    cursor: sqlite3.Cursor = db_conn.cursor()
    kept = [
        (8401, "alpha_market_signals", 0),
        (8401, "telemetry_orders", 1),
        (8401, "alpha_wti_oil", 0),
        (8402, "alpha_market_signals", 1),
        (8402, "ddp_alert", 0),
    ]
    retired = [(8401, key, 0) for key in ALL_RETIRED] + [
        (8402, key, 1) for key in ALL_RETIRED
    ]
    cursor.executemany(
        "INSERT OR REPLACE INTO user_notification_settings VALUES (?, ?, ?)",
        kept + retired,
    )
    db_conn.commit()

    cursor.executescript(mig.sql)
    db_conn.commit()

    cursor.execute(
        "SELECT user_id, notification_key, enabled FROM user_notification_settings "
        "WHERE user_id IN (8401, 8402) ORDER BY user_id, notification_key"
    )
    assert cursor.fetchall() == sorted(kept, key=lambda r: (r[0], r[1]))


# ---------------------------------------------------------------- v106 退役自選標的頻道

V106_RETIRED_KEYS = (
    "advisory_entry_signal",
    "alpha_price_volume_watch",
    "alpha_wall_break",
)
V106_PRESERVED_KEYS = (
    "defense_gamma_fragility",
    "alpha_market_signals",
    "push_engine_p0_risk",
    "push_engine_p1_entry",
    "push_engine_p2_watch",
)


@pytest.mark.parametrize("key", V106_RETIRED_KEYS)
def test_v106_retired_keys_absent_everywhere(key: str) -> None:
    assert key not in ALL_NOTIFICATION_KEYS
    assert key not in NOTIFICATION_KEY_VALUES
    assert key not in CHANNELS_BY_KEY
    assert key not in DEFAULT_NOTIFICATION_SETTINGS
    assert key not in LEGACY_KEY_ALIASES
    assert key not in LEGACY_KEY_ALIASES.values()
    for name, profile in PRESET_PROFILES.items():
        assert key not in profile, name
    for module in TRADING_MODULES.values():
        assert key not in module["items"]


def test_v106_registry_has_25_keys_and_keeps_preserved() -> None:
    assert len(ALL_NOTIFICATION_KEYS) == 25
    for key in V106_PRESERVED_KEYS:
        assert key in ALL_NOTIFICATION_KEYS, key


def test_v106_exports_contract_attributes() -> None:
    assert mig106.version == 106
    assert isinstance(mig106.description, str) and mig106.description
    assert "DELETE FROM user_notification_settings" in mig106.sql
    assert "DROP" not in mig106.sql.upper()
    assert any(m["version"] == 106 for m in get_migrations())
    for key in V106_RETIRED_KEYS:
        assert f"'{key}'" in mig106.sql, key


def test_v106_deletes_retired_rows_and_keeps_others(db_conn: Any) -> None:
    cursor: sqlite3.Cursor = db_conn.cursor()
    kept = [(8601, key, 0) for key in V106_PRESERVED_KEYS] + [
        (8602, key, 1) for key in V106_PRESERVED_KEYS
    ]
    retired = [(8601, key, 0) for key in V106_RETIRED_KEYS] + [
        (8602, key, 1) for key in V106_RETIRED_KEYS
    ]
    cursor.executemany(
        "INSERT OR REPLACE INTO user_notification_settings VALUES (?, ?, ?)",
        kept + retired,
    )
    db_conn.commit()

    cursor.executescript(mig106.sql)
    db_conn.commit()

    cursor.execute(
        "SELECT user_id, notification_key, enabled FROM user_notification_settings "
        "WHERE user_id IN (8601, 8602) ORDER BY user_id, notification_key"
    )
    assert cursor.fetchall() == sorted(kept, key=lambda r: (r[0], r[1]))
