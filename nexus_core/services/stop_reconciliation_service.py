"""逐檔核對有效停損賣單股數與持倉股數（只讀、不改動任何委託紀錄）。

判定與單行文字由 `market_analysis/push_engine/gap_stop.py` 提供；股數單位皆為股。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from database.holdings import (
    get_holding_quantities_strict,
    get_holding_slot_rows_strict,
)
from database.orders import get_user_active_orders
from database.portfolio import get_user_portfolio
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.gap_stop import (
    P0_STOP_KINDS,
    StopAuditKind,
    anomaly_kind,
    audit_overnight_stop,
    contract_count,
    short_call_contracts,
    stop_anomaly_line,
    stop_sell_symbols,
)
from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS

logger = logging.getLogger(__name__)

_FAILED_TEXT = "⚠️ 停損單核對失敗，請手動確認"
# 清單尾端「另有 N 檔」保留字數
_OVERFLOW_RESERVE = 120


@dataclass(frozen=True)
class StopAnomaly:
    symbol: str
    kind: StopAuditKind
    held_shares: float
    required_shares: float
    # 委託股數讀不到時為 NaN
    ordered_shares: float
    long_term: bool
    covered_shares: float = 0.0
    order_count: int = 0


@dataclass(frozen=True)
class StopReconciliation:
    """`ok` 為 False 代表至少一檔無法確認；`anomalies` 仍列出已確認的異常。"""

    ok: bool
    anomalies: tuple[StopAnomaly, ...]


def _long_term_symbols(user_id: int) -> set[str]:
    """標記為長期持有的標的；讀取失敗回空集合（一律視為 P0）。"""
    try:
        rows = get_holding_slot_rows_strict(user_id)
    except Exception:
        logger.warning("讀取長期持有標記失敗", exc_info=True)
        return set()
    return {row.symbol for row in rows if row.buy_and_hold}


def _reconcile(user_id: int, now: datetime) -> StopReconciliation:
    """同步核對（須在執行緒中呼叫）；持倉或委託讀取失敗向上拋出。"""
    now_utc = now.astimezone(timezone.utc)
    held = get_holding_quantities_strict(user_id)
    orders = get_user_active_orders(user_id)
    contracts: Optional[dict[str, float]]
    try:
        contracts = short_call_contracts(
            get_user_portfolio(user_id), now_utc.astimezone(ET_TZ).date()
        )
    except Exception:
        logger.warning("讀取期權部位失敗", exc_info=True)
        contracts = None
    long_term = _long_term_symbols(user_id)

    symbols = {s for s, qty in held.items() if qty is None or qty > 0}
    symbols |= stop_sell_symbols(orders)
    ok = True
    anomalies: list[StopAnomaly] = []
    for symbol in sorted(symbols - SLOT_EXCLUDED_SYMBOLS):
        result = audit_overnight_stop(
            symbol,
            held.get(symbol, 0.0),
            contract_count(contracts, symbol),
            orders,
            now_utc,
        )
        if result.kind is StopAuditKind.UNKNOWN:
            ok = False
            continue
        kind = anomaly_kind(result)
        if kind is None:
            continue
        if result.held_shares is None or result.required_shares is None:
            ok = False
            continue
        ordered = result.ordered_shares
        anomalies.append(
            StopAnomaly(
                symbol=symbol,
                kind=kind,
                held_shares=result.held_shares,
                required_shares=result.required_shares,
                ordered_shares=float("nan") if ordered is None else ordered,
                long_term=symbol in long_term,
                covered_shares=result.covered_shares,
                order_count=result.order_count,
            )
        )
    return StopReconciliation(ok, tuple(anomalies))


async def load_stop_reconciliation(
    user_id: int, *, now: Optional[datetime] = None
) -> StopReconciliation:
    """讀取並核對；不拋例外，任何讀取失敗回 `ok=False`。"""
    try:
        return await asyncio.to_thread(
            _reconcile, user_id, now or datetime.now(timezone.utc)
        )
    except Exception:
        logger.exception("停損單核對失敗")
        return StopReconciliation(False, ())


def _is_p2(anomaly: StopAnomaly) -> bool:
    return anomaly.long_term and anomaly.kind not in P0_STOP_KINDS


def format_stop_reconciliation(
    result: StopReconciliation, *, max_chars: int = 1000
) -> Optional[str]:
    """P0 在前、P2 在後的摘要；無異常回 None。超出 `max_chars` 的標的只列代號。"""
    if result.ok and not result.anomalies:
        return None
    lines = [] if result.ok else [_FAILED_TEXT]
    overflow: list[str] = []
    ordered = sorted(result.anomalies, key=_is_p2)
    used = sum(len(line) + 1 for line in lines)
    for item in ordered:
        line = stop_anomaly_line(
            item.symbol,
            item.kind,
            item.held_shares,
            item.required_shares,
            item.ordered_shares,
            covered_shares=item.covered_shares,
            order_count=item.order_count,
            long_term=item.long_term,
        )
        if overflow or used + len(line) + 1 > max_chars - _OVERFLOW_RESERVE:
            overflow.append(item.symbol)
            continue
        lines.append(line)
        used += len(line) + 1
    if overflow:
        lines.append(f"另有 {len(overflow)} 檔停損異常：{'、'.join(overflow)}")
    return "\n".join(lines)[:max_chars]
