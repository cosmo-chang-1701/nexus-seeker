"""極端防禦逃生閥服務：收盤評估、狀態變化通知與新倉封鎖查詢。

收盤評估由 `mdd_guard_service.run_mdd_eod_job` 於最後呼叫（僅交易日）。狀態先存檔再
推播；推播失敗不重送（新倉封鎖仍依存檔狀態生效）。任何讀取失敗都不得衍生賣出建議：
狀態讀取例外時不評估也不寫入，封鎖查詢則一律視為封鎖。
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping, Optional

from cogs.embed_builders.alert_embeds.escape_valve_alerts import (
    CARD_EVENTS,
    create_escape_valve_embed,
    neutral_header,
)
from database.escape_valve_state import (
    enroll_escape_valve_user,
    is_escape_valve_enrolled,
    list_escape_valve_user_ids,
    load_escape_valve_state,
    save_escape_valve_state,
)
from database.mdd_guard_state import load_mdd_state
from database.regime_profile_state import load_profile_state
from database.user_settings import get_all_user_ids
from market_analysis.escape_valve import (
    EVENT_P0_RED_CLEAR,
    EVENT_P0_REVERT,
    FAIL_CLOSED_ESCAPE_VALVE_STATE,
    INITIAL_ESCAPE_VALVE_STATE,
    NEAR_LIMIT_DD_AGGRESSIVE,
    NEAR_LIMIT_DD_CONSERVATIVE,
    STATUS_INACTIVE,
    EscapeValveObservation,
    EscapeValveState,
    evaluate_escape_valve_eod,
    resolve_escape_valve_policy,
)
from market_analysis.hy_oas_throttle import TIER_SYSTEMIC, HyOasState
from market_analysis.hy_oas_window import hy_oas_not_making_5d_high
from market_analysis.mdd_guard import INITIAL_MDD_STATE, MDD_EPS
from market_analysis.regime_profile import guard_profile_of
from services import mdd_guard_service as mdd
from services.credit_spread_service import load_hy_oas_window
from services.hy_oas_service import get_hy_oas_state_strict
from services.notification_dispatcher import notify

logger = logging.getLogger(__name__)

_READ_FAILED_REASON = "逃生閥狀態讀取失敗，暫停新倉"
_STATE_MISSING_REASON = "逃生閥狀態遺失，暫停新倉（下次收盤評估重建）"
_HY_READ_FAILED_REASON = "HY OAS 狀態讀取失敗，暫停新倉"
_HY_SYSTEMIC_REASON = "HY OAS 系統性紅燈，暫停新倉"
_MDD_READ_FAILED_REASON = "30D 回撤狀態讀取失敗，暫停新倉"


@dataclass(frozen=True)
class EscapeValveBlock:
    """新倉封鎖；`read_failed` 表示封鎖來自資料讀取失敗而非風控判定。"""

    reason: str
    read_failed: bool


@dataclass(frozen=True)
class _MarketInputs:
    """全體使用者共用的單日市場輸入。"""

    hy_state: HyOasState
    not_making_5d_high: Optional[bool]
    regime: Optional[str]
    spx_buffer: Optional[float]
    vts: Optional[float]


# ---------------------------------------------------------------------------
# 收盤評估
# ---------------------------------------------------------------------------


async def _collect_user_ids(holders: list[int], tracked: list[int]) -> list[int]:
    enrolled: list[int] = []
    try:
        enrolled = await asyncio.to_thread(list_escape_valve_user_ids)
    except Exception as e:
        logger.error(f"[EscapeValve] 納入名單讀取失敗，僅評估其他來源: {e}")
    everyone: list[int] = await asyncio.to_thread(get_all_user_ids)
    others = set(holders) | set(tracked) | set(enrolled)
    if not everyone and others:
        # get_all_user_ids() 讀取失敗時回傳空清單
        logger.error("[EscapeValve] 全體使用者清單為空（可能讀取失敗）")
    return sorted(others | set(everyone))


async def _market_inputs(
    trading_date: date,
    hy_state: HyOasState,
    observation: Optional[mdd._RegimeObservation],
) -> _MarketInputs:
    if observation is None:
        observation = await mdd._observe_regime(
            hy_oas_tier=hy_state.effective_tier,
            hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
        )
    window = await load_hy_oas_window(trading_date)
    pct = observation.spx_buffer_pct
    return _MarketInputs(
        hy_state=hy_state,
        not_making_5d_high=(
            None if window is None else hy_oas_not_making_5d_high(window)
        ),
        regime=observation.regime,
        spx_buffer=None if pct is None else pct / 100.0,
        vts=observation.vts_ratio,
    )


async def _load_context(user_id: int, trading_date: date) -> mdd.MddEodContext:
    """MDD 迴圈未涵蓋的使用者：以相同來源自行讀取。"""
    try:
        reading = await asyncio.to_thread(mdd._eod_reading_sync, user_id, trading_date)
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} NAV 快照讀取失敗: {e}")
        reading = None
    guard_mode = None
    try:
        selector = await mdd._load_judgement_selector(user_id)
        if selector is not None:
            guard_mode = guard_profile_of(selector).name
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} 守門參數組讀取失敗: {e}")
    try:
        state = await asyncio.to_thread(load_mdd_state, user_id) or INITIAL_MDD_STATE
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} MDD 狀態讀取失敗: {e}")
        # 鎖定與否未知：紅燈旗標不重新武裝
        return mdd.MddEodContext(guard_mode, reading, None, True)
    return mdd.mdd_context_of(guard_mode, reading, state, trading_date)


def _is_corrupt_row(error: Exception) -> bool:
    if isinstance(error, sqlite3.OperationalError):
        return mdd._is_utf8_decode_error(error)
    return isinstance(error, ValueError)


async def _load_starting_state(
    user_id: int,
) -> Optional[tuple[EscapeValveState, bool, bool]]:
    """回傳（起始狀態, 是否已存檔, 是否已納入）；DB 例外回 None（不評估、不寫入）。"""
    try:
        enrolled = await asyncio.to_thread(is_escape_valve_enrolled, user_id)
    except Exception as e:
        logger.error(f"[EscapeValve] uid={user_id} 納入名單讀取失敗，略過: {e}")
        return None
    try:
        state = await asyncio.to_thread(load_escape_valve_state, user_id)
    except Exception as e:
        if not _is_corrupt_row(e):
            logger.error(f"[EscapeValve] uid={user_id} 狀態讀取失敗，略過: {e}")
            return None
        logger.error(f"[EscapeValve] uid={user_id} 狀態列毀損，以失敗安全狀態重建: {e}")
        return FAIL_CLOSED_ESCAPE_VALVE_STATE, False, enrolled
    if state is not None:
        return state, True, enrolled
    if enrolled:
        logger.error(f"[EscapeValve] uid={user_id} 狀態列遺失，以失敗安全狀態重建")
        return FAIL_CLOSED_ESCAPE_VALVE_STATE, False, enrolled
    return INITIAL_ESCAPE_VALVE_STATE, False, enrolled


async def _notify_events(
    bot: Any,
    user_id: int,
    trading_date: date,
    state: EscapeValveState,
    events: tuple[str, ...],
    red_today: Optional[bool],
    market: _MarketInputs,
) -> None:
    header = resolve_escape_valve_policy(
        state,
        spx_buffer=market.spx_buffer,
        hy_tier=(
            market.hy_state.effective_tier if market.hy_state.data_available else None
        ),
        regime_requires_forced=market.regime != "A",
        in_first_limit_window=False,
    ).header_prefix
    header = neutral_header(state.mdd_red_silence_days_remaining, header)
    for event in events:
        if event not in CARD_EVENTS:
            continue
        # 守門紅燈當日已有清倉卡
        if red_today is True and event in (EVENT_P0_RED_CLEAR, EVENT_P0_REVERT):
            continue
        dedup = f"escape_valve_{event}_{user_id}_{trading_date:%Y%m%d}"
        try:
            await notify(
                bot,
                user_id,
                "risk_portfolio_downside",
                embed=create_escape_valve_embed(event, header),
                dedup_key=dedup,
            )
        except Exception as e:
            logger.error(f"[EscapeValve] uid={user_id} {event} 推播失敗: {e}")


async def _evaluate_user(
    bot: Any,
    user_id: int,
    trading_date: date,
    context: Optional[mdd.MddEodContext],
    market: _MarketInputs,
) -> None:
    start = await _load_starting_state(user_id)
    if start is None:
        return
    prev, stored, enrolled = start
    if context is None:
        context = await _load_context(user_id, trading_date)
    reading = context.reading
    flat = (
        await mdd._is_account_flat(user_id, trading_date) if reading is None else None
    )
    hy = market.hy_state
    state, events = evaluate_escape_valve_eod(
        prev,
        EscapeValveObservation(
            trade_date=trading_date,
            guard_mode=context.guard_mode,
            rolling_30d_mdd=None if reading is None else reading.dd,
            hy_tier=hy.effective_tier if hy.data_available else None,
            hy_oas_locked=hy.hysteresis_locked if hy.data_available else None,
            hy_oas_not_making_5d_high=market.not_making_5d_high,
            spx_buffer=market.spx_buffer,
            vts=market.vts,
            account_flat=flat,
            mdd_guard_red_today=context.red_today,
            mdd_guard_locked=context.locked,
        ),
    )
    if not stored or state != prev:
        await save_escape_valve_state(user_id, state)
    if not enrolled:
        try:
            await enroll_escape_valve_user(user_id)
        except Exception as e:
            # 狀態已存檔，下次評估補納入；不得因此漏掉本次通知
            logger.error(f"[EscapeValve] uid={user_id} 納入名單寫入失敗: {e}")
    if events:
        await _notify_events(
            bot, user_id, trading_date, state, events, context.red_today, market
        )


async def run_escape_valve_eod(
    bot: Any,
    trading_date: date,
    *,
    holders: list[int],
    tracked: list[int],
    contexts: Mapping[int, mdd.MddEodContext],
    hy_state: HyOasState,
    observation: Optional[mdd._RegimeObservation] = None,
) -> None:
    """每個交易日收盤評估所有使用者的逃生閥（依 `last_eval_date` 冪等）。"""
    user_ids = await _collect_user_ids(holders, tracked)
    if not user_ids:
        return
    market = await _market_inputs(trading_date, hy_state, observation)
    for uid in user_ids:
        try:
            await _evaluate_user(bot, uid, trading_date, contexts.get(uid), market)
        except Exception as e:
            logger.error(f"[EscapeValve] 收盤評估 uid={uid} 失敗: {e}")


# ---------------------------------------------------------------------------
# 新倉封鎖查詢
# ---------------------------------------------------------------------------


def _state_block_sync(
    user_id: int,
) -> tuple[Optional[EscapeValveState], Optional[EscapeValveBlock]]:
    state = load_escape_valve_state(user_id)
    if state is None:
        if is_escape_valve_enrolled(user_id):
            return None, EscapeValveBlock(_STATE_MISSING_REASON, True)
        return None, None
    if state.status == STATUS_INACTIVE and state.mdd_red_silence_days_remaining <= 0:
        return state, None
    header = resolve_escape_valve_policy(
        state,
        spx_buffer=None,
        hy_tier=None,
        regime_requires_forced=True,
        in_first_limit_window=False,
    ).header_prefix
    header = neutral_header(state.mdd_red_silence_days_remaining, header)
    return state, EscapeValveBlock(header, False)


def _near_limit_block_sync(user_id: int) -> Optional[EscapeValveBlock]:
    """以最近一次存檔的 30D 回撤比對逼近上限；缺值不封鎖，讀取例外往外拋。"""
    stored = load_mdd_state(user_id)
    if stored is None or stored.last_dd is None or not math.isfinite(stored.last_dd):
        return None
    selector = load_profile_state(user_id)
    aggressive = (
        selector is not None and guard_profile_of(selector).name == "AGGRESSIVE"
    )
    line = NEAR_LIMIT_DD_AGGRESSIVE if aggressive else NEAR_LIMIT_DD_CONSERVATIVE
    if stored.last_dd > line + MDD_EPS:
        return None
    return EscapeValveBlock(
        f"30D 回撤 {stored.last_dd * 100:.2f}% 已達逼近上限 {line * 100:.1f}%，暫停新倉",
        False,
    )


async def get_escape_valve_entry_block(user_id: int) -> Optional[EscapeValveBlock]:
    """新倉是否被逃生閥封鎖；None 表示放行。永不拋例外。"""
    try:
        state, block = await asyncio.to_thread(_state_block_sync, user_id)
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} 狀態讀取失敗，視為封鎖: {e}")
        return EscapeValveBlock(_READ_FAILED_REASON, True)
    if block is not None:
        return block

    # INACTIVE 只反映上一次收盤，另以目前的 HY 與存檔回撤複查
    try:
        hy_state, hy_ok = await get_hy_oas_state_strict()
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} HY OAS 狀態讀取失敗: {e}")
        return EscapeValveBlock(_HY_READ_FAILED_REASON, True)
    if not hy_ok:
        return EscapeValveBlock(_HY_READ_FAILED_REASON, True)
    if hy_state.effective_tier == TIER_SYSTEMIC:
        return EscapeValveBlock(_HY_SYSTEMIC_REASON, False)
    # 逼近上限已觸發過（解除武裝）時不重複以回撤封鎖
    if state is not None and not state.near_limit_armed:
        return None
    try:
        return await asyncio.to_thread(_near_limit_block_sync, user_id)
    except Exception as e:
        logger.warning(f"[EscapeValve] uid={user_id} 回撤狀態讀取失敗: {e}")
        return EscapeValveBlock(_MDD_READ_FAILED_REASON, True)
