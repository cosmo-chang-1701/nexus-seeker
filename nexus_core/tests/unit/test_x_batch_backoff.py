"""/x 多標的批次：互動佇列壓力高時併發由 2 降為 1 的測試。"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cogs.unified_terminal import symbol_deep_dive
from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.symbol_view import SymbolHubPage
from cogs.embed_builder import create_error_embed


@pytest.fixture
def cog() -> Any:
    return UnifiedTerminalCog(MagicMock(spec=[]))


class _Tracker:
    """記錄 fake `_build_symbol_hub_page` 的同時執行數。"""

    def __init__(self, hold_s: float = 0.05) -> None:
        self.running = 0
        self.max_running = 0
        self.done: list[str] = []
        self.hold_s = hold_s

    async def build(self, sym: str, user_id: int) -> SymbolHubPage:
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            await asyncio.sleep(self.hold_s)
        finally:
            self.running -= 1
        self.done.append(sym)
        return SymbolHubPage(sym, None, create_error_embed("ok", title="t"))


async def _progress(done: int, total: int) -> None:
    return None


async def _run(cog: Any, tracker: _Tracker, symbols: list[str]) -> list[SymbolHubPage]:
    with (
        patch.object(cog, "_build_symbol_hub_page", tracker.build),
        patch.object(symbol_deep_dive, "_BATCH_BACKOFF_POLL_S", 0.01),
        patch("services.llm_service.is_memory_safe", return_value=True),
    ):
        pages: list[SymbolHubPage] = await cog._gather_symbol_hub_pages(
            symbols, 1, _progress
        )
        return pages


async def test_pressure_high_serializes(cog: Any) -> None:
    tracker = _Tracker()
    with patch.object(
        symbol_deep_dive, "_yahoo_interactive_pressure_high", return_value=True
    ):
        pages = await _run(cog, tracker, ["AAA", "BBB", "CCC"])
    assert tracker.max_running == 1
    assert sorted(tracker.done) == ["AAA", "BBB", "CCC"]
    assert [p.symbol for p in pages] == ["AAA", "BBB", "CCC"]


async def test_pressure_low_keeps_concurrency_two(cog: Any) -> None:
    tracker = _Tracker()
    with patch.object(
        symbol_deep_dive, "_yahoo_interactive_pressure_high", return_value=False
    ):
        await _run(cog, tracker, ["AAA", "BBB", "CCC"])
    assert tracker.max_running == 2
    assert len(tracker.done) == 3


async def test_backoff_admits_in_fifo_order(cog: Any) -> None:
    """等待中的標的不得被後到者越過（前一檔結束時 active 歸零的空窗）。"""
    started: list[str] = []
    tracker = _Tracker(hold_s=0.01)

    async def _build(sym: str, user_id: int) -> SymbolHubPage:
        started.append(sym)
        return await tracker.build(sym, user_id)

    symbols = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    with (
        patch.object(cog, "_build_symbol_hub_page", _build),
        # 輪詢間隔長於單檔耗時，確保等待者仍在睡眠時下一檔已取得名額
        patch.object(symbol_deep_dive, "_BATCH_BACKOFF_POLL_S", 0.05),
        patch.object(
            symbol_deep_dive, "_yahoo_interactive_pressure_high", return_value=True
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
    ):
        await cog._gather_symbol_hub_pages(symbols, 1, _progress)

    assert started == symbols
    assert tracker.max_running == 1


async def test_pressure_released_starts_second_immediately(cog: Any) -> None:
    tracker = _Tracker(hold_s=0.3)
    calls = {"n": 0}

    def _pressure() -> bool:
        calls["n"] += 1
        return calls["n"] <= 3  # 前幾次檢查為高壓，之後轉低

    with patch.object(symbol_deep_dive, "_yahoo_interactive_pressure_high", _pressure):
        await _run(cog, tracker, ["AAA", "BBB"])
    # 第一檔仍在執行時，第二檔就在壓力轉低後開始
    assert tracker.max_running == 2


async def test_deadline_while_waiting_returns_timeout_page(cog: Any) -> None:
    tracker = _Tracker(hold_s=5.0)
    before = len(asyncio.all_tasks())
    with (
        patch.object(symbol_deep_dive, "_BATCH_DEADLINE_S", 0.2),
        patch.object(
            symbol_deep_dive, "_yahoo_interactive_pressure_high", return_value=True
        ),
    ):
        pages = await _run(cog, tracker, ["AAA", "BBB"])
    assert len(pages) == 2
    assert all(p.base_data is None for p in pages)
    assert all("逾時" in (p.embed.description or "") for p in pages)
    await asyncio.sleep(0)
    assert len(asyncio.all_tasks()) == before


@pytest.mark.parametrize(("depth", "expected"), [(31, True), (30, False), (0, False)])
def test_pressure_threshold(depth: int, expected: bool) -> None:
    from services import rate_gate

    rate_gate.reset_for_tests()
    gate = rate_gate.get_gate("yahoo")
    fake = SimpleNamespace(queue_depth=lambda lane: depth, policy=gate.policy)
    assert gate.policy.max_depth("interactive") == 50
    with patch("services.rate_gate.get_gate", return_value=fake):
        assert symbol_deep_dive._yahoo_interactive_pressure_high() is expected
    rate_gate.reset_for_tests()


def test_pressure_gate_failure_returns_false() -> None:
    with patch("services.rate_gate.get_gate", side_effect=RuntimeError("boom")):
        assert symbol_deep_dive._yahoo_interactive_pressure_high() is False
