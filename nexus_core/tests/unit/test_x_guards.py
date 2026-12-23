"""market_analysis/x_guards.py 各規則的邊界。"""

import math
from datetime import date
from typing import Any

import pytest

from market_analysis import x_guards as g
from market_analysis.gex_pin_structure import support_failure_line
from market_analysis.push_engine import entry_geometry as geo
from market_analysis.push_engine.router import route_regime
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)


def _macro(spot: float, vix: float = 15.0, vts: float = 0.9) -> g.MacroState:
    return g.macro_state_from_decision(route_regime(spot, 100.0, vix, vts, None))


@pytest.mark.parametrize(
    "state, label, override, priority",
    [
        (_macro(100.85), "A（緩衝 +0.85%）", False, True),
        (_macro(99.6), "B 淺負（緩衝 −0.40%）", False, False),
        (_macro(99.0), "B 淺負（緩衝 −1.00%）", False, False),
        (_macro(98.68), "B 深負（緩衝 −1.32%）", True, False),
        (_macro(98.2, vix=25.0, vts=1.05), "C（緩衝 −1.80%）", True, False),
        (g.UNKNOWN_MACRO, "未知", False, False),
    ],
)
def test_macro_state(
    state: g.MacroState, label: str, override: bool, priority: bool
) -> None:
    assert state.label == label
    assert g.macro_override_active(state) is override
    assert g.macro_allows_priority(state) is priority


def test_macro_state_unlock_switches_and_cc_unknown() -> None:
    dec = route_regime(101.2, 100.0, 21.0, 0.95, True)
    known_cc = g.macro_state_from_decision(dec, vix=21.0, vts_ratio=0.95)
    assert known_cc.unlock_aggressive_equity is True
    assert known_cc.unlock_full_cc is False
    assert known_cc.unlock_status_label == "積極權益：已解鎖／CC 開倉：封鎖"

    unknown_cc = g.macro_state_from_decision(
        dec, vix=21.0, vts_ratio=0.95, cc_open_blocked_known=False
    )
    assert unknown_cc.unlock_aggressive_equity is True
    assert unknown_cc.unlock_full_cc is None
    assert unknown_cc.unlock_status_label == "積極權益：已解鎖／CC 開倉：未評估"
    assert g.UNKNOWN_MACRO.unlock_status_label == "積極權益：未評估／CC 開倉：未評估"


@pytest.mark.parametrize("prefix", ["🔴", "🚨", "🛑", "⛔"])
def test_protective_alert_kept_when_degraded(prefix: str) -> None:
    text = f"{prefix} 跌破停損"
    assert g.is_protective_alert(text)
    assert g.data_degraded_tactical(text) == f"{text}（數據降級）"


def test_non_protective_alert_replaced_when_degraded() -> None:
    assert not g.is_protective_alert("🟢 可進場")
    assert g.data_degraded_tactical("🟢 可進場") == g.LABEL_DATA_DEGRADED


def test_short_dte_share_boundaries() -> None:
    assert g.short_dte_gex_share(-5.0, 5.0) == 0.5
    assert g.is_weekly_dominated(0.5)
    assert not g.is_weekly_dominated(0.4999)
    assert not g.is_weekly_dominated(None)
    assert not g.is_weekly_dominated(math.nan)


@pytest.mark.parametrize(
    "le2, gt2",
    [(None, 1.0), (1.0, None), (math.nan, 1.0), (1.0, math.inf), (0.0, 0.0)],
)
def test_short_dte_share_missing(le2: Any, gt2: Any) -> None:
    assert g.short_dte_gex_share(le2, gt2) is None


@pytest.mark.parametrize(
    "spot, vwap, below",
    [
        (99.0, 100.0, True),
        (100.0, 100.0, False),
        (math.nan, 100.0, False),
        (99.0, None, False),
        (99.0, 0.0, False),
        (0.0, 100.0, False),
    ],
)
def test_is_below_vwap(spot: Any, vwap: Any, below: bool) -> None:
    assert g.is_below_vwap(spot, vwap) is below


def test_nearest_positive_gex_support() -> None:
    profile = {"90.0": 1.0, 95: 2.0, 98: -3.0, 99: math.nan, 100: 5.0, 105: 9.0}
    assert g.nearest_positive_gex_support(profile, 100.0) == 95.0
    assert g.nearest_positive_gex_support(profile, 90.0) is None
    assert g.nearest_positive_gex_support(profile, None) is None


