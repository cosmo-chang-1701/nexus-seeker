from datetime import date, timedelta
from typing import Any
import pytest
from unittest.mock import AsyncMock, patch, MagicMock, PropertyMock
import discord
from discord.app_commands import Choice
import sys
import os

sys.path.append(os.path.join(os.getcwd(), "nexus_core"))
sys.path.append(os.getcwd())

from cogs.unified_terminal.cog import UnifiedTerminalCog
from market_analysis.sentiment.history_storage import PercentileResult
from cogs.unified_terminal.radar_view import UnifiedRadarView, FilterParamsModal
from cogs.unified_terminal.batch_scan_view import (
    BatchScanPaginatedView,
    BatchScanWarningButton,
)

# 磁吸判讀只採 DTE >= 5 的到期日
_FAR_EXPIRY = (date.today() + timedelta(days=10)).isoformat()


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    return bot


@pytest.fixture
def mock_interaction() -> Any:
    interaction = AsyncMock()
    interaction.user.id = 12345
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.is_done.return_value = False
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


@pytest.mark.asyncio
async def test_symbol_hub_opens_radar_panel(mock_bot: Any, mock_interaction: Any):  # type: ignore
    """
    測試當 `/x` 未帶任何參數時，正確展開 Unified Radar Panel (UI 模式)
    """
    cog = UnifiedTerminalCog(mock_bot)

    with patch(
        "cogs.embed_builders.scan_embeds.build_unified_radar_panel_embed"
    ) as mock_build_embed:
        mock_build_embed.return_value = discord.Embed(title="Panel Embed")

        await cog.symbol_hub.callback(  # type: ignore
            cog,  # type: ignore
            mock_interaction,
            symbol=None,
            scan_type=None,
            tag=None,
            squeeze=None,
        )

        mock_interaction.response.defer.assert_called_once_with(ephemeral=True)
        # Should instantiate UnifiedRadarView and send
        call_kwargs = mock_interaction.followup.send.call_args.kwargs
        assert "view" in call_kwargs
        assert isinstance(call_kwargs["view"], UnifiedRadarView)
        assert call_kwargs["embed"].title == "Panel Embed"


@pytest.mark.asyncio
async def test_symbol_hub_bypass_ui(mock_bot: Any, mock_interaction: Any):  # type: ignore
    """
    測試當 `/x` 帶有 scan_type 參數時，能跳過 UI 面板並直接執行 execute_unified_scan (進階用戶 Bypass)
    """
    cog = UnifiedTerminalCog(mock_bot)
    cog.execute_unified_scan = AsyncMock()

    scan_type = Choice(name="ALL", value="ALL")
    await cog.symbol_hub.callback(  # type: ignore
        cog,  # type: ignore
        mock_interaction,
        symbol=None,
        scan_type=scan_type,
        tag="TECH",
        squeeze=True,
    )

    # 預期能直接呼叫 execute_unified_scan，並且將舊參數轉為新的 state
    cog.execute_unified_scan.assert_called_once()
    state = cog.execute_unified_scan.call_args.args[1]

    assert state["scope"] == "ALL"
    # tag 僅對 WATCHLIST 掃描生效，其他範圍一律清空
    assert state["selected_tag"] is None
    assert "squeeze_mode" in state["quant_filters"]


@pytest.mark.asyncio
async def test_radar_view_interactions(mock_bot: Any, mock_interaction: Any):  # type: ignore
    """
    測試 UnifiedRadarView 介面互動與狀態更新邏輯
    """
    cog = UnifiedTerminalCog(mock_bot)
    view = UnifiedRadarView(cog, 12345)

    # 1. Scope Selector Change (非 WATCHLIST 不讀 DB)
    with patch.object(
        type(view.scope_select), "values", new_callable=PropertyMock
    ) as mock_values:
        mock_values.return_value = ["HOLDINGS"]
        await view.on_scope_change(mock_interaction)
    assert view.scope == "HOLDINGS"
    mock_interaction.response.edit_message.assert_called_once()

    # 2. Filter Selector Change
    mock_interaction.response.edit_message.reset_mock()
    with patch.object(
        type(view.filter_select), "values", new_callable=PropertyMock
    ) as mock_values:
        mock_values.return_value = ["exclude_martial_law", "strict_liquidity"]
        await view.on_filter_change(mock_interaction)
    assert "exclude_martial_law" in view.quant_filters
    assert "strict_liquidity" in view.quant_filters
    mock_interaction.response.edit_message.assert_called_once()

    # 3. Parameter Modal Popup
    await view.on_adjust_params(mock_interaction)
    mock_interaction.response.send_modal.assert_called_once()
    modal = mock_interaction.response.send_modal.call_args.args[0]
    assert isinstance(modal, FilterParamsModal)

    # 4. Execute Scan Route
    cog.execute_unified_scan = AsyncMock()
    mock_interaction.response.is_done.return_value = (
        True  # 假設在 interaction 中被 defer
    )
    await view.on_execute_scan(mock_interaction)
    mock_interaction.response.defer.assert_called()
    cog.execute_unified_scan.assert_called_once_with(
        mock_interaction, view.get_state_dict(), 12345
    )


