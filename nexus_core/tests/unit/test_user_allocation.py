"""單元測試：配置目標解析、進場資金與同日資金帳本。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional

import config
import pytest
from database.connection import execute_write_async
from database.core_rotation_state import CoreRotationRecord
from market_analysis.hy_oas_throttle import HY_OAS_UNAVAILABLE_STATE
from market_analysis.mdd_guard import STATE_RED, STATE_YELLOW
from market_analysis.regime_allocation import RotationOrder
from services import core_rotation_service as mod
from services import core_rotation_target_tracker as tracker
from services.account_snapshot import AccountSnapshot
from tests.unit import test_core_rotation_service as base
from tests.unit.test_core_rotation_service import Sources

UID, TODAY, NOW = base.UID, base.TODAY, base.NOW
# 沿用輪動服務測試的來源假實作 fixture
src = base.src


async def _allocation(
    live: Any = "B", buffer: Optional[float] = 0.8
) -> mod.UserAllocation:
    market = await mod.load_rotation_market_context(
        live_regime=live, spx_buffer_pct=buffer, now=NOW
    )
    return await mod.resolve_user_allocation(UID, market=market)


def _fund(allocation: mod.UserAllocation, snapshot: AccountSnapshot, buy: float) -> Any:
    return mod.fund_entry(allocation, snapshot, buy, now_ts=NOW.timestamp())


def _sells(plan: Any) -> list[tuple[str, int]]:
    return [(o.symbol, o.shares) for o in plan.sells]


def _account(**kwargs: Any) -> AccountSnapshot:
    """現金 1 萬、BOXX 2 萬、SPY 5 萬、QQQ 2 萬。"""
    kwargs.setdefault("cash", 10_000.0)
    kwargs.setdefault("legs", base._legs(boxx=200, spy=100, qqq=50))
    return base._snapshot(**kwargs)


async def test_allocation_available_when_record_exists_today(src: Sources) -> None:
    src.record = CoreRotationRecord(UID, TODAY, "k", "B", "SENT", False, None)
    allocation = await _allocation()
    assert allocation.ok and allocation.today_record == src.record
    decision = await base._decide("B")
    assert decision.status == "HOLD" and decision.reasons == ("今日已有輪動紀錄",)


async def test_pending_a_to_b_uses_confirmed_floor_without_core_sell(
    src: Sources,
) -> None:
    src.closes = base._closes("A")
    src.profile = (mod.PROFILE_MODE_AUTO, base._profile("AGGRESSIVE"), True)
    src.tactical = True
    allocation = await _allocation("B", -0.2)
    assert allocation.ok and allocation.pending and allocation.regime == "A"
    assert allocation.target is not None
    assert allocation.target.boxx_floor == 0.15
    assert not allocation.target.stock_first
    assert not allocation.target.allow_core_sell
    assert allocation.target_key is None
    decision = await base._decide("B", -0.2)
    assert decision.status == "HOLD" and decision.target_key is None
    assert decision.plan is None
    await tracker.record_target_key(UID, TODAY, decision.target_key)
    assert await tracker.load_funding_ledger(UID, TODAY) == tracker.FundingLedger()
    assert not await tracker.load_target_changed_since(UID, base.LATEST)


async def test_decide_and_allocation_share_target_key(src: Sources) -> None:
    for regime in ("A", "B", "C"):
        src.closes = base._closes(regime)
        allocation = await _allocation(regime)
        decision = await base._decide(regime)
        assert allocation.target_key is not None
        assert decision.target_key == allocation.target_key
        assert decision.target == allocation.target


async def test_mdd_red_is_not_ok(src: Sources) -> None:
    src.mdd = STATE_RED
    allocation = await _allocation()
    assert allocation.status == "HOLD" and not allocation.ok
    assert not _fund(allocation, _account(), 1_000.0).ok


async def test_mdd_yellow_blocks_core_buy(src: Sources) -> None:
    src.mdd = STATE_YELLOW
    allocation = await _allocation()
    assert allocation.ok and allocation.target is not None
    assert not allocation.target.allow_core_buy


async def test_stale_hy_is_not_ok(src: Sources) -> None:
    for hy in (
        (base._hy_state(base.date(2026, 12, 16)), True),
        (HY_OAS_UNAVAILABLE_STATE, False),
    ):
        src.hy = hy
        allocation = await _allocation()
        assert allocation.status == "INSUFFICIENT_DATA" and allocation.target is None


async def test_stale_mdd_reason_carries_last_reading_date(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _last(user_id: int, today: Any) -> Any:
        return base.date(2026, 12, 17)

    monkeypatch.setattr(mod, "last_eod_reading_date", _last)
    src.eval_date = base.date(2026, 12, 17)
    allocation = await _allocation()
    assert not allocation.ok
    assert "2026-12-17" in allocation.reasons[0]


async def test_live_context_failure_is_not_ok(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    from market_analysis import index_microstructure

    async def _none() -> None:
        return None

    async def _boom() -> None:
        raise RuntimeError("boom")

    for fake in (_none, _boom):
        monkeypatch.setattr(index_microstructure, "get_market_regime_inputs", fake)
        market = await mod.load_live_market_context(NOW)
        assert not market.ok
        assert not (await mod.resolve_user_allocation(UID, market=market)).ok


async def test_fund_entry_uses_cash_then_boxx_then_core(src: Sources) -> None:
    allocation = await _allocation()  # 體制 B：BOXX 下限 0
    plan = _fund(allocation, _account(), 50_000.0)
    assert plan.ok and plan.cash_usd == 10_000.0
    assert _sells(plan) == [("BOXX", 200), ("SPY", 40)]
    small = _fund(allocation, _account(), 5_000.0)
    assert small.ok and small.cash_usd == 5_000.0 and small.sells == ()


async def test_fund_entry_unknown_collateral_refused(src: Sources) -> None:
    allocation = await _allocation()
    for snapshot in (
        _account(collateral=None),
        _account(cash=None),
        _account(nav=None),
        base._missing("QQQ", quantity=None),
    ):
        plan = _fund(allocation, snapshot, 1_000.0)
        assert not plan.ok and plan.sells == ()


async def test_fund_entry_stale_quote_refused(src: Sources) -> None:
    allocation = await _allocation()
    stale = base._stale("SPY", base._ts() - mod.QUOTE_MAX_AGE_SECONDS - 1)
    plan = _fund(allocation, stale, 1_000.0)
    assert not plan.ok and "SPY 報價" in plan.reasons[0]


async def test_fund_entry_blocked_until_rotation_reflected(src: Sources) -> None:
    card = await base._decide("B")
    assert card.status == "READY" and card.target_key is not None
    src.record = CoreRotationRecord(
        UID, TODAY, card.target_key, "B", "SENT", False, card.plan_json
    )
    allocation = await _allocation()
    plan = _fund(allocation, base._snapshot(), 1_000.0)
    assert not plan.ok and plan.reasons == ("今日輪動卡尚未反映在持股",)
    moved = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=125))
    assert _fund(allocation, moved, 1_000.0).ok


async def test_fund_entry_unreadable_record_refused(src: Sources) -> None:
    for raw in (None, "{", '{"v": 9}'):
        src.record = CoreRotationRecord(UID, TODAY, "k", "B", "CLAIMED", False, raw)
        plan = _fund(await _allocation(), _account(), 1_000.0)
        assert not plan.ok and plan.reasons == ("今日輪動紀錄無法解析",)


async def test_kill_switch_stops_core_sale_funding(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocation = await _allocation()
    assert _fund(allocation, _account(), 50_000.0).ok
    monkeypatch.setattr(config, "CORE_ROTATION_CARDS_ENABLED", False)
    assert not _fund(allocation, _account(), 50_000.0).ok
    plan = _fund(allocation, _account(), 25_000.0)
    assert plan.ok and _sells(plan) == [("BOXX", 150)]


# ---------------------------------------------------------------------------
# 同日資金帳本
# ---------------------------------------------------------------------------

_HELD = {"BOXX": 200.0, "SPY": 100.0, "QQQ": 50.0, "NVDA": 0.0}
_ENTRY = (RotationOrder("BOXX", "SELL", 100), RotationOrder("NVDA", "BUY", 40))


def _after(boxx: float, nvda: Optional[float]) -> AccountSnapshot:
    snapshot = _account(legs=base._legs(boxx=boxx, spy=100, qqq=50))
    return replace(snapshot, held_qty={} if nvda is None else {"NVDA": nvda})


async def _record(
    card_id: str,
    orders: Any,
    held: Any = None,
    *,
    protective: bool = False,
) -> bool:
    return await tracker.record_funding_instruction(
        UID, TODAY, card_id, orders, held or _HELD, protective=protective
    )


async def test_funding_ledger_requires_every_leg(src: Sources) -> None:
    assert await _record("e1", _ENTRY)
    allocation = await _allocation()
    assert allocation.funding_ledger.symbols == ("BOXX", "NVDA")
    for boxx, nvda in (
        (200, 0.0),  # 未動
        (100, 0.0),  # 只賣 BOXX
        (200, 40.0),  # 只買個股
        (150, 40.0),  # 部分成交
        (100, None),  # 個股持股未知
    ):
        plan = _fund(allocation, _after(boxx, nvda), 1_000.0)
        assert not plan.ok and plan.reasons == ("今日已有資金指令，請先更新持股",)
    assert _fund(allocation, _after(100, 40.0), 1_000.0).ok


async def test_second_card_from_stale_allocation_is_rejected(src: Sources) -> None:
    allocation = await _allocation()
    assert _fund(allocation, _account(), 1_000.0).ok
    assert await _record("e1", _ENTRY)
    other = (RotationOrder("QQQ", "SELL", 5),)
    assert not await _record("e2", other)
    assert len((await tracker.load_funding_ledger(UID, TODAY)).legs) == 2


async def test_release_makes_funding_available_again(src: Sources) -> None:
    assert await _record("e1", _ENTRY)
    assert await _record("e1", _ENTRY)
    ledger = await tracker.load_funding_ledger(UID, TODAY)
    assert [leg.shares for leg in ledger.legs] == [100.0, 40.0]
    assert not _fund(await _allocation(), _after(200, 0.0), 1_000.0).ok
    assert await tracker.release_funding_instruction(UID, TODAY, "e1")
    assert await tracker.release_funding_instruction(UID, TODAY, "e1")
    assert _fund(await _allocation(), _after(200, 0.0), 1_000.0).ok


async def test_released_c_card_retry_gives_full_sell(src: Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=125))
    first = await base._decide("C")
    assert first.plan is not None
    held = {"BOXX": 0.0, "SPY": 100.0, "QQQ": 125.0}
    assert await _record("c1", first.plan.orders, held)
    assert await tracker.release_funding_instruction(UID, TODAY, "c1")
    retry = await base._decide("C")
    assert base._orders(retry) == base._orders(first)


async def test_protective_merge_and_exact_remainder() -> None:
    sell = (RotationOrder("SPY", "SELL", 10),)
    buy = (RotationOrder("QQQ", "BUY", 5),)
    assert not await _record("c0", buy, protective=True)
    assert await _record("c1", sell, protective=True)
    assert not await _record("e1", sell)
    assert await _record("c2", sell, protective=True)
    ledger = await tracker.load_funding_ledger(UID, TODAY)
    assert tracker.pending_sell_shares(ledger, {"SPY": 96.0}) == {"SPY": 16.0}
    assert tracker.unreflected_legs(ledger, {"SPY": 90.0})

    # 95% 只解除阻擋，未成交股數仍照扣
    assert not tracker.unreflected_legs(ledger, {"SPY": 80.4})
    assert tracker.pending_sell_shares(ledger, {"SPY": 80.4}) == {
        "SPY": pytest.approx(0.4)
    }
    # 全部成交的舊指令於下次記錄時移除
    assert await _record("e1", buy, {**_HELD, "SPY": 80.0})
    assert (await tracker.load_funding_ledger(UID, TODAY)).symbols == ("QQQ",)
    tomorrow = TODAY + base.timedelta(days=1)
    assert await tracker.load_funding_ledger(UID, tomorrow) == tracker.FundingLedger()


async def test_tolerated_remainder_is_carried_to_next_card() -> None:
    sell = (RotationOrder("SPY", "SELL", 100),)
    assert await _record("e1", sell)
    partly = {**_HELD, "SPY": 4.0}
    assert await _record("e2", (RotationOrder("SPY", "SELL", 2),), partly)
    ledger = await tracker.load_funding_ledger(UID, TODAY)
    assert tracker.unreflected_legs(ledger, {"SPY": 4.0})
    assert not tracker.unreflected_legs(ledger, {"SPY": 2.0})
    assert tracker.pending_sell_shares(ledger, {"SPY": 2.0}) == {"SPY": 4.0}


async def test_fund_entry_excludes_unsold_remainder(src: Sources) -> None:
    assert await _record("e1", (RotationOrder("BOXX", "SELL", 100),))
    plan = _fund(await _allocation(), _after(104, 0.0), 50_000.0)
    assert plan.ok and _sells(plan)[0] == ("BOXX", 100)


async def _corrupt(day: Any) -> None:
    await execute_write_async(
        "INSERT OR REPLACE INTO kv_cache (key, value, updated_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        (f"core_rotation_funding_{UID}_{day.isoformat()}", "{"),
    )


async def test_funding_ledger_read_failure_refuses(src: Sources) -> None:
    await _corrupt(TODAY)
    assert not await _record("e1", _ENTRY)
    assert not await tracker.release_funding_instruction(UID, TODAY, "e1")
    plan = _fund(await _allocation(), _account(), 1_000.0)
    assert not plan.ok and plan.reasons == ("資金指令紀錄讀取失敗",)
    decision = await base._decide("B")
    assert decision.status == "INSUFFICIENT_DATA" and decision.plan is None

    tomorrow = TODAY + base.timedelta(days=1)
    assert await tracker.load_funding_ledger(UID, tomorrow) == tracker.FundingLedger()
    assert await tracker.record_funding_instruction(UID, tomorrow, "e1", _ENTRY, _HELD)
    assert (await tracker.load_funding_ledger(UID, tomorrow)).legs


async def test_outstanding_instruction_holds_rotation(src: Sources) -> None:
    assert await _record("e1", _ENTRY)
    src.snapshot = replace(base._snapshot(), held_qty={"NVDA": 0.0})

    async def _snap(bot: Any, user_id: int, **kwargs: Any) -> Any:
        assert kwargs["symbols"] == ("NVDA",)
        return src.snapshot

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mod, "load_account_snapshot", _snap)
        decision = await base._decide("B")
    assert decision.status == "HOLD" and decision.plan is None
    assert decision.reasons[-1] == "今日已有資金指令，請先更新持股"


async def test_regime_c_sell_subtracts_ordered_shares(src: Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=125))
    free = await base._decide("C")
    held = {"BOXX": 0.0, "SPY": 100.0, "QQQ": 125.0}
    order = (RotationOrder("SPY", "SELL", 90),)
    assert await _record("e1", order, held)
    decision = await base._decide("C")
    assert decision.status == "READY"
    orders = base._orders(decision)
    assert {side for _, side, _ in orders} == {"SELL"}
    sold = {symbol: shares for symbol, _, shares in orders}
    assert sold["SPY"] <= 10 < dict((s, n) for s, _, n in base._orders(free))["SPY"]


async def test_regime_c_locked_shares_never_oversold(src: Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=125, locked=50))
    held = {"BOXX": 0.0, "SPY": 100.0, "QQQ": 125.0}
    order = (RotationOrder("SPY", "SELL", 40), RotationOrder("QQQ", "SELL", 75))
    assert await _record("e1", order, held)
    decision = await base._decide("C")
    sold = {symbol: shares for symbol, _, shares in base._orders(decision)}
    assert 0 < sold["SPY"] <= 10
    assert "QQQ" not in sold


async def test_regime_c_partly_executed_sell(src: Sources) -> None:
    src.closes = base._closes("C")
    held = {"BOXX": 0.0, "SPY": 100.0, "QQQ": 0.0}
    assert await _record("e1", (RotationOrder("SPY", "SELL", 90),), held)
    # 已成交 40、尚有 50 未成交：僅剩 10 股可再指示賣出
    src.snapshot = base._snapshot(nav=30_000.0, legs=base._legs(boxx=0, spy=60, qqq=0))
    decision = await base._decide("C")
    assert base._orders(decision) == [("SPY", "SELL", 10)]


async def test_executed_entry_then_c_card_records_from_decision(src: Sources) -> None:
    assert await _record("e1", _ENTRY)
    src.closes = base._closes("C")
    snapshot = replace(
        base._snapshot(legs=base._legs(boxx=100, spy=100, qqq=125)),
        held_qty={"NVDA": 40.0},
    )

    async def _snap(bot: Any, user_id: int, **kwargs: Any) -> Any:
        return snapshot

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mod, "load_account_snapshot", _snap)
        decision = await base._decide("C")
    assert decision.plan is not None and decision.account is not None
    assert {o.side for o in decision.plan.orders} == {"SELL", "BUY"}
    assert not decision.protective_only
    assert await tracker.record_funding_instruction(
        UID,
        TODAY,
        "c1",
        decision.plan.orders,
        decision.account.ledger_quantities,
        protective=decision.protective_only,
    )
    # 已反映的買進於記錄時移除
    ledger = await tracker.load_funding_ledger(UID, TODAY)
    assert "NVDA" not in ledger.symbols


async def test_protective_only_flag_and_same_card_id(src: Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(legs=base._legs(boxx=0, spy=100, qqq=125))
    held = {"BOXX": 0.0, "SPY": 100.0, "QQQ": 125.0}
    order = (RotationOrder("SPY", "SELL", 10),)
    assert await _record("e1", order, held)
    assert await _record("e1", order, held)
    assert not await _record("e1", (RotationOrder("SPY", "SELL", 11),), held)
    decision = await base._decide("C")
    assert decision.protective_only and decision.plan is not None
    assert {o.side for o in decision.plan.orders} == {"SELL"}
