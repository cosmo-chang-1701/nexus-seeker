"""/x GEX 結構欄位呈現：欄位名稱、熱力圖列、📌 體制結論。

純呈現；所有推薦（磁鐵、牆位）皆由呼叫端依當下數據傳入，本模組不補預設值。
所有 % 一律經 ``signed_pct``／``fmt_signed_pct``，分母為呼叫端傳入的同一個 spot。
"""

from __future__ import annotations

import math
from typing import Mapping, Optional, Sequence

from cogs.embed_builders._embed_helpers import _fmt_gex_notional
from market_analysis.gex_pin_structure import (
    GEX_NEUTRAL_ABS,
    HEATMAP_MAX_ROWS,
    fmt_signed_pct,
    level_line,
    select_heatmap_strikes,
    signed_pct,
    spot_strike,
)

_RESET = "\u001b[0m"
_BAR_WIDTH = 10


def render_gex_field_name(net_gex: Optional[float]) -> str:
    """欄位名稱：帶淨 GEX 與體制徽章；None 時只印標題。"""
    base = "🧲 GEX 結構與體制"
    if net_gex is None or not math.isfinite(net_gex):
        return base
    if abs(net_gex) <= GEX_NEUTRAL_ABS:
        badge = "⚖️ NEUTRAL_GAMMA"
    elif net_gex > 0:
        badge = "🟢 LONG_GAMMA"
    else:
        badge = "🔴 SHORT_GAMMA"
    return f"{base} (Net {_fmt_gex_notional(net_gex)}｜{badge})"


def _pct_txt(strike: float, spot: float) -> str:
    return fmt_signed_pct(signed_pct(strike, spot))


def _valid(x: Optional[float]) -> Optional[float]:
    if x is None or not math.isfinite(x) or x <= 0:
        return None
    return x


