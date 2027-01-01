"""push_engine.capital_guard 單元測試。"""

from __future__ import annotations

from typing import Any, Callable, Optional

import pytest

from market_analysis.push_engine.capital_guard import (
    CH4_DEEP_B_MAX_LOSS_PCT_NAV,
    CH4_DEEP_B_MAX_NOMINAL_PCT,
    CH4_MAX_LOSS_PCT_NAV,
    CH4_MAX_NOMINAL_PCT,
    HIGH_PRICE_LEADER_USD,
    REGIME_A_MAX_EQUITY_PCT,
    REGIME_B_WITH_CH4_MAX_TOTAL_PCT,
    Ch1Limits,
    Ch4SizingResult,
    RegimeACheck,
    RegimeBCapCheck,
    available_equity_budget,
    can_merge_ch4_into_ch1,
    ch1_limits,
    check_regime_b_cap,
    compute_ch4_shares,
    count_regime_a_slots,
    evaluate_regime_a_capital,
    is_high_price_leader,
    is_mid_price,
    regime_b_line,
)
from market_analysis.regime_allocation import (
    AllocationTarget,
    EntryFundingPlan,
    LegInput,
    plan_entry_funding,
)

NAN = float("nan")
INF = float("inf")


def _fund(
    boxx_shares: Any, boxx_price: Any, nav: Any, floor: float
) -> Callable[[float], EntryFundingPlan]:
    """以真實籌資規則組出 `fund`：無現金、只可動用 BOXX 下限以上部分。"""
    target = AllocationTarget(True, floor, 0.0, True, True, False, ())

    def fund(buy_usd: float) -> EntryFundingPlan:
        return plan_entry_funding(
            target,
            nav=nav,
            spendable_cash=0.0,
            locked_cash=0.0,
            collateral_gap_usd=0.0,
            buy_usd=buy_usd,
            boxx=LegInput("BOXX", boxx_shares, boxx_price, 0.0),
            spy=LegInput("SPY", 0.0, 600.0, 0.0),
            qqq=LegInput("QQQ", 0.0, 500.0, 0.0),
        )

    return fund


def _a(**kw: Any) -> RegimeACheck:
    args: dict[str, Any] = {
        "spot": 200.0,
        "nav": 100_000.0,
        "boxx_shares": 460.0,
        "boxx_price": 100.0,
        "slots_used": 1,
        "mdd_level": "NORMAL",
        "buy_shares": 30,
        "single_name_cap_pct": 45.0,
    }
    args.update(kw)
    args["fund"] = _fund(
        args.pop("boxx_shares"), args.pop("boxx_price"), args["nav"], 0.40
    )
    return evaluate_regime_a_capital(**args)


def _after(r: RegimeACheck) -> Optional[float]:
    return None if r.funding is None else r.funding.reserve_pct_after


def test_second_slot_boxx_exact_floor() -> None:
    r = _a()
    assert r.allowed, r.reasons
    assert _after(r) == pytest.approx(40.0)
    assert r.stage1_shares == 30 and r.buy_shares == 30
    assert r.slots_used == 1 and r.slots_max == 2
    assert r.suggested_max_shares is None and r.mid_price


def test_boxx_below_floor_suggests_smaller_lot() -> None:
    r = _a(boxx_shares=459.0)
    assert not r.allowed
    assert r.reasons == ("可動用資金不足，無法籌足整筆買進款", "可改以 29 股建倉")
    assert r.suggested_max_shares == 29


def test_boxx_already_below_floor() -> None:
    r = _a(boxx_shares=400.0)
    assert r.suggested_max_shares == 0
    assert "無可建倉股數" in r.reasons


def test_slots_full() -> None:
    assert _a(slots_used=2).reasons == ("Tier 1 槽位已滿 2/2",)


def test_full_lot_cap_edge() -> None:
    ok = _a(spot=450.0, boxx_shares=600.0)
    assert ok.allowed, ok.reasons
    assert ok.full_lot_pct == pytest.approx(45.0)
    bad = _a(spot=450.01, boxx_shares=600.0)
    assert bad.reasons == ("單檔百股 45.01% NAV 超過 45% 上限",)


