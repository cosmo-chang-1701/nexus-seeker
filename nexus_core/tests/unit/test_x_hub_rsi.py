"""整合測試：/x 週線 RSI(14) & 日線重返顯示。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin
from market_analysis.rsi_reentry import (
    REENTRY_TRIGGERED,
    RsiReentryStatus,
    WEEKLY_NEAR_OVERSOLD,
)


@pytest.mark.asyncio
async def test_symbol_deep_dive_attaches_rsi_reentry_from_df_fallback() -> None:
    class _Harness(SymbolDeepDiveMixin):
        def __init__(self) -> None:
            self.bot = MagicMock()

    dates = pd.bdate_range(end="2026-10-07", periods=140)
    closes = [100.0 + (i % 5) for i in range(140)]
    df_daily = pd.DataFrame({"Close": closes}, index=dates)

    raw_data: dict[str, Any] = {
        "df_spy": pd.DataFrame({"Close": [500.0]}, index=dates[-1:]),
        "macro_raw": {"vix": 16.0},
        "quote": {"c": 102.0, "h": 103.0, "l": 100.0, "pc": 101.0, "d": 1.0, "dp": 1.0},
        "skew_data": {"skew": 3.0, "skew_percentile": 50.0},
        "pcr_data": {"volume_pcr": 0.8},
        "uoa_data": [],
        "sto_physical_cap_strikes": [],
        "max_pain_data": {"max_pain": 100.0},
        "iv_metrics": {"iv_rank": 40.0, "current_iv": 0.4},
        "poly_markets": [],
        "ddp_report": {"is_ddp": False},
        "squeeze_eval": SimpleNamespace(rsi_reentry=None, matrix={}),
        "df_hist_1d": df_daily,
        "df_hist_fetched_at": datetime(2026, 10, 7, 16, 0),
        "month_max_pains": [],
        "option_expiries": [],
        "gex_profile_data": {},
        "volume_profile": {},
        "atr_15m": 1.0,
        "session_vwap": 101.0,
        "session_stats": None,
        "bar_15m": None,
        "catalysts": [],
    }

    harness = _Harness()
    with (
        patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
        patch(
            "market_math.analyze_symbol",
            new_callable=AsyncMock,
            return_value={"symbol": "NVDA", "price": 102.0},
        ),
        patch(
            "cogs.unified_terminal.utils.find_matching_polymarket_odds",
            new_callable=AsyncMock,
            return_value="N/A",
        ),
        patch(
            "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
            new_callable=AsyncMock,
            return_value="N/A",
        ),
        patch(
            "market_analysis.sentiment_engine.SentimentEngine.get_expected_move",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "market_analysis.risk_engine.load_available_collateral",
            new_callable=AsyncMock,
            return_value=(100000.0, None),
        ),
        patch("market_analysis.risk_engine.optimize_position_risk", return_value=None),
        patch(
            "database.user_settings.get_full_user_context",
            return_value=MagicMock(
                capital=100000.0, risk_limit=15.0, cash_reserve=0.0, load_failed=False
            ),
        ),
    ):
        res = await harness._process_symbol_hub_data("NVDA", 1, raw_data)

    assert isinstance(res["rsi_reentry"], RsiReentryStatus)
    assert res["rsi_reentry"].weekly_rsi is not None


def test_portfolio_embed_renders_rsi_reentry_tag() -> None:
    data: dict[str, Any] = {
        "symbol": "NVDA",
        "price": 120.0,
        "quote": {
            "c": 120.0,
            "dp": 1.0,
            "d": 1.2,
            "o": 119.0,
            "h": 121.0,
            "l": 118.5,
            "pc": 118.8,
        },
        "psq_result": {
            "is_squeezing": True,
            "momentum": 12.5,
            "squeeze_level": "Mid",
            "direction": "Bullish",
        },
        "rsi_reentry": RsiReentryStatus(
            weekly_rsi=33.2,
            weekly_rsi_live=33.8,
            weekly_state=WEEKLY_NEAR_OVERSOLD,
            weekly_is_oversold=False,
            daily_rsi=31.5,
            daily_prev_rsi=28.0,
            daily_reentry_state=REENTRY_TRIGGERED,
            daily_above_sma20=True,
            daily_reentry_bars_since_oversold=1,
        ),
    }
    embed = create_tactical_symbol_embed(data)
    sqz_field = next(
        (f.value or "" for f in embed.fields if "多時間框架動能" in (f.name or "")),
        "",
    )
    assert " 📊 週線 RSI(14): 33.20 (🟡近超賣) │ 日線重返: 🟢觸發重返" in sqz_field
    assert " └─ 週線 RSI(14):" not in sqz_field
