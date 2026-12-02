"""gex_pin_structure／_x_gex_render 單元測試（純呈現 leaf）。"""

from __future__ import annotations

import re
from typing import Optional

from cogs.embed_builders._x_gex_render import (
    render_gex_field_name,
    render_gex_rows,
    render_regime_conclusion,
)
from market_analysis.gex_pin_structure import (
    find_pin_magnet,
    fmt_signed_pct,
    level_line,
    putwall_acceleration_line,
    select_heatmap_strikes,
    signed_pct,
    spot_strike,
    support_failure_line,
)

_ANSI = re.compile(r"\u001b\[[0-9;]*m")

NET_PROFILE: dict[float, float] = {
    350.0: 1.46e8,
    345.0: 2.0e7,
    340.0: 1.29e8,
    337.5: 9.3e6,
    335.0: 9.92e7,
    332.5: 2.2e7,
    330.0: 2.4e8,
    327.5: 3.0e7,
    325.0: 5.05e7,
    322.5: 1.1e7,
    320.0: -2.5e6,
    317.5: -2.5e6,
    312.5: 8.7e6,
    310.0: -2.11e7,
    300.0: -2.7e7,
}
# TSM 風格：不同現價與分布
TSM_PROFILE: dict[float, float] = {
    400.0: 3.0e7,
    390.0: 8.0e7,
    380.0: 1.5e8,
    375.0: 6.0e7,
    370.0: 2.0e7,
    360.0: -4.0e7,
    350.0: -9.0e7,
}
# PLTR 風格：帶內全為負
PLTR_PROFILE: dict[float, float] = {
    90.0: -3.0e7,
    85.0: -5.0e7,
    80.0: -2.0e7,
    75.0: 4.0e6,
    70.0: 1.0e7,
}


def _norm(line: str) -> str:
    return re.sub(r"\s+", " ", _ANSI.sub("", line)).strip()


def _rows(
    profile: dict[float, float] = NET_PROFILE, spot: float = 332.5, **kw: object
) -> list[str]:
    args: dict[str, object] = dict(
        call_wall=350.0,
        call_wall_kind="",
        call_wall_hug=False,
        put_wall=310.0,
        put_wall_kind="助跌",
        magnet=330.0,
        flip=320.0,
        flip_noise=True,
        flip_filtered=312.5,
        atr_15m=2.26,
        atr_1d=21.78,
    )
    args.update(kw)
    return render_gex_rows(profile, spot, **args)  # type: ignore[arg-type]  # kwargs 以 dict[str, object] 組裝，測試用


# ── 基本函式 ──────────────────────────────────────────────


def test_signed_pct_and_format() -> None:
    assert fmt_signed_pct(signed_pct(350.0, 332.5)) == "+5.26%"
    assert fmt_signed_pct(signed_pct(310.0, 332.5)) == "-6.77%"
    assert fmt_signed_pct(0.0) == "+0.00%"
    assert fmt_signed_pct(None) == "—"
    assert signed_pct(1.0, 0.0) is None
    assert signed_pct(1.0, -5.0) is None
    assert signed_pct(1.0, float("nan")) is None


def test_pin_magnet_not_call_wall() -> None:
    assert find_pin_magnet(NET_PROFILE, 332.5, 21.78) == 330.0


def test_lines_formulas() -> None:
    assert f"{putwall_acceleration_line(310.0, 21.78):.2f}" == "304.56"
    assert f"{support_failure_line(330.0, 2.26):.2f}" == "328.87"
    assert support_failure_line(330.0, None) is None
    assert support_failure_line(330.0, 0.0) is None
    assert putwall_acceleration_line(310.0, None) is None
    assert putwall_acceleration_line(310.0, 0.01) is None  # 佔位值


def test_level_line_rules() -> None:
    ln = level_line(330.0, 2.4e8, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=False)
    assert ln is not None and ln.kind == "失效" and f"{ln.price:.2f}" == "328.87"
    pw = level_line(310.0, -2.11e7, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=True)
    assert pw is not None and pw.kind == "加速" and f"{pw.price:.2f}" == "304.56"
    # 正 GEX 支撐距離 >= 2% 不印失效線
    assert (
        level_line(320.0, 1e7, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=False)
        is None
    )
    # 負 PutWall 距離 <= 3% 不印加速線
    assert (
        level_line(327.5, -1e7, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=True)
        is None
    )
    # 非 PutWall 的負 GEX 不印加速線
    assert (
        level_line(310.0, -1e7, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=False)
        is None
    )
    # ATR₁₅ₘ 無效 → 無失效線
    assert (
        level_line(330.0, 2.4e8, 332.5, atr_15m=None, atr_1d=21.78, is_put_wall=False)
        is None
    )
    assert (
        level_line(330.0, None, 332.5, atr_15m=2.26, atr_1d=21.78, is_put_wall=False)
        is None
    )


