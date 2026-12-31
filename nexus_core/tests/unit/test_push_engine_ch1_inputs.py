"""單元測試：services/push_engine_ch1_inputs.py。"""

from __future__ import annotations

import ast
import pathlib
import time
from datetime import date, datetime, timezone
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from database import push_engine_state as push_state
from market_analysis.gex_pin_structure import support_failure_line
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.sto_cap import create_intraday_sto_cap
from market_analysis.vwap_utils import fetch_session_vwap as real_fetch_session_vwap
from services import account_snapshot
from services import push_engine_ch1_inputs as mod

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=ET_TZ)  # 週五

PIN: dict[str, Any] = {
    "schema": 1,
    "as_of_utc": "2026-12-04T17:05:00Z",
    "as_of_et_date": "2026-12-04",
    "spot": 101.0,
    "call_wall": 101.0,
    "weekly_expiries": ["2026-12-04"],
    "weekly_dte": [0],
    "monthly_expiry": "2026-12-18",
    "expiries_used": ["2026-12-04", "2026-12-11", "2026-12-18"],
    "complete": True,
    "weekly_call_oi": 600.0,
    "total_call_oi": 1000.0,
    "weekly_call_gex": 5.0e6,
    "total_call_gex": 9.0e6,
    "weekly_oi_share": 0.6,
    "weekly_gex_share": 0.5556,
    "ex_weekly_call_wall": 108.0,
}


def _gex(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "call_wall": 110.0,
        "put_wall": 90.0,
        "net_gex": 5.0e6,
        "gex_profile": {"90": -1.0e6, "99": 2.0e6, "100": 3.0e6, "110": 4.0e6},
    }
    data.update(over)
    return data


class _Env:
    def __init__(self) -> None:
        self.quote = AsyncMock(return_value={"c": 101.0})
        self.atr = AsyncMock(return_value=1.0)
        self.atr_1d = AsyncMock(return_value=2.0)
        self.gex = AsyncMock(return_value=_gex())
        self.kv = MagicMock(return_value={"data_timestamp": time.time() - 600})
        self.anchors: dict[str, Optional[float]] = {"2026-12-03": 105.0}
        self.events: dict[str, dict[str, Any]] = {}
        self.matrix = AsyncMock(return_value=({}, None))
        self.expiries = AsyncMock(return_value=["2026-12-11", "2026-12-18"])
        self.max_pain = AsyncMock(
            return_value={"max_pain": 100.0, "is_degraded": False, "is_stale": False}
        )
        self.earnings = MagicMock(return_value={"earnings_date": "2027-01-20"})
        self.skew = AsyncMock(
            return_value={
                "skew_percentile": 42.5,
                "skew_percentile_source": "CANONICAL",
                "is_fallback": False,
            }
        )

    def anchor_before(self, symbol: str, trade_date: str) -> Optional[dict[str, Any]]:
        older = [d for d in self.anchors if d < trade_date]
        if not older:
            return None
        latest = max(older)
        return {"trade_date": latest, "call_wall": self.anchors[latest]}

    def event(
        self, symbol: str, trade_date: str, direction: str, kind: str
    ) -> Optional[dict[str, Any]]:
        return self.events.get(trade_date)


@pytest.fixture
def env() -> Iterator[_Env]:
    state = _Env()
    with (
        patch.object(mod.market_data_service, "get_quote", state.quote),
        patch.object(
            mod.market_data_service, "get_all_option_expiries", state.expiries
        ),
        patch.object(mod.atr_utils, "fetch_atr_15m", state.atr),
        patch.object(mod.atr_utils, "fetch_atr_1d", state.atr_1d),
        patch.object(mod.index_microstructure, "fetch_symbol_gex_metrics", state.gex),
        patch.object(mod, "get_kv_cache", state.kv),
        patch.object(mod, "get_latest_wall_anchor_before", state.anchor_before),
        patch.object(mod, "get_wall_break_event", state.event),
        patch.object(mod.timeframes, "fetch_psq_matrix", state.matrix),
        patch.object(mod.max_pain_module, "get_unified_max_pain", state.max_pain),
        patch.object(mod, "get_cached_earnings", state.earnings),
        patch.object(mod.SentimentEngine, "calculate_skew", state.skew),
    ):
        yield state


