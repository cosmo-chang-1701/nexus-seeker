"""逃生閥接線：紅燈鎖定一律關閉，只切換逃生閥。

封鎖新倉／加碼／BOXX 轉股票；出場、避險、保護性 Put、CC 賣出與 BOXX 歸集照常。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_dry_run as mod
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE, TIER_REDUCE
from market_analysis.dynamic_rollover.anti_washout import (
    _net_and_build_rebalance_instruction,
)
from market_analysis.mdd_lockout_policy import (
    ESCAPE_VALVE_EXIT_NOTE,
    RED_LOCKOUT_EXIT_NOTE,
    escape_valve_block_reason,
    redirect_exit_instruction,
)
from market_analysis.push_engine.silence_gate import (
    DailyCounters,
    SessionContext,
    SignalKind,
    SignalRequest,
    evaluate_silence_gate,
)
from services.account_snapshot import AccountSnapshot
from services.escape_valve_service import (
    EscapeValveBlock,
    get_escape_valve_entry_block,
)
from tests.unit import test_allocation_drift_service as drift
from tests.unit import test_mdd_lockout_wiring as wiring
from tests.unit import test_regime_hedge_engine as hedge
from tests.unit import test_rollover_breakeven_gate as breakeven
from tests.unit import test_wall_break_pipeline as wall
from tests.unit.test_push_engine_beat_the_market_wiring import _b_then_a, kv
from tests.unit.test_wall_break_pipeline import _funding_sources  # noqa: F401
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_B,
    WED,
    Harness,
    at,
    h,
)

__all__ = ["h", "kv"]

_GET = "services.escape_valve_service.get_escape_valve_entry_block"
_LOAD = "services.escape_valve_service.load_escape_valve_state"
_REASON = "逃生閥測試封鎖"
_PARKING_TITLE = "[排程] 體制 A 核心基地泊車"
_SWEEP_TITLE = "[排程] BOXX 歸集"


def _valve(active: bool) -> AbstractContextManager[Any]:
    block = EscapeValveBlock(_REASON, False) if active else None
    return patch(_GET, new=AsyncMock(return_value=block))


@contextmanager
def _read_fails() -> Iterator[None]:
    """讓真正的查詢函式在讀取狀態時失敗（fail-closed 路徑）。

    借用的測試框架會把查詢函式換成放行，故先換回本尊。
    """
    with patch(_GET, new=get_escape_valve_entry_block), patch(
        _LOAD, side_effect=RuntimeError("db")
    ):
        yield


def _blocked(mode: str) -> AbstractContextManager[Any]:
    return _valve(True) if mode == "active" else _read_fails()


_MODES = ("active", "read_failed")


# ── 靜默防火牆 ─────────────────────────────────────────────

_WHEN = datetime(2026, 12, 2, 16, 45, tzinfo=timezone.utc)  # 11:45 ET
_SESSION = SessionContext(True, at(WED, 9, 30).time(), at(WED, 16, 0).time())


def _gate(kind: SignalKind, priority: Any = "P0") -> Any:
    return evaluate_silence_gate(
        SignalRequest(priority=priority, kind=kind, symbol="AAA"),
        _WHEN,
        _SESSION,
        [],
        True,
        DailyCounters(0, False, escape_valve_block=_REASON),
        None,
    )


@pytest.mark.parametrize("kind", ["NEW_POSITION", "ADD_POSITION", "MINUS3X_BUY"])
@pytest.mark.parametrize("priority", ["P0", "P2"])
def test_gate_blocks_entries(kind: SignalKind, priority: str) -> None:
    decision = _gate(kind, priority)
    assert not decision.allowed
    assert _REASON in decision.reasons


@pytest.mark.parametrize(
    "kind",
    [
        "EXIT",
        "CC_CLOSE",
        "CC_SELL",
        "HEDGE_SWITCH",
        "PRE_EXECUTION_REMINDER",
        "SCHEDULED_EXECUTION",
        "BOXX_SWEEP",
    ],
)
def test_gate_passes_exits_and_hedges(kind: SignalKind) -> None:
    assert _gate(kind).allowed


@pytest.mark.parametrize("mode", _MODES)
async def test_daily_counters_carry_valve_reason(h: Harness, mode: str) -> None:
    cog = h.new_cog()
    tick = mod._Tick(now_et=at(WED, 11, 45), trade_date=WED, session=_SESSION)
    with _blocked(mode):
        counters = await cog._daily_counters(tick, 1)
    assert counters.escape_valve_block
    assert counters.mdd_red_lockout is False
    tick.daily.clear()
    with _valve(False):
        assert (await cog._daily_counters(tick, 1)).escape_valve_block is None


# ── 核心輪動 ───────────────────────────────────────────────

_TO_CORE = AccountSnapshot(
    nav=100_000.0,
    boxx_shares=100.0,
    boxx_price=100.0,
    held_qty={},
    red_line=13_000.0,
    unknown_reasons=(),
    non_boxx_equity=0.0,
    cash=15_000.0,
    core_index_equity=0.0,
)
_TO_BOXX = AccountSnapshot(
    nav=100_000.0,
    boxx_shares=0.0,
    boxx_price=100.0,
    held_qty={},
    red_line=13_000.0,
    unknown_reasons=(),
    non_boxx_equity=30_000.0,
    cash=13_000.0,
    core_index_equity=30_000.0,
)


def _snapshot(snap: AccountSnapshot) -> AbstractContextManager[Any]:
    return patch(
        f"{mod.__name__}.load_account_snapshot", new=AsyncMock(return_value=snap)
    )


async def test_boxx_to_core_blocked_and_handled(h: Harness, kv: dict[str, Any]) -> None:
    cog = h.new_cog()
    with _valve(True), _snapshot(_TO_CORE):
        await _b_then_a(h, cog)
    assert h.log_entries(mod.EVENT_CORE_ROTATION) == []
    h.mocks["notify"].assert_not_awaited()
    # 視為已處理：待辦清除，之後解除封鎖也不再補送同一次轉入
    assert cog._pending_core_rotation_from is None
    with _valve(False), _snapshot(_TO_CORE):
        await cog.run_tick(at(WED, 11, 10))
    assert h.log_entries(mod.EVENT_CORE_ROTATION) == []


async def test_boxx_to_core_read_failure_retries(
    h: Harness, kv: dict[str, Any]
) -> None:
    cog = h.new_cog()
    with _read_fails(), _snapshot(_TO_CORE):
        await _b_then_a(h, cog)
    assert h.log_entries(mod.EVENT_CORE_ROTATION) == []
    assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
    with _valve(False), _snapshot(_TO_CORE):
        await cog.run_tick(at(WED, 11, 10))
    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert [r["payload"]["direction"] for r in rows] == ["BOXX_TO_CORE"]


@pytest.mark.parametrize("mode", _MODES)
async def test_core_to_boxx_still_sent(
    h: Harness, kv: dict[str, Any], mode: str
) -> None:
    """HY OAS 觸發的撤回卡不受逃生閥限制（體制切換撤回卡已暫停）。"""
    cog = h.new_cog()
    hy = AsyncMock(
        return_value=replace(INITIAL_HY_OAS_STATE, effective_tier=TIER_REDUCE)
    )
    with _blocked(mode), _snapshot(_TO_BOXX), patch.object(mod, "get_hy_oas_state", hy):
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 0))
        h.inputs = INPUTS_B
        await cog.run_tick(at(WED, 11, 5))
    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert [r["payload"]["direction"] for r in rows] == ["CORE_TO_BOXX"]


# ── BOXX 歸集／核心泊車 ────────────────────────────────────


@pytest.mark.parametrize("mode", ["off", *_MODES])
async def test_parking_skipped_but_plain_sweep_runs(h: Harness, mode: str) -> None:
    h.inputs = INPUTS_A
    h.prices["BOXX"] = 100.0
    h.cash = {1: 20000.0}
    with _valve(False) if mode == "off" else _blocked(mode):
        await h.new_cog().run_tick(at(WED, 10, 0, 1))
    titles = [r["payload"]["title"] for r in h.log_entries("BOXX_SWEEP")]
    assert titles == [_PARKING_TITLE if mode == "off" else _SWEEP_TITLE]


# ── T+1 進場卡 ─────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["off", *_MODES])
async def test_t1_card_blocked_without_claim(mode: str, db_conn: Any) -> None:
    db_conn.execute("DELETE FROM wall_break_t1_sent")
    db_conn.commit()
    with wiring._lockout(False), _valve(False) if mode == "off" else _blocked(mode):
        sent, _ = await wall._push(wall._settle(wall._at(11, 40)), wall._at(11, 40))
    assert sent.await_count == (1 if mode == "off" else 0)
    assert wall._sent_rows() == ([(1, "P1")] if mode == "off" else [])
    db_conn.execute("DELETE FROM wall_break_t1_sent")
    db_conn.commit()


# ── DDP 掃描 ───────────────────────────────────────────────


@pytest.mark.parametrize("mode", _MODES)
async def test_ddp_auto_scan_blocked(mode: str) -> None:
    with _blocked(mode):
        notify, record = await wiring._run_scan(False)
    keys = [str(c.kwargs.get("dedup_key", "")) for c in notify.await_args_list]
    assert not any(k.startswith("ddp_alert_") for k in keys)
    assert record.await_count == 0


# ── 配置偏離 ───────────────────────────────────────────────


@pytest.mark.parametrize("mode", _MODES)
async def test_drift_into_stocks_blocked_without_advancing(
    mode: str, db_conn: Any
) -> None:
    world, bot = drift._World(), drift._bot()
    with wiring._lockout(False), _blocked(mode):
        await drift._run(world, bot, drift.DAY1)
    bot.queue_dm.assert_not_awaited()
    assert drift._state() is None
    with wiring._lockout(False), _valve(False):
        await drift._run(world, bot, drift.DAY2)
    bot.queue_dm.assert_awaited_once()


@pytest.mark.parametrize("mode", _MODES)
async def test_drift_into_boxx_still_sent(mode: str, db_conn: Any) -> None:
    world, bot = drift._World(), drift._bot()
    world.shares = {"NVDA": 100.0}
    world.target = 0.0
    with wiring._lockout(False), _blocked(mode):
        await drift._run(world, bot, date(2026, 11, 2))
    bot.queue_dm.assert_awaited_once()


# ── 轉倉指令規則 ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("scenario", "action", "blocked"),
    [
        ("PYRAMID_ADD", "OPEN_PYRAMID", True),
        ("SHORT_ENTRY", "OPEN_SHORT", True),
        ("CORE_DEPLOYMENT", "HOLD", True),
        ("MACRO_TOP_ESCAPE_DEFENSE", "BUY_PROTECTIVE_PUT", False),
        ("REGIME_HEDGE", "HEDGE_TIER1", False),
        ("REGIME_HEDGE", "HEDGE_TIER2", False),
        ("SATELLITE_REBALANCE", "LIQUIDATE", False),
    ],
)
def test_escape_valve_block_reason(scenario: str, action: str, blocked: bool) -> None:
    ins = wiring._ins(scenario, action, "AAA")
    assert (escape_valve_block_reason(ins) is not None) is blocked


def test_redirect_uses_valve_note() -> None:
    ins = wiring._ins("SATELLITE_REBALANCE", "LIQUIDATE", "AAA", target_core="VOO")
    out = redirect_exit_instruction(ins, note=ESCAPE_VALVE_EXIT_NOTE)
    assert out["target_core"] == "BOXX"
    assert ESCAPE_VALVE_EXIT_NOTE in out["reason"]
    assert RED_LOCKOUT_EXIT_NOTE not in out["reason"]


@pytest.mark.parametrize("mode", _MODES)
async def test_monitor_blocks_openings_keeps_exits_and_cc(mode: str) -> None:
    instructions = [
        wiring._ins("PYRAMID_ADD", "OPEN_PYRAMID", "AAA"),
        wiring._ins("CORE_DEPLOYMENT", "HOLD", "VOO"),
        wiring._ins(
            "SATELLITE_REBALANCE", "LIQUIDATE", "BBB", target_core="ZZZ", reason="r"
        ),
        wiring._ins("SATELLITE_REBALANCE", "HOLD", "CCC"),
    ]
    with _blocked(mode):
        notify, saved, _, _ = await wiring._run_monitor(False, instructions)
    keys = wiring._saved_keys(saved)
    assert "_AAA_" not in keys and "_VOO_" not in keys
    assert "_BBB_" in keys and "_CCC_" in keys
    assert "trim_covered_call" in wiring._channels(notify)
    cards = [c.kwargs["embed"] for c in notify.await_args_list if "record" in c.kwargs]
    text = "\n".join(
        f"{e.description}\n" + "\n".join(str(f.value) for f in e.fields) for e in cards
    )
    assert ESCAPE_VALVE_EXIT_NOTE in text
    assert "轉入 BOXX（逃生閥）" in text
    assert "轉入 VOO" not in text and "ZZZ" not in text


async def test_monitor_red_wins_over_valve() -> None:
    instructions = [wiring._ins("SATELLITE_REBALANCE", "HOLD", "CCC")]
    with _valve(True):
        notify, _, _, _ = await wiring._run_monitor(True, instructions)
    cards = [c.kwargs["embed"] for c in notify.await_args_list if "record" in c.kwargs]
    text = "\n".join(str(f.value) for e in cards for f in e.fields)
    assert "轉入 BOXX" in text and "（逃生閥）" not in text


@pytest.mark.parametrize("mode", _MODES)
async def test_monitor_hedge_and_put_identical_under_valve(mode: str) -> None:
    out = await hedge._run([hedge._asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")
    assert out[0]["action"] == "HEDGE_TIER1" and out[0]["hedge_plan"].legs
    instructions = [
        out[0],
        wiring._ins(
            "MACRO_TOP_ESCAPE_DEFENSE", "BUY_PROTECTIVE_PUT", "DDD", target_core="SPY"
        ),
    ]

    async def _sent(valve: AbstractContextManager[Any]) -> list[tuple[Any, Any]]:
        with valve, patch(
            "cogs.trading.portfolio_monitor.config.REGIME_HEDGE_TIER1_DRY_RUN", False
        ):
            notify, _, _, _ = await wiring._run_monitor(False, instructions)
        result = []
        for call in notify.await_args_list:
            record = call.kwargs.get("record")
            if record is not None and record.scenario != "COVERED_CALL_UNLOCK":
                embed = call.kwargs["embed"].to_dict()
                embed.pop("timestamp", None)
                result.append((embed, record))
        return result

    baseline = await _sent(_valve(False))
    assert len(baseline) == 2
    assert await _sent(_blocked(mode)) == baseline


# ── anti_washout 出場指令 ──────────────────────────────────


@pytest.mark.parametrize("mode", _MODES)
async def test_stop_exit_targets_boxx_under_valve(mode: str) -> None:
    with _blocked(mode):
        ins, _ = await wiring._rebalance(False)
    assert (ins["action"], ins["sell_ratio"]) == ("LIQUIDATE", 1.0)
    assert ins["target_core"] == "BOXX"
    assert ESCAPE_VALVE_EXIT_NOTE in ins["reason"]


async def test_hold_under_valve_has_no_exit_note() -> None:
    """保本上移停損的 HOLD 卡沒有賣出動作，不附逃生閥警語。"""
    valve = AsyncMock(return_value=EscapeValveBlock(_REASON, False))
    with wiring._lockout(False), patch(_GET, new=valve):
        out, _ = await breakeven._run(105.0, fetched=5.0)
    valve.assert_awaited()
    assert [i["action"] for i in out] == ["HOLD"]
    assert ESCAPE_VALVE_EXIT_NOTE not in wiring._all_text(out[0])


@pytest.mark.parametrize("mode", _MODES)
async def test_forced_settlement_no_roll_under_valve(mode: str) -> None:
    with _blocked(mode):
        ins, _ = await wiring._rebalance(
            False, instrument_type="OPTIONS", dte=1, quantity=1.0
        )
    assert (ins["action"], ins["sell_ratio"]) == ("LIQUIDATE", 1.0)
    assert ins["target_core"] == "BOXX"
    assert ESCAPE_VALVE_EXIT_NOTE in ins["reason"]
    assert "次月主力合約" not in wiring._all_text(ins)


async def test_forced_settlement_rolls_when_valve_inactive() -> None:
    with _valve(False):
        ins, _ = await wiring._rebalance(
            False, instrument_type="OPTIONS", dte=1, quantity=1.0
        )
    assert ins["target_core"] == "XYZ"
    assert "次月主力合約" in wiring._all_text(ins)


@pytest.mark.parametrize("mode", _MODES)
async def test_monitor_covered_call_overlay_identical_under_valve(mode: str) -> None:
    with patch(
        "market_analysis.index_microstructure.get_spx_capped_from_above_signal",
        new=AsyncMock(
            return_value={"is_capped": True, "swamp_strike": 460.0, "reason": "r"}
        ),
    ), patch(
        "market_analysis.strategy.find_lowest_strike_call_above_floor",
        new=AsyncMock(
            return_value={
                "strike": 465.0,
                "expiry": "2026-12-18",
                "bid": 3.4,
                "ask": 3.6,
                "mid": 3.5,
            }
        ),
    ):
        overlay = await DynamicRolloverEngine().evaluate_covered_call_overlay(
            1,
            [
                {
                    "symbol": "VOO",
                    "asset_class": "CORE",
                    "quantity": 500.0,
                    "avg_cost": 470.0,
                }
            ],
            set(),
        )
    assert overlay[0]["is_covered_call_overlay"] is True

    async def _sent(valve: AbstractContextManager[Any]) -> list[tuple[Any, Any]]:
        with valve:
            notify, _, _, _ = await wiring._run_monitor(False, [dict(overlay[0])])
        result = []
        for call in notify.await_args_list:
            record = call.kwargs.get("record")
            if record is not None and record.scenario == "CORE_DEPLOYMENT":
                embed = call.kwargs["embed"].to_dict()
                embed.pop("timestamp", None)
                result.append((embed, record))
        return result

    baseline = await _sent(_valve(False))
    assert len(baseline) == 1
    assert await _sent(_blocked(mode)) == baseline


@pytest.mark.parametrize(
    ("note", "action", "prefixed"),
    [
        (ESCAPE_VALVE_EXIT_NOTE, "HOLD", False),
        (ESCAPE_VALVE_EXIT_NOTE, "REDUCE", True),
        (ESCAPE_VALVE_EXIT_NOTE, "LIQUIDATE", True),
        (RED_LOCKOUT_EXIT_NOTE, "HOLD", True),
    ],
)
def test_rebalance_note_only_on_real_sells(
    note: str, action: str, prefixed: bool
) -> None:
    report = {
        "final_action": action,
        "final_target": "BOXX",
        "markdown_report": "r",
        "options_strategy": "s",
        "trigger_condition_report": "t",
        "cash_impact": "$0",
        "limit_price": None,
    }
    engine = DynamicRolloverEngine()
    ins = _net_and_build_rebalance_instruction(
        engine, "XYZ", 100.0, report, 0.5, lockout_note=note
    )
    assert ins["action"] == action
    assert (note in ins["reason"]) is prefixed
