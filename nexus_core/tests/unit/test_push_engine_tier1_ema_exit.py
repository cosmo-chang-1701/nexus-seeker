"""Tier 1 日線 8／21 EMA 出場：啟用日、全出／提醒分流與盤後節點接線。"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from database.holdings import HoldingSlotRow
from market_analysis.push_engine.exits_positions import (
    Tier2EmaKind,
    Tier2EmaResult,
    below_ema21_last_ok,
    below_ema21_streak_start,
    build_tier1_ema21_exit_decision,
    build_tier2_ema21_exit_decision,
    tier1_ema8_card_lines,
    tier1_ema21_carried_reasons,
    tier1_ema21_hold_reasons,
)
from market_analysis.push_engine.tier2_signal import Tier2DailyBars
from services import push_engine_position_sync as position_sync
from tests.unit.test_push_engine_dry_run import (
    INPUTS_C,
    WED,
    Harness,
    M,
    at,
    h,
    stock_row,
)
from tests.unit.test_push_engine_tier2_ema_exit import _node_done

__all__ = ["h"]

MON_PREV = date(2026, 11, 30)
TUE_PREV = date(2026, 12, 1)
THU = WED + timedelta(days=1)
FRI = WED + timedelta(days=2)
NEXT_MON = date(2026, 12, 7)
TIER1 = "TIER1_ATTACK"
TIER2 = "TIER2_HTF_PROBE"
RULE = push_state.RULE_TIER1_EMA_EXIT
MODE = push_state.MODE_DRY_RUN
CC_ACTIVE = "先平倉 Covered Call 再賣股"
CC_UNKNOWN = "若有賣出中的 Covered Call，請先平倉再賣股"
NOT_A_SELL = "本卡不是賣出指示"
OVERRIDE = "本卡優先於同日任何移動停損卡"
BELOW = 70.0  # 遠低於 21 EMA（約 84.5）
ABOVE = 100.0


def _p0(day: date, symbol: str = "NVDA") -> str:
    return f"push_live_pos_exit_1_{symbol}_VERIFY_TIER1_EMA21_EXIT_{day.isoformat()}"


def _reminder(day: date, symbol: str = "NVDA") -> str:
    return f"push_live_ema21_reminder_1_{symbol}_{day.isoformat()}"


def _ema8(day: date, symbol: str = "NVDA") -> str:
    return f"push_live_tier1_ema8_1_{symbol}_{day.isoformat()}"


def _gap_key(day: date, symbol: str = "NVDA") -> str:
    return f"push_live_ema_data_gap_1_{symbol}_{day.isoformat()}"


class Market:
    """日線收盤序列：緩升 80 根後接 `tail`（最後一根為 WED 前一日），之後逐日追加。"""

    def __init__(self, h: Harness, tail: tuple[float, ...] = ()) -> None:
        closes = [50.0 + 0.5 * i for i in range(80)]
        if tail:
            closes[-len(tail) :] = tail
        stamps = pd.bdate_range(end=TUE_PREV, periods=len(closes))
        self.closes: dict[date, float] = {
            ts.date(): c for ts, c in zip(stamps, closes, strict=True)
        }
        self.today = WED
        self.available = True

        async def _quote(symbol: str) -> dict[str, float]:
            close = self.closes[self.today]
            return {"c": close, "l": close - 0.5}

        h.mocks["quote"].side_effect = _quote
        h.holding_days = 20

    async def load(self, symbol: str, trade_date: date) -> Optional[Tier2DailyBars]:
        if not self.available:
            return None
        days = sorted(d for d in self.closes if d < trade_date)
        return Tier2DailyBars(
            dates=tuple(days),
            closes=tuple(self.closes[d] for d in days),
            lows=tuple(self.closes[d] - 1.0 for d in days),
        )

    async def run(
        self,
        cog: Any,
        day: date,
        close: float,
        minute: int = 17,
    ) -> None:
        self.today = day
        self.closes[day] = close
        with patch(f"{M}.load_tier2_daily_bars", new=self.load):
            await cog.run_tick(at(day, 16, minute, 30))


@pytest.fixture
def buy_and_hold(h: Harness) -> Generator[dict[str, Any], None, None]:
    """登記持股的長期持有標記：值為 Exception 代表讀取失敗。"""
    flags: dict[str, Any] = {"NVDA": False, "MSFT": False}

    def _rows(user_id: int) -> list[HoldingSlotRow]:
        for value in flags.values():
            if isinstance(value, Exception):
                raise value
        return [HoldingSlotRow(s, 10.0, bool(v)) for s, v in flags.items()]

    with patch(f"{M}.get_holding_slot_rows_strict", side_effect=_rows):
        yield flags


async def _position(
    *,
    symbol: str = "NVDA",
    channel: str = push_state.CHANNEL_CH1,
    tier: Optional[str] = TIER1,
    opened: Optional[str] = "2026-11-02",
    stop: Optional[float] = 60.0,
    shares: float = 10.0,
) -> None:
    await push_state.upsert_engine_position(
        1,
        MODE,
        push_state.EnginePosition(
            symbol=symbol,
            channel=channel,
            stage=1,
            shares=shares,
            avg_cost=85.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date=opened,
            stop_price=stop,
            position_tier=tier,
        ),
    )


async def _activated(day: str = "2026-11-02") -> None:
    await push_state.record_rule_activation(MODE, RULE, day)


def _calls(h: Harness, key: str) -> list[Any]:
    return [
        c for c in h.mocks["notify"].await_args_list if c.kwargs.get("dedup_key") == key
    ]


def _keys(h: Harness, prefix: str) -> list[str]:
    return [
        c.kwargs["dedup_key"]
        for c in h.mocks["notify"].await_args_list
        if str(c.kwargs.get("dedup_key")).startswith(prefix)
    ]


def _text(h: Harness, key: str) -> str:
    (call,) = _calls(h, key)
    return str(call.kwargs["embed"].description)


def _stored(symbol: str = "NVDA") -> Optional[str]:
    (pos,) = [p for p in push_state.get_engine_positions(1, MODE) if p.symbol == symbol]
    return pos.ema21_reminder_streak_start


# ── 純函式 ───────────────────────────────────────────────────────────
DATES = tuple(date(2026, 11, 23) + timedelta(days=i) for i in range(4))


@pytest.mark.parametrize(
    "closes,expected",
    [
        ([101.0, 101.0, 101.0, 101.0], None),
        ([101.0, 101.0, 101.0, 100.0], None),  # 恰好等於不算跌破
        ([101.0, 101.0, 101.0, 99.0], DATES[3]),
        ([99.0, 101.0, 99.0, 99.0], DATES[2]),
        ([99.0, 100.0, 99.0, 99.0], DATES[2]),
        ([99.0, 99.0, 99.0, 99.0], date.min),  # 整段跌破：起始日未知
    ],
)
def test_streak_start(closes: list[float], expected: Optional[date]) -> None:
    assert below_ema21_streak_start(closes, [100.0] * 4, DATES) == expected


def test_streak_start_without_data_is_none() -> None:
    assert below_ema21_streak_start([], [], []) is None
    assert below_ema21_streak_start([99.0], None, [WED]) is None
    assert below_ema21_streak_start([99.0], [100.0, 100.0], [WED]) is None


@pytest.mark.parametrize(
    "start,activated,opened,bah,exits",
    [
        (DATES[2], DATES[2], None, False, True),  # 啟用日當天跌破
        (DATES[2], DATES[3], None, False, False),
        (DATES[2], DATES[0], DATES[2], False, True),
        (DATES[2], DATES[0], DATES[3], False, False),
        (DATES[2], DATES[0], None, True, False),
        (date.min, DATES[0], None, False, False),
        (None, DATES[0], None, False, False),
    ],
)
def test_hold_reasons(
    start: Optional[date],
    activated: date,
    opened: Optional[date],
    bah: bool,
    exits: bool,
) -> None:
    assert (not tier1_ema21_hold_reasons(start, activated, opened, bah)) is exits


def test_tier1_exit_decision_text() -> None:
    result = Tier2EmaResult(Tier2EmaKind.EXIT_21, close=90.0, ema_8=99.0, ema_21=95.0)
    tier1 = build_tier1_ema21_exit_decision("NVDA", result, True)
    assert tier1.action == "TIER1_EMA21_EXIT"
    assert tier1.priority == "P0" and tier1.schedule_next_day
    assert tier1.reasons[0] == CC_ACTIVE
    assert tier1.reasons[1].startswith("Tier 1 收盤 90.00")
    assert any(r.startswith(OVERRIDE) for r in tier1.reasons)
    tier2 = build_tier2_ema21_exit_decision("NVDA", result, True)
    assert tier2.action == "TIER2_EMA21_EXIT"
    assert tier2.reasons[0].startswith("Tier 2 收盤 90.00")
    assert not any(r.startswith(OVERRIDE) for r in tier2.reasons)


def test_buy_and_hold_ema8_card_never_halves() -> None:
    result = Tier2EmaResult(
        Tier2EmaKind.ACT_8,
        close=99.0,
        ema_8=100.0,
        ema_21=95.0,
        streak=2,
        halve_shares=5,
        new_stop=98.0,
        shares=10.0,
        stop_known=True,
    )
    text = "\n".join(tier1_ema8_card_lines(result, False, buy_and_hold=True))
    assert "不建議減量" in text and NOT_A_SELL in text
    assert "賣出 5 股" not in text and "移至" not in text
    active = "\n".join(tier1_ema8_card_lines(result, False, buy_and_hold=False))
    assert "賣出 5 股" in active and "停損只可上移" in active


# ── 啟用前已跌破 ─────────────────────────────────────────────────────
async def test_below_before_activation_reminds_once_and_never_exits(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW, BELOW))
    cog = h.new_cog()

    await market.run(cog, WED, BELOW)
    text = _text(h, _reminder(WED))
    assert NOT_A_SELL in text and "啟用日 2026-12-02 之前" in text
    assert _calls(h, _reminder(WED))[0].args[1:] == (1, "push_engine_p2_watch")
    assert _stored() == MON_PREV.isoformat()
    assert push_state.get_rule_activation(MODE, RULE) == WED.isoformat()

    await market.run(cog, THU, BELOW)
    h.delivered.clear()  # kv 鍵清除
    await market.run(h.new_cog(), FRI, BELOW)
    await market.run(h.new_cog(), FRI, BELOW, minute=22)
    await market.run(h.new_cog(), NEXT_MON, BELOW)

    assert _keys(h, "push_live_ema21_reminder_") == [_reminder(WED)]
    assert not _keys(h, "push_live_pos_exit_")
    assert not h.scheduled_keys
    assert push_state.get_rule_activation(MODE, RULE) == WED.isoformat()


async def test_reclaim_then_new_cross_exits(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW,))
    cog = h.new_cog()
    await market.run(cog, WED, BELOW)
    await market.run(cog, THU, ABOVE)
    await market.run(cog, FRI, BELOW)

    assert _keys(h, "push_live_pos_exit_") == [_p0(FRI)]


# ── 全數出清 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "channel,tier",
    [
        (push_state.CHANNEL_CH1, TIER1),
        (push_state.CHANNEL_CH1, None),
        (push_state.CHANNEL_RS_LEADER, None),
        (push_state.CHANNEL_CH4, None),
    ],
)
async def test_cross_on_activation_day_exits(
    h: Harness,
    buy_and_hold: dict[str, Any],
    channel: str,
    tier: Optional[str],
) -> None:
    await _position(channel=channel, tier=tier)
    market = Market(h)
    cog = h.new_cog()
    await market.run(cog, WED, BELOW)

    (p0,) = _calls(h, _p0(WED))
    assert p0.args[1:] == (1, "push_engine_p0_risk")
    assert OVERRIDE in p0.kwargs["embed"].description
    assert (1, "NVDA", push_state.ACTION_BREAKDOWN_EXECUTE, THU.isoformat()) in (
        h.scheduled_keys
    )
    assert not _keys(h, "push_live_ema21_reminder_")
    assert await _node_done(cog)


async def test_cross_missed_during_outage_exits_on_next_run(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    await _activated("2026-11-16")
    market = Market(h, (BELOW, BELOW))
    await market.run(h.new_cog(), WED, BELOW)
    assert _keys(h, "push_live_pos_exit_") == [_p0(WED)]


async def test_bought_below_ema_is_reminded_until_reclaimed(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position(opened=WED.isoformat())
    await _activated()
    market = Market(h, (BELOW, BELOW))
    cog = h.new_cog()
    await market.run(cog, WED, BELOW)
    assert f"建倉日 {WED.isoformat()} 之前" in _text(h, _reminder(WED))
    await market.run(cog, THU, ABOVE)
    assert not _keys(h, "push_live_pos_exit_")
    await market.run(cog, FRI, BELOW)
    assert _keys(h, "push_live_pos_exit_") == [_p0(FRI)]


@pytest.mark.parametrize(
    "flag,expected", [(True, CC_ACTIVE), (None, CC_UNKNOWN), (False, None)]
)
@pytest.mark.parametrize("pre_activation", [True, False])
async def test_cc_line_on_exit_and_reminder(
    h: Harness,
    buy_and_hold: dict[str, Any],
    flag: Optional[bool],
    expected: Optional[str],
    pre_activation: bool,
) -> None:
    await _position()
    if flag is None:
        h.portfolio[1] = RuntimeError("db")
    elif flag:
        h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]
    market = Market(h, (BELOW,) if pre_activation else ())
    await market.run(h.new_cog(), WED, BELOW)

    text = _text(h, _reminder(WED) if pre_activation else _p0(WED))
    bullets = [line for line in text.splitlines() if line.startswith("•")]
    found = [b for b in bullets if "Covered Call" in b]
    assert found == ([f"• {expected}"] if expected else [])
    if expected and not pre_activation:
        assert bullets[0] == f"• {expected}"


async def test_undelivered_reminder_is_resent_and_stored_only_after_delivery(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW,))
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    await market.run(cog, WED, BELOW)
    assert _stored() is None
    assert not await _node_done(cog)
    h.mocks["notify"].return_value = True
    await market.run(cog, WED, BELOW, minute=22)
    assert _stored() == TUE_PREV.isoformat()
    assert await _node_done(cog)
    await market.run(h.new_cog(), WED, BELOW, minute=27)
    assert len(_calls(h, _reminder(WED))) == 2


async def test_reminder_with_channel_off_is_not_stored(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW,))
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        await market.run(cog, WED, BELOW)
    assert _stored() is None
    assert await _node_done(cog)
    h.mocks["notify"].return_value = True
    await market.run(cog, THU, BELOW)
    assert len(_calls(h, _reminder(THU))) == 1
    assert _stored() == TUE_PREV.isoformat()


async def test_undelivered_exit_is_resent_once(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h)
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    await market.run(cog, WED, BELOW)
    assert not await _node_done(cog)
    h.mocks["notify"].return_value = True
    await market.run(cog, WED, BELOW, minute=22)
    await market.run(h.new_cog(), WED, BELOW, minute=27)
    assert len(_calls(h, _p0(WED))) == 2
    assert _p0(WED) in h.delivered


# ── 啟用日讀寫失敗 ───────────────────────────────────────────────────
@pytest.mark.parametrize("target", ["record_rule_activation", "get_rule_activation"])
async def test_activation_failure_blocks_tier1_only_and_retries(
    h: Harness, buy_and_hold: dict[str, Any], target: str
) -> None:
    await _position()
    await _position(symbol="MSFT", tier=TIER2)
    market = Market(h)
    cog = h.new_cog()
    with patch.object(push_state, target, side_effect=RuntimeError("db")):
        await market.run(cog, WED, BELOW)
    assert not _keys(h, _p0(WED))
    assert not _keys(h, "push_live_ema21_reminder_")
    assert _keys(h, "push_live_pos_exit_") == [
        f"push_live_pos_exit_1_MSFT_VERIFY_TIER2_EMA21_EXIT_{WED.isoformat()}"
    ]
    assert not await _node_done(cog)

    await market.run(cog, WED, BELOW, minute=22)
    assert len(_calls(h, _p0(WED))) == 1
    assert await _node_done(cog)


# ── 長期持有 ─────────────────────────────────────────────────────────
async def test_buy_and_hold_is_reminded_only(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    buy_and_hold["NVDA"] = True
    await _position()
    await _activated()
    await Market(h).run(h.new_cog(), WED, BELOW)
    assert "已標記為長期持有" in _text(h, _reminder(WED))
    assert not _keys(h, "push_live_pos_exit_")
    assert not h.scheduled_keys


@pytest.mark.parametrize("close", [BELOW, 86.5])
async def test_unreadable_buy_and_hold_sends_nothing_and_retries(
    h: Harness, buy_and_hold: dict[str, Any], close: float
) -> None:
    buy_and_hold["NVDA"] = RuntimeError("db")
    await _position()
    await _activated()
    market = Market(h)
    cog = h.new_cog()
    await market.run(cog, WED, close)
    h.mocks["notify"].assert_not_awaited()
    assert not h.scheduled_keys
    assert not await _node_done(cog)

    buy_and_hold["NVDA"] = False
    await market.run(cog, WED, close, minute=22)
    key = _p0(WED) if close == BELOW else _ema8(WED)
    assert len(_calls(h, key)) == 1


# ── 8 EMA ────────────────────────────────────────────────────────────
async def test_ema8_streak_counts_from_activation(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    """啟用前已連續多日低於 8 EMA：啟用日仍是第 1 日。"""
    await _position()
    market = Market(h, (86.0, 86.0, 86.0))
    cog = h.new_cog()
    await market.run(cog, WED, 86.0)
    await market.run(cog, THU, 86.0)

    assert not _keys(h, "push_live_pos_exit_")
    assert _keys(h, "push_live_tier1_ema8_") == [_ema8(WED), _ema8(THU)]
    actions = [r["payload"]["action"] for r in h.log_entries(mod.EVENT_TIER1_EMA8)]
    assert actions == ["TIER1_EMA8_WATCH", "TIER1_EMA8_ACT"]
    assert "減半" in _text(h, _ema8(THU))


async def test_buy_and_hold_ema8_reminder(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    buy_and_hold["NVDA"] = True
    await _position()
    await _activated()
    h.portfolio[1] = [(1, "NVDA", "call", "2026-12-31", 120.0, 0.0, -1.0)]
    await Market(h, (86.0,)).run(h.new_cog(), WED, 86.0)
    text = _text(h, _ema8(WED))
    assert "不建議減量" in text and "賣" not in text.replace(NOT_A_SELL, "")
    assert "Covered Call" not in text


# ── 通道 4 時間停損 ──────────────────────────────────────────────────
def _stored_actions(h: Harness) -> None:
    async def _schedule(*args: Any) -> bool:
        created = await h._schedule(*args)
        if created:
            _, _, symbol, kind, reason, _, execute = args
            action_id = len(h.actions) + 1
            h.add_action(
                action_id,
                symbol=symbol,
                kind=kind,
                execute=date.fromisoformat(execute),
            )
            h.actions[action_id] = replace(h.actions[action_id], reason=reason)
        return created

    h.mocks["schedule"].side_effect = _schedule


@pytest.mark.parametrize("delivered", [True, False])
async def test_ch4_time_stop_interplay(
    h: Harness, buy_and_hold: dict[str, Any], delivered: bool
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    _stored_actions(h)
    market = Market(h)
    h.holding_days = 3  # T+3 時間停損
    time_stop = f"push_live_ch4_timestop_1_NVDA_{WED.isoformat()}"
    notify = h.mocks["notify"]

    def _deliver(*args: Any, **kwargs: Any) -> bool:
        if kwargs["dedup_key"] == time_stop and not delivered:
            return False
        h.delivered.add(kwargs["dedup_key"])
        return True

    notify.side_effect = _deliver
    with patch.object(push_state, "update_action_reason", AsyncMock(return_value=1)):
        await market.run(h.new_cog(), WED, BELOW)

    assert len(_calls(h, time_stop)) == 1
    assert len(_calls(h, _p0(WED))) == (0 if delivered else 1)
    assert [a.action_kind for a in h.actions.values()] == [
        push_state.ACTION_CH4_TIME_STOP
    ]
    assert not _keys(h, "push_live_ema21_reminder_")


# ── 資料缺漏 ─────────────────────────────────────────────────────────
async def test_stale_quote_is_data_gap(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h)
    stamp = int((at(WED, 16, 0) - timedelta(days=1)).timestamp())

    async def _quote(symbol: str) -> dict[str, float]:
        return {"c": BELOW, "l": BELOW - 1, "t": stamp}

    h.mocks["quote"].side_effect = _quote
    cog = h.new_cog()
    await market.run(cog, WED, BELOW)
    assert h.log_entries(mod.EVENT_DATA_GAP)
    h.mocks["notify"].assert_not_awaited()
    assert not await _node_done(cog)


@pytest.mark.parametrize("tier", [TIER1, TIER2])
async def test_persistent_data_gap_notifies_once_on_last_tick(
    h: Harness, buy_and_hold: dict[str, Any], tier: str
) -> None:
    await _position(tier=tier)
    market = Market(h)
    market.available = False
    cog = h.new_cog()
    await market.run(cog, WED, BELOW, minute=17)
    await market.run(cog, WED, BELOW, minute=22)
    h.mocks["notify"].assert_not_awaited()
    await market.run(cog, WED, BELOW, minute=27)
    await market.run(h.new_cog(), WED, BELOW, minute=29)

    text = _text(h, _gap_key(WED))
    assert "今日無法評估 8/21 EMA，請人工檢查" in text and NOT_A_SELL in text
    assert _calls(h, _gap_key(WED))[0].args[1:] == (1, "push_engine_p2_watch")
    assert not h.scheduled_keys


# ── 與盤後破底的關係 ─────────────────────────────────────────────────
def _breakdown_history() -> Any:
    index = pd.bdate_range(end=TUE_PREV, periods=10)
    frame = pd.DataFrame({"Low": [85.0] * 10, "Close": [88.0] * 10}, index=index)
    return patch(
        f"{M}.market_data_service.get_history_df",
        new=AsyncMock(return_value=frame),
    )


@pytest.mark.parametrize("breakdown_delivered", [True, False])
async def test_one_full_exit_card_with_breakdown(
    h: Harness, buy_and_hold: dict[str, Any], breakdown_delivered: bool
) -> None:
    await _position(opened=MON_PREV.isoformat())
    market = Market(h)
    h.holding_days = 2
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    breakdown = f"push_live_pos_exit_1_NVDA_VERIFY_BREAKDOWN_EXECUTE_{WED.isoformat()}"
    state = {"fail": not breakdown_delivered}

    def _deliver(*args: Any, **kwargs: Any) -> bool:
        if kwargs["dedup_key"] == breakdown and state["fail"]:
            return False
        h.delivered.add(kwargs["dedup_key"])
        return True

    h.mocks["notify"].side_effect = _deliver
    cog = h.new_cog()
    with _breakdown_history():
        await market.run(cog, WED, BELOW)
        state["fail"] = False
        await market.run(cog, WED, BELOW, minute=22)

    assert len(_calls(h, breakdown)) == 1
    assert len(_calls(h, _p0(WED))) == (0 if breakdown_delivered else 1)
    assert not _keys(h, "push_live_ema21_reminder_")


# ── 豁免的持久化 ─────────────────────────────────────────────────────
def _exempt_through(symbol: str = "NVDA") -> Optional[str]:
    (pos,) = [p for p in push_state.get_engine_positions(1, MODE) if p.symbol == symbol]
    return pos.ema21_exempt_through


def test_last_ok_and_carried_reasons() -> None:
    assert below_ema21_last_ok(DATES, DATES[2]) == DATES[1]
    assert below_ema21_last_ok(DATES, DATES[0]) is None
    assert below_ema21_last_ok(DATES, date.min) is None
    assert below_ema21_last_ok(DATES, None) is None
    through = DATES[1].isoformat()
    assert not tier1_ema21_carried_reasons(DATES[1], None)
    assert tier1_ema21_carried_reasons(None, through)
    assert tier1_ema21_carried_reasons(DATES[0], through)
    assert tier1_ema21_carried_reasons(DATES[1], through)
    assert not tier1_ema21_carried_reasons(DATES[2], through)


def _revise_today(market: Market) -> None:
    market.closes[WED] = ABOVE


def _revise_previous_day(market: Market) -> None:
    market.closes[TUE_PREV] = ABOVE


def _scale_older(market: Market) -> None:
    for day in [d for d in market.closes if d < WED]:
        market.closes[day] *= 0.7


@pytest.mark.parametrize(
    "revise,next_close",
    [(_revise_today, BELOW), (_revise_previous_day, BELOW), (_scale_older, 50.0)],
)
@pytest.mark.parametrize("channel_off", [False, True])
async def test_history_revision_never_turns_exempt_stretch_into_exit(
    h: Harness,
    buy_and_hold: dict[str, Any],
    revise: Any,
    next_close: float,
    channel_off: bool,
) -> None:
    await _position()
    market = Market(h, (BELOW, BELOW))
    cog = h.new_cog()
    h.mocks["notify"].return_value = not channel_off
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=not channel_off)):
        await market.run(cog, WED, BELOW)
    assert _exempt_through() == WED.isoformat()
    h.mocks["notify"].return_value = True

    revise(market)
    await market.run(cog, THU, next_close)
    await market.run(h.new_cog(), FRI, next_close)

    assert not _keys(h, "push_live_pos_exit_")
    assert not h.scheduled_keys
    assert _exempt_through() == FRI.isoformat()
    # 同一豁免段只提醒一次（頻道關閉時的首日嘗試未送達，隔日補上）
    expected = [_reminder(WED), _reminder(THU)] if channel_off else [_reminder(WED)]
    assert _keys(h, "push_live_ema21_reminder_") == expected


async def test_reclaim_while_bot_was_down_ends_exemption(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW, BELOW))
    await market.run(h.new_cog(), WED, BELOW)
    market.closes[THU] = ABOVE  # 停機日：站回
    await market.run(h.new_cog(), FRI, BELOW)

    assert _keys(h, "push_live_pos_exit_") == [_p0(FRI)]


async def test_buy_and_hold_alone_does_not_persist_exemption(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    buy_and_hold["NVDA"] = True
    await _position()
    await _activated()
    market = Market(h)
    await market.run(h.new_cog(), WED, BELOW)
    assert _exempt_through() is None

    buy_and_hold["NVDA"] = False
    await market.run(h.new_cog(), THU, BELOW)
    assert _keys(h, "push_live_pos_exit_") == [_p0(THU)]


async def test_exemption_write_failure_retries(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position()
    market = Market(h, (BELOW,))
    cog = h.new_cog()
    with patch.object(
        push_state, "set_ema21_exempt_through", side_effect=RuntimeError("db")
    ):
        await market.run(cog, WED, BELOW)
    assert _exempt_through() is None
    assert not await _node_done(cog)
    await market.run(cog, WED, BELOW, minute=22)
    assert _exempt_through() == WED.isoformat()
    assert await _node_done(cog)
    assert len(_calls(h, _reminder(WED))) == 1


async def test_position_sync_upsert_keeps_ema21_columns() -> None:
    await _position()
    await push_state.set_ema21_reminder(1, MODE, "NVDA", "2026-11-30")
    await push_state.set_ema21_exempt_through(1, MODE, "NVDA", "2026-12-02")
    positions = push_state.get_engine_positions(1, MODE)
    plan = position_sync.plan_position_sync(
        [position_sync.HoldingSnapshot("NVDA", 25.0, 90.0, None)],
        positions,
        [],
        existing_ch4_meta=frozenset(),
        excluded_symbols=frozenset(),
        now_et=at(WED, 11, 0),
        is_trading_day=lambda day: day.weekday() < 5,
    )
    assert plan.upserts
    await position_sync.apply_position_sync(1, MODE, plan)

    assert push_state.get_engine_positions(1, MODE)[0].shares == 25.0
    assert _stored() == "2026-11-30"
    assert _exempt_through() == "2026-12-02"


# ── 同日其他出場卡 ───────────────────────────────────────────────────
def _no_gex() -> Any:
    return patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value={}))


@pytest.mark.parametrize(
    "close,eligible", [(BELOW, False), (BELOW, True), (86.5, True)]
)
async def test_tail_exit_suppresses_reminder_and_ema8(
    h: Harness, buy_and_hold: dict[str, Any], close: float, eligible: bool
) -> None:
    await push_state.upsert_engine_position(
        1,
        MODE,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=10.0,
            avg_cost=85.0,
            capital_pct=2.0,
            breakout_wall=90.0,
            opened_trade_date="2026-11-02",
        ),
    )
    if eligible:
        await _activated()
    market = Market(h, () if eligible else (BELOW, BELOW))
    market.closes[WED] = close
    cog = h.new_cog()
    with _no_gex():
        await cog.run_tick(at(WED, 15, 30))
        assert _keys(h, "push_live_pos_exit_") == [
            f"push_live_pos_exit_1_NVDA_TAIL_{WED.isoformat()}"
        ]
        await market.run(cog, WED, close)

    assert not _keys(h, "push_live_ema21_reminder_")
    assert not _keys(h, "push_live_tier1_ema8_")
    # 21 EMA 全數出清卡仍照送
    assert bool(_calls(h, _p0(WED))) is (eligible and close == BELOW)
    assert (_exempt_through() == WED.isoformat()) is (not eligible)


@pytest.mark.parametrize("eligible", [False, True])
async def test_ch4_liquidation_suppresses_reminder(
    h: Harness, buy_and_hold: dict[str, Any], eligible: bool
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    if eligible:
        await _activated()
    market = Market(h, () if eligible else (BELOW, BELOW))
    h.holding_days = 1
    h.inputs = INPUTS_C
    market.closes[WED] = BELOW
    cog = h.new_cog()
    with _no_gex():
        await cog.run_tick(at(WED, 11, 0))
        assert _keys(h, "push_live_ch4_p0_")
        await market.run(cog, WED, BELOW)

    assert not _keys(h, "push_live_ema21_reminder_")
    assert bool(_calls(h, _p0(WED))) is eligible


async def test_breakeven_lock_card_does_not_suppress_ema8(
    h: Harness, buy_and_hold: dict[str, Any]
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    await _activated()
    await push_state.upsert_ch4_meta(
        1,
        MODE,
        push_state.Ch4Meta(symbol="NVDA", stop_price=60.0, breakeven_locked=False),
    )
    market = Market(h, (90.0, 90.0))
    h.holding_days = 1
    market.closes[WED] = 88.0
    cog = h.new_cog()
    with _no_gex():
        await cog.run_tick(at(WED, 11, 0))
        assert _keys(h, "push_live_ch4_p0_") == [
            f"push_live_ch4_p0_1_NVDA_CH4_BREAKEVEN_LOCK_{WED.isoformat()}"
        ]
        await market.run(cog, WED, 88.0)

    assert _keys(h, "push_live_tier1_ema8_") == [_ema8(WED)]


@pytest.mark.parametrize("first_tick", ["node_error", "undelivered"])
async def test_no_ch4_time_stop_after_delivered_ema21_exit(
    h: Harness, buy_and_hold: dict[str, Any], first_tick: str
) -> None:
    await _position(channel=push_state.CHANNEL_CH4, tier=None)
    _stored_actions(h)
    market = Market(h)
    h.holding_days = 3
    time_stop = f"push_live_ch4_timestop_1_NVDA_{WED.isoformat()}"
    state = {"first": True}

    def _deliver(*args: Any, **kwargs: Any) -> bool:
        if kwargs["dedup_key"] == time_stop and state["first"]:
            return False
        h.delivered.add(kwargs["dedup_key"])
        return True

    def _meta(*args: Any) -> None:
        if state["first"] and first_tick == "node_error":
            raise RuntimeError("db")

    h.mocks["notify"].side_effect = _deliver
    cog = h.new_cog()
    with (
        patch.object(push_state, "get_ch4_meta", side_effect=_meta),
        patch.object(push_state, "update_action_reason", AsyncMock(return_value=1)),
    ):
        await market.run(cog, WED, BELOW)
        assert _p0(WED) in h.delivered
        state["first"] = False
        await market.run(cog, WED, BELOW, minute=22)

    sent_first = first_tick == "undelivered"
    assert len(_calls(h, time_stop)) == (1 if sent_first else 0)
    assert [a.action_kind for a in h.actions.values()] == [
        push_state.ACTION_CH4_TIME_STOP
        if sent_first
        else push_state.ACTION_BREAKDOWN_EXECUTE
    ]