@pytest.mark.asyncio
async def test_execute_unified_scan_filters(mock_bot: Any, mock_interaction: Any):  # type: ignore
    """
    測試 execute_unified_scan 是否正確根據 state 的進階條件過濾標的
    """
    cog = UnifiedTerminalCog(mock_bot)

    state = {
        "scope": "ALL",  # 使用 ALL 避免針對 WATCHLIST 等特定情境進行 mock
        "quant_filters": ["exclude_martial_law"],
        "params": {
            "max_pain_threshold": 10.0,  # 10% 限制
            "abs_support_tolerance": 1.0,
            "silent_period_days": 5,
        },
        "selected_tag": None,
    }

    # Mocking target symbols gathering to return fake tickers
    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:
        # Mock active orders, holdings, portfolio
        # Active orders uses dict access (o["symbol"]), portfolio uses tuple index (row[1])
        def mock_to_thread_side_effect(func: Any, *args, **kwargs):  # type: ignore
            name = getattr(func, "__name__", "")
            if "get_user_portfolio" in name:
                return [(123, "AAPL"), (123, "TSLA")]
            if "get_user_active_orders" in name:
                return [{"symbol": "AAPL"}, {"symbol": "TSLA"}]
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        with patch("services.asset_manager.AssetManager.get_assets", return_value=[]):
            # Setup fetch radar data responses
            async def fake_fetch(sym: Any):  # type: ignore
                if sym == "AAPL":
                    # 符合條件：max_pain distance < 10%，且無底牆破位
                    # distance_pct 與正式環境（sentiment/max_pain.py、radar_data.py）
                    # 一致，採百分比數值（5.0 代表 5%），而非小數。
                    return {
                        "symbol": "AAPL",
                        "skew": -0.2,
                        "max_pain": {"distance_pct": 5.0},  # 5% < 10%
                    }
                elif sym == "TSLA":
                    # 違反 exclude_martial_law (distance_pct == 15.0 > 10.0)
                    return {
                        "symbol": "TSLA",
                        "skew": -0.2,
                        "max_pain": {"distance_pct": 15.0},
                    }
                return None

            cog._fetch_sym_radar_data_fast = fake_fetch  # type: ignore

            # build_radar_scan_embed/BatchScanPaginatedView are imported at module
            # top in cogs/unified_terminal/batch_scan.py, which is where
            # execute_unified_scan() now lives (BatchScanMixin), so the patch
            # must target that submodule rather than the cog.py facade.
            # Mock build_radar_scan_embed to capture the filtered result
            with patch(
                "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
            ) as mock_builder:
                mock_builder.return_value = discord.Embed(title="Radar Scan")

                # Mock BatchScanPaginatedView
                with patch(
                    "cogs.unified_terminal.batch_scan.BatchScanPaginatedView"
                ) as MockView:
                    MockView.return_value = discord.ui.View()

                    await cog.execute_unified_scan(mock_interaction, state, 12345)

                    # Assert what was passed to build_radar_scan_embed
                    mock_builder.assert_called_once()
                    filtered_results = mock_builder.call_args.args[0]
                    assert len(filtered_results) == 1
                    assert filtered_results[0]["symbol"] == "AAPL"


