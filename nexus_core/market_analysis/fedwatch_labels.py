"""FedWatch 降息側定價的呈現標籤（純函式，不做 I/O）。

`/market` 與盤前簡報共用同一套判斷，避免兩處各自為政。
"""

from __future__ import annotations

from typing import Optional

# PRE_CALIBRATION／僅呈現：降息機率達此值才稱「降息確立」，不接任何閘門。
FEDWATCH_CUT_CONFIRMED_PCT: float = 70.0


def cut_label(prob_cut: Optional[float], prob_maintain: Optional[float]) -> str:
    """依降息／維持機率（百分比）回傳降息側的標籤。

    降息達 `FEDWATCH_CUT_CONFIRMED_PCT` 為「降息確立」；缺降息值，或降息高於
    維持（維持缺值視為 0）為「降息傾向」；其餘為「均衡定價」。
    """
    if prob_cut is None:
        return "降息傾向"
    if prob_cut >= FEDWATCH_CUT_CONFIRMED_PCT:
        return "降息確立"
    if prob_cut > (prob_maintain if prob_maintain is not None else 0.0):
        return "降息傾向"
    return "均衡定價"
