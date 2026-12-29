"""浮盈加碼閘門純函式測試。"""

from __future__ import annotations

import math
from dataclasses import fields, replace
from datetime import date
from typing import Any, Optional

import pytest

from market_analysis.push_engine.pyramid_gate import (
    REASON_TIER2_UPGRADE_CHECK,
    AddOnCard,
    AddOnGate,
    AddOnInputs,
    breakeven_stop_price,
    evaluate_add_on_gate,
    is_max_positive_support,
    resolve_original_wall,
)

TODAY = date(2026, 12, 16)
YESTERDAY = date(2026, 12, 15)

BASE = AddOnInputs(
    channel="CH1",
    stage=1,
    position_tier="TIER1_ATTACK",
    first_card_stage=1,
    first_card_stop=96.0,
    first_card_shares=30,
    first_card_entry_price=100.0,
    add_on_cards=(),
    pending_add_on_card=False,
    trade_date=TODAY,
    held_qty=30,
    tracked_qty=30,
    avg_cost=100.0,
    spot=104.0,
    atr_1d=5.0,
    registered_stop=100.20,
    mdd_level="NORMAL",
    d_momentum=1.0,
    d3_momentum=1.0,
    m65_close=104.0,
    m65_ema8=103.0,
    session_vwap=103.0,
)


def _card(
    shares: float = 35,
    price: float = 100.0,
    sent: Optional[date] = YESTERDAY,
    card_id: int = 1,
) -> AddOnCard:
    return AddOnCard(2, shares, price, sent, card_id)


STAGE2 = replace(BASE, stage=2, held_qty=65, tracked_qty=65, add_on_cards=(_card(),))


def _gate(base: AddOnInputs = BASE, /, **changes: Any) -> AddOnGate:
    return evaluate_add_on_gate(replace(base, **changes))


def test_base_case_allowed_at_exactly_one_r() -> None:
    assert _gate() == AddOnGate(True, False, ())


def test_below_one_r_needs_atr() -> None:
    refused = _gate(spot=103.99)
    assert not refused.allowed and not refused.breakeven_ready
    assert _gate(spot=103.99, atr_1d=3.99).allowed


@pytest.mark.parametrize("stop", [100.19, None, float("nan")])
def test_low_or_missing_stop_is_breakeven_ready(stop: Optional[float]) -> None:
    got = _gate(registered_stop=stop)
    assert not got.allowed and got.breakeven_ready and got.reasons


@pytest.mark.parametrize("stop", [104.0, 103.90, 102.97, 105.0])
def test_stop_too_close_to_spot(stop: float) -> None:
    got = _gate(registered_stop=stop)
    assert not got.allowed and not got.breakeven_ready


def test_stop_exactly_one_percent_below_spot_allowed() -> None:
    assert _gate(registered_stop=102.96).allowed


def test_breakeven_ready_ignores_mdd_momentum_and_pending_card() -> None:
    got = _gate(
        registered_stop=None,
        mdd_level="RED_LOCKOUT",
        d_momentum=-1.0,
        m65_close=None,
        pending_add_on_card=True,
    )
    assert got.breakeven_ready and not got.allowed
    assert len(got.reasons) == 5


def test_breakeven_ready_needs_spot_above_breakeven_price() -> None:
    got = _gate(registered_stop=None, spot=100.20, atr_1d=0.1)
    assert not got.breakeven_ready


def test_breakeven_ready_needs_one_percent_distance() -> None:
    # 保本價 100.20：現價 101.22 的 99% 為 100.2078，101.21 則不足 1%
    assert _gate(registered_stop=None, spot=101.22, atr_1d=0.5).breakeven_ready
    for spot in (100.50, 101.21):
        got = _gate(registered_stop=None, spot=spot, atr_1d=0.5)
        assert not got.breakeven_ready and not got.allowed


def test_held_above_first_card_refused() -> None:
    got = _gate(held_qty=31, tracked_qty=31)
    assert not got.allowed and got.reasons == ("持股數超過引擎出卡總股數",)
    assert not _gate(held_qty=31, tracked_qty=31, registered_stop=None).breakeven_ready


