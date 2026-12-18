"""單元測試：通道 4 路徑 C 市場輸入載入層（T0、雙 beat、指引、跳空、ORB、IV、UOA）。"""

from __future__ import annotations

import math
from collections.abc import Generator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from market_analysis.push_engine.common import MomentumSnapshot
from services import push_engine_ch4_pathc_inputs as mod
from services.push_engine_ch1_inputs import Ch1MarketSnapshot, EdgePinNoise

# 2026-12-02 週三；2026-12-03 週四；12-04 週五；12-07 週一
WED = date(2026, 12, 2)
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
MON = date(2026, 12, 7)
TUE = date(2026, 12, 8)
HOLIDAYS: set[date] = set()


def _is_trading(day: date) -> bool:
    return day.weekday() < 5 and day not in HOLIDAYS


@pytest.fixture(autouse=True)
def _calendar() -> Generator[None, None, None]:
    HOLIDAYS.clear()
    with patch.object(mod.market_time, "is_nyse_trading_day", side_effect=_is_trading):
        yield
    HOLIDAYS.clear()


def _snap(pin: Optional[EdgePinNoise] = None) -> Ch1MarketSnapshot:
    now = datetime(2026, 12, 2, 11, 0)
    return Ch1MarketSnapshot(
        symbol="NVDA",
        now_et=now,
        spot=500.0,
        atr_15m=1.0,
        atr_1d=None,
        call_wall=None,
        put_wall=None,
        gex_profile={},
        net_gex=None,
        gex_age_minutes=None,
        gex_is_stale=False,
        stock_gamma_flip=None,
        structure_invalidation=None,
        prev_call_wall=None,
        retest_old_wall=None,
        volume_breakout=False,
        momentum=MomentumSnapshot(),
        max_pain=None,
        max_pain_degraded=False,
        earnings_date=None,
        pin_payload_present=pin is not None,
        pin=pin,
        monthly_target=None,
        data_gaps=(),
    )


def _pin(wall: Optional[float]) -> EdgePinNoise:
    return EdgePinNoise(
        as_of_utc=None,
        as_of_et_date=None,
        complete=True,
        call_wall=None,
        weekly_expiries=(),
        monthly_expiry=None,
        weekly_oi_share=None,
        weekly_gex_share=None,
        ex_weekly_call_wall=wall,
    )


# ── T0 與交易日計數 ───────────────────────────────────────────────────
def test_t0_bmo_is_announce_date() -> None:
    assert mod.resolve_t0("2026-12-03", "BMO") == THU


def test_t0_amc_thursday_is_friday() -> None:
    assert mod.resolve_t0("2026-12-03", "AMC") == FRI


def test_t0_amc_friday_before_monday_holiday_is_tuesday() -> None:
    HOLIDAYS.add(MON)
    assert mod.resolve_t0("2026-12-04", "AMC") == TUE


def test_t0_unknown_session_is_none() -> None:
    assert mod.resolve_t0("2026-12-03", "UNKNOWN") is None


def test_t0_bmo_on_non_trading_day_is_none() -> None:
    assert mod.resolve_t0("2026-12-05", "BMO") is None


def test_days_since_t0_counts_trading_days_across_weekend() -> None:
    assert mod.trading_days_since(FRI, FRI) == 0
    assert mod.trading_days_since(FRI, MON) == 1
    assert mod.trading_days_since(FRI, TUE) == 2
    HOLIDAYS.add(MON)
    assert mod.trading_days_since(FRI, TUE) == 1


def test_days_since_t0_future_is_none() -> None:
    assert mod.trading_days_since(MON, FRI) is None


# ── 算術 ──────────────────────────────────────────────────────────────
def _daily(rows: dict[date, tuple[float, float]]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in rows])
    return pd.DataFrame(
        {
            "Open": [o for o, _ in rows.values()],
            "Close": [c for _, c in rows.values()],
        },
        index=idx,
    )