# ── 動態推薦（D22）────────────────────────────────────────


def test_magnet_changes_with_input() -> None:
    q = dict(NET_PROFILE)
    q[330.0] = 1.0e7
    q[335.0] = 2.4e8
    assert find_pin_magnet(NET_PROFILE, 332.5, 21.78) == 330.0
    assert find_pin_magnet(q, 332.5, 21.78) == 335.0


def test_magnet_none_when_no_positive_in_band() -> None:
    neg = {k: -abs(v) for k, v in NET_PROFILE.items()}
    assert find_pin_magnet(neg, 332.5, 21.78) is None


def test_magnet_none_without_valid_atr_no_fallback_band() -> None:
    for bad in (None, 0.0, float("nan"), -1.0, 0.01):
        assert find_pin_magnet(NET_PROFILE, 332.5, bad) is None


def test_magnet_band_inclusive_and_distinct_datasets() -> None:
    assert find_pin_magnet({340.0: 1e7, 350.0: 9e7}, 345.0, 5.0) == 350.0
    assert find_pin_magnet({340.0: 1e7, 350.0: 9e7}, 345.0, 4.99) is None
    assert find_pin_magnet(TSM_PROFILE, 374.84, 12.0) == 380.0
    assert find_pin_magnet(TSM_PROFILE, 374.84, 20.0) == 380.0
    assert find_pin_magnet(TSM_PROFILE, 374.84, 4.0) == 375.0
    assert find_pin_magnet(PLTR_PROFILE, 80.0, 6.0) == 75.0
    assert find_pin_magnet(PLTR_PROFILE, 85.0, 2.0) is None
    assert find_pin_magnet({}, 100.0, 5.0) is None
    assert find_pin_magnet(NET_PROFILE, 0.0, 21.78) is None


# ── 熱力圖挑選 ────────────────────────────────────────────


def test_select_golden_rows() -> None:
    anchors: dict[str, Optional[float]] = {
        "CallWall": 350.0,
        "最大磁鐵": 330.0,
        "現價": spot_strike(NET_PROFILE, 332.5),
        "Flip": 320.0,
        "PutWall": 310.0,
    }
    assert select_heatmap_strikes(NET_PROFILE, 332.5, anchors) == [
        350.0,
        340.0,
        335.0,
        332.5,
        330.0,
        325.0,
        320.0,
        310.0,
    ]


def test_select_with_snapshot_true_values() -> None:
    p = dict(NET_PROFILE)
    p[345.0] = 6.04e7
    p[327.5] = 7.67e7
    anchors: dict[str, Optional[float]] = {
        "CallWall": 350.0,
        "最大磁鐵": 330.0,
        "現價": 332.5,
        "Flip": 320.0,
        "PutWall": 310.0,
    }
    out = select_heatmap_strikes(p, 332.5, anchors)
    assert 6 <= len(out) <= 8
    for a in (350.0, 330.0, 332.5, 320.0, 310.0):
        assert a in out
    assert out == sorted(out, reverse=True)
    # 演算法依 |GEX| 補位：前三大非錨點入列，345（6.04e7）被 8 列上限擠出
    assert [k for k in out if k not in anchors.values()] == [340.0, 335.0, 327.5]


def test_select_flip_invalid() -> None:
    for flip in (None, 0.0):
        anchors: dict[str, Optional[float]] = {
            "CallWall": 350.0,
            "最大磁鐵": 330.0,
            "現價": 332.5,
            "Flip": flip,
            "PutWall": 310.0,
        }
        out = select_heatmap_strikes(NET_PROFILE, 332.5, anchors)
        assert 6 <= len(out) <= 8
        assert 320.0 not in out
        rows = _rows(flip=flip)
        text = "\n".join(rows)
        assert "⚡" not in text and "Flip" not in text


