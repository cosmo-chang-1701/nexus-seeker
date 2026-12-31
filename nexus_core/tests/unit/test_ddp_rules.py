"""DDP v2.0 純規則測試。

六檔案例（MSFT、MU、PLTR、AVGO、DELL、NVDA）的所有數值皆為假設的模擬數據，
不代表任何公司的實際財務或行情。
"""

from dataclasses import FrozenInstanceError, replace
from datetime import date
from typing import Any, Optional

import numpy as np
import pandas as pd
import pytest

from market_analysis import ddp_rules as rules

LAST = date(2026, 12, 30)


def _frame(
    closes: list[float], volumes: Optional[list[float]] = None, end: date = LAST
) -> pd.DataFrame:
    index = pd.bdate_range(end=pd.Timestamp(end), periods=len(closes))
    return pd.DataFrame(
        {"Close": closes, "Volume": volumes or [1000.0] * len(closes)}, index=index
    )


def _strong_technicals() -> rules.DdpTechnicals:
    return rules.DdpTechnicals(
        ok=True,
        close=120.0,
        ma20=110.0,
        ma50=105.0,
        ma200=90.0,
        ma20_rising=True,
        rvol=1.5,
        ret_20d=0.10,
        spy_ret_20d=0.02,
        price_volume_up_5d=True,
    )


def _inputs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "technicals": _strong_technicals(),
        "pe_rank": 0.0,
        "fwd_pe": 20.0,
        "peg": 0.8,
        "forward_growth": 0.50,
        "revision_score_30d": 100.0,
        "basis_mismatch": False,
        "revenue_accelerating": True,
        "gross_margin_expanding": True,
        "operating_margin_expanding": True,
        "fcf": 10.0,
        "ocf": 12.0,
        "net_income": 10.0,
        "double_beat": True,
        "software": False,
        "strong_cyclical": False,
        "eps_yoy": 0.30,
        "rule_of_40_value": 0.30,
    }
    base.update(overrides)
    return base


# --- P/E 分位與長條 ---
@pytest.mark.parametrize(
    "history",
    [
        [10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 22.0, 24.0],
        [10.0, 10.0, 10.0, 10.0, 15.0, 20.0, 25.0, 30.0],
        [10.0, 11.0, 11.0, 11.0, 11.0, 11.0, 30.0, 40.0, 50.0],
        [7.3, 9.1, 9.1, 13.7, 14.2, 19.9, 21.0, 33.3, 33.3, 41.0, 55.5, 60.1],
        [15.0] * 8,
    ],
)
def test_rank_matches_percentile_gate(history: list[float]) -> None:
    gate = float(np.percentile(history, 25))
    probes = list(history) + [gate, 0.0, 1000.0]
    probes += [float(np.nextafter(gate, d)) for d in (-np.inf, np.inf)]
    probes += [float(v) for v in np.linspace(min(history) - 1, max(history) + 1, 301)]
    for current in probes:
        rank = rules.pe_percentile_rank(current, history)
        assert rank is not None
        assert 0.0 <= rank <= 100.0
        assert (rank <= 25.0) == (current <= gate), current


def test_rank_values() -> None:
    history = [30.0, 10.0, 20.0, 20.0, 40.0]
    assert rules.pe_percentile_rank(20.0, history) == 25.0  # 取最低名次
    assert rules.pe_percentile_rank(35.0, history) == pytest.approx(87.5)
    assert rules.pe_percentile_rank(5.0, history) == 0.0
    assert rules.pe_percentile_rank(50.0, history) == 100.0
    assert rules.pe_percentile_rank(None, history) is None
    assert rules.pe_percentile_rank(float("nan"), history) is None
    assert rules.pe_percentile_rank(10.0, []) is None
    assert rules.pe_percentile_rank(10.0, [10.0]) == 0.0


