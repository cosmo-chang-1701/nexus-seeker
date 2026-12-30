"""Tier 2 日線 8／21 EMA 出場：純函式與盤後驗證節點接線。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.push_engine.exits_positions import (
    Tier2EmaKind,
    Tier2EmaResult,
    build_tier2_ema21_exit_decision,
    evaluate_tier2_ema_exit,
    tier2_ema8_card_lines,
)
from market_analysis.push_engine.tier2_signal import Tier2DailyBars
from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,
    stock_row,
)

__all__ = ["h"]

THU = WED + timedelta(days=1)
TIER2 = "TIER2_HTF_PROBE"
CC_ACTIVE = "先平倉 Covered Call 再賣股"
CC_UNKNOWN = "若有賣出中的 Covered Call，請先平倉再賣股"
P0_KEY = f"push_live_pos_exit_1_NVDA_VERIFY_TIER2_EMA21_EXIT_{WED.isoformat()}"
BD_KEY = f"push_live_pos_exit_1_NVDA_VERIFY_BREAKDOWN_EXECUTE_{WED.isoformat()}"
P2_KEY = f"push_live_tier2_ema8_1_NVDA_{WED.isoformat()}"


# ── 純函式 ───────────────────────────────────────────────────────────
DATES = tuple(date(2026, 11, 23) + timedelta(days=i) for i in range(4))


def _evaluate(
    closes: list[float],
    ema_8: list[float],
    ema_21: list[float],
    *,
    lows: Optional[list[Optional[float]]] = None,
    opened: Optional[date] = None,
    stop: Optional[float] = 90.0,
    shares: Optional[float] = 10.0,
) -> Tier2EmaResult:
    return evaluate_tier2_ema_exit(
        closes,
        ema_8,
        ema_21,
        DATES[-len(closes) :],
        lows if lows is not None else [c - 1.0 for c in closes],
        opened,
        stop,
        shares,
    )


@pytest.mark.parametrize(
    "close,fast,slow,kind",
    [
        (100.0, 100.0, 100.0, Tier2EmaKind.NONE),  # 恰好等於兩條均線
        (100.0, 101.0, 100.0, Tier2EmaKind.WATCH_8),  # 恰好等於 21 EMA
        (100.0, 100.0, 99.0, Tier2EmaKind.NONE),  # 恰好等於 8 EMA
        (99.99, 101.0, 100.0, Tier2EmaKind.EXIT_21),
    ],
)
def test_below_is_strict(
    close: float, fast: float, slow: float, kind: Tier2EmaKind
) -> None:
    assert _evaluate([close], [fast], [slow]).kind is kind


@pytest.mark.parametrize(
    "closes,kind",
    [
        ([102.0, 102.0, 102.0, 99.0], Tier2EmaKind.WATCH_8),
        ([102.0, 102.0, 99.0, 99.0], Tier2EmaKind.ACT_8),
        ([102.0, 99.0, 99.0, 99.0], Tier2EmaKind.LOG_8),
    ],
)
def test_streak_kinds_and_breakdown_low(
    closes: list[float], kind: Tier2EmaKind
) -> None:
    result = _evaluate(
        closes, [100.0] * 4, [95.0] * 4, lows=[98.0, 97.0, 96.0, 95.5], stop=None
    )
    assert result.kind is kind
    assert result.breakdown_low == [98.0, 97.0, 96.0, 95.5][-result.streak]


def test_days_before_opened_date_do_not_count() -> None:
    closes, fast, slow = [99.0] * 4, [100.0] * 4, [95.0] * 4
    assert _evaluate(closes, fast, slow).kind is Tier2EmaKind.LOG_8
    result = _evaluate(closes, fast, slow, opened=DATES[-1])
    assert (result.kind, result.streak) == (Tier2EmaKind.WATCH_8, 1)


@pytest.mark.parametrize(
    "low,stop,expected",
    [
        (98.0, 90.0, 98.0),
        (98.0, 98.0, None),  # 未高於現有停損
        (98.0, 98.5, None),  # 不得下調
        (99.0, 90.0, None),  # 低點不低於收盤
        (None, 90.0, None),
    ],
)
def test_stop_suggestion_never_lowers(
    low: Optional[float], stop: float, expected: Optional[float]
) -> None:
    result = _evaluate([99.0], [100.0], [95.0], lows=[low], stop=stop)
    assert result.new_stop == expected
    text = "\n".join(tier2_ema8_card_lines(result, False))
    assert ("把停損移至跌破日低點" in text) is (expected is not None)


def test_card_texts() -> None:
    watch = "\n".join(tier2_ema8_card_lines(_evaluate([99.0], [100.0], [95.0]), False))
    assert "若下一交易日收盤未站回 8 EMA，減半" in watch
    assert "把停損移至跌破日低點 $98.00" in watch
    act = "\n".join(
        tier2_ema8_card_lines(
            _evaluate([99.0, 99.0], [100.0] * 2, [95.0] * 2, shares=11.0, stop=None),
            True,
        )
    )
    assert "賣出 5 股" in act
    assert "STOP MARKET（GTC_90）" in act
    assert "請勿下調任何既有停損" in act
    assert CC_ACTIVE in act
    single = "\n".join(
        tier2_ema8_card_lines(
            _evaluate([99.0, 99.0], [100.0] * 2, [95.0] * 2, shares=1.0), None
        )
    )
    assert "無法減半" in single
    assert "賣出 0 股" not in single
    assert CC_UNKNOWN in single


@pytest.mark.parametrize(
    "flag,expected", [(True, CC_ACTIVE), (None, CC_UNKNOWN), (False, None)]
)
def test_exit_decision_cc_text(flag: Optional[bool], expected: Optional[str]) -> None:
    decision = build_tier2_ema21_exit_decision(
        "NVDA", _evaluate([90.0], [100.0], [95.0]), flag
    )
    assert decision.priority == "P0" and decision.should_act
    found = [r for r in decision.reasons if "Covered Call" in r]
    assert found == ([expected] if expected else [])


def test_missing_data_is_data_gap() -> None:
    assert _evaluate([], [], []).kind is Tier2EmaKind.DATA_GAP
    result = evaluate_tier2_ema_exit([1.0], None, None, [WED], [1.0], None, None, None)
    assert result.kind is Tier2EmaKind.DATA_GAP


# ── 節點接線 ─────────────────────────────────────────────────────────
def _bars(tail: tuple[float, ...] = ()) -> Tier2DailyBars:
    """緩升日線（8 EMA 約落後 1.75、21 EMA 約落後 5），`tail` 覆寫最後幾根。"""
    closes = [50.0 + 0.5 * i for i in range(80)]
    if tail:
        closes[-len(tail) :] = tail
    stamps = pd.bdate_range(end=WED - timedelta(days=1), periods=len(closes))
    return Tier2DailyBars(
        dates=tuple(ts.date() for ts in stamps),
        closes=tuple(closes),
        lows=tuple(c - 1.0 for c in closes),
    )


async def _position(
    *,
    channel: str = push_state.CHANNEL_CH1,
    tier: Optional[str] = TIER2,
    stage: Optional[int] = 1,
    shares: float = 10.0,
    stop: Optional[float] = 80.0,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=channel,
            stage=stage,
            shares=shares,
            avg_cost=85.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date="2026-11-02",
            stop_price=stop,
            position_tier=tier,
        ),
    )


def _market(h: Harness, close: float, low: Optional[float] = None) -> None:
    h.holding_days = 20

    async def _quote(symbol: str) -> dict[str, float]:
        return {"c": close, "l": low if low is not None else close - 0.5}

    h.mocks["quote"].side_effect = _quote


def _loader(bars: Optional[Tier2DailyBars]) -> Any:
    return patch(f"{M}.load_tier2_daily_bars", new=AsyncMock(return_value=bars))


def _calls(h: Harness, key: str) -> list[Any]:
    return [
        c for c in h.mocks["notify"].await_args_list if c.kwargs.get("dedup_key") == key
    ]


def _short_call(h: Harness) -> None:
    """登記部位裡有一口進行中的 NVDA 賣出買權（備兌提醒依此判定）。"""
    h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]


async def _node_done(cog: Any) -> bool:
    tick = await _tick_at(cog, at(WED, 16, 27))
    return bool(cog._node_done(mod.NODE_POS_VERIFY, tick))


def _stored_actions(h: Harness) -> Any:
    """排程替身實際寫入動作列（含 reason），並支援改寫 reason。"""

    async def _schedule(*args: Any) -> bool:
        created = await h._schedule(*args)
        if created:
            _, _, symbol, kind, reason, _, execute = args
            h.add_action(
                1, symbol=symbol, kind=kind, execute=date.fromisoformat(execute)
            )
            h.actions[1] = replace(h.actions[1], reason=reason)
        return created

    async def _update_reason(action_id: int, reason: str) -> int:
        h.actions[action_id] = replace(h.actions[action_id], reason=reason)
        return 1

    h.mocks["schedule"].side_effect = _schedule
    return patch.object(push_state, "update_action_reason", side_effect=_update_reason)


async def _assert_next_day_cc(h: Harness) -> None:
    """次日 10:00 的提醒卡與執行卡都帶備兌提醒，排程列只有一條。"""
    assert h.actions[1].reason is not None
    assert h.actions[1].reason.count(CC_ACTIVE) == 1
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    await h.new_cog().run_tick(at(THU, 10, 0))
    for kind in ("reminder", "execution"):
        (card,) = _calls(h, f"push_live_action_{kind}_1_1_{THU.isoformat()}")
        assert CC_ACTIVE in card.kwargs["embed"].description


async def test_ema21_break_schedules_sends_p0_and_execution_card_has_cc(
    h: Harness,
) -> None:
    await _position()
    _short_call(h)
    _market(h, 80.0)

    cog = h.new_cog()
    with _stored_actions(h), _loader(_bars()):
        await cog.run_tick(at(WED, 16, 17, 30))

    assert (1, "NVDA", push_state.ACTION_BREAKDOWN_EXECUTE, THU.isoformat()) in (
        h.scheduled_keys
    )
    (p0,) = _calls(h, P0_KEY)
    assert p0.args[1:] == (1, "push_engine_p0_risk")
    assert CC_ACTIVE in p0.kwargs["embed"].description
    assert await _node_done(cog)

    await _assert_next_day_cc(h)


async def test_undelivered_p0_is_resent_once(h: Harness) -> None:
    await _position()
    _market(h, 80.0)
    cog = h.new_cog()
    with _loader(_bars()):
        h.mocks["notify"].return_value = False
        await cog.run_tick(at(WED, 16, 17, 30))
        assert P0_KEY not in h.delivered
        assert not await _node_done(cog)
        h.mocks["notify"].return_value = True
        await cog.run_tick(at(WED, 16, 22, 30))
        await h.new_cog().run_tick(at(WED, 16, 27, 30))

    assert len(_calls(h, P0_KEY)) == 2  # 一次失敗、一次送達
    assert P0_KEY in h.delivered


@pytest.mark.parametrize(
    "channel,tier,stage",
    [
        (push_state.CHANNEL_CH1, "STAGE0_A", 1),
        (push_state.CHANNEL_STAGE0, None, 0),
        (push_state.CHANNEL_STAGE0, "TIER1_ATTACK", 0),
        (push_state.CHANNEL_STAGE0, TIER2, 0),
        (push_state.CHANNEL_RS_LEADER, TIER2, None),
        (push_state.CHANNEL_CH4, TIER2, None),
    ],
)
async def test_other_positions_are_never_evaluated(
    h: Harness, channel: str, tier: Optional[str], stage: Optional[int]
) -> None:
    await _position(channel=channel, tier=tier, stage=stage)
    _market(h, 80.0)
    loader = AsyncMock(return_value=_bars())
    with patch(f"{M}.load_tier2_daily_bars", new=loader):
        await h.new_cog().run_tick(at(WED, 16, 17, 30))
    loader.assert_not_awaited()
    assert not _calls(h, P0_KEY)
    assert not _calls(h, P2_KEY)


def _breakdown_history() -> Any:
    index = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    frame = pd.DataFrame({"Low": [85.0] * 10, "Close": [88.0] * 10}, index=index)
    return patch(
        f"{M}.market_data_service.get_history_df",
        new=AsyncMock(return_value=frame),
    )


async def test_delivered_breakdown_suppresses_ema21_exit(h: Harness) -> None:
    await _position()
    _market(h, 80.0)
    h.holding_days = 2
    cog = h.new_cog()
    with _loader(_bars()), _breakdown_history():
        await cog.run_tick(at(WED, 16, 17, 30))
    assert len(_calls(h, BD_KEY)) == 1
    assert not _calls(h, P0_KEY)
    assert not _calls(h, P2_KEY)


async def test_undelivered_breakdown_does_not_suppress_ema21_exit(h: Harness) -> None:
    await _position()
    _market(h, 80.0)
    h.holding_days = 2
    notify = h.mocks["notify"]

    def _deliver(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("dedup_key") == BD_KEY:
            return False
        h.delivered.add(kwargs["dedup_key"])
        return True

    notify.side_effect = _deliver
    _short_call(h)
    with _stored_actions(h), _loader(_bars()), _breakdown_history():
        await h.new_cog().run_tick(at(WED, 16, 17, 30))
        await h.new_cog().run_tick(at(WED, 16, 22, 30))
        assert len(_calls(h, P0_KEY)) == 1
        assert P0_KEY in h.delivered
        await _assert_next_day_cc(h)


async def test_delivered_breakdown_execution_still_warns_about_cc(h: Harness) -> None:
    await _position()
    _short_call(h)
    _market(h, 80.0)
    h.holding_days = 2
    with _stored_actions(h), _loader(_bars()), _breakdown_history():
        await h.new_cog().run_tick(at(WED, 16, 17, 30))
        await h.new_cog().run_tick(at(WED, 16, 22, 30))
        assert len(_calls(h, BD_KEY)) == 1
        assert not _calls(h, P0_KEY)
        await _assert_next_day_cc(h)


async def test_cc_append_failure_keeps_p0_and_retries(h: Harness) -> None:
    await _position()
    _market(h, 80.0)
    h.holding_days = 2
    h.portfolio[1] = RuntimeError("db")  # 部位讀不到：提醒走條件句
    # 排程列已由先前版本寫入、內容沒有備兌提醒
    h.add_action(
        1, symbol="NVDA", kind=push_state.ACTION_BREAKDOWN_EXECUTE, execute=THU
    )
    h.scheduled_keys.add(
        (1, "NVDA", push_state.ACTION_BREAKDOWN_EXECUTE, THU.isoformat())
    )
    cog = h.new_cog()
    with _stored_actions(h), _loader(_bars()), _breakdown_history():
        with patch.object(
            push_state, "update_action_reason", side_effect=RuntimeError("db busy")
        ):
            await cog.run_tick(at(WED, 16, 17, 30))
        assert len(_calls(h, BD_KEY)) == 1
        assert not await _node_done(cog)
        await cog.run_tick(at(WED, 16, 22, 30))
    assert await _node_done(cog)
    assert h.actions[1].reason is not None
    assert h.actions[1].reason.count(CC_UNKNOWN) == 1


@pytest.mark.parametrize("days_old,stale", [(1, True), (0, False)])
async def test_previous_day_quote_is_data_gap(
    h: Harness, days_old: int, stale: bool
) -> None:
    await _position()
    h.holding_days = 20
    stamp = int((at(WED, 16, 0) - timedelta(days=days_old)).timestamp())

    async def _quote(symbol: str) -> dict[str, float]:
        return {"c": 80.0, "l": 79.0, "t": stamp}

    h.mocks["quote"].side_effect = _quote
    cog = h.new_cog()
    with _loader(_bars()):
        await cog.run_tick(at(WED, 16, 17, 30))
    assert bool(h.log_entries(mod.EVENT_DATA_GAP)) is stale
    assert bool(_calls(h, P0_KEY)) is not stale
    assert await _node_done(cog) is not stale


@pytest.mark.parametrize(
    "tail,close,action",
    [
        ((), 86.5, "TIER2_EMA8_WATCH"),
        ((86.5,), 86.3, "TIER2_EMA8_ACT"),
        ((86.0, 86.0), 86.0, None),
    ],
)
async def test_ema8_streak_cards(
    h: Harness, tail: tuple[float, ...], close: float, action: Optional[str]
) -> None:
    await _position()
    _market(h, close)
    h.portfolio[1] = RuntimeError("db")  # 部位讀不到：提醒走條件句
    cog = h.new_cog()
    with _loader(_bars(tail)):
        await cog.run_tick(at(WED, 16, 17, 30))
    assert not _calls(h, P0_KEY)
    assert not h.scheduled_keys
    assert await _node_done(cog)
    if action is None:
        assert not _calls(h, P2_KEY)
        return
    (card,) = _calls(h, P2_KEY)
    assert card.args[1:] == (1, "push_engine_p2_watch")
    assert CC_UNKNOWN in card.kwargs["embed"].description
    if action == "TIER2_EMA8_WATCH":
        assert "把停損移至跌破日低點 $86.00" in card.kwargs["embed"].description
    (row,) = h.log_entries(mod.EVENT_TIER2_EMA8)
    assert row["payload"]["action"] == action


async def test_undelivered_act_card_is_retried_and_never_repeated(h: Harness) -> None:
    await _position()
    _market(h, 86.3)
    cog = h.new_cog()
    with _loader(_bars((86.5,))):
        h.mocks["notify"].return_value = False
        await cog.run_tick(at(WED, 16, 17, 30))
        assert not await _node_done(cog)
        h.mocks["notify"].return_value = True
        await cog.run_tick(at(WED, 16, 22, 30))
        assert await _node_done(cog)
        await h.new_cog().run_tick(at(WED, 16, 27, 30))
    assert len(_calls(h, P2_KEY)) == 2
    assert P2_KEY in h.delivered


@pytest.mark.parametrize("has_bars,close", [(False, 80.0), (True, 0.0)])
async def test_missing_data_records_gap_and_retries(
    h: Harness, has_bars: bool, close: float
) -> None:
    await _position()
    _market(h, close)
    cog = h.new_cog()
    with _loader(_bars() if has_bars else None):
        await cog.run_tick(at(WED, 16, 17, 30))
        await cog.run_tick(at(WED, 16, 22, 30))
    assert len(h.log_entries(mod.EVENT_DATA_GAP)) == 1
    assert not await _node_done(cog)
    assert not _calls(h, P0_KEY)
    assert not _calls(h, P2_KEY)
    assert not h.scheduled_keys


@pytest.mark.parametrize(
    "tail,close,key", [((), 80.0, P0_KEY), ((86.5,), 86.3, P2_KEY)]
)
async def test_entry_gates_do_not_block_exit_cards(
    h: Harness, tail: tuple[float, ...], close: float, key: str
) -> None:
    await _position()
    _market(h, close)
    h.stopout = True
    full = push_state.DailyState(WED.isoformat(), 99, True)
    with (
        _loader(_bars(tail)),
        patch.object(push_state, "get_daily_state", return_value=full),
        patch(
            "services.mdd_guard_service.is_red_lockout_active",
            return_value=True,
        ),
    ):
        await h.new_cog().run_tick(at(WED, 16, 17, 30))
    assert len(_calls(h, key)) == 1
