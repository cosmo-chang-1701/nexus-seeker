"""/x 動能欄位：動態短線轉弱文案與 Golden 格式動能矩陣列（leaf 模組）。"""

from __future__ import annotations

from typing import Any, Mapping, Optional

_WEAK_TFS: tuple[str, ...] = ("65m", "15m")
_TF_ORDER: tuple[str, ...] = ("W", "3D", "D", "65m", "15m", "5m")
_INTRADAY: tuple[str, ...] = ("65m", "15m", "5m")
_SQZ_LABEL: dict[str, str] = {
    "High": "🔴 高",
    "Mid": "🟠 中",
    "Normal": "🟡 一般",
    "Release": "⚪ 解除",
}
_MOM_LABEL: dict[str, str] = {
    "LightBlue": "▲ 淺藍",
    "DarkBlue": "▽ 深藍",
    "Red": "▼ 紅",
    "Golden": "△ 金",
    "Neutral": "·",
}


def _mv(st: Any) -> Optional[float]:
    raw = getattr(st, "momentum_value", None)
    if raw is None:
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def short_term_weakness(matrix: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(matrix, Mapping):
        return None
    parts: list[str] = []
    for tf in _WEAK_TFS:
        st = matrix.get(tf)
        if st is None:
            continue
        mv = _mv(st)
        if mv is None:
            continue
        if mv < 0:
            parts.append(f"{tf} 轉負")
        elif mv > 0 and getattr(st, "momentum_color", None) == "DarkBlue":
            parts.append(f"{tf} 減速")
    if not parts:
        return None
    return "⚠️ 短線轉弱：" + "、".join(parts)


def render_momentum_field_name(
    weekly_rsi: Optional[float], weakness: Optional[str]
) -> str:
    items: list[str] = []
    if weekly_rsi is not None:
        items.append(f"週線 RSI {weekly_rsi:.2f}")
    if weakness:
        items.append(weakness)
    if not items:
        return "🌊 多時間框架動能"
    return f"🌊 多時間框架動能 ({'｜'.join(items)})"


def render_momentum_rows(
    matrix: Optional[Mapping[str, Any]], *, d_bar_live: bool = False
) -> list[str]:
    # 全空矩陣但帶缺值原因（AnnotatedPsqMatrix）時仍逐列呈現原因
    if matrix is None or (not matrix and not getattr(matrix, "missing_reasons", None)):
        return []
    lines: list[str] = []
    reasons = getattr(matrix, "missing_reasons", None)
    last = len(_TF_ORDER) - 1
    for i, tf in enumerate(_TF_ORDER):
        prefix = " └─" if i == last else " ├─"
        st = matrix.get(tf) if hasattr(matrix, "get") else None
        if st is None:
            reason = reasons.get(tf) if isinstance(reasons, Mapping) else None
            label = reason if isinstance(reason, str) and reason else "資料不足"
            lines.append(f"{prefix} {tf:<3} │ —（{label}）")
            continue
        sq_raw = str(getattr(st, "squeeze_level", ""))
        sqz = _SQZ_LABEL.get(sq_raw, "—")
        color = str(getattr(st, "momentum_color", "Neutral"))
        mom = _MOM_LABEL.get(color, color)
        mvf = _mv(st)
        mv = f"{mvf:<+7.2f}" if mvf is not None else f"{'--':<7}"
        ts = str(getattr(st, "bar_ts", "") or "")
        if tf in _INTRADAY and " " in ts:
            ts_short = ts.split(" ")[-1][:5]
        else:
            ts_short = ts[5:10] if len(ts) >= 10 else ts
        if tf == "D" and d_bar_live:
            ts_short += "（盤中成型中）"
        row = f"{prefix} {tf:<3} │ {sqz} │ {mom} {mv}│ {ts_short}"
        ago = getattr(st, "green_dot_bars_ago", None)
        if getattr(st, "green_dot", False) and ago is not None:
            row += f" │ GD {ago} 根前"
        elif getattr(st, "turbo", False):
            row += " │ Turbo"
        prev = getattr(st, "preview_squeeze_level", None)
        if prev and str(prev) != sq_raw:
            row += f"（成型中:{_SQZ_LABEL.get(str(prev), str(prev))}）"
        lines.append(row)
    return lines
