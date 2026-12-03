"""NRO 掃描 DYNAMIC Regime 分類注入 `adv_dollar_20d`（與雷達／顧問路徑同公式）。"""

from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from market_analysis.dynamic_rollover.models import DynamicRegime
from services.trading_service.market_scan import _classify_symbol_regime_value
from tests.unit.network_guard import NetworkGuard

_SPOT = 150.0
_GEX: dict[str, Any] = {
    "put_wall": 140.0,
    "call_wall": 160.0,
    "net_gex": 1.0,
    "gex_profile": {"140.0": 1_000_000.0},
}
_REGIME = DynamicRegime.REGIME_V_BREAKDOWN_CHASE


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    """攔截所有對外連線；即使呼叫端吞掉例外，teardown 仍會讓測試失敗。"""
    guard = NetworkGuard()
    guard.install(monkeypatch)
    yield guard
    guard.assert_clean()


@pytest.fixture
def gex_mock() -> Iterator[AsyncMock]:
    with patch(
        "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
        new_callable=AsyncMock,
        return_value=dict(_GEX),
    ) as mock:
        yield mock


@pytest.fixture
def history_mock() -> Iterator[AsyncMock]:
    with patch(
        "services.market_data_service.get_history_df",
        new_callable=AsyncMock,
        return_value=pd.DataFrame(),
    ) as mock:
        yield mock


@pytest.fixture
def classify_mock() -> Iterator[AsyncMock]:
    with patch(
        "market_analysis.dynamic_rollover.regime_classifier.classify_dynamic_regime",
        new_callable=AsyncMock,
        return_value=(_REGIME, "測試", None),
    ) as mock:
        yield mock


def _passed_profile(classify_mock: AsyncMock) -> dict[str, Any]:
    classify_mock.assert_awaited_once()
    assert classify_mock.await_args is not None
    profile = classify_mock.await_args.args[2]
    assert isinstance(profile, dict)
    return profile


@pytest.mark.asyncio
async def test_adv_dollar_20d_injected(
    gex_mock: AsyncMock, history_mock: AsyncMock, classify_mock: AsyncMock
) -> None:
    # 前 5 日量能刻意放大：只有最近 20 日應納入均量
    history_mock.return_value = pd.DataFrame(
        {"Close": [100.0] * 25, "Volume": [9_000_000.0] * 5 + [2_000_000.0] * 20}
    )

    assert await _classify_symbol_regime_value("AAPL", _SPOT) == _REGIME.value

    history_mock.assert_awaited_once_with("AAPL", period="1y", interval="1d")
    profile = _passed_profile(classify_mock)
    assert profile["adv_dollar_20d"] == 2_000_000.0 * _SPOT
    assert profile["put_wall"] == _GEX["put_wall"]
    assert profile["gex_profile"] == _GEX["gex_profile"]


@pytest.mark.asyncio
async def test_zero_spot_falls_back_to_daily_close(
    gex_mock: AsyncMock, history_mock: AsyncMock, classify_mock: AsyncMock
) -> None:
    # 最後一根 Close 刻意與先前不同：ADV 須以日線最後收盤價計算
    history_mock.return_value = pd.DataFrame(
        {"Close": [90.0] * 24 + [120.0], "Volume": [2_000_000.0] * 25}
    )

    assert await _classify_symbol_regime_value("AAPL", 0.0) == _REGIME.value

    profile = _passed_profile(classify_mock)
    assert profile["adv_dollar_20d"] == 2_000_000.0 * 120.0
    # 備援價只用於 ADV，傳給分類器的 spot 維持原值
    assert classify_mock.await_args is not None
    assert classify_mock.await_args.args[1] == 0.0


@pytest.mark.asyncio
async def test_empty_history_omits_adv_and_still_classifies(
    gex_mock: AsyncMock, history_mock: AsyncMock, classify_mock: AsyncMock
) -> None:
    assert await _classify_symbol_regime_value("AAPL", _SPOT) == _REGIME.value

    history_mock.assert_awaited_once()
    assert "adv_dollar_20d" not in _passed_profile(classify_mock)


