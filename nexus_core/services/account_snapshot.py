"""帳戶快照轉接層：NAV、BOXX 持股與報價、指定標的持股、安全提領紅線。

嚴格區分「沒有」與「未知」：讀取成功且確實沒有持倉列時持股為 0.0；任何讀取
失敗或缺值一律為 None，並在 unknown_reasons 說明。本模組不做任何資料庫寫入。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from database.cache import get_kv_cache
from database.holdings import _strict_quantity, get_holding_quantities_strict
from database.mdd_guard_state import list_trade_metadata
from database.user_settings import get_cash_reserve_strict
from market_analysis.payout_coverage import short_put_collateral
from market_analysis.push_engine.capital_guard import CORE_BASE_INDEX_SYMBOLS
from market_analysis.trading_orchestration import (
    SAFETY_PAYOUT_BASE,
    SAFETY_PAYOUT_LIQUIDITY_STRESS,
    get_safety_payout_threshold,
)
from services import market_data_service
from services.trading_service import TradingService

logger = logging.getLogger(__name__)

_BOXX = "BOXX"
_ROTATION_SYMBOLS = ("SPY", "QQQ", _BOXX)
_ET_ZONE = ZoneInfo("America/New_York")
_RRP_CHANGE_KEY = "macro_rrp_change_30d"
# 未過期 put（多空皆計）的口數上限，超過視為資料毀損
_MAX_PUT_CONTRACTS = 5_000

_REASON_HOLDINGS_READ = "持倉讀取失敗"
_REASON_BOXX_QUOTE = "BOXX 報價缺失"
_REASON_CASH = "現金儲備未設定或讀取失敗"
_REASON_NAV_INCOMPLETE = "NAV 不完整（缺報價或部位）"
_REASON_NAV_ERROR = "NAV 計算失敗"
_REASON_NAV_QUANTITY = "持倉數量缺失，無法計算 NAV"


@dataclass(frozen=True)
class RotationLeg:
    """輪動用單一標的部位；各欄位 None 一律代表未知。"""

    symbol: str
    quantity: Optional[float]  # 帶正負號；讀取成功且無此列 → 0.0
    price: Optional[float]
    price_time: Optional[int]  # 報價時間（epoch 秒）；是否過期由呼叫端判定
    cc_locked_shares: Optional[float]  # None = 未知，呼叫端須視為全數鎖定


@dataclass(frozen=True)
class AccountSnapshot:
    nav: Optional[float]
    boxx_shares: Optional[float]
    boxx_price: Optional[float]
    held_qty: dict[
        str, Optional[float]
    ]  # 只含查詢的標的；讀取成功且無此列 → 0.0；未知 → None
    red_line: float
    unknown_reasons: tuple[str, ...]
    non_boxx_equity: Optional[float] = None
    cash: Optional[float] = None  # 現金儲備；未讀取或讀取失敗為 None
    core_index_equity: Optional[float] = (
        None  # 核心指數基地（SPY／QQQ）市值；未讀取或失敗為 None
    )
    rotation_legs: Optional[dict[str, RotationLeg]] = None  # 未要求時為 None
    # 短 put 占用的擔保金（美元）；None = 未要求或未知
    short_put_collateral: Optional[float] = None


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


async def _load_quote(symbol: str) -> tuple[Optional[float], Optional[int]]:
    """回傳 (價格, 報價時間)；價格缺失時兩者皆 None，時間無效僅時間為 None。"""
    try:
        quote = await market_data_service.get_quote(symbol)
        price = _positive(quote.get("c")) if quote else None
        if price is None:
            return None, None
        stamp = _positive(quote.get("t"))
    except Exception as e:
        logger.warning(f"{symbol} 報價讀取失敗: {e}")
        return None, None
    return price, int(stamp) if stamp is not None else None


def _cc_locked_shares(
    symbol: str, rows: Sequence[tuple[str, Optional[str]]], today: date
) -> Optional[float]:
    """未到期（含當日到期）空頭 call 鎖住的股數；任一列無法判讀回傳 None。

    長 call 不抵銷短 call，put 不鎖股。
    """
    locked = 0.0
    for row_symbol, raw_metadata in rows:
        if row_symbol != symbol:
            continue
        try:
            meta = json.loads(raw_metadata or "")
            opt_type = str(meta.get("opt_type") or "").lower()
        except (ValueError, TypeError, AttributeError):
            return None
        if opt_type == "put":
            continue
        if opt_type != "call":
            return None
        quantity = _strict_quantity(raw_metadata)
        if quantity is None:
            return None
        if quantity >= 0.0:
            continue
        try:
            expiry = date.fromisoformat(str(meta.get("expiry")))
        except ValueError:
            return None
        if expiry < today:
            continue
        locked += 100.0 * math.ceil(abs(quantity))
    return _finite(locked)


def _put_collateral(
    rows: Sequence[tuple[str, Optional[str]]], today: date
) -> Optional[float]:
    """全部標的未到期（含當日到期）短 put 的擔保金；任一列無法判讀回傳 None。

    先逐列嚴格驗證，再交由 short_put_collateral 做價差配對（僅限同標的、同到期）。
    """
    puts: list[dict[str, Any]] = []
    contracts = 0.0
    for row_symbol, raw_metadata in rows:
        try:
            meta = json.loads(raw_metadata or "")
            opt_type = str(meta.get("opt_type") or "").lower()
        except (ValueError, TypeError, AttributeError):
            return None
        if opt_type == "call":
            continue
        if opt_type != "put":
            return None
        try:
            expiry = date.fromisoformat(str(meta.get("expiry")))
        except ValueError:
            return None
        if expiry < today:
            continue
        quantity = _strict_quantity(raw_metadata)
        strike = _positive(meta.get("strike"))
        if (
            quantity is None
            or quantity == 0.0
            or not quantity.is_integer()
            or strike is None
        ):
            return None
        # 配對會按口數展開清單，毀損的巨大口數會耗盡記憶體
        contracts += abs(quantity)
        if contracts > _MAX_PUT_CONTRACTS:
            return None
        puts.append(
            {
                "symbol": row_symbol,
                "opt_type": opt_type,
                "expiry": expiry.isoformat(),
                "strike": strike,
                "quantity": quantity,
            }
        )
    return _finite(short_put_collateral(puts))


async def _load_rotation_legs(
    user_id: int,
    holdings: Optional[dict[str, Optional[float]]],
    boxx_quote: tuple[Optional[float], Optional[int]],
    today: date,
) -> tuple[dict[str, RotationLeg], Optional[float]]:
    """回傳 (輪動部位, 短 put 擔保金)；期權列只讀一次。"""
    rows: Optional[list[tuple[str, Optional[str]]]]
    try:
        rows = await asyncio.to_thread(list_trade_metadata, user_id)
    except Exception as e:
        logger.warning(f"期權持倉讀取失敗 (UID: {user_id}): {e}")
        rows = None

    legs: dict[str, RotationLeg] = {}
    for symbol in _ROTATION_SYMBOLS:
        price, price_time = boxx_quote if symbol == _BOXX else await _load_quote(symbol)
        legs[symbol] = RotationLeg(
            symbol=symbol,
            quantity=None if holdings is None else holdings.get(symbol, 0.0),
            price=price,
            price_time=price_time,
            cc_locked_shares=(
                None if rows is None else _cc_locked_shares(symbol, rows, today)
            ),
        )
    return legs, None if rows is None else _put_collateral(rows, today)


async def _load_core_index_equity(
    holdings: Optional[dict[str, Optional[float]]],
    wanted: tuple[str, ...],
    reasons: list[str],
    legs: Optional[dict[str, RotationLeg]] = None,
) -> Optional[float]:
    """僅針對實際持有（qty > 0）的核心指數 SPY／QQQ 查詢報價並加總市值；未持有時零額外 API 呼叫。"""
    if holdings is None:
        return None
    core_symbols = sorted(CORE_BASE_INDEX_SYMBOLS)
    missing_qty = False
    for symbol in core_symbols:
        if holdings.get(symbol, 0.0) is None:
            if symbol not in wanted:
                reasons.append(f"{symbol} 持股數量缺失")
            missing_qty = True
    if missing_qty:
        return None

    total = 0.0
    for symbol in core_symbols:
        qty = holdings.get(symbol, 0.0)
        assert qty is not None
        if qty <= 0.0:
            continue
        # 已查過輪動部位時沿用同一份報價，避免重複呼叫
        price = (
            legs[symbol].price
            if legs is not None and symbol in legs
            else (await _load_quote(symbol))[0]
        )
        if price is None:
            reasons.append(f"{symbol} 報價缺失")
            return None
        total += qty * price
    return total


async def _load_nav(
    bot: Any,
    user_id: int,
    holdings: Optional[dict[str, Optional[float]]],
    reasons: list[str],
) -> tuple[Optional[float], Optional[float]]:
    try:
        cash = await asyncio.to_thread(get_cash_reserve_strict, user_id)
    except Exception as e:
        logger.warning(f"現金儲備讀取失敗 (UID: {user_id}): {e}")
        cash = None
    if cash is None:
        reasons.append(_REASON_CASH)
        return None, None
    if holdings is None:
        # 原因已於持倉讀取時記錄
        return None, cash
    if any(quantity is None for quantity in holdings.values()):
        reasons.append(_REASON_NAV_QUANTITY)
        return None, cash

    try:
        service = TradingService(bot)
        pnl = await service.get_portfolio_pnl(user_id)
        data = await service.get_market_nav(user_id, cash, pnl)
        nav = _positive(data.get("nav")) if data.get("is_complete") else None
    except Exception as e:
        logger.warning(f"NAV 計算失敗 (UID: {user_id}): {e}")
        reasons.append(_REASON_NAV_ERROR)
        return None, cash
    if nav is None:
        reasons.append(_REASON_NAV_INCOMPLETE)
    return nav, cash


async def _load_red_line() -> float:
    """紅線不得因缺值偏低：RRP 變動率未知或計算失敗時採保守上限。

    保守上限本身即為可用值，不列入 unknown_reasons。
    """
    try:
        rrp_change = await asyncio.to_thread(get_kv_cache, _RRP_CHANGE_KEY)
        if _finite(rrp_change) is not None:
            value = _finite(await asyncio.to_thread(get_safety_payout_threshold))
            if value is not None:
                return max(SAFETY_PAYOUT_BASE, value)
    except Exception as e:
        logger.warning(f"安全提領紅線計算失敗: {e}")
    else:
        logger.warning("安全提領紅線資料缺失，採保守上限")
    return SAFETY_PAYOUT_LIQUIDITY_STRESS


async def load_account_snapshot(
    bot: Any,
    user_id: int,
    *,
    symbols: Sequence[str] = (),
    need_nav: bool = True,
    need_rotation_legs: bool = False,
    today: Optional[date] = None,
) -> AccountSnapshot:
    reasons: list[str] = []
    wanted = tuple(dict.fromkeys(s.upper() for s in symbols))

    holdings: Optional[dict[str, Optional[float]]]
    try:
        holdings = await asyncio.to_thread(get_holding_quantities_strict, user_id)
    except Exception as e:
        logger.warning(f"持倉讀取失敗 (UID: {user_id}): {e}")
        holdings = None
        reasons.append(_REASON_HOLDINGS_READ)

    def _held(symbol: str) -> Optional[float]:
        return None if holdings is None else holdings.get(symbol, 0.0)

    held_qty = {symbol: _held(symbol) for symbol in wanted}
    boxx_shares = _held(_BOXX)
    if holdings is not None:
        for symbol in dict.fromkeys((*wanted, _BOXX)):
            if _held(symbol) is None:
                reasons.append(f"{symbol} 持股數量缺失")

    boxx_quote = await _load_quote(_BOXX)
    boxx_price = boxx_quote[0]
    if boxx_price is None:
        reasons.append(_REASON_BOXX_QUOTE)

    rotation_legs: Optional[dict[str, RotationLeg]] = None
    put_collateral: Optional[float] = None
    if need_rotation_legs:
        # today 僅供測試注入；預設為美東日期
        rotation_legs, put_collateral = await _load_rotation_legs(
            user_id,
            holdings,
            boxx_quote,
            today or datetime.now(_ET_ZONE).date(),
        )

    nav: Optional[float] = None
    cash: Optional[float] = None
    core_index_equity: Optional[float] = None
    if need_nav:
        nav, cash = await _load_nav(bot, user_id, holdings, reasons)
        core_index_equity = await _load_core_index_equity(
            holdings, wanted, reasons, rotation_legs
        )
    red_line = await _load_red_line()

    non_boxx_equity: Optional[float] = None
    nav_val = _positive(nav)
    cash_val = _finite(cash)
    boxx_shares_val = _finite(boxx_shares)
    boxx_price_val = _positive(boxx_price)
    if (
        need_nav
        and nav_val is not None
        and cash_val is not None
        and cash_val >= 0.0
        and boxx_shares_val is not None
        and boxx_shares_val >= 0.0
        and boxx_price_val is not None
    ):
        non_boxx_equity = max(
            0.0, nav_val - cash_val - boxx_shares_val * boxx_price_val
        )

    return AccountSnapshot(
        nav=nav,
        boxx_shares=boxx_shares,
        boxx_price=boxx_price,
        held_qty=held_qty,
        red_line=red_line,
        unknown_reasons=tuple(reasons),
        non_boxx_equity=non_boxx_equity,
        cash=_finite(cash),
        core_index_equity=core_index_equity,
        rotation_legs=rotation_legs,
        short_put_collateral=put_collateral,
    )