async def _load(*, include_skew: bool = False) -> mod.Ch1MarketSnapshot:
    return await mod.load_ch1_market_snapshot("nvda", NOW, include_skew=include_skew)


def _event(**over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {"old_wall": 105.0, "verdict": "CANDIDATE", "t1_verdict": None}
    ev.update(over)
    return ev


# ── pin_noise 解析 ─────────────────────────────────────────────────────
def test_parse_pin_noise_valid() -> None:
    pin = mod.parse_edge_pin_noise(PIN)
    assert pin is not None
    assert pin.as_of_utc == datetime(2026, 12, 4, 17, 5, tzinfo=timezone.utc)
    assert pin.as_of_et_date == date(2026, 12, 4)
    assert pin.complete is True
    assert pin.call_wall == 101.0
    assert pin.weekly_expiries == (date(2026, 12, 4),)
    assert pin.monthly_expiry == date(2026, 12, 18)
    assert pin.weekly_oi_share == 0.6
    assert pin.weekly_gex_share == 0.5556
    assert pin.ex_weekly_call_wall == 108.0


def test_parse_pin_noise_schema_mismatch_none() -> None:
    assert mod.parse_edge_pin_noise({**PIN, "schema": 2}) is None
    assert mod.parse_edge_pin_noise(None) is None


def test_parse_pin_noise_nan_share_none() -> None:
    pin = mod.parse_edge_pin_noise({**PIN, "weekly_oi_share": float("nan")})
    assert pin is not None and pin.weekly_oi_share is None


def test_parse_pin_noise_bad_expiry_marks_incomplete() -> None:
    pin = mod.parse_edge_pin_noise({**PIN, "weekly_expiries": ["2026-12-04", "x"]})
    assert pin is not None
    assert pin.weekly_expiries == ()
    assert pin.complete is False


def test_parse_pin_noise_ex_weekly_ready() -> None:
    for raw, expected in ((True, True), (False, False), ("yes", None), (None, None)):
        pin = mod.parse_edge_pin_noise({**PIN, "ex_weekly_ready": raw})
        assert pin is not None and pin.ex_weekly_ready is expected


def test_next_monthly_target_dec_2026() -> None:
    assert mod.next_monthly_target(date(2026, 12, 4)) == date(2026, 12, 18)
    assert mod.next_monthly_target(date(2026, 12, 17)) == date(2027, 1, 15)


# ── 市場快照 ───────────────────────────────────────────────────────────
async def test_snapshot_pin_absent_old_edge(env: _Env) -> None:
    snap = await _load()
    assert snap.pin_payload_present is False
    assert snap.pin is None
    assert snap.monthly_target == date(2026, 12, 18)
    assert snap.atr_1d is None


async def test_snapshot_stale_gex_flag_and_age(env: _Env) -> None:
    env.gex.return_value = _gex(_is_stale_cache=True, _data_ts=time.time() - 7200)
    snap = await _load()
    assert snap.gex_is_stale is True
    assert snap.gex_age_minutes == pytest.approx(120.0, abs=1.0)


async def test_snapshot_gex_age_unknown_when_no_envelope(env: _Env) -> None:
    env.kv.return_value = None
    snap = await _load()
    assert snap.gex_age_minutes is None
    assert snap.gex_is_stale is False


async def test_snapshot_gex_age_future_timestamp_is_unknown(env: _Env) -> None:
    env.kv.return_value = {"data_timestamp": time.time() + 3600}
    snap = await _load()
    assert snap.gex_age_minutes is None


async def test_snapshot_gex_age_small_future_skew_is_zero(env: _Env) -> None:
    env.kv.return_value = {"data_timestamp": time.time() + 30}
    snap = await _load()
    assert snap.gex_age_minutes == 0.0


async def test_snapshot_prev_call_wall_older_than_3_sessions_none(env: _Env) -> None:
    env.anchors = {"2026-11-30": 105.0}  # 之後有 4 個交易日
    snap = await _load()
    assert snap.prev_call_wall is None


async def test_snapshot_prev_call_wall_skips_equal_anchor(env: _Env) -> None:
    env.anchors = {"2026-12-03": 110.0, "2026-12-02": 105.0}
    snap = await _load()
    assert snap.prev_call_wall == 105.0


async def test_snapshot_volume_breakout_requires_matching_wall(env: _Env) -> None:
    env.events = {"2026-12-04": _event(old_wall=110.0)}  # 未低於目前 CallWall
    snap = await _load()
    assert snap.retest_old_wall is None
    assert snap.volume_breakout is False


async def test_snapshot_retest_old_wall_from_event_day_after_breakout(
    env: _Env,
) -> None:
    env.anchors = {"2026-12-03": 110.0}  # 突破隔日錨點已是新牆
    env.events = {"2026-12-03": _event()}
    snap = await _load()
    assert snap.retest_old_wall == 105.0
    assert snap.volume_breakout is True


async def test_snapshot_retest_old_wall_ignores_fake_event(env: _Env) -> None:
    env.events = {"2026-12-03": _event(t1_verdict="FAKE")}
    snap = await _load()
    assert snap.retest_old_wall is None
    assert snap.volume_breakout is False


async def test_snapshot_structure_invalidation_nearest_positive_strike_within_2pct(
    env: _Env,
) -> None:
    env.gex.return_value = _gex(
        gex_profile={"98": 9.0e6, "99": 1.0e6, "100": 2.0e6, "100.5": -1.0e6}
    )
    snap = await _load()
    assert snap.structure_invalidation == pytest.approx(
        support_failure_line(100.0, 1.0)
    )


async def test_snapshot_flip_zero_is_none(env: _Env) -> None:
    with patch.object(
        mod.index_microstructure, "estimate_symbol_gamma_flip", return_value=0.0
    ):
        snap = await _load()
    assert snap.stock_gamma_flip is None


async def test_snapshot_atr_zero_is_none(env: _Env) -> None:
    env.atr.return_value = 0.0
    snap = await _load()
    assert snap.atr_15m is None
    assert snap.structure_invalidation is None


async def test_snapshot_momentum_from_real_tuple_return(env: _Env) -> None:
    state = MagicMock(momentum_value=1.5, momentum_color="LightBlue")
    env.matrix.return_value = ({"D": state}, pd.DataFrame())
    snap = await _load()
    assert snap.momentum.d == 1.5
    assert snap.momentum.d_color == "LightBlue"
    assert snap.momentum.w is None


async def test_snapshot_keeps_psq_matrix_from_single_fetch(env: _Env) -> None:
    state = MagicMock(momentum_value=1.5, momentum_color="LightBlue")
    env.matrix.return_value = ({"D": state}, pd.DataFrame())
    snap = await _load()
    assert snap.psq_matrix == {"D": state}
    assert env.matrix.await_count == 1


async def test_snapshot_psq_matrix_none_on_fetch_failure(env: _Env) -> None:
    env.matrix.side_effect = RuntimeError("boom")
    snap = await _load()
    assert snap.psq_matrix is None


async def test_snapshot_max_pain_exception_degraded(env: _Env) -> None:
    env.max_pain.side_effect = RuntimeError("boom")
    snap = await _load()
    assert snap.max_pain is None
    assert snap.max_pain_degraded is True


async def test_snapshot_each_source_failure_recorded_in_data_gaps(env: _Env) -> None:
    boom = RuntimeError("boom")
    sources: list[tuple[Any, str]] = [
        (env.quote, "報價讀取失敗"),
        (env.atr, "ATR15讀取失敗"),
        (env.gex, "GEX讀取失敗"),
        (env.kv, "GEX 資料時間讀取失敗"),
        (env.matrix, "動能讀取失敗"),
        (env.max_pain, "Max Pain 讀取失敗"),
        (env.earnings, "財報日讀取失敗"),
    ]
    for source, label in sources:
        source.side_effect = boom
        snap = await _load()
        assert label in snap.data_gaps, label
        source.side_effect = None

    for name, label in (
        ("get_latest_wall_anchor_before", "前次 CallWall 讀取失敗"),
        ("get_wall_break_event", "放量突破事件讀取失敗"),
    ):
        with patch.object(mod, name, side_effect=boom):
            snap = await _load()
        assert label in snap.data_gaps, label


async def test_snapshot_failed_sources_never_become_zero(env: _Env) -> None:
    env.gex.return_value = {
        "spot": 0.0,
        "net_gex": 0.0,
        "call_wall": 0.0,
        "put_wall": 0.0,
        "gex_profile": {},
    }
    env.quote.return_value = {"c": 0.0}
    snap = await _load()
    assert snap.spot is None
    assert snap.net_gex is None
    assert snap.call_wall is None and snap.put_wall is None
    assert snap.momentum == MomentumSnapshot()


# ── Skew ──────────────────────────────────────────────────────────────
async def test_skew_not_fetched_by_default(env: _Env) -> None:
    snap = await _load()
    env.skew.assert_not_called()
    assert snap.skew_percentile is None
    assert snap.skew_percentile_source is None
    assert not any("Skew" in gap for gap in snap.data_gaps)


async def test_skew_percentile_wired_from_calculate_skew(env: _Env) -> None:
    snap = await _load(include_skew=True)
    assert snap.skew_percentile == 42.5
    assert snap.skew_percentile_source == "CANONICAL"
    assert "Skew 百分位缺失" not in snap.data_gaps
    env.skew.assert_awaited_once_with("NVDA")
    for edge in (0.0, 100.0):
        env.skew.return_value = {
            "skew_percentile": edge,
            "skew_percentile_source": "  CANONICAL  ",
            "is_fallback": False,
        }
        loaded = await _load(include_skew=True)
        assert loaded.skew_percentile == edge
        assert loaded.skew_percentile_source == "CANONICAL"
    env.skew.return_value = {
        "skew_percentile": 50.0,
        "skew_percentile_source": "   ",
        "is_fallback": False,
    }
    assert (await _load(include_skew=True)).skew_percentile_source is None


async def test_skew_fallback_treated_as_missing(env: _Env) -> None:
    for result in (
        {
            "skew_percentile": 42.5,
            "skew_percentile_source": "CANONICAL",
            "is_fallback": True,
        },
        {
            "skew_percentile": None,
            "skew_percentile_source": "CANONICAL",
            "is_fallback": False,
        },
        {
            "skew_percentile": float("nan"),
            "skew_percentile_source": "CANONICAL",
            "is_fallback": False,
        },
        {
            "skew_percentile": -0.1,
            "skew_percentile_source": "CANONICAL",
            "is_fallback": False,
        },
        {
            "skew_percentile": 100.1,
            "skew_percentile_source": "CANONICAL",
            "is_fallback": False,
        },
        {},
    ):
        env.skew.return_value = result
        snap = await _load(include_skew=True)
        assert snap.skew_percentile is None, result
        assert snap.skew_percentile_source is None, result
        assert "Skew 百分位缺失" in snap.data_gaps, result


async def test_skew_lookup_failure_records_gap_keeps_other_fields(env: _Env) -> None:
    env.skew.side_effect = RuntimeError("boom")
    snap = await _load(include_skew=True)
    assert snap.skew_percentile is None
    assert "Skew 百分位讀取失敗" in snap.data_gaps
    assert snap.spot == 101.0
    assert snap.call_wall == 110.0
    assert snap.max_pain == 100.0
    assert snap.earnings_date == date(2027, 1, 20)
    assert snap.monthly_target == date(2026, 12, 18)


# ── Session VWAP 與 STO 封頂紀錄 ─────────────────────────────────────────
async def test_snapshot_loads_session_vwap_and_active_sto_caps(env: _Env) -> None:
    rec = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 115.0, 14, 900, 1000, "2026-12-04"
    )
    with (
        patch.object(
            mod.vwap_utils,
            "fetch_session_vwap",
            new=AsyncMock(return_value=100.75),
        ) as mock_vwap,
        patch.object(
            mod.push_state,
            "get_active_sto_caps",
            return_value=[rec],
        ) as mock_sto,
    ):
        snap = await _load()
    assert snap.session_vwap == 100.75
    assert snap.sto_cap_records == (rec,)
    assert snap.sto_cap_records_ok is True
    assert "Session VWAP 缺失" not in snap.data_gaps
    mock_vwap.assert_awaited_once_with("NVDA", force_refresh=False, period="5d")
    mock_sto.assert_called_once_with(push_state.MODE_DRY_RUN, "NVDA")


