"""通道 4 出場守衛逐檔評估：多筆持倉時不可只看字母序第一檔。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state

from tests.unit.test_push_engine_dry_run import WED, Harness, _tick_at, at, h

__all__ = ["h"]

M = "cogs.trading.push_engine_dry_run"
FRI = date(2026, 12, 4)
_MONDAY_CPI = [
    {
        "event": "美國 CPI 年率",
        "event_time": "2026-12-07T13:30:00Z",
        "country": "US",
    }
]
_MDD = AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01))


async def _seed(symbol: str, *, locked: bool, stop: float) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol=symbol,
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol=symbol, stop_price=stop, breakeven_locked=locked),
    )


async def _seed_two(h: Harness) -> None:
    """AAA 已鎖保本（不觸發任何出場），只有字母序在後的 ZZZ 符合規則。"""
    await _seed("AAA", locked=True, stop=100.2)
    await _seed("ZZZ", locked=False, stop=96.0)
    h.prices["AAA"] = 103.5
    h.prices["ZZZ"] = 103.5


def _exits(h: Harness, symbol: str) -> list[dict[str, Any]]:
    return [
        r
        for r in h.log_entries("EXIT")
        if r.get("channel") == "CH4" and r.get("symbol") == symbol
    ]


def _failing_meta(bad: str) -> Any:
    orig = push_state.get_ch4_meta

    def _get(user_id: int, mode: str, symbol: str) -> Any:
        if symbol.upper() == bad:
            raise RuntimeError("meta read failed")
        return orig(user_id, mode, symbol)

    return patch.object(push_state, "get_ch4_meta", side_effect=_get)


async def _run_intraday(cog: Any, now_tick: Any) -> None:
    regime = await cog._live_regime(now_tick)
    await cog._ch4_user_intraday(now_tick, 1, regime)


async def test_ch4_intraday_guards_every_ch4_position(h: Harness) -> None:
    await _seed_two(h)
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 0))
    with patch("services.mdd_guard_service.get_effective_mdd_view", new=_MDD):
        await _run_intraday(cog, tick)
    assert _exits(h, "AAA") == []
    (row,) = _exits(h, "ZZZ")
    assert row["payload"]["action"] == "CH4_BREAKEVEN_LOCK"


async def test_ch4_tail_macro_checks_every_ch4_position(h: Harness) -> None:
    await _seed_two(h)
    cog = h.new_cog()
    tick = await _tick_at(cog, at(FRI, 15, 25))
    with (
        patch(f"{M}.read_macro_events_between", return_value=_MONDAY_CPI),
        patch("services.mdd_guard_service.get_effective_mdd_view", new=_MDD),
    ):
        await cog._ch4_tail_macro_node(tick)
    assert _exits(h, "AAA") == []
    (row,) = _exits(h, "ZZZ")
    assert row["payload"]["action"] == "CH4_MACRO_FLATTEN"
    assert cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)


async def test_ch4_time_stop_schedules_every_ch4_position(h: Harness) -> None:
    await _seed_two(h)
    h.holding_days = 9
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 16, 10))
    await cog._ch4_verify_node(tick)
    assert {k[1] for k in h.scheduled_keys} == {"ZZZ"}
    (row,) = _exits(h, "ZZZ")
    assert row["payload"]["action"] == "CH4_TIME_STOP"
    assert cog._node_done(mod.NODE_CH4_VERIFY, tick)


@pytest.mark.parametrize("path", ["intraday", "tail_macro", "verify"])
async def test_ch4_position_failure_isolated_and_node_retried(
    h: Harness, path: str
) -> None:
    await _seed("AAA", locked=False, stop=96.0)
    await _seed("ZZZ", locked=False, stop=96.0)
    h.prices["AAA"] = 103.5
    h.prices["ZZZ"] = 103.5
    h.holding_days = 9
    cog = h.new_cog()
    node: Optional[str] = None
    with (
        _failing_meta("AAA"),
        patch(f"{M}.read_macro_events_between", return_value=_MONDAY_CPI),
        patch("services.mdd_guard_service.get_effective_mdd_view", new=_MDD),
    ):
        if path == "intraday":
            tick = await _tick_at(cog, at(WED, 11, 0))
            await _run_intraday(cog, tick)
            assert len(_exits(h, "ZZZ")) == 1
        elif path == "tail_macro":
            node = mod.NODE_CH4_TAIL_MACRO
            tick = await _tick_at(cog, at(FRI, 15, 25))
            await cog._ch4_tail_macro_node(tick)
            assert len(_exits(h, "ZZZ")) == 1
        else:
            node = mod.NODE_CH4_VERIFY
            tick = await _tick_at(cog, at(WED, 16, 10))
            await cog._ch4_verify_node(tick)
            assert {k[1] for k in h.scheduled_keys} == {"ZZZ"}
    assert _exits(h, "AAA") == []
    if node is not None:
        assert not cog._node_done(node, tick)
