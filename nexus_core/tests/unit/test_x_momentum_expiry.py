"""月線 OpEx 判定與 /x 動能文案（Golden）測試。"""

from __future__ import annotations

import re
from datetime import date, datetime
from types import SimpleNamespace as N
from zoneinfo import ZoneInfo

from cogs.embed_builders._x_momentum import (
    render_momentum_field_name,
    render_momentum_rows,
    short_term_weakness,
)
from market_analysis.option_expiry_calendar import (
    classify_expiry,
    is_monthly_opex,
    monthly_opex_date,
    nearest_weekly_and_monthly,
    pain_label,
)
from market_analysis.squeeze_entry.timeframes import AnnotatedPsqMatrix

NY = ZoneInfo("America/New_York")


def _mp(*pairs: tuple[str, float | None]) -> list[dict[str, object]]:
    return [{"expiry": e, "max_pain": p} for e, p in pairs]


def test_classify_and_monthly_dates() -> None:
    assert classify_expiry("2026-12-18") == "月線 OpEx"
    assert classify_expiry("2026-12-24") == "週選"
    assert monthly_opex_date(2026, 12) == date(2026, 12, 18)
    assert monthly_opex_date(2025, 4) == date(2025, 4, 17)
    assert is_monthly_opex("garbage") is False


def test_nearest_a_dec_2() -> None:
    now = datetime(2026, 12, 2, 4, 39, tzinfo=NY)
    data = _mp(
        ("2026-12-04", 310),
        ("2026-12-11", 295),
        ("2026-12-18", 295),
        ("2026-12-24", 300),
        ("2026-12-31", 300),
    )
    w, m = nearest_weekly_and_monthly(data, now)
    assert w is not None and w["expiry"] == "2026-12-04"
    assert m is not None and m["expiry"] == "2026-12-18"


def test_nearest_b_dec_21_holiday_shift() -> None:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=NY)
    data = _mp(
        ("2026-12-18", 295),
        ("2026-12-24", 300),
        ("2026-12-31", 300),
        ("2027-01-15", 305),
    )
    w, m = nearest_weekly_and_monthly(data, now)
    assert w is not None and w["expiry"] == "2026-12-24"
    assert m is not None and m["expiry"] == "2027-01-15"


def test_nearest_c_empty_or_expired() -> None:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=NY)
    assert nearest_weekly_and_monthly([], now) == (None, None)
    assert nearest_weekly_and_monthly(_mp(("2026-12-04", 310)), now) == (None, None)
    assert nearest_weekly_and_monthly(None, now) == (None, None)


def test_nearest_skips_settled_and_bad_pain() -> None:
    now = datetime(2026, 12, 4, 16, 30, tzinfo=NY)
    data = _mp(("2026-12-04", 310), ("2026-12-11", None), ("2026-12-18", 0))
    assert nearest_weekly_and_monthly(data, now) == (None, None)
    now2 = datetime(2026, 12, 4, 10, 0, tzinfo=NY)
    w, _ = nearest_weekly_and_monthly(data, now2)
    assert w is not None and w["expiry"] == "2026-12-04"


def test_pain_label() -> None:
    assert pain_label({"expiry": "2026-12-04"}) == "週五痛點"
    assert pain_label({"expiry": "2026-12-24"}) == "12-24 週選痛點"
    assert pain_label({"expiry": "2026-12-18"}) == "月線 OpEx 12-18"


def _st(sq: str, color: str, mv: float, ts: str) -> N:
    return N(
        squeeze_level=sq,
        momentum_color=color,
        momentum_value=mv,
        bar_ts=ts,
        green_dot=False,
        green_dot_bars_ago=None,
        turbo=False,
        preview_squeeze_level=None,
    )


def _golden_matrix() -> dict[str, N]:
    return {
        "W": _st("Normal", "Red", -0.57, "2026-11-27"),
        "3D": _st("Release", "Red", -28.11, "2026-11-27"),
        "D": _st("Release", "LightBlue", 30.06, "2026-12-01"),
        "65m": _st("Release", "DarkBlue", 40.01, "2026-12-01 14:55"),
        "15m": _st("Mid", "Red", -0.71, "2026-12-01 15:45"),
        "5m": _st("Normal", "Red", -0.02, "2026-12-01 15:55"),
    }


