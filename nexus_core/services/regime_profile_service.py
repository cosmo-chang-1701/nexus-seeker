"""體制參數組（基準／擴張）的唯讀服務：回答「目前生效哪一組、為什麼」。

不寫入任何資料、不拋例外。讀取失敗一律 fail-closed：新進場回基準版；
（HY OAS 讀取失敗時守門沿用持久化參數組，不收緊清倉線。）
MDD 守門回 None（不區分暫時性錯誤與狀態列毀損），由呼叫端處理。暫時性錯誤不得
拿基準版門檻代替（擴張版持倉會被較緊的紅燈線誤判）。`mdd_guard_service` 的燈號
判定自行讀取狀態以區分兩者：僅狀態列毀損時改以基準版門檻判定。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Optional

from database.hy_oas_state import load_hy_oas_state
from database.regime_profile_state import load_profile_state
from database.user_settings import get_regime_profile_mode_strict
from market_analysis.hy_oas_throttle import (
    RECOVERY_REQUIRED_DAYS,
    TIER_NORMAL,
    effective_throttle_tier,
    resolve_throttle_caps,
    tier_badge,
)
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REASON_DEBOUNCING,
    REASON_GUARD_HOLD,
    REASON_HY_CAUTION_CARRY,
    REASON_HY_OAS_LOCKED,
    REASON_REGIME_NOT_A,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
    RegimeRiskProfile,
    effective_entry_profile,
    explain_effective,
    guard_profile_of,
    reason_text,
)

from services.hy_oas_service import get_hy_oas_state_strict

logger = logging.getLogger(__name__)

PROFILE_MODE_DISPLAY: dict[str, str] = {
    PROFILE_MODE_LOCKED: "固定基準",
    PROFILE_MODE_AUTO: "自動擴張",
}


class _StateReadFailed(tuple[str, None, bool]):
    """讀取失敗回傳值的標記：失敗的是狀態列本身（守門不需重讀）。"""


def _read_inputs(user_id: int) -> tuple[str, Optional[ProfileSelectorState], bool]:
    try:
        mode = get_regime_profile_mode_strict(user_id)
    except Exception as e:
        logger.warning(f"讀取體制風控模式失敗 (uid={user_id}): {e}")
        return PROFILE_MODE_LOCKED, None, False
    try:
        state = load_profile_state(user_id)
    except Exception as e:
        logger.warning(f"讀取體制參數組狀態列失敗 (uid={user_id}): {e}")
        return _StateReadFailed((PROFILE_MODE_LOCKED, None, False))
    return mode, state, True


async def load_effective_inputs(
    user_id: int,
) -> tuple[str, Optional[ProfileSelectorState], bool]:
    """回傳 (mode, state, read_ok)；任何讀取失敗回 (固定基準, None, False)。"""
    return await asyncio.to_thread(_read_inputs, user_id)


async def get_guard_profile(
    user_id: int,
    *,
    inputs: Optional[tuple[str, Optional[ProfileSelectorState], bool]] = None,
) -> Optional[RegimeRiskProfile]:
    """MDD 守門使用的參數組。

    只看選擇器狀態（降檔遲滯期間，模式已改回固定基準仍可能是擴張版）。
    查無列回基準版；任何讀取失敗（含狀態列毀損）回 None，是否以基準版代替由
    呼叫端決定。HY OAS 讀取失敗時回持久化的守門參數組：收緊清倉線等同產生賣出建議。

    inputs: 呼叫端已由 `load_effective_inputs` 讀好的結果，可免重讀狀態列；
    其中僅模式讀取失敗時，狀態列尚未讀過，仍在此自行讀取。
    """
    if isinstance(inputs, _StateReadFailed):
        return None
    if inputs is not None and inputs[2]:
        state = inputs[1]
    else:
        try:
            state = await asyncio.to_thread(load_profile_state, user_id)
        except Exception as e:
            logger.warning(f"讀取體制守門狀態失敗 (uid={user_id}): {e}")
            return None
    if state is None:
        return REGIME_PROFILE_CONSERVATIVE
    hy_state, hy_ok = await get_hy_oas_state_strict()
    if not hy_ok:
        return guard_profile_of(state)
    if not resolve_throttle_caps(hy_state).allow_aggressive_mode:
        return REGIME_PROFILE_CONSERVATIVE
    return guard_profile_of(state)


async def get_entry_profile(
    user_id: int,
    *,
    live_regime: Optional[str],
    live_unlock_aggressive_equity: Optional[bool] = None,
    live_unlock_full_cc: Optional[bool] = None,
    inputs: Optional[tuple[str, Optional[ProfileSelectorState], bool]] = None,
) -> RegimeRiskProfile:
    """新進場使用的參數組；固定基準、無狀態或讀取失敗一律基準版。

    inputs: 呼叫端已由 `load_effective_inputs` 讀好的結果，可免重讀。
    """
    hy_state, hy_ok = await get_hy_oas_state_strict()
    if not hy_ok:
        return REGIME_PROFILE_CONSERVATIVE
    if inputs is None:
        inputs = await load_effective_inputs(user_id)
    mode, state, read_ok = inputs
    if not read_ok or state is None:
        return REGIME_PROFILE_CONSERVATIVE
    return effective_entry_profile(
        state,
        mode=mode,
        live_regime=live_regime,
        live_unlock_aggressive_equity=live_unlock_aggressive_equity,
        live_unlock_full_cc=live_unlock_full_cc,
        hy_oas_tier=hy_state.effective_tier,
        hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
    )


def mode_target_label(profile: Optional[RegimeRiskProfile]) -> str:
    """回傳目前參數組的 MDD 設計目標文字（10.0%／16.0%）。"""
    resolved = (
        REGIME_PROFILE_AGGRESSIVE
        if profile is not None and profile.name == "AGGRESSIVE"
        else REGIME_PROFILE_CONSERVATIVE
    )
    mode = "積極" if resolved.name == "AGGRESSIVE" else "保守"
    return f"{mode} MDD ≤ {abs(resolved.mdd_design_target_dd) * 100:.1f}%"


def _held_entry_reason(state: ProfileSelectorState) -> str:
    """降檔遲滯的原因碼會蓋掉進場被擋的原因，這裡由其餘欄位還原。"""
    if state.upgrade_streak > 0:
        return reason_text(replace(state, reason_code=REASON_DEBOUNCING))
    if state.last_regime != "A":
        return reason_text(replace(state, reason_code=REASON_REGIME_NOT_A))
    return "進場條件未成立"


_HY_READ_FAILED_NOTE = "｜HY OAS 節流狀態讀取失敗（安全降級基準）"


def _hy_oas_settings_note(user_id: int) -> str:
    """同步讀取 HY OAS 狀態，僅於黃燈（警戒降速）以上、遲滯鎖定或讀取失敗時附加說明。"""
    try:
        hy_state = load_hy_oas_state()
    except Exception as e:
        logger.warning(f"讀取 HY OAS 節流狀態失敗 (uid={user_id}): {e}")
        return _HY_READ_FAILED_NOTE
    if hy_state is None:
        return ""
    eff_tier = effective_throttle_tier(
        hy_state.effective_tier, hy_state.hysteresis_locked
    )
    if eff_tier == TIER_NORMAL:
        return ""
    countdown = (
        f"（非對稱恢復倒數 {hy_state.recovery_streak_days}/{RECOVERY_REQUIRED_DAYS} 日）"
        if hy_state.hysteresis_locked
        else ""
    )
    return f"｜HY OAS 節流：{tier_badge(eff_tier)}{countdown}"


def describe_for_settings(user_id: int) -> str:
    """/settings 顯示用的一行說明（同步讀取）。"""
    mode, state, read_ok = _read_inputs(user_id)
    if not read_ok:
        return "設定：讀取失敗／目前生效：基準（原因：帳戶設定讀取失敗）"

    name, reason = explain_effective(mode, state)
    setting = PROFILE_MODE_DISPLAY.get(mode, PROFILE_MODE_DISPLAY[PROFILE_MODE_LOCKED])
    suffix = "（依最近一次收盤評估）"
    hy_note = _hy_oas_settings_note(user_id)

    if hy_note and mode == PROFILE_MODE_AUTO and state is not None:
        # HY OAS 節流中新進場用基準版，不得沿用收盤狀態顯示「擴張」
        name = "基準"
        reason = (
            "HY OAS 節流狀態讀取失敗"
            if hy_note == _HY_READ_FAILED_NOTE
            else reason_text(replace(state, reason_code=REASON_HY_OAS_LOCKED))
        )

    # MDD 燈號與清倉以持久化的 guard_profile 判定，HY OAS 節流中仍須如實顯示
    if name == "基準" and state is not None and state.guard_profile == "AGGRESSIVE":
        if reason == reason_text(replace(state, reason_code=REASON_GUARD_HOLD)):
            reason = _held_entry_reason(state)
        line = f"{abs(REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd) * 100:.1f}"
        hold_note = (
            "沿用收盤參數組"
            if mode == PROFILE_MODE_AUTO
            and state.reason_code in (REASON_HY_OAS_LOCKED, REASON_HY_CAUTION_CARRY)
            else f"降檔遲滯，回撤回到 −{line}% 以上才換回"
        )
        return (
            f"設定：{setting}／進場：{name}（原因：{reason}）／"
            f"MDD 門檻：擴張（{hold_note}）{suffix}{hy_note}"
        )
    return f"設定：{setting}／目前生效：{name}（原因：{reason}）{suffix}{hy_note}"
