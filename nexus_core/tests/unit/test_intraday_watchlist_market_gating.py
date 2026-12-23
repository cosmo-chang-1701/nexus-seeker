"""單元測試：盤中背景掃描器（Scheduler / Scan / IntradayPipeline / Telemetry / WTI / Hedge）門控與跨使用者去重。"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import market_time
from database.intraday_scanner_registry import ALL_INTRADAY_SCANNER_KEYS
from market_analysis.intraday_pipeline import IntradayScanPipeline
from market_analysis.intraday_pipeline import pipeline as pl
from market_time import ny_tz
from services.hedge_monitor_service import HedgeMonitorService


def _settings_map(
    overrides: dict[int, dict[str, bool]],
) -> dict[int, dict[str, bool]]:
    """建立供 get_intraday_scanner_settings_many 使用的設定對照表。"""
    base: dict[str, bool] = {str(k): True for k in ALL_INTRADAY_SCANNER_KEYS}
    return {uid: {**base, **cfg} for uid, cfg in overrides.items()}


def _mock_bot(*, is_leader: bool = True) -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = is_leader
    bot.queue_dm = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    return bot


# ------------------------------------------------------------------
# F5: SchedulerCog (dynamic_market_scanner & _sync_edge_watchlist)
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_early_skips_macro_ddp_when_all_users_disabled() -> None:
    """所有使用者皆關閉所有掃描（含 market_macro_ddp）時，略過總經、GEX、Edge 同步與 DDP。"""
    import config
    from cogs.trading.scheduler import SchedulerCog

    bot = _mock_bot()
    scan_cog = MagicMock()
    scan_cog._run_market_scan_logic = AsyncMock()
    bot.get_cog = MagicMock(return_value=scan_cog)

    all_disabled: dict[str, bool] = {str(k): False for k in ALL_INTRADAY_SCANNER_KEYS}
    settings = {1: all_disabled, 2: all_disabled}

    with (
        patch("market_time.is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1, 2]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch(
            "database.get_all_watchlist",
            return_value=[(1, "AAPL", True), (2, "NVDA", True)],
        ),
        patch("database.get_all_portfolio", return_value=[(1, "a1", "TSLA")]),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols",
            new_callable=AsyncMock,
        ) as mock_edge_sync,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
        patch(
            "services.market_data_service.get_vix_term_structure",
            new_callable=AsyncMock,
        ) as mock_vts,
        patch(
            "market_analysis.index_microstructure.fetch_core_macro_metrics",
            new_callable=AsyncMock,
        ) as mock_gex,
    ):
        cog = SchedulerCog(bot)
        try:
            await cog.dynamic_market_scanner.coro(cog)
        finally:
            cog.intraday_pipeline.stop()
            cog.dynamic_market_scanner.cancel()
            cog.kv_cache_dedup_purge.cancel()
            cog.regime_outcome_labeler.cancel()

    mock_quote.assert_not_awaited()
    mock_vts.assert_not_awaited()
    mock_gex.assert_not_awaited()
    mock_edge_sync.assert_not_awaited()
    scan_cog._run_market_scan_logic.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduler_rth_still_syncs_edge_for_other_edge_scanners() -> None:
    """僅 market_macro_ddp 關閉但仍有其餘 Edge 掃描開啟時，RTH 仍同步 Edge 清單不致斷訊。"""
    import config
    from cogs.trading.scheduler import SchedulerCog

    bot = _mock_bot()
    scan_cog = MagicMock()
    scan_cog._run_market_scan_logic = AsyncMock()
    bot.get_cog = MagicMock(return_value=scan_cog)

    settings = _settings_map(
        {
            1: {"market_macro_ddp": False, "intraday_watchlist_pipeline": True},
        }
    )

    with (
        patch("market_time.is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch("database.get_all_watchlist", return_value=[(1, "AAPL", True)]),
        patch("database.get_all_portfolio", return_value=[]),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols",
            new_callable=AsyncMock,
        ) as mock_edge_sync,
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
    ):
        cog = SchedulerCog(bot)
        try:
            await cog.dynamic_market_scanner.coro(cog)
        finally:
            cog.intraday_pipeline.stop()
            cog.dynamic_market_scanner.cancel()
            cog.kv_cache_dedup_purge.cancel()
            cog.regime_outcome_labeler.cancel()

    mock_quote.assert_not_awaited()
    scan_cog._run_market_scan_logic.assert_not_awaited()
    mock_edge_sync.assert_awaited_once_with(["AAPL"], [])


@pytest.mark.asyncio
async def test_sync_edge_watchlist_filters_by_edge_dependent_scanners() -> None:
    """_sync_edge_watchlist 排除所有 Edge 掃描皆關閉之使用者的標的。"""
    import config
    from cogs.trading.scheduler import _sync_edge_watchlist

    all_disabled: dict[str, bool] = {str(k): False for k in ALL_INTRADAY_SCANNER_KEYS}
    settings = {
        1: {**all_disabled, "push_engine": True},
        2: all_disabled,
    }

    with (
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch(
            "database.get_all_watchlist",
            return_value=[(1, "AAPL", True), (2, "MSFT", True)],
        ),
        patch(
            "database.get_all_portfolio",
            return_value=[(1, "a1", "nvda"), (2, "a2", "tsla")],
        ),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols",
            new_callable=AsyncMock,
        ) as mock_sync,
    ):
        await _sync_edge_watchlist()

    mock_sync.assert_awaited_once_with(["AAPL"], ["NVDA"])


@pytest.mark.asyncio
async def test_scheduler_vix_tail_risk_gates_scanner_channel_and_load_failed() -> None:
    """VIX 尾部風險推播須通過 market_macro_ddp、頻道開關與 load_failed 檢查。"""
    from cogs.trading.scheduler import SchedulerCog

    bot = _mock_bot()
    settings = _settings_map(
        {
            1: {"market_macro_ddp": True},
            2: {"market_macro_ddp": False},
            3: {"market_macro_ddp": True},
            4: {"market_macro_ddp": True},
        }
    )

    def _ctx(uid: int) -> Any:
        return SimpleNamespace(load_failed=(uid == 4))

    async def _channel_enabled(uid: int, _ch: str) -> bool:
        return uid != 3

    with (
        patch("market_time.is_market_open", return_value=False),
        patch("market_time.is_equity_23x5_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1, 2, 3, 4]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            side_effect=lambda sym: {"c": 35.0} if sym == "^VIX" else {"c": 5000.0},
        ),
        patch(
            "services.market_data_service.get_vix_term_structure",
            new_callable=AsyncMock,
            return_value={"vts_ratio": 1.0, "vts_state": "Flat", "is_valid": True},
        ),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.get_full_user_context", side_effect=_ctx),
        patch(
            "cogs.trading.scheduler.is_channel_enabled",
            new=AsyncMock(side_effect=_channel_enabled),
        ),
        patch(
            "services.notification_dispatcher.notify",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_notify,
    ):
        cog = SchedulerCog(bot)
        try:
            await cog.dynamic_market_scanner.coro(cog)
        finally:
            cog.intraday_pipeline.stop()
            cog.dynamic_market_scanner.cancel()
            cog.kv_cache_dedup_purge.cancel()
            cog.regime_outcome_labeler.cancel()

    assert mock_notify.await_count == 1
    assert mock_notify.await_args is not None
    assert mock_notify.await_args.args[1] == 1


# ------------------------------------------------------------------
# F6: MarketScanCog
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_market_scan_skips_ddp_when_all_users_ineligible() -> None:
    """所有使用者關閉 market_macro_ddp 時，自動 DDP 掃描不應呼叫 run_ddp_scan。"""
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(_mock_bot())
    cog.trading_service.run_ddp_scan = AsyncMock(return_value=[])  # type: ignore[method-assign]

    with (
        patch(
            "cogs.trading.scan.database.get_all_watchlist",
            return_value=[(1, "AAPL", True), (2, "NVDA", True)],
        ),
        patch(
            "cogs.trading.scan.is_scanner_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "cogs.trading.scan.is_channel_enabled",
            new=AsyncMock(return_value=True),
        ),
    ):
        await cog._run_market_scan_logic(is_auto=True)

    cog.trading_service.run_ddp_scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_scan_scans_only_eligible_symbols_and_keeps_manual() -> None:
    """自動掃描僅掃描有合格收件人的標的；手動管理員掃描維持掃描全量標的。"""
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(_mock_bot())
    cog.trading_service.run_ddp_scan = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"symbol": "NVDA", "fiscal_period": "2026Q1"}]
    )
    cog.trading_service.ddp_inspector.record_signal = AsyncMock(  # type: ignore[method-assign]
        return_value=True
    )

    async def _scanner_enabled(uid: int, _key: str) -> bool:
        return uid == 2

    ctx = SimpleNamespace(load_failed=False, option_alert_mode=1)

    with (
        patch(
            "cogs.trading.scan.database.get_all_watchlist",
            return_value=[(1, "AAPL", True), (2, "NVDA", True)],
        ),
        patch(
            "cogs.trading.scan.is_scanner_enabled",
            new=AsyncMock(side_effect=_scanner_enabled),
        ),
        patch(
            "cogs.trading.scan.is_channel_enabled",
            new=AsyncMock(return_value=True),
        ),
        patch("cogs.trading.scan.database.get_full_user_context", return_value=ctx),
        patch(
            "cogs.trading.scan.mdd_guard_service.is_red_lockout_active",
            new=AsyncMock(return_value=False),
        ),
        patch("cogs.embed_builder.create_ddp_embed", return_value=MagicMock()),
        patch("cogs.trading.scan.notify", new_callable=AsyncMock) as mock_notify,
    ):
        await cog._run_market_scan_logic(is_auto=True)

    cog.trading_service.run_ddp_scan.assert_awaited_once_with(["NVDA"])
    mock_notify.assert_awaited_once()
    assert mock_notify.await_args is not None
    assert mock_notify.await_args.args[1] == 2

    # 手動掃描不受使用者開關限制，維持掃描全量標的
    cog.trading_service.run_ddp_scan.reset_mock()
    triggered_by = MagicMock()
    triggered_by.send = AsyncMock()
    with (
        patch(
            "cogs.trading.scan.database.get_all_watchlist",
            return_value=[(1, "AAPL", True), (2, "NVDA", True)],
        ),
        patch("cogs.embed_builder.create_ddp_embed", return_value=MagicMock()),
    ):
        await cog._run_market_scan_logic(is_auto=False, triggered_by=triggered_by)

    cog.trading_service.run_ddp_scan.assert_awaited_once_with(["AAPL", "NVDA"])


# ------------------------------------------------------------------
# F7: IntradayScanPipeline
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_intraday_pipeline_skips_when_all_users_disabled() -> None:
    """所有使用者關閉 intraday_watchlist_pipeline 時，略過所有評估與推播直接睡眠。"""
    pipe = IntradayScanPipeline(_mock_bot())
    pipe.is_running = True
    pipe.evaluate_watchlist_symbol = AsyncMock()  # type: ignore[method-assign]
    pipe._refresh_uoa_cache = AsyncMock()  # type: ignore[method-assign]
    pipe._dispatch_wall_break_alerts = AsyncMock()  # type: ignore[method-assign]

    async def _stop(_secs: float) -> None:
        pipe.is_running = False

    settings = _settings_map(
        {
            1: {"intraday_watchlist_pipeline": False},
            2: {"intraday_watchlist_pipeline": False},
        }
    )

    with (
        patch.object(pl, "is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1, 2]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch("pandas_market_calendars.get_calendar") as mock_cal,
        patch.object(pl.asyncio, "sleep", side_effect=_stop),
    ):
        import pandas as pd

        now = datetime.now(ny_tz)
        mock_cal.return_value.schedule.return_value = pd.DataFrame(
            {
                "market_open": [pd.Timestamp(now - timedelta(hours=3))],
                "market_close": [pd.Timestamp(now + timedelta(hours=3))],
            }
        )
        await pipe._run_loop()

    pipe.evaluate_watchlist_symbol.assert_not_awaited()
    pipe._refresh_uoa_cache.assert_not_awaited()
    pipe._dispatch_wall_break_alerts.assert_not_awaited()


@pytest.mark.asyncio
async def test_intraday_pipeline_dedups_symbol_eval_across_enabled_users() -> None:
    """多位已啟用使用者追蹤同一標的時，每輪只呼叫一次 evaluate_watchlist_symbol 並分派給雙方。"""
    pipe = IntradayScanPipeline(_mock_bot())
    pipe.is_running = True
    ev_aapl = SimpleNamespace(tactical=SimpleNamespace(alert_level="yellow"))
    pipe.evaluate_watchlist_symbol = AsyncMock(return_value=ev_aapl)  # type: ignore[method-assign]
    pipe._refresh_uoa_cache = AsyncMock()  # type: ignore[method-assign]
    pipe._dispatch_wall_break_alerts = AsyncMock()  # type: ignore[method-assign]

    async def _stop(_secs: float) -> None:
        pipe.is_running = False

    settings = _settings_map(
        {
            1: {"intraday_watchlist_pipeline": True},
            2: {"intraday_watchlist_pipeline": True},
            3: {"intraday_watchlist_pipeline": False},
            4: {"intraday_watchlist_pipeline": True},
        }
    )

    def _ctx(uid: int) -> Any:
        return SimpleNamespace(load_failed=(uid == 4))

    def _watchlist(uid: int) -> list[tuple[str, bool]]:
        if uid == 1:
            return [("AAPL", True)]
        if uid == 2:
            return [("aapl", True)]
        return [("NVDA", True)]

    with (
        patch.object(pl, "is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1, 2, 3, 4]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch("database.get_full_user_context", side_effect=_ctx),
        patch("database.get_user_watchlist", side_effect=_watchlist),
        patch("pandas_market_calendars.get_calendar") as mock_cal,
        patch("market_analysis.evaluation_recorder.flush_evaluations", new=AsyncMock()),
        patch(
            "services.notification_dispatch_recorder.flush_dispatch_records",
            new=AsyncMock(),
        ),
        patch.object(pl.asyncio, "sleep", side_effect=_stop),
    ):
        import pandas as pd

        now = datetime.now(ny_tz)
        mock_cal.return_value.schedule.return_value = pd.DataFrame(
            {
                "market_open": [pd.Timestamp(now - timedelta(hours=3))],
                "market_close": [pd.Timestamp(now + timedelta(hours=3))],
            }
        )
        await pipe._run_loop()

    pipe.evaluate_watchlist_symbol.assert_awaited_once_with("AAPL")
    pipe._refresh_uoa_cache.assert_awaited_once_with("AAPL")
    dispatched_uids = [
        c.args[0] for c in pipe._dispatch_wall_break_alerts.await_args_list
    ]
    assert dispatched_uids == [1, 2]


@pytest.mark.asyncio
async def test_wall_break_fast_pass_filters_disabled_users() -> None:
    """牆突破快速偵測路徑應先過濾關閉 intraday_watchlist_pipeline 的使用者。"""
    pipe = IntradayScanPipeline(_mock_bot())
    pipe._wall_break_fast_monitor = MagicMock()
    pipe._wall_break_fast_monitor.begin_cycle = MagicMock()
    pipe._dispatch_wall_break_alerts = AsyncMock()  # type: ignore[method-assign]
    ev = SimpleNamespace(
        symbol_gex={"call_wall": 105.0, "put_wall": 85.0},
        metrics=SimpleNamespace(current_price=100.0),
    )
    pipe._latest_evals["NVDA"] = (datetime.now(ny_tz), ev)  # type: ignore[assignment]

    settings_all_off = _settings_map(
        {
            1: {"intraday_watchlist_pipeline": False},
            2: {"intraday_watchlist_pipeline": False},
        }
    )
    with (
        patch("config.WALL_BREAK_FAST_PASS_ENABLED", True),
        patch.object(pl, "is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "database.get_all_watchlist",
            return_value=[(1, "NVDA", True), (2, "NVDA", True)],
        ),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings_all_off,
        ),
        patch(
            "services.notification_dispatch_recorder.flush_dispatch_records",
            new=AsyncMock(),
        ),
    ):
        await pipe._run_wall_break_fast_pass()

    pipe._dispatch_wall_break_alerts.assert_not_awaited()

    settings_one_on = _settings_map(
        {
            1: {"intraday_watchlist_pipeline": False},
            2: {"intraday_watchlist_pipeline": True},
        }
    )
    pipe._latest_evals["NVDA"] = (datetime.now(ny_tz), ev)  # type: ignore[assignment]
    with (
        patch("config.WALL_BREAK_FAST_PASS_ENABLED", True),
        patch.object(pl, "is_market_open", return_value=True),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "database.get_all_watchlist",
            return_value=[(1, "NVDA", True), (2, "NVDA", True)],
        ),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings_one_on,
        ),
        patch(
            "services.notification_dispatch_recorder.flush_dispatch_records",
            new=AsyncMock(),
        ),
    ):
        await pipe._run_wall_break_fast_pass()

    pipe._dispatch_wall_break_alerts.assert_awaited_once()
    assert pipe._dispatch_wall_break_alerts.await_args is not None
    assert pipe._dispatch_wall_break_alerts.await_args.args[0] == 2


# ------------------------------------------------------------------
# F8: TelemetryMonitorCog
# ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("block_reason", ["scanner", "channel"])
async def test_telemetry_skips_macro_dates_when_all_order_users_disabled(
    block_reason: str,
) -> None:
    """所有有活躍掛單的使用者皆關閉 order_telemetry 或 telemetry_orders 時，不抓取總經事件日期。"""
    from cogs.trading.telemetry import _dispatch_order_telemetry_alignment_alert

    orders = [
        {
            "id": 1,
            "user_id": 10,
            "symbol": "AAPL",
            "side": "BUY",
            "validity": "DAY",
        }
    ]
    settings = _settings_map({10: {"order_telemetry": block_reason != "scanner"}})

    with (
        patch("database.orders.get_all_active_orders", return_value=orders),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "cogs.trading.telemetry.is_channel_enabled",
            new=AsyncMock(return_value=(block_reason != "channel")),
        ),
        patch(
            "services.order_telemetry_service.collect_macro_event_dates",
            new=AsyncMock(return_value=set()),
        ) as mock_collect,
        patch(
            "services.order_telemetry_service.build_telemetry_alignment_items",
            new=AsyncMock(),
        ) as mock_build,
    ):
        await _dispatch_order_telemetry_alignment_alert(_mock_bot(), session="REGULAR")

    mock_collect.assert_not_awaited()
    mock_build.assert_not_awaited()


# ------------------------------------------------------------------
# F9: WtiMonitorCog
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wti_monitor_skips_quote_when_all_users_disabled() -> None:
    """所有使用者皆關閉 wti_oil_monitor 時，不呼叫 get_quote('CL=F')。"""
    from cogs.trading.wti_monitor import WtiMonitorCog

    cog = WtiMonitorCog(_mock_bot())
    settings = _settings_map({1: {"wti_oil_monitor": False}})

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return cls(2026, 10, 20, 10, 0, tzinfo=market_time.ny_tz)

    with (
        patch("cogs.trading.wti_monitor.datetime", _FakeDT),
        patch("database.get_all_user_ids", return_value=[1]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "services.market_data_service.get_quote", new_callable=AsyncMock
        ) as mock_quote,
    ):
        try:
            await cog.wti_oil_monitor.coro(cog)
        finally:
            await cog.cog_unload()

    mock_quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_wti_evaluate_alerts_filters_scanner_and_channel() -> None:
    """_evaluate_wti_alerts 僅針對同時開啟 wti_oil_monitor 與 alpha_wti_oil 的使用者分析與推播。"""
    from cogs.trading.wti_monitor import WtiMonitorCog
    from database.wti_config import WtiAlertConfig
    from market_analysis.wti_analysis import (
        WtiAlertType,
        WtiAnalysisResult,
        WtiTechnicals,
    )

    cog = WtiMonitorCog(_mock_bot())
    settings = _settings_map(
        {
            1: {"wti_oil_monitor": True},
            2: {"wti_oil_monitor": False},
            3: {"wti_oil_monitor": True},
        }
    )

    async def _channel_enabled(uid: int, _ch: str) -> bool:
        return uid != 3

    with (
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 98.0},
        ),
        patch("database.get_kv_cache_with_age", return_value=(None, None)),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.get_all_user_ids", return_value=[1, 2, 3]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "cogs.trading.wti_monitor.is_channel_enabled",
            new=AsyncMock(side_effect=_channel_enabled),
        ),
        patch(
            "cogs.trading.wti_monitor.get_wti_config",
            new_callable=AsyncMock,
            return_value=WtiAlertConfig(
                upper_price=95.0, lower_price=None, pct_change_threshold=3.0
            ),
        ),
        patch("database.get_user_watchlist", return_value=[]),
        patch("database.get_kv_cache", return_value=None),
        patch(
            "cogs.trading.wti_monitor.analyze_wti",
            new_callable=AsyncMock,
            return_value=WtiAnalysisResult(
                alert_type=WtiAlertType.UPPER_BREACH,
                technicals=WtiTechnicals(price=98.0),
                threshold_value=95.0,
            ),
        ),
        patch(
            "cogs.trading.wti_monitor.create_wti_alert_embed", return_value=MagicMock()
        ),
        patch(
            "cogs.trading.wti_monitor.notify", new_callable=AsyncMock, return_value=True
        ) as mock_notify,
    ):
        try:
            await cog._evaluate_wti_alerts()
        finally:
            await cog.cog_unload()

    mock_notify.assert_awaited_once()
    assert mock_notify.await_args is not None
    assert mock_notify.await_args.args[1] == 1


# ------------------------------------------------------------------
# F10: HedgeMonitorService
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hedge_monitor_cycle_enforces_leader_memory_and_23x5_gates() -> None:
    """_run_monitor_cycle 須依序檢查 leader、記憶體安全與 23/5 交易時段閘門。"""
    service = HedgeMonitorService(_mock_bot(is_leader=False))
    service._check_spikes_and_alerts = AsyncMock()  # type: ignore[method-assign]

    await service._run_monitor_cycle()
    service._check_spikes_and_alerts.assert_not_awaited()

    service.bot._is_leader_instance = True
    with patch("services.llm_service.is_memory_safe", return_value=False):
        await service._run_monitor_cycle()
    service._check_spikes_and_alerts.assert_not_awaited()

    with (
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "services.hedge_monitor_service.market_time.is_equity_23x5_open",
            return_value=False,
        ),
    ):
        await service._run_monitor_cycle()
    service._check_spikes_and_alerts.assert_not_awaited()

    with (
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "services.hedge_monitor_service.market_time.is_equity_23x5_open",
            return_value=True,
        ),
    ):
        await service._run_monitor_cycle()
    service._check_spikes_and_alerts.assert_awaited_once()


@pytest.mark.asyncio
async def test_hedge_monitor_skips_vix_fetch_when_all_users_disabled() -> None:
    """所有使用者關閉 hedge_monitor 或對沖頻道時，不呼叫 get_vix_spot_strict()。"""
    service = HedgeMonitorService(_mock_bot())
    settings = _settings_map({1: {"hedge_monitor": False}, 2: {"hedge_monitor": True}})

    with (
        patch("database.get_all_user_ids", return_value=[1, 2]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "services.hedge_monitor_service.is_channel_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new_callable=AsyncMock,
        ) as mock_vix,
    ):
        await service._check_spikes_and_alerts()

    mock_vix.assert_not_awaited()


@pytest.mark.asyncio
async def test_hedge_monitor_only_assesses_enabled_users_on_spike() -> None:
    """VIX 急升時只對開啟 hedge_monitor 與對沖頻道的使用者執行評估。"""
    service = HedgeMonitorService(_mock_bot())
    service._last_vix_level = 18.0  # type: ignore[assignment]
    service._last_vix_stage = 2  # type: ignore[assignment]
    service._assess_and_alert_user = AsyncMock()  # type: ignore[method-assign]

    settings = _settings_map(
        {
            1: {"hedge_monitor": True},
            2: {"hedge_monitor": False},
            3: {"hedge_monitor": True},
        }
    )

    async def _channel_enabled(uid: int, _ch: str) -> bool:
        return uid != 3

    with (
        patch("database.get_all_user_ids", return_value=[1, 2, 3]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value=settings,
        ),
        patch(
            "services.hedge_monitor_service.is_channel_enabled",
            new=AsyncMock(side_effect=_channel_enabled),
        ),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new_callable=AsyncMock,
            return_value=25.0,
        ),
    ):
        await service._check_spikes_and_alerts()

    service._assess_and_alert_user.assert_awaited_once()
    assert service._assess_and_alert_user.await_args is not None
    assert service._assess_and_alert_user.await_args.args[0] == 1


@pytest.mark.asyncio
async def test_sync_edge_watchlist_skips_empty_rows() -> None:
    """空資料列不得讓整輪 edge 同步失敗。"""
    import config
    from cogs.trading.scheduler import _sync_edge_watchlist

    with (
        patch.object(config, "TUNNEL_URL", "http://edge.local", create=True),
        patch("database.get_all_watchlist", return_value=[(), (1, "AAPL", True)]),
        patch("database.get_all_portfolio", return_value=[(), (1, "a1", "nvda")]),
        patch(
            "services.intraday_scanner_gate.get_intraday_scanner_settings_many",
            return_value={},
        ),
        patch(
            "services.edge_cache_client.sync_watchlist_symbols",
            new_callable=AsyncMock,
        ) as mock_sync,
    ):
        await _sync_edge_watchlist()

    mock_sync.assert_awaited_once_with(["AAPL"], ["NVDA"])
