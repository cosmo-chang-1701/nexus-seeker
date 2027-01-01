"""VIX 單次抓取失敗的重試（含重試冷卻）與 /x 總經補抓。"""

import asyncio
import time
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from market_analysis.risk_engine import build_macro_context, optimize_position_risk
from services import market_data_service
from services.market_data_service import fundamentals
from services.market_data_service.caches import (
    _quote_cache,
    drop_failed_quote_cache,
    invalidate_quote_cache,
)
from tests.unit.network_guard import NetworkGuard
from tests.unit.test_symbol_deep_dive_sibling_cancel import (
    _DD,
    _MARKET,
    _MODULE,
    _Blocker,
    _drain,
    _leftover,
    _patched,
)

# 被測程式有缺陷（卡住）時的保險上限；正常情況全程在記憶體內瞬間完成。
_TIMEOUT_S = 0.8
_OK_QUOTE = {"c": 21.0, "pc": 20.0}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    guard = NetworkGuard()
    guard.install(monkeypatch)
    invalidate_quote_cache("^VIX")
    monkeypatch.setattr(fundamentals, "_vix_retry_last_at", None)
    monkeypatch.setattr(
        f"{_MARKET}.is_yahoo_rate_limited", MagicMock(return_value=False)
    )
    monkeypatch.setattr(f"{_MODULE}._GAP_RETRY_POLL_S", 0.001)
    monkeypatch.setattr(f"{_MODULE}._GAP_RETRY_DRAIN_MAX_WAIT_S", 0.02)
    gate = MagicMock()
    gate.queue_depth.return_value = 0
    monkeypatch.setattr(f"{_MODULE}.get_gate", MagicMock(return_value=gate))
    yield
    invalidate_quote_cache("^VIX")
    guard.assert_clean()


def _yf(monkeypatch: pytest.MonkeyPatch, *results: Any) -> AsyncMock:
    """只替換底層 yfinance 報價；`get_quote` 與其快取走真實實作。"""
    mock = AsyncMock(side_effect=list(results))
    monkeypatch.setattr(f"{_MARKET}.get_yfinance_quote", mock)
    return mock


# ---------------------------------------------------------------------- 共用層重試


@pytest.mark.asyncio
async def test_retry_refetches_instead_of_reading_failed_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yf = _yf(monkeypatch, {}, _OK_QUOTE)

    assert await fundamentals._vix_quote_snapshot() == (21.0, 0.05)
    assert yf.await_count == 2


