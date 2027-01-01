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
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

import market_time
from database.core_rotation_state import (
    CoreRotationRecord,
    load_latest_core_rotation,
)
from database.escape_valve_state import load_escape_valve_state
from database.user_settings import get_tactical_buffer_strict
from market_analysis.escape_valve import (
    COOLDOWN_DAYS_HY_OAS_RED,
    INITIAL_ESCAPE_VALVE_STATE,
    STATUS_INACTIVE,
    STATUS_RECOVERY_STAGE_1,
    resolve_escape_valve_policy,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_TIERS,
    TIER_NORMAL,
    HyOasState,
    effective_throttle_tier,
)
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
from market_analysis.push_engine.position_tiers import (
    SLOT_EXCLUDED_SYMBOLS,
    StockHolding,
)
from market_analysis.regime_allocation import (
    BOXX_SYMBOL,
    AllocationTarget,
    ConfirmedRegime,
    EntryFundingPlan,
    BOXX_UPPER_CONSERVATIVE,
    LegInput,
    RegimeCPlan,
    RegimeName,
    RotationOrder,
    RotationPlan,
    Zone,
    align_regime_c_steps,
    allocation_target_key,
    is_ignored_rotation,
    is_repeat_of_blocked_rotation,
    plan_boxx_sweep,
    plan_core_rotation,
    plan_entry_funding,
    plan_regime_c_trim,
    resolve_allocation_target,
    resolve_allocation_zone,
    resolve_min_trade_usd,
    rotation_plan_violations,
    sellable_shares,
)
from market_analysis.push_engine.router import route_regime
from market_analysis.regime_hysteresis import RegimeStateSnapshot
from market_analysis.regime_profile import PROFILE_MODE_AUTO
from services import market_data_service
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.core_rotation_target_tracker import (
    FundingLedger,
    load_funding_ledger,
    pending_sell_shares,
    unreflected_legs,
)
from services.escape_valve_service import get_escape_valve_entry_block
from services.hy_oas_service import get_hy_oas_state_strict
from services.mdd_guard_service import (
    get_effective_mdd_view,
    has_eod_reading,
    is_account_flat_strict,
    last_eod_reading_date,
    last_ok_snapshot_date,
)
from services.regime_profile_service import load_effective_inputs
from services.regime_state_service import load_regime_state
from services.stock_slot_service import load_valued_lots
from services.tactical_buffer_trigger_service import (
    TacticalTrigger,
    load_tactical_trigger,
)

if TYPE_CHECKING:
    from market_analysis.index_microstructure import MarketRegimeInputs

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
# 體制 C 個股估值：全部報價共用的時間預算（秒），須遠小於單一使用者的決策逾時
_STOCK_QUOTE_BUDGET_SECONDS = 5.0
# 即時體制輸入（VTS、跨面板緩衝）的讀取逾時（秒）
_LIVE_INPUTS_TIMEOUT_SECONDS = 5.0
_LEG_SYMBOLS = (BOXX_SYMBOL, "SPY", "QQQ")
_PENDING_REASON = "體制尚待收盤確認"
_FUNDED_REASON = "今日已有資金指令，請先更新持股"
_LEDGER_FAILED_REASON = "資金指令紀錄讀取失敗"
_PARK_CORE_HINT = "閒置資金優先停泊 SPY／QQQ 核心底倉（不計入 8 檔個股槽位）"


@dataclass(frozen=True)
class RotationMarketContext:
    """全體使用者共用的單次市場輸入；`ok=False` 時不得據以行動。

    `spx_buffer_pct` 為百分點（跨面板最小值）；`vts_ratio` 未知時不得採積極區間。
    """

    ok: bool
    reasons: tuple[str, ...]
    live_regime: Optional[RegimeName]
    spx_buffer_pct: Optional[float]
    confirmed: Optional[ConfirmedRegime]
    critical_zone: Optional[bool]
    latest_expected: Optional[date]
    now: datetime
    state: Optional[RegimeStateSnapshot] = None
    vts_ratio: Optional[float] = None


