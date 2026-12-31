"""DDP 推播的 SSOT 進場狀態鎖（唯讀、永不拋例外）。

狀態來源為 MDD 守門、極端防禦逃生閥與大盤體制路由；不以持倉 BOXX 比例推論。
任何讀取失敗一律視為鎖定。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Optional

from market_analysis import ddp_rules as rules
from services import escape_valve_service, macro_state_service, mdd_guard_service

logger = logging.getLogger(__name__)

REASON_MDD_RED = "MDD 紅燈清倉靜默期"
REASON_MDD_READ_FAILED = "MDD 狀態讀取失敗"
REASON_VALVE_READ_FAILED = "逃生閥狀態讀取失敗"
REASON_REGIME_C = "大盤體制 C"
REASON_REGIME_UNKNOWN = "大盤體制未知"

_REGIME_UNKNOWN = "UNKNOWN"


async def get_account_entry_lock(user_id: int) -> rules.DdpEntryLock:
    """帳戶層封鎖（MDD 紅燈、逃生閥）；不含大盤體制。"""
    blocked = False
    unknown = False
    reasons: list[str] = []

    try:
        if await mdd_guard_service.is_red_lockout_active(user_id):
            blocked = True
            # 紅燈查詢讀取失敗時同樣回 True，另讀一次狀態以區分
            try:
                await mdd_guard_service.get_effective_mdd_view(user_id)
                reasons.append(REASON_MDD_RED)
            except Exception as e:
                logger.warning(f"[DdpLock] uid={user_id} MDD 狀態讀取失敗: {e}")
                unknown = True
                reasons.append(REASON_MDD_READ_FAILED)
    except Exception as e:
        logger.warning(f"[DdpLock] uid={user_id} MDD 紅燈查詢失敗: {e}")
        blocked = unknown = True
        reasons.append(REASON_MDD_READ_FAILED)

    try:
        block = await escape_valve_service.get_escape_valve_entry_block(user_id)
        if block is not None:
            blocked = True
            unknown = unknown or bool(block.read_failed)
            reasons.append(f"逃生閥：{block.reason}")
    except Exception as e:
        logger.warning(f"[DdpLock] uid={user_id} 逃生閥查詢失敗: {e}")
        blocked = unknown = True
        reasons.append(REASON_VALVE_READ_FAILED)

    return rules.DdpEntryLock(
        account_blocked=blocked, unknown=unknown, reasons=tuple(reasons)
    )


async def get_ddp_regime() -> str:
    """大盤體制（A／B／C／UNKNOWN）；例外時為 UNKNOWN。"""
    try:
        state = await macro_state_service.get_shared_macro_state()
        return str(state.regime)
    except Exception as e:
        logger.warning(f"[DdpLock] 大盤體制讀取失敗: {e}")
        return _REGIME_UNKNOWN


def apply_regime(lock: rules.DdpEntryLock, regime: str) -> rules.DdpEntryLock:
    """把大盤體制併入帳戶層鎖；A／B 放行，C 封鎖，其他值視為未知。"""
    if regime in ("A", "B"):
        return lock
    if regime == "C":
        return replace(lock, regime_c=True, reasons=(*lock.reasons, REASON_REGIME_C))
    return replace(lock, unknown=True, reasons=(*lock.reasons, REASON_REGIME_UNKNOWN))


async def get_ddp_entry_lock(
    user_id: int, *, regime: Optional[str] = None
) -> rules.DdpEntryLock:
    """完整進場狀態鎖；呼叫端已查過體制時以 regime 傳入。"""
    lock = await get_account_entry_lock(user_id)
    return apply_regime(lock, regime if regime is not None else await get_ddp_regime())
