"""推播引擎 v2.2 四項 fail-closed 收緊的回歸測試（每條規則獨立一個測試）。

(1) VTS 未知封鎖通道 4 新倉；(2) 附催化劑的進場亦須第一道目標牆 R/R ≥ 1.00x；
(3) 第 0 段探針忽略射程外的 20 日 LVN（本項可能放寬，見專屬測試）；
(4) 任一命名空間記錄的同日多單停損，鎖住所有通道的新倉與加碼。
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any, Optional
from unittest.mock import patch

import pytest

from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from database.connection import execute_write_async
from market_analysis.push_engine import silence_gate
from market_analysis.push_engine.channel2_stage0 import (
    STAGE0_LVN_MAX_BELOW_LOW_PCT,
    evaluate_channel2,
)
from market_analysis.push_engine.channel4_catalyst_rebound import evaluate_channel4
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import EntryEvaluation
from market_analysis.push_engine.router import route_regime
from tests.unit import test_push_engine_channel2 as c2
from tests.unit import test_push_engine_channel4 as c4
from tests.unit import test_wall_break_pipeline as wb
from tests.unit.test_push_engine_dry_run import WED, Harness, _tick_at, at, h

__all__ = ["h"]

FLIP = 10000.0
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
SESSION = silence_gate.SessionContext(True, time(9, 30), time(16, 0))
STOPOUT_REASON = "今日多單已停損：暫停所有新倉與加碼（僅放行出場與停損預警）"
VTS_REASON = "VTS 未知，封鎖通道 4 新倉（fail-closed）"
# 於匯入期留存真實函式（Harness 會在測試中以假函式取代）
_REAL_MARK_STOPOUT = push_state.mark_long_stopout
_REAL_ANY_MODE = push_state.has_long_stopout_any_mode


# ── (1) VTS 未知 ─────────────────────────────────────────────────────
@pytest.mark.parametrize("vts", [None, float("nan")])
@pytest.mark.parametrize("spot", [FLIP * 1.02, FLIP * 0.995])
def test_unknown_vts_blocks_channel4(spot: float, vts: Optional[float]) -> None:
    decision = route_regime(spot, FLIP, 15.0, vts, False)
    assert decision.regime in ("A", "B")
    assert decision.allow_channel4 is False
    assert VTS_REASON in decision.reasons


@pytest.mark.parametrize("spot", [FLIP * 1.02, FLIP * 0.995])
def test_known_vts_still_opens_channel4(spot: float) -> None:
    assert route_regime(spot, FLIP, 15.0, 0.9, False).allow_channel4 is True


# ── (2) 附催化劑進場（現走路徑 B）的 R/R ─────────────────────────────────────────────
def _catalyst_eval(call_wall: float) -> EntryEvaluation:
    # spot 100、ATR15 2.0 → 風險 3.0；天花板 102.7 → 空間 2.7% ≥ 2%、R/R 0.90
    inputs = c4._base_inputs(
        spot=100.0,
        nav=100_000.0,
        atr_15m=2.0,
        session_vwap=99.0,
        stock_gamma_flip=95.0,
        call_wall=call_wall,
        max_pain=98.0,
        catalyst=c4.VALID_CATALYST,
    )
    return evaluate_channel4(inputs, c4.REGIME_A, c4.NOW_ET)


def test_catalyst_path_rr_below_one_is_vetoed() -> None:
    res = _catalyst_eval(102.7)
    assert res.status == "VETOED"
    assert res.entry_kind == "CH4_DUAL_RESONANCE"
    assert res.rr == pytest.approx(0.9)
    assert len(res.reasons) == 1
    assert "短線雙週期反轉共振第一道目標牆 R/R 0.90x < 1.00x" in res.reasons[0]


def test_catalyst_path_rr_at_one_still_enters() -> None:
    res = _catalyst_eval(103.0)
    assert res.status == "ENTRY", res.reasons
    assert res.entry_kind == "CH4_DUAL_RESONANCE"


# ── (3) 第 0 段探針 LVN 射程 ──────────────────────────────────────────────
def _ch2(lvn: Optional[float], **kw: Any) -> EntryEvaluation:
    return evaluate_channel2(
        c2._inputs(lvn_lower_edge=lvn, **kw), c2._regime(), c2._now()
    )


def _ignored_note(res: EntryEvaluation) -> bool:
    return any("射程外" in n for n in res.notes)


def test_lvn_three_percent_below_low_is_ignored() -> None:
    res = _ch2(96.0 * 0.97)
    assert STAGE0_LVN_MAX_BELOW_LOW_PCT == 1.5
    assert res.stop_price == pytest.approx(96.5)
    assert "20 日 LVN 低於盤中低點逾 1.5%（射程外），停損不採用" in res.notes


def test_lvn_one_percent_below_low_is_used() -> None:
    res = _ch2(99.0 * 0.99, intraday_low=99.0)
    assert res.stop_price == pytest.approx(99.0 * 0.99)
    assert not _ignored_note(res)


def test_lvn_exactly_on_range_edge_is_used() -> None:
    res = _ch2(99.0 * 0.985, intraday_low=99.0)
    assert res.stop_price == pytest.approx(99.0 * 0.985)
    assert not _ignored_note(res)


def test_ignoring_far_lvn_raises_stop_rr_and_shares() -> None:
    """本項可能放寬：同一組輸入，舊行為（採用 LVN 93.12）與新行為的差異。"""
    lvn = 96.0 * 0.97
    old_stop = lvn * 0.98
    old_risk = 100.0 - old_stop
    old_rr = 15.0 / old_risk
    old_shares = int(20_000.0 * 0.002 // old_risk)
    res = _ch2(lvn, nav=20_000.0)
    assert res.stop_price is not None and res.rr is not None
    assert (old_stop, res.stop_price) == (
        pytest.approx(91.2576),
        pytest.approx(96.5),
    )
    assert (old_rr, res.rr) == (
        pytest.approx(1.7158, abs=1e-4),
        pytest.approx(4.2857, abs=1e-4),
    )
    assert (old_shares, res.target_shares) == (4, 5)


# ── (4) 同日停損鎖：靜默防火牆 ───────────────────────────────────────
def _gate(
    priority: silence_gate.Priority,
    kind: silence_gate.SignalKind,
    channel: Optional[str] = None,
    stopout: Any = True,
) -> silence_gate.GateDecision:
    return silence_gate.evaluate_silence_gate(
        silence_gate.SignalRequest(priority, kind, "NVDA", channel),
        NOON,
        SESSION,
        (),
        True,
        silence_gate.DailyCounters(0, stopout),
        None,
    )


@pytest.mark.parametrize("kind", ["NEW_POSITION", "ADD_POSITION"])
@pytest.mark.parametrize("channel", ["CH1", "STAGE0", "RS_LEADER", "CH4"])
def test_stopout_blocks_p1_entries_on_every_channel(
    channel: str, kind: silence_gate.SignalKind
) -> None:
    decision = _gate("P1", kind, channel)
    assert not decision.allowed
    assert decision.reasons == (STOPOUT_REASON,)


@pytest.mark.parametrize("kind", ["NEW_POSITION", "ADD_POSITION"])
def test_stopout_blocks_p0_entries(kind: silence_gate.SignalKind) -> None:
    decision = _gate("P0", kind)
    assert decision.whitelisted
    assert decision.reasons == (STOPOUT_REASON,)


@pytest.mark.parametrize("kind", ["NEW_POSITION", "ADD_POSITION"])
def test_unknown_stopout_flag_blocks_entries(kind: silence_gate.SignalKind) -> None:
    assert _gate("P1", kind, stopout=None).reasons == (STOPOUT_REASON,)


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
def test_stopout_does_not_block_other_kinds(kind: silence_gate.SignalKind) -> None:
    decision = _gate("P0", kind)
    assert decision.allowed, decision.reasons


# ── (4) 跨命名空間讀取 ───────────────────────────────────────────────
@pytest.fixture
async def clean_daily_state(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM push_engine_daily_state")
    yield
    await execute_write_async("DELETE FROM push_engine_daily_state")


async def test_live_only_stopout_locks_push_engine(
    h: Harness, clean_daily_state: None
) -> None:
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 45))
    await _REAL_MARK_STOPOUT(1, push_state.MODE_LIVE, tick.date_text)
    assert mod.MODE == push_state.MODE_DRY_RUN
    # Harness 的 DRY_RUN 列回報未停損；跨命名空間讀取換回真實函式
    with patch.object(push_state, "has_long_stopout_any_mode", _REAL_ANY_MODE):
        counters = await cog._daily_counters(tick, 1)
    assert counters.has_long_stopout_today is True


async def test_dry_run_only_stopout_locks_t1(clean_daily_state: None) -> None:
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    await execute_write_async("DELETE FROM active_orders")
    await push_state.mark_long_stopout(7, push_state.MODE_DRY_RUN, "2026-12-01")
    now = wb._at(11, 40)
    try:
        sent, _ = await wb._push(wb._settle(now), now)
    finally:
        await execute_write_async("DELETE FROM wall_break_t1_sent")
    assert sent.await_count == 1
    assert wb._last(sent)[1]["record"].action == "WALL_BREAK_T1_P2"
    assert "同日停損鎖：今日已觸發多單停損" in wb._embed_text(sent)
