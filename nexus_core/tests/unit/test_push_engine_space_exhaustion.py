"""空間耗盡與優先輪動候選通知的盤後節點接線。"""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from database import push_engine_state as push_state
from market_analysis.push_engine.partial_profit import WallInput
from services.space_exhaustion_inputs_service import DailySnapshot, TodayBar
from tests.unit.test_push_engine_dry_run import WED, Harness, at, h
from tests.unit.test_push_engine_tier1_ema_exit import (
    ABOVE,
    BELOW,
    TIER2,
    Market,
    _calls,
    _ema8,
    _p0,
    _position,
    _text,
    buy_and_hold,
)

__all__ = ["h", "buy_and_hold"]

PHASE = "cogs.trading.push_engine_profit_space"
MODE = push_state.MODE_DRY_RUN
THU = WED + timedelta(days=1)
FRI = WED + timedelta(days=2)
MON = date(2026, 12, 7)
FAR = WED + timedelta(days=20)


def _key(day: date = WED, symbol: str = "NVDA") -> str:
    return f"push_live_space_exhausted_1_{symbol}_{day.isoformat()}"


class Today(Market):
    """報價帶完整開高低收與本交易日時間戳。"""

    def __init__(self, h: Harness) -> None:
        super().__init__(h)
        self.partial_quote = False

        async def _quote(symbol: str) -> dict[str, float]:
            close = self.closes[self.today]
            quote = {"c": close, "l": close - 1.0, "o": close, "h": close + 1.0}
            quote["t"] = int(at(self.today, 16, 0).timestamp())
            if self.partial_quote:
                del quote["h"]
            return quote

        h.mocks["quote"].side_effect = _quote


@pytest.fixture
def data() -> Generator[dict[str, Any], None, None]:
    """日線快照與 CallWall 替身；收盤 100、風險 5、牆 102 → R/R 0.4。"""
    state: dict[str, Any] = {"color": "DarkBlue", "tail": 100.0}

    async def _snapshot(
        symbol: str, trade_date: date, bar: TodayBar, timeout: float
    ) -> Optional[DailySnapshot]:
        closes = [50.0 + i for i in range(40)] + [state["tail"]]
        stamps = pd.bdate_range(end=pd.Timestamp(trade_date), periods=len(closes))
        return DailySnapshot(
            closes=tuple(closes),
            dates=tuple(ts.date() for ts in stamps),
            atr_1d=4.0,
            swing_low=95.0,
            momentum_color=state["color"],
        )

    snapshot = AsyncMock(side_effect=_snapshot)
    wall = AsyncMock(return_value=WallInput(102.0, (FAR,)))
    with (
        patch(f"{PHASE}.load_daily_snapshot", new=snapshot),
        patch(f"{PHASE}.load_wall", new=wall),
    ):
        state["snapshot"] = snapshot
        state["wall"] = wall
        yield state


def _pos(symbol: str = "NVDA") -> push_state.EnginePosition:
    (pos,) = [p for p in push_state.get_engine_positions(1, MODE) if p.symbol == symbol]
    return pos


def _state() -> tuple[Optional[int], Optional[str], Optional[str]]:
    pos = _pos()
    return (
        pos.space_exhausted_streak,
        pos.space_last_eval_date,
        pos.space_notified_date,
    )


