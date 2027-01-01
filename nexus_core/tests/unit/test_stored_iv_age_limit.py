"""已存 IV 的年齡上限、資料日期揭露，以及 IV Rank 母體只計即時 IV。"""

import contextlib
import logging
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import config
import market_time
from market_analysis.sentiment import history_storage, iv_metrics
from market_time import ny_tz

_SPOT = 100.0
_REAL_TRADING_DATES = market_time.get_recent_trading_dates


def _write_rows(symbol: str, rows: dict[str, float]) -> None:
    conn = sqlite3.connect(config.DB_NAME)
    try:
        conn.execute("DELETE FROM historical_iv WHERE symbol = ?", (symbol,))
        conn.executemany(
            "INSERT INTO historical_iv (symbol, iv, date) VALUES (?, ?, ?)",
            [(symbol, iv, day) for day, iv in rows.items()],
        )
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def _as_of(day: str) -> Iterator[None]:
    """以固定日期計算交易日清單（仍走真實 NYSE 行事曆）。"""
    fixed = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=ny_tz)

    def _dates(n: int, as_of: datetime | None = None) -> list[str]:
        return _REAL_TRADING_DATES(n, fixed)

    with patch("market_time.get_recent_trading_dates", side_effect=_dates):
        yield


def _today() -> datetime:
    return datetime.now(ny_tz)


def _day(offset: int) -> str:
    return (_today() - timedelta(days=offset)).strftime("%Y-%m-%d")


@contextlib.contextmanager
def _calendar_days_as_trading_days(*, today_is_trading: bool = True) -> Iterator[None]:
    """把日曆日當交易日，讓測試結果不隨執行日是否開市而改變。"""

    def _dates(n: int, as_of: datetime | None = None) -> list[str]:
        start = 0 if today_is_trading else 1
        return [_day(i) for i in range(start + n - 1, start - 1, -1)]

    with patch("market_time.get_recent_trading_dates", side_effect=_dates):
        yield


def _history_df() -> pd.DataFrame:
    prices = [_SPOT]
    for i in range(29):
        prices.append(prices[-1] * (1.02 if i % 2 == 0 else 0.98))
    return pd.DataFrame({"Close": prices})


@contextlib.contextmanager
def _env(
    *,
    market_open: bool = False,
    live_iv: float | None = None,
    history: pd.DataFrame | None = None,
) -> Iterator[None]:
    chain = None
    if live_iv is not None:
        chain = MagicMock()
        chain.calls = pd.DataFrame({"strike": [_SPOT], "impliedVolatility": [live_iv]})
        chain.puts = pd.DataFrame()
    df = history if history is not None else pd.DataFrame()

    async def _hist(symbol: str, period: str = "1y") -> pd.DataFrame:
        return df.copy()

    with patch.object(
        iv_metrics, "is_market_open", return_value=market_open
    ), patch.object(
        iv_metrics,
        "_calculate_straddle_implied_em",
        new_callable=AsyncMock,
        return_value=None,
    ), patch.object(
        iv_metrics,
        "_calculate_iv_term_structure",
        new_callable=AsyncMock,
        return_value=(None, None),
    ), patch.object(iv_metrics, "save_historical_iv", new_callable=AsyncMock), patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": _SPOT},
    ), patch("services.market_data_service.get_history_df", side_effect=_hist), patch(
        "services.market_data_service.get_all_option_expiries",
        new_callable=AsyncMock,
        return_value=["2099-06-19"],
    ), patch(
        "services.market_data_service.get_option_chain",
        new_callable=AsyncMock,
        return_value=chain,
    ), patch("database.calendar_cache.get_cached_earnings", return_value=None), patch(
        "database.calendar_cache.get_macro_events_between", return_value=[]
    ), patch("database.cache.get_kv_cache_with_age", return_value=(None, None)), patch(
        "database.cache.save_kv_cache", new_callable=AsyncMock
    ), patch.dict("market_analysis.sentiment.iv_metrics._iv_cache", clear=True):
        yield


# 2026-03-16 為週一：往前 5 個交易日是 03-09，第 6 個是 03-06（跨週末）。
@pytest.mark.parametrize(
    ("as_of", "stored_day", "usable"),
    [
        ("2026-03-16", "2026-03-09", True),
        ("2026-03-16", "2026-03-06", False),
        # 週六：最近交易日為 03-13，界線為其前 5 個交易日 03-06
        ("2026-03-14", "2026-03-06", True),
        ("2026-03-14", "2026-03-05", False),
    ],
)
def test_age_limit_boundary(as_of: str, stored_day: str, usable: bool) -> None:
    symbol = "AGE_BOUNDARY"
    _write_rows(symbol, {stored_day: 0.33})

    with _as_of(as_of):
        value = history_storage.get_last_stored_iv(symbol)
        stored = history_storage.get_last_stored_iv_with_date(symbol)

    assert value == (pytest.approx(0.33) if usable else None)
    assert (stored[1] if stored else None) == (stored_day if usable else None)


