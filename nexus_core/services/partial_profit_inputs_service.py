"""部分停利建議所需市場資料的載入器。

四個資料源各自載入：任何例外、降級、備援、斷路或過期一律回傳 None（MISSING），
不向外拋出例外，也不以其他資料替代。單一標的有總時限，逾時的資料源同樣視為缺值。
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from typing import Any, Optional, TypeVar

from database.cache import get_kv_cache_with_updated_at
from market_analysis.gex_wall_depth import compute_adv_dollar_20d
from market_analysis.index_microstructure import is_gex_wall_effective
from market_analysis.push_engine.dte5_wall import select_dte5_expiries
from market_analysis.push_engine.partial_profit import (
    PUT_BTO_MIN_DTE,
    MaxPainInput,
    PressureInputs,
    PutBtoRow,
    SkewInput,
    WallInput,
)
from market_analysis.sentiment.max_pain import get_unified_max_pain
from market_analysis.sentiment.options_flow import calculate_skew
from market_time import ny_tz
from services import market_data_service
from services.dte5_wall_service import load_dte5_call_wall

logger = logging.getLogger(__name__)

T = TypeVar("T")
# (UOA 列, 最小 DTE) → 是否含重倉 PUT BTO
HeavyPutBto = Callable[[Any, Optional[int]], bool]

# Max Pain 鏈資料最長年齡（秒）；另要求資料日期為本交易日
MAX_PAIN_MAX_AGE_SECONDS: float = 4 * 3600
# UOA 快取須寫於本交易日收盤前此區間之後：盤中掃描在收盤後停止，
# 盤中進場用的 30 分鐘年齡上限在盤後節點必然過期
UOA_SESSION_LOOKBACK = timedelta(minutes=60)
# 單一標的四個資料源合計的載入時限（秒）
SYMBOL_LOAD_TIMEOUT_SECONDS: float = 30.0


def _positive(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _usable_dte(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return int(number) if math.isfinite(number) and number >= 0 else None


async def _load_wall(symbol: str, spot: float, trade_date: date) -> Optional[WallInput]:
    wall = await load_dte5_call_wall(symbol, spot, trade_date)
    if wall is None:
        return None
    history = await market_data_service.get_history_df(
        symbol, period="1y", interval="1d"
    )
    adv = compute_adv_dollar_20d(history, spot)
    # 成交額未知就無法判定牆體深度：不退回絕對下限門檻
    if adv is None:
        logger.info(f"[PartialProfit] {symbol} 缺日均成交額，CallWall 視為缺值")
        return None
    # 紙牆不具壓制力，也不能證明上方無牆：視為缺值
    if not is_gex_wall_effective(wall.wall_gex, adv_dollar_20d=adv):
        logger.info(
            f"[PartialProfit] {symbol} CallWall {wall.call_wall} GEX 深度不足，視為缺值"
        )
        return None
    return WallInput(call_wall=wall.call_wall, expiries=wall.expiries)


async def _load_max_pain(symbol: str, trade_date: date) -> Optional[MaxPainInput]:
    expiries = await market_data_service.get_all_option_expiries(symbol)
    selected = select_dte5_expiries(expiries or [], trade_date)
    if not selected:
        return None
    expiry = selected[0]
    result = await get_unified_max_pain(
        symbol, expiry=expiry.isoformat(), max_cache_age_s=MAX_PAIN_MAX_AGE_SECONDS
    )
    if not isinstance(result, dict):
        return None
    flags = ("is_degraded", "circuit_breaker_triggered", "is_stale")
    if any(result.get(flag) is not False for flag in flags):
        return None
    max_pain = _positive(result.get("max_pain"))
    as_of = _positive(result.get("data_as_of"))
    if max_pain is None or as_of is None or result.get("expiry") != expiry.isoformat():
        return None
    if datetime.fromtimestamp(as_of, ny_tz).date() != trade_date:
        return None
    return MaxPainInput(max_pain=max_pain, expiry=expiry)


async def _load_skew(symbol: str) -> Optional[SkewInput]:
    result = await calculate_skew(symbol)
    if (
        not isinstance(result, dict)
        or result.get("is_fallback") is not False
        or result.get("error")
        or result.get("skew_percentile_source") == "INTRADAY_FALLBACK"
    ):
        return None
    raw = result.get("skew_percentile")
    if raw is None or isinstance(raw, bool) or not isinstance(raw, numbers.Real):
        return None
    percentile = float(raw)
    if not math.isfinite(percentile) or not 0.0 <= percentile <= 100.0:
        return None
    return SkewInput(percentile=percentile, expiry=str(result.get("expiry") or "未知"))


async def _load_put_bto(
    symbol: str,
    trade_date: date,
    session_close_et: time,
    has_heavy_put_bto: HeavyPutBto,
) -> Optional[tuple[PutBtoRow, ...]]:
    raw, updated_at = await asyncio.to_thread(
        get_kv_cache_with_updated_at, f"uoa_{symbol}"
    )
    if not isinstance(raw, list) or updated_at is None:
        return None
    close = datetime.combine(trade_date, session_close_et, tzinfo=ny_tz)
    written = updated_at.astimezone(ny_tz)
    if written.date() != trade_date or written < close - UOA_SESSION_LOOKBACK:
        return None
    entries = [row for row in raw if isinstance(row, dict)]
    rows: list[PutBtoRow] = []
    for entry in entries:
        dte = _usable_dte(entry.get("dte"))
        if dte is None or not has_heavy_put_bto([entry], PUT_BTO_MIN_DTE):
            continue
        rows.append(
            PutBtoRow(
                strike=_positive(entry.get("strike")),
                volume=_positive(entry.get("volume")),
                expiry=str(entry.get("expiry") or "未知"),
                dte=dte,
            )
        )
    if not rows:
        unknown = [e for e in entries if _usable_dte(e.get("dte")) is None]
        # 其餘條件符合但 DTE 不可用：既非觸發，也不能當作沒有
        if has_heavy_put_bto(unknown, None):
            return None
    return tuple(rows)


async def _guarded(
    symbol: str,
    label: str,
    loader: Callable[[], Awaitable[Optional[T]]],
    deadline: float,
) -> Optional[T]:
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        logger.warning(f"[PartialProfit] {symbol} 載入時限用盡，{label} 視為缺值")
        return None
    try:
        return await asyncio.wait_for(loader(), timeout=remaining)
    except asyncio.TimeoutError:
        logger.warning(f"[PartialProfit] {symbol} 取得 {label} 逾時")
    except Exception as exc:
        logger.warning(f"[PartialProfit] {symbol} 取得 {label} 失敗: {exc}")
    return None


async def load_pressure_inputs(
    symbol: str,
    spot: float,
    trade_date: date,
    session_close_et: time,
    has_heavy_put_bto: HeavyPutBto,
    timeout_seconds: float = SYMBOL_LOAD_TIMEOUT_SECONDS,
) -> PressureInputs:
    """依序載入四個資料源（刻意不併發，避免瞬間佔滿限流閘門）。

    時限取 `timeout_seconds` 與 `SYMBOL_LOAD_TIMEOUT_SECONDS` 較小者。
    """
    sym = symbol.upper()
    deadline = asyncio.get_running_loop().time() + min(
        timeout_seconds, SYMBOL_LOAD_TIMEOUT_SECONDS
    )
    return PressureInputs(
        wall=await _guarded(
            sym, "CallWall", lambda: _load_wall(sym, spot, trade_date), deadline
        ),
        max_pain=await _guarded(
            sym, "Max Pain", lambda: _load_max_pain(sym, trade_date), deadline
        ),
        skew=await _guarded(sym, "Skew", lambda: _load_skew(sym), deadline),
        put_bto=await _guarded(
            sym,
            "UOA",
            lambda: _load_put_bto(sym, trade_date, session_close_et, has_heavy_put_bto),
            deadline,
        ),
    )
