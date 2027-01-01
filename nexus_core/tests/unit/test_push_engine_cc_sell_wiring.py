"""單元測試：Covered Call 賣出卡（P1）盤中接線（push_engine_cc_sell）。

沿用 `test_push_engine_dry_run` 的 Harness；本檔另外 patch 引擎持倉、報價、CallWall 與
期權鏈，不打任何網路。每個「單獨不出卡」案例都與快樂路徑只差一個條件。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from cogs.trading import push_engine_cc_sell as cc_mod
from cogs.trading.push_engine_dry_run import (
    PushEngineDryRunCog,
    _Tick,
    late_exit_marker_key,
)
from database import push_engine_state as push_state
from database.cache import save_kv_cache
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from services import market_data_service
from services.dte5_wall_service import EntryWall
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A_WIDE,
    WED,
    Harness,
    at,
    h,
    regime_inputs,
    stock_row,
)

__all__ = ["h"]

EXPIRY = "2026-12-31"  # WED(12/2) + 29 天，落在 DTE 25–35
SYMBOL = "NVDA"
SPOT = 99.5
CALL_WALL = 100.0


def position(channel: str = "CH1", symbol: str = SYMBOL) -> push_state.EnginePosition:
    return push_state.EnginePosition(
        symbol=symbol,
        channel=channel,
        stage=1,
        shares=200.0,
        avg_cost=90.0,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date="2026-11-20",
        call_wall_at_entry=CALL_WALL,
    )


def call_row(qty: float, symbol: str = SYMBOL) -> tuple[Any, ...]:
    """get_user_portfolio 的一列（index 1 標的、2 類型、6 數量）。"""
    return (1, symbol, "call", EXPIRY, 105.0, 0.0, qty)


def chain(
    strike: float = 100.0,
    delta: float = 0.22,
    iv: float = 0.55,
    bid: float = 1.0,
    ask: float = 1.1,
) -> Any:
    calls = pd.DataFrame(
        [
            {
                "strike": strike,
                "bid": bid,
                "ask": ask,
                "impliedVolatility": iv,
                "delta": delta,
            }
        ]
    )
    return SimpleNamespace(calls=calls, puts=pd.DataFrame(), underlying=SPOT)


@dataclass
class CcEnv:
    base: Harness
    expiries: Any = field(default_factory=lambda: [EXPIRY])
    chain_value: Any = field(default_factory=chain)
    positions: Any = field(default_factory=lambda: [position()])
    wall: Optional[float] = CALL_WALL
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE
    expiry_calls: list[str] = field(default_factory=list)
    wall_calls: list[tuple[str, float]] = field(default_factory=list)

    async def get_expiries(self, symbol: str) -> list[str]:
        self.expiry_calls.append(symbol)
        if isinstance(self.expiries, Exception):
            raise self.expiries
        return list(self.expiries)

    async def get_chain(
        self, symbol: str, expiry: str, prune_pct: Optional[float] = None
    ) -> Any:
        if isinstance(self.chain_value, Exception):
            raise self.chain_value
        return self.chain_value

    def get_positions(self, user_id: int, mode: str) -> list[Any]:
        return list(self.positions)

    async def entry_wall(self, symbol: str, spot: float, trade_date: date) -> EntryWall:
        """DTE>=5 牆位替身：`wall` 為 None 時視為缺值。"""
        self.wall_calls.append((symbol, spot))
        if self.wall is None:
            return EntryWall("MISSING")
        return EntryWall("OK", self.wall)

    async def entry_profile(self, *args: Any, **kwargs: Any) -> RegimeRiskProfile:
        return self.profile

    def notify_calls(self) -> list[Any]:
        return list(self.base.mocks["notify"].await_args_list)


@pytest.fixture
def cc(h: Harness) -> Generator[CcEnv, None, None]:
    env = CcEnv(h)
    h.inputs = INPUTS_A_WIDE
    h.unlock_allowed = True
    h.holdings[1] = [stock_row(SYMBOL, 200.0)]
    h.portfolio[1] = []
    h.prices[SYMBOL] = SPOT
    patches: list[Any] = [
        patch.object(push_state, "get_engine_positions", side_effect=env.get_positions),
        patch(
            "cogs.trading.push_engine_cc_sell.load_entry_call_wall",
            side_effect=env.entry_wall,
        ),
        patch.object(
            market_data_service, "get_all_option_expiries", side_effect=env.get_expiries
        ),
        patch.object(
            market_data_service, "get_option_chain", side_effect=env.get_chain
        ),
        patch.object(PushEngineDryRunCog, "_entry_profile", env.entry_profile),
        patch.object(
            PushEngineDryRunCog,
            "_guard_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


def make_tick(now_et: datetime) -> _Tick:
    return _Tick(
        now_et=now_et,
        trade_date=now_et.date(),
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


async def run_at(
    env: CcEnv, cog: PushEngineDryRunCog, hour: int = 12, minute: int = 0
) -> None:
    await cog._phase_cc_sell(make_tick(at(WED, hour, minute)))


# ── 快樂路徑 ─────────────────────────────────────────────────────────
async def test_happy_path_sends_one_p1_cc_card(cc: CcEnv) -> None:
    cog = cc.base.new_cog()
    await run_at(cc, cog)
    calls = cc.notify_calls()
    assert len(calls) == 1
    assert calls[0].args[2] == "push_engine_p1_entry"
    embed = calls[0].kwargs["embed"]
    assert "[P1 CC 賣出]" in embed.title
    assert "撤銷該批百股之 STOP MARKET" in (embed.description or "")
    body = " ".join(f.value for f in embed.fields)
    assert "建議賣出 2 口 2026-12-31 $100.00 Call（Δ 0.22、IV 55.0%）" in body
    assert calls[0].kwargs["dedup_key"] == "push_live_cc_sell_1_NVDA_2026-12-02"
    rows = cc.base.log_entries("CC_SELL")
    assert len(rows) == 1 and rows[0]["priority"] == "P1"


# ── 單一條件不成立：皆不出卡 ───────────────────────────────────────────
def _unlock_false(env: CcEnv) -> None:
    env.base.unlock_allowed = False


def _unlock_unknown(env: CcEnv) -> None:
    env.base.unlock_allowed = RuntimeError("unlock")


def _ch4(env: CcEnv) -> None:
    env.positions = [position("CH4")]


def _qty_99(env: CcEnv) -> None:
    env.base.holdings[1] = [stock_row(SYMBOL, 99.0)]


def _qty_nan(env: CcEnv) -> None:
    env.base.holdings[1] = [stock_row(SYMBOL, float("nan"))]


def _short_call(env: CcEnv) -> None:
    env.base.portfolio[1] = [call_row(-1.0)]


def _flag_none(env: CcEnv) -> None:
    env.base.portfolio[1] = [call_row(float("nan"))]


def _parse_error(env: CcEnv) -> None:
    env.base.portfolio[1] = ["壞列"]


def _hold(env: CcEnv) -> None:
    env.base.prices[SYMBOL] = 98.0  # 低於 CallWall 2%


def _no_contract(env: CcEnv) -> None:
    env.chain_value = chain(delta=0.40)


def _chain_error(env: CcEnv) -> None:
    env.chain_value = RuntimeError("chain")


@pytest.mark.parametrize(
    "mutate",
    [
        _unlock_false,
        _unlock_unknown,
        _ch4,
        _qty_99,
        _qty_nan,
        _short_call,
        _flag_none,
        _parse_error,
        _hold,
        _no_contract,
        _chain_error,
    ],
)
async def test_single_failed_condition_sends_no_card(
    cc: CcEnv, mutate: Callable[[CcEnv], None]
) -> None:
    mutate(cc)
    await run_at(cc, cc.base.new_cog())
    assert cc.notify_calls() == []
    assert cc.base.log_entries("CC_SELL") == []


@pytest.mark.parametrize(
    ("tier", "sent"),
    [
        ("TIER2_HTF_PROBE", False),
        ("TIER1_ATTACK", True),
        ("STAGE0_A", True),
        (None, True),
    ],
)
async def test_tier2_positions_are_not_cc_targets(
    cc: CcEnv, tier: Optional[str], sent: bool
) -> None:
    cc.positions = [replace(position(), position_tier=tier)]
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == (1 if sent else 0)


async def test_hold_does_not_fetch_chains(cc: CcEnv) -> None:
    """HOLD 判定來自 evaluate_cc_sell（距牆 2%），不是期權鏈。"""
    _hold(cc)
    await run_at(cc, cc.base.new_cog())
    assert cc.expiry_calls == []


async def test_no_contract_reaches_screen(cc: CcEnv) -> None:
    """無合格合約是篩選器否決（已取得到期日），不是前置條件擋下。"""
    _no_contract(cc)
    await run_at(cc, cc.base.new_cog())
    assert cc.expiry_calls == [SYMBOL]


async def test_chain_none_sends_no_card(cc: CcEnv) -> None:
    cc.chain_value = None
    await run_at(cc, cc.base.new_cog())
    assert cc.notify_calls() == []


@pytest.mark.parametrize(
    ("hour", "minute", "sent"),
    [(11, 29, False), (11, 30, True), (15, 19, True), (15, 20, False)],
)
async def test_only_inside_confirmation_window(
    cc: CcEnv, hour: int, minute: int, sent: bool
) -> None:
    await run_at(cc, cc.base.new_cog(), hour, minute)
    assert len(cc.notify_calls()) == (1 if sent else 0)


# ── VIX 決定 IV 下限 ─────────────────────────────────────────────────
@pytest.mark.parametrize(("vix", "sent"), [(18.0, True), (22.0, False)])
async def test_vix_selects_iv_floor(cc: CcEnv, vix: float, sent: bool) -> None:
    cc.base.inputs = regime_inputs(510.0, 500.0, vix=vix, vts=0.9)
    cc.chain_value = chain(iv=0.40)  # IV 40%：低 VIX 下限 35% 合格、45% 不合格
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == (1 if sent else 0)


# ── 參數組決定 Delta 區間 ─────────────────────────────────────────────
@pytest.mark.parametrize(
    ("profile", "sent"),
    [(REGIME_PROFILE_AGGRESSIVE, True), (REGIME_PROFILE_CONSERVATIVE, False)],
)
async def test_profile_selects_delta_band(
    cc: CcEnv, profile: RegimeRiskProfile, sent: bool
) -> None:
    cc.profile = profile
    cc.chain_value = chain(delta=0.27)
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == (1 if sent else 0)


async def test_delta_computed_when_column_missing(cc: CcEnv) -> None:
    """沒有 delta 欄位時以 Black-Scholes 推算；推算值在區間內才合格。"""
    calls = chain().calls.drop(columns=["delta"])
    cc.chain_value = SimpleNamespace(calls=calls, puts=pd.DataFrame(), underlying=SPOT)
    with patch.object(
        cc_mod, "calculate_greeks", return_value={"delta": 0.22}
    ) as greeks:
        await run_at(cc, cc.base.new_cog())
    greeks.assert_called_once()
    assert len(cc.notify_calls()) == 1


async def test_delta_zero_from_greeks_is_missing(cc: CcEnv) -> None:
    calls = chain().calls.drop(columns=["delta"])
    cc.chain_value = SimpleNamespace(calls=calls, puts=pd.DataFrame(), underlying=SPOT)
    with patch.object(cc_mod, "calculate_greeks", return_value={"delta": 0.0}):
        await run_at(cc, cc.base.new_cog())
    assert cc.notify_calls() == []


# ── 節流與當日去重 ───────────────────────────────────────────────────
async def test_reevaluation_throttled_to_30_minutes(cc: CcEnv) -> None:
    _no_contract(cc)  # 不出卡，才能觀察評估次數
    cog = cc.base.new_cog()
    await run_at(cc, cog, 12, 0)
    await run_at(cc, cog, 12, 15)
    assert len(cc.expiry_calls) == 1
    await run_at(cc, cog, 12, 30)
    assert len(cc.expiry_calls) == 2


async def test_no_second_card_same_day(cc: CcEnv) -> None:
    cog = cc.base.new_cog()
    await run_at(cc, cog, 12, 0)
    await run_at(cc, cog, 12, 30)
    await run_at(cc, cog, 13, 30)
    assert len(cc.notify_calls()) == 1
    assert len(cc.expiry_calls) == 1


# ── 讀取失敗、節流邊界與 VIX 缺值 ─────────────────────────────────────
def _second_user(env: CcEnv) -> None:
    """使用者 2 為健康使用者（同一 tick 不得受使用者 1 失敗影響）。"""
    env.base.user_ids = [1, 2]
    env.base.holdings[2] = [stock_row(SYMBOL, 200.0)]
    env.base.portfolio[2] = []


async def test_engine_positions_read_failure_sends_no_card(cc: CcEnv) -> None:
    _second_user(cc)

    def get_positions(user_id: int, mode: str) -> list[Any]:
        if user_id == 1:
            raise RuntimeError("positions")
        return [position()]

    with patch.object(push_state, "get_engine_positions", side_effect=get_positions):
        await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == 1
    assert cc.base.log_entries("CC_SELL")[0]["user_id"] == 2


async def test_holdings_read_failure_sends_no_card(cc: CcEnv) -> None:
    _second_user(cc)
    cc.base.holdings[1] = RuntimeError("holdings")
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == 1
    assert cc.base.log_entries("CC_SELL")[0]["user_id"] == 2


async def test_portfolio_read_failure_sends_no_card(cc: CcEnv) -> None:
    _second_user(cc)
    cc.base.portfolio[1] = RuntimeError("portfolio")
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == 1
    assert cc.base.log_entries("CC_SELL")[0]["user_id"] == 2


async def test_repeated_user_failure_logs_traceback_once_per_day(
    cc: CcEnv, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(user_id: int, mode: str) -> list[Any]:
        raise RuntimeError("positions")

    cog = cc.base.new_cog()
    with (
        patch.object(push_state, "get_engine_positions", side_effect=boom),
        caplog.at_level(logging.WARNING, logger=cc_mod.logger.name),
    ):
        await run_at(cc, cog, 12, 0)
        await run_at(cc, cog, 12, 5)
    records = [r for r in caplog.records if "評估發生例外" in r.getMessage()]
    assert len(records) == 2
    assert records[0].exc_info is not None
    assert records[0].levelno == logging.ERROR
    assert records[1].exc_info is None
    assert records[1].levelno == logging.WARNING
    assert "RuntimeError: positions" in records[1].getMessage()
    assert cc.notify_calls() == []


async def test_repeated_symbol_failure_logs_traceback_once_per_day(
    cc: CcEnv, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("profile")

    cog = cc.base.new_cog()
    with (
        patch.object(PushEngineDryRunCog, "_entry_profile", boom),
        caplog.at_level(logging.WARNING, logger=cc_mod.logger.name),
    ):
        await run_at(cc, cog, 12, 0)
        await run_at(cc, cog, 12, 30)
    records = [r for r in caplog.records if f"{SYMBOL} 評估發生例外" in r.getMessage()]
    assert len(records) == 2
    assert records[0].exc_info is not None
    assert records[1].exc_info is None
    assert records[1].levelno == logging.WARNING
    assert "RuntimeError: profile" in records[1].getMessage()
    assert cc.notify_calls() == []


async def test_reevaluation_throttle_boundary(cc: CcEnv) -> None:
    """5 分鐘對齊的 tick：+25 分不重評（不抓期權鏈）、+30 分重評。"""
    _no_contract(cc)
    cog = cc.base.new_cog()
    await run_at(cc, cog, 12, 0)
    assert len(cc.expiry_calls) == 1
    await run_at(cc, cog, 12, 25)
    assert len(cc.expiry_calls) == 1
    await run_at(cc, cog, 12, 30)
    assert len(cc.expiry_calls) == 2


@pytest.mark.parametrize(("iv", "sent"), [(0.449, False), (0.45, True)])
async def test_vix_none_uses_45_pct_iv_floor(cc: CcEnv, iv: float, sent: bool) -> None:
    cc.base.inputs = regime_inputs(510.0, 500.0, vix=None, vts=0.9)
    cc.chain_value = chain(iv=iv)
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == (1 if sent else 0)


# ── 階段順序 ─────────────────────────────────────────────────────────
async def test_phase_cc_sell_follows_phase_ch1(h: Harness) -> None:
    order: list[str] = []

    async def rec_ch1(self: Any, tick: Any) -> None:
        order.append("ch1")

    async def rec_cc(self: Any, tick: Any) -> None:
        order.append("cc_sell")

    with (
        patch.object(PushEngineDryRunCog, "_phase_ch1", rec_ch1),
        patch.object(PushEngineDryRunCog, "_phase_cc_sell", rec_cc),
    ):
        await h.new_cog().run_tick(at(date(2026, 12, 2), 12, 0))
    assert order == ["ch1", "cc_sell"]


# ── 今日排定全數出清的標的不賣 CC ──────────────────────────────────────
@pytest.mark.parametrize(
    "kind", [push_state.ACTION_BREAKDOWN_EXECUTE, push_state.ACTION_CH4_TIME_STOP]
)
@pytest.mark.parametrize(
    "status",
    [
        push_state.ACTION_STATUS_PENDING,
        push_state.ACTION_STATUS_REMINDED,
        push_state.ACTION_STATUS_EXECUTED,
    ],
)
async def test_exit_scheduled_today_suppresses_cc_card(
    cc: CcEnv, kind: str, status: str
) -> None:
    cc.base.add_action(1, symbol=SYMBOL, kind=kind, status=status)
    await run_at(cc, cc.base.new_cog())
    assert not cc.notify_calls()
    assert not cc.expiry_calls


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": push_state.ACTION_STATUS_CANCELLED},
        {"user_id": 2},
        {"symbol": "AMD"},
        {"kind": push_state.ACTION_CC_CLOSE},
        {"execute": WED + timedelta(days=1)},
    ],
    ids=["cancelled", "other_user", "other_symbol", "other_kind", "tomorrow"],
)
async def test_unrelated_action_does_not_suppress_cc_card(
    cc: CcEnv, overrides: dict[str, Any]
) -> None:
    action: dict[str, Any] = {
        "symbol": SYMBOL,
        "kind": push_state.ACTION_BREAKDOWN_EXECUTE,
    }
    action.update(overrides)
    cc.base.add_action(1, **action)
    await run_at(cc, cc.base.new_cog())
    assert len(cc.notify_calls()) == 1


async def test_unreadable_schedule_skips_the_user_this_round(cc: CcEnv) -> None:
    cog = cc.base.new_cog()
    with patch.object(
        push_state, "get_actions_for_date", side_effect=RuntimeError("db")
    ):
        await run_at(cc, cog)
    assert not cc.notify_calls()
    await run_at(cc, cog, 12, 5)
    assert len(cc.notify_calls()) == 1


async def test_open_late_exit_row_suppresses_cc_card(cc: CcEnv) -> None:
    cc.base.add_action(
        1,
        symbol=SYMBOL,
        kind=push_state.ACTION_CH4_TIME_STOP,
        execute=WED - timedelta(days=1),
    )
    await run_at(cc, cc.base.new_cog())
    assert not cc.notify_calls()


async def test_late_exit_card_sent_today_suppresses_cc_card(cc: CcEnv) -> None:
    assert await save_kv_cache(late_exit_marker_key(1, SYMBOL, WED.isoformat()), True)
    await run_at(cc, cc.base.new_cog())
    assert not cc.notify_calls()
