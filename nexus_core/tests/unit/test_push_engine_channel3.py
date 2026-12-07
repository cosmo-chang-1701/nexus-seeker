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