@pytest.mark.parametrize(
    ("cap", "at_cap", "above"),
    [(25.0, 250.0, 250.01), (15.0, 150.0, 150.01), (6.0, 60.0, 60.01)],
)
def test_full_lot_uses_given_cap(cap: float, at_cap: float, above: float) -> None:
    ok = _a(spot=at_cap, boxx_shares=600.0, single_name_cap_pct=cap)
    assert ok.allowed, ok.reasons
    bad = _a(spot=above, boxx_shares=600.0, single_name_cap_pct=cap)
    assert bad.reasons == (f"單檔百股 {cap + 0.01:.2f}% NAV 超過 {cap:g}% 上限",)


@pytest.mark.parametrize("bad", [None, NAN, INF, True, 0.0, -1.0])
def test_invalid_cap_blocks_both_guards(bad: Any) -> None:
    assert _a(single_name_cap_pct=bad).reasons == (
        "單一個股上限參數無效（fail-closed）",
    )
    assert can_merge_ch4_into_ch1(
        spot=200.0,
        nav=100_000.0,
        regime="A",
        w=1.0,
        d3=0.5,
        avg_cost=190.0,
        single_name_cap_pct=bad,
    ) == (False, ("單一個股上限參數無效，禁止併入 Tier 1",))


@pytest.mark.parametrize(
    ("cap", "at_cap", "above"),
    [(25.0, 250.0, 250.01), (15.0, 150.0, 150.01), (6.0, 60.0, 60.01)],
)
def test_merge_uses_given_cap(cap: float, at_cap: float, above: float) -> None:
    def merge(spot: float) -> tuple[bool, tuple[str, ...]]:
        return can_merge_ch4_into_ch1(
            spot=spot,
            nav=100_000.0,
            regime="A",
            w=1.0,
            d3=0.5,
            avg_cost=50.0,
            single_name_cap_pct=cap,
        )

    assert merge(at_cap) == (True, ())
    assert merge(above) == (
        False,
        (f"單檔百股超過 {cap:g}% NAV，禁止轉正併入 Tier 1",),
    )


def test_full_lot_over_limit_never_displays_as_limit() -> None:
    r = _a(spot=450.01, boxx_shares=600.0)
    assert r.full_lot_pct == pytest.approx(45.001)
    assert any("45.01%" in x for x in r.reasons)
    assert not any("45.00%" in x for x in r.reasons)


def test_yellow_sizing_and_slots() -> None:
    r = _a(mdd_level="YELLOW_COOLDOWN", slots_used=0, buy_shares=None)
    assert r.allowed, r.reasons
    assert r.stage1_shares == 15 and r.buy_shares == 15
    full = _a(mdd_level="YELLOW_COOLDOWN", slots_used=1, buy_shares=None)
    assert full.reasons == ("Tier 1 槽位已滿 1/1",)


def test_red_lockout() -> None:
    r = _a(mdd_level="RED_LOCKOUT", slots_used=0, buy_shares=None)
    assert not r.allowed and "MDD 紅燈鎖定：禁止新倉" in r.reasons


@pytest.mark.parametrize("used", [0, 2])
def test_red_lockout_has_no_slot_full_reason(used: int) -> None:
    r = _a(mdd_level="RED_LOCKOUT", slots_used=used, buy_shares=None)
    assert not r.allowed
    assert "MDD 紅燈鎖定：禁止新倉" in r.reasons
    assert not any("槽位已滿" in x for x in r.reasons)


@pytest.mark.parametrize("level", [None, "FOO"])
def test_unknown_level(level: Optional[str]) -> None:
    r = _a(mdd_level=level)
    assert r.reasons == ("MDD 狀態未知（fail-closed）",)
    assert r.stage1_shares == 0 and r.slots_max is None


