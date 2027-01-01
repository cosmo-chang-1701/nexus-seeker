"""多時間框架擠壓進場：重採樣、已收盤截斷、壓力區與等級規則。"""

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterator

import numpy as np
import pandas as pd
import pytest

from market_analysis.squeeze_entry.resistance import (
    ResistanceContext,
    ResistanceZone,
    cluster_zones,
    detect_resistance,
)
from market_analysis.squeeze_entry.rules import (
    MAX_STOP_WIDTH_PCT,
    STATUS_ENTRY,
    STATUS_NO_DATA,
    STATUS_NONE,
    STATUS_VETOED,
    STATUS_WATCH,
    evaluate_squeeze_entry,
)
from market_analysis.squeeze_entry.timeframes import (
    TimeframeState,
    build_matrix,
    resample_65m,
    resample_three_day,
    resample_weekly,
    split_daily_confirmed,
    split_intraday_confirmed,
)


# ---------------------------------------------------------------------------
# 重採樣與已收盤截斷
# ---------------------------------------------------------------------------
def _daily(dates: pd.DatetimeIndex) -> pd.DataFrame:
    n = len(dates)
    close = np.linspace(100, 100 + n, n)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 1,
            "Low": close - 1,
            "Close": close,
            "Volume": np.full(n, 1000.0),
        },
        index=dates,
    )


def test_split_daily_confirmed_drops_today() -> None:
    df = _daily(pd.bdate_range("2026-09-28", "2026-10-02"))
    conf, live = split_daily_confirmed(df, date(2026, 10, 2))
    assert live is True
    assert conf.index[-1].date() == date(2026, 10, 1)

    conf2, live2 = split_daily_confirmed(df, date(2026, 10, 3))
    assert live2 is False
    assert len(conf2) == len(df)


def test_resample_weekly_friday_boundary_and_live_week() -> None:
    df = _daily(pd.bdate_range("2026-09-14", "2026-10-01"))  # 週一 ~ 週四
    weekly, live = resample_weekly(df, date(2026, 10, 1))
    assert live is True  # 本週（10/2 週五結束）尚未完成
    assert [ts.date() for ts in weekly.index] == [date(2026, 9, 18), date(2026, 9, 25)]
    wk = weekly.loc[pd.Timestamp("2026-09-25")]
    sub = df.iloc[5:10]  # 2026-09-21 ~ 2026-09-25
    assert wk["Open"] == sub["Open"].iloc[0]
    assert wk["High"] == sub["High"].max()
    assert wk["Close"] == sub["Close"].iloc[-1]
    assert wk["Volume"] == sub["Volume"].sum()

    # 週六執行：上週五那一根已完成
    weekly_sat, live_sat = resample_weekly(
        _daily(pd.bdate_range("2026-09-14", "2026-10-02")), date(2026, 10, 3)
    )
    assert live_sat is False
    assert weekly_sat.index[-1].date() == date(2026, 10, 2)


def _ordinals(dates: pd.DatetimeIndex, offset: int = 0) -> Dict[date, int]:
    return {ts.date(): i + offset for i, ts in enumerate(dates)}


def test_three_day_groups_are_anchor_stable() -> None:
    dates = pd.bdate_range("2026-09-01", "2026-09-30")
    ords = _ordinals(dates, offset=1)  # 序號 1 起算 → 第一組只有 2 天
    df = _daily(dates)
    out_a, _ = resample_three_day(df, ords, date(2026, 10, 5))
    # 多一天資料、視窗起點不變 → 既有分組邊界不得位移
    df_b = df.iloc[3:]
    out_b, _ = resample_three_day(df_b, ords, date(2026, 10, 5))
    common = out_a.index.intersection(out_b.index)
    assert len(common) >= 3
    pd.testing.assert_frame_equal(out_a.loc[common[1:]], out_b.loc[common[1:]])


def test_three_day_incomplete_last_group_is_live() -> None:
    dates = pd.bdate_range("2026-09-01", "2026-09-10")  # 8 個交易日
    ords = _ordinals(dates)
    out, live = resample_three_day(_daily(dates), ords, date(2026, 9, 11))
    assert live is True  # 8 = 3+3+2，最後一組未滿
    assert len(out) == 2


def test_resample_65m_six_bars_per_day() -> None:
    idx = pd.date_range("2026-10-01 09:30", "2026-10-01 15:55", freq="5min")
    df = pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0},
        index=idx,
    )
    out = resample_65m(df)
    assert len(out) == 6
    assert out.index[0] == pd.Timestamp("2026-10-01 09:30")
    assert out.index[1] == pd.Timestamp("2026-10-01 10:35")
    assert out.index[-1] == pd.Timestamp("2026-10-01 14:55")
    assert out["Volume"].iloc[0] == 130.0  # 13 根 5m


def test_resample_65m_drops_extended_hours() -> None:
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2026-10-01 08:00"), pd.Timestamp("2026-10-01 09:30")]
    )
    df = pd.DataFrame(
        {"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1.0}, index=idx
    )
    assert len(resample_65m(df)) == 1


def test_split_intraday_confirmed() -> None:
    idx = pd.date_range("2026-10-01 09:30", periods=4, freq="15min")
    df = pd.DataFrame({"Close": [1.0, 2.0, 3.0, 4.0]}, index=idx)
    conf, live = split_intraday_confirmed(df, 15, datetime(2026, 10, 1, 10, 20))
    assert live is True and len(conf) == 3  # 10:15 那一根尚未收盤
    conf1, live1 = split_intraday_confirmed(df, 15, datetime(2026, 10, 1, 10, 30))
    assert live1 is True and len(conf1) == 3  # 剛收盤仍在定案寬限內
    conf2, live2 = split_intraday_confirmed(df, 15, datetime(2026, 10, 1, 10, 31))
    assert live2 is False and len(conf2) == 4


def _ohlc(idx: pd.DatetimeIndex) -> pd.DataFrame:
    return pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0},
        index=idx,
    )