async def test_snapshot_vwap_reuses_5d_15m_frame(env: _Env) -> None:
    """VWAP 與 ATR15、PSQ 15m 共用 (5d,15m) 快取，不再抓 (1d,15m)。"""
    df = pd.DataFrame(
        {
            "High": [52.0, 102.0, 103.0],
            "Low": [48.0, 98.0, 99.0],
            "Close": [50.0, 100.0, 101.0],
            "Volume": [9000.0, 1000.0, 3000.0],
        },
        index=pd.DatetimeIndex(
            ["2026-12-03 15:45", "2026-12-04 09:30", "2026-12-04 09:45"]
        ),
    )
    history = AsyncMock(return_value=df)
    with (
        patch.object(mod.vwap_utils, "fetch_session_vwap", new=real_fetch_session_vwap),
        patch.object(mod.market_data_service, "get_history_df", new=history),
    ):
        snap = await _load()

    assert snap.session_vwap == pytest.approx(100.75)
    keys = [
        (c.kwargs.get("period"), c.kwargs.get("interval"))
        for c in history.await_args_list
    ]
    assert keys == [(mod.timeframes._INTRADAY_15M_PERIOD, "15m")]


async def test_snapshot_vwap_and_sto_failures_are_fault_isolated(env: _Env) -> None:
    with (
        patch.object(
            mod.vwap_utils,
            "fetch_session_vwap",
            new=AsyncMock(side_effect=RuntimeError("vwap boom")),
        ),
        patch.object(
            mod.push_state,
            "get_active_sto_caps",
            side_effect=RuntimeError("sto db boom"),
        ),
    ):
        snap = await _load()
    assert snap.session_vwap is None
    assert snap.sto_cap_records == ()
    assert snap.sto_cap_records_ok is False
    assert "Session VWAP 讀取失敗" in snap.data_gaps
    assert "STO 封頂狀態讀取失敗" in snap.data_gaps
    assert snap.spot == 101.0
    assert snap.call_wall == 110.0

    with patch.object(
        mod.vwap_utils,
        "fetch_session_vwap",
        new=AsyncMock(return_value=float("nan")),
    ):
        snap_nan = await _load()
    assert snap_nan.session_vwap is None
    assert "Session VWAP 缺失" in snap_nan.data_gaps


