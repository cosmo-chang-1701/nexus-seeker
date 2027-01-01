"""期權鏈含缺值／非有限值時的即時 IV 計算防護。"""

import contextlib
import logging
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from market_analysis.sentiment.cache import _iv_cache
from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics
from market_time import ny_tz

_IVM = "market_analysis.sentiment.iv_metrics"
_NAN = float("nan")
_INF = float("inf")
_FIRST = "2099-06-19"
_SECOND = "2099-06-26"


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    _iv_cache.clear()
    yield
    _iv_cache.clear()


@contextlib.contextmanager
def _env(
    expiries: list[str], chains: dict[str, Any], confirmed_none: bool = False
) -> Iterator[AsyncMock]:
    """盤中環境：固定現價與各到期日期權鏈；回傳 save_historical_iv 的 mock。"""

    async def _chain(symbol: str, expiry: str, *a: Any, **k: Any) -> Any:
        chain = chains.get(expiry)
        if isinstance(chain, Exception):
            raise chain
        return chain

    save_iv = AsyncMock()
    mds = f"{_IVM}.market_data_service"
    with (
        patch(f"{_IVM}.is_market_open", return_value=True),
        patch(f"{mds}.get_quote", new_callable=AsyncMock, return_value={"c": 100.0}),
        patch(
            f"{mds}.get_all_option_expiries",
            new_callable=AsyncMock,
            return_value=expiries,
        ),
        patch(f"{mds}.get_option_chain", side_effect=_chain),
        patch(
            f"{mds}.get_history_df",
            new_callable=AsyncMock,
            return_value=pd.DataFrame(),
        ),
        patch(f"{mds}.is_confirmed_no_options", return_value=confirmed_none),
        patch(
            f"{_IVM}._calculate_straddle_implied_em",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            f"{_IVM}._calculate_iv_term_structure",
            new_callable=AsyncMock,
            return_value=("正常", None),
        ),
        patch(f"{_IVM}.get_last_stored_iv", return_value=0.4),
        patch(f"{_IVM}.save_historical_iv", save_iv),
        patch("database.cache.get_kv_cache_with_age", return_value=(None, None)),
        patch("database.cache.save_kv_cache", new_callable=AsyncMock),
    ):
        yield save_iv


def _chain_of(rows: list[dict[str, Any]]) -> Any:
    chain = MagicMock()
    # object 欄位保留 None，不讓 pandas 轉成 NaN
    chain.calls = pd.DataFrame(rows, dtype=object)
    chain.puts = pd.DataFrame()
    return chain


def _row(
    iv: Any = 0.3, strike: Any = 100.0, oi: Any = 0.0, volume: Any = 0.0
) -> dict[str, Any]:
    return {
        "impliedVolatility": iv,
        "strike": strike,
        "openInterest": oi,
        "volume": volume,
    }


def _miss_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "即時 IV 不可用" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_missing_oi_volume_counted_as_zero() -> None:
    chain = _chain_of(
        [
            _row(iv=0.2, oi=_NAN, volume=9.0),
            _row(iv=0.4, oi=29.0, volume=None),
            _row(iv=0.6, oi=None, volume=_NAN),
        ]
    )
    with _env([_FIRST], {_FIRST: chain}):
        result = await fetch_and_calculate_iv_metrics("NANOI")
    assert result.iv_source == "LIVE_IV"
    expected = (0.2 * 10 + 0.4 * 30 + 0.6 * 1) / 41
    assert result.current_iv == pytest.approx(expected)


@pytest.mark.asyncio
async def test_negative_and_infinite_oi_volume_counted_as_zero() -> None:
    chain = _chain_of(
        [
            _row(iv=0.2, oi=-50.0, volume=9.0),
            _row(iv=0.4, oi=29.0, volume=_INF),
            _row(iv=0.6, oi=_INF, volume=-3.0),
            _row(iv=0.8, oi=-_INF, volume=-_INF),
        ]
    )
    with _env([_FIRST], {_FIRST: chain}):
        result = await fetch_and_calculate_iv_metrics("NEGOI")
    assert result.iv_source == "LIVE_IV"
    expected = (0.2 * 10 + 0.4 * 30 + 0.6 * 1 + 0.8 * 1) / 42
    assert result.current_iv == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["iv", "strike"])
