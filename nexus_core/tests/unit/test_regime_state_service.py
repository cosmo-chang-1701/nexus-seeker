"""體制狀態服務：收盤紀錄讀取、快取與盤中套用。"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any, Iterator, Optional
from unittest.mock import patch

import pytest

import market_time
from database.core_rotation_state import save_regime_intraday_c
from database.regime_close_daily import save_regime_close
from market_analysis.push_engine.router import route_regime
from market_analysis.regime_allocation import RegimeClose, RegimeName
from services import regime_state_service as svc

D0, D1, D2 = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)
# D1 收盤後、D2 開盤前
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=market_time.ny_tz)


@pytest.fixture(autouse=True)
def clean(db_conn: Any) -> Iterator[None]:
    for statement in (
        "DELETE FROM regime_close_daily",
        "DELETE FROM regime_intraday_c",
    ):
        db_conn.execute(statement)
    db_conn.commit()
    svc.clear_regime_state_cache()
    yield
    svc.clear_regime_state_cache()


async def _save(
    day: date, buffer: float, regime: RegimeName = "A", hy: Optional[str] = "NORMAL"
) -> None:
    await save_regime_close(RegimeClose(day, regime, buffer, 15.0, 0.9, hy))


async def test_fresh_state_from_closes() -> None:
    await _save(D0, 1.0)
    await _save(D1, -0.2, "B")
    state = await svc.load_regime_state(NOW)
    assert (state.status, state.regime, state.phase) == ("FRESH", "A", "AB_ALERT")
    assert state.as_of == D1


async def test_row_without_hy_tier_cannot_stay_in_alert() -> None:
    await _save(D0, 1.0)
    await _save(D1, -0.2, "B", hy=None)
    assert (await svc.load_regime_state(NOW)).regime == "B"


async def test_empty_stale_and_intraday_c() -> None:
    assert (await svc.load_regime_state(NOW)).status == "EMPTY"
    await _save(D0, 1.0)
    assert (await svc.load_regime_state(NOW)).status == "STALE"
    await save_regime_intraday_c(D2)
    state = await svc.load_regime_state(NOW)
    assert (state.status, state.regime) == ("FRESH", "C")


async def test_only_fresh_state_is_cached() -> None:
    await _save(D0, 1.0)
    assert (await svc.load_regime_state(NOW)).status == "STALE"
    await _save(D1, 1.0)
    assert (await svc.load_regime_state(NOW)).status == "FRESH"
    with patch.object(svc, "load_regime_closes", side_effect=AssertionError("read")):
        assert (await svc.load_regime_state(NOW)).status == "FRESH"
        svc.clear_regime_state_cache()
        assert (await svc.load_regime_state(NOW)).status == "UNREADABLE"


@pytest.mark.parametrize(
    "target,error",
    [
        ("load_regime_closes", sqlite3.OperationalError("boom")),
        ("load_regime_closes", ValueError("corrupt")),
        ("load_regime_intraday_c", sqlite3.OperationalError("boom")),
    ],
)
async def test_read_failure_is_unreadable(target: str, error: Exception) -> None:
    await _save(D1, 1.0)
    with patch.object(svc, target, side_effect=error):
        state = await svc.load_regime_state(NOW)
    assert (state.status, state.regime) == ("UNREADABLE", None)


async def test_apply_live_regime_state() -> None:
    await _save(D0, -1.0, "B")
    await _save(D1, 0.3)
    decision = route_regime(612.0, 600.0, 15.0, 0.9, False, hy_oas_tier="NORMAL")
    assert decision.allow_channel1 is True
    held = await svc.apply_live_regime_state(decision, vts_ratio=0.9, now=NOW)
    assert (held.regime, held.phase, held.allow_channel1) == ("B", "B_HOLD", False)


async def test_close_in_half_zone_then_intraday_break_blocks_channel1() -> None:
    await _save(D0, 1.0)
    await _save(D1, 0.25)
    above = route_regime(601.5, 600.0, 15.0, 0.9, False, hy_oas_tier="NORMAL")
    half = await svc.apply_live_regime_state(above, vts_ratio=0.9, now=NOW)
    assert (half.phase, half.allow_channel1) == ("A_HALF", True)
    below = route_regime(599.4, 600.0, 15.0, 0.9, False, hy_oas_tier="NORMAL")
    alert = await svc.apply_live_regime_state(below, vts_ratio=0.9, now=NOW)
    assert (alert.phase, alert.allow_channel1, alert.allow_channel3) == (
        "AB_ALERT",
        False,
        False,
    )
