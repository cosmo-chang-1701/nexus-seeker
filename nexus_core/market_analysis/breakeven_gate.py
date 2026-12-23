"""保本停損上移的必要條件：浮盈達 +1R 或 1.0×ATR(1D)。

純函式模組：不做 I/O。本閘門只是「必要條件」，由呼叫端疊加在既有觸發條件之上。
任一可用項達標即允許；兩項都不可用（缺值、非有限值、布林、非正值）一律不允許。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Optional, TypeGuard

# 允許上移保本停損的最低浮盈倍數（R 或 ATR(1D)）
BREAKEVEN_MIN_UNREALIZED_R: float = 1.0
BREAKEVEN_MIN_ATR_MULTIPLE: float = 1.0
_TOLERANCE: float = 1e-9
_BLOCKED_REASON: str = "未達 +1R 或 1.0×ATR(1D)，維持初始停損"


@dataclass(frozen=True)
class BreakevenGate:
    """保本閘門結果；`unrealized_r`／`gain_atr_multiple` 不可用時為 None。"""

    allowed: bool
    unrealized_r: Optional[float]
    gain_atr_multiple: Optional[float]
    reason: str


def _positive(value: Optional[float]) -> TypeGuard[float]:
    return (
        value is not None
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def can_move_breakeven_stop(
    *,
    entry_price: Optional[float],
    current_price: Optional[float],
    initial_stop: Optional[float],
    atr_1d: Optional[float],
    side: Literal["LONG", "SHORT"] = "LONG",
) -> BreakevenGate:
    """判定浮盈是否足以把停損上移至保本價。

    `initial_stop` 必須是進場當下的初始停損，不得傳入之後上移過的停損。
    """
    unrealized_r: Optional[float] = None
    gain_atr: Optional[float] = None
    if (
        side in ("LONG", "SHORT")
        and _positive(entry_price)
        and _positive(current_price)
    ):
        direction = 1.0 if side == "LONG" else -1.0
        gain = (current_price - entry_price) * direction
        if _positive(initial_stop):
            risk = (entry_price - initial_stop) * direction
            if risk > 0:
                unrealized_r = gain / risk
        if _positive(atr_1d):
            gain_atr = gain / atr_1d

    allowed = (
        unrealized_r is not None
        and unrealized_r >= BREAKEVEN_MIN_UNREALIZED_R - _TOLERANCE
    ) or (gain_atr is not None and gain_atr >= BREAKEVEN_MIN_ATR_MULTIPLE - _TOLERANCE)
    parts: list[str] = []
    if unrealized_r is not None:
        parts.append(f"{unrealized_r:+.2f}R")
    if gain_atr is not None:
        parts.append(f"{gain_atr:+.2f}×ATR(1D)")
    values = f"（目前 {'、'.join(parts)}）" if parts else ""
    reason = f"浮盈已達保本下限{values}" if allowed else f"{_BLOCKED_REASON}{values}"
    return BreakevenGate(allowed, unrealized_r, gain_atr, reason)
