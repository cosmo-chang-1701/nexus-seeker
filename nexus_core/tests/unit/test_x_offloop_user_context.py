"""`/x` 與 `/dash` 熱路徑的 SQLite 讀取須離開 event loop。"""

import threading
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pandas as pd
import pytest

from cogs.unified_terminal.portfolio_view import PortfolioHubView
from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin
from cogs.unified_terminal.symbol_view import SymbolHubView
from market_analysis.dynamic_rollover.models import TradingStrategyMode
from tests.unit.network_guard import NetworkGuard

_DEEP_DIVE_MOD = "cogs.unified_terminal.symbol_deep_dive"


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    """攔截所有對外連線；即使呼叫端吞掉例外，teardown 仍會讓測試失敗。"""
    guard = NetworkGuard()
    guard.install(monkeypatch)
    yield guard
    guard.assert_clean()


class _DeepDiveHarness(SymbolDeepDiveMixin):
    def __init__(self) -> None:
        self.bot = MagicMock()
        self.bot.polymarket_service = None


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot.polymarket_service = MagicMock()
    bot.polymarket_service.get_market_snapshot = AsyncMock(return_value=[])
    return bot


def _user_ctx(trading_strategy: str = "RIGHT_SIDE") -> Any:
    return SimpleNamespace(
        capital=100000.0,
        risk_limit=15.0,
        cash_reserve=5000.0,
        load_failed=False,
        trading_strategy=trading_strategy,
    )


def _record_thread(threads: list[int], return_value: Any) -> Callable[..., Any]:
    def _side_effect(*_args: Any, **_kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        return return_value

    return _side_effect


def _sample_symbol_raw_data() -> dict[str, Any]:
    df_spy = pd.DataFrame({"Close": [500.0, 502.0]})
    df_hist = pd.DataFrame(
        {"High": [105.0, 106.0], "Low": [98.0, 99.0], "Close": [100.0, 104.0]}
    )
    return {
        "df_spy": df_spy,
        "macro_raw": {"vix": 16.0},
        "quote": {"c": 104.0, "h": 106.0, "l": 99.0},
        "skew_data": {"skew": 2.0},
        "pcr_data": {"volume_pcr": 0.8},
        "uoa_data": [],
        "sto_physical_cap_strikes": [],
        "max_pain_data": {"max_pain": 100.0},
        "iv_metrics": {"current_iv": 0.35, "iv_rank": 40.0},
        "poly_markets": [],
        "ddp_report": {"is_ddp": False},
        "df_hist_1d": df_hist,
        "gex_profile_data": {"previous_call_wall": 110.0},
        "previous_call_wall": 110.0,
        "market_regime": "NORMAL",
        "volume_profile": {"hvn": 101.0},
        "catalysts": [],
        "atr_1d": 2.5,
    }


@contextmanager
def _patch_deep_dive_deps() -> Iterator[None]:
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "market_math.analyze_symbol",
                new_callable=AsyncMock,
                return_value={"symbol": "NVDA", "price": 104.0},
            )
        )
        stack.enter_context(
            patch(
                "cogs.unified_terminal.utils.find_matching_polymarket_odds",
                new_callable=AsyncMock,
                return_value=[],
            )
        )
        stack.enter_context(
            patch(
                "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
                new_callable=AsyncMock,
                return_value=None,
            )
        )
        stack.enter_context(patch(f"{_DEEP_DIVE_MOD}.analyze_psq", return_value=None))
        stack.enter_context(
            patch(
                f"{_DEEP_DIVE_MOD}.SentimentEngine.get_expected_move",
                new_callable=AsyncMock,
                return_value={},
            )
        )
        stack.enter_context(
            patch(
                f"{_DEEP_DIVE_MOD}.get_shared_macro_state",
                new_callable=AsyncMock,
                return_value="NORMAL",
            )
        )
        stack.enter_context(
            patch(
                f"{_DEEP_DIVE_MOD}._is_mdd_known",
                new_callable=AsyncMock,
                return_value=True,
            )
        )
        stack.enter_context(
            patch(
                f"{_DEEP_DIVE_MOD}._load_pin_noise",
                new_callable=AsyncMock,
                return_value=None,
            )
        )
        stack.enter_context(
            patch(
                f"{_DEEP_DIVE_MOD}.push_engine_state.get_active_sto_caps",
                return_value=(),
            )
        )
        stack.enter_context(
            patch(
                "market_analysis.risk_engine.load_available_collateral",
                new_callable=AsyncMock,
                return_value=(5000.0, None),
            )
        )
        stack.enter_context(
            patch(
                "market_analysis.risk_engine.optimize_position_risk",
                return_value=SimpleNamespace(warnings=[]),
            )
        )
        yield