def test_stop_width_exactly_8_5_pct_is_not_too_wide() -> None:
    # 1.5 × ATR15 = 8.5
    plan = g.compact_stop_plan(100.0, 8.5 / 1.5, None, 130.0, None)
    assert plan is not None
    assert plan.stop_distance == pytest.approx(8.5)
    assert plan.too_wide is False
    assert plan.rr == pytest.approx(30.0 / 8.5)


def test_stop_width_8_51_pct_is_too_wide() -> None:
    plan = g.compact_stop_plan(100.0, 8.51 / 1.5, None, 130.0, 120.0)
    assert plan is not None
    assert plan.too_wide is True
    assert plan.width_pct == pytest.approx(0.0851)
    assert plan.target == 120.0
    assert plan.rr == pytest.approx(20.0 / 8.51)


@pytest.mark.parametrize(
    "call_wall, cap, target",
    [(110.0, 105.0, 105.0), (104.0, 105.0, 104.0), (110.0, 99.0, 110.0)],
)
def test_stop_target_is_lowest_overhead(
    call_wall: float, cap: float, target: float
) -> None:
    plan = g.compact_stop_plan(100.0, 1.0, None, call_wall, cap)
    assert plan is not None
    assert plan.stop_distance == pytest.approx(2.5)
    assert plan.stop_price == pytest.approx(97.5)
    assert plan.target == target
    assert plan.rr == pytest.approx((target - 100.0) / 2.5)


def test_stop_plan_terms_and_invalid_inputs() -> None:
    atr_led = g.compact_stop_plan(100.0, 4.0, None, None, None)
    assert atr_led is not None and atr_led.stop_distance == pytest.approx(6.0)
    assert atr_led.target is None and atr_led.rr is None
    # 支撐在現價上方不納入
    above = g.compact_stop_plan(100.0, 1.0, 120.0, None, None)
    assert above is not None and above.stop_distance == pytest.approx(2.5)
    for bad in (None, 0.0, -1.0, math.nan):
        assert g.compact_stop_plan(bad, 1.0, 95.0, 110.0, None) is None


@pytest.mark.parametrize("atr", [None, 0.0, -1.0, math.nan, math.inf])
def test_stop_plan_missing_atr_fails_closed(atr: Any) -> None:
    assert g.compact_stop_plan(100.0, atr, 99.0, 110.0, 105.0) is None


def test_stop_plan_support_only_within_2_pct() -> None:
    far = g.compact_stop_plan(100.0, 1.0, 94.0, 110.0, None)
    assert far is not None and far.stop_distance == pytest.approx(2.5)
    near = g.compact_stop_plan(100.0, 4.0 / 3, 98.5, 110.0, None)
    assert near is not None and near.stop_distance == pytest.approx(2.5)
    wide_atr = g.compact_stop_plan(100.0, 6.0, 98.5, 110.0, None)
    assert wide_atr is not None and wide_atr.stop_distance == pytest.approx(9.0)


@pytest.mark.parametrize("call_wall", [None, 99.0, 100.0])
def test_stop_plan_no_rr_without_call_wall_above_spot(call_wall: Any) -> None:
    plan = g.compact_stop_plan(100.0, 1.0, None, call_wall, 105.0)
    assert plan is not None
    assert plan.target is None and plan.rr is None


def test_stop_constants_match_push_engine_leaf() -> None:
    assert g.STOP_ATR15_MULT == geo.CH4_STOP_ATR15_MULT == 1.5
    assert g.STOP_MIN_PCT == geo.CH4_STOP_MIN_PCT / 100 == 0.025
    assert g.STOP_MAX_WIDTH_PCT == geo.CH4_STOP_MAX_PCT / 100 == 0.085
    line = support_failure_line(100.0, 2.0)
    assert line == pytest.approx(100.0 - g.SUPPORT_ATR15_MULT * 2.0)


def test_stop_plan_near_support_sets_the_stop() -> None:
    # 支撐 98.1（下方 1.9%）→ 失效線 97.3；大於 1.5×1.6=2.4 與 2.5% 下限
    plan = g.compact_stop_plan(100.0, 1.6, 98.1, 110.0, None)
    assert plan is not None
    assert plan.stop_distance == pytest.approx(2.70)
    assert plan.stop_price == pytest.approx(97.30)


