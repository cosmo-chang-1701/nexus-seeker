"""單元測試：T+1 准入卡、乾跑通道 1 與乾跑通道 4 守護使用目前生效的體制參數組。"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, time
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cogs.trading.push_engine_dry_run import _Tick
from market_analysis.push_engine.channel1_right_side import Ch1Inputs
from market_analysis.push_engine.common import EntryEvaluation
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_profile import (
    INITIAL_SELECTOR_STATE,
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
    RegimeRiskProfile,
)
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import T1Card
from services.account_snapshot import AccountSnapshot
from services.wall_break_entry_service import build_t1_user_card
from tests.unit.test_push_engine_dry_run import (
    _KEEP_CPI,
    FRI,
    INPUTS_A_WIDE,
    INPUTS_B,
    Harness,
    M,
    _macro_flatten_rows,
    _seed_keep_position,
    at,
    h,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    WED,
    Ch1Harness,
    c,
    evaluation,
    run,
)
from tests.unit.test_wall_break_entry_service import NOW, _decide, sources

__all__ = ["c", "h"]

_S = "services.wall_break_entry_service"
_PS = "services.regime_profile_service"
_MDD = "services.mdd_guard_service.get_effective_mdd_view"
_ORDERS = f"{M}.get_user_active_orders"
_AGGRESSIVE = ProfileSelectorState(
    entry_profile="AGGRESSIVE",
    guard_profile="AGGRESSIVE",
    upgrade_streak=3,
    last_observed_trade_date=date(2026, 11, 30),
    reason_code="ACTIVE",
    last_regime="A",
)


@dataclass
class Selector:
    load_state: MagicMock
    load_mode: MagicMock


@contextmanager
def selector(
    state: ProfileSelectorState = _AGGRESSIVE, *, mode: str = PROFILE_MODE_AUTO
) -> Iterator[Selector]:
    load_state = MagicMock(return_value=state)
    load_mode = MagicMock(return_value=mode)
    with (
        patch(f"{_PS}.load_profile_state", new=load_state),
        patch(f"{_PS}.get_regime_profile_mode_strict", new=load_mode),
    ):
        yield Selector(load_state, load_mode)


# ════════════════════════════════════════════════════════════════════
# T+1 准入卡
# ════════════════════════════════════════════════════════════════════
async def _t1_card(
    unlock: AsyncMock,
    *,
    spot: float = 600.0,
    mdd_state: str = "NORMAL",
    nav: float = 150000.0,
    boxx_shares: float = 1000.0,
) -> T1Card:
    """flip 590：spot 600 為體制 A（緩衝 +1.69%），585 為體制 B。"""
    regime_inputs = AsyncMock(
        return_value=SimpleNamespace(
            spy_spot=spot, gamma_flip=590.0, vix=15.0, vts_ratio=0.9
        )
    )
    snap = AccountSnapshot(nav, boxx_shares, 115.0, {"ABC": 0.0}, 13000.0, ())
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    row = {"trade_date": "2026-11-30", "old_wall": 99.0}
    overrides: dict[str, Any] = {
        f"{_S}.index_microstructure.get_market_regime_inputs": regime_inputs,
        _MDD: AsyncMock(return_value=SimpleNamespace(state=mdd_state)),
        f"{_S}.is_covered_call_unlock_allowed": unlock,
        f"{_S}.load_account_snapshot": AsyncMock(return_value=snap),
    }
    with sources(**overrides):
        decision = await _decide(now=NOW)
        return await build_t1_user_card(
            None,
            7,
            "ABC",
            row,
            metrics,
            decision,
            NOW,
            0,
            has_long_stopout_today=False,
            shared_trades_today=0,
        )


def _compliance(card: T1Card) -> str:
    return next(line for line in card.body_lines if line.startswith("5. "))


_BASELINE_LINE = (
    "5. 合規確認標籤：零股禁開 CC 與 -3x 對沖"
    "｜當日准入推送 0/3（實際成交筆數請自行確認）"
    "｜熔斷 0/3｜情境 A｜通道 4 保留額度：可用"
    "｜同日停損鎖：無｜非總經淨空窗"
    "｜MDD 等級：正常"
    "｜通道 1 槽位 1/2"
    "｜BOXX 佔比 74.6%（下限 ≥ 40%）"
)


async def test_t1_locked_mode_does_not_query_unlock_and_baseline_card() -> None:
    unlock = AsyncMock(return_value=True)
    with selector(mode=PROFILE_MODE_LOCKED):
        card = await _t1_card(unlock)
    unlock.assert_not_awaited()
    assert card.tier == "P1"
    assert "30 股" in card.body_lines[0]
    assert _compliance(card) == _BASELINE_LINE


async def test_t1_baseline_state_does_not_query_unlock() -> None:
    unlock = AsyncMock(return_value=True)
    with selector(INITIAL_SELECTOR_STATE):
        card = await _t1_card(unlock)
    unlock.assert_not_awaited()
    assert _compliance(card) == _BASELINE_LINE


async def test_t1_aggressive_state_regime_a_unlocked() -> None:
    unlock = AsyncMock(return_value=True)
    with selector():
        card = await _t1_card(unlock)
    unlock.assert_awaited_once()
    assert card.tier == "P1"
    assert "目標百股 40% = 40 股" in card.body_lines[0]
    line = _compliance(card)
    assert "通道 1 槽位 1/3" in line
    assert "下限 ≥ 20%" in line


async def test_t1_aggressive_boxx_floor_and_yellow_label() -> None:
    unlock = AsyncMock(return_value=True)
    # 買後 BOXX 約 30%：低於基準 40%、高於擴張 20%
    with selector():
        card = await _t1_card(
            unlock, nav=100000.0, boxx_shares=300.0, mdd_state="YELLOW_COOLDOWN"
        )
    assert card.tier == "P1"
    assert "20 股" in card.body_lines[0]
    assert "MDD 等級：黃燈降檔 首段 20 股・單槽" in _compliance(card)


@pytest.mark.parametrize("answer", [False, RuntimeError("boom")])
async def test_t1_unlock_blocked_or_error_stays_baseline(answer: object) -> None:
    unlock = (
        AsyncMock(side_effect=answer)
        if isinstance(answer, Exception)
        else AsyncMock(return_value=answer)
    )
    with selector():
        card = await _t1_card(unlock)
    assert _compliance(card) == _BASELINE_LINE


async def test_t1_aggressive_state_regime_b_is_baseline() -> None:
    with selector():
        card = await _t1_card(AsyncMock(return_value=True), spot=585.0)
    assert card.tier == "P2"
    assert "30% 第一段（30 股）" in card.unlock_lines[0]


# ════════════════════════════════════════════════════════════════════
# 乾跑通道 1
# ════════════════════════════════════════════════════════════════════
@contextmanager
def _ch1_env(c: Ch1Harness, profiles: list[RegimeRiskProfile]) -> Iterator[None]:
    c.base.inputs = INPUTS_A_WIDE
    c.result = evaluation("ENTRY", target_shares=40)

    def spy(
        inputs: Ch1Inputs,
        regime: Any,
        now: Any,
        *,
        profile: RegimeRiskProfile = REGIME_PROFILE_AGGRESSIVE,
    ) -> EntryEvaluation:
        profiles.append(profile)
        return c._evaluate(inputs, regime, now)

    with (
        patch(f"{N}.evaluate_channel1", side_effect=spy),
        patch(_MDD, new=AsyncMock(return_value=SimpleNamespace(state="NORMAL"))),
        patch(f"{N}._t1_p1_symbols", return_value=set()),
        patch(f"{N}.get_holding_quantities_strict", return_value={}),
    ):
        yield


async def test_ch1_aggressive_profile_reaches_evaluator_and_card(
    c: Ch1Harness,
) -> None:
    c.watchlist = [(1, "AAA", True), (1, "NVDA", True)]
    profiles: list[RegimeRiskProfile] = []
    with _ch1_env(c, profiles), selector() as sel:
        await run(c, WED, 11, 45)
    assert profiles == [REGIME_PROFILE_AGGRESSIVE, REGIME_PROFILE_AGGRESSIVE]
    # 同一輪兩檔標的，同一使用者只讀一次
    sel.load_state.assert_called_once_with(1)
    card = c.ch1_rows()[0]["payload"]["card"]
    assert "買入 40 股" in card["items"][0]
    assert "通道 1 槽位 1/3" in card["items"][4]
    assert "下限 ≥ 20%" in card["items"][4]


# ════════════════════════════════════════════════════════════════════
# 乾跑通道 4
# ════════════════════════════════════════════════════════════════════
def _view(dd: float) -> Any:
    return patch(
        _MDD, new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=dd))
    )


def _ch4_actions(h: Harness) -> list[str]:
    return [
        r["payload"]["action"]
        for r in h.log_entries("EXIT")
        if r.get("channel") == "CH4"
    ]


@pytest.fixture
def no_wall() -> Generator[None, None, None]:
    with patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value={})):
        yield


@pytest.mark.parametrize(
    ("state", "dd", "expected"),
    [
        (_AGGRESSIVE, -0.06, []),
        (_AGGRESSIVE, -0.09, ["LIQUIDATE_CH4"]),
        (INITIAL_SELECTOR_STATE, -0.06, ["LIQUIDATE_CH4"]),
    ],
)
async def test_ch4_force_liquidate_uses_guard_profile(
    h: Harness,
    no_wall: None,
    state: ProfileSelectorState,
    dd: float,
    expected: list[str],
) -> None:
    await _seed_keep_position(h)
    # 已改回固定基準：守門仍依持久化狀態（降檔遲滯）
    with selector(state, mode=PROFILE_MODE_LOCKED), _view(dd):
        await h.new_cog().run_tick(at(WED, 11, 0))
    assert _ch4_actions(h) == expected


@pytest.mark.parametrize("mode", [PROFILE_MODE_LOCKED, PROFILE_MODE_AUTO])
async def test_ch4_guard_read_failure_uses_baseline_threshold(
    h: Harness, no_wall: None, mode: str
) -> None:
    await _seed_keep_position(h)
    with selector(mode=mode) as sel, _view(-0.06):
        sel.load_state.side_effect = RuntimeError("boom")
        await h.new_cog().run_tick(at(WED, 11, 0))
    assert _ch4_actions(h) == ["LIQUIDATE_CH4"]


async def test_ch4_healthy_drawdown_locked_mode_skips_guard_and_orders(
    h: Harness, no_wall: None
) -> None:
    await _seed_keep_position(h)
    orders = MagicMock(return_value=[])
    with selector(mode=PROFILE_MODE_LOCKED) as sel, _view(-0.01):
        with patch(_ORDERS, new=orders):
            await h.new_cog().run_tick(at(WED, 11, 0))
    # 只有進場參數組那一次讀取；健康回撤不讀守門狀態
    sel.load_state.assert_called_once()
    orders.assert_not_called()


@pytest.mark.parametrize(
    ("price", "expected"),
    [(102.5, ["CH4_BREAKEVEN_LOCK"]), (102.49, [])],
)
async def test_ch4_breakeven_trigger_follows_effective_profile(
    h: Harness, no_wall: None, price: float, expected: list[str]
) -> None:
    await _seed_keep_position(h)
    h.inputs = INPUTS_A_WIDE
    # 基準版與擴張版皆於 +2.5% 觸發、+2.49% 不觸發
    h.prices["NVDA"] = price
    with selector(mode=PROFILE_MODE_LOCKED), _view(-0.01):
        await h.new_cog().run_tick(at(WED, 11, 0))
    assert _ch4_actions(h) == expected


def _order(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": "NVDA",
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "stop_price": 96.0,
        "quantity": 20.0,
        "created_at": "2026-12-01 15:00:00",
    }
    row.update(over)
    return row


async def _tail_tick(
    h: Harness, orders: MagicMock, *, state: Optional[ProfileSelectorState] = None
) -> None:
    await _seed_keep_position(h)
    h.inputs = INPUTS_A_WIDE
    h.prices["NVDA"] = 101.6  # 浮盈 +1.6%
    with (
        selector(state or _AGGRESSIVE),
        _view(-0.04),  # 低風險例外不成立，只剩浮盈例外
        patch(f"{M}.read_macro_events_between", return_value=_KEEP_CPI),
        patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value={})),
        patch(
            f"{M}.load_account_snapshot",
            new=AsyncMock(return_value=SimpleNamespace(nav=100_000.0)),
        ),
        patch(_ORDERS, new=orders),
    ):
        await h.new_cog().run_tick(at(FRI, 15, 25))


async def test_ch4_macro_gain_exception_with_stop_order(h: Harness) -> None:
    orders = MagicMock(return_value=[_order()])
    await _tail_tick(h, orders)
    orders.assert_called_once_with(1)
    assert len(h.log_entries("CH4_MACRO_KEEP")) == 1
    assert _macro_flatten_rows(h) == []


@pytest.mark.parametrize(
    "over",
    [
        {"order_type": "STOP_LIMIT"},
        {"quantity": 19.0},
        {"validity": "DAY"},
        {"validity": "EXT_DAY"},
        {"validity": "NIGHT"},
        {"side": "BUY"},
        {"stop_price": 0.0},
        {"stop_price": None},
        {"quantity": None},
        {"symbol": "AMD"},
        {"created_at": None},
        {"created_at": "2026-09-04 15:00:00"},  # 距判定時刻逾 90 天
    ],
)
async def test_ch4_macro_gain_exception_rejects_unprotective_order(
    h: Harness, over: dict[str, Any]
) -> None:
    await _tail_tick(h, MagicMock(return_value=[_order(**over)]))
    assert len(_macro_flatten_rows(h)) == 1
    assert h.log_entries("CH4_MACRO_KEEP") == []


async def test_ch4_macro_gain_exception_ages_order_by_tick_time(h: Harness) -> None:
    # 距判定時刻（2026-12-04）85 天：以 tick 時間而非系統時間計算效期
    await _tail_tick(
        h, MagicMock(return_value=[_order(created_at="2026-09-10 20:30:00")])
    )
    assert len(h.log_entries("CH4_MACRO_KEEP")) == 1
    assert _macro_flatten_rows(h) == []


async def test_ch4_macro_gain_exception_order_read_failure(h: Harness) -> None:
    await _tail_tick(h, MagicMock(side_effect=RuntimeError("boom")))
    assert len(_macro_flatten_rows(h)) == 1
    assert h.log_entries("CH4_MACRO_KEEP") == []


async def test_ch4_macro_baseline_profile_never_reads_orders(h: Harness) -> None:
    orders = MagicMock(return_value=[_order()])
    await _tail_tick(h, orders, state=INITIAL_SELECTOR_STATE)
    orders.assert_not_called()
    assert len(_macro_flatten_rows(h)) == 1


async def test_entry_profile_regime_b_is_baseline_even_with_aggressive_state(
    h: Harness,
) -> None:
    h.inputs = INPUTS_B
    tick = _Tick(
        now_et=at(FRI, 15, 25),
        trade_date=FRI,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )
    with selector():
        profile = await h.new_cog()._entry_profile(tick, 1)
    assert profile == REGIME_PROFILE_CONSERVATIVE
