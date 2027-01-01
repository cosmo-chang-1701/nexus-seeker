"""/x 通道路由：停損／R/R／W-3D 豁免／期權快取徽章／剔週選 CallWall。

SPCX fixture：體制 B 淺負（VTS 0.94）、現價 149.02、VWAP 148.44、ATR15 0.96、
Flip 144、CallWall 150、W 缺、3D −17.11、D +7.55、65m +5.34、15m +0.16、
盤後沿用上次盤中 IV。
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.embed_builders._core import _MAX_TOTAL_LEN
from cogs.embed_builders._x_channel_route import (
    XChannelRoute,
    build_channel_route,
    mdd_unknown_note,
)
from cogs.embed_builders._x_track_gate import (
    ChannelRouteGate,
    TrackGateInput,
    evaluate_track_gate,
)
from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
from cogs.unified_terminal.symbol_deep_dive import _is_mdd_known, _load_pin_noise
from cogs.unified_terminal.symbol_view import SymbolHubView
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.squeeze_entry.evaluator import (
    SqueezeEvaluation,
    apply_channel_stop,
)
from market_analysis.squeeze_entry.resistance import ResistanceContext
from market_analysis.squeeze_entry.rules import (
    STATUS_ENTRY,
    STATUS_VETOED,
    evaluate_squeeze_entry,
)
from market_analysis.squeeze_entry.timeframes import TimeframeState
from market_analysis.x_guards import MacroState
from market_time import ny_tz
from models.quant import IVMetrics
from services.push_engine_ch1_inputs import EdgePinNoise
from tests.unit.test_x_panel_timeframe_coherence import (
    _render_embed,
    _worst_case_data,
)

_ANSI = re.compile(r"\u001b\[[0-9;]*m")
TODAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 17, 30, tzinfo=ny_tz)

MACRO_B = MacroState(
    regime="B",
    spx_buffer_pct=-0.61,
    b_zone="SHALLOW",
    vts_ratio=0.94,
    allow_channel4=True,
    risk_mode="CONSERVATIVE",
    mdd_design_target_pct=10.0,
)
MACRO_A = MacroState(
    regime="A",
    spx_buffer_pct=0.9,
    vts_ratio=0.9,
    allow_channel1=True,
    allow_channel4=True,
)
PROFILE = {"146.0": 2.0e6, "144.0": -1.0e6, "150.0": 2.5e7, "155.0": 1.0e6}


def _state(tf: str, mv: float, color: str = "LightBlue") -> TimeframeState:
    return TimeframeState(
        timeframe=tf,
        squeeze_level="Mid",
        is_squeezing=True,
        momentum_value=mv,
        momentum_color=color,
        green_dot=tf == "D",
        green_dot_bars_ago=0 if tf == "D" else None,
        turbo=False,
        squeeze_range_low=112.8 if tf == "D" else None,
        sma_20=130.0,
        last_close=149.02,
        bar_ts="2026-12-15",
    )


def _matrix(**mv: float) -> dict[str, TimeframeState]:
    values = {"3D": -17.11, "D": 7.55, "65m": 5.34, "15m": 0.16}
    values.update(
        {k.replace("m65", "65m").replace("m15", "15m"): v for k, v in mv.items()}
    )
    return {tf: _state(tf, v) for tf, v in values.items()}


def _squeeze(matrix: dict[str, TimeframeState]) -> SqueezeEvaluation:
    res = ResistanceContext(
        atr_1d=7.39, overhead=None, is_approaching=False, broken=None
    )
    return SqueezeEvaluation(
        evaluate_squeeze_entry(matrix, res, spot=149.02),
        matrix,
        res,
        spot=149.02,
    )


def _pin(**over: Any) -> EdgePinNoise:
    base: dict[str, Any] = {
        "as_of_utc": None,
        "as_of_et_date": TODAY,
        "complete": True,
        "call_wall": 150.0,
        "weekly_expiries": (date(2026, 12, 16),),
        "monthly_expiry": date(2026, 12, 18),
        "weekly_oi_share": 1.0,
        "weekly_gex_share": 0.9,
        "ex_weekly_call_wall": 155.0,
        "ex_weekly_ready": True,
    }
    base.update(over)
    return EdgePinNoise(**base)


def _cap(strike: float) -> StoCapRecord:
    return StoCapRecord(
        symbol="SPCX",
        expiry="2026-12-31",
        strike=strike,
        detected_trade_date="2026-12-14",
        dte_at_detection=16,
        dte_bucket="MIDTERM_TWO_STAGE",
        status="CONFIRMED_HARD_CAP",
        sto_volume=5000,
        prev_day_oi=1000,
    )


def _data(**over: Any) -> dict[str, Any]:
    iv = IVMetrics(
        symbol="SPCX",
        current_iv=0.8,
        iv_source="STORED_IV",
        is_premarket=False,
        iv_history_count=10,
        iv_history_required=60,
    )
    matrix = over.pop("matrix", None) or _matrix()
    d: dict[str, Any] = {
        "symbol": "SPCX",
        "price": 149.02,
        "quote": {"c": 149.02, "pc": 148.0, "dp": 0.69, "t": int(NOW.timestamp())},
        "iv_data": iv,
        "session_vwap": 148.44,
        "session_vwap_date": TODAY,
        "atr_14": 7.39,
        "atr_1d": 7.39,
        "atr_15m": 0.96,
        "pcr": {"oi_pcr": 0.8},
        "squeeze_eval": _squeeze(matrix),
        "gex_profile_data": {
            "spot": 149.02,
            "net_gex": 2.77e7,
            "call_wall": 150.0,
            "put_wall": 146.0,
            "gex_profile": dict(PROFILE),
        },
        "macro_state": MACRO_B,
        "macro_mdd_known": True,
        "sto_cap_records": (),
        "sto_cap_records_ok": True,
        "pin_noise": _pin(),
        "max_pain": 148.0,
        "max_pain_degraded": False,
        "entry_max_pain": 148.0,
        "entry_max_pain_degraded": False,
        "catalysts": [],
    }
    d.update(over)
    return d


def _render(data: dict[str, Any], intraday: bool = False) -> Any:
    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return NOW  # type: ignore[return-value]

    with (
        patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT),
        patch("market_time.is_market_open", return_value=intraday),
        patch(
            "cogs.embed_builders.portfolio_embeds._session_phase",
            return_value="盤中" if intraday else "盤後",
        ),
        patch(
            "cogs.embed_builders.portfolio_embeds.estimate_symbol_gamma_flip",
            return_value=144.0,
        ),
    ):
        return create_tactical_symbol_embed(data)


@pytest.fixture(autouse=True)
def _no_calendar_db() -> Iterator[None]:
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        yield


def _text(embed: Any) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts += [f"{f.name}\n{f.value}" for f in embed.fields]
    return _ANSI.sub("", "\n".join(parts))


def _tab(data: dict[str, Any]) -> str:
    route: XChannelRoute = data["x_channel_route"]
    ev = apply_channel_stop(
        data["squeeze_eval"],
        stop=route.stop_price,
        max_stop_width_pct=route.stop_cap_pct,
        spot=149.02,
    )
    embed = create_squeeze_entry_embed(
        "SPCX",
        ev,
        passed=ev.result.passed,
        reason=ev.result.reason,
        entry_price=149.02,
        stop_loss=ev.result.stop,
        gate_note=data["track_gate_verdict"].line(),
        route_lines=data["x_channel_route_lines"],
        route_label=route.gate.label,
        max_stop_width_pct=route.stop_cap_pct,
    )
    return _text(embed)


def _build(**over: Any) -> Optional[XChannelRoute]:
    args: dict[str, Any] = {
        "macro": MACRO_B,
        "spot": 149.02,
        "gamma_flip": 144.0,
        "net_gex": 2.77e7,
        "profile": PROFILE,
        "atr_15m": 0.96,
        "atr_1d": 7.39,
        "call_wall": 150.0,
        "put_wall": 146.0,
        "sto_records": (),
        "sto_records_ok": True,
        "today": TODAY,
        "matrix": _matrix(),
        "session_vwap": 148.44,
        "pin_noise": _pin(),
        "max_pain": 148.0,
        "max_pain_degraded": False,
    }
    args.update(over)
    return build_channel_route(**args)


def test_ch4_active_ticker_blocks_ch4_including_same_symbol() -> None:
    free = _build()
    assert free is not None and free.channel == "CH4"
    assert free.gate.data_gap is None
    for blank in (None, "", "  "):
        route = _build(ch4_active_ticker=blank)
        assert route is not None and route.gate.data_gap is None
    # 查詢標的（SPCX）本身與其他標的皆阻擋
    for ticker in ("SPCX", "AMD"):
        route = _build(ch4_active_ticker=ticker)
        assert route is not None and route.channel == "CH4"
        assert f"已持有部位 {ticker}" in (route.gate.data_gap or "")
        assert any(f"已持有部位 {ticker}" in line for line in route.detail_lines)
    data = _data(ch4_active_ticker="SPCX")
    assert "已持有部位 SPCX（最多 1 檔）" in (_render(data).description or "")
    both = _build(ch4_active_ticker="AMD", sto_records_ok=False)
    assert both is not None
    assert "已持有部位 AMD" in (both.gate.data_gap or "")
    assert "STO 封頂讀取失敗" in (both.gate.data_gap or "")


def test_channel_1_ignores_ch4_active_ticker() -> None:
    matrix = _matrix(**{"3D": 3.0})
    matrix["W"] = _state("W", 4.0)
    over: dict[str, Any] = {
        "macro": MACRO_A,
        "matrix": matrix,
        "call_wall": 160.0,
        "profile": {**PROFILE, "147.0": 2.0e6},
    }
    base = _build(**over)
    assert base is not None and base.channel == "CH1"
    assert _build(ch4_active_ticker="AMD", **over) == base


# ── SPCX 端到端 ────────────────────────────────────────────────────────
def test_legacy_squeeze_vetoes_on_daily_anchor_stop() -> None:
    result = _data()["squeeze_eval"].result
    assert result.status == STATUS_VETOED
    assert "停損寬度" in result.reason


def test_spcx_panel_uses_channel_4_stop_and_rr() -> None:
    data = _data()
    embed = _render(data)
    desc = embed.description or ""
    assert desc.startswith("🚦 判定: ⏸ 觀察名單（阻擋：")
    assert "通道 4 首牆 R/R 0.26x < 1.00x／空間 0.66% < 2.0%" in desc
    assert desc.endswith("｜ℹ️ 期權快取")
    # 盤外 Vol PCR 封盤仍屬關鍵欄位缺失
    assert "關鍵欄位缺失（Vol PCR）" in desc
    for banned in ("3D 動能轉弱", "停損過寬", "期權快取（上次盤中 IV）"):
        assert banned not in desc

    text = _text(embed)
    assert "通道 4 停損: $145.29 (−2.50%)｜首牆 R/R 0.26x" in text
    assert "剔週選 R/R 1.60x" in text
    assert "通道 4 停損: $145.29 (-2.50%)" in text  # 現貨擠壓欄位
    assert "26.8%" not in text and "26.79%" not in text

    tab = _tab(data)
    assert "$145.29（−2.50%）" in tab
    assert "通道 4 停損: $145.29" in tab
    assert "路徑" in tab and "A＋B 通過" in tab
    assert "剔週選 CallWall $155.00｜R/R 1.60x（首牆 DTE≤2 佔比 100%）" in tab
    assert "停損超寬" not in tab
    assert "26.8%" not in tab and "26.79%" not in tab


def test_route_present_main_budget() -> None:
    embed = _render(_data(sto_cap_records=(_cap(153.0),)))
    assert len(embed.to_dict()["fields"]) == len(embed.fields)
    total = len(embed.title or "") + len(embed.description or "")
    total += len(embed.footer.text or "")
    total += sum(len(f.name or "") + len(f.value or "") for f in embed.fields)
    assert total <= BUDGET, total


def test_ignore_flag_off_keeps_option_cache_reason() -> None:
    with patch("config.X_IGNORE_OPTION_CACHE", False):
        desc = _render(_data()).description or ""
    assert "期權快取（上次盤中 IV）" in desc
    assert "ℹ️" not in desc


def test_intraday_stored_iv_badges_without_blocking_reason() -> None:
    desc = _render(_data(), intraday=True).description or ""
    assert desc.endswith("｜ℹ️ IV 抓取失敗：僅停開新單腿期權，現貨不受影響")
    assert "沿用上次記錄值" not in desc
    assert "ℹ️ 期權快取" not in desc


# ── 動能路徑 ──────────────────────────────────────────────────────────
def test_path_b_fails_shows_path_reason_not_w3d() -> None:
    data = _data(matrix=_matrix(m15=-0.2))
    desc = _render(data).description or ""
    assert "通道 4 路徑 A／B 未過（15m 未轉正）" in desc
    assert "3D 動能轉弱" not in desc


def test_only_path_a_passes() -> None:
    data = _data(matrix=_matrix(m65=-1.0))
    desc = _render(data).description or ""
    assert "路徑" not in desc and "3D 動能轉弱" not in desc
    assert any("A 通過" in line for line in data["x_channel_route_lines"])


def test_ch4_path_a_golden_negative_d_passes_on_x() -> None:
    matrix = _matrix(m65=-1.0)
    matrix["D"] = _state("D", -3.0, "Golden")
    data = _data(matrix=matrix)
    desc = _render(data).description or ""
    assert "路徑" not in desc and "3D 動能轉弱" not in desc
    assert any("A 通過" in line for line in data["x_channel_route_lines"])


def test_both_paths_unmet_without_vwap() -> None:
    route = _build(session_vwap=None)
    assert route is not None and not route.gate.momentum_exempt
    assert "當日 VWAP 缺失" in (route.gate.path_reason or "")


# ── 路由條件 ──────────────────────────────────────────────────────────
def test_regime_a_ch1_pass_routes_to_channel_1() -> None:
    matrix = _matrix(**{"3D": 3.0})
    matrix["W"] = _state("W", 4.0)
    route = _build(
        macro=MACRO_A,
        matrix=matrix,
        call_wall=160.0,
        profile={**PROFILE, "147.0": 2.0e6},
    )
    assert route is not None and route.channel == "CH1"
    assert route.stop_cap_pct == 8.0
    # max(2.5×0.96, 2%×149.02) = 2.98
    assert route.stop_price == pytest.approx(149.02 - 2.9804)
    assert route.main_line.startswith("Tier 1 停損: $146.04")


def test_regime_a_ch1_fail_falls_back_to_channel_4() -> None:
    route = _build(macro=MACRO_A)
    assert route is not None and route.channel == "CH4"
    assert any(line.startswith("Tier 1: 未過") for line in route.detail_lines)


@pytest.mark.parametrize(
    "over",
    [
        {"macro": replace(MACRO_B, allow_channel4=False)},
        {"gamma_flip": 150.0},
        {"gamma_flip": None},
        {"net_gex": -1.0},
    ],
)
def test_no_route(over: dict[str, Any]) -> None:
    assert _build(**over) is None


def test_no_route_keeps_legacy_behaviour_and_labels_daily_stop() -> None:
    data = _data(macro_state=replace(MACRO_B, allow_channel4=False))
    embed = _render(data)
    desc = embed.description or ""
    assert "3D 動能轉弱" in desc and "停損過寬" in desc
    assert data["x_channel_route"] is None
    assert data["x_channel_route_lines"] is None
    assert "通道 4" not in _text(embed)


def test_missing_atr15_fails_closed_without_daily_stop() -> None:
    data = _data(atr_15m=0.0)
    embed = _render(data)
    assert "首牆 R/R 無法計算" in (embed.description or "")
    text = _text(embed)
    assert "停損: 無法計算" in text
    assert "26.8%" not in text and "26.79%" not in text
    assert "通道停損無法計算" in text


def test_sto_read_failure_blocks() -> None:
    route = _build(sto_records_ok=False, call_wall=170.0)
    assert route is not None
    verdict = evaluate_track_gate(_gate_input(route.gate))
    assert "STO 封頂讀取失敗" in "".join(verdict.reasons)


def test_stale_macro_age_shown() -> None:
    route = _build(macro=replace(MACRO_B, stale_age_seconds=180.0))
    assert route is not None
    assert "3 分鐘前快照" in route.detail_lines[0]


def test_mdd_unknown_note() -> None:
    unknown = replace(MACRO_B, allow_channel4=False)
    assert mdd_unknown_note(unknown, False) == "通道路由未啟用：MDD 資料不足"
    assert mdd_unknown_note(unknown, True) is None
    assert mdd_unknown_note(replace(unknown, regime="C"), False) is None
    assert mdd_unknown_note(
        replace(MACRO_A, allow_channel1=False, allow_channel4=False), None
    )
    data = _data(macro_state=unknown, macro_mdd_known=False)
    _render(data)
    assert data["x_channel_route_lines"] == ["通道路由未啟用：MDD 資料不足"]


# ── 剔週選 CallWall ───────────────────────────────────────────────────
def test_confirmed_cap_lowers_ex_weekly_rr() -> None:
    free = _build()
    capped = _build(sto_records=(_cap(153.0),))
    assert free is not None and capped is not None
    assert "剔週選 R/R 1.60x" in free.main_line
    assert "剔週選 R/R 1.07x" in capped.main_line
    assert any("STO 硬封頂 $153.00" in line for line in capped.detail_lines)


@pytest.mark.parametrize(
    "pin",
    [None, _pin(ex_weekly_ready=False), _pin(ex_weekly_ready=None)],
)
def test_ex_weekly_no_data(pin: Optional[EdgePinNoise]) -> None:
    route = _build(pin_noise=pin)
    assert route is not None
    assert "剔週選 CallWall：無資料" in route.detail_lines
    assert "剔週選" not in route.main_line


def test_ex_weekly_no_immediate_contract_and_old_date() -> None:
    pin = _pin(
        weekly_expiries=(),
        weekly_oi_share=None,
        weekly_gex_share=None,
        as_of_et_date=TODAY - timedelta(days=1),
    )
    route = _build(pin_noise=pin)
    assert route is not None
    line = next(x for x in route.detail_lines if x.startswith("剔週選"))
    assert "（該日無 DTE≤2 合約）（資料日期 12-14）" in line
    assert "剔週選" not in route.main_line


def test_ex_weekly_low_share_or_wall_mismatch_stays_off_main() -> None:
    for pin in (
        _pin(weekly_oi_share=0.2, weekly_gex_share=0.3),
        _pin(call_wall=152.0),
    ):
        route = _build(pin_noise=pin)
        assert route is not None and "剔週選" not in route.main_line


# ── 閘門 ──────────────────────────────────────────────────────────────
def _gate_input(route: Optional[ChannelRouteGate], **over: Any) -> TrackGateInput:
    args: dict[str, Any] = {
        "matrix": {"3D": SimpleNamespace(momentum_value=-1.0)},
        "squeeze_reason": None,
        "catalysts": [],
        "gex_stale": False,
        "iv_source": "LIVE_IV",
        "iv_rank": 30.0,
        "iv_history_count": 60,
        "iv_history_required": 60,
        "volume_pcr": 1.0,
        "priority_basis": None,
        "channel_route": route,
        "squeeze_stop_pct": 26.8,
    }
    args.update(over)
    return TrackGateInput(**args)


def test_gate_stored_iv_flag_falls_through_to_missing_fields() -> None:
    base = {"iv_source": "STORED_IV", "volume_pcr": None}
    off = evaluate_track_gate(_gate_input(None, **base))
    assert off.info_badges == ()
    on = evaluate_track_gate(_gate_input(None, ignore_option_cache=True, **base))
    assert "關鍵欄位缺失（Vol PCR）" in on.reasons
    assert "期權快取（上次盤中 IV）" not in on.reasons
    assert on.info_badges == ("期權快取",)
    clean = evaluate_track_gate(
        _gate_input(
            None,
            ignore_option_cache=True,
            iv_source="STORED_IV",
            matrix=None,
            squeeze_stop_pct=None,
        )
    )
    assert not clean.blocked
    assert clean.line() == "🚦 判定: ✅ 追蹤名單｜ℹ️ 期權快取"


def test_gate_channel_wide_stop_and_room() -> None:
    gate = ChannelRouteGate(
        "CH4", True, None, 8.6, 8.5, 1.2, 1.0, 3.0, 2.0, too_wide=True
    )
    assert evaluate_track_gate(_gate_input(gate)).reasons == ("停損過寬 8.60% > 8.5%",)


# ── 擠壓重算 ──────────────────────────────────────────────────────────
def test_stop_override_defaults_identical_and_channel_recompute() -> None:
    ev = _squeeze(_matrix())
    assert (
        evaluate_squeeze_entry(
            ev.matrix, ev.resistance, spot=149.02, stop_override=None
        )
        == ev.result
    )
    new = apply_channel_stop(ev, stop=145.29, max_stop_width_pct=8.5)
    assert new.result.status == STATUS_ENTRY
    assert new.result.stop == 145.29
    assert new.result.tier is not None


# ── 🔐 頁籤回呼 ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_tab_callback_passes_channel_stop() -> None:
    data = _data()
    _render(data)
    view = SymbolHubView(symbol="SPCX", user_id=1, bot=MagicMock())
    view.base_data = data
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()
    advice = SimpleNamespace(
        squeeze=None,
        passed=True,
        reason="ok",
        entry_price=None,
        stop_loss=None,
        regime=None,
    )
    squeeze = AsyncMock(return_value=advice)
    with patch(
        "cogs.unified_terminal.symbol_view.database.get_full_user_context",
        return_value=SimpleNamespace(trading_strategy="RIGHT_SIDE"),
    ), patch(
        "market_analysis.intraday_pipeline.entry_advisor._evaluate_squeeze_long",
        new=squeeze,
    ), patch(
        "cogs.unified_terminal.symbol_view.create_squeeze_entry_embed",
        return_value=MagicMock(spec=discord.Embed),
    ) as builder:
        await view.btn_entry_rules.callback(interaction)

    assert squeeze.call_args.kwargs["stop_override"] == 145.29
    assert squeeze.call_args.kwargs["max_stop_width_pct"] == 8.5
    assert builder.call_args.kwargs["route_label"] == "通道 4"
    assert builder.call_args.kwargs["route_lines"] == data["x_channel_route_lines"]


# ── Max Pain（通道 4，與實盤同一公式）──────────────────────────────────
def _mp_reasons(**over: Any) -> str:
    route = _build(call_wall=170.0, **over)
    assert route is not None
    verdict = evaluate_track_gate(
        _gate_input(route.gate, matrix=None, squeeze_stop_pct=None)
    )
    return "｜".join(verdict.reasons)


def test_max_pain_above_limit_blocks_and_is_shown() -> None:
    spot = 149.02
    level = spot * (1 - 0.181)
    assert "Max Pain 正乖離 +18.1%（通道 4 上限 18.0%）" in _mp_reasons(max_pain=level)
    route = _build(max_pain=level)
    assert route is not None
    assert any(x.startswith("Max Pain: ⛔") for x in route.detail_lines)


def test_max_pain_exactly_at_limit_passes() -> None:
    assert (
        _mp_reasons(spot=100.0, max_pain=82.0, gamma_flip=90.0, session_vwap=99.0) == ""
    )


def test_max_pain_degraded_blocks() -> None:
    assert "資料否決：Max Pain 資料降級" in _mp_reasons(max_pain_degraded=True)


@pytest.mark.parametrize("value", [None, 0.0, -1.0, float("nan")])
def test_max_pain_missing_blocks(value: Optional[float]) -> None:
    assert "資料否決：Max Pain 缺失" in _mp_reasons(max_pain=value)


def test_max_pain_missing_in_panel() -> None:
    desc = _render(_data(entry_max_pain=None)).description or ""
    assert "資料否決：Max Pain 缺失" in desc


def test_channel_1_has_no_max_pain_check() -> None:
    matrix = _matrix(**{"3D": 3.0})
    matrix["W"] = _state("W", 4.0)
    route = _build(
        macro=MACRO_A,
        matrix=matrix,
        call_wall=160.0,
        profile={**PROFILE, "147.0": 2.0e6},
        max_pain=None,
    )
    assert route is not None and route.channel == "CH1"
    assert route.gate.max_pain_reason is None


# ── 停損寬度邊界（量化前原始距離）──────────────────────────────────────
@pytest.mark.parametrize("distance,blocked", [(8.5, False), (8.5004, True)])
def test_width_veto_uses_raw_distance(distance: float, blocked: bool) -> None:
    route = _build(
        spot=100.0,
        gamma_flip=90.0,
        profile={},
        atr_15m=distance / 1.5,
        call_wall=130.0,
        max_pain=95.0,
    )
    assert route is not None
    assert route.gate.stop_width_pct == pytest.approx(8.5)
    reasons = evaluate_track_gate(
        _gate_input(route.gate, matrix=None, squeeze_stop_pct=None)
    ).reasons
    assert any("停損過寬" in r for r in reasons) is blocked


# ── STO 讀取失敗與資料讀取輔助 ────────────────────────────────────────
def test_sto_read_failure_in_regime_a_does_not_route_to_channel_1() -> None:
    matrix = _matrix(**{"3D": 3.0})
    matrix["W"] = _state("W", 4.0)
    over: dict[str, Any] = {
        "macro": MACRO_A,
        "matrix": matrix,
        "call_wall": 160.0,
        "profile": {**PROFILE, "147.0": 2.0e6},
    }
    ok = _build(**over)
    failed = _build(sto_records_ok=False, **over)
    assert ok is not None and ok.channel == "CH1"
    assert failed is not None and failed.channel == "CH4"
    assert failed.gate.data_gap == "STO 封頂讀取失敗"


_MDD_VIEW = "services.mdd_guard_service.get_effective_mdd_view"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_dd,expected",
    [(-0.02, True), (0.0, True), (None, False), (float("nan"), False)],
)
async def test_is_mdd_known_values(last_dd: Optional[float], expected: bool) -> None:
    view = SimpleNamespace(last_dd=last_dd)
    with patch(_MDD_VIEW, new=AsyncMock(return_value=view)):
        assert await _is_mdd_known(1) is expected


@pytest.mark.asyncio
async def test_is_mdd_known_false_on_exception() -> None:
    with patch(_MDD_VIEW, new=AsyncMock(side_effect=RuntimeError("db"))):
        assert await _is_mdd_known(1) is False


_EDGE_GEX = "services.edge_cache_client.get_cached_gex"
_PIN_RAW = {"schema": 1, "ex_weekly_ready": True, "ex_weekly_call_wall": 155.0}


@pytest.mark.asyncio
async def test_load_pin_noise_reads_edge_cache_only_when_key_missing() -> None:
    cached = AsyncMock(return_value={"data": {"pin_noise": _PIN_RAW}})
    with patch(_EDGE_GEX, new=cached):
        pin = await _load_pin_noise("SPCX", {"pin_noise": _PIN_RAW})
        assert pin is not None and pin.ex_weekly_call_wall == 155.0
        assert await _load_pin_noise("SPCX", {"pin_noise": None}) is None
        cached.assert_not_awaited()
        pin = await _load_pin_noise("SPCX", {"call_wall": 150.0})
        assert pin is not None and pin.ex_weekly_ready is True
        cached.assert_awaited_once_with("SPCX")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mock",
    [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("edge"))],
)
async def test_load_pin_noise_failure_is_none(mock: AsyncMock) -> None:
    with patch(_EDGE_GEX, new=mock):
        assert await _load_pin_noise("SPCX", {}) is None


# ── 最壞情境字數（附通道路由）──────────────────────────────────────────
@pytest.mark.parametrize("extreme", [False, True])
def test_worst_case_with_route_within_runtime_cap(extreme: bool) -> None:
    data = _worst_case_data(extreme)
    data.update(
        macro_state=replace(MACRO_B, stale_age_seconds=300.0),
        macro_mdd_known=True,
        sto_cap_records_ok=True,
        sto_cap_records=(replace(_cap(286.0), expiry="2026-10-30"),),
        pin_noise=_pin(
            as_of_et_date=date(2026, 10, 6),
            call_wall=285.0,
            ex_weekly_call_wall=300.0,
        ),
        session_vwap=284.0,
        session_vwap_date=date(2026, 10, 7),
    )
    embed = _render_embed(data, datetime(2026, 10, 7, 12, 0, tzinfo=ny_tz))
    assert data["x_channel_route"] is not None
    assert any("通道 4 停損" in (f.value or "") for f in embed.fields)
    payload = embed.to_dict()
    assert [f["value"] for f in payload["fields"]] == [f.value for f in embed.fields]
    total = len(embed.title or "") + len(embed.description or "")
    total += len(embed.footer.text or "")
    total += sum(len(f.name or "") + len(f.value or "") for f in embed.fields)
    assert total <= _MAX_TOTAL_LEN, total


BUDGET = 1380  # 實測 1278 字 + 100 緩衝
