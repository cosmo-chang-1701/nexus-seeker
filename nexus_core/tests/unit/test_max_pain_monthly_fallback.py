"""只有月選的標的可取得 30 天內最近到期的 Max Pain；失敗結果不污染其他到期日列。全程離線。"""

import sqlite3
import tempfile
from datetime import date, timedelta
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import config
from database.core import run_migrations
from database.market_cache import get_market_cache, save_market_cache
from market_analysis.sentiment import max_pain as mp
from market_time import ny_tz
from services.single_flight import SingleFlightManager

# 固定「今日」：2027-03-08（週一），當週五 3/12 為正常交易日。
_TODAY = date(2027, 3, 8)
_NEAR = "2027-03-12"
_OTHER = "2027-03-19"


def _day(offset: int) -> str:
    return (_TODAY + timedelta(days=offset)).isoformat()


@pytest.mark.parametrize(
    ("expiries", "expected"),
    [
        ([_day(15)], (_day(15), True)),
        ([_day(30)], (_day(30), True)),
        ([_day(30), _day(22)], (_day(22), True)),
        ([_day(31)], (None, False)),
        ([_day(14), _day(22)], (_day(14), True)),
        ([_NEAR, _day(22)], (_NEAR, False)),
    ],
)
def test_pick_default_expiry(
    expiries: List[str], expected: tuple[Optional[str], bool]
) -> None:
    assert mp._pick_default_expiry(expiries, _TODAY) == expected


@pytest.fixture
def temp_db() -> Iterator[None]:
    tf = tempfile.NamedTemporaryFile(suffix=".db")
    orig_db = config.DB_NAME
    try:
        config.DB_NAME = tf.name
        run_migrations()
        yield
    finally:
        config.DB_NAME = orig_db
        tf.close()


@pytest.fixture
def env(temp_db: None) -> Iterator[MagicMock]:
    """固定現價 100、隔離 IV／預期區間；回傳背景清快取的 mock。"""
    SingleFlightManager._active_tasks.clear()
    with (
        patch("database.market_cache._today_ny", return_value=_TODAY),
        patch.object(
            mp.market_data_service, "get_quote", AsyncMock(return_value={"c": 100.0})
        ),
        patch.object(
            mp,
            "fetch_and_calculate_iv_metrics",
            AsyncMock(return_value=None),
        ),
        patch.object(
            mp.IVContext,
            "get_expected_move",
            AsyncMock(
                return_value={"expected_move_lower": 90, "expected_move_upper": 110}
            ),
        ),
        patch.object(mp, "_trigger_background_cache_clear") as clear,
    ):
        yield clear
    SingleFlightManager._active_tasks.clear()


async def _seed(symbol: str, expiry: str, max_pain: float) -> Dict[str, Any]:
    """寫入一列超過 6 小時 TTL 的健康快取列並回傳其內容。"""
    assert await save_market_cache(
        symbol, max_pain, 95.0, 105.0, reference_spot_price=100.0, expiry=expiry
    )
    conn = sqlite3.connect(config.DB_NAME)
    try:
        conn.execute(
            "UPDATE market_cache SET updated_at = '2020-01-01 00:00:00' "
            "WHERE symbol = ? AND expiry = ?",
            (symbol, expiry),
        )
        conn.commit()
    finally:
        conn.close()
    return _row(symbol, expiry)


async def _seed_breaker(
    symbol: str, expiry: str, age_seconds: Optional[int] = None
) -> Dict[str, Any]:
    """寫入一列斷路快取列；age_seconds 為 None 時視為早已超過 TTL。"""
    assert await save_market_cache(
        symbol,
        0.0,
        95.0,
        105.0,
        reference_spot_price=100.0,
        circuit_breaker_triggered=1,
        expiry=expiry,
    )
    modifier = f"-{age_seconds} seconds" if age_seconds is not None else "-1 years"
    conn = sqlite3.connect(config.DB_NAME)
    try:
        conn.execute(
            "UPDATE market_cache SET updated_at = datetime('now', ?) "
            "WHERE symbol = ? AND expiry = ?",
            (modifier, symbol, expiry),
        )
        conn.commit()
    finally:
        conn.close()
    return _row(symbol, expiry)