@pytest.mark.parametrize("bad", [None, NAN, INF, True, -1.0])
@pytest.mark.parametrize("field", ["spot", "nav", "boxx_shares", "boxx_price"])
def test_invalid_values_blocked(field: str, bad: Any) -> None:
    assert not _a(**{field: bad}).allowed


def test_no_funding_function_blocks() -> None:
    r = evaluate_regime_a_capital(
        spot=200.0,
        nav=100_000.0,
        fund=None,
        slots_used=0,
        mdd_level="NORMAL",
        single_name_cap_pct=25.0,
    )
    assert not r.allowed and r.funding is None
    assert r.reasons == ("籌資方案無法計算（fail-closed）",)


@pytest.mark.parametrize("bad", [None, True, -1])
def test_unknown_slots(bad: Any) -> None:
    assert _a(slots_used=bad).reasons == ("Tier 1 槽位數未知（fail-closed）",)


@pytest.mark.parametrize("bad", [0, -5, True])
def test_zero_buy(bad: Any) -> None:
    assert _a(buy_shares=bad).reasons == ("可買股數為 0",)


def test_ch1_limits() -> None:
    assert ch1_limits("NORMAL") == Ch1Limits(30, 2)
    assert ch1_limits("YELLOW_COOLDOWN") == Ch1Limits(15, 1)
    assert ch1_limits("RED_LOCKOUT") == Ch1Limits(0, 0)
    assert ch1_limits(None) is None and ch1_limits("FOO") is None


def test_mid_price_edges() -> None:
    assert is_mid_price(150.0) and is_mid_price(265.0)
    assert not is_mid_price(149.99) and not is_mid_price(265.01)
    assert not any(is_mid_price(v) for v in (None, NAN, INF, True))


def test_count_slots() -> None:
    holdings = {
        "AAPL": 100,
        "MSFT": -50,
        "BOXX": 900,
        "SQQQ": 10,
        "PSQ": 5,
        "SPY": 100,
        "QQQ": 50,
    }
    assert count_regime_a_slots(holdings) == 2
    assert count_regime_a_slots(holdings, exclude=("msft",)) == 1
    assert count_regime_a_slots({"AAPL": 0.0, "SPY": 100.0, "QQQ": 50.0}) == 0
    for bad in (None, NAN, INF, True):
        assert count_regime_a_slots({"AAPL": bad}) is None


def _b(
    stage0: Any = (6.0, 6.0), rs: Any = 0.0, cand: Any = 10.0, **kw: Any
) -> RegimeBCapCheck:
    args: dict[str, Any] = {
        "existing_stop_loss_pcts": (0.5, 0.5),
        "candidate_stop_loss_pct": 0.4,
    }
    args.update(kw)
    return check_regime_b_cap(stage0, rs, cand, **args)


def test_regime_b_all_boundaries_pass() -> None:
    r = _b()
    assert r.allowed, r.reasons
    assert r.total_pct == pytest.approx(22.0) and r.reason is None


def test_regime_b_exposure_over() -> None:
    r = _b(cand=10.01)
    assert not r.allowed
    assert r.reason == (
        "體制 B 雙軌曝險上限：新增後合計 22.01% 超過 22%"
        "（第 0 段探針 12.00%・RS 龍頭零股 0.00%・本筆 10.01%）"
    )


@pytest.mark.parametrize("bad", [None, NAN, INF, True, -1.0])
def test_regime_b_invalid_exposure(bad: Any) -> None:
    for r in (_b(stage0=(6.0, bad)), _b(rs=bad), _b(cand=bad)):
        assert not r.allowed and r.total_pct is None
        assert any("曝險無法計算" in x for x in r.reasons)


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"candidate_stop_loss_pct": 0.41}, "超過 1.4% 上限"),
        ({"candidate_stop_loss_pct": None}, "停損未知"),
        ({"candidate_stop_loss_pct": NAN}, "停損未知"),
        ({"existing_stop_loss_pcts": None}, "停損未知"),
        ({"existing_stop_loss_pcts": (0.5, None)}, "停損未知"),
        ({"existing_stop_loss_pcts": (0.5,)}, "停損未知"),
    ],
)
def test_regime_b_stop_rules(kw: dict[str, Any], needle: str) -> None:
    r = _b(**kw)
    assert not r.allowed
    assert len(r.reasons) == 1 and needle in r.reasons[0], r.reasons