@pytest.mark.asyncio
async def test_retry_after_underlying_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yf = _yf(monkeypatch, RuntimeError("逾時"), _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() == 21.0
    assert yf.await_count == 2


@pytest.mark.asyncio
async def test_cached_failure_is_refetched(monkeypatch: pytest.MonkeyPatch) -> None:
    _quote_cache["^VIX"] = ({}, time.time() + 15)
    yf = _yf(monkeypatch, _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() == 21.0
    assert yf.await_count == 1


@pytest.mark.asyncio
async def test_second_failure_within_cooldown_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yf = _yf(monkeypatch, {}, {}, _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() is None
    assert yf.await_count == 2
    # 冷卻中：不清快取（沿用失敗快取）、不重試。
    assert await fundamentals.get_vix_spot_strict() is None
    assert yf.await_count == 2
    assert "^VIX" in _quote_cache


@pytest.mark.asyncio
async def test_retry_allowed_again_after_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fundamentals,
        "_vix_retry_last_at",
        time.monotonic() - fundamentals._VIX_RETRY_COOLDOWN_S,
    )
    yf = _yf(monkeypatch, {}, _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() == 21.0
    assert yf.await_count == 2


@pytest.mark.asyncio
async def test_both_fail_stays_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    yf = _yf(monkeypatch, {}, {})
    monkeypatch.setattr(
        f"{_MARKET}.get_history_df", AsyncMock(return_value=pd.DataFrame())
    )

    macro = await fundamentals.get_macro_environment()

    assert yf.await_count == 2
    assert macro["vix"] is None and macro["vix_change"] is None
    macro_data = build_macro_context(macro)
    assert macro_data is None
    result = optimize_position_risk(
        current_delta=0.0,
        unit_weighted_delta=10.0,
        user_capital=100_000.0,
        spy_price=500.0,
        stock_iv=0.4,
        strategy="STO_PUT",
        macro_data=macro_data,
        vix_unknown=True,
    )
    assert result.suggested_contracts == 0


@pytest.mark.asyncio
async def test_first_success_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    yf = _yf(monkeypatch, _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() == 21.0
    assert yf.await_count == 1
    assert fundamentals._vix_retry_last_at is None


@pytest.mark.asyncio
async def test_rate_limited_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"{_MARKET}.is_yahoo_rate_limited", MagicMock(return_value=True)
    )
    yf = _yf(monkeypatch, {}, _OK_QUOTE)

    assert await fundamentals.get_vix_spot_strict() is None
    assert yf.await_count == 1
    assert "^VIX" in _quote_cache


@pytest.mark.parametrize(
    ("cached", "kept"), [({}, False), ({"c": 0.0}, False), (_OK_QUOTE, True)]
)
def test_drop_failed_quote_cache_keeps_valid_quotes(
    cached: dict[str, float], kept: bool
) -> None:
    for key in ("^VIX", "^VIX__ext"):
        _quote_cache[key] = (cached, time.time() + 15)

    drop_failed_quote_cache("^VIX")

    assert ("^VIX" in _quote_cache) is kept
    assert ("^VIX__ext" in _quote_cache) is kept


@pytest.mark.asyncio
async def test_retry_adopts_quote_cached_by_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次嘗試失敗後、重試前別人寫入成功值：直接採用，不再打底層。"""
    yf = _yf(monkeypatch, {})
    real_attempt = fundamentals._vix_quote_attempt
    written: list[bool] = []

    async def _attempt() -> tuple[float | None, float | None]:
        result = await real_attempt()
        if not written:
            written.append(True)
            _quote_cache["^VIX"] = (_OK_QUOTE, time.time() + 15)
        return result

    monkeypatch.setattr(fundamentals, "_vix_quote_attempt", _attempt)

    assert await fundamentals.get_vix_spot_strict() == 21.0
    assert yf.await_count == 1


# ------------------------------------------------------------------------ /x 補抓

_FIRST = {"vix": None, "oil": 70.0, "vix_change": None}


async def _fetch_x(macro: AsyncMock) -> dict[str, Any]:
    with _patched(macro=macro, squeeze=AsyncMock(return_value=None)):
        async with asyncio.timeout(_TIMEOUT_S):
            return await _DD()._fetch_single_symbol_data_raw("NVDA")


@pytest.mark.asyncio
async def test_x_refills_vix_and_keeps_oil() -> None:
    macro = AsyncMock(
        side_effect=[_FIRST, {"vix": 19.0, "oil": None, "vix_change": 0.01}]
    )

    raw = await _fetch_x(macro)

    assert raw["macro_raw"] == {"vix": 19.0, "oil": 70.0, "vix_change": 0.01}
    assert raw["fetch_gaps"] == {}
    assert macro.await_count == 2


@pytest.mark.asyncio
async def test_x_refill_really_refetches_within_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """總經走真實實作：首輪含共用層重試皆失敗，15 秒內補抓仍打到底層。"""
    yf = _yf(monkeypatch, {}, {}, _OK_QUOTE)
    real_get_quote = market_data_service.get_quote

    async def _quote(symbol: str, *args: Any, **kwargs: Any) -> Any:
        if symbol == "^VIX":
            return await real_get_quote(symbol, *args, **kwargs)
        return {"c": 120.0}

    with _patched(
        macro=market_data_service.get_macro_environment,
        quote=_quote,
        squeeze=AsyncMock(return_value=None),
    ):
        async with asyncio.timeout(_TIMEOUT_S):
            raw = await _DD()._fetch_single_symbol_data_raw("NVDA")

    assert yf.await_count == 3
    assert raw["macro_raw"]["vix"] == 21.0
    assert raw["macro_raw"]["vix_change"] == 0.05


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [_FIRST, RuntimeError("補抓失敗")])
async def test_x_refill_failure_keeps_page(second: Any) -> None:
    macro = AsyncMock(side_effect=[_FIRST, second])

    raw = await _fetch_x(macro)

    assert raw["macro_raw"] == _FIRST
    assert raw["quote"] == {"c": 120.0}
    assert raw["fetch_gaps"] == {}
    assert macro.await_count == 2


@pytest.mark.asyncio
async def test_x_normal_vix_fetches_macro_once() -> None:
    macro = AsyncMock(return_value={"vix": 15.0, "oil": 70.0, "vix_change": 0.0})

    await _fetch_x(macro)

    assert macro.await_count == 1


@pytest.mark.asyncio
async def test_x_no_refill_when_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        market_data_service, "is_yahoo_rate_limited", MagicMock(return_value=True)
    )
    macro = AsyncMock(return_value=_FIRST)

    raw = await _fetch_x(macro)

    assert raw["macro_raw"] == _FIRST
    assert macro.await_count == 1


@pytest.mark.asyncio
async def test_x_no_refill_when_queue_never_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = MagicMock()
    gate.queue_depth.return_value = 3
    monkeypatch.setattr(f"{_MODULE}.get_gate", MagicMock(return_value=gate))
    macro = AsyncMock(return_value=_FIRST)

    raw = await _fetch_x(macro)

    assert raw["macro_raw"] == _FIRST
    assert macro.await_count == 1


@pytest.mark.asyncio
async def test_x_refill_adopts_quote_cached_by_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首輪失敗後、/x 補抓前別人寫入成功值：補抓直接採用，不再打底層。"""
    yf = _yf(monkeypatch, {}, {})
    real_get_quote = market_data_service.get_quote

    def _depth(*args: Any) -> int:
        _quote_cache["^VIX"] = (_OK_QUOTE, time.time() + 15)
        return 0

    gate = MagicMock()
    gate.queue_depth.side_effect = _depth
    monkeypatch.setattr(f"{_MODULE}.get_gate", MagicMock(return_value=gate))

    async def _quote(symbol: str, *args: Any, **kwargs: Any) -> Any:
        if symbol == "^VIX":
            return await real_get_quote(symbol, *args, **kwargs)
        return {"c": 120.0}

    with _patched(
        macro=market_data_service.get_macro_environment,
        quote=_quote,
        squeeze=AsyncMock(return_value=None),
    ):
        async with asyncio.timeout(_TIMEOUT_S):
            raw = await _DD()._fetch_single_symbol_data_raw("NVDA")

    assert yf.await_count == 2
    assert raw["macro_raw"]["vix"] == 21.0


@pytest.mark.asyncio
async def test_x_cancel_during_vix_refill_leaves_no_tasks() -> None:
    blocker = _Blocker()
    calls: list[int] = []

    async def _macro(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            return _FIRST
        return await blocker()

    before = asyncio.all_tasks()
    try:
        with _patched(macro=_macro, squeeze=AsyncMock(return_value=None)):
            outer = asyncio.create_task(_DD()._fetch_single_symbol_data_raw("NVDA"))
            async with asyncio.timeout(_TIMEOUT_S):
                await blocker.started.wait()
            outer.cancel()
            done, _ = await asyncio.wait({outer}, timeout=_TIMEOUT_S)

            assert outer in done and outer.cancelled()
            assert blocker.cancelled
            assert not _leftover(before), f"仍有殘留任務: {_leftover(before)}"
    finally:
        await _drain(before)
