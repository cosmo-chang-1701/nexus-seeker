"""批次雷達掃描整合主題共振警示測試。全程離線。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.embed_builders.market_embeds import build_radar_scan_embed
from cogs.unified_terminal.batch_scan import BatchScanMixin
from market_analysis.theme_resonance import THEME_RESONANCE_WARNING_PREFIX
from market_analysis.x_guards import MacroState
from services.stock_classification_service import StockClassification

_BATCH_SCAN_MOD = "cogs.unified_terminal.batch_scan"


def _radar_row(
    symbol: str,
    dp: Optional[float],
    *,
    radar_cache_dp: Optional[float] = None,
) -> dict[str, Any]:
    matrix = {
        tf: {"momentum_value": 1.0, "momentum_color": "LightBlue"}
        for tf in ("W", "3D", "D", "65m", "15m")
    }
    row: dict[str, Any] = {
        "symbol": symbol,
        "is_rth": True,
        "quote": {"c": 100.0, "dp": dp, "pc": 96.0},
        "iv_metrics": {"iv_rank": 40.0, "expected_move_weekly": 5.0},
        "max_pain": {"max_pain": 100.0},
        "gex_metrics": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gamma_flip": 98.0,
        },
        "gex_profile_data": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {"95.0": 10_000_000.0, "120.0": 9_000_000.0},
            "gamma_flip": 98.0,
        },
        "psq_result": {"momentum": 5.0, "direction": "Long", "is_squeezing": False},
        "psq_matrix": matrix,
        "uoa": [],
        "atr_15m": 1.0,
    }
    if radar_cache_dp is not None:
        row["radar_cache"] = {"dp": radar_cache_dp}
    return row


class _Scanner(BatchScanMixin):
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows

    async def _fetch_sym_radar_data_fast(self, sym: str) -> Any:
        return self._rows[sym]


def _render_patches() -> tuple[Any, Any, Any]:
    return (
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "database.get_full_user_context",
            return_value=SimpleNamespace(
                can_trade_spreads=True, cash_reserve_protection=True
            ),
        ),
        patch(
            "market_analysis.insights_engine.InsightsEngine.generate_cro_insight",
            return_value=(None, None, None),
        ),
    )


async def _run_scan(
    rows: dict[str, dict[str, Any]],
    load_mock: AsyncMock,
) -> list[discord.Embed]:
    scanner = _Scanner(rows)
    macro = MagicMock(spec=MacroState, regime="NORMAL", stale_age_seconds=None)
    macro.detail_label = "體制 A"
    macro_task = asyncio.create_task(AsyncMock(return_value=macro)())
    p1, p2, p3 = _render_patches()
    with (
        patch(f"{_BATCH_SCAN_MOD}.load_classifications", load_mock),
        p1,
        p2,
        p3,
    ):
        outcome = await scanner._scan_and_build(
            {"scope": "WATCHLIST", "quant_filters": [], "params": {}},
            1,
            sorted(rows),
            macro_task,
        )
    assert outcome.error_embed is None
    return outcome.embeds


@pytest.mark.asyncio
async def test_skips_classification_lookup_when_fewer_than_three_surging() -> None:
    """漲幅嚴格大於 3.0% 的標的不足 3 檔時，完全不得呼叫 `load_classifications`。"""
    rows = {
        "NVDA": _radar_row("NVDA", 5.0),
        "AMD": _radar_row("AMD", 3.5),
        "AVGO": _radar_row("AVGO", 3.0),
        "QQQ": _radar_row("QQQ", 4.5),
    }
    load_mock = AsyncMock(return_value={})
    embeds = await _run_scan(rows, load_mock)

    load_mock.assert_not_awaited()
    assert len(embeds) == 1
    assert THEME_RESONANCE_WARNING_PREFIX not in (embeds[0].description or "")


@pytest.mark.asyncio
async def test_loads_only_surging_symbols_and_renders_page_zero_header() -> None:
    """僅查詢漲幅達標標的，並將單行共振警示置於第 1 頁 description。"""
    rows = {
        "NVDA": _radar_row("NVDA", 5.2),
        "AMD": _radar_row("AMD", 4.1),
        "AVGO": _radar_row("AVGO", None, radar_cache_dp=3.5),
        "MSFT": _radar_row("MSFT", 1.2),
    }
    classifications = {
        "NVDA": StockClassification("NVDA", "Semiconductors", "Technology", "CACHE"),
        "AMD": StockClassification("AMD", "Semiconductors", "Technology", "CACHE"),
        "AVGO": StockClassification("AVGO", "Semiconductors", "Technology", "CACHE"),
    }
    load_mock = AsyncMock(return_value=classifications)
    embeds = await _run_scan(rows, load_mock)

    load_mock.assert_awaited_once()
    assert load_mock.await_args is not None
    called_symbols = load_mock.await_args.args[0]
    assert set(called_symbols) == {"NVDA", "AMD", "AVGO"}
    assert "MSFT" not in called_symbols

    desc = embeds[0].description or ""
    matching_lines = [
        line
        for line in desc.splitlines()
        if line.startswith(THEME_RESONANCE_WARNING_PREFIX)
    ]
    assert len(matching_lines) == 1
    assert "半導體 3 檔 >+3%" in matching_lines[0]
    assert "NVDA +5.2%" in matching_lines[0]
    assert "AMD +4.1%" in matching_lines[0]
    assert "AVGO +3.5%" in matching_lines[0]


@pytest.mark.asyncio
async def test_multi_page_resonance_only_on_page_zero() -> None:
    """跨兩頁時，即便共振標的分散於第 1、2 頁，警示仍僅顯示於第 1 頁。"""
    rows: dict[str, dict[str, Any]] = {
        "AAA": _radar_row("AAA", 5.1),
        "BBB": _radar_row("BBB", 4.2),
        "ZZZ": _radar_row("ZZZ", 3.6),
    }
    for idx in range(9):
        sym = f"C{idx:02d}"
        rows[sym] = _radar_row(sym, 0.5)

    classifications = {
        "AAA": StockClassification("AAA", "Semiconductors", "Technology", "CACHE"),
        "BBB": StockClassification("BBB", "Semiconductors", "Technology", "CACHE"),
        "ZZZ": StockClassification("ZZZ", "Semiconductors", "Technology", "CACHE"),
    }
    load_mock = AsyncMock(return_value=classifications)
    embeds = await _run_scan(rows, load_mock)

    assert len(embeds) == 2
    assert THEME_RESONANCE_WARNING_PREFIX in (embeds[0].description or "")
    assert THEME_RESONANCE_WARNING_PREFIX not in (embeds[1].description or "")
    assert len(embeds[0]) <= 5300


@pytest.mark.asyncio
async def test_classification_error_degrades_gracefully() -> None:
    """`load_classifications` 拋例外時仍應正常回傳雷達 Embed，且不含警示行。"""
    rows = {
        "NVDA": _radar_row("NVDA", 5.2),
        "AMD": _radar_row("AMD", 4.1),
        "AVGO": _radar_row("AVGO", 3.5),
    }
    load_mock = AsyncMock(side_effect=RuntimeError("分類服務暫時不可用"))
    embeds = await _run_scan(rows, load_mock)

    load_mock.assert_awaited_once()
    assert len(embeds) == 1
    assert THEME_RESONANCE_WARNING_PREFIX not in (embeds[0].description or "")


def test_build_radar_scan_embed_default_none_omits_warning_and_stays_in_budget() -> (
    None
):
    """未傳入 `theme_resonance_line` 時不顯示警示，且總字數符合 Discord 上限。"""
    rows = [_radar_row("NVDA", 5.2), _radar_row("AMD", 4.1)]
    p1, p2, p3 = _render_patches()
    with p1, p2, p3:
        embeds = build_radar_scan_embed(
            rows, "WATCHLIST", 1, macro_state=MacroState("A", 1.2)
        )
    assert len(embeds) == 1
    assert THEME_RESONANCE_WARNING_PREFIX not in (embeds[0].description or "")
    assert len(embeds[0]) <= 5300