def test_gap_and_body_mid_arithmetic() -> None:
    df = _daily({THU: (100.0, 100.0), FRI: (105.0, 111.0)})
    gap, body = mod.compute_gap_and_body(df, FRI, 1)
    assert gap == pytest.approx(5.0)
    assert body == pytest.approx(108.0)


def test_body_mid_none_on_t0_day() -> None:
    df = _daily({THU: (100.0, 100.0), FRI: (105.0, 111.0)})
    gap, body = mod.compute_gap_and_body(df, FRI, 0)
    assert gap == pytest.approx(5.0)
    assert body is None


def test_gap_none_when_prev_close_missing_or_nan() -> None:
    df = _daily({THU: (100.0, math.nan), FRI: (105.0, 111.0)})
    assert mod.compute_gap_and_body(df, FRI, 1) == (None, 108.0)
    assert mod.compute_gap_and_body(_daily({FRI: (105.0, 111.0)}), FRI, 1) == (
        None,
        None,
    )


def _bars(slots: list[str], highs: list[float]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(f"2026-12-02 {s}") for s in slots])
    return pd.DataFrame({"High": highs}, index=idx)


def test_orb_requires_all_four_bars() -> None:
    four = _bars(["09:30", "09:45", "10:00", "10:15"], [10.0, 12.0, 11.0, 9.0])
    assert mod.compute_orb60_high(four, WED) == 12.0
    three = _bars(["09:30", "09:45", "10:00"], [10.0, 12.0, 11.0])
    assert mod.compute_orb60_high(three, WED) is None
    nan_bar = _bars(["09:30", "09:45", "10:00", "10:15"], [10.0, math.nan, 11.0, 9.0])
    assert mod.compute_orb60_high(nan_bar, WED) is None


def test_iv_crush_arithmetic_and_missing() -> None:
    assert mod.compute_iv_crush_pct(0.8, 0.5) == pytest.approx(37.5)
    assert mod.compute_iv_crush_pct(None, 0.5) is None
    assert mod.compute_iv_crush_pct(0.8, None) is None
    assert mod.compute_iv_crush_pct(0.8, math.nan) is None
    assert mod.compute_iv_crush_pct(0.0, 0.5) is None


def test_uoa_min_dte_and_unparseable() -> None:
    raw = [
        {"type": "CALL", "action": "BTO", "expiry": "2026-12-18"},
        {"type": "CALL", "action": "BTO sweep", "expiry": "2026-12-09"},
        {"type": "PUT", "action": "BTO", "expiry": "2026-12-04"},
        {"type": "CALL", "action": "STO", "expiry": "2026-12-03"},
        {"type": "CALL", "action": "BTO", "expiry": "bad"},
    ]
    assert mod.parse_new_uoa(raw, WED) == (True, 7)
    assert mod.parse_new_uoa([], WED) == (False, None)
    assert mod.parse_new_uoa("garbage", WED) == (None, None)
    assert mod.parse_new_uoa(None, WED) == (None, None)


# ── 載入器 ────────────────────────────────────────────────────────────
def _surprise(
    session: str = "BMO",
    announced: str = "2026-12-02",
    eps: Optional[float] = 5.0,
    rev: Optional[float] = 3.0,
) -> mod._SurpriseRow:
    return mod._SurpriseRow("2026Q3", session, announced, eps, rev)


NOW = datetime(2026, 12, 3, 11, 0)  # T0=12-02 BMO → d=1


async def _load(
    surprise: Any = None,
    tone: Any = 0.4,
    daily: Any = None,
    m15: Any = None,
    iv: Any = (0.8, 0.5),
    bar: Any = None,
    raw_uoa: Any = None,
    snap: Optional[Ch1MarketSnapshot] = None,
) -> mod.PathCMarketData:
    surprise = _surprise() if surprise is None else surprise

    def _raiser(value: Any) -> Any:
        def _f(*_a: Any, **_k: Any) -> Any:
            if isinstance(value, Exception):
                raise value
            return value

        return _f

    hist = AsyncMock(
        side_effect=lambda sym, period, interval, **_k: (
            daily if interval == "1d" else m15
        )
    )
    with (
        patch.object(mod, "_read_surprise", side_effect=_raiser(surprise)),
        patch.object(mod, "_read_guidance_tone", side_effect=_raiser(tone)),
        patch.object(mod, "_read_iv_pair", side_effect=_raiser(iv)),
        patch.object(mod.market_data_service, "get_history_df", hist),
        patch.object(
            mod.price_volume_alert,
            "get_confirmed_15m_bar",
            AsyncMock(return_value=bar),
        ),
    ):
        return await mod.load_path_c_market_data("NVDA", snap or _snap(), NOW, raw_uoa)


