from typing import Any, Dict
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

import market_time
from cogs.embed_builders.alert_embeds import create_vix_tail_risk_embed
from cogs.trading.scheduler import SchedulerCog


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    bot._is_leader_instance = True
    bot.queue_dm = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    return bot


def test_create_vix_tail_risk_embed_formatting() -> None:
    """Test create_vix_tail_risk_embed handles valid and invalid inputs gracefully."""
    # 1. Valid panic inputs
    embed = create_vix_tail_risk_embed(
        vts_ratio=1.15,
        vix=32.5,
        trigger_reason="VIX 飆升至 32.5 (突破 30.0 極端恐慌線)",
    )
    assert embed.title == "🦇 雷達：VIX 期限結構倒掛與黑天鵝預警"
    fields: Dict[str, str] = {
        str(f.name): str(f.value)
        for f in embed.fields
        if f.name is not None and f.value is not None
    }
    assert "\x1b[1;37m1.15\x1b[0m (嚴重倒掛 🚨)" in fields["🌐 VIX 水位"]
    assert "\x1b[1;37m32.5\x1b[0m (極端恐慌 🚨)" in fields["🌐 VIX 水位"]
    assert "VIX 飆升至 32.5" in fields["🎯 觸發原因"]

    # 2. Defensive fallback on 0.0 or invalid inputs
    embed_invalid = create_vix_tail_risk_embed(vts_ratio=0.0, vix=0.0)
    fields_invalid: Dict[str, str] = {
        str(f.name): str(f.value)
        for f in embed_invalid.fields
        if f.name is not None and f.value is not None
    }
    assert "\x1b[1;37mN/A\x1b[0m (數據未更新)" in fields_invalid["🌐 VIX 水位"]
    assert "\x1b[1;37mN/A\x1b[0m (數據異常)" in fields_invalid["🌐 VIX 水位"]