def test_stop_plan_support_exactly_2_pct_is_excluded() -> None:
    plan = g.compact_stop_plan(100.0, 1.6, 98.0, 110.0, None)
    assert plan is not None
    assert plan.stop_distance == pytest.approx(2.5)


def test_stop_plan_spcx_snapshot() -> None:
    plan = g.compact_stop_plan(149.02, 0.96, 146.0, 150.0, None)
    assert plan is not None
    assert plan.stop_price == pytest.approx(145.29)
    assert plan.width_pct == pytest.approx(0.025, abs=5e-5)


@pytest.mark.parametrize(
    "hours, kind, text",
    [
        (0.0, "LOCK", "🚨 財報地雷鎖 (E:0h)"),
        (72.0, "LOCK", "🚨 財報地雷鎖 (E:72h)"),
        (72.1, "WARN", "⚠️ 財報前夕避險期 (E:3d｜防範機構 Put 壓盤)"),
        (240.0, "WARN", "⚠️ 財報前夕避險期 (E:10d｜防範機構 Put 壓盤)"),
    ],
)
def test_earnings_tier(hours: float, kind: str, text: str) -> None:
    assert g.earnings_tier(hours) == g.EarningsTier(kind, text)  # type: ignore[arg-type]


def test_earnings_tier_outside_range_and_custom_lock() -> None:
    for hours in (240.1, -1.0, None, math.nan):
        assert g.earnings_tier(hours) is None
    tier = g.earnings_tier(60.0, lock_hours=g.EARNINGS_LOCK_HOURS_REGULAR)
    assert tier is not None and tier.kind == "WARN"


_MATRIX = {"D": object(), "15m": object()}


def _reasons(**over: Any) -> tuple[str, ...]:
    kwargs: dict[str, Any] = {
        "intraday": True,
        "gex_stale": False,
        "gex_age_seconds": None,
        "uoa_missing": False,
        "uoa_age_seconds": None,
        "mp_degraded": False,
        "matrix": _MATRIX,
    }
    kwargs.update(over)
    return g.data_fail_closed_reasons(**kwargs)


def test_fail_closed_clean() -> None:
    assert _reasons() == ()
    assert _reasons(gex_age_seconds=1800.0, uoa_age_seconds=1800.0) == ()


@pytest.mark.parametrize(
    "over, expected",
    [
        ({"gex_stale": True}, "GEX 沿用舊快照"),
        ({"gex_age_seconds": 1800.1}, "GEX 快取逾時"),
        ({"gex_age_seconds": math.nan}, "GEX 快取逾時"),
        ({"uoa_missing": True}, "UOA 抓取失敗"),
        ({"uoa_age_seconds": 1801.0}, "UOA 快取逾時"),
        ({"mp_degraded": True}, "MP 降級"),
        ({"matrix": {"D": None, "15m": 1}}, "MTF D 缺失"),
        ({"matrix": {"D": 1}}, "MTF 15m 缺失"),
    ],
)
def test_fail_closed_intraday(over: dict[str, Any], expected: str) -> None:
    assert _reasons(**over) == (expected,)


def test_fail_closed_missing_matrix() -> None:
    assert _reasons(matrix=None) == ("MTF D 缺失", "MTF 15m 缺失")


def test_fail_closed_off_hours_ignores_age_and_uoa() -> None:
    assert (
        _reasons(
            intraday=False,
            gex_age_seconds=99999.0,
            uoa_missing=True,
            uoa_age_seconds=99999.0,
        )
        == ()
    )
    assert _reasons(intraday=False, gex_stale=True) == ("GEX 非最近 RTH 快照",)


@pytest.mark.parametrize(
    "dte, expected",
    [
        (2, "WEEKLY_PIN_NOISE"),
        (3, "INTRAWEEK_PRESSURE"),
        (4, "INTRAWEEK_PRESSURE"),
        (5, "PROVISIONAL_CAP_WARNING"),
        (None, g.TEXT_STO_UNKNOWN),
    ],
)
def test_sto_status_label_by_dte(dte: Any, expected: str) -> None:
    assert g.sto_status_label(dte, None) == expected


