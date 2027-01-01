"""帳戶層主題／板塊額度查詢：持倉估值（含待登記部位）＋分類 → `correlation_caps`。

任一讀取失敗一律視為未知：額度查詢不放行，權重統計回傳 None。
"""

import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Optional

from market_analysis.push_engine.correlation_caps import (
    REASON_CLASSIFICATION_UNKNOWN,
    CorrelationLot,
    CorrelationRoom,
    GroupWeight,
    blocked_room,
    evaluate_correlation_room,
    exempt_room,
    summarize_groups,
)
from market_analysis.push_engine.position_tiers import (
    SLOT_EXCLUDED_SYMBOLS,
    StockHolding,
)
from services.stock_classification_service import (
    StockClassification,
    load_classifications,
)
from services.stock_slot_service import load_valued_lots

logger = logging.getLogger(__name__)

PriceOf = Callable[[str], Awaitable[Optional[float]]]

_ZERO_QUANTITY_EPS = 1e-9


def _norm(symbol: str) -> str:
    return symbol.strip().upper()


def _valid_nav(nav: Optional[float]) -> bool:
    return (
        nav is not None and not isinstance(nav, bool) and math.isfinite(nav) and nav > 0
    )


def _tactical_lots(lots: Sequence[StockHolding]) -> list[StockHolding]:
    """仍持有（含股數未知）的個股部位；排除長期持有、核心、現金與槓桿／反向 ETF。"""
    return [
        lot
        for lot in lots
        if not (lot.quantity is not None and abs(lot.quantity) <= _ZERO_QUANTITY_EPS)
        and not lot.buy_and_hold
        and _norm(lot.symbol) not in SLOT_EXCLUDED_SYMBOLS
    ]


def _correlation_lots(
    lots: Sequence[StockHolding], classes: Mapping[str, StockClassification]
) -> list[CorrelationLot]:
    result: list[CorrelationLot] = []
    for lot in lots:
        symbol = _norm(lot.symbol)
        found = classes.get(symbol)
        result.append(
            CorrelationLot(
                symbol=symbol,
                market_value=lot.market_value,
                theme=None if found is None else found.theme,
                sector=None if found is None else found.sector,
                exempt=found is not None and found.is_etf,
                # 待登記卡與加碼卡沒有股數；股數未知的持股其市值亦未知，一律不放行
                pending=lot.quantity is None,
            )
        )
    return result


async def check_correlation_room(
    user_id: int, symbol: str, *, nav: Optional[float], price_of: PriceOf
) -> CorrelationRoom:
    """symbol 新倉或加碼的主題／板塊剩餘額度；任何失敗回 `ok=False`，不拋例外。"""
    target = _norm(symbol)
    try:
        if target in SLOT_EXCLUDED_SYMBOLS:
            return exempt_room()
        if not _valid_nav(nav):
            return blocked_room("NAV 缺失或無效")
        valued = await load_valued_lots(user_id, price_of)
        if valued is None:
            return blocked_room("持倉讀取失敗，不開新倉")
        lots = _tactical_lots(valued)
        classes = await load_classifications([target, *(lot.symbol for lot in lots)])
        candidate = classes.get(target)
        if candidate is None:
            return blocked_room(REASON_CLASSIFICATION_UNKNOWN)
        if candidate.is_etf:
            return exempt_room()
        return evaluate_correlation_room(
            _correlation_lots(lots, classes),
            symbol=target,
            theme=candidate.theme,
            sector=candidate.sector,
            nav=nav,
        )
    except Exception:
        logger.warning(
            "主題／板塊額度檢查失敗，阻擋進場 (user_id=%s, symbol=%s)",
            user_id,
            symbol,
            exc_info=True,
        )
        return blocked_room("主題／板塊額度檢查失敗")


async def load_group_weights(
    user_id: int, *, nav: Optional[float], price_of: PriceOf
) -> Optional[tuple[GroupWeight, ...]]:
    """各主題與板塊的現有權重；NAV 無效或任一讀取失敗回傳 None。"""
    try:
        if not _valid_nav(nav):
            return None
        valued = await load_valued_lots(user_id, price_of)
        if valued is None:
            return None
        lots = _tactical_lots(valued)
        classes = await load_classifications([lot.symbol for lot in lots])
        return summarize_groups(_correlation_lots(lots, classes), nav)
    except Exception:
        logger.warning(
            "主題／板塊權重統計失敗，視為未知 (user_id=%s)", user_id, exc_info=True
        )
        return None
