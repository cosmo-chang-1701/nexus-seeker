"""進場幾何：停損距離、R/R、有效天花板、通道 4 動能路徑、通道路由與翻多前哨。

葉節點純函式模組：不做 I/O、不讀資料庫與系統時間、不匯入 `discord`；
不得匯入 `router`、`channel1_right_side`、`channel4_catalyst_rebound` 與 `common`。
公式與常數必須與實盤通道（`evaluate_channel1`／`evaluate_channel4`）一致，
由 parity 測試鎖定。百分比一律為百分點（2.50 即 2.50%）。
缺值與非有限值一律 fail-closed，不當成 0。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Optional

from market_analysis.gex_pin_structure import (
    SUPPORT_FAILURE_MAX_DIST_PCT,
    support_failure_line,
)
from market_analysis.push_engine.ch1_mechanisms import WEEKLY_PIN_NOISE_THRESHOLD
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    effective_confirmed_sto_cap,
)

CH1_STOP_ATR15_MULT: float = 2.5
CH1_STOP_MIN_PCT: float = 2.0
CH1_STOP_MAX_PCT: float = 8.0
CH1_MIN_RR: float = 1.50
CH1_MIN_ROOM_PCT: float = 1.5

CH4_STOP_ATR15_MULT: float = 1.5
CH4_STOP_MIN_PCT: float = 2.5
CH4_STOP_MAX_PCT: float = 8.5
CH4_MIN_RR: float = 1.00
CH4_MIN_ROOM_PCT: float = 2.0

SUPPORT_MAX_DIST_PCT: float = SUPPORT_FAILURE_MAX_DIST_PCT
WEEKLY_PIN_SHARE_MIN: float = WEEKLY_PIN_NOISE_THRESHOLD

CH1_FAR_PUTWALL_MIN_DIST_PCT: float = 3.0  # PRE_CALIBRATION
CH1_FAR_PUTWALL_ATR1D_MULT: float = 0.25  # PRE_CALIBRATION
PRE_FLIP_MAX_DIST_PCT: float = 1.5  # PRE_CALIBRATION
PRE_FLIP_MIN_D_MOMENTUM: float = 20.0  # PRE_CALIBRATION（價格尺度字面值）

_EPS: float = 1e-9
_TICK_CENT: Decimal = Decimal("0.01")

StopChannel = Literal["CH1", "CH4"]
StopBasis = Literal["ATR15", "MIN_PCT", "SUPPORT"]


@dataclass(frozen=True)
class StopGeometry:
    channel: StopChannel
    spot: float
    stop_price: float
    risk_per_share: float
    width_pct: float
    max_width_pct: float
    too_wide: bool
    basis: StopBasis


@dataclass(frozen=True)
class WallRR:
    wall: float
    room_pct: float
    rr: Optional[float]


@dataclass(frozen=True)
class ChannelPreview:
    channel: StopChannel
    stop: Optional[StopGeometry]
    ceiling: Optional[float]
    first_wall: Optional[WallRR]
    ex_weekly: Optional[WallRR]
    min_rr: float
    min_room_pct: float
    passed_geometry: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Ch4MomentumPaths:
    path_a: bool
    path_b: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class PreFlipHit:
    dist_pct: float
    d_momentum: float


def _finite(x: Optional[float]) -> Optional[float]:
    return x if x is not None and math.isfinite(x) else None


def _positive(x: Optional[float]) -> Optional[float]:
    return x if x is not None and math.isfinite(x) and x > 0 else None


def near_support_invalidation(
    profile: Mapping[float, float],
    spot: Optional[float],
    atr_15m: Optional[float],
) -> Optional[float]:
    """現價下方 2.0% 內最高的正 GEX 履約價之失效線（K − 0.5×ATR15）。"""
    s = _positive(spot)
    if s is None:
        return None
    supports = [
        strike
        for strike, gex in profile.items()
        if math.isfinite(strike)
        and math.isfinite(gex)
        and gex > 0
        and strike < s
        and (s - strike) / s * 100.0 < SUPPORT_MAX_DIST_PCT
    ]
    return support_failure_line(max(supports), atr_15m) if supports else None


def ch1_structure_invalidation(
    profile: Mapping[float, float],
    *,
    spot: Optional[float],
    atr_15m: Optional[float],
    put_wall: Optional[float],
    atr_1d: Optional[float],
) -> Optional[float]:
    """Tier 1 結構失效線：近端正 GEX 支撐優先，否則退用遠端負 GEX PutWall。

    PutWall 備援需距現價 > 3.0% 且為負 GEX 節點：失效線 = PutWall − 0.25×ATR1D。
    """
    line = near_support_invalidation(profile, spot, atr_15m)
    if line is not None:
        return line
    s = _positive(spot)
    wall = _positive(put_wall)
    daily_atr = _positive(atr_1d)
    if s is None or wall is None or daily_atr is None or not wall < s:
        return None
    gex = _finite(profile.get(wall))
    if gex is None or not gex < 0:
        return None
    if not (s - wall) / s * 100.0 > CH1_FAR_PUTWALL_MIN_DIST_PCT:
        return None
    return wall - CH1_FAR_PUTWALL_ATR1D_MULT * daily_atr


def _basis(atr_dist: float, min_dist: float, support_dist: float) -> StopBasis:
    widest = max(atr_dist, min_dist, support_dist)
    if atr_dist == widest:
        return "ATR15"
    return "MIN_PCT" if min_dist == widest else "SUPPORT"


def channel_stop_geometry(
    channel: StopChannel,
    *,
    spot: Optional[float],
    atr_15m: Optional[float],
    invalidation_line: Optional[float],
) -> Optional[StopGeometry]:
    """依通道公式計算停損；超寬仍回傳數值（`too_wide`），公式無法定義才回 None。"""
    s = _positive(spot)
    atr = _positive(atr_15m)
    if s is None or atr is None:
        return None
    if channel == "CH1":
        line = _finite(invalidation_line)
        if line is None:
            return None
        atr_dist = CH1_STOP_ATR15_MULT * atr
        min_dist = CH1_STOP_MIN_PCT / 100.0 * s
        risk = max(atr_dist, min_dist, s - line)
        return StopGeometry(
            channel=channel,
            spot=s,
            stop_price=s - risk,
            risk_per_share=risk,
            width_pct=risk / s * 100.0,
            max_width_pct=CH1_STOP_MAX_PCT,
            too_wide=risk > CH1_STOP_MAX_PCT / 100.0 * s + _EPS,
            basis=_basis(atr_dist, min_dist, s - line),
        )
    spot_dec = Decimal(str(s))
    atr_dec = Decimal(str(CH4_STOP_ATR15_MULT)) * Decimal(str(atr))
    min_dec = spot_dec * Decimal(str(CH4_STOP_MIN_PCT)) / Decimal("100")
    support_dec = Decimal("0")
    support = _positive(invalidation_line)
    if support is not None and support < s:
        support_dec = spot_dec - Decimal(str(support))
    raw_dec = max(atr_dec, min_dec, support_dec)
    max_dec = spot_dec * Decimal(str(CH4_STOP_MAX_PCT)) / Decimal("100")
    quantized = raw_dec.quantize(_TICK_CENT, rounding=ROUND_HALF_UP)
    stop_price = round(float(spot_dec - quantized), 2)
    risk = float(spot_dec - Decimal(str(stop_price)))
    limit = max_dec + Decimal("1e-9")
    return StopGeometry(
        channel=channel,
        spot=s,
        stop_price=stop_price,
        risk_per_share=risk,
        width_pct=float(Decimal(str(risk)) / spot_dec * Decimal("100")),
        max_width_pct=CH4_STOP_MAX_PCT,
        too_wide=raw_dec > limit or Decimal(str(risk)) > limit,
        basis=_basis(float(atr_dec), float(min_dec), float(support_dec)),
    )


def first_wall_rr(
    spot: Optional[float],
    risk_per_share: Optional[float],
    wall: Optional[float],
) -> Optional[float]:
    """到牆的報酬風險比；風險或報酬 ≤ 0、或任一值缺失時為 None。"""
    s = _positive(spot)
    risk = _positive(risk_per_share)
    w = _positive(wall)
    if s is None or risk is None or w is None or not w > s:
        return None
    return (w - s) / risk


def room_pct(spot: Optional[float], wall: Optional[float]) -> Optional[float]:
    """到牆的帶號空間百分點；現價或牆位缺失時為 None。"""
    s = _positive(spot)
    w = _positive(wall)
    if s is None or w is None:
        return None
    return (w - s) / s * 100.0


def effective_ceiling(
    call_wall: Optional[float],
    sto_records: Sequence[StoCapRecord],
    spot: Optional[float],
    *,
    as_of: Optional[date] = None,
) -> Optional[float]:
    """min(CallWall, 現價上方已確認 STO 硬封頂)；CallWall 或現價無效時 fail-closed。

    有給 as_of 時忽略到期日早於該日的紀錄（到期當日仍計入）。
    """
    wall = _positive(call_wall)
    s = _positive(spot)
    if wall is None or s is None:
        return None
    if as_of is not None:
        cutoff = as_of.isoformat()
        sto_records = [r for r in sto_records if r.expiry >= cutoff]
    cap = effective_confirmed_sto_cap(sto_records, s)
    return wall if cap is None else min(wall, cap.strike)


def _wall_rr(
    spot: Optional[float], risk: Optional[float], wall: Optional[float]
) -> Optional[WallRR]:
    room = room_pct(spot, wall)
    if room is None or wall is None:
        return None
    return WallRR(wall=wall, room_pct=room, rr=first_wall_rr(spot, risk, wall))


def preview_channel(
    channel: StopChannel,
    *,
    spot: Optional[float],
    atr_15m: Optional[float],
    invalidation_line: Optional[float],
    call_wall: Optional[float],
    sto_records: Sequence[StoCapRecord],
    ex_weekly_call_wall: Optional[float] = None,
    as_of: Optional[date] = None,
) -> ChannelPreview:
    """單一通道的幾何試算：不提早返回，能算的全部算出並列出所有未過原因。"""
    is_ch1 = channel == "CH1"
    label = "Tier 1" if is_ch1 else "通道 4"
    min_rr = CH1_MIN_RR if is_ch1 else CH4_MIN_RR
    min_room = CH1_MIN_ROOM_PCT if is_ch1 else CH4_MIN_ROOM_PCT
    reasons: list[str] = []

    if _positive(spot) is None:
        reasons.append("現價缺失或無效（fail-closed）")
    if _positive(atr_15m) is None:
        reasons.append("ATR15 缺失（fail-closed）")
    if is_ch1 and _finite(invalidation_line) is None:
        reasons.append("結構失效線缺失（Tier 1 fail-closed）")

    stop = channel_stop_geometry(
        channel, spot=spot, atr_15m=atr_15m, invalidation_line=invalidation_line
    )
    if stop is not None:
        if stop.too_wide:
            reasons.append(
                f"停損寬度 {stop.width_pct:.2f}% > {stop.max_width_pct:.1f}%"
            )
        if not stop.stop_price > 0:
            reasons.append("停損價無效（fail-closed）")
    risk = None if stop is None else stop.risk_per_share

    if _positive(call_wall) is None:
        reasons.append("CallWall 缺失（fail-closed）")
    ceiling = effective_ceiling(call_wall, sto_records, spot, as_of=as_of)
    first = _wall_rr(spot, risk, ceiling)
    if first is not None:
        if first.room_pct < min_room - _EPS:
            reasons.append(f"上方空間 {first.room_pct:.2f}% < {min_room:.1f}%")
        if first.rr is None:
            reasons.append(f"{label} 首牆 R/R 無法計算（fail-closed）")
        elif first.rr < min_rr - _EPS:
            reasons.append(f"{label} 首牆 R/R {first.rr:.2f}x < {min_rr:.2f}x")

    ex_weekly: Optional[WallRR] = None
    ex_room = room_pct(spot, ex_weekly_call_wall)
    if ex_room is not None and ex_room > 0:
        ex_weekly = _wall_rr(spot, risk, ex_weekly_call_wall)

    passed = (
        not reasons and stop is not None and first is not None and first.rr is not None
    )
    return ChannelPreview(
        channel=channel,
        stop=stop,
        ceiling=ceiling,
        first_wall=first,
        ex_weekly=ex_weekly,
        min_rr=min_rr,
        min_room_pct=min_room,
        passed_geometry=passed,
        reasons=tuple(reasons),
    )


def ch1_stage1_momentum_ok(
    *,
    w: Optional[float],
    d3: Optional[float],
    d: Optional[float],
    m65: Optional[float],
) -> bool:
    """Tier 1 第一段動能：W、3D、D、65m 皆為有限且 > 0。"""
    return all(_positive(v) is not None for v in (w, d3, d, m65))


def ch4_momentum_paths(
    *,
    d: Optional[float],
    m65: Optional[float],
    m15: Optional[float],
    spot: Optional[float],
    session_vwap: Optional[float],
    d_color: Optional[str] = None,
    d_prev: Optional[float] = None,
    d_green_dot: bool = False,
) -> Ch4MomentumPaths:
    """通道 4 動能路徑。不檢查 W／3D。

    路徑 A：日線動能合格、15m > 0、現價 ≥ VWAP；路徑 B：65m > 0、15m > 0、現價 ≥ VWAP。
    日線動能合格：D 有限且（D > 0，或 D < 0 且顏色 Golden／較前值收斂上升）。
    綠點僅在 D > 0 時有效（已含於 D > 0）；D 為 0、缺失或非有限一律不合格。
    """
    reasons: list[str] = []
    d_converging = (
        d is not None
        and math.isfinite(d)
        and d < 0
        and (
            d_color == "Golden"
            or (d_prev is not None and math.isfinite(d_prev) and d > d_prev)
        )
    )
    d_ok = _positive(d) is not None or d_converging
    m65_ok = _positive(m65) is not None
    m15_ok = _positive(m15) is not None
    s = _positive(spot)
    vwap = _positive(session_vwap)
    above_vwap = s is not None and vwap is not None and s >= vwap - _EPS
    if not m15_ok:
        reasons.append("15 分鐘動能（15m）未轉正或缺失")
    if s is None:
        reasons.append("現價缺失或無效")
    if vwap is None:
        reasons.append("當日 VWAP 缺失或無效")
    elif s is not None and not above_vwap:
        reasons.append("現價低於當日 VWAP")
    if not d_ok:
        reasons.append("路徑 A：日線 D 未大於 0、未由負收斂轉強或缺失")
    if not m65_ok:
        reasons.append("路徑 B：65 分鐘動能（65m）未轉正或缺失")
    common_ok = m15_ok and above_vwap
    return Ch4MomentumPaths(
        path_a=d_ok and common_ok,
        path_b=m65_ok and common_ok,
        reasons=tuple(reasons),
    )


def select_route(
    *,
    regime: str,
    allow_channel1: bool,
    allow_channel4: bool,
    spot: Optional[float],
    gamma_flip: Optional[float],
    ch1_momentum_ok: bool,
    ch1_preview: Optional[ChannelPreview],
) -> Optional[StopChannel]:
    """路由：現價須高於 Gamma Flip；體制 A 且 Tier 1 全過走 CH1，否則允許時走 CH4。"""
    s = _positive(spot)
    flip = _positive(gamma_flip)
    if s is None or flip is None or not s > flip:
        return None
    if (
        regime == "A"
        and allow_channel1 is True
        and ch1_momentum_ok is True
        and ch1_preview is not None
        and ch1_preview.channel == "CH1"
        and ch1_preview.passed_geometry
    ):
        return "CH1"
    return "CH4" if allow_channel4 is True else None


def pre_flip_watch(
    *,
    spot: Optional[float],
    effective_gamma_flip: Optional[float],
    d_momentum: Optional[float],
) -> Optional[PreFlipHit]:
    """翻多前哨：現價在 Flip 下方不到 1.5% 且日線動能 > 20.0（皆為嚴格不等）。"""
    s = _positive(spot)
    flip = _positive(effective_gamma_flip)
    d = _finite(d_momentum)
    if s is None or flip is None or d is None:
        return None
    dist = (flip - s) / s * 100.0
    if not 0 < dist < PRE_FLIP_MAX_DIST_PCT or not d > PRE_FLIP_MIN_D_MOMENTUM:
        return None
    return PreFlipHit(dist_pct=dist, d_momentum=d)