def test_regime_b_reasons_are_separate_and_default_closed() -> None:
    r = check_regime_b_cap((6.0, 6.0), 0.0, 10.01)
    assert len(r.reasons) == 2


def test_regime_b_line() -> None:
    assert regime_b_line(16.0, 1, 2, 1, 1) == (
        "體制 B 雙軌曝險 16.0% / 22%（第 0 段探針: 1/2・RS 龍頭零股: 1/1）"
    )


def test_ch4_capital_constants() -> None:
    assert REGIME_B_WITH_CH4_MAX_TOTAL_PCT == 25.0
    assert REGIME_A_MAX_EQUITY_PCT == 60.0
    assert CH4_MAX_NOMINAL_PCT == 6.0
    assert CH4_MAX_LOSS_PCT_NAV == 0.30
    assert CH4_DEEP_B_MAX_NOMINAL_PCT == 4.0
    assert CH4_DEEP_B_MAX_LOSS_PCT_NAV == 0.20
    assert HIGH_PRICE_LEADER_USD == 450.0


def test_is_high_price_leader_boundaries() -> None:
    assert is_high_price_leader(450.0) is False
    assert is_high_price_leader(450.01) is True
    # 僅看股價，與百股佔 NAV 比例無關
    assert is_high_price_leader(449.99) is False
    for bad in (None, NAN, INF, True, 0.0, -10.0):
        assert is_high_price_leader(bad) is False


def test_can_merge_ch4_into_ch1() -> None:
    ok, reasons = can_merge_ch4_into_ch1(
        spot=200.0,
        nav=100_000.0,
        regime="A",
        w=1.0,
        d3=0.5,
        avg_cost=190.0,
        single_name_cap_pct=45.0,
    )
    assert ok is True and reasons == ()

    # 百股超過上限嚴禁併入
    high_ok, high_reasons = can_merge_ch4_into_ch1(
        spot=450.01,
        nav=100_000.0,
        regime="A",
        w=1.0,
        d3=0.5,
        avg_cost=400.0,
        single_name_cap_pct=45.0,
    )
    assert high_ok is False and any("45% NAV" in r for r in high_reasons)

    # 非體制 A、動能未轉正、或未獲利（spot <= avg_cost）皆禁止
    assert (
        can_merge_ch4_into_ch1(
            spot=200.0,
            nav=100_000.0,
            regime="B",
            w=1.0,
            d3=0.5,
            avg_cost=190.0,
            single_name_cap_pct=45.0,
        )[0]
        is False
    )
    assert (
        can_merge_ch4_into_ch1(
            spot=200.0,
            nav=100_000.0,
            regime="A",
            w=0.0,
            d3=0.5,
            avg_cost=190.0,
            single_name_cap_pct=45.0,
        )[0]
        is False
    )
    assert (
        can_merge_ch4_into_ch1(
            spot=200.0,
            nav=100_000.0,
            regime="A",
            w=1.0,
            d3=-0.1,
            avg_cost=190.0,
            single_name_cap_pct=45.0,
        )[0]
        is False
    )
    assert (
        can_merge_ch4_into_ch1(
            spot=190.0,
            nav=100_000.0,
            regime="A",
            w=1.0,
            d3=0.5,
            avg_cost=190.0,
            single_name_cap_pct=45.0,
        )[0]
        is False
    )
    assert (
        can_merge_ch4_into_ch1(
            spot=200.0,
            nav=100_000.0,
            regime="A",
            w=None,
            d3=0.5,
            avg_cost=None,
            single_name_cap_pct=45.0,
        )[0]
        is False
    )


