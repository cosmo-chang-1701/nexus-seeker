"""核心輪動決策服務：唯讀回答「此使用者現在需要什麼輪動、原因為何」。

不寫入資料庫、不推播、不佔用任何額度。任何來源讀不到或過期一律不給指令
（fail-closed）；`decide_core_rotation` 永不拋例外（`CancelledError` 除外）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Callable, Literal, Optional

import market_time
from database.core_rotation_state import (
    CoreRotationRecord,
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
from market_analysis.mdd_guard import (
    STATE_NORMAL,
    STATE_RED,
    STATE_YELLOW,
    MddView,
    trading_days_between,
)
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
    RotationOrder,
    RotationPlan,
    allocation_target_key,
    confirm_critical_zone,
    confirm_regime,
    is_ignored_rotation,
    is_repeat_of_blocked_rotation,
    plan_boxx_sweep,
    plan_core_rotation,
    resolve_action_regime,
    resolve_allocation_target,
    resolve_min_trade_usd,
    rotation_plan_violations,
    sellable_shares,
)
from market_analysis.regime_profile import PROFILE_MODE_AUTO
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.escape_valve_service import get_escape_valve_entry_block
from services.hy_oas_service import get_hy_oas_state_strict
from services.mdd_guard_service import (
    get_effective_mdd_view,
    has_eod_reading,
    is_account_flat_strict,
    last_ok_snapshot_date,
)
from services.regime_profile_service import load_effective_inputs

logger = logging.getLogger(__name__)

DecisionStatus = Literal[
    "READY", "CC_BLOCKED", "NO_ACTION", "HOLD", "INSUFFICIENT_DATA"
]

# 報價年齡上限（秒），與允許的時鐘誤差（秒）
QUOTE_MAX_AGE_SECONDS = 900
_QUOTE_MAX_FUTURE_SECONDS = 60
# HY 資料常態落後 1 個交易日，債市假日又逢漏抓時最多 3 日
HY_MAX_LAG_TRADING_DAYS = 3
MDD_MAX_LAG_TRADING_DAYS = 1
# 超過此日曆天數直接視為過期，避免逐日計數
_STALE_CALENDAR_DAYS = 14
_PLAN_JSON_VERSION = 2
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
class DecisionAccount:
    """決策當下的帳戶輸入，僅供組卡片使用；不得寫入日誌。"""

    quantities: dict[str, float]
    prices: dict[str, float]
    locked_shares: dict[str, Optional[float]]
    nav: float
    cash: float
    short_put_collateral: float


@dataclass(frozen=True)
class CoreRotationDecision:
    """僅 `READY` 的 `plan` 含可執行指令；`HOLD`／`INSUFFICIENT_DATA` 不附計畫。

    `collateral_gap_usd` 為 None 代表未計算（提早結束的決策），不是無缺口。
    `sweep` 僅在 `NO_ACTION` 時可能有值。`previous_trade_date` 為上次已送出
    輪動卡的交易日。
    """

    status: DecisionStatus
    regime: Optional[RegimeName]
    target: Optional[AllocationTarget]
    target_key: Optional[str]
    plan: Optional[RotationPlan]
    reasons: tuple[str, ...]
    plan_json: Optional[str] = None
    collateral_gap_usd: Optional[float] = None
    sweep: Optional[RotationOrder] = None
    account: Optional[DecisionAccount] = field(default=None, repr=False)
    previous_trade_date: Optional[date] = None


@dataclass(frozen=True)
class ParsedPlan:
    """`plan_json` 內容：出卡當時的持股、可賣股數與指令方向。

    `sellable`／`blocked` 為 None 代表舊版（v1）紀錄，沒有該資訊。
    """

    quantities: dict[str, float]
    orders: frozenset[tuple[str, str]]
    sellable: Optional[dict[str, Optional[int]]] = None
    blocked: Optional[frozenset[str]] = None


def _held_quantities(legs: dict[str, LegInput]) -> dict[str, float]:
    quantities: dict[str, float] = {}
    for symbol in _LEG_SYMBOLS:
        quantity = legs[symbol].quantity
        if quantity is None:
            raise ValueError("持股缺值")
        quantities[symbol] = quantity
    return quantities


def _dump_plan_json(legs: dict[str, LegInput], plan: RotationPlan) -> str:
    # 只存持股、可賣股數與指令；不得含淨值、現金或價格
    return json.dumps(
        {
            "v": _PLAN_JSON_VERSION,
            "quantities": _held_quantities(legs),
            "sellable": {s: sellable_shares(legs[s]) for s in _LEG_SYMBOLS},
            "blocked": [symbol for symbol, _ in plan.cc_blocked],
            "orders": [
                {"symbol": o.symbol, "side": o.side, "shares": o.shares}
                for o in plan.orders
            ],
        },
        allow_nan=False,
    )


def parse_plan_json(raw: Optional[str]) -> Optional[ParsedPlan]:
    """嚴格解析 `plan_json`；版本不符、缺代號或任何值異常一律回 None，不拋例外。"""
    try:
        if raw is None:
            return None
        data = json.loads(raw)
        version = data["v"]
        # bool 是 int 的子類，須另外排除
        if isinstance(version, bool) or version not in (1, _PLAN_JSON_VERSION):
            return None
        quantities: dict[str, float] = {}
        for symbol in _LEG_SYMBOLS:
            value = data["quantities"][symbol]
            # 空頭腿為負數，屬合法值
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                return None
            quantities[symbol] = float(value)
        if not isinstance(data["orders"], list):
            return None
        orders: set[tuple[str, str]] = set()
        for order in data["orders"]:
            symbol, side, shares = order["symbol"], order["side"], order["shares"]
            if symbol not in _LEG_SYMBOLS or side not in ("BUY", "SELL"):
                return None
            if isinstance(shares, bool) or not isinstance(shares, int) or shares <= 0:
                return None
            orders.add((symbol, side))
        sellable: Optional[dict[str, Optional[int]]] = None
        blocked: Optional[frozenset[str]] = None
        if version == _PLAN_JSON_VERSION:
            sellable = {}
            for symbol in _LEG_SYMBOLS:
                count = data["sellable"][symbol]
                if count is not None and (
                    isinstance(count, bool) or not isinstance(count, int) or count < 0
                ):
                    return None
                sellable[symbol] = count
            names = data["blocked"]
            if not isinstance(names, list) or any(n not in _LEG_SYMBOLS for n in names):
                return None
            blocked = frozenset(names)
    except Exception:
        return None
    return ParsedPlan(quantities, frozenset(orders), sellable, blocked)


def _load_previous_plan(record: CoreRotationRecord) -> Optional[ParsedPlan]:
    previous = parse_plan_json(record.plan_json)
    if previous is None:
        logger.warning(
            "[CoreRotation] 上次輪動紀錄無法解析 (uid=%s, date=%s)",
            record.user_id,
            record.trade_date,
        )
    return previous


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


def _lag_trading_days(day: date, latest_expected: date) -> int:
    is_trading_day = lru_cache(maxsize=None)(market_time.is_nyse_trading_day)
    return trading_days_between(day, latest_expected, is_trading_day)


async def _is_current(
    day: Optional[date], *, today: date, latest_expected: date, max_lag: int
) -> bool:
    """`day` 已知、不在未來，且落後最新應有資料日不超過 `max_lag` 個交易日。"""
    if day is None or day > today:
        return False
    if (latest_expected - day).days > _STALE_CALENDAR_DAYS:
        return False
    lag = await asyncio.to_thread(_lag_trading_days, day, latest_expected)
    return lag <= max_lag


async def _mdd_usable(
    user_id: int, view: MddView, *, today: date, latest_expected: date
) -> bool:
    """回撤狀態是否出自近期的真實讀值；讀取失敗直接拋出。

    收盤任務沒有讀值時仍會推進評估日並沿用舊 `last_dd`，故另查快照與該日讀值。
    只有現金（或現金等價物）的帳戶從不評估，確認零部位才放行。
    """
    eval_day = view.last_eval_trade_date
    snapshot_day = await last_ok_snapshot_date(user_id, today)
    if (
        view.last_dd is not None
        and math.isfinite(view.last_dd)
        and eval_day is not None
        and await _is_current(
            eval_day,
            today=today,
            latest_expected=latest_expected,
            max_lag=MDD_MAX_LAG_TRADING_DAYS,
        )
        and await _is_current(
            snapshot_day,
            today=today,
            latest_expected=latest_expected,
            max_lag=MDD_MAX_LAG_TRADING_DAYS,
        )
        and await has_eod_reading(user_id, eval_day)
    ):
        return True
    return await is_account_flat_strict(user_id, today) is True


def _is_ignored(
    record: CoreRotationRecord,
    target_key: str,
    legs: dict[str, LegInput],
    plan: RotationPlan,
    *,
    confirmed_since: Optional[date],
    target_changed_since: bool,
) -> bool:
    previous = _load_previous_plan(record)
    return is_ignored_rotation(
        previous_key=record.target_key,
        previous_date=record.trade_date,
        previous_quantities=None if previous is None else previous.quantities,
        previous_orders=None if previous is None else previous.orders,
        current_key=target_key,
        current_quantities=_held_quantities(legs),
        current_orders={(o.symbol, o.side) for o in plan.orders},
        confirmed_since=confirmed_since,
        target_changed_since=target_changed_since,
    )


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


def _is_blocked_repeat(
    record: CoreRotationRecord,
    target_key: str,
    legs: dict[str, LegInput],
    plan: RotationPlan,
) -> bool:
    if not record.blocked:
        return False
    previous = _load_previous_plan(record)
    return is_repeat_of_blocked_rotation(
        previous_key=record.target_key,
        previous_blocked=record.blocked,
        previous_quantities=None if previous is None else previous.quantities,
        previous_orders=None if previous is None else previous.orders,
        previous_sellable=None if previous is None else previous.sellable,
        previous_cc_blocked=None if previous is None else previous.blocked,
        current_key=target_key,
        current_quantities=_held_quantities(legs),
        current_sellable={s: sellable_shares(legs[s]) for s in _LEG_SYMBOLS},
        plan=plan,
    )


def _decision_account(
    legs: dict[str, LegInput], *, nav: float, cash: float, collateral: float
) -> DecisionAccount:
    prices: dict[str, float] = {}
    for symbol in _LEG_SYMBOLS:
        price = legs[symbol].price
        if price is None:
            raise ValueError("報價缺值")
        prices[symbol] = price
    return DecisionAccount(
        quantities=_held_quantities(legs),
        prices=prices,
        locked_shares={s: legs[s].locked_shares for s in _LEG_SYMBOLS},
        nav=nav,
        cash=cash,
        short_put_collateral=collateral,
    )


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
    target_changed_since: bool,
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
        return _insufficient("MDD 狀態讀取失敗", regime=action)
    if view.state == STATE_RED:
        return _hold("MDD 紅燈鎖定中", action)
    if view.state not in (STATE_NORMAL, STATE_YELLOW):
        return _hold("MDD 狀態無法判讀", action)
    yellow = view.state == STATE_YELLOW
    try:
        usable = await _mdd_usable(
            user_id, view, today=today, latest_expected=market.latest_expected
        )
    except Exception as e:
        _log_failure("回撤讀值讀取", e, user_id)
        return _insufficient("回撤讀值讀取失敗", regime=action)
    if not usable:
        return _insufficient("回撤資料未評估或已過期", regime=action)

    hy_state, hy_ok = await get_hy_oas_state_strict()
    if not hy_ok:
        return _insufficient("HY OAS 狀態讀取失敗", regime=action)
    if not await _is_current(
        hy_state.last_fred_date,
        today=today,
        latest_expected=market.latest_expected,
        max_lag=HY_MAX_LAG_TRADING_DAYS,
    ):
        return _insufficient("HY OAS 資料未觀測或已過期", regime=action)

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
    # 擔保現金計入 BOXX 下限，但永遠不得用於買進
    spendable = max(0.0, cash - collateral)
    locked_cash = min(cash, collateral)
    collateral_gap = max(0.0, collateral - cash)
    if collateral_gap > 0:
        target = replace(target, allow_core_buy=False)
        notes.append("現金不足以覆蓋 Short Put 擔保金：暫停買進 SPY／QQQ")

    target_key = allocation_target_key(action, target)
    min_action = resolve_min_trade_usd(nav)
    if min_action is None:
        return _insufficient(
            *notes, *target.reasons, "最低行動金額無法計算", regime=action
        )
    plan = plan_core_rotation(
        target,
        nav=nav,
        spendable_cash=spendable,
        locked_cash=locked_cash,
        boxx=legs[BOXX_SYMBOL],
        spy=legs["SPY"],
        qqq=legs["QQQ"],
        min_action_usd=min_action,
    )
    reasons = (*notes, *target.reasons, *plan.reasons)
    if not plan.ok:
        return _insufficient(*reasons, regime=action)
    sweep = plan_boxx_sweep(
        target,
        nav=nav,
        spendable_cash=spendable,
        locked_cash=locked_cash,
        boxx=legs[BOXX_SYMBOL],
        min_action_usd=min_action,
    )
    # 補買單僅在無其他動作時採用，但同樣須通過安全檢查
    if plan.orders or plan.cc_blocked:
        sweep = None
    violations = rotation_plan_violations(
        plan if sweep is None else replace(plan, orders=(sweep,)),
        boxx=legs[BOXX_SYMBOL],
        spy=legs["SPY"],
        qqq=legs["QQQ"],
        spendable_cash=spendable,
    )
    if violations:
        logger.error(
            "[CoreRotation] 輪動單未通過安全檢查 (uid=%s): %s",
            user_id,
            "；".join(violations),
        )
        # 不帶 plan.reasons：其中含股數
        return _insufficient(
            *notes, *target.reasons, "輪動單未通過安全檢查", regime=action
        )

    def _held(reason: str) -> CoreRotationDecision:
        return CoreRotationDecision(
            "HOLD",
            action,
            target,
            target_key,
            None,
            (*reasons, reason),
            collateral_gap_usd=collateral_gap,
            previous_trade_date=None if sent is None else sent.trade_date,
        )

    confirmed_since = market.confirmed.since
    # CLAIMED 紀錄可能從未送達，不得據以抑制後續提醒
    sent = record if record is not None and record.status == "SENT" else None
    if (
        sent is not None
        and not target_changed_since
        and (confirmed_since is None or sent.trade_date >= confirmed_since)
        and _is_blocked_repeat(sent, target_key, legs, plan)
    ):
        return _held("同一目標上次已提醒受阻，不重複發送")

    status: DecisionStatus = (
        "READY" if plan.orders else "CC_BLOCKED" if plan.cc_blocked else "NO_ACTION"
    )
    actionable = status in ("READY", "CC_BLOCKED")
    # 上次受阻、現已解除者須重送，故只比對未受阻的卡片
    if (
        actionable
        and sent is not None
        and not sent.blocked
        and _is_ignored(
            sent,
            target_key,
            legs,
            plan,
            confirmed_since=confirmed_since,
            target_changed_since=target_changed_since,
        )
    ):
        return _held("同一目標的輪動卡已送出且持股未變，不重複發送")

    return CoreRotationDecision(
        status,
        action,
        target,
        target_key,
        plan,
        reasons,
        plan_json=_dump_plan_json(legs, plan) if actionable else None,
        collateral_gap_usd=collateral_gap,
        sweep=sweep,
        account=_decision_account(legs, nav=nav, cash=cash, collateral=collateral),
        previous_trade_date=None if sent is None else sent.trade_date,
    )


def _now_et() -> datetime:
    return datetime.now(market_time.ny_tz)


async def decide_core_rotation(
    bot: Any,
    user_id: int,
    *,
    market: RotationMarketContext,
    clock: Callable[[], datetime] = _now_et,
    target_changed_since: bool = False,
) -> CoreRotationDecision:
    """單一使用者的輪動決策；`clock` 僅用於報價年齡（測試注入）。

    `target_changed_since`：上次出卡後目標識別是否曾改變，由呼叫端追蹤。
    """
    try:
        return await _decide(bot, user_id, market, clock, target_changed_since)
    except Exception as e:
        _log_failure("輪動決策", e, user_id)
        return _insufficient("輪動決策發生非預期錯誤")
