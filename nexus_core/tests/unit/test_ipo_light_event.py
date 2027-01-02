"""單元測試：新股輕倉事件例外純函式規則與 P1 卡片組裝。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Literal, Optional
from zoneinfo import ZoneInfo

import pytest

from market_analysis.hy_oas_throttle import (
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
)
from market_analysis.mdd_guard import STATE_NORMAL, STATE_RED, STATE_YELLOW
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    build_p1_card,
    label_p1_wall_basis,
)
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.ipo_light_event import (
    IPO_MAX_LISTING_TRADING_DAYS,
    IPO_MAX_NOMINAL_PCT_NAV,
    IPO_MAX_RISK_PCT_NAV,
    IPO_MIN_CALL_WALL_ROOM_PCT,
    IPO_MIN_MARKET_CAP_MILLIONS_USD,
    IPO_MIN_RVOL_15M,
    IPO_STOP_MAX_PCT,
    IpoLightInputs,
    compute_ipo_stop,
    count_listing_trading_days,
    evaluate_ipo_light_event,
    ipo_needs_room_wall,
    size_ipo_light_order,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)
from market_analysis.regime_allocation import EntryFundingPlan

ET = ZoneInfo("America/New_York")
NOW_OK = datetime(2026, 12, 2, 12, 0, tzinfo=ET)
TRADE_DATE = date(2026, 12, 2)


def _regime_a(
    *,
    allow_channel1: bool = True,
    regime: Literal["A", "B", "C", "UNKNOWN"] = "A",
) -> RegimeDecision:
    return RegimeDecision(
        regime=regime,
        spx_buffer_pct=1.2,
        unlock_full_cc=False,
        allow_channel1=allow_channel1,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        hy_oas_tier=TIER_NORMAL,
    )


def _base_inputs() -> IpoLightInputs:
    return IpoLightInputs(
        symbol="IPOX",
        spot=100.0,
        atr_15m=1.0,  # 2.5 * 1.0 = $2.50 -> stop $97.50 (2.5%)
        session_vwap=99.0,
        rvol_15m=1.8,
        momentum=MomentumSnapshot(w=None, d3=None, d=None, m65=1.2),
        listing_trading_days=20,
        market_cap_millions_usd=25_000.0,
        is_etf=False,
        room_call_wall=105.0,
        trade_date=TRADE_DATE,
        earnings_date=None,
        quality=DataQuality(
            max_pain_degraded=True,  # 新股豁免 Max Pain 降級／缺失
            using_cached_data=False,
            gex_age_minutes=5.0,
            micro_15m_available=True,
        ),
        nav=100_000.0,
        mdd_level=STATE_NORMAL,
        hy_oas_available=True,
        hy_oas_tier=TIER_NORMAL,
    )


def _confirmed_cap(strike: float, expiry: str = "2026-12-18") -> StoCapRecord:
    rec = create_intraday_sto_cap(
        "IPOX", expiry, strike, 16, 500, 100, TRADE_DATE.isoformat()
    )
    rec = review_sto_cap_post_market(rec, post_market_is_sto=True)
    return verify_sto_cap_next_day_oi(
        rec,
        next_day_oi=600,
        confirmed_trade_date=TRADE_DATE.isoformat(),
    )


def _compliance() -> ComplianceSnapshot:
    return ComplianceSnapshot(
        is_odd_lot=True,
        active_trades_today=0,
        has_long_stopout_today=False,
        stage0_count=0,
        rs_leader_count=0,
        mdd_level=STATE_NORMAL,
        ch1_slots_used=0,
        ch1_slots_max=2,
        cash_scenario="A",
        ch4_reserve_available=True,
        reserve_after_pct=50.0,
        boxx_floor_pct=40.0,
    )


def _funding_plan(cash_usd: float = 1_500.0) -> EntryFundingPlan:
    return EntryFundingPlan(
        ok=True,
        cash_usd=cash_usd,
        sells=(),
        sell_usd=0.0,
        boxx_pct_after=40.0,
        reserve_pct_after=50.0,
        cc_locked=(),
        reasons=(),
    )


# ── count_listing_trading_days ────────────────────────────────────────────
def test_count_listing_trading_days_basic_and_short_circuit() -> None:
    calls = 0

    def weekday(day: date) -> bool:
        nonlocal calls
        calls += 1
        return day.weekday() < 5

    assert count_listing_trading_days(None, TRADE_DATE, weekday) is None
    assert (
        count_listing_trading_days(TRADE_DATE + timedelta(days=1), TRADE_DATE, weekday)
        is None
    )
    assert count_listing_trading_days(TRADE_DATE, TRADE_DATE, weekday) == 1

    calls = 0
    old_ipo = date(1980, 12, 12)
    assert (
        count_listing_trading_days(old_ipo, TRADE_DATE, weekday)
        == IPO_MAX_LISTING_TRADING_DAYS
    )
    # 必須提早短路，不可掃描 45 年（16,000+ 天）
    assert calls < 120


# ── compute_ipo_stop ─────────────────────────────────────────────────────
def test_compute_ipo_stop_floor_atr_ceil_and_rejects() -> None:
    # 2.5 * 0.2 = 0.5 < 2.0% floor ($2.00)
    floor_stop = compute_ipo_stop(100.0, 0.2)
    assert floor_stop is not None
    assert floor_stop.basis == "MIN_PCT"
    assert floor_stop.stop_price == pytest.approx(98.0)

    # 2.5 * 1.001 = 2.5025 -> 97.4975 ceil -> 97.50
    atr_stop = compute_ipo_stop(100.0, 1.001)
    assert atr_stop is not None
    assert atr_stop.basis == "ATR15"
    assert atr_stop.stop_price == pytest.approx(97.50)

    # 寬度 > 8.0% 拒絕
    assert compute_ipo_stop(100.0, 3.21) is None
    # 邊界剛好 8.0% 通過
    exact_max = compute_ipo_stop(100.0, 3.2)
    assert exact_max is not None
    assert exact_max.width_pct == pytest.approx(IPO_STOP_MAX_PCT)

    assert compute_ipo_stop(None, 1.0) is None
    assert compute_ipo_stop(100.0, None) is None
    assert compute_ipo_stop(100.0, 0.0) is None
    assert compute_ipo_stop(100.0, float("nan")) is None


# ── size_ipo_light_order ─────────────────────────────────────────────────
def test_size_ipo_light_order_double_caps_and_correlation() -> None:
    # 名目上限主導：100k * 1.5% / 100 = 15 股；風險上限 100k * 0.15% / 2 = 75 股
    nominal = size_ipo_light_order(100_000.0, 100.0, 98.0)
    assert nominal.shares == 15
    assert nominal.bottleneck == "nominal"
    assert nominal.nominal_pct_nav == pytest.approx(1.5)
    assert nominal.risk_pct_nav == pytest.approx(0.03)

    # 風險上限主導：100k * 0.15% / 5 = 30 股；100k * 1.5% / 50 = 30 股 -> 用較寬停損讓風險主導
    # 100k * 1.5% / 100 = 15 股；停損 12 元 -> 100k * 0.15% / 12 = 12 股
    risk_capped = size_ipo_light_order(100_000.0, 100.0, 88.0)
    assert risk_capped.shares == 12
    assert risk_capped.bottleneck == "risk"
    assert risk_capped.risk_pct_nav is not None
    assert risk_capped.risk_pct_nav <= IPO_MAX_RISK_PCT_NAV

    # 主題／板塊剩餘額度主導
    corr = size_ipo_light_order(100_000.0, 100.0, 98.0, correlation_remaining_usd=450.0)
    assert corr.shares == 4
    assert corr.bottleneck == "correlation"

    # 不足 1 股或無效輸入 fail-closed
    too_small = size_ipo_light_order(10_000.0, 500.0, 490.0)
    assert too_small.shares == 0
    assert too_small.reason is not None
    assert size_ipo_light_order(None, 100.0, 98.0).shares == 0
    assert size_ipo_light_order(100_000.0, 100.0, 100.0).shares == 0
    assert (
        size_ipo_light_order(
            100_000.0, 100.0, 98.0, correlation_remaining_usd=0.0
        ).shares
        == 0
    )


def test_size_ipo_light_order_strictly_bounds_risk_when_stop_tight() -> None:
    # 100k * 1.5% = 1500 -> 15 股；停損 $2.00 -> 風險 = $30 = 0.03% <= 0.15%
    tight = size_ipo_light_order(100_000.0, 100.0, 98.0)
    assert tight.shares == 15
    assert tight.risk_pct_nav is not None
    assert tight.risk_pct_nav <= IPO_MAX_RISK_PCT_NAV
    assert tight.nominal_pct_nav is not None
    assert tight.nominal_pct_nav <= IPO_MAX_NOMINAL_PCT_NAV


def test_size_ipo_light_order_trims_floor_eps_boundary_share() -> None:
    # 1500 / 100.0000006 = 14.99999991 -> 加 _FLOOR_EPS 後為 15 股，但 15 股名目略超 _EPS
    # 須下修至 14 股而非直接拒絕為 0 股
    trimmed = size_ipo_light_order(100_000.0, 100.0000006, 98.0)
    assert trimmed.shares == 14
    assert trimmed.nominal_pct_nav is not None
    assert trimmed.nominal_pct_nav <= IPO_MAX_NOMINAL_PCT_NAV
    assert trimmed.reason is None


# ── evaluate_ipo_light_event ─────────────────────────────────────────────
def test_happy_path_ignores_w_3d_d_and_max_pain() -> None:
    res = evaluate_ipo_light_event(
        replace(
            _base_inputs(), momentum=MomentumSnapshot(w=None, d3=None, d=-5.0, m65=0.8)
        ),
        _regime_a(),
        NOW_OK,
    )
    assert res.status == "ENTRY"
    assert res.channel == "CH1"
    assert res.entry_kind == "IPO_LIGHT_EVENT"
    assert res.priority == "P1"
    assert res.stage == 1
    assert res.target_shares == 15  # min(100k*1.5%/100=15, 100k*0.15%/2.50=60) = 15 股
    assert res.stop_price == pytest.approx(97.50)
    assert res.new_call_wall == pytest.approx(105.0)
    assert res.rr == pytest.approx(2.0)
    assert res.max_loss_pct_nav is not None
    assert res.max_loss_pct_nav <= IPO_MAX_RISK_PCT_NAV
    assert res.target_capital_pct is not None
    assert res.target_capital_pct <= IPO_MAX_NOMINAL_PCT_NAV


@pytest.mark.parametrize("age", [1, 59])
def test_listing_age_valid_boundaries(age: int) -> None:
    res = evaluate_ipo_light_event(
        replace(_base_inputs(), listing_trading_days=age), _regime_a(), NOW_OK
    )
    assert res.status == "ENTRY"


@pytest.mark.parametrize("age", [60, 0, -3, None])
def test_listing_age_invalid_boundaries(age: Optional[int]) -> None:
    res = evaluate_ipo_light_event(
        replace(_base_inputs(), listing_trading_days=age), _regime_a(), NOW_OK
    )
    assert res.status == "VETOED"


@pytest.mark.parametrize(
    ("cap", "expected"),
    [
        (9_999.9, "VETOED"),
        (IPO_MIN_MARKET_CAP_MILLIONS_USD, "ENTRY"),
        (None, "VETOED"),
        (float("nan"), "VETOED"),
    ],
)
def test_market_cap_boundaries(cap: Optional[float], expected: str) -> None:
    res = evaluate_ipo_light_event(
        replace(_base_inputs(), market_cap_millions_usd=cap), _regime_a(), NOW_OK
    )
    assert res.status == expected


def test_etf_and_excluded_symbol_rejected() -> None:
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), is_etf=True), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), symbol="SPY"), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )


def test_four_entry_criteria_vetoes_and_sto_cap() -> None:
    # 1. 65m <= 0
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), momentum=MomentumSnapshot(m65=0.0)),
            _regime_a(),
            NOW_OK,
        ).status
        == "VETOED"
    )
    # 2. spot < vwap
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), session_vwap=100.5), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    # 3. CallWall room < 2.0%
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), room_call_wall=101.9), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    # 3b. exact 2.0% room passes
    assert (
        evaluate_ipo_light_event(
            replace(
                _base_inputs(),
                room_call_wall=100.0 * (1.0 + IPO_MIN_CALL_WALL_ROOM_PCT / 100.0),
            ),
            _regime_a(),
            NOW_OK,
        ).status
        == "ENTRY"
    )
    # 3c. confirmed STO hard cap reduces ceiling below 2.0%
    cap = _confirmed_cap(101.5)
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), room_call_wall=120.0, sto_cap_records=(cap,)),
            _regime_a(),
            NOW_OK,
        ).status
        == "VETOED"
    )
    # 4. RVOL < 1.5x
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), rvol_15m=IPO_MIN_RVOL_15M - 0.01),
            _regime_a(),
            NOW_OK,
        ).status
        == "VETOED"
    )


def test_regime_ab_alert_window_mdd_hy_earnings_freshness_vetoes() -> None:
    # AB_ALERT: regime=="A" 但 allow_channel1=False
    assert (
        evaluate_ipo_light_event(
            _base_inputs(), _regime_a(allow_channel1=False), NOW_OK
        ).status
        == "BLOCKED"
    )
    # 體制 B 封鎖
    assert (
        evaluate_ipo_light_event(
            _base_inputs(), _regime_a(regime="B", allow_channel1=False), NOW_OK
        ).status
        == "BLOCKED"
    )
    # 視窗外封鎖
    outside = datetime(2026, 12, 2, 10, 0, tzinfo=ET)
    assert (
        evaluate_ipo_light_event(_base_inputs(), _regime_a(), outside).status
        == "BLOCKED"
    )
    # MDD 紅燈／未知
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), mdd_level=STATE_RED), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), mdd_level=None), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    # MDD 黃燈允許（新股本就極輕倉）
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), mdd_level=STATE_YELLOW), _regime_a(), NOW_OK
        ).status
        == "ENTRY"
    )
    # HY OAS 不可用／系統性壓力
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), hy_oas_available=False), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), hy_oas_tier=TIER_SYSTEMIC), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), hy_oas_tier=TIER_REDUCE), _regime_a(), NOW_OK
        ).status
        == "ENTRY"
    )
    # 財報隔離
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), earnings_date=TRADE_DATE + timedelta(days=1)),
            _regime_a(),
            NOW_OK,
        ).status
        == "VETOED"
    )
    # 資料過期／快取／micro_15m 缺失
    stale_q = DataQuality(
        max_pain_degraded=True,
        using_cached_data=False,
        gex_age_minutes=31.0,
        micro_15m_available=True,
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), quality=stale_q), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    cached_q = DataQuality(
        max_pain_degraded=True,
        using_cached_data=True,
        gex_age_minutes=5.0,
        micro_15m_available=True,
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), quality=cached_q), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )
    no_micro_q = DataQuality(
        max_pain_degraded=True,
        using_cached_data=False,
        gex_age_minutes=5.0,
        micro_15m_available=False,
    )
    assert (
        evaluate_ipo_light_event(
            replace(_base_inputs(), quality=no_micro_q), _regime_a(), NOW_OK
        ).status
        == "VETOED"
    )


def test_ipo_needs_room_wall_probe() -> None:
    assert (
        ipo_needs_room_wall(
            replace(_base_inputs(), room_call_wall=None), _regime_a(), NOW_OK
        )
        is True
    )
    assert (
        ipo_needs_room_wall(
            replace(_base_inputs(), room_call_wall=None, rvol_15m=1.1),
            _regime_a(),
            NOW_OK,
        )
        is False
    )
    assert (
        ipo_needs_room_wall(
            replace(
                _base_inputs(),
                room_call_wall=None,
                market_cap_millions_usd=5_000.0,
            ),
            _regime_a(),
            NOW_OK,
        )
        is False
    )
    # 已被確認 STO 硬封頂壓至 < 2% 時不需再打期權鏈
    assert (
        ipo_needs_room_wall(
            replace(
                _base_inputs(),
                room_call_wall=None,
                sto_cap_records=(_confirmed_cap(101.0),),
            ),
            _regime_a(),
            NOW_OK,
        )
        is False
    )


# ── build_p1_card formatting ──────────────────────────────────────────────
def test_build_p1_card_ipo_light_event_formatting_and_refusal() -> None:
    ev = evaluate_ipo_light_event(_base_inputs(), _regime_a(), NOW_OK)
    assert ev.status == "ENTRY"
    card = build_p1_card(
        ev,
        generated_at=NOW_OK,
        funding=FundingInstruction(_funding_plan(600.0), ev.target_shares, 100.0),
        compliance=_compliance(),
        nav=100_000.0,
        is_add_on=False,
    )
    card = label_p1_wall_basis(card, "DTE≥5 CallWall $105.00")
    assert len(card.items) == 6
    assert "新股輕倉事件例外" in card.items[0]
    assert "上限 <= 0.15% NAV" in card.items[3]
    assert "Max Pain" not in card.items[4]
    assert "MDD 等級" in card.items[4]
    assert "Tier 1 槽位" in card.items[4]
    assert "新股輕倉事件例外" in card.items[4]
    assert "Session VWAP $99.00" in card.items[5]
    assert "上檔壓力牆 $105" in card.items[5]
    assert "目標牆基準：DTE≥5 CallWall $105.00" in card.items[3]

    # 若 max_loss_pct_nav 與 nav 皆缺失，必須拒絕出卡
    ev_no_loss = replace(ev, max_loss_pct_nav=None)
    with pytest.raises(CardRefused):
        build_p1_card(
            ev_no_loss,
            generated_at=NOW_OK,
            funding=FundingInstruction(_funding_plan(600.0), ev.target_shares, 100.0),
            compliance=_compliance(),
            nav=math.nan,
            is_add_on=False,
        )
