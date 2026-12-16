"""pin_noise.py 單元測試；所有 Yahoo 呼叫一律 mock。"""

import asyncio
import os
import tempfile
from datetime import date, datetime, timezone, tzinfo
from typing import Any, Generator, Optional
from zoneinfo import ZoneInfo

import pandas as pd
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
    monkeypatch.setattr(pin_noise, "_last_call_wall", {})
    monkeypatch.setattr(pin_noise, "_round_count", 0)
    monkeypatch.setattr(pin_noise, "_non_priority_used", 0)
    monkeypatch.setattr(pin_noise, "_pending_non_priority", 0)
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

        async def _initial(
            symbol: str,
        ) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
            self.expiry_calls.append(symbol)
            nearest: Optional[dict[str, Any]] = None
            if expiries:
                nearest = {
                    "expiry": expiries[0],
                    "calls": list(payload.get("calls", [])),
                    "puts": list(payload.get("puts", [])),
                }
            return object(), expiries, nearest

        async def _chain_dict(ticker: Any, expiry: str) -> dict[str, Any]:
            self.chain_calls.append(expiry)
            return payload

        monkeypatch.setattr(pin_noise, "_fetch_initial", _initial)
        monkeypatch.setattr(pin_noise, "_fetch_chain", _chain_dict)