@pytest.mark.asyncio
async def test_execute_unified_scan_squeeze_mode_filter(
    mock_bot: Any, mock_interaction: Any
) -> None:
    """
    測試 execute_unified_scan 的 squeeze_mode 會正確套用為 require_squeeze_firing 過濾。
    """
    cog = UnifiedTerminalCog(mock_bot)

    state = {
        "scope": "ALL",
        "quant_filters": ["squeeze_mode"],
        "params": {
            "max_pain_threshold": 10.0,
            "abs_support_tolerance": 1.0,
            "silent_period_days": 5,
        },
        "selected_tag": None,
    }

    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:

        def mock_to_thread_side_effect(func: Any, *args, **kwargs):  # type: ignore
            name = getattr(func, "__name__", "")
            if "get_user_portfolio" in name:
                return [(123, "AAPL"), (123, "TSLA")]
            if "get_user_active_orders" in name:
                return [{"symbol": "AAPL"}, {"symbol": "TSLA"}]
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        with patch("services.asset_manager.AssetManager.get_assets", return_value=[]):

            async def fake_fetch(sym: Any):  # type: ignore
                if sym == "AAPL":
                    return {
                        "symbol": "AAPL",
                        "quote": {"c": 105.0},
                        "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
                        "psq_result": {"is_squeezing": True, "momentum_value": 1.2},
                        "gex_profile_data": {"put_wall": 100.0},
                        "uoa": [],
                    }
                if sym == "TSLA":
                    return {
                        "symbol": "TSLA",
                        "quote": {"c": 105.0},
                        "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
                        "psq_result": {"is_squeezing": False, "momentum_value": 1.2},
                        "gex_profile_data": {"put_wall": 100.0},
                        "uoa": [],
                    }
                return None

            cog._fetch_sym_radar_data_fast = fake_fetch  # type: ignore

            with patch(
                "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
            ) as mock_builder:
                mock_builder.return_value = discord.Embed(title="Radar Scan")
                with patch(
                    "cogs.unified_terminal.batch_scan.BatchScanPaginatedView"
                ) as MockView:
                    MockView.return_value = discord.ui.View()
                    await cog.execute_unified_scan(mock_interaction, state, 12345)

                    mock_builder.assert_called_once()
                    filtered_results = mock_builder.call_args.args[0]
                    assert len(filtered_results) == 1
                    assert filtered_results[0]["symbol"] == "AAPL"


@pytest.mark.asyncio
async def test_execute_unified_scan_magnetic_filters(
    mock_bot: Any, mock_interaction: Any
) -> None:
    """
    測試 execute_unified_scan 是否正確根據 magnetic_filters 條件過濾標的
    """
    cog = UnifiedTerminalCog(mock_bot)

    state = {
        "scope": "ALL",
        "quant_filters": ["magnetic_filters"],
        "params": {
            "min_max_pain_dev": 0.10,
            "abs_support_tolerance": 1.0,
        },
        "selected_tag": None,
    }

    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:

        def mock_to_thread_side_effect(func: Any, *args, **kwargs):  # type: ignore
            name = getattr(func, "__name__", "")
            if "get_user_portfolio" in name:
                return [(123, "AAPL"), (123, "NVDA")]
            if "get_user_active_orders" in name:
                return [
                    {"symbol": "AAPL"},
                    {"symbol": "NVDA"},
                    {"symbol": "TSLA"},
                    {"symbol": "AMD"},
                    {"symbol": "MSFT"},
                ]

            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        with patch("services.asset_manager.AssetManager.get_assets", return_value=[]):

            async def fake_fetch(sym: Any):  # type: ignore
                if sym == "AAPL":
                    # 符合條件：dev > 0.10, price >= putwall, abs(volume_poc - putwall)/putwall < 0.01
                    return {
                        "symbol": "AAPL",
                        "quote": {"c": 115.0},
                        "max_pain": {
                            "max_pain": 100.0,
                            "expiry": _FAR_EXPIRY,
                        },  # dev = 15.0/100 = 0.15 > 0.10
                        "gex_profile_data": {"put_wall": 110.0},  # price 115 >= 110
                        "volume_poc": 110.5,  # abs(110.5 - 110)/110 = 0.0045 < 0.01
                        "dp_poc": 110.5,
                    }
                elif sym == "NVDA":
                    # 違反 min_max_pain_dev：dev <= 0.10
                    return {
                        "symbol": "NVDA",
                        "quote": {"c": 105.0},
                        "max_pain": {
                            "max_pain": 100.0,
                            "expiry": _FAR_EXPIRY,
                        },  # dev = 5/100 = 0.05 <= 0.10
                        "gex_profile_data": {"put_wall": 100.0},
                        "volume_poc": 100.5,
                        "dp_poc": 100.5,
                    }
                elif sym == "TSLA":
                    # 違反 exclude_putwall_breach：price < putwall
                    return {
                        "symbol": "TSLA",
                        "quote": {"c": 95.0},
                        "max_pain": {
                            "max_pain": 80.0,
                            "expiry": _FAR_EXPIRY,
                        },  # dev = 15/80 > 0.10
                        "gex_profile_data": {"put_wall": 100.0},  # price 95 < 100
                        "volume_poc": 100.5,
                        "dp_poc": 100.5,
                    }
                elif sym == "AMD":
                    # 違反 require_absolute_support：volume_poc 差距 >= 1%
                    return {
                        "symbol": "AMD",
                        "quote": {"c": 115.0},
                        "max_pain": {
                            "max_pain": 100.0,
                            "expiry": _FAR_EXPIRY,
                        },  # dev = 0.15 > 0.10
                        "gex_profile_data": {"put_wall": 110.0},
                        "volume_poc": 115.0,  # abs(115 - 110)/110 = 5/110 = 0.045 >= 0.01
                        "dp_poc": 115.0,
                    }
                elif sym == "MSFT":
                    # 僅有 DTE < 5 的痛點：其餘條件全過，仍不得通過磁吸過濾
                    return {
                        "symbol": "MSFT",
                        "quote": {"c": 115.0},
                        "max_pain": {
                            "max_pain": 100.0,
                            "expiry": (date.today() + timedelta(days=2)).isoformat(),
                        },
                        "gex_profile_data": {"put_wall": 110.0},
                        "volume_poc": 110.5,
                        "dp_poc": 110.5,
                    }
                return None

            cog._fetch_sym_radar_data_fast = fake_fetch  # type: ignore

            with patch(
                "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
            ) as mock_builder:
                mock_builder.return_value = discord.Embed(title="Radar Scan")
                with patch(
                    "cogs.unified_terminal.batch_scan.BatchScanPaginatedView"
                ) as MockView:
                    MockView.return_value = discord.ui.View()
                    await cog.execute_unified_scan(mock_interaction, state, 12345)

                    mock_builder.assert_called_once()
                    filtered_results = mock_builder.call_args.args[0]
                    assert len(filtered_results) == 1
                    assert filtered_results[0]["symbol"] == "AAPL"