# ── 靜態不變式 ─────────────────────────────────────────────────────────
def test_modules_never_reference_notify() -> None:
    forbidden = {"queue_dm", "notify", "notify_many", "NotificationKey", "MODE_LIVE"}
    for module in (mod, account_snapshot):
        text = pathlib.Path(str(module.__file__)).read_text(encoding="utf-8")
        seen: set[str] = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Name):
                seen.add(node.id)
            elif isinstance(node, ast.Attribute):
                seen.add(node.attr)
            elif isinstance(node, (ast.ImportFrom, ast.Import)):
                for alias in node.names:
                    seen.add(alias.name.split(".")[-1])
        assert not (forbidden & seen)
        for word in ("queue_dm", "notify", "NotificationKey", "MODE_LIVE"):
            assert word not in text


async def test_snapshot_ch2_inputs_populated_only_when_requested(env: _Env) -> None:
    env.quote.return_value = {"c": 94.0, "pc": 100.0, "o": 99.0, "l": 92.5}
    dates = pd.bdate_range("2026-01-01", periods=100)
    df_daily = pd.DataFrame(
        {
            "Open": [95.0] * 100,
            "High": [100.0] * 100,
            "Low": [92.0] * 100,
            "Close": [94.0] * 100,
            "Volume": [1_000_000] * 100,
        },
        index=dates,
    )
    bar_ok = MagicMock(
        open=93.0,
        low=92.5,
        close=94.0,
        volume=1500.0,
        avg_volume=1000.0,
        tod_avg_volume=None,
    )

    with (
        patch.object(
            mod.market_data_service,
            "get_history_df",
            new=AsyncMock(return_value=df_daily),
        ) as mock_hist,
        patch.object(
            mod.price_volume_alert,
            "get_confirmed_15m_bar",
            new=AsyncMock(return_value=bar_ok),
        ) as mock_15m,
        patch.object(
            mod,
            "get_active_governance_flags",
            return_value=[],
        ) as mock_flags,
    ):
        snap_ch1 = await mod.load_ch1_market_snapshot(
            "nvda", NOW, include_ch2_inputs=False
        )
        assert snap_ch1.prev_close == 100.0
        assert snap_ch1.today_open == 99.0
        assert snap_ch1.intraday_low == 92.5
        assert snap_ch1.atr_1d is None
        assert snap_ch1.sma_60 is None
        assert snap_ch1.touched_support is False
        assert snap_ch1.tail_reversal_candle is False
        mock_hist.assert_not_awaited()
        mock_15m.assert_not_awaited()
        mock_flags.assert_not_called()

        snap_ch2 = await mod.load_ch1_market_snapshot(
            "nvda", NOW, include_ch2_inputs=True
        )
        mock_hist.assert_awaited_once_with("NVDA", period="1y", interval="1d")
        assert snap_ch2.atr_1d == pytest.approx(8.0)
        assert snap_ch2.sma_60 == pytest.approx(94.0)
        assert snap_ch2.lvn_lower_edge is not None
        assert snap_ch2.upper_target is not None
        assert snap_ch2.touched_support is True
        assert snap_ch2.support_label is not None
        assert "季線 SMA60" in snap_ch2.support_label
        assert snap_ch2.tail_reversal_candle is True
        assert snap_ch2.is_fundamental_blowup is False


