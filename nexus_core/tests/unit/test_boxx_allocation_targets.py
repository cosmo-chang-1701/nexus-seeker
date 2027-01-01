"""目標水位＋分批制：經決策服務與輪動卡驗證區間、批次、戰術緩衝與順延。"""

from __future__ import annotations

from dataclasses import replace
from datetime import time, timedelta
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from cogs.trading.push_engine_ch1 import Ch1DryRunPhases
from cogs.trading.push_engine_dry_run import _Tick
from database.cache import save_kv_cache
from database.core_rotation_state import load_latest_core_rotation
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    HyOasTier,
)
from market_analysis.mdd_guard import STATE_NORMAL, STATE_YELLOW
from market_analysis.push_engine.position_tiers import PositionTier, StockHolding
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_allocation import RegimeClose, format_allocation_target
from market_analysis.regime_profile import PROFILE_MODE_AUTO
from market_analysis.spx_flip_buffer import BufferResolution
from services import core_rotation_service as mod
from services import tactical_buffer_trigger_service as trigger
from services.tactical_buffer_trigger_service import TacticalTrigger

from tests.unit import test_core_rotation_service as base
from tests.unit.test_core_rotation_dispatch import (  # noqa: F401
    BOXX_CARD,
    UID as DISPATCH_UID,
    Env,
    env,
)
from tests.unit.test_push_engine_dry_run import WED, at, h  # noqa: F401

# 沿用決策服務與派發測試的假資料來源
src = base.src

_DEFERRED = "順延至次一正常交易日執行"
_PARK_HINT = "閒置資金優先停泊 SPY／QQQ 核心底倉"


def _book(boxx_pct: float, spy_pct: float = 30.0, qqq_pct: float = 30.0) -> Any:
    """NAV $100,000 的部位（占比為百分點）；價格 BOXX 100、SPY 500、QQQ 400。"""
    return base._snapshot(
        legs=base._legs(
            boxx=boxx_pct * 10, spy=spy_pct * 2, qqq=int(qqq_pct * 1000 / 400)
        )
    )


def _amount(decision: mod.CoreRotationDecision, symbol: str, side: str) -> float:
    price = {"BOXX": 100.0, "SPY": 500.0, "QQQ": 400.0}[symbol]
    return price * sum(
        shares
        for name, order_side, shares in base._orders(decision)
        if name == symbol and order_side == side
    )


async def _card(
    env: Env,  # noqa: F811
    decision: mod.CoreRotationDecision,
    *,
    close: time = time(16, 0),
    holiday: bool = False,
) -> None:
    env.decide.return_value = decision
    now = at(WED, 10, 2)
    tick = _Tick(
        now_et=now,
        trade_date=now.date(),
        session=SessionContext(True, time(9, 30), close),
    )
    tick.regime_decision = SimpleNamespace(  # type: ignore[assignment]
        regime=decision.regime,
        spx_buffer_pct=0.8,
        unlock_aggressive_equity=False,
        unlock_full_cc=False,
    )
    await env.phase.run(
        tick,
        in_execution_window=True,
        in_regular_session=True,
        is_low_volume_holiday=holiday,
    )


# ---------------------------------------------------------------------------
# 分批與順延
# ---------------------------------------------------------------------------


async def test_conservative_batch_range_from_boxx_35(src: base.Sources) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(35.0, 32.5, 32.5)
    decision = await base._decide("A", 0.75)
    assert decision.status == "READY" and decision.plan is not None
    assert decision.plan.batch_kind == "STANDARD"
    assert (
        decision.plan.convertible_usd,
        decision.plan.batch_min_usd,
        decision.plan.batch_usd,
    ) == pytest.approx((30_000.0, 9_900.0, 15_000.0))
    assert _amount(decision, "BOXX", "SELL") <= 15_000.0


@pytest.mark.parametrize(
    "close,holiday,deferred",
    [
        (time(16, 0), False, False),
        (time(13, 0), False, True),
        (time(16, 0), True, True),
    ],
)
async def test_half_day_defers_core_conversion_without_shares(
    src: base.Sources,
    env: Env,  # noqa: F811
    close: time,
    holiday: bool,
    deferred: bool,
) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(35.0, 32.5, 32.5)
    await _card(env, await base._decide("A", 0.75), close=close, holiday=holiday)
    text = env.text()
    assert (_DEFERRED in text) is deferred
    assert ("賣出 BOXX" in text) is not deferred
    assert ("買入 SPY" in text) is not deferred
    assert env.claim.await_count == (0 if deferred else 1)
    if not deferred:
        assert "分批轉入：建議範圍 9.9%–15.0% NAV（可轉 30.0%）" in text


