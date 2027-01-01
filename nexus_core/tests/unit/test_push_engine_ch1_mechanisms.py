"""Tier 1 附加機制（慢牛豁免、回踩、即期釘住）單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from market_analysis.push_engine.ch1_mechanisms import (
    PinNoiseResult,
    classify_pin_noise,
    slow_bull_stage1_exempt,
    spot_geometry,
)
from market_analysis.push_engine.channel1_right_side import (
    CH1_RISK_ATR15_MULT,
    CH1_RISK_MAX_PCT,
    CH1_RISK_MIN_PCT,
    Ch1Inputs,
    evaluate_channel1,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import (
    DataQuality,
    EntryEvaluation,
    MomentumSnapshot,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.sto_cap import (
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

TUE = datetime(2026, 12, 1, 12, 0, tzinfo=ET_TZ)
WED = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
THU = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
FRI = datetime(2026, 12, 4, 12, 0, tzinfo=ET_TZ)
NAN = float("nan")

PROFILE: dict[float, float] = {
    95.0: -1e6,
    97.5: 2e6,
    100.0: 5e6,
    102.0: 1e6,
    106.0: 8e6,
    110.0: 3e6,
}
D_ZERO = MomentumSnapshot(w=1, d3=1, d=0.0, m65=1)


def _regime() -> RegimeDecision:
    return RegimeDecision(
        regime="A",
        spx_buffer_pct=2.0,
        unlock_full_cc=True,
        allow_channel1=True,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        unlock_aggressive_equity=True,
    )


def _run(
    inputs: Ch1Inputs, now: datetime = TUE, *, strict: bool = False
) -> EntryEvaluation:
    return evaluate_channel1(inputs, _regime(), now, strict_mode=strict)


def _bull(**kw: Any) -> Ch1Inputs:
    """豁免驗收案例 1：risk 恰為 2%·S，空間 1.3%。"""
    base = Ch1Inputs(
        symbol="TEST",
        spot=100.0,
        session_vwap=97.0,
        atr_15m=0.5,
        call_wall=101.30,
        prev_call_wall=100.50,
        sto_cap_price=None,
        structure_invalidation=99.0,
        stock_gamma_flip=96.0,
        skew_percentile=50.0,
        call_wall_reanchored_up=False,
        uoa_call_sweep_ladder=True,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue"),
        max_pain=95.0,
        earnings_date=date(2026, 12, 20),
        quality=DataQuality(False, False, 5.0, True),
    )
    return replace(base, **kw)


def _retest(**kw: Any) -> Ch1Inputs:
    """第一段回踩基準：現價貼近新牆（僅幾何失敗），無慢牛豁免。"""
    base = _bull(
        spot=105.0,
        atr_15m=0.8,
        call_wall=106.0,
        prev_call_wall=None,
        retest_old_wall=100.0,
        gex_profile=PROFILE,
        volume_breakout=True,
        structure_invalidation=103.0,
        max_pain=99.0,
    )
    return replace(base, **kw)


def _retest2(**kw: Any) -> Ch1Inputs:
    """第二段回踩基準：第二段非幾何條件全部通過。"""
    base = _retest(
        held_stage=1,
        held_shares=30,
        spot=101.0,
        original_call_wall=100.0,
        new_call_wall=103.15,
        call_wall=100.0,
        retest_old_wall=None,
        structure_invalidation=100.0,
        old_wall_flipped_to_support=True,
        stage1_avg_cost=99.0,
    )
    return replace(base, **kw)


def _has(texts: tuple[str, ...], part: str) -> bool:
    return any(part in t for t in texts)


# ── 慢牛豁免 ──


def test_slow_bull_exempt_entry_room_1_3_rr_0_65() -> None:
    r = _run(_bull())
    assert r.status == "ENTRY", r.reasons
    assert r.entry_kind == "SLOW_BULL_EXEMPT" and r.slow_bull_exempt
    assert r.target_shares == 30
    assert r.stop_price == pytest.approx(98.0)
    assert r.rr == pytest.approx(0.65)
    assert _has(r.notes, "慢牛豁免啟用")


def test_slow_bull_standard_entry_when_normal_thresholds_pass() -> None:
    # 只放大牆距使常態門檻也通過
    r = _run(_bull(call_wall=104.0))
    assert r.status == "ENTRY" and r.entry_kind == "STANDARD"


def test_slow_bull_not_applied_without_creep() -> None:
    r = _run(_bull(prev_call_wall=101.30))
    assert r.status == "VETOED" and not r.slow_bull_exempt
    assert _has(r.reasons, "牆距鎖")
    assert _has(r.reasons, "R/R 不足：需 ≥ 1.50")


def test_slow_bull_rr_boundary_0_60_passes() -> None:
    r = _run(_bull(call_wall=101.20))
    assert r.status == "ENTRY", r.reasons


def test_slow_bull_rr_0_595_vetoed() -> None:
    r = _run(_bull(call_wall=101.19))
    assert r.status == "VETOED"
    assert len(r.reasons) == 1 and "R/R 不足：需 ≥ 0.60" in r.reasons[0]


def test_slow_bull_requires_d_strictly_positive() -> None:
    # D = 0.0 仍通過第一段「D ≥ 0」，只讓豁免不成立
    r = _run(_bull(momentum=D_ZERO))
    assert r.status == "VETOED" and not r.slow_bull_exempt


def _check_kwargs(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "w": 1.0,
        "d3": 1.0,
        "d": 1.0,
        "spot": 100.0,
        "stock_gamma_flip": 96.0,
        "current_call_wall": 101.3,
        "prev_call_wall": 100.5,
    }
    base.update(kw)
    return base


def test_slow_bull_requires_wall_above_spot() -> None:
    # 牆仍較前日上移，僅「高於現價」不成立
    c = slow_bull_stage1_exempt(
        **_check_kwargs(current_call_wall=100.0, prev_call_wall=99.0)
    )
    assert not c.exempt and len(c.reasons) == 1


@pytest.mark.parametrize("field", ["w", "prev_call_wall", "current_call_wall"])
def test_slow_bull_nan_inputs_not_exempt(field: str) -> None:
    assert slow_bull_stage1_exempt(**_check_kwargs()).exempt
    assert not slow_bull_stage1_exempt(**_check_kwargs(**{field: NAN})).exempt


def test_slow_bull_stage2_isolated() -> None:
    # 豁免條件全部成立、第二段非 R/R 條件全部通過；R/R = 2/2 = 1.0
    r = _run(
        _bull(
            held_stage=1,
            held_shares=30,
            original_call_wall=99.0,
            new_call_wall=102.0,
            volume_breakout=True,
            old_wall_flipped_to_support=True,
            stage1_avg_cost=98.0,
        )
    )
    assert r.status == "VETOED" and not r.slow_bull_exempt
    assert _has(r.reasons, "第二段 R/R 不足")


def test_slow_bull_stage3_isolated() -> None:
    # 第三段各鎖通過；空間 1.3% 仍受常態 1.5% 牆距鎖
    r = _run(
        _bull(
            held_stage=2,
            held_shares=70,
            new_call_wall=101.3,
            total_avg_cost=98.0,
            merged_stop_price=99.0,
        )
    )
    assert r.status == "VETOED" and not r.slow_bull_exempt
    assert len(r.reasons) == 1 and "牆距鎖" in r.reasons[0]


def test_slow_bull_ignored_in_strict_mode() -> None:
    r = _run(_bull(), strict=True)
    assert r.status == "VETOED" and not r.slow_bull_exempt
    assert _has(r.reasons, "R/R 不足：需 ≥ 2.20")


@pytest.mark.parametrize("squeeze_status", ["⚪ 解除", "Release"])
def test_acceptance_scenario_1_tsla_release_passes_slow_bull_exempt(
    squeeze_status: str,
) -> None:
    """驗收情境 1（TSLA）：W=+25.78, 3D=+23.87, D=+30.3 且「⚪ 解除」／Release 通過慢牛豁免。"""
    c = slow_bull_stage1_exempt(
        w=25.78,
        d3=23.87,
        d=30.3,
        spot=100.0,
        stock_gamma_flip=96.0,
        current_call_wall=101.30,
        prev_call_wall=100.50,
        squeeze_status=squeeze_status,
    )
    assert c.exempt and c.reasons == ()

    tsla = _bull(
        symbol="TSLA",
        momentum=MomentumSnapshot(
            w=25.78,
            d3=23.87,
            d=30.3,
            m65=12.5,
            d_color="LightBlue",
            d_squeeze_status=squeeze_status,
        ),
    )
    r = _run(tsla)
    assert r.status == "ENTRY", r.reasons
    assert r.entry_kind == "SLOW_BULL_EXEMPT" and r.slow_bull_exempt


# ── 回踩 ──


def test_retest_ambush_stage1() -> None:
    r = _run(_retest())
    assert r.status == "WATCH" and r.watch_kind == "RETEST_AMBUSH"
    assert r.priority == "P2" and r.target_shares == 0
    assert r.entry_price is None and r.stop_price is None and r.reasons
    p = r.retest
    assert p is not None and not p.in_zone
    assert p.floor == 97.5
    assert p.failure_line == pytest.approx(97.1)
    assert p.mid == pytest.approx(98.75)
    assert p.rr == pytest.approx(3.625)
    assert p.upside_pct == pytest.approx(7.34, abs=0.01)


def test_retest_entry_in_zone_stage1() -> None:
    # prev_call_wall=None 讓豁免不成立；常態 R/R 1.35 < 1.50
    r = _run(
        _retest(
            spot=99.0,
            call_wall=101.7,
            prev_call_wall=None,
            momentum=MomentumSnapshot(w=1, d3=1, d=1.0, m65=1),
            structure_invalidation=98.0,
        )
    )
    assert r.status == "ENTRY" and r.entry_kind == "RETEST", r.notes
    assert r.priority == "P1" and r.entry_price == 99.0 and r.target_shares == 30
    assert r.stop_price == pytest.approx(97.0)
    assert r.rr == pytest.approx(1.35)
    assert r.reasons == ()


def _in_zone(**kw: Any) -> Ch1Inputs:
    """第一段區內進場基準（prev_call_wall=None 讓豁免不成立）。"""
    base = _retest(
        spot=99.0,
        call_wall=101.7,
        prev_call_wall=None,
        momentum=MomentumSnapshot(w=1, d3=1, d=1.0, m65=1),
        structure_invalidation=98.0,
    )
    return replace(base, **kw)


def test_retest_entry_respects_strict_mode() -> None:
    assert _run(_in_zone()).entry_kind == "RETEST"
    r = _run(_in_zone(), strict=True)
    assert r.status == "VETOED" and r.retest is None and r.watch_kind is None
    assert _has(r.notes, "strict 模式不適用回踩路徑")


def test_retest_respects_sto_cap() -> None:
    r = _run(_in_zone(sto_cap_price=100.5))
    assert r.status == "VETOED", r.reasons
    assert r.retest is not None and r.retest.current_call_wall == 100.5


def test_retest_caps_only_on_confirmed_hard_cap_not_provisional() -> None:
    """回踩牆位僅受 CONFIRMED_HARD_CAP 封頂；PROVISIONAL_CAP_WARNING 不封頂亦不阻擋。"""
    provisional = create_intraday_sto_cap(
        "NET", "2026-12-18", 100.5, 14, 1500, 1000, "2026-12-01"
    )
    assert provisional.status == "PROVISIONAL_CAP_WARNING"
    r_prov = _run(_in_zone(sto_cap_records=(provisional,)))
    assert r_prov.status == "ENTRY" and r_prov.entry_kind == "RETEST", r_prov.reasons
    assert r_prov.retest is not None and r_prov.retest.current_call_wall == 101.7
    assert r_prov.sto_cap_status == "PROVISIONAL_CAP_WARNING"
    assert r_prov.sto_cap_strike == 100.5
    assert _has(r_prov.notes, "STO 暫定封頂警示")

    confirmed = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "ARM", "2026-12-24", 100.5, 20, 4000, 1000, "2026-12-01"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2500,
        confirmed_trade_date="2026-12-02",
    )
    assert confirmed.status == "CONFIRMED_HARD_CAP"
    r_conf = _run(_in_zone(sto_cap_records=(confirmed,)))
    assert r_conf.status == "VETOED"
    assert r_conf.retest is not None and r_conf.retest.current_call_wall == 100.5
    assert r_conf.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert r_conf.sto_cap_strike == 100.5


def test_retest_in_zone_live_check_failure_vetoed() -> None:
    # 僅壓低新牆：區內即時 R/R = 1.5 / 2.0 = 0.75
    r = _run(_in_zone(call_wall=100.5))
    assert r.status == "VETOED"
    assert r.retest is not None and r.retest.in_zone
    assert _has(r.notes, "回踩區內即時條件不足：R/R 0.75")


def test_retest_below_floor_vetoed() -> None:
    # STO 上限 100.5：主路徑 R/R 不足（幾何失敗），封頂後仍高於舊牆與現價
    r = _run(_retest(spot=97.4, sto_cap_price=100.5, structure_invalidation=92.0))
    assert r.status == "VETOED"
    assert _has(r.notes, "已跌破回踩區下緣")


def test_retest_deep_knife_no_card() -> None:
    deep = _run(_retest(spot=109.0, call_wall=110.0, structure_invalidation=107.0))
    assert deep.status == "VETOED" and deep.retest is None
    assert _has(deep.notes, "深度接刀")
    # 對照：深度 7.89%
    ok = _run(_retest(spot=108.57, call_wall=110.0, structure_invalidation=107.0))
    assert ok.watch_kind == "RETEST_AMBUSH", ok.notes


@pytest.mark.parametrize("gex", [-1.0, 0.0, NAN])
def test_retest_requires_flipped_old_wall(gex: float) -> None:
    r = _run(_retest(gex_profile={**PROFILE, 100.0: gex}))
    assert r.status == "VETOED" and r.retest is None
    assert _has(r.notes, "尚未翻轉為正 GEX 支撐")


def test_retest_requires_volume_breakout() -> None:
    r = _run(_retest(volume_breakout=False))
    assert r.status == "VETOED" and _has(r.notes, "未偵測到放量突破")


def test_retest_rr_below_threshold_vetoed() -> None:
    # 僅放大 ATR15：預估風險 7.5、R/R 0.97（停損寬度仍未超限）
    r = _run(_retest(atr_15m=3.0))
    assert r.status == "VETOED"
    assert _has(r.notes, "預估回踩 R/R 0.97 未達 1.20")


def test_retest_stage1_uses_retest_old_wall_not_creep_wall() -> None:
    # 牆距與 R/R 不足使豁免路徑仍未過；creep 牆 104 不在 profile，若誤用即不出卡
    mom = MomentumSnapshot(w=1, d3=1, d=1.0, m65=1)
    r = _run(_retest(prev_call_wall=104.0, momentum=mom))
    assert r.retest is not None and r.retest.prev_call_wall == 100.0
    none = _run(_retest(prev_call_wall=104.0, momentum=mom, retest_old_wall=None))
    assert none.status == "VETOED" and none.retest is None


def test_retest_stage2_threshold_2_20() -> None:
    low = _run(_retest2(new_call_wall=102.75))  # plan R/R 2.0
    assert low.status == "VETOED", low.reasons
    assert low.retest is not None and low.retest.rr == pytest.approx(2.0)
    assert low.retest.threshold == 2.20
    ok = _run(_retest2(new_call_wall=103.15))  # plan R/R 2.2
    assert ok.status == "WATCH" and ok.watch_kind == "RETEST_AMBUSH", ok.notes


def test_retest_stage2_entry_replaces_spot_above_wall_rule() -> None:
    r = _run(
        _retest2(
            spot=99.0,
            new_call_wall=106.0,
            structure_invalidation=98.0,
            stage1_avg_cost=97.0,
        )
    )
    assert r.status == "ENTRY" and r.entry_kind == "RETEST", r.reasons
    assert r.stage == 2 and r.target_shares == 40
    assert r.rr == pytest.approx(3.5)


def test_exempt_entry_takes_precedence_over_retest() -> None:
    # 回踩輸入本身足以出預熱卡（R/R 1.42），但豁免已使第一段通過
    r = _run(_bull(retest_old_wall=98.5, gex_profile={98.5: 1e6}, volume_breakout=True))
    assert r.status == "ENTRY" and r.entry_kind == "SLOW_BULL_EXEMPT"
    assert r.retest is None and r.watch_kind is None


# ── 釘住雜訊（評估器） ──


def _pin(**kw: Any) -> PinNoiseResult:
    base: dict[str, Any] = {
        "today_et": date(2026, 12, 4),
        "now_utc": FRI.astimezone(timezone.utc),
        "spot": 100.0,
        "call_wall": 101.0,
        "payload_present": True,
        "as_of_utc": FRI.astimezone(timezone.utc) - timedelta(minutes=10),
        "as_of_et_date": date(2026, 12, 4),
        "complete": True,
        "evaluated_call_wall": 101.0,
        "weekly_expiries": [date(2026, 12, 4)],
        "monthly_expiry": date(2026, 12, 18),
        "monthly_target": date(2026, 12, 18),
        "weekly_oi_share": 0.62,
        "weekly_gex_share": 0.40,
        "ex_weekly_call_wall": 108.0,
    }
    base.update(kw)
    return classify_pin_noise(**base)


def _pinned(**kw: Any) -> Ch1Inputs:
    return _bull(call_wall=101.0, prev_call_wall=101.0, **kw)


def test_pin_noise_watch_friday() -> None:
    r = _run(_pinned(pin_noise=_pin()), FRI)
    assert r.status == "WATCH" and r.watch_kind == "PIN_NOISE"
    assert r.priority == "P2" and r.target_shares == 0
    assert r.entry_price is None and r.stop_price is None and r.reasons
    assert r.pin_noise is not None and r.pin_noise.is_weekly_pin_noise
    assert r.pin_noise.ex_weekly_upside_pct == pytest.approx(8.0)


def test_pin_noise_with_exemption_still_entry() -> None:
    r = _run(_bull(pin_noise=_pin(call_wall=101.3, evaluated_call_wall=101.3)), FRI)
    assert r.status == "ENTRY" and r.entry_kind == "SLOW_BULL_EXEMPT"
    assert r.pin_noise is not None and r.pin_noise.status == "NOISE"


def test_pin_unknown_friday_vetoed_no_watch() -> None:
    r = _run(_pinned(), FRI)
    assert r.status == "VETOED" and r.watch_kind is None
    assert _has(r.reasons, "即期釘住狀態未知")
    assert r.pin_noise is not None and r.pin_noise.status == "UNKNOWN"


def test_pin_none_on_tuesday_not_applicable() -> None:
    r = _run(_retest())
    assert r.pin_noise is None and r.watch_kind == "RETEST_AMBUSH"


def test_pin_thursday_applicable_wednesday_not() -> None:
    assert _has(_run(_pinned(), THU).reasons, "即期釘住狀態未知")
    wed = _run(_pinned(), WED)
    assert not _has(wed.reasons, "即期釘住狀態未知")
    assert wed.pin_noise is None


# ── 釘住雜訊（分類器） ──


def test_classify_threshold_exact_0_50_is_noise() -> None:
    assert _pin(weekly_oi_share=0.50, weekly_gex_share=0.10).status == "NOISE"


def test_classify_one_share_missing_other_below_is_unknown() -> None:
    assert _pin(weekly_oi_share=None, weekly_gex_share=0.40).status == "UNKNOWN"


def test_classify_both_below_clean() -> None:
    assert _pin(weekly_oi_share=0.49, weekly_gex_share=0.40).status == "CLEAN"


def test_classify_nan_share_unknown() -> None:
    r = _pin(weekly_oi_share=NAN, weekly_gex_share=0.40)
    assert r.status == "UNKNOWN" and r.weekly_oi_share is None


@pytest.mark.parametrize(
    "kw",
    [
        {"as_of_utc": FRI - timedelta(minutes=61)},
        {"as_of_utc": FRI + timedelta(minutes=6)},
        {"as_of_utc": None},
        {"as_of_utc": datetime(2026, 12, 4, 16, 50)},  # naive
        {"as_of_et_date": date(2026, 12, 3)},
    ],
)
def test_classify_stale_as_of_unknown(kw: dict[str, Any]) -> None:
    r = _pin(**kw)
    assert r.status == "UNKNOWN" and r.reasons == ("釘住資料過期",)


@pytest.mark.parametrize("evaluated", [102.0, None, NAN])
def test_classify_call_wall_mismatch_unknown(evaluated: float | None) -> None:
    r = _pin(evaluated_call_wall=evaluated)
    assert r.status == "UNKNOWN" and r.reasons == ("CallWall 不一致",)
    assert r.weekly_call_wall is None


@pytest.mark.parametrize(
    "kw", [{"monthly_expiry": date(2026, 12, 11)}, {"monthly_target": None}]
)
def test_classify_monthly_mismatch_unknown(kw: dict[str, Any]) -> None:
    r = _pin(**kw)
    assert r.status == "UNKNOWN" and r.reasons == ("月線到期日不一致",)


def test_classify_no_dte_le_2_not_applicable() -> None:
    r = _pin(weekly_expiries=[date(2026, 12, 7), date(2026, 12, 3)])
    assert r.status == "NOT_APPLICABLE" and r.weekly_expiry is None


def test_classify_preserves_ex_weekly_when_expiry_none() -> None:
    no_near = _pin(weekly_expiries=[date(2026, 12, 7)])
    assert no_near.status == "NOT_APPLICABLE" and no_near.weekly_expiry is None
    assert no_near.ex_weekly_call_wall == 108.0
    assert no_near.ex_weekly_upside_pct == pytest.approx(8.0)

    mismatch = _pin(monthly_expiry=date(2026, 12, 11))
    assert mismatch.status == "UNKNOWN" and mismatch.weekly_expiry is None
    assert mismatch.ex_weekly_call_wall == 108.0
    assert mismatch.ex_weekly_upside_pct == pytest.approx(8.0)

    early = _pin(payload_present=False)
    assert early.ex_weekly_call_wall is None and early.ex_weekly_upside_pct is None


def test_classify_sets_weekly_call_wall() -> None:
    r = _pin()
    assert r.weekly_call_wall == 101.0
    assert r.weekly_expiry == date(2026, 12, 4) and r.weekly_dte == 0
    assert _pin(payload_present=False).weekly_call_wall is None


# ── 其他 ──


def test_spot_geometry_matches_evaluator() -> None:
    inputs = _bull()
    r = _run(inputs)
    room, risk, rr = spot_geometry(
        spot=inputs.spot,
        target=inputs.call_wall,
        atr_15m=inputs.atr_15m,
        structure_invalidation=inputs.structure_invalidation,
        risk_atr_mult=CH1_RISK_ATR15_MULT,
        risk_min_pct=CH1_RISK_MIN_PCT,
        risk_max_pct=CH1_RISK_MAX_PCT,
    )
    assert room == pytest.approx(1.3)
    assert risk == pytest.approx(r.risk_per_share)
    assert rr == pytest.approx(r.rr)
    assert spot_geometry(
        spot=100.0,
        target=None,
        atr_15m=NAN,
        structure_invalidation=99.0,
        risk_atr_mult=CH1_RISK_ATR15_MULT,
        risk_min_pct=CH1_RISK_MIN_PCT,
        risk_max_pct=CH1_RISK_MAX_PCT,
    ) == (None, None, None)
