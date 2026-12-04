"""push_engine.capital_guard 單元測試。"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from market_analysis.push_engine.capital_guard import (
    Ch1Limits,
    RegimeACheck,
    RegimeBCapCheck,
    boxx_after_buy_pct,
    ch1_limits,
    check_regime_b_cap,
    count_regime_a_slots,
    evaluate_regime_a_capital,
    is_mid_price,
    regime_b_line,
)

NAN = float("nan")
INF = float("inf")


def _a(**kw: Any) -> RegimeACheck:
    args: dict[str, Any] = {
        "spot": 200.0,
        "nav": 100_000.0,
        "boxx_shares": 460.0,
        "boxx_price": 100.0,
        "slots_used": 1,
        "mdd_level": "NORMAL",
        "buy_shares": 30,
    }
    args.update(kw)
    return evaluate_regime_a_capital(**args)


def test_second_slot_boxx_exact_floor() -> None:
    r = _a()
    assert r.allowed, r.reasons
    assert r.boxx_after_pct == pytest.approx(40.0)
    assert r.stage1_shares == 30 and r.buy_shares == 30
    assert r.slots_used == 1 and r.slots_max == 2
    assert r.suggested_max_shares is None and r.mid_price


def test_boxx_below_floor_suggests_smaller_lot() -> None:
    r = _a(boxx_shares=459.0)
    assert not r.allowed
    assert r.reasons == (
        "買入後 BOXX 佔比 39.90% 低於 40% 下限",
        "可改以 29 股建倉（維持 BOXX ≥ 40%）",
    )
    assert r.suggested_max_shares == 29


def test_boxx_already_below_floor() -> None:
    r = _a(boxx_shares=400.0)
    assert r.suggested_max_shares == 0
    assert "BOXX 已低於 40% 下限，無可建倉股數" in r.reasons


def test_slots_full() -> None:
    assert _a(slots_used=2).reasons == ("通道 1 槽位已滿 2/2",)


def test_full_lot_cap_edge() -> None:
    ok = _a(spot=450.0, boxx_shares=600.0)
    assert ok.allowed, ok.reasons
    assert ok.full_lot_pct == pytest.approx(45.0)
    bad = _a(spot=450.01, boxx_shares=600.0)
    assert bad.reasons == ("單檔百股 45.00% NAV 超過 45% 上限",)


def test_yellow_sizing_and_slots() -> None:
    r = _a(mdd_level="YELLOW_COOLDOWN", slots_used=0, buy_shares=None)
    assert r.allowed, r.reasons
    assert r.stage1_shares == 15 and r.buy_shares == 15
    full = _a(mdd_level="YELLOW_COOLDOWN", slots_used=1, buy_shares=None)
    assert full.reasons == ("通道 1 槽位已滿 1/1",)


def test_red_lockout() -> None:
    r = _a(mdd_level="RED_LOCKOUT", slots_used=0, buy_shares=None)
    assert not r.allowed and "MDD 紅燈鎖定：禁止新倉" in r.reasons


@pytest.mark.parametrize("level", [None, "FOO"])
def test_unknown_level(level: Optional[str]) -> None:
    r = _a(mdd_level=level)
    assert r.reasons == ("MDD 狀態未知（fail-closed）",)
    assert r.stage1_shares == 0 and r.slots_max is None


@pytest.mark.parametrize("bad", [None, NAN, INF, True, -1.0])
@pytest.mark.parametrize("field", ["spot", "nav", "boxx_shares", "boxx_price"])
def test_invalid_values_blocked(field: str, bad: Any) -> None:
    assert not _a(**{field: bad}).allowed


@pytest.mark.parametrize("bad", [None, True, -1])
def test_unknown_slots(bad: Any) -> None:
    assert _a(slots_used=bad).reasons == ("通道 1 槽位數未知（fail-closed）",)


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
    holdings = {"AAPL": 100, "MSFT": -50, "BOXX": 900, "SQQQ": 10, "PSQ": 5}
    assert count_regime_a_slots(holdings) == 2
    assert count_regime_a_slots(holdings, exclude=("msft",)) == 1
    assert count_regime_a_slots({"AAPL": 0.0}) == 0
    for bad in (None, NAN, INF, True):
        assert count_regime_a_slots({"AAPL": bad}) is None


def test_boxx_after_unknown() -> None:
    assert boxx_after_buy_pct(880.0, 100.0, 10_000.0, 100_000.0) == pytest.approx(78.0)
    for bad in (None, NAN, True, -1.0):
        assert boxx_after_buy_pct(bad, 100.0, 10_000.0, 100_000.0) is None


def _b(
    stage0: Any = (6.0, 6.0), rs: Any = 0.0, cand: Any = 10.0, **kw: Any
) -> RegimeBCapCheck:
    args: dict[str, Any] = {
        "boxx_after_pct": 78.0,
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
        "（通道2 12.00%・通道3 0.00%・本筆 10.01%）"
    )


@pytest.mark.parametrize("bad", [None, NAN, INF, True, -1.0])
def test_regime_b_invalid_exposure(bad: Any) -> None:
    for r in (_b(stage0=(6.0, bad)), _b(rs=bad), _b(cand=bad)):
        assert not r.allowed and r.total_pct is None
        assert any("曝險無法計算" in x for x in r.reasons)


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"boxx_after_pct": 77.99}, "低於 78% 下限"),
        ({"boxx_after_pct": None}, "BOXX 佔比未知"),
        ({"boxx_after_pct": NAN}, "BOXX 佔比未知"),
        ({"candidate_stop_loss_pct": 0.41}, "超過 1.4% 上限"),
        ({"candidate_stop_loss_pct": None}, "停損未知"),
        ({"candidate_stop_loss_pct": NAN}, "停損未知"),
        ({"existing_stop_loss_pcts": None}, "停損未知"),
        ({"existing_stop_loss_pcts": (0.5, None)}, "停損未知"),
        ({"existing_stop_loss_pcts": (0.5,)}, "停損未知"),
    ],
)
def test_regime_b_boxx_and_stop_rules(kw: dict[str, Any], needle: str) -> None:
    r = _b(**kw)
    assert not r.allowed
    assert len(r.reasons) == 1 and needle in r.reasons[0], r.reasons


def test_regime_b_reasons_are_separate_and_default_closed() -> None:
    r = check_regime_b_cap((6.0, 6.0), 0.0, 10.01)
    assert len(r.reasons) == 3


def test_regime_b_line() -> None:
    assert regime_b_line(16.0, 1, 2, 1, 1) == (
        "體制 B 雙軌曝險 16.0% / 22%（通道2: 1/2・通道3: 1/1）"
    )