def test_split_intraday_confirmed_grace_5m() -> None:
    df = _ohlc(
        pd.DatetimeIndex(
            [pd.Timestamp("2026-10-01 10:00"), pd.Timestamp("2026-10-01 10:05")]
        )
    )
    for now, n in [
        (datetime(2026, 10, 1, 10, 10, 0), 1),
        (datetime(2026, 10, 1, 10, 10, 59), 1),
        (datetime(2026, 10, 1, 10, 11, 0), 2),
    ]:
        conf, _ = split_intraday_confirmed(df, 5, now)
        assert len(conf) == n, now


def test_split_intraday_confirmed_grace_15m() -> None:
    df = _ohlc(
        pd.DatetimeIndex(
            [pd.Timestamp("2026-10-01 10:00"), pd.Timestamp("2026-10-01 10:15")]
        )
    )
    for now, n in [
        (datetime(2026, 10, 1, 10, 30, 0), 1),
        (datetime(2026, 10, 1, 10, 30, 59), 1),
        (datetime(2026, 10, 1, 10, 31, 0), 2),
    ]:
        conf, _ = split_intraday_confirmed(df, 15, now)
        assert len(conf) == n, now


def test_split_intraday_confirmed_grace_65m() -> None:
    df = _ohlc(
        pd.DatetimeIndex(
            [pd.Timestamp("2026-10-01 09:30"), pd.Timestamp("2026-10-01 10:35")]
        )
    )
    for now, n in [
        (datetime(2026, 10, 1, 11, 40, 0), 1),
        (datetime(2026, 10, 1, 11, 40, 30), 1),
        (datetime(2026, 10, 1, 11, 41, 0), 2),
    ]:
        conf, _ = split_intraday_confirmed(df, 65, now)
        assert len(conf) == n, now


def test_build_matrix_within_grace_is_preview_only() -> None:
    idx = (
        pd.date_range("2026-09-29 09:30", "2026-09-29 15:55", freq="5min")
        .append(pd.date_range("2026-09-30 09:30", "2026-09-30 15:55", freq="5min"))
        .append(pd.date_range("2026-10-01 09:30", "2026-10-01 11:35", freq="5min"))
    )
    n = len(idx)
    t = np.arange(n)
    close = 100 + np.sin(t / 4.0) * 2
    df5 = pd.DataFrame(
        {
            "Open": close,
            "High": close + 0.5,
            "Low": close - 0.5,
            "Close": close,
            "Volume": 1000.0,
        },
        index=idx,
    )
    last_start = str(idx[-1])  # 11:35，結束於 11:40
    inside = build_matrix(None, None, df5, datetime(2026, 10, 1, 11, 40, 30), {})
    assert "5m" in inside
    assert inside["5m"].bar_ts != last_start
    assert inside["5m"].preview_squeeze_level is not None
    after = build_matrix(None, None, df5, datetime(2026, 10, 1, 11, 41, 0), {})
    assert after["5m"].bar_ts == last_start


def test_build_matrix_missing_data_is_absent() -> None:
    m = build_matrix(None, None, None, datetime(2026, 10, 1, 12, 0), {})
    assert m == {}


# ---------------------------------------------------------------------------
# 壓力區
# ---------------------------------------------------------------------------
def test_cluster_zones_groups_within_half_atr() -> None:
    zones = cluster_zones([290.0, 293.3, 292.0, 310.0], atr_1d=8.0)
    assert zones == [ResistanceZone(290.0, 293.3, 3), ResistanceZone(310.0, 310.0, 1)]


def _ranging_daily(n: int = 60, cap: float = 293.3) -> pd.DataFrame:
    """在 270–cap 區間震盪、多次觸及上緣的日線。"""
    t = np.arange(n)
    close = 280 + 10 * np.sin(t / 3.0)
    high = np.minimum(close + 4, cap)
    high[::6] = cap  # 每 6 根觸頂一次
    low = close - 4
    idx = pd.bdate_range("2026-06-01", periods=n)
    return pd.DataFrame(
        {"Open": close, "High": high, "Low": low, "Close": close}, index=idx
    )


def test_detect_resistance_approaching_zone() -> None:
    df = _ranging_daily()
    ctx = detect_resistance(df, spot=291.0, atr_1d=6.0)
    assert ctx.overhead is not None
    assert ctx.overhead.top == pytest.approx(293.3)
    assert ctx.is_approaching is True
    assert ctx.broken is None

    far = detect_resistance(df, spot=270.0, atr_1d=6.0)
    assert far.is_approaching is False


def test_detect_resistance_daily_breakout() -> None:
    df = _ranging_daily()
    breakout = df.copy()
    breakout.iloc[-1, breakout.columns.get_loc("Close")] = 298.0
    breakout.iloc[-1, breakout.columns.get_loc("High")] = 299.0
    ctx = detect_resistance(breakout, spot=298.5, atr_1d=6.0)
    assert ctx.broken is not None
    assert ctx.broken.top == pytest.approx(293.3)

    # 現價又跌回區內 → 不算突破
    failed = detect_resistance(breakout, spot=292.0, atr_1d=6.0)
    assert failed.broken is None


