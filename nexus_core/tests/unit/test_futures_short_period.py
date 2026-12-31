"""期貨短 range 與 FedWatch 靜態備援的回歸測試（不連網）。

- Yahoo 對期貨（`=F`）的 range=1d／2d／5d 回傳 0 根 K 棒，core 改抓 1mo 再裁回。
- edge 回傳 `source="fallback"` 是寫死的 50/50，core 必須視為更新失敗。
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from market_analysis.wti_analysis import previous_session_close
from services.calendar_service import calendar_service


def _daily(n: int) -> pd.DataFrame:
    index = pd.bdate_range("2026-12-01", periods=n, tz="America/New_York")
    values = [70.0 + i for i in range(n)]
    return pd.DataFrame(
        {
            "Open": values,
            "High": values,
            "Low": values,
            "Close": values,
            "Volume": [1] * n,
        },
        index=index,
    )


def _ticker(symbol: str) -> MagicMock:
    t = MagicMock()
    t.ticker = symbol
    return t


@pytest.mark.asyncio
@pytest.mark.parametrize("period,sessions", [("1d", 1), ("2d", 2), ("5d", 5)])
async def test_futures_short_period_fetches_1mo_and_trims(
    period: str, sessions: int
) -> None:
    from services.market_data_service import _safe_yf_history

    frame = _daily(22)
    with patch(
        "services.market_data_service.quote._fetch_history_via_edge",
        new_callable=AsyncMock,
        return_value=frame,
    ) as mock_edge:
        df = await _safe_yf_history(_ticker("CL=F"), period=period)

    assert mock_edge.await_args is not None
    assert mock_edge.await_args.kwargs["period"] == "1mo"
    assert df is not None
    pd.testing.assert_frame_equal(df, frame.iloc[-sessions:])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "symbol,period", [("SPY", "5d"), ("^VIX", "5d"), ("CL=F", "1y")]
)
async def test_non_futures_and_long_periods_are_unchanged(
    symbol: str, period: str
) -> None:
    from services.market_data_service import _safe_yf_history

    frame = _daily(22)
    with patch(
        "services.market_data_service.quote._fetch_history_via_edge",
        new_callable=AsyncMock,
        return_value=frame,
    ) as mock_edge:
        df = await _safe_yf_history(_ticker(symbol), period=period)

    assert mock_edge.await_args is not None
    assert mock_edge.await_args.kwargs["period"] == period
    assert df is not None
    assert len(df) == 22


@pytest.mark.asyncio
async def test_futures_intraday_trim_keeps_previous_session_boundary() -> None:
    from services.market_data_service import _safe_yf_history

    # 10 個 Globex 交易日：09:00–16:30 與 18:00 重開
    stamps: list[pd.Timestamp] = []
    for day in pd.bdate_range("2026-12-07", periods=10):
        for hhmm in ("09:00", "16:30", "18:00"):
            stamps.append(pd.Timestamp(f"{day.date()} {hhmm}", tz="America/New_York"))
    values = [float(i + 1) for i in range(len(stamps))]
    frame = pd.DataFrame({"Close": values}, index=pd.DatetimeIndex(stamps))

    with patch(
        "services.market_data_service.quote._fetch_history_via_edge",
        new_callable=AsyncMock,
        return_value=frame,
    ):
        df = await _safe_yf_history(_ticker("CL=F"), period="5d", interval="30m")

    assert df is not None
    assert len(df) == 15
    assert previous_session_close(df) == previous_session_close(frame) == 29.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "period,first_kept,prev_close_at",
    [
        # 2 個日曆日期只剩週日晚間與週一，週五不在框內
        ("2d", "2026-12-20 18:00", None),
        ("5d", "2026-12-16 09:00", "2026-12-18 16:30"),
    ],
)
async def test_futures_intraday_trim_counts_calendar_dates_across_weekend(
    period: str, first_kept: str, prev_close_at: str | None
) -> None:
    from services.market_data_service import _safe_yf_history

    stamps = [
        f"2026-12-{day} {hhmm}"
        for day in (14, 15, 16, 17)
        for hhmm in ("09:00", "16:30", "18:00")
    ] + [
        "2026-12-18 09:00",  # 週五
        "2026-12-18 16:30",
        "2026-12-20 18:00",  # 週日晚間重開
        "2026-12-20 18:30",
        "2026-12-21 09:00",  # 週一
    ]
    index = pd.DatetimeIndex(stamps).tz_localize("America/New_York")
    frame = pd.DataFrame(
        {"Close": [float(i + 1) for i in range(len(stamps))]}, index=index
    )

    with patch(
        "services.market_data_service.quote._fetch_history_via_edge",
        new_callable=AsyncMock,
        return_value=frame,
    ):
        df = await _safe_yf_history(_ticker("CL=F"), period=period, interval="30m")

    assert df is not None
    assert df.index[0] == pd.Timestamp(first_kept, tz="America/New_York")
    expected = (
        None if prev_close_at is None else float(frame.loc[prev_close_at, "Close"])
    )
    assert previous_session_close(df) == expected


@pytest.mark.asyncio
async def test_futures_quote_uses_last_two_daily_bars() -> None:
    from services.market_data_service import get_yfinance_quote

    frame = _daily(22)

    async def fake_edge(symbol: str, *, period: str, **_: Any) -> pd.DataFrame:
        # 實況：期貨的 range=5d 是空的
        return frame if period == "1mo" else pd.DataFrame()

    with (
        patch(
            "services.market_data_service.quote._fetch_history_via_edge",
            side_effect=fake_edge,
        ),
        patch("yfinance.Ticker", side_effect=_ticker),
    ):
        quote = await get_yfinance_quote("CL=F")

    assert quote["c"] == frame["Close"].iloc[-1]
    assert quote["pc"] == frame["Close"].iloc[-2]


_STATIC_DETAILS = {
    "probability": 0.5,
    "prob_maintain": 50.0,
    "prob_hike": 0.0,
    "prob_cut": 50.0,
    "decision": "maintain",
    "source": "fallback",
}


def _fallback_response() -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "success", "data": dict(_STATIC_DETAILS)}
    return resp


async def _run_update(
    stored: dict[str, Any], response: MagicMock | None = None
) -> tuple[bool, dict[str, Any], AsyncMock]:
    import config

    saved: dict[str, Any] = {}

    async def fake_save(key: str, value: Any) -> bool:
        saved[key] = value
        return True

    with (
        patch.object(config, "TUNNEL_URL", "http://mock-tunnel"),
        patch("httpx.AsyncClient.get", return_value=response or _fallback_response()),
        patch("database.cache.save_kv_cache", side_effect=fake_save),
        patch("database.cache.get_kv_cache", side_effect=stored.get),
        patch(
            "database.connection.execute_write_async", new_callable=AsyncMock
        ) as mock_write,
    ):
        ok = await calendar_service.update_fedwatch_probability()
    return ok, saved, mock_write


@pytest.mark.asyncio
async def test_fallback_payload_is_a_failed_update() -> None:
    real = json.dumps({"source": "CME 30-Day Fed Funds Futures (ZQ)"})
    ok, saved, mock_write = await _run_update({"macro_fedwatch_details": real})

    assert ok is False
    # 只標記失敗：上次的真實值與決議事件列都不動
    assert saved == {"macro_fedwatch_is_fallback": 1}
    mock_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_update_purges_persisted_static_fallback() -> None:
    ok, saved, mock_write = await _run_update(
        {"macro_fedwatch_details": json.dumps(_STATIC_DETAILS)}
    )

    assert ok is False
    assert saved == {
        "macro_fedwatch_probability": None,
        "macro_fedwatch_details": None,
        "macro_fedwatch_is_fallback": 1,
    }
    mock_write.assert_awaited_once()
    assert mock_write.await_args is not None
    assert "fedwatch_probability = NULL" in mock_write.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probability",
    [{}, {"probability": None}, {"probability": "n/a"}, {"probability": "nan"}]
    + [{"probability": float("inf")}],
    ids=["missing", "none", "text", "nan", "inf"],
)
async def test_missing_or_non_finite_probability_is_a_failed_update(
    probability: dict[str, Any],
) -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "status": "success",
        "data": {"source": "CME 30-Day Fed Funds Futures (ZQ)", **probability},
    }
    ok, saved, mock_write = await _run_update({}, resp)

    assert ok is False
    assert saved == {"macro_fedwatch_is_fallback": 1}
    mock_write.assert_not_awaited()


def test_persisted_static_fallback_reads_as_no_data() -> None:
    stored: dict[str, Any] = {
        "macro_fedwatch_is_fallback": 0,
        "macro_fedwatch_details": json.dumps(_STATIC_DETAILS),
    }
    with (
        patch("database.cache.get_kv_cache", side_effect=stored.get),
        patch(
            "database.cache.get_fedwatch_probability_fresh", return_value=(0.5, False)
        ),
    ):
        assert calendar_service.get_latest_fedwatch_info() == (None, True, {}, False)


def test_previous_real_value_survives_failed_update_as_estimate() -> None:
    stored: dict[str, Any] = {
        "macro_fedwatch_is_fallback": 1,
        "macro_fedwatch_details": json.dumps(
            {"source": "CME 30-Day Fed Funds Futures (ZQ)", "prob_hike": 27.7}
        ),
    }
    with (
        patch("database.cache.get_kv_cache", side_effect=stored.get),
        patch(
            "database.cache.get_fedwatch_probability_fresh",
            return_value=(0.6385, False),
        ),
    ):
        prob, is_fallback, details, is_stale = (
            calendar_service.get_latest_fedwatch_info()
        )

    assert (prob, is_fallback, is_stale) == (0.6385, True, False)
    assert details["source"] == "fallback"
    assert details["prob_hike"] == 27.7
    assert details["prob_maintain"] == 72.3


@pytest.mark.asyncio
async def test_purge_nulls_persisted_decision_row_probability(db_conn: Any) -> None:
    from database.calendar_cache import replace_macro_month_events

    month = "2033-03"
    replace_macro_month_events(
        month,
        [
            {
                "event": "聯準會利率決策",
                "time": "2033-03-16T18:00:00Z",
                "impact": "high",
                "country": "US",
                "fedwatch_probability": 0.5,
            }
        ],
    )

    def _row() -> Any:
        return db_conn.execute(
            "SELECT fedwatch_probability FROM economic_calendar_events "
            "WHERE month_key = ?",
            (month,),
        ).fetchone()[0]

    assert _row() == 0.5
    stored = {"macro_fedwatch_details": json.dumps(_STATIC_DETAILS)}
    try:
        with (
            patch("database.cache.get_kv_cache", side_effect=stored.get),
            patch("database.cache.save_kv_cache", new_callable=AsyncMock),
        ):
            await calendar_service._mark_fedwatch_update_failed()
        assert _row() is None
    finally:
        replace_macro_month_events(month, [])
