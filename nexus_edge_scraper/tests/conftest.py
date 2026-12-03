from typing import Any, Iterator

import pytest

import gex_scraper
import scheduler


@pytest.fixture(autouse=True)
def _no_edge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有測試維持 fail-open，即使開發者環境設了 EDGE_API_TOKEN。"""
    monkeypatch.delenv("EDGE_API_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _no_pin_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    """pin_noise 在週四／週五盤中會打 Yahoo；經 scheduler 的呼叫一律停用。"""

    async def _disabled(
        symbol: str, spot: float, call_wall: float, **_kwargs: Any
    ) -> None:
        return None

    monkeypatch.setattr(scheduler, "maybe_refresh_pin_noise", _disabled)


@pytest.fixture(autouse=True)
def _isolated_dividend_yield(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """前後重置股息率快取與退避；預設不打真實 Yahoo info（個別測試可覆寫）。"""

    def _stub_info(symbol_upper: str) -> dict[str, Any]:
        return {"quoteType": "EQUITY"}

    gex_scraper._reset_dividend_yield_cache()
    monkeypatch.setattr(gex_scraper, "_fetch_ticker_info", _stub_info)
    yield
    gex_scraper._reset_dividend_yield_cache()