def test_detect_resistance_65m_breakout() -> None:
    df = _ranging_daily()
    df.iloc[-1, df.columns.get_loc("Close")] = 290.0
    ctx = detect_resistance(df, spot=295.0, atr_1d=6.0, last_65m_close=294.5)
    assert ctx.broken is not None
    assert ctx.broken.top == pytest.approx(293.3)


def test_detect_resistance_insufficient_data() -> None:
    ctx = detect_resistance(_ranging_daily(10), spot=291.0, atr_1d=6.0)
    assert ctx.overhead is None and ctx.broken is None


# ---------------------------------------------------------------------------
# 等級規則
# ---------------------------------------------------------------------------
def _st(tf: str, **kw: object) -> TimeframeState:
    base = TimeframeState(
        timeframe=tf,
        squeeze_level="Release",
        is_squeezing=False,
        momentum_value=1.0,
        momentum_color="DarkBlue",
        green_dot=False,
        green_dot_bars_ago=None,
        turbo=False,
        squeeze_range_low=None,
        sma_20=100.0,
        last_close=105.0,
        bar_ts="2026-10-01",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def _matrix(**overrides: Any) -> Dict[str, TimeframeState]:
    m = {tf: _st(tf) for tf in ("W", "3D", "D", "65m", "15m", "5m")}
    for tf, kw in overrides.items():
        m[tf] = replace(m[tf], **kw)
    return m


_SQ = {"is_squeezing": True, "squeeze_level": "Mid"}
_NO_RES = ResistanceContext(
    atr_1d=4.0, overhead=None, is_approaching=False, broken=None
)


def test_t1_crml_daily_squeeze_with_5m_trigger() -> None:
    m = _matrix(D=_SQ, **{"5m": {"green_dot": True, "green_dot_bars_ago": 0}})
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_ENTRY and r.tier == 1 and r.size_pct == 1.0
    assert "5m Green Dot" in r.triggers


def test_t2_smci_multi_timeframe_squeeze() -> None:
    m = _matrix(
        W=_SQ,
        D={**_SQ, "momentum_color": "LightBlue"},
        **{"65m": _SQ},
    )
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_ENTRY and r.tier == 2 and r.size_pct == 1.5


def test_t2_requires_daily_rising_momentum() -> None:
    m = _matrix(W=_SQ, D=_SQ, **{"65m": _SQ})  # D 深藍（動能 > 0 但下降）
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.tier is None and r.status == STATUS_WATCH


def test_t3_nasa_daily_green_dot() -> None:
    m = _matrix(
        D={"green_dot": True, "green_dot_bars_ago": 1, "momentum_color": "LightBlue"}
    )
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_ENTRY and r.tier == 3 and r.size_pct == 2.5


def test_t3_three_day_turbo_needs_multi_squeeze() -> None:
    lone = evaluate_squeeze_entry(_matrix(**{"3D": {"turbo": True}}), _NO_RES)
    assert lone.tier is None
    m = _matrix(W=_SQ, D=_SQ, **{"3D": {**_SQ, "turbo": True}})
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.tier == 3 and "3D Turbo" in r.triggers


def test_bearish_preconditions_block_all_tiers() -> None:
    m = _matrix(D={"green_dot": True, "momentum_value": -0.5})
    assert evaluate_squeeze_entry(m, _NO_RES).status == STATUS_NONE
    m2 = _matrix(D={"green_dot": True}, W={"momentum_color": "Red"})
    assert evaluate_squeeze_entry(m2, _NO_RES).status == STATUS_NONE


def test_missing_daily_fails_closed() -> None:
    m = _matrix()
    del m["D"]
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_NO_DATA and not r.passed


def test_missing_weekly_skips_weekly_condition_for_new_listings() -> None:
    """NASA 情境：上市未滿 40 週、沒有週線 → 略過 W 條件並在理由中揭露。"""
    m = _matrix(D={"green_dot": True, "green_dot_bars_ago": 0})
    del m["W"]
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_ENTRY and r.tier == 3
    assert "上市未滿 40 週" in r.reason


def test_pressing_resistance_only_annotates_not_blocks() -> None:
    """壓力區只標註、不擋：照常給等級與部位，理由附上衝擊警示。"""
    m = _matrix(W=_SQ, D=_SQ, **{"3D": {**_SQ, "turbo": True}})
    zone = ResistanceZone(292.0, 293.3, 3)
    res = ResistanceContext(atr_1d=6.0, overhead=zone, is_approaching=True, broken=None)
    r = evaluate_squeeze_entry(m, res)
    assert r.status == STATUS_ENTRY and r.passed and r.tier == 3
    assert r.size_pct == 2.5
    assert r.resistance_warning is not None and "293.30" in r.resistance_warning
    assert "尚未突破" in r.reason


def test_no_warning_when_not_pressing_resistance() -> None:
    m = _matrix(D={"green_dot": True})
    zone = ResistanceZone(320.0, 321.0, 1)
    res = ResistanceContext(
        atr_1d=6.0, overhead=zone, is_approaching=False, broken=None
    )
    r = evaluate_squeeze_entry(m, res)
    assert r.passed and r.resistance_warning is None


def test_lower_breakout_does_not_exempt_next_overhead_zone() -> None:
    """SMCI 情境：剛突破較低的壓力區，但又頂到上方下一個壓力區 → 仍要標註。"""
    lower = ResistanceZone(41.0, 42.0, 2)
    upper = ResistanceZone(43.76, 44.59, 2)
    res = ResistanceContext(
        atr_1d=2.0, overhead=upper, is_approaching=True, broken=lower
    )
    m = _matrix(W=_SQ, D={**_SQ, "momentum_color": "LightBlue"}, **{"65m": _SQ})
    r = evaluate_squeeze_entry(m, res)
    assert r.status == STATUS_ENTRY and r.size_pct == 1.5
    assert r.resistance_warning is not None and "44.59" in r.resistance_warning


def test_breakout_acts_as_trigger_and_lifts_pending() -> None:
    zone = ResistanceZone(292.0, 293.3, 3)
    res = ResistanceContext(
        atr_1d=6.0, overhead=None, is_approaching=False, broken=zone
    )
    m = _matrix(D=_SQ)
    r = evaluate_squeeze_entry(m, res)
    assert r.status == STATUS_ENTRY and r.tier == 1 and "壓力區突破" in r.triggers


def test_hard_veto_and_downgrade() -> None:
    m = _matrix(D={"green_dot": True})
    v = evaluate_squeeze_entry(m, _NO_RES, hard_vetoes=["財報 2 天內"])
    assert v.status == STATUS_VETOED and v.size_pct is None

    dg = evaluate_squeeze_entry(m, _NO_RES, downgrade_reason="逃頂警戒")
    assert dg.status == STATUS_ENTRY and dg.tier == 2 and dg.size_pct == 1.5

    m1 = _matrix(D=_SQ, **{"15m": {"turbo": True}})
    dg1 = evaluate_squeeze_entry(m1, _NO_RES, downgrade_reason="逃頂警戒")
    assert dg1.status == STATUS_WATCH and dg1.tier is None


def test_reference_stop_uses_daily_range_and_sma() -> None:
    m = _matrix(D={"green_dot": True, "squeeze_range_low": 98.0, "sma_20": 101.0})
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.stop == pytest.approx(98.0 - 0.5 * 4.0)

    m2 = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 101.0})
    assert evaluate_squeeze_entry(m2, _NO_RES).stop == pytest.approx(99.0)

    no_atr = ResistanceContext(
        atr_1d=0.0, overhead=None, is_approaching=False, broken=None
    )
    assert evaluate_squeeze_entry(m2, no_atr).stop is None


