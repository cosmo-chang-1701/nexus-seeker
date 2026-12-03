"""pin_noise.py 單元測試；所有 Yahoo 呼叫一律 mock。"""

import asyncio
import os
import tempfile
from datetime import date, datetime, timezone, tzinfo
from typing import Any, Generator, Optional
from zoneinfo import ZoneInfo

import pytest

import database
import gex_scraper
import pin_noise
import scheduler

NY = ZoneInfo("America/New_York")
THU = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
TODAY = THU.date()
WEEKLY = "2026-12-04"
MID = "2026-12-11"
MONTHLY = "2026-12-18"
LISTED = [WEEKLY, MID, MONTHLY]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setattr(database, "DB_PATH", path)
    database.init_db()
    monkeypatch.setattr(pin_noise, "_last_attempt_ts", {})
    monkeypatch.setattr(pin_noise, "_round_count", 0)
    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: True)

    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(pin_noise.asyncio, "sleep", _no_sleep)
    yield
    try:
        os.remove(path)
    except OSError:
        pass


def _call(strike: float, oi: Any, iv: Any = 0.4) -> dict[str, Any]:
    return {"strike": strike, "openInterest": oi, "impliedVolatility": iv}


def _chain(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"calls": list(rows), "puts": []}


def _compute(
    chains: dict[str, Optional[dict[str, Any]]], call_wall: float = 110.0
) -> dict[str, Any]:
    return pin_noise.compute_pin_noise(
        spot=100.0,
        call_wall=call_wall,
        chains=chains,
        expiries_in_range=list(chains),
        weekly=[WEEKLY],
        monthly=MONTHLY,
        today=TODAY,
        as_of_utc="2026-12-03T16:00:00Z",
    )


class _Fetches:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        expiries: list[str],
        chain: Optional[dict[str, Any]] = None,
    ) -> None:
        self.expiry_calls: list[str] = []
        self.chain_calls: list[str] = []
        payload = chain if chain is not None else _chain(_call(110.0, 100))

        async def _expiries(symbol: str) -> tuple[Any, list[str]]:
            self.expiry_calls.append(symbol)
            return object(), expiries

        async def _chain_dict(ticker: Any, expiry: str) -> dict[str, Any]:
            self.chain_calls.append(expiry)
            return payload

        monkeypatch.setattr(pin_noise, "_fetch_expiries", _expiries)
        monkeypatch.setattr(pin_noise, "_fetch_chain", _chain_dict)


async def _refresh(
    symbol: str = "AAPL", now_et: Optional[datetime] = THU
) -> Optional[dict[str, Any]]:
    return await pin_noise.maybe_refresh_pin_noise(symbol, 100.0, 110.0, now_et=now_et)


def test_shares_weekly_600_of_1000() -> None:
    result = _compute(
        {WEEKLY: _chain(_call(110.0, 600)), MONTHLY: _chain(_call(110.0, 400))}
    )
    assert result["complete"] is True
    assert result["weekly_call_oi"] == 600
    assert result["total_call_oi"] == 1000
    assert result["weekly_oi_share"] == pytest.approx(0.6)
    assert 0 < result["weekly_gex_share"] < 1
    assert result["weekly_dte"] == [1]


def test_ex_weekly_wall_is_argmax_non_weekly_above_spot() -> None:
    result = _compute(
        {
            WEEKLY: _chain(_call(105.0, 100000)),
            MID: _chain(_call(99.0, 9000), _call(115.0, 500)),
            MONTHLY: _chain(_call(110.0, 100), _call(115.0, 500)),
        }
    )
    assert result["ex_weekly_call_wall"] == 115.0


def test_ex_weekly_none_when_no_positive_candidate() -> None:
    result = _compute(
        {WEEKLY: _chain(_call(110.0, 600)), MONTHLY: _chain(_call(100.0, 400))}
    )
    assert result["complete"] is True
    assert result["ex_weekly_call_wall"] is None


def test_monthly_third_friday_detection() -> None:
    in_range, weekly, monthly = pin_noise.select_expiries(LISTED, date(2026, 12, 3))
    assert monthly == "2026-12-18"
    assert weekly == [WEEKLY]
    assert in_range == LISTED


def test_monthly_thursday_when_friday_missing() -> None:
    _, _, monthly = pin_noise.select_expiries(
        [WEEKLY, MID, "2026-12-17", "2026-12-24"], date(2026, 12, 3)
    )
    assert monthly == "2026-12-17"


async def test_range_over_6_expiries_incomplete_no_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expiries = [f"2026-12-{d:02d}" for d in (4, 7, 9, 11, 14, 16, 18)]
    fetches = _Fetches(monkeypatch, expiries)
    result = await _refresh()
    assert result is not None
    assert result["complete"] is False
    assert result["total_call_oi"] is None
    assert result["monthly_expiry"] == MONTHLY
    # 本次 refresh 僅一次請求（到期日清單）
    assert fetches.expiry_calls == ["AAPL"]
    assert fetches.chain_calls == []


async def test_chain_fetch_failure_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    _Fetches(monkeypatch, LISTED)

    async def _boom(ticker: Any, expiry: str) -> dict[str, Any]:
        raise RuntimeError("429")

    monkeypatch.setattr(pin_noise, "_fetch_chain", _boom)
    result = await _refresh()
    assert result is not None
    assert result["complete"] is False
    assert result["weekly_oi_share"] is None
    row = database.get_gex_snapshot("AAPL")
    assert row is not None and row["pin_noise"] == result


