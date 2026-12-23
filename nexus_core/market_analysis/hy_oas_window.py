"""HY OAS 近 5 個觀測日高點視窗（葉模組，純函式，不做任何 I/O）。

判定「最新 HY OAS 是否未創近 5 個觀測日新高」；資料不足、過期或異常一律視為
`False`，不得把缺值解讀為「未創新高」。規格見
docs/macro_sentiment/05_liquidity_regime_and_macro_surprise.md。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Optional

from market_analysis.macro_signals import Observation

HY_OAS_WINDOW_PRIOR_OBS: int = 5  # 比較基準：t-5..t-1 共 5 個觀測日
HY_OAS_WINDOW_STALE_DAYS: int = 5  # 觀測日逾此日曆天視為缺值
HY_OAS_WINDOW_TOLERANCE_BPS: float = 1e-6  # 浮點比較容差


@dataclass(frozen=True)
class HyOasWindow:
    """最新 HY OAS 觀測與其前 5 個觀測日的視窗（單位 bps，未四捨五入）。"""

    today_bps: float
    obs_date: date  # 最新觀測日（FRED 通常滯後 1～2 個交易日）
    prior_bps: tuple[float, ...]  # t-5..t-1，依觀測日由舊到新
    high_5d_bps: float  # prior_bps 的最大值（不含最新觀測）
    lag_calendar_days: int  # as_of 與 obs_date 相距的日曆天


def build_hy_oas_window(
    observations: Sequence[Observation], as_of: date
) -> Optional[HyOasWindow]:
    """由觀測序列（值為百分比）建立視窗；歷史不足或過期回 `None`。

    只採用 `as_of` 當天已公布的有限值；同一觀測日取可用日最新者，
    可用日仍相同取較大值。
    """
    by_date: dict[date, tuple[date, float]] = {}
    for o in observations:
        if o.available_date > as_of or o.obs_date > as_of:
            continue
        if isinstance(o.value, bool) or not math.isfinite(o.value):
            continue
        candidate = (o.available_date, float(o.value) * 100.0)
        current = by_date.get(o.obs_date)
        if current is None or candidate > current:
            by_date[o.obs_date] = candidate

    dates = sorted(by_date)[-(HY_OAS_WINDOW_PRIOR_OBS + 1) :]
    if len(dates) < HY_OAS_WINDOW_PRIOR_OBS + 1:
        return None

    obs_date = dates[-1]
    lag = (as_of - obs_date).days
    if lag > HY_OAS_WINDOW_STALE_DAYS:
        return None

    prior = tuple(by_date[d][1] for d in dates[:-1])
    return HyOasWindow(
        today_bps=by_date[obs_date][1],
        obs_date=obs_date,
        prior_bps=prior,
        high_5d_bps=max(prior),
        lag_calendar_days=lag,
    )


def hy_oas_not_making_5d_high(window: Optional[HyOasWindow]) -> bool:
    """最新值 <= 前 5 個觀測日最高值（相等視為未創新高）；無視窗一律 `False`。"""
    if window is None:
        return False
    if not (math.isfinite(window.today_bps) and math.isfinite(window.high_5d_bps)):
        return False
    return window.today_bps <= window.high_5d_bps + HY_OAS_WINDOW_TOLERANCE_BPS