def test_available_equity_budget_and_regime_b_compression() -> None:
    assert available_equity_budget(
        "A", 100_000.0, 40_000.0, core_index_equity=0.0
    ) == pytest.approx(20_000.0)
    assert available_equity_budget(
        "A", 100_000.0, 65_000.0, core_index_equity=0.0
    ) == pytest.approx(0.0)

    # 體制 B 已佔 22%（Ch2+Ch3）→ 通道 4 僅餘 3%（$3,000）可用預算
    assert available_equity_budget(
        "B", 100_000.0, 22_000.0, core_index_equity=0.0
    ) == pytest.approx(3_000.0)
    assert available_equity_budget(
        "B", 100_000.0, 26_000.0, core_index_equity=0.0
    ) == pytest.approx(0.0)

    assert available_equity_budget(
        "C", 100_000.0, 0.0, core_index_equity=0.0
    ) == pytest.approx(0.0)
    assert available_equity_budget(
        "UNKNOWN", 100_000.0, 0.0, core_index_equity=0.0
    ) == pytest.approx(0.0)

    for bad in (None, NAN, INF, True, -1.0):
        assert (
            available_equity_budget("A", 100_000.0, bad, core_index_equity=0.0) is None
        )
        assert available_equity_budget("A", bad, 0.0, core_index_equity=0.0) is None
        assert (
            available_equity_budget("A", 100_000.0, 0.0, core_index_equity=bad) is None
        )
    assert available_equity_budget("A", 0.0, 0.0, core_index_equity=0.0) is None

    # 體制 A、B 的核心指數 SPY/QQQ 皆不排擠衛星可用預算
    assert available_equity_budget(
        "A", 100_000.0, 60_000.0, core_index_equity=45_000.0
    ) == pytest.approx(45_000.0)
    assert available_equity_budget(
        "B", 100_000.0, 22_000.0, core_index_equity=20_000.0
    ) == pytest.approx(23_000.0)


def test_ch4_width_7_5_risk_term_shrinks_shares() -> None:
    r = compute_ch4_shares(100_000.0, 100.0, 92.5, 60_000.0)
    assert r.shares == 40  # 名目可買 60 股，風險項限縮為 40 股
    assert r.risk_pct_nav == pytest.approx(0.30)


def test_ch4_width_8_5_risk_term_shrinks_shares() -> None:
    r = compute_ch4_shares(100_000.0, 100.0, 91.5, 60_000.0)
    assert r.shares == 35
    assert r.risk_pct_nav <= 0.30 + 1e-9


def test_compute_ch4_shares_nominal_risk_and_compression() -> None:
    # 受 6% 名目上限約束（$6,000 / $200 = 30 股 < $300 / $1 = 300 股）
    r_nom = compute_ch4_shares(100_000.0, 200.0, 199.0, 10_000.0)
    assert isinstance(r_nom, Ch4SizingResult)
    assert r_nom.abandoned is False
    assert r_nom.shares == 30
    assert r_nom.nominal_cap == pytest.approx(6_000.0)
    assert r_nom.nominal_pct_nav == pytest.approx(6.0)
    assert r_nom.risk_pct_nav == pytest.approx(0.03)

    # 受 0.30% NAV 風險上限約束（$300 / $10 = 30 股 < $6,000 / $100 = 60 股）
    r_risk = compute_ch4_shares(100_000.0, 100.0, 90.0, 10_000.0)
    assert r_risk.abandoned is False
    assert r_risk.shares == 30
    assert r_risk.risk_pct_nav == pytest.approx(0.30)

    # 體制 B 22% 已占用 → 剩餘 3%（$3,000）壓縮通道 4 至 <= 3%
    budget = available_equity_budget("B", 100_000.0, 22_000.0, core_index_equity=0.0)
    r_comp = compute_ch4_shares(100_000.0, 100.0, 98.0, budget)
    assert r_comp.abandoned is False
    assert r_comp.shares == 30
    assert r_comp.nominal_pct_nav == pytest.approx(3.0)

    # 不足 1 股 → abandoned=True, shares=0
    r_small = compute_ch4_shares(100_000.0, 4_000.0, 3_900.0, 3_000.0)
    assert r_small.abandoned is True and r_small.shares == 0
    r_zero_budget = compute_ch4_shares(100_000.0, 100.0, 95.0, 0.0)
    assert r_zero_budget.abandoned is True and r_zero_budget.shares == 0

    # 停損 >= 進場或無效輸入 → fail-closed
    assert compute_ch4_shares(100_000.0, 100.0, 100.0, 6_000.0).abandoned is True
    assert compute_ch4_shares(100_000.0, 100.0, 101.0, 6_000.0).abandoned is True
    for bad in (None, NAN, INF, True, -1.0):
        assert compute_ch4_shares(bad, 100.0, 95.0, 6_000.0).abandoned is True
        assert compute_ch4_shares(100_000.0, bad, 95.0, 6_000.0).abandoned is True
        assert compute_ch4_shares(100_000.0, 100.0, bad, 6_000.0).abandoned is True
        assert compute_ch4_shares(100_000.0, 100.0, 95.0, bad).abandoned is True


