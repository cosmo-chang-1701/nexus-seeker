"""/x 奧卡姆版面的情境測試：閘門、動能、GEX、到期分類、收合／展開、價差口徑與動態推薦。

資料沿用 Golden fixture 後逐項改寫；所有推薦須隨當下數據改變，不得寫死。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cogs.embed_builders.portfolio_embeds as pe
from cogs.embed_builders._x_track_gate import key_events
from cogs.unified_terminal.symbol_deep_dive import nearest_event_tte_hours
from market_analysis.x_guards import MacroState
from market_analysis.risk_engine import OptimizationResult
from market_time import ny_tz
from tests.unit.test_x_panel_golden_snapshot import (
    NET_PROFILE,
    NOW,
    _event,
    _tf,
    net_data,
    norm,
)

INTRADAY = datetime(2026, 12, 2, 11, 0, tzinfo=ny_tz)
AFTER_CLOSE = datetime(2026, 12, 2, 16, 30, tzinfo=ny_tz)


@pytest.fixture(autouse=True)
def _no_calendar_db() -> Iterator[None]:
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        yield


def _render(
    data: dict[str, Any],
    now: datetime = NOW,
    intraday: bool = False,
    flip: float = 320.0,
) -> Any:
    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return now  # type: ignore[return-value]

    with (
        patch.object(pe, "datetime", _FakeDT),
        patch("market_time.is_market_open", return_value=intraday),
        patch.object(pe, "estimate_symbol_gamma_flip", return_value=flip),
        patch.object(
            pe,
            "gamma_flip_materiality",
            return_value=SimpleNamespace(ratio=0.01, neg_peak=2.5e6),
        ),
        patch.object(pe, "estimate_material_gamma_flip", return_value=312.5),
    ):
        return pe.create_tactical_symbol_embed(data)


def _field(embed: Any, key: str) -> Optional[Any]:
    return next((f for f in embed.fields if key in (f.name or "")), None)


def _value(embed: Any, key: str) -> str:
    f = _field(embed, key)
    assert f is not None, key
    return norm(f.value)


def _all(embed: Any) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts += [f"{f.name}\n{norm(f.value or '')}" for f in embed.fields]
    return "\n".join(parts)


def _fold(embed: Any) -> str:
    f = _field(embed, "欄位已折疊")
    return "" if f is None else norm(f.value)


def _line(text: str, key: str) -> str:
    return next(ln for ln in text.splitlines() if key in ln)


def _positive_matrix(**over: Any) -> dict[str, Any]:
    m = {
        "W": _tf(3.2, "LightBlue"),
        "3D": _tf(1.1, "LightBlue"),
        "D": _tf(30.06, "LightBlue"),
        "65m": _tf(40.01, "LightBlue"),
        "15m": _tf(0.71, "LightBlue"),
        "5m": _tf(0.12, "LightBlue"),
    }
    m.update(over)
    return m


def _squeeze(matrix: dict[str, Any], **result: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        status="NONE",
        tier=None,
        size_pct=None,
        stop=None,
        triggers=[],
        reason="無觸發",
        resistance_warning=None,
    )
    base.update(result)
    return SimpleNamespace(matrix=matrix, result=SimpleNamespace(**base))


def _live_data(**over: Any) -> dict[str, Any]:
    """盤中全過 fixture：即時 IV、GEX 新鮮、Vol PCR 0.7、IVR 45、無事件、擠壓 T2。"""
    d = net_data()
    iv = d["iv_data"]
    iv.iv_source = "LIVE_IV"
    iv.is_premarket = False
    iv.iv_rank = 45.0
    iv.has_macro_event = False
    d["iv_rank"] = 45.0
    d["pcr"] = {"oi_pcr": 0.82, "volume_pcr": 0.7}
    gex = d["gex_profile_data"]
    gex["_is_stale_cache"] = False
    gex.pop("_data_ts", None)  # 即時資料不帶快照時間戳
    gex["gex_profile"]["310.0"] = 8.0e7  # 實牆
    d["catalysts"] = []
    d["squeeze_eval"] = _squeeze(
        _positive_matrix(),
        status="ENTRY",
        tier=2,
        size_pct=3.0,
        stop=318.0,
        triggers=["D Green Dot"],
        reason="ok",
    )
    d["kelly_sizing"] = OptimizationResult(
        suggested_contracts=3, exposure_pct=4.0, warnings=[]
    )
    d["kelly_unit_weighted_delta"] = 28.4
    d["kelly_beta"] = 1.8
    d["uoa_age_seconds"] = 600.0
    d["rvol_15m"] = 1.4
    d["bar_15m_time"] = INTRADAY.replace(hour=10, minute=45, tzinfo=None)
    d["volume_15m"] = 100_000.0
    d["volume_15m_sma20"] = 80_000.0
    d.update(over)
    return d


def _exempt(**over: Any) -> dict[str, Any]:
    return _live_data(
        call_wall_reanchored_up=True,
        market_regime="NORMAL",
        macro_state=MacroState("A", 0.85),
        **over,
    )


# 1. 閘門 -------------------------------------------------------------------


def test_gate_momentum_blocks_priority_candidate() -> None:
    matrix = _positive_matrix(W=_tf(-3.2, "Red"), **{"3D": _tf(-1.1, "Red")})
    e = _render(_exempt(squeeze_eval=_squeeze(matrix)), INTRADAY, True)
    assert "⏸ 觀察名單" in e.description
    assert "#1 優先追蹤候選" not in _all(e)


def test_gate_nfp_within_window_blocks_priority_candidate() -> None:
    e = _render(_exempt(catalysts=[_event("非農就業人數", 40.0)]), INTRADAY, True)
    assert "⏸ 觀察名單" in e.description
    assert "非農" in e.description
    assert "#1 優先追蹤候選" not in _all(e)


def test_gate_all_clear_shows_data_driven_priority_basis() -> None:
    e = _render(_exempt(), INTRADAY, True)
    assert "🥇 優先追蹤（Skew 豁免＋大盤體制 A＋正 Gamma）" in e.description
    assert "#1" not in _all(e)
    assert "優先追蹤" not in _line(_all(e), "情緒結構:")


# 2. 動能 -------------------------------------------------------------------


def test_momentum_weakness_is_described_per_timeframe() -> None:
    e = _render(net_data())
    name = next(f.name for f in e.fields if "多時間框架動能" in (f.name or ""))
    assert "65m 減速、15m 轉負" in name
    assert "65m/15m 動能<0" not in _all(e)


# 3. GEX --------------------------------------------------------------------


def test_magnet_is_not_forced_to_callwall_and_putwall_accelerates() -> None:
    gex = _value(_render(net_data()), "GEX 結構與體制")
    assert "330.00" in _line(gex, "最大磁鐵")
    assert "釘住 $330.00" in _line(gex, "📌 體制結論")
    assert "上檔 $350.00 壓制突破" in _line(gex, "📌 體制結論")
    # 310 − 0.25×21.78 = 304.555
    assert "加速 $304.56" in _line(gex, "PutWall")


# 4／16. 到期分類 ------------------------------------------------------------


def test_christmas_week_expiry_is_not_monthly() -> None:
    text = _all(_render(net_data()))
    assert "月線 OpEx 12-18" in text
    assert "月線主力" not in text
    assert "12-24" not in _line(text, "📌 體制結論")


def test_expiry_classification_across_christmas() -> None:
    now = datetime(2026, 12, 18, 11, 0, tzinfo=ny_tz)
    d = net_data(
        month_max_pains=[
            {"expiry": "2026-12-24", "max_pain": 300.0},
            {"expiry": "2027-01-15", "max_pain": 295.0},
        ],
        max_pain_expiry="2026-12-24",
    )
    text = _all(_render(d, now, True))
    line = _line(text, "📌 體制結論")
    assert "12-24 週選痛點" in line
    assert "月線 OpEx 01-15" in line
    assert "月線主力" not in text


# 5. Kelly／擠壓 收合與展開 ----------------------------------------------------


def test_blocked_kelly_and_squeeze_collapse_to_one_line_each() -> None:
    risk = _value(_render(net_data()), "執行與風控")
    assert len([ln for ln in risk.splitlines() if "賣 Put (16Δ)" in ln]) == 1
    assert len([ln for ln in risk.splitlines() if "現貨擠壓" in ln]) == 1
    for gone in ("β=", "SPY 等值", "參考停損", "倉位減半", "IV比", "×1.4", "賣方前提"):
        assert gone not in risk, gone
    assert risk.splitlines()[-1].startswith("└─ 賣 Put")


def test_actionable_intraday_case_expands() -> None:
    e = _render(_live_data(), INTRADAY, True)
    risk = _value(e, "執行與風控")
    assert "⛔" not in risk
    for needle in ("每口: β=1.80", "賣方前提:", "結算窗—（未指定到期）", "參考停損"):
        assert needle in risk, needle
    assert "可進場 T2" in risk
    assert _field(e, "異常活動") is not None
    fold = _fold(e)
    for gone in ("15m 量比", "Vol PCR", "UOA"):
        assert gone not in fold, gone


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"catalysts": [_event("非農就業人數", 40.0)]},
    ],
    ids=["gate_clear", "gate_blocked_by_event"],
)
def test_sell_put_main_line_follows_global_verdict(over: dict[str, Any]) -> None:
    e = _render(_live_data(**over), INTRADAY, True)
    risk = _value(e, "執行與風控")
    line = _line(risk, "賣 Put (16Δ)")
    assert "賣方前提:" in risk
    assert "❌" not in _line(risk, "賣方前提:")
    if over:
        assert "⏸ 觀察名單" in e.description
        assert "賣 Put (16Δ): ⏸ 上限 3 口（全局判定：觀察名單｜名目≈" in line
        assert "βΔ佔資金 4.0%）" in line
        assert "賣 Put (16Δ): ✅" not in risk
    else:
        assert "⏸ 觀察名單" not in e.description
        assert "賣 Put (16Δ): ✅ 3 口（名目≈" in line
        assert "⏸ 上限" not in risk


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"catalysts": [_event("非農就業人數", 40.0)]},
    ],
    ids=["gate_clear", "gate_blocked_by_event"],
)
def test_squeeze_entry_line_follows_global_verdict(over: dict[str, Any]) -> None:
    e = _render(_live_data(**over), INTRADAY, True)
    risk = _value(e, "執行與風控")
    line = _line(risk, "現貨擠壓:")
    assert "參考停損" in risk
    if over:
        assert "⏸ 觀察名單" in e.description
        assert "現貨擠壓: ⏸ 進場訊號 T2 → 部位上限 3.0%" in line
        assert line.rstrip().endswith("（全局判定：觀察名單）")
        assert "🟢 可進場" not in risk
    else:
        assert "⏸ 觀察名單" not in e.description
        assert "現貨擠壓: 🟢 可進場 T2 → 建議部位 3.0%" in line
        assert "進場訊號" not in risk


def test_sell_put_failed_premise_overrides_blocked_gate() -> None:
    d = _live_data(catalysts=[_event("非農就業人數", 40.0)])
    d["gex_profile_data"]["gex_profile"]["310.0"] = -5.0e7  # 牆淨GEX❌
    e = _render(d, INTRADAY, True)
    assert "⏸ 觀察名單" in e.description
    line = _line(_all(e), "賣 Put (16Δ)")
    assert "賣 Put (16Δ): ⛔ 3 口" in line
    assert "⏸ 上限" not in line


# 6／7. 價差口徑 --------------------------------------------------------------


def test_max_pain_below_spot_is_negative_with_spot_denominator() -> None:
    assert "$295.00 (-11.28%)" in _all(_render(net_data()))


def test_all_percentages_use_quote_price_when_it_differs_from_gex_spot() -> None:
    d = net_data()
    d["quote"]["c"] = 334.50
    seen: list[float] = []
    real = pe.reconcile_breached_levels

    def spy(entries: Any, spot: float) -> Any:
        seen.append(spot)
        return real(entries, spot)

    with patch.object(pe, "reconcile_breached_levels", spy):
        e = _render(d, INTRADAY.replace(hour=16), False)
    text = _all(e)
    assert "前日 VWAP $333.49 (-0.30%)" in text
    assert "最大磁鐵 (-1.35%" in text  # (330 − 334.5) / 334.5
    assert "CallWall (+4.63%" in text
    assert "$295.00 (-11.81%)" in text  # 12-04（DTE 2）不列
    assert seen == [334.50]


def test_index_converted_spot_is_the_only_denominator() -> None:
    spot = 7404.2 / 10.0185373114133
    d = net_data(
        symbol="SPY",
        quote={"c": spot, "pc": spot, "t": int(NOW.timestamp())},
        session_vwap=737.0,
        month_max_pains=[{"expiry": "2026-12-11", "max_pain": 720.0}],
        gex_profile_data={
            "spot": 737.80,
            "net_gex": 5e8,
            "call_wall": 750.0,
            "put_wall": 725.0,
            "gex_profile": {"725.0": 5e7, "735.0": 2e7, "750.0": 9e7},
        },
        uoa=[],
    )
    text = _all(_render(d, flip=0.0))
    for target in (737.0, 750.0, 725.0, 720.0):
        assert f"{(target - spot) / spot * 100:+.2f}%" in text, target


# 8. 字數 --------------------------------------------------------------------


@pytest.mark.parametrize("live", [False, True])
def test_budget_and_no_silent_drop(live: bool) -> None:
    e = _render(_live_data(), INTRADAY, True) if live else _render(net_data())
    assert len(e.to_dict()["fields"]) == len(e.fields)
    total = len(e.title or "") + len(e.description or "") + len(e.footer.text or "")
    total += sum(len(f.name or "") + len(f.value or "") for f in e.fields)
    assert total <= 4000, total


# 9. MID 方向 ----------------------------------------------------------------


@pytest.mark.parametrize("note, expected", [(None, "⚖️ CROSS"), ("方向未定", "❔ 未定")])
def test_midpoint_flow_tag(note: Optional[str], expected: str) -> None:
    d = _live_data()
    d["uoa"][0]["action"] = "⚖️ MIDPOINT"
    if note:
        d["uoa"][0]["direction_note"] = note
    uoa = _value(_render(d, INTRADAY, True), "異常活動")
    assert expected in uoa


# 10. classified_spot ≠ 現價 --------------------------------------------------


def test_breach_is_rechecked_with_panel_spot() -> None:
    seen: list[float] = []
    real = pe.reconcile_breached_levels

    def spy(entries: Any, spot: float) -> Any:
        seen.append(spot)
        return real(entries, spot)

    def uoa_at(spot: float) -> str:
        d = _live_data()
        d["quote"]["c"] = spot
        d["uoa"][0]["intent"] = "賣方看守地板（貸方價差，定義風險承接）"
        with patch.object(pe, "reconcile_breached_levels", spy):
            return _value(_render(d, INTRADAY, True), "異常活動")

    below = uoa_at(329.00)
    above = uoa_at(332.50)
    assert seen == [329.00, 332.50]
    assert below != above
    assert "地板已破" in below
    assert "地板已破" not in above


# 11. DTE=0 ------------------------------------------------------------------


@pytest.mark.parametrize("now, intraday", [(INTRADAY, True), (AFTER_CLOSE, False)])
def test_dte0_uoa_row_renders(now: datetime, intraday: bool) -> None:
    d = _live_data()
    d["uoa"][0]["expiry"] = "2026-12-02"
    assert "2026-12-02" in _value(_render(d, now, intraday), "異常活動")


# 12. Flip=0 -----------------------------------------------------------------


def test_missing_flip_hides_flip_row_without_affecting_rest() -> None:
    with_flip = _render(net_data())
    no_flip = _render(net_data(), flip=0.0)
    gex = _value(no_flip, "GEX 結構與體制")
    assert "⚡" not in gex and "Flip" not in gex
    rows = [ln for ln in gex.splitlines() if "|" in ln]
    assert 6 <= len(rows) <= 8
    assert "📌 體制結論" in gex
    assert _line(_all(no_flip), "賣 Put") == _line(_all(with_flip), "賣 Put")


# 13. UOA 折疊對照 -------------------------------------------------------------


def test_uoa_fold_matrix() -> None:
    pre = _render(net_data())
    assert "UOA" in _fold(pre) and _field(pre, "異常活動") is None

    fresh = _render(net_data(uoa_age_seconds=600.0), INTRADAY, True)
    assert _field(fresh, "異常活動") is not None
    assert "UOA" not in _fold(fresh)

    stale = _render(net_data(uoa_age_seconds=7200.0), INTRADAY, True)
    assert _field(stale, "異常活動") is None
    assert "UOA (快取 2h)" in _fold(stale)


# 14. HVN 射程外 --------------------------------------------------------------


def test_far_hvn_is_folded() -> None:
    e = _render(net_data())
    assert "HVN" not in _line(_all(e), "關鍵錨點")
    assert "HVN/LVN (>15%遠)" in _fold(e)


# 15. 預期區間基準標註 ----------------------------------------------------------


def test_em_reference_label_previous_close() -> None:
    d = net_data(
        expected_move_context={"reference_price": 331.75, "reference_label": "前收"}
    )
    assert "基準 前日收盤價 $331.75" in _line(_all(_render(d)), "7日 1σ 區間")


def test_em_reference_label_premarket_price() -> None:
    d = net_data(
        expected_move_context={"reference_price": 334.0, "reference_label": "現價"}
    )
    assert "基準 盤前現價 $334.00" in _line(_all(_render(d)), "7日 1σ 區間")


# 17. 事件集合 parity ----------------------------------------------------------

_EVENT_NAMES = (
    "非農就業人數",
    "ISM 服務業 PMI",
    "CPI 年增率",
    "FOMC 利率決議",
    "核心 PCE 物價指數",
    "JOLTs 職位空缺",
    "密大消費者信心指數",
    "ADP 小非農就業",
)


def test_gate_and_sizing_count_the_same_events() -> None:
    cats: list[Any] = [
        _event(name, 10.0 * (i + 2)) for i, name in enumerate(_EVENT_NAMES)
    ]
    cats.append(
        SimpleNamespace(
            type="EARNINGS", date="2026-12-03", tte_hours=15.0, is_released=False
        )
    )
    for cat in cats:
        label = getattr(cat, "event", "財報")
        counted = nearest_event_tte_hours([cat]) is not None
        assert bool(key_events([cat])) == counted, label
    assert nearest_event_tte_hours(cats) == min(e.tte_hours for e in key_events(cats))


# 18. 動態推薦 ----------------------------------------------------------------


def _tsm_data() -> dict[str, Any]:
    return net_data(
        symbol="TSM",
        quote={"c": 374.84, "pc": 372.0, "t": int(NOW.timestamp())},
        atr_14=11.0,
        atr_1d=11.0,
        gex_profile_data={
            "spot": 374.84,
            "net_gex": 4e8,
            "call_wall": 380.0,
            "put_wall": 360.0,
            "gex_profile": {
                "360.0": 6e7,
                "370.0": 4e7,
                "375.0": 5e7,
                "380.0": 2.1e8,
                "390.0": 3e7,
            },
        },
        catalysts=[_event("CPI 年增率", 12.0)],
        squeeze_eval=_squeeze(_positive_matrix()),
        uoa=[],
    )


def _pltr_data() -> dict[str, Any]:
    return net_data(
        symbol="PLTR",
        quote={"c": 168.0, "pc": 171.0, "t": int(NOW.timestamp())},
        atr_14=8.0,
        atr_1d=8.0,
        gex_profile_data={
            "spot": 168.0,
            "net_gex": -3e8,
            "call_wall": 185.0,
            "put_wall": 160.0,
            "gex_profile": {
                "160.0": -9e7,
                "165.0": 2e7,
                "170.0": -4e7,
                "175.0": -2e7,
                "185.0": 3e7,
            },
        },
        catalysts=[],
        squeeze_eval=_squeeze(_positive_matrix(W=_tf(-1.0, "Red"))),
        uoa=[],
    )


def test_recommendations_follow_each_symbols_data() -> None:
    embeds = [
        _render(net_data()),
        _render(_tsm_data(), flip=0.0),
        _render(_pltr_data(), flip=0.0),
    ]
    magnets = [_line(_all(e), "最大磁鐵") for e in embeds]
    pins = [_line(_all(e), "📌 體制結論") for e in embeds]
    gates = [e.description for e in embeds]
    for values in (magnets, pins, gates):
        assert len(set(values)) == 3, values
    assert "380.00" in magnets[1]
    assert "165.00" in magnets[2]


def test_changing_the_largest_gex_strike_moves_the_pin() -> None:
    d = net_data()
    prof = d["gex_profile_data"]["gex_profile"]
    prof["335.0"], prof["330.0"] = NET_PROFILE[330.0], NET_PROFILE[335.0]
    text = _all(_render(d))
    assert "釘住 $335.00" in _line(text, "📌 體制結論")
    assert "335.00" in _line(text, "最大磁鐵")


def test_missing_daily_atr_yields_no_pin_recommendation() -> None:
    d = net_data()
    del d["atr_14"], d["atr_1d"]
    e = _render(d)
    assert "最大磁鐵" not in _all(e)
    assert "釘住 $" not in _all(e)
    assert "釘住目標 (ATR₁D 缺)" in _fold(e)


# 19. 非 Golden 資料 -----------------------------------------------------------


def test_nearby_hvn_inside_expected_range_is_shown() -> None:
    d = net_data(volume_profile={"hvn": 305.9, "lvn": 251.9})  # −8.0%
    assert "HVN $305.90 (-8.00%)" in _line(_all(_render(d)), "關鍵錨點")


@pytest.mark.parametrize("tte, blocked", [(80.0, False), (40.0, True)])
def test_event_window_boundary(tte: float, blocked: bool) -> None:
    e = _render(_live_data(catalysts=[_event("非農就業人數", tte)]), INTRADAY, True)
    assert ("阻擋" in e.description) is blocked, e.description


def test_heatmap_follows_algorithm_on_snapshot_values() -> None:
    d = net_data()
    prof = d["gex_profile_data"]["gex_profile"]
    prof["345.0"], prof["327.5"] = 6.04e7, 7.67e7
    gex = _value(_render(d), "GEX 結構與體制")
    strikes = [
        float(m.group(1))
        for ln in gex.splitlines()
        if (m := re.search(r"(\d+\.\d{2}) \|", ln))
    ]
    assert 6 <= len(strikes) <= 8
    assert strikes == sorted(strikes, reverse=True)
    assert {350.0, 330.0, 310.0, 332.5} <= set(strikes)
    assert set(strikes) <= {float(k) for k in prof} | {332.5}


# 20. 結構背離與缺資料 ----------------------------------------------------------


def _sentiment(d: dict[str, Any]) -> str:
    return _line(_all(_render(d)), "情緒結構:")


@pytest.mark.parametrize("ivr, flagged", [(10.0, True), (20.0, False)])
def test_price_drop_with_suppressed_iv_is_divergence(ivr: float, flagged: bool) -> None:
    d = net_data(iv_rank=ivr, skew_percentile=40.0, pcr={"volume_pcr": 0.9})
    d["quote"] = {**d["quote"], "pc": 350.0, "dp": -5.0}
    assert ("⚠️ 結構背離" in _sentiment(d)) is flagged
    assert "背離未判定" not in _sentiment(d)


@pytest.mark.parametrize(
    "over",
    [
        {"skew_percentile": None},
        {"pcr": {"oi_pcr": 0.82}},
        {"pcr": {"volume_pcr": 0.0}},
    ],
)
def test_missing_inputs_say_divergence_not_evaluated(over: dict[str, Any]) -> None:
    line = _sentiment(net_data(**over))
    assert "背離未判定" in line
    assert "⚠️ 結構背離" not in line


# 21. 事件加載係數與引擎一致 -----------------------------------------------------


@pytest.mark.asyncio
async def test_display_event_loading_factor_matches_engine() -> None:
    """顯示端以 _EVENT_LOADING_FACTOR 還原 IV；引擎改係數時此測試必須失敗。"""
    import pandas as pd

    from market_analysis.sentiment.iv_metrics import fetch_and_calculate_iv_metrics

    history = pd.DataFrame(
        {"Close": [100.0 + (i % 5) for i in range(60)], "HV_20": [0.5] * 60}
    )

    async def run(earnings: Optional[dict[str, Any]]) -> Any:
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = []
        conn.cursor.return_value.fetchone.return_value = None
        base = "market_analysis.sentiment.iv_metrics"
        with (
            patch(
                "services.market_data_service.get_quote",
                new=AsyncMock(return_value={"c": 100.0, "h": 100.0, "l": 100.0}),
            ),
            patch(f"{base}.is_market_open", return_value=False),
            patch("database.connection.get_read_connection", return_value=conn),
            patch(f"{base}.save_historical_iv", new=AsyncMock()),
            patch(
                f"{base}._calculate_straddle_implied_em",
                new=AsyncMock(return_value=0.0),
            ),
            patch(
                f"{base}._calculate_iv_term_structure",
                new=AsyncMock(return_value=(None, None)),
            ),
            patch("database.calendar_cache.get_cached_earnings", return_value=earnings),
            patch("database.calendar_cache.get_macro_events_between", return_value=[]),
            patch(
                "services.market_data_service.get_all_option_expiries",
                new=AsyncMock(return_value=["2099-01-16"]),
            ),
            patch(
                "services.market_data_service.get_history_df",
                new=AsyncMock(return_value=history),
            ),
        ):
            return await fetch_and_calculate_iv_metrics("NET", force_refresh=True)

    plain = await run(None)
    soon = (datetime.now().date() + timedelta(days=3)).isoformat()
    loaded = await run({"earnings_date": soon})
    assert loaded.event_loading_applied and not plain.event_loading_applied
    assert loaded.current_iv / plain.current_iv == pytest.approx(
        pe._EVENT_LOADING_FACTOR
    )


# 22. 收合行的硬警告 -------------------------------------------------------------


def test_collapsed_kelly_with_contracts_keeps_hard_warnings() -> None:
    d = _live_data(
        kelly_sizing=OptimizationResult(
            suggested_contracts=3,
            exposure_pct=4.0,
            warnings=["持倉讀取失敗：無擔保上限", "單一標的集中度偏高"],
        )
    )
    d["gex_profile_data"]["gex_profile"]["310.0"] = -5.0e7  # 牆淨GEX❌
    line = _line(_all(_render(d, INTRADAY, True)), "賣 Put (16Δ)")
    assert "⛔ 3 口" in line
    assert "持倉讀取失敗：無擔保上限" in line
    assert "集中度" not in line


# 23. EM 缺失 ------------------------------------------------------------------


@pytest.mark.parametrize("em", [None, 0.0, -1.0])
def test_missing_expected_move_is_folded(em: Optional[float]) -> None:
    d = net_data()
    d["iv_data"].expected_move_weekly = em
    e = _render(d)
    assert "市場 IV:" in _all(e)
    assert "7日 1σ 區間:" not in _all(e)
    assert "7日 1σ 區間" in _fold(e)


# 24. 缺 quote 的基準價 ----------------------------------------------------------


def test_without_quote_the_denominator_is_labelled_previous_close() -> None:
    text = _all(_render(net_data(quote={})))
    assert "前日收盤價: $331.75（暫無即時報價）" in text
    assert "現價: --" not in text
    assert f"({(333.49 - 331.75) / 331.75 * 100:+.2f}%)" in _line(text, "VWAP")


@pytest.mark.parametrize(
    "now, intraday, label",
    [
        (NOW, False, "前日收盤價"),
        (INTRADAY, True, "日線最新價"),
        (AFTER_CLOSE, False, "日線收盤價"),
    ],
)
def test_no_quote_label_follows_session(
    now: datetime, intraday: bool, label: str
) -> None:
    text = _all(_render(net_data(quote={}), now, intraday))
    assert f"{label}: $331.75（暫無即時報價）" in text


def test_without_any_price_shows_dash() -> None:
    d = net_data(quote={}, price=None, gex_profile_data={})
    assert "現價: --（暫無即時報價）" in _all(_render(d))


# 25. 流動性 --------------------------------------------------------------------


@pytest.mark.parametrize("ratio, shown", [(18.25, True), (15.0, False)])
def test_wide_spread_line(ratio: float, shown: bool) -> None:
    text = _all(_render(net_data(spread_ratio=ratio)))
    assert ("流動性: ⚠️ 點差 18.2%" in text) is shown
    assert ("流動性:" in text) is shown


# 26. TSLA / CRWD 全局閘門覆寫 ----------------------------------------------------


def test_tsla_negative_gamma_and_intraday_overrides_block_x_panel() -> None:
    d = _live_data(
        symbol="TSLA",
        price=360.32,
        quote={"c": 360.32, "pc": 365.0, "dp": -1.28, "t": int(INTRADAY.timestamp())},
        session_vwap=362.79,
        session_vwap_date=INTRADAY.date(),
        call_wall_reanchored_up=True,
        market_regime="NORMAL",
        psq_result={
            "is_squeezing": True,
            "momentum": 10.0,
            "squeeze_level": "Mid",
            "direction": "Long",
            "vix_momentum_label": "NORMAL",
        },
        gex_profile_data={
            "spot": 360.32,
            "net_gex": -42_100_000.0,
            "call_wall": 400.0,
            "put_wall": 350.0,
            "expiry": "2026-12-04",
            "_is_stale_cache": False,
            "gex_profile": {
                "350.0": -1.5e7,
                "360.0": -2.0e7,
                "400.0": 1.0e7,
                "412.5": 2.5e7,
            },
        },
        squeeze_eval=_squeeze(
            _positive_matrix(**{"15m": _tf(-7.65, "Red")}),
            status="ENTRY",
            tier=2,
            size_pct=1.5,
            stop=350.0,
            triggers=["D Green Dot"],
            reason="ok",
        ),
        uoa=[
            {
                "expiry": "2026-12-18",
                "strike": 360.0,
                "type": "PUT",
                "volume": 13234,
                "oi": 2000,
                "ratio": 6.62,
                "ratio_str": "6.62x",
                "trade_type": "SWEEP",
                "trade_type_inferred": True,
                "action": "🟢 買入開倉 (BTO - Ask)",
                "trade_price": 8.5,
                "bid_price": 8.4,
                "ask_price": 8.6,
                "intent": "🚨 大單買進看跌保護",
                "classified_spot": 360.32,
                "level_breached": False,
            }
        ],
    )
    e = _render(d, INTRADAY, True, flip=412.50)
    desc = e.description or ""
    full = _all(e)
    assert "⏸ 觀察名單" in desc
    assert "負 Gamma（嚴禁右側追多，僅限第 0 段探針左側試單）" in desc
    assert "15m 動能轉負" in desc
    assert "現價低於 VWAP（待尾盤站回 VWAP 評估）" in desc
    assert "大額 Put BTO 賣壓" in desc
    assert "✅ 追蹤名單" not in desc
    assert "🥇 優先追蹤" not in desc
    assert "🟢 可進場" not in full
    assert "⏸ 進場訊號" in full


def test_crwd_wide_stop_stage1_vetoed_overrides_x_panel() -> None:
    from market_analysis.squeeze_entry.resistance import ResistanceContext
    from market_analysis.squeeze_entry.rules import (
        STATUS_VETOED,
        evaluate_squeeze_entry,
    )
    from market_analysis.squeeze_entry.timeframes import TimeframeState

    def _state(
        tf: str,
        mv: float,
        color: str,
        *,
        sq: bool = True,
        low: Optional[float] = None,
        sma: float = 250.0,
    ) -> TimeframeState:
        return TimeframeState(
            timeframe=tf,
            squeeze_level="Mid" if sq else "Release",
            is_squeezing=sq,
            momentum_value=mv,
            momentum_color=color,
            green_dot=False,
            green_dot_bars_ago=None,
            turbo=False,
            squeeze_range_low=low,
            sma_20=sma,
            last_close=255.44,
            bar_ts="2026-12-01",
        )

    matrix = {
        "W": _state("W", 5.0, "LightBlue", sq=True),
        "3D": _state("3D", 4.0, "LightBlue", sq=True),
        "D": _state("D", 12.0, "LightBlue", sq=True, low=191.55, sma=195.0),
        "65m": _state("65m", 2.0, "LightBlue", sq=False),
        "15m": _state("15m", 1.0, "LightBlue", sq=False),
        "5m": _state("5m", 0.5, "LightBlue", sq=False),
    }
    res = ResistanceContext(
        atr_1d=10.0, overhead=None, is_approaching=False, broken=None
    )
    sq_res = evaluate_squeeze_entry(matrix, res, spot=255.44)
    assert sq_res.status == STATUS_VETOED
    assert sq_res.stop == 186.55

    d = _live_data(
        symbol="CRWD",
        price=255.44,
        quote={"c": 255.44, "pc": 254.0, "dp": 0.57, "t": int(INTRADAY.timestamp())},
        session_vwap=254.0,
        session_vwap_date=INTRADAY.date(),
        gex_profile_data={
            "spot": 255.44,
            "net_gex": 5_000_000.0,
            "call_wall": 270.0,
            "put_wall": 240.0,
            "expiry": "2026-12-04",
            "_is_stale_cache": False,
            "gex_profile": {
                "240.0": 2.0e7,
                "255.0": 3.0e7,
                "270.0": 4.0e7,
            },
        },
        squeeze_eval=SimpleNamespace(matrix=matrix, result=sq_res),
    )
    e = _render(d, INTRADAY, True, flip=230.0)
    desc = e.description or ""
    full = _all(e)
    assert "⏸ 觀察名單" in desc
    assert "停損過寬 27.0% > 8.0%" in desc
    assert "✅ 追蹤名單" not in desc
    assert "🟢 可進場" not in full
    assert "現貨擠壓: ⛔ 否決" in full
