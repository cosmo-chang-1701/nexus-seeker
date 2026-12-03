"""/x 全局追蹤閘門單元測試。"""

from types import SimpleNamespace as N
from typing import Any, Optional

from cogs.embed_builders._x_track_gate import (
    KeyEvent,
    TrackGateInput,
    evaluate_track_gate,
    events_within,
    format_event_warnings,
    key_events,
    main_layout_events,
)


def _m(w: float, d3: float, d: float = 10.0) -> dict[str, Any]:
    return {
        "W": N(momentum_value=w, momentum_color="x"),
        "3D": N(momentum_value=d3, momentum_color="x"),
        "D": N(momentum_value=d, momentum_color="x"),
    }


def _inp(**kw: Any) -> TrackGateInput:
    base: dict[str, Any] = dict(
        matrix=_m(10.0, 10.0),
        squeeze_reason=None,
        catalysts=[],
        gex_stale=False,
        iv_source="LIVE_IV",
        iv_rank=45.0,
        iv_history_count=60,
        iv_history_required=60,
        volume_pcr=0.7,
        priority_basis=None,
    )
    base.update(kw)
    return TrackGateInput(**base)


def _ev(name: str, tte: float) -> Any:
    return N(event=name, tte_hours=tte)


BASIS = "Skew 豁免＋大盤 NORMAL＋正 Gamma"


def test_momentum_negative_blocks_priority() -> None:
    v = evaluate_track_gate(_inp(matrix=_m(-1.0, -2.0), priority_basis=BASIS))
    assert v.blocked and v.label == "⏸ 觀察名單"
    assert "#1" not in v.line()
    assert v.momentum_reason == "W/3D 動能轉弱"


def test_single_timeframe_weak() -> None:
    assert (
        evaluate_track_gate(_inp(matrix=_m(-1.0, 2.0))).momentum_reason == "W 動能轉弱"
    )
    assert (
        evaluate_track_gate(_inp(matrix=_m(1.0, -2.0))).momentum_reason == "3D 動能轉弱"
    )


def test_missing_timeframes_not_weak() -> None:
    v = evaluate_track_gate(_inp(matrix={"D": N(momentum_value=-5.0)}))
    assert not v.blocked
    assert evaluate_track_gate(_inp(matrix=None)).momentum_reason is None


def test_bull_premise_reason() -> None:
    v = evaluate_track_gate(_inp(squeeze_reason="⏸️ 多頭前提不成立：x"))
    assert v.blocked and v.momentum_reason == "現貨多頭前提不成立"


def test_event_blocks_with_positive_momentum() -> None:
    v = evaluate_track_gate(
        _inp(catalysts=[_ev("非農就業人數", 40.0)], priority_basis=BASIS)
    )
    assert v.blocked
    assert "非農 1.7d" in v.line()
    assert "#1" not in v.line()


def test_priority_label_follows_basis() -> None:
    a = evaluate_track_gate(_inp(priority_basis="A"))
    b = evaluate_track_gate(_inp(priority_basis="B"))
    assert a.label == "🥇 優先追蹤（A）"
    assert a.line() == "🚦 判定: 🥇 優先追蹤（A）"
    assert b.label == "🥇 優先追蹤（B）"
    none = evaluate_track_gate(_inp(priority_basis=None))
    assert none.label == "✅ 追蹤名單"
    assert none.line() == "🚦 判定: ✅ 追蹤名單"
    for v in (a, b, none):
        assert "#1" not in v.label and "#1" not in v.line()


def test_golden_line() -> None:
    cats = [
        _ev("ISM 服務業 PMI", 29.35),
        _ev("非農就業人數", 51.85),
        _ev("失業率", 51.85),
        _ev("密大消費者信心", 53.35),
    ]
    v = evaluate_track_gate(
        _inp(
            matrix=_m(-0.57, -28.11, 30.06),
            catalysts=cats,
            gex_stale=True,
            priority_basis=BASIS,
        )
    )
    assert v.line() == (
        "🚦 判定: ⏸ 觀察名單（阻擋：W/3D 動能轉弱｜ISM 1.2d／非農 2.2d｜期權快取）"
    )


