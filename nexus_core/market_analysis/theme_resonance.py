"""細分主題共振漲幅偵測（純函式葉模組，無 I/O／DB／非同步／Discord 依賴）。

當同一細分主題內至少 3 檔非 ETF 個股當日漲幅嚴格大於 3.0% 時，
產生單行警示文字供 `/x` 批次雷達掃描第一頁標頭顯示。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from market_analysis.push_engine.correlation_caps import display_name
from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS

THEME_RESONANCE_MIN_STOCKS: int = 3
THEME_RESONANCE_MIN_GAIN_PCT: float = 3.0
THEME_RESONANCE_WARNING_PREFIX: str = "🔥 主題共振警示："
THEME_RESONANCE_MAX_THEMES_SHOWN: int = 3
THEME_RESONANCE_MAX_SYMBOLS_PER_THEME: int = 5


@dataclass(frozen=True)
class ThemeResonanceRow:
    """單一標的用於主題共振偵測的正規化輸入列。"""

    symbol: str
    change_pct: Optional[float]
    theme: Optional[str]
    is_etf: bool = False


@dataclass(frozen=True)
class ThemeResonanceHit:
    """達成共振門檻的單一細分主題結果。"""

    theme: str
    display_label: str
    count: int
    symbols: tuple[tuple[str, float], ...]
    avg_change_pct: float


def _to_finite_float(value: Any) -> Optional[float]:
    """轉為有限浮點數；排除 bool、None、NaN、inf 與非數值型別。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            result = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(result):
        return None
    return result


def _normalize_symbol(raw_symbol: Any) -> Optional[str]:
    if not isinstance(raw_symbol, str):
        return None
    normalized = raw_symbol.strip().upper()
    return normalized or None


def _single_line_text(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def extract_radar_change_pct(row: Mapping[str, Any]) -> Optional[float]:
    """從雷達列取出當日漲跌幅（%）：優先 `quote.dp`，缺失或無效時退回 `radar_cache.dp`。"""
    quote = row.get("quote")
    if isinstance(quote, Mapping):
        dp = _to_finite_float(quote.get("dp"))
        if dp is not None:
            return dp
    radar_cache = row.get("radar_cache")
    if isinstance(radar_cache, Mapping):
        return _to_finite_float(radar_cache.get("dp"))
    return None


def extract_surging_symbols(
    scan_results: Sequence[Mapping[str, Any]],
    *,
    min_gain_pct: float = THEME_RESONANCE_MIN_GAIN_PCT,
) -> tuple[str, ...]:
    """先篩出當日漲幅嚴格高於門檻的去重非排除標的，供前置分類快篩使用。"""
    seen: set[str] = set()
    surging: list[str] = []
    for row in scan_results:
        symbol = _normalize_symbol(row.get("symbol"))
        if symbol is None or symbol in SLOT_EXCLUDED_SYMBOLS:
            continue
        change_pct = extract_radar_change_pct(row)
        if change_pct is None or symbol in seen:
            continue
        seen.add(symbol)
        if change_pct > min_gain_pct:
            surging.append(symbol)
    return tuple(surging)


def detect_theme_resonance(
    rows: Sequence[ThemeResonanceRow],
    *,
    min_stocks: int = THEME_RESONANCE_MIN_STOCKS,
    min_gain_pct: float = THEME_RESONANCE_MIN_GAIN_PCT,
) -> tuple[ThemeResonanceHit, ...]:
    """偵測同一細分主題內達標之共振上漲群組。

    規則：
    - 依大寫代號去重（首筆有效漲跌幅列優先）。
    - 排除 ETF（`is_etf=True`）、`SLOT_EXCLUDED_SYMBOLS`、空白／缺值主題與無效漲跌幅。
    - 僅保留當日漲幅嚴格大於 `min_gain_pct` 且檔數達 `min_stocks` 的主題。
    - 同主題內依 `(-漲幅, 代號)` 排序；主題間依 `(-檔數, -平均漲幅, 主題原文)` 排序。
    """
    seen: set[str] = set()
    groups: dict[str, list[tuple[str, float]]] = {}

    for row in rows:
        symbol = _normalize_symbol(row.symbol)
        if symbol is None or symbol in SLOT_EXCLUDED_SYMBOLS:
            continue
        change_pct = _to_finite_float(row.change_pct)
        if change_pct is None or symbol in seen:
            continue
        seen.add(symbol)

        if row.is_etf:
            continue
        if not isinstance(row.theme, str):
            continue
        theme = row.theme.strip()
        if not theme or change_pct <= min_gain_pct:
            continue
        groups.setdefault(theme, []).append((symbol, change_pct))

    hits: list[ThemeResonanceHit] = []
    for theme, members in groups.items():
        if len(members) < min_stocks:
            continue
        sorted_members = tuple(sorted(members, key=lambda item: (-item[1], item[0])))
        avg_change_pct = sum(chg for _, chg in sorted_members) / len(sorted_members)
        hits.append(
            ThemeResonanceHit(
                theme=theme,
                display_label=display_name(theme),
                count=len(sorted_members),
                symbols=sorted_members,
                avg_change_pct=avg_change_pct,
            )
        )

    hits.sort(key=lambda hit: (-hit.count, -hit.avg_change_pct, hit.theme))
    return tuple(hits)


def format_theme_resonance_line(
    hits: Sequence[ThemeResonanceHit],
    *,
    max_themes: int = THEME_RESONANCE_MAX_THEMES_SHOWN,
    max_symbols: int = THEME_RESONANCE_MAX_SYMBOLS_PER_THEME,
) -> Optional[str]:
    """將主題共振結果格式化為單行標頭警示；無命中時回傳 None。"""
    if not hits or max_themes <= 0:
        return None

    threshold_label = f">+{THEME_RESONANCE_MIN_GAIN_PCT:g}%"
    theme_parts: list[str] = []
    for hit in hits[:max_themes]:
        label = _single_line_text(hit.display_label)
        shown_symbols = hit.symbols[:max_symbols] if max_symbols > 0 else ()
        members_text = "、".join(
            f"{_single_line_text(sym)} {chg:+.1f}%" for sym, chg in shown_symbols
        )
        if hit.count > len(shown_symbols):
            members_text = (
                f"{members_text} 等 {hit.count} 檔"
                if members_text
                else f"等 {hit.count} 檔"
            )
        theme_parts.append(
            f"{label} {hit.count} 檔 {threshold_label}（{members_text}）"
        )

    line = f"{THEME_RESONANCE_WARNING_PREFIX}{'｜'.join(theme_parts)}"
    if len(hits) > max_themes:
        line += f"…等共 {len(hits)} 個主題"
    return _single_line_text(line)
