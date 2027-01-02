"""單元測試：新股輕倉事件例外唯讀輸入載入層（ipo_event_inputs_service）。"""

from __future__ import annotations

import ast
import pathlib
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

from market_analysis.price_volume_alert import Confirmed15mBar
from services import ipo_event_inputs_service as svc

TRADE_DATE = date(2026, 12, 2)


async def test_load_ipo_profile_meta_happy_path_and_etf_exclusion() -> None:
    profile = {"ipo": "2026-11-10", "marketCapitalization": 25_000.0}
    with (
        patch.object(
            svc.market_data_service,
            "get_company_profile",
            new=AsyncMock(return_value=profile),
        ),
        patch.object(
            svc.market_time,
            "is_nyse_trading_day",
            side_effect=lambda d: d.weekday() < 5,
        ),
    ):
        meta = await svc.load_ipo_profile_meta("ipox", TRADE_DATE)
    assert meta.is_etf is False
    assert meta.ipo_date == date(2026, 11, 10)
    assert meta.market_cap_millions_usd == 25_000.0
    assert meta.listing_trading_days == 17
    assert meta.data_gaps == ()

    # SLOT_EXCLUDED_SYMBOLS 直接標記 is_etf=True，不呼叫 API
    mock_profile = AsyncMock(return_value=profile)
    with patch.object(svc.market_data_service, "get_company_profile", new=mock_profile):
        spy_meta = await svc.load_ipo_profile_meta("SPY", TRADE_DATE)
    assert spy_meta.is_etf is True
    assert spy_meta.listing_trading_days is None
    mock_profile.assert_not_awaited()


async def test_load_ipo_profile_meta_fail_closed_cases() -> None:
    cases: list[object] = [
        {},
        {"ipo": "not-a-date", "marketCapitalization": 25_000.0},
        {"ipo": "2026-11-10", "marketCapitalization": -100.0},
        {"ipo": "2026-11-10", "marketCapitalization": float("nan")},
        {"ipo": "2026-12-10", "marketCapitalization": 25_000.0},
    ]
    for payload in cases:
        with (
            patch.object(
                svc.market_data_service,
                "get_company_profile",
                new=AsyncMock(return_value=payload),
            ),
            patch.object(
                svc.market_time,
                "is_nyse_trading_day",
                side_effect=lambda d: d.weekday() < 5,
            ),
        ):
            meta = await svc.load_ipo_profile_meta("IPOX", TRADE_DATE)
        assert meta.data_gaps
        assert meta.listing_trading_days is None or meta.market_cap_millions_usd is None

    # 例外情境 fail-closed
    with patch.object(
        svc.market_data_service,
        "get_company_profile",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        err_meta = await svc.load_ipo_profile_meta("IPOX", TRADE_DATE)
    assert err_meta.ipo_date is None
    assert err_meta.market_cap_millions_usd is None
    assert err_meta.data_gaps


async def test_load_ipo_rvol_15m_cases() -> None:
    same_day_bar = Confirmed15mBar(
        symbol="IPOX",
        bar_time=datetime(2026, 12, 2, 11, 30),
        close=100.0,
        volume=300_000.0,
        avg_volume=150_000.0,
        tod_avg_volume=150_000.0,
        tod_sample_count=4,
    )
    with patch.object(
        svc.price_volume_alert,
        "get_confirmed_15m_bar",
        new=AsyncMock(return_value=same_day_bar),
    ):
        assert await svc.load_ipo_rvol_15m("IPOX", TRADE_DATE) == 2.0

    # 前一日過期 bar 回傳 None
    prior_bar = Confirmed15mBar(
        symbol="IPOX",
        bar_time=datetime(2026, 12, 1, 15, 45),
        close=100.0,
        volume=300_000.0,
        avg_volume=150_000.0,
        tod_avg_volume=150_000.0,
        tod_sample_count=4,
    )
    with patch.object(
        svc.price_volume_alert,
        "get_confirmed_15m_bar",
        new=AsyncMock(return_value=prior_bar),
    ):
        assert await svc.load_ipo_rvol_15m("IPOX", TRADE_DATE) is None

    # 缺少 tod_avg_volume 回傳 None
    no_tod_bar = Confirmed15mBar(
        symbol="IPOX",
        bar_time=datetime(2026, 12, 2, 11, 30),
        close=100.0,
        volume=300_000.0,
        avg_volume=150_000.0,
        tod_avg_volume=None,
        tod_sample_count=1,
    )
    with patch.object(
        svc.price_volume_alert,
        "get_confirmed_15m_bar",
        new=AsyncMock(return_value=no_tod_bar),
    ):
        assert await svc.load_ipo_rvol_15m("IPOX", TRADE_DATE) is None

    # 例外回傳 None
    with patch.object(
        svc.price_volume_alert,
        "get_confirmed_15m_bar",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        assert await svc.load_ipo_rvol_15m("IPOX", TRADE_DATE) is None


def test_ipo_event_inputs_service_has_no_forbidden_tokens() -> None:
    text = pathlib.Path(svc.__file__).read_text(encoding="utf-8")
    assert "# type: ignore" not in text
    assert "# noqa" not in text
    assert "MODE_LIVE" not in text
    assert "queue_dm" not in text
    names: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    assert "notify" not in names