@pytest.mark.asyncio
async def test_batch_scan_magnetic_filters_backward_compatible_with_dp_poc(
    mock_bot: Any, mock_interaction: Any
) -> None:
    """驗證當標的僅包含歷史 dp_poc（無 volume_poc 鍵）時，高階磁吸過濾器仍可向下相容正確比對。"""
    from cogs.unified_terminal.cog import UnifiedTerminalCog

    cog = UnifiedTerminalCog(mock_bot)
    state: dict[str, Any] = {
        "scope": "ALL",
        "quant_filters": ["magnetic_filters"],
        "params": {},
        "selected_tag": None,
    }

    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:

        def mock_to_thread_side_effect(func: Any, *args: Any, **kwargs: Any) -> Any:
            name = getattr(func, "__name__", "")
            if "get_user_portfolio" in name:
                return [(123, "AAPL")]
            if "get_user_active_orders" in name:
                return [{"symbol": "AAPL"}]
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect
        with patch("services.asset_manager.AssetManager.get_assets", return_value=[]):

            async def fake_fetch(sym: Any):  # type: ignore
                return {
                    "symbol": "AAPL",
                    "quote": {"c": 115.0},
                    "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
                    "gex_profile_data": {"put_wall": 110.0},
                    "dp_poc": 110.5,  # 僅提供舊版 dp_poc
                }

            cog._fetch_sym_radar_data_fast = fake_fetch  # type: ignore

            with patch(
                "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
            ) as mock_builder:
                mock_builder.return_value = discord.Embed(title="Radar Scan")
                with patch(
                    "cogs.unified_terminal.batch_scan.BatchScanPaginatedView"
                ) as MockView:
                    MockView.return_value = discord.ui.View()
                    await cog.execute_unified_scan(mock_interaction, state, 12345)

                    mock_builder.assert_called_once()
                    filtered_results = mock_builder.call_args.args[0]
                    assert len(filtered_results) == 1
                    assert filtered_results[0]["symbol"] == "AAPL"


