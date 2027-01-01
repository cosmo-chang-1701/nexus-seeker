"""批次掃描每次留下一行資料品質摘要。"""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cogs.unified_terminal.batch_scan import (
    BatchScanMixin,
    _summarize_scan_quality,
)

_LOGGER = "cogs.unified_terminal.batch_scan"
_PREFIX = "雷達掃描資料品質"


def _rows() -> list[dict[str, Any]]:
    return [
        {
            "symbol": "A",
            "is_rth": True,
            "gex_metrics": {"_is_stale_cache": True},
            "uoa_age_seconds": 1801.0,
            "iv_metrics": {"is_premarket": True},
        },
        {
            "symbol": "B",
            "is_rth": True,
            # 缺值列不重複計入 gex_stale；抓取失敗列不計入 uoa_stale
            "gex_missing": True,
            "gex_metrics": {"_is_stale_cache": True},
            "uoa_fetch_failed": True,
            "uoa_age_seconds": 9999.0,
            "iv_metrics": SimpleNamespace(is_premarket=True),
        },
        {
            "symbol": "C",
            "is_rth": False,
            "uoa_age_seconds": 1800.0,
            "iv_metrics": {"is_premarket": True},
        },
        {"symbol": "D"},
        {"gex_metrics": "壞值", "uoa_age_seconds": "x", "iv_metrics": None},
    ]


def test_summary_counts() -> None:
    assert _summarize_scan_quality(_rows()) == {
        "gex_stale": 1,
        "uoa_stale": 1,
        "iv_premarket_in_rth": 2,
        "gex_missing": 1,
        "uoa_failed": 1,
    }


async def _scan(results: dict[str, Any], caplog: pytest.LogCaptureFixture) -> list[str]:
    class _Cog(BatchScanMixin):
        async def _fetch_sym_radar_data_fast(self, sym: str) -> Any:
            value = results[sym]
            if isinstance(value, Exception):
                raise value
            return value

    async def _macro() -> Any:
        return MagicMock(regime="NORMAL", stale_age_seconds=None)

    macro_task = asyncio.create_task(_macro())
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger=_LOGGER),
        patch(f"{_LOGGER}.build_radar_scan_embed", return_value=[]),
    ):
        await _Cog()._scan_and_build({"scope": "ALL"}, 1, sorted(results), macro_task)
    await macro_task
    return [m for m in caplog.messages if m.startswith(_PREFIX)]


@pytest.mark.asyncio
async def test_one_line_per_scan(caplog: pytest.LogCaptureFixture) -> None:
    lines = await _scan(
        {"A": _rows()[0], "B": {}, "C": RuntimeError("抓取失敗")}, caplog
    )
    assert lines == [
        f"{_PREFIX} scope=ALL 總數=3 抓取失敗=1 gex_stale=1 uoa_stale=1 "
        "iv_premarket_in_rth=1 gex_missing=0 uoa_failed=0"
    ]


@pytest.mark.asyncio
async def test_all_failed_still_logs_one_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lines = await _scan({"A": RuntimeError("x"), "B": RuntimeError("y")}, caplog)
    assert len(lines) == 1
    assert "總數=2 抓取失敗=2 gex_stale=0" in lines[0]
