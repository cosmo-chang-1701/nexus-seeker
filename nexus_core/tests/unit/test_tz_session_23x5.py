"""單元測試：23/5 夜盤呈現與 ET 時區／交易日歸屬修正。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.atr_utils import compute_atr_14_from_daily_df
from market_analysis.fundamental_pipeline.insider_signal import evaluate_insider_signal
from market_analysis.fundamental_pipeline.models import InsiderTxRecord
from market_time import ny_tz
from services.regime_outcome_labeler import build_outcome_row


def _fields_text(embed: Any) -> str:
    return "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


def _overnight_embed_data(
    *, quote_ts: float, em_ref_price: float = 100.0
) -> dict[str, Any]:
    return {
        "symbol": "NVDA",
        "price": 100.0,
        "quote": {
            "c": 102.5,
            "d": 2.5,
            "dp": 2.5,
            "pc": 100.0,
            "h": 103.0,
            "l": 99.5,
            "t": quote_ts,
        },
        "iv_data": {
            "current_iv": 0.45,
            "iv_source": "STORED_IV",
            "expected_move_weekly": 5.0,
        },
        "expected_move_context": {
            "reference_price": em_ref_price,
            "reference_label": "現價",
        },
    }


def test_overnight_fresh_quote_shows_overnight_labels() -> None:
    """週日 20:30 ET 若報價時間屬於同一 23/5 交易日，報價與 EM 基準應標示「夜盤現價」。"""
    now = datetime(2026, 10, 11, 20, 30, tzinfo=ny_tz)
    fresh_ts = datetime(2026, 10, 11, 20, 15, tzinfo=ny_tz).timestamp()

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return now  # type: ignore[return-value]

    with (
        patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT),
        patch("market_time.is_market_open", return_value=False),
    ):
        embed = create_tactical_symbol_embed(_overnight_embed_data(quote_ts=fresh_ts))

    text = _fields_text(embed)
    assert "[夜盤" in (embed.title or "")
    assert "夜盤現價: $102.50" in text
    assert "基準 夜盤現價 $100.00" in text


def test_overnight_stale_quote_falls_back_to_prev_close_label() -> None:
    """夜盤時段若報價仍停在週五收盤（上一 23/5 交易日），報價應標示「前日收盤價」。"""
    now = datetime(2026, 10, 11, 20, 30, tzinfo=ny_tz)
    stale_ts = datetime(2026, 10, 9, 16, 0, tzinfo=ny_tz).timestamp()

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return now  # type: ignore[return-value]

    with (
        patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT),
        patch("market_time.is_market_open", return_value=False),
    ):
        embed = create_tactical_symbol_embed(_overnight_embed_data(quote_ts=stale_ts))

    text = _fields_text(embed)
    assert "前日收盤價: $102.50" in text
    assert "夜盤現價: $102.50" not in text


def test_regime_outcome_labeler_converts_utc_cutoff_to_et_before_slicing_naive_daily() -> (
    None
):
    """2026-10-08T01:30:00Z（= 2026-10-07 21:30 ET）截點不可把 2026-10-08 日線捲入 ATR 計算。"""
    daily_dates = pd.bdate_range("2026-09-15", "2026-10-08")
    n_days = len(daily_dates)
    highs = [102.0] * (n_days - 1) + [200.0]
    lows = [98.0] * (n_days - 1) + [50.0]
    closes = [100.0] * n_days
    daily = pd.DataFrame(
        {"Open": closes, "High": highs, "Low": lows, "Close": closes},
        index=pd.DatetimeIndex(daily_dates),  # tz-naive US/Eastern
    )
    expected_atr = compute_atr_14_from_daily_df(
        daily[daily.index <= pd.Timestamp("2026-10-07")]
    )
    full_atr = compute_atr_14_from_daily_df(daily)
    assert full_atr > expected_atr * 2.0

    # 足以覆蓋 5 個交易日後的前向走勢 bar（UTC-aware）
    bar_idx = pd.date_range("2026-10-08 13:30", periods=10 * 7, freq="1h", tz="UTC")
    bars = pd.DataFrame(
        {
            "Open": [100.0] * len(bar_idx),
            "High": [101.0] * len(bar_idx),
            "Low": [99.0] * len(bar_idx),
            "Close": [100.0] * len(bar_idx),
        },
        index=bar_idx,
    )

    row = {
        "id": 42,
        "evaluated_at": "2026-10-08T01:30:00+00:00",  # 2026-10-07 21:30 ET
        "spot": 100.0,
        "atr_1d": 0.0,
    }
    outcome = build_outcome_row(row, bars, daily)
    assert outcome["label_status"] == "LABELED"
    assert outcome["atr_1d_ref"] == pytest.approx(expected_atr)


def test_insider_signal_default_as_of_uses_et_date_during_evening() -> None:
    """20:00–23:59 ET 時 UTC 已跨至隔日；as_of_date=None 應採美東日期（2026-10-07）。"""
    # 2026-10-07 21:30 ET == 2026-10-08 01:30 UTC
    now_et = datetime(2026, 10, 7, 21, 30, tzinfo=ny_tz)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            res = (
                now_et.astimezone(tz)
                if tz is not None
                else now_et.astimezone(timezone.utc).replace(tzinfo=None)
            )
            return res  # type: ignore[return-value]

    assert _FakeDT.now(timezone.utc).date().isoformat() == "2026-10-08"
    assert _FakeDT.now(ny_tz).date().isoformat() == "2026-10-07"

    txs = [
        InsiderTxRecord(
            accession="ACC-ET-1",
            line_no=1,
            symbol="NVDA",
            owner_name="Buyer ET",
            is_c_suite=True,
            tx_date="2026-10-07",
            tx_code="P",
            shares=1000.0,
            price=150.0,
            acquired_disposed="A",
        ),
        InsiderTxRecord(
            accession="ACC-UTC-NEXT",
            line_no=1,
            symbol="NVDA",
            owner_name="Buyer Next UTC Day",
            is_c_suite=False,
            tx_date="2026-10-08",
            tx_code="P",
            shares=5000.0,
            price=150.0,
            acquired_disposed="A",
        ),
    ]

    with patch("market_analysis.fundamental_pipeline.insider_signal.datetime", _FakeDT):
        summary = evaluate_insider_signal("NVDA", txs, as_of_date=None, window_days=30)

    assert summary.as_of_date == "2026-10-07"
    assert summary.cluster_buy_count == 1
    assert summary.total_net_bought_shares == pytest.approx(1000.0)


async def _run_symbol_deep_dive_bar(
    now_et: datetime, bar_dt_args: tuple[int, int, int, int, int]
) -> tuple[dict[str, Any], datetime]:
    from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin

    class _DD(SymbolDeepDiveMixin):
        def __init__(self) -> None:
            self.bot = MagicMock()

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            res = (
                now_et.astimezone(tz)
                if tz is not None
                else now_et.astimezone(timezone.utc).replace(tzinfo=None)
            )
            return res  # type: ignore[return-value]

    bar_time = _FakeDT(*bar_dt_args, tzinfo=ny_tz)
    raw: dict[str, Any] = {
        "df_spy": pd.DataFrame(),
        "macro_raw": {"vix": 15.0},
        "quote": {"c": 100.0, "pc": 99.0},
        "skew_data": {},
        "pcr_data": {},
        "uoa_data": [],
        "sto_physical_cap_strikes": [],
        "max_pain_data": {},
        "iv_metrics": {},
        "poly_markets": [],
        "ddp_report": {},
        "df_hist_1d": pd.DataFrame(),
        "month_max_pains": [],
        "gex_profile_data": None,
        "volume_profile": None,
        "atr_15m": 0.5,
        "atr_1d": 2.0,
        "session_vwap": 0.0,
        "bar_15m": {
            "open": 100.0,
            "high": 100.5,
            "low": 99.8,
            "close": 100.2,
            "volume": 1000.0,
            "avg_volume": 800.0,
            "bar_time": bar_time,
        },
        "catalysts": [],
    }

    with (
        patch("datetime.datetime", _FakeDT),
        patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
        patch("market_math.analyze_symbol", new_callable=AsyncMock) as mock_analyze,
        patch(
            "cogs.unified_terminal.utils.find_matching_polymarket_odds",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("database.get_full_user_context", return_value=MagicMock()),
        patch("market_time.is_market_open", return_value=False),
    ):
        mock_analyze.return_value = {"symbol": "NVDA", "price": 100.0}
        res = await _DD()._process_symbol_hub_data("NVDA", 1, raw)

    return res, bar_time


@pytest.mark.asyncio
async def test_symbol_deep_dive_overnight_bar_not_prior_session() -> None:
    """2026-10-11 22:00 ET 夜盤 K 棒在 2026-10-12 01:00 ET 評估時，bar_15m_is_prior_session 應為 False。"""
    now_et = datetime(2026, 10, 12, 1, 0, tzinfo=ny_tz)
    res, overnight_bar_time = await _run_symbol_deep_dive_bar(
        now_et, (2026, 10, 11, 22, 0)
    )
    assert res["bar_15m_time"] == overnight_bar_time
    assert res["bar_15m_is_prior_session"] is False

    # 對照：週五 15:45 ET 收盤 K 棒在 2026-10-12 01:00 ET 評估時應標為前交易日 (True)
    res_prior, prior_bar_time = await _run_symbol_deep_dive_bar(
        now_et, (2026, 10, 9, 15, 45)
    )
    assert res_prior["bar_15m_time"] == prior_bar_time
    assert res_prior["bar_15m_is_prior_session"] is True
