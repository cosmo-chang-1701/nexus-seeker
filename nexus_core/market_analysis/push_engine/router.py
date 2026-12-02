"""v2.2 大盤體制路由器（Regime C / A / B）。

純函式模組：不做 I/O、不讀資料庫、不連網、不呼叫 datetime.now()。
判定順序嚴格為 if / elif / else：C（深層破位）→ A（Flip 之上）→ B（其餘）。
輸入不足以判定時回傳 UNKNOWN，所有通道旗標皆為 False（fail-closed）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Optional

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    TIER1_PSQ_MAX_PCT,
    TIER1_PSQ_MIN_PCT,
)
from market_analysis.index_microstructure import (
    DEEP_BREAKDOWN_MIN_VIX,
    DEEP_BREAKDOWN_MIN_VTS,
    GAMMA_FLIP_DEEP_BREACH_PCT,
    compute_gamma_flip_breach_pct,
    is_deep_breakdown_triple_lock,
)

# ── 門檻（皆沿用既有常數，不重複寫數字）──────────────────────────────
REGIME_C_MAX_BUFFER_PCT: float = -GAMMA_FLIP_DEEP_BREACH_PCT
REGIME_C_MIN_VIX: float = DEEP_BREAKDOWN_MIN_VIX
REGIME_C_MIN_VTS_EXCLUSIVE: float = DEEP_BREAKDOWN_MIN_VTS
REGIME_A_MIN_BUFFER_PCT: float = 0.0
UNLOCK_FULL_CC_MIN_BUFFER_PCT: float = 1.5
_EPS: float = 1e-9


Regime = Literal["A", "B", "C", "UNKNOWN"]


@dataclass(frozen=True)
class RegimeDecision:
    """體制路由結果與各通道許可旗標。"""

    regime: Regime
    spx_buffer_pct: Optional[float]
    unlock_full_cc: bool
    allow_channel1: bool
    allow_channel2: bool
    allow_channel3: bool
    allow_minus3x: bool
    allow_inverse_etf: bool
    minus1x_band_pct: Optional[tuple[float, float]]
    reasons: tuple[str, ...]


def compute_spx_buffer_pct(
    spot: Optional[float], gamma_flip: Optional[float]
) -> Optional[float]:
    """緩衝 = (現貨 − Flip) / Flip，以百分比表示；輸入無效回傳 None。"""
    breach = compute_gamma_flip_breach_pct(spot, gamma_flip)
    if breach is None:
        return None
    return -breach


def _is_known(value: Optional[float]) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _unknown(buffer: Optional[float], reason: str) -> RegimeDecision:
    return RegimeDecision(
        regime="UNKNOWN",
        spx_buffer_pct=buffer,
        unlock_full_cc=False,
        allow_channel1=False,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(reason,),
    )


def route_regime(
    spot: Optional[float],
    gamma_flip: Optional[float],
    vix: Optional[float],
    vts_ratio: Optional[float],
    cc_open_blocked: Optional[bool],
) -> RegimeDecision:
    """依 SPX（SPY 代理）相對 Gamma Flip 的緩衝與 VIX／VTS 路由體制。

    cc_open_blocked 為 None（未知）視同被擋。
    """
    buffer = compute_spx_buffer_pct(spot, gamma_flip)
    if buffer is None:
        return _unknown(
            None, "SPX 緩衝無法計算（現貨或 Gamma Flip 缺失／無效），體制未知"
        )

    buf_txt = f"{buffer:+.2f}%"

    if is_deep_breakdown_triple_lock(vix, vts_ratio, spot, gamma_flip):
        return RegimeDecision(
            regime="C",
            spx_buffer_pct=buffer,
            unlock_full_cc=False,
            allow_channel1=False,
            allow_channel2=False,
            allow_channel3=False,
            allow_minus3x=True,
            allow_inverse_etf=True,
            minus1x_band_pct=None,
            reasons=(
                f"體制 C：緩衝 {buf_txt} 低於 {REGIME_C_MAX_BUFFER_PCT:+.1f}%，"
                f"VIX {float(vix or 0.0):.2f} ≥ {REGIME_C_MIN_VIX:.1f}，"
                f"VTS {float(vts_ratio or 0.0):.3f} > {REGIME_C_MIN_VTS_EXCLUSIVE:.2f}；"
                "封鎖通道 1／2／3，開放 P0 避險路徑",
            ),
        )

    # 深層破位但 VIX／VTS 未知：無法排除 C，不能誤判為 B。
    if buffer < REGIME_C_MAX_BUFFER_PCT - _EPS and not (
        _is_known(vix) and _is_known(vts_ratio)
    ):
        return _unknown(
            buffer,
            f"緩衝 {buf_txt} 已深層破位，但 VIX 或 VTS 未知，無法判定是否為體制 C",
        )

    if buffer >= REGIME_A_MIN_BUFFER_PCT:
        unlock = buffer > UNLOCK_FULL_CC_MIN_BUFFER_PCT + _EPS and (
            cc_open_blocked is False
        )
        if unlock:
            cc_txt = "已解鎖完整 CC"
        elif cc_open_blocked is False:
            cc_txt = "緩衝未超過解鎖門檻，不解鎖完整 CC"
        else:
            cc_txt = "CC 開倉被擋或未知，不解鎖完整 CC"
        return RegimeDecision(
            regime="A",
            spx_buffer_pct=buffer,
            unlock_full_cc=unlock,
            allow_channel1=True,
            allow_channel2=False,
            allow_channel3=False,
            allow_minus3x=False,
            allow_inverse_etf=False,
            minus1x_band_pct=None,
            reasons=(
                f"體制 A：緩衝 {buf_txt} ≥ {REGIME_A_MIN_BUFFER_PCT:.1f}%，"
                f"僅開放通道 1；{cc_txt}",
            ),
        )

    return RegimeDecision(
        regime="B",
        spx_buffer_pct=buffer,
        unlock_full_cc=False,
        allow_channel1=False,
        allow_channel2=True,
        allow_channel3=True,
        allow_minus3x=False,
        allow_inverse_etf=True,
        minus1x_band_pct=(TIER1_PSQ_MIN_PCT, TIER1_PSQ_MAX_PCT),
        reasons=(
            f"體制 B：緩衝 {buf_txt} 位於 Flip 下方但未達體制 C；"
            "開放通道 2／3，封鎖通道 1 與 −3x，僅允許 −1x（PSQ／SH）",
        ),
    )
