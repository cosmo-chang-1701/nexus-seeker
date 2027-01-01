"""v2.2 大盤體制路由器（Regime C / A / B）。

純函式模組：不做 I/O、不讀資料庫、不連網、不呼叫 datetime.now()。
判定順序嚴格為 if / elif / else：C（深層破位）→ A（Flip 之上）→ B（其餘）。
輸入不足以判定時回傳 UNKNOWN，所有通道旗標皆為 False（fail-closed）。
通道 4 的 MDD 門檻取自 `guard_profile`（與燈號同一組），省略時為基準組。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal, Optional

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    TIER1_PSQ_MAX_PCT,
    TIER1_PSQ_MIN_PCT,
)
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    effective_throttle_tier,
    tier_badge,
)
from market_analysis.index_microstructure import (
    DEEP_BREAKDOWN_MIN_VIX,
    DEEP_BREAKDOWN_MIN_VTS,
    GAMMA_FLIP_DEEP_BREACH_PCT,
    compute_gamma_flip_breach_pct,
    is_deep_breakdown_triple_lock,
)
from market_analysis.mdd_guard import MDD_RED_DD, MDD_YELLOW_DD
from market_analysis.regime_hysteresis import RegimePhase
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.spx_flip_buffer import BufferResolution

# ── 門檻（皆沿用既有常數，不重複寫數字）──────────────────────────────
REGIME_C_MAX_BUFFER_PCT: float = -GAMMA_FLIP_DEEP_BREACH_PCT
REGIME_C_MIN_VIX: float = DEEP_BREAKDOWN_MIN_VIX
REGIME_C_MIN_VTS_EXCLUSIVE: float = DEEP_BREAKDOWN_MIN_VTS
REGIME_A_MIN_BUFFER_PCT: float = 0.0
UNLOCK_AGGRESSIVE_EQUITY_MIN_BUFFER_PCT: float = 1.0
UNLOCK_FULL_CC_MIN_BUFFER_PCT: float = 1.5
CH4_MDD_CLOSE_THRESHOLD: float = MDD_YELLOW_DD
CH4_MDD_RED_THRESHOLD: float = MDD_RED_DD
_EPS: float = 1e-9
HY_OAS_UNAVAILABLE_LABEL: str = "HY OAS 資料不可用（保守處理）"
# 以解析後緩衝反推等值現價時，Flip 缺值所用的參考值
_REFERENCE_FLIP: float = 100.0


Regime = Literal["A", "B", "C", "UNKNOWN"]
RegimeBZone = Literal["SHALLOW", "DEEP"]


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
    allow_channel4: bool = False
    regime_b_zone: Optional[RegimeBZone] = None
    ch4_reduced_sizing: bool = False
    unlock_aggressive_equity: bool = False
    hy_oas_tier: Optional[HyOasTier] = None
    suspected_regime_c: bool = False
    phase: Optional[RegimePhase] = None
    hysteresis_alert: bool = False
    cross_tier_gate: bool = False
    buffer_fail_safe_applied: bool = False
    panel_buffers: tuple[tuple[str, float], ...] = ()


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


def relabel_unavailable_hy(
    reasons: tuple[str, ...], *, hy_oas_available: bool
) -> tuple[str, ...]:
    """HY OAS 不可用時，將沿用黃燈限制產生的原因文字中的燈號改為資料不可用。"""
    if hy_oas_available:
        return reasons
    badge = f"HY OAS {tier_badge(TIER_CAUTION)}"
    return tuple(r.replace(badge, HY_OAS_UNAVAILABLE_LABEL) for r in reasons)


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


def _mdd_blocks_ch4(
    rolling_30d_mdd: Optional[float],
    mdd_level: Optional[str],
    *,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> bool:
    """MDD 處於黃／紅燈，或 30 日滾動回撤 ≤ guard 黃燈線時，阻擋通道 4 新倉。"""
    if mdd_level in ("YELLOW_COOLDOWN", "RED_LOCKOUT"):
        return True
    if (
        rolling_30d_mdd is not None
        and not isinstance(rolling_30d_mdd, bool)
        and math.isfinite(rolling_30d_mdd)
        and rolling_30d_mdd <= guard_profile.mdd_yellow_dd + _EPS
    ):
        return True
    return False


def _vts_blocks_ch4(vts_ratio: Optional[float]) -> bool:
    """VTS > 1.00（期限結構倒掛）或 VTS 未知（fail-closed）時阻擋通道 4 新倉。"""
    if not _is_known(vts_ratio):
        return True
    assert vts_ratio is not None
    return float(vts_ratio) > REGIME_C_MIN_VTS_EXCLUSIVE + _EPS


def _vts_block_reason(vts_ratio: Optional[float]) -> str:
    """通道 4 因 VTS 封鎖時的原因文字（僅在 `_vts_blocks_ch4` 為真時呼叫）。"""
    if not _is_known(vts_ratio):
        return "VTS 未知，封鎖通道 4 新倉（fail-closed）"
    assert vts_ratio is not None
    return (
        f"VTS {float(vts_ratio):.3f} > {REGIME_C_MIN_VTS_EXCLUSIVE:.2f}"
        "（期限倒掛），封鎖通道 4 新倉"
    )


def _apply_hy_oas_overlay(
    decision: RegimeDecision,
    *,
    vts_ratio: Optional[float],
    hy_oas_tier: Optional[HyOasTier],
    hy_oas_hysteresis_locked: bool,
    hy_oas_available: bool = True,
) -> RegimeDecision:
    """疊加 HY OAS 節流閥（只收緊不放寬，絕不削弱既有體制 C／UNKNOWN／VTS／MDD）。"""
    if hy_oas_tier is None and not hy_oas_hysteresis_locked:
        return decision
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    reasons = list(decision.reasons)
    allow_ch1 = decision.allow_channel1
    allow_ch2 = decision.allow_channel2
    allow_ch3 = decision.allow_channel3
    allow_ch4 = decision.allow_channel4
    ch4_reduced = decision.ch4_reduced_sizing
    unlock_eq = decision.unlock_aggressive_equity
    suspected_c = decision.suspected_regime_c
    hy_label = (
        f"HY OAS {tier_badge(eff_tier)}"
        if hy_oas_available
        else HY_OAS_UNAVAILABLE_LABEL
    )

    if eff_tier in (TIER_CAUTION, TIER_REDUCE):
        unlock_eq = False
        if _vts_blocks_ch4(vts_ratio):
            allow_ch4 = False
            ch4_reduced = False
        lock_note = (
            "（遲滯鎖定）" if hy_oas_hysteresis_locked and hy_oas_available else ""
        )
        reasons.append(
            f"{hy_label}{lock_note}：鎖定積極權益解鎖"
            "（VTS > 1.00 或未知時封鎖通道 4 新倉）"
        )
    elif eff_tier == TIER_SYSTEMIC:
        allow_ch1 = False
        allow_ch2 = False
        allow_ch3 = False
        allow_ch4 = False
        ch4_reduced = False
        unlock_eq = False
        suspected_c = True
        reasons.append(
            f"{hy_label}：全面封鎖 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 新倉並進入全域防禦（高度疑似體制 C 風險）"
        )

    return replace(
        decision,
        allow_channel1=allow_ch1,
        allow_channel2=allow_ch2,
        allow_channel3=allow_ch3,
        allow_channel4=allow_ch4,
        ch4_reduced_sizing=ch4_reduced,
        unlock_aggressive_equity=unlock_eq,
        reasons=tuple(reasons),
        hy_oas_tier=eff_tier,
        suspected_regime_c=suspected_c,
    )


def _prices_for_buffer(
    buffer_pct: Optional[float], gamma_flip: Optional[float]
) -> tuple[Optional[float], Optional[float]]:
    """解析後緩衝（百分點）對應的等值（現價, Flip）；緩衝缺值回 (None, None)。"""
    if buffer_pct is None or not _is_known(buffer_pct):
        return None, None
    flip = _REFERENCE_FLIP
    if gamma_flip is not None and compute_spx_buffer_pct(gamma_flip, gamma_flip) == 0:
        flip = float(gamma_flip)
    return flip * (1.0 + buffer_pct / 100.0), flip


def route_regime(
    spot: Optional[float],
    gamma_flip: Optional[float],
    vix: Optional[float],
    vts_ratio: Optional[float],
    cc_open_blocked: Optional[bool],
    *,
    rolling_30d_mdd: Optional[float] = None,
    mdd_level: Optional[str] = None,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    hy_oas_available: bool = True,
    buffer: Optional[BufferResolution] = None,
) -> RegimeDecision:
    """依 SPX（SPY 代理）相對 Gamma Flip 的緩衝與 VIX／VTS 路由體制。

    cc_open_blocked 為 None（未知）視同被擋；體制 B 另區分淺負（-1.0% ≤ 緩衝 < 0%）與深負（< -1.0%）。
    體制 A 與體制 B 淺負在 VTS ≤ 1.00 且 MDD 健康時允許通道 4 全額零股新倉（VTS 未知視同封鎖）；
    體制 B 深負在未觸發體制 C、VTS ≤ 1.00 且 MDD 健康時開放減半零股額度（ch4_reduced_sizing=True）；
    任一區若 VTS > 1.00（期限倒掛）或 30 日 MDD ≤ guard 黃燈線／黃紅燈，皆封鎖通道 4 新倉。

    給定 `buffer`（跨面板解析結果）時，所有緩衝判斷改用其有效值，`spot` 不採用；
    有效值缺值視為體制未知。
    """
    if buffer is not None:
        spot, gamma_flip = _prices_for_buffer(buffer.effective_buffer_pct, gamma_flip)
    decision = _route_by_prices(
        spot,
        gamma_flip,
        vix,
        vts_ratio,
        cc_open_blocked,
        rolling_30d_mdd=rolling_30d_mdd,
        mdd_level=mdd_level,
        guard_profile=guard_profile,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        hy_oas_available=hy_oas_available,
    )
    if buffer is None:
        return decision
    return replace(
        decision,
        spx_buffer_pct=(
            None if decision.spx_buffer_pct is None else buffer.effective_buffer_pct
        ),
        buffer_fail_safe_applied=buffer.fail_safe_applied,
        panel_buffers=buffer.panel_buffers,
    )


def _route_by_prices(
    spot: Optional[float],
    gamma_flip: Optional[float],
    vix: Optional[float],
    vts_ratio: Optional[float],
    cc_open_blocked: Optional[bool],
    *,
    rolling_30d_mdd: Optional[float],
    mdd_level: Optional[str],
    guard_profile: RegimeRiskProfile,
    hy_oas_tier: Optional[HyOasTier],
    hy_oas_hysteresis_locked: bool,
    hy_oas_available: bool,
) -> RegimeDecision:
    buffer = compute_spx_buffer_pct(spot, gamma_flip)
    if buffer is None:
        return _apply_hy_oas_overlay(
            _unknown(
                None, "SPX 緩衝無法計算（現貨或 Gamma Flip 缺失／無效），體制未知"
            ),
            vts_ratio=vts_ratio,
            hy_oas_tier=hy_oas_tier,
            hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
            hy_oas_available=hy_oas_available,
        )

    buf_txt = f"{buffer:+.2f}%"

    if is_deep_breakdown_triple_lock(vix, vts_ratio, spot, gamma_flip):
        return _apply_hy_oas_overlay(
            RegimeDecision(
                regime="C",
                spx_buffer_pct=buffer,
                unlock_full_cc=False,
                allow_channel1=False,
                allow_channel2=False,
                allow_channel3=False,
                allow_minus3x=False,
                allow_inverse_etf=False,
                minus1x_band_pct=None,
                reasons=(
                    f"體制 C：緩衝 {buf_txt} 低於 {REGIME_C_MAX_BUFFER_PCT:+.1f}%，"
                    f"VIX {float(vix or 0.0):.2f} ≥ {REGIME_C_MIN_VIX:.1f}，"
                    f"VTS {float(vts_ratio or 0.0):.3f} > {REGIME_C_MIN_VTS_EXCLUSIVE:.2f}；"
                    "封鎖 Tier 1／第 0 段探針／RS 龍頭零股／通道 4，不建議任何 −3x 反向 ETF",
                ),
                allow_channel4=False,
                regime_b_zone=None,
            ),
            vts_ratio=vts_ratio,
            hy_oas_tier=hy_oas_tier,
            hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
            hy_oas_available=hy_oas_available,
        )

    # 深層破位但 VIX／VTS 未知：無法排除 C，不能誤判為 B。
    if buffer < REGIME_C_MAX_BUFFER_PCT - _EPS and not (
        _is_known(vix) and _is_known(vts_ratio)
    ):
        return _apply_hy_oas_overlay(
            _unknown(
                buffer,
                f"緩衝 {buf_txt} 已深層破位，但 VIX 或 VTS 未知，無法判定是否為體制 C",
            ),
            vts_ratio=vts_ratio,
            hy_oas_tier=hy_oas_tier,
            hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
            hy_oas_available=hy_oas_available,
        )

    mdd_blocked = _mdd_blocks_ch4(
        rolling_30d_mdd, mdd_level, guard_profile=guard_profile
    )
    vts_blocked = _vts_blocks_ch4(vts_ratio)

    if buffer >= REGIME_A_MIN_BUFFER_PCT:
        unlock = buffer > UNLOCK_FULL_CC_MIN_BUFFER_PCT + _EPS and (
            cc_open_blocked is False
        )
        unlock_equity = (
            buffer > UNLOCK_AGGRESSIVE_EQUITY_MIN_BUFFER_PCT + _EPS and not vts_blocked
        )
        if unlock:
            cc_txt = "已解鎖完整 CC"
        elif cc_open_blocked is False:
            cc_txt = "緩衝未超過解鎖門檻，不解鎖完整 CC"
        else:
            cc_txt = "CC 開倉被擋或未知，不解鎖完整 CC"
        if unlock_equity:
            eq_txt = "已解鎖積極權益"
        elif vts_blocked:
            eq_txt = "VTS > 1.00 或未知，未解鎖積極權益"
        else:
            eq_txt = "緩衝未超過積極權益門檻，未解鎖積極權益"
        reasons_a: list[str] = [
            f"體制 A：緩衝 {buf_txt} ≥ {REGIME_A_MIN_BUFFER_PCT:.1f}%，"
            f"僅開放 Tier 1；{cc_txt}；{eq_txt}"
        ]
        if vts_blocked:
            reasons_a.append(_vts_block_reason(vts_ratio))
        if mdd_blocked:
            reasons_a.append("30 日 MDD 觸及警戒或燈號阻擋，封鎖通道 4 新倉")
        return _apply_hy_oas_overlay(
            RegimeDecision(
                regime="A",
                spx_buffer_pct=buffer,
                unlock_full_cc=unlock,
                allow_channel1=True,
                allow_channel2=False,
                allow_channel3=False,
                allow_minus3x=False,
                allow_inverse_etf=False,
                minus1x_band_pct=None,
                reasons=tuple(reasons_a),
                allow_channel4=not mdd_blocked and not vts_blocked,
                regime_b_zone=None,
                ch4_reduced_sizing=False,
                unlock_aggressive_equity=unlock_equity,
            ),
            vts_ratio=vts_ratio,
            hy_oas_tier=hy_oas_tier,
            hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
            hy_oas_available=hy_oas_available,
        )

    zone: RegimeBZone = (
        "SHALLOW" if buffer >= REGIME_C_MAX_BUFFER_PCT - _EPS else "DEEP"
    )
    allow_ch4 = not mdd_blocked and not vts_blocked
    reduced_sizing = allow_ch4 if zone == "DEEP" else False

    reasons_b: list[str] = [
        f"體制 B：緩衝 {buf_txt} 位於 Flip 下方但未達體制 C；"
        "開放第 0 段探針／RS 龍頭零股，封鎖 Tier 1 與 −3x，僅允許 −1x（PSQ／SH）"
    ]
    if zone == "DEEP":
        if vts_blocked:
            reasons_b.append(
                "體制 B 深負區域（< -1.0%）且 VTS 期限倒掛（> 1.00）：封鎖通道 4 新倉（既有通道 4 部位免強平）"
            )
        elif allow_ch4:
            reasons_b.append(
                "體制 B 深負區域（< -1.0%）但 VTS ≤ 1.00（正價差無恐慌）：開放通道 4 減半零股額度（≤ 4.0% NAV、單筆風險 ≤ 0.20% NAV）"
            )
    elif vts_blocked:
        reasons_b.append(_vts_block_reason(vts_ratio))
    if mdd_blocked:
        reasons_b.append("30 日 MDD 觸及警戒或燈號阻擋，封鎖通道 4 新倉")

    return _apply_hy_oas_overlay(
        RegimeDecision(
            regime="B",
            spx_buffer_pct=buffer,
            unlock_full_cc=False,
            allow_channel1=False,
            allow_channel2=True,
            allow_channel3=True,
            allow_minus3x=False,
            allow_inverse_etf=True,
            minus1x_band_pct=(TIER1_PSQ_MIN_PCT, TIER1_PSQ_MAX_PCT),
            reasons=tuple(reasons_b),
            allow_channel4=allow_ch4,
            regime_b_zone=zone,
            ch4_reduced_sizing=reduced_sizing,
        ),
        vts_ratio=vts_ratio,
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        hy_oas_available=hy_oas_available,
    )


def is_channel4_force_liquidate(
    regime: RegimeDecision,
    *,
    rolling_30d_mdd: Optional[float] = None,
    mdd_level: Optional[str] = None,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> tuple[bool, tuple[str, ...]]:
    """判斷既有通道 4 部位是否須立即 P0 清倉轉泊 BOXX。

    體制 C 或 MDD 黃／紅燈（含 30 日回撤 ≤ guard 黃燈線）時強制清倉；
    體制 B 深負區域（DEEP）只要未達體制 C 且 MDD 健康，僅封鎖新倉、不強制平倉。
    """
    reasons: list[str] = []
    if regime.regime == "C":
        reasons.append("體制 C 三鎖觸發：通道 4 既有部位立即 P0 清倉轉泊 BOXX")
    if mdd_level in ("YELLOW_COOLDOWN", "RED_LOCKOUT"):
        reasons.append(f"MDD 燈號為 {mdd_level}：通道 4 既有部位立即 P0 清倉轉泊 BOXX")
    if (
        rolling_30d_mdd is not None
        and not isinstance(rolling_30d_mdd, bool)
        and math.isfinite(rolling_30d_mdd)
        and rolling_30d_mdd <= guard_profile.mdd_yellow_dd + _EPS
    ):
        reasons.append(
            f"30 日滾動 MDD {rolling_30d_mdd * 100:.2f}% ≤ "
            f"{guard_profile.mdd_yellow_dd * 100:.1f}%：通道 4 既有部位立即 P0 清倉轉泊 BOXX"
        )
    return (bool(reasons), tuple(reasons))