async def test_deferral_card_leaves_day_open_for_regime_c_trim(
    src: base.Sources,
    env: Env,  # noqa: F811
) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(35.0, 32.5, 32.5)
    await _card(env, await base._decide("A", 0.75), close=time(13, 0))
    assert _DEFERRED in env.text()
    assert load_latest_core_rotation(DISPATCH_UID) is None
    assert env.claim.await_count == 0

    src.closes = base._closes("C")
    src.snapshot = _book(0.0, 50.0, 50.0)
    await _card(env, await base._decide("C"), close=time(13, 0))
    assert env.notify.await_count == 2
    assert "賣出 SPY" in env.text()
    keys = [call.kwargs["dedup_key"] for call in env.notify.await_args_list]
    assert len(set(keys)) == 2
    record = load_latest_core_rotation(DISPATCH_UID)
    assert record is not None and record.regime == "C"


@pytest.mark.parametrize("blocker", [None, "quota", "sweep_sent"])
async def test_stock_exit_step_is_not_gated_by_merged_sweep(
    src: base.Sources,
    env: Env,  # noqa: F811
    blocker: Optional[str],
) -> None:
    src.closes = base._closes("C")
    # 現金足以補到下限：唯一指令是併入的 BOXX 補買單
    src.snapshot = base._snapshot(
        cash=30_000.0, legs=base._legs(boxx=0, spy=70, qqq=87)
    )
    src.lots = (StockHolding("NVDA", PositionTier.TIER2_HTF_PROBE, 10.0, 5_000.0),)
    decision = await base._decide("C")
    assert base._orders(decision) == [("BOXX", "BUY", 300)]
    if blocker == "quota":
        env.claim.return_value = False
    elif blocker == "sweep_sent":
        await save_kv_cache(BOXX_CARD, True)

    await _card(env, decision)
    text = env.text()
    assert "① 出清個股約 $5,000" in text
    assert ("買入 BOXX 300 股" in text) is (blocker is None)
    assert ("本卡不附下單股數" in text) is (blocker is not None)
    record = load_latest_core_rotation(DISPATCH_UID)
    assert record is not None and record.status == "SENT"
    plan = mod.parse_plan_json(record.plan_json)
    assert plan is not None
    assert plan.orders == (set() if blocker else {("BOXX", "BUY")})


# ---------------------------------------------------------------------------
# 進場路徑與輪動卡的區間一致
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "vts,panel,zone",
    [
        (0.9, None, "AGGRESSIVE"),
        (None, None, "CONSERVATIVE"),
        # 跨面板最小緩衝低於呼叫端傳入值
        (0.9, 0.3, "HALF"),
    ],
)
async def test_channel1_loader_resolves_same_zone(
    src: base.Sources,
    vts: Optional[float],
    panel: Optional[float],
    zone: str,
) -> None:
    src.closes = base._closes("A")
    src.profile = (PROFILE_MODE_AUTO, base._profile("AGGRESSIVE"), True)
    buffer = (
        None
        if panel is None
        else BufferResolution(panel, True, (("GEX 快照", panel),), "MIN")
    )
    src.inputs = None if vts is None else SimpleNamespace(vts_ratio=vts, buffer=buffer)
    tick = SimpleNamespace(
        regime_decision=SimpleNamespace(regime="A", spx_buffer_pct=1.5),
        now_et=base.NOW,
    )
    market = await Ch1DryRunPhases._market_context(
        SimpleNamespace(_market=None),  # type: ignore[arg-type]
        tick,  # type: ignore[arg-type]
    )
    entry = await mod.resolve_user_allocation(base.UID, market=market)
    assert entry.target is not None and entry.target.zone == zone

    # 輪動卡路徑：同一份即時輸入、緩衝取跨面板有效值
    card_market = await mod.load_rotation_market_context(
        live_regime="A",
        spx_buffer_pct=1.5 if panel is None else panel,
        now=base.NOW,
    )
    rotation = await mod.resolve_user_allocation(
        base.UID, market=replace(card_market, vts_ratio=vts)
    )
    assert rotation.target_key == entry.target_key


