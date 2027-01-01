"""跨面板 SPX 相對 Gamma Flip 緩衝的單一解析（純函式葉模組，不依賴專案內其他模組）。

單位：`*_pct` 為百分點（`-0.35` 代表 -0.35%）；時間戳為 Unix 秒。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal, Mapping, Optional

# 各面板緩衝差距超過此值即視為不一致（百分點）
BUFFER_MISMATCH_TOLERANCE_PCT = 0.05
# 現價時間戳比最新者舊超過此秒數的面板不採用
MAX_SPOT_LAG_SECONDS = 900.0

_EPS = 1e-9

BufferSource = Literal["SYNCED", "MIN", "SINGLE", "NONE"]


@dataclass(frozen=True)
class BufferSnapshot:
    """單一面板的緩衝（百分點）與現價／Flip 各自的時間戳；缺值為 None。"""

    buffer_pct: Optional[float]
    spot_ts: Optional[float]
    flip_ts: Optional[float]


@dataclass(frozen=True)
class BufferResolution:
    """跨面板解析結果。`panel_buffers` 為有效面板（百分點），依輸入順序。"""

    effective_buffer_pct: Optional[float]
    fail_safe_applied: bool
    panel_buffers: tuple[tuple[str, float], ...]
    source: BufferSource


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError):
        return None
    return converted if math.isfinite(converted) else None


def snapshot_from_prices(
    spot: Any, flip: Any, spot_ts: Any, flip_ts: Any
) -> BufferSnapshot:
    """緩衝 = (現價 − Flip) / Flip（百分點）；任一價格非有限或 ≤ 0 時緩衝為 None。"""
    spot_f = _finite(spot)
    flip_f = _finite(flip)
    buffer_pct: Optional[float] = None
    if spot_f is not None and flip_f is not None and spot_f > 0 and flip_f > 0:
        buffer_pct = _finite((spot_f - flip_f) / flip_f * 100.0)
    return BufferSnapshot(buffer_pct, _finite(spot_ts), _finite(flip_ts))


def resolve_effective_buffer(
    panels: Mapping[str, BufferSnapshot], *, min_spot_ts: Optional[float] = None
) -> BufferResolution:
    """同時間戳且最新的快照為單一權威值；否則取各有效面板的最小值。

    現價時間戳早於 `min_spot_ts`，或比最新者舊超過 `MAX_SPOT_LAG_SECONDS`
    的面板捨棄；時間戳缺值者保留。
    """
    valid: list[tuple[str, float, Optional[float], Optional[float]]] = []
    for name, snap in panels.items():
        buffer_pct = _finite(snap.buffer_pct)
        if buffer_pct is None:
            continue
        spot_ts = _finite(snap.spot_ts)
        if min_spot_ts is not None and spot_ts is not None and spot_ts < min_spot_ts:
            continue
        valid.append((name, buffer_pct, spot_ts, _finite(snap.flip_ts)))

    newest = max((ts for _, _, ts, _ in valid if ts is not None), default=None)
    if newest is not None:
        valid = [
            row
            for row in valid
            if row[2] is None or newest - row[2] <= MAX_SPOT_LAG_SECONDS
        ]
    if not valid:
        return BufferResolution(None, False, (), "NONE")

    panel_buffers = tuple((name, buffer_pct) for name, buffer_pct, _, _ in valid)
    synced = [
        buffer_pct
        for _, buffer_pct, spot_ts, flip_ts in valid
        if spot_ts is not None and spot_ts == flip_ts and spot_ts == newest
    ]
    if synced:
        return BufferResolution(min(synced), False, panel_buffers, "SYNCED")

    values = [buffer_pct for _, buffer_pct in panel_buffers]
    effective = min(values)
    return BufferResolution(
        effective,
        max(values) - effective > BUFFER_MISMATCH_TOLERANCE_PCT + _EPS,
        panel_buffers,
        "SINGLE" if len(values) == 1 else "MIN",
    )


def format_buffer_note(resolution: BufferResolution) -> Optional[str]:
    """僅在各面板不一致而採最小值時回傳提示文字。"""
    effective = resolution.effective_buffer_pct
    if not resolution.fail_safe_applied or effective is None:
        return None
    panels = "／".join(
        f"{name} {value:+.2f}%" for name, value in resolution.panel_buffers
    )
    return f"⚠️ 各面板 GEX Flip 緩衝不一致（{panels}），已採最小值 {effective:+.2f}%"