def test_sto_status_label_prefers_status() -> None:
    assert g.sto_status_label(1, "CONFIRMED_HARD_CAP") == "CONFIRMED_HARD_CAP"


def test_sto_tracking_note() -> None:
    assert g.sto_tracking_note(False, False) == g.TEXT_STO_UNTRACKED
    assert g.sto_tracking_note(False, True) == g.TEXT_STO_UNTRACKED
    assert g.sto_tracking_note(True, False) == g.TEXT_STO_UNKNOWN
    assert g.sto_tracking_note(True, True) is None


def _pending(volume: int) -> StoCapRecord:
    record = create_intraday_sto_cap(
        "NET", "2026-12-18", 110.0, 7, volume, 1000, "2026-12-09"
    )
    return review_sto_cap_post_market(record, post_market_is_sto=True)


@pytest.mark.parametrize(
    "volume, next_oi, confirmed",
    [
        (1000, 1500, True),  # 門檻 max(500, 250)
        (1000, 1499, False),
        (4000, 2000, True),  # 門檻 max(500, 1000)
        (4000, 1999, False),
    ],
)
def test_confirmed_cap_follows_next_day_oi(
    volume: int, next_oi: int, confirmed: bool
) -> None:
    record = verify_sto_cap_next_day_oi(_pending(volume), next_day_oi=next_oi)
    assert g.confirmed_cap_strike([record], 100.0) == (110.0 if confirmed else None)
    assert g.confirmed_cap_strike([record], 110.0) is None
    assert g.confirmed_cap_strike([record], None) is None


def test_confirmed_cap_ignores_expired_records() -> None:
    record = verify_sto_cap_next_day_oi(_pending(1000), next_day_oi=1500)
    assert record.expiry == "2026-12-18"
    cap = g.confirmed_cap_strike
    assert cap([record], 100.0, as_of=date(2026, 12, 18)) == 110.0
    assert cap([record], 100.0, as_of=date(2026, 12, 19)) is None
    assert cap([record], 100.0) == 110.0


def test_fail_closed_distinguishes_missing_unpolled_and_expired() -> None:
    assert _reasons(gex_missing=True, gex_stale=True, gex_age_seconds=9999.0) == (
        "GEX 資料缺失",
    )
    assert _reasons(gex_stale=True, gex_age_seconds=9999.0) == ("GEX 快取逾時",)
    assert _reasons(uoa_missing=True, uoa_unpolled=True) == ("UOA 抓取失敗",)
    # 冷快取（尚未輪詢）仍須 fail-closed
    assert _reasons(uoa_unpolled=True) == ("UOA 尚無快取",)
    assert _reasons(intraday=False, gex_missing=True, uoa_unpolled=True) == ()

    assert g.is_cache_stale_only_reasons(
        ("GEX 快取逾時", "GEX 沿用舊快照", "UOA 快取逾時")
    )
    assert g.is_cache_stale_only_reasons(("GEX 快取逾時", "UOA 尚無快取"))
    assert not g.is_cache_stale_only_reasons(("UOA 尚無快取",))
    assert g.is_awaiting_data_only_reasons(("UOA 尚無快取",))
    assert not g.is_awaiting_data_only_reasons(())
    assert not g.is_awaiting_data_only_reasons(("GEX 快取逾時", "UOA 尚無快取"))
    assert g.awaiting_data_tactical("🟢 可進場") == g.LABEL_AWAITING_DATA
    assert g.awaiting_data_tactical("🔴 撤退") == "🔴 撤退（等待補抓）"
    assert g.is_cache_stale_only_reasons(("GEX 非最近 RTH 快照",))
    assert not g.is_cache_stale_only_reasons(())
    assert not g.is_cache_stale_only_reasons(("UOA 快取逾時", "GEX 資料缺失"))
    assert g.cache_stale_tactical("🟢 可進場") == g.LABEL_CACHE_STALE
    assert g.cache_stale_tactical("🔴 撤退") == "🔴 撤退（快取逾時）"


def test_uoa_max_age_seconds_matches_key_data_limit() -> None:
    assert g.UOA_MAX_AGE_SECONDS == 1800.0
    assert g.UOA_MAX_AGE_SECONDS == g.KEY_DATA_MAX_AGE_SECONDS