@pytest.mark.asyncio
async def test_history_error_fails_closed(
    gex_mock: AsyncMock, history_mock: AsyncMock, classify_mock: AsyncMock
) -> None:
    history_mock.side_effect = RuntimeError("日線抓取失敗")

    assert await _classify_symbol_regime_value("AAPL", _SPOT) is None

    classify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_gex_skips_history_fetch(
    gex_mock: AsyncMock, history_mock: AsyncMock, classify_mock: AsyncMock
) -> None:
    gex_mock.return_value = {}

    assert await _classify_symbol_regime_value("AAPL", _SPOT) is None

    history_mock.assert_not_awaited()
    classify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_scan_earnings_failure_fails_closed_for_sto_and_degrades_bto(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """財報查詢失敗時，市場掃描須嚴格呼叫 raise_on_error=True：
    賣方 (STO_PUT) fail-closed 拒推；買方 (BTO_CALL) 標記資料降級減倉。
    """
    import logging
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from services.trading_service import TradingService

    spy_df = pd.DataFrame(
        {"Close": [670.0]}, index=pd.date_range("2026-05-20", periods=1)
    )
    hist_df = pd.DataFrame(
        {
            "Open": [150.0] * 30,
            "High": [152.0] * 30,
            "Low": [148.0] * 30,
            "Close": [150.0] * 30,
            "Volume": [1000] * 30,
        },
        index=pd.date_range("2026-05-20", periods=30),
    )

    def _ctx() -> MagicMock:
        ctx = MagicMock()
        ctx.capital = 100000.0
        ctx.total_weighted_delta = 0.0
        ctx.option_alert_mode = 1
        ctx.risk_limit = 15.0
        ctx.last_rehedge_alert_time = 0
        ctx.enable_psq_watchlist = False
        ctx.trading_strategy = "STANDARD"
        ctx.cash_reserve = 50000.0
        ctx.load_failed = False
        return ctx

    async def _run_with_strategy(
        strategy: str,
    ) -> tuple[dict[int, list[dict[str, Any]]], MagicMock, AsyncMock]:
        ts = TradingService(bot=None)
        option_res: dict[str, Any] = {
            "symbol": "AAPL",
            "stock_cost": 150.0,
            "strategy": strategy,
            "weighted_delta": 0.2,
            "iv": 0.25,
            "price": 150.0,
            "rsi": 50.0,
        }
        opt_spy = MagicMock(
            return_value=SimpleNamespace(
                suggested_contracts=1,
                suggested_hedge_spy=0.0,
                warnings=["期權數據降級（財報日查詢失敗）：倉位減半"],
            )
        )
        earn_mock = AsyncMock(side_effect=RuntimeError("Finnhub 429"))
        with (
            patch("database.get_all_watchlist", return_value=[(1, "AAPL", 1)]),
            patch("database.holdings.get_all_holdings", return_value=[]),
            patch(
                "services.market_data_service.get_spy_history_df",
                new_callable=AsyncMock,
                return_value=spy_df,
            ),
            patch(
                "services.market_data_service.get_macro_environment",
                new_callable=AsyncMock,
                return_value={"vix": 18.0, "oil": 75.0, "vix_change": 0.0},
            ),
            patch(
                "services.market_data_service.get_history_df",
                new_callable=AsyncMock,
                return_value=hist_df,
            ),
            patch(
                "market_math.analyze_symbol",
                new_callable=AsyncMock,
                return_value=option_res,
            ),
            patch(
                "market_analysis.sentiment_engine.SentimentEngine.calculate_skew",
                new_callable=AsyncMock,
                return_value={"skew": 1.0},
            ),
            patch(
                "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr",
                new_callable=AsyncMock,
                return_value={"pcr": 0.85},
            ),
            patch(
                "services.calendar_service.calendar_service.get_symbol_earnings",
                earn_mock,
            ),
            patch(
                "services.news_service.fetch_recent_news",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("database.upsert_user_config"),
            patch("database.get_full_user_context", return_value=_ctx()),
            patch(
                "market_analysis.portfolio.refresh_portfolio_greeks",
                new_callable=AsyncMock,
            ),
            patch(
                "market_analysis.risk_engine.load_available_collateral",
                new_callable=AsyncMock,
                return_value=(1_000_000.0, None),
            ),
            patch(
                "services.trading_service.market_scan.optimize_position_risk",
                opt_spy,
            ),
            patch.object(ts, "_validate_trade_pipeline", return_value=(True, "")),
            patch(
                "market_analysis.hedging.evaluate_rehedge_necessity", return_value=None
            ),
        ):
            res = await ts.run_market_scan(is_auto=True)
        return res, opt_spy, earn_mock

    with caplog.at_level(
        logging.WARNING, logger="services.trading_service.market_scan"
    ):
        sto_res, sto_opt, sto_earn = await _run_with_strategy("STO_PUT")
    assert sto_res == {}
    sto_opt.assert_not_called()
    sto_earn.assert_awaited_once_with("AAPL", raise_on_error=True)
    assert "財報日查詢失敗" in caplog.text

    caplog.clear()
    with caplog.at_level(
        logging.WARNING, logger="services.trading_service.market_scan"
    ):
        bto_res, bto_opt, bto_earn = await _run_with_strategy("BTO_CALL")
    assert len(bto_res.get(1, [])) == 1
    bto_earn.assert_awaited_once_with("AAPL", raise_on_error=True)
    assert bto_opt.call_args is not None
    assert bto_opt.call_args.kwargs["data_degraded_reasons"] == ["財報日查詢失敗"]
