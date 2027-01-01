"""Tier 1 保本停損上移提醒（P2）接線測試：30 股、均價 100、首批停損 96、現價 104。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.push_engine.card_payload import (
    CardRefused,
    StopOrderSummary,
    build_breakeven_reminder_card,
)
from market_analysis.push_engine.silence_gate import GateDecision
from tests.unit.test_push_engine_ch1_add_on import (
    AddOnEnv,
    _add_card,
    _position,
    _stop_order,
    add_on,
)
from tests.unit.test_push_engine_dry_run import WED, at, h
from tests.unit.test_push_engine_dry_run_ch1 import N, Ch1Harness, c, run

__all__ = ["c", "h"]

_DEDUP = f"push_live_ch1_be_1_NVDA_1_{WED.isoformat()}"


@contextmanager
def _env(c: Ch1Harness, env: AddOnEnv) -> Iterator[AsyncMock]:
    upsert = AsyncMock()
    with add_on(c, env), patch.object(push_state, "upsert_engine_position", new=upsert):
        yield upsert


def _reminders(c: Ch1Harness) -> list[Any]:
    return [
        call
        for call in c.base.mocks["notify"].await_args_list
        if str(call.kwargs.get("dedup_key")).startswith("push_live_ch1_be_")
    ]


def _text(c: Ch1Harness) -> str:
    (row,) = [r for r in c.ch1_rows() if "card" in r["payload"]]
    return "\n".join(row["payload"]["card"]["lines"])


async def _drive(c: Ch1Harness, env: AddOnEnv) -> AsyncMock:
    with _env(c, env) as upsert:
        await run(c, WED, 11, 45)
    # 出提醒卡時不得同時送出進場／加碼卡（停損已達保本的案例本來就可出加碼卡）
    if _reminders(c):
        assert not [
            call
            for call in c.base.mocks["notify"].await_args_list
            if str(call.kwargs.get("dedup_key")).startswith("push_live_ch1_p1_")
        ]
    return upsert


def _assert_no_side_effects(c: Ch1Harness) -> None:
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    c.base.mocks["claim"].assert_not_awaited()


@pytest.mark.parametrize("orders", [[], [_stop_order(100.19, 30.0)]])
async def test_reminder_sent_once_and_marked(
    c: Ch1Harness, orders: list[dict[str, Any]]
) -> None:
    upsert = await _drive(c, AddOnEnv(orders=orders))
    (call,) = _reminders(c)
    assert call.args[2] == "push_engine_p2_watch"
    assert call.kwargs["dedup_key"] == _DEDUP
    text = _text(c)
    for expected in (
        "持股 30 股",
        "均價 $100.00",
        "未實現獲利 $120.00（+4.00%）",
        "停損請上移至 $100.20",
        "先撤舊單，再掛涵蓋全部股數的 STOP MARKET（GTC_90）並於系統登記",
        "上移後即符合浮盈金字塔加碼條件 1",
    ):
        assert expected in text
    upsert.assert_awaited_once()
    assert upsert.await_args is not None
    assert upsert.await_args.args[2] == replace(
        _position(), breakeven_notified_date=WED.isoformat()
    )
    # 拒絕加碼的 INFO 列保留
    assert [r["verdict"] for r in c.ch1_rows()].count("INFO") == 1
    _assert_no_side_effects(c)


@pytest.mark.parametrize(
    "change",
    [
        {"orders": [_stop_order(100.20, 30.0)]},
        {"position": None},
        {"position": _position(entry_card_id=None)},
        {"position": _position(channel=push_state.CHANNEL_STAGE0)},
        {"position": _position(breakeven_notified_date="2026-12-01")},
        {"first_card": None},
        {"held": 31.0},
        {"orders": RuntimeError("db")},
    ],
)
async def test_no_reminder(c: Ch1Harness, change: dict[str, Any]) -> None:
    env = replace(AddOnEnv(orders=[]), **change)
    upsert = await _drive(c, env)
    assert _reminders(c) == []
    upsert.assert_not_awaited()


async def test_below_one_r_and_one_atr(c: Ch1Harness) -> None:
    c.sizing_inputs = replace(c.sizing_inputs, atr_1d=5.0)
    env = AddOnEnv(orders=[])
    env.snapshot.update(spot=103.99, max_pain=103.99)
    await _drive(c, env)
    assert _reminders(c) == []


async def test_atr_failure_no_reminder(c: Ch1Harness) -> None:
    c.sizing_error = RuntimeError("atr")
    await _drive(c, AddOnEnv(orders=[]))
    assert _reminders(c) == []


@pytest.mark.parametrize(
    "change",
    [
        {"add_cards": [_add_card(sent_trade_date="2026-12-02", consumed_at=None)]},
        {"mdd": RuntimeError("x")},
        {"m65": RuntimeError("x")},
    ],
)
async def test_reminder_independent_of_add_on_refusal(
    c: Ch1Harness, change: dict[str, Any]
) -> None:
    await _drive(c, replace(AddOnEnv(orders=[]), **change))
    assert len(_reminders(c)) == 1
    _assert_no_side_effects(c)


@pytest.mark.parametrize(
    ("orders", "expected", "absent"),
    [
        ([], "查無此標的的賣出停損類委託登記", "已登記停損類委託"),
        ([_stop_order(96.0, 30.0)], "STOP MARKET $96.00 低於保本價", "查無"),
        ([_stop_order(100.20, 29.0)], "沒有單張涵蓋全部股數", "查無"),
        ([_stop_order(101.0, 15.0)], "請勿下調既有保護", "查無"),
    ],
)
async def test_stop_status_wording(
    c: Ch1Harness, orders: list[dict[str, Any]], expected: str, absent: str
) -> None:
    await _drive(c, AddOnEnv(orders=orders))
    assert expected in _text(c)
    assert absent not in _text(c)


_RAISE_ONLY_LOWER = (
    "低於 $100.20 的停損請上移至 $100.20（均價 ×1.002 保本價）；已高於此價者維持原價"
)


@pytest.mark.parametrize(
    ("orders", "expected"),
    [
        # 全量 96 + 部分 101
        ([_stop_order(96.0, 30.0), _stop_order(101.0, 15.0)], "請勿下調既有保護"),
        # 全量 96 + 當日單 101
        (
            [_stop_order(96.0, 30.0), {**_stop_order(101.0, 30.0), "validity": "DAY"}],
            "請勿下調既有保護",
        ),
        # 追蹤停損（stop_price 為 0）
        (
            [{**_stop_order(0.0, 30.0), "order_type": "TRAILING_STOP_PCT"}],
            "目前停損價位，請勿以更低的停損取代",
        ),
    ],
)
async def test_higher_or_trailing_stop_is_never_replaced(
    c: Ch1Harness, orders: list[dict[str, Any]], expected: str
) -> None:
    await _drive(c, AddOnEnv(orders=orders))
    text = _text(c)
    assert expected in text
    assert _RAISE_ONLY_LOWER in text
    assert "先撤舊單" not in text


async def test_split_stops_at_breakeven_need_no_card(c: Ch1Harness) -> None:
    env = AddOnEnv(orders=[_stop_order(101.0, 15.0), _stop_order(101.0, 15.0)])
    upsert = await _drive(c, env)
    assert _reminders(c) == []
    upsert.assert_not_awaited()


async def test_buy_side_stop_is_not_protection(c: Ch1Harness) -> None:
    await _drive(c, AddOnEnv(orders=[{**_stop_order(110.0, 30.0), "side": "BUY"}]))
    text = _text(c)
    assert "查無此標的的賣出停損類委託登記" in text
    assert "登記方向為 BUY" in text
    assert "請勿下調" not in text


@pytest.mark.parametrize("pending", [True, False])
async def test_pending_add_on_line(c: Ch1Harness, pending: bool) -> None:
    cards = [_add_card(sent_trade_date="2026-12-02", consumed_at=None)]
    await _drive(c, AddOnEnv(orders=[], add_cards=cards if pending else []))
    line = "若已依加碼卡掛單，請以加碼卡的股數與停損為準"
    assert (line in _text(c)) is pending


async def test_protected_position_skips_atr(c: Ch1Harness) -> None:
    cards = [_add_card(sent_trade_date="2026-12-02", consumed_at=None)]
    await _drive(c, AddOnEnv(add_cards=cards))
    assert c.sizing_calls == []
    assert _reminders(c) == []


async def test_failed_send_is_not_marked(c: Ch1Harness) -> None:
    c.base.mocks["notify"].return_value = False
    upsert = await _drive(c, AddOnEnv(orders=[]))
    assert len(_reminders(c)) == 1
    upsert.assert_not_awaited()


async def test_silenced_is_not_sent_or_marked(c: Ch1Harness) -> None:
    silenced = GateDecision(False, False, ("靜默",), None, None)
    with patch.object(
        mod.PushEngineDryRunCog, "_gate", new=AsyncMock(return_value=silenced)
    ):
        upsert = await _drive(c, AddOnEnv(orders=[]))
    assert _reminders(c) == []
    upsert.assert_not_awaited()


@pytest.mark.parametrize(
    ("hour", "minute", "count"),
    [(11, 29, 0), (11, 30, 1), (15, 19, 1), (15, 20, 0)],
)
async def test_only_in_confirmation_window(
    c: Ch1Harness, hour: int, minute: int, count: int
) -> None:
    with _env(c, AddOnEnv(orders=[])):
        await run(c, WED, hour, minute)
    assert len(_reminders(c)) == count


async def test_ledger_timeout_no_reminder(c: Ch1Harness) -> None:
    with (
        _env(c, AddOnEnv(orders=[])),
        patch(f"{N}._read_add_on_ledger", side_effect=TimeoutError),
    ):
        await run(c, WED, 11, 45)
    assert _reminders(c) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"shares": None},
        {"avg_cost": None},
        {"spot": float("nan")},
        {"stop_price": None},
        {"registered_stop": float("inf")},
    ],
)
def test_card_refuses_missing_number(bad: dict[str, Optional[float]]) -> None:
    kwargs: dict[str, Any] = {
        "shares": 30.0,
        "avg_cost": 100.0,
        "spot": 104.0,
        "stop_price": 100.2,
        "registered_stop": None,
        "orders": StopOrderSummary(),
        "pending_add_on": False,
        "generated_at": datetime.fromisoformat(at(WED, 11, 45).isoformat()),
    }
    with pytest.raises(CardRefused):
        build_breakeven_reminder_card("NVDA", **{**kwargs, **bad})