def test_held_must_match_tracked() -> None:
    assert not _gate(held_qty=29).allowed
    assert not _gate(held_qty=0, tracked_qty=0).allowed


def test_stage_two_batch_ceiling() -> None:
    assert evaluate_add_on_gate(STAGE2).allowed
    got = _gate(STAGE2, held_qty=66, tracked_qty=66)
    assert got.reasons == ("持股數超過引擎出卡總股數",)


def test_only_newest_stage_two_card_counts() -> None:
    older = _card(shares=100, sent=date(2026, 12, 10), card_id=9)
    cards = (_card(), older)
    assert _gate(STAGE2, add_on_cards=cards).allowed
    assert not _gate(STAGE2, add_on_cards=cards, held_qty=66, tracked_qty=66).allowed
    # 同日兩張以 id 較大者為準
    same_day = (_card(shares=100, card_id=1), _card(card_id=2))
    assert not _gate(STAGE2, add_on_cards=same_day, held_qty=66, tracked_qty=66).allowed


@pytest.mark.parametrize(
    "cards",
    [
        (),
        (_card(sent=None),),
        (_card(), _card(sent=None)),
        (AddOnCard(2, None, 100.0, YESTERDAY),),
        (AddOnCard(2, 35, None, YESTERDAY),),
    ],
)
def test_stage_two_incomplete_card_refused(cards: tuple[AddOnCard, ...]) -> None:
    assert not _gate(STAGE2, add_on_cards=cards).allowed
    assert not _gate(STAGE2, add_on_cards=cards, registered_stop=None).breakeven_ready


def test_stage_two_average_not_updated_refused() -> None:
    got = _gate(
        STAGE2,
        held_qty=68,
        tracked_qty=68,
        add_on_cards=(_card(shares=38, price=104.0),),
        spot=110.0,
        m65_close=110.0,
    )
    assert got.reasons == ("加碼後均價未更新或加碼未足額成交",)
    assert not got.breakeven_ready


def test_stage_two_card_sent_today_refused() -> None:
    got = _gate(STAGE2, add_on_cards=(_card(sent=TODAY),))
    assert got.reasons == ("第 2 段加碼卡非前一交易日以前送出",)


def test_stage_one_average_must_match_first_entry() -> None:
    assert _gate(first_card_entry_price=103.0).allowed
    got = _gate(first_card_entry_price=103.2)
    assert got.reasons == ("均價與首批進場價偏離超過 3%",)
    assert not _gate(first_card_entry_price=96.9).allowed


def test_first_stop_must_be_below_average() -> None:
    assert not _gate(first_card_stop=100.0).allowed


@pytest.mark.parametrize("name", [f.name for f in fields(AddOnInputs)])
def test_each_missing_input(name: str) -> None:
    got = _gate(**{name: None})
    assert got.allowed is (name in {"atr_1d", "session_vwap", "m65_ema8"})


@pytest.mark.parametrize("value", [math.nan, math.inf, True, 0.0, -1.0])
@pytest.mark.parametrize(
    "name",
    [
        "first_card_stop",
        "first_card_shares",
        "first_card_entry_price",
        "held_qty",
        "tracked_qty",
        "avg_cost",
        "spot",
        "registered_stop",
        "m65_close",
    ],
)
def test_invalid_numbers_refused(name: str, value: float) -> None:
    assert not _gate(**{name: value}).allowed


@pytest.mark.parametrize("value", [math.nan, math.inf, True, 0.0, -1.0])
@pytest.mark.parametrize("name", ["d_momentum", "d3_momentum"])
def test_momentum_must_be_positive_finite(name: str, value: float) -> None:
    assert not _gate(**{name: value}).allowed


def test_m65_close_below_both_references_refused() -> None:
    assert not _gate(m65_close=102.99).allowed
    assert _gate(m65_close=103.0, m65_ema8=200.0).allowed
    assert _gate(m65_close=103.0, session_vwap=200.0).allowed
    assert not _gate(session_vwap=None, m65_ema8=None).allowed


