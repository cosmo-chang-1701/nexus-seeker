"""核心輪動決策服務：唯讀回答「此使用者現在需要什麼輪動、原因為何」。

不寫入資料庫、不推播、不佔用任何額度。任何來源讀不到或過期一律不給指令
（fail-closed）；`decide_core_rotation` 永不拋例外（`CancelledError` 除外）。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Callable, Literal, Optional

import market_time
from database.core_rotation_state import (
    load_latest_core_rotation,
    load_regime_intraday_c,
)
from database.escape_valve_state import load_escape_valve_state
from database.regime_close_daily import load_regime_closes
from database.user_settings import get_tactical_buffer_strict
from market_analysis.escape_valve import (
    COOLDOWN_DAYS_HY_OAS_RED,
    INITIAL_ESCAPE_VALVE_STATE,
    STATUS_INACTIVE,
    resolve_escape_valve_policy,
)
from market_analysis.hy_oas_throttle import HyOasState
from market_analysis.mdd_guard import STATE_NORMAL, STATE_RED, STATE_YELLOW
from market_analysis.push_engine.clock import (
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    is_within,
)
from market_analysis.regime_allocation import (
    BOXX_SYMBOL,
    AllocationTarget,
    ConfirmedRegime,
    LegInput,
    RegimeName,
    RotationPlan,
    allocation_target_key,
    confirm_critical_zone,
    confirm_regime,
    is_repeat_of_blocked_rotation,
    plan_core_rotation,
    resolve_action_regime,
    resolve_allocation_target,
    resolve_min_trade_usd,
)
from market_analysis.regime_profile import PROFILE_MODE_AUTO
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.escape_valve_service import get_escape_valve_entry_block
from services.hy_oas_service import get_hy_oas_state_strict
from services.mdd_guard_service import get_effective_mdd_view
from services.regime_profile_service import load_effective_inputs

logger = logging.getLogger(__name__)

DecisionStatus = Literal[
    "READY", "CC_BLOCKED", "NO_ACTION", "HOLD", "INSUFFICIENT_DATA"
]

# 報價年齡上限（秒），與允許的時鐘誤差（秒）
QUOTE_MAX_AGE_SECONDS = 900
_QUOTE_MAX_FUTURE_SECONDS = 60
_CLOSES_LIMIT = 400
_LEG_SYMBOLS = (BOXX_SYMBOL, "SPY", "QQQ")


@dataclass(frozen=True)
class RotationMarketContext:
    """全體使用者共用的單次市場輸入；`ok=False` 時不得據以行動。"""

    ok: bool
    reasons: tuple[str, ...]
    live_regime: Optional[RegimeName]
    spx_buffer_pct: Optional[float]
    confirmed: Optional[ConfirmedRegime]
    critical_zone: Optional[bool]
    latest_expected: Optional[date]
    now: datetime


@dataclass(frozen=True)
class CoreRotationDecision:
    """僅 `READY` 的 `plan` 含可執行指令；`HOLD`／`INSUFFICIENT_DATA` 不附計畫。"""

    status: DecisionStatus
    regime: Optional[RegimeName]
    target: Optional[AllocationTarget]
    target_key: Optional[str]
    plan: Optional[RotationPlan]
    reasons: tuple[str, ...]


def _hold(reason: str, regime: Optional[RegimeName] = None) -> CoreRotationDecision:
    return CoreRotationDecision("HOLD", regime, None, None, None, (reason,))


def _insufficient(
    *reasons: str, regime: Optional[RegimeName] = None
) -> CoreRotationDecision:
    return CoreRotationDecision(
        "INSUFFICIENT_DATA", regime, None, None, None, tuple(reasons)
    )


def _log_failure(what: str, error: Exception, user_id: Optional[int] = None) -> None:
    # 只記例外類型：例外訊息可能含淨值、現金或股數
    logger.warning(
        "[CoreRotation] %s失敗 (uid=%s): %s", what, user_id, type(error).__name__
    )


def _load_confirmation_sync(
    latest_expected: date,
) -> tuple[ConfirmedRegime, Optional[bool]]:
    closes = load_regime_closes(until=latest_expected, limit=_CLOSES_LIMIT)
    since = closes[0].trade_date if closes else latest_expected
    intraday_c = load_regime_intraday_c(since=since)
    is_trading_day = lru_cache(maxsize=None)(market_time.is_nyse_trading_day)
    confirmed = confirm_regime(
        closes,
        latest_expected=latest_expected,
        is_trading_day=is_trading_day,
        intraday_c_dates=intraday_c,
    )
    critical = confirm_critical_zone(
        closes, latest_expected=latest_expected, is_trading_day=is_trading_day
    )
    return confirmed, critical


async def load_rotation_market_context(
    *,
    live_regime: Optional[RegimeName],
    spx_buffer_pct: Optional[float],
    now: datetime,
) -> RotationMarketContext:
    """載入收盤體制確認與臨界區；`now` 須帶時區。任何例外回傳 `ok=False`。"""
    try:
        if now.utcoffset() is None:
            raise ValueError("now 缺時區")
        latest_expected = date.fromisoformat(
            market_time.get_last_completed_trading_date(now)
        )
        confirmed, critical = await asyncio.to_thread(
            _load_confirmation_sync, latest_expected
        )
    except Exception as e:
        _log_failure("體制收盤序列讀取", e)
        return RotationMarketContext(
            False,
            ("體制收盤序列讀取失敗",),
            live_regime,
            spx_buffer_pct,
            None,
            None,
            None,
            now,
        )
    return RotationMarketContext(
        True,
        (),
        live_regime,
        spx_buffer_pct,
        confirmed,
        critical,
        latest_expected,
        now,
    )


@dataclass(frozen=True)
class _ValveInputs:
    blocked: bool
    boxx_floor: Optional[float]
    core_refill: bool
    from_fault: bool


async def _load_valve(
    user_id: int, market: RotationMarketContext, hy_state: HyOasState
) -> _ValveInputs | CoreRotationDecision:
    block = await get_escape_valve_entry_block(user_id)
    if block is not None and block.read_failed:
        return _insufficient("逃生閥狀態未知")
    try:
        state = await asyncio.to_thread(load_escape_valve_state, user_id)
    except Exception as e:
        _log_failure("逃生閥狀態讀取", e, user_id)
        return _insufficient("逃生閥狀態未知")
    if state is not None and state.mdd_red_silence_days_remaining > 0:
        return _hold("MDD 紅燈清倉靜默期，由清倉卡處理")

    # 兩次讀取間狀態可能已轉為啟動，任一顯示啟動即視為啟動
    blocked = block is not None or (
        state is not None and state.status != STATUS_INACTIVE
    )
    if not blocked:
        return _ValveInputs(False, None, False, False)

    pct = market.spx_buffer_pct
    policy = resolve_escape_valve_policy(
        state if state is not None else INITIAL_ESCAPE_VALVE_STATE,
        # 逃生閥用小數，配置模組用百分比
        spx_buffer=None if pct is None else pct / 100.0,
        hy_tier=hy_state.effective_tier if hy_state.data_available else None,
        regime_requires_forced=market.live_regime != "A",
        in_first_limit_window=is_within(market.now, FIRST_ROUND_EXECUTION_WINDOW_ET),
    )
    from_fault = (
        state is not None
        and state.status != STATUS_INACTIVE
        and state.required_cooldown_days == COOLDOWN_DAYS_HY_OAS_RED
        and not state.triggered_by_hy_oas_red
    )
    return _ValveInputs(
        True, policy.boxx_floor, policy.allow_core_refill_spy_qqq, from_fault
    )


async def _load_entry_aggressive(
    user_id: int, latest_expected: Optional[date]
) -> Optional[bool]:
    try:
        mode, state, read_ok = await load_effective_inputs(user_id)
    except Exception as e:
        _log_failure("進場模式讀取", e, user_id)
        return None
    if not read_ok:
        return None
    if mode != PROFILE_MODE_AUTO or state is None:
        return False
    if latest_expected is None or state.last_observed_trade_date != latest_expected:
        return None
    return state.entry_profile == "AGGRESSIVE"


async def _load_tactical_buffer(user_id: int) -> Optional[bool]:
    try:
        return await asyncio.to_thread(get_tactical_buffer_strict, user_id)
    except Exception as e:
        _log_failure("戰術緩衝設定讀取", e, user_id)
        return None


def _finite(value: Optional[float]) -> Optional[float]:
    return value if value is not None and math.isfinite(value) else None


def _checked_legs(
    snapshot: AccountSnapshot, now_ts: float
) -> dict[str, LegInput] | str:
    """回傳三檔部位；任一缺值或報價過期回傳原因字串。"""
    if snapshot.rotation_legs is None:
        return "帳戶部位資料缺失"
    legs: dict[str, LegInput] = {}
    for symbol in _LEG_SYMBOLS:
        leg = snapshot.rotation_legs.get(symbol)
        if leg is None or leg.quantity is None or leg.price is None:
            return f"{symbol} 持股或報價缺失"
        if leg.price_time is None:
            return f"{symbol} 報價時間缺失"
        age = now_ts - leg.price_time
        if not -_QUOTE_MAX_FUTURE_SECONDS <= age <= QUOTE_MAX_AGE_SECONDS:
            return f"{symbol} 報價過期或時間異常"
        legs[symbol] = LegInput(symbol, leg.quantity, leg.price, leg.cc_locked_shares)
    return legs


async def _decide(
    bot: Any,
    user_id: int,
    market: RotationMarketContext,
    clock: Callable[[], datetime],
) -> CoreRotationDecision:
    if not market.ok or market.confirmed is None or market.latest_expected is None:
        return _insufficient(*(market.reasons or ("市場資料不可用",)))

    live = market.live_regime
    action = resolve_action_regime(market.confirmed, live)
    if action is None:
        if live in ("A", "B") and market.confirmed.fresh:
            return _hold("體制尚待收盤確認")
        return _insufficient("即時體制未知或收盤資料過期")

    today = market.now.astimezone(market_time.ny_tz).date()
    try:
        record = await asyncio.to_thread(load_latest_core_rotation, user_id)
    except Exception as e:
        _log_failure("輪動紀錄讀取", e, user_id)
        return _insufficient("輪動紀錄讀取失敗", regime=action)
    if record is not None and record.trade_date >= today:
        return _hold("今日已有輪動紀錄", action)

    try:
        view = await get_effective_mdd_view(user_id, today)
    except Exception as e:
        _log_failure("MDD 狀態讀取", e, user_id)
        return _hold("MDD 狀態讀取失敗", action)
    if view.state == STATE_RED:
        return _hold("MDD 紅燈鎖定中", action)
    if view.state not in (STATE_NORMAL, STATE_YELLOW):
        return _hold("MDD 狀態無法判讀", action)
    yellow = view.state == STATE_YELLOW

    hy_state, hy_ok = await get_hy_oas_state_strict()
    if not hy_ok:
        return _insufficient("HY OAS 狀態讀取失敗", regime=action)

    valve = await _load_valve(user_id, market, hy_state)
    if isinstance(valve, CoreRotationDecision):
        return replace(valve, regime=action)

    # 逃生閥啟動中一律不採積極模式（不得以個股優先出清核心）
    entry_aggressive = (
        False
        if valve.blocked
        else await _load_entry_aggressive(user_id, market.latest_expected)
    )
    tactical = await _load_tactical_buffer(user_id)

    target = resolve_allocation_target(
        regime=action,
        entry_aggressive=entry_aggressive,
        spx_buffer_pct=market.spx_buffer_pct,
        critical_zone=market.critical_zone,
        tactical_buffer=tactical,
        hy_available=hy_state.data_available,
        hy_tier=hy_state.effective_tier,
        hy_hysteresis_locked=hy_state.hysteresis_locked,
        valve_known=True,
        valve_blocked=valve.blocked,
        valve_boxx_floor=valve.boxx_floor,
        valve_core_refill=valve.core_refill,
        valve_from_fault=valve.from_fault,
    )
    if not target.ok:
        return _insufficient(*target.reasons, regime=action)

    try:
        snapshot = await load_account_snapshot(
            bot, user_id, need_rotation_legs=True, today=today
        )
    except Exception as e:
        _log_failure("帳戶快照讀取", e, user_id)
        return _insufficient("帳戶快照讀取失敗", regime=action)
    # 報價年齡以快照取得後的時鐘衡量
    now_ts = clock().timestamp()

    nav = _finite(snapshot.nav)
    cash = _finite(snapshot.cash)
    collateral = _finite(snapshot.short_put_collateral)
    if nav is None or nav <= 0 or cash is None:
        return _insufficient("帳戶淨值或現金缺失", regime=action)
    if collateral is None or collateral < 0:
        return _insufficient("Short Put 擔保金未知", regime=action)
    legs = _checked_legs(snapshot, now_ts)
    if isinstance(legs, str):
        return _insufficient(legs, regime=action)

    notes: list[str] = []
    if yellow:
        target = replace(target, allow_core_buy=False)
        notes.append("MDD 黃燈：暫停買進 SPY／QQQ")
    spendable = cash - collateral
    if spendable < 0:
        spendable = 0.0
        target = replace(target, allow_core_buy=False)
        notes.append("現金不足以覆蓋 Short Put 擔保金：暫停買進 SPY／QQQ")

    target_key = allocation_target_key(action, target)
    min_action = resolve_min_trade_usd(nav)
    if min_action is None:
        return CoreRotationDecision(
            "NO_ACTION",
            action,
            target,
            target_key,
            None,
            (*notes, *target.reasons, "最低行動金額無法計算"),
        )
    plan = plan_core_rotation(
        target,
        nav=nav,
        spendable_cash=spendable,
        boxx=legs[BOXX_SYMBOL],
        spy=legs["SPY"],
        qqq=legs["QQQ"],
        min_action_usd=min_action,
    )
    reasons = (*notes, *target.reasons, *plan.reasons)
    if not plan.ok:
        return _insufficient(*reasons, regime=action)

    # CLAIMED 紀錄可能從未送達，不得據以抑制後續提醒
    if (
        record is not None
        and record.status == "SENT"
        and is_repeat_of_blocked_rotation(
            previous_key=record.target_key,
            previous_blocked=record.blocked,
            current_key=target_key,
            plan=plan,
        )
    ):
        return CoreRotationDecision(
            "HOLD",
            action,
            target,
            target_key,
            None,
            (*reasons, "同一目標上次已提醒受阻，不重複發送"),
        )

    status: DecisionStatus = (
        "READY" if plan.orders else "CC_BLOCKED" if plan.cc_blocked else "NO_ACTION"
    )
    return CoreRotationDecision(status, action, target, target_key, plan, reasons)


def _now_et() -> datetime:
    return datetime.now(market_time.ny_tz)


async def decide_core_rotation(
    bot: Any,
    user_id: int,
    *,
    market: RotationMarketContext,
    clock: Callable[[], datetime] = _now_et,
) -> CoreRotationDecision:
    """單一使用者的輪動決策；`clock` 僅用於報價年齡（測試注入）。"""
    try:
        return await _decide(bot, user_id, market, clock)
    except Exception as e:
        _log_failure("輪動決策", e, user_id)
        return _insufficient("輪動決策發生非預期錯誤")
