"""收盤體制狀態套用到推播引擎、總經狀態服務、面板守門與 Long Call 閘門的接線。

一律經由實際的引擎路由點（`_phase_regime`／`_live_regime`）與
`get_shared_macro_state`；收盤紀錄寫入測試資料庫，行情以替身提供。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_dry_run as mod
from cogs.trading import push_engine_long_call as long_call_mod
from database import push_engine_state as push_state
from database.cache import save_kv_cache
from database.regime_close_daily import save_regime_close
from market_analysis import x_guards as g
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
)
from market_analysis.index_microstructure import (
    CHAIN_ESTIMATE_PANEL,
    MarketRegimeInputs,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.regime_allocation import RegimeClose, RegimeName
from market_analysis.regime_hysteresis import RegimePhase
from market_analysis.spx_flip_buffer import BufferSnapshot, resolve_effective_buffer
from services import macro_state_service, regime_state_service
from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    at,
    h,
    regime_inputs,
    stock_row,
)
from tests.unit.test_push_engine_long_call_entry import Entry, m

__all__ = ["h", "m"]

M = "cogs.trading.push_engine_dry_run"
L = "cogs.trading.push_engine_long_call"
S = "services.regime_state_service"
MON, TUE = date(2026, 11, 30), date(2026, 12, 1)
FLIP = 500.0
NOTE_HEAD = "⚠️ 各面板 GEX Flip 緩衝不一致"


@pytest.fixture(autouse=True)
def clean_state(db_conn: Any) -> Iterator[None]:
    for statement in (
        "DELETE FROM regime_close_daily",
        "DELETE FROM regime_intraday_c",
        f"DELETE FROM kv_cache WHERE key LIKE '{mod.PLUS2X_SEEN_KV_PREFIX}%'",
    ):
        db_conn.execute(statement)
    db_conn.commit()
    regime_state_service.clear_regime_state_cache()
    macro_state_service.reset_last_good()
    with (
        # 收盤狀態一律以 TUE 為最後完成交易日（總經狀態服務不接受 now）
        patch(
            "market_time.get_last_completed_trading_date",
            return_value=TUE.isoformat(),
        ),
        patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=_hy())),
    ):
        yield
    regime_state_service.clear_regime_state_cache()
    macro_state_service.reset_last_good()


def _hy(tier: str = TIER_NORMAL) -> Any:
    return replace(
        INITIAL_HY_OAS_STATE,
        effective_tier=cast(Any, tier),
        raw_tier=cast(Any, tier),
        data_available=True,
        last_fred_date=WED,
    )


async def _close_state(regime: RegimeName) -> None:
    """兩日收盤紀錄：A 收在 +1.00%，B 收在 -1.00%。"""
    buffer = 1.0 if regime == "A" else -1.0
    for day in (MON, TUE):
        await save_regime_close(RegimeClose(day, regime, buffer, 15.0, 0.9, "NORMAL"))


def _inputs(buffer_pct: float, **kw: Any) -> MarketRegimeInputs:
    return regime_inputs(FLIP * (1 + buffer_pct / 100), FLIP, **kw)


def _panel_inputs(
    *buffers: float, vix: float = 18.0, vts: float = 0.9
) -> MarketRegimeInputs:
    names = ("即時報價", "GEX 快照")
    panels = tuple(
        (name, BufferSnapshot(value, None, None)) for name, value in zip(names, buffers)
    )
    return replace(
        _inputs(buffers[0], vix=vix, vts=vts),
        panels=panels,
        buffer=resolve_effective_buffer(dict(panels)),
    )


def _chain_inputs(spot_ts: Optional[float]) -> MarketRegimeInputs:
    panels = ((CHAIN_ESTIMATE_PANEL, BufferSnapshot(1.0, spot_ts, None)),)
    return replace(
        _inputs(1.0), panels=panels, buffer=resolve_effective_buffer(dict(panels))
    )


async def _tick(cog: mod.PushEngineDryRunCog) -> mod._Tick:
    session = await cog._load_session(WED)
    assert session is not None
    return mod._Tick(now_et=at(WED, 11, 0), trade_date=WED, session=session)


async def _phase(h: Harness) -> RegimeDecision:
    cog = h.new_cog()
    tick = await _tick(cog)
    await cog._phase_regime(tick)
    assert tick.regime_decision is not None
    return tick.regime_decision


async def _live(h: Harness) -> RegimeDecision:
    cog = h.new_cog()
    return await cog._live_regime(await _tick(cog))


ROUTE_POINTS = pytest.mark.parametrize("route", [_phase, _live], ids=["phase", "live"])


# ── 引擎路由點 ───────────────────────────────────────────────────────
@ROUTE_POINTS
@pytest.mark.parametrize(
    "buffer_pct, phase, allow", [(-0.2, "AB_ALERT", False), (0.6, "A", True)]
)
async def test_close_a_intraday(
    h: Harness, route: Any, buffer_pct: float, phase: str, allow: bool
) -> None:
    await _close_state("A")
    h.inputs = _inputs(buffer_pct)
    decision = await route(h)
    assert (decision.regime, decision.phase) == ("A", phase)
    assert decision.allow_channel1 is allow
    assert decision.hysteresis_alert is not allow


@ROUTE_POINTS
async def test_close_b_keeps_b(h: Harness, route: Any) -> None:
    await _close_state("B")
    h.inputs = _inputs(0.3)
    decision = await route(h)
    assert (decision.regime, decision.phase) == ("B", "B_HOLD")
    assert (decision.allow_channel1, decision.allow_channel3) == (False, False)


@ROUTE_POINTS
async def test_empty_state_releases_above_reentry(h: Harness, route: Any) -> None:
    h.inputs = _inputs(0.6)
    decision = await route(h)
    assert (decision.regime, decision.allow_channel1) == ("A", True)


@ROUTE_POINTS
async def test_unreadable_state_blocks_tier1(h: Harness, route: Any) -> None:
    await _close_state("A")
    h.inputs = _inputs(0.6)
    with patch(f"{S}.load_regime_closes", side_effect=sqlite3.OperationalError("boom")):
        decision = await route(h)
    assert (decision.regime, decision.allow_channel1) == ("B", False)


@ROUTE_POINTS
@pytest.mark.parametrize("close", ["A", "B"])
async def test_intraday_c_ignores_close_state(
    h: Harness, route: Any, close: RegimeName
) -> None:
    await _close_state(close)
    h.inputs = _inputs(-4.0, vix=25.0, vts=1.1)
    decision = await route(h)
    assert (decision.regime, decision.phase) == ("C", "C")


async def test_state_is_loaded_once_per_tick(h: Harness) -> None:
    h.inputs = _inputs(0.6)
    spy = AsyncMock(wraps=regime_state_service.load_regime_state)
    cog = h.new_cog()
    tick = await _tick(cog)
    with patch(f"{S}.load_regime_state", spy):
        first = await cog._live_regime(tick)
        await cog._phase_regime(tick)
        await cog._live_regime(tick)
    assert spy.await_count == 1
    assert tick.regime_decision == first


async def test_audit_payload_records_state_and_panels(h: Harness) -> None:
    await _close_state("A")
    h.inputs = _panel_inputs(-0.2, -0.2)
    await _phase(h)
    (row,) = h.log_entries("REGIME")
    payload = row["payload"]
    assert (payload["phase"], payload["effective_buffer_pct"]) == ("AB_ALERT", -0.2)
    assert payload["panel_buffers"] == {"即時報價": -0.2, "GEX 快照": -0.2}
    assert payload["buffer_fail_safe_applied"] is False


# ── 期權鏈估算（無資料時間）──────────────────────────────────────────
@pytest.mark.parametrize(
    "spot_ts, regime", [(None, "UNKNOWN"), (1.0, "A")], ids=["no_ts", "with_ts"]
)
async def test_untimed_chain_estimate_is_not_a_live_quote(
    h: Harness, spot_ts: Optional[float], regime: str
) -> None:
    h.inputs = _chain_inputs(spot_ts)
    assert (await _phase(h)).regime == regime
    with patch(
        "market_analysis.index_microstructure.get_market_regime_inputs",
        AsyncMock(return_value=h.inputs),
    ):
        state = await macro_state_service.get_shared_macro_state()
    assert state.regime == regime


# ── 引擎與總經狀態服務一致 ───────────────────────────────────────────
@pytest.mark.parametrize(
    "close, inputs",
    [
        ("A", _inputs(-0.2)),
        ("A", _inputs(0.25)),
        ("A", _inputs(-0.6)),
        ("B", _inputs(0.3)),
        ("B", _inputs(0.6)),
        (None, _inputs(0.3)),
        ("A", _panel_inputs(1.08, 0.3)),
    ],
    ids=["alert", "half", "pending", "hold", "reentry", "empty", "panels"],
)
async def test_engine_and_macro_state_agree(
    h: Harness, close: Optional[RegimeName], inputs: MarketRegimeInputs
) -> None:
    if close is not None:
        await _close_state(close)
    h.inputs = inputs
    decision = await _phase(h)
    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "services.macro_state_service.get_hy_oas_state",
            AsyncMock(return_value=_hy()),
        ),
    ):
        state = await macro_state_service.get_shared_macro_state()
    assert (state.regime, state.phase, state.hysteresis_alert) == (
        decision.regime,
        decision.phase,
        decision.hysteresis_alert,
    )
    assert state.spx_buffer_pct == decision.spx_buffer_pct


# ── 面板緩衝不一致的首行註記 ─────────────────────────────────────────
@pytest.mark.parametrize(
    "second, unlocked", [(0.66, False), (1.08, True)], ids=["mismatch", "match"]
)
async def test_regime_record_note(h: Harness, second: float, unlocked: bool) -> None:
    await _close_state("A")
    h.inputs = _panel_inputs(1.08, second)
    decision = await _phase(h)
    assert decision.unlock_aggressive_equity is unlocked
    (row,) = h.log_entries("REGIME")
    assert row["reasons"][0].startswith(NOTE_HEAD) is not unlocked


def _descriptions(h: Harness, key_prefix: str) -> list[str]:
    return [
        str(c.kwargs["embed"].description)
        for c in h.mocks["notify"].await_args_list
        if str(c.kwargs.get("dedup_key")).startswith(key_prefix)
    ]


MISMATCH = pytest.mark.parametrize(
    "first, noted", [(-1.2, True), (-1.6, False)], ids=["mismatch", "match"]
)


@MISMATCH
async def test_regime_c_card_first_line(h: Harness, first: float, noted: bool) -> None:
    h.inputs = _panel_inputs(first, -1.6, vix=25.0, vts=1.1)
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    await _phase(h)
    (text,) = _descriptions(h, "push_live_regime_c_")
    assert text.splitlines()[0].startswith(NOTE_HEAD) is noted


@MISMATCH
async def test_rs_leader_and_ch4_regime_c_cards(
    h: Harness, first: float, noted: bool
) -> None:
    h.inputs = _panel_inputs(first, -1.6, vix=25.0, vts=1.1)
    cog = h.new_cog()
    tick = await _tick(cog)
    decision = await cog._live_regime(tick)
    tick.regime_decision = decision
    rs = SimpleNamespace(symbol="AMD", channel=push_state.CHANNEL_RS_LEADER, shares=5)
    ch4 = SimpleNamespace(
        symbol="NVDA",
        avg_cost=100.0,
        breakeven_notified_date=None,
        entry_card_id=None,
        breakout_wall=None,
    )
    with (
        patch.object(push_state, "get_engine_positions", return_value=[rs]),
        patch.object(push_state, "get_ch4_meta", return_value=None),
    ):
        await cog._evaluate_rs_leader_regime_c_positions(tick, decision)
        await cog._ch4_position_intraday(tick, 1, decision, cast(Any, ch4))
    texts = [
        *_descriptions(h, "push_live_pos_exit_"),
        *_descriptions(h, "push_live_ch4_p0_"),
    ]
    assert len(texts) == 2
    for text in texts:
        assert text.splitlines()[0].startswith(NOTE_HEAD) is noted


# ── +2x ETF：緩衝 < 0 仍用盤中值，不因警戒態延後退出 ─────────────────
@pytest.mark.parametrize(
    "buffers, cards, noted",
    [((-0.2, -0.1), 1, True), ((-0.2, -0.2), 1, False), ((0.6, 0.6), 0, False)],
    ids=["mismatch", "match", "above_flip"],
)
async def test_plus2x_in_alert_state(
    h: Harness, buffers: tuple[float, float], cards: int, noted: bool
) -> None:
    await _close_state("A")
    h.inputs = _panel_inputs(*buffers)
    h.holdings[1] = [stock_row("QLD", 10.0)]
    decision = await _phase(h)
    assert decision.regime == "A"
    texts = _descriptions(h, "push_live_plus2x_")
    assert len(texts) == cards
    assert any(t.startswith(NOTE_HEAD) for t in texts) is noted


async def test_plus2x_exit_card_note(h: Harness) -> None:
    h.inputs = _panel_inputs(-0.6, -0.5)
    h.holdings[1] = [stock_row("QLD", 10.0)]
    with patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=_hy(TIER_CAUTION))):
        await _phase(h)
    (text,) = _descriptions(h, "push_live_plus2x_exit_")
    assert text.splitlines()[0].startswith(NOTE_HEAD)


# ── +2x ETF：未佐證的 B_HOLD 不是賣出理由 ───────────────────────────
async def _end_grace() -> None:
    """寬限已結束：違規即出清倉卡，而非提醒卡。"""
    await save_kv_cache(
        f"{mod.PLUS2X_SEEN_KV_PREFIX}1_QLD",
        {"first_seen": MON.isoformat(), "grace": False},
    )


async def _plus2x_keys(h: Harness, buffer_pct: float) -> tuple[RegimeDecision, int]:
    await _end_grace()
    h.inputs = _inputs(buffer_pct)
    h.holdings[1] = [stock_row("QLD", 10.0)]
    decision = await _phase(h)
    return decision, len(_descriptions(h, "push_live_plus2x_"))


def _read_fails(times: int) -> Any:
    """收盤紀錄前 `times` 次讀取失敗，之後恢復。"""
    real = regime_state_service.load_regime_closes
    calls = [0]

    def _load(**kw: Any) -> Any:
        calls[0] += 1
        if calls[0] <= times:
            raise sqlite3.OperationalError("database is locked")
        return real(**kw)

    return patch(f"{S}.load_regime_closes", side_effect=_load)


async def test_plus2x_empty_hold_is_not_a_sell_reason(h: Harness) -> None:
    """部署首日沒有任何收盤紀錄：不出清倉卡。"""
    decision, cards = await _plus2x_keys(h, 0.2)
    assert (decision.regime, decision.phase, cards) == ("B", "B_HOLD", 0)


@pytest.mark.parametrize("stale_regime", ["A", "B"])
async def test_plus2x_stale_hold_is_not_a_sell_reason(
    h: Harness, stale_regime: RegimeName
) -> None:
    await save_regime_close(RegimeClose(MON, stale_regime, -1.0, 15.0, 0.9, "NORMAL"))
    decision, cards = await _plus2x_keys(h, 0.2)
    assert (decision.regime, decision.phase, cards) == ("B", "B_HOLD", 0)


async def test_plus2x_stale_day_break_below_flip_exits_at_once(h: Harness) -> None:
    """未佐證期間已檢核合規：同日跌破 Flip 直接出清倉卡，不走寬限提醒。"""
    await save_regime_close(RegimeClose(MON, "A", 1.0, 15.0, 0.9, "NORMAL"))
    h.holdings[1] = [stock_row("QLD", 10.0)]
    with patch.object(
        mod.PushEngineDryRunCog,
        "_plus2x_conservative_mode",
        AsyncMock(return_value=False),
    ):
        h.inputs = _inputs(0.2)
        assert (await _phase(h)).phase == "B_HOLD"
        assert _descriptions(h, "push_live_plus2x_") == []
        h.inputs = _inputs(-0.2)
        await _phase(h)
    assert len(_descriptions(h, "push_live_plus2x_exit_")) == 1
    assert _descriptions(h, "push_live_plus2x_grace_") == []


@pytest.mark.parametrize("failures", [99, 1], ids=["persistent", "transient"])
async def test_plus2x_unreadable_hold_is_not_a_sell_reason(
    h: Harness, failures: int
) -> None:
    await _close_state("A")
    with _read_fails(failures):
        decision, cards = await _plus2x_keys(h, 0.2)
    assert (decision.regime, decision.phase, cards) == ("B", "B_HOLD", 0)


async def test_plus2x_confirmed_b_close_sends_exit_card(h: Harness) -> None:
    await _close_state("B")
    decision, cards = await _plus2x_keys(h, 0.3)
    assert (decision.phase, cards) == ("B_HOLD", 1)
    assert _descriptions(h, "push_live_plus2x_exit_")


@pytest.mark.parametrize(
    "buffer_pct, tier", [(-0.2, TIER_NORMAL), (0.2, TIER_CAUTION)], ids=["below", "hy"]
)
async def test_plus2x_other_reasons_still_apply_when_stale(
    h: Harness, buffer_pct: float, tier: str
) -> None:
    await save_regime_close(RegimeClose(MON, "A", 1.0, 15.0, 0.9, "NORMAL"))
    with patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=_hy(tier))):
        _, cards = await _plus2x_keys(h, buffer_pct)
    assert cards == 1
    assert _descriptions(h, "push_live_plus2x_exit_")


# ── Long Call ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "buffer_pct, alert, tier", [(-0.2, True, "HALF"), (0.6, False, "FULL")]
)
async def test_long_call_tier_follows_alert(
    m: Entry, buffer_pct: float, alert: bool, tier: str
) -> None:
    await _close_state("A")
    m.h.inputs = _inputs(buffer_pct)
    real = long_call_mod.evaluate_long_call_market_gate
    seen: list[tuple[bool, str]] = []

    def _spy(inputs: Any, **kw: Any) -> Any:
        result = real(inputs, **kw)
        seen.append((inputs.hysteresis_alert, result.tier))
        return result

    with patch(f"{L}.evaluate_long_call_market_gate", side_effect=_spy):
        await m.run()
    assert seen and set(seen) == {(alert, tier)}


# ── 顯示狀態 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "regime, phase, expected",
    [
        ("A", "A_HALF", "體制 A 縮半區（緩衝 +0.20%｜VTS 0.90）"),
        ("A", "AB_ALERT", "體制 A 遲滯警戒態（緩衝 +0.20%｜VTS 0.90）"),
        ("B", "B_HOLD", "體制 B（緩衝未達 +0.50%｜緩衝 +0.20%｜VTS 0.90）"),
        ("B", "B_PENDING", "體制 B（待收盤確認｜緩衝 +0.20%｜VTS 0.90）"),
        ("A", "A", "A（緩衝 +0.20%｜VTS 0.90）"),
        ("A", None, "A（緩衝 +0.20%｜VTS 0.90）"),
    ],
)
def test_detail_label(regime: Any, phase: Optional[RegimePhase], expected: str) -> None:
    state = g.MacroState(regime=regime, spx_buffer_pct=0.2, vts_ratio=0.9, phase=phase)
    assert state.detail_label == expected


@pytest.mark.parametrize(
    "phase, buffer_pct, expected",
    [
        ("B_HOLD", 0.3, "B 留駐（緩衝 +0.30%）"),
        ("B_HOLD", 0.0, "B 留駐（緩衝 +0.00%）"),
        ("B", -0.3, "B 淺負（緩衝 −0.30%）"),
    ],
)
def test_label_of_held_b_is_not_negative(
    phase: RegimePhase, buffer_pct: float, expected: str
) -> None:
    state = g.MacroState(
        regime="B", spx_buffer_pct=buffer_pct, b_zone="SHALLOW", phase=phase
    )
    assert state.label == expected


def test_alert_state_has_no_priority() -> None:
    state = g.MacroState(regime="A", spx_buffer_pct=-0.2)
    assert g.macro_allows_priority(state) is True
    assert g.macro_allows_priority(replace(state, hysteresis_alert=True)) is False