@pytest.mark.asyncio
async def test_symbol_deep_dive_get_assets_off_event_loop() -> None:
    harness = _DeepDiveHarness()
    loop_thread = threading.get_ident()
    asset_threads: list[int] = []
    holding = SimpleNamespace(symbol="NVDA", metadata={"avg_cost": 95.0})

    with (
        _patch_deep_dive_deps(),
        patch(
            "services.asset_manager.AssetManager.get_assets",
            side_effect=_record_thread(asset_threads, [holding]),
        ) as mock_get_assets,
        patch(
            "database.get_full_user_context",
            return_value=_user_ctx(),
        ),
    ):
        result = await harness._process_symbol_hub_data(
            "NVDA", 123, _sample_symbol_raw_data()
        )

    assert mock_get_assets.call_count == 1
    assert len(asset_threads) == 1
    assert asset_threads[0] != loop_thread
    assert result["symbol"] == "NVDA"


@pytest.mark.asyncio
async def test_symbol_deep_dive_user_context_off_event_loop() -> None:
    harness = _DeepDiveHarness()
    loop_thread = threading.get_ident()
    ctx_threads: list[int] = []

    with (
        _patch_deep_dive_deps(),
        patch(
            "services.asset_manager.AssetManager.get_assets",
            return_value=[],
        ),
        patch(
            "database.get_full_user_context",
            side_effect=_record_thread(ctx_threads, _user_ctx()),
        ) as mock_ctx,
    ):
        result = await harness._process_symbol_hub_data(
            "NVDA", 456, _sample_symbol_raw_data()
        )

    mock_ctx.assert_called_once_with(456)
    assert len(ctx_threads) == 1
    assert ctx_threads[0] != loop_thread
    assert "kelly_sizing" in result


@pytest.mark.asyncio
async def test_symbol_view_entry_rules_user_context_off_event_loop(
    mock_interaction: Any, mock_bot: Any
) -> None:
    view = SymbolHubView(symbol="NVDA", user_id=789, bot=mock_bot)
    view.base_data = {"quote": {"c": 120.0}}
    loop_thread = threading.get_ident()
    ctx_threads: list[int] = []
    advice = SimpleNamespace(
        squeeze=SimpleNamespace(),
        passed=True,
        reason="ok",
        entry_price=120.0,
        stop_loss=115.0,
        regime="NORMAL",
    )

    with (
        patch(
            "database.get_full_user_context",
            side_effect=_record_thread(
                ctx_threads, _user_ctx(TradingStrategyMode.RIGHT_SIDE.value)
            ),
        ) as mock_ctx,
        patch(
            "market_analysis.intraday_pipeline.entry_advisor._evaluate_squeeze_long",
            new_callable=AsyncMock,
            return_value=advice,
        ) as mock_eval,
        patch(
            "cogs.unified_terminal.symbol_view.create_squeeze_entry_embed",
            return_value=discord.Embed(title="進場檢核"),
        ),
        patch(
            "market_analysis.evaluation_recorder.flush_evaluations",
            new_callable=AsyncMock,
        ),
    ):
        await view.btn_entry_rules.callback(mock_interaction)

    mock_ctx.assert_called_once_with(789)
    assert len(ctx_threads) == 1
    assert ctx_threads[0] != loop_thread
    assert mock_eval.call_args.args[0] == TradingStrategyMode.RIGHT_SIDE.value