@pytest.mark.asyncio
async def test_dynamic_market_scanner_blocks_false_alarm_vix_zero(
    mock_bot: Any,
) -> None:
    """
    [User Bug Reproduction Case]
    When VIX=0.0 (API failure) and VTS=1.0 (empty fallback),
    the system MUST NOT trigger any tail risk alert.
    """
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", new_callable=AsyncMock):
        # Mock API outputs: VIX is 0.0 (empty), VTS is invalid
        mock_quote.side_effect = (
            lambda sym: {"c": 0.0} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 0.0,
            "vts_state": "UNKNOWN",
            "is_valid": False,
            "vix_front": None,
            "vix_back": None,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        # Ensure NO DM was queued
        mock_bot.queue_dm.assert_not_called()
        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_blocks_false_alarm_mild_vts(
    mock_bot: Any,
) -> None:
    """
    When VIX=15.0 and VTS=1.00 (flat),
    it is NOT a black swan event, so no alert should be sent.
    """
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", new_callable=AsyncMock):
        mock_quote.side_effect = (
            lambda sym: {"c": 15.0} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 1.00,
            "vts_state": "Backwardation",
            "is_valid": True,
            "vix_front": 15.0,
            "vix_back": 15.0,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        # Ensure NO DM was queued
        mock_bot.queue_dm.assert_not_called()
        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_triggers_on_vix_surge(mock_bot: Any) -> None:
    """
    When VIX >= 30.0 (valid panic), it triggers the tail-risk alert
    and writes to KV cache cooldown.
    """
    saved_kv: Dict[str, Any] = {}

    async def mock_save(k: str, v: Any) -> None:
        saved_kv[k] = v

    def mock_get(k: str) -> Any:
        return saved_kv.get(k)

    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", side_effect=mock_get
    ), patch("database.save_kv_cache", side_effect=mock_save):
        mock_quote.side_effect = (
            lambda sym: {"c": 32.5} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 1.02,
            "vts_state": "Backwardation",
            "is_valid": True,
            "vix_front": 32.5,
            "vix_back": 31.8,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        # Assert DM was queued once
        assert mock_bot.queue_dm.call_count == 1
        args, kwargs = mock_bot.queue_dm.call_args
        assert args[0] == 123456789
        embed = kwargs["embed"]
        assert embed.title == "🦇 雷達：VIX 期限結構倒掛與黑天鵝預警"

        # Check cooldown key was recorded (aligned with 23/5 session date)
        today_str = market_time.get_23x5_session_date().strftime("%Y%m%d")
        cooldown_key = f"macro_tail_risk_alert_123456789_{today_str}"
        assert saved_kv.get(cooldown_key) == 1

        # Second execution on same day: should NOT spam DM again due to cooldown
        mock_bot.queue_dm.reset_mock()
        await cog.dynamic_market_scanner()
        mock_bot.queue_dm.assert_not_called()

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_notify_false_writes_no_cooldown(
    mock_bot: Any,
) -> None:
    """notify() 回傳 False（未入列）時不得寫入黑天鵝每日冷卻旗標。"""
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", new_callable=AsyncMock) as mock_save, patch(
        "services.notification_dispatcher.notify",
        new_callable=AsyncMock,
        return_value=False,
    ) as mock_notify:
        mock_quote.side_effect = (
            lambda sym: {"c": 32.5} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 1.02,
            "vts_state": "Backwardation",
            "is_valid": True,
            "vix_front": 32.5,
            "vix_back": 31.8,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        assert mock_notify.await_count == 1
        assert (
            mock_notify.await_args_list[-1]
            .kwargs["dedup_key"]
            .startswith("macro_tail_risk_alert_123456789_")
        )
        assert not [
            c
            for c in mock_save.await_args_list
            if str(c.args[0]).startswith("macro_tail_risk_alert_")
        ]

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_triggers_on_severe_vts_inversion(
    mock_bot: Any,
) -> None:
    """
    When VTS >= 1.10 AND VIX >= 20.0 (severe backwardation with elevated fear),
    it triggers the tail-risk alert.
    """
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[987654321]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", new_callable=AsyncMock):
        mock_quote.side_effect = (
            lambda sym: {"c": 24.0} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 1.15,
            "vts_state": "Backwardation",
            "is_valid": True,
            "vix_front": 24.0,
            "vix_back": 20.87,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        assert mock_bot.queue_dm.call_count == 1
        args, kwargs = mock_bot.queue_dm.call_args
        assert args[0] == 987654321

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_skips_when_memory_unsafe(mock_bot: Any) -> None:
    """當 is_memory_safe() 回傳 False（RAM+Swap 水位 > 85%）時，
    dynamic_market_scanner 應該直接跳過本輪掃描，不觸發任何 quote/DM 呼叫。"""
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=False
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", new_callable=AsyncMock):
        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        # 記憶體不安全時應該在抓取任何行情資料之前就跳過整輪掃描
        mock_quote.assert_not_called()
        mock_vts.assert_not_called()
        mock_bot.queue_dm.assert_not_called()

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_spx_sanity_bounds(mock_bot: Any) -> None:
    """P2: 驗證 dynamic_market_scanner 在寫入 macro_spx kv_cache 前，
    嚴格檢驗 spx_val 合理性邊界 [3000.0, 15000.0]，過濾異常報價。"""
    mock_save_kv = AsyncMock()
    with patch("market_time.is_market_open", return_value=True), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ), patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ), patch("database.get_all_watchlist", return_value=[]), patch(
        "database.get_all_user_ids", return_value=[]
    ), patch("database.is_notification_enabled", return_value=False), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", mock_save_kv):
        # Case 1: SPX = 5500.0 (正常)
        mock_quote.side_effect = (
            lambda sym: {"c": 5500.0} if sym == "^SPX" else {"c": 15.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 0.9,
            "is_valid": True,
            "vts_state": "CONTANGO",
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        spx_saves = [
            call for call in mock_save_kv.call_args_list if call[0][0] == "macro_spx"
        ]
        assert len(spx_saves) == 1
        assert spx_saves[0][0][1] == 5500.0

        # Case 2: SPX = 550.0 (異常過低，例如誤傳 SPY 價格)
        mock_save_kv.reset_mock()
        mock_quote.side_effect = (
            lambda sym: {"c": 550.0} if sym == "^SPX" else {"c": 15.0}
        )
        await cog.dynamic_market_scanner()

        spx_saves_invalid = [
            call for call in mock_save_kv.call_args_list if call[0][0] == "macro_spx"
        ]
        assert len(spx_saves_invalid) == 0

        # Case 3: SPX = 25000.0 (異常過高)
        mock_save_kv.reset_mock()
        mock_quote.side_effect = (
            lambda sym: {"c": 25000.0} if sym == "^SPX" else {"c": 15.0}
        )
        await cog.dynamic_market_scanner()

        spx_saves_high = [
            call for call in mock_save_kv.call_args_list if call[0][0] == "macro_spx"
        ]
        assert len(spx_saves_high) == 0

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_extended_23x5_refreshes_macro_and_skips_rth_only(
    mock_bot: Any,
) -> None:
    """23/5 延長時段（is_market_open=False, is_equity_23x5_open=True）應更新總經快取並評估
    VIX 尾部風險預警，但絕不執行 SPY GEX、edge 自選同步或 NRO 期權掃描。"""
    scan_cog = MagicMock()
    scan_cog._run_market_scan_logic = AsyncMock()
    mock_bot.get_cog.return_value = scan_cog
    saved_kv: Dict[str, Any] = {}

    async def mock_save(k: str, v: Any) -> None:
        saved_kv[k] = v

    with patch("market_time.is_market_open", return_value=False), patch(
        "market_time.is_equity_23x5_open", return_value=True
    ), patch("services.llm_service.is_memory_safe", return_value=True), patch(
        "services.market_data_service.get_quote"
    ) as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ) as mock_fetch_gex, patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ) as mock_sync_edge, patch(
        "database.get_all_user_ids", return_value=[123456789]
    ), patch("database.is_notification_enabled", return_value=True), patch(
        "database.get_kv_cache", return_value=None
    ), patch("database.save_kv_cache", side_effect=mock_save):
        mock_quote.side_effect = lambda sym: (
            {"c": 31.5}
            if sym == "^VIX"
            else (
                {"c": 5400.0}
                if sym == "^SPX"
                else ({"c": 4.25} if sym == "^TNX" else {"c": 72.5})
            )
        )
        mock_vts.return_value = {
            "vts_ratio": 1.05,
            "vts_state": "Backwardation",
            "is_valid": True,
        }

        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        # 總經快取應全數寫入
        assert saved_kv.get("macro_spx") == 5400.0
        assert saved_kv.get("macro_vix") == 31.5
        assert saved_kv.get("macro_us10y") == 4.25
        assert saved_kv.get("macro_wti") == 72.5
        assert saved_kv.get("macro_vts_ratio") == 1.05

        # VIX 尾部風險 DM 應觸發
        assert mock_bot.queue_dm.call_count == 1

        # RTH 專屬邏輯絕不可被呼叫
        mock_fetch_gex.assert_not_called()
        mock_sync_edge.assert_not_called()
        scan_cog._run_market_scan_logic.assert_not_called()

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_skips_when_23x5_closed(
    mock_bot: Any,
) -> None:
    """美股 23/5 休市或每日維護時段（is_market_open=False, is_equity_23x5_open=False）
    應完整跳過本輪掃描，不抓取任何報價或發送通知。"""
    scan_cog = MagicMock()
    scan_cog._run_market_scan_logic = AsyncMock()
    mock_bot.get_cog.return_value = scan_cog

    with patch("market_time.is_market_open", return_value=False), patch(
        "market_time.is_equity_23x5_open", return_value=False
    ), patch("services.market_data_service.get_quote") as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch(
        "market_analysis.index_microstructure.fetch_core_macro_metrics",
        new_callable=AsyncMock,
    ) as mock_fetch_gex, patch(
        "cogs.trading.scheduler._sync_edge_watchlist",
        new_callable=AsyncMock,
    ) as mock_sync_edge:
        cog = SchedulerCog(mock_bot)
        await cog.dynamic_market_scanner()

        mock_quote.assert_not_called()
        mock_vts.assert_not_called()
        mock_fetch_gex.assert_not_called()
        mock_sync_edge.assert_not_called()
        scan_cog._run_market_scan_logic.assert_not_called()
        mock_bot.queue_dm.assert_not_called()

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()


@pytest.mark.asyncio
async def test_dynamic_market_scanner_dedup_key_shared_across_sunday_overnight_and_monday(
    mock_bot: Any,
) -> None:
    """週日 21:00 ET 夜盤與週一 01:00 ET 共用同一 23/5 交易日去重鍵，避免跨午夜重複推播。"""
    saved_kv: Dict[str, Any] = {}

    async def mock_save(k: str, v: Any) -> None:
        saved_kv[k] = v

    def mock_get(k: str) -> Any:
        return saved_kv.get(k)

    def _make_fake_dt(dt_et: datetime) -> Any:
        class _FakeDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> "_FakeDT":
                return cls(
                    dt_et.year,
                    dt_et.month,
                    dt_et.day,
                    dt_et.hour,
                    dt_et.minute,
                    tzinfo=market_time.ny_tz,
                )

        return _FakeDT

    sunday_night = datetime(2026, 10, 18, 21, 0, tzinfo=market_time.ny_tz)
    monday_early = datetime(2026, 10, 19, 1, 0, tzinfo=market_time.ny_tz)

    with patch("market_time.is_market_open", return_value=False), patch(
        "market_time.is_equity_23x5_open", return_value=True
    ), patch("services.llm_service.is_memory_safe", return_value=True), patch(
        "services.market_data_service.get_quote"
    ) as mock_quote, patch(
        "services.market_data_service.get_vix_term_structure"
    ) as mock_vts, patch("database.get_all_user_ids", return_value=[123456789]), patch(
        "database.is_notification_enabled", return_value=True
    ), patch("database.get_kv_cache", side_effect=mock_get), patch(
        "database.save_kv_cache", side_effect=mock_save
    ):
        mock_quote.side_effect = lambda sym: (
            {"c": 33.0} if sym == "^VIX" else {"c": 5000.0}
        )
        mock_vts.return_value = {
            "vts_ratio": 1.05,
            "vts_state": "Backwardation",
            "is_valid": True,
        }

        cog = SchedulerCog(mock_bot)

        # 週日 21:00 ET 應歸屬 20261019 並觸發一次
        with patch("market_time.datetime", _make_fake_dt(sunday_night)):
            await cog.dynamic_market_scanner()

        assert mock_bot.queue_dm.call_count == 1
        assert saved_kv.get("macro_tail_risk_alert_123456789_20261019") == 1

        # 週一 01:00 ET 同一交易日去重鍵已存在，不再重複推播
        mock_bot.queue_dm.reset_mock()
        with patch("market_time.datetime", _make_fake_dt(monday_early)):
            await cog.dynamic_market_scanner()

        mock_bot.queue_dm.assert_not_called()

        cog.intraday_pipeline.stop()
        cog.dynamic_market_scanner.cancel()