async def test_snapshot_ch2_tail_reversal_and_governance_fail_closed(env: _Env) -> None:
    env.quote.return_value = {"c": 94.0, "pc": 100.0, "o": 99.0, "l": 92.5}
    # 長下影但收黑且放量 -> True；量縮 -> False；讀取失敗 -> False
    wick_bar = MagicMock(
        open=94.2,
        low=92.0,
        close=94.0,
        volume=1200.0,
        avg_volume=1000.0,
        tod_avg_volume=None,
    )
    low_vol_bar = MagicMock(
        open=93.0,
        low=92.0,
        close=94.0,
        volume=900.0,
        avg_volume=1000.0,
        tod_avg_volume=None,
    )
    with (
        patch.object(
            mod.market_data_service,
            "get_history_df",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            mod.price_volume_alert,
            "get_confirmed_15m_bar",
            new=AsyncMock(return_value=wick_bar),
        ),
        patch.object(
            mod,
            "get_active_governance_flags",
            return_value=[MagicMock(severity="CRITICAL")],
        ),
    ):
        snap_crit = await mod.load_ch1_market_snapshot(
            "nvda", NOW, include_ch2_inputs=True
        )
        assert snap_crit.tail_reversal_candle is True
        assert snap_crit.is_fundamental_blowup is True

    with (
        patch.object(
            mod.market_data_service,
            "get_history_df",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            mod.price_volume_alert,
            "get_confirmed_15m_bar",
            new=AsyncMock(return_value=low_vol_bar),
        ),
        patch.object(
            mod,
            "get_active_governance_flags",
            side_effect=RuntimeError("db down"),
        ),
    ):
        snap_err = await mod.load_ch1_market_snapshot(
            "nvda", NOW, include_ch2_inputs=True
        )
        assert snap_err.tail_reversal_candle is False
        assert snap_err.is_fundamental_blowup is True
        assert "治理爆雷旗標讀取失敗" in snap_err.data_gaps