@dataclass(frozen=True)
class DecisionAccount:
    """決策當下的帳戶輸入，僅供組卡片使用；不得寫入日誌。"""

    quantities: dict[str, float]
    prices: dict[str, float]
    locked_shares: dict[str, Optional[float]]
    nav: float
    cash: float
    short_put_collateral: float
    # 三檔與帳本個股的持股，供 `record_funding_instruction` 使用
    ledger_quantities: dict[str, Optional[float]] = field(default_factory=dict)


@dataclass(frozen=True)
class CoreRotationDecision:
    """僅 `READY` 的 `plan` 含可執行指令；`HOLD`／`INSUFFICIENT_DATA` 不附計畫。

    `collateral_gap_usd` 為 None 代表未計算（提早結束的決策），不是無缺口。
    `sweep` 僅在 `NO_ACTION` 時可能有值。`previous_trade_date` 為上次已送出
    輪動卡的交易日。`protective_only` 為他卡指令尚未反映時的體制 C 純賣單，
    僅此時記帳本須傳 `protective=True`。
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
    protective_only: bool = False
    hints: tuple[str, ...] = ()
    regime_c: Optional[RegimeCPlan] = None


@dataclass(frozen=True)
class UserAllocation:
    """單一使用者當下的配置目標（唯讀）；僅 `ok` 時 `target` 可據以動用資金。

    `pending`：收盤體制 A 而盤中跌破遲滯下限，沿用警戒區下限且不賣核心，
    `target_key` 為 None。
    `today_record`／`funding_ledger` 為取得當下的快照，出卡後須重新取得。
    """

    status: Literal["OK", "HOLD", "INSUFFICIENT_DATA"]
    regime: Optional[RegimeName]
    target: Optional[AllocationTarget]
    target_key: Optional[str]
    pending: bool
    today_record: Optional[CoreRotationRecord]
    reasons: tuple[str, ...]
    last_record: Optional[CoreRotationRecord] = None
    funding_ledger: FundingLedger = FundingLedger(read_failed=True)
    valve_blocked: bool = False
    event_note: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == "OK" and self.target is not None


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


async def _load_live_inputs() -> Optional[MarketRegimeInputs]:
    """目前的即時體制輸入（有快取）；讀不到或逾時回 None。"""
    try:
        from market_analysis import index_microstructure

        return await asyncio.wait_for(
            index_microstructure.get_market_regime_inputs(),
            timeout=_LIVE_INPUTS_TIMEOUT_SECONDS,
        )
    except Exception as e:
        _log_failure("即時體制輸入讀取", e)
        return None


async def load_rotation_market_context(
    *,
    live_regime: Optional[RegimeName],
    spx_buffer_pct: Optional[float],
    now: datetime,
) -> RotationMarketContext:
    """載入收盤體制狀態與即時 VTS；`now` 須帶時區。

    讀取失敗回傳 `ok=False`；盤中體制 C 不依賴收盤紀錄，照常放行。
    即時輸入有跨面板緩衝時取與 `spx_buffer_pct` 的較小值，讓所有呼叫端得到同一區間。
    """
    try:
        if now.utcoffset() is None:
            raise ValueError("now 缺時區")
        latest_expected = date.fromisoformat(
            market_time.get_last_completed_trading_date(now)
        )
        state = await load_regime_state(now)
        if state.status == "UNREADABLE" and live_regime != "C":
            raise ValueError("體制收盤紀錄無法讀取")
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
    fresh = state.status == "FRESH"
    inputs = await _load_live_inputs()
    vts_ratio: Optional[float] = None
    if inputs is not None:
        vts_ratio = inputs.vts_ratio
        effective = (
            None if inputs.buffer is None else inputs.buffer.effective_buffer_pct
        )
        if effective is not None and spx_buffer_pct is not None:
            spx_buffer_pct = min(spx_buffer_pct, effective)
    return RotationMarketContext(
        True,
        (),
        live_regime,
        spx_buffer_pct,
        ConfirmedRegime(state.regime, state.since, None, fresh),
        state.phase in ("A_HALF", "AB_ALERT") if fresh else None,
        latest_expected,
        now,
        state,
        vts_ratio,
    )


@dataclass(frozen=True)
class _ValveInputs:
    blocked: bool
    boxx_floor: Optional[float]
    core_refill: bool
    from_fault: bool
    recovery: bool = False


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
        True,
        policy.boxx_floor,
        policy.allow_core_refill_spy_qqq,
        from_fault,
        state is not None and state.status == STATUS_RECOVERY_STAGE_1,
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


async def _load_trigger(now: datetime) -> TacticalTrigger:
    try:
        return await load_tactical_trigger(now)
    except Exception as e:
        _log_failure("戰術緩衝條件讀取", e)
        return TacticalTrigger(False, (), ("宏觀條件",))


def _tactical_note(trigger: TacticalTrigger, applied: bool) -> Optional[str]:
    """手動開關為開啟時的說明；條件成立但區間不適用時不加註。"""
    if applied:
        return "戰術緩衝生效：" + "、".join(trigger.reasons)
    if trigger.active:
        return None
    unknown = f"（無法判定：{'、'.join(trigger.unknown)}）" if trigger.unknown else ""
    return f"戰術緩衝已開啟，宏觀條件未成立{unknown}"


async def _stock_quotes(
    user_id: int, symbols: tuple[str, ...]
) -> dict[str, Optional[float]]:
    """並行取得個股現價，全部共用一個時間預算；逾時或失敗的標的不列入。"""
    tasks = {
        symbol: asyncio.ensure_future(market_data_service.get_quote(symbol))
        for symbol in symbols
    }
    if not tasks:
        return {}
    try:
        done, _ = await asyncio.wait(
            tasks.values(), timeout=_STOCK_QUOTE_BUDGET_SECONDS
        )
    finally:
        for task in tasks.values():
            task.cancel()
    prices: dict[str, Optional[float]] = {}
    for symbol, task in tasks.items():
        if task not in done or task.cancelled():
            _log_failure("個股報價讀取", TimeoutError(), user_id)
            continue
        error = task.exception()
        if error is not None:
            if not isinstance(error, Exception):
                raise error
            _log_failure("個股報價讀取", error, user_id)
            continue
        quote = task.result()
        prices[symbol] = quote.get("c") if quote else None
    return prices


async def _stock_exit_value(user_id: int) -> tuple[float, tuple[str, ...]]:
    """體制 C 應出清的非長期持有個股市值（美元）與說明；估值未知者計 0。"""
    requested: dict[str, None] = {}

    async def _collect(symbol: str) -> Optional[float]:
        requested[symbol] = None
        return None

    lots: Optional[tuple[StockHolding, ...]]
    try:
        # 第一次只收集需要報價的標的，並行取價後再估值
        lots = await load_valued_lots(user_id, _collect)
        if lots is not None and requested:
            prices = await _stock_quotes(user_id, tuple(requested))

            async def _price_of(symbol: str) -> Optional[float]:
                return prices.get(symbol)

            lots = await load_valued_lots(user_id, _price_of)
    except Exception as e:
        _log_failure("個股持倉估值", e, user_id)
        lots = None
    if lots is None:
        return 0.0, ("個股持倉估值讀取失敗，出清金額以 0 計",)
    total = 0.0
    unknown: set[str] = set()
    for lot in lots:
        symbol = lot.symbol.strip().upper()
        if lot.buy_and_hold or lot.pending_add_on or symbol in SLOT_EXCLUDED_SYMBOLS:
            continue
        if lot.quantity is not None and lot.quantity <= 0:
            continue
        # 股數未知但有市值者是尚未登記的進場卡，不是持股
        if lot.quantity is None and lot.market_value is not None:
            continue
        value = _finite(lot.market_value)
        if value is None or value < 0:
            unknown.add(symbol)
            continue
        total += value
    if not unknown:
        return total, ()
    return total, (f"個股估值未知，出清金額以 0 計：{'、'.join(sorted(unknown))}",)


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
    legs: dict[str, LegInput],
    *,
    nav: float,
    cash: float,
    collateral: float,
    ledger_quantities: dict[str, Optional[float]],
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
        ledger_quantities=ledger_quantities,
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


def _not_ok(
    status: Literal["HOLD", "INSUFFICIENT_DATA"],
    *reasons: str,
    regime: Optional[RegimeName] = None,
) -> UserAllocation:
    return UserAllocation(status, regime, None, None, False, None, reasons)


async def _resolve_target(
    user_id: int,
    market: RotationMarketContext,
    latest_expected: date,
    *,
    action: RegimeName,
    pending: bool,
    today: date,
) -> UserAllocation:
    try:
        view = await get_effective_mdd_view(user_id, today)
    except Exception as e:
        _log_failure("MDD 狀態讀取", e, user_id)
        return _not_ok("INSUFFICIENT_DATA", "MDD 狀態讀取失敗", regime=action)
    if view.state == STATE_RED:
        return _not_ok("HOLD", "MDD 紅燈鎖定中", regime=action)
    if view.state not in (STATE_NORMAL, STATE_YELLOW):
        return _not_ok("HOLD", "MDD 狀態無法判讀", regime=action)
    yellow = view.state == STATE_YELLOW
    try:
        usable = await _mdd_usable(
            user_id, view, today=today, latest_expected=latest_expected
        )
    except Exception as e:
        _log_failure("回撤讀值讀取", e, user_id)
        return _not_ok("INSUFFICIENT_DATA", "回撤讀值讀取失敗", regime=action)
    if not usable:
        return _not_ok(
            "INSUFFICIENT_DATA",
            await _stale_mdd_reason(user_id, today),
            regime=action,
        )

    hy_state, hy_ok = await get_hy_oas_state_strict()
    if not hy_ok:
        return _not_ok("INSUFFICIENT_DATA", "HY OAS 狀態讀取失敗", regime=action)
    if not await _is_current(
        hy_state.last_fred_date,
        today=today,
        latest_expected=latest_expected,
        max_lag=HY_MAX_LAG_TRADING_DAYS,
    ):
        return _not_ok("INSUFFICIENT_DATA", "HY OAS 資料未觀測或已過期", regime=action)

    valve = await _load_valve(user_id, market, hy_state)
    if isinstance(valve, CoreRotationDecision):
        status: Literal["HOLD", "INSUFFICIENT_DATA"] = (
            "HOLD" if valve.status == "HOLD" else "INSUFFICIENT_DATA"
        )
        return _not_ok(status, *valve.reasons, regime=action)

    # 逃生閥啟動中或尚待確認一律不採積極模式
    entry_aggressive = (
        False
        if valve.blocked or pending
        else await _load_entry_aggressive(user_id, latest_expected)
    )
    if action == "A" and entry_aggressive is None:
        return _not_ok("INSUFFICIENT_DATA", "體制 A 進場模式未知", regime=action)
    tactical = await _load_tactical_buffer(user_id)
    trigger = await _load_trigger(market.now)

    tier = (
        effective_throttle_tier(hy_state.effective_tier, hy_state.hysteresis_locked)
        if hy_state.data_available and hy_state.effective_tier in HY_OAS_TIERS
        else None
    )
    zone: Optional[Zone] = (
        "ALERT"
        if pending
        else resolve_allocation_zone(
            market.state,
            market.live_regime,
            market.spx_buffer_pct,
            entry_aggressive=entry_aggressive,
            vts=market.vts_ratio,
            hy_tier=tier,
            today=today,
        )
    )
    target = resolve_allocation_target(
        zone=zone,
        tactical_buffer=tactical,
        tactical_active=trigger.active,
        hy_available=hy_state.data_available,
        hy_tier=hy_state.effective_tier,
        hy_hysteresis_locked=hy_state.hysteresis_locked,
        valve_known=True,
        valve_blocked=valve.blocked,
        valve_boxx_floor=valve.boxx_floor,
        valve_core_refill=valve.core_refill,
        valve_from_fault=valve.from_fault,
        valve_recovery=valve.recovery,
    )
    if not target.ok:
        return _not_ok("INSUFFICIENT_DATA", *target.reasons, regime=action)

    notes: list[str] = []
    if yellow:
        target = replace(target, allow_core_buy=False)
        notes.append("MDD 黃燈：暫停買進 SPY／QQQ")
    if pending:
        target = replace(target, allow_core_sell=False)
    if tactical:
        note = _tactical_note(
            trigger,
            trigger.active
            and tier == TIER_NORMAL
            and target.zone in ("CONSERVATIVE", "B"),
        )
        if note is not None:
            notes.append(note)
    event_note = (
        None
        if trigger.tier1_event is None
        else f"重大總經事件前夕（{trigger.tier1_event}）：僅提醒，不阻擋"
    )
    return UserAllocation(
        "OK",
        action,
        target,
        None if pending else allocation_target_key(action, target),
        pending,
        None,
        (*notes, *target.reasons),
        valve_blocked=valve.blocked,
        event_note=event_note,
    )


async def _stale_mdd_reason(user_id: int, today: date) -> str:
    base = "回撤資料未評估或已過期"
    try:
        day = await last_eod_reading_date(user_id, today)
    except Exception as e:
        _log_failure("回撤讀值日期讀取", e, user_id)
        return base
    if day is None:
        return f"{base}（尚無有效讀值）"
    return f"{base}（最近一次有效讀值：{day.isoformat()}）"


async def _resolve_allocation(
    user_id: int, market: RotationMarketContext
) -> UserAllocation:
    if not market.ok or market.confirmed is None or market.latest_expected is None:
        return _not_ok("INSUFFICIENT_DATA", *(market.reasons or ("市場資料不可用",)))

    live = market.live_regime
    zone = resolve_allocation_zone(
        market.state,
        live,
        market.spx_buffer_pct,
        entry_aggressive=False,
        vts=None,
        hy_tier=None,
        today=market.now.astimezone(market_time.ny_tz).date(),
    )
    state = market.state
    closed_a = (
        live in ("A", "B")
        and state is not None
        and state.status == "FRESH"
        and state.regime == "A"
    )
    buffer = market.spx_buffer_pct
    # 收盤 A、盤中跌破遲滯下限：不出輪動卡，但個股籌資仍可用
    pending = zone is None and closed_a and _finite(buffer) is not None
    if zone is None and not pending:
        if closed_a:
            return _not_ok("INSUFFICIENT_DATA", "SPX 與 Gamma Flip 的緩衝未知")
        return _not_ok("INSUFFICIENT_DATA", "即時體制未知或收盤資料過期")
    action: RegimeName = "C" if zone == "C" else "B" if zone == "B" else "A"

    today = market.now.astimezone(market_time.ny_tz).date()
    try:
        record = await asyncio.to_thread(load_latest_core_rotation, user_id)
    except Exception as e:
        _log_failure("輪動紀錄讀取", e, user_id)
        return replace(
            _not_ok("INSUFFICIENT_DATA", "輪動紀錄讀取失敗", regime=action),
            pending=pending,
        )
    allocation = await _resolve_target(
        user_id,
        market,
        market.latest_expected,
        action=action,
        pending=pending,
        today=today,
    )
    return replace(
        allocation,
        pending=pending,
        last_record=record,
        today_record=(
            record if record is not None and record.trade_date >= today else None
        ),
        funding_ledger=await load_funding_ledger(user_id, today),
    )


async def resolve_user_allocation(
    user_id: int, *, market: RotationMarketContext
) -> UserAllocation:
    """所有消費端共用的唯讀配置目標；除 `CancelledError` 外永不拋例外。

    當日已有輪動紀錄不影響結果（見 `today_record`）。
    """
    try:
        return await _resolve_allocation(user_id, market)
    except Exception as e:
        _log_failure("配置目標解析", e, user_id)
        return _not_ok("INSUFFICIENT_DATA", "配置目標解析發生非預期錯誤")


async def load_live_market_context(now: datetime) -> RotationMarketContext:
    """供沒有 tick 的呼叫端組出市場輸入；任何讀取失敗回 `ok=False`。"""
    try:
        from market_analysis import index_microstructure

        inputs = await index_microstructure.get_market_regime_inputs()
        hy_state, hy_ok = await get_hy_oas_state_strict()
        if inputs is None or not hy_ok:
            raise ValueError("即時體制輸入缺失")
        # CC 解鎖狀態不影響體制分類，視同未知
        decision = route_regime(
            inputs.spy_spot,
            inputs.gamma_flip,
            inputs.vix,
            inputs.vts_ratio,
            None,
            hy_oas_tier=hy_state.effective_tier,
            hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
            hy_oas_available=hy_state.data_available,
            buffer=inputs.buffer,
        )
        market = await load_rotation_market_context(
            live_regime=decision.regime,
            spx_buffer_pct=decision.spx_buffer_pct,
            now=now,
        )
        return replace(market, vts_ratio=inputs.vts_ratio)
    except Exception as e:
        _log_failure("即時體制輸入讀取", e)
        return RotationMarketContext(
            False, ("即時體制輸入讀取失敗",), None, None, None, None, None, now
        )


def _funding_refusal(*reasons: str) -> EntryFundingPlan:
    return EntryFundingPlan(False, 0.0, (), 0.0, None, None, (), reasons)


def _ledger_quantities(
    snapshot: AccountSnapshot, legs: dict[str, LegInput]
) -> dict[str, Optional[float]]:
    return {**snapshot.held_qty, **_held_quantities(legs)}


def _without_pending_sells(
    legs: dict[str, LegInput], pending: dict[str, float]
) -> dict[str, LegInput]:
    """扣除已指示賣出但尚未成交的股數，避免同一批股份被指示賣兩次。"""
    return {
        symbol: replace(leg, quantity=max(0.0, leg.quantity - pending[symbol]))
        if symbol in pending and leg.quantity is not None and leg.quantity > 0
        else leg
        for symbol, leg in legs.items()
    }


def fund_entry(
    allocation: UserAllocation,
    snapshot: AccountSnapshot,
    buy_usd: float,
    *,
    now_ts: float,
) -> EntryFundingPlan:
    """個股進場的籌資方案（純函式）；任何未知一律拒絕。

    `snapshot` 須含輪動部位；帳本有個股指令時，另須以
    `symbols=allocation.funding_ledger.symbols` 查詢其持股。
    帳本只追蹤持股、不追蹤現金：進場卡必須提示使用者「請先更新持股與現金」。
    """
    target = allocation.target
    if not allocation.ok or target is None:
        return _funding_refusal(*(allocation.reasons or ("配置目標不可用",)))
    nav = _finite(snapshot.nav)
    cash = _finite(snapshot.cash)
    collateral = _finite(snapshot.short_put_collateral)
    if nav is None or nav <= 0 or cash is None:
        return _funding_refusal("帳戶淨值或現金缺失")
    if collateral is None or collateral < 0:
        return _funding_refusal("Short Put 擔保金未知")
    legs = _checked_legs(snapshot, now_ts)
    if isinstance(legs, str):
        return _funding_refusal(legs)

    ledger = allocation.funding_ledger
    if ledger.read_failed:
        return _funding_refusal(_LEDGER_FAILED_REASON)
    quantities = _ledger_quantities(snapshot, legs)
    if unreflected_legs(ledger, quantities):
        return _funding_refusal(_FUNDED_REASON)
    record = allocation.today_record
    if record is not None:
        plan = parse_plan_json(record.plan_json)
        if plan is None:
            return _funding_refusal("今日輪動紀錄無法解析")
        if plan.orders and all(
            abs(legs[s].quantity - plan.quantities[s]) <= 1e-6  # type: ignore[operator]
            for s in _LEG_SYMBOLS
        ):
            return _funding_refusal("今日輪動卡尚未反映在持股")

    legs = _without_pending_sells(legs, pending_sell_shares(ledger, quantities))

    return plan_entry_funding(
        target,
        nav=nav,
        # 擔保現金計入 BOXX 下限，但永遠不得動用
        spendable_cash=max(0.0, cash - collateral),
        locked_cash=min(cash, collateral),
        collateral_gap_usd=max(0.0, collateral - cash),
        buy_usd=buy_usd,
        boxx=legs[BOXX_SYMBOL],
        spy=legs["SPY"],
        qqq=legs["QQQ"],
    )


async def _decide(
    bot: Any,
    user_id: int,
    market: RotationMarketContext,
    clock: Callable[[], datetime],
    target_changed_since: bool,
) -> CoreRotationDecision:
    allocation = await resolve_user_allocation(user_id, market=market)
    if allocation.pending:
        return _hold(_PENDING_REASON)
    if allocation.today_record is not None:
        return _hold("今日已有輪動紀錄", allocation.regime)
    target, action = allocation.target, allocation.regime
    confirmed = market.confirmed
    if not allocation.ok or target is None or action is None or confirmed is None:
        status_not_ok: DecisionStatus = (
            "HOLD" if allocation.status == "HOLD" else "INSUFFICIENT_DATA"
        )
        return CoreRotationDecision(
            status_not_ok, action, None, None, None, allocation.reasons
        )
    today = market.now.astimezone(market_time.ny_tz).date()
    record = allocation.last_record
    ledger = allocation.funding_ledger
    # 帳本含個股指令時，一併查詢其持股
    extra = tuple(s for s in ledger.symbols if s not in _LEG_SYMBOLS)
    extra_args: dict[str, Any] = {"symbols": extra} if extra else {}

    try:
        snapshot = await load_account_snapshot(
            bot, user_id, need_rotation_legs=True, today=today, **extra_args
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
    # 擔保現金計入 BOXX 下限，但永遠不得用於買進
    spendable = max(0.0, cash - collateral)
    locked_cash = min(cash, collateral)
    collateral_gap = max(0.0, collateral - cash)
    if collateral_gap > 0:
        target = replace(target, allow_core_buy=False)
        notes.append("現金不足以覆蓋 Short Put 擔保金：暫停買進 SPY／QQQ")

    quantities = _ledger_quantities(snapshot, legs)
    outstanding = bool(unreflected_legs(ledger, quantities))
    planner_legs = _without_pending_sells(legs, pending_sell_shares(ledger, quantities))
    # 體制 C 防守賣出不受帳本阻擋，只列賣單
    protective_only = action == "C" and outstanding
    if protective_only:
        target = replace(target, allow_core_buy=False)
        notes.append("今日已有資金指令：僅列出防守賣出，並扣除已指示股數")

    target_key = allocation.target_key or allocation_target_key(action, target)
    min_action = resolve_min_trade_usd(nav)
    if min_action is None:
        return _insufficient(
            *allocation.reasons, *notes, "最低行動金額無法計算", regime=action
        )
    stock_cash, stock_notes = (
        await _stock_exit_value(user_id) if target.zone == "C" else (0.0, ())
    )
    plan = plan_core_rotation(
        target,
        nav=nav,
        spendable_cash=spendable,
        locked_cash=locked_cash,
        boxx=planner_legs[BOXX_SYMBOL],
        spy=planner_legs["SPY"],
        qqq=planner_legs["QQQ"],
        min_action_usd=min_action,
        stock_cash_usd=stock_cash,
    )
    reasons = (*allocation.reasons, *notes, *stock_notes, *plan.reasons)
    if not plan.ok:
        return _insufficient(*reasons, regime=action)
    sweep = plan_boxx_sweep(
        target,
        nav=nav,
        spendable_cash=spendable,
        locked_cash=locked_cash,
        boxx=planner_legs[BOXX_SYMBOL],
        min_action_usd=min_action,
    )
    # 補買單僅在無其他動作時採用，但同樣須通過安全檢查
    if plan.orders or plan.cc_blocked:
        sweep = None
    if protective_only:
        plan = replace(plan, orders=tuple(o for o in plan.orders if o.side == "SELL"))
        sweep = None
    regime_c: Optional[RegimeCPlan] = None
    if target.zone == "C":
        values = {
            s: max(0.0, _held_quantities(planner_legs)[s])
            * float(planner_legs[s].price or 0.0)
            for s in _LEG_SYMBOLS
        }
        regime_c = plan_regime_c_trim(
            nav,
            values[BOXX_SYMBOL] + cash,
            values["SPY"],
            values["QQQ"],
            stock_cash,
            floor=target.boxx_floor,
        )
    # 有個股待出清時即使沒有核心指令也須出卡
    stock_step = regime_c is not None and regime_c.stock_exit_usd > 0
    if stock_step and sweep is not None:
        plan = replace(plan, orders=(sweep,))
        sweep = None
    violations = rotation_plan_violations(
        plan if sweep is None else replace(plan, orders=(sweep,)),
        boxx=planner_legs[BOXX_SYMBOL],
        spy=planner_legs["SPY"],
        qqq=planner_legs["QQQ"],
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
            *allocation.reasons, *notes, "輪動單未通過安全檢查", regime=action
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

    confirmed_since = confirmed.since
    # CLAIMED 紀錄可能從未送達，不得據以抑制後續提醒
    sent = record if record is not None and record.status == "SENT" else None
    if plan.orders or sweep is not None:
        if ledger.read_failed:
            return _insufficient(_LEDGER_FAILED_REASON, regime=action)
        if outstanding and not protective_only:
            return _held(_FUNDED_REASON)
    if (
        sent is not None
        and not target_changed_since
        and (confirmed_since is None or sent.trade_date >= confirmed_since)
        and _is_blocked_repeat(sent, target_key, legs, plan)
    ):
        return _held("同一目標上次已提醒受阻，不重複發送")

    status: DecisionStatus = (
        "READY"
        if plan.orders
        else "CC_BLOCKED"
        if plan.cc_blocked
        else "READY"
        if stock_step
        else "NO_ACTION"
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

    if regime_c is not None:
        regime_c = align_regime_c_steps(
            regime_c,
            plan,
            spy_price=float(planner_legs["SPY"].price or 0.0),
            qqq_price=float(planner_legs["QQQ"].price or 0.0),
            allow_core_sell=target.allow_core_sell,
            allow_core_buy=target.allow_core_buy,
        )

    hints: list[str] = []
    buffer = _finite(market.spx_buffer_pct)
    boxx_leg = legs[BOXX_SYMBOL]
    # 目標上限與保守區上限取大者（佔 NAV 小數）
    park_upper = max(BOXX_UPPER_CONSERVATIVE, target.boxx_upper)
    if (
        buffer is not None
        and buffer >= 0.0
        and action != "C"
        and not allocation.valve_blocked
        and target.allow_core_buy
        and float(boxx_leg.quantity or 0.0) * float(boxx_leg.price or 0.0)
        > park_upper * nav
    ):
        hints.append(_PARK_CORE_HINT)
    if allocation.event_note is not None and any(
        o.side == "BUY" and o.symbol != BOXX_SYMBOL for o in plan.orders
    ):
        hints.append(allocation.event_note)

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
        account=_decision_account(
            legs,
            nav=nav,
            cash=cash,
            collateral=collateral,
            ledger_quantities=quantities,
        ),
        previous_trade_date=None if sent is None else sent.trade_date,
        protective_only=protective_only,
        hints=tuple(hints),
        regime_c=regime_c,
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