def test_bar_position() -> None:
    assert rules.pe_bar_position(0.0) == 0
    assert rules.pe_bar_position(25.0) == 2
    assert rules.pe_bar_position(25.1) == 3
    assert rules.pe_bar_position(100.0) == 11
    for rank in np.linspace(0, 25, 101):
        assert rules.pe_bar_position(float(rank)) < 3


@pytest.mark.parametrize(
    ("rvol", "label"),
    [
        (None, "資料不足"),
        (0.44, "量縮觀望"),
        (0.70, "量能平穩"),
        (0.97, "量能平穩"),
        (1.50, "溫和放量"),
        (2.30, "資金異常湧入"),
        (1.19, "量能平穩"),
        (1.20, "溫和放量"),
        (2.00, "資金異常湧入"),
    ],
)
def test_rvol_label(rvol: Optional[float], label: str) -> None:
    assert rules.rvol_label(rvol) == label


# --- 估值與產業 ---
def test_valuation_helpers() -> None:
    assert rules.forward_eps_growth(6.0, 4.0) == pytest.approx(0.5)
    assert rules.forward_eps_growth(6.0, -4.0) is None
    assert rules.forward_eps_growth(None, 4.0) is None
    assert rules.is_basis_mismatch(44.1, 20.0)
    assert not rules.is_basis_mismatch(44.0, 20.0)
    assert not rules.is_basis_mismatch(None, 20.0)
    for fwd_pe, label in ((30.0, "合理"), (40.0, "寬鬆上限"), (41.0, "偏貴")):
        result = rules.compute_peg(fwd_pe, 0.20)
        assert result is not None
        assert result.label == label
    assert rules.compute_peg(20.0, 0.0) is None
    assert rules.compute_peg(None, 0.2) is None
    assert rules.rule_of_40(0.3, 0.2) == pytest.approx(0.5)
    assert rules.rule_of_40(None, 0.2) is None


def test_industry_tables() -> None:
    assert rules.is_software("Technology", "Software - Infrastructure")
    assert not rules.is_software("Technology", "Semiconductors")
    assert not rules.is_software(None, None)
    assert rules.is_strong_cyclical("MU", "Technology", "Semiconductors")
    assert not rules.is_strong_cyclical("NVDA", "Technology", "Semiconductors")
    assert not rules.is_strong_cyclical("AVGO", "Technology", "Semiconductors")
    assert rules.is_strong_cyclical("XYZ", "Industrials", "Marine Shipping")
    assert rules.is_strong_cyclical("XOM", "Energy", "Oil & Gas Integrated")


# --- 技術面 ---
def test_technicals_ignores_incomplete_bar() -> None:
    closes = [100.0 + i * 0.5 for i in range(220)]
    volumes = [1000.0] * 219 + [2000.0]
    frame = _frame(closes, volumes)
    intraday = _frame([1.0], [5.0], end=date(2026, 12, 31))
    spy = _frame([400.0] * 220)

    result = rules.evaluate_technicals(pd.concat([frame, intraday]), spy, LAST)

    assert result == rules.evaluate_technicals(frame, spy, LAST)
    assert result.ok
    assert result.close == closes[-1]
    assert result.rvol == pytest.approx(2.0)  # 分母不含當日
    assert result.ma200 is not None
    assert result.ma20_rising is True
    assert result.ret_20d == pytest.approx(closes[-1] / closes[-21] - 1)
    assert result.spy_ret_20d == pytest.approx(0.0)
    assert result.price_volume_up_5d is True


def test_technicals_duplicate_date_keeps_last() -> None:
    frame = _frame([100.0] * 30)
    duplicate = _frame([111.0], [3000.0])
    result = rules.evaluate_technicals(pd.concat([frame, duplicate]), frame, LAST)
    assert result.close == 111.0
    assert result.ma20 == pytest.approx((100.0 * 19 + 111.0) / 20)
    assert result.rvol == pytest.approx(3.0)


