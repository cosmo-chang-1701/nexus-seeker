"""使用者盤中背景掃描排程開關的 SQLite 持久化與每使用者 TTL 快取。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import threading
import time
from typing import Optional

from database.connection import (
    execute_write,
    execute_write_many,
    get_read_connection,
)
from database.intraday_scanner_registry import (
    ALL_INTRADAY_SCANNER_KEYS,
    DEFAULT_INTRADAY_SCANNER_SETTINGS,
    INTRADAY_SCANNERS_BY_KEY,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 每使用者設定快取（比照 database/notifications.py）
# ---------------------------------------------------------------------------
# 盤中掃描排程每 1~30 分鐘執行一次，同一使用者的設定在排程週期內極少變動。
# 本程序內任何寫入都會在 finally 立即失效該使用者快取；60 秒 TTL 僅涵蓋
# 藍綠部署期間多程序並存的極罕見情境。
_SETTINGS_CACHE_TTL_SECONDS = 60.0
_settings_cache: dict[int, tuple[float, dict[str, bool]]] = {}
_settings_cache_lock = threading.Lock()

_UPSERT_INTRA_SCANNER_SETTING_SQL = """
    INSERT INTO user_intraday_scanner_settings (user_id, scanner_key, enabled, updated_at)
    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
    ON CONFLICT(user_id, scanner_key) DO UPDATE SET
        enabled = excluded.enabled,
        updated_at = CURRENT_TIMESTAMP
"""


def clear_intraday_scanner_settings_cache(user_id: Optional[int] = None) -> None:
    """清除盤中掃描設定快取（`user_id` 為 None 時全部清除；測試與寫入路徑使用）。"""
    with _settings_cache_lock:
        if user_id is None:
            _settings_cache.clear()
        else:
            _settings_cache.pop(user_id, None)


def _cache_get(user_id: int) -> Optional[dict[str, bool]]:
    with _settings_cache_lock:
        hit = _settings_cache.get(user_id)
        if hit is None:
            return None
        expires_at, settings = hit
        if time.monotonic() >= expires_at:
            _settings_cache.pop(user_id, None)
            return None
        return settings.copy()


def _cache_put(user_id: int, settings: Mapping[str, bool]) -> None:
    with _settings_cache_lock:
        _settings_cache[user_id] = (
            time.monotonic() + _SETTINGS_CACHE_TTL_SECONDS,
            dict(settings),
        )


def _merge_rows(rows: Sequence[tuple[str, int]]) -> dict[str, bool]:
    settings = DEFAULT_INTRADAY_SCANNER_SETTINGS.copy()
    for scanner_key, val in rows:
        if scanner_key in settings:
            settings[scanner_key] = bool(val)
    return settings


def get_user_intraday_scanner_settings(user_id: int) -> dict[str, bool]:
    """取得使用者的所有盤中掃描排程開關（未設定者預設為 True）。"""
    cached = _cache_get(user_id)
    if cached is not None:
        return cached
    conn = None
    try:
        conn = get_read_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT scanner_key, enabled
            FROM user_intraday_scanner_settings
            WHERE user_id = ?
            """,
            (user_id,),
        )
        settings = _merge_rows(cursor.fetchall())
    except Exception as e:
        logger.error(f"讀取使用者盤中掃描設定失敗 (UID: {user_id}): {e}")
        # 讀取失敗不寫入快取，下次仍會重試
        return DEFAULT_INTRADAY_SCANNER_SETTINGS.copy()
    finally:
        if conn:
            conn.close()
    _cache_put(user_id, settings)
    return settings


def get_intraday_scanner_settings_many(
    user_ids: Sequence[int],
) -> dict[int, dict[str, bool]]:
    """以單一連線、單一 `IN (...)` 查詢批次取得多位使用者的盤中掃描設定並填入快取。"""
    result: dict[int, dict[str, bool]] = {}
    missing: list[int] = []
    for uid in dict.fromkeys(user_ids):
        cached = _cache_get(uid)
        if cached is not None:
            result[uid] = cached
        else:
            missing.append(uid)
    if not missing:
        return result
    conn = None
    try:
        conn = get_read_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" for _ in missing)
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cursor.execute(
            "SELECT user_id, scanner_key, enabled "
            "FROM user_intraday_scanner_settings "
            f"WHERE user_id IN ({placeholders})",
            missing,
        )
        rows_by_user: dict[int, list[tuple[str, int]]] = {uid: [] for uid in missing}
        for uid, key, val in cursor.fetchall():
            rows_by_user.setdefault(uid, []).append((key, val))
    except Exception as e:
        logger.error(f"批次讀取盤中掃描設定失敗: {e}")
        for uid in missing:
            result[uid] = DEFAULT_INTRADAY_SCANNER_SETTINGS.copy()
        return result
    finally:
        if conn:
            conn.close()
    for uid in missing:
        settings = _merge_rows(rows_by_user.get(uid, []))
        _cache_put(uid, settings)
        result[uid] = settings
    return result


def is_intraday_scanner_enabled(user_id: int, key: str) -> bool:
    """快速檢查特定盤中掃描排程是否開啟（未知 key 或未設定皆預設回傳 True）。"""
    if key not in INTRADAY_SCANNERS_BY_KEY:
        return True
    return get_user_intraday_scanner_settings(user_id).get(
        key, DEFAULT_INTRADAY_SCANNER_SETTINGS.get(key, True)
    )


def set_user_intraday_scanner_setting(user_id: int, key: str, enabled: bool) -> None:
    """新增或更新單一盤中掃描排程開關。"""
    if key not in INTRADAY_SCANNERS_BY_KEY:
        logger.warning(f"未知盤中掃描 key: {key}")
        return
    try:
        execute_write(
            _UPSERT_INTRA_SCANNER_SETTING_SQL,
            (user_id, key, 1 if enabled else 0),
        )
    except Exception as e:
        logger.error(f"儲存盤中掃描設定失敗 (UID: {user_id}, Key: {key}): {e}")
    finally:
        # 寫入完成後才失效，避免併發讀取重新快取舊值
        clear_intraday_scanner_settings_cache(user_id)


def set_user_intraday_scanner_settings_bulk(
    user_id: int, updates: Mapping[str, bool]
) -> None:
    """以單一交易原子批次更新多個盤中掃描開關（忽略未知 key）。"""
    rows: list[tuple[int, str, int]] = []
    for key, enabled in updates.items():
        if key not in INTRADAY_SCANNERS_BY_KEY:
            logger.warning(f"未知盤中掃描 key: {key}")
            continue
        rows.append((user_id, key, 1 if enabled else 0))
    if not rows:
        return
    try:
        execute_write_many([(_UPSERT_INTRA_SCANNER_SETTING_SQL, rows, True)])
    except Exception as e:
        logger.error(f"批次更新盤中掃描設定失敗 (UID: {user_id}): {e}")
    finally:
        clear_intraday_scanner_settings_cache(user_id)


def set_all_user_intraday_scanner_settings(user_id: int, enabled: bool) -> None:
    """一鍵開啟或關閉使用者的所有盤中掃描排程（單一原子交易）。"""
    val = 1 if enabled else 0
    try:
        execute_write_many(
            [
                (
                    _UPSERT_INTRA_SCANNER_SETTING_SQL,
                    [(user_id, key, val) for key in ALL_INTRADAY_SCANNER_KEYS],
                    True,
                )
            ]
        )
    except Exception as e:
        logger.error(f"一鍵更新所有盤中掃描設定失敗 (UID: {user_id}): {e}")
    finally:
        clear_intraday_scanner_settings_cache(user_id)
