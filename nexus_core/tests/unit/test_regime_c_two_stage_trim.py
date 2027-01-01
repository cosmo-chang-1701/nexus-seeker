"""體制 C 固定 70/30 與兩段式減碼、逃生閥第 1 階恢復。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest
from cogs.trading import push_engine_core_rotation as card
from cogs.embed_builders.alert_embeds.escape_valve_alerts import (
    create_escape_valve_embed,
)
from market_analysis import regime_allocation as ra
from market_analysis.escape_valve import (
    COOLDOWN_DAYS_HY_OAS_RED,
    EVENT_ENTER_STAGE_1,
    INITIAL_ESCAPE_VALVE_STATE,
    STATUS_RECOVERY_STAGE_1,
    resolve_escape_valve_policy,
)
from market_analysis.hy_oas_throttle import (
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
    format_hy_oas_summary_lines,
)
from market_analysis.push_engine.exits_hedge_cc import HoldingView, dispatch_regime_c
from market_analysis.push_engine.position_tiers import PositionTier, StockHolding
from services import core_rotation_service as mod
from services.escape_valve_service import EscapeValveBlock

from tests.unit import test_core_rotation_service as base

# 沿用決策服務測試的假資料來源
src = base.src

NAV = 100_000.0
_TARGET_TEXT = "70% 核心（SPY 35% / QQQ 35%）+ BOXX 30%"
_VALVE_TEXT = "等比減碼核心 10%〔SPY 5% / QQQ 5%〕補至 BOXX ≥ 40%"
_FIRST_WINDOW = "限首輪限價窗執行"


def _target(**overrides: Any) -> ra.AllocationTarget:
    kwargs: dict[str, Any] = {
        "zone": "C",
        "tactical_buffer": False,
        "tactical_active": False,
        "hy_available": True,
        "hy_tier": "NORMAL",
        "hy_hysteresis_locked": False,
        "valve_known": True,
        "valve_blocked": False,
        "valve_boxx_floor": None,
        "valve_core_refill": False,
        "valve_from_fault": False,
    }
    kwargs.update(overrides)
    return ra.resolve_allocation_target(**kwargs)


def _trim(boxx: float, spy: float, qqq: float, stocks: float) -> ra.RegimeCPlan:
    """占比為百分點。"""
    result = ra.plan_regime_c_trim(
        NAV, boxx * 1000, spy * 1000, qqq * 1000, stocks * 1000
    )
    assert result is not None
    return result


def _plan(
    target: ra.AllocationTarget, boxx: float, spy: float, qqq: float
) -> dict[tuple[str, str], int]:
    """占比為百分點；三腿價格皆 100。"""
    result = ra.plan_core_rotation(
        target,
        nav=NAV,
        spendable_cash=0.0,
        boxx=ra.LegInput("BOXX", boxx * 10, 100.0, 0.0),
        spy=ra.LegInput("SPY", spy * 10, 100.0, 0.0),
        qqq=ra.LegInput("QQQ", qqq * 10, 100.0, 0.0),
    )
    assert result.ok
    return {(o.side, o.symbol): o.shares for o in result.orders}


def test_regime_c_fixed_allocation_70_30() -> None:
    target = _target()
    assert (target.boxx_floor, target.boxx_upper, target.hard_floor) == pytest.approx(
        (0.30, 0.30, 0.30)
    )
    assert 1 - target.boxx_floor == pytest.approx(ra.CORE_TARGET_REGIME_C)
    assert ra.CORE_TARGET_REGIME_C * ra.CORE_LEG_SPLIT == pytest.approx(0.35)
    assert ra.format_allocation_target("C", target) == _TARGET_TEXT


def test_regime_c_gap_fill_stocks_sufficient() -> None:
    result = _trim(5, 32.5, 32.5, 30)
    assert result.stock_exit_usd == 30_000
    assert (result.shortfall_usd, result.sell_spy_usd, result.sell_qqq_usd) == (0, 0, 0)
    assert result.top_up_core_usd == pytest.approx(5_000)
    assert result.steps[0].startswith("① 出清個股約 $30,000（占淨值 30.0%）")
    assert result.steps[1].startswith("② 減碼 SPY／QQQ：不需減碼")
    # 未入帳的個股款只顯示文字，不產生買單
    assert "未入帳前不產生買單" in result.steps[2]


def test_regime_c_gap_fill_proportional_core_trim() -> None:
    result = _trim(5, 42.5, 42.5, 10)
    assert result.shortfall_usd == pytest.approx(15_000)
    assert (result.sell_spy_usd, result.sell_qqq_usd) == pytest.approx((7_500, 7_500))
    assert result.top_up_core_usd == 0
    assert result.steps[0].startswith("① ")
    assert result.steps[1].startswith("② ") and _FIRST_WINDOW in result.steps[1]


def test_regime_c_shortfall_is_measured_against_thirty() -> None:
    assert _trim(3, 43.5, 43.5, 10).shortfall_usd == pytest.approx(17_000)


def test_regime_c_unequal_legs_end_equal() -> None:
    result = _trim(5, 50, 35, 10)
    assert result.sell_spy_usd == pytest.approx(15_000)
    assert result.sell_qqq_usd == 0
    assert 50_000 - result.sell_spy_usd == pytest.approx(35_000 - result.sell_qqq_usd)


def test_regime_c_escalate_to_escape_valve_stage2_trim() -> None:
    assert _plan(_target(), 30, 35, 35) == {}
    escalated = _target(valve_blocked=True, valve_boxx_floor=0.40)
    assert escalated.boxx_floor == pytest.approx(0.40)
    assert ra.format_allocation_target("C", escalated) == _VALVE_TEXT
    assert _plan(escalated, 30, 35, 35) == {
        ("SELL", "SPY"): 50,
        ("SELL", "QQQ"): 50,
        ("BUY", "BOXX"): 100,
    }


async def test_buy_and_hold_not_counted_in_stock_exit(src: base.Sources) -> None:
    src.closes = base._closes("C")
    src.snapshot = base._snapshot(legs=base._legs(boxx=50, spy=85, qqq=106))
    tier = PositionTier.TIER2_HTF_PROBE
    src.lots = (
        StockHolding("NVDA", tier, 10.0, 10_000.0),
        StockHolding("AMD", tier, 10.0, 20_000.0, buy_and_hold=True),
        StockHolding("TSLA", tier, 10.0, None),
    )
    decision = await base._decide("C")
    assert decision.regime_c is not None
    assert decision.regime_c.stock_exit_usd == pytest.approx(10_000)
    assert "個股估值未知，出清金額以 0 計：TSLA" in decision.reasons


async def test_escape_valve_stage1_recovery_to_70_30(src: base.Sources) -> None:
    src.valve = replace(INITIAL_ESCAPE_VALVE_STATE, status=STATUS_RECOVERY_STAGE_1)
    src.block = EscapeValveBlock("第 1 階", False)
    # BOXX 40%、SPY 30%、QQQ 30%
    src.snapshot = base._snapshot(legs=base._legs(boxx=400, spy=60, qqq=75))
    inside = await base._decide("B")
    target = inside.target
    assert target is not None
    assert (target.boxx_floor, target.boxx_upper) == pytest.approx((0.30, 0.30))
    assert ra.format_allocation_target(target.zone, target) == _TARGET_TEXT
    bought = {s: n for s, side, n in base._orders(inside) if side == "BUY"}
    assert bought == {"SPY": 10, "QQQ": 12}

    later: datetime = base.NOW.replace(hour=11, minute=0)
    src.snapshot = base._snapshot(
        legs=base._legs(boxx=400, spy=60, qqq=75, price_time=base._ts(later))
    )
    outside = await base._decide("B", now=later)
    assert not [o for o in base._orders(outside) if o[1] == "BUY" and o[0] != "BOXX"]


def test_telemetry_strings_no_legacy_regime_c_ranges() -> None:
    state = replace(
        INITIAL_ESCAPE_VALVE_STATE, status=STATUS_RECOVERY_STAGE_1, cooldown_days=3
    )
    stage1 = resolve_escape_valve_policy(
        state,
        spx_buffer=0.02,
        hy_tier="NORMAL",
        regime_requires_forced=False,
        in_first_limit_window=True,
    ).header_prefix
    assert stage1 is not None
    embed = create_escape_valve_embed(EVENT_ENTER_STAGE_1, stage1)
    hy = base._hy_state()
    card = dispatch_regime_c([HoldingView("NVDA", 50, 1.0, False)], False)
    texts = [
        ra.format_allocation_target("C", _target()),
        stage1,
        f"{embed.title}\n{embed.description}",
        "\n".join(card.lines),
        format_hy_oas_status_line(hy),
        "\n".join(format_hy_oas_summary_lines(hy)),
        "\n".join(format_hy_oas_action_flags(hy)),
        "\n".join(_trim(5, 42.5, 42.5, 10).steps),
    ]
    joined = "\n".join(texts)
    for legacy in ("60%–80%", "60-80%", "20%–40%", "20-40%", "60%-80%", "20%-40%"):
        assert legacy not in joined
    for part in ("SPY 35%", "QQQ 35%", "BOXX 30%"):
        assert part in texts[0] and part in stage1 and part in texts[3]


# ---------------------------------------------------------------------------
# 卡片步驟 ② 與實際指令一致
# ---------------------------------------------------------------------------


def _card_book(boxx: float, spy: float, qqq: float, locked: float = 0.0) -> Any:
    """股數；價格 BOXX 100、SPY 500、QQQ 400。"""
    return base._snapshot(legs=base._legs(boxx=boxx, spy=spy, qqq=qqq, locked=locked))


def _stocks(src: base.Sources, value: float) -> None:
    src.closes = base._closes("C")
    src.lots = (StockHolding("NVDA", PositionTier.TIER2_HTF_PROBE, 10.0, value),)


async def _step_two(src: base.Sources) -> tuple[str, mod.CoreRotationDecision]:
    decision = await base._decide("C")
    assert decision.status in ("READY", "CC_BLOCKED")
    assert decision.regime_c is not None and len(decision.regime_c.steps) >= 2
    return decision.regime_c.steps[1], decision


def _sold_usd(decision: mod.CoreRotationDecision) -> dict[str, float]:
    price = {"SPY": 500.0, "QQQ": 400.0}
    return {
        symbol: price[symbol] * shares
        for symbol, side, shares in base._orders(decision)
        if side == "SELL" and symbol in price
    }


@pytest.mark.parametrize("fault", [True, False])
async def test_step_two_gives_no_amount_when_core_sell_not_allowed(
    src: base.Sources, fault: bool
) -> None:
    _stocks(src, 5_000.0)
    src.snapshot = _card_book(0, 100, 125)
    # 故障重建的逃生閥：五日冷卻但不是由紅燈觸發
    src.valve = replace(
        INITIAL_ESCAPE_VALVE_STATE,
        status="ACTIVE_COOLDOWN",
        required_cooldown_days=COOLDOWN_DAYS_HY_OAS_RED,
        triggered_by_hy_oas_red=not fault,
    )
    src.block = EscapeValveBlock("冷卻", False)
    step, decision = await _step_two(src)
    assert ("約 $" in step) is not fault
    assert ("不允許賣出核心部位" in step) is fault
    assert bool(_sold_usd(decision)) is not fault


async def test_step_two_matches_short_leg_cap(src: base.Sources) -> None:
    _stocks(src, 5_000.0)
    src.snapshot = _card_book(0, -10, 250)
    step, decision = await _step_two(src)
    sold = _sold_usd(decision)
    # SPY 空頭：QQQ 至多承擔一半缺口
    assert sold == {"QQQ": pytest.approx(12_400.0)}
    assert step.endswith("：QQQ 約 $12,400")
    assert decision.regime_c is not None
    assert decision.regime_c.sell_qqq_usd == pytest.approx(sold["QQQ"])
    assert decision.regime_c.sell_spy_usd == 0


@pytest.mark.parametrize("boxx,sells", [(285, False), (250, True)])
async def test_step_two_below_minimum_action(
    src: base.Sources, boxx: float, sells: bool
) -> None:
    # 缺口 $500（低於最低行動金額 $1,000）對照 $4,000
    _stocks(src, 1_000.0)
    src.snapshot = _card_book(boxx, 70, 86)
    step, decision = await _step_two(src)
    assert bool(_sold_usd(decision)) is sells
    assert ("約 $" in step) is sells
    assert ("無可執行的核心賣單" in step) is not sells


async def test_step_two_fully_locked(src: base.Sources) -> None:
    _stocks(src, 5_000.0)
    src.snapshot = _card_book(0, 100, 125, locked=125)
    step, decision = await _step_two(src)
    assert "CC 鎖定" in step and "約 $" not in step
    assert _sold_usd(decision) == {}


# ---------------------------------------------------------------------------
# 個股報價共用時間預算
# ---------------------------------------------------------------------------


async def test_hanging_stock_quotes_do_not_block_core_trim(
    src: base.Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mod._STOCK_QUOTE_BUDGET_SECONDS * 2 < card.USER_TIMEOUT_SECONDS
    symbols = [f"AA{i}" for i in range(8)]
    tier = PositionTier.TIER2_HTF_PROBE

    async def _lots(user_id: int, price_of: Any) -> Any:
        lots = []
        for symbol in (*symbols, "NVDA"):
            price = await price_of(symbol)
            value = None if price is None else price * 10.0
            lots.append(StockHolding(symbol, tier, 10.0, value))
        return tuple(lots)

    async def _quote(symbol: str) -> Any:
        if symbol != "NVDA":
            await asyncio.sleep(30)
        return {"c": 100.0}

    monkeypatch.setattr(mod, "load_valued_lots", _lots)
    monkeypatch.setattr(mod.market_data_service, "get_quote", _quote)
    monkeypatch.setattr(mod, "_STOCK_QUOTE_BUDGET_SECONDS", 0.2)
    src.closes = base._closes("C")
    src.snapshot = _card_book(0, 100, 125)
    # 逐檔等待需 1.6 秒以上
    decision = await asyncio.wait_for(base._decide("C"), timeout=1.0)
    assert _sold_usd(decision)
    assert decision.regime_c is not None
    assert decision.regime_c.stock_exit_usd == pytest.approx(1_000.0)
    note = f"個股估值未知，出清金額以 0 計：{'、'.join(symbols)}"
    assert note in decision.reasons
