"""Tier 2 → Tier 1 升級（通道 1 第 2 段加碼卡）接線測試。

沿用通道 1 加碼測試的 `AddOnEnv`（首批卡、停損、突破事件、65m、MDD）；持倉估值走真實
`load_valued_lots`（`assets` 持倉列＋引擎持倉＋首批卡停損＋即時報價）。每個「不出卡」案例
都與快樂路徑只差一個條件。首批停損 96、均價 100，故報價 104 恰為 +1R。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading import push_engine_tier2 as tier2
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    HyOasState,
)
from market_analysis.mdd_guard import STATE_YELLOW
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.position_tiers import PositionTier, StockHolding
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)
from services import stock_slot_service
from services.push_engine_position_sync import HoldingSnapshot, plan_position_sync
from tests.unit.test_push_engine_ch1_add_on import (
    AddOnEnv,
    _add_card,
    _position,
    _stop_order,
    add_on,
)
from tests.unit.test_push_engine_dry_run import INPUTS_B, WED, M, at, h
from tests.unit.test_push_engine_dry_run_ch1 import N, Ch1Harness, c, evaluation, run
from tests.unit.test_tier2_signal import _bars

__all__ = ["c", "h"]

T = "cogs.trading.push_engine_tier2"
TIER2 = PositionTier.TIER2_HTF_PROBE.value
TIER1 = PositionTier.TIER1_ATTACK.value
NOTE = "升級 Tier 2 → Tier 1"
_TIER1_FIVE = ("AAPL", "AMD", "AMZN", "GOOG", "META")
_GREEN = replace(INITIAL_HY_OAS_STATE, last_fred_date=date(2026, 12, 1))
_CARD_KEY = f"push_live_ch1_p1_1_NVDA_2_{WED.isoformat()}"


def _action(
    execute: date, status: str = push_state.ACTION_STATUS_PENDING
) -> push_state.ScheduledAction:
    return push_state.ScheduledAction(
        id=1,
        user_id=1,
        symbol="NVDA",
        action_kind=push_state.ACTION_BREAKDOWN_EXECUTE,
        reason="21 EMA 出場",
        created_trade_date=(execute - timedelta(days=1)).isoformat(),
        execute_trade_date=execute.isoformat(),
        status=status,
    )


@dataclass
class UpEnv:
    """可在單一測試內改寫的升級情境（預設全部條件成立）。"""

    add_on: AddOnEnv = field(
        default_factory=lambda: AddOnEnv(
            position=_position(position_tier=TIER2),
            profile=REGIME_PROFILE_AGGRESSIVE,
        )
    )
    price: float = 104.0
    hy: HyOasState = _GREEN
    bars: Any = field(default_factory=_bars)
    exit_action: Any = None
    escape_valve: Optional[str] = None


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Generator[None, None, None]:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id = 1")
        db_conn.execute("DELETE FROM push_engine_entry_cards WHERE user_id = 1")
        db_conn.commit()

    _clean()
    yield
    _clean()


def _hold(db_conn: Any, symbol: str, quantity: float = 30.0) -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata, buy_and_hold) "
        "VALUES (1, ?, 'HOLDING', ?, 0)",
        (symbol, json.dumps({"quantity": quantity, "avg_cost": 100.0})),
    )
    db_conn.commit()


@contextmanager
def upgrade(c: Ch1Harness, env: UpEnv) -> Iterator[UpEnv]:
    async def _bars_loader(symbol: str, trade_date: date) -> Any:
        return env.bars

    def _latest(*args: Any) -> Any:
        assert args[1:] == (
            push_state.MODE_DRY_RUN,
            "NVDA",
            push_state.ACTION_BREAKDOWN_EXECUTE,
        )
        if isinstance(env.exit_action, Exception):
            raise env.exit_action
        return env.exit_action

    async def _valve(user_id: int) -> Any:
        if env.escape_valve is None:
            return None
        return SimpleNamespace(reason=env.escape_valve)

    async def _hy(*args: Any, **kwargs: Any) -> HyOasState:
        return env.hy

    c.base.prices["NVDA"] = env.price
    with add_on(c, env.add_on):
        with (
            patch(f"{M}.get_hy_oas_state", new=_hy),
            patch(f"{T}.load_tier2_daily_bars", new=_bars_loader),
            patch.object(push_state, "get_latest_action", side_effect=_latest),
            patch(
                "services.escape_valve_service.get_escape_valve_entry_block",
                new=_valve,
            ),
        ):
            yield env


async def _drive(c: Ch1Harness, env: UpEnv) -> list[dict[str, Any]]:
    with upgrade(c, env):
        await run(c, WED, 11, 45)
    return c.ch1_rows()


def _p1_sends(c: Ch1Harness) -> list[Any]:
    return [
        call
        for call in c.base.mocks["notify"].await_args_list
        if str(call.kwargs.get("dedup_key", "")).startswith("push_live_ch1_p1_")
    ]


def _assert_no_card(c: Ch1Harness) -> None:
    assert _p1_sends(c) == []
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    c.base.mocks["claim"].assert_not_awaited()


def _reasons(rows: list[dict[str, Any]]) -> str:
    return " ".join(str(r) for row in rows for r in row["reasons"])


# ── 快樂路徑 ─────────────────────────────────────────────────────────
async def test_all_conditions_met_sends_one_stage2_card(
    c: Ch1Harness, db_conn: Any
) -> None:
    _hold(db_conn, "NVDA")
    real_slot = stock_slot_service.check_stock_slot
    with patch(f"{N}.check_stock_slot", side_effect=real_slot) as slot:
        (row,) = await _drive(c, UpEnv())

    assert row["verdict"] == "WOULD_PUSH", row["reasons"]
    (send,) = _p1_sends(c)
    assert send.args[2] == "push_engine_p1_entry"
    assert send.kwargs["dedup_key"] == _CARD_KEY
    assert slot.await_args is not None
    assert slot.await_args.kwargs == {"is_upgrade": True}
    c.base.mocks["claim"].assert_awaited_once()
    c.record_funding.assert_awaited_once()
    c.record_entry_card.assert_awaited_once()
    assert c.record_entry_card.await_args is not None
    card: push_state.EntryCard = c.record_entry_card.await_args.args[2]
    assert (card.symbol, card.channel, card.stage) == ("NVDA", "CH1", 2)
    assert card.position_tier == TIER1
    assert NOTE in row["reasons"]
    assert NOTE in row["payload"]["card"]["items"][3]


async def test_tier1_add_on_skips_upgrade_check(c: Ch1Harness, db_conn: Any) -> None:
    _hold(db_conn, "NVDA")
    env = UpEnv()
    env.add_on.position = _position()
    # 只影響升級鎖的條件不得波及 Tier 1 加碼
    env.bars = None
    env.exit_action = RuntimeError("db")
    env.price = 100.0
    with patch(f"{T}.check_tier2_upgrade", new_callable=AsyncMock) as check:
        (row,) = await _drive(c, env)
    check.assert_not_awaited()
    assert row["verdict"] == "WOULD_PUSH", row["reasons"]
    assert NOTE not in str(row["payload"]["card"]) + str(row["reasons"])


# ── 單一條件不成立即不出卡 ───────────────────────────────────────────
def _set(name: str, value: Any) -> Callable[[UpEnv], None]:
    def _apply(env: UpEnv) -> None:
        setattr(env, name, value)

    return _apply


def _set_add_on(name: str, value: Any) -> Callable[[UpEnv], None]:
    def _apply(env: UpEnv) -> None:
        setattr(env.add_on, name, value)

    return _apply


def _snap(**fields: Any) -> Callable[[UpEnv], None]:
    def _apply(env: UpEnv) -> None:
        env.add_on.snapshot.update(fields)

    return _apply


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_set("price", 103.9), "浮盈未達 +1R"),
        (_set_add_on("profile", REGIME_PROFILE_CONSERVATIVE), "未解鎖體制 A 積極模式"),
        (_set("hy", replace(_GREEN, effective_tier=TIER_CAUTION)), "HY OAS 非 🟢"),
        (_set("hy", replace(_GREEN, hysteresis_locked=True)), "HY OAS 恢復鎖定"),
        (_set("hy", INITIAL_HY_OAS_STATE), "HY OAS 非 🟢 或未知"),
        (_set_add_on("mdd", STATE_YELLOW), "帳戶回撤非正常狀態"),
        (_set_add_on("eod_ok", False), "帳戶回撤非正常狀態"),
        (_set("escape_valve", "啟用中"), "逃生閥"),
        (
            _snap(momentum=MomentumSnapshot(d=-1.0, d3=1.0, d_color="LightBlue")),
            "日線動能未大於零",
        ),
        (_set_add_on("m65", None), "65m 收盤價缺失"),
        (_set_add_on("breakout_day", None), "未出現帶量突破原 CallWall"),
        (_set_add_on("orders", [_stop_order(100.19, 30.0)]), "停損低於保本價"),
        (_set("exit_action", _action(WED)), "清倉出場"),
        (_set("exit_action", _action(WED + timedelta(days=1))), "清倉出場"),
        (
            _set("exit_action", _action(WED, push_state.ACTION_STATUS_EXECUTED)),
            "清倉出場",
        ),
        (_set("exit_action", _action(WED - timedelta(days=1))), "清倉出場尚未執行"),
        (
            _set(
                "exit_action",
                _action(WED - timedelta(days=1), push_state.ACTION_STATUS_REMINDED),
            ),
            "清倉出場尚未執行",
        ),
        (_set("exit_action", RuntimeError("db")), "出場排程讀取失敗"),
        (_set("bars", _bars([100.0] * 69 + [90.0])), "低於 8 EMA"),
        (_set("bars", None), "日線資料不可用"),
        (_set("bars", _bars([100.0] * 10)), "日線資料不可用"),
    ],
)
async def test_single_condition_blocks(
    c: Ch1Harness, db_conn: Any, change: Callable[[UpEnv], None], reason: str
) -> None:
    _hold(db_conn, "NVDA")
    env = UpEnv()
    change(env)
    rows = await _drive(c, env)
    _assert_no_card(c)
    assert reason in _reasons(rows), rows


async def test_stopout_today_blocks(c: Ch1Harness, db_conn: Any) -> None:
    _hold(db_conn, "NVDA")
    c.base.stopout = True
    rows = await _drive(c, UpEnv())
    _assert_no_card(c)
    assert "今日已有多單停損" in _reasons(rows)


async def test_regime_b_never_adds(c: Ch1Harness, db_conn: Any) -> None:
    """體制 B 不執行通道 1，Tier 2 持倉不會收到加碼卡。"""
    _hold(db_conn, "NVDA")
    c.base.inputs = INPUTS_B
    assert await _drive(c, UpEnv()) == []
    _assert_no_card(c)


@pytest.mark.parametrize(
    "exit_action",
    [
        _action(WED, push_state.ACTION_STATUS_CANCELLED),
        _action(WED - timedelta(days=1), push_state.ACTION_STATUS_EXECUTED),
    ],
)
async def test_cancelled_or_executed_past_exit_does_not_block(
    c: Ch1Harness, db_conn: Any, exit_action: push_state.ScheduledAction
) -> None:
    _hold(db_conn, "NVDA")
    await _drive(c, UpEnv(exit_action=exit_action))
    assert len(_p1_sends(c)) == 1


async def test_holdings_read_failure_blocks(c: Ch1Harness, db_conn: Any) -> None:
    _hold(db_conn, "NVDA")
    with patch(f"{T}.load_valued_lots", new=AsyncMock(return_value=None)):
        rows = await _drive(c, UpEnv())
    _assert_no_card(c)
    assert "帳戶 Tier 2 狀態讀取失敗" in _reasons(rows)


async def test_upgrade_check_timeout_blocks(c: Ch1Harness, db_conn: Any) -> None:
    _hold(db_conn, "NVDA")

    async def _slow(*args: Any) -> None:
        await asyncio.sleep(5)

    with (
        patch(f"{T}.load_tier2_account_state", new=_slow),
        patch(f"{T}.CH1_ACCOUNT_TIMEOUT_SECONDS", 0.2),
    ):
        rows = await _drive(c, UpEnv())
    _assert_no_card(c)
    assert "Tier 2 升級判定逾時" in _reasons(rows)


async def test_state_change_before_send_blocks(c: Ch1Harness, db_conn: Any) -> None:
    """第一次判定通過、送卡前出現清倉排程：不出卡、不記資金指令。"""
    _hold(db_conn, "NVDA")
    env = UpEnv()
    calls: list[int] = []

    def _latest(*args: Any) -> Any:
        calls.append(1)
        return None if len(calls) == 1 else _action(WED + timedelta(days=1))

    with upgrade(c, env), patch.object(push_state, "get_latest_action", new=_latest):
        await run(c, WED, 11, 45)
    assert len(calls) == 2
    _assert_no_card(c)
    assert "清倉出場" in _reasons(c.ch1_rows())


@pytest.mark.parametrize("stage", [1, 3])
async def test_upgrade_requires_stage_two(
    c: Ch1Harness, db_conn: Any, stage: int
) -> None:
    _hold(db_conn, "NVDA")
    result = evaluation("ENTRY", stage=stage, entry_kind="STANDARD")
    with upgrade(c, UpEnv()), patch(f"{N}.evaluate_channel1", return_value=result):
        await run(c, WED, 11, 45)
    _assert_no_card(c)
    expected = "持股標的不得出首批卡" if stage == 1 else "僅限第二段加碼"
    assert expected in _reasons(c.ch1_rows())


# ── Tier 1 已滿：先阻擋、只記錄汰弱順序 ──────────────────────────────
async def test_tier1_full_blocks_and_only_logs_ranking(
    c: Ch1Harness, db_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _hold(db_conn, "NVDA")
    for symbol in _TIER1_FIVE:
        _hold(db_conn, symbol, 5.0)
    with caplog.at_level(logging.INFO, logger=T):
        (row,) = await _drive(c, UpEnv())

    _assert_no_card(c)
    c.base.mocks["notify"].assert_not_awaited()
    assert row["verdict"] == "INFO"
    text = _reasons([row])
    assert "Tier 1 已滿 5/5" in text
    assert f"汰弱優先序: {'、'.join(_TIER1_FIVE)}" in text
    assert "card" not in row["payload"]
    assert any("汰弱優先序" in r.getMessage() for r in caplog.records)


# ── 保本提醒 ─────────────────────────────────────────────────────────
async def test_regime_a_tier2_holder_gets_breakeven_reminder(
    c: Ch1Harness, db_conn: Any
) -> None:
    """體制 A（通道 1 只在此體制執行）：Tier 2 浮盈達標而停損偏低時出保本提醒。"""
    _hold(db_conn, "NVDA")
    env = UpEnv()
    env.add_on.orders = [_stop_order(97.0, 30.0)]
    with patch.object(push_state, "upsert_engine_position", new_callable=AsyncMock):
        await _drive(c, env)
    keys = [
        str(call.kwargs.get("dedup_key"))
        for call in c.base.mocks["notify"].await_args_list
    ]
    assert keys == [f"push_live_ch1_be_1_NVDA_1_{WED.isoformat()}"]
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()


# ── 登記成交後 ───────────────────────────────────────────────────────
async def test_registered_add_on_flips_tier_and_keeps_slot_count(
    db_conn: Any,
) -> None:
    _hold(db_conn, "NVDA")
    _hold(db_conn, "AAPL", 5.0)
    position = _position(position_tier=TIER2)

    async def _counts(current: push_state.EnginePosition) -> Any:
        with patch.object(
            push_state, "get_engine_positions", return_value=[current]
        ) as reader:
            counts = await stock_slot_service.load_slot_counts(1)
        reader.assert_called_once()
        return counts

    before = await _counts(position)
    plan = plan_position_sync(
        [HoldingSnapshot("NVDA", 68.0, 101.76, "2026-12-02")],
        [position],
        [_add_card(sent_trade_date="2026-12-02", consumed_at=None)],
        existing_ch4_meta=frozenset(),
        excluded_symbols=frozenset(),
        now_et=at(WED, 12, 0),
        is_trading_day=lambda d: d.weekday() < 5,
    )
    (updated,) = plan.upserts
    assert (updated.stage, updated.position_tier) == (2, TIER1)
    after = await _counts(updated)

    assert (before.tier1, before.tier2, before.total) == (1, 1, 2)
    assert (after.tier1, after.tier2, after.total) == (2, 0, 2)


# ── 升級判定輔助函式 ─────────────────────────────────────────────────
def _tier2_state(**over: Any) -> tier2.Tier2AccountState:
    lot = StockHolding(
        symbol="NVDA",
        tier=PositionTier.TIER2_HTF_PROBE,
        quantity=30.0,
        market_value=3120.0,
        unrealized_r=1.5,
    )
    base = tier2.Tier2AccountState(
        holdings=(lot,),
        hy_tier=_GREEN.effective_tier,
        hy_oas_locked=False,
        mdd_level="NORMAL",
        escape_valve_status="INACTIVE",
        has_long_stopout_today=False,
        daily_active_trades=0,
    )
    return replace(base, **over)


async def _refusal(
    state: tier2.Tier2AccountState,
    regime: str = "A",
    profile: Any = None,
) -> Optional[str]:
    host = MagicMock()
    if isinstance(profile, Exception):
        host._entry_profile = AsyncMock(side_effect=profile)
    else:
        host._entry_profile = AsyncMock(
            return_value=profile or REGIME_PROFILE_AGGRESSIVE
        )
    tick = SimpleNamespace(trade_date=WED, date_text=WED.isoformat())
    decision = SimpleNamespace(regime=regime)
    with (
        patch(f"{T}.load_tier2_account_state", new=AsyncMock(return_value=state)),
        patch(f"{T}.load_tier2_daily_bars", new=AsyncMock(return_value=_bars())),
        patch.object(push_state, "get_latest_action", return_value=None),
    ):
        return await tier2.check_tier2_upgrade(
            host,
            tick,  # type: ignore[arg-type]
            1,
            "NVDA",
            decision,  # type: ignore[arg-type]
        )


async def test_helper_allows_base_case() -> None:
    assert await _refusal(_tier2_state()) is None


@pytest.mark.parametrize(
    ("over", "regime", "reason"),
    [
        ({}, "B", "體制 B 禁止對 Tier 2 加碼"),
        ({}, "C", "未解鎖體制 A 積極模式"),
        ({"mdd_level": STATE_YELLOW}, "A", "MDD"),
        ({"mdd_level": None}, "A", "MDD"),
        ({"daily_active_trades": 3}, "A", "3"),
        ({"daily_active_trades": None}, "A", "筆數未知"),
        ({"has_long_stopout_today": None}, "A", "多單停損"),
    ],
)
async def test_helper_refusals(over: dict[str, Any], regime: str, reason: str) -> None:
    refusal = await _refusal(_tier2_state(**over), regime)
    assert refusal is not None and reason in refusal, refusal


async def test_helper_profile_failure_refuses() -> None:
    refusal = await _refusal(_tier2_state(), profile=RuntimeError("db"))
    assert refusal == "Tier 2 升級判定讀取失敗（fail-closed）"