async def test_loader_full_happy_path() -> None:
    daily = _daily({date(2026, 12, 1): (100.0, 100.0), WED: (105.0, 111.0)})
    m15 = pd.DataFrame(
        {"High": [10.0, 12.0, 11.0, 9.0]},
        index=pd.DatetimeIndex(
            [
                pd.Timestamp(f"2026-12-03 {s}")
                for s in ("09:30", "09:45", "10:00", "10:15")
            ]
        ),
    )
    bar = SimpleNamespace(
        bar_time=datetime(2026, 12, 3, 10, 45), volume=300.0, tod_avg_volume=100.0
    )
    data = await _load(
        daily=daily,
        m15=m15,
        bar=bar,
        raw_uoa=[{"type": "CALL", "action": "BTO", "expiry": "2026-12-18"}],
        snap=_snap(_pin(520.0)),
    )
    assert data.t0 == WED
    assert data.days_since_t0 == 1
    assert data.double_beat is True
    assert data.guidance_raised is True
    assert data.t0_gap_pct == pytest.approx(5.0)
    assert data.t0_body_mid == pytest.approx(108.0)
    assert data.orb60_high == 12.0
    assert data.iv_crush_pct == pytest.approx(37.5)
    assert data.rvol_15m == pytest.approx(3.0)
    assert data.has_new_uoa is True
    assert data.new_uoa_min_dte == 15
    assert data.ex_weekly_call_wall == 520.0
    assert data.ivr is None
    assert data.data_gaps == ()


@pytest.mark.parametrize(
    ("eps", "rev", "expected"),
    [(5.0, 3.0, True), (5.0, -1.0, False), (0.0, 3.0, False), (5.0, None, False)],
)
async def test_loader_double_beat(
    eps: Optional[float], rev: Optional[float], expected: bool
) -> None:
    data = await _load(surprise=_surprise(eps=eps, rev=rev))
    assert data.double_beat is expected


async def test_loader_double_beat_none_without_row() -> None:
    with (
        patch.object(mod, "_read_surprise", return_value=None),
        patch.object(mod.market_data_service, "get_history_df", AsyncMock()),
        patch.object(
            mod.price_volume_alert,
            "get_confirmed_15m_bar",
            AsyncMock(return_value=None),
        ),
    ):
        data = await mod.load_path_c_market_data("NVDA", _snap(), NOW, None)
    assert data.double_beat is None
    assert data.days_since_t0 is None
    assert any("財報" in g for g in data.data_gaps)


@pytest.mark.parametrize(
    ("tone", "expected"), [(0.4, True), (0.0, False), (-0.2, False), (None, None)]
)
async def test_loader_guidance(tone: Optional[float], expected: Optional[bool]) -> None:
    data = await _load(tone=tone)
    assert data.guidance_raised is expected


async def test_loader_unknown_session_days_none() -> None:
    data = await _load(surprise=_surprise(session="UNKNOWN"))
    assert data.days_since_t0 is None
    assert data.t0_gap_pct is None
    assert data.iv_crush_pct is None


async def test_loader_iv_missing_is_none() -> None:
    data = await _load(iv=(None, 0.5))
    assert data.iv_crush_pct is None
    assert "IV 崩落資料不足" in data.data_gaps


