"""通道 4 路徑 C（財報後 PEAD 零股）純函式評估器單元測試；每個測試只改動全通過夾具的一個輸入。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from market_analysis.hy_oas_throttle import TIER_CAUTION, tier_badge
from market_analysis.push_engine.channel4_catalyst_rebound import (
    Ch4Evaluation,
    Ch4PathCInputs,
    evaluate_channel4,
    evaluate_channel4_path_c,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import RegimeDecision, route_regime
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs
from market_analysis.push_engine.sto_cap import (
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
FLIP = 10000.0
GOOD_QUALITY = DataQuality(
    max_pain_degraded=False,
    using_cached_data=False,
    gex_age_minutes=5.0,
    micro_15m_available=True,
)
REGIME_A: RegimeDecision = route_regime(FLIP * 1.02, FLIP, 15.0, 0.9, False)
REGIME_C: RegimeDecision = route_regime(FLIP * 0.98, FLIP, 25.0, 1.15, False)
REGIME_B_DEEP: RegimeDecision = route_regime(FLIP * 0.985, FLIP, 18.0, 0.95, False)


def _inputs(**overrides: Any) -> Ch4PathCInputs:
    defaults: dict[str, Any] = {
        "symbol": "TEST",
        "spot": 500.0,
        "nav": 1_000_000.0,
        "atr_15m": 2.0,
        "session_vwap": 498.0,
        "stock_gamma_flip": 490.0,
        "near_pos_gex_invalidation_line": None,
        "momentum": MomentumSnapshot(m65=0.5, m15=0.4),
        "max_pain": 480.0,
        "quality": GOOD_QUALITY,
        "ex_weekly_call_wall": 530.0,
        "days_since_t0": 0,
        "t0_gap_pct": 5.0,
        "double_beat": True,
        "guidance_raised": True,
        "iv_crush_pct": 25.0,
        "ivr": None,
        "orb60_high": 495.0,
        "t0_body_mid": 480.0,
        "rvol_15m": 1.5,
        "has_new_uoa": False,
        "new_uoa_min_dte": None,
        "current_non_boxx_equity": 0.0,
        "core_index_equity": 0.0,
        "rolling_30d_mdd": -0.01,
        "mdd_level": "NORMAL",
    }
    defaults.update(overrides)
    return Ch4PathCInputs(**defaults)


def _eval(
    regime: RegimeDecision = REGIME_A, now: datetime = NOW_ET, **overrides: Any
) -> Ch4Evaluation:
    return evaluate_channel4_path_c(_inputs(**overrides), regime, now)


def _vetoed(ev: Ch4Evaluation, fragment: str, *, only: bool = False) -> None:
    """斷言被否決且原因含 fragment；only=True 時要求它是唯一原因。"""
    assert ev.status == "VETOED"
    assert ev.ch4_path == "C"
    assert any(fragment in r for r in ev.reasons), ev.reasons
    if only:
        assert len(ev.reasons) == 1, ev.reasons


def test_all_passing_fixture_entry() -> None:
    ev = _eval()
    assert ev.status == "ENTRY"
    assert ev.ch4_path == "C"
    assert ev.entry_kind == "CH4_PEAD"
    assert ev.channel == "CH4"
    assert ev.momentum_path_a is False
    assert ev.target_shares >= 1
    assert ev.stop_price == 497.0
    assert ev.new_call_wall == 530.0
    assert ev.allow_covered_call is False
    assert ev.allow_inverse_3x is False
    joined = "\n".join(ev.notes)
    assert "跳空壓力" in joined
    assert (
        "零股催化反彈部位嚴禁開立 Covered Call（CC）或買入 −3x 反向槓桿 ETF" in ev.notes
    )
    assert (
        "路徑 C（財報後 PEAD 零股）：浮盈 +2.5% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖"
        in ev.notes
    )
    assert "催化分級：實質雙 beat＋上修指引" in ev.notes


def test_path_c_core_index_equity_not_crowded_out_in_regime_a() -> None:
    # 總非 BOXX 權益達 $600k (60% NAV)，其中 $500k 為核心 SPY/QQQ，通道 4 仍不被排擠
    ev = _eval(current_non_boxx_equity=600_000.0, core_index_equity=500_000.0)
    assert ev.status == "ENTRY"
    assert ev.target_shares >= 1


def test_price_exactly_450_vetoed_and_above_passes() -> None:
    _vetoed(
        _eval(
            spot=450.0,
            session_vwap=449.0,
            stock_gamma_flip=440.0,
            orb60_high=448.0,
            ex_weekly_call_wall=480.0,
            max_pain=430.0,
            t0_body_mid=440.0,
        ),
        "股價未高於 $450",
    )
    ok = _eval(
        spot=450.01,
        session_vwap=449.0,
        stock_gamma_flip=440.0,
        orb60_high=448.0,
        ex_weekly_call_wall=480.0,
        max_pain=430.0,
    )
    assert ok.status == "ENTRY"


@pytest.mark.parametrize("d", [4, None, True, -1])
def test_days_since_t0_invalid(d: Any) -> None:
    _vetoed(_eval(days_since_t0=d), "財報 T0 未知或已逾 T+3")


def test_days_since_t0_boundary_3_passes() -> None:
    assert _eval(days_since_t0=3, max_pain=410.0).status == "ENTRY"


@pytest.mark.parametrize(
    "gap,ok",
    [(2.99, False), (3.0, True), (12.0, True), (12.01, False), (math.nan, False)],
)
def test_gap_bounds(gap: float, ok: bool) -> None:
    ev = _eval(t0_gap_pct=gap)
    if ok:
        assert ev.status == "ENTRY"
    else:
        _vetoed(ev, "T0 跳空幅度")


def test_gap_none_vetoed() -> None:
    _vetoed(_eval(t0_gap_pct=None), "T0 跳空幅度")


@pytest.mark.parametrize(
    "field,value",
    [
        ("double_beat", None),
        ("double_beat", False),
        ("guidance_raised", None),
        ("guidance_raised", False),
    ],
)
def test_catalyst_grade(field: str, value: Any) -> None:
    _vetoed(_eval(**{field: value}), "催化分級未達實質雙 beat＋上修指引")


def test_spot_equal_flip_vetoed() -> None:
    _vetoed(_eval(stock_gamma_flip=500.0), "Gamma Flip")


def test_flip_missing_or_nan_vetoed() -> None:
    _vetoed(_eval(stock_gamma_flip=None), "Gamma Flip")
    _vetoed(_eval(stock_gamma_flip=math.nan), "Gamma Flip")


def test_iv_crush_just_below_vetoed() -> None:
    _vetoed(_eval(iv_crush_pct=19.99, ivr=None), "IV 未明顯壓縮")


def test_iv_crush_exact_threshold_passes() -> None:
    assert _eval(iv_crush_pct=20.0, ivr=None).status == "ENTRY"


def test_ivr_only_passes_below_60() -> None:
    assert _eval(iv_crush_pct=None, ivr=59.9).status == "ENTRY"


def test_ivr_60_vetoed() -> None:
    _vetoed(_eval(iv_crush_pct=None, ivr=60.0), "IV 未明顯壓縮")


def test_vol_both_missing_vetoed() -> None:
    _vetoed(_eval(iv_crush_pct=None, ivr=None), "IV 未明顯壓縮")
    _vetoed(_eval(iv_crush_pct=math.nan, ivr=math.nan), "IV 未明顯壓縮")


def test_uoa_dte_13_vetoed() -> None:
    _vetoed(_eval(has_new_uoa=True, new_uoa_min_dte=13), "新 UOA")


def test_uoa_dte_14_passes() -> None:
    assert _eval(has_new_uoa=True, new_uoa_min_dte=14).status == "ENTRY"


def test_uoa_unknown_vetoed() -> None:
    _vetoed(_eval(has_new_uoa=None), "新 UOA 狀態未知", only=True)


def test_uoa_true_dte_missing_vetoed() -> None:
    _vetoed(_eval(has_new_uoa=True, new_uoa_min_dte=None), "新 UOA")


def test_vwap_missing_and_below() -> None:
    _vetoed(_eval(session_vwap=None), "VWAP")
    _vetoed(_eval(session_vwap=500.01, atr_15m=2.0), "低於當日 VWAP")


def test_spot_below_orb_vetoed() -> None:
    _vetoed(_eval(orb60_high=500.01), "開盤 60 分鐘高點")


def test_orb_missing_vetoed() -> None:
    _vetoed(_eval(orb60_high=None), "開盤 60 分鐘高點")


def test_d1_spot_below_body_mid_vetoed() -> None:
    _vetoed(_eval(days_since_t0=1, t0_body_mid=500.5), "T0 實體中點")


def test_d1_body_mid_missing_vetoed() -> None:
    _vetoed(_eval(days_since_t0=1, t0_body_mid=None), "T0 實體中點")


def test_d0_body_mid_not_required() -> None:
    assert _eval(days_since_t0=0, t0_body_mid=None).status == "ENTRY"


def test_m15_zero_vetoed() -> None:
    _vetoed(_eval(momentum=MomentumSnapshot(m65=0.5, m15=0.0)), "65 分與 15 分")


def test_m65_missing_vetoed() -> None:
    _vetoed(_eval(momentum=MomentumSnapshot(m65=None, m15=0.4)), "65 分與 15 分")


def test_rvol_bounds() -> None:
    _vetoed(_eval(rvol_15m=1.29), "相對量能", only=True)
    assert _eval(rvol_15m=1.3).status == "ENTRY"
    _vetoed(_eval(rvol_15m=None), "相對量能")
    _vetoed(_eval(rvol_15m=math.nan), "相對量能")


def test_room_below_min_vetoed() -> None:
    # 500 → 512.4 為 2.48% 空間
    _vetoed(_eval(ex_weekly_call_wall=512.4), "上方有效空間")


def test_room_at_min_passes() -> None:
    assert _eval(ex_weekly_call_wall=512.5).status == "ENTRY"


def test_call_wall_missing_or_not_above_spot_vetoed() -> None:
    _vetoed(_eval(ex_weekly_call_wall=None), "Call Wall")
    _vetoed(_eval(ex_weekly_call_wall=500.0), "Call Wall")


def _confirmed_cap(strike: float) -> Any:
    rec = create_intraday_sto_cap(
        "TEST", "2026-12-24", strike, 20, 4000, 1200, "2026-12-03"
    )
    pending = review_sto_cap_post_market(rec, post_market_is_sto=True)
    return verify_sto_cap_next_day_oi(
        pending, next_day_oi=2400, confirmed_trade_date="2026-12-04"
    )


def test_confirmed_sto_cap_lowers_ceiling() -> None:
    ev = _eval(sto_cap_records=(_confirmed_cap(520.0),))
    assert ev.status == "ENTRY"
    assert ev.new_call_wall == 520.0
    assert ev.sto_cap_status == "CONFIRMED_HARD_CAP"


def test_confirmed_sto_cap_too_close_vetoes_room() -> None:
    _vetoed(_eval(sto_cap_records=(_confirmed_cap(510.0),)), "上方有效空間")


def test_data_quality_vetoes() -> None:
    _vetoed(_eval(quality=replace(GOOD_QUALITY, using_cached_data=True)), "快取")
    _vetoed(_eval(quality=replace(GOOD_QUALITY, gex_age_minutes=None)), "年齡未知")
    _vetoed(_eval(quality=replace(GOOD_QUALITY, gex_age_minutes=30.1)), "過期")
    _vetoed(
        _eval(quality=replace(GOOD_QUALITY, gex_age_minutes=math.nan)), "過期或無效"
    )
    _vetoed(_eval(quality=replace(GOOD_QUALITY, micro_15m_available=False)), "15 分 K")


def test_earnings_veto_not_applied() -> None:
    # 路徑 C 解鎖 72 小時財報隔離；輸入本就不含財報日
    assert _eval(days_since_t0=0).status == "ENTRY"


def test_max_pain_missing_or_degraded_vetoed() -> None:
    _vetoed(_eval(max_pain=None), "Max Pain 缺失")
    _vetoed(_eval(quality=replace(GOOD_QUALITY, max_pain_degraded=True)), "降級")


def test_max_pain_d1_19_9_passes() -> None:
    # (500 − 400.5)/500 = 19.9%
    assert _eval(days_since_t0=1, max_pain=400.5).status == "ENTRY"


def test_max_pain_d2_19_9_vetoed() -> None:
    _vetoed(_eval(days_since_t0=2, max_pain=400.5), "Max Pain 正乖離")


def test_max_pain_d1_over_20_vetoed() -> None:
    _vetoed(_eval(days_since_t0=1, max_pain=399.0), "Max Pain 正乖離")


def test_stop_tight_vwap_higher_than_normal() -> None:
    # normal = 500 − max(3.0, 12.5) = 487.5；tight = 498 − 1.0 = 497.0
    ev = _eval(session_vwap=498.0, atr_15m=2.0)
    assert ev.stop_price == 497.0
    assert ev.risk_per_share == 3.0


def test_stop_normal_wins_when_vwap_far_below() -> None:
    # spot 500, VWAP 480 → tight = 480 − 1.0 = 479.0；normal = 487.5 → 取 487.5
    ev = _eval(session_vwap=480.0, atr_15m=2.0, orb60_high=480.0)
    assert ev.status == "ENTRY"
    assert ev.stop_price == 487.5


def test_stop_half_up_rounding() -> None:
    # tight = 498.01 − 0.5×2.01 = 497.005 → 497.01（HALF_UP）；normal = 487.5
    ev = _eval(session_vwap=498.01, atr_15m=2.01)
    assert ev.stop_price == 497.01


_T0_NOTE = "T+0 停損超標：本日放棄，T+1 起依當時價位重新評估（無專屬追蹤）"


def test_t0_stop_too_wide_note_does_not_promise_tracking() -> None:
    ev = _eval(session_vwap=440.0, atr_15m=40.0, orb60_high=440.0)
    assert _T0_NOTE in ev.notes
    assert all("回踩追蹤" not in n for n in ev.notes)


def test_stop_width_over_limit_vetoed_with_t1_note() -> None:
    # ATR15 = 40 → normal 距離 60（12%）；tight = 498 − 20 = 478 → 停損 = max(440, 478) = 478（4.4%）
    # 要超標需 VWAP 低且 ATR 大：VWAP 440、ATR 40 → tight 420、normal 440 → 12%
    ev = _eval(session_vwap=440.0, atr_15m=40.0, orb60_high=440.0)
    _vetoed(ev, "停損寬度")
    assert any("超過上限 8.5%" in r for r in ev.reasons)
    assert _T0_NOTE in ev.notes


def test_stop_width_over_limit_d1_no_t1_note() -> None:
    ev = _eval(
        session_vwap=440.0,
        atr_15m=40.0,
        orb60_high=440.0,
        days_since_t0=1,
        t0_body_mid=440.0,
    )
    _vetoed(ev, "停損寬度")
    assert _T0_NOTE not in ev.notes


def test_atr_missing_vetoed() -> None:
    _vetoed(_eval(atr_15m=None), "ATR")
    _vetoed(_eval(atr_15m=0.0), "ATR")
    _vetoed(_eval(atr_15m=math.nan), "ATR")


def test_rr_exactly_one_passes() -> None:
    # 停損 487.5（risk 12.5）搭配 CW 512.5（reward 12.5）→ R/R 恰為 1.0
    ev = _eval(session_vwap=480.0, orb60_high=480.0, ex_weekly_call_wall=512.5)
    assert ev.status == "ENTRY"
    assert ev.rr is not None and abs(ev.rr - 1.0) < 1e-9


def test_rr_099_vetoed() -> None:
    # 空間門檻 2.5% 與 R/R 需分離：spot 500、risk 12.5（無 tight）→ 需 reward 12.5 才 1.0
    # 以 GEX 失效線抬高風險：invalidation 485 → risk 15；ceiling 514.85 → R/R 0.99，空間 2.97% 通過
    ev = _eval(
        session_vwap=480.0,
        orb60_high=480.0,
        near_pos_gex_invalidation_line=485.0,
        ex_weekly_call_wall=514.85,
    )
    _vetoed(ev, "R/R")


def test_sizing_zero_shares_vetoed() -> None:
    ev = _eval(nav=1_000.0)
    _vetoed(ev, "名目上限或風險預算不足以買進 1 股", only=True)
    assert ev.target_shares == 0


def test_time_gate_10_44_blocked_10_45_not() -> None:
    early = _eval(now=NOW_ET.replace(hour=10, minute=44))
    assert early.status == "BLOCKED"
    assert early.ch4_path is None
    assert "路徑 C：開盤未滿 75 分鐘" in early.reasons
    ok = _eval(now=NOW_ET.replace(hour=10, minute=45))
    assert ok.status == "ENTRY"


def test_regime_c_blocked_same_messages_as_evaluate_channel4() -> None:
    ref = evaluate_channel4(base_ch4_inputs(), REGIME_C, NOW_ET)
    ev = _eval(regime=REGIME_C)
    assert ev.status == "BLOCKED"
    assert ev.ch4_path is None
    assert ev.reasons == ref.reasons


def test_force_liquidate_blocked_same_messages() -> None:
    kw: dict[str, Any] = {"rolling_30d_mdd": -0.20, "mdd_level": "RED"}
    ref = evaluate_channel4(base_ch4_inputs(**kw), REGIME_A, NOW_ET)
    ev = _eval(**kw)
    assert ref.status == "BLOCKED"
    assert ev.status == "BLOCKED"
    assert ev.reasons == ref.reasons


def test_active_ticker_blocked() -> None:
    ev = _eval(ch4_active_ticker="NVDA")
    assert ev.status == "BLOCKED"
    assert any("NVDA" in r for r in ev.reasons)


def test_reduced_sizing_note_in_deep_b() -> None:
    assert REGIME_B_DEEP.ch4_reduced_sizing is True
    ev = _eval(regime=REGIME_B_DEEP)
    assert ev.status == "ENTRY"
    assert ev.ch4_reduced_sizing is True
    assert any("減半零股額度" in n for n in ev.notes)


def test_invalid_spot_vetoed() -> None:
    ev = _eval(spot=math.nan)
    assert ev.status == "VETOED"
    assert ev.ch4_path == "C"


def test_path_c_unavailable_hy_note_has_no_badge() -> None:
    def _run(available: bool) -> Ch4Evaluation:
        return evaluate_channel4_path_c(
            _inputs(),
            REGIME_A,
            NOW_ET,
            hy_oas_tier=TIER_CAUTION,
            hy_oas_hysteresis_locked=True,
            hy_oas_available=available,
        )

    unavailable, real = _run(False), _run(True)
    assert real.status == "ENTRY"
    assert tier_badge(TIER_CAUTION) in "\n".join(real.notes)
    text = "\n".join((*unavailable.notes, *unavailable.reasons))
    assert "HY OAS 資料不可用（保守處理）" in text
    assert tier_badge(TIER_CAUTION) not in text
    assert (unavailable.status, unavailable.target_shares) == (
        real.status,
        real.target_shares,
    )