def test_build_matrix_all_six_timeframes() -> None:
    rng = np.random.default_rng(1)
    d_idx = pd.bdate_range("2024-10-01", "2026-10-01")
    d_close = 100 + np.cumsum(rng.normal(0, 1, len(d_idx)))
    df_d = pd.DataFrame(
        {
            "Open": d_close,
            "High": d_close + 1,
            "Low": d_close - 1,
            "Close": d_close,
            "Volume": 1e6,
        },
        index=d_idx,
    )
    days = pd.bdate_range("2026-09-01", "2026-10-01")
    m5_idx = pd.DatetimeIndex(
        [
            ts
            for day in days
            for ts in pd.date_range(
                f"{day.date()} 09:30", f"{day.date()} 15:55", freq="5min"
            )
        ]
    )
    m5_close = 100 + np.cumsum(rng.normal(0, 0.1, len(m5_idx)))
    df_5m = pd.DataFrame(
        {
            "Open": m5_close,
            "High": m5_close + 0.1,
            "Low": m5_close - 0.1,
            "Close": m5_close,
            "Volume": 1e4,
        },
        index=m5_idx,
    )
    df_15m = df_5m.groupby(df_5m.index.floor("15min")).agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    )
    ords = {ts.date(): i for i, ts in enumerate(d_idx)}
    now = datetime(2026, 10, 1, 12, 7)
    m = build_matrix(df_d, df_15m, df_5m, now, ords)
    assert set(m) == {"W", "3D", "D", "65m", "15m", "5m"}
    # 只用已收盤 K 棒：D 不含今日、15m 最後一根為 11:45、5m 為 12:00
    assert m["D"].bar_ts.startswith("2026-09-30")
    assert m["15m"].bar_ts == "2026-10-01 11:45:00"
    assert m["5m"].bar_ts == "2026-10-01 12:00:00"
    assert m["65m"].bar_ts == "2026-10-01 10:35:00"
    assert m["D"].preview_squeeze_level is not None


# ---------------------------------------------------------------------------
# 否決與降級
# ---------------------------------------------------------------------------
async def _run_vetoes(c5: Any, vts: float, tier: str) -> Any:
    from unittest.mock import AsyncMock, patch

    from market_analysis.squeeze_entry import vetoes as mod

    with (
        patch(
            "market_analysis.dynamic_rollover.opportunity_cost."
            "_confirm_entry_condition5_macro_earnings_gate",
            c5,
        ),
        patch(
            "services.market_data_service.get_vix_term_structure",
            AsyncMock(return_value={"vts_ratio": vts, "is_valid": True}),
        ),
        patch.object(mod, "compute_macro_escape_tier", AsyncMock(return_value=tier)),
    ):
        return await mod.resolve_long_entry_vetoes("NVDA")


async def test_vetoes_clean_environment() -> None:
    from unittest.mock import AsyncMock

    vetoes, downgrade = await _run_vetoes(
        AsyncMock(return_value=(True, None)), 0.9, "NORMAL"
    )
    assert vetoes == [] and downgrade is None