async def test_loader_db_failures_yield_none_and_gaps() -> None:
    data = await _load(surprise=RuntimeError("db"))
    assert data.days_since_t0 is None
    assert data.double_beat is None
    assert "財報預期差讀取失敗" in data.data_gaps

    data2 = await _load(tone=RuntimeError("db"), iv=RuntimeError("db"))
    assert data2.guidance_raised is None
    assert data2.iv_crush_pct is None
    assert "財報指引讀取失敗" in data2.data_gaps
    assert "歷史 IV 讀取失敗" in data2.data_gaps


async def test_loader_market_data_failures_never_raise() -> None:
    hist = AsyncMock(side_effect=RuntimeError("net"))
    bar_mock = AsyncMock(side_effect=RuntimeError("net"))
    with (
        patch.object(mod, "_read_surprise", return_value=_surprise()),
        patch.object(mod, "_read_guidance_tone", return_value=0.3),
        patch.object(mod, "_read_iv_pair", return_value=(0.8, 0.5)),
        patch.object(mod.market_data_service, "get_history_df", hist),
        patch.object(mod.price_volume_alert, "get_confirmed_15m_bar", bar_mock),
    ):
        data = await mod.load_path_c_market_data("NVDA", _snap(), NOW, None)
    assert data.t0_gap_pct is None
    assert data.orb60_high is None
    assert data.rvol_15m is None
    assert data.has_new_uoa is None
    assert "日線讀取失敗" in data.data_gaps
    assert "15 分 K 讀取失敗" in data.data_gaps


async def test_loader_rvol_requires_today_bar_and_positive_baseline() -> None:
    stale = SimpleNamespace(
        bar_time=datetime(2026, 12, 2, 10, 45), volume=300.0, tod_avg_volume=100.0
    )
    assert (await _load(bar=stale)).rvol_15m is None
    no_base = SimpleNamespace(
        bar_time=datetime(2026, 12, 3, 10, 45), volume=300.0, tod_avg_volume=None
    )
    assert (await _load(bar=no_base)).rvol_15m is None


async def test_loader_skips_market_fetches_when_t0_stale_or_unknown() -> None:
    hist = AsyncMock()
    bar_mock = AsyncMock()
    for surprise in (
        _surprise(announced="2026-11-20"),  # d 遠大於 3
        _surprise(session="UNKNOWN"),
    ):
        with (
            patch.object(mod, "_read_surprise", return_value=surprise),
            patch.object(mod, "_read_guidance_tone", return_value=0.3),
            patch.object(mod, "_read_iv_pair", return_value=(0.8, 0.5)),
            patch.object(mod.market_data_service, "get_history_df", hist),
            patch.object(mod.price_volume_alert, "get_confirmed_15m_bar", bar_mock),
        ):
            data = await mod.load_path_c_market_data("NVDA", _snap(), NOW, None)
        assert data.orb60_high is None
        assert data.rvol_15m is None
        assert data.t0_gap_pct is None
        assert "財報 T0 未知或已逾 T+3，略過行情抓取" in data.data_gaps
    hist.assert_not_called()
    bar_mock.assert_not_called()


def test_uoa_dict_parity_keys() -> None:
    entry = {"type": "CALL", "action": "BTO", "expiry": "2026-12-18"}
    assert mod.parse_new_uoa({"sto_physical_cap_strikes": [entry]}, WED) == (True, 16)
    assert mod.parse_new_uoa({"strike": 1, **entry}, WED) == (True, 16)


def test_parse_new_uoa_ignores_non_dict_entries_like_runner() -> None:
    entry = {"type": "CALL", "action": "BTO", "expiry": "2026-12-18"}
    # 已辨識清單僅含非 dict 且有頂層 strike：與 runner 一致改以整份 dict 為單筆候選
    assert mod.parse_new_uoa({"uoa": ["x"], "strike": 1, **entry}, WED) == (True, 16)
    # 無 strike：維持 (False, None)
    assert mod.parse_new_uoa({"uoa": ["x"]}, WED) == (False, None)
    # 非 dict 項目不干擾 dict 項目
    assert mod.parse_new_uoa({"uoa": ["x", entry]}, WED) == (True, 16)