def render_gex_rows(
    profile: Mapping[float, float],
    spot: float,
    *,
    call_wall: Optional[float],
    call_wall_kind: str,
    call_wall_hug: bool,
    put_wall: Optional[float],
    put_wall_kind: str,
    magnet: Optional[float],
    flip: Optional[float],
    flip_noise: bool,
    flip_filtered: Optional[float],
    atr_15m: Optional[float],
    atr_1d: Optional[float],
) -> list[str]:
    """熱力圖列（ANSI 長條）；現價不在任何履約價 1% 內時插入虛擬現價列。"""
    cw = _valid(call_wall)
    pw = _valid(put_wall)
    mg = _valid(magnet)
    fl = _valid(flip)
    spot_k = spot_strike(profile, spot)
    anchors: dict[str, Optional[float]] = {
        "CallWall": cw,
        "最大磁鐵": mg,
        "現價": spot_k,
        "Flip": fl,
        "PutWall": pw,
    }
    strikes = select_heatmap_strikes(profile, spot, anchors)
    if not strikes:
        return []
    # 現價不在已選履約價中 → 補虛擬列；為守住 6–8 列上限，先丟 |GEX| 最小的非錨點
    virtual = spot_k not in strikes and math.isfinite(spot) and spot > 0
    if virtual and len(strikes) > HEATMAP_MAX_ROWS - 1:
        anchor_vals = {a for a in anchors.values() if a is not None}
        droppable = sorted(
            (k for k in strikes if k not in anchor_vals),
            key=lambda k: abs(profile[k]),
        )
        drop = set(droppable[: len(strikes) - (HEATMAP_MAX_ROWS - 1)])
        strikes = [k for k in strikes if k not in drop]

    def _tags(k: float) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if cw is not None and k == cw:
            pct = _pct_txt(k, spot)
            if call_wall_kind == "助漲":
                txt = f"CallWall 助漲 ({pct})"
            elif call_wall_hug:
                txt = f"CallWall ({pct}，貼牆壓制)"
            else:
                txt = f"CallWall ({pct}，壓制天花板)"
            out.append(("🚧", txt))
        if mg is not None and k == mg:
            pct = _pct_txt(k, spot)
            ln = level_line(
                k,
                profile.get(k),
                spot,
                atr_15m=atr_15m,
                atr_1d=atr_1d,
                is_put_wall=False,
            )
            extra = f"｜{ln.kind} ${ln.price:.2f}" if ln else ""
            out.append(("🧲", f"最大磁鐵 ({pct}{extra})"))
        if spot_k is not None and k == spot_k:
            out.append(("📍", "現價"))
        if fl is not None and k == fl:
            pct = _pct_txt(k, spot)
            if flip_noise:
                filt = f"${flip_filtered:.2f}" if flip_filtered is not None else "無"
                out.append(("⚡", f"Flip ({pct}｜雜訊，濾噪 {filt})"))
            else:
                out.append(("⚡", f"Flip ({pct})"))
        if pw is not None and k == pw:
            pct = _pct_txt(k, spot)
            ln = level_line(
                k,
                profile.get(k),
                spot,
                atr_15m=atr_15m,
                atr_1d=atr_1d,
                is_put_wall=True,
            )
            extra = f"｜{ln.kind} ${ln.price:.2f}" if ln else ""
            kind = f" {put_wall_kind}" if put_wall_kind else ""
            emoji = "⚠️" if put_wall_kind in ("助跌", "紙牆") else "🛡️"
            out.append((emoji, f"PutWall{kind} ({pct}{extra})"))
        return out

    max_abs = max((abs(profile[k]) for k in strikes), default=0.0)
    # (排序鍵, 內容)；虛擬現價列依價格插入
    items: list[tuple[float, Optional[float]]] = [(k, k) for k in strikes]
    if virtual:
        items.append((spot, None))
    items.sort(key=lambda it: it[0], reverse=True)

    lines: list[str] = []
    last = len(items) - 1
    for i, (price, key) in enumerate(items):
        prefix = " └─" if i == last else " ├─"
        if key is None:
            lines.append(
                f"{prefix} 📍{price:>7.2f} | {'·' * _BAR_WIDTH} | {'—':<7}  現價（非履約價）"
            )
            continue
        v = profile[key]
        bars = int(abs(v) / max_abs * _BAR_WIDTH) if max_abs > 0 else 0
        bar = "█" * bars + "░" * (_BAR_WIDTH - bars)
        if v > 0:
            color = "\u001b[1;32m"
        elif v < 0:
            color = "\u001b[1;31m"
        else:
            color = "\u001b[1;30m"
        tags = _tags(key)
        emoji = tags[0][0] if tags else "  "
        text = "／".join(t for _, t in tags)
        lines.append(
            f"{prefix} {emoji}{key:>7.2f} | {color}{bar}{_RESET} | "
            f"{_fmt_gex_notional(v):<7}  {text}"
        )
    return lines


def render_regime_conclusion(
    *,
    net_gex: Optional[float],
    magnet: Optional[float],
    call_wall: Optional[float],
    call_wall_kind: str,
    pains: Sequence[tuple[str, float]],
    spot: float,
    tail_notes: Sequence[str] = (),
) -> str:
    """📌 體制結論一句話；無磁鐵時不補釘住目標（無推薦）。"""
    magnet = _valid(magnet)
    call_wall = _valid(call_wall)
    net = net_gex if net_gex is not None and math.isfinite(net_gex) else 0.0
    if net > GEX_NEUTRAL_ABS:
        if magnet is not None:
            body = f"釘住 ${magnet:.2f} 區間震盪為主"
            if call_wall is not None and not call_wall_kind and call_wall != magnet:
                body += f"，上檔 ${call_wall:.2f} 壓制突破"
        else:
            body = "Long Gamma"
    elif net < -GEX_NEUTRAL_ABS:
        body = "負 Gamma 體制，波動易擴散"
        if magnet is not None:
            body += f"；磁鐵 ${magnet:.2f} 釘住效力弱"
    else:
        body = "中性 Gamma"
    if pains:
        body += "；" + "／".join(
            f"{label} ${p:.2f} ({fmt_signed_pct(signed_pct(p, spot))})"
            for label, p in pains
        )
    for note in tail_notes:
        body += f"；{note}"
    return f" 📌 體制結論: {body}。"