async def test_vetoes_earnings_backwardation_and_escape_tier() -> None:
    async def _c5(symbol: str, prior: bool, reasons: list) -> Any:
        reasons.append("條件五❌：即將於 2 天內發布財報，避開高波事件風險")
        return False, 2

    vetoes, downgrade = await _run_vetoes(_c5, 1.15, "WATCH")
    assert vetoes[0] == "即將於 2 天內發布財報，避開高波事件風險"
    assert any("深度倒掛" in v for v in vetoes)
    assert downgrade == "逃頂警戒 WATCH"


async def test_macro_escape_tier_fails_closed_to_unknown() -> None:
    from unittest.mock import AsyncMock, patch

    from market_analysis.squeeze_entry.vetoes import compute_macro_escape_tier

    with patch(
        "market_analysis.index_microstructure.get_market_regime",
        AsyncMock(side_effect=RuntimeError("net")),
    ):
        assert await compute_macro_escape_tier() == "UNKNOWN"


# ---------------------------------------------------------------------------
# Embed
# ---------------------------------------------------------------------------
def test_squeeze_entry_embed_renders_matrix_verdict_and_sizing() -> None:
    from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
    from market_analysis.squeeze_entry import SqueezeEvaluation
    from market_analysis.squeeze_entry.rules import SqueezeEntryResult

    m = _matrix(
        D={"green_dot": True, "green_dot_bars_ago": 1, "momentum_color": "LightBlue"},
        **{
            "3D": {
                "turbo": True,
                "preview_squeeze_level": "Mid",
                "preview_momentum_color": "LightBlue",
            }
        },
    )
    del m["5m"]
    zone = ResistanceZone(292.0, 293.3, 3)
    res = ResistanceContext(atr_1d=6.0, overhead=zone, is_approaching=True, broken=None)
    result = SqueezeEntryResult(
        STATUS_ENTRY, 3, 2.5, 280.0, "✅ T3：D Green Dot", ["D Green Dot"], 2
    )
    embed = create_squeeze_entry_embed(
        "BE",
        SqueezeEvaluation(result, m, res),
        passed=True,
        reason=result.reason,
        entry_price=290.0,
        stop_loss=280.0,
    )
    text = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    assert "Green Dot" in text and "（1 根前）" in text
    assert "Turbo" in text and "盤中未收盤預覽" in text
    assert "5m" in text and "資料不足" in text
    assert "T3（2.5%）" in text and "總資產 2.5%" in text
    assert "衝擊中" in text and "$293.30" in text
    assert "$280.00" in text


def test_squeeze_entry_embed_without_levels_has_no_price_field() -> None:
    from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
    from market_analysis.squeeze_entry import SqueezeEvaluation
    from market_analysis.squeeze_entry.rules import SqueezeEntryResult

    result = SqueezeEntryResult(STATUS_NO_DATA, None, None, None, "⛔ 缺少 D/W")
    embed = create_squeeze_entry_embed(
        "CRML", SqueezeEvaluation(result, {}, None), passed=False, reason=result.reason
    )
    names = [f.name for f in embed.fields]
    assert "💰 價位與部位建議" not in names


def test_three_day_resets_each_year_like_tradingview() -> None:
    """TradingView Bar alignment：3D 從每年第一個交易日起算、每年重新計數，
    年底不足 3 天的短組在年度結束後視為完成。"""
    dates = pd.DatetimeIndex(
        [
            "2025-12-26",
            "2025-12-29",
            "2025-12-30",
            "2025-12-31",  # 當年第 0..3 日（測試用序號）
            "2026-01-02",
            "2026-01-05",
            "2026-01-06",
            "2026-01-07",
        ]
    )
    ords = {
        **{d.date(): i for i, d in enumerate(dates[:4])},
        **{d.date(): i for i, d in enumerate(dates[4:])},
    }
    df = _daily(dates)
    out, live = resample_three_day(df, ords, date(2026, 1, 8))
    # 2025：[0,1,2] 一組、[3] 為年底短組（已完成）；2026：[0,1,2] 一組、[3] 進行中
    assert [ts.date() for ts in out.index] == [
        date(2025, 12, 30),
        date(2025, 12, 31),
        date(2026, 1, 6),
    ]
    assert live is True
    assert out.loc[pd.Timestamp("2025-12-31"), "Close"] == df["Close"].iloc[3]


def test_three_day_short_group_in_current_year_is_live() -> None:
    dates = pd.bdate_range("2026-01-02", periods=5)
    ords = {d.date(): i for i, d in enumerate(dates)}
    out, live = resample_three_day(_daily(dates), ords, date(2026, 1, 9))
    assert live is True and len(out) == 1


def test_squeeze_entry_embed_shows_resistance_warning() -> None:
    from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
    from market_analysis.squeeze_entry import SqueezeEvaluation

    zone = ResistanceZone(43.76, 44.59, 2)
    res = ResistanceContext(atr_1d=2.0, overhead=zone, is_approaching=True, broken=None)
    m = _matrix(W=_SQ, D={**_SQ, "momentum_color": "LightBlue"}, **{"65m": _SQ})
    result = evaluate_squeeze_entry(m, res)
    embed = create_squeeze_entry_embed(
        "SMCI", SqueezeEvaluation(result, m, res), passed=True, reason=result.reason
    )
    text = "\n".join(str(f.value) for f in embed.fields)
    assert "正在衝擊壓力區 $43.76–$44.59，尚未突破" in text
    assert "只提示、不影響判定" in text