async def _refresh(
    symbol: str = "AAPL",
    now_et: Optional[datetime] = THU,
    call_wall: float = 110.0,
    out_nearest_chain: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    return await pin_noise.maybe_refresh_pin_noise(
        symbol,
        100.0,
        call_wall,
        now_et=now_et,
        out_nearest_chain=out_nearest_chain,
    )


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


@pytest.mark.parametrize("day", [5, 6])  # 週六、週日
async def test_skip_on_weekend_no_requests(
    monkeypatch: pytest.MonkeyPatch, day: int
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    now = datetime(2026, 12, day, 11, 0, tzinfo=NY)
    assert await _refresh(now_et=now) is None
    assert fetches.expiry_calls == [] and fetches.chain_calls == []


async def test_skip_outside_market_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    monkeypatch.setattr(scheduler, "_is_us_market_hours", lambda: False)
    assert await _refresh() is None
    assert fetches.expiry_calls == [] and fetches.chain_calls == []


def _chains_by_expiry(
    monkeypatch: pytest.MonkeyPatch, chains: dict[str, dict[str, Any]]
) -> list[str]:
    """到期日清單即 chains 的鍵；回傳另行發出請求的到期日。"""
    requested: list[str] = []
    expiries = list(chains)

    async def _initial(
        symbol: str,
    ) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
        return object(), expiries, {"expiry": expiries[0], **chains[expiries[0]]}

    async def _chain_dict(ticker: Any, expiry: str) -> dict[str, Any]:
        requested.append(expiry)
        return chains[expiry]

    monkeypatch.setattr(pin_noise, "_fetch_initial", _initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _chain_dict)
    return requested


async def test_monday_without_immediate_expiry_writes_ex_weekly_wall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    requested = _chains_by_expiry(
        monkeypatch,
        {
            MID: _chain(_call(105.0, 5000)),  # DTE 4
            MONTHLY: _chain(_call(110.0, 100)),
        },
    )
    monday = datetime(2026, 12, 7, 11, 0, tzinfo=NY)
    result = await _refresh(now_et=monday)
    assert result is not None
    assert result["schema"] == 1
    assert result["complete"] is False
    assert result["ex_weekly_ready"] is True
    assert result["ex_weekly_call_wall"] == 105.0
    assert result["weekly_expiries"] == []
    for field in (
        "weekly_call_oi",
        "total_call_oi",
        "weekly_call_gex",
        "total_call_gex",
        "weekly_oi_share",
        "weekly_gex_share",
    ):
        assert result[field] is None
    assert requested == [MONTHLY]
    assert pin_noise._round_count == 1
    assert pin_noise._non_priority_used == 1
    row = database.get_gex_snapshot("AAPL")
    assert row is not None and row["pin_noise"] == result
    # 仍受每檔間隔節流
    assert await _refresh(now_et=monday) is None
    assert requested == [MONTHLY]


async def test_wednesday_dte2_complete_excludes_immediate_from_ex_wall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _chains_by_expiry(
        monkeypatch,
        {
            WEEKLY: _chain(_call(105.0, 100000), _call(110.0, 600)),
            MONTHLY: _chain(_call(110.0, 100), _call(115.0, 5000)),
        },
    )
    result = await _refresh(now_et=datetime(2026, 12, 2, 11, 0, tzinfo=NY))
    assert result is not None
    assert result["weekly_dte"] == [2]
    assert result["complete"] is True
    assert result["ex_weekly_ready"] is True
    assert result["ex_weekly_call_wall"] == 115.0


@pytest.mark.parametrize("expiries", [LISTED, [MID, MONTHLY]])
async def test_chain_fetch_failure_not_ex_weekly_ready(
    monkeypatch: pytest.MonkeyPatch, expiries: list[str]
) -> None:
    _Fetches(monkeypatch, expiries)

    async def _none(ticker: Any, expiry: str) -> None:
        return None

    monkeypatch.setattr(pin_noise, "_fetch_chain", _none)
    result = await _refresh()
    assert result is not None
    assert result["complete"] is False
    assert result["ex_weekly_ready"] is False
    assert result["ex_weekly_call_wall"] is None
    assert pin_noise._round_count == 1


async def test_min_interval_20min_per_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert pin_noise.PIN_NOISE_MIN_INTERVAL_SECONDS == 1200
    assert pin_noise.PIN_NOISE_MIN_INTERVAL_SECONDS < 25 * 60
    fetches = _Fetches(monkeypatch, LISTED)
    clock = [1000.0]
    monkeypatch.setattr(pin_noise.time, "monotonic", lambda: clock[0])

    async def _fail(symbol: str) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
        fetches.expiry_calls.append(symbol)
        raise RuntimeError("down")

    monkeypatch.setattr(pin_noise, "_fetch_initial", _fail)
    first = await _refresh()
    assert first is not None and first["complete"] is False
    clock[0] += 1199
    assert await _refresh() is None  # 失敗也計入間隔
    clock[0] += 1
    assert await _refresh() is not None
    assert len(fetches.expiry_calls) == 2


async def test_call_wall_change_bypasses_interval_throttle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    clock = [1000.0]
    monkeypatch.setattr(pin_noise.time, "monotonic", lambda: clock[0])

    first = await _refresh(call_wall=110.0)
    assert first is not None and first["complete"] is True
    assert len(fetches.expiry_calls) == 1

    clock[0] += 300
    # CallWall 未變動（含誤差容許範圍內）時仍受 20 分鐘節流
    assert await _refresh(call_wall=110.0) is None
    assert await _refresh(call_wall=110.0 + 1e-8) is None
    assert len(fetches.expiry_calls) == 1

    # CallWall 移動超過 _STRIKE_TOLERANCE 時繞過間隔節流立即重抓
    moved = await _refresh(call_wall=115.0)
    assert moved is not None and moved["call_wall"] == 115.0
    assert len(fetches.expiry_calls) == 2

    # 新牆位記錄後，未再移動且仍在 20 分鐘內時恢復節流
    clock[0] += 300
    assert await _refresh(call_wall=115.0) is None
    assert len(fetches.expiry_calls) == 2


async def test_round_budget_4_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    await asyncio.gather(*(_refresh(s) for s in ("A", "B", "C", "D", "E")))
    assert len(fetches.expiry_calls) == 4
    pin_noise.reset_round_budget()
    assert await _refresh("E") is not None


async def test_round_budget_reserves_slot_for_pending_non_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    pin_noise.reset_round_budget(pending_non_priority=1)

    for sym in ("P1", "P2", "P3"):
        res = await pin_noise.maybe_refresh_pin_noise(
            sym, 100.0, 110.0, now_et=THU, is_priority=True
        )
        assert res is not None and res["complete"] is True

    # 保留 1 個名額給尚未判定的非優先標的，第 4 檔持倉應被擋下
    assert (
        await pin_noise.maybe_refresh_pin_noise(
            "P4", 100.0, 110.0, now_et=THU, is_priority=True
        )
        is None
    )
    n1 = await pin_noise.maybe_refresh_pin_noise(
        "N1", 100.0, 110.0, now_et=THU, is_priority=False
    )
    assert n1 is not None and n1["complete"] is True
    assert len(fetches.expiry_calls) == 4


async def test_round_budget_releases_reservation_when_non_priority_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetches = _Fetches(monkeypatch, LISTED)
    pin_noise.reset_round_budget(pending_non_priority=1)

    for sym in ("P1", "P2", "P3"):
        assert (
            await pin_noise.maybe_refresh_pin_noise(
                sym, 100.0, 110.0, now_et=THU, is_priority=True
            )
            is not None
        )
    # 非優先標的因參數無效提前退出，會釋放保留名額供後續持倉使用
    assert (
        await pin_noise.maybe_refresh_pin_noise(
            "N1", 0.0, 110.0, now_et=THU, is_priority=False
        )
        is None
    )
    assert pin_noise._pending_non_priority == 0
    assert (
        await pin_noise.maybe_refresh_pin_noise(
            "P4", 100.0, 110.0, now_et=THU, is_priority=True
        )
        is not None
    )
    assert len(fetches.expiry_calls) == 4


async def test_round_budget_refunded_without_weekly_and_monthly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _initial(
        symbol: str,
    ) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
        expiries = [MID] if symbol.startswith("NW") else LISTED
        return (
            object(),
            expiries,
            {"expiry": expiries[0], "calls": [_call(110.0, 100)], "puts": []},
        )

    chain_calls: list[tuple[str, str]] = []

    async def _chain_dict(ticker: Any, expiry: str) -> dict[str, Any]:
        chain_calls.append((str(ticker), expiry))
        return _chain(_call(110.0, 100))

    monkeypatch.setattr(pin_noise, "_fetch_initial", _initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _chain_dict)

    for sym in ("NW1", "NW2"):
        res = await _refresh(sym)
        assert res is not None
        assert res["complete"] is False and res["ex_weekly_ready"] is False
    assert chain_calls == []
    assert pin_noise._round_count == 0
    assert pin_noise._non_priority_used == 0
    for sym in ("A", "B", "C", "D"):
        res = await _refresh(sym)
        assert res is not None and res["complete"] is True
    assert await _refresh("E") is None


async def test_round_budget_refunded_on_over_6_expiries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    many = [f"2026-12-{d:02d}" for d in (4, 7, 9, 11, 14, 16, 18)]

    async def _initial(
        symbol: str,
    ) -> tuple[Any, list[str], Optional[dict[str, Any]]]:
        expiries = many if symbol.startswith("MANY") else LISTED
        return (
            object(),
            expiries,
            {"expiry": expiries[0], "calls": [_call(110.0, 100)], "puts": []},
        )

    async def _chain_dict(ticker: Any, expiry: str) -> dict[str, Any]:
        return _chain(_call(110.0, 100))

    monkeypatch.setattr(pin_noise, "_fetch_initial", _initial)
    monkeypatch.setattr(pin_noise, "_fetch_chain", _chain_dict)

    r1 = await _refresh("MANY1")
    r2 = await _refresh("MANY2")
    assert r1 is not None and r1["complete"] is False
    assert r1["ex_weekly_ready"] is False
    assert r2 is not None and r2["complete"] is False
    assert pin_noise._round_count == 0
    for sym in ("A", "B", "C", "D"):
        res = await _refresh(sym)
        assert res is not None and res["complete"] is True
    assert await _refresh("E") is None


async def test_single_ticker_for_all_chains_and_reuses_nearest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str] = []
    chain_requests: list[Optional[str]] = []
    option_list_reads: list[bool] = []

    calls_df = pd.DataFrame(
        [
            {
                "strike": 110.0,
                "openInterest": 100,
                "impliedVolatility": 0.4,
                "lastTradeDate": pd.Timestamp("2026-12-03 15:30:00Z"),
            }
        ]
    )
    puts_df = pd.DataFrame(
        [
            {
                "strike": 90.0,
                "openInterest": 50,
                "impliedVolatility": 0.4,
                "lastTradeDate": pd.Timestamp("2026-12-03 15:31:00Z"),
            }
        ]
    )

    class _Chain:
        def __init__(self) -> None:
            self.calls = calls_df
            self.puts = puts_df

    class _Ticker:
        def __init__(self, symbol: str) -> None:
            created.append(symbol)

        @property
        def options(self) -> tuple[str, ...]:
            option_list_reads.append(True)
            return tuple(LISTED)

        def option_chain(self, expiry: Optional[str] = None) -> _Chain:
            chain_requests.append(expiry)
            return _Chain()

    monkeypatch.setattr(pin_noise.yf, "Ticker", _Ticker)
    nearest_out: dict[str, Any] = {}
    result = await _refresh(out_nearest_chain=nearest_out)
    assert result is not None and result["complete"] is True
    assert created == ["AAPL"]
    assert len(option_list_reads) == 1
    # 僅以 option_chain() 抓一次最近到期日並複用，不再對 expiries[0] 打第二次請求
    assert chain_requests == [None, MID, MONTHLY]
    assert nearest_out["expiry"] == WEEKLY
    assert isinstance(nearest_out["calls"][0]["lastTradeDate"], str)
    assert isinstance(nearest_out["puts"][0]["lastTradeDate"], str)


def test_docstring_has_no_broken_wrap() -> None:
    assert pin_noise.__doc__ is not None
    assert "最多 6 個、\n" not in pin_noise.__doc__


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
