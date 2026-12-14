"""Net GEX 依 DTE<=2／>2 拆分（net_gex_dte_le2／net_gex_dte_gt2）。"""

from datetime import date, timedelta
from typing import Any

import pytest

import gex_scraper

from tests.test_gex_scraper import _FakeStealth, _make_browser, _make_html, _row

TODAY = date(2026, 6, 10)
SPOT = 100.0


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