# ---------------------------------------------------------------------------
# 盤中 T1 觸發窗口（涵蓋 30 分鐘深度掃描間隔）
# ---------------------------------------------------------------------------
def _turbo_lookback_frame() -> pd.DataFrame:
    close = np.concatenate(
        [
            np.linspace(100, 120, 40),
            np.linspace(120, 116, 8),
            116 + np.cumsum(np.full(8, 2.0)),
        ]
    )
    return pd.DataFrame(
        {"Open": close, "High": close + 0.5, "Low": close - 0.5, "Close": close}
    )


def _turbo_lookback_end(df: pd.DataFrame, ago: int) -> int:
    from market_analysis.psq_engine import analyze_psq

    for end in range(42, len(df) + 1):
        res = analyze_psq(df.iloc[:end], turbo_lookback=10)
        if res is not None and res.turbo and res.turbo_bars_ago == ago:
            return end
    raise AssertionError(ago)


def test_turbo_lookback_constants() -> None:
    from market_analysis.squeeze_entry.timeframes import (
        GREEN_DOT_LOOKBACK,
        TURBO_LOOKBACK,
    )

    assert GREEN_DOT_LOOKBACK["W"] == 2
    assert all(GREEN_DOT_LOOKBACK[tf] == 3 for tf in ("3D", "D", "65m", "15m"))
    assert GREEN_DOT_LOOKBACK["5m"] == 6
    assert TURBO_LOOKBACK["15m"] == 2 and TURBO_LOOKBACK["5m"] == 6
    assert all(tf not in TURBO_LOOKBACK for tf in ("W", "3D", "D", "65m"))


def test_turbo_lookback_5m_flip_four_bars_back_is_t1() -> None:
    from market_analysis.squeeze_entry.timeframes import compute_state

    df = _turbo_lookback_frame()
    st = compute_state("5m", df.iloc[: _turbo_lookback_end(df, 4)])
    assert st is not None and st.turbo is True
    # 同一份資料以單根窗口（D：未列入 TURBO_LOOKBACK）看不到
    legacy = compute_state("D", df.iloc[: _turbo_lookback_end(df, 4)])
    assert legacy is not None and legacy.turbo is False
    m = _matrix(D=_SQ)
    m["5m"] = st
    r = evaluate_squeeze_entry(m, _NO_RES)
    assert r.status == STATUS_ENTRY and r.tier == 1
    assert "5m Turbo" in r.triggers


def test_build_matrix_wires_5m_turbo_lookback() -> None:
    # 驗證 build_matrix 經 split_intraday_confirmed → compute_state 時，
    # TURBO_LOOKBACK["5m"] 確實生效（翻轉在 4 根前，單根窗口看不到）。
    df = _turbo_lookback_frame()
    df = df.iloc[: _turbo_lookback_end(df, 4)].copy()
    df["Volume"] = 1e4
    df.index = pd.date_range("2026-10-01 09:30", periods=len(df), freq="5min")
    now_ny = df.index[-1].to_pydatetime() + timedelta(minutes=10)
    m = build_matrix(None, None, df, now_ny, {})
    assert "5m" in m and m["5m"].turbo is True


def test_turbo_lookback_15m_flip_one_bar_back_and_window_edge() -> None:
    from market_analysis.squeeze_entry.timeframes import compute_state

    df = _turbo_lookback_frame()
    st = compute_state("15m", df.iloc[: _turbo_lookback_end(df, 1)])
    assert st is not None and st.turbo is True
    too_old = compute_state("15m", df.iloc[: _turbo_lookback_end(df, 2)])
    assert too_old is not None and too_old.turbo is False


def test_turbo_lookback_does_not_touch_t3_or_t2() -> None:
    m = _matrix(D={"green_dot": True}, **{"5m": {"turbo": True}})
    assert evaluate_squeeze_entry(m, _NO_RES).tier == 3
    m2 = _matrix(
        W=_SQ,
        D={**_SQ, "momentum_color": "LightBlue"},
        **{"65m": _SQ, "5m": {"turbo": True}},
    )
    assert evaluate_squeeze_entry(m2, _NO_RES).tier == 2


async def test_evaluate_symbol_populates_rsi_reentry_and_keeps_positional_default() -> (
    None
):
    from unittest.mock import AsyncMock, patch

    from market_analysis.rsi_reentry import WEEKLY_NO_DATA
    from market_analysis.squeeze_entry import SqueezeEvaluation, evaluate_symbol

    ev_pos = SqueezeEvaluation(evaluate_squeeze_entry({}, None), {}, None)
    assert ev_pos.rsi_reentry is None

    df_d = _daily(pd.bdate_range("2026-01-02", periods=25))
    m = _matrix(D={"green_dot": True})
    with patch(
        "market_analysis.squeeze_entry.evaluator.fetch_psq_matrix",
        AsyncMock(return_value=(m, df_d)),
    ):
        ev = await evaluate_symbol("TEST", 100.0, now_ny=datetime(2026, 2, 10, 11, 0))
    assert ev.result == evaluate_squeeze_entry(m, ev.resistance)
    assert ev.rsi_reentry is not None
    assert ev.rsi_reentry.weekly_state == WEEKLY_NO_DATA
    assert ev.rsi_reentry.daily_rsi is not None


