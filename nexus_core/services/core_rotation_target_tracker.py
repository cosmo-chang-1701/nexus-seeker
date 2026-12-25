"""核心輪動的跨日狀態：目標識別追蹤與同日資金指令帳本（皆存於 `kv_cache`）。

兩個鍵的前綴都不在去重清除白名單內。帳本的鍵含交易日（毀損列只擋當日），
舊日的列於寫入時清除。

- 目標追蹤：記錄目標識別是否曾改變（A→B→A 之間沒有出卡也要能察覺）。
- 資金帳本：任一卡發出資金／股數指令後，在持股反映全部指令腿之前，不得再
  發動用資金或賣股的進場卡。讀取失敗一律視為不可動用（fail-closed）。

日誌只記例外類型，不得含股數。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping, Optional, Sequence

from database.cache import (
    get_kv_cache_or_raise,
    purge_stale_kv_cache_by_prefix,
    save_kv_cache,
)
from market_analysis.regime_allocation import OrderSide, RotationOrder

logger = logging.getLogger(__name__)

_TARGET_KEY_PREFIX = "core_rotation_target_"
_FUNDING_KEY_PREFIX = "core_rotation_funding_"
_VERSION = 1
_FUNDING_VERSION = 2
_FUNDING_RETENTION_DAYS = 3

# 持股變動達指令股數的這個比例才視為「已依指令更新」
_REFLECTED_RATIO = 0.95
_EPS = 1e-6

# 帳本為讀後寫，避免兩張卡同時記錄時互相覆蓋
_funding_lock = asyncio.Lock()


def _warn(what: str, user_id: int, error: Exception) -> None:
    logger.warning(
        "[CoreRotation] %s失敗 (uid=%s): %s", what, user_id, type(error).__name__
    )


def _iso_date(raw: object) -> date:
    if not isinstance(raw, str):
        raise ValueError("日期型別異常")
    return date.fromisoformat(raw)


def _number(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("數值型別異常")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("數值非有限")
    return value


# ---------------------------------------------------------------------------
# 目標追蹤
# ---------------------------------------------------------------------------


def _parse_target(raw: Any) -> tuple[str, Optional[date]]:
    """回傳（目標識別，最近一次改變日）；格式不符拋出例外。"""
    if raw["v"] != _VERSION:
        raise ValueError("版本不符")
    _iso_date(raw["date"])
    key, changed_on = raw["key"], raw["changed_on"]
    if not isinstance(key, str) or not key:
        raise ValueError("目標識別異常")
    return key, None if changed_on is None else _iso_date(changed_on)


async def load_target_changed_since(user_id: int, last_record_date: date) -> bool:
    """目標在 `last_record_date` 之後是否改變過；缺值、毀損或讀取失敗回 False。"""
    try:
        raw = await asyncio.to_thread(
            get_kv_cache_or_raise, f"{_TARGET_KEY_PREFIX}{user_id}"
        )
        if raw is None:
            logger.warning("[CoreRotation] 尚無目標追蹤紀錄 (uid=%s)", user_id)
            return False
        _, changed_on = _parse_target(raw)
    except Exception as e:
        _warn("目標追蹤讀取", user_id, e)
        return False
    return changed_on is not None and changed_on > last_record_date


async def record_target_key(user_id: int, trade_date: date, key: Optional[str]) -> None:
    """記錄當日目標識別；`key` 為 None（尚待確認）時不寫入。任何失敗只記警告。"""
    if key is None:
        return
    name = f"{_TARGET_KEY_PREFIX}{user_id}"
    try:
        raw = await asyncio.to_thread(get_kv_cache_or_raise, name)
    except ValueError as e:
        # 內容毀損：視為首次寫入覆蓋
        _warn("目標追蹤解析", user_id, e)
        raw = None
    except Exception as e:
        # 讀取失敗時不寫入，以免洗掉改變日
        _warn("目標追蹤讀取", user_id, e)
        return

    changed_on: Optional[date] = None
    if raw is not None:
        try:
            previous, changed_on = _parse_target(raw)
            if previous != key:
                changed_on = trade_date
        except Exception as e:
            _warn("目標追蹤解析", user_id, e)
            changed_on = None
    value = {
        "v": _VERSION,
        "date": trade_date.isoformat(),
        "key": key,
        "changed_on": None if changed_on is None else changed_on.isoformat(),
    }
    if not await save_kv_cache(name, value):
        logger.warning("[CoreRotation] 目標追蹤寫入失敗 (uid=%s)", user_id)


# ---------------------------------------------------------------------------
# 同日資金指令帳本
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundingLeg:
    """一張卡的一筆指示股數。

    `before` 為出卡當時持股；`forgiven` 為出卡時同標的同方向舊指令已容許的
    未成交股數（只影響解除阻擋，不影響可賣股數的扣除）。
    """

    card_id: str
    symbol: str
    side: OrderSide
    shares: float
    before: float
    forgiven: float = 0.0


@dataclass(frozen=True)
class FundingLedger:
    """當日帳本（依出卡順序）；`read_failed=True` 時不得據以動用資金。"""

    legs: tuple[FundingLeg, ...] = ()
    read_failed: bool = False

    @property
    def symbols(self) -> tuple[str, ...]:
        """核對帳本所需持股的標的。"""
        return tuple(dict.fromkeys(leg.symbol for leg in self.legs))


def _groups(ledger: FundingLedger) -> dict[tuple[str, str], list[FundingLeg]]:
    groups: dict[tuple[str, str], list[FundingLeg]] = {}
    for leg in ledger.legs:
        groups.setdefault((leg.symbol, leg.side), []).append(leg)
    return groups


def _remainder(group: Sequence[FundingLeg], quantity: Optional[float]) -> float:
    """同標的同方向指令尚未成交的股數；持股未知視為全部未成交。

    以最早一張卡的基準持股衡量累計成交。
    """
    total = sum(leg.shares for leg in group)
    if quantity is None or not math.isfinite(quantity):
        return total
    delta = quantity - group[0].before
    moved = delta if group[0].side == "BUY" else -delta
    return max(0.0, total - max(0.0, moved))


def _is_reflected(group: Sequence[FundingLeg], quantity: Optional[float]) -> bool:
    """最新一張卡的指令是否已約略反映在持股（僅用於解除阻擋）。"""
    if quantity is None or not math.isfinite(quantity):
        return False
    latest = group[-1]
    allowed = latest.forgiven + latest.shares * (1.0 - _REFLECTED_RATIO)
    return _remainder(group, quantity) <= allowed + _EPS


def unreflected_legs(
    ledger: FundingLedger, quantities: Mapping[str, Optional[float]]
) -> tuple[FundingLeg, ...]:
    """持股尚未反映的指令腿；持股未知視為尚未反映。"""
    pending: list[FundingLeg] = []
    for (symbol, _), group in _groups(ledger).items():
        if not _is_reflected(group, quantities.get(symbol)):
            pending.extend(group)
    return tuple(pending)


def pending_sell_shares(
    ledger: FundingLedger, quantities: Mapping[str, Optional[float]]
) -> dict[str, float]:
    """各標的已指示賣出但尚未成交的確切股數（不套用解除阻擋的容許值）。"""
    result: dict[str, float] = {}
    for (symbol, side), group in _groups(ledger).items():
        if side != "SELL":
            continue
        remaining = _remainder(group, quantities.get(symbol))
        if remaining > _EPS:
            result[symbol] = remaining
    return result


def _funding_prefix(user_id: int) -> str:
    return f"{_FUNDING_KEY_PREFIX}{user_id}_"


def _funding_key(user_id: int, trade_date: date) -> str:
    return f"{_funding_prefix(user_id)}{trade_date.isoformat()}"


def _parse_funding_leg(raw: Any) -> FundingLeg:
    card_id, symbol, side = raw["card"], raw["symbol"], raw["side"]
    shares, before = _number(raw["shares"]), _number(raw["before"])
    forgiven = _number(raw["forgiven"])
    if (
        not isinstance(card_id, str)
        or not card_id
        or not isinstance(symbol, str)
        or not symbol
        or shares <= 0
        or forgiven < 0
    ):
        raise ValueError("指令腿異常")
    if side == "BUY":
        return FundingLeg(card_id, symbol, "BUY", shares, before, forgiven)
    if side == "SELL":
        return FundingLeg(card_id, symbol, "SELL", shares, before, forgiven)
    raise ValueError("買賣方向異常")


async def load_funding_ledger(user_id: int, trade_date: date) -> FundingLedger:
    """`trade_date` 的帳本；無紀錄回空帳本。永不拋例外。

    讀取失敗或當日列毀損回 `read_failed=True`；毀損列不影響次一交易日。
    """
    try:
        raw = await asyncio.to_thread(
            get_kv_cache_or_raise, _funding_key(user_id, trade_date)
        )
        if raw is None:
            return FundingLedger()
        if raw["v"] != _FUNDING_VERSION:
            raise ValueError("版本不符")
        if _iso_date(raw["date"]) != trade_date:
            raise ValueError("帳本日期不符")
        legs = tuple(_parse_funding_leg(item) for item in raw["legs"])
    except Exception as e:
        _warn("資金帳本讀取", user_id, e)
        return FundingLedger(read_failed=True)
    return FundingLedger(legs)


async def _save_funding_ledger(
    user_id: int, trade_date: date, legs: Sequence[FundingLeg]
) -> bool:
    value = {
        "v": _FUNDING_VERSION,
        "date": trade_date.isoformat(),
        "legs": [
            {
                "card": leg.card_id,
                "symbol": leg.symbol,
                "side": leg.side,
                "shares": leg.shares,
                "before": leg.before,
                "forgiven": leg.forgiven,
            }
            for leg in legs
        ],
    }
    return await save_kv_cache(_funding_key(user_id, trade_date), value)


async def record_funding_instruction(
    user_id: int,
    trade_date: date,
    card_id: str,
    orders: Sequence[RotationOrder],
    quantities: Mapping[str, Optional[float]],
    *,
    protective: bool = False,
) -> bool:
    """送卡前記錄該卡的全部股數指令（含個股買進）與出卡當時持股。

    回傳 False 代表未記錄，呼叫端不得送出該卡。沒有指令時回傳 True。
    同一 `card_id` 以相同指令重複記錄不累加，指令不同則拒絕；卡片未送達須呼叫
    `release_funding_instruction`。他卡指令尚未反映在持股時一律拒絕，唯有
    `protective=True`（體制 C 防守賣出，僅限賣單）可併記。`quantities` 須涵蓋
    本次指令與既有帳本的標的（讀取成功且無持倉為 0.0）。
    """
    if not orders:
        return True
    if not card_id or (protective and any(o.side != "SELL" for o in orders)):
        return False
    wanted: dict[tuple[str, OrderSide], float] = {}
    for order in orders:
        if order.shares <= 0:
            return False
        key = (order.symbol, order.side)
        wanted[key] = wanted.get(key, 0.0) + float(order.shares)
    async with _funding_lock:
        ledger = await load_funding_ledger(user_id, trade_date)
        if ledger.read_failed:
            return False
        same_card = {
            (leg.symbol, leg.side): leg.shares
            for leg in ledger.legs
            if leg.card_id == card_id
        }
        if same_card:
            return same_card == wanted
        if not protective and unreflected_legs(ledger, quantities):
            logger.warning("[CoreRotation] 尚有未反映的資金指令 (uid=%s)", user_id)
            return False
        # 全部成交的舊指令與已反映的買進移除；未成交的賣出股數保留供扣除
        groups = {
            (symbol, side): group
            for (symbol, side), group in _groups(ledger).items()
            if _remainder(group, quantities.get(symbol)) > _EPS
            and not (side == "BUY" and _is_reflected(group, quantities.get(symbol)))
        }
        kept = [leg for leg in ledger.legs if (leg.symbol, leg.side) in groups]
        for (symbol, side), shares in wanted.items():
            quantity = quantities.get(symbol)
            if quantity is None or not math.isfinite(quantity):
                logger.warning("[CoreRotation] 資金帳本缺持股 (uid=%s)", user_id)
                return False
            older = groups.get((symbol, side))
            forgiven = 0.0
            if older is not None:
                forgiven = (
                    _remainder(older, quantity)
                    if _is_reflected(older, quantity)
                    else older[-1].forgiven
                )
            kept.append(
                FundingLeg(card_id, symbol, side, shares, float(quantity), forgiven)
            )
        if not await _save_funding_ledger(user_id, trade_date, kept):
            return False
    await purge_stale_kv_cache_by_prefix(
        (_funding_prefix(user_id),), _FUNDING_RETENTION_DAYS
    )
    return True


async def release_funding_instruction(
    user_id: int, trade_date: date, card_id: str
) -> bool:
    """撤銷未送達卡片的指令；回傳 False 代表未撤銷。查無該卡回傳 True。"""
    async with _funding_lock:
        ledger = await load_funding_ledger(user_id, trade_date)
        if ledger.read_failed:
            return False
        kept = [leg for leg in ledger.legs if leg.card_id != card_id]
        if len(kept) == len(ledger.legs):
            return True
        return await _save_funding_ledger(user_id, trade_date, kept)
