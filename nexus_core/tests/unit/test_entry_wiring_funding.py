"""單元測試：個股進場卡（Tier 1–4 與 T+1）的共用下限、籌資與同日資金帳本接線。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from cogs.embed_builders.push_engine_embeds import build_push_p1_embed
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import HY_OAS_UNAVAILABLE_STATE
from market_analysis.mdd_guard import STATE_RED
from market_analysis.push_engine.card_payload import (
    ComplianceSnapshot,
    FundingInstruction,
    build_p1_card,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.silence_gate import classify_cash_scenario
from market_analysis.regime_allocation import (
    EntryFundingPlan,
    RotationOrder,
)
from services import core_rotation_target_tracker as tracker
from services import wall_break_entry_service as wes
from services.account_snapshot import AccountSnapshot, RotationLeg
from services.core_rotation_service import UserAllocation
from tests.unit.test_push_engine_ch1_add_on import AddOnEnv, add_on
from tests.unit.test_push_engine_ch2_ch3_wiring import (
    INPUTS_B,
    _ch2_snapshot,
    _ch3_entry_snapshot,
    ch3_enabled,
)
from tests.unit.test_push_engine_dry_run import h
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    WED,
    Ch1Harness,
    c,
    evaluation,
    ok_allocation,
    rotation_legs,
    run,
)
from tests.unit.test_wall_break_entry import (
    account,
    card_for,
    card_text,
    funding_sources,
    inputs,
    t1_snapshot,
)

__all__ = ["c", "ch3_enabled", "h"]

_UID = 1
# 保留原函式；`c` fixture 會 patch 掉模組屬性
_REAL_RECORD = tracker.record_funding_instruction
_REAL_RELEASE = tracker.release_funding_instruction


def _legs(
    *, boxx: float = 0.0, spy: float = 0.0, qqq: float = 0.0, spy_locked: float = 0.0
) -> dict[str, RotationLeg]:
    legs = rotation_legs(115.0, boxx)
    legs["SPY"] = replace(legs["SPY"], quantity=spy, cc_locked_shares=spy_locked)
    legs["QQQ"] = replace(legs["QQQ"], quantity=qqq)
    return legs


def _with_account(c: Ch1Harness, **changes: Any) -> Any:
    original = c._account

    async def load(*args: Any, **kwargs: Any) -> AccountSnapshot:
        return replace(await original(*args, **kwargs), **changes)

    return patch(f"{N}.load_account_snapshot", side_effect=load)


def _entry(c: Ch1Harness, **over: Any) -> None:
    c.result = evaluation("ENTRY", entry_kind="STANDARD", **over)


def _row(c: Ch1Harness) -> dict[str, Any]:
    rows = c.ch1_rows()
    assert len(rows) == 1
    return rows[0]


def _refused(c: Ch1Harness, expected: str) -> None:
    row = _row(c)
    assert row["verdict"] == "INFO"
    assert any(expected in r for r in row["reasons"]), row["reasons"]
    assert "card" not in row["payload"]
    c.record_funding.assert_not_awaited()


@pytest.fixture
def notify() -> Any:
    mock = AsyncMock(return_value=True)
    with patch("cogs.trading.push_engine_dry_run.notify", new=mock):
        yield mock


async def test_ch1_entry_allowed_with_zero_boxx(
    c: Ch1Harness, notify: AsyncMock
) -> None:
    _entry(c)
    with _with_account(c, cash=10_000.0, rotation_legs=_legs()):
        await run(c, WED, 11, 45)
    row = _row(c)
    assert row["verdict"] == "WOULD_PUSH"
    assert (
        "使用現金 $3,000.00 → 限價買入 NVDA 30 股"
        in (row["payload"]["card"]["items"][1])
    )
    assert notify.await_count == 1
    # 純現金進場也要記買進腿
    assert c.record_funding.await_args is not None
    assert c.record_funding.await_args.args[3] == (RotationOrder("NVDA", "BUY", 30),)


async def test_ch1_card_lists_cash_boxx_and_core_sales(
    c: Ch1Harness, notify: AsyncMock
) -> None:
    _entry(c)
    legs = _legs(boxx=5, spy=1, qqq=1)
    with _with_account(c, cash=1_500.0, rotation_legs=legs):
        await run(c, WED, 11, 45)
    row = _row(c)
    assert row["verdict"] == "WOULD_PUSH"
    items = row["payload"]["card"]["items"]
    assert items[1] == (
        "使用現金 $1,500.00 ＋ 賣出 BOXX 5 股 ＋ 賣出 SPY 1 股 ＋ 賣出 QQQ 1 股"
        " → 限價買入 NVDA 30 股 @ $100.00（下單後請先更新持股與現金）"
    )
    assert "BOXX＋現金 0.2%（下限 ≥ 0%） ｜ 整組計 1 筆主動交易" in items[4]
    assert all(len(item) <= 1000 for item in items)
    assert c.record_funding.await_args is not None
    orders = c.record_funding.await_args.args[3]
    assert [(o.symbol, o.side) for o in orders] == [
        ("BOXX", "SELL"),
        ("SPY", "SELL"),
        ("QQQ", "SELL"),
        ("NVDA", "BUY"),
    ]


def test_card_fields_within_limit_with_three_funding_legs() -> None:
    plan = EntryFundingPlan(
        True,
        12_345_678.0,
        tuple(RotationOrder(s, "SELL", 9_999_999) for s in ("BOXX", "SPY", "QQQ")),
        1.0,
        99.0,
        99.0,
        (("BOXX", 9_999_999), ("SPY", 9_999_999), ("QQQ", 9_999_999)),
        (),
    )
    card = build_p1_card(
        evaluation("ENTRY"),
        generated_at=datetime(2026, 12, 2, 11, 45, tzinfo=ET_TZ),
        funding=FundingInstruction(plan, 30, 100.0),
        compliance=ComplianceSnapshot(
            True,
            2,
            False,
            0,
            0,
            reserve_after_pct=55.0,
            boxx_floor_pct=70.0,
        ),
        nav=100_000.0,
        is_add_on=False,
    )
    assert "今日已有主動交易：請先更新持股與現金再下單" in card.items[4]
    for field in build_push_p1_embed(card).fields:
        assert field.value is not None and len(field.value) <= 1000


async def test_ch1_blocked_when_allocation_unknown(c: Ch1Harness) -> None:
    _entry(c)
    c.allocation = UserAllocation(
        "INSUFFICIENT_DATA", None, None, None, False, None, ("HY OAS 狀態讀取失敗",)
    )
    await run(c, WED, 11, 45)
    _refused(c, "HY OAS 狀態讀取失敗")


async def test_ch1_blocked_when_floor_would_break(c: Ch1Harness) -> None:
    _entry(c)
    c.allocation = ok_allocation(0.70)
    with _with_account(c, cash=0.0, rotation_legs=_legs(boxx=610)):
        await run(c, WED, 11, 45)
    # BOXX 70,150 − 下限 70,000 只剩 150，買不起 3,000
    _refused(c, "可動用資金不足")


@pytest.mark.parametrize("cash", [10_000.0, 0.0])
async def test_ch1_addon_stage_also_needs_funding(
    c: Ch1Harness, notify: AsyncMock, cash: float
) -> None:
    """加碼段不受槽位限制，但仍須籌資成立。"""
    env = AddOnEnv()
    original = c._account

    async def load(*args: Any, **kwargs: Any) -> AccountSnapshot:
        snap = await original(*args, **kwargs)
        return replace(snap, cash=cash, rotation_legs=_legs())

    with (
        add_on(c, env),
        patch(f"{N}.load_account_snapshot", side_effect=load),
        patch(f"{N}._held_ch1_slots", return_value=2),
    ):
        await run(c, WED, 11, 45)
    row = _row(c)
    if cash:
        assert row["verdict"] == "WOULD_PUSH"
        assert notify.await_count == 1
    else:
        _refused(c, "可動用資金不足")


async def test_mdd_red_builds_no_card(c: Ch1Harness) -> None:
    _entry(c)
    view = type("V", (), {"state": STATE_RED})()
    with (
        patch("services.mdd_guard_service.get_effective_mdd_view", return_value=view),
        patch(f"{N}.build_p1_card") as build,
    ):
        await run(c, WED, 11, 45)
    build.assert_not_called()
    _refused(c, "MDD 紅燈鎖定：禁止新倉")


async def test_ch4_entry_refused_without_funding(c: Ch1Harness) -> None:
    c.result = evaluation("VETOED")
    ch4 = evaluation("ENTRY", channel="CH4", stage=None, symbol="NVDA")
    c.allocation = ok_allocation()
    # 通道 4 動能條件成立
    momentum = type("P", (), {"path_a": True, "path_b": False})()
    with (
        _with_account(c, cash=0.0, rotation_legs=_legs()),
        patch(f"{N}.ch4_momentum_paths", return_value=momentum),
        patch(f"{N}.evaluate_channel4", return_value=ch4),
        patch(f"{N}.build_p1_card") as build,
    ):
        await run(c, WED, 11, 45)
    build.assert_not_called()
    rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(rows) == 1 and rows[0]["verdict"] == "INFO"
    assert any("可動用資金不足" in r for r in rows[0]["reasons"])
    c.record_funding.assert_not_awaited()


@pytest.mark.usefixtures("ch3_enabled")
async def test_ch2_ch3_use_fund_entry(c: Ch1Harness, notify: AsyncMock) -> None:
    """第 0 段探針／RS 龍頭零股：籌資被拒寫 INFO 不出卡；成立時卡片與帳本使用同一份方案。"""
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    for event, build, hour, minute, funded in (
        (ch1.EVENT_CH2, _ch2_snapshot, 15, 25, False),
        (ch1.EVENT_CH2, _ch2_snapshot, 15, 25, True),
        (ch1.EVENT_CH3, _ch3_entry_snapshot, 12, 0, False),
        (ch1.EVENT_CH3, _ch3_entry_snapshot, 12, 0, True),
    ):
        c.base.db_rows.clear()
        c.record_funding.reset_mock()

        async def load(sym: str, now: Any, **kw: Any) -> Any:
            return build(sym, now)

        with (
            patch(f"{N}.load_ch1_market_snapshot", new=load),
            _with_account(c, cash=100_000.0 if funded else 0.0, rotation_legs=_legs()),
        ):
            await run(c, WED, hour, minute)
        (row,) = c.base.log_entries(event)
        if funded:
            assert row["verdict"] == "WOULD_PUSH", row["reasons"]
            assert "使用現金" in row["payload"]["card"]["items"][1]
            assert c.record_funding.await_args is not None
            assert c.record_funding.await_args.args[3][-1].side == "BUY"
        else:
            assert row["verdict"] == "INFO"
            assert any("可動用資金不足" in r for r in row["reasons"])
            c.record_funding.assert_not_awaited()


async def test_market_context_loaded_once_per_tick(
    c: Ch1Harness, notify: AsyncMock
) -> None:
    _entry(c)
    c.watchlist = [(1, "AAA", True), (1, "NVDA", True)]
    market = AsyncMock(side_effect=c._market)
    with (
        _with_account(c, cash=10_000.0, rotation_legs=_legs()),
        patch(f"{N}.load_rotation_market_context", new=market),
    ):
        await run(c, WED, 11, 45)
        assert market.await_count == 1
        await run(c, WED, 12, 15)
    assert market.await_count == 2


@pytest.mark.parametrize(
    ("sent", "released"), [(True, False), (False, True), ("raise", False)]
)
async def test_undelivered_card_releases_funding(
    c: Ch1Harness, notify: AsyncMock, sent: Any, released: bool
) -> None:
    _entry(c)
    if sent == "raise":
        notify.side_effect = RuntimeError("boom")
    else:
        notify.return_value = sent
    with _with_account(c, cash=10_000.0, rotation_legs=_legs()):
        await run(c, WED, 11, 45)
    assert c.release_funding.await_count == int(released)


async def test_two_cards_same_day_never_sell_locked_shares(
    c: Ch1Harness, notify: AsyncMock
) -> None:
    """第一張卡賣出 SPY 後、持股未更新前不再出卡；更新後也不賣 CC 鎖定股。"""
    _entry(c)
    c.watchlist = [(1, "AAA", True), (1, "NVDA", True)]

    async def resolve(user_id: int, *, market: Any) -> UserAllocation:
        ledger = await tracker.load_funding_ledger(user_id, WED)
        return replace(ok_allocation(), funding_ledger=ledger)

    legs = _legs(spy=108, spy_locked=100.0)
    with (
        patch(f"{N}.resolve_user_allocation", side_effect=resolve),
        patch(f"{N}.record_funding_instruction", new=_REAL_RECORD),
        patch(f"{N}.release_funding_instruction", new=_REAL_RELEASE),
    ):
        with _with_account(c, cash=0.0, rotation_legs=legs):
            await run(c, WED, 11, 45)
        first, second = c.ch1_rows()
        assert first["verdict"] == "WOULD_PUSH"
        assert "賣出 SPY 5 股" in first["payload"]["card"]["items"][1]
        assert second["verdict"] == "INFO"
        assert "今日已有資金指令，請先更新持股" in second["reasons"]

        # 使用者更新持股：SPY 剩 103（其中 100 鎖定）、已買入第一檔
        c.base.db_rows.clear()
        held = first["symbol"]
        original = c._account

        async def updated(*args: Any, **kwargs: Any) -> AccountSnapshot:
            snap = await original(*args, **kwargs)
            qty: dict[str, float | None] = {
                s: (30.0 if s == held else 0.0) for s in kwargs["symbols"]
            }
            return replace(
                snap,
                cash=0.0,
                held_qty=qty,
                rotation_legs=_legs(spy=103, spy_locked=100.0),
            )

        c.watchlist = [(1, s, True) for s in ("AAA", "NVDA") if s != held]
        with patch(f"{N}.load_account_snapshot", side_effect=updated):
            await run(c, WED, 12, 15)
    (row,) = c.ch1_rows()
    # 未鎖定只剩 3 股（$1,800），不得動用鎖定股湊足 $3,000
    assert row["verdict"] == "INFO"
    assert any("遭 CC 鎖定" in r for r in row["reasons"])


def test_cash_scenario_uses_collateral_not_red_line() -> None:
    assert classify_cash_scenario(6_000.0, 0.0, 100_000.0) == "B"
    assert classify_cash_scenario(16_000.0, 10_001.0, 100_000.0) == "A"


def test_cash_scenario_unknown_collateral_is_a() -> None:
    for collateral in (None, -1.0, float("nan")):
        assert classify_cash_scenario(50_000.0, collateral, 100_000.0) == "A"


async def test_t1_hy_read_failure_is_not_green() -> None:
    market = AsyncMock(side_effect=RuntimeError("no inputs"))
    with (
        patch.object(wes, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("x"))),
        patch.object(wes.index_microstructure, "get_market_regime_inputs", market),
        patch.object(wes, "route_regime", wraps=wes.route_regime) as route,
    ):
        decision = await wes._load_regime("NVDA")
    assert decision.hy_oas_tier == HY_OAS_UNAVAILABLE_STATE.effective_tier
    assert route.call_args.kwargs["hy_oas_available"] is False


async def test_t1_funding_uses_shared_floor() -> None:
    """T+1 的下限取自配置目標，而非參數組的 40%。"""
    snap = t1_snapshot({"ABC": 0.0}, boxx_shares=540.0)
    load = AsyncMock(return_value=snap)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=ET_TZ)
    with patch.object(wes, "load_account_snapshot", load):
        with funding_sources(0.0):
            _, fund, floor = await wes._load_funding(None, _UID, "ABC", now, None)
            assert floor == 0.0 and fund is not None and fund(3_000.0).ok
        with funding_sources(0.40):
            _, fund, floor = await wes._load_funding(None, _UID, "ABC", now, None)
            assert floor == 40.0 and fund is not None and not fund(3_000.0).ok
    assert load.await_args is not None
    assert load.await_args.kwargs["need_rotation_legs"] is True


def test_t1_card_has_no_red_line_text() -> None:
    card = card_for()
    assert card.tier == "P1" and card.funding is not None
    text = card_text(card)
    assert "紅線" not in text
    assert "下單後請先更新持股與現金" in text
    assert "整組計 1 筆主動交易" in text
    assert "今日已有主動交易" not in text
    assert "今日已有主動交易" in card_text(card_for(shared=1, scenario="B"))


def test_t1_p2_header_is_neutral() -> None:
    card = card_for(inp=inputs(momentum_w=-1.0), acc=account())
    assert card.tier == "P2" and card.funding is None
    assert card.header_lines[1] == (
        "🚦 判定：⏸ 觀察名單（今日零下單；資金依體制配置目標）"
    )


async def test_ch1_record_failure_sends_nothing_and_uses_no_slot(
    c: Ch1Harness, notify: AsyncMock
) -> None:
    _entry(c)
    c.watchlist = [(1, "AAA", True), (1, "NVDA", True)]
    c.record_funding.side_effect = [False, True]
    claim = AsyncMock(return_value=True)
    with (
        _with_account(c, cash=10_000.0, rotation_legs=_legs()),
        patch(f"{N}._held_ch1_slots", return_value=1),
        patch.object(push_state, "claim_active_trade", new=claim),
    ):
        await run(c, WED, 11, 45)
    first, second = c.ch1_rows()
    assert first["verdict"] == "INFO"
    assert any("資金指令無法記錄" in r for r in first["reasons"])
    # 第一檔未占槽位與額度，第二檔仍可出卡
    assert second["verdict"] == "WOULD_PUSH", second["reasons"]
    assert notify.await_count == 1
    assert claim.await_count == 1


@pytest.mark.parametrize(
    ("error", "released"),
    [(RuntimeError("db"), True), (asyncio.CancelledError(), False)],
)
async def test_gate_failure_before_delivery_releases_funding(
    c: Ch1Harness, error: BaseException, released: bool
) -> None:
    _entry(c)
    with (
        _with_account(c, cash=10_000.0, rotation_legs=_legs()),
        patch.object(
            PushEngineDryRunCog, "_gate_and_record", AsyncMock(side_effect=error)
        ),
    ):
        try:
            await run(c, WED, 11, 45)
        except asyncio.CancelledError:
            pass
    c.record_funding.assert_awaited_once()
    assert c.release_funding.await_count == int(released)


@pytest.mark.parametrize(
    ("event", "build", "hour", "minute"),
    [
        (ch1.EVENT_CH2, _ch2_snapshot, 15, 25),
        (ch1.EVENT_CH3, _ch3_entry_snapshot, 12, 0),
    ],
)
@pytest.mark.usefixtures("ch3_enabled")
async def test_funding_snapshot_timeout_writes_info(
    c: Ch1Harness, event: str, build: Any, hour: int, minute: int
) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]

    async def load(sym: str, now: Any, **kw: Any) -> Any:
        return build(sym, now)

    with (
        patch(f"{N}.load_ch1_market_snapshot", new=load),
        patch.object(
            ch1.Ch1DryRunPhases,
            "_entry_funding",
            AsyncMock(side_effect=asyncio.TimeoutError),
        ),
    ):
        await run(c, WED, hour, minute)
    (row,) = c.base.log_entries(event)
    assert row["verdict"] == "INFO"
    assert "帳戶快照讀取逾時（fail-closed）" in row["reasons"]


async def test_ch4_funding_snapshot_timeout_writes_info(c: Ch1Harness) -> None:
    c.result = evaluation("VETOED")
    ch4 = evaluation("ENTRY", channel="CH4", stage=None, symbol="NVDA")
    momentum = type("P", (), {"path_a": True, "path_b": False})()
    with (
        patch(f"{N}.ch4_momentum_paths", return_value=momentum),
        patch(f"{N}.evaluate_channel4", return_value=ch4),
        patch.object(
            ch1.Ch1DryRunPhases,
            "_entry_funding",
            AsyncMock(side_effect=asyncio.TimeoutError),
        ),
    ):
        await run(c, WED, 11, 45)
    (row,) = c.base.log_entries(ch1.EVENT_CH4)
    assert row["verdict"] == "INFO"
    assert "帳戶快照讀取逾時（fail-closed）" in row["reasons"]