def test_nan_oi_and_iv_handled() -> None:
    nan = float("nan")
    result = _compute(
        {
            WEEKLY: _chain(_call(110.0, 600, nan), _call(110.0, nan)),
            MONTHLY: _chain(_call(110.0, 400), _call(nan, 5), _call(110.0, None)),
        }
    )
    assert result["complete"] is True
    assert result["total_call_oi"] == 1000
    assert result["weekly_call_gex"] > 0


@pytest.mark.parametrize(
    "other_ivs, expected", [([0.5, 0.7], 0.6), ([None, 0.001], 0.30)]
)
def test_iv_fallback_median_then_030(
    other_ivs: list[Optional[float]], expected: float
) -> None:
    rows = [_call(110.0, 10, None)] + [_call(111.0, 10, iv) for iv in other_ivs]
    contracts = pin_noise._call_contracts(_chain(*rows), 100.0, 8)
    assert contracts is not None
    assert contracts[0]["iv"] == pytest.approx(expected)


async def test_dte_uses_et_date_not_host_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: Optional[tzinfo] = None) -> "_Frozen":
            utc = cls(2026, 12, 5, 3, 0, tzinfo=timezone.utc)
            return utc.astimezone(tz)

    monkeypatch.setattr(gex_scraper, "datetime", _Frozen)
    _Fetches(monkeypatch, LISTED)
    result = await _refresh(now_et=None)
    assert result is not None
    assert result["as_of_et_date"] == "2026-12-04"
    assert result["weekly_dte"] == [0]


@pytest.mark.parametrize("day", [30, 1, 2])  # 週一、週二、週三
async def test_skip_on_monday_to_wednesday_no_requests(
    monkeypatch: pytest.MonkeyPatch, day: int
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    now = datetime(2026, 11 if day == 30 else 12, day, 11, 0, tzinfo=NY)
    assert await _refresh(now_et=now) is None
    assert fetches.expiry_calls == [] and fetches.chain_calls == []


async def test_skip_outside_market_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: False)
    assert await _refresh() is None
    assert fetches.expiry_calls == [] and fetches.chain_calls == []


async def test_skip_when_nearest_dte_gt_2_fetches_only_expiry_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetches = _Fetches(monkeypatch, [MID, MONTHLY])
    assert await _refresh() is None
    # 第一次 refresh：一次請求（到期日清單），零次鏈
    assert len(fetches.expiry_calls) == 1 and len(fetches.chain_calls) == 0
    assert await _refresh() is None  # 嘗試時間已記錄，零請求
    assert len(fetches.expiry_calls) == 1 and len(fetches.chain_calls) == 0


async def test_min_interval_30min_per_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    clock = [1000.0]
    monkeypatch.setattr(pin_noise.time, "monotonic", lambda: clock[0])

    async def _fail(symbol: str) -> tuple[Any, list[str]]:
        fetches.expiry_calls.append(symbol)
        raise RuntimeError("down")

    monkeypatch.setattr(pin_noise, "_fetch_expiries", _fail)
    first = await _refresh()
    assert first is not None and first["complete"] is False
    clock[0] += 1799
    assert await _refresh() is None  # 失敗也計入間隔
    clock[0] += 1
    assert await _refresh() is not None
    assert len(fetches.expiry_calls) == 2


async def test_round_budget_4_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    await asyncio.gather(*(_refresh(s) for s in ("A", "B", "C", "D", "E")))
    assert len(fetches.expiry_calls) == 4
    pin_noise.reset_round_budget()
    assert await _refresh("E") is not None


async def test_single_ticker_for_all_chains(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[str] = []
    chain_requests: list[str] = []
    option_list_reads: list[bool] = []

    class _Calls:
        def to_dict(self, orient: str) -> list[dict[str, Any]]:
            return [_call(110.0, 100)]

    class _Chain:
        calls = _Calls()

    class _Ticker:
        def __init__(self, symbol: str) -> None:
            created.append(symbol)

        @property
        def options(self) -> tuple[str, ...]:
            option_list_reads.append(True)
            return tuple(LISTED)

        def option_chain(self, expiry: str) -> _Chain:
            chain_requests.append(expiry)
            return _Chain()

    monkeypatch.setattr(pin_noise.yf, "Ticker", _Ticker)
    result = await _refresh()
    assert result is not None and result["complete"] is True
    assert created == ["AAPL"]
    assert len(option_list_reads) == 1
    assert chain_requests == LISTED


def test_init_db_upgrades_old_schema_pin_noise_none() -> None:
    conn = database._get_connection()
    try:
        conn.execute("ALTER TABLE gex_snapshot DROP COLUMN pin_noise_json")
        conn.execute(
            "INSERT INTO gex_snapshot (symbol, spot, gex_profile_json) "
            "VALUES ('AAPL', 100.0, '{}')"
        )
        conn.commit()
    finally:
        conn.close()
    database.init_db()
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["pin_noise"] is None
    assert database.save_pin_noise("AAPL", {"schema": 1}) == 1
