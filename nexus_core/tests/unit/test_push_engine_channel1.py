"""Tier 1（右側三段式建倉）評估器單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Any, Optional

import pytest

from market_analysis.push_engine.channel1_right_side import (
    CH1_STAGE_SHARES,
    Ch1Inputs,
    evaluate_channel1,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import Regime, RegimeDecision
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)


def _regime(
    regime: Regime = "A",
    *,
    unlock: bool = True,
    unlock_cc: Optional[bool] = None,
) -> RegimeDecision:
    a = regime == "A"
    return RegimeDecision(
        regime=regime,
        spx_buffer_pct=2.0,
        unlock_full_cc=unlock if unlock_cc is None else unlock_cc,
        allow_channel1=a,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        unlock_aggressive_equity=unlock,
    )


def _inp(**kw: Any) -> Ch1Inputs:
    base = Ch1Inputs(
        symbol="NVDA",
        spot=100.0,
        session_vwap=99.0,
        atr_15m=0.8,
        call_wall=106.0,
        sto_cap_price=None,
        structure_invalidation=97.0,
        stock_gamma_flip=95.0,
        skew_percentile=50.0,
        call_wall_reanchored_up=False,
        uoa_call_sweep_ladder=True,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=99.0,
        earnings_date=date(2026, 12, 20),
        quality=DataQuality(False, False, 5.0, True),
    )
    return replace(base, **kw)


def _stage2(**kw: Any) -> Ch1Inputs:
    base = _inp(
        spot=110.0,
        atr_15m=0.8,
        call_wall=106.0,
        original_call_wall=106.0,
        new_call_wall=120.0,
        structure_invalidation=106.0,
        volume_breakout=True,
        old_wall_flipped_to_support=True,
        held_stage=1,
        held_shares=30,
        stage1_avg_cost=100.0,
        max_pain=108.0,
    )
    return replace(base, **kw)


def _stage3(**kw: Any) -> Ch1Inputs:
    base = _stage2(
        spot=112.0,
        held_stage=2,
        held_shares=70,
        total_avg_cost=104.0,
        merged_stop_price=105.0,
        max_pain=110.0,
    )
    return replace(base, **kw)


def test_stage1_entry() -> None:
    r = evaluate_channel1(_inp(), _regime(), NOW)
    assert r.status == "ENTRY" and r.stage == 1 and r.priority == "P1"
    assert r.target_shares == CH1_STAGE_SHARES[1]
    assert r.stop_price == pytest.approx(97.0)
    assert r.rr is not None and r.rr >= 1.5
    assert r.max_loss_pct_nav is None
    assert any("嚴格模式" in n for n in r.notes)


def test_stage1_topup_from_stage0() -> None:
    r = evaluate_channel1(
        _inp(held_stage=0, held_shares=10, stage0_avg_cost=98.0), _regime(), NOW
    )
    assert r.status == "ENTRY"
    assert r.target_shares == CH1_STAGE_SHARES[1] - 10


def test_stage1_topup_full_no_entry() -> None:
    r = evaluate_channel1(
        _inp(held_stage=0, held_shares=30, stage0_avg_cost=98.0), _regime(), NOW
    )
    assert r.status == "VETOED"


def test_zero_to_one_lock() -> None:
    r = evaluate_channel1(
        _inp(held_stage=0, held_shares=10, stage0_avg_cost=100.0), _regime(), NOW
    )
    assert r.status == "VETOED"


@pytest.mark.parametrize("reg", ["B", "C", "UNKNOWN"])
def test_non_regime_a_blocked(reg: Regime) -> None:
    assert evaluate_channel1(_inp(), _regime(reg), NOW).status == "BLOCKED"


@pytest.mark.parametrize("day", [3, 4])  # 2026-12-03 週四、2026-12-04 週五
def test_non_regime_a_blocked_resolves_pin_unknown_on_pin_weekday(day: int) -> None:
    now = datetime(2026, 12, day, 12, 0, tzinfo=ET_TZ)
    r = evaluate_channel1(_inp(pin_noise=None), _regime("B"), now)
    assert r.status == "BLOCKED"
    assert r.pin_noise is not None and r.pin_noise.status == "UNKNOWN"


@pytest.mark.parametrize(("h", "m"), [(11, 29), (15, 20), (10, 0), (9, 40)])
def test_outside_window_blocked(h: int, m: int) -> None:
    now = datetime(2026, 12, 2, h, m, tzinfo=ET_TZ)
    assert evaluate_channel1(_inp(), _regime(), now).status == "BLOCKED"


def test_window_start_edge_allowed() -> None:
    now = datetime(2026, 12, 2, 11, 30, tzinfo=ET_TZ)
    assert evaluate_channel1(_inp(), _regime(), now).status == "ENTRY"


def test_common_veto_max_pain() -> None:
    r = evaluate_channel1(_inp(max_pain=80.0), _regime(), NOW)
    assert r.status == "VETOED"


def test_unknown_earnings_note_propagates() -> None:
    r = evaluate_channel1(_inp(earnings_date=None), _regime(), NOW)
    assert r.status == "ENTRY"
    assert any("財報日未知" in n for n in r.notes)


def test_pseudo_breakout_lock_and_exempt() -> None:
    assert (
        evaluate_channel1(_inp(skew_percentile=91.0), _regime(), NOW).status == "VETOED"
    )
    assert (
        evaluate_channel1(_inp(skew_percentile=90.0), _regime(), NOW).status == "ENTRY"
    )
    ex = _inp(skew_percentile=95.0, call_wall_reanchored_up=True)
    assert evaluate_channel1(ex, _regime(), NOW).status == "ENTRY"


def _wall_room_stage3(wall: float) -> Ch1Inputs:
    """第三段：牆距鎖為唯一可能的失敗項。"""
    return _stage3(
        spot=24.0,
        session_vwap=23.5,
        atr_15m=0.1,
        structure_invalidation=22.5,
        stock_gamma_flip=20.0,
        new_call_wall=wall,
        original_call_wall=22.0,
        call_wall=22.0,
        total_avg_cost=23.0,
        merged_stop_price=23.5,
        max_pain=23.5,
    )


def test_wall_room_lock_edge() -> None:
    # 恰好 1.5%（24.36/24）放行；1.49% 否決且為唯一失敗原因
    ok = evaluate_channel1(_wall_room_stage3(24.36), _regime(), NOW)
    assert ok.status == "ENTRY", ok.reasons
    low = evaluate_channel1(_wall_room_stage3(24.357), _regime(), NOW)
    assert low.status == "VETOED"
    assert len(low.reasons) == 1 and "牆距鎖" in low.reasons[0]


def test_wall_room_lock_sto_cap_stage1() -> None:
    low = _inp(call_wall=110.0, sto_cap_price=101.4)
    r = evaluate_channel1(low, _regime(), NOW)
    assert r.status == "VETOED" and any("牆距鎖" in x for x in r.reasons)


def test_risk_cap_and_floor() -> None:
    wide = _inp(structure_invalidation=91.0, call_wall=140.0)
    assert evaluate_channel1(wide, _regime(), NOW).status == "VETOED"
    edge = _inp(structure_invalidation=92.0, call_wall=140.0)
    r = evaluate_channel1(edge, _regime(), NOW)
    assert r.risk_per_share == pytest.approx(8.0)
    assert r.status == "ENTRY"
    floor = evaluate_channel1(
        _inp(atr_15m=0.1, structure_invalidation=99.5), _regime(), NOW
    )
    assert floor.risk_per_share == pytest.approx(2.0)


def test_stage1_momentum_and_d_rules() -> None:
    for m in (
        MomentumSnapshot(w=-1, d3=1, d=1, m65=1),
        MomentumSnapshot(w=1, d3=0, d=1, m65=1),
        MomentumSnapshot(w=1, d3=1, d=1, m65=-1),
        MomentumSnapshot(w=1, d3=1, d=-0.1, m65=1),
    ):
        assert evaluate_channel1(_inp(momentum=m), _regime(), NOW).status == "VETOED"
    zero = MomentumSnapshot(w=1, d3=1, d=0.0, m65=1)
    assert evaluate_channel1(_inp(momentum=zero), _regime(), NOW).status == "VETOED"
    gold = MomentumSnapshot(w=1, d3=1, d=0.5, m65=1, d_color="Golden")
    r = evaluate_channel1(_inp(momentum=gold), _regime(), NOW)
    assert r.status == "ENTRY" and any("Golden" in n for n in r.notes)


def test_stage1_flip_and_uoa() -> None:
    assert (
        evaluate_channel1(_inp(stock_gamma_flip=100.0), _regime(), NOW).status
        == "VETOED"
    )
    assert (
        evaluate_channel1(_inp(uoa_call_sweep_ladder=False), _regime(), NOW).status
        == "VETOED"
    )


def test_stage1_rr_threshold_and_strict() -> None:
    # reward 4 / risk 2.5*0.8=2.0 -> RR 2.0：一般通過、嚴格不過
    inp = _inp(call_wall=104.0, structure_invalidation=99.0)
    r = evaluate_channel1(inp, _regime(), NOW)
    assert r.status == "ENTRY" and r.rr == pytest.approx(2.0)
    assert any("未通過" in n for n in r.notes)
    s = evaluate_channel1(inp, _regime(), NOW, strict_mode=True)
    assert s.status == "VETOED"
    # reward 3 / risk 2 = 1.5 邊界
    edge = evaluate_channel1(
        _inp(call_wall=103.0, structure_invalidation=98.5), _regime(), NOW
    )
    assert edge.status == "ENTRY"
    below = evaluate_channel1(
        _inp(call_wall=102.9, structure_invalidation=98.5), _regime(), NOW
    )
    assert below.status == "VETOED"
    strict_ok = evaluate_channel1(
        _inp(call_wall=110.0, structure_invalidation=98.5),
        _regime(),
        NOW,
        strict_mode=True,
    )
    assert strict_ok.status == "ENTRY"
    assert "嚴格模式（R/R ≥ 2.20）通過" in strict_ok.notes
    assert not any("未通過" in n for n in strict_ok.notes)


def test_stage2_entry_uses_new_wall() -> None:
    r = evaluate_channel1(_stage2(), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons
    assert r.stage == 2 and r.target_shares == 40
    assert r.new_call_wall == 120.0
    assert r.reward_per_share == pytest.approx(10.0)
    assert r.rr == pytest.approx(10.0 / 4.0)


@pytest.mark.parametrize(
    "kw",
    [
        {"volume_breakout": False},
        {"old_wall_flipped_to_support": False},
        {"new_call_wall": 106.0},
        {"new_call_wall": 109.0},
        {"new_call_wall": 112.0},  # R/R 2.0/… 不足
        {"momentum": MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="Red")},
    ],
)
def test_stage2_vetoes(kw: dict[str, Any]) -> None:
    assert evaluate_channel1(_stage2(**kw), _regime(), NOW).status == "VETOED"


def _add_lock(spot: float, avg: float, atr: float, new_cw: float) -> Ch1Inputs:
    return _stage2(
        spot=spot,
        stage1_avg_cost=avg,
        atr_15m=atr,
        original_call_wall=spot - 0.5,
        call_wall=spot - 0.5,
        structure_invalidation=spot - 0.5,
        new_call_wall=new_cw,
        max_pain=spot - 0.5,
    )


def _has_add_lock(r: Any) -> bool:
    return any("1→2 鎖" in x for x in r.reasons)


def test_stage2_add_lock_ratio_branch_exact() -> None:
    # spot == avg×1.01（ATR 分支不成立：100 + 0.5×2.4 = 101.2 > 101）
    r = evaluate_channel1(_add_lock(101.0, 100.0, 2.4, 115.0), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons


def test_stage2_add_lock_atr_branch_exact() -> None:
    # spot == avg + 0.5×ATR（比例分支不成立：100×1.01 = 101 > 100.8）
    r = evaluate_channel1(_add_lock(100.8, 100.0, 1.6, 115.0), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons


def test_stage2_add_lock_both_fail() -> None:
    r = evaluate_channel1(_add_lock(100.7, 100.0, 1.6, 115.0), _regime(), NOW)
    assert r.status == "VETOED"
    assert _has_add_lock(r)
    assert len(r.reasons) == 1


def test_stage2_add_lock_atr_missing_fail_closed() -> None:
    r = evaluate_channel1(_add_lock(100.7, 100.0, 1.6, 115.0), _regime(), NOW)
    r2 = evaluate_channel1(
        replace(_add_lock(100.5, 100.0, 1.6, 115.0), atr_15m=None), _regime(), NOW
    )
    assert r.status == "VETOED" and r2.status == "VETOED"
    assert _has_add_lock(r2)


def test_stage2_rr_exact_boundary() -> None:
    # 風險 4.0（結構 106），報酬 8.8 → 2.20 通過；8.76 → 2.19 否決且唯一原因為 R/R
    ok = evaluate_channel1(_stage2(new_call_wall=118.8), _regime(), NOW)
    assert ok.status == "ENTRY", ok.reasons
    bad = evaluate_channel1(_stage2(new_call_wall=118.76), _regime(), NOW)
    assert bad.status == "VETOED"
    assert len(bad.reasons) == 1 and "第二段 R/R 不足" in bad.reasons[0]


def test_strict_rr_exact_boundary() -> None:
    # 風險 2.0，報酬 4.4 → 2.20；4.38 → 2.19
    ok = evaluate_channel1(
        _inp(call_wall=104.4, structure_invalidation=98.5),
        _regime(),
        NOW,
        strict_mode=True,
    )
    assert ok.status == "ENTRY", ok.reasons
    bad = evaluate_channel1(
        _inp(call_wall=104.38, structure_invalidation=98.5),
        _regime(),
        NOW,
        strict_mode=True,
    )
    assert bad.status == "VETOED"
    assert len(bad.reasons) == 1 and "R/R 不足" in bad.reasons[0]


@pytest.mark.parametrize("held", [3, -1, 4])
def test_invalid_or_full_held_stage_not_entry(held: int) -> None:
    r = evaluate_channel1(_inp(held_stage=held), _regime(), NOW)
    assert r.status == "BLOCKED" and r.target_shares == 0


def test_nan_d_vetoed() -> None:
    m = MomentumSnapshot(w=1, d3=1, d=float("nan"), m65=1)
    r = evaluate_channel1(_inp(momentum=m), _regime(), NOW)
    assert r.status == "VETOED" and any("日線 D" in x for x in r.reasons)


@pytest.mark.parametrize("bad", [None, float("nan")])
def test_structure_invalidation_missing_vetoed(bad: float | None) -> None:
    r = evaluate_channel1(_inp(structure_invalidation=bad), _regime(), NOW)
    assert r.status == "VETOED"
    assert any("結構失效線缺失" in x for x in r.reasons)


def test_stage3_entry_and_locks() -> None:
    r = evaluate_channel1(_stage3(), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons
    assert r.stage == 3 and r.target_shares == 30
    assert r.stop_price == 105.0
    assert r.risk_per_share == pytest.approx(112.0 - 105.0)


def test_stage3_rr_uses_merged_risk() -> None:
    inputs = _stage3()
    r = evaluate_channel1(inputs, _regime(), NOW)
    assert r.status == "ENTRY" and r.stage == 3
    assert inputs.new_call_wall is not None and inputs.merged_stop_price is not None
    reward = inputs.new_call_wall - inputs.spot
    risk = inputs.spot - inputs.merged_stop_price
    assert r.risk_per_share == pytest.approx(risk)
    assert r.rr == pytest.approx(reward / risk)


def test_stage3_unlock_not_required_by_inputs_but_by_regime() -> None:
    r = evaluate_channel1(_stage3(), _regime(unlock=False), NOW)
    assert r.status == "VETOED"


@pytest.mark.parametrize(
    "kw",
    [
        {"spot": 119.5},  # 119.4 = 120*(1-0.5%)
        {"total_avg_cost": 112.0},
        {"merged_stop_price": 103.0},
    ],
)
def test_stage3_vetoes(kw: dict[str, Any]) -> None:
    assert evaluate_channel1(_stage3(**kw), _regime(), NOW).status == "VETOED"


def _confirmed_sto(symbol: str, strike: float) -> StoCapRecord:
    return verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                symbol, "2026-12-24", strike, 20, 4000, 1200, "2026-12-01"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2400,
        confirmed_trade_date="2026-12-02",
    )


@pytest.mark.parametrize("squeeze_status", ["⚪ 解除", "Release"])
def test_acceptance_scenario_1_tsla_release_passes_stage1(
    squeeze_status: str,
) -> None:
    """驗收情境 1（TSLA）：「⚪ 解除」／Release 不影響第一段純數值正動能進場。"""
    m = MomentumSnapshot(
        w=25.78,
        d3=23.87,
        d=30.3,
        m65=8.5,
        d_color="LightBlue",
        d_squeeze_status=squeeze_status,
    )
    r = evaluate_channel1(_inp(symbol="TSLA", momentum=m), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons
    assert r.entry_kind == "STANDARD"


@pytest.mark.parametrize(
    ("dte", "post_market_is_sto", "expected_status", "note_needle"),
    [
        (0, None, "WEEKLY_PIN_NOISE", "STO 短週期釘住雜訊"),
        (3, None, "INTRAWEEK_PRESSURE", "STO 週內壓力參考"),
        (14, None, "PROVISIONAL_CAP_WARNING", "STO 暫定封頂警示"),
        (14, True, "PENDING_NEXT_DAY_OI", "STO 待次日 OI 驗證"),
    ],
)
def test_non_confirmed_sto_records_never_veto_ch1(
    dte: int,
    post_market_is_sto: bool | None,
    expected_status: str,
    note_needle: str,
) -> None:
    """未升級為 CONFIRMED_HARD_CAP 的四種 STO 狀態皆僅附註與標記，不限制空間或阻擋進場。"""
    rec = create_intraday_sto_cap(
        "NET", "2026-12-18", 101.0, dte, 1500, 1000, "2026-12-01"
    )
    if post_market_is_sto is True:
        rec = review_sto_cap_post_market(rec, post_market_is_sto=True)
    assert rec.status == expected_status

    r = evaluate_channel1(
        _inp(symbol="NET", call_wall=110.0, sto_cap_records=(rec,)), _regime(), NOW
    )
    assert r.status == "ENTRY", r.reasons
    assert r.sto_cap_status == expected_status
    assert r.sto_cap_strike == 101.0
    assert any(note_needle in n for n in r.notes), r.notes


def test_confirmed_hard_cap_blocks_when_room_insufficient_and_allows_when_wide() -> (
    None
):
    """ARM 兩階段確認硬封頂：空間不足 1.5% 則牆距鎖否決；空間足夠則放行並標記。"""
    tight = _confirmed_sto("ARM", 101.4)
    r_tight = evaluate_channel1(
        _inp(symbol="ARM", call_wall=110.0, sto_cap_records=(tight,)), _regime(), NOW
    )
    assert r_tight.status == "VETOED"
    assert any("牆距鎖" in x for x in r_tight.reasons)
    assert r_tight.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert r_tight.sto_cap_strike == 101.4

    wide = _confirmed_sto("ARM", 105.0)
    r_wide = evaluate_channel1(
        _inp(symbol="ARM", call_wall=110.0, sto_cap_records=(wide,)), _regime(), NOW
    )
    assert r_wide.status == "ENTRY", r_wide.reasons
    assert r_wide.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert r_wide.sto_cap_strike == 105.0
    assert r_wide.reward_per_share == pytest.approx(5.0)


def test_stage2_sto_confirmed_blocks_provisional_passes() -> None:
    """第二段同樣只受 CONFIRMED_HARD_CAP 限制，不受暫定警示阻擋。"""
    prov = create_intraday_sto_cap(
        "NET", "2026-12-18", 111.0, 14, 1500, 1000, "2026-12-01"
    )
    r_prov = evaluate_channel1(_stage2(sto_cap_records=(prov,)), _regime(), NOW)
    assert r_prov.status == "ENTRY", r_prov.reasons
    assert r_prov.sto_cap_status == "PROVISIONAL_CAP_WARNING"

    conf = _confirmed_sto("ARM", 111.0)
    r_conf = evaluate_channel1(_stage2(sto_cap_records=(conf,)), _regime(), NOW)
    assert r_conf.status == "VETOED"
    assert any("牆距鎖" in x for x in r_conf.reasons)
    assert r_conf.sto_cap_status == "CONFIRMED_HARD_CAP"


def test_stage2_and_stage3_enforce_gamma_flip() -> None:
    assert (
        evaluate_channel1(_stage2(stock_gamma_flip=110.0), _regime(), NOW).status
        == "VETOED"
    )
    assert (
        evaluate_channel1(_stage3(stock_gamma_flip=112.0), _regime(), NOW).status
        == "VETOED"
    )


def test_stage3_merged_stop_width_cap_8pct() -> None:
    # spot=112.0, merged_stop_price=102.0 -> 風險 10.0 = 8.93% > 8.0%
    r = evaluate_channel1(
        _stage3(total_avg_cost=100.0, merged_stop_price=102.0), _regime(), NOW
    )
    assert r.status == "VETOED"
    assert any("第三段風險" in x and "8.0%" in x for x in r.reasons)


def test_stage3_decoupled_from_cc_unlock() -> None:
    # CC 封鎖（unlock_full_cc=False）但積極多頭解鎖（unlock_aggressive_equity=True）→ 第三段放行
    r_ok = evaluate_channel1(_stage3(), _regime(unlock=True, unlock_cc=False), NOW)
    assert r_ok.status == "ENTRY", r_ok.reasons
    # 積極多頭未解鎖（unlock_aggressive_equity=False）即使 CC 解鎖 → 第三段仍擋下
    r_blocked = evaluate_channel1(_stage3(), _regime(unlock=False, unlock_cc=True), NOW)
    assert r_blocked.status == "VETOED"
    assert any("unlock_aggressive_equity" in x for x in r_blocked.reasons)


def test_ch1_session_vwap_m15_and_heavy_put_bto_guards() -> None:
    assert evaluate_channel1(_inp(session_vwap=100.0), _regime(), NOW).status == "ENTRY"
    assert (
        evaluate_channel1(_inp(session_vwap=101.0), _regime(), NOW).status == "VETOED"
    )
    assert evaluate_channel1(_inp(session_vwap=0.0), _regime(), NOW).status == "VETOED"
    r_none = evaluate_channel1(_inp(session_vwap=None), _regime(), NOW)
    assert r_none.status == "VETOED"
    assert any("VWAP" in x for x in r_none.reasons)
    assert (
        evaluate_channel1(_inp(session_vwap=float("nan")), _regime(), NOW).status
        == "VETOED"
    )

    m_ok = MomentumSnapshot(w=1, d3=1, d=1, m65=1, m15=0.1, d_color="LightBlue")
    assert evaluate_channel1(_inp(momentum=m_ok), _regime(), NOW).status == "ENTRY"
    for bad_m15 in (0.0, -0.5, float("nan")):
        m_bad = MomentumSnapshot(
            w=1, d3=1, d=1, m65=1, m15=bad_m15, d_color="LightBlue"
        )
        assert (
            evaluate_channel1(_inp(momentum=m_bad), _regime(), NOW).status == "VETOED"
        )

    assert (
        evaluate_channel1(_inp(has_heavy_put_bto=True), _regime(), NOW).status
        == "VETOED"
    )


def test_ch1_missing_vwap_is_sole_reject_reason() -> None:
    r = evaluate_channel1(_inp(session_vwap=None), _regime(), NOW)
    assert r.status == "VETOED"
    assert list(r.reasons) == ["現價低於當日 VWAP（或 VWAP 缺失／無效）"]


def test_ch1_resolve_sto_cap_rejects_non_positive_and_below_spot_info() -> None:
    # 非正數 sto_cap_price 不應被當作硬封頂
    r_zero = evaluate_channel1(_inp(sto_cap_price=0.0), _regime(), NOW)
    assert r_zero.status == "ENTRY"
    assert r_zero.sto_cap_status is None

    # strike <= spot 的非硬封頂警示應被過濾，不附註亦不設 sto_cap_status
    below = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 99.0, 14, 1500, 1000, "2026-12-01"
    )
    r_below = evaluate_channel1(_inp(sto_cap_records=(below,)), _regime(), NOW)
    assert r_below.status == "ENTRY"
    assert r_below.sto_cap_status is None
    assert not any("99.00" in n for n in r_below.notes)