@pytest.mark.parametrize("bad", [None, _NAN, _INF, pd.NA])
async def test_bad_row_is_skipped(field: str, bad: Any) -> None:
    bad_row = _row(iv=0.9, oi=1000.0)
    bad_row["impliedVolatility" if field == "iv" else "strike"] = bad
    chain = _chain_of([bad_row, _row(iv=0.3)])
    with _env([_FIRST], {_FIRST: chain}):
        result = await fetch_and_calculate_iv_metrics("BADROW")
    assert result.iv_source == "LIVE_IV"
    assert result.current_iv == pytest.approx(0.3)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, _INF])
async def test_second_expiry_used_when_first_has_no_valid_contract(bad: Any) -> None:
    chains = {
        _FIRST: _chain_of([_row(iv=bad), _row(iv=_NAN)]),
        _SECOND: _chain_of([_row(iv=0.35)]),
    }
    with _env([_FIRST, _SECOND], chains):
        result = await fetch_and_calculate_iv_metrics("SECOND")
    assert result.iv_source == "LIVE_IV"
    assert result.current_iv == pytest.approx(0.35)
    assert result.current_iv_expiry == _SECOND
    expected_dte = (date.fromisoformat(_SECOND) - datetime.now(ny_tz).date()).days
    assert result.current_iv_dte == expected_dte


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, _INF])
async def test_both_invalid_falls_back_without_expiry_label(
    bad: Any, caplog: pytest.LogCaptureFixture
) -> None:
    chains = {
        _FIRST: _chain_of([_row(iv=bad)]),
        _SECOND: _chain_of([_row(iv=bad)]),
    }
    with _env([_FIRST, _SECOND], chains) as save_iv:
        result = await fetch_and_calculate_iv_metrics("BOTHBAD")
    assert result.iv_source == "STORED_IV"
    assert result.current_iv_expiry is None
    assert result.current_iv_dte is None
    save_iv.assert_not_called()
    messages = _miss_warnings(caplog)
    assert len(messages) == 1
    assert "BOTHBAD" in messages[0] and "無有效合約" in messages[0]


@pytest.mark.asyncio
async def test_chain_fetch_error_falls_back_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chains = {_FIRST: RuntimeError("期權鏈抓取失敗")}
    with _env([_FIRST], chains) as save_iv:
        result = await fetch_and_calculate_iv_metrics("CHAINERR")
    assert result.iv_source == "STORED_IV"
    assert result.current_iv_expiry is None
    assert result.current_iv_dte is None
    save_iv.assert_not_called()
    assert any(
        r.levelno == logging.WARNING
        and "CHAINERR" in r.getMessage()
        and "期權鏈抓取失敗" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expiries,chains,reasons",
    [
        ([], {}, ["無到期日"]),
        ([_FIRST, _SECOND], {}, ["無期權鏈"]),
        ([_FIRST], {_FIRST: _chain_of([_row(iv=None)])}, ["無有效合約"]),
        (
            [_FIRST, _SECOND],
            {_SECOND: _chain_of([_row(iv=None)])},
            ["無期權鏈", "無有效合約"],
        ),
    ],
)
async def test_single_warning_with_reason(
    expiries: list[str],
    chains: dict[str, Any],
    reasons: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _env(expiries, chains):
        await fetch_and_calculate_iv_metrics("WARN")
    messages = _miss_warnings(caplog)
    assert len(messages) == 1
    assert messages[0] == f"[WARN] 即時 IV 不可用，原因：{'、'.join(reasons)}"


@pytest.mark.asyncio
async def test_confirmed_no_options_logs_debug_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=_IVM)
    with _env([], {}, confirmed_none=True):
        await fetch_and_calculate_iv_metrics("NOOPT")
    assert _miss_warnings(caplog) == []
    assert any(
        r.levelno == logging.DEBUG and "無到期日" in r.getMessage()
        for r in caplog.records
    )