@pytest.mark.asyncio
async def test_batch_scan_alpha_filters_and_pagination(
    mock_bot: Any, mock_interaction: Any
) -> None:
    """
    測試:
    1. Alpha 訊號 (TDP, UOA) 正確過濾標的。
    2. 當符合條件的標的超過 10 個、產生多頁 embeds 時，cog 只送出「一次」
       followup.send，並將所有分頁封裝進單一則訊息的 BatchScanPaginatedView，
       翻頁交由使用者點擊 ◀/▶ 按鈕就地編輯同一則訊息，藉此繞過 Discord
       單一互動的 followup 訊息數量上限。
    """
    cog = UnifiedTerminalCog(mock_bot)
    state: dict[str, Any] = {
        "scope": "WATCHLIST",
        "quant_filters": ["tdp_mode", "uoa_mode"],
        "params": {},
        "selected_tag": None,
    }

    # 模擬 15 檔標的資料，前 12 檔符合 Alpha 條件
    async def mock_fetch_sym(sym: str) -> dict[str, Any]:
        idx = int(sym.replace("SYM_", ""))
        is_valid = idx <= 12
        return {
            "symbol": sym,
            "quote": {"c": 90.0 if is_valid else 110.0},
            "ma20": 100.0,
            "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
            "volume_poc": 100.0,
            "dp_poc": 100.0,
            "uoa": [{"trade_type": "SWEEP", "delta": 1.5 if is_valid else 0.5}],
        }

    cog._fetch_sym_radar_data_fast = mock_fetch_sym  # type: ignore

    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:
        # 模擬 WATCHLIST 有 15 檔

        def mock_to_thread_side_effect(func: Any, *args: Any, **kwargs: Any):  # type: ignore
            name = getattr(func, "__name__", "")
            if "get_user_watchlist" in name:
                return [[f"SYM_{i}"] for i in range(1, 16)]
            if "get_watchlist_tags" in name:
                return []
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        with patch(
            "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
        ) as mock_builder:
            page_1 = discord.Embed(title="Radar Scan (第 1/2 頁)")
            page_2 = discord.Embed(title="Radar Scan (第 2/2 頁)")
            mock_builder.return_value = [page_1, page_2]

            await cog.execute_unified_scan(mock_interaction, state, 12345)

            mock_builder.assert_called_once()
            filtered_results = mock_builder.call_args.args[0]
            assert len(filtered_results) == 12
            assert filtered_results[0]["symbol"] == "SYM_1"

            # 只送出一次 followup，翻頁改由 BatchScanPaginatedView 就地編輯訊息
            assert mock_interaction.followup.send.call_count == 1

            _, kwargs = mock_interaction.followup.send.call_args
            assert kwargs["embed"].title == "Radar Scan (第 1/2 頁)"
            assert isinstance(kwargs["view"], BatchScanPaginatedView)
            assert kwargs["view"].embeds == [page_1, page_2]


