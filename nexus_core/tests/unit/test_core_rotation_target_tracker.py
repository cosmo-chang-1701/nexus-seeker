"""單元測試：services/core_rotation_target_tracker.py 的目標追蹤。"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import pytest
from database.cache import _KV_CACHE_DEDUP_KEY_PREFIXES, get_kv_cache
from database.connection import execute_write_async
from services import core_rotation_target_tracker as tracker

UID = 990078
D1, D2, D3 = date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)
KEY = f"core_rotation_target_{UID}"


def _stored() -> dict[str, Any]:
    value = get_kv_cache(KEY)
    assert isinstance(value, dict)
    return value


async def test_change_and_change_back_sets_flag(db_conn: Any) -> None:
    await tracker.record_target_key(UID, D1, "A|core_first|0")
    await tracker.record_target_key(UID, D2, "B|core_first|0")
    await tracker.record_target_key(UID, D3, "A|core_first|0")
    assert await tracker.load_target_changed_since(UID, D1)
    assert not await tracker.load_target_changed_since(UID, D3)
    await tracker.record_target_key(UID, D3, None)
    assert _stored()["key"] == "A|core_first|0"


async def test_first_write_does_not_set_flag(db_conn: Any) -> None:
    await tracker.record_target_key(UID, D2, "k")
    await tracker.record_target_key(UID, D3, "k")
    assert get_kv_cache(KEY) == {
        "v": 1,
        "date": D3.isoformat(),
        "key": "k",
        "changed_on": None,
    }
    assert not await tracker.load_target_changed_since(UID, D1)


async def test_corrupt_value_is_false_with_warning(
    db_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    for raw in ("{", "[]", '{"v": 1, "date": "x", "key": "k", "changed_on": null}'):
        await execute_write_async(
            "INSERT OR REPLACE INTO kv_cache (key, value, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP)",
            (KEY, raw),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert not await tracker.load_target_changed_since(UID, D1)
        assert caplog.records
    await tracker.record_target_key(UID, D3, "k")
    assert _stored()["changed_on"] is None


async def test_read_failure_does_not_overwrite(
    db_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await tracker.record_target_key(UID, D1, "k")

    def _boom(key: str) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(tracker, "get_kv_cache_or_raise", _boom)
    assert not await tracker.load_target_changed_since(UID, D1)
    await tracker.record_target_key(UID, D2, "other")
    assert _stored()["key"] == "k"


def test_key_prefix_is_not_purged() -> None:
    for name in (tracker._TARGET_KEY_PREFIX, tracker._FUNDING_KEY_PREFIX):
        assert not any(name.startswith(p) for p in _KV_CACHE_DEDUP_KEY_PREFIXES)
