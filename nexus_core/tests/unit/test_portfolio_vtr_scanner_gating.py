"""單元測試：PortfolioMonitorCog、風控服務與 GhostTrader 的盤中掃描門控。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import database
from cogs.trading.portfolio_monitor import PortfolioMonitorCog
from database.intraday_scanners import set_user_intraday_scanner_setting
from market_analysis.ghost_trader import GhostTrader
from services import downside_risk_service as dsvc
from services import mdd_guard_service as mdd_svc
from services.trading_service import TradingService


@pytest.fixture(autouse=True)
def _clear_downside_series_cache() -> Iterator[None]:
    """下行風險序列快取是模組層級狀態；每個測試前後清空。"""
    dsvc.clear_series_cache()
    yield
    dsvc.clear_series_cache()


def _closes(values: list[float], start: str = "2025-01-02") -> pd.Series:
    idx = pd.bdate_range(start=start, periods=len(values))
    return pd.Series(values, index=idx, dtype=float)


def _setup_user(
    uid: int, *, scanner_key: str = "portfolio_risk_monitor", enabled: bool = True
) -> None:
    database.upsert_user_config(uid, capital=100_000.0)
    set_user_intraday_scanner_setting(uid, scanner_key, enabled)


def _make_cog() -> tuple[PortfolioMonitorCog, MagicMock]:
    bot = MagicMock()
    bot._is_leader_instance = True
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)
    return cog, bot


# ---------------------------------------------------------------------------
# 1. PortfolioMonitorCog.monitor_real_portfolio_task 全員關閉早期略過
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("is_rth", [True, False])
async def test_monitor_real_portfolio_task_early_skips_when_all_disabled(
    db_conn: Any, is_rth: bool
) -> None:
    """RTH 與 23/5 延長時段在全體使用者關閉 `portfolio_risk_monitor` 時應早期略過。"""
    _setup_user(8101, enabled=False)
    _setup_user(8102, enabled=False)
    cog, _ = _make_cog()
    cog.trading_service.audit_real_portfolio_risk = AsyncMock()  # type: ignore[method-assign]

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=is_rth,
        ),
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_equity_23x5_open",
            return_value=not is_rth,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(
            cog, "_run_extended_hours_downside_monitor", new=AsyncMock()
        ) as mock_ext,
        patch("services.market_data_service.get_quote", new=AsyncMock()) as mock_quote,
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new=AsyncMock(),
        ) as mock_gex,
        patch("database.holdings.get_all_holdings") as mock_holdings,
    ):
        await cog.monitor_real_portfolio_task.coro(cog)

    cog.trading_service.audit_real_portfolio_risk.assert_not_awaited()
    mock_ext.assert_not_awaited()
    mock_quote.assert_not_awaited()
    mock_gex.assert_not_awaited()
    mock_holdings.assert_not_called()


# ---------------------------------------------------------------------------
# 2. 混合使用者：RTH 雷達／GEX／期權報價／VIX／risk_events 僅處理開啟者
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monitor_real_portfolio_task_mixed_users_filters_radar_gex_and_options(
    db_conn: Any,
) -> None:
    """混合使用者時，已關閉者的標的與合約不得進入雷達、GEX、期權報價與轉倉評估。"""
    enabled_uid, disabled_uid = 8201, 8202
    _setup_user(enabled_uid, enabled=True)
    _setup_user(disabled_uid, enabled=False)

    cog, bot = _make_cog()
    terminal_cog = MagicMock()
    terminal_cog._fetch_sym_radar_data_slow = AsyncMock(
        return_value={"quote": {"c": 150.0}}
    )
    bot.get_cog = MagicMock(return_value=terminal_cog)

    cog.trading_service.audit_real_portfolio_risk = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "uid": disabled_uid,
                "type": "GAMMA_FRAGILITY",
                "net_gamma": -25.0,
                "threshold": -20.0,
            },
            {
                "uid": enabled_uid,
                "type": "GAMMA_FRAGILITY",
                "net_gamma": -30.0,
                "threshold": -20.0,
            },
        ]
    )

    engine = cog.rollover_engine
    for name in (
        "check_satellite_rebalancing",
        "evaluate_covered_call_overlay",
        "evaluate_margin_defense",
        "evaluate_regime_hedge",
        "evaluate_macro_top_escape_defense",
        "evaluate_short_option_profit_lock",
    ):
        setattr(engine, name, AsyncMock(return_value=[]))

    holdings = [
        {"id": 1, "user_id": enabled_uid, "symbol": "AAPL", "quantity": 10.0},
        {"id": 2, "user_id": disabled_uid, "symbol": "TSLA", "quantity": 10.0},
    ]
    option_trades = [
        {
            "id": 11,
            "user_id": enabled_uid,
            "symbol": "NVDA",
            "opt_type": "call",
            "strike": 120.0,
            "expiry": "2026-12-18",
            "quantity": 1.0,
            "entry_price": 5.0,
        },
        {
            "id": 12,
            "user_id": disabled_uid,
            "symbol": "AMD",
            "opt_type": "put",
            "strike": 100.0,
            "expiry": "2026-12-18",
            "quantity": -1.0,
            "entry_price": 4.0,
        },
    ]

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "cogs.trading.portfolio_monitor.config.ENABLE_OPTIONS_ROLLOVER_INGESTION",
            True,
        ),
        patch("database.holdings.get_all_holdings", return_value=holdings),
        patch("database.portfolio.get_all_trade_positions", return_value=option_trades),
        patch(
            "database.get_user_ids_by_trading_strategy",
            return_value=[enabled_uid, disabled_uid],
        ),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new=AsyncMock(return_value=20.0),
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value={}),
        ) as mock_gex,
        patch(
            "market_analysis.portfolio.get_option_chain_mid_iv",
            new=AsyncMock(return_value=(6.0, 0.3, 5.9, 6.1)),
        ) as mock_opt_mid,
        patch("services.mdd_guard_service.run_mdd_intraday_checks", new=AsyncMock()),
        patch(
            "services.downside_risk_service.run_intraday_downside_checks",
            new=AsyncMock(),
        ),
        patch(
            "cogs.trading.portfolio_monitor.is_channel_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "cogs.trading.portfolio_monitor.notify", new=AsyncMock(return_value=True)
        ) as mock_notify,
        patch("cogs.trading.portfolio_monitor.flush_dispatch_records", new=AsyncMock()),
    ):
        engine._find_best_short_target = AsyncMock(return_value=None)  # type: ignore[method-assign]
        await cog.monitor_real_portfolio_task.coro(cog)

    radar_syms = {
        c.args[0] for c in terminal_cog._fetch_sym_radar_data_slow.await_args_list
    }
    assert radar_syms == {"AAPL", "NVDA"}

    gex_syms = {c.args[0] for c in mock_gex.await_args_list}
    assert gex_syms == {"AAPL", "NVDA"}

    opt_syms = {c.args[0] for c in mock_opt_mid.await_args_list}
    assert opt_syms == {"NVDA"}

    # risk_events 僅推播開啟使用者
    notified_uids = {c.args[1] for c in mock_notify.await_args_list}
    assert notified_uids == {enabled_uid}

    # 轉倉評估與做空目標搜尋僅針對開啟使用者
    rebalance_uids = {
        c.args[0]
        for c in engine.check_satellite_rebalancing.await_args_list  # type: ignore[attr-defined]
    }
    assert rebalance_uids == {enabled_uid}
    short_uids = {c.args[0] for c in engine._find_best_short_target.await_args_list}
    assert short_uids == {enabled_uid}


@pytest.mark.asyncio
async def test_short_strategy_users_filtered_before_vix_fetch(db_conn: Any) -> None:
    """所有做空／動態使用者皆關閉掃描且無持倉時，不應抓取 VIX。"""
    _setup_user(8203, enabled=False)
    cog, _ = _make_cog()
    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore[method-assign]

    with (
        patch(
            "cogs.trading.portfolio_monitor.market_time.is_market_open",
            return_value=True,
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "cogs.trading.portfolio_monitor.should_skip_scanner_cycle",
            new=AsyncMock(return_value=False),
        ),
        patch("database.holdings.get_all_holdings", return_value=[]),
        patch(
            "cogs.trading.portfolio_monitor.config.ENABLE_OPTIONS_ROLLOVER_INGESTION",
            False,
        ),
        patch("database.get_user_ids_by_trading_strategy", return_value=[8203]),
        patch(
            "services.market_data_service.get_vix_spot_strict",
            new=AsyncMock(return_value=20.0),
        ) as mock_vix,
        patch("services.mdd_guard_service.run_mdd_intraday_checks", new=AsyncMock()),
        patch(
            "services.downside_risk_service.run_intraday_downside_checks",
            new=AsyncMock(),
        ),
        patch("cogs.trading.portfolio_monitor.flush_dispatch_records", new=AsyncMock()),
    ):
        await cog.monitor_real_portfolio_task.coro(cog)

    mock_vix.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3. 23/5 延長時段混合使用者與全關閉
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extended_hours_downside_monitor_filters_disabled_users(
    db_conn: Any,
) -> None:
    """23/5 延長時段應只抓取已開啟使用者快取序列的標的報價。"""
    enabled_uid, disabled_uid = 8301, 8302
    _setup_user(enabled_uid, enabled=True)
    _setup_user(disabled_uid, enabled=False)

    dsvc.clear_series_cache()
    s1 = dsvc.compute_return_series(
        enabled_uid,
        dsvc.PortfolioExposure({"AAPL": 10.0}, {}, 0.0, 0.0),
        {"AAPL": _closes([100.0, 102.0])},
    )
    s2 = dsvc.compute_return_series(
        disabled_uid,
        dsvc.PortfolioExposure({"TSLA": 10.0}, {}, 0.0, 0.0),
        {"TSLA": _closes([200.0, 204.0])},
    )
    assert s1 is not None and s2 is not None
    dsvc._series_cache[enabled_uid] = s1
    dsvc._series_cache[disabled_uid] = s2

    cog, _ = _make_cog()
    with (
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": 105.0}),
        ) as mock_quote,
        patch(
            "services.downside_risk_service.run_intraday_downside_checks",
            new=AsyncMock(),
        ) as mock_downside,
        patch("cogs.trading.portfolio_monitor.flush_dispatch_records", new=AsyncMock()),
    ):
        await cog._run_extended_hours_downside_monitor()

    assert [c.args[0] for c in mock_quote.await_args_list] == ["AAPL"]
    mock_downside.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. TradingService.audit_real_portfolio_risk / mdd_guard / downside_risk
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_real_portfolio_risk_skips_when_all_disabled(
    db_conn: Any,
) -> None:
    """所有持倉使用者皆關閉 `portfolio_risk_monitor` 時，不抓 SPY 報價與歷史。"""
    _setup_user(8401, enabled=False)
    service = TradingService(MagicMock())
    rows = [
        (8401, 1, "AAPL", "stock", 0.0, "PERPETUAL", 100.0, 10, 100.0, 0.0, 0.0, 0.0)
    ]

    with (
        patch("database.get_all_portfolio", return_value=rows),
        patch("services.market_data_service.get_quote", new=AsyncMock()) as mock_quote,
        patch(
            "services.market_data_service.get_history_df", new=AsyncMock()
        ) as mock_hist,
    ):
        res = await service.audit_real_portfolio_risk()

    assert res == []
    mock_quote.assert_not_awaited()
    mock_hist.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_real_portfolio_risk_mixed_users(db_conn: Any) -> None:
    """混合使用者時，僅審計開啟者的真實持倉風險。"""
    enabled_uid, disabled_uid = 8402, 8403
    _setup_user(enabled_uid, enabled=True)
    _setup_user(disabled_uid, enabled=False)
    service = TradingService(MagicMock())
    rows = [
        (
            enabled_uid,
            1,
            "AAPL",
            "stock",
            0.0,
            "PERPETUAL",
            100.0,
            10,
            100.0,
            0.0,
            0.0,
            0.0,
        ),
        (
            disabled_uid,
            2,
            "TSLA",
            "stock",
            0.0,
            "PERPETUAL",
            200.0,
            10,
            200.0,
            0.0,
            0.0,
            0.0,
        ),
    ]

    ctx_enabled = SimpleNamespace(total_gamma=-25.0)
    ctx_disabled = SimpleNamespace(total_gamma=-40.0)

    def _ctx(uid: int) -> SimpleNamespace:
        return ctx_enabled if uid == enabled_uid else ctx_disabled

    with (
        patch("database.get_all_portfolio", return_value=rows),
        patch("database.get_full_user_context", side_effect=_ctx),
        patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": 500.0}),
        ),
        patch(
            "services.market_data_service.get_history_df",
            new=AsyncMock(return_value=pd.DataFrame()),
        ),
    ):
        res = await service.audit_real_portfolio_risk()

    assert [e["uid"] for e in res] == [enabled_uid]


@pytest.mark.asyncio
async def test_mdd_intraday_checks_filters_disabled_users(db_conn: Any) -> None:
    """run_mdd_intraday_checks 僅對開啟者計算盤中讀值並更新狀態。"""
    enabled_uid, disabled_uid = 8501, 8502
    _setup_user(enabled_uid, enabled=True)
    _setup_user(disabled_uid, enabled=False)

    bot = MagicMock()
    bot._is_leader_instance = True
    processed_uids: list[int] = []

    def _fake_reading(uid: int, quotes: Any, today: Any) -> None:
        processed_uids.append(uid)
        return None

    with (
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("market_time.is_market_open", return_value=True),
        patch(
            "services.downside_risk_service.get_users_with_positions",
            return_value=[enabled_uid, disabled_uid],
        ),
        patch.object(mdd_svc, "_intraday_reading_sync", side_effect=_fake_reading),
        patch.object(
            mdd_svc,
            "_load_previous_state",
            new=AsyncMock(return_value=mdd_svc.INITIAL_MDD_STATE),
        ) as mock_prev,
        patch.object(mdd_svc, "save_mdd_state", new=AsyncMock()) as mock_save,
    ):
        await mdd_svc.run_mdd_intraday_checks(
            bot, {"AAA": (90.0, 100.0)}, datetime(2026, 12, 2, 10, 0)
        )

    assert processed_uids == [enabled_uid]
    assert [c.args[0] for c in mock_prev.await_args_list] == [enabled_uid]
    mock_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_downside_intraday_checks_filters_disabled_users(db_conn: Any) -> None:
    """run_intraday_downside_checks 僅對開啟者評估快照與推播。"""
    enabled_uid, disabled_uid = 8601, 8602
    _setup_user(enabled_uid, enabled=True)
    _setup_user(disabled_uid, enabled=False)

    dsvc.clear_series_cache()
    closes = _closes([100.0] * 65)
    for uid in (enabled_uid, disabled_uid):
        series = dsvc.compute_return_series(
            uid,
            dsvc.PortfolioExposure({"AAPL": 10.0}, {}, 0.0, 0.0),
            {"AAPL": closes},
        )
        assert series is not None
        dsvc._series_cache[uid] = series

    bot = MagicMock()
    bot._is_leader_instance = True

    with (
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch(
            "services.downside_risk_service.market_time.get_23x5_session_date",
            return_value=date(2026, 12, 7),
        ),
        patch.object(dsvc, "_evaluate_and_notify", new=AsyncMock()) as mock_eval,
    ):
        await dsvc.run_intraday_downside_checks(bot, {"AAPL": 80.0})

    assert [c.args[1] for c in mock_eval.await_args_list] == [enabled_uid]


# ---------------------------------------------------------------------------
# 5. monitor_vtr_task 與 GhostTrader 門控（vtr_monitor + enable_vtr + load_failed）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monitor_vtr_task_early_skips_when_all_disabled(db_conn: Any) -> None:
    """全體使用者關閉 `vtr_monitor` 時，monitor_vtr_task 應直接略過。"""
    _setup_user(8701, scanner_key="vtr_monitor", enabled=False)
    cog, _ = _make_cog()
    cog.trading_service.manage_vtr_positions = AsyncMock()  # type: ignore[method-assign]

    with patch(
        "cogs.trading.portfolio_monitor.market_time.is_market_open",
        return_value=True,
    ):
        await cog.monitor_vtr_task.coro(cog)

    cog.trading_service.manage_vtr_positions.assert_not_awaited()


def _virtual_trade(
    trade_id: int, user_id: int | None, *, quantity: int = -1, symbol: str = "AAPL"
) -> dict[str, Any]:
    trade: dict[str, Any] = {
        "id": trade_id,
        "symbol": symbol,
        "opt_type": "put",
        "strike": 100.0,
        "expiry": "2026-12-18",
        "entry_price": 2.0,
        "quantity": quantity,
        "tags": json.loads("[]"),
    }
    if user_id is not None:
        trade["user_id"] = user_id
    return trade


@pytest.mark.asyncio
async def test_ghost_trader_manage_and_roll_enforce_gating_and_cache(
    db_conn: Any,
) -> None:
    """GhostTrader 應同時檢查 vtr_monitor 與 enable_vtr（含 load_failed fail-closed），
    同輪快取 user context，且對已關閉使用者零報價／期權查詢；無 user_id 時維持相容。"""
    uid_ok = 8801
    uid_vtr_off = 8802
    uid_scanner_off = 8803
    uid_load_failed = 8804

    database.upsert_user_config(uid_ok, enable_vtr=True)
    set_user_intraday_scanner_setting(uid_ok, "vtr_monitor", True)

    database.upsert_user_config(uid_vtr_off, enable_vtr=False)
    set_user_intraday_scanner_setting(uid_vtr_off, "vtr_monitor", True)

    database.upsert_user_config(uid_scanner_off, enable_vtr=True)
    set_user_intraday_scanner_setting(uid_scanner_off, "vtr_monitor", False)

    database.upsert_user_config(uid_load_failed, enable_vtr=True)
    set_user_intraday_scanner_setting(uid_load_failed, "vtr_monitor", True)

    trades = [
        _virtual_trade(1, uid_ok, symbol="OK1"),
        _virtual_trade(2, uid_ok, symbol="OK2"),
        _virtual_trade(3, uid_vtr_off, symbol="OFF_VTR"),
        _virtual_trade(4, uid_scanner_off, symbol="OFF_SCANNER"),
        _virtual_trade(5, uid_load_failed, symbol="LOAD_FAIL"),
        _virtual_trade(6, None, symbol="SYNTH"),
    ]

    def _fake_ctx(uid: int) -> SimpleNamespace:
        if uid == uid_load_failed:
            return SimpleNamespace(enable_vtr=True, load_failed=True)
        if uid == uid_vtr_off:
            return SimpleNamespace(enable_vtr=False, load_failed=False)
        return SimpleNamespace(enable_vtr=True, load_failed=False)

    trader = GhostTrader()
    trader.today = pd.Timestamp("2026-06-11").date()

    with (
        patch(
            "market_analysis.ghost_trader.get_all_open_virtual_trades",
            return_value=trades,
        ),
        patch(
            "market_analysis.ghost_trader.database.get_full_user_context",
            side_effect=_fake_ctx,
        ) as mock_ctx,
        patch(
            "market_analysis.ghost_trader.market_data_service.get_quote",
            new=AsyncMock(return_value={"c": 100.0}),
        ) as mock_quote,
        patch.object(
            trader,
            "get_option_mid_price",
            new=AsyncMock(return_value=(1.9, 0.25)),
        ) as mock_mid,
        patch.object(trader, "_close_position", new=AsyncMock()),
        patch(
            "market_analysis.ghost_trader.market_data_service.get_dividend_yield_strict",
            new=AsyncMock(return_value=0.0),
        ),
        patch("market_analysis.ghost_trader.delta", return_value=-0.1),
    ):
        await trader.manage_virtual_positions()
        # uid_ok 有 2 筆交易，同輪只應載入 1 次 user context
        assert [c.args[0] for c in mock_ctx.call_args_list].count(uid_ok) == 1
        assert [c.args[0] for c in mock_mid.await_args_list] == ["OK1", "OK2", "SYNTH"]
        mock_quote.assert_not_awaited()

        mock_ctx.reset_mock()
        mock_mid.reset_mock()
        mock_quote.reset_mock()

        await trader.execute_virtual_roll()
        assert [c.args[0] for c in mock_ctx.call_args_list].count(uid_ok) == 1
        assert [c.args[0] for c in mock_quote.await_args_list] == [
            "OK1",
            "OK2",
            "SYNTH",
        ]
        assert [c.args[0] for c in mock_mid.await_args_list] == ["OK1", "OK2", "SYNTH"]
