"""HY OAS 三段式曝險節流閥純函式狀態機、上限解析與顯示格式單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Optional

import pytest

from market_analysis.hy_oas_throttle import (
    CAUTION_CORE_INDEX_CAP_BAND_PCT,
    CAUTION_CORE_INDEX_MAX_PCT,
    INITIAL_HY_OAS_STATE,
    REDUCE_BOXX_MIN_REGIME_A_PCT,
    REDUCE_BOXX_MIN_REGIME_B_PCT,
    SYSTEMIC_NON_BOXX_CAP_BAND_PCT,
    SYSTEMIC_NON_BOXX_MAX_PCT,
    THROTTLED_CH4_MAX_HOLD_DAYS,
    THROTTLED_CH4_MAX_LOSS_PCT_NAV,
    THROTTLED_CH4_MAX_NOMINAL_PCT,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasObservation,
    HyOasState,
    HyOasTier,
    classify_raw_tier,
    effective_throttle_tier,
    evaluate_hy_oas_throttle,
    format_hy_oas_action_flags,
    format_hy_oas_metrics_summary,
    format_hy_oas_status_line,
    format_hy_oas_summary_lines,
    is_cross_confirmed,
    meets_recovery_condition,
    resolve_throttle_caps,
    tier_badge,
)


def _obs(
    d: Optional[date],
    hy: Optional[float] = 350.0,
    hy_1m: Optional[float] = 10.0,
    ig: Optional[float] = 95.0,
    ig_1m: Optional[float] = 2.0,
    vts: Optional[float] = 0.90,
) -> HyOasObservation:
    return HyOasObservation(
        hy_oas=hy,
        hy_oas_1m=hy_1m,
        ig_oas=ig,
        ig_oas_1m=ig_1m,
        as_of_date=d,
        vts_ratio=vts,
    )


def test_classify_raw_tier_boundaries_and_fail_closed() -> None:
    # 常態區與各層級精準邊界
    assert classify_raw_tier(419.99, 59.99) == TIER_NORMAL
    assert classify_raw_tier(320.0, None) is None
    assert classify_raw_tier(420.0, 0.0) == TIER_CAUTION
    assert classify_raw_tier(350.0, 60.0) == TIER_CAUTION
    assert classify_raw_tier(449.99, 74.99) == TIER_CAUTION
    assert classify_raw_tier(450.0, 0.0) == TIER_REDUCE
    assert classify_raw_tier(350.0, 75.0) == TIER_REDUCE
    assert classify_raw_tier(549.99, 119.99) == TIER_REDUCE
    assert classify_raw_tier(550.0, 0.0) == TIER_SYSTEMIC
    assert classify_raw_tier(350.0, 120.0) == TIER_SYSTEMIC
    # 較嚴格層級優先
    assert classify_raw_tier(560.0, 65.0) == TIER_SYSTEMIC
    assert classify_raw_tier(425.0, 125.0) == TIER_SYSTEMIC

    # Fail-closed：缺值、bool、NaN、inf 一律不得誤判為 NORMAL
    assert classify_raw_tier(None, None) is None
    assert classify_raw_tier(None, 20.0) is None
    assert classify_raw_tier(float("nan"), 10.0) is None
    assert classify_raw_tier(float("inf"), 10.0) is None
    assert classify_raw_tier(True, 10.0) is None
    assert classify_raw_tier(350.0, False) is None
    # 水位缺值但 1M 達標仍可觸發對應層級
    assert classify_raw_tier(None, 60.0) == TIER_CAUTION
    assert classify_raw_tier(None, 75.0) == TIER_REDUCE
    assert classify_raw_tier(None, 120.0) == TIER_SYSTEMIC


def test_cross_confirm_and_recovery_boundaries() -> None:
    assert is_cross_confirmed(1.00, 14.99) is False
    assert is_cross_confirmed(1.0001, 0.0) is True
    assert is_cross_confirmed(0.85, 15.0) is True
    assert is_cross_confirmed(None, None) is False
    assert is_cross_confirmed(True, False) is False
    assert is_cross_confirmed(float("nan"), float("inf")) is False

    assert meets_recovery_condition(425.0, 39.99) is True
    assert meets_recovery_condition(425.01, 10.0) is False
    assert meets_recovery_condition(425.0, 40.0) is False
    assert meets_recovery_condition(400.0, None) is False
    assert meets_recovery_condition(None, 10.0) is False
    assert meets_recovery_condition(True, 10.0) is False
    assert meets_recovery_condition(400.0, float("nan")) is False


def test_observation_hy_ig_spread_properties() -> None:
    valid = _obs(date(2026, 12, 15), hy=462.0, hy_1m=80.0, ig=115.0, ig_1m=18.0)
    assert valid.hy_ig_spread == pytest.approx(347.0)
    assert valid.hy_ig_spread_1m == pytest.approx(62.0)

    missing_ig = _obs(date(2026, 12, 15), hy=462.0, hy_1m=80.0, ig=None, ig_1m=None)
    assert missing_ig.hy_ig_spread is None
    assert missing_ig.hy_ig_spread_1m is None

    nan_ig = _obs(date(2026, 12, 15), hy=462.0, hy_1m=80.0, ig=float("nan"), ig_1m=10.0)
    assert nan_ig.hy_ig_spread is None
    assert nan_ig.hy_ig_spread_1m == pytest.approx(70.0)


def test_invalid_or_stale_observations_preserve_prev_state() -> None:
    d1 = date(2026, 12, 10)
    s1 = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(d1, hy=460.0, hy_1m=80.0, ig_1m=20.0)
    )
    assert s1.effective_tier == TIER_REDUCE and s1.hysteresis_locked is True

    # 缺少或無效日期（含 datetime）不推進狀態
    assert evaluate_hy_oas_throttle(s1, _obs(None, hy=300.0, hy_1m=0.0)) == s1
    bad_dt: Any = datetime(2026, 12, 11, 16, 0)
    assert evaluate_hy_oas_throttle(s1, _obs(bad_dt, hy=300.0, hy_1m=0.0)) == s1
    # raw_tier 為 None 時 fail-closed，不推進恢復計數
    assert (
        evaluate_hy_oas_throttle(s1, _obs(d1 + timedelta(days=1), hy=None, hy_1m=0.0))
        == s1
    )
    # 較舊 FRED 日期直接忽略
    assert (
        evaluate_hy_oas_throttle(s1, _obs(d1 - timedelta(days=1), hy=300.0, hy_1m=0.0))
        == s1
    )


def test_same_fred_date_never_advances_breach_or_recovery_counters() -> None:
    d1 = date(2026, 12, 10)
    # Day 1 警戒無交叉確認 -> pending=CAUTION, consecutive=1
    s1 = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(d1, hy=425.0, hy_1m=20.0, ig_1m=5.0, vts=0.92)
    )
    assert s1.effective_tier == TIER_NORMAL
    assert s1.pending_tier == TIER_CAUTION
    assert s1.consecutive_breach_days == 1

    # 同日重複執行且仍無交叉確認：不得推進為 2 日確認，僅更新 vts_ratio
    s1_repeat = evaluate_hy_oas_throttle(
        s1, _obs(d1, hy=425.0, hy_1m=20.0, ig_1m=5.0, vts=0.95)
    )
    assert s1_repeat.effective_tier == TIER_NORMAL
    assert s1_repeat.pending_tier == TIER_CAUTION
    assert s1_repeat.consecutive_breach_days == 1
    assert s1_repeat.vts_ratio == pytest.approx(0.95)

    # 同日補進交叉確認（VTS > 1.00）-> 立即由 pending 升檔
    s1_cross = evaluate_hy_oas_throttle(
        s1_repeat, _obs(d1, hy=425.0, hy_1m=20.0, ig_1m=5.0, vts=1.02)
    )
    assert s1_cross.effective_tier == TIER_CAUTION
    assert s1_cross.pending_tier is None
    assert s1_cross.consecutive_breach_days == 0
    assert s1_cross.hysteresis_locked is True

    # 同日對 REDUCE pending 觸發 IG 1M >= 15 -> 升檔並啟用遲滯鎖定，且同步更新 IG 與 HY−IG 欄位
    d2 = date(2026, 12, 11)
    s2 = evaluate_hy_oas_throttle(
        s1_cross, _obs(d2, hy=460.0, hy_1m=20.0, ig=95.0, ig_1m=5.0, vts=0.95)
    )
    assert s2.pending_tier == TIER_REDUCE
    s2_cross = evaluate_hy_oas_throttle(
        s2, _obs(d2, hy=460.0, hy_1m=20.0, ig=110.0, ig_1m=15.0, vts=0.95)
    )
    assert s2_cross.effective_tier == TIER_REDUCE
    assert s2_cross.hysteresis_locked is True
    assert s2_cross.recovery_streak_days == 0
    assert s2_cross.ig_oas == pytest.approx(110.0)
    assert s2_cross.ig_oas_1m == pytest.approx(15.0)
    assert s2_cross.hy_ig_spread == pytest.approx(350.0)
    assert s2_cross.hy_ig_spread_1m == pytest.approx(5.0)

    # 恢復期間同一 FRED 日不得多計數
    d3 = date(2026, 12, 14)
    r1 = evaluate_hy_oas_throttle(
        s2_cross, _obs(d3, hy=380.0, hy_1m=10.0, ig_1m=0.0, vts=0.90)
    )
    assert r1.recovery_streak_days == 1
    r1_same = evaluate_hy_oas_throttle(
        r1, _obs(d3, hy=380.0, hy_1m=10.0, ig_1m=0.0, vts=0.88)
    )
    assert r1_same.recovery_streak_days == 1
    assert r1_same.vts_ratio == pytest.approx(0.88)


def test_two_day_confirmation_cross_tier_jump_and_caution_lock() -> None:
    d1, d2, d3, d4 = (
        date(2026, 12, 1),
        date(2026, 12, 2),
        date(2026, 12, 3),
        date(2026, 12, 4),
    )
    # Day 1 觸及 CAUTION（無交叉確認）-> Day 2 續達 CAUTION -> 升級 CAUTION 並上鎖
    s1 = evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(d1, hy=420.0, hy_1m=10.0))
    assert s1.effective_tier == TIER_NORMAL and s1.pending_tier == TIER_CAUTION
    s2 = evaluate_hy_oas_throttle(s1, _obs(d2, hy=430.0, hy_1m=15.0))
    assert s2.effective_tier == TIER_CAUTION
    assert s2.hysteresis_locked is True
    assert s2.pending_tier is None

    # CAUTION 已鎖定，回落常態時不立即解除，僅開始恢復倒數
    s3 = evaluate_hy_oas_throttle(s2, _obs(d3, hy=390.0, hy_1m=5.0))
    assert s3.effective_tier == TIER_CAUTION
    assert s3.hysteresis_locked is True
    assert s3.recovery_streak_days == 1

    # 跨級跳升：Day 1 CAUTION -> Day 2 REDUCE（無交叉確認）
    j1 = evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(d1, hy=425.0, hy_1m=10.0))
    j2 = evaluate_hy_oas_throttle(j1, _obs(d2, hy=460.0, hy_1m=80.0))
    assert j2.effective_tier == TIER_CAUTION
    assert j2.pending_tier == TIER_REDUCE
    assert j2.consecutive_breach_days == 1
    assert j2.hysteresis_locked is True
    # Day 3 續達 REDUCE -> 確認 REDUCE 並啟用遲滯鎖定
    j3 = evaluate_hy_oas_throttle(j2, _obs(d3, hy=455.0, hy_1m=75.0))
    assert j3.effective_tier == TIER_REDUCE
    assert j3.pending_tier is None
    assert j3.hysteresis_locked is True

    # Day 1 預警後若 Day 2 跌回常態，預警清除
    f1 = evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(d1, hy=430.0, hy_1m=10.0))
    f2 = evaluate_hy_oas_throttle(f1, _obs(d2, hy=400.0, hy_1m=5.0))
    assert f2.effective_tier == TIER_NORMAL and f2.pending_tier is None

    # 反向降級確認：Day 1 REDUCE -> Day 2 CAUTION -> 確認 CAUTION
    r1 = evaluate_hy_oas_throttle(INITIAL_HY_OAS_STATE, _obs(d1, hy=460.0, hy_1m=80.0))
    r2 = evaluate_hy_oas_throttle(r1, _obs(d2, hy=430.0, hy_1m=65.0))
    assert r2.effective_tier == TIER_CAUTION
    assert r2.pending_tier is None
    # REDUCE 單日未確認（僅 pending），次日確認的是 CAUTION 並上鎖
    assert r2.hysteresis_locked is True

    # 交叉確認（VTS > 1.00 或 IG 1M >= 15）單日即直上 SYSTEMIC
    sys_s = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(d4, hy=550.0, hy_1m=120.0, ig_1m=15.0, vts=0.95)
    )
    assert sys_s.effective_tier == TIER_SYSTEMIC
    assert sys_s.hysteresis_locked is True


def test_hysteresis_five_day_recovery_reset_and_systemic_stepdown() -> None:
    d0 = date(2026, 12, 1)
    # 以交叉確認進入 SYSTEMIC
    state = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(d0, hy=560.0, hy_1m=130.0, vts=1.05)
    )
    assert state.effective_tier == TIER_SYSTEMIC and state.hysteresis_locked is True

    # 回落至 CAUTION（但 HY OAS 430 > 425 未達恢復門檻）：從 SYSTEMIC 降階至 REDUCE 並維持鎖定
    state = evaluate_hy_oas_throttle(
        state, _obs(d0 + timedelta(days=1), hy=430.0, hy_1m=20.0, vts=0.92)
    )
    assert state.effective_tier == TIER_REDUCE
    assert state.hysteresis_locked is True
    assert state.recovery_streak_days == 0

    # 連續 3 日滿足恢復條件（<= 425 且 < 40）
    for offset in (2, 3, 4):
        state = evaluate_hy_oas_throttle(
            state, _obs(d0 + timedelta(days=offset), hy=425.0, hy_1m=39.0, vts=0.90)
        )
        assert state.effective_tier == TIER_REDUCE
        assert state.hysteresis_locked is True
    assert state.recovery_streak_days == 3

    # 第 4 日 1M 剛好 = 40.0（不滿足嚴格 < 40）-> 倒數歸零，仍鎖在 REDUCE
    state = evaluate_hy_oas_throttle(
        state, _obs(d0 + timedelta(days=5), hy=410.0, hy_1m=40.0, vts=0.90)
    )
    assert state.recovery_streak_days == 0
    assert state.hysteresis_locked is True
    assert state.effective_tier == TIER_REDUCE

    # 重新累計 4 日後，第 5 日滿足條件解鎖
    for step in range(1, 5):
        state = evaluate_hy_oas_throttle(
            state, _obs(d0 + timedelta(days=5 + step), hy=380.0, hy_1m=10.0, vts=0.90)
        )
        assert state.recovery_streak_days == step
        assert state.hysteresis_locked is True
    state = evaluate_hy_oas_throttle(
        state, _obs(d0 + timedelta(days=10), hy=375.0, hy_1m=5.0, vts=0.90)
    )
    assert state.hysteresis_locked is False
    assert state.recovery_streak_days == 0
    assert state.effective_tier == TIER_NORMAL

    # 遲滯鎖定恢復期間若再次觸發更高層級預警，recovery_streak_days 歸零
    locked = evaluate_hy_oas_throttle(
        INITIAL_HY_OAS_STATE, _obs(d0, hy=460.0, hy_1m=80.0, vts=1.05)
    )
    locked = evaluate_hy_oas_throttle(
        locked, _obs(d0 + timedelta(days=1), hy=400.0, hy_1m=10.0, vts=0.90)
    )
    assert locked.recovery_streak_days == 1
    escalated = evaluate_hy_oas_throttle(
        locked, _obs(d0 + timedelta(days=2), hy=560.0, hy_1m=90.0, vts=0.90, ig_1m=5.0)
    )
    assert escalated.pending_tier == TIER_SYSTEMIC
    assert escalated.recovery_streak_days == 0


def test_effective_tier_and_resolve_throttle_caps() -> None:
    assert effective_throttle_tier(None, False) == TIER_NORMAL
    assert effective_throttle_tier(TIER_NORMAL, True) == TIER_REDUCE
    assert effective_throttle_tier(TIER_CAUTION, True) == TIER_CAUTION
    assert effective_throttle_tier(TIER_SYSTEMIC, True) == TIER_SYSTEMIC

    normal = resolve_throttle_caps(tier=TIER_NORMAL)
    assert normal.allow_aggressive_mode is True
    assert normal.allow_unlock_aggressive_equity is True
    assert normal.lock_pure_1x_beta is False
    assert normal.plus2x_max_nav_pct is None
    assert normal.allow_channel4 is True
    assert normal.allow_any_new_long is True

    caution = resolve_throttle_caps(tier=TIER_CAUTION)
    assert caution.allow_aggressive_mode is False
    assert caution.lock_pure_1x_beta is True
    assert caution.plus2x_max_nav_pct == 0.0
    assert caution.core_index_max_pct == CAUTION_CORE_INDEX_MAX_PCT
    assert caution.core_index_cap_band_pct == CAUTION_CORE_INDEX_CAP_BAND_PCT
    assert caution.ch4_max_nominal_pct == THROTTLED_CH4_MAX_NOMINAL_PCT
    assert caution.ch4_max_loss_pct_nav == THROTTLED_CH4_MAX_LOSS_PCT_NAV
    assert caution.ch4_max_hold_trading_days == THROTTLED_CH4_MAX_HOLD_DAYS
    assert caution.block_ch4_when_vts_above_1 is True
    assert caution.flag_exit_plus2x is True
    assert caution.flag_withdraw_core_to_boxx is False

    reduce_caps = resolve_throttle_caps(tier=TIER_NORMAL, hysteresis_locked=True)
    assert reduce_caps.effective_tier == TIER_REDUCE
    assert reduce_caps.hysteresis_locked is True
    assert reduce_caps.boxx_min_regime_a_pct == REDUCE_BOXX_MIN_REGIME_A_PCT
    assert reduce_caps.boxx_min_regime_b_pct == REDUCE_BOXX_MIN_REGIME_B_PCT
    assert reduce_caps.flag_exit_plus2x is True
    assert reduce_caps.flag_withdraw_core_to_boxx is True
    assert reduce_caps.suspected_regime_c is False

    sys_caps = resolve_throttle_caps(tier=TIER_SYSTEMIC, hysteresis_locked=True)
    assert sys_caps.non_boxx_max_exposure_pct == SYSTEMIC_NON_BOXX_MAX_PCT
    assert sys_caps.non_boxx_cap_band_pct == SYSTEMIC_NON_BOXX_CAP_BAND_PCT
    assert sys_caps.allow_channel4 is False
    assert sys_caps.allow_any_new_long is False
    assert sys_caps.suspected_regime_c is True


def test_traditional_chinese_display_formatters() -> None:
    expected_badges: dict[HyOasTier, str] = {
        TIER_NORMAL: "🟢 常態區",
        TIER_CAUTION: "🟡 警戒降速",
        TIER_REDUCE: "🟠 實質減碼",
        TIER_SYSTEMIC: "🔴 系統性壓力",
    }
    for t, badge in expected_badges.items():
        assert tier_badge(t) == badge

    state = HyOasState(
        effective_tier=TIER_REDUCE,
        raw_tier=TIER_REDUCE,
        pending_tier=None,
        consecutive_breach_days=0,
        hysteresis_locked=True,
        recovery_streak_days=2,
        last_fred_date=date(2026, 12, 15),
        hy_oas=462.0,
        hy_oas_1m=80.0,
        ig_oas=115.0,
        ig_oas_1m=18.0,
        hy_ig_spread=347.0,
        hy_ig_spread_1m=62.0,
        vts_ratio=1.04,
        reason="交叉確認成立",
    )
    assert (
        format_hy_oas_metrics_summary(state)
        == "HY OAS 462 bps (1M +80)｜IG OAS 115 bps (1M +18)｜"
        "HY−IG 347 bps (1M +62)｜FRED 2026-12-15"
    )
    status_line = format_hy_oas_status_line(state)
    assert "🟠 實質減碼" in status_line
    assert "非對稱恢復倒數 2/5 日" in status_line
    assert format_hy_oas_action_flags(state) == (
        "退出 +2x ETF（QLD／SSO）",
        "撤出 SPY／QQQ 轉回 BOXX",
    )

    pending_state = replace(
        INITIAL_HY_OAS_STATE,
        pending_tier=TIER_CAUTION,
        consecutive_breach_days=1,
    )
    pending_line = format_hy_oas_status_line(pending_state)
    assert "連 1 日達標預警（待次日確認或交叉確認）" in pending_line
    assert "-- bps (1M --)" in pending_line

    sys_state = replace(state, effective_tier=TIER_SYSTEMIC, raw_tier=TIER_SYSTEMIC)
    assert format_hy_oas_action_flags(sys_state) == (
        "退出 +2x ETF（QLD／SSO）",
        "撤出 SPY／QQQ 轉回 BOXX",
        "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）",
    )
    summary = format_hy_oas_summary_lines(sys_state)
    assert len(summary) == 3
    assert "動作旗標：" in summary[1]
    assert "判定依據：" in summary[2]