def test_crwd_wide_stop_and_below_vwap_vetoed() -> None:
    """F-05 回歸（CRWD）：停損寬度 -26.97%（> 8.0%）與現價低於 Session VWAP 皆淘汰。"""
    assert MAX_STOP_WIDTH_PCT == 8.0
    m = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 75.03})
    # spot=100.0, stop=75.03 - 0.5*4.0 = 73.03 -> 停損寬度 26.97% > 8.0%
    r_wide = evaluate_squeeze_entry(m, _NO_RES, spot=100.0)
    assert r_wide.status == STATUS_VETOED
    assert r_wide.passed is False
    assert r_wide.size_pct is None
    assert "26.97%" in r_wide.reason and "8.0%" in r_wide.reason

    # 停損寬度恰為 8.0% 放行、8.01% 淘汰
    m_edge = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 94.0})
    r_edge = evaluate_squeeze_entry(m_edge, _NO_RES, spot=100.0, session_vwap=100.0)
    assert r_edge.status == STATUS_ENTRY and r_edge.size_pct == 2.5

    m_over = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 93.99})
    r_over = evaluate_squeeze_entry(m_over, _NO_RES, spot=100.0)
    assert r_over.status == STATUS_VETOED and r_over.size_pct is None

    # 現價低於 Session VWAP 淘汰右側訊號
    r_vwap = evaluate_squeeze_entry(m_edge, _NO_RES, spot=100.0, session_vwap=101.5)
    assert r_vwap.status == STATUS_VETOED
    assert r_vwap.size_pct is None
    assert "Session VWAP" in r_vwap.reason and "$101.50" in r_vwap.reason


def test_tsla_short_gamma_vetoed() -> None:
    """F-05 回歸（TSLA）：個股處於負 Gamma（SHORT_GAMMA）嚴禁右側追多。"""
    m = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 99.0})
    r = evaluate_squeeze_entry(
        m, _NO_RES, spot=100.0, session_vwap=99.0, is_short_gamma=True
    )
    assert r.status == STATUS_VETOED
    assert r.passed is False
    assert r.size_pct is None
    assert "SHORT_GAMMA" in r.reason


async def test_evaluate_symbol_forwards_vwap_and_short_gamma() -> None:
    from unittest.mock import AsyncMock, patch

    from market_analysis.squeeze_entry import evaluate_symbol

    df_d = _daily(pd.bdate_range("2026-01-02", periods=25))
    m = _matrix(D={"green_dot": True, "squeeze_range_low": None, "sma_20": 99.0})
    with patch(
        "market_analysis.squeeze_entry.evaluator.fetch_psq_matrix",
        AsyncMock(return_value=(m, df_d)),
    ):
        ev_sg = await evaluate_symbol(
            "TSLA",
            100.0,
            now_ny=datetime(2026, 2, 10, 11, 0),
            session_vwap=99.0,
            is_short_gamma=True,
        )
        assert ev_sg.result.status == STATUS_VETOED
        assert "SHORT_GAMMA" in ev_sg.result.reason

        ev_vwap = await evaluate_symbol(
            "CRWD",
            100.0,
            now_ny=datetime(2026, 2, 10, 11, 0),
            session_vwap=102.0,
            is_short_gamma=False,
        )
        assert ev_vwap.result.status == STATUS_VETOED
        assert "Session VWAP" in ev_vwap.result.reason


# ---------------------------------------------------------------------------
# 缺列原因與空資料重試
# ---------------------------------------------------------------------------
async def _run_fetch(responses: Dict[str, list], cooling: bool) -> Any:
    """以 interval → 依序回傳值的假資料跑一次 `fetch_psq_matrix`。"""
    from unittest.mock import AsyncMock, patch

    from market_analysis.squeeze_entry.timeframes import fetch_psq_matrix

    calls: list = []

    async def _history(symbol: str, **kwargs: Any) -> pd.DataFrame:
        calls.append(kwargs["interval"])
        return responses[kwargs["interval"]].pop(0)

    with (
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("services.market_data_service.get_history_df", _history),
        patch(
            "services.market_data_service.is_yahoo_rate_limited",
            return_value=cooling,
        ),
        patch("asyncio.sleep", new_callable=AsyncMock) as m_sleep,
    ):
        matrix, _ = await fetch_psq_matrix("TEST", datetime(2026, 10, 2, 16, 30))
    return matrix, calls, m_sleep


def _intraday(freq: str, periods: int) -> pd.DataFrame:
    return _daily(pd.date_range("2026-10-01 09:30", periods=periods, freq=freq))


@pytest.mark.asyncio
async def test_fetch_psq_matrix_retries_empty_frames_once() -> None:
    responses = {
        "1d": [_daily(pd.bdate_range("2026-06-01", "2026-10-01"))],
        "15m": [pd.DataFrame(), _intraday("15min", 60)],
        "5m": [_intraday("5min", 60)],
    }
    matrix, calls, m_sleep = await _run_fetch(responses, cooling=False)

    assert sorted(calls) == ["15m", "15m", "1d", "5m"]
    assert "15m" in matrix
    m_sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_psq_matrix_skips_retry_in_cooldown_and_labels_fetch_failed() -> (
    None
):
    responses = {
        "1d": [pd.DataFrame()],
        "15m": [_intraday("15min", 60)],
        "5m": [_intraday("5min", 60)],
    }
    matrix, calls, m_sleep = await _run_fetch(responses, cooling=True)

    assert sorted(calls) == ["15m", "1d", "5m"]
    m_sleep.assert_not_awaited()
    for tf in ("W", "3D", "D"):
        assert tf not in matrix
        assert matrix.missing_reasons[tf] == "抓取失敗"
    assert isinstance(matrix, dict)


