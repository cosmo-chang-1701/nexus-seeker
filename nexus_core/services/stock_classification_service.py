"""個股細分主題與板塊分類：靜態對照 → KV 快取 → Yahoo，逐欄合併。

細分主題取 Yahoo `industry`（半導體設備併入半導體）；板塊取 Yahoo `sector`，
僅為 GICS 大板塊的近似。任一來源失敗只讓對應欄位未知，不拋例外。
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Optional

import yfinance as yf

from database.cache import get_kv_cache_with_age, save_kv_cache
from services import market_data_service

logger = logging.getLogger(__name__)

KEY_PREFIX = "stock_classification:"
# 快取直接採用的年齡上限；超過後更新失敗時最多沿用到 STALE 上限
FRESH_MAX_AGE_SECONDS = 30 * 86400
STALE_MAX_AGE_SECONDS = 180 * 86400
# 單次 load_classifications 對 Yahoo 的總時限
LOAD_TIMEOUT_SECONDS = 8.0

_SEMICONDUCTORS = "Semiconductors"
_THEME_ALIASES = {"Semiconductor Equipment & Materials": _SEMICONDUCTORS}
# `SECTOR_BENCHMARK_MAP` 的基準 ETF 對應的 Yahoo 板塊名稱
_BENCHMARK_SECTORS = {
    "SMH": "Technology",
    "XLK": "Technology",
    "XLF": "Financial Services",
    "XLE": "Energy",
    "XLV": "Healthcare",
    "XLY": "Consumer Cyclical",
    "XLI": "Industrials",
}

Source = Literal["STATIC", "YAHOO", "CACHE", "UNKNOWN"]


@dataclass(frozen=True)
class StockClassification:
    """`source` 為非靜態欄位的來源；`is_etf` 代表 Yahoo quoteType 為 ETF。"""

    symbol: str
    theme: Optional[str]
    sector: Optional[str]
    source: Source
    is_etf: bool = False


@dataclass(frozen=True)
class _Fields:
    theme: Optional[str] = None
    sector: Optional[str] = None
    is_etf: bool = False


def _text(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _static_fields(symbol: str) -> _Fields:
    from market_analysis.risk_engine import SECTOR_BENCHMARK_MAP

    benchmark = SECTOR_BENCHMARK_MAP.get(symbol)
    if benchmark is None:
        return _Fields()
    return _Fields(
        theme=_SEMICONDUCTORS if benchmark == "SMH" else None,
        sector=_BENCHMARK_SECTORS.get(benchmark),
    )


def _read_cache(symbol: str) -> tuple[Optional[_Fields], Optional[float]]:
    """(快取欄位, 年齡秒)；超過沿用上限、年齡未知或格式不符一律視為沒有。"""
    try:
        value, age = get_kv_cache_with_age(f"{KEY_PREFIX}{symbol}")
    except Exception:
        logger.warning("分類快取讀取失敗 (symbol=%s)", symbol, exc_info=True)
        return None, None
    if not isinstance(value, dict) or age is None or age > STALE_MAX_AGE_SECONDS:
        return None, None
    fields = _Fields(
        _text(value.get("theme")),
        _text(value.get("sector")),
        value.get("is_etf") is True,
    )
    return fields, age


def _yahoo_info(symbol: str) -> Any:
    return yf.Ticker(symbol).info


async def _fetch_yahoo(symbol: str) -> Optional[_Fields]:
    """Yahoo 分類；限流、逾時、例外或空回應回 None。"""
    try:
        info = await market_data_service.call_yf(
            _yahoo_info, symbol, _endpoint="info_classification"
        )
    except Exception as e:
        logger.info("[%s] 分類查詢失敗: %s", symbol, type(e).__name__)
        return None
    if not isinstance(info, dict):
        return None
    is_etf = str(info.get("quoteType") or "").upper() == "ETF"
    theme = _text(info.get("industry"))
    sector = _text(info.get("sector"))
    if theme is not None:
        theme = _THEME_ALIASES.get(theme, theme)
    if not is_etf and theme is None and sector is None:
        return None
    return _Fields(theme, sector, is_etf)


def _combine(
    symbol: str, static: _Fields, data: Optional[_Fields], source: Source
) -> StockClassification:
    """靜態欄位優先，其餘欄位取 `data`；兩者皆無為 UNKNOWN。"""
    if data is None:
        has_static = static.theme is not None or static.sector is not None
        return StockClassification(
            symbol,
            static.theme,
            static.sector,
            "STATIC" if has_static else "UNKNOWN",
        )
    return StockClassification(
        symbol,
        static.theme or data.theme,
        static.sector or data.sector,
        source,
        data.is_etf,
    )


async def _fetch_all(symbols: Sequence[str]) -> dict[str, _Fields]:
    """在總時限內並行查詢 Yahoo；逾時者取消。"""
    tasks = {symbol: asyncio.create_task(_fetch_yahoo(symbol)) for symbol in symbols}
    if not tasks:
        return {}
    try:
        done, _ = await asyncio.wait(tasks.values(), timeout=LOAD_TIMEOUT_SECONDS)
    finally:
        for task in tasks.values():
            task.cancel()
    results: dict[str, _Fields] = {}
    for symbol, task in tasks.items():
        fields = task.result() if task in done else None
        if fields is not None:
            results[symbol] = fields
    return results


async def load_classifications(
    symbols: Sequence[str],
) -> dict[str, StockClassification]:
    """各標的分類（鍵為大寫代號）；查不到的欄位為 None。"""
    unique = dict.fromkeys(s.strip().upper() for s in symbols if s.strip())
    results: dict[str, StockClassification] = {}
    pending: dict[str, tuple[_Fields, Optional[_Fields]]] = {}
    for symbol in unique:
        static = _static_fields(symbol)
        if static.theme is not None and static.sector is not None:
            results[symbol] = _combine(symbol, static, None, "STATIC")
            continue
        cached, age = await asyncio.to_thread(_read_cache, symbol)
        if cached is not None and age is not None and age <= FRESH_MAX_AGE_SECONDS:
            results[symbol] = _combine(symbol, static, cached, "CACHE")
        else:
            pending[symbol] = (static, cached)

    fetched = await _fetch_all(list(pending))
    for symbol, (static, stale) in pending.items():
        data = fetched.get(symbol)
        if data is None:
            results[symbol] = _combine(symbol, static, stale, "CACHE")
            continue
        merged = _combine(symbol, static, data, "YAHOO")
        if merged.is_etf or (merged.theme is not None and merged.sector is not None):
            await save_kv_cache(
                f"{KEY_PREFIX}{symbol}",
                {"theme": data.theme, "sector": data.sector, "is_etf": data.is_etf},
            )
        elif stale is not None:
            # Yahoo 只回部分欄位時，缺的欄位沿用舊快取，且不覆寫快取
            merged = _combine(
                symbol,
                static,
                _Fields(
                    data.theme or stale.theme, data.sector or stale.sector, data.is_etf
                ),
                "YAHOO",
            )
        results[symbol] = merged
    return results
