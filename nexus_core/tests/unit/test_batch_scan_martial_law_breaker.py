"""`exclude_martial_law` 篩選須排除 Max Pain 斷路的列。全程離線。"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.unified_terminal.batch_scan import BatchScanMixin
from market_analysis.x_guards import MacroState


def _result(symbol: str, breaker: bool) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "max_pain": {
            "max_pain": None if breaker else 100.0,
            "distance_pct": 0.0,
            "circuit_breaker_triggered": breaker,
        },
    }


class _Scanner(BatchScanMixin):
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows

    async def _fetch_sym_radar_data_fast(self, sym: str) -> Any:
        return self.rows[sym]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quant_filters", "expected"),
    [
        (["exclude_martial_law"], ["OK"]),
        ([], ["CB", "OK"]),
    ],
)
async def test_martial_law_filter_excludes_breaker_rows(
    quant_filters: list[str], expected: list[str]
) -> None:
    rows = {"CB": _result("CB", True), "OK": _result("OK", False)}
    scanner = _Scanner(rows)
    macro = MagicMock(spec=MacroState, regime="NORMAL", stale_age_seconds=None)
    macro_task = asyncio.create_task(AsyncMock(return_value=macro)())

    with patch(
        "cogs.unified_terminal.batch_scan.build_radar_scan_embed",
        return_value=[discord.Embed(title="Radar")],
    ):
        outcome = await scanner._scan_and_build(
            {"scope": "ALL", "quant_filters": quant_filters, "params": {}},
            1,
            ["CB", "OK"],
            macro_task,
        )

    assert [r["symbol"] for r in outcome.results] == expected
