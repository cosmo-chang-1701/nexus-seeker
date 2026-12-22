"""盤中背景掃描排程的非同步門控與使用者過濾輔助函式。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Optional

import database
from database.intraday_scanner_registry import (
    ALL_INTRADAY_SCANNER_KEYS,
    DEFAULT_INTRADAY_SCANNER_SETTINGS,
    EDGE_DEPENDENT_SCANNER_KEYS,
    IntradayScannerKey,
)
from database.intraday_scanners import (
    get_intraday_scanner_settings_many,
    is_intraday_scanner_enabled,
)


async def is_scanner_enabled(user_id: int, key: IntradayScannerKey) -> bool:
    """非同步檢查指定使用者的盤中掃描開關是否開啟。"""
    return await asyncio.to_thread(is_intraday_scanner_enabled, user_id, key)


async def filter_scanner_users(
    user_ids: Sequence[int], key: IntradayScannerKey
) -> list[int]:
    """依序去重並過濾出已開啟指定盤中掃描的使用者 ID 清單。"""
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        return []
    settings_by_user = await asyncio.to_thread(
        get_intraday_scanner_settings_many, unique_ids
    )
    default_val = DEFAULT_INTRADAY_SCANNER_SETTINGS.get(key, True)
    return [
        uid for uid in unique_ids if settings_by_user.get(uid, {}).get(key, default_val)
    ]


async def should_skip_scanner_cycle(
    key: IntradayScannerKey,
    user_ids: Optional[Sequence[int]] = None,
    *,
    skip_when_no_users: bool = False,
) -> bool:
    """判斷本輪盤中掃描排程是否應略過（所有相關使用者皆已關閉時回傳 True）。

    當 `user_ids` 為 None 時自動載入全體使用者；若最終使用者清單為空，
    依 `skip_when_no_users` 決定是否略過。
    """
    resolved_ids: Sequence[int]
    if user_ids is None:
        raw_ids = await asyncio.to_thread(database.get_all_user_ids)
        resolved_ids = list(raw_ids)
    else:
        resolved_ids = user_ids

    if not resolved_ids:
        return skip_when_no_users

    enabled_users = await filter_scanner_users(resolved_ids, key)
    return len(enabled_users) == 0


async def filter_edge_sync_users(user_ids: Sequence[int]) -> set[int]:
    """篩選出至少開啟任一依賴邊緣連線（Edge）之盤中掃描的使用者集合。"""
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        return set()
    settings_by_user = await asyncio.to_thread(
        get_intraday_scanner_settings_many, unique_ids
    )
    return {
        uid
        for uid in unique_ids
        if any(
            settings_by_user.get(uid, {}).get(
                key, DEFAULT_INTRADAY_SCANNER_SETTINGS.get(key, True)
            )
            for key in EDGE_DEPENDENT_SCANNER_KEYS
        )
    }


def format_intraday_scanners_summary(settings: Mapping[str, bool]) -> str:
    """產生供 `/settings` 面板使用的盤中背景掃描開關摘要字串。"""
    total = len(ALL_INTRADAY_SCANNER_KEYS)
    enabled_count = sum(
        1
        for key in ALL_INTRADAY_SCANNER_KEYS
        if settings.get(key, DEFAULT_INTRADAY_SCANNER_SETTINGS.get(key, True))
    )
    if enabled_count == total:
        return f"🟢 全開 ({enabled_count}/{total})"
    if enabled_count == 0:
        return f"🔴 全部關閉 (0/{total})"
    disabled_count = total - enabled_count
    return f"🟡 {enabled_count}/{total} 開啟（已關閉 {disabled_count} 項）"
