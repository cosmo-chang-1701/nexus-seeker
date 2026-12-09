"""短 CALL 衰減停利退役（CSP 不變）與停損單重掛紅字。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from cogs.embed_builders.rollover_embeds import create_covered_call_profit_lock_embed
from market_analysis.dynamic_rollover import DynamicRolloverEngine

_WARNING = "平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單"


def _position(
    entry: float, current: float, opt_type: str = "CALL", days: int = 20
) -> dict[str, Any]:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    return {
        "symbol": "AAPL",
        "expiry": (today + timedelta(days=days)).strftime("%Y-%m-%d"),
        "strike": 200.0,
        "quantity": -1.0,
        "opt_type": opt_type,
        "entry_price": entry,
        "current_premium": current,
    }


async def _run(position: dict[str, Any]) -> list[Any]:
    engine = DynamicRolloverEngine()
    return list(await engine.evaluate_short_option_profit_lock(1, [position]))


@pytest.mark.asyncio
@pytest.mark.parametrize("entry,current", [(1.00, 0.501), (2.00, 1.00), (5.00, 2.00)])
async def test_short_call_decay_no_longer_emits_instruction(
    entry: float, current: float
) -> None:
    """短 CALL 衰減停利已退役（改由 LIVE CC 平倉排程單一訊號涵蓋）。"""
    assert await _run(_position(entry, current)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current,action,ratio", [(2.0, "REDUCE", 0.5), (0.9, "LIQUIDATE", 1.0)]
)
async def test_put_thresholds_unchanged(
    current: float, action: str, ratio: float
) -> None:
    [ins] = await _run(_position(5.0, current, opt_type="PUT"))
    assert ins["action"] == action
    assert ins["sell_ratio"] == ratio


@pytest.mark.asyncio
async def test_short_call_dte_one_forced_settlement_retired() -> None:
    assert await _run(_position(5.0, 4.8, days=1)) == []
    assert await _run(_position(5.0, 2.0, days=1)) == []


@pytest.mark.parametrize(
    "opt_type,expected", [(None, True), ("CALL", True), ("PUT", False)]
)
def test_embed_stop_restore_warning(opt_type: Optional[str], expected: bool) -> None:
    embed = create_covered_call_profit_lock_embed(
        symbol="AAPL",
        reason="測試理由",
        entry_premium=2.0,
        current_premium=1.0,
        decay_pct=0.5,
        btc_ratio=1.0,
        dte=20,
        strike="$200.00",
        expiry="2026-12-31",
        opt_type=opt_type,
    )
    assert (_WARNING in str(embed.description)) is expected
