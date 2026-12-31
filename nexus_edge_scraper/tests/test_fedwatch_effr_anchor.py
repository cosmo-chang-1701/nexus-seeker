"""FedWatch ZQ 備援路徑：r1 預設錨改用 NY Fed EFFR（不再用 ^IRX 推算）。"""

from datetime import date, datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from local_api import app
from local_api.macro import _fedwatch_today, _fetch_effr, _today_et

client = TestClient(app)

_ZQ_SOURCE = "CME 30-Day Fed Funds Futures (ZQ)"


def _df(price: float) -> "pd.DataFrame":
    return pd.DataFrame({"Close": [price]}, index=[pd.Timestamp.now()])


def _ticker_factory(prices: dict[str, float]) -> Any:
    def mock_ticker(sym: str) -> MagicMock:
        t = MagicMock()
        if sym in prices:
            t.history.return_value = _df(prices[sym])
        else:
            t.history.return_value = pd.DataFrame()
        return t

    return mock_ticker


def _get_fedwatch(
    prices: dict[str, float],
    effr: tuple[float, float, float] | None,
    today: date = date(2026, 10, 16),
) -> dict[str, Any]:
    with (
        patch("yfinance.Ticker", side_effect=_ticker_factory(prices)),
        patch("local_api.macro._fetch_effr", return_value=effr),
        patch("local_api.macro._fedwatch_today", return_value=today),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
    assert response.status_code == 200
    data: dict[str, Any] = response.json()["data"]
    return data


def test_missing_adjacent_contracts_anchor_on_effr() -> None:
    # 10/28 會議走 (b) 需 ZQX26；缺報價時 r1 退回 EFFR 3.88，而非 IRX 推算的 4.125。
    data = _get_fedwatch({"ZQV26.CBT": 96.115}, (3.88, 3.75, 4.00))
    assert data["source"] == _ZQ_SOURCE
    assert data["current_target"] == "3.75%-4.00%"
    assert data["effr"] == 3.88
    # r2 = (31*3.885 - 28*3.88)/3 ≈ 3.9317 → 加息約 20.7%，非降息 100%
    assert data["prob_cut"] == 0.0
    assert data["prob_hike"] == 20.7
    assert data["decision"] == "maintain"
    assert "anchor_gap_bp" not in data


def test_no_anchor_at_all_skips_zq_result() -> None:
    data = _get_fedwatch({"ZQV26.CBT": 96.115}, None)
    assert data["source"] == "fallback"


def test_anchor_gap_reported_when_contract_r1_deviates_from_effr() -> None:
    # 合約反推 r1 ≈ 3.8786，EFFR 刻意給 3.50 → 差 > 10bp
    data = _get_fedwatch({"ZQV26.CBT": 96.115, "ZQX26.CBT": 96.055}, (3.50, 3.25, 3.50))
    assert data["source"] == _ZQ_SOURCE
    assert data["prob_hike"] == 26.6  # 機率仍由合約決定
    assert data["anchor_gap_bp"] == round((3.8786 - 3.50) * 100.0, 1)


def _mock_response(payload: Any) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_fetch_effr_parses_nyfed_payload() -> None:
    payload = {
        "refRates": [
            {
                "effectiveDate": "2026-10-15",
                "type": "EFFR",
                "percentRate": 3.88,
                "targetRateFrom": 3.75,
                "targetRateTo": 4.00,
            }
        ]
    }
    with patch("httpx.get", return_value=_mock_response(payload)):
        assert _fetch_effr() == (3.88, 3.75, 4.00)


def test_fetch_effr_malformed_returns_none() -> None:
    payloads: list[dict[str, Any]] = [
        {},
        {"refRates": []},
        {"refRates": [{"percentRate": 3.88}]},
        {"refRates": [{"percentRate": "x", "targetRateFrom": 3.75, "targetRateTo": 4}]},
        {
            "refRates": [
                {
                    "percentRate": float("nan"),
                    "targetRateFrom": 3.75,
                    "targetRateTo": 4.0,
                }
            ]
        },
    ]
    for payload in payloads:
        with patch("httpx.get", return_value=_mock_response(payload)):
            assert _fetch_effr() is None


def test_fetch_effr_network_error_returns_none() -> None:
    with patch("httpx.get", side_effect=httpx.ConnectError("boom")):
        assert _fetch_effr() is None


def test_today_et_and_fedwatch_today_use_new_york_date_across_utc_midnight() -> None:
    """UTC 已跨至隔日凌晨時，_today_et 與 _fedwatch_today 仍應回傳美東當地日期。"""
    cases = [
        (datetime(2026, 10, 12, 1, 30, tzinfo=timezone.utc), date(2026, 10, 11)),
        (datetime(2026, 1, 15, 4, 30, tzinfo=timezone.utc), date(2026, 1, 14)),
    ]
    for utc_moment, expected_et_date in cases:

        class _FakeDatetime:
            @staticmethod
            def now(tz: ZoneInfo | None = None) -> datetime:
                assert tz is not None and tz.key == "America/New_York"
                return utc_moment.astimezone(tz)

        with patch("local_api.macro.datetime", _FakeDatetime):
            assert _today_et() == expected_et_date
            assert _fedwatch_today() == expected_et_date


def _history_factory(frames: dict[str, "pd.DataFrame"], periods: list[str]) -> Any:
    def mock_ticker(sym: str) -> MagicMock:
        t = MagicMock()

        def history(period: str) -> "pd.DataFrame":
            periods.append(period)
            # 實況：CBOT 期貨的 range=5d 回傳 0 根 K 棒
            if period == "5d":
                return pd.DataFrame()
            return frames.get(sym, pd.DataFrame())

        t.history.side_effect = history
        return t

    return mock_ticker


def _bars(rows: list[tuple[str, float]]) -> "pd.DataFrame":
    return pd.DataFrame(
        {"Close": [price for _, price in rows]},
        index=pd.DatetimeIndex([day for day, _ in rows], tz="America/Chicago"),
    )


def _get_fedwatch_from_frames(
    frames: dict[str, "pd.DataFrame"],
    periods: list[str],
    today: date = date(2026, 10, 16),
    requested: list[str] | None = None,
) -> dict[str, Any]:
    factory = _history_factory(frames, periods)

    def mock_ticker(sym: str) -> MagicMock:
        if requested is not None:
            requested.append(sym)
        ticker: MagicMock = factory(sym)
        return ticker

    with (
        patch("yfinance.Ticker", side_effect=mock_ticker),
        patch("local_api.macro._fetch_effr", return_value=(3.88, 3.75, 4.00)),
        patch("local_api.macro._fedwatch_today", return_value=today),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
    data: dict[str, Any] = response.json()["data"]
    return data


def test_zq_history_uses_1mo_and_takes_last_close() -> None:
    periods: list[str] = []
    frames = {
        "ZQV26.CBT": _bars([("2026-09-20", 90.0), ("2026-10-15", 96.115)]),
        # NaN 尾根不得被當成收盤價
        "ZQX26.CBT": _bars([("2026-10-15", 96.055), ("2026-10-16", float("nan"))]),
    }
    data = _get_fedwatch_from_frames(frames, periods)
    assert data["source"] == _ZQ_SOURCE
    assert data["futures_price"] == 96.115
    assert data["prob_hike"] == 26.6
    assert set(periods) == {"1mo"}


def test_zq_bar_older_than_7_days_is_treated_as_missing() -> None:
    frames = {"ZQV26.CBT": _bars([("2026-10-08", 96.115)])}  # 距 10/16 共 8 天
    assert _get_fedwatch_from_frames(frames, [])["source"] == "fallback"

    frames = {"ZQV26.CBT": _bars([("2026-10-09", 96.115)])}  # 剛好 7 天仍可用
    assert _get_fedwatch_from_frames(frames, [])["source"] == _ZQ_SOURCE


@pytest.mark.parametrize(
    "meeting_bars", [None, [("2026-12-15", 95.835)]], ids=["missing", "stale"]
)
def test_zq_unusable_meeting_contract_never_uses_continuous_symbol(
    meeting_bars: list[tuple[str, float]] | None,
) -> None:
    frames = {
        "ZQ=F": _bars([("2026-12-30", 95.645)]),
        "ZQG27.CBT": _bars([("2026-12-30", 95.645)]),
    }
    if meeting_bars is not None:
        frames["ZQF27.CBT"] = _bars(meeting_bars)
    requested: list[str] = []
    data = _get_fedwatch_from_frames(
        frames, [], today=date(2026, 12, 30), requested=requested
    )
    assert data["source"] == "fallback"
    assert "ZQ=F" not in requested


@pytest.mark.parametrize(
    "today,meeting_day,adjacent_day,expected",
    [
        # 10/28 會議的相鄰腳是 11 月合約
        ("2026-10-16", "2026-10-15", "2026-10-14", _ZQ_SOURCE),  # 差 1 營業日
        ("2026-10-19", "2026-10-19", "2026-10-16", _ZQ_SOURCE),  # 週五→週一
        ("2026-10-19", "2026-10-19", "2026-10-15", "fallback"),  # 週四→週一
        ("2026-10-16", "2026-10-13", "2026-10-15", "fallback"),  # 會議腳較舊
    ],
)
def test_zq_legs_must_be_within_one_business_day(
    today: str, meeting_day: str, adjacent_day: str, expected: str
) -> None:
    frames = {
        "ZQV26.CBT": _bars([(meeting_day, 96.115)]),
        "ZQX26.CBT": _bars([(adjacent_day, 96.055)]),
    }
    data = _get_fedwatch_from_frames(frames, [], today=date.fromisoformat(today))
    assert data["source"] == expected


def test_zq_expired_adjacent_contract_skips_leg_sync_check() -> None:
    # 3/17 會議的前月 2 月合約已到期，最後一根停在 2/26（最終結算價）
    frames = {
        "ZQG27.CBT": _bars([("2027-02-26", 95.86)]),
        "ZQH27.CBT": _bars([("2027-03-03", 95.82)]),
    }
    data = _get_fedwatch_from_frames(frames, [], today=date(2027, 3, 3))
    assert data["source"] == _ZQ_SOURCE
    # r1 取自 2 月結算價 4.14（對 EFFR 3.88 差 26bp），不是退回 EFFR
    assert data["anchor_gap_bp"] == 26.0
