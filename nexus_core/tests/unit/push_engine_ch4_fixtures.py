"""通道 4 測試共用夾具：全通過的 `Ch4Inputs` 建構器（可覆寫個別欄位）。"""

from __future__ import annotations

from datetime import date
from typing import Any

from market_analysis.push_engine.channel4_catalyst_rebound import (
    CatalystEvidence,
    Ch4Inputs,
)
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot

GOOD_QUALITY = DataQuality(
    max_pain_degraded=False,
    using_cached_data=False,
    gex_age_minutes=5.0,
    micro_15m_available=True,
)
VALID_CATALYST = CatalystEvidence(
    tier1_bank_upgrade=True,
    catalyst_summary="Tier-1 投行調升評等與目標價",
)


def _weekday(d: date) -> bool:
    return d.weekday() < 5


def base_ch4_inputs(**overrides: Any) -> Ch4Inputs:
    defaults: dict[str, Any] = {
        "symbol": "TEST",
        "spot": 200.0,
        "nav": 100_000.0,
        "atr_15m": 2.0,
        "session_vwap": 198.0,
        "stock_gamma_flip": 190.0,
        "call_wall": 220.0,
        "near_pos_gex_invalidation_line": None,
        "momentum": MomentumSnapshot(
            w=-5.0,
            d3=-3.0,
            d=1.2,
            m65=0.5,
            d_color="LightBlue",
            m15=0.4,
            d_green_dot=True,
            d_squeeze_status="⚪ 解除",
        ),
        "max_pain": 195.0,
        "earnings_date": date(2027, 1, 20),
        "quality": GOOD_QUALITY,
        "catalyst": VALID_CATALYST,
        "sto_cap_records": (),
        "ch4_active_ticker": None,
        "current_non_boxx_equity": 0.0,
        "core_index_equity": 0.0,
        "rolling_30d_mdd": -0.01,
        "mdd_level": "NORMAL",
        "has_monthly_bto_call_dte14": False,
        "monthly_bto_call_dte": None,
        "macro_exemption": None,
        "macro_events": (),
        "calendar_known": True,
        "is_trading_day": _weekday,
    }
    defaults.update(overrides)
    return Ch4Inputs(**defaults)