def _row(symbol: str, expiry: str) -> Dict[str, Any]:
    row = get_market_cache(symbol, expiry)
    assert row is not None
    return row


async def _run(
    symbol: str, raw: Dict[str, Any], expiry: Optional[str] = None
) -> Dict[str, Any]:
    with patch.object(mp, "_calculate_max_pain_raw", AsyncMock(return_value=raw)):
        return await mp.get_unified_max_pain(symbol, expiry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {"error": "No expiries"},
        {"error": "No chain data", "expiry": _OTHER},
    ],
)
async def test_other_expiry_failure_leaves_near_row_untouched(
    env: MagicMock, raw: Dict[str, Any]
) -> None:
    before = await _seed("AAA", _NEAR, 100.0)

    res = await _run("AAA", raw)

    assert _row("AAA", _NEAR) == before
    assert res["fallback_source"] == "SQLite"
    assert res["is_stale"] is True
    assert res["is_degraded"] is True
    assert res["expiry"] == _NEAR
    assert res["max_pain"] == 100.0
    assert get_market_cache("AAA", "WEEKLY") is None
    assert get_market_cache("AAA", _OTHER) is None


@pytest.mark.asyncio
async def test_other_expiry_breaker_does_not_clear_cache(env: MagicMock) -> None:
    before = await _seed("AAB", _NEAR, 200.0)

    res = await _run("AAB", {"error": "No expiries"})

    assert res["circuit_breaker_triggered"] is True
    assert res["max_pain"] is None
    env.assert_not_called()
    assert _row("AAB", _NEAR) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_same_expiry_failure_writes_degraded_flags(
    env: MagicMock, explicit: bool
) -> None:
    await _seed("AAC", _NEAR, 100.0)
    raw: Dict[str, Any] = {"error": "No chain data"}
    if not explicit:
        raw["expiry"] = _NEAR

    res = await _run("AAC", raw, _NEAR if explicit else None)

    row = _row("AAC", _NEAR)
    assert res["max_pain"] == 100.0
    assert row["max_pain"] == 100.0
    assert row["is_stale"] == 1
    assert row["is_degraded"] == 1


@pytest.mark.asyncio
async def test_zero_max_pain_row_is_not_a_fallback(env: MagicMock) -> None:
    before = await _seed("AAD", _NEAR, 0.0)

    res = await _run("AAD", {"error": "No expiries"})

    assert res["max_pain"] is None
    assert res["fallback_source"] is None
    assert res["circuit_breaker_triggered"] is False
    env.assert_not_called()
    assert _row("AAD", _NEAR) == before
    assert _row("AAD", "WEEKLY")["max_pain"] == 0.0


@pytest.mark.asyncio
async def test_failure_without_cache_writes_weekly_row(env: MagicMock) -> None:
    res = await _run("AAE", {"error": "No expiries"})

    assert res["max_pain"] is None
    assert _row("AAE", "WEEKLY")["max_pain"] == 0.0


@pytest.mark.asyncio
async def test_cooldown_hit_on_failure_row_returns_no_pain(env: MagicMock) -> None:
    raw = AsyncMock(return_value={"error": "No chain data", "expiry": _NEAR})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        await mp.get_unified_max_pain("AAG")
        res = await mp.get_unified_max_pain("AAG")

    assert res["max_pain"] is None
    assert res["is_converging"] is False
    assert res["circuit_breaker_triggered"] is False
    assert raw.await_count == 1