def test_select_min_rows_padding_and_empty() -> None:
    p = {100.0: 1e8, 99.0: 1e5, 98.0: 1e5, 97.0: 1e5, 96.0: 1e5, 95.0: 1e5, 94.0: 1e4}
    out = select_heatmap_strikes(p, 99.0, {"最大磁鐵": 100.0, "PutWall": 98.0})
    assert len(out) == 6  # 雜訊門檻下僅 2 列，放寬補到 6
    assert out == sorted(out, reverse=True)
    assert select_heatmap_strikes({}, 100.0, {"CallWall": 100.0}) == []
    # 錨點不在 profile 內被忽略
    assert select_heatmap_strikes(p, 99.0, {"CallWall": 123.0}) != []


def test_spot_strike() -> None:
    assert spot_strike(NET_PROFILE, 332.5) == 332.5
    assert spot_strike(NET_PROFILE, 331.0) == 330.0
    assert spot_strike({300.0: 1.0, 310.0: 1.0}, 305.0) is None
    assert spot_strike(NET_PROFILE, 0.0) is None


# ── 列呈現 ────────────────────────────────────────────────

GOLDEN = [
    "├─ 🚧 350.00 | ██████░░░░ | +$1.5M CallWall (+5.26%，壓制天花板)",
    "├─ 340.00 | █████░░░░░ | +$1.3M",
    "├─ 335.00 | ████░░░░░░ | +$992K",
    "├─ 📍 332.50 | ░░░░░░░░░░ | +$220K 現價",
    "├─ 🧲 330.00 | ██████████ | +$2.4M 最大磁鐵 (-0.75%｜失效 $328.87)",
    "├─ 325.00 | ██░░░░░░░░ | +$505K",
    "├─ ⚡ 320.00 | ░░░░░░░░░░ | -$25K Flip (-3.76%｜雜訊，濾噪 $312.50)",
    "└─ ⚠️ 310.00 | █░░░░░░░░░ | -$211K PutWall 助跌 (-6.77%｜加速 $304.56)",
]


def test_render_golden_rows() -> None:
    rows = _rows()
    assert len(rows) == 8
    for got, want in zip(rows, GOLDEN):
        g, w = _norm(got), want
        # 長條依公式斷言（310 為 0.88 格 → int → 0 格），其餘逐字
        g_bar = re.search(r"[█░]{10}", g)
        w_bar = re.search(r"[█░]{10}", w)
        assert g_bar and w_bar
        assert (
            g.replace(g_bar.group(), "#").split("#")[0]
            == w.replace(w_bar.group(), "#").split("#")[0]
        )
        assert g.split(g_bar.group())[1] == w.split(w_bar.group())[1]
    max_abs = 2.4e8
    for row, k in zip(rows, [350.0, 340.0, 335.0, 332.5, 330.0, 325.0, 320.0, 310.0]):
        n = int(abs(NET_PROFILE[k]) / max_abs * 10)
        assert _ANSI.sub("", row).count("█") == n
    assert rows[0].startswith(" ├─") and rows[-1].startswith(" └─")
    assert "\u001b[1;32m" in rows[0] and "\u001b[1;31m" in rows[-1]
    assert "\u001b[1;31m" in rows[6]


def test_render_call_wall_variants() -> None:
    assert "CallWall (+5.26%，貼牆壓制)" in _norm(_rows(call_wall_hug=True)[0])
    assert "CallWall 助漲 (+5.26%)" in _norm(_rows(call_wall_kind="助漲")[0])


def test_render_putwall_variants() -> None:
    # 紙牆 ⚠️；無 kind → 🛡️
    assert "PutWall 紙牆" in _norm(_rows(put_wall_kind="紙牆")[-1])
    last = _rows(put_wall_kind="")[-1]
    assert "🛡️" in last and "PutWall (-6.77%｜加速 $304.56)" in _norm(last)
    # ATR 缺 → 只印 pct
    assert "PutWall 助跌 (-6.77%)" in _norm(_rows(atr_1d=None)[-1])


def test_render_flip_filtered_none_and_non_noise() -> None:
    assert "濾噪 無" in _norm(_rows(flip_filtered=None)[6])
    assert "Flip (-3.76%)" in _norm(_rows(flip_noise=False)[6])


def test_render_multi_anchor_same_row() -> None:
    rows = _rows(magnet=332.5)
    row = next(r for r in rows if "最大磁鐵" in r)
    assert "最大磁鐵 (+0.00%" in _norm(row) and "／現價" in _norm(row)
    assert "🧲" in row


