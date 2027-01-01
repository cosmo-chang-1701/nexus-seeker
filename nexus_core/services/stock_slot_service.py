"""全帳戶個股槽位的非同步服務：進場前檢查、持倉估值與檔數統計。

已登記的現貨持倉是事實來源；另以近期未消化的推播引擎進場卡與尚未鏡像成卡的
T+1 P1 實推紀錄補上尚未登記的部位（跨日防線）。任一讀取失敗一律視為未知（阻擋或回傳 None）。
不快取結果。層級取自引擎持倉與進場卡；總檔數與層級子額度的判定在 `position_tiers`。
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import market_time
from database import push_engine_state as push_state
from database.holdings import (
    HoldingSlotRow,
    get_holding_slot_rows_strict,
    get_user_holdings,
)
from database.orders import get_user_active_orders
from market_analysis.push_engine.position_tiers import (
    CODE_TIER2_UPGRADE_REQUIRED,
    REASON_TIER2_UPGRADE_REQUIRED,
    SLOT_EXCLUDED_SYMBOLS,
    GateDecision,
    PositionTier,
    SlotCounts,
    StockHolding,
    check_new_stock_slot,
    check_total_stock_slots,
    count_stock_slots,
    position_open_risk_usd,
)
from market_analysis.push_engine.space_exhaustion import (
    EMA8_STREAK_MIN,
    SPACE_STREAK_MIN,
    fresh_flag,
)

logger = logging.getLogger(__name__)

# 推播引擎目前寫入進場卡所用的 mode；引擎轉為實推時須一併調整
_ENTRY_CARD_MODE = push_state.MODE_DRY_RUN
_ENTRY_CARD_LOOKBACK_DAYS = 4
_ZERO_QUANTITY_EPS = 1e-9
_GTC_90_LIFETIME = timedelta(days=90)

_TIER_BY_CODE = {
    "TIER1_ATTACK": PositionTier.TIER1_ATTACK,
    "TIER2_HTF_PROBE": PositionTier.TIER2_HTF_PROBE,
    "STAGE0_A": PositionTier.STAGE0_PROBE,
    "STAGE0_B": PositionTier.STAGE0_PROBE,
}
# 同標的多張卡層級不一時的取用順序。
# 進場檢查取受限最多者（Tier 1 沒有子額度，排最後）
_GATE_TIER_PRECEDENCE = (
    PositionTier.TIER2_HTF_PROBE,
    PositionTier.STAGE0_PROBE,
    PositionTier.TIER1_ATTACK,
)
# 估值與統計不得讓 Tier 1 市值因同標的另有探針卡而漏出額度
_VALUATION_TIER_PRECEDENCE = (
    PositionTier.TIER2_HTF_PROBE,
    PositionTier.TIER1_ATTACK,
    PositionTier.STAGE0_PROBE,
)


@dataclass(frozen=True)
class _Book:
    """一次讀取的持倉與待登記紀錄。"""

    rows: list[HoldingSlotRow]
    cards: list[push_state.EntryCard]
    unmirrored: frozenset[str]
    positions: dict[str, push_state.EnginePosition]
    # 最近一個已收盤交易日；None（讀取失敗）時汰弱旗標一律未知
    latest_completed: Optional[str] = None


def _norm(symbol: str) -> str:
    return symbol.strip().upper()


def _is_open(quantity: Optional[float]) -> bool:
    """股數缺值保守視為仍持有。"""
    return quantity is None or abs(quantity) > _ZERO_QUANTITY_EPS


def _positive(value: Optional[float]) -> Optional[float]:
    """有限正數才視為有效，否則 None。"""
    if value is None or isinstance(value, bool):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _today() -> date:
    return datetime.now(market_time.ny_tz).date()


def _since(trade_date: date) -> str:
    return (trade_date - timedelta(days=_ENTRY_CARD_LOOKBACK_DAYS)).isoformat()


def _tier_from_code(code: Optional[str], channel: str) -> PositionTier:
    """缺值依通道給預設；無法辨識的代碼視為 Tier 1。"""
    if code is None:
        code = push_state.default_position_tier(channel)
    return _TIER_BY_CODE.get(code, PositionTier.TIER1_ATTACK)


def _card_tiers(
    cards: Sequence[push_state.EntryCard], precedence: tuple[PositionTier, ...]
) -> dict[str, PositionTier]:
    tiers: dict[str, PositionTier] = {}
    for card in cards:
        symbol = _norm(card.symbol)
        tier = _tier_from_code(card.position_tier, card.channel)
        current = tiers.get(symbol, tier)
        tiers[symbol] = min(current, tier, key=precedence.index)
    return tiers


def _load_book(user_id: int, trade_date: date) -> _Book:
    """讀取順序固定為 T+1 紀錄、帳本鍵、未消化卡、引擎持倉、持倉。

    併發鏡像或消化只會多算、不會遺失層級。任一讀取失敗一律拋出。
    """
    since = _since(trade_date)
    sends = push_state.get_t1_p1_sends(user_id, since)
    card_keys = push_state.get_entry_card_keys(user_id, _ENTRY_CARD_MODE, since)
    cards = push_state.get_unconsumed_entry_cards(user_id, _ENTRY_CARD_MODE, since)
    positions = push_state.get_engine_positions(user_id, _ENTRY_CARD_MODE)
    rows = get_holding_slot_rows_strict(user_id)

    unmirrored: set[str] = set()
    # 已有帳本卡（不論是否消化）的 T+1 紀錄只以卡為準
    for send in sends:
        symbol = _norm(send.symbol)
        sent_date = date.fromisoformat(send.sent_trade_date).isoformat()
        if (symbol, push_state.CHANNEL_CH1, 1, sent_date) not in card_keys:
            unmirrored.add(symbol)
    return _Book(
        rows=rows,
        cards=cards,
        unmirrored=frozenset(unmirrored),
        positions={_norm(p.symbol): p for p in positions},
        latest_completed=_latest_completed_date(),
    )


def _latest_completed_date() -> Optional[str]:
    """只供汰弱旗標的新鮮度判定；失敗不得影響槽位檢查。"""
    try:
        return market_time.get_last_completed_trading_date()
    except Exception:
        logger.warning("取得最近已收盤交易日失敗，汰弱旗標視為未知", exc_info=True)
        return None


def _weakness_flags(
    position: Optional[push_state.EnginePosition], latest_completed: Optional[str]
) -> tuple[Optional[bool], Optional[bool]]:
    """(空間耗盡, 破 8 EMA 未站回)；狀態過期、缺值或無法解讀回 None。"""
    if position is None:
        return None, None
    try:
        return (
            fresh_flag(
                position.space_exhausted_streak,
                position.space_last_eval_date,
                latest_completed,
                SPACE_STREAK_MIN,
            ),
            fresh_flag(
                position.ema8_below_streak,
                position.ema8_eval_date,
                latest_completed,
                EMA8_STREAK_MIN,
            ),
        )
    except Exception:
        logger.warning(
            "汰弱旗標解讀失敗，視為未知 (symbol=%s)", position.symbol, exc_info=True
        )
        return None, None


def _held_lots(book: _Book, precedence: tuple[PositionTier, ...]) -> list[StockHolding]:
    """持倉列；層級依序取引擎持倉、未消化卡（依 precedence），皆無則 Tier 1。"""
    card_tiers = _card_tiers(book.cards, precedence)
    lots: list[StockHolding] = []
    for row in book.rows:
        symbol = _norm(row.symbol)
        position = book.positions.get(symbol)
        tier = (
            _tier_from_code(position.position_tier, position.channel)
            if position is not None
            else card_tiers.get(symbol, PositionTier.TIER1_ATTACK)
        )
        exhausted, below_ema8 = _weakness_flags(position, book.latest_completed)
        lots.append(
            StockHolding(
                symbol=row.symbol,
                tier=tier,
                quantity=row.quantity,
                market_value=None,
                buy_and_hold=row.buy_and_hold,
                space_exhausted=exhausted,
                below_ema8_unreclaimed=below_ema8,
            )
        )
    return lots


def _card_lot(card: push_state.EntryCard, tier: PositionTier) -> StockHolding:
    """待登記進場卡（股數欄位未知）；估值缺任一要素即為 None。"""
    shares = _positive(card.target_shares)
    entry = _positive(card.entry_price)
    stop = _positive(card.stop_price)
    value: Optional[float] = None
    risk: Optional[float] = None
    if shares is not None and entry is not None:
        value = shares * entry
        if stop is not None and stop <= entry:
            risk = (entry - stop) * shares
    return StockHolding(
        symbol=_norm(card.symbol),
        tier=tier,
        quantity=None,
        market_value=value,
        open_risk=risk,
    )


def _pending_lots(book: _Book, *, merge_tiers: bool) -> list[StockHolding]:
    """尚無持倉的未消化進場卡與未鏡像 T+1 實推標的。

    merge_tiers=True（進場檢查）：同標的各列一律取受限最多的層級；
    否則各卡用自己的層級，未鏡像紀錄為 Tier 1。
    """
    # 股數 0 的列不算持有，該標的的待登記紀錄仍須占槽
    held = {_norm(r.symbol) for r in book.rows if _is_open(r.quantity)}
    card_tiers = _card_tiers(book.cards, _GATE_TIER_PRECEDENCE) if merge_tiers else {}
    lots = [
        _card_lot(
            card,
            card_tiers.get(
                _norm(card.symbol),
                _tier_from_code(card.position_tier, card.channel),
            ),
        )
        for card in book.cards
        if _norm(card.symbol) not in held
    ]
    lots.extend(
        StockHolding(
            symbol=symbol,
            tier=card_tiers.get(symbol, PositionTier.TIER1_ATTACK),
            quantity=None,
            market_value=None,
        )
        for symbol in sorted(book.unmirrored - held)
    )
    return lots


def _add_on_lots(book: _Book, held: Sequence[StockHolding]) -> list[StockHolding]:
    """已持有標的的未消化加碼卡（stage >= 2），供市值與風險額度計入。

    層級沿用持倉的生效層級（不取卡片層級，升級卡不得提早釋出 Tier 2 額度）。
    """
    open_lots = {_norm(lot.symbol): lot for lot in held if _is_open(lot.quantity)}
    lots: list[StockHolding] = []
    for card in book.cards:
        base = open_lots.get(_norm(card.symbol))
        if base is None or card.stage < 2:
            continue
        lot = _card_lot(card, base.tier)
        entry = _positive(card.entry_price)
        stop = _positive(card.stop_price)
        # 停損高於進場價代表沒有虧損風險，非缺值
        if lot.market_value is not None and entry is not None and stop is not None:
            if stop > entry:
                lot = replace(lot, open_risk=0.0)
        lots.append(replace(lot, buy_and_hold=base.buy_and_hold, pending_add_on=True))
    return lots


async def check_stock_slot(
    user_id: int,
    symbol: str,
    tier: PositionTier = PositionTier.TIER1_ATTACK,
    *,
    is_upgrade: bool = False,
) -> GateDecision:
    """檢查使用者能否以指定層級為 symbol 進場；任一讀取失敗一律阻擋。

    `is_upgrade=True`（Tier 2 升級 Tier 1）只檢查總檔數。
    """
    try:
        book = await asyncio.to_thread(_load_book, user_id, _today())
        target = _norm(symbol)
        # target 本身的待登記紀錄不占槽，否則會讓它以「已占槽位」突破硬頂
        lots = _held_lots(book, _GATE_TIER_PRECEDENCE) + [
            lot for lot in _pending_lots(book, merge_tiers=True) if lot.symbol != target
        ]
        if is_upgrade:
            return check_total_stock_slots(lots, symbol)
        decision = check_new_stock_slot(lots, symbol, tier)
        if (
            decision.allowed
            and tier == PositionTier.TIER1_ATTACK
            and any(
                _norm(card.symbol) == target
                and _tier_from_code(card.position_tier, card.channel)
                == PositionTier.TIER2_HTF_PROBE
                for card in book.cards
            )
        ):
            return GateDecision(
                False, CODE_TIER2_UPGRADE_REQUIRED, REASON_TIER2_UPGRADE_REQUIRED
            )
        return decision
    except Exception:
        logger.warning(
            "個股槽位檢查讀取失敗，阻擋進場 (user_id=%s, symbol=%s)",
            user_id,
            symbol,
            exc_info=True,
        )
        return check_total_stock_slots(None, symbol)


def _gtc90_live(created_at: object, now_utc: datetime) -> bool:
    """`created_at`（UTC）是否仍在 GTC_90 的 90 天效期內；缺值或無法解析回 False。"""
    try:
        created = datetime.strptime(str(created_at), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return now_utc - created.replace(tzinfo=timezone.utc) <= _GTC_90_LIFETIME


def _order_stop(
    orders: Sequence[Mapping[str, Any]],
    symbol: str,
    shares: Optional[float],
    now_utc: datetime,
) -> Optional[float]:
    """symbol 恰有一張有效 GTC_90 STOP MARKET 賣單且涵蓋全部持股時回其觸發價。"""
    if shares is None:
        return None
    live = [
        order
        for order in orders
        if _norm(str(order.get("symbol") or "")) == symbol
        and str(order.get("side") or "").upper() == "SELL"
        and str(order.get("order_type") or "").upper() == "STOP"
        and str(order.get("validity") or "").upper() == "GTC_90"
        and _gtc90_live(order.get("created_at"), now_utc)
    ]
    if len(live) != 1:
        return None
    quantity = _number(live[0].get("quantity"))
    if quantity is None or quantity < shares - _ZERO_QUANTITY_EPS:
        return None
    return _number(live[0].get("stop_price"))


def _number(value: object) -> Optional[float]:
    """數值型別的有限正數，否則 None。"""
    return _positive(value) if isinstance(value, (int, float)) else None


def _held_shares(rows: Sequence[HoldingSlotRow]) -> dict[str, Optional[float]]:
    """各標的多頭總股數；任一未平倉列股數未知或非正即為 None。"""
    totals: dict[str, Optional[float]] = {}
    for row in rows:
        if not _is_open(row.quantity):
            continue
        symbol = _norm(row.symbol)
        total = totals.get(symbol, 0.0)
        shares = _positive(row.quantity)
        totals[symbol] = None if total is None or shares is None else total + shares
    return totals


def _average_costs(holdings: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """各標的登記持股的加權均價；任一列股數或均價缺值、非正即不給。"""
    sums: dict[str, tuple[float, float]] = {}
    invalid: set[str] = set()
    for row in holdings:
        symbol = _norm(str(row.get("symbol") or ""))
        quantity = _number(row.get("quantity"))
        avg_cost = _number(row.get("avg_cost"))
        if quantity is None or avg_cost is None:
            invalid.add(symbol)
            continue
        shares, cost = sums.get(symbol, (0.0, 0.0))
        sums[symbol] = (shares + quantity, cost + quantity * avg_cost)
    return {
        symbol: cost / shares
        for symbol, (shares, cost) in sums.items()
        if symbol not in invalid
    }


def _load_stop_sources(
    user_id: int,
) -> tuple[Optional[list[Mapping[str, Any]]], dict[str, float]]:
    """(實際委託單, 登記均價)。委託單讀取失敗回 None（不等於沒有委託單）。"""
    orders: Optional[list[Mapping[str, Any]]] = None
    avg_costs: dict[str, float] = {}
    try:
        orders = get_user_active_orders(user_id)
    except Exception:
        logger.warning(
            "停損委託單讀取失敗，視為未知 (user_id=%s)", user_id, exc_info=True
        )
    try:
        avg_costs = _average_costs(get_user_holdings(user_id))
    except Exception:
        logger.warning(
            "持倉均價讀取失敗，視為未知 (user_id=%s)", user_id, exc_info=True
        )
    return orders, avg_costs


def _value_lot(
    lot: StockHolding,
    price: Optional[float],
    position: Optional[push_state.EnginePosition],
    entry_card: Optional[push_state.EntryCard],
    order_stop: Optional[float],
    holding_avg_cost: Optional[float],
    orders_known: bool,
) -> StockHolding:
    """持倉列估值；非多頭或股數未知者不計風險與 R。

    停損取引擎停損與實際委託單中較低者（只有其一即用該者），皆無或委託單讀取失敗
    （`orders_known=False`）則風險未知；均價優先用引擎持倉。浮盈 R 只由引擎持倉推得。
    """
    quantity = lot.quantity
    if quantity is None:
        return lot
    value = None if price is None else quantity * price
    risk: Optional[float] = None
    unrealized_r: Optional[float] = None
    if quantity > 0:
        avg_cost = _positive(position.avg_cost) if position is not None else None
        engine_stop = _positive(position.stop_price) if position is not None else None
        stops = [s for s in (engine_stop, order_stop) if s is not None]
        if stops and orders_known:
            risk = position_open_risk_usd(
                avg_cost if avg_cost is not None else holding_avg_cost,
                min(stops),
                quantity,
            )
        first_stop = (
            _positive(entry_card.stop_price) if entry_card is not None else None
        )
        if (
            price is not None
            and avg_cost is not None
            and first_stop is not None
            and first_stop < avg_cost
        ):
            unrealized_r = (price - avg_cost) / (avg_cost - first_stop)
    return replace(lot, market_value=value, open_risk=risk, unrealized_r=unrealized_r)


async def load_valued_lots(
    user_id: int, price_of: Callable[[str], Awaitable[Optional[float]]]
) -> Optional[tuple[StockHolding, ...]]:
    """持倉與待登記部位的市值、停損風險與浮盈 R；缺要素的欄位為 None。

    持倉／引擎紀錄任一讀取（含報價呼叫拋出例外）失敗回傳 None；委託單讀取失敗時持股的
    停損風險一律為 None，均價讀取失敗只影響依賴它者。非個股標的與非 Tier 2 的長期持有列不取報價
    （長期持有的 Tier 2 仍計入 Tier 2 額度與風險，須估值）。
    """
    try:
        book = await asyncio.to_thread(_load_book, user_id, _today())
        entry_cards = await asyncio.to_thread(
            push_state.get_entry_cards_by_id,
            user_id,
            _ENTRY_CARD_MODE,
            [
                p.entry_card_id
                for p in book.positions.values()
                if p.entry_card_id is not None
            ],
        )
        orders, avg_costs = await asyncio.to_thread(_load_stop_sources, user_id)
        shares = _held_shares(book.rows)
        now_utc = datetime.now(timezone.utc)
        prices: dict[str, Optional[float]] = {}
        lots: list[StockHolding] = []
        held = _held_lots(book, _VALUATION_TIER_PRECEDENCE)
        for lot in held:
            symbol = _norm(lot.symbol)
            if (
                (lot.buy_and_hold and lot.tier != PositionTier.TIER2_HTF_PROBE)
                or symbol in SLOT_EXCLUDED_SYMBOLS
                or not _is_open(lot.quantity)
            ):
                lots.append(lot)
                continue
            if symbol not in prices:
                prices[symbol] = _positive(await price_of(symbol))
            position = book.positions.get(symbol)
            card_id = position.entry_card_id if position is not None else None
            entry_card = entry_cards.get(card_id) if card_id is not None else None
            lots.append(
                _value_lot(
                    lot,
                    prices[symbol],
                    position,
                    entry_card,
                    _order_stop(orders or [], symbol, shares.get(symbol), now_utc),
                    avg_costs.get(symbol),
                    orders is not None,
                )
            )
        return (
            *lots,
            *_add_on_lots(book, held),
            *_pending_lots(book, merge_tiers=False),
        )
    except Exception:
        logger.warning(
            "個股持倉估值讀取失敗，視為未知 (user_id=%s)", user_id, exc_info=True
        )
        return None


async def load_slot_counts(user_id: int) -> Optional[SlotCounts]:
    """僅計已登記持倉的槽位（與持倉清單一致）；讀取失敗回傳 None。"""
    try:
        book = await asyncio.to_thread(_load_book, user_id, _today())
        return count_stock_slots(_held_lots(book, _VALUATION_TIER_PRECEDENCE))
    except Exception:
        logger.warning(
            "個股槽位統計讀取失敗，視為未知 (user_id=%s)", user_id, exc_info=True
        )
        return None


async def has_pending_card(user_id: int, symbol: str) -> Optional[bool]:
    """回看期間內是否有 symbol 的未消化進場卡或未鏡像 T+1 實推；讀取失敗回傳 None。"""
    try:
        book = await asyncio.to_thread(_load_book, user_id, _today())
        target = _norm(symbol)
        return target in book.unmirrored or any(
            _norm(card.symbol) == target for card in book.cards
        )
    except Exception:
        logger.warning(
            "進場卡讀取失敗，視為未知 (user_id=%s, symbol=%s)",
            user_id,
            symbol,
            exc_info=True,
        )
        return None