def _chain(open_interest: float, strikes: int = 1) -> MagicMock:
    chain = MagicMock()
    # 只有首檔帶 OI：檔數多時觸發 Insufficient_OI 分支
    chain.calls = pd.DataFrame(
        {
            "strike": [100.0 + i for i in range(strikes)],
            "openInterest": [open_interest] + [0.0] * (strikes - 1),
            "volume": [1.0] * strikes,
        }
    )
    chain.puts = chain.calls.copy()
    return chain


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chain", [None, _chain(1.0), _chain(500.0, strikes=20), RuntimeError("boom")]
)
async def test_raw_errors_carry_selected_expiry(chain: Any) -> None:
    today = mp.datetime.now(ny_tz).date()
    expiry = (today + timedelta(days=20)).isoformat()
    getter = AsyncMock(
        side_effect=chain if isinstance(chain, Exception) else None,
        return_value=None if isinstance(chain, Exception) else chain,
    )
    with (
        patch.object(
            mp.market_data_service, "get_quote", AsyncMock(return_value={"c": 100.0})
        ),
        patch.object(
            mp.market_data_service,
            "get_all_option_expiries",
            AsyncMock(return_value=[expiry]),
        ),
        patch.object(mp.market_data_service, "get_option_chain", getter),
        patch.object(
            mp.market_data_service, "get_stock_splits", AsyncMock(return_value=None)
        ),
        patch("database.cache.get_kv_cache", lambda *a, **k: None),
    ):
        res = await mp._calculate_max_pain_raw("AAF")

    assert "error" in res
    assert res["expiry"] == expiry
    if isinstance(chain, MagicMock) and len(chain.calls) > 1:
        assert res["data_status"] == "Insufficient_OI"


def _assert_breaker_kept(res: Dict[str, Any], symbol: str) -> None:
    row = _row(symbol, _NEAR)
    assert res["max_pain"] is None
    assert res["circuit_breaker_triggered"] is True
    assert res["is_stale"] is True
    assert res["fallback_source"] is None
    assert res["breaker_deviation_pct"] is None
    assert res["expiry"] == _NEAR
    assert row["circuit_breaker_triggered"] == 1
    assert row["is_stale"] == 1
    assert row["max_pain"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_breaker_kept_on_same_expiry_failure(
    env: MagicMock, explicit: bool
) -> None:
    await _seed_breaker("BKA", _NEAR)
    raw: Dict[str, Any] = {"error": "No chain data"}
    if not explicit:
        raw["expiry"] = _NEAR

    res = await _run("BKA", raw, _NEAR if explicit else None)

    _assert_breaker_kept(res, "BKA")
    env.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {"error": "No expiries"},
        {"error": "No chain data", "expiry": _OTHER},
    ],
)
async def test_breaker_kept_row_untouched_for_other_or_no_target(
    env: MagicMock, raw: Dict[str, Any]
) -> None:
    before = await _seed_breaker("BKB", _NEAR)

    res = await _run("BKB", raw)

    assert _row("BKB", _NEAR) == before
    assert res["max_pain"] is None
    assert res["circuit_breaker_triggered"] is False


@pytest.mark.asyncio
async def test_breaker_kept_flag_cleared_by_successful_recalc(env: MagicMock) -> None:
    await _seed_breaker("BKC", _NEAR)
    await _run("BKC", {"error": "No chain data"}, _NEAR)
    # 越過 30 秒冷卻
    conn = sqlite3.connect(config.DB_NAME)
    try:
        conn.execute("UPDATE market_cache SET updated_at = '2020-01-01 00:00:00'")
        conn.commit()
    finally:
        conn.close()

    res = await _run("BKC", {"max_pain": 101.0, "expiry": _NEAR}, _NEAR)

    row = _row("BKC", _NEAR)
    assert res["max_pain"] == 101.0
    assert res["circuit_breaker_triggered"] is False
    assert res["is_stale"] is False
    assert row["max_pain"] == 101.0
    assert row["circuit_breaker_triggered"] == 0
    assert row["is_stale"] == 0


@pytest.mark.asyncio
async def test_breaker_kept_across_consecutive_failures(env: MagicMock) -> None:
    await _seed_breaker("BKD", _NEAR)
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        await mp.get_unified_max_pain("BKD", _NEAR)
        res = await mp.get_unified_max_pain("BKD", _NEAR, force_refresh=True)

    assert raw.await_count == 2
    _assert_breaker_kept(res, "BKD")


@pytest.mark.asyncio
async def test_breaker_kept_cooldown_hit_does_not_recalculate(env: MagicMock) -> None:
    raw = AsyncMock(return_value={"error": "No chain data"})
    await _seed_breaker("BKE", _NEAR)
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        await mp.get_unified_max_pain("BKE", _NEAR)
        res = await mp.get_unified_max_pain("BKE", _NEAR)

    assert raw.await_count == 1
    assert res["max_pain"] is None
    assert res["is_stale"] is True
    assert res["circuit_breaker_triggered"] is True


