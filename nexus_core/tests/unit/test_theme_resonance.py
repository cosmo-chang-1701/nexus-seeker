"""細分主題共振漲幅偵測（純函式模組）單元測試。"""

from __future__ import annotations

import math
from typing import Any

import pytest

from market_analysis.theme_resonance import (
    THEME_RESONANCE_WARNING_PREFIX,
    ThemeResonanceRow,
    detect_theme_resonance,
    extract_radar_change_pct,
    extract_surging_symbols,
    format_theme_resonance_line,
)


def test_extract_radar_change_pct_quote_and_fallback() -> None:
    """優先取 `quote.dp`；缺失或無效時退回 `radar_cache.dp`。"""
    assert extract_radar_change_pct({"quote": {"dp": 4.2}}) == pytest.approx(4.2)
    assert extract_radar_change_pct(
        {"quote": {"dp": 4.2}, "radar_cache": {"dp": 1.0}}
    ) == pytest.approx(4.2)
    assert extract_radar_change_pct(
        {"quote": {"dp": None}, "radar_cache": {"dp": 3.5}}
    ) == pytest.approx(3.5)
    assert extract_radar_change_pct(
        {"quote": {"dp": float("nan")}, "radar_cache": {"dp": 3.8}}
    ) == pytest.approx(3.8)
    assert extract_radar_change_pct({"quote": {}, "radar_cache": {"dp": "3.1"}}) == (
        pytest.approx(3.1)
    )


@pytest.mark.parametrize(
    "bad_value",
    [None, True, False, "", "abc", float("nan"), float("inf"), float("-inf"), []],
)
def test_extract_radar_change_pct_rejects_invalid_values(bad_value: Any) -> None:
    """布林值、NaN、inf 與非數值字串一律視為無效。"""
    assert extract_radar_change_pct({"quote": {"dp": bad_value}}) is None


def test_extract_surging_symbols_dedup_and_excludes_etf_list() -> None:
    """預篩函式應轉大寫、去重、排除 `SLOT_EXCLUDED_SYMBOLS`，且採嚴格大於 3.0%。"""
    rows: list[dict[str, Any]] = [
        {"symbol": "nvda", "quote": {"dp": 5.0}},
        {"symbol": "NVDA", "quote": {"dp": 6.0}},
        {"symbol": "QQQ", "quote": {"dp": 4.0}},
        {"symbol": "TQQQ", "quote": {"dp": 10.0}},
        {"symbol": "AMD", "quote": {"dp": 3.0}},
        {"symbol": "AVGO", "quote": {"dp": 3.01}},
        {"symbol": "MU", "quote": {"dp": None}, "radar_cache": {"dp": 3.5}},
        {"symbol": "MSFT", "quote": {"dp": 2.0}},
        {"symbol": "MSFT", "quote": {"dp": 9.0}},
    ]
    assert extract_surging_symbols(rows) == ("NVDA", "AVGO", "MU")


def test_detect_theme_resonance_min_stocks_boundary() -> None:
    """2 檔不觸發；恰為 3 檔且漲幅皆嚴格高於 3.0% 才觸發。"""
    two_stocks = [
        ThemeResonanceRow("NVDA", 5.0, "Semiconductors"),
        ThemeResonanceRow("AMD", 4.0, "Semiconductors"),
    ]
    assert detect_theme_resonance(two_stocks) == ()

    exact_boundary = [
        ThemeResonanceRow("NVDA", 3.01, "Semiconductors"),
        ThemeResonanceRow("AMD", 3.01, "Semiconductors"),
        ThemeResonanceRow("AVGO", 3.0, "Semiconductors"),
    ]
    assert detect_theme_resonance(exact_boundary) == ()

    three_hits = [
        ThemeResonanceRow("AVGO", 3.01, "Semiconductors"),
        ThemeResonanceRow("NVDA", 5.2, "Semiconductors"),
        ThemeResonanceRow("AMD", 4.1, "Semiconductors"),
    ]
    hits = detect_theme_resonance(three_hits)
    assert len(hits) == 1
    hit = hits[0]
    assert hit.theme == "Semiconductors"
    assert hit.display_label == "半導體"
    assert hit.count == 3
    assert hit.symbols == (("NVDA", 5.2), ("AMD", 4.1), ("AVGO", 3.01))
    assert hit.avg_change_pct == pytest.approx((5.2 + 4.1 + 3.01) / 3.0)


