"""/x 面板與批次雷達共用的大盤 Gamma 體制狀態（A／B／C／未知）。"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import replace
from typing import Literal, Optional

from market_analysis import index_microstructure
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    HyOasState,
    HyOasTier,
    resolve_throttle_caps,
)
from market_analysis.index_microstructure import (
    CHAIN_ESTIMATE_PANEL,
    MarketRegimeInputs,
)
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.spx_flip_buffer import BufferResolution
from market_analysis.x_guards import (
    UNKNOWN_MACRO,
    MacroState,
    macro_state_from_decision,
)
from services import mdd_guard_service, regime_profile_service
from services.hy_oas_service import get_hy_oas_state
from services.regime_state_service import apply_live_regime_state

logger = logging.getLogger(__name__)

# 即時快照取不到時，沿用舊快照的年齡上限（PRE_CALIBRATION）
MACRO_STATE_LAST_GOOD_MAX_AGE_SECONDS: float = 600.0

# (快照, 取得當下的 time.monotonic())；只保存可路由出體制的快照
_last_good: Optional[tuple[MarketRegimeInputs, float]] = None


def reset_last_good() -> None:
    """清除沿用快照（測試用）。"""
    global _last_good
    _last_good = None


async def _fetch_inputs(timeout_s: float) -> Optional[MarketRegimeInputs]:
    try:
        inputs = await asyncio.wait_for(
            index_microstructure.get_market_regime_inputs(), timeout=timeout_s
        )
        if inputs is None:
            logger.warning("大盤體制輸入快照不可得")
        return inputs
    except Exception as e:
        logger.warning(f"取得大盤體制輸入失敗: {str(e) or type(e).__name__}")
        return None


def live_buffer(inputs: MarketRegimeInputs) -> Optional[BufferResolution]:
    """盤中路由用的緩衝。

    唯一來源是不帶資料時間的期權鏈估算時視為缺值（體制未知）：不得當成即時報價。
    """
    buffer = inputs.buffer
    if buffer is None or buffer.source != "SINGLE":
        return buffer
    name = buffer.panel_buffers[0][0]
    if name != CHAIN_ESTIMATE_PANEL:
        return buffer
    snap = dict(inputs.panels).get(name)
    if snap is not None and snap.spot_ts is not None:
        return buffer
    return replace(buffer, effective_buffer_pct=None, panel_buffers=(), source="NONE")


def _route(
    inputs: MarketRegimeInputs,
    *,
    rolling_30d_mdd: Optional[float] = None,
    mdd_level: Optional[str] = None,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> RegimeDecision:
    return route_regime(
        inputs.spy_spot,
        inputs.gamma_flip,
        inputs.vix,
        inputs.vts_ratio,
        None,
        rolling_30d_mdd=rolling_30d_mdd,
        mdd_level=mdd_level,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        buffer=live_buffer(inputs),
    )


async def _load_hy_oas() -> HyOasState:
    try:
        return await get_hy_oas_state()
    except Exception as e:
        logger.warning(f"讀取 HY OAS 節流閥狀態失敗: {e}")
        return INITIAL_HY_OAS_STATE


async def _load_guard_profile(user_id: int) -> Optional[RegimeRiskProfile]:
    try:
        return await regime_profile_service.get_guard_profile(user_id)
    except Exception as e:
        logger.warning(f"讀取守門參數組失敗 (uid={user_id}): {e}")
        return None


async def _load_mdd(user_id: int) -> tuple[Optional[str], Optional[float]]:
    """回傳 (燈號, 30 日滾動回撤)；讀取失敗或缺值為 None。"""
    try:
        view = await mdd_guard_service.get_effective_mdd_view(user_id)
    except Exception as e:
        logger.warning(f"讀取 MDD 狀態失敗 (uid={user_id}): {e}")
        return None, None
    dd = view.last_dd
    if dd is None or isinstance(dd, bool) or not math.isfinite(dd):
        return view.state, None
    return view.state, float(dd)


async def get_shared_macro_state(
    user_id: Optional[int] = None, timeout_s: float = 8.0
) -> MacroState:
    """以大盤體制快照路由體制，再套用收盤體制狀態。

    即時快照逾時／缺失／例外時沿用 600 秒內的舊快照並標示年齡，否則回未知。
    未給 user_id 或 MDD 未知時，Tier 1／通道 4 一律不放行。
    """
    global _last_good
    try:
        stale_age: Optional[float] = None
        inputs = await _fetch_inputs(timeout_s)
        if inputs is not None:
            if _route(inputs).regime != "UNKNOWN":
                _last_good = (inputs, time.monotonic())
        else:
            if _last_good is None:
                return UNKNOWN_MACRO
            stale_age = time.monotonic() - _last_good[1]
            if stale_age > MACRO_STATE_LAST_GOOD_MAX_AGE_SECONDS:
                return UNKNOWN_MACRO
            inputs = _last_good[0]

        hy_state = await _load_hy_oas()
        profile: Optional[RegimeRiskProfile] = None
        mdd_level: Optional[str] = None
        rolling_mdd: Optional[float] = None
        if user_id is not None:
            profile = await _load_guard_profile(user_id)
            if (
                profile is not None
                and resolve_throttle_caps(hy_state).allow_aggressive_mode is False
            ):
                profile = REGIME_PROFILE_CONSERVATIVE
            mdd_level, rolling_mdd = await _load_mdd(user_id)

        decision = _route(
            inputs,
            rolling_30d_mdd=rolling_mdd,
            mdd_level=mdd_level,
            guard_profile=(REGIME_PROFILE_CONSERVATIVE if profile is None else profile),
            hy_oas_tier=hy_state.effective_tier,
            hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
        )
        decision = await apply_live_regime_state(decision, vts_ratio=inputs.vts_ratio)
        risk_mode: Optional[Literal["CONSERVATIVE", "AGGRESSIVE"]] = None
        target_pct: Optional[float] = None
        if profile is not None:
            risk_mode = "AGGRESSIVE" if profile.name == "AGGRESSIVE" else "CONSERVATIVE"
            target_pct = abs(profile.mdd_design_target_dd) * 100.0
        return macro_state_from_decision(
            decision,
            vix=inputs.vix,
            vts_ratio=inputs.vts_ratio,
            risk_mode=risk_mode,
            mdd_design_target_pct=target_pct,
            mdd_known=rolling_mdd is not None,
            cc_open_blocked_known=False,
            stale_age_seconds=stale_age,
            hy_oas_state=(None if hy_state == INITIAL_HY_OAS_STATE else hy_state),
        )
    except Exception as e:
        logger.warning(f"取得大盤體制狀態失敗: {str(e) or type(e).__name__}")
        return UNKNOWN_MACRO
