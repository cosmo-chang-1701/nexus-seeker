"""個股分類：靜態對照、KV 快取與 Yahoo 的逐欄合併與失敗處理。"""

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from database.cache import get_kv_cache, save_kv_cache
from services import market_data_service
from services import stock_classification_service as svc
from services.stock_classification_service import (
    StockClassification,
    load_classifications,
)

_CALL = "services.stock_classification_service.market_data_service.call_yf"


@pytest.fixture(autouse=True)
def clean_kv(db_conn: Any) -> Iterator[None]:
    def _clean() -> None:
        db_conn.execute("DELETE FROM kv_cache WHERE key LIKE 'stock_classification:%'")
        db_conn.commit()

    _clean()
    yield
    _clean()


def _yahoo(**info: Any) -> AsyncMock:
    return AsyncMock(return_value={"quoteType": "EQUITY", **info})


async def _age(db_conn: Any, symbol: str, days: int, **value: Any) -> None:
    await save_kv_cache(f"stock_classification:{symbol}", value)
    db_conn.execute(
        "UPDATE kv_cache SET updated_at = datetime('now', ?) WHERE key = ?",
        (f"-{days} days", f"stock_classification:{symbol}"),
    )
    db_conn.commit()


async def _one(symbol: str) -> StockClassification:
    return (await load_classifications([symbol]))[symbol]


async def test_static_semiconductor_needs_no_lookup() -> None:
    with patch(_CALL, new=AsyncMock()) as call:
        result = await _one("NVDA")
    assert result == StockClassification(
        "NVDA", "Semiconductors", "Technology", "STATIC"
    )
    call.assert_not_awaited()


async def test_static_sector_merges_with_yahoo_theme() -> None:
    info = _yahoo(industry="Banks - Diversified", sector="Something Else")
    with patch(_CALL, new=info):
        result = await _one("JPM")
    assert (result.theme, result.sector) == (
        "Banks - Diversified",
        "Financial Services",
    )
    assert result.source == "YAHOO"
    info.assert_awaited_once()


async def test_equipment_industry_merges_into_semiconductors() -> None:
    info = _yahoo(industry="Semiconductor Equipment & Materials", sector="Technology")
    with patch(_CALL, new=info):
        result = await _one("KLAC")
    assert result.theme == "Semiconductors"


async def test_success_is_cached_and_reused() -> None:
    info = _yahoo(industry="Leisure", sector="Consumer Cyclical")
    with patch(_CALL, new=info):
        await _one("ZZZA")
    assert get_kv_cache("stock_classification:ZZZA") == {
        "theme": "Leisure",
        "sector": "Consumer Cyclical",
        "is_etf": False,
    }
    with patch(_CALL, new=AsyncMock()) as call:
        result = await _one("ZZZA")
    assert (result.theme, result.source) == ("Leisure", "CACHE")
    call.assert_not_awaited()


async def test_etf_quote_type_is_flagged_and_cached() -> None:
    with patch(_CALL, new=AsyncMock(return_value={"quoteType": "ETF"})):
        result = await _one("VOO")
    assert result.is_etf and result.theme is None
    with patch(_CALL, new=AsyncMock()) as call:
        assert (await _one("VOO")).is_etf
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        market_data_service.YahooRateLimitedError("cooldown"),
        market_data_service.YahooEdgeBusyError("busy"),
        RuntimeError("boom"),
    ],
)
async def test_failure_falls_back_to_cache_within_180_days(
    db_conn: Any, error: Exception
) -> None:
    await _age(db_conn, "ZZZA", 179, theme="Leisure", sector="Consumer Cyclical")
    with patch(_CALL, new=AsyncMock(side_effect=error)) as call:
        result = await _one("ZZZA")
    call.assert_awaited_once()
    assert (result.theme, result.sector, result.source) == (
        "Leisure",
        "Consumer Cyclical",
        "CACHE",
    )


@pytest.mark.parametrize("age", [181, None])
async def test_failure_without_usable_cache_is_unknown(
    db_conn: Any, age: int | None
) -> None:
    if age is not None:
        await _age(db_conn, "ZZZA", age, theme="Leisure", sector="Consumer Cyclical")
    limited = market_data_service.YahooRateLimitedError("cooldown")
    with patch(_CALL, new=AsyncMock(side_effect=limited)):
        result = await _one("ZZZA")
    assert result == StockClassification("ZZZA", None, None, "UNKNOWN")


@pytest.mark.parametrize("response", [{}, {"quoteType": "EQUITY"}, None])
async def test_empty_response_is_unknown_and_not_cached(response: Any) -> None:
    with patch(_CALL, new=AsyncMock(return_value=response)):
        result = await _one("ZZZA")
    assert result.source == "UNKNOWN"
    assert get_kv_cache("stock_classification:ZZZA") is None


async def test_partial_response_is_not_cached_and_uses_stale_fields(
    db_conn: Any,
) -> None:
    with patch(_CALL, new=_yahoo(sector="Energy")):
        result = await _one("ZZZA")
    assert (result.theme, result.sector) == (None, "Energy")
    assert get_kv_cache("stock_classification:ZZZA") is None
    await _age(db_conn, "ZZZA", 40, theme="Leisure", sector="Consumer Cyclical")
    with patch(_CALL, new=_yahoo(sector="Energy")):
        result = await _one("ZZZA")
    assert (result.theme, result.sector) == ("Leisure", "Energy")


async def test_timeout_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow(_func: Any, symbol: str, **_kw: Any) -> dict[str, str]:
        if symbol == "SLOW":
            await asyncio.sleep(5)
        return {"quoteType": "EQUITY", "industry": "Leisure", "sector": "Energy"}

    monkeypatch.setattr(svc, "LOAD_TIMEOUT_SECONDS", 0.05)
    with patch(_CALL, new=_slow):
        results = await load_classifications(["slow", "FAST", "fast"])
    assert list(results) == ["SLOW", "FAST"]
    assert results["SLOW"].source == "UNKNOWN"
    assert results["FAST"].theme == "Leisure"
    assert get_kv_cache("stock_classification:SLOW") is None
