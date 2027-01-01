"""出場卡的送達確認、重試與「先平倉 Covered Call」提醒。

沿用 `test_push_engine_dry_run` 的 Harness。每張出場卡以一個 `Case` 描述：同一個節點
視窗內的三個 tick 時刻、DM 去重鍵與建置方式。`notify` 替身只對該卡的去重鍵套用腳本
（送達／明確失敗／拋例外／入列但持久鍵沒寫進去），其他推播一律照常送達。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from market_analysis.push_engine.tier2_signal import Tier2DailyBars
from tests.unit.test_push_engine_dry_run import (
    INPUTS_C,
    QUIET_DAILY_BARS,
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,
    stock_row,
)

__all__ = ["h"]

FRI = date(2026, 12, 4)
D = WED.isoformat()
CC_ACTIVE = "先平倉 Covered Call 再賣股"
CC_UNKNOWN = "若有賣出中的 Covered Call，請先平倉再賣股"
TIER2 = "TIER2_HTF_PROBE"

BD_KEY = f"push_live_pos_exit_1_NVDA_VERIFY_BREAKDOWN_EXECUTE_{D}"
EMA21_KEY = f"push_live_pos_exit_1_NVDA_VERIFY_TIER2_EMA21_EXIT_{D}"
EMA8_KEY = f"push_live_tier2_ema8_1_NVDA_{D}"
BREAKEVEN_KEY = f"push_live_ch4_p0_1_NVDA_CH4_BREAKEVEN_LOCK_{D}"


# ── 建置 ─────────────────────────────────────────────────────────────
async def _engine_position(
    channel: str,
    *,
    wall: Optional[float] = None,
    tier: Optional[str] = None,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=channel,
            stage=1,
            shares=200.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=wall,
            opened_trade_date="2026-12-01",
            stop_price=96.0,
            position_tier=tier,
        ),
    )


async def _ch4_position(h: Harness, price: float) -> None:
    await _engine_position(push_state.CHANNEL_CH4, wall=120.0)
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False),
    )
    h.prices["NVDA"] = price


async def _setup_breakdown(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_CH1)
    h.holding_days = 2
    h.prices["NVDA"] = 80.0  # 低於波段低點 85


async def _setup_stage0(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_STAGE0)
    h.holding_days = 5
    h.prices["NVDA"] = 90.0


async def _setup_rs_tail(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_RS_LEADER, wall=100.0)
    h.prices["NVDA"] = 90.0


async def _setup_rs_regime_c(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_RS_LEADER)
    h.inputs = INPUTS_C


async def _setup_ch4_forced(h: Harness) -> None:
    await _ch4_position(h, 101.0)
    h.inputs = INPUTS_C


async def _setup_ch4_macro(h: Harness) -> None:
    await _ch4_position(h, 101.0)


async def _setup_ch4_timestop(h: Harness) -> None:
    await _ch4_position(h, 105.0)
    h.holding_days = 3


def _add_exit_action(h: Harness, status: str) -> None:
    h.add_action(
        1,
        symbol="NVDA",
        kind=push_state.ACTION_BREAKDOWN_EXECUTE,
        status=status,
    )
    h.holdings[1] = [stock_row("NVDA", 10.0)]


async def _setup_reminder(h: Harness) -> None:
    _add_exit_action(h, push_state.ACTION_STATUS_PENDING)


async def _setup_execution(h: Harness) -> None:
    _add_exit_action(h, push_state.ACTION_STATUS_REMINDED)


async def _node(cog: PushEngineDryRunCog, name: str, now: datetime) -> bool:
    return cog._node_done(name, await _tick_at(cog, now))


def _node_open(name: str) -> Callable[..., Awaitable[bool]]:
    async def _check(h: Harness, cog: PushEngineDryRunCog, now: datetime) -> bool:
        return not await _node(cog, name, now)

    return _check


def _status_is(status: str) -> Callable[..., Awaitable[bool]]:
    async def _check(h: Harness, cog: PushEngineDryRunCog, now: datetime) -> bool:
        return h.actions[1].status == status

    return _check


async def _no_row(h: Harness, cog: PushEngineDryRunCog, now: datetime) -> bool:
    """盤中卡沒有節點或排程列：是否結案只能由有沒有再送一次判斷。"""
    return True


@dataclass(frozen=True)
class Case:
    name: str
    key: str
    ticks: tuple[datetime, datetime, datetime]
    setup: Callable[[Harness], Awaitable[None]]
    # 尚未確認送達時應維持的「未結案」狀態
    is_open: Callable[[Harness, PushEngineDryRunCog, datetime], Awaitable[bool]]


def _times(day: date, *clock: tuple[int, int]) -> tuple[datetime, datetime, datetime]:
    first, second, third = (at(day, hh, mm) for hh, mm in clock)
    return first, second, third


_POST = _times(WED, (16, 16), (16, 21), (16, 26))
_INTRADAY = _times(WED, (11, 0), (11, 5), (11, 10))

CASES = (
    Case("breakdown", BD_KEY, _POST, _setup_breakdown, _node_open(mod.NODE_POS_VERIFY)),
    Case(
        "stage0",
        f"push_live_pos_exit_1_NVDA_VERIFY_TAKE_PROFIT_TO_BOXX_{D}",
        _POST,
        _setup_stage0,
        _node_open(mod.NODE_POS_VERIFY),
    ),
    Case(
        "rs_tail",
        f"push_live_pos_exit_1_NVDA_TAIL_{D}",
        _times(WED, (15, 30), (15, 35), (15, 40)),
        _setup_rs_tail,
        _node_open(mod.NODE_POS_TAIL),
    ),
    Case(
        "rs_regime_c",
        f"push_live_pos_exit_1_NVDA_REGIME_C_{D}",
        _INTRADAY,
        _setup_rs_regime_c,
        _no_row,
    ),
    Case(
        "ch4_forced",
        f"push_live_ch4_p0_1_NVDA_LIQUIDATE_CH4_{D}",
        _INTRADAY,
        _setup_ch4_forced,
        _no_row,
    ),
    Case(
        "ch4_macro",
        f"push_live_ch4_p0_1_NVDA_CH4_MACRO_FLATTEN_{FRI.isoformat()}",
        _times(FRI, (15, 25), (15, 30), (15, 35)),
        _setup_ch4_macro,
        _node_open(mod.NODE_CH4_TAIL_MACRO),
    ),
    Case(
        "ch4_timestop",
        f"push_live_ch4_timestop_1_NVDA_{D}",
        _POST,
        _setup_ch4_timestop,
        _node_open(mod.NODE_CH4_VERIFY),
    ),
    Case(
        "reminder",
        f"push_live_action_reminder_1_1_{D}",
        _times(WED, (9, 55), (9, 57), (9, 59)),
        _setup_reminder,
        _status_is(push_state.ACTION_STATUS_PENDING),
    ),
    Case(
        "execution",
        f"push_live_action_execution_1_1_{D}",
        _times(WED, (10, 0), (10, 5), (10, 10)),
        _setup_execution,
        _status_is(push_state.ACTION_STATUS_REMINDED),
    ),
)
BY_NAME = {case.name: case for case in CASES}
EVERY_CASE = pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])


@pytest.fixture(autouse=True)
def _environment(h: Harness) -> Generator[None, None, None]:
    index = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    frame = pd.DataFrame({"Low": [85.0] * 10, "Close": [88.0] * 10}, index=index)
    cpi = [
        {
            "event": "美國 CPI 年率",
            "event_time": "2026-12-07T13:30:00Z",
            "country": "US",
        }
    ]
    patches: list[Any] = [
        patch(
            f"{M}.load_tier2_daily_bars",
            new=AsyncMock(return_value=QUIET_DAILY_BARS),
        ),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(return_value=frame),
        ),
        patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value={})),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        # 事件只落在週五尾盤的回看範圍內，週三的節點不受影響
        patch(
            f"{M}.read_macro_events_between",
            side_effect=lambda lo, hi: cpi if hi >= "2026-12-07" else [],
        ),
    ]
    for p in patches:
        p.start()
    try:
        yield
    finally:
        for p in reversed(patches):
            p.stop()


class Script:
    """指定去重鍵的 `notify` 行為；`mode` 可在兩個 tick 之間改寫。"""

    def __init__(self, h: Harness, key: str, mode: str = "ok") -> None:
        self.h = h
        self.key = key
        self.mode = mode
        h.mocks["notify"].side_effect = self._notify

    def _notify(self, *args: Any, **kwargs: Any) -> bool:
        dedup = kwargs.get("dedup_key")
        mode = self.mode if dedup == self.key else "ok"
        if mode == "fail":
            return False
        if mode == "timeout":
            raise TimeoutError("maybe queued")
        if mode != "key_lost" and dedup is not None:
            self.h.delivered.add(dedup)
        return True


def _calls(h: Harness, key: str) -> list[Any]:
    return [
        c for c in h.mocks["notify"].await_args_list if c.kwargs.get("dedup_key") == key
    ]


@contextmanager
def _key_store(h: Harness, *, works: bool) -> Generator[None, None, None]:
    """本模組補寫去重鍵用的 `save_kv_cache`。"""

    async def _save(key: str, value: Any) -> bool:
        if works and key.startswith("push_live_"):
            h.delivered.add(key)
        return works

    with patch(f"{M}.save_kv_cache", side_effect=_save):
        yield


@contextmanager
def _unreadable(h: Harness, key: str) -> Generator[None, None, None]:
    def _read(wanted: str) -> Any:
        if wanted == key:
            raise RuntimeError("db")
        return h._kv_get(wanted)

    with patch(f"{M}.get_kv_cache_or_raise", side_effect=_read):
        yield


# ── 送達確認與重試 ───────────────────────────────────────────────────
@EVERY_CASE
async def test_undelivered_then_delivered_sends_exactly_once_more(
    h: Harness, case: Case
) -> None:
    await case.setup(h)
    script = Script(h, case.key, "fail")
    cog = h.new_cog()
    first, second, third = case.ticks
    await cog.run_tick(first)
    assert len(_calls(h, case.key)) == 1
    assert await case.is_open(h, cog, first)

    script.mode = "ok"
    await cog.run_tick(second)
    assert len(_calls(h, case.key)) == 2
    assert case.key in h.delivered
    await cog.run_tick(third)
    await h.new_cog().run_tick(third)
    assert len(_calls(h, case.key)) == 2


@EVERY_CASE
async def test_delivered_then_restart_sends_nothing(h: Harness, case: Case) -> None:
    await case.setup(h)
    Script(h, case.key)
    first, second, third = case.ticks
    await h.new_cog().run_tick(first)
    await h.new_cog().run_tick(second)
    await h.new_cog().run_tick(third)
    assert len(_calls(h, case.key)) == 1


@EVERY_CASE
async def test_disabled_channel_settles_without_looping(h: Harness, case: Case) -> None:
    await case.setup(h)
    Script(h, case.key, "fail")
    cog = h.new_cog()
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        for now in case.ticks:
            await cog.run_tick(now)
    if case.name == "execution":
        # 出場執行卡沒送出就不結案：窗內逐輪重試
        assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
        return
    assert len(_calls(h, case.key)) == 1
    if case.name == "reminder":
        assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    elif case.is_open is not _no_row:
        assert not await case.is_open(h, cog, case.ticks[2])


@EVERY_CASE
async def test_unreadable_dedup_key_keeps_the_card_open(h: Harness, case: Case) -> None:
    await case.setup(h)
    script = Script(h, case.key, "fail")
    cog = h.new_cog()
    first, second, third = case.ticks
    await cog.run_tick(first)

    script.mode = "ok"
    with _unreadable(h, case.key):
        await cog.run_tick(second)
    assert len(_calls(h, case.key)) == 1
    assert await case.is_open(h, cog, second)

    await cog.run_tick(third)
    assert len(_calls(h, case.key)) == 2


@EVERY_CASE
@pytest.mark.parametrize("mode", ["key_lost", "timeout"])
async def test_handed_off_card_is_never_sent_twice(
    h: Harness, case: Case, mode: str
) -> None:
    """已入列但持久鍵沒寫進去，或 notify 拋 TimeoutError：只有一則 DM。"""
    await case.setup(h)
    Script(h, case.key, mode)
    cog = h.new_cog()
    first, second, third = case.ticks
    with _key_store(h, works=False):
        await cog.run_tick(first)
        await cog.run_tick(second)
    assert case.key not in h.delivered
    # 寫入恢復後只補寫鍵；之後重啟也不重送
    with _key_store(h, works=True):
        await cog.run_tick(third)
        assert case.key in h.delivered
        await h.new_cog().run_tick(third)
    assert len(_calls(h, case.key)) == 1
    if case.name == "reminder":
        assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    elif case.name == "execution":
        assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED


async def test_undelivered_breakeven_card_is_not_marked_notified(h: Harness) -> None:
    await _ch4_position(h, 103.0)
    script = Script(h, BREAKEVEN_KEY, "fail")
    cog = h.new_cog()
    with patch(
        f"{M}.fetch_symbol_gex_metrics",
        new=AsyncMock(return_value={"call_wall": 120.0}),
    ):
        await cog.run_tick(at(WED, 11, 0))
        (pos,) = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
        assert pos.breakeven_notified_date is None
        script.mode = "ok"
        await cog.run_tick(at(WED, 11, 5))
    (pos,) = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
    assert pos.breakeven_notified_date == D
    assert len(_calls(h, BREAKEVEN_KEY)) == 2


# ── 破底 P0 與 Tier 2 21 EMA 全出卡 ───────────────────────────────────
def _bars(tail: tuple[float, ...] = ()) -> Tier2DailyBars:
    closes = [50.0 + 0.5 * i for i in range(80)]
    if tail:
        closes[-len(tail) :] = tail
    stamps = pd.bdate_range(end=WED - timedelta(days=1), periods=len(closes))
    return Tier2DailyBars(
        dates=tuple(ts.date() for ts in stamps),
        closes=tuple(closes),
        lows=tuple(c - 1.0 for c in closes),
    )


def _loader(bars: Tier2DailyBars) -> Any:
    return patch(f"{M}.load_tier2_daily_bars", new=AsyncMock(return_value=bars))


async def _tier2_breakdown(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_CH1, tier=TIER2)
    h.holding_days = 2
    h.prices["NVDA"] = 80.0


async def test_failed_breakdown_is_dropped_once_ema21_card_is_delivered(
    h: Harness,
) -> None:
    await _tier2_breakdown(h)
    script = Script(h, BD_KEY, "fail")
    cog = h.new_cog()
    with _loader(_bars()):
        await cog.run_tick(at(WED, 16, 16))
        assert EMA21_KEY in h.delivered
        script.mode = "ok"
        await cog.run_tick(at(WED, 16, 21))
        await h.new_cog().run_tick(at(WED, 16, 26))
    assert len(_calls(h, BD_KEY)) == 1  # 只有失敗的那一次
    assert len(_calls(h, EMA21_KEY)) == 1
    assert BD_KEY not in h.delivered
    assert await _node(cog, mod.NODE_POS_VERIFY, at(WED, 16, 21))


async def test_ema8_card_with_lost_key_is_sent_once(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_CH1, tier=TIER2)
    h.holding_days = 20
    h.prices["NVDA"] = 86.5
    Script(h, EMA8_KEY, "key_lost")
    cog = h.new_cog()
    with _loader(_bars()), _key_store(h, works=False):
        await cog.run_tick(at(WED, 16, 16))
        await cog.run_tick(at(WED, 16, 21))
    assert len(_calls(h, EMA8_KEY)) == 1


# ── Covered Call 提醒 ────────────────────────────────────────────────
def _portfolio(h: Harness, flag: Optional[bool]) -> None:
    if flag is None:
        h.portfolio[1] = RuntimeError("db")
    elif flag:
        h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]
    else:
        h.portfolio[1] = []


def _cc_bullets(h: Harness, key: str) -> tuple[str, list[str]]:
    (call,) = _calls(h, key)
    bullets = [
        line
        for line in call.kwargs["embed"].description.splitlines()
        if line.startswith("•")
    ]
    return bullets[0], [b for b in bullets if "Covered Call" in b]


def _assert_cc(h: Harness, key: str, flag: Optional[bool]) -> None:
    first, found = _cc_bullets(h, key)
    if flag is False:
        assert not found
        return
    expected = f"• {CC_ACTIVE if flag else CC_UNKNOWN}"
    assert found == [expected]
    assert first == expected


FLAGS = pytest.mark.parametrize("flag", [True, False, None])


@EVERY_CASE
@FLAGS
async def test_every_sell_card_carries_the_live_cc_line(
    h: Harness, case: Case, flag: Optional[bool]
) -> None:
    """提醒／執行案例用的是先前寫入、沒有備兌提醒的排程列。"""
    await case.setup(h)
    _portfolio(h, flag)
    Script(h, case.key)
    await h.new_cog().run_tick(case.ticks[0])
    _assert_cc(h, case.key, flag)


@pytest.mark.parametrize("name", ["breakdown", "ch4_timestop"])
@FLAGS
async def test_stored_schedule_reason_carries_the_cc_line(
    h: Harness, name: str, flag: Optional[bool]
) -> None:
    case = BY_NAME[name]
    await case.setup(h)
    _portfolio(h, flag)
    await h.new_cog().run_tick(case.ticks[0])
    (args,) = [c.args for c in h.mocks["schedule"].await_args_list]
    reason = args[4]
    assert (CC_ACTIVE in reason) is (flag is True)
    assert (CC_UNKNOWN in reason) is (flag is None)


@pytest.mark.parametrize("name", ["breakdown", "ch4_timestop"])
async def test_existing_row_without_the_line_is_completed(
    h: Harness, name: str
) -> None:
    case = BY_NAME[name]
    await case.setup(h)
    _portfolio(h, True)
    kind = (
        push_state.ACTION_BREAKDOWN_EXECUTE
        if name == "breakdown"
        else push_state.ACTION_CH4_TIME_STOP
    )
    h.add_action(1, symbol="NVDA", kind=kind, execute=WED + timedelta(days=1))
    h.scheduled_keys.add((1, "NVDA", kind, (WED + timedelta(days=1)).isoformat()))

    async def _update(action_id: int, reason: str) -> int:
        h.actions[action_id] = replace(h.actions[action_id], reason=reason)
        return 1

    Script(h, case.key)
    cog = h.new_cog()
    with patch.object(
        push_state, "update_action_reason", side_effect=RuntimeError("db busy")
    ):
        await cog.run_tick(case.ticks[0])
    assert await case.is_open(h, cog, case.ticks[0])
    with patch.object(push_state, "update_action_reason", side_effect=_update):
        await cog.run_tick(case.ticks[1])
    assert not await case.is_open(h, cog, case.ticks[1])
    assert h.actions[1].reason == f"測試原因；{CC_ACTIVE}"
    assert len(_calls(h, case.key)) == 1


@pytest.mark.parametrize("name", ["reminder", "execution"])
async def test_cc_closed_after_the_flag_was_true(h: Harness, name: str) -> None:
    case = BY_NAME[name]
    await case.setup(h)
    h.actions[1] = replace(h.actions[1], reason=f"破底；{CC_ACTIVE}")
    await push_state.set_cc_flag(1, push_state.MODE_DRY_RUN, "NVDA", True)
    _portfolio(h, False)
    Script(h, case.key)
    await h.new_cog().run_tick(case.ticks[0])
    _assert_cc(h, case.key, False)
    (call,) = _calls(h, case.key)
    assert "破底" in call.kwargs["embed"].description


async def test_ema21_card_ignores_the_stored_cc_flag(h: Harness) -> None:
    await _engine_position(push_state.CHANNEL_CH1, tier=TIER2)
    await push_state.set_cc_flag(1, push_state.MODE_DRY_RUN, "NVDA", True)
    h.holding_days = 20
    h.prices["NVDA"] = 80.0
    with _loader(_bars()):
        await h.new_cog().run_tick(at(WED, 16, 16))
    _assert_cc(h, EMA21_KEY, False)


async def test_unparsable_portfolio_row_gives_the_conditional_line(
    h: Harness,
) -> None:
    case = BY_NAME["rs_tail"]
    await case.setup(h)
    h.portfolio[1] = [("壞列",)]
    Script(h, case.key)
    await h.new_cog().run_tick(case.ticks[0])
    _assert_cc(h, case.key, None)


async def test_breakeven_card_has_no_cc_line(h: Harness) -> None:
    await _ch4_position(h, 103.0)
    _portfolio(h, True)
    with patch(
        f"{M}.fetch_symbol_gex_metrics",
        new=AsyncMock(return_value={"call_wall": 120.0}),
    ):
        await h.new_cog().run_tick(at(WED, 11, 0))
    _assert_cc(h, BREAKEVEN_KEY, False)
