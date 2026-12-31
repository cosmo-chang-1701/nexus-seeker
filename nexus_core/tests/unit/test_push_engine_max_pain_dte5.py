"""進場閘門的 Max Pain：DTE ≥ 5 到期日、現價分母、通道 4 依 20 日低點放寬與卡片判定。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.embed_builders._x_channel_route import build_channel_route
from cogs.unified_terminal.symbol_deep_dive import _entry_max_pain_fields
from market_analysis.push_engine.card_payload import _compliance_line
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4,
    evaluate_channel4_path_c,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import (
    ch4_max_pain_limit_pct,
    evaluate_common_vetoes,
)
from market_analysis.x_guards import MacroState
from services import push_engine_ch1_inputs as mod
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs
from tests.unit.test_push_engine_cards import _comp
from tests.unit.test_push_engine_ch1_inputs import _Env, env  # noqa: F401
from tests.unit.test_push_engine_channel4 import GOOD_QUALITY, REGIME_A
from tests.unit.test_push_engine_channel4_path_c import _inputs as _path_c_inputs

# 2027-01-04（週一）至 01-08（週五）
WEEK = [date(2027, 1, 4) + timedelta(days=i) for i in range(5)]
EXPIRIES = ["2027-01-08", "2027-01-15", "2027-01-22"]
NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)


# ── 到期日選擇 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("trade_date", WEEK)
def test_entry_expiry_skips_this_week_monday_to_friday(trade_date: date) -> None:
    assert mod.entry_max_pain_expiry(EXPIRIES, trade_date) == date(2027, 1, 15)


def test_entry_expiry_boundary_and_absent() -> None:
    assert mod.entry_max_pain_expiry(["2027-01-09"], WEEK[0]) == date(2027, 1, 9)
    assert mod.entry_max_pain_expiry(["2027-01-08"], WEEK[0]) is None
    assert mod.entry_max_pain_expiry([], WEEK[0]) is None
    assert mod.entry_max_pain_expiry(["bad"], WEEK[0]) is None


@pytest.fixture
def expiry_list() -> Iterator[AsyncMock]:
    fake = AsyncMock(return_value=EXPIRIES)
    with patch.object(mod.market_data_service, "get_all_option_expiries", fake):
        yield fake


@pytest.mark.parametrize("trade_date", WEEK)
async def test_snapshot_requests_dte5_expiry(
    env: _Env,  # noqa: F811
    expiry_list: AsyncMock,
    trade_date: date,
) -> None:
    now = datetime(
        trade_date.year, trade_date.month, trade_date.day, 12, 0, tzinfo=ET_TZ
    )
    snap = await mod.load_ch1_market_snapshot("nvda", now)
    env.max_pain.assert_awaited_once_with("NVDA", expiry="2027-01-15")
    assert snap.max_pain == 100.0
    assert snap.max_pain_degraded is False


@pytest.mark.parametrize("expiries", [[], ["2027-01-08"]])
async def test_snapshot_without_dte5_expiry_is_missing(
    env: _Env,  # noqa: F811
    expiry_list: AsyncMock,
    expiries: list[str],
) -> None:
    expiry_list.return_value = expiries
    now = datetime(2027, 1, 4, 12, 0, tzinfo=ET_TZ)
    snap = await mod.load_ch1_market_snapshot("nvda", now)
    env.max_pain.assert_not_awaited()
    assert snap.max_pain is None
    assert "Max Pain 缺失" in snap.data_gaps
    veto = evaluate_common_vetoes(
        "CH1",
        spot=101.0,
        max_pain=snap.max_pain,
        earnings_date=None,
        today_et=now.date(),
        quality=GOOD_QUALITY,
    )
    assert not veto.passed


async def test_snapshot_expiry_list_failure_is_degraded(
    env: _Env,  # noqa: F811
    expiry_list: AsyncMock,
) -> None:
    expiry_list.side_effect = RuntimeError("boom")
    snap = await mod.load_ch1_market_snapshot("nvda", NOW_ET)
    assert snap.max_pain is None
    assert snap.max_pain_degraded is True


# ── 通道上限邊界 ───────────────────────────────────────────────────────
def _passes(channel: Any, max_pain: Optional[float], **over: Any) -> bool:
    return evaluate_common_vetoes(
        channel,
        spot=100.0,
        max_pain=max_pain,
        earnings_date=None,
        today_et=NOW_ET.date(),
        quality=GOOD_QUALITY,
        **over,
    ).passed


@pytest.mark.parametrize("channel", ["CH1", "STAGE0"])
def test_ch1_stage0_use_price_denominator(channel: str) -> None:
    assert _passes(channel, 85.0)
    assert not _passes(channel, 84.99)


def test_rs_leader_keeps_max_pain_denominator() -> None:
    assert _passes("RS_LEADER", 80.0)
    assert not _passes("RS_LEADER", 79.99)


def test_ch4_limit_boundaries() -> None:
    low = 100.0
    assert ch4_max_pain_limit_pct(low * 1.12, low) == 22.0
    assert ch4_max_pain_limit_pct(112.01, low) == 18.0
    assert ch4_max_pain_limit_pct(90.0, low) == 22.0
    for missing in (None, 0.0, -1.0, float("nan"), float("inf")):
        assert ch4_max_pain_limit_pct(100.0, missing) == 18.0
    assert ch4_max_pain_limit_pct(float("nan"), low) == 18.0
    assert _passes("CH4", 78.0, ch4_limit_pct=22.0)
    assert not _passes("CH4", 77.9, ch4_limit_pct=22.0)
    assert _passes("CH4", 82.0)
    assert not _passes("CH4", 81.9)


# ── 20 日低點 ─────────────────────────────────────────────────────────
def _daily(lows: Sequence[float], end: date) -> pd.DataFrame:
    index = pd.bdate_range(end=pd.Timestamp(end), periods=len(lows))
    return pd.DataFrame({"Low": list(lows)}, index=index)


def test_low_20d_uses_completed_sessions_only() -> None:
    trade = date(2027, 1, 6)
    df = _daily([50.0] + [100.0] * 19 + [99.0, 1.0], trade)
    assert mod.low_20d_from_daily_df(df, trade) == 99.0


def test_low_20d_missing_cases() -> None:
    trade = date(2027, 1, 6)
    prior = date(2027, 1, 5)
    assert mod.low_20d_from_daily_df(None, trade) is None
    assert mod.low_20d_from_daily_df(pd.DataFrame(), trade) is None
    assert mod.low_20d_from_daily_df(_daily([100.0] * 19, prior), trade) is None
    assert mod.low_20d_from_daily_df(_daily([100.0] * 20, prior), trade) == 100.0
    bad = _daily([100.0] * 19 + [float("nan")], prior)
    assert mod.low_20d_from_daily_df(bad, trade) is None
    stale = _daily([100.0] * 20, date(2026, 12, 1))
    assert mod.low_20d_from_daily_df(stale, trade) is None


async def test_load_low_20d_failure_is_none() -> None:
    fake = AsyncMock(side_effect=RuntimeError("boom"))
    with patch.object(mod.market_data_service, "get_history_df", fake):
        assert await mod.load_low_20d("NVDA", date(2027, 1, 6)) is None


# ── 卡片判定等於閘門 ───────────────────────────────────────────────────
def _card_mp_text(ev: Any) -> str:
    return _compliance_line(
        _comp(),
        channel="CH4",
        premium_pct=ev.max_pain_premium_pct,
        limit_pct=ev.max_pain_limit_pct,
    )


def _gate_blocked(ev: Any) -> bool:
    return any("Max Pain" in r for r in ev.reasons)


@pytest.mark.parametrize("low_20d", [None, 90.0, 50.0])
@pytest.mark.parametrize("deviation", [17.9, 18.0, 18.1, 22.0, 22.1])
def test_ch4_card_verdict_matches_gate(
    low_20d: Optional[float], deviation: float
) -> None:
    base = base_ch4_inputs()
    assert base.atr_15m is not None
    spot = 100.0
    inputs = base_ch4_inputs(
        spot=spot,
        session_vwap=spot - 1.0,
        stock_gamma_flip=spot - 5.0,
        call_wall=spot + 20.0,
        max_pain=spot * (1.0 - deviation / 100.0),
        atr_15m=base.atr_15m * spot / base.spot,
        low_20d=low_20d,
    )
    ev = evaluate_channel4(inputs, REGIME_A, NOW_ET)
    limit = 22.0 if low_20d == 90.0 else 18.0
    assert ev.max_pain_limit_pct == limit
    assert _gate_blocked(ev) is (deviation > limit + 1e-9)
    verdict = "FAIL" if _gate_blocked(ev) else "PASS"
    assert f"(≤{limit:.0f}% {verdict})" in _card_mp_text(ev)


@pytest.mark.parametrize(
    "days,max_pain,limit,verdict",
    [
        (0, 405.0, 20.0, "PASS"),
        (1, 399.0, 20.0, "FAIL"),
        (2, 405.0, 18.0, "FAIL"),
    ],
)
def test_path_c_card_prints_applied_limit(
    days: int, max_pain: float, limit: float, verdict: str
) -> None:
    ev = evaluate_channel4_path_c(
        _path_c_inputs(days_since_t0=days, max_pain=max_pain), REGIME_A, NOW_ET
    )
    assert ev.max_pain_limit_pct == limit
    assert _gate_blocked(ev) is (verdict == "FAIL")
    assert f"(≤{limit:.0f}% {verdict})" in _card_mp_text(ev)


# ── /x 閘門 ───────────────────────────────────────────────────────────
def test_x_picks_dte5_row_not_headline() -> None:
    rows = [
        {"expiry": "2027-01-08", "max_pain": 120.0},
        {"expiry": "2027-01-15", "max_pain": 90.0, "is_stale": True},
    ]
    fields = _entry_max_pain_fields(rows, date(2027, 1, 15))
    assert fields["entry_max_pain"] == 90.0
    assert fields["entry_max_pain_degraded"] is True
    assert fields["entry_max_pain_expiry"] == date(2027, 1, 15)
    for expiry in (None, date(2027, 1, 22)):
        missing = _entry_max_pain_fields(rows, expiry)
        assert missing["entry_max_pain"] is None
        assert missing["entry_max_pain_degraded"] is False


@pytest.mark.parametrize("low_20d,blocked", [(None, True), (90.0, False)])
def test_x_route_uses_same_ch4_limit(low_20d: Optional[float], blocked: bool) -> None:
    route = build_channel_route(
        macro=MacroState(
            regime="B",
            spx_buffer_pct=-0.6,
            b_zone="SHALLOW",
            vts_ratio=0.94,
            allow_channel4=True,
        ),
        spot=100.0,
        gamma_flip=90.0,
        net_gex=1.0e7,
        profile={},
        atr_15m=1.0,
        atr_1d=3.0,
        call_wall=120.0,
        put_wall=90.0,
        sto_records=(),
        sto_records_ok=True,
        today=date(2027, 1, 4),
        matrix=None,
        session_vwap=99.0,
        pin_noise=None,
        max_pain=80.0,
        max_pain_degraded=False,
        low_20d=low_20d,
        max_pain_expiry=date(2027, 1, 15),
    )
    assert route is not None and route.channel == "CH4"
    assert (route.gate.max_pain_reason is not None) is blocked
    if not blocked:
        assert any("（01-15 到期）" in line for line in route.detail_lines)
