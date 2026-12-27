"""全帳戶個股 5 檔硬頂的單一非同步檢查，供各實盤進場路徑呼叫。

已登記的現貨持倉是事實來源；另以近期未消化的推播引擎進場卡與尚未鏡像成卡的
T+1 P1 實推紀錄補上尚未登記的部位（跨日防線）。任一讀取失敗一律阻擋。不快取結果；本模組不含分層子額度。
"""

import asyncio
import logging
from datetime import date, datetime, timedelta

import market_time
from database import push_engine_state as push_state
from database.holdings import get_holding_slot_rows_strict
from market_analysis.push_engine.position_tiers import (
    GateDecision,
    PositionTier,
    StockHolding,
    check_total_stock_slots,
)

logger = logging.getLogger(__name__)

# 推播引擎目前寫入進場卡所用的 mode；引擎轉為實推時須一併調整
_ENTRY_CARD_MODE = push_state.MODE_DRY_RUN
_ENTRY_CARD_LOOKBACK_DAYS = 4
_ZERO_QUANTITY_EPS = 1e-9


def _lot(symbol: str, quantity: float | None, buy_and_hold: bool) -> StockHolding:
    return StockHolding(
        symbol=symbol,
        tier=PositionTier.TIER1_ATTACK,
        quantity=quantity,
        market_value=None,
        buy_and_hold=buy_and_hold,
    )


def _load_lots(user_id: int, target: str, trade_date: date) -> list[StockHolding]:
    """持倉列，加上尚無持倉列的未消化進場卡與未鏡像 T+1 實推標的（股數未知）。

    target 本身的待登記紀錄不占槽，否則會讓它以「已占槽位」成為第六檔。
    讀取順序固定為 T+1 紀錄、帳本鍵、未消化卡、持倉：併發鏡像或消化只會多算。
    任一讀取失敗一律拋出。
    """
    since = (trade_date - timedelta(days=_ENTRY_CARD_LOOKBACK_DAYS)).isoformat()
    sends = push_state.get_t1_p1_sends(user_id, since)
    card_keys = push_state.get_entry_card_keys(user_id, _ENTRY_CARD_MODE, since)
    cards = push_state.get_unconsumed_entry_cards(user_id, _ENTRY_CARD_MODE, since)
    rows = get_holding_slot_rows_strict(user_id)

    pending = {card.symbol.strip().upper() for card in cards}
    # 已有帳本卡（不論是否消化）的 T+1 紀錄只以卡為準
    for send in sends:
        symbol = send.symbol.strip().upper()
        sent_date = date.fromisoformat(send.sent_trade_date).isoformat()
        if (symbol, push_state.CHANNEL_CH1, 1, sent_date) not in card_keys:
            pending.add(symbol)

    # 股數 0 的列不算持有，該標的的待登記紀錄仍須占槽
    held = {
        r.symbol.strip().upper()
        for r in rows
        if r.quantity is None or abs(r.quantity) > _ZERO_QUANTITY_EPS
    }
    lots = [_lot(r.symbol, r.quantity, r.buy_and_hold) for r in rows]
    lots.extend(
        _lot(symbol, None, False) for symbol in sorted(pending - held - {target})
    )
    return lots


async def check_stock_slot(user_id: int, symbol: str) -> GateDecision:
    """檢查使用者能否為 symbol 進場；持倉、進場卡或 T+1 紀錄讀取失敗一律阻擋。"""
    try:
        trade_date = datetime.now(market_time.ny_tz).date()
        lots = await asyncio.to_thread(
            _load_lots, user_id, symbol.strip().upper(), trade_date
        )
        return check_total_stock_slots(lots, symbol)
    except Exception:
        logger.warning(
            "個股槽位檢查讀取失敗，阻擋進場 (user_id=%s, symbol=%s)",
            user_id,
            symbol,
            exc_info=True,
        )
        return check_total_stock_slots(None, symbol)
