"""單元測試：services/option_liquidity.py（全部 mock，不打網路）。"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from services.option_liquidity import load_option_liquidity

M = "services.option_liquidity"
TODAY = date(2026, 12, 2)


def expiry(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


def chain(*rows: tuple[float, float, float]) -> Any:
    return SimpleNamespace(
        calls=pd.DataFrame(list(rows), columns=["strike", "bid", "ask"])
    )


async def run(expiries: Any, option_chain: Any) -> tuple[Any, AsyncMock]:
    get_chain = AsyncMock(return_value=option_chain)
    with (
        patch(f"{M}.get_all_option_expiries", AsyncMock(return_value=expiries)),
        patch(f"{M}.get_option_chain", get_chain),
    ):
        return await load_option_liquidity("NVDA", 200.0, TODAY), get_chain


async def test_tight_atm_spread_is_high_and_earliest_expiry_used() -> None:
    data = chain((200.0, 0.95, 1.05), (210.0, 0.1, 1.0))
    result, get_chain = await run([expiry(45), expiry(21), expiry(22)], data)
    assert result is True
    get_chain.assert_awaited_once_with("NVDA", expiry(22), prune_pct=0.1)


async def test_atm_tie_takes_lower_strike() -> None:
    data = chain((201.0, 0.1, 1.0), (199.0, 0.95, 1.05))
    result, _ = await run([expiry(30)], data)
    assert result is True


@pytest.mark.parametrize("days", [21, 46])
async def test_no_expiry_in_window_is_none(days: int) -> None:
    result, get_chain = await run([expiry(days)], chain((200.0, 0.95, 1.05)))
    assert result is None
    get_chain.assert_not_awaited()


@pytest.mark.parametrize(
    ("bid", "ask"), [(float("nan"), 1.0), (1.0, 0.0), (1.1, 1.0), (-1.0, 1.0)]
)
async def test_invalid_quote_is_none(bid: float, ask: float) -> None:
    result, _ = await run([expiry(30)], chain((200.0, bid, ask)))
    assert result is None


async def test_missing_or_empty_chain_is_none() -> None:
    assert (await run([expiry(30)], None))[0] is None
    assert (await run([expiry(30)], chain()))[0] is None


async def test_exception_is_none() -> None:
    with patch(
        f"{M}.get_all_option_expiries", AsyncMock(side_effect=RuntimeError("x"))
    ):
        assert await load_option_liquidity("NVDA", 200.0, TODAY) is None


async def test_nan_strike_first_row_is_never_atm() -> None:
    data = chain((float("nan"), 0.1, 1.0), (200.0, 0.95, 1.05))
    result, _ = await run([expiry(30)], data)
    assert result is True


async def test_all_strikes_non_finite_is_none() -> None:
    data = chain((float("nan"), 0.95, 1.05), (float("inf"), 0.95, 1.05))
    result, _ = await run([expiry(30)], data)
    assert result is None


@pytest.mark.parametrize("spot", [float("nan"), float("inf"), 0.0, -1.0])
async def test_invalid_spot_is_none(spot: float) -> None:
    data = chain((200.0, 0.95, 1.05))
    with (
        patch(f"{M}.get_all_option_expiries", AsyncMock(return_value=[expiry(30)])),
        patch(f"{M}.get_option_chain", AsyncMock(return_value=data)),
    ):
        assert await load_option_liquidity("NVDA", spot, TODAY) is None
