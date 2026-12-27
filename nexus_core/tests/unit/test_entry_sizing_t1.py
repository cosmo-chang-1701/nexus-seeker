"""單元測試：T+1 准入卡的部位三取小與日線停損接線。"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest

from market_analysis.hy_oas_throttle import TIER_CAUTION, HyOasTier
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.push_engine.position_tiers import GateDecision
from market_analysis.regime_allocation import EntryFundingPlan
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import (
    T1_DAILY_P1_CAP,
    T1AccountInputs,
    T1Card,
    T1EntryDecision,
    build_t1_card,
    evaluate_t1_entry_gates,
    plan_t1_funding,
    t1_sized_shares,
)
from services.wall_break_entry_service import build_t1_user_card
from tests.unit.test_wall_break_entry import (
    LOOSE_SIZING,
    NOW,
    STRUCTURE,
    account,
    card_text,
    funding_sources,
    inputs,
    regime,
    t1_snapshot,
)
from tests.unit.test_wall_break_pipeline import (
    _account,
    _at,
    _clean_sent,
    _last,
    _push,
    _settle,
    _valve_open,
)

__all__ = ["_clean_sent", "_valve_open"]

_S = "services.wall_break_entry_service"
_LOADER = f"{_S}.load_entry_sizing_inputs"
# 日線停損 = 100 − 1.5×2 = 97（較 15 分 K 停損 95 緊）
_TIGHT = EntrySizingInputs(2.0, 90.0, False)
_QUAD = replace(LOOSE_SIZING, is_quad_witching=True)


@pytest.fixture(autouse=True)
def _funding_sources() -> Iterator[None]:
    with funding_sources():
        yield


def _decision(tier: Optional[HyOasTier] = "NORMAL", **kw: Any) -> T1EntryDecision:
    decision = evaluate_t1_entry_gates(
        inputs(regime=replace(regime(), hy_oas_tier=tier), **kw)
    )
    assert decision.all_passed
    return decision


def _wide_decision() -> T1EntryDecision:
    """15 分 K 停損 95（5%），新牆 115。"""
    return _decision(atr_15m=2.0, new_call_wall=115.0)


def _card(
    acc: T1AccountInputs,
    decision: Optional[T1EntryDecision] = None,
    sent: int = 0,
) -> T1Card:
    decision = decision or _decision()
    funding, reasons = plan_t1_funding(decision, acc)
    return build_t1_card(
        STRUCTURE,
        decision,
        funding,
        reasons,
        NOW,
        sent,
        has_long_stopout_today=False,
        shared_trades_today=0,
        sized_shares=t1_sized_shares(decision, acc),
    )


def _refused(card: T1Card, expected: str) -> None:
    assert card.tier == "P2" and card.funding is None
    assert any(expected in line for line in card.body_lines), card.body_lines


def _named_shares(card: T1Card) -> list[int]:
    """卡片提及的本標的股數（排除籌資賣單與「不足 1 股」說明）。"""
    text = re.sub(r"賣出 (BOXX|SPY|QQQ) [\d,]+ 股|不足 1 股", "", card_text(card))
    return [int(n) for n in re.findall(r"(\d+) 股", text)]


@pytest.mark.parametrize("nav,shares", [(150000.0, 30), (70000.0, 28)])
def test_conservative_sized_by_batch_cap(nav: float, shares: int) -> None:
    card = _card(account(nav=nav))
    assert card.tier == "P1" and card.funding is not None
    assert card.funding.target_shares == shares
    assert f"右側第一段 {shares}%" in card.title
    assert f"目標百股 {shares}% = {shares} 股" in card.body_lines[0]
    assert max(_named_shares(card)) == shares


@pytest.mark.parametrize(
    "nav,shares,loss", [(150000.0, 30, "$90.00"), (70000.0, 28, "$84.00")]
)
def test_card_figures_agree_with_sized_result(
    nav: float, shares: int, loss: str
) -> None:
    card = _card(account(nav=nav, sizing=_TIGHT), _wide_decision())
    funding = card.funding
    assert card.tier == "P1" and funding is not None
    assert (funding.target_shares, funding.stop_price) == (shares, 97.0)
    assert funding.buy_usd == shares * 100.0
    assert funding.plan.ok
    assert f"限價買入 {shares} 股 ABC @ $100.00" in card.body_lines[1]
    assert "STOP MARKET @ $97.00（寬度 -3.00%" in card.body_lines[2]
    assert "日線停損 max(進場價−1.5×ATR(1D)" in card.body_lines[2]
    assert "ATR₁₅ₘ" not in card.body_lines[2]
    assert "R/R = 5.00" in card.body_lines[3]
    assert f"單筆最大止損 {loss}" in card.body_lines[3]
    assert f"建議股數 {shares}（瓶頸：" in card.body_lines[3]
    assert funding.max_loss_pct == pytest.approx(shares * 3.0 / nav * 100.0)


def test_loose_daily_stop_keeps_atr15_wording() -> None:
    card = _card(account())
    assert "STOP MARKET @ $98.00" in card.body_lines[2]
    assert "≥ 2.5×ATR₁₅ₘ" in card.body_lines[2]


def test_quad_witching_halves_batch_cap() -> None:
    card = _card(account(nav=100000.0, sizing=_QUAD))
    assert card.funding is not None and card.funding.target_shares == 25
    assert "半額：四巫日" in card.body_lines[3]


@pytest.mark.parametrize("tier", [TIER_CAUTION, None])
def test_non_green_hy_applies_6pct_single_name_cap(
    tier: Optional[HyOasTier],
) -> None:
    decision = _decision(tier=tier)
    _refused(_card(account(), decision), "超過 6% 上限")
    assert _card(account(nav=200000.0), decision).tier == "P1"


@pytest.mark.parametrize(
    "sizing,expected",
    [
        (None, "股數資料缺值"),
        (EntrySizingInputs(2.0, 100.0, False), "停損價無法計算"),
        (EntrySizingInputs(None, 90.0, False), "停損價無法計算"),
    ],
    ids=["missing", "low_above_entry", "no_atr"],
)
def test_unsizable_is_p2(sizing: Optional[EntrySizingInputs], expected: str) -> None:
    card = _card(account(sizing=sizing))
    _refused(card, expected)
    assert "可改以" not in card_text(card)


def test_sized_below_one_share_is_p2() -> None:
    card = _card(account(nav=2000.0))
    _refused(card, "首批上限不足 1 股")
    assert "第一段（股數依重估結果）建倉" in card.unlock_lines[0]
    assert _named_shares(card) == []


def test_unfundable_at_legacy_shares_stays_p2() -> None:
    # 可動用 2,935 美元：買得起定股 28 股，買不起原 30 股
    card = _card(account(nav=70000.0, boxx_shares=269.0))
    _refused(card, "可改以 28 股建倉")
    assert max(_named_shares(card)) == 28


def test_replan_failure_is_p2() -> None:
    base = account(nav=70000.0)
    assert base.fund is not None
    real = base.fund

    def fund(buy_usd: float) -> EntryFundingPlan:
        plan = real(buy_usd)
        if buy_usd == 2800.0:
            return replace(plan, ok=False, reasons=("重算籌資失敗",))
        return plan

    _refused(_card(replace(base, fund=fund)), "重算籌資失敗")


def test_p2_unlock_line_names_sized_count_as_upper_limit() -> None:
    card = _card(account(nav=70000.0), sent=T1_DAILY_P1_CAP)
    assert card.tier == "P2"
    assert "28% 第一段（上限 28 股）" in card.unlock_lines[0]
    assert max(_named_shares(card)) == 28


def test_yellow_label_shows_sized_count() -> None:
    acc = account(
        nav=40000.0,
        mdd_level="YELLOW_COOLDOWN",
        profile=REGIME_PROFILE_AGGRESSIVE,
        sizing=_QUAD,
    )
    card = _card(acc)
    assert card.funding is not None and card.funding.target_shares == 16
    assert "MDD 等級：黃燈降檔 首段 16 股・2 槽" in card.body_lines[4]
    assert max(_named_shares(card)) == 16


@pytest.mark.parametrize("nav", [70000.0, 150000.0])
@pytest.mark.parametrize(
    "atr_1d", [0.5, 2.0, 20.0], ids=["tight", "medium", "wide_daily_atr"]
)
@pytest.mark.parametrize("wide_15m", [False, True])
def test_never_more_shares_or_wider_stop(
    nav: float, atr_1d: float, wide_15m: bool
) -> None:
    decision = _wide_decision() if wide_15m else _decision()
    acc = account(nav=nav, sizing=EntrySizingInputs(atr_1d, 90.0, False))
    funding, _ = plan_t1_funding(decision, acc)
    assert funding is not None and decision.stop_price is not None
    assert funding.target_shares <= 30
    assert decision.stop_price - 1e-9 <= funding.stop_price < funding.limit_price


# ------------------------------------------------------------------ 服務與管線


async def _service_card(
    decision: Optional[T1EntryDecision] = None,
    sent: int = 0,
    nav: float = 70000.0,
) -> T1Card:
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    ok = AsyncMock(return_value=GateDecision(True, "OK", "槽位可用"))
    with (
        patch(f"{_S}._load_mdd_level", new=AsyncMock(return_value="NORMAL")),
        patch(f"{_S}._load_ch1_slots", new=AsyncMock(return_value=0)),
        patch(f"{_S}.check_stock_slot", new=ok),
    ):
        return await build_t1_user_card(
            None,
            7,
            "ABC",
            {"trade_date": "2026-11-30", "old_wall": 99.0},
            metrics,
            decision or _decision(),
            NOW,
            sent,
            has_long_stopout_today=False,
            account=t1_snapshot({"ABC": 0.0}, nav=nav),
            shared_trades_today=0,
        )


async def test_service_uses_loaded_sizing_inputs() -> None:
    load = AsyncMock(return_value=LOOSE_SIZING)
    with patch(_LOADER, new=load):
        card = await _service_card()
    assert card.funding is not None and card.funding.target_shares == 28
    load.assert_awaited_once_with("ABC", NOW.date())


async def test_service_capped_p2_names_sized_count() -> None:
    card = await _service_card(sent=T1_DAILY_P1_CAP)
    assert card.tier == "P2"
    assert "（上限 28 股）" in card.unlock_lines[0]


async def test_service_loader_error_is_p2() -> None:
    with patch(_LOADER, new=AsyncMock(side_effect=RuntimeError("boom"))):
        card = await _service_card()
    _refused(card, "股數資料缺值")


async def test_service_loader_timeout_is_p2() -> None:
    async def _slow(*_: Any) -> EntrySizingInputs:
        await asyncio.sleep(5)
        return LOOSE_SIZING

    with patch(_LOADER, new=_slow), patch(f"{_S}.T1_SIZING_TIMEOUT_SECONDS", 0.01):
        card = await _service_card()
    _refused(card, "股數資料缺值")


async def test_service_loader_cancel_propagates() -> None:
    with patch(_LOADER, new=AsyncMock(side_effect=asyncio.CancelledError)):
        with pytest.raises(asyncio.CancelledError):
            await _service_card()


async def test_service_skips_loader_when_gates_fail() -> None:
    load = AsyncMock(return_value=LOOSE_SIZING)
    decision = evaluate_t1_entry_gates(inputs(momentum_w=-1.0))
    with patch(_LOADER, new=load):
        card = await _service_card(decision)
    assert card.tier == "P2"
    load.assert_not_called()


async def test_pipeline_exposure_ratio_matches_sized_count() -> None:
    sent, _ = await _push(_settle(_at(11, 40)), _at(11, 40), _account(nav=70000.0))
    assert sent.await_count == 1
    assert _last(sent)[1]["record"].exposure_ratio == 0.28


# ------------------------------------------------------------ 正式期單檔上限


def _cap_case(
    formal: bool,
    profile: RegimeRiskProfile = REGIME_PROFILE_AGGRESSIVE,
    tier: HyOasTier = "NORMAL",
) -> T1Card:
    """100 × 101.50 / 35,000 = 29% NAV。"""
    decision = _decision(tier=tier, spot=101.5, new_call_wall=110.0)
    acc = account(nav=35000.0, profile=profile, aggressive_formal=formal)
    return _card(acc, decision)


def test_formal_switch_off_refuses_at_25pct() -> None:
    _refused(_cap_case(False), "超過 25% 上限")


def test_formal_switch_on_passes_100_share_check_at_33pct() -> None:
    card = _cap_case(True)
    assert card.tier == "P1" and card.funding is not None, card.body_lines
    assert card.funding.target_shares <= math.floor(0.08 * 35000.0 / 101.5) == 27


@pytest.mark.parametrize(
    "profile,tier,expected",
    [
        (REGIME_PROFILE_CONSERVATIVE, "NORMAL", "超過 15% 上限"),
        (REGIME_PROFILE_AGGRESSIVE, TIER_CAUTION, "超過 6% 上限"),
    ],
    ids=["conservative", "hy_non_green"],
)
def test_formal_switch_does_not_relax_other_caps(
    profile: RegimeRiskProfile, tier: HyOasTier, expected: str
) -> None:
    _refused(_cap_case(True, profile=profile, tier=tier), expected)


async def _profile_card(read: Any) -> T1Card:
    decision = _decision(spot=101.5, new_call_wall=110.0)
    with (
        patch(
            f"{_S}._load_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(f"{_S}.get_formal_single_name_cap_strict", new=read),
    ):
        return await _service_card(decision, nav=35000.0)


async def test_service_passes_formal_switch() -> None:
    read = Mock(return_value=True)
    card = await _profile_card(read)
    assert card.tier == "P1", card.body_lines
    read.assert_called_once_with(7)


async def test_service_formal_switch_read_failure_equals_off() -> None:
    off = await _profile_card(Mock(return_value=False))
    failed = await _profile_card(Mock(side_effect=ValueError("bad")))
    _refused(failed, "超過 25% 上限")
    assert failed == off
