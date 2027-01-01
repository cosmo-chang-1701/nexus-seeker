"""個股進場股數的純規則：上限解析、日線停損與股數三取小。

葉模組：只匯入標準函式庫、`regime_profile` 與 `hy_oas_throttle`；不做 I/O、不讀資料庫、
不呼叫 `now()`。缺值、NaN、inf 一律 fail-closed（無上限／無停損／0 股）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Optional, TypeGuard

from market_analysis.hy_oas_throttle import TIER_NORMAL, TIER_SYSTEMIC, HyOasTier
from market_analysis.regime_profile import RegimeRiskProfile

# 上限（皆為佔 NAV %）
AGGRESSIVE_BATCH_CAP_PCT: float = 8.0
AGGRESSIVE_MAX_RISK_PCT: float = 1.0
AGGRESSIVE_HALVED_BATCH_CAP_PCT: float = 4.0
AGGRESSIVE_HALVED_MAX_RISK_PCT: float = 0.5
AGGRESSIVE_SINGLE_NAME_CAP_PCT: float = 25.0
AGGRESSIVE_FORMAL_SINGLE_NAME_CAP_PCT: float = 33.0
CONSERVATIVE_BATCH_CAP_PCT: float = 4.0
CONSERVATIVE_MAX_RISK_PCT: float = 0.5
CONSERVATIVE_HALVED_BATCH_CAP_PCT: float = 2.5
CONSERVATIVE_HALVED_MAX_RISK_PCT: float = 0.25
CONSERVATIVE_SINGLE_NAME_CAP_PCT: float = 15.0
# HY OAS 非綠燈（含層級未知）的單一個股上限
THROTTLED_SINGLE_NAME_CAP_PCT: float = 6.0
# SPX 緩衝低於此值（%）時半額
HALVE_SPX_BUFFER_PCT: float = 0.50

# 日線停損；與 position_tiers 的 Tier 2 常數相等（由測試釘住）
DAILY_STOP_ATR_MULTIPLE: float = 1.5
DAILY_STOP_FLOOR_RATIO: float = 0.915
# 日線 ATR 低於等於此值視為佔位值
ATR_PLACEHOLDER_MAX: float = 0.01

_BUFFER_EPS = 1e-9
# 無條件捨去前的浮點容差（股）
_FLOOR_EPS = 1e-7
# 進位到分之前的浮點容差（分）
_CENT_EPS = 1e-7

_CANDIDATE_LABELS: dict[str, str] = {
    "legacy": "原通道股數",
    "risk": "單筆風險",
    "batch": "首批上限",
    "single_name": "單一個股上限",
    "correlation": "主題／板塊剩餘額度",
}


@dataclass(frozen=True)
class SizingLimits:
    """單筆進場適用的上限（佔 NAV %）。"""

    batch_cap_pct: float
    max_risk_pct: float
    single_name_cap_pct: float
    halved: bool
    halve_reasons: tuple[str, ...]


@dataclass(frozen=True)
class EntrySizingInputs:
    """股數計算所需的市場資料；None 代表缺值。"""

    atr_1d: Optional[float]
    structural_low: Optional[float]
    is_quad_witching: bool


@dataclass(frozen=True)
class SizedEntry:
    """股數三取小結果；shares < 1 時 reasons 必非空。"""

    shares: int
    candidates: Mapping[str, int]
    bottleneck: Optional[str]
    reasons: tuple[str, ...]
    note: str


def _finite(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _positive(value: object) -> TypeGuard[float]:
    return _finite(value) and value > 0


def resolve_sizing_limits(
    profile: RegimeRiskProfile,
    *,
    hy_oas_tier: Optional[HyOasTier],
    spx_buffer_pct: Optional[float],
    is_quad_witching: bool,
    aggressive_formal: bool = False,
) -> Optional[SizingLimits]:
    """依參數組、HY OAS 層級、SPX 緩衝與四巫日解析上限。

    系統性壓力或 SPX 緩衝缺值時回傳 None（不得計算股數）。
    HY OAS 非綠燈（含未知）一律套用基準組列，單一個股上限收斂至 6%。
    """
    if hy_oas_tier == TIER_SYSTEMIC or not _finite(spx_buffer_pct):
        return None

    halve_reasons: list[str] = []
    if is_quad_witching:
        halve_reasons.append("四巫日")
    if spx_buffer_pct < HALVE_SPX_BUFFER_PCT - _BUFFER_EPS:
        halve_reasons.append(
            f"SPX 緩衝 {spx_buffer_pct:+.2f}% < +{HALVE_SPX_BUFFER_PCT:.2f}%"
        )
    halved = bool(halve_reasons)

    throttled = hy_oas_tier != TIER_NORMAL
    if profile.name == "AGGRESSIVE" and not throttled:
        batch = AGGRESSIVE_HALVED_BATCH_CAP_PCT if halved else AGGRESSIVE_BATCH_CAP_PCT
        risk = AGGRESSIVE_HALVED_MAX_RISK_PCT if halved else AGGRESSIVE_MAX_RISK_PCT
        single = (
            AGGRESSIVE_FORMAL_SINGLE_NAME_CAP_PCT
            if aggressive_formal
            else AGGRESSIVE_SINGLE_NAME_CAP_PCT
        )
    else:
        batch = (
            CONSERVATIVE_HALVED_BATCH_CAP_PCT if halved else CONSERVATIVE_BATCH_CAP_PCT
        )
        risk = CONSERVATIVE_HALVED_MAX_RISK_PCT if halved else CONSERVATIVE_MAX_RISK_PCT
        single = (
            THROTTLED_SINGLE_NAME_CAP_PCT
            if throttled
            else CONSERVATIVE_SINGLE_NAME_CAP_PCT
        )
    return SizingLimits(
        batch_cap_pct=batch,
        max_risk_pct=risk,
        single_name_cap_pct=single,
        halved=halved,
        halve_reasons=tuple(halve_reasons),
    )


def compute_daily_stop(
    entry: Optional[float],
    atr_1d: Optional[float],
    structural_low: Optional[float],
    channel_stop: Optional[float],
    *,
    min_width_pct: float,
) -> Optional[float]:
    """日線停損：max(通道停損, min(日線停損, 最小寬度價位))，無條件進位到分。

    日線停損 = max(進場價 − 1.5×ATR, 結構低點, 進場價×0.915)。
    任一輸入缺值或無效、ATR 為佔位值、結構低點或通道停損不低於進場價，
    或進位後無法低於進場價時回傳 None。
    """
    if not (
        _positive(entry)
        and _positive(atr_1d)
        and _positive(structural_low)
        and _positive(channel_stop)
        and _positive(min_width_pct)
    ):
        return None
    if atr_1d <= ATR_PLACEHOLDER_MAX or structural_low >= entry:
        return None
    if channel_stop >= entry:
        return None
    daily = max(
        entry - DAILY_STOP_ATR_MULTIPLE * atr_1d,
        structural_low,
        entry * DAILY_STOP_FLOOR_RATIO,
    )
    stop = max(channel_stop, min(daily, entry * (1.0 - min_width_pct / 100.0)))
    rounded = math.ceil(stop * 100.0 - _CENT_EPS) / 100.0
    if not 0 < rounded < entry:
        return None
    return rounded


def _floor_shares(raw: float) -> Optional[int]:
    """無條件捨去（含浮點容差），負值歸 0；非有限值回傳 None。"""
    if not math.isfinite(raw):
        return None
    return max(0, math.floor(raw + _FLOOR_EPS))


def _unsized(reason: str) -> SizedEntry:
    return SizedEntry(
        shares=0,
        candidates={},
        bottleneck=None,
        reasons=(reason,),
        note=f"無法計算股數：{reason}",
    )


def size_entry(
    *,
    legacy_shares: Optional[int],
    entry: Optional[float],
    stop: Optional[float],
    nav: Optional[float],
    held_qty: Optional[float],
    limits: Optional[SizingLimits],
    correlation_remaining_usd: Optional[float] = None,
    correlation_label: str = "",
) -> SizedEntry:
    """股數取原通道股數、單筆風險、首批上限、單一個股剩餘額度與主題／板塊剩餘額度最小者。

    `correlation_remaining_usd`（美元）為 None 代表不適用（豁免標的）；非有限值或負值為 0 股。
    `correlation_label` 為其瓶頸說明。其他任一輸入缺值或無效即回傳 0 股並附原因。
    """
    if limits is None:
        return _unsized("部位上限無法解析（fail-closed）")
    if not _finite(legacy_shares) or legacy_shares < 0:
        return _unsized("原通道股數缺值或無效（fail-closed）")
    if not _positive(entry):
        return _unsized("進場價缺值或無效（fail-closed）")
    if not _positive(stop) or stop >= entry:
        return _unsized("停損價缺值或未低於進場價（fail-closed）")
    if not _positive(nav):
        return _unsized("總資產（NAV）缺值或無效（fail-closed）")
    if not _finite(held_qty):
        return _unsized("現有持股數缺值或無效（fail-closed）")
    if not (
        _positive(limits.batch_cap_pct)
        and _positive(limits.max_risk_pct)
        and _positive(limits.single_name_cap_pct)
    ):
        return _unsized("部位上限無效（fail-closed）")

    raws: dict[str, float] = {
        "legacy": float(legacy_shares),
        "risk": nav * limits.max_risk_pct / 100.0 / (entry - stop),
        "batch": nav * limits.batch_cap_pct / 100.0 / entry,
        "single_name": (
            nav * limits.single_name_cap_pct / 100.0 - abs(held_qty) * entry
        )
        / entry,
    }
    labels = dict(_CANDIDATE_LABELS)
    if correlation_label:
        labels["correlation"] = correlation_label
    if correlation_remaining_usd is not None:
        room = correlation_remaining_usd
        raws["correlation"] = room / entry if _positive(room) else 0.0

    candidates: dict[str, int] = {}
    for key, raw in raws.items():
        floored = _floor_shares(raw)
        if floored is None:
            return _unsized(f"{labels[key]}股數無法計算（fail-closed）")
        candidates[key] = floored

    bottleneck = min(candidates, key=lambda k: candidates[k])
    shares = candidates[bottleneck]

    reasons: tuple[str, ...] = ()
    if shares < 1:
        reasons = tuple(
            f"{labels[k]}不足 1 股" for k, count in candidates.items() if count < 1
        )

    listed = "／".join(f"{labels[k]} {count}" for k, count in candidates.items())
    note = f"建議股數 {shares}（{listed} 取最小；瓶頸：{labels[bottleneck]}）"
    if limits.halved:
        note += f"；半額：{'、'.join(limits.halve_reasons)}"
    return SizedEntry(
        shares=shares,
        candidates=candidates,
        bottleneck=bottleneck,
        reasons=reasons,
        note=note,
    )
