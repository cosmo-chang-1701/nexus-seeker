"""停損鎖的鍵與重置語意：美東曆日、僅正規時段讀寫、不使用 23/5 交易日。"""

from __future__ import annotations

import pathlib
from datetime import timedelta

import pytest
from database import push_engine_state as push_state

from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    _tick_at,
    at,
    h,
    stop_order,
)

__all__ = ["h"]

_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("hour,minute", [(9, 29), (16, 0)])
async def test_phase_is_noop_outside_regular_session(
    h: Harness, hour: int, minute: int
) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 90.0
    h.stopout = True  # 即使鎖已存在，盤外也不出卡
    cog = h.new_cog()
    await cog._phase_stop_touches(await _tick_at(cog, at(WED, hour, minute)))
    h.mocks["mark_stopout"].assert_not_called()
    h.mocks["notify"].assert_not_called()


async def test_lock_is_keyed_by_et_calendar_date() -> None:
    user_id = 990_017
    today = WED.isoformat()
    tomorrow = (WED + timedelta(days=1)).isoformat()
    await push_state.mark_long_stopout(user_id, push_state.MODE_DRY_RUN, today)
    mode = push_state.MODE_DRY_RUN
    assert push_state.get_daily_state(user_id, mode, today).has_long_stopout_today
    assert push_state.has_long_stopout_any_mode(user_id, today) is True
    assert not push_state.get_daily_state(
        user_id, mode, tomorrow
    ).has_long_stopout_today
    assert push_state.has_long_stopout_any_mode(user_id, tomorrow) is False


async def test_overnight_tick_still_maps_to_same_date(h: Harness) -> None:
    tick = await _tick_at(h.new_cog(), at(WED, 21, 30))
    assert tick.date_text == WED.isoformat()


@pytest.mark.parametrize(
    "relative",
    [
        "cogs/trading/push_engine_dry_run.py",
        "cogs/trading/push_engine_ch1.py",
        "database/push_engine_state.py",
        "market_analysis/intraday_pipeline/pipeline.py",
        "market_analysis/push_engine/silence_gate.py",
    ],
)
def test_stopout_paths_never_use_23x5_session_date(relative: str) -> None:
    source = (_ROOT / relative).read_text(encoding="utf-8")
    assert "get_23x5_session_date" not in source