@pytest.mark.asyncio
async def test_batch_scan_reports_error_when_send_fails(
    mock_bot: Any, mock_interaction: Any
) -> None:
    """
    測試:單一 followup.send（帶著整批分頁的 BatchScanPaginatedView）失敗時，
    外層例外處理應補發一則錯誤通知，而不是讓例外往外拋出、整個指令悄無聲息地
    失敗（回歸「第 6/7 頁卻沒有第 7 頁」臭蟲——修正後已不存在「逐頁分別發送」
    這個失敗模式，但仍需確保單次發送失敗時使用者收得到錯誤提示）。
    """
    cog = UnifiedTerminalCog(mock_bot)
    state: dict[str, Any] = {
        "scope": "WATCHLIST",
        "quant_filters": [],
        "params": {},
        "selected_tag": None,
    }

    async def mock_fetch_sym(sym: str) -> dict[str, Any]:
        return {
            "symbol": sym,
            "quote": {"c": 100.0},
            "ma20": 100.0,
            "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
            "volume_poc": 100.0,
            "dp_poc": 100.0,
            "uoa": [],
            "skew": 0.0,
        }

    cog._fetch_sym_radar_data_fast = mock_fetch_sym  # type: ignore

    with patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread:

        def mock_to_thread_side_effect(func: Any, *args: Any, **kwargs: Any):  # type: ignore
            name = getattr(func, "__name__", "")
            if "get_user_watchlist" in name:
                return [[f"SYM_{i}"] for i in range(1, 4)]
            if "get_watchlist_tags" in name:
                return []
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        with patch(
            "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
        ) as mock_builder:
            mock_builder.return_value = [
                discord.Embed(title="Radar Scan (第 1/3 頁)"),
                discord.Embed(title="Radar Scan (第 2/3 頁)"),
                discord.Embed(title="Radar Scan (第 3/3 頁)"),
            ]

            async def send_side_effect(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("view") is not None:
                    raise discord.HTTPException(MagicMock(status=400), "boom")
                return MagicMock()

            mock_interaction.followup.send = AsyncMock(side_effect=send_side_effect)

            await cog.execute_unified_scan(mock_interaction, state, 12345)

            # 第一次呼叫（帶 view，失敗）+ 外層例外處理補發的錯誤通知 = 2 次呼叫
            assert mock_interaction.followup.send.call_count == 2

            call_1, call_2 = mock_interaction.followup.send.call_args_list
            assert "view" in call_1.kwargs

            assert "view" not in call_2.kwargs
            assert "執行批次掃描時發生錯誤" in call_2.kwargs["embed"].description


@pytest.mark.asyncio
async def test_btn_return_panel_switches_back_to_radar_view(
    mock_bot: Any,
    mock_interaction: Any,
) -> None:
    """測試 BatchScanPaginatedView 點擊『🔄 返回控制面板』按鈕時，原地切換回 UnifiedRadarView。"""
    cog = UnifiedTerminalCog(mock_bot)
    embeds = [discord.Embed(title="Radar Page 1")]
    view = BatchScanPaginatedView(embeds, cog, mock_bot, total_items=1)

    with patch(
        "cogs.embed_builders.scan_embeds.build_unified_radar_panel_embed"
    ) as mock_panel_embed:
        mock_panel_embed.return_value = discord.Embed(title="Panel Embed")

        await view.btn_return_panel.callback(mock_interaction)

        mock_interaction.response.edit_message.assert_called_once()
        kwargs = mock_interaction.response.edit_message.call_args.kwargs
        assert kwargs["embed"].title == "Panel Embed"
        assert isinstance(kwargs["view"], UnifiedRadarView)


@pytest.mark.asyncio
async def test_batch_scan_warning_button_concurrent_semaphore(
    mock_bot: Any,
    mock_interaction: Any,
) -> None:
    """測試 BatchScanWarningButton 點擊時能解析警示標的並交給單一警示 hub。"""
    cog = UnifiedTerminalCog(mock_bot)
    cog._run_warning_symbols_hub = AsyncMock()

    # 模擬 Embed 帶有即時聯動警示
    embed = discord.Embed(title="Radar")
    embed.add_field(
        name="💡 即時聯動警示 (Real-time Insights)",
        value="```ansi\nNVDA\n• 🚀 價格逼近波動下緣\n\nTSLA\n• 🚀 價格逼近波動下緣\n```",
        inline=False,
    )
    mock_interaction.message = MagicMock()
    mock_interaction.message.embeds = [embed]

    embeds = [embed]
    view = BatchScanPaginatedView(embeds, cog, mock_bot, total_items=1)
    warning_btn = [c for c in view.children if isinstance(c, BatchScanWarningButton)][0]

    await warning_btn.callback(mock_interaction)

    # 驗證兩個標的皆交給 hub（單一 followup 訊息逐檔換頁）
    cog._run_warning_symbols_hub.assert_awaited_once()
    assert cog._run_warning_symbols_hub.call_args.args[1] == ["NVDA", "TSLA"]


@pytest.mark.asyncio
async def test_fetch_sym_radar_data_fast_stitches_month_max_pains_and_ma20(
    mock_bot: Any,
) -> None:
    """測試 _fetch_sym_radar_data_fast_raw 正確從快取中縫合 month_max_pains 與 ma20。"""
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 150.0, "volume": 1000000},
        ),
        patch(
            # 雷達 fast path 的 kv_cache 讀取已改為一次批次查詢；
            # 回傳格式為 {key: (value, updated_at)}。
            "database.cache.get_kv_cache_many_with_updated_at",
            return_value={
                "radar_terminal_NVDA": (
                    {
                        "ma20": 145.0,
                        "month_max_pains": [
                            {"expiry": "2026-08-28", "max_pain": 148.0}
                        ],
                    },
                    None,
                )
            },
        ),
        patch("database.market_cache.get_market_cache", return_value={}),
        patch(
            "database.squeeze_cache.get_squeeze_cache",
            return_value={
                "momentum": 1.5,
                "direction": "🟢",
                "is_squeezing": False,
            },
        ),
    ):
        data = await cog._fetch_sym_radar_data_fast_raw("NVDA")
        assert data["symbol"] == "NVDA"
        assert data["ma20"] == 145.0
        assert len(data["month_max_pains"]) == 1
        assert data["month_max_pains"][0]["max_pain"] == 148.0


