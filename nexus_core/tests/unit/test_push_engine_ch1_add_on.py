"""Tier 1 浮盈加碼卡（第 2／3 段）接線測試：使用真實的 `evaluate_channel1`。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_cc_sell as cc_sell
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from database.regime_close_daily import RegimeClose, save_regime_close
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
)
from market_analysis.mdd_guard import STATE_RED, STATE_YELLOW, MddView
from market_analysis.push_engine.channel1_right_side import evaluate_channel1
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from services.pyramid_add_service import M65Hold
from services.regime_state_service import clear_regime_state_cache
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_A_WIDE,
    M,
    WED,
    at,
    h,
    regime_inputs,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    Ch1Harness,
    c,
    evaluation,
    run,
)

__all__ = ["c", "h"]


def _position(**over: Any) -> push_state.EnginePosition:
    base = push_state.EnginePosition(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=1,
        shares=30.0,
        avg_cost=100.0,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date="2026-11-30",
        source=push_state.SOURCE_ENGINE_P1,
        entry_card_id=7,
        position_tier="TIER1_ATTACK",
    )
    return replace(base, **over)


def _first_card(**over: Any) -> push_state.EntryCard:
    base = push_state.EntryCard(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=1,
        sent_trade_date="2026-11-27",
        entry_price=100.0,
        stop_price=96.0,
        target_shares=30,
        call_wall_at_entry=103.0,
        id=7,
        consumed_at="2026-11-30 15:00:00",
    )
    return replace(base, **over)


def _add_card(**over: Any) -> push_state.EntryCard:
    base = push_state.EntryCard(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=2,
        sent_trade_date="2026-11-30",
        entry_price=104.0,
        target_shares=35,
        id=8,
        consumed_at="2026-12-01 15:00:00",
    )
    return replace(base, **over)


def _stop_order(price: float, quantity: float) -> dict[str, Any]:
    return {
        "symbol": "NVDA",
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "created_at": "2026-12-01 15:00:00",
        "stop_price": price,
        "quantity": quantity,
    }


@dataclass
class AddOnEnv:
    """可在單一測試內改寫的加碼情境（預設為第 2 段端到端案例）。"""

    held: float = 30.0
    position: Optional[push_state.EnginePosition] = field(default_factory=_position)
    first_card: Optional[push_state.EntryCard] = field(default_factory=_first_card)
    add_cards: list[push_state.EntryCard] = field(default_factory=list)
    orders: Any = field(default_factory=lambda: [_stop_order(100.20, 30.0)])
    mdd: Any = "NORMAL"
    # 回撤讀值：預設為前一交易日（12/01）的有效收盤讀值
    mdd_dd: Optional[float] = -0.01
    mdd_eval_day: Optional[date] = date(2026, 12, 1)
    eod_ok: bool = True
    breakout_day: Optional[date] = date(2026, 12, 1)
    m65: Any = field(default_factory=lambda: M65Hold(close=104.0, ema8=103.0))
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE
    hy_tier: Any = TIER_NORMAL
    snapshot: dict[str, Any] = field(
        default_factory=lambda: {
            "spot": 104.0,
            "session_vwap": 103.0,
            "atr_15m": 0.5,
            "structure_invalidation": 101.90,
            "retest_old_wall": 103.0,
            "call_wall": 110.0,
            "gex_profile": {103.0: 9.0, 110.0: 5.0},
            "max_pain": 104.0,
            "momentum": MomentumSnapshot(d=1.0, d3=1.0, d_color="LightBlue"),
        }
    )


def stage3_env() -> AddOnEnv:
    env = AddOnEnv(
        held=65.0,
        position=_position(stage=2, shares=65.0, avg_cost=102.15),
        add_cards=[_add_card()],
        orders=[_stop_order(102.36, 65.0)],
        m65=M65Hold(close=109.0, ema8=108.0),
        profile=REGIME_PROFILE_AGGRESSIVE,
    )
    env.snapshot.update(spot=109.0, session_vwap=108.0, call_wall=115.0, max_pain=109.0)
    return env


@contextmanager
def add_on(c: Ch1Harness, env: AddOnEnv) -> Iterator[AddOnEnv]:
    """掛上真實評估器與加碼資料來源。"""

    def _cards_by_id(user_id: int, mode: str, ids: Any) -> dict[int, Any]:
        card = env.first_card
        if card is None or card.id is None or card.id not in list(ids):
            return {}
        return {card.id: card}

    def _add_cards(*args: Any) -> list[push_state.EntryCard]:
        return list(env.add_cards)

    def _orders(user_id: int) -> list[dict[str, Any]]:
        if isinstance(env.orders, Exception):
            raise env.orders
        return list(env.orders)

    async def _mdd(*args: Any) -> Any:
        if isinstance(env.mdd, Exception):
            raise env.mdd
        return MddView(
            state=env.mdd,
            stored_state=env.mdd,
            red_armed=True,
            red_lockout_until=None,
            remaining_trading_days=0,
            last_dd=env.mdd_dd,
            last_eval_trade_date=env.mdd_eval_day,
        )

    async def _eod(user_id: int, day: date) -> bool:
        return env.eod_ok

    def _event(symbol: str, day: str, *args: Any) -> Optional[dict[str, Any]]:
        if env.breakout_day is None or day != env.breakout_day.isoformat():
            return None
        return {
            "verdict": "CANDIDATE",
            "t1_verdict": None,
            "old_wall": env.snapshot["retest_old_wall"],
        }

    async def _m65(symbol: str, now_et: Any) -> Any:
        assert now_et.tzinfo is None
        if isinstance(env.m65, Exception):
            raise env.m65
        return env.m65

    c.held = env.held
    c.positions = [] if env.position is None else [env.position]
    c.snapshot_fields = env.snapshot
    hy = replace(INITIAL_HY_OAS_STATE, effective_tier=env.hy_tier)
    patches = [
        patch(f"{N}.evaluate_channel1", new=evaluate_channel1),
        patch(f"{N}.get_user_active_orders", side_effect=_orders),
        patch.object(push_state, "get_entry_cards_by_id", side_effect=_cards_by_id),
        patch.object(push_state, "get_ch1_add_on_cards", side_effect=_add_cards),
        patch("services.mdd_guard_service.get_effective_mdd_view", new=_mdd),
        patch(f"{N}.load_m65_hold", new=_m65),
        patch("services.mdd_guard_service.has_eod_reading", new=_eod),
        patch(f"{N}.get_wall_break_event", side_effect=_event),
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch.object(
            PushEngineDryRunCog, "_entry_profile", AsyncMock(return_value=env.profile)
        ),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


async def _drive(c: Ch1Harness, env: AddOnEnv) -> dict[str, Any]:
    with add_on(c, env):
        await run(c, WED, 11, 45)
    rows = c.ch1_rows()
    assert len(rows) == 1
    return rows[0]


def _sent(c: Ch1Harness, row: dict[str, Any]) -> push_state.EntryCard:
    assert row["verdict"] == "WOULD_PUSH", row["reasons"]
    c.record_entry_card.assert_awaited_once()
    call = c.record_entry_card.await_args
    assert call is not None
    card: push_state.EntryCard = call.args[2]
    return card


def _no_card(c: Ch1Harness, row: dict[str, Any], expected: str = "") -> None:
    assert row["verdict"] == "INFO", row
    assert any(expected in r for r in row["reasons"]), row["reasons"]
    assert "card" not in row["payload"]
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    assert c.base.log_entries(ch1.EVENT_CH4) == []
    c.base.mocks["notify"].assert_not_awaited()


def _assert_merged_loss(env: AddOnEnv, card: push_state.EntryCard) -> None:
    """停損不低於已登記停損，且合併虧損不大於單看本批的虧損。"""
    assert env.position is not None and env.position.avg_cost is not None
    stop, entry, shares = card.stop_price, card.entry_price, card.target_shares
    assert stop is not None and entry is not None and shares is not None
    assert stop >= env.orders[0]["stop_price"]
    new_loss = shares * (entry - stop)
    merged = env.held * (env.position.avg_cost - stop) + new_loss
    assert merged <= new_loss


async def test_stage2_end_to_end(c: Ch1Harness) -> None:
    env = AddOnEnv()
    row = await _drive(c, env)
    card = _sent(c, row)
    assert (card.stage, card.target_shares, card.stop_price) == (2, 38, 101.90)
    assert c.record_funding.await_args is not None
    assert row["payload"]["diagnostics"]["sizing_candidates"] == {
        "legacy": 40,
        "risk": 238,
        "batch": 38,
        "single_name": 114,
    }
    assert row["payload"]["diagnostics"]["rr"] == pytest.approx(6.0 / 2.1)
    items = row["payload"]["card"]["items"]
    assert "單批上限 4.0% NAV" in items[3]
    assert "首批上限" not in str(items)
    assert "加碼後共 68 股，合併停損 $101.90" in items[3]
    assert "成交後請於次一交易日前登記持股與均價，否則可能重複收到加碼卡" in items[3]
    assert "已登記停損" not in items[2]
    _assert_merged_loss(env, card)


@pytest.fixture
async def prior_close_a(db_conn: Any) -> AsyncIterator[None]:
    """前一交易日收盤為體制 A：緩衝 +0.2% 的盤中狀態維持 A（不比照體制 B）。"""

    def _clean() -> None:
        db_conn.execute("DELETE FROM regime_close_daily")
        db_conn.commit()
        clear_regime_state_cache()

    _clean()
    await save_regime_close(RegimeClose(date(2026, 12, 1), "A", 2.0, 18.0, 0.9))
    yield
    _clean()


@pytest.mark.parametrize(
    ("hy_tier", "aggressive", "buffer_inputs", "shares"),
    [
        (TIER_CAUTION, False, INPUTS_A, 27),
        (TIER_NORMAL, False, regime_inputs(501.0, 500.0), 24),
        (TIER_NORMAL, True, INPUTS_A_WIDE, 35),
    ],
)
async def test_stage2_sizing_variants(
    c: Ch1Harness,
    prior_close_a: None,
    hy_tier: Any,
    aggressive: bool,
    buffer_inputs: Any,
    shares: int,
) -> None:
    c.base.inputs = buffer_inputs
    profile = REGIME_PROFILE_AGGRESSIVE if aggressive else REGIME_PROFILE_CONSERVATIVE
    env = AddOnEnv(hy_tier=hy_tier, profile=profile)
    card = _sent(c, await _drive(c, env))
    assert (card.stage, card.target_shares) == (2, shares)


async def test_stage3_end_to_end(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_A_WIDE
    env = stage3_env()
    row = await _drive(c, env)
    card = _sent(c, row)
    assert (card.stage, card.target_shares, card.stop_price) == (3, 25, 102.36)
    items = row["payload"]["card"]["items"]
    assert "沿用已登記停損 $102.36" in items[2]
    assert "加碼後共 90 股，合併停損 $102.36" in items[3]
    _assert_merged_loss(env, card)


async def test_stage3_needs_aggressive_unlock(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_A  # 緩衝僅 +1.0%，未解鎖積極額度
    _no_card(c, await _drive(c, stage3_env()), "unlock_aggressive_equity")


async def test_higher_registered_stop_wins(c: Ch1Harness) -> None:
    env = AddOnEnv(orders=[_stop_order(102.505, 30.0)])
    row = await _drive(c, env)
    card = _sent(c, row)
    assert card.stop_price == 102.51
    assert "沿用已登記停損 $102.51" in row["payload"]["card"]["items"][2]
    assert row["payload"]["diagnostics"]["rr"] == pytest.approx(6.0 / 1.49)
    _assert_merged_loss(env, card)


@pytest.mark.parametrize("stop", [103.90, 103.05])
async def test_stop_within_one_percent_refused(c: Ch1Harness, stop: float) -> None:
    env = AddOnEnv(orders=[_stop_order(stop, 30.0)])
    _no_card(c, await _drive(c, env), "停損距現價不足 1%")


async def test_retest_cannot_add_below_broken_wall(c: Ch1Harness) -> None:
    # 首批停損 98：現價略低於原牆時保本條件仍成立，只剩牆位條件擋下
    env = AddOnEnv(first_card=_first_card(stop_price=98.0))
    env.snapshot.update(spot=102.9, max_pain=102.9, session_vwap=102.0)
    env.m65 = M65Hold(close=102.9, ema8=102.0)
    _no_card(c, await _drive(c, env), "原牆尚未翻為最大正 GEX 支撐")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"position": None}, "無引擎進場卡"),
        ({"position": _position(entry_card_id=None)}, "無引擎進場卡"),
        ({"first_card": _first_card(stop_price=None)}, "首批停損缺失"),
        ({"first_card": None}, "缺少首批（第 1 段）進場卡"),
        (
            {"orders": [], "position": _position(breakeven_notified_date="2026-12-01")},
            "未登記保護停損",
        ),
        (
            {
                "orders": [_stop_order(100.20, 29.0)],
                "position": _position(breakeven_notified_date="2026-12-01"),
            },
            "未登記保護停損",
        ),
        ({"mdd": STATE_YELLOW}, "帳戶回撤非正常狀態"),
        ({"mdd": None}, "帳戶回撤非正常狀態"),
        ({"mdd": RuntimeError("x")}, "加碼資料讀取失敗"),
        ({"orders": RuntimeError("x")}, "加碼資料讀取失敗"),
        ({"m65": RuntimeError("x")}, "加碼資料讀取失敗"),
        ({"m65": None}, "65m 收盤價缺失"),
        ({"held": 31.0, "orders": [_stop_order(100.20, 31.0)]}, "持股數與追蹤股數不符"),
        (
            {
                "held": 31.0,
                "position": _position(shares=31.0),
                "orders": [_stop_order(100.20, 31.0)],
            },
            "持股數超過引擎出卡總股數",
        ),
        (
            {"add_cards": [_add_card(sent_trade_date="2026-12-02", consumed_at=None)]},
            "有待消化的加碼卡",
        ),
        (
            {"add_cards": [_add_card(sent_trade_date="2026-12-01", consumed_at=None)]},
            "有待消化的加碼卡",
        ),
        (
            {"add_cards": [_add_card(sent_trade_date="x", consumed_at=None)]},
            "加碼資料讀取失敗",
        ),
    ],
)
async def test_no_card(c: Ch1Harness, change: dict[str, Any], reason: str) -> None:
    _no_card(c, await _drive(c, replace(AddOnEnv(), **change)), reason)


async def test_expired_pending_card_allows_new_one(c: Ch1Harness) -> None:
    env = AddOnEnv(
        add_cards=[_add_card(sent_trade_date="2026-11-30", consumed_at=None)]
    )
    assert _sent(c, await _drive(c, env)).stage == 2


@pytest.mark.parametrize(
    "target",
    [
        "database.push_engine_state.get_entry_cards_by_id",
        "database.push_engine_state.get_ch1_add_on_cards",
        f"{N}.load_entry_sizing_inputs",
    ],
)
async def test_loader_failure_refuses(c: Ch1Harness, target: str) -> None:
    with add_on(c, AddOnEnv()), patch(target, side_effect=RuntimeError("db")):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "加碼資料讀取失敗")


async def test_loader_timeout_refuses(c: Ch1Harness) -> None:
    async def _slow(*args: Any) -> None:
        await asyncio.sleep(5)

    with (
        add_on(c, AddOnEnv()),
        patch(f"{N}.load_m65_hold", new=_slow),
        patch(f"{N}.CH1_SNAPSHOT_TIMEOUT_SECONDS", 0.2),
    ):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "加碼資料讀取逾時")


@pytest.mark.parametrize("second", [31.0, None])
async def test_holdings_changed_between_reads(
    c: Ch1Harness, second: Optional[float]
) -> None:
    original = c._account

    async def _load(*args: Any, **kwargs: Any) -> Any:
        snap = await original(*args, **kwargs)
        if not kwargs.get("need_nav", True):
            return snap
        return replace(snap, held_qty={s: second for s in kwargs["symbols"]})

    with add_on(c, AddOnEnv()), patch(f"{N}.load_account_snapshot", side_effect=_load):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "持股數在加碼判定期間改變")


@pytest.mark.parametrize("second", [STATE_YELLOW, STATE_RED])
async def test_mdd_changed_between_reads(c: Ch1Harness, second: str) -> None:
    env = AddOnEnv()

    async def _m65(*args: Any) -> M65Hold:
        env.mdd = second  # 閘門讀過 MDD 之後才轉燈
        return M65Hold(close=104.0, ema8=103.0)

    with add_on(c, env), patch(f"{N}.load_m65_hold", new=_m65):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "MDD 紅燈鎖定" if second == STATE_RED else "帳戶回撤非正常狀態")


def _force_entry(stage: int) -> Any:
    """讓評估器直接回傳指定段位的 ENTRY。"""
    result = evaluation("ENTRY", stage=stage, entry_kind="STANDARD")
    return patch(f"{N}.evaluate_channel1", side_effect=lambda *a, **k: result)


async def test_stage2_entry_without_gate_is_refused(c: Ch1Harness) -> None:
    """持股為 0 但殘留段位的引擎部位，不得出加碼卡。"""
    with add_on(c, AddOnEnv(held=0.0)), _force_entry(2):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    assert row["reasons"] == ["加碼段未經加碼閘門放行（fail-closed）"]
    c.record_funding.assert_not_awaited()


async def test_stage1_entry_for_held_symbol_is_refused(c: Ch1Harness) -> None:
    with add_on(c, AddOnEnv()), _force_entry(1):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "持股標的不得出首批卡（fail-closed）")


@pytest.mark.parametrize("stage_entry", [None, "RETEST"])
async def test_stage2_at_wall_is_refused(
    c: Ch1Harness, stage_entry: Optional[str]
) -> None:
    env = AddOnEnv(first_card=_first_card(stop_price=98.0))
    env.snapshot.update(
        spot=103.0, max_pain=103.0, session_vwap=102.0, skew_percentile=50.0
    )
    env.m65 = M65Hold(close=103.0, ema8=102.0)
    with add_on(c, env):
        if stage_entry is None:
            # 真實評估器的回踩路徑
            await run(c, WED, 11, 45)
        else:
            result = evaluation("ENTRY", stage=2, entry_kind=stage_entry)
            # 現價高於原牆：只剩回踩進場這個拒絕條件
            env.snapshot.update(spot=104.0, max_pain=104.0)
            env.m65 = M65Hold(close=104.0, ema8=102.0)
            with patch(f"{N}.evaluate_channel1", return_value=result):
                await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    assert row["payload"]["diagnostics"]["status"] == "ENTRY"
    _no_card(c, row, "第二段僅限現價高於原突破牆")


@pytest.mark.parametrize("breakout_day", [date(2026, 11, 30), None])
async def test_stage2_needs_breakout_after_first_card(
    c: Ch1Harness, breakout_day: Optional[date]
) -> None:
    env = AddOnEnv(
        first_card=_first_card(sent_trade_date="2026-12-01"),
        breakout_day=breakout_day,
    )
    _no_card(c, await _drive(c, env), "未出現帶量突破原 CallWall")


async def test_breakout_on_first_card_day_counts(c: Ch1Harness) -> None:
    env = AddOnEnv(first_card=_first_card(sent_trade_date="2026-12-01"))
    assert _sent(c, await _drive(c, env)).stage == 2


@pytest.mark.parametrize(
    "change",
    [
        {"mdd_dd": None, "mdd_eval_day": None},  # 從未評估
        {"mdd_dd": float("nan")},
        {"mdd_eval_day": date(2026, 11, 27)},  # 落後 2 個交易日
        {"mdd_eval_day": date(2026, 12, 3)},
        {"eod_ok": False},
    ],
)
async def test_unconfirmed_mdd_refuses(c: Ch1Harness, change: dict[str, Any]) -> None:
    env = replace(AddOnEnv(), **change)
    _no_card(c, await _drive(c, env), "帳戶回撤非正常狀態")


async def test_one_day_lagged_mdd_is_accepted(c: Ch1Harness) -> None:
    env = AddOnEnv(mdd_eval_day=date(2026, 11, 30))
    assert _sent(c, await _drive(c, env)).stage == 2


async def test_mdd_unconfirmed_at_second_read(c: Ch1Harness) -> None:
    env = AddOnEnv()

    async def _m65(*args: Any) -> M65Hold:
        env.eod_ok = False  # 閘門讀過 MDD 之後讀值才失效
        return M65Hold(close=104.0, ema8=103.0)

    with add_on(c, env), patch(f"{N}.load_m65_hold", new=_m65):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    _no_card(c, row, "帳戶回撤非正常狀態，不加碼")


@pytest.mark.parametrize(
    "change",
    [
        {"first_card": None},
        {"orders": [], "position": _position(breakeven_notified_date="2026-12-01")},
        {"add_cards": [_add_card(sent_trade_date="2026-12-02", consumed_at=None)]},
    ],
)
async def test_early_refusal_skips_market_data(
    c: Ch1Harness, change: dict[str, Any]
) -> None:
    loader = AsyncMock()
    with (
        add_on(c, replace(AddOnEnv(), **change)),
        patch(f"{N}.load_m65_hold", new=loader),
    ):
        await run(c, WED, 11, 45)
    loader.assert_not_awaited()
    (row,) = c.ch1_rows()
    _no_card(c, row)


@pytest.mark.parametrize("failures", [1, 2])
async def test_add_on_ledger_write_retried_once(
    c: Ch1Harness, failures: int, caplog: pytest.LogCaptureFixture
) -> None:
    c.record_entry_card.side_effect = [RuntimeError("db")] * failures + [1]
    await _drive(c, AddOnEnv())
    assert c.record_entry_card.await_count == 2
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert bool(errors) is (failures == 2)


@pytest.mark.parametrize(("spot", "wall"), [(106.2, 107.7), (105.0, 109.0)])
async def test_held_watch_result_writes_info_only(
    c: Ch1Harness, spot: float, wall: float
) -> None:
    env = AddOnEnv()
    env.snapshot.update(
        spot=spot,
        max_pain=spot,
        call_wall=wall,
        gex_profile={103.0: 9.0, wall: 5.0},
    )
    env.m65 = M65Hold(close=spot, ema8=103.0)
    ch4 = AsyncMock()
    with add_on(c, env), patch.object(ch1.Ch1DryRunPhases, "_ch4_entry_eval", new=ch4):
        await run(c, WED, 11, 45)
    (row,) = c.ch1_rows()
    assert row["payload"]["diagnostics"]["status"] == "WATCH", row["reasons"]
    assert row["verdict"] == "INFO"
    assert row["priority"] is None
    assert "shadow" not in row["payload"]["diagnostics"]
    assert c.added == []
    c.base.mocks["notify"].assert_not_awaited()
    ch4.assert_not_awaited()


@pytest.mark.parametrize(
    ("hy_tier", "aggressive", "result", "expected"),
    [
        (TIER_NORMAL, True, True, 33.0),
        (TIER_NORMAL, True, False, 25.0),
        (TIER_NORMAL, True, RuntimeError("db"), 25.0),
        (TIER_CAUTION, True, True, 6.0),
        (TIER_NORMAL, False, True, 15.0),
    ],
)
async def test_formal_single_name_cap_switch(
    c: Ch1Harness, hy_tier: Any, aggressive: bool, result: Any, expected: float
) -> None:
    c.base.inputs = INPUTS_A_WIDE
    profile = REGIME_PROFILE_AGGRESSIVE if aggressive else REGIME_PROFILE_CONSERVATIVE
    env = AddOnEnv(hy_tier=hy_tier, profile=profile)
    seen: list[float] = []
    original = ch1.evaluate_regime_a_capital

    def _capital(**kwargs: Any) -> Any:
        seen.append(kwargs["single_name_cap_pct"])
        return original(**kwargs)

    switch: dict[str, Any] = (
        {"side_effect": result}
        if isinstance(result, Exception)
        else {"return_value": result}
    )
    with (
        add_on(c, env),
        patch(f"{N}.get_formal_single_name_cap_strict", **switch) as read,
        patch(f"{N}.evaluate_regime_a_capital", side_effect=_capital),
    ):
        await run(c, WED, 11, 45)
    assert seen == [expected]
    assert read.called is aggressive


async def test_completed_stage3_position_is_covered_call_eligible(
    c: Ch1Harness,
) -> None:
    """加滿三段（≥ 100 股）的部位會進入既有的 CC 賣出評估。"""
    c.positions = [_position(stage=3, shares=100.0)]
    cog = c.base.new_cog()
    phase = cc_sell.CcSellPhase(cog)
    tick: Any = type("T", (), {"trade_date": WED, "date_text": WED.isoformat()})()
    tick.now_et = at(WED, 11, 45)
    with (
        patch.object(
            mod,
            "_read_holdings_strict",
            return_value=[{"symbol": "NVDA", "quantity": 100.0}],
        ),
        patch.object(mod, "get_user_portfolio", return_value=[]),
        patch.object(cc_sell.CcSellPhase, "_run_symbol", new=AsyncMock()) as run_symbol,
    ):
        await phase._run_user(tick, 1, 18.0)
    run_symbol.assert_awaited_once()


# ── 待執行清倉排程 ───────────────────────────────────────────────────
def _exit_action(execute: date, status: str) -> push_state.ScheduledAction:
    return push_state.ScheduledAction(
        id=1,
        user_id=1,
        symbol="NVDA",
        action_kind=push_state.ACTION_BREAKDOWN_EXECUTE,
        reason="21 EMA 出場",
        created_trade_date="2026-12-01",
        execute_trade_date=execute.isoformat(),
        status=status,
    )


@pytest.mark.parametrize(
    ("execute", "status", "reason"),
    [
        (date(2026, 12, 3), push_state.ACTION_STATUS_PENDING, "清倉出場，不加碼"),
        (WED, push_state.ACTION_STATUS_EXECUTED, "清倉出場，不加碼"),
        (date(2026, 12, 1), push_state.ACTION_STATUS_REMINDED, "尚未執行，不加碼"),
    ],
)
async def test_pending_exit_blocks_tier1_add_on(
    c: Ch1Harness, execute: date, status: str, reason: str
) -> None:
    with patch.object(
        push_state, "get_latest_action", return_value=_exit_action(execute, status)
    ):
        _no_card(c, await _drive(c, AddOnEnv()), reason)


@pytest.mark.parametrize(
    ("execute", "status"),
    [
        (date(2026, 12, 3), push_state.ACTION_STATUS_CANCELLED),
        (date(2026, 12, 1), push_state.ACTION_STATUS_EXECUTED),
    ],
)
async def test_finished_exit_does_not_block_tier1_add_on(
    c: Ch1Harness, execute: date, status: str
) -> None:
    with patch.object(
        push_state, "get_latest_action", return_value=_exit_action(execute, status)
    ):
        _sent(c, await _drive(c, AddOnEnv()))


async def test_exit_schedule_read_failure_blocks_tier1_add_on(c: Ch1Harness) -> None:
    with patch.object(push_state, "get_latest_action", side_effect=RuntimeError("db")):
        _no_card(c, await _drive(c, AddOnEnv()), "出場排程讀取失敗，不加碼")


async def test_exit_scheduled_before_send_blocks_tier1_add_on(c: Ch1Harness) -> None:
    calls: list[int] = []

    def _latest(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            return None
        return _exit_action(date(2026, 12, 3), push_state.ACTION_STATUS_PENDING)

    with patch.object(push_state, "get_latest_action", side_effect=_latest):
        _no_card(c, await _drive(c, AddOnEnv()), "清倉出場，不加碼")
    assert len(calls) == 2