def test_technicals_stale_data_is_all_none() -> None:
    stale = _frame([100.0] * 60, end=date(2026, 12, 29))
    for frame in (stale, pd.DataFrame()):
        result = rules.evaluate_technicals(frame, stale, LAST)
        assert result == rules.DdpTechnicals(ok=False)


def test_technicals_short_history_and_stale_spy() -> None:
    frame = _frame([100.0] * 20)
    spy = _frame([400.0] * 60, end=date(2026, 12, 29))
    result = rules.evaluate_technicals(frame, spy, LAST)
    assert result.ok
    assert result.ma20 == 100.0
    assert result.ma50 is None
    assert result.ma200 is None
    assert result.ma20_rising is None
    assert result.rvol is None
    assert result.ret_20d is None
    assert result.spy_ret_20d is None


def test_technicals_timezone_aware_index() -> None:
    frame = _frame([100.0] * 30).tz_localize("America/New_York")
    assert rules.evaluate_technicals(frame, frame, LAST).ok


# --- 評分 ---
def test_full_score() -> None:
    result = rules.score_ddp(**_inputs())
    assert result.score == 100.0
    assert result.components == {
        "估值": 25.0,
        "前瞻": 25.0,
        "品質": 15.0,
        "趨勢": 20.0,
        "結構": 15.0,
    }
    assert result.penalties == {}
    assert result.warnings == ()


def test_missing_revision_and_beat_are_renormalised() -> None:
    full = rules.score_ddp(**_inputs(revision_score_30d=None, double_beat=None))
    assert full.score == 100.0
    assert full.components["前瞻"] == 25.0
    assert "結構" not in full.components
    missed = rules.score_ddp(**_inputs(double_beat=False))
    assert missed.score == 85.0


def test_missing_optional_fields_score_zero() -> None:
    result = rules.score_ddp(
        **_inputs(
            technicals=rules.DdpTechnicals(ok=False),
            pe_rank=None,
            fwd_pe=None,
            peg=None,
            forward_growth=None,
            revision_score_30d=None,
            revenue_accelerating=None,
            gross_margin_expanding=None,
            operating_margin_expanding=None,
            fcf=None,
            ocf=None,
            net_income=None,
            double_beat=None,
            eps_yoy=None,
            rule_of_40_value=None,
        )
    )
    assert result.score == 0.0
    assert result.penalties == {}


def test_basis_mismatch_zeroes_growth_and_peg() -> None:
    result = rules.score_ddp(**_inputs(basis_mismatch=True))
    assert result.components["估值"] == 15.0
    assert result.components["前瞻"] == 10.0
    assert result.warnings == (rules.WARNING_BASIS_MISMATCH,)


def test_high_forward_pe() -> None:
    assert rules.score_ddp(**_inputs(fwd_pe=45.0)).penalties == {}
    result = rules.score_ddp(**_inputs(fwd_pe=45.1))
    assert result.components["估值"] == 0.0
    assert result.score == 55.0
    assert result.warnings == (rules.WARNING_HIGH_VALUATION,)


def test_quiet_volume_and_below_ma_penalties() -> None:
    weak = replace(_strong_technicals(), rvol=0.5, ma50=130.0, ma200=140.0)
    result = rules.score_ddp(**_inputs(technicals=weak))
    assert sorted(result.penalties.values()) == [-15.0, -10.0]  # 均線只扣一次
    assert result.score == 65.0


def test_score_is_clamped_to_zero() -> None:
    weak = replace(_strong_technicals(), close=1.0, rvol=0.1)
    result = rules.score_ddp(
        **_inputs(
            technicals=weak,
            pe_rank=None,
            fwd_pe=50.0,
            forward_growth=None,
            revision_score_30d=None,
            revenue_accelerating=False,
            gross_margin_expanding=False,
            operating_margin_expanding=False,
            fcf=-1.0,
            double_beat=False,
        )
    )
    assert result.score == 0.0


