"""同時段量能基準 (`volume_base` / `compute_time_of_day_*`) 的單元測試。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional

import pandas as pd

from market_analysis.price_volume_alert import (
    Confirmed15mBar,
    compute_time_of_day_avg_volume,
    compute_time_of_day_volume_stats,
    volume_base,
)


def _bar(
    volume: float,
    avg: float,
    tod: Optional[float] = None,
    bar_time: Optional[datetime] = None,
) -> Confirmed15mBar:
    return Confirmed15mBar(
        symbol="AAPL",
        bar_time=bar_time or datetime(2026, 11, 10, 15, 45),
        close=110.0,
        volume=volume,
        avg_volume=avg,
        tod_avg_volume=tod,
        tod_sample_count=4 if tod is not None else 0,
    )


def test_volume_base_prefers_tod_when_positive() -> None:
    assert volume_base(_bar(2500.0, 1000.0, tod=2000.0)) == (2000.0, "同時段")


def test_fallback_to_20_bar_when_tod_missing() -> None:
    assert volume_base(_bar(2000.0, 1000.0)) == (1000.0, "20 根")


def test_simplenamespace_without_tod_falls_back() -> None:
    ns: Any = SimpleNamespace(
        volume=500.0,
        avg_volume=0.0,
        close=110.0,
        bar_time=datetime(2026, 11, 10, 10, 0),
    )
    assert volume_base(ns) == (0.0, "20 根")


def test_compute_time_of_day_volume_stats_computes_avg_and_median() -> None:
    base_day = datetime(2026, 11, 6, 10, 0)
    rows = []
    for d, vol in [(0, 100.0), (1, 200.0), (2, 900.0), (3, 500.0)]:
        ts = base_day + timedelta(days=d)
        rows.append((ts, vol))
    df = pd.DataFrame(
        {"Volume": [v for _, v in rows]},
        index=pd.DatetimeIndex([t for t, _ in rows]),
    )
    avg, med, n = compute_time_of_day_volume_stats(df)
    assert n == 3
    assert avg == 400.0
    assert med == 200.0
    assert compute_time_of_day_avg_volume(df) == (400.0, 3)
