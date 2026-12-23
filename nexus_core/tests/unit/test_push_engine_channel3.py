"""通道 3（RS Leader）評估器單元測試。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Optional

import pytest

from market_analysis.push_engine.channel3_rs_leader import (
    Ch3Inputs,
    evaluate_channel3,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=ET_TZ)
GOOD_Q = DataQuality(
    max_pain_degraded=False,
    using_cached_data=False,
    gex_age_minutes=5.0,
    micro_15m_available=True,
)
MOM = MomentumSnapshot(w=1.0, d3=1.0, d=1.0)


def _regime(allow: bool = True) -> RegimeDecision:
    base = route_regime(100.0, 101.0, 20.0, 1.0, False)  # 體制 B
    return replace(base, allow_channel3=allow)


def _inp(**kw: object) -> Ch3Inputs:
    base = Ch3Inputs(
        symbol="NVDA",
        spot=105.0,
        session_vwap=99.0,
        nav=100_000.0,
        atr_15m=0.5,
        original_call_wall=100.0,
        new_call_wall=110.0,
        volume_breakout=True,
        momentum=MOM,
        max_pain=100.0,
        earnings_date=date(2027, 1, 20),
        quality=GOOD_Q,
        rs_leader_active_ticker=None,
        stage0_pcts=(),
        boxx_price=100.0,
        open_stop_loss_pcts=(),
    )
    # 預設：BOXX 市值等於 NAV、現有部位停損虧損為 0，使合併檢核不干擾其他規則
    nav = kw.get("nav", base.nav)
    assert isinstance(nav, float)
    kw.setdefault("boxx_shares", nav / 100.0)
    held = kw.get("stage0_pcts") or ()
    assert isinstance(held, tuple)
    kw.setdefault("open_stop_loss_pcts", (0.0,) * len(held))
    return replace(base, **kw)  # type: ignore[arg-type]


def test_entry_happy_path() -> None:
    r = evaluate_channel3(_inp(), _regime(), NOW)
    assert r.status == "ENTRY" and r.priority == "P1"
    assert r.breakout_wall == 100.0 and r.new_call_wall == 110.0
    assert r.risk_per_share == 2.1  # 2%×105 > 2×0.5
    assert r.stop_price is not None and abs(r.stop_price - 102.9) < 1e-9
    assert r.target_capital_pct is not None and r.target_capital_pct <= 10.0
    assert r.max_loss_pct_nav is not None and r.max_loss_pct_nav <= 1.0


def test_regime_gating() -> None:
    assert evaluate_channel3(_inp(), _regime(False), NOW).status == "BLOCKED"


def test_active_leader_blocks() -> None:
    r = evaluate_channel3(_inp(rs_leader_active_ticker="AMD"), _regime(), NOW)
    assert r.status == "BLOCKED"


def test_lock1_each_timeframe() -> None:
    for m in (
        MomentumSnapshot(w=-1.0, d3=1.0, d=1.0),
        MomentumSnapshot(w=1.0, d3=0.0, d=1.0),
        MomentumSnapshot(w=1.0, d3=1.0, d=None),
    ):
        assert evaluate_channel3(_inp(momentum=m), _regime(), NOW).status == "VETOED"


def test_lock2_conditions() -> None:
    reg = _regime()
    assert (
        evaluate_channel3(_inp(volume_breakout=False, spot=90.0), reg, NOW).status
        == "VETOED"
    )
    assert evaluate_channel3(_inp(new_call_wall=100.0), reg, NOW).status == "VETOED"
    assert evaluate_channel3(_inp(new_call_wall=105.0), reg, NOW).status == "VETOED"
    assert evaluate_channel3(_inp(new_call_wall=None), reg, NOW).status == "VETOED"


def test_lock3_max_pain() -> None:
    # 乖離 +25% 放行、+25.5% 否決
    assert (
        evaluate_channel3(
            _inp(spot=125.0, max_pain=100.0, new_call_wall=130.0), _regime(), NOW
        ).status
        == "ENTRY"
    )
    r = evaluate_channel3(
        _inp(spot=125.5, max_pain=100.0, new_call_wall=130.0), _regime(), NOW
    )
    assert r.status == "VETOED"


def test_unknown_earnings_note_propagates() -> None:
    r = evaluate_channel3(_inp(earnings_date=None), _regime(), NOW)
    assert r.status == "ENTRY" and any("財報日未知" in n for n in r.notes)


def test_risk_cap_edge() -> None:
    # 2×ATR = 10.5 = 10%×105 → 剛好放行；略大則否決
    assert evaluate_channel3(_inp(atr_15m=5.25), _regime(), NOW).status == "ENTRY"
    assert evaluate_channel3(_inp(atr_15m=5.26), _regime(), NOW).status == "VETOED"


def test_risk_uses_atr_when_larger() -> None:
    r = evaluate_channel3(_inp(atr_15m=2.0), _regime(), NOW)
    assert r.risk_per_share == 4.0


def test_shares_capital_cap() -> None:
    # 風險 2.1 → 1% NAV/2.1 = 476；10% NAV/105 = 95 → 受資金上限限制
    r = evaluate_channel3(_inp(), _regime(), NOW)
    assert r.target_shares == 95


def test_shares_loss_cap() -> None:
    # 風險 10.5 → 1000/10.5 = 95（floor 95.2）；改小 NAV 使風險上限較緊
    r = evaluate_channel3(_inp(atr_15m=5.0, nav=10_000.0), _regime(), NOW)
    assert r.target_shares == 9  # 10%×10000/105=9.5→9；100/10.5=9.5→9
    r2 = evaluate_channel3(_inp(atr_15m=5.0, nav=1_000_000.0), _regime(), NOW)
    assert r2.target_shares == 952  # 10000/10.5 < 100000/105=952.38
    assert r2.max_loss_pct_nav is not None and r2.max_loss_pct_nav <= 1.0


def test_zero_shares_vetoed() -> None:
    assert evaluate_channel3(_inp(nav=50.0), _regime(), NOW).status == "VETOED"


def _watch(spot: float, now: datetime = NOW) -> Optional[str]:
    return evaluate_channel3(
        _inp(spot=spot, volume_breakout=False), _regime(), now
    ).status


def test_p2_band_edges() -> None:
    assert _watch(98.0) == "WATCH"  # 恰 2.0%
    assert _watch(97.99) == "VETOED"
    assert _watch(99.99) == "WATCH"
    assert _watch(100.0) == "VETOED"  # 不在下方
    r = evaluate_channel3(_inp(spot=99.0, volume_breakout=False), _regime(), NOW)
    assert r.priority == "P2" and any("通道 3 P1" in n for n in r.notes)


def test_p2_watch_any_time() -> None:
    early = datetime(2026, 12, 2, 10, 30, tzinfo=ET_TZ)
    assert _watch(99.0, early) == "WATCH"


def test_watch_blocked_by_common_veto() -> None:
    near = {"spot": 99.0, "volume_breakout": False}
    r = evaluate_channel3(_inp(**near, earnings_date=date(2026, 12, 3)), _regime(), NOW)
    assert r.status == "VETOED"
    assert any("財報" in reason for reason in r.reasons)
    assert evaluate_channel3(_inp(**near), _regime(), NOW).status == "WATCH"


def test_window_edges() -> None:
    for h, mi, exp in (
        (11, 29, "BLOCKED"),
        (11, 30, "ENTRY"),
        (15, 19, "ENTRY"),
        (15, 20, "BLOCKED"),
    ):
        now = datetime(2026, 12, 2, h, mi, tzinfo=ET_TZ)
        assert evaluate_channel3(_inp(), _regime(), now).status == exp


# nav 100,000、spot 100 → 100 股（10%）；BOXX 880 股賣 100 股後恰 78%
def _cap_inp(**kw: object) -> Ch3Inputs:
    args: dict[str, object] = {
        "spot": 100.0,
        "atr_15m": 1.0,
        "original_call_wall": 99.0,
        "new_call_wall": 110.0,
        "stage0_pcts": (6.0, 6.0),
        "boxx_shares": 880.0,
    }
    args.update(kw)
    return _inp(**args)


def test_regime_b_cap_exact_22_entry() -> None:
    r = evaluate_channel3(_cap_inp(), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons
    assert r.target_shares == 100


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"stage0_pcts": (6.0, 6.5)}, "超過 22%"),
        ({"stage0_pcts": None}, "曝險無法計算"),
        ({"boxx_shares": 879.0}, "低於 78% 下限"),
        ({"boxx_shares": None}, "BOXX 佔比未知"),
        ({"open_stop_loss_pcts": (1.2, 0.01)}, "超過 1.4% 上限"),
        ({"open_stop_loss_pcts": None}, "停損未知"),
    ],
)
def test_regime_b_cap_blocks(kw: dict[str, object], needle: str) -> None:
    r = evaluate_channel3(_cap_inp(**kw), _regime(), NOW)
    assert r.status == "BLOCKED"
    assert any(needle in reason for reason in r.reasons), r.reasons


def test_regime_b_inputs_default_to_unknown() -> None:
    fields = Ch3Inputs.__dataclass_fields__
    for name in ("stage0_pcts", "boxx_shares", "boxx_price", "open_stop_loss_pcts"):
        assert fields[name].default is None
    assert fields["sto_cap_price"].default is None
    assert fields["sto_cap_records"].default == ()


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
def test_acceptance_scenario_1_tsla_release_passes_lock1(
    squeeze_status: str,
) -> None:
    """驗收情境 1（TSLA）：W=+25.78, 3D=+23.87, D=+30.3 且「⚪ 解除」／Release 通過鎖 1。"""
    tsla_mom = MomentumSnapshot(
        w=25.78, d3=23.87, d=30.3, d_squeeze_status=squeeze_status
    )
    r = evaluate_channel3(_inp(symbol="TSLA", momentum=tsla_mom), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons


@pytest.mark.parametrize(
    ("dte", "post_market_is_sto", "expected_status", "note_needle"),
    [
        (0, None, "WEEKLY_PIN_NOISE", "STO 短週期釘住雜訊"),
        (3, None, "INTRAWEEK_PRESSURE", "STO 週內壓力參考"),
        (14, None, "PROVISIONAL_CAP_WARNING", "STO 暫定封頂警示"),
        (14, True, "PENDING_NEXT_DAY_OI", "STO 待次日 OI 驗證"),
    ],
)
def test_non_confirmed_sto_records_never_veto_ch3(
    dte: int,
    post_market_is_sto: bool | None,
    expected_status: str,
    note_needle: str,
) -> None:
    """四種未升級為 CONFIRMED_HARD_CAP 的 STO 狀態僅附註與標記，不否決通道 3 進場。"""
    rec = create_intraday_sto_cap(
        "NET", "2026-12-18", 106.0, dte, 1500, 1000, "2026-12-01"
    )
    if post_market_is_sto is True:
        rec = review_sto_cap_post_market(rec, post_market_is_sto=True)
    assert rec.status == expected_status

    r = evaluate_channel3(_inp(symbol="NET", sto_cap_records=(rec,)), _regime(), NOW)
    assert r.status == "ENTRY", r.reasons
    assert r.sto_cap_status == expected_status
    assert r.sto_cap_strike == 106.0
    assert any(note_needle in n for n in r.notes), r.notes


def test_confirmed_hard_cap_vetoes_when_room_below_2pct_and_allows_above() -> None:
    """ARM 確認硬封頂：空間 < 2.0% 或 ≤ 現價否決；≥ 2.0% 放行並記錄有效上限。"""
    # spot=105.0, new_call_wall=110.0；106.5 僅 1.43% 空間 → 否決
    tight = _confirmed_sto("ARM", 106.5)
    r_tight = evaluate_channel3(
        _inp(symbol="ARM", sto_cap_records=(tight,)), _regime(), NOW
    )
    assert r_tight.status == "VETOED"
    assert any("確認 STO 硬封頂" in x for x in r_tight.reasons)
    assert r_tight.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert r_tight.sto_cap_strike == 106.5

    # sto_cap_price <= spot → 否決
    r_at_spot = evaluate_channel3(_inp(sto_cap_price=105.0), _regime(), NOW)
    assert r_at_spot.status == "VETOED"
    assert any("無上行空間" in x for x in r_at_spot.reasons)

    # 107.1 恰好 2.0% 空間（< new_call_wall 110.0）→ 放行且附註有效上限
    edge = _confirmed_sto("ARM", 107.1)
    r_edge = evaluate_channel3(
        _inp(symbol="ARM", sto_cap_records=(edge,)), _regime(), NOW
    )
    assert r_edge.status == "ENTRY", r_edge.reasons
    assert r_edge.sto_cap_status == "CONFIRMED_HARD_CAP"
    assert r_edge.sto_cap_strike == 107.1
    assert any("有效上限受確認 STO 硬封頂" in n for n in r_edge.notes)


def test_ch3_optional_flip_vwap_m15_and_heavy_put_bto_guards() -> None:
    assert (
        evaluate_channel3(_inp(stock_gamma_flip=100.0), _regime(), NOW).status
        == "ENTRY"
    )
    for bad_flip in (105.0, 106.0, 0.0, float("nan")):
        assert (
            evaluate_channel3(_inp(stock_gamma_flip=bad_flip), _regime(), NOW).status
            == "VETOED"
        )

    assert evaluate_channel3(_inp(session_vwap=105.0), _regime(), NOW).status == "ENTRY"
    r_none = evaluate_channel3(_inp(session_vwap=None), _regime(), NOW)
    assert r_none.status == "VETOED"
    assert any("VWAP" in x for x in r_none.reasons)
    for bad_vwap in (106.0, 0.0, float("nan")):
        assert (
            evaluate_channel3(_inp(session_vwap=bad_vwap), _regime(), NOW).status
            == "VETOED"
        )

    m_ok = MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m15=0.1)
    assert evaluate_channel3(_inp(momentum=m_ok), _regime(), NOW).status == "ENTRY"
    for bad_m15 in (0.0, -0.5, float("nan")):
        m_bad = MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m15=bad_m15)
        assert (
            evaluate_channel3(_inp(momentum=m_bad), _regime(), NOW).status == "VETOED"
        )

    assert (
        evaluate_channel3(_inp(has_heavy_put_bto=True), _regime(), NOW).status
        == "VETOED"
    )


def test_ch3_resolve_sto_cap_rejects_non_positive_and_below_spot_info() -> None:
    r_zero = evaluate_channel3(_inp(sto_cap_price=0.0), _regime(), NOW)
    assert r_zero.status == "ENTRY"
    assert r_zero.sto_cap_status is None

    below = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 104.0, 14, 1500, 1000, "2026-12-01"
    )
    r_below = evaluate_channel3(_inp(sto_cap_records=(below,)), _regime(), NOW)
    assert r_below.status == "ENTRY"
    assert r_below.sto_cap_status is None
    assert not any("104.00" in n for n in r_below.notes)
