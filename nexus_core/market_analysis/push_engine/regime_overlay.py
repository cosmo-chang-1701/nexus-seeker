"""把收盤體制狀態套用到盤中路由結果（純函式）。

盤中結果只能比收盤狀態更保守，不得因盤中緩衝提前升級。
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Optional

from market_analysis.hy_oas_throttle import TIER_NORMAL
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.regime_allocation import AGGRESSIVE_MAX_VTS
from market_analysis.regime_hysteresis import (
    DOWNGRADE_BUFFER_PCT,
    REENTRY_BUFFER_PCT,
    RegimeStateSnapshot,
)

_EPS = 1e-9


def _at_reentry(buffer: Optional[float]) -> bool:
    return buffer is not None and buffer >= REENTRY_BUFFER_PCT - _EPS


def _is_micro_break(decision: RegimeDecision, vts_ratio: Optional[float]) -> bool:
    """盤中 B 是否仍符合遲滯警戒態條件（缺值一律不符）。"""
    buffer = decision.spx_buffer_pct
    return (
        buffer is not None
        and DOWNGRADE_BUFFER_PCT - _EPS <= buffer < -_EPS
        and vts_ratio is not None
        and math.isfinite(vts_ratio)
        and vts_ratio <= AGGRESSIVE_MAX_VTS + _EPS
        and decision.hy_oas_tier == TIER_NORMAL
    )


def _alert(decision: RegimeDecision, reason: str) -> RegimeDecision:
    return replace(
        decision,
        regime="A",
        regime_b_zone=None,
        phase="AB_ALERT",
        hysteresis_alert=True,
        cross_tier_gate=True,
        allow_channel1=False,
        allow_channel3=False,
        unlock_aggressive_equity=False,
        allow_inverse_etf=False,
        reasons=decision.reasons + (reason,),
    )


def _hold_b(decision: RegimeDecision, reason: str) -> RegimeDecision:
    return replace(
        decision,
        regime="B",
        regime_b_zone="SHALLOW",
        phase="B_HOLD",
        cross_tier_gate=True,
        allow_channel1=False,
        allow_channel3=False,
        unlock_full_cc=False,
        unlock_aggressive_equity=False,
        allow_inverse_etf=False,
        reasons=decision.reasons + (reason,),
    )


def apply_regime_state(
    decision: RegimeDecision,
    state: RegimeStateSnapshot,
    *,
    vts_ratio: Optional[float],
) -> RegimeDecision:
    """依收盤狀態收緊盤中決策；`vts_ratio` 未知時不得進入遲滯警戒態。"""
    if decision.regime == "C":
        return replace(decision, phase="C")
    if decision.regime == "UNKNOWN":
        return decision

    buffer = decision.spx_buffer_pct
    intraday_a = decision.regime == "A"
    as_b = replace(decision, phase="B", cross_tier_gate=True)
    reentry_txt = f"{REENTRY_BUFFER_PCT:+.2f}%"

    if state.status == "UNREADABLE":
        return (
            _hold_b(decision, "體制收盤紀錄讀取失敗，比照體制 B 處理")
            if intraday_a
            else as_b
        )
    if state.status == "EMPTY":
        if not intraday_a:
            return as_b
        if _at_reentry(buffer):
            return replace(decision, phase="A")
        return _hold_b(
            decision, f"尚無收盤體制紀錄且緩衝未達 {reentry_txt}，比照體制 B 處理"
        )
    if state.status == "STALE":
        if not intraday_a:
            return as_b
        if state.regime == "A" and _at_reentry(buffer):
            return replace(
                decision,
                phase="A",
                unlock_aggressive_equity=False,
                reasons=decision.reasons + ("收盤體制紀錄過期，不解鎖積極權益",),
            )
        return _hold_b(decision, "收盤體制紀錄過期且不足以確認體制 A，比照體制 B 處理")

    # FRESH
    if state.regime == "A":
        alert_state = state.phase == "AB_ALERT"
        if intraday_a:
            if alert_state:
                return _alert(decision, "前一收盤為遲滯警戒態，下次收盤前不解除")
            return replace(decision, phase="A" if _at_reentry(buffer) else "A_HALF")
        if _is_micro_break(decision, vts_ratio):
            return _alert(decision, "盤中單日微破，維持體制 A 遲滯警戒態")
        return replace(
            decision,
            phase="B_PENDING",
            cross_tier_gate=True,
            reasons=decision.reasons + ("盤中跌破遲滯條件，體制 B 待收盤確認",),
        )

    if intraday_a:
        return _hold_b(
            decision,
            f"前一收盤為體制 {state.regime}，緩衝須收盤達 {reentry_txt} "
            "才回體制 A，維持體制 B",
        )
    return as_b
