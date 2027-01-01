"""Tier 1 自選池中價位評分（純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`）。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional

from market_analysis.push_engine.capital_guard import CAPITAL_EPS, is_mid_price
from market_analysis.push_engine.common import MomentumSnapshot

MOMENTUM_POINTS_PER_FIELD: float = 10.0
ROOM_POINTS_PER_PCT: float = 3.0
ROOM_PCT_CAP: float = 10.0
NET_GEX_POSITIVE_POINTS: float = 10.0
MID_PRICE_BONUS: float = 20.0
OPTION_LIQUIDITY_MAX_SPREAD_RATIO: float = 0.10
OPTION_LIQUIDITY_DTE_MIN: int = 22
OPTION_LIQUIDITY_DTE_MAX: int = 45


@dataclass(frozen=True)
class Ch1ScoreInputs:
    symbol: str
    spot: Optional[float]
    call_wall: Optional[float]
    momentum: MomentumSnapshot
    net_gex: Optional[float]
    option_liquidity_high: Optional[bool]


@dataclass(frozen=True)
class Ch1Score:
    symbol: str
    score: float
    base_score: float
    mid_price_bonus: float
    mid_price: bool
    option_liquidity_high: Optional[bool]


def _finite(value: Optional[float]) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value)


def _positive(value: Optional[float]) -> bool:
    return value is not None and _finite(value) and value > 0


def is_high_option_liquidity(
    bid: Optional[float], ask: Optional[float]
) -> Optional[bool]:
    """買賣價差相對中價 ≤ 10% 為高流動性；報價缺值或無效回傳 None。"""
    if bid is None or ask is None or not (_finite(bid) and _finite(ask)):
        return None
    if bid < 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid <= OPTION_LIQUIDITY_MAX_SPREAD_RATIO + CAPITAL_EPS


def score_ch1_candidate(inp: Ch1ScoreInputs) -> Ch1Score:
    momentum = inp.momentum
    base = MOMENTUM_POINTS_PER_FIELD * sum(
        1
        for value in (momentum.w, momentum.d3, momentum.d, momentum.m65)
        if _positive(value)
    )
    spot, wall = inp.spot, inp.call_wall
    if spot is not None and wall is not None and _positive(spot) and _positive(wall):
        room_pct = (wall - spot) / spot * 100.0
        base += ROOM_POINTS_PER_PCT * min(max(room_pct, 0.0), ROOM_PCT_CAP)
    if _positive(inp.net_gex):
        base += NET_GEX_POSITIVE_POINTS
    mid_price = is_mid_price(spot)
    bonus = MID_PRICE_BONUS if mid_price and inp.option_liquidity_high is True else 0.0
    return Ch1Score(
        symbol=inp.symbol,
        score=base + bonus,
        base_score=base,
        mid_price_bonus=bonus,
        mid_price=mid_price,
        option_liquidity_high=inp.option_liquidity_high,
    )


def rank_ch1_candidates(items: Iterable[Ch1ScoreInputs]) -> list[Ch1Score]:
    return sorted(
        (score_ch1_candidate(i) for i in items), key=lambda s: (-s.score, s.symbol)
    )