async def test_half_day_does_not_defer_regime_c_trim(
    src: base.Sources,
    env: Env,  # noqa: F811
) -> None:
    src.closes = base._closes("C")
    src.snapshot = _book(0.0, 50.0, 50.0)
    await _card(env, await base._decide("C"), close=time(13, 0))
    text = env.text()
    assert "賣出 SPY" in text and _DEFERRED not in text


async def test_half_zone_never_sells_core(src: base.Sources) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(5.0, 47.5, 47.6)
    decision = await base._decide("A", 0.30)
    assert decision.target is not None and decision.target.zone == "HALF"
    assert not [o for o in base._orders(decision) if o[1] == "SELL"]


@pytest.mark.parametrize("boxx", [25.0, 30.0])
@pytest.mark.parametrize("buffer,zone", [(-0.20, "ALERT"), (0.30, "HALF")])
async def test_alert_and_half_hold_up_to_thirty(
    src: base.Sources, buffer: float, zone: str, boxx: float
) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(boxx)
    decision = await base._decide("A", buffer)
    assert decision.target is not None and decision.target.zone == zone
    assert decision.target.boxx_upper == pytest.approx(0.25)
    assert base._orders(decision) == []


@pytest.mark.parametrize("buffer,zone", [(-0.20, "ALERT"), (0.30, "HALF")])
async def test_dedrag_above_thirty(src: base.Sources, buffer: float, zone: str) -> None:
    src.closes = base._closes("A")
    src.snapshot = _book(35.0)
    decision = await base._decide("A", buffer)
    assert decision.target is not None and decision.target.zone == zone
    assert decision.plan is not None and decision.plan.batch_kind == "DEDRAG"
    convertible = decision.plan.convertible_usd
    assert convertible == pytest.approx(10_000.0)
    sold = _amount(decision, "BOXX", "SELL")
    assert 0 < sold <= convertible / 3
    spy = _amount(decision, "SPY", "BUY")
    qqq = _amount(decision, "QQQ", "BUY")
    assert spy > 0 and qqq > 0
    assert abs(spy - qqq) <= 500.0
    assert _amount(decision, "SPY", "SELL") == _amount(decision, "QQQ", "SELL") == 0


# ---------------------------------------------------------------------------
# 體制 B 與戰術緩衝
# ---------------------------------------------------------------------------


def _macro(
    monkeypatch: pytest.MonkeyPatch,
    us10y: Optional[float] = 4.0,
    prob_hike: float = 10.0,
) -> None:
    """經由真實觸發服務：只替換其資料來源。"""
    monkeypatch.setattr(mod, "load_tactical_trigger", trigger.load_tactical_trigger)
    monkeypatch.setattr(trigger, "get_kv_cache_fresh", lambda *a: us10y)
    monkeypatch.setattr(
        trigger.calendar_service,
        "get_latest_fedwatch_info",
        lambda: (50.0, False, {"prob_hike": prob_hike}, False),
    )
    monkeypatch.setattr(trigger, "get_macro_month_status", lambda key: "OK")
    monkeypatch.setattr(trigger, "read_macro_events_between", lambda *a: [])


@pytest.mark.parametrize(
    "us10y,prob_hike,switch,floor,upper",
    [
        (4.0, 10.0, False, 0.0, 0.0),
        (5.0, 10.0, True, 0.15, 0.25),
        (4.0, 75.0, True, 0.15, 0.25),
        (5.0, 10.0, False, 0.0, 0.0),
        (4.99, 10.0, True, 0.0, 0.0),
        # US10Y 過期（讀不到新鮮值）
        (None, 10.0, True, 0.0, 0.0),
    ],
)
async def test_regime_b_tactical_buffer_conditions(
    src: base.Sources,
    monkeypatch: pytest.MonkeyPatch,
    us10y: Optional[float],
    prob_hike: float,
    switch: bool,
    floor: float,
    upper: float,
) -> None:
    _macro(monkeypatch, us10y, prob_hike)
    src.tactical = switch
    decision = await base._decide("B")
    assert decision.target is not None
    assert (decision.target.boxx_floor, decision.target.boxx_upper) == pytest.approx(
        (floor, upper)
    )
    waiting = "戰術緩衝已開啟，宏觀條件未成立"
    assert any(r.startswith(waiting) for r in decision.reasons) is (
        switch and floor == 0.0
    )