def test_render_virtual_spot_row() -> None:
    p = {350.0: 1e8, 340.0: 5e7, 330.0: 2e8, 320.0: -1e7, 310.0: -2e7, 300.0: 3e6}
    rows = _rows(p, 333.40, flip=None)
    virt = [r for r in rows if "現價（非履約價）" in r]
    assert len(virt) == 1
    idx = rows.index(virt[0])
    assert "📍 333.40" in virt[0] and "·" * 10 in virt[0]
    assert "340.00" in rows[idx - 1] and "330.00" in rows[idx + 1]


def test_render_empty_profile() -> None:
    assert _rows({}) == []


# ── 換算後現價分母 ────────────────────────────────────────


def test_pct_denominator_is_caller_spot() -> None:
    spot_converted = 7404.2 / 10.0185373114133
    assert abs(spot_converted - 739.05) < 0.01
    gex_spot = 737.80
    got = signed_pct(750.0, spot_converted)
    assert (
        got is not None
        and abs(got - (750.0 - spot_converted) / spot_converted * 100) < 1e-9
    )
    other = signed_pct(750.0, gex_spot)
    assert other is not None and abs(got - other) > 0.1


def test_rows_use_quote_spot_not_gex_spot() -> None:
    quote = 334.50
    rows = _rows(spot=quote)
    texts = [_norm(r) for r in rows]
    assert (
        f"CallWall ({fmt_signed_pct(signed_pct(350.0, quote))}，壓制天花板)" in texts[0]
    )
    assert any(f"({fmt_signed_pct(signed_pct(310.0, quote))}｜" in t for t in texts)
    assert any(f"({fmt_signed_pct(signed_pct(320.0, quote))}｜" in t for t in texts)
    assert not any("+5.26%" in t for t in texts)
    concl = render_regime_conclusion(
        net_gex=1e8,
        magnet=330.0,
        call_wall=350.0,
        call_wall_kind="",
        pains=[("週五痛點", 310.0)],
        spot=quote,
    )
    assert fmt_signed_pct(signed_pct(310.0, quote)) in concl


# ── 欄位名稱與結論 ────────────────────────────────────────


def test_field_name() -> None:
    assert (
        render_gex_field_name(1.01e9)
        == "🧲 GEX 結構與體制 (Net +$10.1M｜🟢 LONG_GAMMA)"
    )
    assert "🔴 SHORT_GAMMA" in render_gex_field_name(-1.0e8)
    assert "⚖️ NEUTRAL_GAMMA" in render_gex_field_name(50_000.0)
    assert "⚖️ NEUTRAL_GAMMA" in render_gex_field_name(-50_000.0)
    assert render_gex_field_name(None) == "🧲 GEX 結構與體制"


def test_regime_conclusion_golden() -> None:
    s = render_regime_conclusion(
        net_gex=3.0e8,
        magnet=330.0,
        call_wall=350.0,
        call_wall_kind="",
        pains=[("週五痛點", 310.0), ("月線 OpEx 12-18", 295.0)],
        spot=332.5,
    )
    assert s == (
        " 📌 體制結論: 釘住 $330.00 區間震盪為主，上檔 $350.00 壓制突破；"
        "週五痛點 $310.00 (-6.77%)／月線 OpEx 12-18 $295.00 (-11.28%)。"
    )


def _concl(net: Optional[float], magnet: Optional[float]) -> str:
    return render_regime_conclusion(
        net_gex=net,
        magnet=magnet,
        call_wall=350.0,
        call_wall_kind="",
        pains=[],
        spot=332.5,
    )


def test_regime_conclusion_branches() -> None:
    assert _concl(1e8, None) == " 📌 體制結論: Long Gamma。"
    assert "釘住" not in _concl(1e8, None)
    assert (
        _concl(-1e8, 330.0)
        == " 📌 體制結論: 負 Gamma 體制，波動易擴散；磁鐵 $330.00 釘住效力弱。"
    )
    assert _concl(-1e8, None) == " 📌 體制結論: 負 Gamma 體制，波動易擴散。"
    assert _concl(100.0, 330.0) == " 📌 體制結論: 中性 Gamma。"
    assert _concl(None, None).endswith("中性 Gamma。")
    # CallWall 助漲／等於磁鐵時不加壓制突破
    up = render_regime_conclusion(
        net_gex=1e8,
        magnet=330.0,
        call_wall=350.0,
        call_wall_kind="助漲",
        pains=[],
        spot=332.5,
    )
    assert "壓制突破" not in up
    same = render_regime_conclusion(
        net_gex=1e8,
        magnet=350.0,
        call_wall=350.0,
        call_wall_kind="",
        pains=[],
        spot=332.5,
    )
    assert "壓制突破" not in same
    tail = render_regime_conclusion(
        net_gex=1e8,
        magnet=330.0,
        call_wall=None,
        call_wall_kind="",
        pains=[("痛點", 310.0)],
        spot=332.5,
        tail_notes=["甲", "乙"],
    )
    assert tail.endswith("(-6.77%)；甲；乙。")


