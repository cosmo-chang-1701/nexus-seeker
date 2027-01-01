"""單元測試：IntradayScanPipeline._dispatch_wall_break_alerts（牆突破推播掛鉤）。

monitor 以 mock 取代，只驗證推播政策：盤中 CANDIDATE 與 T+1 跌破／FAKE／UNDETERMINED
一律只記錄不推播，僅 T+1 CONFIRMED 突破導向 push_engine_p1_entry / push_engine_p2_watch；
開關只關推播、不關資料蒐集；例外不外洩。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import market_time
from database.connection import execute_write_async, get_read_connection
from database.orders import add_active_order
from database.push_engine_state import (
    MODE_DRY_RUN,
    MODE_LIVE,
    SOURCE_T1_P1,
    EntryCard,
    T1P1Send,
    get_daily_state,
    get_unconsumed_entry_cards,
    mark_long_stopout,
)
from database.wall_break import claim_t1_send, has_t1_sent
from services import core_rotation_target_tracker as tracker
from market_analysis.intraday_pipeline import IntradayScanPipeline
from market_analysis.wall_break import (
    GateResult,
    T1EventInput,
    T1Snapshot,
    T1StructureMetrics,
    WallBreakResult,
    WallBreakTrigger,
    evaluate_t1,
)
from market_analysis.wall_break_entry import (
    T1_DAILY_P1_CAP,
    T1EntryDecision,
    evaluate_t1_entry_gates,
)
from services.account_snapshot import AccountSnapshot
from services.push_engine_position_sync import mirror_t1_sends
from tests.unit.test_push_engine_dry_run_ch1 import rotation_legs
from tests.unit.test_wall_break_entry import funding_sources
from services.wall_break_service import WallBreakOutcome
from tests.unit.test_wall_break_entry import inputs

_GATES = (GateResult("body", "K 棒實體", "PASS", "收紅 K"),)


@pytest.fixture(autouse=True)
def _valve_open() -> Iterator[None]:
    with patch(
        "services.escape_valve_service.get_escape_valve_entry_block",
        new=AsyncMock(return_value=None),
    ):
        yield


def _result(
    verdict: str, direction: str = "BREAKOUT", kind: str = "CLOSE_BEYOND"
) -> WallBreakResult:
    trig = WallBreakTrigger(
        direction=direction,  # type: ignore[arg-type]
        trigger=kind,  # type: ignore[arg-type]
        old_wall=100.0,
        buffer=0.5,
        penetration=1.0,
        anchor_trade_date="2026-10-28",
        bar_time=datetime(2026, 10, 29, 11, 15),
        close=101.0,
    )
    return WallBreakResult(trig, _GATES, verdict)  # type: ignore[arg-type]


def _t1(
    intraday_verdict: str, oi_before: Optional[float], oi_now: Optional[float]
) -> tuple[dict[str, Any], T1EventInput, Any]:
    ev = T1EventInput(
        direction="BREAKOUT",
        old_wall=100.0,
        intraday_verdict=intraday_verdict,  # type: ignore[arg-type]
        old_wall_oi=oi_before,
        gex_expiry="2026-10-30",
    )
    snap = T1Snapshot(
        trade_date="2026-10-29",
        spot=101.0,
        call_wall=105.0,
        put_wall=85.0,
        gex_expiry="2026-10-30",
        gex_profile={100.0: 1000.0, 105.0: 3000.0},
        old_wall_oi_now=oi_now,
    )
    return {"trade_date": "2026-10-28", "id": 1}, ev, evaluate_t1(ev, snap)


def _eval() -> Any:
    return SimpleNamespace(metrics=SimpleNamespace(current_price=101.5))


def _pipe(outcome: WallBreakOutcome) -> tuple[Any, AsyncMock]:
    pipe = IntradayScanPipeline(MagicMock())
    monitor = MagicMock()
    monitor.process_symbol = AsyncMock(return_value=outcome)
    pipe._wall_break_monitor = monitor
    return pipe, monitor.process_symbol


def _last(m: AsyncMock) -> Any:
    call: Any = m.await_args
    return call.args, call.kwargs


async def _run(pipe: Any, uid: int = 7) -> AsyncMock:
    sent = AsyncMock(return_value=True)
    with patch("services.notification_dispatcher.notify", new=sent):
        await pipe._dispatch_wall_break_alerts(uid, "nvda", _eval())
    return sent


@pytest.mark.parametrize("direction", ["BREAKOUT", "BREAKDOWN"])
async def test_intraday_candidate_never_pushed(direction: str) -> None:
    pipe, process = _pipe(
        WallBreakOutcome(intraday=[_result("CANDIDATE", direction=direction)])
    )
    sent = await _run(pipe)
    process.assert_awaited_once()
    sent.assert_not_called()


@pytest.mark.parametrize("verdict", ["FAKE", "UNDETERMINED"])
@pytest.mark.parametrize("kind", ["CLOSE_BEYOND", "WICK_REJECT"])
async def test_non_candidate_never_pushed(verdict: str, kind: str) -> None:
    pipe, _ = _pipe(WallBreakOutcome(intraday=[_result(verdict, kind=kind)]))
    sent = await _run(pipe)
    sent.assert_not_called()


async def test_t1_fake_and_undetermined_not_pushed() -> None:
    fake = _t1("FAKE", 500.0, 400.0)
    undet = _t1("CANDIDATE", None, None)
    assert fake[2].verdict == "FAKE"
    assert undet[2].verdict == "UNDETERMINED"
    pipe, _ = _pipe(WallBreakOutcome(t1=[fake, undet]))
    sent = await _run(pipe)
    sent.assert_not_called()


async def test_channels_off_collects_but_no_push() -> None:
    now = _at(11, 40)
    # 同一份結算結果在頻道開啟時會推播（見下方 T+1 接線測試）
    outcome = _settle(now)
    outcome.intraday = [_result("CANDIDATE")]
    pipe, process = _pipe(outcome)
    sent, load = await _push(outcome, now, channel=False, pipe=pipe)
    process.assert_awaited_once()
    sent.assert_not_called()
    load.assert_not_called()
    assert _sent_rows() == []
    await _assert_nothing_held()


async def test_monitor_exception_is_swallowed() -> None:
    pipe, process = _pipe(WallBreakOutcome())
    process.side_effect = RuntimeError("boom")
    sent = await _run(pipe)
    sent.assert_not_called()


async def test_none_evaluation_does_not_raise() -> None:
    pipe, process = _pipe(WallBreakOutcome())
    with patch("services.notification_dispatcher.notify", new=AsyncMock()):
        await pipe._dispatch_wall_break_alerts(7, "NVDA", None)
    process.assert_awaited_once()


# ------------------------------------------------------------------ T+1 實推接線

_ET = market_time.ny_tz
_METRICS = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)


@pytest.fixture(autouse=True)
async def _clean_sent(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    await execute_write_async("DELETE FROM active_orders")
    await execute_write_async("DELETE FROM push_engine_daily_state")
    await execute_write_async("DELETE FROM push_engine_entry_cards")
    yield
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    await execute_write_async("DELETE FROM active_orders")
    await execute_write_async("DELETE FROM push_engine_daily_state")
    await execute_write_async("DELETE FROM push_engine_entry_cards")


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=_ET)


def _decision(now: datetime, **kw: Any) -> T1EntryDecision:
    return evaluate_t1_entry_gates(inputs(now=now, **kw))


def _row(event_id: int = 1, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": event_id,
        "trade_date": "2026-11-30",
        "old_wall": 99.0,
        "t1_metrics_json": _METRICS.to_json(),
    }
    row.update(over)
    return row


def _account(**over: Any) -> AccountSnapshot:
    boxx_shares = over.pop("boxx_shares", 1000.0)
    values: dict[str, Any] = {
        "nav": 150000.0,
        "boxx_shares": boxx_shares,
        "boxx_price": 115.0,
        "held_qty": {"NVDA": 0.0},
        "unknown_reasons": (),
        "cash": 0.0,
        "rotation_legs": rotation_legs(115.0, boxx_shares),
        "short_put_collateral": 0.0,
    }
    values.update(over)
    return AccountSnapshot(**values)


@pytest.fixture(autouse=True)
def _funding_sources() -> Any:
    with funding_sources():
        yield


def _upgrade(now: datetime, event_id: int = 1, **kw: Any) -> WallBreakOutcome:
    return WallBreakOutcome(
        t1_upgrades=[_row(event_id)],
        t1_entry_decisions={event_id: _decision(now, **kw)},
    )


def _settle(now: datetime, direction: str = "BREAKOUT") -> WallBreakOutcome:
    _, ev, res = _t1("CANDIDATE", 500.0, 400.0)
    return WallBreakOutcome(
        t1=[(_row(), ev, res)],
        t1_metrics={1: _METRICS},
        t1_entry_decisions={1: _decision(now)},
    )


async def _push(
    outcome: WallBreakOutcome,
    now: datetime,
    account: Optional[AccountSnapshot] = None,
    sent: Optional[AsyncMock] = None,
    channel: bool | dict[str, bool] = True,
    symbol: str = "nvda",
    pipe: Any = None,
) -> tuple[AsyncMock, AsyncMock]:
    pipe = pipe or _pipe(outcome)[0]
    sent = sent or AsyncMock(return_value=True)
    load = AsyncMock(return_value=account or _account())

    async def _channel_enabled(_uid: int, ch: str) -> bool:
        if isinstance(channel, dict):
            return channel.get(ch, False)
        return bool(channel)

    with patch("services.notification_dispatcher.notify", new=sent), patch(
        "services.notification_dispatcher.is_channel_enabled",
        side_effect=_channel_enabled,
    ), patch("market_analysis.intraday_pipeline.pipeline.datetime") as clock, patch(
        "services.wall_break_entry_service.load_account_snapshot", new=load
    ):
        clock.now.return_value = now
        await pipe._dispatch_wall_break_alerts(7, symbol, _eval())
    return sent, load


def _embed_text(sent: AsyncMock) -> str:
    embed = _last(sent)[1]["embed"]
    return "\n".join(
        [embed.title or "", embed.description or ""]
        + [f"{f.name}\n{f.value}" for f in embed.fields]
    )


def _sent_rows() -> list[tuple[Any, ...]]:
    conn = get_read_connection()
    try:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT event_id, tier FROM wall_break_t1_sent ORDER BY event_id, tier"
            )
        ]
    finally:
        conn.close()


async def test_settle_confirmed_breakout_in_gap_pushes_p2() -> None:
    sent, _ = await _push(_settle(_at(10, 10)), _at(10, 10))
    assert sent.await_count == 1
    args, kwargs = _last(sent)
    assert args[2] == "push_engine_p2_watch"
    assert kwargs["dedup_key"] == "push_live_t1_p2_7_NVDA_20261130"
    assert kwargs["record"].action == "WALL_BREAK_T1_P2"
    assert kwargs["record"].signal_kind == "INFO"
    text = _embed_text(sent)
    assert "[P2 結構確認・暫列觀察名單]" in text and "首輪例行限價執行期" in text
    assert "CSP" not in text and "回踩" not in text
    assert _sent_rows() == [(1, "P2")]


async def test_minus3x_gets_no_t1_entry_card_but_stop_check_still_runs() -> None:
    stop_check = AsyncMock(return_value=False)
    with patch.object(IntradayScanPipeline, "_check_live_stop_touches", new=stop_check):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40), symbol="sqqq")
        assert sent.await_count == 0 and _sent_rows() == []
        stop_check.assert_awaited_once()
        assert stop_check.await_args is not None
        assert stop_check.await_args.args[1] == "SQQQ"
        # 同樣的事件，一般標的照常出卡
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
        assert sent.await_count == 1


async def test_settle_inside_confirmation_window_direct_p1() -> None:
    sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    assert sent.await_count == 1
    args, kwargs = _last(sent)
    assert args[2] == "push_engine_p1_entry"
    assert kwargs["dedup_key"] == "push_live_t1_p1_7_NVDA_20261130"
    rec = kwargs["record"]
    assert (rec.signal_kind, rec.exposure_ratio, rec.price) == ("ENTRY", 0.3, 100.0)
    text = _embed_text(sent)
    assert "CSP" not in text and "回踩" not in text


async def test_settle_after_window_never_p1() -> None:
    sent, load = await _push(_settle(_at(15, 40)), _at(15, 40))
    assert _last(sent)[0][2] == "push_engine_p2_watch"
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    load.assert_not_called()


async def test_upgrade_in_confirmation_window_pushes_p1_once() -> None:
    now = _at(12, 10)
    sent, _ = await _push(_upgrade(now), now)
    assert sent.await_count == 1
    assert _last(sent)[0][2] == "push_engine_p1_entry"
    assert _last(sent)[1]["dedup_key"] == "push_live_t1_p1_7_NVDA_20261130"
    again, _ = await _push(_upgrade(_at(12, 40)), _at(12, 40))
    again.assert_not_called()


async def test_upgrade_after_p1_never_sends_observation_card() -> None:
    now = _at(12, 10)
    await _push(_upgrade(now), now)
    held = _account(held_qty={"NVDA": 30.0})
    sent, load = await _push(_upgrade(_at(12, 40)), _at(12, 40), account=held)
    sent.assert_not_called()
    load.assert_not_called()
    assert _sent_rows() == [(1, "P1")]


async def test_upgrade_gates_fail_no_push() -> None:
    now = _at(12, 10)
    sent, _ = await _push(_upgrade(now, momentum_w=-1.0), now)
    sent.assert_not_called()
    assert _sent_rows() == []


async def test_upgrade_spot_back_under_old_wall_no_p1() -> None:
    now = _at(12, 10)
    outcome = _upgrade(now, old_wall=101.0)
    assert outcome.t1_entry_decisions[1].all_passed
    sent, _ = await _push(outcome, now)
    sent.assert_not_called()
    assert _sent_rows() == []


async def test_upgrade_funding_fail_pushes_single_fund_p2() -> None:
    now = _at(12, 10)
    poor = _account(boxx_shares=1.0)
    sent, _ = await _push(_upgrade(now), now, account=poor)
    assert sent.await_count == 1
    assert _last(sent)[0][2] == "push_engine_p2_watch"
    assert _last(sent)[1]["dedup_key"] == "push_live_t1_fund_7_NVDA_20261130"
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    again, _ = await _push(_upgrade(now), now, account=poor)
    again.assert_not_called()


async def test_upgrade_metrics_json_missing_skipped() -> None:
    now = _at(12, 10)
    outcome = _upgrade(now)
    outcome.t1_upgrades = [_row(t1_metrics_json=None)]
    sent, _ = await _push(outcome, now)
    sent.assert_not_called()
    assert _sent_rows() == []


async def test_decision_none_skips_breakout_card() -> None:
    outcome = _settle(_at(11, 40))
    outcome.t1_entry_decisions = {}
    sent, _ = await _push(outcome, _at(11, 40))
    sent.assert_not_called()


async def test_account_loaded_only_when_all_passed() -> None:
    _, load = await _push(_settle(_at(10, 10)), _at(10, 10))
    load.assert_not_called()
    _, load = await _push(_upgrade(_at(12, 10), event_id=2), _at(12, 10))
    load.assert_awaited_once()


async def test_breakdown_confirmed_never_pushed() -> None:
    _, ev, res = _t1("CANDIDATE", 500.0, 400.0)
    down = replace(ev, direction="BREAKDOWN")
    outcome = WallBreakOutcome(t1=[(_row(), down, res)])
    sent, load = await _push(outcome, _at(12, 10))
    sent.assert_not_called()
    load.assert_not_called()


async def test_p1_claim_error_no_push() -> None:
    with patch(
        "database.wall_break.claim_t1_send",
        new=AsyncMock(side_effect=RuntimeError("db")),
    ):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    sent.assert_not_called()


async def test_p1_already_claimed_no_push_even_if_kv_dedup_missing() -> None:
    assert await claim_t1_send(1, 7, "P1", "2026-12-01", 3) == "CLAIMED"
    sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    sent.assert_not_called()


async def test_third_p1_same_day_downgraded() -> None:
    for event_id in range(100, 100 + T1_DAILY_P1_CAP):
        await claim_t1_send(event_id, 7, "P1", "2026-12-01", T1_DAILY_P1_CAP)
    now = _at(12, 10)
    sent, _ = await _push(_upgrade(now), now)
    assert sent.await_count == 1
    assert _last(sent)[0][2] == "push_engine_p2_watch"
    assert _last(sent)[1]["dedup_key"] == "push_live_t1_fund_7_NVDA_20261130"
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert "單日熔斷" in _embed_text(sent)
    assert (1, "FUND") in _sent_rows() and (1, "P1") not in _sent_rows()


async def test_cap_race_rebuilds_as_fund_p2() -> None:
    for event_id in range(100, 100 + T1_DAILY_P1_CAP):
        await claim_t1_send(event_id, 7, "P1", "2026-12-01", T1_DAILY_P1_CAP)
    with patch("database.wall_break.count_t1_p1_sent", return_value=0):
        sent, load = await _push(_settle(_at(11, 40)), _at(11, 40))
    load.assert_awaited_once()
    assert _last(sent)[0][2] == "push_engine_p2_watch"
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert _last(sent)[1]["dedup_key"] == "push_live_t1_fund_7_NVDA_20261130"
    assert (1, "FUND") in _sent_rows()


async def test_count_read_failure_never_p1() -> None:
    with patch("database.wall_break.count_t1_p1_sent", side_effect=RuntimeError("db")):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"


async def test_channel_disabled_does_not_claim() -> None:
    sent, load = await _push(_settle(_at(11, 40)), _at(11, 40), channel=False)
    sent.assert_not_called()
    load.assert_not_called()
    assert _sent_rows() == []
    await _assert_nothing_held()


async def test_channel_disabled_upgrade_holds_nothing() -> None:
    now = _at(12, 10)
    sent, _ = await _push(_upgrade(now), now, channel=False)
    sent.assert_not_called()
    assert _sent_rows() == []
    await _assert_nothing_held()


async def _assert_nothing_held() -> None:
    """未送出的 T+1 卡不得留下換倉額度或資金指令。"""
    assert _quota_used() == 0
    # autouse 的 `funding_sources` 以替身取代記帳函式，故以呼叫次數驗證
    record: Any = tracker.record_funding_instruction
    record.assert_not_awaited()


async def test_p1_disabled_skips_p1_without_claim() -> None:
    sent, _ = await _push(
        _settle(_at(11, 40)),
        _at(11, 40),
        channel={"push_engine_p1_entry": False, "push_engine_p2_watch": True},
    )
    sent.assert_not_called()
    assert _sent_rows() == []
    await _assert_nothing_held()


async def test_p2_disabled_skips_p2_without_claim() -> None:
    sent, _ = await _push(
        _settle(_at(10, 10)),
        _at(10, 10),
        channel={"push_engine_p1_entry": True, "push_engine_p2_watch": False},
    )
    sent.assert_not_called()
    assert _sent_rows() == []
    await _assert_nothing_held()


async def test_p2_disabled_skips_cap_downgrade_to_fund_without_claim() -> None:
    for event_id in range(100, 100 + T1_DAILY_P1_CAP):
        await claim_t1_send(event_id, 7, "P1", "2026-12-01", T1_DAILY_P1_CAP)
    with patch("database.wall_break.count_t1_p1_sent", return_value=0):
        sent, _ = await _push(
            _settle(_at(11, 40)),
            _at(11, 40),
            channel={"push_engine_p1_entry": True, "push_engine_p2_watch": False},
        )
    sent.assert_not_called()
    assert (1, "FUND") not in _sent_rows()
    await _assert_nothing_held()


async def test_notify_exception_is_swallowed_and_next_still_sent() -> None:
    now = _at(12, 10)
    outcome = WallBreakOutcome(
        t1_upgrades=[_row(1), _row(2, trade_date="2026-11-27")],
        t1_entry_decisions={
            1: _decision(now),
            2: _decision(now, spot=101.0, max_pain=100.0),
        },
    )
    sent, _ = await _push(
        outcome, now, sent=AsyncMock(side_effect=[RuntimeError("dm failed"), True])
    )
    assert sent.await_count == 2


async def test_multiple_events_use_own_decision_and_limit_price() -> None:
    now = _at(12, 10)
    outcome = WallBreakOutcome(
        t1_upgrades=[_row(1), _row(2, trade_date="2026-11-27")],
        t1_entry_decisions={
            1: _decision(now),
            2: _decision(now, spot=101.0, max_pain=100.0),
        },
    )
    # 情境 B（紅線以上現金 ≥ NAV 6%）：非通道 4 上限 2 筆，兩張皆可准入
    sent, _ = await _push(outcome, now, account=_account(cash=50000.0))
    assert sent.await_count == 2
    for call, price, ymd in zip(
        sent.await_args_list, (100.0, 101.0), ("20261130", "20261127")
    ):
        assert call.kwargs["dedup_key"].endswith(ymd)
        assert call.kwargs["record"].price == price
        body = "\n".join(f.value for f in call.kwargs["embed"].fields)
        assert f"NVDA @ ${price:,.2f}" in body


@pytest.mark.parametrize("order_type", ["STOP", "STOP_LIMIT"])
async def test_live_stop_touch_marks_mode_live_and_downgrades_p1_to_p2(
    order_type: str,
) -> None:
    add_active_order(
        7, "NVDA", 10.0, order_type, "GTC_90", side="SELL", stop_price=101.5
    )
    now = _at(11, 40)
    sent, _ = await _push(_settle(now), now)
    assert sent.await_count == 1
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert "同日停損鎖：今日已觸發多單停損" in _embed_text(sent)
    assert get_daily_state(7, MODE_LIVE, "2026-12-01").has_long_stopout_today is True
    assert _sent_rows() == [(1, "FUND")]


async def test_live_stop_buy_order_ignored_and_p1_allowed() -> None:
    add_active_order(7, "NVDA", 10.0, "STOP", "GTC_90", side="BUY", stop_price=105.0)
    now = _at(11, 40)
    sent, _ = await _push(_settle(now), now)
    assert sent.await_count == 1
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P1"
    assert "同日停損鎖：無" in _embed_text(sent)
    assert get_daily_state(7, MODE_LIVE, "2026-12-01").has_long_stopout_today is False


async def test_live_stopout_state_read_failure_fail_closed_p2() -> None:
    now = _at(11, 40)
    with patch(
        "database.push_engine_state.has_long_stopout_any_mode",
        side_effect=RuntimeError("db down"),
    ):
        sent, _ = await _push(_settle(now), now)
    assert sent.await_count == 1
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert "同日停損鎖狀態讀取失敗" in _embed_text(sent)


async def test_prior_live_stopout_on_other_symbol_blocks_p1() -> None:
    await mark_long_stopout(7, MODE_LIVE, "2026-12-01")
    now = _at(12, 10)
    sent, _ = await _push(_upgrade(now), now)
    assert sent.await_count == 1
    assert _last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert "同日停損鎖" in _embed_text(sent)


async def test_notify_returns_false_releases_claim_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = _at(11, 40)
    with caplog.at_level(logging.WARNING):
        sent, _ = await _push(_settle(now), now, sent=AsyncMock(return_value=False))
    assert sent.await_count == 1
    assert _sent_rows() == []
    assert "釋放認領配額" in caplog.text
    # 配額未被燒毀，下一輪仍可認領並成功推送
    sent2, _ = await _push(_settle(now), now)
    assert sent2.await_count == 1
    assert _sent_rows() == [(1, "P1")]


async def test_notify_raises_logs_error_and_keeps_claim(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = _at(11, 40)
    with caplog.at_level(logging.ERROR):
        sent, _ = await _push(
            _settle(now), now, sent=AsyncMock(side_effect=RuntimeError("dm boom"))
        )
    assert sent.await_count == 1
    assert _sent_rows() == [(1, "P1")]
    err_logs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(err_logs) == 1
    msg = err_logs[0].getMessage()
    assert "event_id=1" in msg and "user_id=7" in msg and "tier=P1" in msg


async def test_in_window_settlement_funding_fail_claims_fund_no_duplicate_on_upgrade() -> (
    None
):
    poor = _account(boxx_shares=1.0)
    sent1, _ = await _push(_settle(_at(11, 40)), _at(11, 40), account=poor)
    assert sent1.await_count == 1
    assert _last(sent1)[0][2] == "push_engine_p2_watch"
    assert _last(sent1)[1]["dedup_key"] == "push_live_t1_fund_7_NVDA_20261130"
    assert _sent_rows() == [(1, "FUND")]

    sent2, _ = await _push(_upgrade(_at(12, 10)), _at(12, 10), account=poor)
    sent2.assert_not_called()


async def test_upgrade_after_p1_uses_read_only_has_t1_sent_not_claim() -> None:
    now = _at(12, 10)
    await _push(_upgrade(now), now)
    assert has_t1_sent(1, 7, "P1") is True
    with patch(
        "database.wall_break.claim_t1_send",
        side_effect=AssertionError("must not call claim_t1_send"),
    ):
        sent, load = await _push(_upgrade(_at(12, 40)), _at(12, 40))
    sent.assert_not_called()
    load.assert_not_called()


async def test_post_1520_settlement_card_uses_window_reason_and_ended_hint() -> None:
    sent, load = await _push(_settle(_at(15, 40)), _at(15, 40))
    load.assert_not_called()
    text = _embed_text(sent)
    assert "進場時窗：非 T+1 當日確認期" in text
    assert "資金閘門：" not in text
    assert "資金條件滿足" not in text
    assert "已結束" in text and "不再自動重估" in text
    assert "內自動重估" not in text


# ------------------------------------------------------------------ T+1 資金帳本接線

_T1_KEY = "push_live_t1_p1_7_NVDA_20261130"
_TRACKER = "services.core_rotation_target_tracker"


def _quota_used() -> int:
    return get_daily_state(7, MODE_DRY_RUN, "2026-12-01").active_trades_today


async def test_t1_funding_recorded_before_notify() -> None:
    order: list[str] = []

    def _log(name: str) -> bool:
        order.append(name)
        return True

    record = AsyncMock(side_effect=lambda *a: _log("record"))
    sent = AsyncMock(side_effect=lambda *a, **k: _log("notify"))
    with patch(f"{_TRACKER}.record_funding_instruction", new=record):
        await _push(_settle(_at(11, 40)), _at(11, 40), sent=sent)
    assert order == ["record", "notify"]
    assert record.await_args is not None
    user_id, day, card_id, orders, quantities = record.await_args.args
    assert (user_id, day, card_id) == (7, _at(11, 40).date(), _T1_KEY)
    assert card_id == _last(sent)[1]["dedup_key"]
    assert [o.side for o in orders] == ["SELL", "BUY"]
    assert (orders[-1].symbol, orders[-1].shares > 0) == ("NVDA", True)
    assert quantities["BOXX"] == 1000.0


@pytest.mark.parametrize("failure", [False, RuntimeError("db")])
async def test_t1_record_failure_releases_claim_and_quota(failure: Any) -> None:
    used_at_record: list[int] = []

    async def record(*args: Any) -> bool:
        used_at_record.append(_quota_used())
        if isinstance(failure, Exception):
            raise failure
        return bool(failure)

    with patch(f"{_TRACKER}.record_funding_instruction", new=record):
        sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40))
    sent.assert_not_called()
    # 記錄當下額度已認領，失敗後退回
    assert used_at_record == [1]
    assert _quota_used() == 0
    assert _sent_rows() == []


async def test_t1_notify_false_releases_funding_ledger() -> None:
    record = AsyncMock(return_value=True)
    release = AsyncMock(return_value=True)
    with patch(f"{_TRACKER}.record_funding_instruction", new=record), patch(
        f"{_TRACKER}.release_funding_instruction", new=release
    ):
        await _push(
            _settle(_at(11, 40)),
            _at(11, 40),
            sent=AsyncMock(return_value=False),
        )
    assert record.await_args is not None
    release.assert_awaited_once_with(7, record.await_args.args[1], _T1_KEY)
    assert _quota_used() == 0 and _sent_rows() == []


async def test_t1_notify_exception_keeps_funding_ledger() -> None:
    record = AsyncMock(return_value=True)
    release = AsyncMock(return_value=True)
    with patch(f"{_TRACKER}.record_funding_instruction", new=record), patch(
        f"{_TRACKER}.release_funding_instruction", new=release
    ):
        sent, _ = await _push(
            _settle(_at(11, 40)),
            _at(11, 40),
            sent=AsyncMock(side_effect=RuntimeError("boom")),
        )
    sent.assert_awaited_once()
    record.assert_awaited_once()
    release.assert_not_awaited()
    assert _quota_used() == 1 and _sent_rows() == [(1, "P1")]


async def test_upgrade_with_eight_stock_holdings_is_p2_without_funding_record() -> None:
    now = _at(12, 10)
    clean = "DELETE FROM assets WHERE user_id = ?"
    await execute_write_async(clean, (7,))
    try:
        for symbol in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH"):
            await execute_write_async(
                "INSERT INTO assets (user_id, symbol, context_type, metadata) "
                "VALUES (?, ?, 'HOLDING', ?)",
                (7, symbol, '{"quantity": 30}'),
            )
        record = AsyncMock(return_value=True)
        with patch(
            "services.core_rotation_target_tracker.record_funding_instruction",
            new=record,
        ):
            sent, _ = await _push(_upgrade(now), now)
    finally:
        await execute_write_async(clean, (7,))
    assert sent.await_count == 1
    assert _last(sent)[0][2] == "push_engine_p2_watch"
    assert "全帳戶個股已達 8/8 硬頂" in _embed_text(sent)
    record.assert_not_awaited()
    assert all(tier != "P1" for _, tier in _sent_rows())


# ------------------------------------------------------------------ T+1 進場卡帳本


def _ledger() -> list[EntryCard]:
    return get_unconsumed_entry_cards(7, MODE_DRY_RUN, "2026-01-01")


async def test_delivered_p1_records_full_card_and_mirror_keeps_it() -> None:
    from services import wall_break_entry_service as entry_service

    built: list[Any] = []
    real = entry_service.build_t1_user_card_with_account

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        result = await real(*args, **kwargs)
        built.append(result[0])
        return result

    now = _at(11, 40)
    with patch.object(entry_service, "build_t1_user_card_with_account", new=_spy):
        await _push(_settle(now), now)
    funding = built[-1].funding
    (stored,) = _ledger()
    assert (stored.symbol, stored.channel, stored.stage) == ("NVDA", "CH1", 1)
    assert (stored.sent_trade_date, stored.source) == ("2026-12-01", SOURCE_T1_P1)
    assert stored.entry_price == funding.limit_price
    assert stored.stop_price == funding.stop_price
    assert stored.target_shares == funding.target_shares
    assert stored.call_wall_at_entry == _decision(now).new_call_wall
    assert stored.breakout_wall == 99.0
    assert stored.position_tier == "TIER1_ATTACK"

    await mirror_t1_sends(7, MODE_DRY_RUN, [T1P1Send("NVDA", "2026-12-01", 98.0, 97.0)])
    assert _ledger() == [stored]


async def test_bare_mirrored_row_is_filled_not_duplicated() -> None:
    await mirror_t1_sends(7, MODE_DRY_RUN, [T1P1Send("NVDA", "2026-12-01", 99.0, 97.0)])
    (bare,) = _ledger()
    assert bare.stop_price is None
    await _push(_settle(_at(11, 40)), _at(11, 40))
    (filled,) = _ledger()
    assert filled.id == bare.id
    assert filled.stop_price is not None and filled.target_shares is not None


@pytest.mark.parametrize("hour", [10, 11])
async def test_no_ledger_row_for_p2_or_undelivered_p1(hour: int) -> None:
    now = _at(hour, 10 if hour == 10 else 40)
    result = AsyncMock(return_value=hour == 10)
    sent, _ = await _push(_settle(now), now, sent=result)
    sent.assert_awaited_once()
    assert _ledger() == []


async def test_notify_raise_still_records_ledger_and_propagates() -> None:
    now = _at(11, 40)
    pipe, _ = _pipe(WallBreakOutcome())
    boom = RuntimeError("dm boom")
    with patch(
        "services.notification_dispatcher.notify", new=AsyncMock(side_effect=boom)
    ), patch(
        "services.notification_dispatcher.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ), patch("market_analysis.intraday_pipeline.pipeline.datetime") as clock, patch(
        "services.wall_break_entry_service.load_account_snapshot",
        new=AsyncMock(return_value=_account()),
    ):
        clock.now.return_value = now
        with pytest.raises(RuntimeError) as raised:
            await pipe._push_wall_break_t1_entry(
                7, "NVDA", _row(), _METRICS, _decision(now), upgrade=False
            )
    assert raised.value is boom
    (stored,) = _ledger()
    assert stored.stop_price is not None


@pytest.mark.parametrize("raises", [False, True])
async def test_ledger_write_error_keeps_send_and_claims(
    raises: bool, caplog: pytest.LogCaptureFixture
) -> None:
    write = AsyncMock(side_effect=RuntimeError("db down"))
    release = AsyncMock(return_value=True)
    notify_mock = (
        AsyncMock(side_effect=RuntimeError("dm boom"))
        if raises
        else AsyncMock(return_value=True)
    )
    now = _at(11, 40)
    with patch("database.push_engine_state.record_entry_card", new=write), patch(
        f"{_TRACKER}.release_funding_instruction", new=release
    ), caplog.at_level(logging.WARNING):
        await _push(_settle(now), now, sent=notify_mock)
    write.assert_awaited_once()
    notify_mock.assert_awaited_once()
    release.assert_not_awaited()
    assert _quota_used() == 1 and _sent_rows() == [(1, "P1")]
    assert "帳本寫入失敗" in caplog.text
    if raises:
        assert "dm boom" in caplog.text
