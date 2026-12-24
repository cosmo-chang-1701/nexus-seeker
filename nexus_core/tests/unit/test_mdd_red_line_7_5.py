"""MDD 設計上限 10.0%：黃燈 -6.5%／紅燈 -9.0% 門檻與單一來源、顯示文字。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Optional

import pytest

from cogs.embed_builders.alert_embeds.mdd_alerts import create_mdd_red_embed
from market_analysis import mdd_guard as g
from market_analysis.push_engine import router

T = date(2026, 12, 1)


def weekday(d: date) -> bool:
    return d.weekday() < 5


def reading(dd: float) -> g.DrawdownReading:
    return g.DrawdownReading("2026-12-01", dd, 1.0, 1.0 + dd, 100_000.0, 2, False)


def ev(prev: g.MddState, dd: float, day: date = T, eod: bool = True) -> g.MddTransition:
    return g.evaluate_mdd(prev, reading(dd), day, eod=eod, is_trading_day=weekday)


def _expired_red_yellow() -> g.MddState:
    """紅燈期滿後的 YELLOW、red_armed=False 狀態。"""
    red = ev(g.INITIAL_MDD_STATE, -0.09).state
    released = ev(red, -0.092, date(2026, 12, 7))
    assert released.state.state == g.STATE_YELLOW
    assert released.state.red_armed is False
    return released.state


def test_constants_and_single_source() -> None:
    assert g.MDD_YELLOW_DD == -0.065
    assert g.MDD_RED_DD == -0.09
    assert router.CH4_MDD_CLOSE_THRESHOLD == g.MDD_YELLOW_DD
    assert router.CH4_MDD_RED_THRESHOLD == g.MDD_RED_DD


def test_state_machine_boundaries() -> None:
    assert ev(g.INITIAL_MDD_STATE, -0.0649).state.state == g.STATE_NORMAL
    assert ev(g.INITIAL_MDD_STATE, -0.065).state.state == g.STATE_YELLOW
    # 容差內視為觸及門檻，容差外不算
    within = -0.065 + g.MDD_EPS / 2
    assert ev(g.INITIAL_MDD_STATE, within).state.state == g.STATE_YELLOW
    assert ev(g.INITIAL_MDD_STATE, -0.065 + 1e-6).state.state == g.STATE_NORMAL
    assert ev(g.INITIAL_MDD_STATE, -0.0899).state.state == g.STATE_YELLOW
    assert ev(g.INITIAL_MDD_STATE, -0.09).state.state == g.STATE_RED


def test_old_yellow_zone_stays_normal() -> None:
    assert ev(g.INITIAL_MDD_STATE, -0.06).state.state == g.STATE_NORMAL


def test_rearm_line_equals_red_threshold() -> None:
    state = _expired_red_yellow()
    day = date(2026, 12, 8)
    assert ev(state, -0.092, day).state.red_armed is False
    assert ev(state, -0.089, day).state.red_armed is True
    # 盤中絕不武裝
    assert ev(state, -0.089, day, eod=False).state.red_armed is False


@pytest.mark.parametrize(
    "dd,blocked",
    [(-0.05, False), (-0.0649, False), (-0.065, True), (-0.09, True)],
)
def test_ch4_blocks_at_new_yellow_threshold(dd: float, blocked: bool) -> None:
    mdd_level: Optional[str] = "NORMAL"
    assert router._mdd_blocks_ch4(dd, mdd_level) is blocked


def test_report_field_text_uses_new_thresholds() -> None:
    value = g.format_mdd_report_field(
        g.MddView(g.STATE_NORMAL, g.STATE_NORMAL, True, None, 0, None),
        reading(-0.0213),
    )[1]
    assert "距 -6.5% 黃燈安全空間" in value
    assert "距 -9.0% 紅燈安全空間" in value
    assert "-5.0%" not in value
    assert "-6.8%" not in value


def test_red_embed_text_contains_new_rearm_line() -> None:
    embed = create_mdd_red_embed(
        reading(-0.09), date(2026, 12, 4), [], ("🛡️ 30D 滾動回撤守門", "值", False)
    )
    text = embed.description or ""
    assert "紅燈須待 30D 回撤回升至 -9.0% 以上才重新武裝。" in text
    assert "-6.8%" not in text


@pytest.mark.parametrize(
    "dd,state",
    [
        (-0.0649, g.STATE_NORMAL),
        (-0.065, g.STATE_YELLOW),
        (-0.0899, g.STATE_YELLOW),
        (-0.09, g.STATE_RED),
    ],
)
def test_conservative_guard_boundaries(dd: float, state: str) -> None:
    assert ev(g.INITIAL_MDD_STATE, dd).state.state == state


@pytest.mark.parametrize("dd,liquidate", [(-0.0649, False), (-0.065, True)])
def test_ch4_force_liquidate_boundary(dd: float, liquidate: bool) -> None:
    decision = router.route_regime(505.0, 500.0, 15.0, 0.9, False)
    assert decision.regime == "A"
    result, _ = router.is_channel4_force_liquidate(
        decision, rolling_30d_mdd=dd, mdd_level="NORMAL"
    )
    assert result is liquidate


def test_previous_lines_no_longer_trigger() -> None:
    assert ev(g.INITIAL_MDD_STATE, -0.05).state.state == g.STATE_NORMAL
    assert ev(g.INITIAL_MDD_STATE, -0.068).state.state == g.STATE_YELLOW


def test_stored_yellow_stays_yellow_above_new_line() -> None:
    stored = replace(g.INITIAL_MDD_STATE, state=g.STATE_YELLOW)
    after = ev(stored, -0.055)
    assert after.state.state == g.STATE_YELLOW
    assert after.events == ()
