"""Long Call 資料轉接。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from services import long_call_inputs_service as svc

TODAY = date(2026, 12, 18)
NAN = float("nan")
MOD = "services.long_call_inputs_service"


def _expiry(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


# ── 泥淖 ─────────────────────────────────────────────────────────────────
def test_swamp_found_and_absent() -> None:
    profile = {"90": -9e6, "110": -6e6, "120": -8e6}
    assert svc.classify_overhead_swamp(profile, 100.0, True) == (True, 120.0)
    assert svc.classify_overhead_swamp({"110": 1.0}, 100.0, True) == (False, None)


@pytest.mark.parametrize(
    "profile,spot,fresh",
    [
        ({}, 100.0, True),
        (None, 100.0, True),
        ({"110": -6e6}, None, True),
        ({"110": -6e6}, 0.0, True),
        ({"110": -6e6}, 100.0, False),
        ({"110": -6e6}, 100.0, None),
        ({"90": -6e6}, 100.0, True),
        ({"110": NAN}, 100.0, True),
        ({"110": -6e6}, NAN, True),
        ({"110": None}, 100.0, True),
        ({"abc": -6e6}, 100.0, True),
    ],
)
def test_swamp_unknown(profile: Any, spot: Any, fresh: Any) -> None:
    assert svc.classify_overhead_swamp(profile, spot, fresh) == (None, None)


# ── IVR ──────────────────────────────────────────────────────────────────
async def _ivr(**mock: Any) -> Any:
    with patch(
        f"{MOD}.SentimentEngine.fetch_and_calculate_iv_metrics",
        new=AsyncMock(**mock),
    ):
        return await svc.load_ivr("ABC")


def _metrics(ivr: Any, source: str = "LIVE_IV") -> SimpleNamespace:
    return SimpleNamespace(iv_rank=ivr, iv_source=source)


async def test_ivr_live() -> None:
    assert await _ivr(return_value=_metrics(0.0)) == 0.0
    assert await _ivr(return_value=_metrics(42.5)) == 42.5


@pytest.mark.parametrize(
    "value",
    [
        None,
        _metrics(None),
        _metrics(NAN),
        _metrics(101.0),
        _metrics(30.0, "STORED_IV"),
    ],
)
async def test_ivr_missing(value: Any) -> None:
    assert await _ivr(return_value=value) is None


async def test_ivr_exception() -> None:
    assert await _ivr(side_effect=RuntimeError("boom")) is None


# ── 日線動能 ─────────────────────────────────────────────────────────────
def _frame(n: int = 80) -> pd.DataFrame:
    close = [100.0 + i * 0.5 + math.sin(i / 3.0) for i in range(n)]
    return pd.DataFrame(
        {
            "Close": close,
            "High": [c + 1 for c in close],
            "Low": [c - 1 for c in close],
        },
        index=pd.date_range("2026-01-01", periods=n),
    )


async def _momentum(**mock: Any) -> Any:
    with patch(f"{MOD}.load_validated_daily_frame", new=AsyncMock(**mock)):
        return await svc.load_daily_momentum_pair("ABC", TODAY)


async def test_momentum_pair() -> None:
    frame = _frame()
    series = svc.compute_psq_series(frame)
    assert series is not None
    pair = await _momentum(return_value=frame)
    assert pair == (
        series["momentum_value"].iloc[-1],
        series["momentum_value"].iloc[-2],
    )
    assert pair.d == series["momentum_value"].iloc[-1]


@pytest.mark.parametrize("frame", [None, _frame(10), _frame(20)])
async def test_momentum_missing(frame: Any) -> None:
    assert await _momentum(return_value=frame) == (None, None)


@pytest.mark.parametrize("column", ["High", "Low", "Close"])
async def test_momentum_nan(column: str) -> None:
    frame = _frame()
    frame.iloc[-1, frame.columns.get_loc(column)] = NAN
    assert await _momentum(return_value=frame) == (None, None)


async def test_momentum_exception() -> None:
    assert await _momentum(side_effect=RuntimeError("boom")) == (None, None)
    assert await _momentum(return_value=_frame().drop(columns="High")) == (None, None)


# ── 候選合約 ─────────────────────────────────────────────────────────────
def _chain(*rows: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(calls=pd.DataFrame(list(rows)), puts=pd.DataFrame())


async def _candidates(
    expiries: Any,
    chain: Any = None,
    *,
    confirmed: bool = False,
    spot: float = 100.0,
    chain_error: Exception | None = None,
) -> Any:
    mds = f"{MOD}.market_data_service"
    with (
        patch(f"{mds}.get_all_option_expiries", new=AsyncMock(return_value=expiries)),
        patch(f"{mds}.is_confirmed_no_options", return_value=confirmed),
        patch(
            f"{mds}.get_option_chain",
            new=AsyncMock(return_value=chain, side_effect=chain_error),
        ),
    ):
        return await svc.load_entry_candidates("ABC", spot, TODAY)


async def test_candidates_dte_window_and_delta() -> None:
    chain = _chain(
        {"strike": 100.0, "impliedVolatility": 0.4, "bid": 4.0, "ask": 4.2},
        {"strike": 110.0, "delta": 0.33, "bid": NAN, "ask": None},
    )
    expiries = [_expiry(d) for d in (59, 60, 120, 121)]
    result = await _candidates(expiries, chain)
    assert result is not None
    assert [(c.expiry - TODAY).days for c in result] == [60, 60, 120, 120]
    assert result[0].delta is not None and 0.4 < result[0].delta < 0.7
    assert result[1].delta == 0.33
    assert result[1].bid is None and result[1].ask is None


async def test_candidates_delta_unknown_when_iv_missing() -> None:
    chain = _chain({"strike": 100.0, "impliedVolatility": NAN, "bid": 1.0})
    result = await _candidates([_expiry(90)], chain)
    assert result is not None and result[0].delta is None and result[0].ask is None


async def test_candidates_none_exist() -> None:
    assert await _candidates([], confirmed=True) == ()
    assert await _candidates([_expiry(10)]) == ()


@pytest.mark.parametrize(
    "expiries,chain",
    [
        ([], None),
        ([_expiry(90)], None),
        ([_expiry(90)], _chain()),
        ([_expiry(90)], _chain({"strike": NAN})),
        (["bad-date"], None),
    ],
)
async def test_candidates_unreadable(expiries: list[str], chain: Any) -> None:
    assert await _candidates(expiries, chain) is None


async def test_candidates_nan_spot_and_exception() -> None:
    assert await _candidates([_expiry(90)], spot=NAN) is None
    assert await _candidates([_expiry(90)], chain_error=RuntimeError("boom")) is None


# ── 合約現值 ─────────────────────────────────────────────────────────────
async def _mark(
    bid: float, ask: float, entry: Any = 10.0, error: Exception | None = None
) -> Any:
    chain = _chain({"strike": 100.0, "bid": bid, "ask": ask})
    with patch(
        "market_analysis.portfolio.get_option_chain",
        new=AsyncMock(return_value=chain, side_effect=error),
    ):
        return await svc.load_contract_mark("ABC", TODAY, 100.0, entry)


async def test_mark_mid() -> None:
    assert await _mark(4.0, 6.0) == 5.0
    assert await _mark(4.0, 6.0, entry=None) == 5.0


async def test_mark_zero_bid_hard_stop_only() -> None:
    assert await _mark(0.0, 5.5) == 5.5  # ask 虧 45%
    assert await _mark(0.0, 6.0) == 6.0  # 恰為 -40%
    assert await _mark(0.0, 8.0) is None  # ask 只虧 20%


@pytest.mark.parametrize(
    "bid,ask,entry",
    [(0.0, 0.0, 10.0), (0.0, 5.0, None), (0.0, 5.0, 0.0), (6.0, 4.0, 10.0)],
)
async def test_mark_missing(bid: float, ask: float, entry: Any) -> None:
    assert await _mark(bid, ask, entry) is None


async def test_mark_nan_and_exception() -> None:
    assert await _mark(NAN, NAN) is None
    assert await _mark(0.0, 5.0, entry=NAN) is None
    assert await _mark(4.0, 6.0, error=RuntimeError("boom")) is None
    with patch(
        f"{MOD}.get_option_chain_quote",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        assert await svc.load_contract_mark("ABC", TODAY, 100.0, 10.0) is None
    assert await svc.load_contract_mark("ABC", TODAY, NAN, 10.0) is None


# ── 持倉分組 ─────────────────────────────────────────────────────────────
def _row(**kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "user_id": 1,
        "symbol": "abc",
        "opt_type": "call",
        "strike": 100.0,
        "expiry": _expiry(90),
        "entry_price": 5.0,
        "quantity": 1,
    }
    row.update(kw)
    return row


def test_group_weighted_average_and_totals() -> None:
    result = svc.group_long_calls(
        [
            _row(),
            _row(entry_price=8.0, quantity=2),
            _row(strike=110.0, category="HEDGE"),
            _row(strike=120.0, quantity=-1),
            _row(symbol="XYZ", quantity=-1, category="HEDGE"),
            _row(opt_type="put", quantity=None),
            _row(quantity=0),
            _row(user_id=2, entry_price=1.0, category="SPECULATIVE"),
        ]
    )
    book = result.books[1]
    assert len(book.positions) == 1
    assert book.positions[0].symbol == "ABC"
    assert book.positions[0].contracts == 3
    assert book.positions[0].entry_premium == 7.0
    assert book.short_call_symbols == {"ABC", "XYZ"}
    assert (book.total_premium_usd, book.contract_count) == (2100.0, 1)
    assert result.books[2].total_premium_usd == 100.0
    assert result.orphan_rows == ()


@pytest.mark.parametrize(
    "bad",
    [
        {"entry_price": None},
        {"entry_price": NAN},
        {"strike": NAN},
        {"quantity": None},
        {"quantity": NAN},
        {"quantity": 1.5},
        {"expiry": "soon"},
        {"opt_type": None},
        {"symbol": ""},
    ],
)
def test_group_unparsed_row_makes_totals_unknown(bad: dict[str, Any]) -> None:
    result = svc.group_long_calls([_row(), _row(**bad), _row(user_id=2)])
    book = result.books[1]
    assert len(book.unparsed_rows) == 1 and len(book.positions) == 1
    assert book.total_premium_usd is None and book.contract_count is None
    assert result.books[2].contract_count == 1


def test_group_unpadded_expiry_parses_and_merges() -> None:
    result = svc.group_long_calls(
        [_row(expiry="2027-1-5"), _row(expiry="2027-01-05", entry_price=7.0)]
    )
    book = result.books[1]
    assert book.unparsed_rows == ()
    assert len(book.positions) == 1
    assert book.positions[0].expiry == date(2027, 1, 5)
    assert book.positions[0].contracts == 2
    assert book.positions[0].entry_premium == 6.0
    assert book.contract_count == 1


def test_group_orphan_row_makes_all_totals_unknown() -> None:
    result = svc.group_long_calls([_row(), _row(user_id=None), "junk"])
    assert len(result.orphan_rows) == 2
    assert result.books[1].total_premium_usd is None


def test_group_exception_is_not_empty() -> None:
    def _rows() -> Iterator[dict[str, Any]]:
        yield _row()
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        svc.group_long_calls(_rows())


# ── 失效線 ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "flip,structure,spot,expected",
    [
        (95.0, 90.0, 100.0, (95.0, "FLIP")),
        (105.0, 90.0, 100.0, (90.0, "STRUCTURE")),
        (None, 90.0, 100.0, (90.0, "STRUCTURE")),
        (NAN, 90.0, 100.0, (90.0, "STRUCTURE")),
        (0.0, 0.0, 100.0, (None, None)),
        (None, None, 100.0, (None, None)),
        (100.0, 101.0, 100.0, (None, None)),
        (95.0, 90.0, None, (None, None)),
        (95.0, 90.0, NAN, (None, None)),
        ("95", object(), 100.0, (None, None)),
    ],
)
def test_resolve_invalidation(
    flip: Any, structure: Any, spot: Any, expected: tuple[Any, Any]
) -> None:
    assert svc.resolve_invalidation(flip, structure, spot) == expected


_MID = {"source": "MID", "bid": 4.0, "ask": 6.0, "mid": 5.0}
_SNAP = {"source": "MID", "bid": 6.0, "ask": 8.0, "mid": 7.0}
_NONE = {"source": "MISSING"}


async def _mark_with(*outcomes: Any, budget: float = 5.0) -> tuple[Any, list[bool]]:
    """依序回放各次報價；"hang" 代表不回應。回傳（現值, 各次 force_live）。"""
    calls: list[bool] = []
    replies = list(outcomes)

    async def _quote(*_: Any, force_live: bool = False) -> Any:
        calls.append(force_live)
        reply = replies.pop(0)
        if reply == "hang":
            await asyncio.sleep(60)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with patch(f"{MOD}.get_option_chain_quote", _quote):
        mark = await svc.load_contract_mark("ABC", TODAY, 100.0, 10.0, budget)
    return mark, calls


@pytest.mark.asyncio
async def test_contract_mark_uses_live_quote_without_fallback() -> None:
    assert await _mark_with(_MID) == (5.0, [True])


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [_NONE, RuntimeError("edge")])
async def test_contract_mark_falls_back_when_live_unusable(live: Any) -> None:
    assert await _mark_with(live, _SNAP) == (7.0, [True, False])


@pytest.mark.asyncio
async def test_contract_mark_live_timeout_leaves_room_for_fallback() -> None:
    assert await _mark_with("hang", _SNAP, budget=0.2) == (7.0, [True, False])


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [_NONE, "hang"])
async def test_contract_mark_absent_only_when_both_fail(fallback: Any) -> None:
    assert await _mark_with(_NONE, fallback, budget=0.2) == (None, [True, False])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live",
    [
        {"source": "ASK_HALF", "bid": 0.0, "ask": 9.0, "mid": 4.5},
        {"source": "MID", "bid": 6.0, "ask": 4.0, "mid": 5.0},
    ],
)
async def test_contract_mark_answered_live_quote_never_falls_back(live: Any) -> None:
    assert await _mark_with(live, _SNAP) == (None, [True])