def test_build_matrix_detail_reports_insufficient_bars() -> None:
    from market_analysis.squeeze_entry.timeframes import _build_matrix_detail

    df = _daily(pd.bdate_range("2026-04-01", periods=130))
    now = datetime(2026, 12, 1, 11, 0)
    matrix, reasons = _build_matrix_detail(df, None, None, now, {})
    weekly, _ = resample_weekly(df, now.date())

    assert reasons["W"] == f"週線不足 40 週（現 {len(weekly)} 週，可能為新上市）"
    assert "D" in matrix and "D" not in reasons
    assert "3D" not in matrix and "3D" not in reasons

    plain = build_matrix(df, None, None, now, {})
    assert not hasattr(plain, "missing_reasons") and isinstance(plain, dict)
    assert plain.keys() == matrix.keys()


@pytest.mark.asyncio
async def test_persistently_empty_intraday_is_throttled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from market_analysis.squeeze_entry import timeframes as tfm

    def _responses(intraday_15m: list) -> Dict[str, list]:
        return {
            "1d": [_daily(pd.bdate_range("2026-06-01", "2026-10-01"))],
            "15m": intraday_15m,
            "5m": [_intraday("5min", 60)],
        }

    def _empty() -> Dict[str, list]:
        return _responses([pd.DataFrame(), pd.DataFrame()])

    def _warnings() -> int:
        return sum("K 線抓取失敗" in r.getMessage() for r in caplog.records)

    tfm._empty_frame_throttle.clear()
    try:
        _, calls, m_sleep = await _run_fetch(_empty(), cooling=False)
        assert calls.count("15m") == 2
        m_sleep.assert_awaited_once()
        assert _warnings() == 1

        matrix, calls, m_sleep = await _run_fetch(_empty(), cooling=False)
        assert calls.count("15m") == 1
        m_sleep.assert_not_awaited()
        assert _warnings() == 1
        assert matrix.missing_reasons["15m"] == "抓取失敗"

        # TTL 到期後恢復重試與告警
        for key in list(tfm._empty_frame_throttle):
            tfm._empty_frame_throttle[key] = 0.0
        _, calls, m_sleep = await _run_fetch(_empty(), cooling=False)
        assert calls.count("15m") == 2
        assert _warnings() == 2

        # 資料恢復即清除節流紀錄
        matrix, _, _ = await _run_fetch(
            _responses([_intraday("15min", 60)]), cooling=False
        )
        assert "15m" in matrix
        assert len(tfm._empty_frame_throttle) == 0
    finally:
        tfm._empty_frame_throttle.clear()


@pytest.fixture
def _fresh_throttles() -> Iterator[None]:
    from market_analysis.squeeze_entry import timeframes as tfm

    tfm._empty_frame_throttle.clear()
    tfm._cooldown_warn_throttle.clear()
    yield
    tfm._empty_frame_throttle.clear()
    tfm._cooldown_warn_throttle.clear()


def _frames_missing(*names: str) -> Dict[str, list]:
    responses = {
        "1d": _daily(pd.bdate_range("2026-06-01", "2026-10-01")),
        "15m": _intraday("15min", 60),
        "5m": _intraday("5min", 60),
    }
    return {
        k: [pd.DataFrame(), pd.DataFrame()] if k in names else [v]
        for k, v in responses.items()
    }


def _miss_levels(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.levelname for r in caplog.records if "K 線抓取失敗" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fresh_throttles")
async def test_cooldown_missing_frames_warn_once_per_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from market_analysis.squeeze_entry import timeframes as tfm

    caplog.set_level("DEBUG", logger=tfm.__name__)
    await _run_fetch(_frames_missing("15m"), cooling=True)
    await _run_fetch(_frames_missing("15m", "5m"), cooling=True)
    assert _miss_levels(caplog) == ["WARNING", "DEBUG"]
    assert len(tfm._empty_frame_throttle) == 0

    for symbol in list(tfm._cooldown_warn_throttle):
        tfm._cooldown_warn_throttle[symbol] = 0.0
    await _run_fetch(_frames_missing("15m"), cooling=True)
    assert _miss_levels(caplog) == ["WARNING", "DEBUG", "WARNING"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fresh_throttles")
async def test_cooldown_keeps_existing_throttle_record() -> None:
    from market_analysis.squeeze_entry import timeframes as tfm

    await _run_fetch(_frames_missing("15m"), cooling=False)
    assert list(tfm._empty_frame_throttle) == [("TEST", ("15m",))]
    await _run_fetch(_frames_missing("15m", "5m"), cooling=True)
    assert list(tfm._empty_frame_throttle) == [("TEST", ("15m",))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fresh_throttles")
async def test_changed_missing_set_replaces_throttle_record() -> None:
    from market_analysis.squeeze_entry import timeframes as tfm

    await _run_fetch(_frames_missing("15m"), cooling=False)
    await _run_fetch(_frames_missing("15m", "5m"), cooling=False)
    assert list(tfm._empty_frame_throttle) == [("TEST", ("15m", "5m"))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fresh_throttles")
async def test_first_cycle_after_cooldown_retries() -> None:
    _, calls, m_sleep = await _run_fetch(_frames_missing("15m"), cooling=True)
    assert calls.count("15m") == 1
    m_sleep.assert_not_awaited()

    _, calls, m_sleep = await _run_fetch(_frames_missing("15m"), cooling=False)
    assert calls.count("15m") == 2
    m_sleep.assert_awaited_once()