def test_unlimited_age_reads_old_value_and_invalid_value_is_absent() -> None:
    symbol = "AGE_UNLIMITED"
    _write_rows(symbol, {"2020-01-02": 0.42})

    assert history_storage.get_last_stored_iv(symbol) is None
    assert history_storage.get_last_stored_iv(
        symbol, max_age_trading_days=None
    ) == pytest.approx(0.42)

    _write_rows(symbol, {"2020-01-02": 0.0})
    assert history_storage.get_last_stored_iv(symbol, max_age_trading_days=None) is None


@pytest.mark.parametrize("bad_date", ["<MagicMock", "not-a-date", "2026/03/09", ""])
def test_malformed_date_is_absent(
    bad_date: str, caplog: pytest.LogCaptureFixture
) -> None:
    symbol = "AGE_BAD_DATE"
    _write_rows(symbol, {bad_date: 0.33})

    assert history_storage.get_last_stored_iv(symbol) is None
    assert history_storage.get_last_stored_iv_with_date(symbol) is None

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    expected = f"[{symbol}] 已存 IV 的資料日期格式錯誤，視為無值：{bad_date!r}"
    assert messages == [expected, expected]


@pytest.mark.asyncio
async def test_storage_self_healing_has_no_age_limit() -> None:
    symbol = "AGE_HEAL"
    _write_rows(symbol, {"2020-01-02": 0.37})

    resolved = await history_storage._resolve_iv_for_storage(symbol, None)

    assert resolved == pytest.approx(0.37)


@pytest.mark.asyncio
async def test_metrics_fresh_stored_iv_discloses_date() -> None:
    symbol = "AGE_FRESH"
    _write_rows(symbol, {_day(5): 0.45})

    with _calendar_days_as_trading_days(), _env():
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(symbol)

    assert metrics.iv_source == "STORED_IV"
    assert metrics.current_iv == pytest.approx(0.45)
    assert metrics.stored_iv_date == _day(5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_history", "source"), [(True, "HV_PROXY"), (False, "UNAVAILABLE")]
)
async def test_metrics_stale_stored_iv_falls_back(
    with_history: bool, source: str
) -> None:
    symbol = "AGE_STALE"
    _write_rows(symbol, {_day(6): 0.45})

    with _calendar_days_as_trading_days(), _env(
        history=_history_df() if with_history else None
    ):
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(symbol)

    assert metrics.iv_source == source
    assert metrics.stored_iv_date is None


@pytest.mark.asyncio
async def test_non_live_value_excluded_from_population() -> None:
    symbol = "AGE_POP_HV"
    # 全部超齡：現值走 HV 代理，且遠高於 DB 區間
    _write_rows(symbol, {_day(10): 0.10, _day(11): 0.20, _day(12): 0.15})

    with _calendar_days_as_trading_days(), _env(history=_history_df()):
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

    assert metrics.iv_source == "HV_PROXY"
    assert metrics.current_iv is not None and metrics.current_iv > 0.20
    assert metrics.iv_history_count == 3
    # 母體高點仍為 0.20：現值高於所有樣本，百分位 100、Rank 夾在 100
    assert metrics.iv_percentile == pytest.approx(100.0)
    assert metrics.iv_rank == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_non_live_with_empty_population_does_not_raise() -> None:
    symbol = "AGE_POP_EMPTY"
    _write_rows(symbol, {})

    with _calendar_days_as_trading_days(), _env(history=_history_df()):
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=0
        )

    assert metrics.iv_source == "HV_PROXY"
    assert metrics.iv_history_count == 0
    assert metrics.iv_rank is None
    assert metrics.iv_percentile is None


@pytest.mark.asyncio
async def test_live_value_counts_and_overrides_today_row() -> None:
    symbol = "AGE_POP_LIVE"
    _write_rows(symbol, {_day(0): 0.90, _day(1): 0.20, _day(2): 0.40})

    with _calendar_days_as_trading_days(), _env(market_open=True, live_iv=0.30):
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

    assert metrics.iv_source == "LIVE_IV"
    assert metrics.stored_iv_date is None
    assert metrics.iv_history_count == 3
    assert metrics.iv_rank == pytest.approx(50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("today_is_trading", "count"), [(True, 11), (False, 10)])
async def test_after_close_counts_today_row_once(
    today_is_trading: bool, count: int
) -> None:
    symbol = "AGE_POP_CLOSE"
    rows = {_day(i): 0.20 for i in range(1, 11)}
    rows[_day(0)] = 0.80
    _write_rows(symbol, rows)

    with _calendar_days_as_trading_days(today_is_trading=today_is_trading), _env():
        metrics = await iv_metrics.fetch_and_calculate_iv_metrics(
            symbol, min_history_records=1
        )

    assert metrics.iv_source == "STORED_IV"
    assert metrics.iv_history_count == count
    # 今天的列不進近 20 日均值
    assert metrics.iv_hist_mean_20d == pytest.approx(0.20)
