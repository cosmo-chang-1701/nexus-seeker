"""MDD 紅線 7.5%：黃燈 -5.0%／紅燈 -6.8% 門檻與單一來源、顯示文字。"""

from __future__ import annotations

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
    red = ev(g.INITIAL_MDD_STATE, -0.068).state
    released = ev(red, -0.069, date(2026, 12, 7))
    assert released.state.state == g.STATE_YELLOW
    assert released.state.red_armed is False
    return released.state


def test_constants_and_single_source() -> None:
    assert g.MDD_YELLOW_DD == -0.05
    assert g.MDD_RED_DD == -0.068
    assert router.CH4_MDD_CLOSE_THRESHOLD == g.MDD_YELLOW_DD
    assert router.CH4_MDD_RED_THRESHOLD == g.MDD_RED_DD


def test_state_machine_boundaries() -> None:
    assert ev(g.INITIAL_MDD_STATE, -0.0499).state.state == g.STATE_NORMAL
    assert ev(g.INITIAL_MDD_STATE, -0.05).state.state == g.STATE_YELLOW
    # 容差內視為觸及門檻，容差外不算
    within = -0.05 + g.MDD_EPS / 2
    assert ev(g.INITIAL_MDD_STATE, within).state.state == g.STATE_YELLOW
    assert ev(g.INITIAL_MDD_STATE, -0.05 + 1e-6).state.state == g.STATE_NORMAL
    assert ev(g.INITIAL_MDD_STATE, -0.0679).state.state == g.STATE_YELLOW
    assert ev(g.INITIAL_MDD_STATE, -0.068).state.state == g.STATE_RED


def test_old_yellow_zone_stays_normal() -> None:
    assert ev(g.INITIAL_MDD_STATE, -0.04).state.state == g.STATE_NORMAL


def test_rearm_line_equals_red_threshold() -> None:
    state = _expired_red_yellow()
    day = date(2026, 12, 8)
    assert ev(state, -0.069, day).state.red_armed is False
    assert ev(state, -0.067, day).state.red_armed is True
    # 盤中絕不武裝
    assert ev(state, -0.067, day, eod=False).state.red_armed is False


@pytest.mark.parametrize(
    "dd,blocked",
    [(-0.04, False), (-0.0499, False), (-0.05, True), (-0.068, True)],
)
def test_ch4_blocks_at_new_yellow_threshold(dd: float, blocked: bool) -> None:
    mdd_level: Optional[str] = "NORMAL"
    assert router._mdd_blocks_ch4(dd, mdd_level) is blocked


def test_report_field_text_uses_new_thresholds() -> None:
    value = g.format_mdd_report_field(
        g.MddView(g.STATE_NORMAL, g.STATE_NORMAL, True, None, 0, None),
        reading(-0.0213),
    )[1]
    assert "距 -5.0% 黃燈安全空間" in value
    assert "距 -6.8% 紅燈安全空間" in value
    assert "-3.5%" not in value
    assert "-4.8%" not in value


def test_red_embed_text_contains_new_rearm_line() -> None:
    embed = create_mdd_red_embed(
        reading(-0.068), date(2026, 12, 4), [], ("🛡️ 30D 滾動回撤守門", "值", False)
    )
    text = embed.description or ""
    assert "紅燈須待 30D 回撤回升至 -6.8% 以上才重新武裝。" in text
    assert "-4.8%" not in text