@pytest.mark.asyncio
async def test_symbol_view_entry_rules_context_exception_falls_back_to_right_side(
    mock_interaction: Any, mock_bot: Any
) -> None:
    view = SymbolHubView(symbol="NVDA", user_id=789, bot=mock_bot)
    view.base_data = {"quote": {"c": 120.0}}
    advice = SimpleNamespace(
        squeeze=SimpleNamespace(),
        passed=False,
        reason="fallback",
        entry_price=None,
        stop_loss=None,
        regime=None,
    )

    with (
        patch(
            "database.get_full_user_context",
            side_effect=RuntimeError("sqlite locked"),
        ),
        patch(
            "market_analysis.intraday_pipeline.entry_advisor._evaluate_squeeze_long",
            new_callable=AsyncMock,
            return_value=advice,
        ) as mock_eval,
        patch(
            "cogs.unified_terminal.symbol_view.create_squeeze_entry_embed",
            return_value=discord.Embed(title="進場檢核"),
        ) as mock_embed,
        patch(
            "market_analysis.evaluation_recorder.flush_evaluations",
            new_callable=AsyncMock,
        ),
    ):
        await view.btn_entry_rules.callback(mock_interaction)

    assert mock_eval.call_args.args[0] == TradingStrategyMode.RIGHT_SIDE.value
    assert (
        mock_embed.call_args.kwargs["trading_strategy"]
        == TradingStrategyMode.RIGHT_SIDE.value
    )
    mock_interaction.followup.send.assert_not_called()


@pytest.mark.asyncio
async def test_portfolio_view_btn_trades_user_context_off_event_loop(
    mock_interaction: Any, mock_bot: Any
) -> None:
    view = PortfolioHubView(user_id=123, bot=mock_bot)
    loop_thread = threading.get_ident()
    ctx_threads: list[int] = []

    with (
        patch(
            "services.trading_service.TradingService.get_portfolio_pnl",
            new_callable=AsyncMock,
            return_value={"trades": [], "total_unrealized_pnl": 0.0},
        ),
        patch(
            "database.get_full_user_context",
            side_effect=_record_thread(ctx_threads, _user_ctx()),
        ) as mock_ctx,
        patch(
            "cogs.unified_terminal.portfolio_view.create_trades_embed",
            return_value=discord.Embed(title="實單持倉"),
        ),
    ):
        await view.btn_trades.callback(mock_interaction)

    mock_ctx.assert_called_once_with(123)
    assert len(ctx_threads) == 1
    assert ctx_threads[0] != loop_thread
    _, kwargs = mock_interaction.edit_original_response.call_args
    assert kwargs["embed"].title == "實單持倉"


@pytest.mark.asyncio
async def test_portfolio_view_btn_holdings_get_assets_off_event_loop(
    mock_interaction: Any, mock_bot: Any
) -> None:
    view = PortfolioHubView(user_id=123, bot=mock_bot)
    loop_thread = threading.get_ident()
    asset_threads: list[int] = []

    with (
        patch(
            "services.asset_manager.AssetManager.get_assets",
            side_effect=_record_thread(asset_threads, []),
        ) as mock_get_assets,
        patch(
            "cogs.terminal.holdings.build_holdings_display_rows",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "database.get_full_user_context",
            return_value=_user_ctx(),
        ),
        patch(
            "cogs.unified_terminal.portfolio_view.create_holdings_embed",
            return_value=discord.Embed(title="現貨持倉"),
        ),
    ):
        await view.btn_holdings.callback(mock_interaction)

    assert mock_get_assets.call_count == 1
    assert len(asset_threads) == 1
    assert asset_threads[0] != loop_thread
    _, kwargs = mock_interaction.edit_original_response.call_args
    assert kwargs["embed"].title == "現貨持倉"


@pytest.mark.asyncio
async def test_portfolio_view_btn_holdings_user_context_off_event_loop(
    mock_interaction: Any, mock_bot: Any
) -> None:
    view = PortfolioHubView(user_id=123, bot=mock_bot)
    loop_thread = threading.get_ident()
    ctx_threads: list[int] = []

    with (
        patch(
            "services.asset_manager.AssetManager.get_assets",
            return_value=[],
        ),
        patch(
            "cogs.terminal.holdings.build_holdings_display_rows",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "database.get_full_user_context",
            side_effect=_record_thread(ctx_threads, _user_ctx()),
        ) as mock_ctx,
        patch(
            "cogs.unified_terminal.portfolio_view.create_holdings_embed",
            return_value=discord.Embed(title="現貨持倉"),
        ),
    ):
        await view.btn_holdings.callback(mock_interaction)

    mock_ctx.assert_called_once_with(123)
    assert len(ctx_threads) == 1
    assert ctx_threads[0] != loop_thread
    _, kwargs = mock_interaction.edit_original_response.call_args
    assert kwargs["embed"].title == "現貨持倉"
