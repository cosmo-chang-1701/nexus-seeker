"""中價位標的的期權流動性判定（22–45 DTE ATM Call 買賣價差）。缺值一律回傳 None。"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Optional

from market_analysis.push_engine.ch1_scoring import (
    OPTION_LIQUIDITY_DTE_MAX,
    OPTION_LIQUIDITY_DTE_MIN,
    is_high_option_liquidity,
)
from services.market_data_service import get_all_option_expiries, get_option_chain

logger = logging.getLogger(__name__)

OPTION_LIQUIDITY_TIMEOUT_SECONDS: float = 10.0


async def _load(symbol: str, spot: float, today: date) -> Optional[bool]:
    expiries = await get_all_option_expiries(symbol)
    expiry = next(
        (
            e
            for e in sorted(expiries or [])
            if OPTION_LIQUIDITY_DTE_MIN
            <= (date.fromisoformat(e) - today).days
            <= OPTION_LIQUIDITY_DTE_MAX
        ),
        None,
    )
    if expiry is None:
        return None
    chain = await get_option_chain(symbol, expiry, prune_pct=0.1)
    calls = None if chain is None else chain.calls
    if calls is None or calls.empty:
        return None
    rows = calls.to_dict("records")
    atm = min(rows, key=lambda r: (abs(r["strike"] - spot), r["strike"]))
    return is_high_option_liquidity(atm.get("bid"), atm.get("ask"))


async def load_option_liquidity(
    symbol: str, spot: float, today: date
) -> Optional[bool]:
    try:
        return await asyncio.wait_for(
            _load(symbol, spot, today), timeout=OPTION_LIQUIDITY_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.warning(f"[OptionLiquidity] {symbol} 流動性讀取失敗: {exc!r}")
        return None