async def test_notifies_on_second_day_once(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    assert _state() == (1, WED.isoformat(), None)
    assert not _calls(h, _key())

    await market.run(cog, THU, ABOVE)
    (call,) = _calls(h, _key(THU))
    assert call.args[1:] == (1, "push_engine_p2_watch")
    assert "優先輪動候選" in str(call.kwargs["embed"].title)
    text = _text(h, _key(THU))
    for part in ("0.40x", "CallWall DTE>=5", "減速", "連續 2 個", "非賣出指示"):
        assert part in text
    assert text.count("賣") == 1
    assert _state() == (2, THU.isoformat(), THU.isoformat())
    assert not h.scheduled_keys
    assert not h.mocks["claim"].await_count

    await market.run(cog, FRI, ABOVE)
    assert _state() == (3, FRI.isoformat(), THU.isoformat())
    assert not _calls(h, _key(FRI))


async def test_same_day_rerun_and_restart_do_not_change_streak(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    await market.run(h.new_cog(), WED, ABOVE)
    data["color"] = "LightBlue"
    await market.run(h.new_cog(), WED, ABOVE, minute=22)
    assert _state() == (1, WED.isoformat(), None)


async def test_reset_then_new_run_notifies_again(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, THU, ABOVE)
    data["color"] = "Golden"
    data["wall"].reset_mock()
    await market.run(cog, FRI, ABOVE)
    assert _state() == (0, FRI.isoformat(), None)
    data["wall"].assert_not_awaited()

    data["color"] = "Red"
    await market.run(cog, MON, ABOVE)
    tuesday = MON + timedelta(days=1)
    await market.run(cog, tuesday, ABOVE)
    assert "轉負" in _text(h, _key(tuesday))
    assert len(_calls(h, _key(THU))) == 1


async def test_data_gap_keeps_state_and_breaks_chain(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    data["wall"].return_value = None
    await market.run(cog, THU, ABOVE)
    assert _state() == (1, WED.isoformat(), None)
    assert any(
        r["payload"]["node"] == "SPACE_EXHAUSTION"
        for r in h.log_entries("EXIT_DATA_INVALID")
    )
    data["wall"].return_value = WallInput(102.0, (FAR,))
    await market.run(cog, FRI, ABOVE)
    assert _state() == (1, FRI.isoformat(), None)
    assert not _calls(h, _key(FRI))


async def test_quote_without_high_is_gap(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    market.partial_quote = True
    await market.run(h.new_cog(), WED, ABOVE)
    data["snapshot"].assert_not_awaited()
    assert _state() == (None, None, None)


async def test_confirmed_sto_cap_is_the_ceiling(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    from tests.unit.test_space_exhaustion import _cap

    await _position()
    data["wall"].return_value = WallInput(130.0, (FAR,))
    market = Today(h)
    cog = h.new_cog()
    with patch.object(push_state, "get_confirmed_sto_caps", return_value=[_cap(101.0)]):
        await market.run(cog, WED, ABOVE)
        await market.run(cog, THU, ABOVE)
    text = _text(h, _key(THU))
    assert "已確認 STO 硬封頂" in text and "$101.00" in text


async def test_undelivered_is_retried_after_restart(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    await market.run(h.new_cog(), WED, ABOVE)
    h.mocks["notify"].return_value = False
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ):
        await market.run(h.new_cog(), THU, ABOVE)
        assert _state() == (2, THU.isoformat(), None)
        h.mocks["notify"].return_value = True
        await market.run(h.new_cog(), THU, ABOVE, minute=22)
    assert len(_calls(h, _key(THU))) == 2
    assert _state() == (2, THU.isoformat(), THU.isoformat())


@pytest.mark.parametrize(
    "flag,marker", [(True, "持有未平倉"), (None, "無法確認"), (False, None)]
)
async def test_cc_exclusion_line(
    h: Harness,
    buy_and_hold: dict[str, Any],
    data: dict[str, Any],
    flag: Optional[bool],
    marker: Optional[str],
) -> None:
    await _position()
    if flag is None:
        h.portfolio[1] = RuntimeError("db")
    elif flag:
        h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, THU, ABOVE)
    text = _text(h, _key(THU))
    if marker is None:
        assert "備兌排除" not in text
    else:
        assert "備兌排除" in text and marker in text


async def test_skipped_when_exit_scheduled_next_day(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    h.add_action(
        1, symbol="NVDA", execute=FRI, kind=push_state.ACTION_BREAKDOWN_EXECUTE
    )
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, THU, ABOVE)
    assert _state() == (2, THU.isoformat(), None)
    assert not _calls(h, _key(THU))


async def test_buy_and_hold_not_notified(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    buy_and_hold["NVDA"] = True
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, THU, ABOVE)
    assert _state() == (2, THU.isoformat(), None)
    assert not _calls(h, _key(THU))


async def test_waits_for_exit_check(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    market.available = False  # EMA 出場檢核缺日線，結論未定
    await market.run(cog, THU, ABOVE)
    assert _state() == (2, THU.isoformat(), None)
    assert not _calls(h, _key(THU))
    market.available = True
    await market.run(cog, THU, ABOVE, minute=22)
    assert len(_calls(h, _key(THU))) == 1


async def test_skipped_when_exit_decided_without_schedule_row(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, THU, BELOW)
    assert not h.actions  # 排程替身不寫入列
    assert _calls(h, _p0(THU))
    assert _state() == (2, THU.isoformat(), None)
    assert not _calls(h, _key(THU))


async def test_ema8_act_does_not_suppress_notice(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, 86.0)
    await market.run(cog, THU, 86.0)
    assert "處置" in str(_calls(h, _ema8(THU))[0].kwargs["embed"].title)
    assert len(_calls(h, _key(THU))) == 1


async def test_budget_exhaustion_skips_with_warning(
    h: Harness,
    buy_and_hold: dict[str, Any],
    data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    with patch(f"{PHASE}.TICK_LOAD_BUDGET_SECONDS", 0.0):
        await market.run(cog, WED, ABOVE)
    data["snapshot"].assert_not_awaited()
    assert _state() == (None, None, None) and _pos().ema8_eval_date is None
    assert "NVDA 本輪載入預算用盡" in caplog.text
    assert not h.log_entries("EXIT_DATA_INVALID")
    await market.run(cog, WED, ABOVE, minute=22)
    assert _state() == (1, WED.isoformat(), None)


async def test_ema8_failure_does_not_block_space(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    with patch(f"{PHASE}.next_ema8_streak", side_effect=RuntimeError("boom")):
        await Today(h).run(h.new_cog(), WED, ABOVE)
    assert _state() == (1, WED.isoformat(), None)
    assert _pos().ema8_eval_date is None


async def test_reopened_position_starts_over(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    data["tail"] = 60.0  # 低於 8 EMA；上緣貼近此價使空間耗盡同時成立
    data["wall"].return_value = WallInput(61.0, (FAR,))
    await market.run(cog, WED, ABOVE)
    assert _state() == (1, WED.isoformat(), None) and _pos().ema8_below_streak == 1
    # 同一列在隔日被改為新的開倉日（兩次同步之間賣光又買回）
    await _position(opened=THU.isoformat())
    await market.run(cog, THU, ABOVE)
    assert _state() == (1, THU.isoformat(), None)
    assert _pos().ema8_below_streak == 1
    assert not _calls(h, _key(THU))


async def test_tier2_not_evaluated(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position(tier=TIER2)
    await Today(h).run(h.new_cog(), WED, ABOVE)
    data["snapshot"].assert_not_awaited()


@pytest.mark.parametrize(
    "channel", [push_state.CHANNEL_RS_LEADER, push_state.CHANNEL_CH4]
)
async def test_other_tier1_channels_before_time_stop(
    h: Harness,
    buy_and_hold: dict[str, Any],
    data: dict[str, Any],
    channel: str,
) -> None:
    await _position(channel=channel, tier=None)
    market = Today(h)
    h.holding_days = 1
    await market.run(h.new_cog(), WED, ABOVE)
    assert _state() == (1, WED.isoformat(), None)


async def test_ema8_streak_is_persisted_daily(
    h: Harness, buy_and_hold: dict[str, Any], data: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    data["tail"] = 60.0
    await market.run(cog, WED, ABOVE)
    assert (_pos().ema8_below_streak, _pos().ema8_eval_date) == (1, WED.isoformat())
    await market.run(cog, THU, ABOVE)
    assert _pos().ema8_below_streak == 2
    data["tail"] = 120.0
    await market.run(cog, FRI, ABOVE)
    assert _pos().ema8_below_streak == 0
