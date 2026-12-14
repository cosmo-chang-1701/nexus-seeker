"""Net GEX 依 DTE<=2／>2 拆分（net_gex_dte_le2／net_gex_dte_gt2）。"""

from datetime import date, timedelta
from typing import Any, cast

from playwright.async_api import Browser
import pytest

import gex_scraper

TODAY = date(2026, 6, 10)
SPOT = 100.0


class _FakeStealth:
    async def apply_stealth_async(self, context: Any) -> None:
        return None


class _FakePage:
    def __init__(self, html: str) -> None:
        self._html = html

    async def goto(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def wait_for_selector(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def wait_for_timeout(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def content(self) -> str:
        return self._html

    async def close(self) -> None:
        return None


class _FakeContext:
    def __init__(self, html: str) -> None:
        self._page = _FakePage(html)

    async def route(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def new_page(self) -> _FakePage:
        return self._page

    async def unroute_all(self, **kwargs: Any) -> None:
        return None

    async def close(self) -> None:
        return None


class _FakeBrowser:
    def __init__(self, html: str) -> None:
        self._html = html

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        return _FakeContext(self._html)


def _make_browser(html: str) -> Browser:
    return cast(Browser, _FakeBrowser(html))


def _row(contract_name: str, strike: float, oi: int, iv_pct: float) -> str:
    cols = [contract_name, "-", str(strike)] + ["-"] * 6 + [str(oi), f"{iv_pct}"]
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cols) + "</tr>"


def _make_html(spot: float, call_rows: list[str], put_rows: list[str]) -> str:
    calls_table = "<table><tr><th>hdr</th></tr>" + "".join(call_rows) + "</table>"
    puts_table = "<table><tr><th>hdr</th></tr>" + "".join(put_rows) + "</table>"
    return f'<div data-testid="qsp-price">{spot}</div>{calls_table}{puts_table}'


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gex_scraper, "Stealth", _FakeStealth)
    monkeypatch.setattr(gex_scraper, "today_et", lambda: TODAY)


def _name(dte: int) -> str:
    return f"TEST{TODAY + timedelta(days=dte):%y%m%d}C00100000"


async def _scrape(call_dtes: list[tuple[float, int]]) -> dict[str, Any]:
    html = _make_html(
        spot=SPOT,
        call_rows=[_row(_name(dte), strike, 500, 20) for strike, dte in call_dtes],
        put_rows=[],
    )
    return await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))


@pytest.mark.parametrize("dte, is_short", [(0, True), (2, True), (3, False)])
async def test_dte_boundary(dte: int, is_short: bool) -> None:
    result = await _scrape([(99.0, dte), (100.0, dte), (101.0, dte)])
    assert result["net_gex"] > 0
    short, long_ = result["net_gex_dte_le2"], result["net_gex_dte_gt2"]
    assert (short, long_) == (
        (result["net_gex"], 0.0) if is_short else (0.0, result["net_gex"])
    )


async def test_split_sums_to_net_gex() -> None:
    result = await _scrape([(99.0, 0), (100.0, 2), (101.0, 3), (102.0, 30)])
    assert result["net_gex_dte_le2"] > 0
    assert result["net_gex_dte_gt2"] > 0
    assert result["net_gex_dte_le2"] + result["net_gex_dte_gt2"] == pytest.approx(
        result["net_gex"], abs=0.02
    )


def test_fallback_has_no_split_fields() -> None:
    assert "net_gex_dte_le2" not in gex_scraper.FALLBACK_GEX
    assert "net_gex_dte_gt2" not in gex_scraper.FALLBACK_GEX