@pytest.mark.asyncio
async def test_fetch_sym_radar_data_fast_retains_stored_skew_when_percentile_none(
    mock_bot: Any,
) -> None:
    """測試 Fast Track 在歷史 Skew 存在但分位數為 None（樣本不足）時，不丟棄真實偏斜值。"""
    cog = UnifiedTerminalCog(mock_bot)

    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 150.0, "volume": 1000000},
        ),
        patch(
            "database.cache.get_kv_cache_many_with_updated_at",
            return_value={
                "radar_terminal_NVDA": (
                    {
                        "skew": None,
                        "skew_percentile": None,
                    },
                    None,
                )
            },
        ),
        patch("database.market_cache.get_market_cache", return_value={}),
        patch("database.squeeze_cache.get_squeeze_cache", return_value={}),
        patch(
            "market_analysis.sentiment.history_storage.get_last_stored_sentiment",
            return_value=-0.35,
        ),
        patch(
            "market_analysis.sentiment.history_storage.get_indicator_percentile_detail",
            return_value=PercentileResult(None, 0, "NONE"),
        ),
    ):
        data = await cog._fetch_sym_radar_data_fast_raw("NVDA")
        assert data["symbol"] == "NVDA"
        assert data["skew"] == -0.35
        assert data["skew_percentile"] is None
        assert data["skew_percentile_source"] is None


@pytest.mark.asyncio
@pytest.mark.slow
async def test_fetch_sym_radar_data_slow_handles_none_momentum_value(
    mock_bot: Any,
) -> None:
    """測試 SWR worker 在 psq_res 含有 None momentum_value 時不會觸發 None > 0 異常。"""
    cog = UnifiedTerminalCog(mock_bot)
    import pandas as pd

    fake_df = pd.DataFrame(
        {"Close": [100.0] * 30, "High": [105.0] * 30, "Low": [95.0] * 30}
    )

    saved_cache: dict[str, Any] = {}

    async def fake_save_kv(k: str, v: Any) -> None:
        saved_cache[k] = v

    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch("services.market_data_service.get_history_df", return_value=fake_df),
        patch(
            "database.squeeze_cache.get_squeeze_cache",
            return_value={"momentum": None, "direction": "⚪", "is_squeezing": False},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            return_value={},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps",
            return_value=([], []),
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
            return_value={},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            return_value={"skew": None, "skew_percentile": 90.0},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            return_value=None,
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_expected_move",
            return_value={},
        ),
        patch(
            "market_analysis.volume_profile.calculate_volume_profile",
            return_value={},
        ),
        patch("database.cache.save_kv_cache", side_effect=fake_save_kv),
        patch("database.cache.get_kv_cache_with_age", return_value=(None, 0.0)),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_unified_max_pain",
            return_value={"max_pain": 100.0},
        ),
    ):
        result = await cog._fetch_sym_radar_data_slow_raw("NVDA")
        assert result["symbol"] == "NVDA"
        assert result["psq_result"]["momentum_value"] is None
        radar_saved = saved_cache.get("radar_terminal_NVDA", {})
        # is_divergence requires momentum > 0, so with None it must be False without error
        assert radar_saved.get("is_divergence") is False
        assert radar_saved.get("squeeze_momentum") == 0.0