@pytest.mark.parametrize("tier", [TIER_CAUTION, TIER_REDUCE])
async def test_non_regression_regime_b_hy_oas_yellow_orange(
    src: base.Sources, tier: HyOasTier
) -> None:
    src.hy = (replace(base._hy_state(), effective_tier=tier), True)
    src.tactical = True
    src.snapshot = _book(0.0, 50.0, 50.0)
    decision = await base._decide("B")
    target = decision.target
    assert target is not None
    assert (target.boxx_floor, target.boxx_upper) == pytest.approx((0.20, 0.20))
    assert format_allocation_target(target.zone, target) == (
        "核心上限 80%（SPY 40% / QQQ 40%）+ BOXX 20%"
    )
    assert _amount(decision, "SPY", "SELL") == pytest.approx(10_000.0)
    assert _amount(decision, "QQQ", "SELL") == pytest.approx(10_000.0)


async def test_regime_b_normal_deploys_all_to_core(src: base.Sources) -> None:
    src.hy = (replace(base._hy_state(), effective_tier=TIER_NORMAL), True)
    decision = await base._decide("B")
    assert decision.target is not None and decision.target.boxx_upper == 0.0


async def test_tier1_eve_only_reminds(src: base.Sources) -> None:
    src.tactical = False
    quiet = await base._decide("B")
    src.trigger = TacticalTrigger(True, (), (), "CPI")
    eve = await base._decide("B")
    assert base._orders(eve) == base._orders(quiet)
    assert any("重大總經事件前夕（CPI）" in hint for hint in eve.hints)
    assert not any("重大總經事件前夕" in hint for hint in quiet.hints)


# ---------------------------------------------------------------------------
# 去拖累提示
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "live,buffer,boxx,mdd,hinted",
    [
        ("B", 0.8, 40.0, STATE_NORMAL, True),
        ("B", 0.8, 5.0, STATE_NORMAL, False),
        ("C", 0.8, 40.0, STATE_NORMAL, False),
        # MDD 黃燈暫停買核心
        ("B", 0.8, 40.0, STATE_YELLOW, False),
        # 縮半區上限 25%
        ("A", 0.3, 20.0, STATE_NORMAL, False),
        ("A", 0.3, 35.0, STATE_NORMAL, True),
    ],
)
async def test_park_core_hint(
    src: base.Sources,
    live: str,
    buffer: float,
    boxx: float,
    mdd: str,
    hinted: bool,
) -> None:
    src.closes = base._closes(live)
    src.snapshot = _book(boxx)
    src.mdd = mdd
    decision = await base._decide(live, buffer)
    assert any(_PARK_HINT in hint for hint in decision.hints) is hinted


# ---------------------------------------------------------------------------
# 收盤狀態
# ---------------------------------------------------------------------------


def _row(offset: int, regime: str, buffer: float) -> RegimeClose:
    day = base.LATEST - timedelta(days=offset)
    return RegimeClose(day, regime, buffer, 15.0, 0.9, None)  # type: ignore[arg-type]


async def test_single_deep_close_turns_b_same_evening(src: base.Sources) -> None:
    src.closes = [_row(1, "A", 0.8), _row(0, "A", 0.8)]
    before = await base._decide("A", 0.8)
    assert before.target is not None and before.target.zone == "CONSERVATIVE"
    src.closes = [_row(1, "A", 0.8), _row(0, "B", -0.5)]
    after = await base._decide("A", 0.8)
    assert after.target is not None and after.target.zone == "B"


async def test_stale_state_takes_no_action_but_intraday_c_acts(
    src: base.Sources,
) -> None:
    src.closes = [_row(2, "A", 0.8), _row(1, "A", 0.8)]
    src.snapshot = _book(0.0, 50.0, 50.0)
    stale = await base._decide("A", 0.8)
    assert stale.status == "INSUFFICIENT_DATA" and stale.plan is None
    crash = await base._decide("C", None)
    assert crash.target is not None and crash.target.zone == "C"
    assert _amount(crash, "SPY", "SELL") > 0


async def test_unreadable_state_blocks_all_but_intraday_c(
    src: base.Sources,
) -> None:
    src.closes = RuntimeError("boom")
    src.snapshot = _book(0.0, 50.0, 50.0)
    blocked = await base._decide("A", 0.8)
    assert blocked.status == "INSUFFICIENT_DATA" and blocked.plan is None
    crash = await base._decide("C", None)
    assert crash.status == "READY"
    assert _amount(crash, "SPY", "SELL") > 0