def test_weakness_text() -> None:
    w = short_term_weakness(_golden_matrix())
    assert w == "⚠️ 短線轉弱：65m 減速、15m 轉負"
    assert "65m/15m 動能<0" not in str(w)
    ok = {
        "65m": _st("Normal", "LightBlue", 1.0, "x"),
        "15m": _st("Normal", "LightBlue", 2.0, "x"),
    }
    assert short_term_weakness(ok) is None
    assert short_term_weakness(None) is None
    gold = {"15m": _st("Normal", "Golden", -0.3, "x")}
    assert short_term_weakness(gold) == "⚠️ 短線轉弱：15m 轉負"


def test_golden_field_name_and_rows() -> None:
    m = _golden_matrix()
    name = render_momentum_field_name(52.35, short_term_weakness(m))
    assert name == "🌊 多時間框架動能 (週線 RSI 52.35｜⚠️ 短線轉弱：65m 減速、15m 轉負)"
    assert render_momentum_field_name(None, None) == "🌊 多時間框架動能"
    assert (
        render_momentum_field_name(52.35, None) == "🌊 多時間框架動能 (週線 RSI 52.35)"
    )
    rows = [re.sub(r"\s+", " ", r).strip() for r in render_momentum_rows(m)]
    assert len(rows) == 6
    assert rows[0] == "├─ W │ 🟡 一般 │ ▼ 紅 -0.57 │ 11-27"
    assert rows[3] == "├─ 65m │ ⚪ 解除 │ ▽ 深藍 +40.01 │ 14:55"
    assert rows[5] == "└─ 5m │ 🟡 一般 │ ▼ 紅 -0.02 │ 15:55"


def test_rows_edge_cases() -> None:
    assert render_momentum_rows(None) == []
    assert render_momentum_rows({}) == []
    m = _golden_matrix()
    del m["3D"]
    m["D"].green_dot = True
    m["D"].green_dot_bars_ago = 2
    m["5m"].turbo = True
    m["15m"].preview_squeeze_level = "High"
    rows = [
        re.sub(r"\s+", " ", r).strip() for r in render_momentum_rows(m, d_bar_live=True)
    ]
    assert rows[1] == "├─ 3D │ —（資料不足）"
    assert rows[2].endswith("12-01（盤中成型中） │ GD 2 根前")
    assert rows[4].endswith("15:45（成型中:🔴 高）")
    assert rows[5].endswith("│ Turbo")


def test_rows_all_empty_annotated_matrix_shows_reasons() -> None:
    reasons = {tf: "缺資料" for tf in ("W", "3D", "D", "65m", "15m")}
    rows = render_momentum_rows(AnnotatedPsqMatrix({}, reasons))
    assert len(rows) == 6
    assert all("缺資料" in r for r in rows[:5])
    assert render_momentum_rows(AnnotatedPsqMatrix({}, {})) == []
    assert render_momentum_rows({}) == []
    assert render_momentum_rows(None) == []


def test_rows_show_missing_reason() -> None:
    golden_w = render_momentum_rows(_golden_matrix())[0]
    m = AnnotatedPsqMatrix(
        _golden_matrix(),  # type: ignore[arg-type]
        {"W": "K 棒不足 26/40", "65m": "抓取失敗"},
    )
    for tf in ("W", "3D", "65m"):
        del m[tf]
    rows = render_momentum_rows(m)
    flat = [re.sub(r"\s+", " ", r).strip() for r in rows]

    assert flat[0] == "├─ W │ —（K 棒不足 26/40）"
    assert flat[1] == "├─ 3D │ —（資料不足）"
    assert flat[3] == "├─ 65m │ —（抓取失敗）"
    assert all(len(rows[i]) < len(golden_w) for i in (0, 1, 3))