def test_three_fixtures_vary_with_data() -> None:
    f1 = evaluate_track_gate(
        _inp(matrix=_m(-1.0, 2.0), catalysts=[_ev("CPI", 10.0)], gex_stale=True)
    )
    f2 = evaluate_track_gate(
        _inp(matrix=_m(3.0, -2.0), catalysts=[_ev("PCE", 30.0)], iv_source="HV_PROXY")
    )
    f3 = evaluate_track_gate(
        _inp(catalysts=[_ev("CPI", 61.0)], volume_pcr=None, priority_basis="X")
    )
    assert f1.line() == "🚦 判定: ⏸ 觀察名單（阻擋：W 動能轉弱｜CPI 0.4d｜期權快取）"
    assert f2.line() == "🚦 判定: ⏸ 觀察名單（阻擋：3D 動能轉弱｜PCE 1.2d｜期權快取）"
    assert f3.line() == "🚦 判定: ⏸ 觀察名單（阻擋：關鍵欄位缺失（Vol PCR））"


def test_fomc_real_names_block() -> None:
    for name in ("聯準會利率決策", "Fed Interest Rate Decision", "聯邦基金利率"):
        assert key_events([_ev(name, 30.0)]) == [KeyEvent("FOMC", 30.0)]
        assert evaluate_track_gate(_inp(catalysts=[_ev(name, 30.0)])).blocked


def test_fomc_minutes_excluded() -> None:
    assert key_events([_ev("FOMC 會議紀要", 30.0), _ev("FOMC Minutes", 5.0)]) == []


def test_nfp_70h_not_blocking_but_in_main_layout() -> None:
    cats = [_ev("非農就業人數", 70.0)]
    assert not evaluate_track_gate(_inp(catalysts=cats)).blocked
    assert [e.name for e in main_layout_events(cats)] == ["非農"]
    assert main_layout_events([_ev("非農就業人數", 73.0)]) == []


def test_past_released_and_minor_events_ignored() -> None:
    cats = [
        _ev("非農就業人數", -1.0),
        N(type="EARNINGS", date="2026-12-03", tte_hours=10.0, is_released=True),
        _ev("ADP 就業人數 (小非農)", 5.0),
        _ev("JOLTs 職位空缺", 5.0),
    ]
    assert key_events(cats) == []
    assert not evaluate_track_gate(_inp(catalysts=cats)).blocked


def test_earnings_and_english_names() -> None:
    cats = [
        N(type="EARNINGS", date="2026-12-03", tte_hours=20.0, is_released=False),
        N(date="2026-12-03", tte_hours=30.0),
        _ev("Nonfarm Payrolls", 40.0),
        _ev("ADP Employment", 3.0),
        _ev("FOMC 利率決議", 50.0),
        _ev("Core PCE", 55.0),
    ]
    assert [(e.name, e.tte_hours) for e in key_events(cats)] == [
        ("財報", 20.0),
        ("非農", 40.0),
        ("FOMC", 50.0),
        ("PCE", 55.0),
    ]


def test_ivr_accumulation_not_blocking() -> None:
    v = evaluate_track_gate(
        _inp(iv_rank=None, iv_history_count=37, iv_history_required=60)
    )
    assert not v.blocked


def test_ivr_missing_without_history_blocks() -> None:
    v = evaluate_track_gate(_inp(iv_rank=None, iv_history_count=0))
    assert v.reasons == ("關鍵欄位缺失（IVR）",)


def test_missing_both_fields() -> None:
    v = evaluate_track_gate(_inp(iv_rank=None, iv_history_count=0, volume_pcr=None))
    assert v.reasons == ("關鍵欄位缺失（IVR／Vol PCR）",)
    v2 = evaluate_track_gate(_inp(volume_pcr=None))
    assert v2.reasons == ("關鍵欄位缺失（Vol PCR）",)


def test_stale_iv_source_variants() -> None:
    for src in ("STORED_IV", "HV_PROXY", "UNAVAILABLE", None):
        assert evaluate_track_gate(_inp(iv_source=src)).reasons == ("期權快取",)


def test_format_and_dedupe() -> None:
    cats = [
        _ev("非農就業人數", 52.8),
        _ev("ISM 服務業 PMI", 28.8),
        _ev("非農就業人數", 60.0),
    ]
    evs = key_events(cats)
    assert format_event_warnings(evs) == "ISM (1.2d)、非農 (2.2d)"
    assert format_event_warnings([]) == ""
    assert [e.name for e in evs] == ["ISM", "非農"]
    assert events_within(cats, 30.0) == [KeyEvent("ISM", 28.8)]


def test_none_catalysts() -> None:
    opt: Optional[list[Any]] = None
    assert key_events(opt) == []
