"""體制參數組（基準／擴張）的唯讀服務：回答「目前生效哪一組、為什麼」。

不寫入任何資料、不拋例外。讀取失敗一律 fail-closed：新進場回基準版；
MDD 守門回 None，由呼叫端略過該使用者本次評估（不得拿基準版門檻代替，
否則擴張版持倉會被較緊的紅燈線誤判）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Optional

import config
from database.regime_profile_state import load_profile_state
from database.user_settings import get_regime_profile_mode_strict
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REASON_DEBOUNCING,
    REASON_GUARD_HOLD,
    REASON_REGIME_NOT_A,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
    RegimeRiskProfile,
    effective_entry_profile,
    explain_effective,
    guard_profile_of,
    reason_text,
)

logger = logging.getLogger(__name__)

PROFILE_MODE_DISPLAY: dict[str, str] = {
    PROFILE_MODE_LOCKED: "固定基準",
    PROFILE_MODE_AUTO: "自動擴張",
}


def _read_inputs(user_id: int) -> tuple[str, Optional[ProfileSelectorState], bool]:
    try:
        mode = get_regime_profile_mode_strict(user_id)
        state = load_profile_state(user_id)
    except Exception as e:
        logger.warning(f"讀取體制風控模式失敗 (uid={user_id}): {e}")
        return PROFILE_MODE_LOCKED, None, False
    return mode, state, True


async def load_effective_inputs(
    user_id: int,
) -> tuple[str, Optional[ProfileSelectorState], bool]:
    """回傳 (mode, state, read_ok)；任何讀取失敗回 (固定基準, None, False)。"""
    return await asyncio.to_thread(_read_inputs, user_id)


async def get_guard_profile(user_id: int) -> Optional[RegimeRiskProfile]:
    """MDD 守門使用的參數組。

    只看選擇器狀態（降檔遲滯期間，開關或模式已改回基準仍可能是擴張版）。
    查無列回基準版；讀取失敗回 None。
    """
    try:
        state = await asyncio.to_thread(load_profile_state, user_id)
    except Exception as e:
        logger.warning(f"讀取體制守門狀態失敗 (uid={user_id}): {e}")
        return None
    if state is None:
        return REGIME_PROFILE_CONSERVATIVE
    return guard_profile_of(state)


async def get_entry_profile(
    user_id: int,
    *,
    live_regime: Optional[str],
    live_unlock_full_cc: Optional[bool],
) -> RegimeRiskProfile:
    """新進場使用的參數組；開關關閉、無狀態或讀取失敗一律基準版。"""
    switch_enabled = config.regime_profile_auto_switch_enabled()
    if not switch_enabled:
        return REGIME_PROFILE_CONSERVATIVE
    mode, state, read_ok = await load_effective_inputs(user_id)
    if not read_ok or state is None:
        return REGIME_PROFILE_CONSERVATIVE
    return effective_entry_profile(
        state,
        switch_enabled=switch_enabled,
        mode=mode,
        live_regime=live_regime,
        live_unlock_full_cc=live_unlock_full_cc,
    )


def _held_entry_reason(state: ProfileSelectorState) -> str:
    """降檔遲滯的原因碼會蓋掉進場被擋的原因，這裡由其餘欄位還原。"""
    if state.upgrade_streak > 0:
        return reason_text(replace(state, reason_code=REASON_DEBOUNCING))
    if state.last_regime != "A":
        return reason_text(replace(state, reason_code=REASON_REGIME_NOT_A))
    return "進場條件未成立"


def describe_for_settings(user_id: int) -> str:
    """/settings 顯示用的一行說明（同步讀取）。"""
    mode, state, read_ok = _read_inputs(user_id)
    if not read_ok:
        return "設定：讀取失敗／目前生效：基準（原因：帳戶設定讀取失敗）"

    switch_enabled = config.regime_profile_auto_switch_enabled()
    name, reason = explain_effective(mode, switch_enabled, state)
    setting = PROFILE_MODE_DISPLAY.get(mode, PROFILE_MODE_DISPLAY[PROFILE_MODE_LOCKED])
    suffix = "（依最近一次收盤評估）"

    if name == "基準" and state is not None and state.guard_profile == "AGGRESSIVE":
        if reason == reason_text(replace(state, reason_code=REASON_GUARD_HOLD)):
            reason = _held_entry_reason(state)
        line = f"{abs(REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd) * 100:.1f}"
        return (
            f"設定：{setting}／進場：{name}（原因：{reason}）／"
            f"MDD 門檻：擴張（降檔遲滯，回撤回到 −{line}% 以上才換回）{suffix}"
        )
    return f"設定：{setting}／目前生效：{name}（原因：{reason}）{suffix}"