@pytest.mark.asyncio
async def test_breaker_kept_stale_row_recalculates_after_cooldown(
    env: MagicMock,
) -> None:
    await _seed_breaker("BKF", _NEAR, age_seconds=31)
    conn = sqlite3.connect(config.DB_NAME)
    try:
        conn.execute("UPDATE market_cache SET is_stale = 1 WHERE symbol = 'BKF'")
        conn.commit()
    finally:
        conn.close()
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("BKF", _NEAR)

    assert raw.await_count == 1
    _assert_breaker_kept(res, "BKF")


@pytest.mark.asyncio
async def test_breaker_kept_when_age_limit_skips_cache_read(env: MagicMock) -> None:
    await _seed_breaker("BKG", _NEAR)
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("BKG", _NEAR, max_cache_age_s=600.0)

    _assert_breaker_kept(res, "BKG")


@pytest.mark.asyncio
async def test_breaker_kept_not_borrowed_from_other_expiry_with_age_limit(
    env: MagicMock,
) -> None:
    before = await _seed_breaker("BKH", _OTHER)
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("BKH", _NEAR, max_cache_age_s=600.0)

    assert res["circuit_breaker_triggered"] is False
    assert res["max_pain"] is None
    assert res["expiry"] == _NEAR
    assert _row("BKH", _OTHER) == before


@pytest.mark.asyncio
async def test_keep_healthy_row_when_age_limit_recalc_fails(env: MagicMock) -> None:
    before = await _seed("KHA", _NEAR, 100.0)
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("KHA", _NEAR, max_cache_age_s=600.0)

    assert _row("KHA", _NEAR) == before
    assert res["max_pain"] is None
    assert res["fallback_source"] is None
    assert res["expiry"] == _NEAR


@pytest.mark.asyncio
async def test_keep_healthy_target_row_when_near_row_unusable(
    env: MagicMock,
) -> None:
    await _seed("KHB", _NEAR, 0.0)
    before = await _seed("KHB", _OTHER, 100.0)

    res = await _run("KHB", {"error": "No chain data", "expiry": _OTHER})

    assert _row("KHB", _OTHER) == before
    assert res["max_pain"] is None
    assert res["fallback_source"] is None
    assert res["expiry"] == _OTHER


@pytest.mark.asyncio
async def test_keep_healthy_breaker_flag_on_differing_target_row(
    env: MagicMock,
) -> None:
    near_before = await _seed("KHC", _NEAR, 0.0)
    await _seed_breaker("KHC", _OTHER)

    res = await _run("KHC", {"error": "No chain data", "expiry": _OTHER})

    row = _row("KHC", _OTHER)
    assert row["circuit_breaker_triggered"] == 1
    assert row["is_stale"] == 1
    assert res["circuit_breaker_triggered"] is True
    assert res["max_pain"] is None
    assert _row("KHC", _NEAR) == near_before


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True])
async def test_keep_healthy_does_not_block_failure_row(
    env: MagicMock, seeded: bool
) -> None:
    if seeded:
        await _seed("KHD", _NEAR, 0.0)
    raw = AsyncMock(return_value={"error": "No chain data"})
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("KHD", _NEAR, max_cache_age_s=600.0)

    row = _row("KHD", _NEAR)
    assert res["max_pain"] is None
    assert row["max_pain"] == 0.0
    assert row["updated_at"] != "2020-01-01 00:00:00"


@pytest.mark.asyncio
async def test_keep_healthy_row_written_while_calculation_in_flight(
    env: MagicMock,
) -> None:
    await _seed("KHE", _NEAR, 0.0)
    written: Dict[str, Any] = {}

    async def _fail_after_concurrent_write(*a: Any, **k: Any) -> Dict[str, Any]:
        written.update(await _seed("KHE", _NEAR, 100.0))
        return {"error": "No chain data"}

    raw = AsyncMock(side_effect=_fail_after_concurrent_write)
    with patch.object(mp, "_calculate_max_pain_raw", raw):
        res = await mp.get_unified_max_pain("KHE", _NEAR)

    assert _row("KHE", _NEAR) == written
    assert res["max_pain"] is None
    assert res["fallback_source"] is None