def test_conclusion_follows_data_tsm_pltr() -> None:
    tsm_mag = find_pin_magnet(TSM_PROFILE, 374.84, 12.0)
    s = render_regime_conclusion(
        net_gex=2.0e8,
        magnet=tsm_mag,
        call_wall=400.0,
        call_wall_kind="",
        pains=[],
        spot=374.84,
    )
    assert "釘住 $380.00" in s and "上檔 $400.00" in s
    pl = find_pin_magnet(PLTR_PROFILE, 85.0, 2.0)
    s2 = render_regime_conclusion(
        net_gex=2.0e8,
        magnet=pl,
        call_wall=90.0,
        call_wall_kind="",
        pains=[],
        spot=85.0,
    )
    assert s2 == " 📌 體制結論: Long Gamma。"


def test_virtual_row_keeps_max_8_rows_dense_profile() -> None:
    # 現價 1% 內無履約價、履約價密集（>=8 個高於雜訊門檻）
    p = {float(k): 1.0e8 + k * 1e5 for k in range(300, 330, 2)}
    p[310.0] = -9.0e7
    rows = _rows(
        p,
        333.4 + 6.0,
        call_wall=328.0,
        magnet=326.0,
        flip=316.0,
        put_wall=310.0,
        atr_1d=30.0,
    )
    virt = [r for r in rows if "現價（非履約價）" in r]
    assert len(rows) == 8 and len(virt) == 1
    text = "\n".join(_norm(r) for r in rows)
    for tag in ("CallWall", "最大磁鐵", "Flip", "PutWall"):
        assert tag in text


def test_spot_strike_skips_nonfinite_gex_and_renders_one_marker() -> None:
    p = dict(NET_PROFILE)
    p[332.5] = float("nan")
    assert spot_strike(p, 332.5) in (330.0, 335.0)  # 332.5 的 NaN 被跳過
    rows = _rows(p, 332.5)
    assert sum("📍" in r for r in rows) == 1
    p2 = {k: v for k, v in NET_PROFILE.items() if k != 332.5}
    p2[333.0] = float("inf")
    rows2 = _rows(p2, 333.0)
    assert sum("📍" in r for r in rows2) == 1


def test_level_line_exact_boundaries() -> None:
    # 剛好 2.00%：不印失效線；剛好 3.00%：不印加速線
    assert (
        level_line(98.0, 1e7, 100.0, atr_15m=2.0, atr_1d=5.0, is_put_wall=False) is None
    )
    assert (
        level_line(97.0, -1e7, 100.0, atr_15m=2.0, atr_1d=5.0, is_put_wall=True) is None
    )
    assert (
        level_line(96.9, -1e7, 100.0, atr_15m=2.0, atr_1d=5.0, is_put_wall=True)
        is not None
    )


def test_spx_ratio_spot_rendering() -> None:
    spot = 7404.2 / 10.0185373114133
    p = {750.0: 1e8, 745.0: 5e7, 740.0: 2e8, 735.0: 3e7, 730.0: -2e7, 725.0: -4e7}
    rows = _rows(p, spot, call_wall=750.0, put_wall=725.0, magnet=740.0, flip=None)
    t = _norm(rows[0])
    assert fmt_signed_pct(signed_pct(750.0, spot)) in t
    assert fmt_signed_pct(signed_pct(750.0, 737.80)) not in t


def test_conclusion_invalid_magnet_wall_not_printed() -> None:
    for bad in (0.0, float("nan")):
        s = render_regime_conclusion(
            net_gex=1e8,
            magnet=bad,
            call_wall=bad,
            call_wall_kind="",
            pains=[],
            spot=332.5,
        )
        assert s == " 📌 體制結論: Long Gamma。"
