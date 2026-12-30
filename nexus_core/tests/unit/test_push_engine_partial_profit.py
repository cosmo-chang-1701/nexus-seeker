"""部分停利建議卡的盤後節點接線。"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.push_engine.card_payload import CardRefused
from market_analysis.push_engine.partial_profit import (
    MaxPainInput,
    PressureInputs,
    SkewInput,
    WallInput,
)
from tests.unit.test_push_engine_dry_run import WED, Harness, M, at, h, stock_row
from tests.unit.test_push_engine_tier1_ema_exit import (
    ABOVE,
    BELOW,
    CC_ACTIVE,
    CC_UNKNOWN,
    THU,
    TIER1,
    TIER2,
    Market,
    _activated,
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
FAR = WED + timedelta(days=9)
PREV = WED - timedelta(days=1)

HOT = PressureInputs(
    wall=WallInput(130.0, (FAR,)),
    max_pain=MaxPainInput(95.0, FAR),
    skew=SkewInput(95.0, "2027-01-01"),
    put_bto=(),
)
CLEAN = PressureInputs(
    wall=WallInput(130.0, (FAR,)),
    max_pain=MaxPainInput(95.0, FAR),
    skew=SkewInput(50.0, "2027-01-01"),
    put_bto=(),
)


def _key(day: date = WED, symbol: str = "NVDA") -> str:
    return f"push_live_partial_profit_1_{symbol}_{day.isoformat()}"


def _stop(stop: float = 90.0, qty: float = 9.0, symbol: str = "NVDA") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "created_at": "2026-12-01 15:00:00",
        "stop_price": stop,
        "quantity": qty,
    }


@pytest.fixture
def pp(h: Harness) -> Generator[dict[str, Any], None, None]:
    """登記停損單與市場資料替身。"""
    state: dict[str, Any] = {"orders": [_stop()]}
    loader = AsyncMock(return_value=HOT)
    h.holdings[1] = [stock_row("NVDA", 9.0, 85.0)]
    with (
        patch(f"{M}.get_user_active_orders", side_effect=lambda uid: state["orders"]),
        patch(f"{PHASE}.load_pressure_inputs", new=loader),
    ):
        state["loader"] = loader
        yield state


class Today(Market):
    """報價帶本交易日時間戳（`stale` 時為前一日）。"""

    def __init__(self, h: Harness, tail: tuple[float, ...] = ()) -> None:
        super().__init__(h, tail)
        self.stale = False

        async def _quote(symbol: str) -> dict[str, float]:
            close = self.closes[self.today]
            day = self.today - timedelta(days=1 if self.stale else 0)
            stamp = int(at(day, 16, 0).timestamp())
            return {"c": close, "l": close - 0.5, "t": stamp}

        h.mocks["quote"].side_effect = _quote


def _stored(symbol: str = "NVDA") -> Optional[str]:
    (pos,) = [p for p in push_state.get_engine_positions(1, MODE) if p.symbol == symbol]
    return pos.partial_profit_notified_date


def _gaps(h: Harness) -> list[dict[str, Any]]:
    return [
        r
        for r in h.log_entries(mod.EVENT_DATA_GAP)
        if r["payload"]["node"] == "PARTIAL_PROFIT"
    ]


@pytest.mark.parametrize(
    "channel,tier",
    [
        (push_state.CHANNEL_CH1, TIER1),
        (push_state.CHANNEL_RS_LEADER, None),
        (push_state.CHANNEL_CH4, None),
    ],
)
async def test_card_sent_once_per_lifetime(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    channel: str,
    tier: Optional[str],
) -> None:
    await _position(channel=channel, tier=tier)
    market = Today(h)
    if channel == push_state.CHANNEL_CH4:
        h.holding_days = 1  # 尚未到 T+3 時間停損
    await market.run(h.new_cog(), WED, ABOVE)

    (call,) = _calls(h, _key())
    assert call.args[1:] == (1, "push_engine_p2_watch")
    text = _text(h, _key())
    assert "賣出 3 股" in text and "GTC_90" in text and "$90.00" in text
    assert _stored() == WED.isoformat()
    assert not h.scheduled_keys
    assert not h.mocks["claim"].await_count

    h.delivered.clear()
    await market.run(h.new_cog(), WED, ABOVE, minute=22)
    await market.run(h.new_cog(), THU, ABOVE)
    assert len(_calls(h, _key())) == 1
    assert not _calls(h, _key(THU))


@pytest.mark.parametrize(
    "channel,tier",
    [(push_state.CHANNEL_CH1, TIER2), (push_state.CHANNEL_STAGE0, None)],
)
async def test_tier2_and_stage0_excluded(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    channel: str,
    tier: Optional[str],
) -> None:
    await _position(channel=channel, tier=tier)
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


async def test_buy_and_hold_excluded_and_unreadable_waits(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    buy_and_hold["NVDA"] = RuntimeError("db")
    await market.run(cog, WED, ABOVE)
    pp["loader"].assert_not_awaited()
    buy_and_hold["NVDA"] = True
    await market.run(cog, WED, ABOVE, minute=22)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


@pytest.mark.parametrize(
    "orders",
    [
        [],
        [_stop(85.16)],
        [_stop(qty=8.0)],
        [{**_stop(), "validity": "DAY"}],
        [_stop(100.0)],
    ],
)
async def test_needs_live_protective_order(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    orders: list[dict[str, Any]],
) -> None:
    """引擎持倉的 stop_price 已高於成本也不算；沒有前提就不抓期權資料。"""
    await _position(stop=95.0)
    pp["orders"] = orders
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


async def test_unsplittable_shares_never_fetch(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(shares=2.0)
    h.holdings[1] = [stock_row("NVDA", 2.0, 85.0)]
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()


async def test_stale_quote_waits(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    market.stale = True
    await market.run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


@pytest.mark.parametrize(
    "flag,expected", [(True, CC_ACTIVE), (None, CC_UNKNOWN), (False, None)]
)
async def test_cc_line_is_first(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    flag: Optional[bool],
    expected: Optional[str],
) -> None:
    await _position()
    if flag is None:
        h.portfolio[1] = RuntimeError("db")
    elif flag:
        h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]
    await Today(h).run(h.new_cog(), WED, ABOVE)
    bullets = [x for x in _text(h, _key()).splitlines() if x.startswith("•")]
    found = [b for b in bullets if "Covered Call" in b]
    assert found == ([f"• {expected}"] if expected else [])
    if expected:
        assert bullets[0] == f"• {expected}"


async def test_gap_logs_once_then_recovers(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    pp["loader"].return_value = PressureInputs()
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, WED, ABOVE, minute=22)
    assert len(_gaps(h)) == 1
    assert not _calls(h, _key())
    pp["loader"].return_value = HOT
    await market.run(cog, WED, ABOVE, minute=27)
    assert len(_calls(h, _key())) == 1


async def test_clean_is_not_refetched(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    pp["loader"].return_value = CLEAN
    market = Today(h)
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    await market.run(cog, WED, ABOVE, minute=22)
    assert pp["loader"].await_count == 1
    assert not _calls(h, _key())
    assert not _gaps(h)


async def test_undelivered_is_retried_and_marked_only_after_delivery(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    await market.run(cog, WED, ABOVE)
    assert _stored() is None
    h.mocks["notify"].return_value = True
    await market.run(cog, WED, ABOVE, minute=22)
    assert _stored() == WED.isoformat()
    assert len(_calls(h, _key())) == 2
    assert pp["loader"].await_count == 1


async def test_channel_off_is_not_stored(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        await market.run(cog, WED, ABOVE)
        await market.run(cog, WED, ABOVE, minute=22)
    assert _stored() is None
    assert len(_calls(h, _key())) == 1
    h.mocks["notify"].return_value = True
    await market.run(cog, THU, ABOVE)
    assert _stored() == THU.isoformat()


@pytest.mark.parametrize(
    "kind", [push_state.ACTION_BREAKDOWN_EXECUTE, push_state.ACTION_CH4_TIME_STOP]
)
@pytest.mark.parametrize(
    "status", [push_state.ACTION_STATUS_PENDING, push_state.ACTION_STATUS_REMINDED]
)
async def test_skipped_when_exit_is_scheduled(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    kind: str,
    status: str,
) -> None:
    await _position()
    h.add_action(1, symbol="NVDA", kind=kind, execute=THU, status=status)
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


@pytest.mark.parametrize(
    "kind", [push_state.ACTION_BREAKDOWN_EXECUTE, push_state.ACTION_CH4_TIME_STOP]
)
@pytest.mark.parametrize(
    "status",
    [
        push_state.ACTION_STATUS_PENDING,
        push_state.ACTION_STATUS_REMINDED,
        push_state.ACTION_STATUS_EXECUTED,
    ],
)
async def test_skipped_when_exit_was_due_today(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    kind: str,
    status: str,
) -> None:
    """本日排定的清倉（含已回報成交），收盤站回均線仍不建議部分停利。"""
    await _position()
    h.add_action(1, symbol="NVDA", kind=kind, execute=WED, status=status)
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


@pytest.mark.parametrize("failing_day", [WED, THU])
async def test_action_read_failure_retries(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    failing_day: date,
) -> None:
    await _position()
    market = Today(h)
    cog = h.new_cog()

    def _fail(mode: str, day: str, statuses: Any = ("PENDING",)) -> Any:
        if day == failing_day.isoformat():
            raise RuntimeError("db")
        return []

    with patch.object(push_state, "get_actions_for_date", side_effect=_fail):
        await market.run(cog, WED, ABOVE)
    assert not _calls(h, _key())
    await market.run(cog, WED, ABOVE, minute=22)
    assert len(_calls(h, _key())) == 1


async def test_one_position_failure_does_not_stop_others(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(symbol="MSFT")
    await _position()
    h.holdings[1] = [stock_row("MSFT", 9.0, 85.0), stock_row("NVDA", 9.0, 85.0)]
    pp["orders"] = [_stop(symbol="MSFT"), _stop()]

    async def _load(symbol: str, *args: Any, **kwargs: Any) -> PressureInputs:
        if symbol == "MSFT":
            raise RuntimeError("boom")
        return HOT

    pp["loader"].side_effect = _load
    await Today(h).run(h.new_cog(), WED, ABOVE)
    assert len(_calls(h, _key())) == 1
    assert not _calls(h, _key(symbol="MSFT"))


# ── 與 EMA 出場的先後 ────────────────────────────────────────────────
async def test_ema8_watch_does_not_suppress_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(stop=60.0)
    pp["orders"] = [_stop(86.0)]
    h.holdings[1] = [stock_row("NVDA", 9.0, 80.0)]
    market = Today(h, (87.0,))
    cog = h.new_cog()
    await market.run(cog, WED, 86.5)  # 低於 8 EMA 第 1 日：觀察卡不擋
    assert len(_calls(h, _ema8(WED))) == 1
    assert len(_calls(h, _key())) == 1


async def test_ema8_act_suppresses_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    pp["orders"] = [_stop(86.0)]
    h.holdings[1] = [stock_row("NVDA", 9.0, 80.0)]
    market = Today(h, (86.0,))
    cog = h.new_cog()
    pp["loader"].return_value = CLEAN
    await market.run(cog, WED, 86.5)
    pp["loader"].return_value = HOT
    await market.run(cog, THU, 86.5)
    assert "處置" in _calls(h, _ema8(THU))[0].kwargs["embed"].title
    assert not _calls(h, _key(THU))
    # 重啟後（記憶體清空）仍不出卡
    await market.run(h.new_cog(), THU, 86.5, minute=22)
    assert not _calls(h, _key(THU))


async def test_ema21_exit_suppresses_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    pp["orders"] = [_stop(60.0)]
    h.holdings[1] = [stock_row("NVDA", 9.0, 50.0)]
    await Today(h).run(h.new_cog(), WED, BELOW)
    assert len(_calls(h, _p0(WED))) == 1
    assert not _calls(h, _key())
    pp["loader"].assert_not_awaited()


async def test_data_gap_then_exit_never_sends_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    pp["orders"] = [_stop(60.0)]
    h.holdings[1] = [stock_row("NVDA", 9.0, 50.0)]
    market = Today(h)
    market.available = False
    cog = h.new_cog()
    await market.run(cog, WED, BELOW)
    assert not _calls(h, _key())
    pp["loader"].assert_not_awaited()
    market.available = True
    await market.run(cog, WED, BELOW, minute=22)
    assert len(_calls(h, _p0(WED))) == 1
    assert not _calls(h, _key())


async def test_waits_for_ema_evaluation_then_sends(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    await _activated()
    market = Today(h)
    market.available = False
    cog = h.new_cog()
    await market.run(cog, WED, ABOVE)
    assert not _calls(h, _key())
    market.available = True
    await market.run(cog, WED, ABOVE, minute=22)
    assert len(_calls(h, _key())) == 1


async def test_activation_failure_blocks_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    with patch.object(push_state, "get_rule_activation", side_effect=RuntimeError("x")):
        await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()


async def test_ch4_waits_for_time_stop_evaluation(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    market = Today(h)
    h.holding_days = 1
    cog = h.new_cog()
    with patch.object(push_state, "get_ch4_meta", side_effect=RuntimeError("db")):
        await market.run(cog, WED, ABOVE)
    assert not _calls(h, _key())
    await market.run(cog, WED, ABOVE, minute=22)
    assert len(_calls(h, _key())) == 1


async def test_sell_card_already_issued_today(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    await h._log(
        push_state.DryRunLogEntry(
            trade_date=WED.isoformat(),
            event_kind=mod.EVENT_EXIT,
            verdict=mod.VERDICT_WOULD_PUSH,
            reasons=("尾盤出場",),
            user_id=1,
            symbol="NVDA",
            payload={"action": "ROTATE_TO_BOXX"},
        )
    )
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


async def test_ch4_time_stop_suppresses_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    market = Today(h)
    h.holding_days = 3
    await market.run(h.new_cog(), WED, ABOVE)
    assert _calls(h, f"push_live_ch4_timestop_1_NVDA_{WED.isoformat()}")
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


async def test_refused_breakdown_card_still_blocks_partial(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    """破底觸發但卡片被拒：沒有排程列也沒有日誌列，仍不得建議部分停利。"""
    await _position()
    market = Today(h)
    h.holding_days = 2
    index = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    frame = pd.DataFrame({"Low": [105.0] * 10, "Close": [106.0] * 10}, index=index)
    with (
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(return_value=frame),
        ),
        patch(f"{M}.build_p0_card", side_effect=CardRefused("x")),
    ):
        await market.run(h.new_cog(), WED, ABOVE)
    assert not h.scheduled_keys
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())


# ── 本日賣出 CC 建議與登記落差 ───────────────────────────────────────
@pytest.mark.parametrize("unreadable", [False, True])
async def test_cc_suggested_today_adds_conditional_line(
    h: Harness,
    buy_and_hold: dict[str, Any],
    pp: dict[str, Any],
    unreadable: bool,
) -> None:
    await _position()
    cc_key = f"push_live_cc_sell_1_NVDA_{WED.isoformat()}"
    cog = h.new_cog()
    original = cog._was_delivered

    async def _was(key: str) -> bool:
        if key == cc_key:
            if unreadable:
                raise mod._LogUnavailable("x")
            return True
        return bool(await original(key))

    with patch.object(cog, "_was_delivered", side_effect=_was):
        await Today(h).run(cog, WED, ABOVE)
    bullets = [x for x in _text(h, _key()).splitlines() if x.startswith("•")]
    assert bullets[0] == f"• {CC_UNKNOWN}"


# ── 落庫失敗不得出第二張卡 ──────────────────────────────────────────
async def test_previous_day_delivery_blocks_second_card(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position()
    h.delivered.add(_key(PREV))
    await Today(h).run(h.new_cog(), WED, ABOVE)
    pp["loader"].assert_not_awaited()
    assert not _calls(h, _key())
    assert _stored() == PREV.isoformat()


async def test_previous_day_key_ignored_for_new_position(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(opened=WED.isoformat())
    h.delivered.add(_key(PREV))
    await Today(h).run(h.new_cog(), WED, ABOVE)
    assert len(_calls(h, _key())) == 1


# ── 載入時限 ────────────────────────────────────────────────────────
async def test_tick_budget_defers_and_reorders(
    h: Harness, buy_and_hold: dict[str, Any], pp: dict[str, Any]
) -> None:
    await _position(symbol="MSFT")
    await _position()
    h.holdings[1] = [stock_row("MSFT", 9.0, 85.0), stock_row("NVDA", 9.0, 85.0)]
    pp["orders"] = [_stop(symbol="MSFT"), _stop()]
    seen: list[tuple[str, bool]] = []

    async def _load(symbol: str, *args: Any, **kwargs: Any) -> PressureInputs:
        in_budget = kwargs["timeout_seconds"] > 0
        seen.append((symbol, in_budget))
        if not in_budget:
            return PressureInputs()
        if symbol == "MSFT":
            await asyncio.sleep(1.1)  # 用盡本輪預算且沒有取得任何資料
            return PressureInputs()
        return HOT

    pp["loader"].side_effect = _load
    market = Today(h)
    cog = h.new_cog()
    with patch(f"{PHASE}.TICK_LOAD_BUDGET_SECONDS", 1.0):
        await market.run(cog, WED, ABOVE)
        assert seen == [("MSFT", True), ("NVDA", False)]
        assert not _calls(h, _key())
        seen.clear()
        await market.run(cog, WED, ABOVE, minute=22)
    # 上一輪沒分到預算的標的優先
    assert seen[0] == ("NVDA", True)
    assert len(_calls(h, _key())) == 1
