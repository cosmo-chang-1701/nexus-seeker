"""體制確認、BOXX 下限、SPY／QQQ／BOXX 整股輪動單與進場資金調度的純函式（葉模組，尚未接線）。

不做任何 I/O、不讀寫資料庫、不讀取系統時鐘，也不含任何時間窗；
交易日判定由呼叫端以 `is_trading_day` 傳入。

單位：名稱以 `_pct` 結尾者一律為百分比（`0.5` 代表 +0.50%，與
`push_engine.router.compute_spx_buffer_pct` 相同）；其餘比例一律為小數
（`0.15` = 15%）。

缺值（`None`／非有限值／`bool`）一律 fail-closed：不確認、不產生指令。
本模組只會產生 SPY／QQQ／BOXX 指令，永遠不建議賣出個股。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import (
    AbstractSet,
    Any,
    Callable,
    Iterable,
    Literal,
    Mapping,
    Optional,
    Sequence,
)

from market_analysis.hy_oas_throttle import (
    HY_OAS_TIERS,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    effective_throttle_tier,
)

RegimeName = Literal["A", "B", "C", "UNKNOWN"]
FlipBufferZone = Literal["UNKNOWN", "CRITICAL", "CONSERVATIVE", "AGGRESSIVE"]
OrderSide = Literal["BUY", "SELL"]

# 核心指數（須與 push_engine.capital_guard.CORE_BASE_INDEX_SYMBOLS 一致，由測試鎖定）
CORE_SYMBOLS: tuple[str, str] = ("SPY", "QQQ")
BOXX_SYMBOL = "BOXX"

CONFIRM_CLOSES = 2

# SPX 相對 Gamma Flip 緩衝（百分比）
CRITICAL_BUFFER_PCT = 0.50
AGGRESSIVE_BUFFER_PCT = 1.00
AGGRESSIVE_MAX_VTS = 1.00

# BOXX 下限與容忍帶（小數）
BOXX_FLOOR_NONE = 0.0
BOXX_FLOOR_BUFFER = 0.15
BOXX_FLOOR_HY_THROTTLE = 0.20
BOXX_FLOOR_REGIME_C = 0.30
BOXX_FLOOR_HY_SYSTEMIC = 0.40
TOLERANCE_ZERO_FLOOR = 0.10
TOLERANCE_WITH_FLOOR = 0.05

DEFAULT_MIN_TRADE_USD = 500.0
# 整份輪動單的最低行動金額占淨值比例（小數）
MIN_TRADE_NAV_PCT = 0.01

_EPS = 1e-9


@dataclass(frozen=True)
class RegimeClose:
    """單一收盤的體制紀錄。`hy_oas_tier` 為當日生效的 HY OAS 層級（未知為 None）。"""

    trade_date: date
    regime: RegimeName
    spx_buffer_pct: Optional[float]
    vix: Optional[float]
    vts_ratio: Optional[float]
    hy_oas_tier: Optional[str] = None


@dataclass(frozen=True)
class ConfirmedRegime:
    """確認後的體制。`fresh` 表示最新應有資料日（或當日盤中 C）已知。"""

    regime: Optional[RegimeName]
    since: Optional[date]
    pending: Optional[RegimeName]
    fresh: bool


@dataclass(frozen=True)
class AllocationTarget:
    """配置目標。`ok=False` 時不得買賣核心。"""

    ok: bool
    boxx_floor: float
    boxx_tolerance: float
    allow_core_buy: bool
    allow_core_sell: bool
    stock_first: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class LegInput:
    """單一標的持倉。`quantity` 帶正負號；`locked_shares=None` 代表鎖定股數未知。"""

    symbol: str
    quantity: Optional[float]
    price: Optional[float]
    locked_shares: Optional[float] = None


@dataclass(frozen=True)
class RotationOrder:
    symbol: str
    side: OrderSide
    shares: int


@dataclass(frozen=True)
class RotationPlan:
    """`cc_blocked` 為（代號，因 CC 鎖定而無法賣出的股數）。

    `short_legs` 為因空頭部位而不產生指令的核心代號。
    """

    ok: bool
    orders: tuple[RotationOrder, ...]
    cc_blocked: tuple[tuple[str, int], ...]
    reasons: tuple[str, ...]
    short_legs: tuple[str, ...] = ()


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _floor_shares(value: float) -> int:
    return max(0, math.floor(value + _EPS))


# ---------------------------------------------------------------------------
# 體制確認
# ---------------------------------------------------------------------------


def _has_trading_day_between(
    after: date, before: date, is_trading_day: Callable[[date], bool]
) -> bool:
    """`after` 與 `before`（皆不含）之間是否有交易日。"""
    day = after + timedelta(days=1)
    while day < before:
        if is_trading_day(day):
            return True
        day += timedelta(days=1)
    return False


def _index_closes(
    closes: Iterable[RegimeClose],
    latest_expected: date,
    is_trading_day: Callable[[date], bool],
) -> Optional[dict[date, RegimeClose]]:
    """依日期索引有效收盤列；同日重複回傳 None。"""
    rows: dict[date, RegimeClose] = {}
    for row in closes:
        if row.trade_date > latest_expected or not is_trading_day(row.trade_date):
            continue
        if row.trade_date in rows:
            return None
        rows[row.trade_date] = row
    return rows


def confirm_regime(
    closes: Sequence[RegimeClose],
    *,
    latest_expected: date,
    is_trading_day: Callable[[date], bool],
    intraday_c_dates: Iterable[date] = (),
) -> ConfirmedRegime:
    """C 當天確認；A／B 需相鄰 2 個交易日收盤相同。

    晚於 `latest_expected` 的 `intraday_c_dates` 視為當日盤中 C，當天維持 C。
    """
    rows = _index_closes(closes, latest_expected, is_trading_day)
    if rows is None:
        return ConfirmedRegime(None, None, None, False)
    c_dates = {d for d in intraday_c_dates if is_trading_day(d)}
    history = sorted(set(rows) | {d for d in c_dates if d <= latest_expected})

    confirmed: Optional[RegimeName] = None
    since: Optional[date] = None
    pending: Optional[RegimeName] = None
    previous: Optional[date] = None
    latest_known = False
    for day in history:
        if previous is not None and _has_trading_day_between(
            previous, day, is_trading_day
        ):
            pending = None
        regime: RegimeName = "C" if day in c_dates else rows[day].regime
        if regime == "C":
            if confirmed != "C":
                confirmed, since = "C", day
            pending = None
        elif regime in ("A", "B"):
            if regime == confirmed:
                pending = None
            elif regime == pending:
                confirmed, since, pending = regime, day, None
            else:
                pending = regime
        else:
            pending = None
        if day == latest_expected:
            latest_known = regime in ("A", "B", "C")
        previous = day

    if previous is not None and _has_trading_day_between(
        previous, latest_expected + timedelta(days=1), is_trading_day
    ):
        pending = None

    current_c = sorted(d for d in c_dates if d > latest_expected)
    if current_c:
        if confirmed != "C":
            confirmed, since = "C", current_c[0]
        pending = None
        latest_known = True
    return ConfirmedRegime(confirmed, since, pending, latest_known)


def confirm_critical_zone(
    closes: Sequence[RegimeClose],
    *,
    latest_expected: date,
    is_trading_day: Callable[[date], bool],
) -> Optional[bool]:
    """臨界區（緩衝 < +0.50%）進出皆需相鄰 2 個交易日收盤確認。

    尚未確認過，或 `latest_expected` 沒有有效緩衝時回傳 None。
    """
    rows = _index_closes(closes, latest_expected, is_trading_day)
    if rows is None:
        return None
    latest = rows.get(latest_expected)
    if latest is None or _finite(latest.spx_buffer_pct) is None:
        return None

    confirmed: Optional[bool] = None
    pending: Optional[bool] = None
    previous: Optional[date] = None
    for day in sorted(rows):
        if previous is not None and _has_trading_day_between(
            previous, day, is_trading_day
        ):
            pending = None
        previous = day
        buffer = _finite(rows[day].spx_buffer_pct)
        if buffer is None:
            pending = None
            continue
        critical = buffer < CRITICAL_BUFFER_PCT - _EPS
        if critical == confirmed:
            pending = None
        elif critical == pending:
            confirmed, pending = critical, None
        else:
            pending = critical
    return confirmed


def resolve_action_regime(
    confirmed: ConfirmedRegime, live_regime: Optional[RegimeName]
) -> Optional[RegimeName]:
    """決定可據以行動的體制；None 代表不動作。"""
    if live_regime == "C":
        return "C"
    if live_regime not in ("A", "B"):
        return None
    if not confirmed.fresh or confirmed.regime not in ("A", "B", "C"):
        return None
    # 已確認 A 但盤中轉 B：不得再以體制 A 臨界區賣核心，等 B 確認
    if confirmed.regime == "A" and live_regime == "B":
        return None
    return confirmed.regime


# ---------------------------------------------------------------------------
# Gamma Flip 緩衝
# ---------------------------------------------------------------------------


def classify_spx_flip_buffer(
    buffer_pct: Optional[float],
    *,
    vts: Optional[float],
    hy_tier: Optional[HyOasTier],
) -> FlipBufferZone:
    """依緩衝百分比分區；`hy_tier` 為生效層級。"""
    buffer = _finite(buffer_pct)
    if buffer is None:
        return "UNKNOWN"
    if buffer < CRITICAL_BUFFER_PCT - _EPS:
        return "CRITICAL"
    vts_value = _finite(vts)
    if (
        buffer > AGGRESSIVE_BUFFER_PCT + _EPS
        and vts_value is not None
        and vts_value <= AGGRESSIVE_MAX_VTS
        and hy_tier == TIER_NORMAL
    ):
        return "AGGRESSIVE"
    return "CONSERVATIVE"


def compute_spx_levels_from_flip(
    flip: Optional[float],
) -> Optional[tuple[float, float]]:
    """回傳（Flip × 1.005、Flip × 1.010）兩個價位；輸入無效回傳 None。

    結果單位與輸入相同：傳入 SPY 的 Flip 就得到 SPY 價位。
    """
    value = _finite(flip)
    if value is None or value <= 0:
        return None
    return (
        value * (1 + CRITICAL_BUFFER_PCT / 100),
        value * (1 + AGGRESSIVE_BUFFER_PCT / 100),
    )


# ---------------------------------------------------------------------------
# 配置目標
# ---------------------------------------------------------------------------


def resolve_allocation_target(
    *,
    regime: Optional[RegimeName],
    entry_aggressive: Optional[bool],
    spx_buffer_pct: Optional[float],
    critical_zone: Optional[bool],
    tactical_buffer: Optional[bool],
    hy_available: bool,
    hy_tier: Optional[HyOasTier],
    hy_hysteresis_locked: bool,
    valve_known: bool,
    valve_blocked: bool,
    valve_boxx_floor: Optional[float],
    valve_core_refill: bool,
    valve_from_fault: bool,
) -> AllocationTarget:
    """決定 BOXX 下限與核心可否買賣；任何必要輸入未知即拒絕。

    `critical_zone` 取自 `confirm_critical_zone`，僅作用於體制 A 保守模式。
    臨界區尚未確認但即時緩衝 < +0.50% 時，暫停買進核心。
    """
    reasons: list[str] = []
    if regime not in ("A", "B", "C"):
        reasons.append("體制未知或尚未確認")
    if hy_available is not True or hy_tier not in HY_OAS_TIERS:
        reasons.append("HY OAS 資料不可用")
    if not isinstance(hy_hysteresis_locked, bool):
        reasons.append("HY OAS 遲滯鎖定狀態未知")
    valve_floor = _finite(valve_boxx_floor)
    if valve_known is not True or not isinstance(valve_blocked, bool):
        reasons.append("逃生閥狀態未知")
    elif valve_blocked and (valve_floor is None or not 0.0 <= valve_floor <= 1.0):
        reasons.append("逃生閥啟動中，但 BOXX 下限無效")
    if not isinstance(tactical_buffer, bool):
        reasons.append("戰術緩衝設定未知")
    if regime == "A":
        if _finite(spx_buffer_pct) is None:
            reasons.append("SPX 與 Gamma Flip 的緩衝未知")
        if not isinstance(critical_zone, bool):
            reasons.append("臨界區狀態尚未確認")
        if not isinstance(entry_aggressive, bool):
            reasons.append("體制 A 進場模式未知")
    if reasons:
        return AllocationTarget(
            False,
            BOXX_FLOOR_NONE,
            TOLERANCE_ZERO_FLOOR,
            False,
            False,
            False,
            tuple(reasons),
        )

    tier = effective_throttle_tier(hy_tier, hy_hysteresis_locked)
    aggressive = regime == "A" and entry_aggressive is True and tier == TIER_NORMAL

    floors = [BOXX_FLOOR_NONE]
    if regime == "C":
        floors.append(BOXX_FLOOR_REGIME_C)
    if tactical_buffer:
        floors.append(BOXX_FLOOR_BUFFER)
    if regime == "A" and not aggressive and critical_zone:
        floors.append(BOXX_FLOOR_BUFFER)
    if tier in (TIER_CAUTION, TIER_REDUCE):
        floors.append(BOXX_FLOOR_HY_THROTTLE)
    if tier == TIER_SYSTEMIC:
        floors.append(BOXX_FLOOR_HY_SYSTEMIC)
    if valve_blocked and valve_floor is not None:
        floors.append(valve_floor)
    floor = max(floors)

    fault = valve_from_fault is not False
    buffer = _finite(spx_buffer_pct)
    # 與 `confirm_critical_zone` 相同的邊界判定
    unconfirmed_critical = (
        regime == "A"
        and not aggressive
        and critical_zone is False
        and buffer is not None
        and buffer < CRITICAL_BUFFER_PCT - _EPS
    )
    if unconfirmed_critical:
        reasons.append("SPX 緩衝低於 +0.50%、臨界區尚未確認，暫停買進 SPY／QQQ")
    allow_buy = not (
        aggressive
        or unconfirmed_critical
        or fault
        or tier == TIER_SYSTEMIC
        or (valve_blocked and valve_core_refill is not True)
    )
    return AllocationTarget(
        ok=True,
        boxx_floor=floor,
        boxx_tolerance=TOLERANCE_ZERO_FLOOR if floor <= 0 else TOLERANCE_WITH_FLOOR,
        allow_core_buy=allow_buy,
        allow_core_sell=not fault,
        stock_first=aggressive,
        reasons=tuple(reasons),
    )


def allocation_target_key(regime: RegimeName, target: AllocationTarget) -> str:
    """目標的穩定識別字串：體制、個股或核心優先、BOXX 下限整數百分比。"""
    priority = "stock_first" if target.stock_first else "core_first"
    return f"{regime}|{priority}|{round(target.boxx_floor * 100)}"


# ---------------------------------------------------------------------------
# 輪動單
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Leg:
    """驗證後的持倉。"""

    symbol: str
    quantity: float
    price: float
    locked: Optional[float]

    @property
    def value(self) -> float:
        return self.quantity * self.price

    @property
    def sellable(self) -> int:
        if self.locked is None:
            return 0
        return _floor_shares(self.quantity - self.locked)


def _parse_leg(leg: LegInput, symbols: tuple[str, ...]) -> Optional[_Leg]:
    quantity = _finite(leg.quantity)
    price = _finite(leg.price)
    if leg.symbol not in symbols or quantity is None or price is None or price <= 0:
        return None
    locked = _finite(leg.locked_shares)
    if locked is not None and locked < 0:
        locked = None
    return _Leg(leg.symbol, quantity, price, locked)


def sellable_shares(leg: LegInput) -> Optional[int]:
    """扣除鎖定後可賣出的整股數；持股或鎖定股數未知回傳 None。"""
    quantity = _finite(leg.quantity)
    locked = _finite(leg.locked_shares)
    if quantity is None or locked is None or locked < 0:
        return None
    return _floor_shares(quantity - locked)


def _locked_reason(leg: _Leg, shares: int) -> str:
    cause = "鎖定股數未知" if leg.locked is None else "遭 CC 鎖定"
    return f"{leg.symbol} 有 {shares} 股{cause}，需先平倉 CC 才能賣出"


def _refused(reason: str) -> RotationPlan:
    return RotationPlan(False, (), (), (reason,))


def resolve_min_trade_usd(nav: Optional[float]) -> Optional[float]:
    """整份輪動單的最低行動金額：500 美元與淨值 1% 取大者；淨值無效回傳 None。"""
    value = _finite(nav)
    if value is None or value <= 0:
        return None
    return max(DEFAULT_MIN_TRADE_USD, value * MIN_TRADE_NAV_PCT)


def is_repeat_of_blocked_rotation(
    *,
    previous_key: Optional[str],
    previous_blocked: bool,
    previous_quantities: Optional[Mapping[str, float]],
    previous_orders: Optional[AbstractSet[tuple[str, str]]],
    previous_sellable: Optional[Mapping[str, Optional[int]]],
    previous_cc_blocked: Optional[AbstractSet[str]],
    current_key: str,
    current_quantities: Mapping[str, float],
    current_sellable: Mapping[str, Optional[int]],
    plan: RotationPlan,
) -> bool:
    """同一目標上次受阻、本次仍受阻且內容未變時回傳 True（不應重送）。

    比對核心指令方向（含因鎖定而賣不出的腿）、各腿持股與可賣股數。
    上次的持股或指令讀不到時回傳 True：讀取失敗不得促成再次建議賣出。
    `previous_sellable`／`previous_cc_blocked` 為 None（舊版紀錄）時不比較。
    只處理受阻的卡片；使用者未理會的卡片由 `is_ignored_rotation` 判定。
    """
    if not (
        previous_key == current_key
        and previous_blocked
        and bool(plan.cc_blocked or plan.short_legs)
    ):
        return False
    if previous_quantities is None or previous_orders is None:
        return True
    current_cc = {symbol for symbol, _ in plan.cc_blocked}
    before_cc = current_cc if previous_cc_blocked is None else previous_cc_blocked
    before_sides = set(previous_orders) | {(symbol, "SELL") for symbol in before_cc}
    after_sides = {(o.symbol, str(o.side)) for o in plan.orders} | {
        (symbol, "SELL") for symbol in current_cc
    }
    if _core_sides(before_sides) != _core_sides(after_sides):
        return False
    for symbol in (BOXX_SYMBOL, *CORE_SYMBOLS):
        before = previous_quantities.get(symbol)
        after = current_quantities.get(symbol)
        if before is not None and after is not None and abs(after - before) > 1e-6:
            return False
        # 本次可賣股數未知（讀取失敗）不算變動；未知轉為已知才算
        sellable = current_sellable.get(symbol)
        if (
            previous_sellable is not None
            and sellable is not None
            and previous_sellable.get(symbol) != sellable
        ):
            return False
    return True


def _core_sides(orders: AbstractSet[tuple[str, str]]) -> set[str]:
    return {side for symbol, side in orders if symbol in CORE_SYMBOLS}


def is_ignored_rotation(
    *,
    previous_key: str,
    previous_date: date,
    previous_quantities: Optional[Mapping[str, float]],
    previous_orders: Optional[AbstractSet[tuple[str, str]]],
    current_key: str,
    current_quantities: Mapping[str, float],
    current_orders: AbstractSet[tuple[str, str]],
    confirmed_since: Optional[date],
    target_changed_since: bool,
) -> bool:
    """上次的輪動卡未被理會時回傳 True（目標沒變，不應重送）。

    指令為（代號，方向）集合，只比方向：SPY／QQQ 的方向組合不同、或兩次
    都有 BOXX 且方向相反才算改變；單一腿增減多半是價格造成的整股進位。
    目標改變、期間體制重新確認、方向改變或持股變動（使用者已行動）皆回傳
    False。上次的持股或指令讀不到時回傳
    True：讀取失敗不得促成再次建議賣出。單邊缺少的代號視為未知、不比較。
    """
    if previous_key != current_key or target_changed_since:
        return False
    if confirmed_since is not None and previous_date < confirmed_since:
        return False
    if previous_quantities is None or previous_orders is None:
        return True
    if _core_sides(current_orders) != _core_sides(previous_orders):
        return False
    previous_boxx = {side for symbol, side in previous_orders if symbol == BOXX_SYMBOL}
    current_boxx = {side for symbol, side in current_orders if symbol == BOXX_SYMBOL}
    if previous_boxx and current_boxx and previous_boxx != current_boxx:
        return False
    for symbol in (BOXX_SYMBOL, *CORE_SYMBOLS):
        before = previous_quantities.get(symbol)
        after = current_quantities.get(symbol)
        if before is not None and after is not None and abs(after - before) > 1e-6:
            return False
    return True


def _sell_core(
    legs: Sequence[_Leg],
    wanted: dict[str, int],
    min_trade: float,
    orders: list[RotationOrder],
    blocked: list[tuple[str, int]],
    reasons: list[str],
) -> float:
    """依各腿欲賣股數下單（受 CC 鎖定限制，不轉嫁另一腿），回傳賣出金額。"""
    proceeds = 0.0
    for leg in legs:
        want = min(wanted[leg.symbol], _floor_shares(leg.quantity))
        shares = min(want, leg.sellable)
        if want > shares:
            blocked.append((leg.symbol, want - shares))
            reasons.append(_locked_reason(leg, want - shares))
        if shares > 0 and shares * leg.price >= min_trade:
            orders.append(RotationOrder(leg.symbol, "SELL", shares))
            proceeds += shares * leg.price
    return proceeds


def _buy_boxx(
    boxx: _Leg, amount: float, min_trade: float, orders: list[RotationOrder]
) -> None:
    shares = _floor_shares(amount / boxx.price)
    if shares > 0 and shares * boxx.price >= min_trade:
        orders.append(RotationOrder(BOXX_SYMBOL, "BUY", shares))


def _core_buys(
    legs: Sequence[_Leg], budget: float, has_short_leg: bool, min_trade: float
) -> list[tuple[_Leg, int]]:
    """讓 SPY／QQQ 市值趨於相等地分配預算（只買不賣）。"""
    if not legs or budget <= 0:
        return []
    amounts: list[float]
    if has_short_leg:
        amounts = [budget / 2]
    else:
        first, second = legs
        target = (first.value + second.value + budget) / 2
        first_amount = min(max(target - first.value, 0.0), budget)
        amounts = [first_amount, budget - first_amount]
    buys: list[tuple[_Leg, int]] = []
    for leg, amount in zip(legs, amounts):
        shares = _floor_shares(amount / leg.price)
        if shares > 0 and shares * leg.price >= min_trade:
            buys.append((leg, shares))
    return buys


def plan_core_rotation(
    target: AllocationTarget,
    *,
    nav: Optional[float],
    spendable_cash: Optional[float],
    locked_cash: Optional[float] = 0.0,
    boxx: LegInput,
    spy: LegInput,
    qqq: LegInput,
    min_trade_usd: float = DEFAULT_MIN_TRADE_USD,
    min_action_usd: Optional[float] = None,
) -> RotationPlan:
    """依配置目標產生整股指令；任何必要輸入無效即整份拒絕。

    `stock_first`（體制 A 積極）時核心目標為 0，賣出款保留現金，僅補足 BOXX 下限。
    `min_trade_usd` 為單筆下限；`min_action_usd` 比對整份缺口或整份閒置預算
    （非各腿），積極模式出清核心不受其限制。
    `locked_cash` 為賣出 Put 的擔保現金：計入 BOXX 下限，但永遠不得用於買進。
    """
    if not target.ok:
        return _refused("配置目標不可用：" + "；".join(target.reasons))
    nav_value = _finite(nav)
    if nav_value is None or nav_value <= 0:
        return _refused("帳戶淨值無效")
    cash = _finite(spendable_cash)
    if cash is None or cash < 0:
        return _refused("可動用現金無效")
    locked = _finite(locked_cash)
    if locked is None or locked < 0:
        return _refused("鎖定現金無效")
    min_trade = _finite(min_trade_usd)
    if min_trade is None or min_trade < 0:
        return _refused("最低交易金額無效")
    min_action = 0.0 if min_action_usd is None else _finite(min_action_usd)
    if min_action is None or min_action < 0:
        return _refused("最低行動金額無效")
    boxx_leg = _parse_leg(boxx, (BOXX_SYMBOL,))
    spy_leg = _parse_leg(spy, ("SPY",))
    qqq_leg = _parse_leg(qqq, ("QQQ",))
    if boxx_leg is None or spy_leg is None or qqq_leg is None:
        return _refused("持倉股數或價格缺漏、無效")
    if boxx_leg.quantity < 0:
        return _refused("BOXX 持倉為負數")

    orders: list[RotationOrder] = []
    blocked: list[tuple[str, int]] = []
    reasons: list[str] = []
    long_legs: list[_Leg] = []
    for leg in (spy_leg, qqq_leg):
        if leg.quantity < 0:
            reasons.append(f"{leg.symbol} 為空頭部位，不產生指令")
        else:
            long_legs.append(leg)
    has_short_leg = len(long_legs) < len(CORE_SYMBOLS)

    floor_value = target.boxx_floor * nav_value
    # 擔保現金已補足的部分，BOXX 不必重複持有
    boxx_needed = max(0.0, floor_value - locked)
    above_band = (
        boxx_leg.value / nav_value
        > boxx_needed / nav_value + target.boxx_tolerance + _EPS
    )
    shortfall = floor_value - (boxx_leg.value + cash + locked)

    if target.stock_first:
        proceeds = 0.0
        if target.allow_core_sell:
            wanted = {leg.symbol: _floor_shares(leg.quantity) for leg in long_legs}
            proceeds = _sell_core(
                long_legs, wanted, min_trade, orders, blocked, reasons
            )
        need = boxx_needed - boxx_leg.value
        # 沒有出清核心時，單純補 BOXX 仍受整份最低行動金額限制
        if need > 0 and (proceeds > 0 or need >= min_action):
            _buy_boxx(boxx_leg, min(need, cash + proceeds), min_trade, orders)
        elif above_band and target.allow_core_sell:
            want = min(
                _floor_shares(-need / boxx_leg.price),
                _floor_shares(boxx_leg.quantity),
            )
            shares = min(want, boxx_leg.sellable)
            if want > shares:
                reasons.append(_locked_reason(boxx_leg, want - shares))
            if shares > 0 and shares * boxx_leg.price >= min_trade:
                orders.append(RotationOrder(BOXX_SYMBOL, "SELL", shares))
    elif shortfall > _EPS and shortfall >= max(min_trade, min_action):
        proceeds = 0.0
        capacity = 0.0
        if target.allow_core_sell:
            total = sum(leg.value for leg in long_legs)
            # 另一腿為空頭時，本腿至多承擔一半缺口
            amount = shortfall / 2 if has_short_leg else shortfall
            if total > 0:
                wanted = {
                    leg.symbol: _floor_shares(amount * leg.value / total / leg.price)
                    for leg in long_legs
                }
                proceeds = _sell_core(
                    long_legs, wanted, min_trade, orders, blocked, reasons
                )
            capacity = sum(
                min(leg.sellable * leg.price, amount)
                if has_short_leg
                else leg.sellable * leg.price
                for leg in long_legs
            )
        else:
            reasons.append("目前不允許賣出核心部位")
        if capacity < shortfall - _EPS:
            reasons.append("可賣出的核心部位不足，無法達到 BOXX 下限")
        _buy_boxx(boxx_leg, cash + proceeds, min_trade, orders)
    elif target.allow_core_buy:
        cash_usable = max(0.0, min(cash, -shortfall))
        boxx_max = 0
        if above_band:
            want = min(
                _floor_shares((boxx_leg.value - boxx_needed) / boxx_leg.price),
                _floor_shares(boxx_leg.quantity),
            )
            boxx_max = min(want, boxx_leg.sellable)
            if want > boxx_max:
                reasons.append(_locked_reason(boxx_leg, want - boxx_max))
        budget = cash_usable + boxx_max * boxx_leg.price
        if budget < min_action:
            budget = 0.0
        buys = _core_buys(long_legs, budget, has_short_leg, min_trade)
        need = sum(shares * leg.price for leg, shares in buys) - cash_usable
        boxx_shares = 0
        if need > _EPS:
            boxx_shares = min(boxx_max, math.ceil(need / boxx_leg.price - _EPS))
            if boxx_shares * boxx_leg.price < min_trade:
                # BOXX 賣單低於最低金額：改為只用現金買核心
                boxx_shares = 0
                cash_budget = cash_usable if cash_usable >= min_action else 0.0
                buys = _core_buys(long_legs, cash_budget, has_short_leg, min_trade)
        if boxx_shares > 0:
            orders.append(RotationOrder(BOXX_SYMBOL, "SELL", boxx_shares))
        orders.extend(RotationOrder(leg.symbol, "BUY", shares) for leg, shares in buys)

    short_legs = tuple(leg.symbol for leg in (spy_leg, qqq_leg) if leg.quantity < 0)
    return RotationPlan(True, tuple(orders), tuple(blocked), tuple(reasons), short_legs)


def plan_boxx_sweep(
    target: AllocationTarget,
    *,
    nav: Optional[float],
    spendable_cash: Optional[float],
    locked_cash: Optional[float],
    boxx: LegInput,
    min_action_usd: Optional[float],
) -> Optional[RotationOrder]:
    """總準備金足夠但 BOXX 本身低於下限時，以閒置現金補買 BOXX 至下限。

    缺口 = 下限 × 淨值 − 擔保現金 − BOXX 市值；擔保現金永遠不得動用，
    超過下限的現金保留。任何輸入無效或目標不可用一律回傳 None。
    """
    if not target.ok:
        return None
    floor = _finite(target.boxx_floor)
    nav_value = _finite(nav)
    cash = _finite(spendable_cash)
    locked = _finite(locked_cash)
    min_action = _finite(min_action_usd)
    leg = _parse_leg(boxx, (BOXX_SYMBOL,))
    if (
        floor is None
        or not 0.0 <= floor <= 1.0
        or nav_value is None
        or nav_value <= 0
        or cash is None
        or cash < 0
        or locked is None
        or locked < 0
        or min_action is None
        or min_action < 0
        or leg is None
        or leg.quantity < 0
    ):
        return None
    amount = min(floor * nav_value - locked - leg.value, cash)
    if amount <= 0 or amount < min_action:
        return None
    shares = _floor_shares(amount / leg.price)
    return RotationOrder(BOXX_SYMBOL, "BUY", shares) if shares > 0 else None


def rotation_plan_violations(
    plan: RotationPlan,
    *,
    boxx: LegInput,
    spy: LegInput,
    qqq: LegInput,
    spendable_cash: Optional[float],
) -> tuple[str, ...]:
    """獨立於規劃邏輯的安全檢查；回傳違規說明（不含任何金額或股數）。

    刻意不沿用規劃端的持倉解析與可賣股數計算，避免同一個錯誤同時騙過兩邊。
    """
    legs = {BOXX_SYMBOL: boxx, "SPY": spy, "QQQ": qqq}
    violations: list[str] = []
    sold: dict[str, int] = {}
    bought: set[str] = set()
    buy_usd = 0.0
    sell_usd = 0.0
    for order in plan.orders:
        leg = legs.get(order.symbol)
        if leg is None or leg.symbol != order.symbol:
            violations.append("指令含非核心標的")
            continue
        shares: Any = order.shares
        if isinstance(shares, bool) or not isinstance(shares, int) or shares <= 0:
            violations.append(f"{order.symbol} 股數不是正整數")
            continue
        price = _finite(leg.price)
        if price is None or price <= 0:
            violations.append(f"{order.symbol} 價格無效")
            continue
        if order.side == "BUY":
            bought.add(order.symbol)
            buy_usd += shares * price
        elif order.side == "SELL":
            sold[order.symbol] = sold.get(order.symbol, 0) + shares
            sell_usd += shares * price
        else:
            violations.append(f"{order.symbol} 買賣方向無效")

    for symbol, total in sold.items():
        quantity = _finite(legs[symbol].quantity)
        locked = _finite(legs[symbol].locked_shares)
        if (
            quantity is None
            or locked is None
            or locked < 0
            or total > quantity - locked + _EPS
        ):
            violations.append(f"{symbol} 賣出超過未鎖定持股")
    if bought:
        cash = _finite(spendable_cash)
        if cash is None or cash < 0 or buy_usd > cash + sell_usd + _FUNDING_DUST_USD:
            violations.append("買進金額超過可動用現金與賣出款")
    for symbol in sorted(bought & set(sold)):
        violations.append(f"{symbol} 同時買進與賣出")
    return tuple(violations)


# ---------------------------------------------------------------------------
# 進場資金調度
# ---------------------------------------------------------------------------

# 半美分以下視為浮點誤差，不為此多賣一股
_FUNDING_DUST_USD = 0.005


@dataclass(frozen=True)
class EntryFundingPlan:
    """個股買進的籌資方式。`ok=False` 時不含任何賣單。

    `cc_locked` 為（代號，本次需要但因鎖定而無法賣出的股數）。
    """

    ok: bool
    cash_usd: float
    sells: tuple[RotationOrder, ...]
    sell_usd: float
    boxx_pct_after: Optional[float]  # 0-100，買後 BOXX 市值占淨值
    reserve_pct_after: Optional[float]  # 0-100，買後 BOXX＋現金＋擔保現金占淨值
    cc_locked: tuple[tuple[str, int], ...]
    reasons: tuple[str, ...]


def _funding_refused(
    reasons: Sequence[str], cc_locked: Sequence[tuple[str, int]] = ()
) -> EntryFundingPlan:
    return EntryFundingPlan(
        False, 0.0, (), 0.0, None, None, tuple(cc_locked), tuple(reasons)
    )


def _shares_to_raise(amount: float, price: float) -> int:
    """籌得 `amount` 至少需賣出的整股數。"""
    if amount <= _FUNDING_DUST_USD:
        return 0
    return max(0, math.ceil(amount / price - _EPS))


def plan_entry_funding(
    target: AllocationTarget,
    *,
    nav: Optional[float],
    spendable_cash: Optional[float],
    locked_cash: Optional[float],
    collateral_gap_usd: Optional[float],
    buy_usd: Optional[float],
    boxx: LegInput,
    spy: LegInput,
    qqq: LegInput,
) -> EntryFundingPlan:
    """依序以現金、BOXX 下限以上部分、未鎖定的 SPY／QQQ 籌措買進款。

    無法籌足全額即整份拒絕，不回傳部分方案。`locked_cash` 為賣出 Put 的
    擔保現金：計入 BOXX 下限，但永遠不得動用。籌資單不受最低交易金額限制。
    尚缺 0.005 美元以下視為浮點誤差，不為此多賣一股，也不因此拒絕。
    """
    if not target.ok:
        return _funding_refused(["配置目標不可用：" + "；".join(target.reasons)])
    floor = _finite(target.boxx_floor)
    if floor is None or not 0.0 <= floor <= 1.0:
        return _funding_refused(["BOXX 下限無效"])
    nav_value = _finite(nav)
    min_trade = resolve_min_trade_usd(nav)
    if nav_value is None or min_trade is None:
        return _funding_refused(["帳戶淨值無效"])
    cash = _finite(spendable_cash)
    if cash is None or cash < 0:
        return _funding_refused(["可動用現金無效"])
    locked = _finite(locked_cash)
    if locked is None or locked < 0:
        return _funding_refused(["鎖定現金無效"])
    gap = _finite(collateral_gap_usd)
    if gap is None or gap < 0:
        return _funding_refused(["Short Put 擔保金缺口未知"])
    if gap > 0:
        return _funding_refused(["Short Put 擔保金未足額，暫停進場"])
    buy = _finite(buy_usd)
    if buy is None or buy <= 0:
        return _funding_refused(["買進金額無效"])
    boxx_leg = _parse_leg(boxx, (BOXX_SYMBOL,))
    spy_leg = _parse_leg(spy, ("SPY",))
    qqq_leg = _parse_leg(qqq, ("QQQ",))
    if boxx_leg is None or spy_leg is None or qqq_leg is None:
        return _funding_refused(["持倉股數或價格缺漏、無效"])
    if boxx_leg.quantity < 0:
        return _funding_refused(["BOXX 持倉為負數"])

    reserve = boxx_leg.value + cash + locked
    excess = reserve - floor * nav_value
    if -excess >= min_trade:
        return _funding_refused(["BOXX 低於下限，須先完成核心輪動"])
    excess = max(0.0, excess)

    cash_usd = min(cash, buy, excess)
    rest = buy - cash_usd
    sells: list[RotationOrder] = []

    cc_locked: list[tuple[str, int]] = []
    reasons: list[str] = []
    available = min(boxx_leg.value, excess - cash_usd)
    boxx_want = min(
        _shares_to_raise(rest, boxx_leg.price),
        _floor_shares(available / boxx_leg.price),
    )
    boxx_shares = min(boxx_want, boxx_leg.sellable)
    if boxx_want > boxx_shares:
        cc_locked.append((BOXX_SYMBOL, boxx_want - boxx_shares))
        cause = "鎖定股數未知" if boxx_leg.locked is None else "遭 CC 鎖定"
        reasons.append(f"BOXX 部分持股{cause}，需先平倉 CC 才能賣出")
        # 鎖定未知時不得改賣 SPY／QQQ 代替
        if boxx_leg.locked is None:
            return _funding_refused(reasons, cc_locked)
    boxx_sold = boxx_shares * boxx_leg.price
    if boxx_shares > 0:
        sells.append(RotationOrder(BOXX_SYMBOL, "SELL", boxx_shares))
    rest -= boxx_sold
    sell_usd = boxx_sold

    if target.allow_core_sell:
        # 市值較大者先賣；空頭腿不賣也不補
        core = sorted(
            (leg for leg in (spy_leg, qqq_leg) if leg.quantity > 0),
            key=lambda leg: leg.value,
            reverse=True,
        )
        for leg in core:
            want = min(_shares_to_raise(rest, leg.price), _floor_shares(leg.quantity))
            shares = min(want, leg.sellable)
            if want > shares:
                cc_locked.append((leg.symbol, want - shares))
                cause = "鎖定股數未知" if leg.locked is None else "遭 CC 鎖定"
                reasons.append(f"{leg.symbol} 部分持股{cause}，需先平倉 CC 才能賣出")
            if shares > 0:
                sells.append(RotationOrder(leg.symbol, "SELL", shares))
                rest -= shares * leg.price
                sell_usd += shares * leg.price
    elif rest > _FUNDING_DUST_USD:
        reasons.append("目前不允許賣出核心部位")

    if rest > _FUNDING_DUST_USD:
        reasons.append("可動用資金不足，無法籌足整筆買進款")
        return _funding_refused(reasons, cc_locked)

    # 整股進位多賣的款項留在現金
    return EntryFundingPlan(
        ok=True,
        cash_usd=cash_usd,
        sells=tuple(sells),
        sell_usd=sell_usd,
        boxx_pct_after=(boxx_leg.value - boxx_sold) / nav_value * 100,
        reserve_pct_after=(reserve + sell_usd - boxx_sold - buy) / nav_value * 100,
        cc_locked=tuple(cc_locked),
        reasons=tuple(reasons),
    )
