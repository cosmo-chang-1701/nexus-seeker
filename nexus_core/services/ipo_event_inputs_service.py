"""新股輕倉事件例外唯讀輸入載入層（公司基本資料與 15m 同時段 RVOL）。

職責：
- 重用 `market_data_service.get_company_profile`（24h SQLite＋記憶體快取、SingleFlight、RateGate）
  解析上市日期、上市交易日數與市值（百萬美元）。
- 重用 `price_volume_alert.get_confirmed_15m_bar` 計算當日已收盤 15 分 K 棒之同時段 RVOL。
- 所有同步交易日曆掃描皆透過 `asyncio.to_thread` 執行，避免阻塞事件迴圈。
- 零資料庫寫入、零外部未節流 HTTP、零通知發送；任一缺值或例外一律 fail-closed。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

import market_time
from market_analysis import price_volume_alert
from market_analysis.push_engine.ipo_light_event import count_listing_trading_days
from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS
from services import market_data_service

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IpoProfileMeta:
    """新股資格判定所需的基本資料快照；缺值以 None 表示。"""

    ipo_date: Optional[date]
    listing_trading_days: Optional[int]
    market_cap_millions_usd: Optional[float]
    is_etf: bool
    data_gaps: tuple[str, ...] = ()


def _parse_iso_date(raw: Any) -> Optional[date]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_positive_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


async def load_ipo_profile_meta(symbol: str, trade_date: date) -> IpoProfileMeta:
    """載入公司上市日期、上市交易日數與市值（百萬美元）；異常一律 fail-closed。"""
    normalized = symbol.strip().upper()
    is_excluded = normalized in SLOT_EXCLUDED_SYMBOLS
    if is_excluded:
        return IpoProfileMeta(
            ipo_date=None,
            listing_trading_days=None,
            market_cap_millions_usd=None,
            is_etf=True,
            data_gaps=("排除標的（ETF／現金等價／槓桿）",),
        )

    gaps: list[str] = []
    try:
        profile = await market_data_service.get_company_profile(normalized)
    except Exception as exc:
        logger.warning(f"[IpoEventInputs] {normalized} 公司基本資料讀取失敗: {exc}")
        return IpoProfileMeta(
            ipo_date=None,
            listing_trading_days=None,
            market_cap_millions_usd=None,
            is_etf=False,
            data_gaps=("公司基本資料讀取失敗",),
        )

    if not isinstance(profile, dict) or not profile:
        return IpoProfileMeta(
            ipo_date=None,
            listing_trading_days=None,
            market_cap_millions_usd=None,
            is_etf=False,
            data_gaps=("公司基本資料缺失或為 ETF 空回應",),
        )

    ipo_date = _parse_iso_date(profile.get("ipo"))
    if ipo_date is None:
        gaps.append("上市日期缺失或格式無效")

    market_cap = _parse_positive_float(profile.get("marketCapitalization"))
    if market_cap is None:
        gaps.append("市值缺失或無效")

    listing_days: Optional[int] = None
    if ipo_date is not None:
        try:
            listing_days = await asyncio.to_thread(
                count_listing_trading_days,
                ipo_date,
                trade_date,
                market_time.is_nyse_trading_day,
            )
            if listing_days is None:
                gaps.append("上市日期晚於交易日")
        except Exception as exc:
            logger.warning(f"[IpoEventInputs] {normalized} 上市交易日數計算失敗: {exc}")
            gaps.append("上市交易日數計算失敗")

    return IpoProfileMeta(
        ipo_date=ipo_date,
        listing_trading_days=listing_days,
        market_cap_millions_usd=market_cap,
        is_etf=False,
        data_gaps=tuple(gaps),
    )


async def load_ipo_rvol_15m(symbol: str, trade_date: date) -> Optional[float]:
    """載入當日已收盤 15m K 棒的同時段相對成交量（RVOL）；缺值或過期回傳 None。"""
    normalized = symbol.strip().upper()
    try:
        bar = await price_volume_alert.get_confirmed_15m_bar(normalized)
    except Exception as exc:
        logger.warning(f"[IpoEventInputs] {normalized} 15m RVOL 讀取失敗: {exc}")
        return None

    if bar is None or bar.bar_time.date() != trade_date:
        return None
    base = _parse_positive_float(bar.tod_avg_volume)
    if base is None:
        return None
    vol_raw = bar.volume
    if vol_raw is None or isinstance(vol_raw, bool):
        return None
    try:
        volume = float(vol_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(volume) or volume < 0:
        return None
    return volume / base