def test_numpy_bools_and_non_finite_rank() -> None:
    yes: Any = np.bool_(True)
    result = rules.score_ddp(
        **_inputs(
            revenue_accelerating=yes,
            gross_margin_expanding=yes,
            operating_margin_expanding=None,
        )
    )
    assert result.components["品質"] == 15.0
    tech = replace(_strong_technicals(), ma50=130.0, ma20_rising=yes, rvol=1.0)
    tech = replace(tech, price_volume_up_5d=yes)
    assert rules.classify_tier(tech, 90.0, cycle_peak=False) == rules.ACTIONABLE
    missing = rules.score_ddp(**_inputs(pe_rank=float("nan"), peg=None))
    assert missing.components["估值"] == 0.0


@pytest.mark.parametrize(
    ("software", "ro40", "warning"),
    [
        (True, 0.40, rules.WARNING_HIGH_PE_SOFTWARE),
        (True, 0.39, rules.WARNING_HIGH_VALUATION),
        (True, None, rules.WARNING_HIGH_VALUATION),
        (False, 0.80, rules.WARNING_HIGH_VALUATION),
    ],
)
def test_high_pe_warning_split(
    software: bool, ro40: Optional[float], warning: str
) -> None:
    result = rules.score_ddp(
        **_inputs(fwd_pe=45.1, software=software, rule_of_40_value=ro40)
    )
    assert result.warnings == (warning,)
    assert result.penalties == {"Forward P/E 高於 45": -20.0}


def test_software_without_high_pe_has_no_warning() -> None:
    result = rules.score_ddp(
        **_inputs(fwd_pe=45.0, software=True, rule_of_40_value=0.80)
    )
    assert result.warnings == ()
    assert result.penalties == {}


@pytest.mark.parametrize(
    ("cyclical", "fwd_pe", "eps_yoy", "expected"),
    [
        (True, 9.9, 1.51, True),
        (False, 9.9, 1.51, False),
        (True, 10.0, 1.51, False),
        (True, 0.0, 1.51, False),
        (True, 9.9, 1.5, False),
        (True, None, 1.51, False),
        (True, 9.9, None, False),
    ],
)
def test_is_cycle_peak(
    cyclical: bool,
    fwd_pe: Optional[float],
    eps_yoy: Optional[float],
    expected: bool,
) -> None:
    assert rules.is_cycle_peak(cyclical, fwd_pe, eps_yoy) is expected


# --- 分級與狀態鎖 ---
def test_classify_tier() -> None:
    tech = _strong_technicals()
    assert rules.classify_tier(tech, 75.0, cycle_peak=False) == rules.ACTIONABLE
    assert rules.classify_tier(tech, 74.9, cycle_peak=False) == rules.WATCHLIST
    assert rules.classify_tier(tech, 100.0, cycle_peak=True) == rules.WATCHLIST
    failures = [
        replace(tech, ok=False),
        replace(tech, ma20_rising=False, ma50=130.0),
        replace(tech, rvol=1.0, price_volume_up_5d=False),
        replace(tech, ret_20d=0.01),
        replace(tech, ret_20d=None),
    ]
    for failed in failures:
        assert rules.classify_tier(failed, 90.0, cycle_peak=False) == rules.WATCHLIST
    assert (
        rules.classify_tier(replace(tech, ma20_rising=False), 90.0, cycle_peak=False)
        == "ACTIONABLE"
    )
    assert (
        rules.classify_tier(replace(tech, rvol=None), 90.0, cycle_peak=False)
        == "ACTIONABLE"
    )

    no_spy = replace(tech, spy_ret_20d=None)
    assert rules.classify_tier(no_spy, 90.0, cycle_peak=False) == rules.ACTIONABLE
    assert rules.tier_notes(no_spy) == (rules.NOTE_NO_SPY,)
    assert rules.tier_notes(tech) == ()