@pytest.mark.asyncio
@pytest.mark.slow
async def test_fetch_sym_radar_data_slow_extracts_momentum_fallback_and_handles_divergence(
    mock_bot: Any,
) -> None:
    """測試 SWR worker 支援 fallback 至 momentum 欄位，且在 skew_percentile > 85.0 搭配正動能時正常觸發 is_divergence。"""
    cog = UnifiedTerminalCog(mock_bot)
    import pandas as pd

    fake_df = pd.DataFrame(
        {"Close": [100.0] * 30, "High": [105.0] * 30, "Low": [95.0] * 30}
    )

    saved_cache: dict[str, Any] = {}

    async def fake_save_kv(k: str, v: Any) -> None:
        saved_cache[k] = v

    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch("services.market_data_service.get_history_df", return_value=fake_df),
        patch(
            "database.squeeze_cache.get_squeeze_cache",
            return_value={"momentum": 2.5, "direction": "🟢", "is_squeezing": True},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            return_value={},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps",
            return_value=([], []),
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
            return_value={},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
            return_value={"skew": 0.5, "skew_percentile": 90.0},
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics",
            return_value=None,
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_expected_move",
            return_value={},
        ),
        patch(
            "market_analysis.volume_profile.calculate_volume_profile",
            return_value={},
        ),
        patch("database.cache.save_kv_cache", side_effect=fake_save_kv),
        patch("database.cache.get_kv_cache_with_age", return_value=(None, 0.0)),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_unified_max_pain",
            return_value={"max_pain": 100.0},
        ),
    ):
        result = await cog._fetch_sym_radar_data_slow_raw("NVDA")
        assert result["symbol"] == "NVDA"
        radar_saved = saved_cache.get("radar_terminal_NVDA", {})
        # 90.0 > 85.0 且 momentum=2.5 > 0 -> is_divergence 應為 True
        assert radar_saved.get("is_divergence") is True
        assert radar_saved.get("squeeze_momentum") == 2.5


@pytest.mark.asyncio
async def test_exclude_martial_law_putwall_breach_and_neg_gex(
    mock_bot: Any,
    mock_interaction: Any,
) -> None:
    """測試 exclude_martial_law 能正確過濾跌破 PutWall 與落入負 Gamma 的標的。"""
    cog = UnifiedTerminalCog(mock_bot)

    state = {
        "scope": "ALL",
        "quant_filters": ["exclude_martial_law"],
        "params": {
            "max_pain_threshold": 10.0,
            "abs_support_tolerance": 1.0,
            "silent_period_days": 5,
        },
        "selected_tag": None,
    }

    with (
        patch("cogs.unified_terminal.cog.asyncio.to_thread") as mock_thread,
        patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
    ):

        def mock_to_thread_side_effect(func: Any, *args: Any, **kwargs: Any) -> Any:
            name = getattr(func, "__name__", "")
            if "get_user_portfolio" in name:
                return [(123, "NVDA"), (123, "TSLA"), (123, "AAPL")]
            if "get_user_active_orders" in name:
                return [{"symbol": "NVDA"}, {"symbol": "TSLA"}, {"symbol": "AAPL"}]
            return func(*args, **kwargs)

        mock_thread.side_effect = mock_to_thread_side_effect

        async def fake_fetch(sym: str) -> dict[str, Any]:
            # distance_pct 與正式環境一致，採百分比數值（2.0 代表 2%）。
            if sym == "NVDA":
                # 跌破 PutWall: spot 100 < put_wall 105
                return {
                    "symbol": "NVDA",
                    "quote": {"c": 100.0},
                    "max_pain": {"distance_pct": 2.0},
                    "gex_profile_data": {
                        "put_wall": 105.0,
                        "net_gex": 100000.0,
                    },
                }
            elif sym == "TSLA":
                # 負 Gamma: net_gex < 0
                return {
                    "symbol": "TSLA",
                    "quote": {"c": 200.0},
                    "max_pain": {"distance_pct": 2.0},
                    "gex_profile_data": {
                        "put_wall": 190.0,
                        "net_gex": -500000.0,
                    },
                }
            elif sym == "AAPL":
                # 正常標的: spot 220 > put_wall 200, net_gex > 0, dist 2% < 10%
                return {
                    "symbol": "AAPL",
                    "quote": {"c": 220.0},
                    "max_pain": {"distance_pct": 2.0},
                    "gex_profile_data": {
                        "put_wall": 200.0,
                        "net_gex": 500000.0,
                    },
                }
            return {}

        cog._fetch_sym_radar_data_fast = fake_fetch  # type: ignore

        with patch(
            "cogs.unified_terminal.batch_scan.build_radar_scan_embed"
        ) as mock_builder:
            mock_builder.return_value = [discord.Embed(title="Radar Page")]

            await cog.execute_unified_scan(mock_interaction, state, 12345)

            # 斷言只有 AAPL 通過過濾
            mock_builder.assert_called_once()
            passed_results = mock_builder.call_args.args[0]
            passed_symbols = [r["symbol"] for r in passed_results]
            assert passed_symbols == ["AAPL"]
