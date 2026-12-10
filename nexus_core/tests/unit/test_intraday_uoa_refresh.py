"""深度掃描的 UOA 快取刷新：與任何通知頻道設定無關的資料步驟。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from market_analysis.intraday_pipeline import IntradayScanPipeline

_UOA = [{"trade_type": "SWEEP", "strike": 420.0}]
_DETECT = "market_analysis.sentiment_engine.SentimentEngine.detect_uoa"


async def _refresh(
    symbol: str, detect: AsyncMock
) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    pipeline = IntradayScanPipeline(MagicMock())
    save_kv = AsyncMock()
    save_history = AsyncMock()
    with patch(_DETECT, detect), patch("database.cache.save_kv_cache", save_kv), patch(
        "database.uoa_history.save_uoa_observations", save_history
    ), patch(
        "market_analysis.evaluation_recorder.current_bar_ts", return_value="bar-ts"
    ):
        await pipeline._refresh_uoa_cache(symbol)
    return detect, save_kv, save_history


async def test_success_writes_both_stores() -> None:
    _, save_kv, save_history = await _refresh("mu", AsyncMock(return_value=_UOA))

    save_kv.assert_awaited_once_with("uoa_MU", _UOA)
    save_history.assert_awaited_once_with("MU", "bar-ts", _UOA)


async def test_fetch_failure_writes_nothing() -> None:
    _, save_kv, save_history = await _refresh(
        "MU", AsyncMock(side_effect=RuntimeError("uoa api down"))
    )

    save_kv.assert_not_awaited()
    save_history.assert_not_awaited()


@pytest.mark.parametrize("symbol", ["BOXX", "BIL"])
async def test_hedging_symbols_are_not_fetched(symbol: str) -> None:
    detect, save_kv, save_history = await _refresh(symbol, AsyncMock(return_value=_UOA))

    detect.assert_not_awaited()
    save_kv.assert_not_awaited()
    save_history.assert_not_awaited()


async def _run_one_cycle(
    alert_level: Optional[str], user_ids: list[int]
) -> tuple[AsyncMock, AsyncMock]:
    """驅動 `_run_loop` 一輪（每位使用者自選同一檔 MU），回傳 detect_uoa 與 notify。"""
    pipeline = IntradayScanPipeline(MagicMock())
    pipeline.is_running = True
    evaluation: Any = SimpleNamespace(tactical=SimpleNamespace(alert_level=alert_level))
    pipeline.evaluate_watchlist_symbol = AsyncMock(return_value=evaluation)  # type: ignore[method-assign]
    pipeline._dispatch_entry_advisor_alert = AsyncMock()  # type: ignore[method-assign]
    pipeline._dispatch_wall_break_alerts = AsyncMock()  # type: ignore[method-assign]
    detect = AsyncMock(return_value=_UOA)
    notify = AsyncMock()

    async def _stop(_secs: float) -> None:
        pipeline.is_running = False

    with patch(
        "market_analysis.intraday_pipeline.pipeline.is_market_open", return_value=True
    ), patch("market_analysis.intraday_pipeline.pipeline.datetime") as mock_dt, patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("database.get_all_user_ids", return_value=user_ids), patch(
        "database.get_full_user_context",
        return_value=SimpleNamespace(load_failed=False),
    ), patch("database.get_user_watchlist", return_value=[("MU", 1)]), patch(
        _DETECT, detect
    ), patch("database.cache.save_kv_cache", AsyncMock()), patch(
        "database.uoa_history.save_uoa_observations", AsyncMock()
    ), patch("services.notification_dispatcher.notify", notify), patch(
        "market_analysis.evaluation_recorder.flush_evaluations", AsyncMock()
    ), patch(
        "services.notification_dispatch_recorder.flush_dispatch_records", AsyncMock()
    ), patch("asyncio.sleep", side_effect=_stop):
        mock_dt.now.return_value = datetime(
            2026, 6, 5, 10, 0, tzinfo=ZoneInfo("America/New_York")
        )
        await pipeline._run_loop()

    assert pipeline._dispatch_wall_break_alerts.await_count == len(user_ids)
    return detect, notify


async def test_cycle_fetches_once_per_symbol_across_users_without_dm() -> None:
    detect, notify = await _run_one_cycle("yellow", [1, 2])

    detect.assert_awaited_once_with("MU", strict=True)
    notify.assert_not_awaited()


async def test_cycle_skips_green_symbols() -> None:
    detect, notify = await _run_one_cycle("green", [1])

    detect.assert_not_awaited()
    notify.assert_not_awaited()