@pytest.mark.parametrize(
    "changes",
    [
        {"mdd_level": "YELLOW_COOLDOWN"},
        {"mdd_level": None},
        {"stage": 3},
        {"stage": True},
        {"channel": "CH4"},
        {"channel": "STAGE0"},
        {"channel": "RS_LEADER"},
        {"position_tier": "STAGE0_A"},
        {"first_card_stage": 2},
        {"pending_add_on_card": True},
    ],
)
def test_disqualifying_states(changes: dict[str, Any]) -> None:
    assert not _gate(**changes).allowed


def test_breakeven_stop_price_rounds_up() -> None:
    assert breakeven_stop_price(100.00) == 100.20
    assert breakeven_stop_price(100.02) == 100.23
    assert breakeven_stop_price(None) is None
    assert breakeven_stop_price(math.nan) is None
    assert breakeven_stop_price(0.0) is None


def test_resolve_original_wall() -> None:
    assert resolve_original_wall(103, 103) == 103
    assert resolve_original_wall(103, 105) == 105
    assert resolve_original_wall(103, 102.99) == 102.99
    assert resolve_original_wall(103, 99) is None
    assert resolve_original_wall(None, 105) is None
    assert resolve_original_wall(103, None) is None


def test_is_max_positive_support() -> None:
    profile = {"95": 1.0, "100": 5.0, "105": 9.0, "90": -20.0}
    assert is_max_positive_support(profile, 100.0, 104.0)
    assert not is_max_positive_support(profile, 95.0, 104.0)
    assert is_max_positive_support({95.0: 5.0, 100.0: 5.0}, 100.0, 104.0)
    assert not is_max_positive_support({95.0: 5.0, 100.0: 5.0}, 95.0, 104.0)
    assert not is_max_positive_support({"100": -1.0}, 100.0, 104.0)
    assert not is_max_positive_support({"100": math.nan, "95": 1.0}, 95.0, 104.0)
    assert not is_max_positive_support({"x": 1.0}, 95.0, 104.0)
    assert not is_max_positive_support({100.0: True}, 100.0, 104.0)
    assert not is_max_positive_support({True: 5.0, 100.0: 9.0}, 100.0, 104.0)
    assert not is_max_positive_support(None, 100.0, 104.0)
    assert not is_max_positive_support({}, 100.0, 104.0)
    assert not is_max_positive_support(profile, None, 104.0)
    assert not is_max_positive_support(profile, 100.0, None)


TIER2 = replace(BASE, position_tier="TIER2_HTF_PROBE")


def test_tier2_meeting_conditions_is_flagged_but_never_allowed() -> None:
    assert _gate(TIER2) == AddOnGate(False, False, (REASON_TIER2_UPGRADE_CHECK,), True)
    # Tier 1 不帶旗標
    assert not _gate().tier2_conditions_met


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"spot": 103.99},
        {"registered_stop": None},
        {"registered_stop": 100.19},
        {"mdd_level": "YELLOW_COOLDOWN"},
        {"d_momentum": -1.0},
        {"m65_close": None},
        {"pending_add_on_card": True},
        {"add_on_cards": None},
        {"stage": 3},
        {"channel": "CH4"},
    ],
)
def test_tier2_is_never_allowed(changes: dict[str, Any]) -> None:
    got = _gate(TIER2, **changes)
    assert not got.allowed
    assert REASON_TIER2_UPGRADE_CHECK in got.reasons
    assert got.tier2_conditions_met is (not changes)


@pytest.mark.parametrize("stop", [100.19, None])
def test_tier2_low_stop_is_breakeven_ready(stop: Optional[float]) -> None:
    got = _gate(TIER2, registered_stop=stop)
    assert got.breakeven_ready and not got.allowed and not got.tier2_conditions_met


@pytest.mark.parametrize("tier", ["STAGE0_A", "STAGE0_B", None])
def test_other_tiers_still_rejected(tier: Optional[str]) -> None:
    got = _gate(position_tier=tier, registered_stop=None)
    assert not got.breakeven_ready and not got.tier2_conditions_met
    assert "非 Tier 1 進攻部位" in got.reasons