def test_compute_ch4_shares_reduced_sizing_caps() -> None:
    # 名目上限由 6% 減為 4.0%（$4,000 / $100 = 40 股）
    r_nom = compute_ch4_shares(100_000.0, 100.0, 98.0, 25_000.0, reduced_sizing=True)
    assert not r_nom.abandoned
    assert r_nom.shares == 40
    assert r_nom.nominal_cap == pytest.approx(4_000.0)
    assert r_nom.nominal_pct_nav == pytest.approx(4.0)
    assert r_nom.risk_pct_nav == pytest.approx(0.08)

    # 單筆風險上限由 0.30% 減為 0.20%（$200 / $5 = 40 股；$200 / $8 = 25 股）
    r_risk = compute_ch4_shares(100_000.0, 100.0, 92.0, 25_000.0, reduced_sizing=True)
    assert not r_risk.abandoned
    assert r_risk.shares == 25
    assert r_risk.nominal_pct_nav <= 4.0 + 1e-9
    assert r_risk.risk_pct_nav == pytest.approx(0.20)

    # 剩餘預算更緊時（如 3% = $3,000）仍受可用預算約束
    r_budget = compute_ch4_shares(100_000.0, 100.0, 99.0, 3_000.0, reduced_sizing=True)
    assert not r_budget.abandoned
    assert r_budget.shares == 30
    assert r_budget.nominal_pct_nav == pytest.approx(3.0)

    # reduced_sizing=False 維持既有 6.0% / 0.30%
    r_full = compute_ch4_shares(100_000.0, 100.0, 98.0, 25_000.0, reduced_sizing=False)
    assert r_full.shares == 60
    assert r_full.nominal_pct_nav == pytest.approx(6.0)


def test_single_name_cap_override() -> None:
    assert _a(single_name_cap_pct=45.0) == _a()
    # 百股 = 20% NAV
    assert _a(single_name_cap_pct=25.0).allowed
    r = _a(single_name_cap_pct=15.0)
    assert not r.allowed
    assert "單檔百股 20.00% NAV 超過 15% 上限" in r.reasons


@pytest.mark.parametrize("bad", [0.0, -1.0, NAN, INF])
def test_single_name_cap_invalid_blocks(bad: float) -> None:
    r = _a(single_name_cap_pct=bad)
    assert not r.allowed
    assert "單一個股上限參數無效（fail-closed）" in r.reasons


def test_max_suggested_shares_limits_suggestion() -> None:
    # BOXX 僅高出下限少量，30 股籌不足
    base = _a(boxx_shares=430.0)
    assert base.suggested_max_shares is not None and base.suggested_max_shares > 5
    capped = _a(boxx_shares=430.0, max_suggested_shares=5)
    assert capped.suggested_max_shares == 5
    assert "可改以 5 股建倉" in capped.reasons
    for cap in (0, -3):
        none = _a(boxx_shares=430.0, max_suggested_shares=cap)
        assert none.suggested_max_shares == 0
        assert "無可建倉股數" in none.reasons
