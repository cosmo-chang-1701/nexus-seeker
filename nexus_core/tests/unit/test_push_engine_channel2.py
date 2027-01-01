"""第 0 段探針（第 0 段左側超跌脈衝試單）評估器單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Any

import pytest

from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
)
from market_analysis.push_engine.channel2_stage0 import (
    STAGE0_MAX_LOSS_PCT_NAV,
    Ch2Inputs,
    evaluate_channel2,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import Regime, RegimeDecision
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)

# 合計上限與無效佔比的檢核在 1 檔上限下不可達，另放寬檔數以保留覆蓋
_TWO_TICKERS = replace(REGIME_PROFILE_CONSERVATIVE, stage0_max_tickers=2)


def _regime(name: Regime = "B", allow: bool = True) -> RegimeDecision:
    return RegimeDecision(
        regime=name,
        spx_buffer_pct=-1.0,
        unlock_full_cc=False,
        allow_channel1=False,
        allow_channel2=allow,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
    )


def _now(h: int = 15, m: int = 25, s: int = 0) -> datetime:
    return datetime(2026, 12, 2, h, m, s, tzinfo=ET_TZ)


def _inputs(**kw: Any) -> Ch2Inputs:
    base = Ch2Inputs(
        symbol="AAA",
        spot=100.0,
        nav=100_000.0,
        prev_close=106.0,
        today_open=105.0,
        intraday_low=96.0,
        atr_1d=4.0,
        touched_support=True,
        support_label="季線",
        upper_target=115.0,
        lvn_lower_edge=None,
        session_vwap=99.0,
        tail_reversal_candle=True,
        momentum=MomentumSnapshot(w=1.0),
        weekly_rsi=None,
        is_fundamental_blowup=False,
        max_pain=100.0,
        earnings_date=date(2027, 1, 20),
        quality=DataQuality(
            max_pain_degraded=False,
            using_cached_data=False,
            gex_age_minutes=5.0,
            micro_15m_available=True,
        ),
        active_stage0=(),
        rs_leader_pct=0.0,
        open_stop_loss_pcts=(),
        vts_ratio=0.9,
        hy_oas_tier=TIER_NORMAL,
        mdd_level="NORMAL",
    )
    # 預設：現有部位停損虧損為 0，使合併檢核不干擾其他規則
    held = kw.get("active_stage0", ())
    kw.setdefault("open_stop_loss_pcts", (0.0,) * len(held))
    return replace(base, **kw)


def test_happy_path_entry() -> None:
    r = evaluate_channel2(_inputs(), _regime(), _now())
    assert r.status == "ENTRY", r.reasons
    assert r.priority == "P1" and r.stage == 0
    # stop = max(96, 100×0.965) = 96.5；2.5% NAV = 25 股；0.2% NAV=200/3.5 = 57 股；封頂 15
    assert r.target_shares == 15
    assert r.stop_price == pytest.approx(96.5)
    assert r.max_loss_pct_nav is not None
    assert r.max_loss_pct_nav <= STAGE0_MAX_LOSS_PCT_NAV
    assert r.target_capital_pct is not None and r.target_capital_pct <= 2.5
    assert any("零股" in n for n in r.notes)


@pytest.mark.parametrize(
    ("h", "m", "s", "expected"),
    [
        (15, 19, 59, "BLOCKED"),
        (15, 20, 0, "ENTRY"),
        (15, 39, 59, "ENTRY"),
        (15, 40, 0, "BLOCKED"),
    ],
)
def test_window_edges(h: int, m: int, s: int, expected: str) -> None:
    assert evaluate_channel2(_inputs(), _regime(), _now(h, m, s)).status == expected


@pytest.mark.parametrize("name", ["A", "C", "UNKNOWN"])
def test_other_regimes_blocked(name: Regime) -> None:
    r = evaluate_channel2(_inputs(), _regime(name, allow=False), _now())
    assert r.status == "BLOCKED"


def test_held_symbol_blocked_no_averaging() -> None:
    r = evaluate_channel2(_inputs(active_stage0=(("AAA", 1.0),)), _regime(), _now())
    assert r.status == "BLOCKED"


def test_second_ticker_blocked() -> None:
    r = evaluate_channel2(_inputs(active_stage0=(("BBB", 1.0),)), _regime(), _now())
    assert r.status == "BLOCKED"
    assert r.reasons == ("第 0 段持有標的已達 1 檔，自動靜音",)


def _two(**kw: Any) -> Any:
    return evaluate_channel2(_inputs(**kw), _regime(), _now(), profile=_TWO_TICKERS)


def test_total_cap_limits_shares() -> None:
    # 已用 2.4%，餘 0.1% NAV = 100 美元 → 1 股
    r = _two(active_stage0=(("BBB", 2.4),))
    assert r.status == "ENTRY"
    assert r.target_shares == 1
    assert any("低於目標下限" in n for n in r.notes)


def test_total_cap_exhausted_vetoed() -> None:
    r = _two(active_stage0=(("BBB", 2.5),))
    assert r.status == "VETOED"


def test_single_cap() -> None:
    # NAV 2000：2.5% = 50 → 0 股 → VETOED
    r = evaluate_channel2(_inputs(nav=2000.0), _regime(), _now())
    assert r.status == "VETOED"
    r2 = evaluate_channel2(_inputs(nav=10_000.0), _regime(), _now())
    # 2.5% = 250 → 2 股；0.2% = 20 / 3.5 → 5 股
    assert r2.status == "ENTRY" and r2.target_shares == 2


def test_single_cap_binds_before_loss_cap() -> None:
    r = evaluate_channel2(_inputs(nav=50_000.0), _regime(), _now())
    # 0.2% = 100 / 3.5 = 28；單筆 2.5%=1250/100 = 12
    assert r.target_shares == 12
    r = evaluate_channel2(_inputs(nav=20_000.0), _regime(), _now())
    # 2.5% = 500/100 = 5 股
    assert r.target_shares == 5
    assert r.max_loss_pct_nav is not None and r.max_loss_pct_nav <= 0.2


def test_lvn_lower_edge_lowers_stop() -> None:
    r = evaluate_channel2(
        _inputs(intraday_low=98.0, lvn_lower_edge=97.0), _regime(), _now()
    )
    assert r.stop_price == pytest.approx(97.0)


def test_lock1_requires_w_or_weekly_rsi() -> None:
    weak = _inputs(momentum=MomentumSnapshot(w=-1.0))
    assert evaluate_channel2(weak, _regime(), _now()).status == "VETOED"
    assert (
        evaluate_channel2(replace(weak, weekly_rsi=29.0), _regime(), _now()).status
        == "ENTRY"
    )
    assert (
        evaluate_channel2(replace(weak, weekly_rsi=31.0), _regime(), _now()).status
        == "VETOED"
    )


def test_lock1_fundamental_blowup() -> None:
    r = evaluate_channel2(_inputs(is_fundamental_blowup=True), _regime(), _now())
    assert r.status == "VETOED"


def test_lock2_drop_support_and_rr() -> None:
    assert (
        evaluate_channel2(
            _inputs(prev_close=100.0, today_open=100.0), _regime(), _now()
        ).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(touched_support=False), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(upper_target=102.0), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(upper_target=None), _regime(), _now()).status
        == "VETOED"
    )


def test_lock3_candle_and_vwap() -> None:
    assert (
        evaluate_channel2(_inputs(tail_reversal_candle=False), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(session_vwap=101.0), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(session_vwap=None), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(session_vwap=0.0), _regime(), _now()).status
        == "VETOED"
    )
    assert (
        evaluate_channel2(_inputs(session_vwap=-10.0), _regime(), _now()).status
        == "VETOED"
    )


def test_common_veto_earnings_and_notes() -> None:
    r = evaluate_channel2(_inputs(earnings_date=date(2026, 12, 3)), _regime(), _now())
    assert r.status == "VETOED"
    r = evaluate_channel2(_inputs(earnings_date=None), _regime(), _now())
    assert r.status == "ENTRY"
    assert any("財報日未知" in n for n in r.notes)


def test_max_pain_premium_veto() -> None:
    assert (
        evaluate_channel2(_inputs(max_pain=80.0), _regime(), _now()).status == "VETOED"
    )


def test_single_cap_decides_shares() -> None:
    r = evaluate_channel2(_inputs(nav=20_000.0, intraday_low=99.0), _regime(), _now())
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 5
    assert r.target_capital_pct is not None and r.target_capital_pct <= 2.5


def test_total_cap_decides_shares() -> None:
    r = _two(active_stage0=(("BBB", 1.5),))
    assert r.status == "ENTRY"
    assert r.target_shares == 10  # 餘 1% = 1000 / 100
    assert r.target_capital_pct is not None
    assert 1.5 + r.target_capital_pct <= 2.5 + 1e-9


@pytest.mark.parametrize("bad", [float("nan"), -5.0, float("inf")])
def test_invalid_active_pct_vetoed(bad: float) -> None:
    r = _two(active_stage0=(("BBB", bad),))
    assert r.status == "VETOED"


def test_exact_thresholds_pass() -> None:
    # drop = max(102, 101) - 96 = 6 = 1.2 × 5（atr_1d 明示為 5.0）
    # today_open 必須 ≤ 102：預設 105 會把殺幅抬高到 9，偏離邊界
    assert (
        evaluate_channel2(
            _inputs(atr_1d=5.0, prev_close=102.0, today_open=101.0),
            _regime(),
            _now(),
        ).status
        == "ENTRY"
    )
    weak = _inputs(momentum=MomentumSnapshot(w=-1.0), weekly_rsi=30.0)
    assert evaluate_channel2(weak, _regime(), _now()).status == "ENTRY"
    assert (
        evaluate_channel2(_inputs(session_vwap=100.0), _regime(), _now()).status
        == "ENTRY"
    )
    # 否決用 risk 5.92 × 1.5 = 8.88 → upper_target 108.88
    assert (
        evaluate_channel2(_inputs(upper_target=108.88), _regime(), _now()).status
        == "ENTRY"
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"weekly_rsi": float("nan"), "momentum": MomentumSnapshot(w=-1.0)},
        {"momentum": MomentumSnapshot(w=float("nan"))},
        {"session_vwap": float("nan")},
        {"upper_target": float("nan")},
        {"spot": float("nan")},
    ],
)
def test_nan_fail_closed(kw: dict[str, Any]) -> None:
    assert evaluate_channel2(_inputs(**kw), _regime(), _now()).status == "VETOED"


def test_veto_has_no_position_notes() -> None:
    r = evaluate_channel2(_inputs(is_fundamental_blowup=True), _regime(), _now())
    assert r.status == "VETOED"
    assert not any("零股" in n or "目標下限" in n for n in r.notes)


# nav 25,000、spot 100 → 6 股（2.5% 上限，佔 2.4%）
def _cap_inputs(**kw: Any) -> Ch2Inputs:
    args: dict[str, Any] = {
        "nav": 25_000.0,
        "intraday_low": 99.0,
        "prev_close": 106.0,
        "rs_leader_pct": 19.6,
        "open_stop_loss_pcts": (0.0,),  # RS Leader 一筆
    }
    args.update(kw)
    return _inputs(**args)


def test_regime_b_cap_exact_22_entry() -> None:
    r = evaluate_channel2(_cap_inputs(), _regime(), _now())
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 6


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"rs_leader_pct": 20.1}, "超過 22%"),
        ({"rs_leader_pct": None}, "曝險無法計算"),
        ({"open_stop_loss_pcts": (1.4, 0.0)}, "超過 1.4% 上限"),
        ({"open_stop_loss_pcts": None}, "停損未知"),
        ({"open_stop_loss_pcts": ()}, "停損未知"),
        ({"open_stop_loss_pcts": (0.1, None)}, "停損未知"),
    ],
)
def test_regime_b_cap_blocks(kw: dict[str, Any], needle: str) -> None:
    r = evaluate_channel2(_cap_inputs(**kw), _regime(), _now())
    assert r.status == "BLOCKED"
    assert len(r.reasons) == 1 and needle in r.reasons[0], r.reasons
    assert not any("零股" in n or "目標下限" in n for n in r.notes)


def test_regime_b_inputs_default_to_unknown() -> None:
    fields = Ch2Inputs.__dataclass_fields__
    for name in ("rs_leader_pct", "open_stop_loss_pcts"):
        assert fields[name].default is None


# ---------- 1.2×ATR1D 與停損寬度上限 ----------
def _atr5(**kw: Any) -> Ch2Inputs:
    # ATR 5.0；drop = 106 - low；low 預設 100.0 → drop 6.0（= 1.2×5）
    kw.setdefault("atr_1d", 5.0)
    kw.setdefault("intraday_low", 100.0)
    kw.setdefault("spot", 103.0)
    kw.setdefault("session_vwap", 99.0)
    return _inputs(**kw)


def test_stage0_atr_1_2_exact_entry() -> None:
    r = evaluate_channel2(_atr5(), _regime(), _now())
    assert r.status == "ENTRY", r.reasons


def test_stage0_atr_1_2_just_below_vetoed() -> None:
    r = evaluate_channel2(_atr5(intraday_low=100.01), _regime(), _now())
    assert r.status == "VETOED"
    assert len(r.reasons) == 1
    assert "1.2×ATR1D" in r.reasons[0]


def test_stage0_atr_1_2_between_old_and_new_entry() -> None:
    # drop 6.5：介於 1.2× 與舊 1.5×（7.5）之間，原本否決
    r = evaluate_channel2(_atr5(intraday_low=99.5), _regime(), _now())
    assert r.status == "ENTRY", r.reasons


def test_stage0_atr_1_2_requires_support() -> None:
    r = evaluate_channel2(
        _atr5(intraday_low=99.0, touched_support=False), _regime(), _now()
    )
    assert r.status == "VETOED"
    assert len(r.reasons) == 1
    assert "未觸及支撐" in r.reasons[0]


@pytest.mark.parametrize(
    "kw", [{"atr_1d": float("nan")}, {"intraday_low": float("nan")}]
)
def test_stage0_atr_1_2_nan_vetoed(kw: dict[str, Any]) -> None:
    r = evaluate_channel2(_atr5(**kw), _regime(), _now())
    assert r.status == "VETOED"
    assert any("資料否決" in x for x in r.reasons)


def test_stage0_stop_width_exactly_8_entry() -> None:
    # base_low 93.877551... × 0.98 = 92.0 → 否決用寬度 8.0%
    low = 92.0 / 0.98
    r = evaluate_channel2(
        _inputs(
            spot=100.0,
            intraday_low=low,
            prev_close=110.0,
            today_open=110.0,
            upper_target=130.0,
        ),
        _regime(),
        _now(),
    )
    assert r.status == "ENTRY", r.reasons
    assert r.stop_price == pytest.approx(96.5)


def test_stage0_stop_width_over_cap_vetoed_only_width_reason() -> None:
    low = 91.5 / 0.98  # 寬度 8.5%
    r = evaluate_channel2(
        _inputs(
            spot=100.0,
            intraday_low=low,
            prev_close=110.0,
            today_open=110.0,
            upper_target=130.0,
        ),
        _regime(),
        _now(),
    )
    assert r.status == "VETOED"
    assert len(r.reasons) == 1
    assert "停損寬度" in r.reasons[0] and "8.0%" in r.reasons[0]


def test_stage0_stop_width_aggressive_sizing_unchanged() -> None:
    r = evaluate_channel2(
        _inputs(), _regime(), _now(), profile=REGIME_PROFILE_AGGRESSIVE
    )
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 15


def test_aggressive_profile_does_not_enlarge_probe() -> None:
    for nav in (10_000.0, 20_000.0, 50_000.0, 100_000.0):
        base = evaluate_channel2(_inputs(nav=nav), _regime(), _now())
        wide = evaluate_channel2(
            _inputs(nav=nav), _regime(), _now(), profile=REGIME_PROFILE_AGGRESSIVE
        )
        assert wide == base


# ---------- 探針 A：上限、停損與紅線 ----------
@pytest.mark.parametrize(
    "profile",
    [REGIME_PROFILE_CONSERVATIVE, REGIME_PROFILE_AGGRESSIVE],
    ids=["conservative", "aggressive"],
)
def test_probe_limits_on_both_profiles(profile: Any) -> None:
    assert (
        profile.stage0_max_tickers,
        profile.stage0_max_single_pct,
        profile.stage0_max_total_pct,
        profile.stage0_max_loss_pct_nav,
    ) == (1, 2.5, 2.5, 0.20)


@pytest.mark.parametrize(("low", "stop"), [(95.0, 96.5), (97.8, 97.8)])
def test_final_stop_is_max_of_base_low_and_3_5_pct(low: float, stop: float) -> None:
    r = evaluate_channel2(_inputs(intraday_low=low), _regime(), _now())
    assert r.status == "ENTRY", r.reasons
    assert r.stop_price == pytest.approx(stop)
    assert r.risk_per_share == pytest.approx(100.0 - stop)
    assert r.rr == pytest.approx(15.0 / (100.0 - stop))
    assert any(f"R/R {r.rr:.2f}" in reason for reason in r.reasons)


def test_wide_base_low_still_vetoed_despite_tight_final_stop() -> None:
    # 否決用停損 93×0.98 = 91.14 → 寬度 8.86%
    r = evaluate_channel2(_inputs(intraday_low=93.0), _regime(), _now())
    assert r.status == "VETOED"
    assert len(r.reasons) == 1 and "停損寬度 8.86%" in r.reasons[0]


def test_rr_veto_still_uses_old_stop() -> None:
    # 否決用 risk 5.92 → R/R 1.01；收緊後 risk 3.5 → 1.71，仍須否決
    r = evaluate_channel2(_inputs(upper_target=106.0), _regime(), _now())
    assert r.status == "VETOED"
    assert len(r.reasons) == 1 and "R/R 1.01 < 1.50" in r.reasons[0]


def test_spot_at_low_has_no_risk_and_is_vetoed() -> None:
    r = evaluate_channel2(
        _inputs(spot=96.0, intraday_low=96.0, session_vwap=95.0), _regime(), _now()
    )
    assert r.status == "VETOED"
    assert any("停損價不低於現價" in x for x in r.reasons)


def test_probe_shares_shrink_with_2_5_pct_cap() -> None:
    low = 95.0 / 0.98  # 原停損 95
    r = evaluate_channel2(_inputs(nav=20_000.0, intraday_low=low), _regime(), _now())
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 5  # 原為 8 股


@pytest.mark.parametrize("nav", [2_000.0, 10_000.0, 20_000.0, 50_000.0, 500_000.0])
@pytest.mark.parametrize("low", [94.0, 95.0, 96.0, 97.8, 99.5])
def test_probe_shares_never_exceed_old_caps(nav: float, low: float) -> None:
    old_risk = 100.0 - low * 0.98
    # 舊上限（單檔 %、停損虧損 %）：基準組 6／0.2，擴張組 6／0.35
    for profile, loss_pct in (
        (REGIME_PROFILE_CONSERVATIVE, 0.20),
        (REGIME_PROFILE_AGGRESSIVE, 0.35),
    ):
        old_shares = min(
            15, int(nav * 6.0 / 100.0 // 100.0), int(nav * loss_pct / 100.0 // old_risk)
        )
        r = evaluate_channel2(
            _inputs(nav=nav, intraday_low=low), _regime(), _now(), profile=profile
        )
        # NAV 2000 的 2.5% 買不到 1 股；其餘格點皆須成立，避免以全數否決蒙混過關
        assert r.status == ("VETOED" if nav == 2_000.0 else "ENTRY"), r.reasons
        assert r.target_shares <= old_shares


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"vts_ratio": 1.01}, "VTS 1.01 > 1.00"),
        ({"vts_ratio": None}, "VTS 未知"),
        ({"vts_ratio": float("nan")}, "VTS 未知"),
        ({"hy_oas_tier": TIER_REDUCE}, "減碼／系統性壓力"),
        ({"hy_oas_tier": TIER_SYSTEMIC}, "減碼／系統性壓力"),
        ({"hy_oas_tier": None}, "HY OAS 狀態未知"),
        ({"mdd_level": "YELLOW_COOLDOWN"}, "帳戶回撤非正常狀態"),
        ({"mdd_level": "RED_LOCKOUT"}, "帳戶回撤非正常狀態"),
        ({"mdd_level": None}, "帳戶回撤燈號未知"),
    ],
)
def test_red_lines_block(kw: dict[str, Any], needle: str) -> None:
    r = evaluate_channel2(_inputs(**kw), _regime(), _now())
    assert r.status == "BLOCKED"
    assert len(r.reasons) == 1 and needle in r.reasons[0], r.reasons


@pytest.mark.parametrize(
    "kw", [{"vts_ratio": 1.0}, {"hy_oas_tier": TIER_CAUTION}], ids=["vts", "caution"]
)
def test_red_line_edges_allowed(kw: dict[str, Any]) -> None:
    r = evaluate_channel2(_inputs(**kw), _regime(), _now())
    assert r.status == "ENTRY", r.reasons


def test_red_line_inputs_default_to_unknown() -> None:
    fields = Ch2Inputs.__dataclass_fields__
    for name in ("vts_ratio", "hy_oas_tier", "mdd_level"):
        assert fields[name].default is None
