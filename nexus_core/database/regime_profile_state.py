"""regime_profile_state（體制參數組選擇器狀態）的讀寫。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from database.connection import execute_write_async, get_read_connection
from market_analysis.regime_profile import ProfileName, ProfileSelectorState


def _parse_profile_name(raw: object) -> ProfileName:
    if raw == "CONSERVATIVE":
        return "CONSERVATIVE"
    if raw == "AGGRESSIVE":
        return "AGGRESSIVE"
    raise ValueError(f"未知的參數組名稱: {raw!r}")


def load_profile_state(user_id: int) -> Optional[ProfileSelectorState]:
    """查無列回傳 None；資料毀損拋 ValueError（呼叫端 fail-closed）。

    DB 例外直接拋出，不得當成「查無列」。
    """
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT entry_profile, guard_profile, upgrade_streak, "
            "last_observed_trade_date, reason_code, last_regime "
            "FROM regime_profile_state WHERE user_id = ?",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    entry, guard, streak, last_date, reason, regime = row
    if not isinstance(streak, int) or streak < 0:
        raise ValueError(f"upgrade_streak 值異常: {streak!r}")
    if last_date is not None and not isinstance(last_date, str):
        raise ValueError(f"last_observed_trade_date 值異常: {last_date!r}")
    if not isinstance(reason, str):
        raise ValueError(f"reason_code 值異常: {reason!r}")
    if regime is not None and not isinstance(regime, str):
        raise ValueError(f"last_regime 值異常: {regime!r}")
    return ProfileSelectorState(
        entry_profile=_parse_profile_name(entry),
        guard_profile=_parse_profile_name(guard),
        upgrade_streak=streak,
        last_observed_trade_date=(
            None if last_date is None else date.fromisoformat(last_date)
        ),
        reason_code=reason,
        last_regime=regime,
    )


async def save_profile_state(user_id: int, state: ProfileSelectorState) -> None:
    last = state.last_observed_trade_date
    await execute_write_async(
        "INSERT OR REPLACE INTO regime_profile_state (user_id, entry_profile, "
        "guard_profile, upgrade_streak, last_observed_trade_date, reason_code, "
        "last_regime, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (
            user_id,
            state.entry_profile,
            state.guard_profile,
            state.upgrade_streak,
            None if last is None else last.isoformat(),
            state.reason_code,
            state.last_regime,
        ),
    )


def list_profile_state_user_ids() -> list[int]:
    """有選擇器狀態的使用者 ID；DB 例外直接拋出，不回空清單。"""
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM regime_profile_state ORDER BY user_id")
        rows = cur.fetchall()
    finally:
        conn.close()
    return [int(r[0]) for r in rows]