def test_entry_lock() -> None:
    assert not rules.DdpEntryLock().locked
    for lock in (
        rules.DdpEntryLock(account_blocked=True),
        rules.DdpEntryLock(regime_c=True),
        rules.DdpEntryLock(unknown=True),
    ):
        assert lock.locked
    with pytest.raises(FrozenInstanceError):
        rules.DdpEntryLock().unknown = True  # type: ignore[misc]


# --- 六檔案例（除規格指定的數字外皆為假設值） ---
def _run(
    **overrides: Any,
) -> tuple[rules.DdpScoreResult, rules.Tier]:
    inputs = _inputs(**overrides)
    result = rules.score_ddp(**inputs)
    cycle_peak = rules.is_cycle_peak(
        inputs["strong_cyclical"], inputs["fwd_pe"], inputs["eps_yoy"]
    )
    tier = rules.classify_tier(
        inputs["technicals"], result.score, cycle_peak=cycle_peak
    )
    return result, tier


def test_case_msft_volume_decides_tier() -> None:
    fundamentals: dict[str, Any] = {
        "pe_rank": 10.0,
        "fwd_pe": 28.0,
        "peg": 1.2,
        "forward_growth": 0.30,
        "software": True,
        "rule_of_40_value": 0.48,
    }
    quiet = replace(_strong_technicals(), rvol=0.97, price_volume_up_5d=False)
    weak, weak_tier = _run(technicals=quiet, **fundamentals)
    strong, strong_tier = _run(**fundamentals)

    for result in (weak, strong):
        assert result.penalties == {}
        assert result.warnings == ()
        assert result.score >= rules.ACTIONABLE_MIN_SCORE
    assert weak_tier == rules.WATCHLIST
    assert strong_tier == rules.ACTIONABLE


def test_case_mu_cycle_peak() -> None:
    result, tier = _run(
        fwd_pe=3.88,
        eps_yoy=7.954,
        strong_cyclical=rules.is_strong_cyclical("MU", "Technology", "Semiconductors"),
    )
    assert result.penalties == {"週期見頂風險": -25.0}
    assert result.warnings == (rules.WARNING_CYCLE_PEAK,)
    # 分數達 ACTIONABLE 下限仍只進觀察池
    assert result.score == 75.0
    assert tier == rules.WATCHLIST


def test_case_pltr_high_valuation() -> None:
    result, tier = _run(fwd_pe=80.68, software=True, rule_of_40_value=1.0)
    assert result.penalties == {"Forward P/E 高於 45": -20.0}
    assert result.warnings == (rules.WARNING_HIGH_PE_SOFTWARE,)
    assert result.score == 55.0
    assert tier == rules.WATCHLIST


def test_case_avgo_basis_mismatch() -> None:
    mismatch = rules.is_basis_mismatch(41.31, 13.03)
    assert mismatch
    result, _ = _run(fwd_pe=13.03, basis_mismatch=mismatch)
    assert result.warnings == (rules.WARNING_BASIS_MISMATCH,)
    assert result.score == 75.0


def test_case_dell_quiet_volume() -> None:
    quiet = replace(_strong_technicals(), rvol=0.44, price_volume_up_5d=False)
    assert rules.rvol_label(quiet.rvol) == "量縮觀望"
    result, tier = _run(technicals=quiet, strong_cyclical=True, fwd_pe=12.0)
    assert result.penalties == {"量能萎縮": -10.0}
    assert tier == rules.WATCHLIST


def test_case_nvda_right_side_filter() -> None:
    breakdown = replace(
        _strong_technicals(), close=100.0, ma20=110.0, ma50=105.0, ma20_rising=False
    )
    falling, falling_tier = _run(technicals=breakdown)
    launching, launching_tier = _run()

    assert falling.penalties == {"跌破 50MA 或 200MA": -15.0}
    assert falling_tier == rules.WATCHLIST
    assert launching.penalties == {}
    assert launching_tier == rules.ACTIONABLE
