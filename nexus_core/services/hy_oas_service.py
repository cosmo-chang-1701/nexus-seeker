"""HY OAS 三段式曝險節流閥非同步協調服務。"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from datetime import date
from typing import Any, Optional

from database.hy_oas_state import load_hy_oas_state, save_hy_oas_state
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_NORMAL,
    HyOasObservation,
    HyOasState,
    evaluate_hy_oas_throttle,
)
from services.credit_spread_service import get_credit_spreads

logger = logging.getLogger(__name__)


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _parse_obs_date(raw: Any) -> Optional[date]:
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def observation_from_credit_spreads(
    credit_spreads: Optional[Mapping[str, Any]],
    vts_ratio: Optional[float] = None,
) -> HyOasObservation:
    """將信用利差字典安全解析為 HyOasObservation（無效值一律轉為 None）。"""
    hy_side = credit_spreads.get("hy") if isinstance(credit_spreads, Mapping) else None
    ig_side = credit_spreads.get("ig") if isinstance(credit_spreads, Mapping) else None

    hy_map = hy_side if isinstance(hy_side, Mapping) else {}
    ig_map = ig_side if isinstance(ig_side, Mapping) else {}

    return HyOasObservation(
        hy_oas=_finite_float(hy_map.get("bps")),
        hy_oas_1m=_finite_float(hy_map.get("change_1m_bps")),
        ig_oas=_finite_float(ig_map.get("bps")),
        ig_oas_1m=_finite_float(ig_map.get("change_1m_bps")),
        as_of_date=_parse_obs_date(hy_map.get("obs_date")),
        vts_ratio=_finite_float(vts_ratio),
    )


async def get_hy_oas_state_strict() -> tuple[HyOasState, bool]:
    """讀取 HY OAS 狀態與資料庫健康旗標；DB 異常或毀損時回傳 (不可用狀態, False)。

    查無資料列（全新安裝）回傳 (初始狀態, True)，讓狀態機可由首筆觀測啟動。
    """
    try:
        loaded = await asyncio.to_thread(load_hy_oas_state)
    except Exception as exc:
        logger.warning(f"[HyOas] 讀取資料庫狀態失敗，暫以警戒處理新進場: {exc}")
        return (HY_OAS_UNAVAILABLE_STATE, False)
    if loaded is None:
        return (INITIAL_HY_OAS_STATE, True)
    return (loaded, True)


async def get_hy_oas_state() -> HyOasState:
    """取得目前 HY OAS 節流閥狀態（永不拋例外）。"""
    state, _ = await get_hy_oas_state_strict()
    return state


async def refresh_and_evaluate_hy_oas(
    credit_spreads: Optional[Mapping[str, Any]] = None,
    vts_ratio: Optional[float] = None,
) -> HyOasState:
    """推進並持久化 HY OAS 節流閥狀態；任何例外皆攔截並安全降級，永不拋出。"""
    prev: HyOasState = HY_OAS_UNAVAILABLE_STATE
    try:
        prev, ok = await get_hy_oas_state_strict()
        if not ok:
            logger.warning(
                "[HyOas] 因讀取資料庫異常，略過本次狀態更新以避免覆寫持久化資料"
            )
            return prev

        spreads: Optional[Mapping[str, Any]] = credit_spreads
        if spreads is None:
            spreads = await get_credit_spreads()

        obs = observation_from_credit_spreads(spreads, vts_ratio=vts_ratio)
        next_state = evaluate_hy_oas_throttle(prev, obs)
        if next_state != prev:
            await save_hy_oas_state(next_state)
        return next_state
    except Exception as exc:
        logger.warning(f"[HyOas] 更新 HY OAS 節流閥狀態失敗: {exc}")
        # 任何例外路徑都不得回傳綠燈；已持久化的非綠燈狀態照原樣沿用
        if prev.effective_tier == TIER_NORMAL and not prev.hysteresis_locked:
            return HY_OAS_UNAVAILABLE_STATE
        return prev