def test_detect_theme_resonance_filters_etf_excluded_and_invalid() -> None:
    """ETF、`SLOT_EXCLUDED_SYMBOLS`、缺值主題、無效數值皆應排除。"""
    rows = [
        ThemeResonanceRow("NVDA", 5.0, "Semiconductors"),
        ThemeResonanceRow("AMD", 4.5, "Semiconductors"),
        ThemeResonanceRow("SMH", 6.0, "Semiconductors", is_etf=True),
        ThemeResonanceRow("SOXL", 12.0, "Semiconductors", is_etf=False),
        ThemeResonanceRow("QQQ", 4.0, "Semiconductors", is_etf=False),
        ThemeResonanceRow("INTC", 4.0, None),
        ThemeResonanceRow("QCOM", 4.0, "   "),
        ThemeResonanceRow("MRVL", math.nan, "Semiconductors"),
        ThemeResonanceRow("TXN", math.inf, "Semiconductors"),
        ThemeResonanceRow("MU", None, "Semiconductors"),
        ThemeResonanceRow("AMAT", True, "Semiconductors"),
    ]
    assert detect_theme_resonance(rows) == ()


def test_detect_theme_resonance_deduplicates_symbol_first_valid_wins() -> None:
    """同代號重複出現時僅計一次，且採首筆有效漲跌幅列。"""
    rows = [
        ThemeResonanceRow("NVDA", None, "Semiconductors"),
        ThemeResonanceRow("nvda", 5.0, "Semiconductors"),
        ThemeResonanceRow("NVDA", 9.0, "Semiconductors"),
        ThemeResonanceRow("AMD", 4.0, "Semiconductors"),
        ThemeResonanceRow("AVGO", 3.5, "Semiconductors"),
    ]
    hits = detect_theme_resonance(rows)
    assert len(hits) == 1
    assert hits[0].count == 3
    assert hits[0].symbols == (("NVDA", 5.0), ("AMD", 4.0), ("AVGO", 3.5))


def test_detect_theme_resonance_multi_theme_ordering_and_raw_fallback() -> None:
    """多主題依 `(-檔數, -平均漲幅, 主題原文)` 排序；未收錄中文名稱時保留原文。"""
    rows = [
        # 主題 A：3 檔，平均漲幅 5.0
        ThemeResonanceRow("AAA", 6.0, "Custom Theme"),
        ThemeResonanceRow("AAB", 5.0, "Custom Theme"),
        ThemeResonanceRow("AAC", 4.0, "Custom Theme"),
        # 主題 B：3 檔，平均漲幅 6.0（應排在 A 前面）
        ThemeResonanceRow("NVDA", 7.0, "Semiconductors"),
        ThemeResonanceRow("AMD", 6.0, "Semiconductors"),
        ThemeResonanceRow("AVGO", 5.0, "Semiconductors"),
        # 主題 C：4 檔，平均漲幅 4.0（檔數最多，應排第一）
        ThemeResonanceRow("MSFT", 4.0, "Software - Infrastructure"),
        ThemeResonanceRow("CRWD", 4.0, "Software - Infrastructure"),
        ThemeResonanceRow("PANW", 4.0, "Software - Infrastructure"),
        ThemeResonanceRow("NET", 4.0, "Software - Infrastructure"),
    ]
    hits = detect_theme_resonance(rows)
    assert [(h.theme, h.display_label, h.count) for h in hits] == [
        ("Software - Infrastructure", "基礎軟體", 4),
        ("Semiconductors", "半導體", 3),
        ("Custom Theme", "Custom Theme", 3),
    ]


def test_format_theme_resonance_line_single_line_and_truncation() -> None:
    """無命中回傳 None；多主題與多檔數依上限截斷且不得含換行。"""
    assert format_theme_resonance_line(()) is None

    single_hits = detect_theme_resonance(
        [
            ThemeResonanceRow("NVDA", 5.2, "Semiconductors"),
            ThemeResonanceRow("AMD", 4.1, "Semiconductors"),
            ThemeResonanceRow("AVGO", 3.5, "Semiconductors"),
        ]
    )
    single_line = format_theme_resonance_line(single_hits)
    assert single_line == (
        f"{THEME_RESONANCE_WARNING_PREFIX}半導體 3 檔 >+3%（NVDA +5.2%、AMD +4.1%、AVGO +3.5%）"
    )
    assert "\n" not in single_line

    many_rows = [
        ThemeResonanceRow(f"S{i}", 3.1 + i * 0.2, "Semiconductors") for i in range(6)
    ]
    many_rows += [
        ThemeResonanceRow(f"F{i}", 4.0, "Software - Infrastructure") for i in range(3)
    ]
    many_rows += [ThemeResonanceRow(f"B{i}", 3.5, "Biotechnology") for i in range(3)]
    many_rows += [
        ThemeResonanceRow(f"E{i}", 3.2, "Oil & Gas Integrated") for i in range(3)
    ]
    hits = detect_theme_resonance(many_rows)
    line = format_theme_resonance_line(hits, max_themes=3, max_symbols=5)
    assert line is not None
    assert line.startswith(THEME_RESONANCE_WARNING_PREFIX)
    assert "\n" not in line
    assert "等 6 檔" in line
    assert "｜" in line
    assert "…等共 4 個主題" in line
