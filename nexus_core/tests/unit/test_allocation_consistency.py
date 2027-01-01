"""配置一致性：輪動決策、進場籌資、晨報欄位、偏離靜音與 HY 旗標須指向同一目標。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock

import pytest
from cogs.analyst_agent import AnalystAgent
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    format_hy_oas_action_flags,
)
from market_analysis.regime_allocation import AllocationTarget, EntryFundingPlan
from market_analysis.regime_profile import PROFILE_MODE_AUTO
from services import allocation_drift_service as drift
from services import core_rotation_service as mod
from tests.unit.test_core_rotation_service import (
    NOW,
    UID,
    Sources,
    _closes,
    _core,
    _hy_state,
    _legs,
    _profile,
    _snapshot,
    _ts,
    src,
)

__all__ = ["src"]

_ROOT = Path(__file__).resolve().parents[2]
_FLOOR_TEXT = re.compile(r"BOXX (?:≥ )?(\d+)%")


@dataclass(frozen=True)
class Scenario:
    closes: str
    live: str
    floor: float
    direction: str  # 核心（SPY／QQQ）指令方向：BUY／SELL／NONE
    buffer: float = 0.8
    aggressive: bool = False
    tier: HyOasTier = TIER_NORMAL
    tactical: bool = False
    holds_core: bool = False


SCENARIOS = {
    "a_conservative": Scenario("A", "A", 0.0, "BUY"),
    "a_aggressive": Scenario("A", "A", 0.0, "BUY", buffer=1.5, aggressive=True),
    "b": Scenario("B", "B", 0.0, "BUY"),
    "c": Scenario("C", "C", 0.30, "SELL", holds_core=True),
    "hy_orange": Scenario("B", "B", 0.20, "BUY", tier=TIER_REDUCE),
    "hy_red": Scenario("B", "B", 0.40, "SELL", tier=TIER_SYSTEMIC, holds_core=True),
    "tactical_buffer": Scenario("B", "B", 0.15, "BUY", tactical=True),
    "a_to_b_pending": Scenario("A", "B", 0.15, "NONE", buffer=-0.5, holds_core=True),
}


def _arrange(src: Sources, s: Scenario) -> None:
    src.closes = _closes(s.closes)
    src.hy = (replace(_hy_state(), effective_tier=s.tier), True)
    src.tactical = s.tactical
    if s.aggressive:
        src.profile = (PROFILE_MODE_AUTO, _profile("AGGRESSIVE"), True)
    if s.holds_core:
        src.snapshot = _snapshot(legs=_legs(boxx=0, spy=100, qqq=125))


async def _market(s: Scenario) -> mod.RotationMarketContext:
    market = await mod.load_rotation_market_context(
        live_regime=s.live,  # type: ignore[arg-type]
        spx_buffer_pct=s.buffer,
        now=NOW,
    )
    return replace(market, vts_ratio=0.9)


async def _decide(market: mod.RotationMarketContext) -> mod.CoreRotationDecision:
    return await mod.decide_core_rotation(None, UID, market=market, clock=lambda: NOW)


async def _fund(
    monkeypatch: pytest.MonkeyPatch,
    src: Sources,
    market: mod.RotationMarketContext,
    buy_usd: float,
) -> tuple[EntryFundingPlan, Optional[AllocationTarget]]:
    seen: list[AllocationTarget] = []
    real = mod.plan_entry_funding

    def _spy(target: AllocationTarget, **kwargs: Any) -> EntryFundingPlan:
        seen.append(target)
        return real(target, **kwargs)

    monkeypatch.setattr(mod, "plan_entry_funding", _spy)
    allocation = await mod.resolve_user_allocation(UID, market=market)
    plan = mod.fund_entry(allocation, src.snapshot, buy_usd, now_ts=_ts())
    monkeypatch.setattr(mod, "plan_entry_funding", real)
    return plan, seen[0] if seen else None


async def _briefing(
    monkeypatch: pytest.MonkeyPatch, market: mod.RotationMarketContext
) -> str:
    monkeypatch.setattr(mod, "load_live_market_context", AsyncMock(return_value=market))
    agent = AnalystAgent.__new__(AnalystAgent)
    return "\n".join(await agent._build_shared_target_lines(UID))


async def _muted(
    monkeypatch: pytest.MonkeyPatch,
    market: mod.RotationMarketContext,
    equity_target_pct: float,
) -> bool:
    monkeypatch.setattr(drift, "filter_scanner_users", AsyncMock(return_value=[UID]))
    once = drift._MarketOnce()
    once._context = market
    return await drift._conflicts_with_allocation(UID, equity_target_pct, once)


@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_all_consumers_share_floor_and_direction(
    src: Sources, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    s = SCENARIOS[name]
    _arrange(src, s)
    market = await _market(s)

    decision = await _decide(market)
    if s.direction == "NONE":
        assert decision.plan is None and decision.status == "HOLD"
    else:
        assert decision.target is not None
        assert decision.target.boxx_floor == pytest.approx(s.floor)
        assert (_core(decision, "BUY") > 0) is (s.direction == "BUY")
        assert (_core(decision, "SELL") > 0) is (s.direction == "SELL")

    _, funded = await _fund(monkeypatch, src, market, 1_000.0)
    assert funded is not None
    assert funded.boxx_floor == pytest.approx(s.floor)
    if decision.target is not None:
        assert funded == decision.target
    else:
        assert funded.allow_core_sell is False

    text = await _briefing(monkeypatch, market)
    match = _FLOOR_TEXT.search(text)
    assert match is not None, text
    assert int(match.group(1)) == round(s.floor * 100)
    assert ("出清" in text) is funded.stock_first
    assert ("暫停買進" in text) is (
        not funded.allow_core_buy and not funded.stock_first
    )

    equity = (1.0 - s.floor) * 100.0
    assert await _muted(monkeypatch, market, equity) is False
    below = (1.0 - funded.boxx_upper) * 100.0 - 10.0
    assert await _muted(monkeypatch, market, below) is True

    flags = "／".join(format_hy_oas_action_flags(src.hy[0]))
    flag_floor = _FLOOR_TEXT.search(flags)
    if s.tier == TIER_NORMAL:
        assert flag_floor is None
    else:
        assert flag_floor is not None
        assert int(flag_floor.group(1)) == round(s.floor * 100)
        assert ("暫停買進" in flags) is (s.tier == TIER_SYSTEMIC)


async def test_pending_a_to_b_never_sells_core(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = SCENARIOS["a_to_b_pending"]
    _arrange(src, s)
    market = await _market(s)

    decision = await _decide(market)
    assert decision.plan is None and decision.sweep is None

    # 只持有核心、無現金與 BOXX：進場也不得賣核心籌資
    plan, _ = await _fund(monkeypatch, src, market, 20_000.0)
    assert not plan.ok
    assert not any(o.symbol in ("SPY", "QQQ") for o in plan.sells)


async def test_unknown_input_gives_no_advice_anywhere(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = SCENARIOS["b"]
    _arrange(src, s)
    src.hy = (HY_OAS_UNAVAILABLE_STATE, False)
    market = await _market(s)

    decision = await _decide(market)
    assert decision.status == "INSUFFICIENT_DATA" and decision.plan is None
    plan, funded = await _fund(monkeypatch, src, market, 1_000.0)
    assert not plan.ok and not plan.sells and funded is None
    text = await _briefing(monkeypatch, market)
    assert "配置目標：資料不足" in text
    assert _FLOOR_TEXT.search(text) is None
    assert await _muted(monkeypatch, market, 100.0) is True
    assert format_hy_oas_action_flags(HY_OAS_UNAVAILABLE_STATE) == ()


def _production_sources() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in _ROOT.rglob("*.py"):
        parts = path.relative_to(_ROOT).parts
        if parts[0] == "tests" or any(p.startswith(".") for p in parts):
            continue
        if parts[:2] == ("database", "migrations"):
            continue
        found.append(("/".join(parts), path.read_text(encoding="utf-8")))
    assert found
    return found


_LEGACY_NAMES = (
    "CoreParkingPlan",
    "CoreRotationAdvice",
    "_is_confirmed_regime_a_for_parking",
    "compute_core_parking_plan",
    "evaluate_core_rotation",
    "boxx_after_buy_pct",
    "SAFETY_RED_LINE_USD",
    "BOXX_MIN_NAV_PCT",
    "REGIME_B_BOXX_MIN_NAV_PCT",
    "REGIME_B_WITH_CH4_BOXX_MIN_PCT",
    "BoxxSweep",
    "compute_boxx_sweep",
    "BOXX_SWEEP_MIN_EXCESS",
    "boxx_shares_to_fund",
    "ch1_boxx_min_nav_pct",
    "regime_b_boxx_min_nav_pct",
    "CAUTION_CORE_INDEX_CAP_BAND_PCT",
    "CAUTION_CORE_INDEX_MAX_PCT",
    "REDUCE_BOXX_MIN_REGIME_A_PCT",
    "REDUCE_BOXX_MIN_REGIME_B_PCT",
    "SYSTEMIC_NON_BOXX_CAP_BAND_PCT",
    "SYSTEMIC_NON_BOXX_MAX_PCT",
    "core_index_max_pct",
    "core_index_cap_band_pct",
    "boxx_min_regime_a_pct",
    "boxx_min_regime_b_pct",
    "non_boxx_max_exposure_pct",
    "non_boxx_cap_band_pct",
    "SAFETY_PAYOUT_BASE",
    "SAFETY_PAYOUT_EVENT_WEEK",
    "SAFETY_PAYOUT_LIQUIDITY_STRESS",
    "RRP_CHANGE_30D_STRESS_PCT",
    "get_safety_payout_threshold",
    "_load_red_line",
)


def test_no_legacy_allocation_names_in_production_code() -> None:
    pattern = re.compile(r"\b(" + "|".join(_LEGACY_NAMES) + r")\b")
    hits = {
        (name, m) for name, text in _production_sources() for m in pattern.findall(text)
    }
    assert hits == set()


def test_no_red_line_text_in_user_output() -> None:
    hits = [
        name
        for name, text in _production_sources()
        if "安全提領紅線" in text or "payout_threshold" in text
    ]
    assert hits == []
