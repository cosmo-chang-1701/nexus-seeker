"""推播引擎資金守門純規則：體制 A 通道 1 槽位與資金上限、體制 B 雙軌合併上限。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`。缺值一律 fail-closed，系統只做建議。
本模組不得匯入通道 2／3 評估器（它們匯入本模組）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Literal, Mapping, Optional, Sequence, TypeGuard

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
)

MAX_REGIME_A_SLOTS: int = 2
YELLOW_REGIME_A_SLOTS: int = 1
FULL_LOT_SHARES: int = 100
FULL_LOT_MAX_NAV_PCT: float = 45.0
BOXX_MIN_NAV_PCT: float = 40.0
NORMAL_STAGE1_SHARES: int = 30
YELLOW_STAGE1_SHARES: int = 15
REGIME_B_MAX_TOTAL_PCT: float = 22.0
REGIME_B_BOXX_MIN_NAV_PCT: float = 78.0
REGIME_B_MAX_STOP_LOSS_PCT_NAV: float = 1.4
MID_PRICE_MIN: float = 150.0
MID_PRICE_MAX: float = 265.0
CAPITAL_EPS: float = 1e-9

MddLevel = Literal["NORMAL", "YELLOW_COOLDOWN", "RED_LOCKOUT"]

_QTY_EPS: float = 1e-9


@dataclass(frozen=True)
class Ch1Limits:
    stage1_shares: int
    max_slots: int


@dataclass(frozen=True)
class RegimeACheck:
    allowed: bool
    reasons: tuple[str, ...]
    stage1_shares: int
    buy_shares: int
    full_lot_pct: Optional[float]
    boxx_after_pct: Optional[float]
    slots_used: Optional[int]
    slots_max: Optional[int]
    suggested_max_shares: Optional[int]
    mid_price: bool


@dataclass(frozen=True)
class RegimeBCapCheck:
    """體制 B 檢核結果；reason 為所有 reasons 以「；」串接，放行時為 None。"""

    allowed: bool
    total_pct: Optional[float]
    reason: Optional[str]
    reasons: tuple[str, ...] = ()


def _finite(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _non_negative(value: object) -> bool:
    return _finite(value) and value >= 0


def _positive(value: object) -> bool:
    return _finite(value) and value > 0


def ch1_limits(level: Optional[str]) -> Optional[Ch1Limits]:
    """依 MDD 狀態回傳通道 1 第 1 段股數與槽位上限；未知狀態回傳 None。"""
    if level == "NORMAL":
        return Ch1Limits(NORMAL_STAGE1_SHARES, MAX_REGIME_A_SLOTS)
    if level == "YELLOW_COOLDOWN":
        return Ch1Limits(YELLOW_STAGE1_SHARES, YELLOW_REGIME_A_SLOTS)
    if level == "RED_LOCKOUT":
        return Ch1Limits(0, 0)
    return None


def is_mid_price(price: Optional[float]) -> bool:
    if price is None or not _finite(price):
        return False
    return MID_PRICE_MIN - CAPITAL_EPS <= price <= MID_PRICE_MAX + CAPITAL_EPS


def count_regime_a_slots(
    holdings: Mapping[str, Optional[float]], exclude: Iterable[str] = ()
) -> Optional[int]:
    """計算已占用的通道 1 槽位數（多空皆算）；任一股數缺值或無效則回傳 None。"""
    if any(not _finite(qty) for qty in holdings.values()):
        return None
    skipped = (
        CASH_EQUIVALENT_SYMBOLS
        | MINUS1X_ETF_SYMBOLS
        | MINUS3X_ETF_SYMBOLS
        | {s.upper() for s in exclude}
    )
    return len(
        {
            symbol.upper()
            for symbol, qty in holdings.items()
            if qty is not None and abs(qty) > _QTY_EPS and symbol.upper() not in skipped
        }
    )


def boxx_after_buy_pct(
    boxx_shares: Optional[float],
    boxx_price: Optional[float],
    buy_cost: Optional[float],
    nav: Optional[float],
) -> Optional[float]:
    """賣出整數股 BOXX 支應買進後的 BOXX 佔 NAV %；任一輸入缺值或無效回傳 None。"""
    if boxx_shares is None or boxx_price is None or buy_cost is None or nav is None:
        return None
    if not (_non_negative(boxx_shares) and _positive(boxx_price)):
        return None
    if not (_non_negative(buy_cost) and _positive(nav)):
        return None
    sell = math.ceil(buy_cost / boxx_price - CAPITAL_EPS)
    return (boxx_shares - sell) * boxx_price / nav * 100.0


def evaluate_regime_a_capital(
    *,
    spot: Optional[float],
    nav: Optional[float],
    boxx_shares: Optional[float],
    boxx_price: Optional[float],
    slots_used: Optional[int],
    mdd_level: Optional[str],
    buy_shares: Optional[int] = None,
) -> RegimeACheck:
    """體制 A 通道 1 建倉資金檢核；蒐集所有阻擋原因。"""
    reasons: list[str] = []
    limits = ch1_limits(mdd_level)
    if limits is None:
        reasons.append("MDD 狀態未知（fail-closed）")
    elif limits.max_slots == 0:
        reasons.append("MDD 紅燈鎖定：禁止新倉")
    stage1 = 0 if limits is None else limits.stage1_shares

    requested = stage1 if buy_shares is None else buy_shares
    buy = requested if _positive(requested) and isinstance(requested, int) else 0

    spot_ok = _positive(spot)
    nav_ok = _positive(nav)
    if not (spot_ok and nav_ok):
        reasons.append("現價或總資產（NAV）無效（fail-closed）")
    boxx_ok = _non_negative(boxx_shares) and _positive(boxx_price)
    if not boxx_ok:
        reasons.append("BOXX 持股或報價缺失（fail-closed）")

    used = slots_used if _non_negative(slots_used) else None
    slots_max = None if limits is None else limits.max_slots
    if used is None:
        reasons.append("通道 1 槽位數未知（fail-closed）")
    elif slots_max is not None and used >= slots_max:
        reasons.append(f"通道 1 槽位已滿 {used}/{slots_max}")

    full_lot_pct: Optional[float] = None
    if spot is not None and nav is not None and spot_ok and nav_ok:
        full_lot_pct = FULL_LOT_SHARES * spot / nav * 100.0
        if full_lot_pct > FULL_LOT_MAX_NAV_PCT + CAPITAL_EPS:
            reasons.append(
                f"單檔百股 {full_lot_pct:.2f}% NAV 超過 {FULL_LOT_MAX_NAV_PCT:.0f}% 上限"
            )

    boxx_after: Optional[float] = None
    suggested: Optional[int] = None
    if spot is not None and spot_ok and nav_ok and boxx_ok:
        floor_pct = BOXX_MIN_NAV_PCT - CAPITAL_EPS
        boxx_after = boxx_after_buy_pct(boxx_shares, boxx_price, buy * spot, nav)
        if boxx_after is not None and boxx_after < floor_pct:
            reasons.append(
                f"買入後 BOXX 佔比 {boxx_after:.2f}% 低於 {BOXX_MIN_NAV_PCT:.0f}% 下限"
            )
            suggested = 0
            for n in range(buy, 0, -1):
                after = boxx_after_buy_pct(boxx_shares, boxx_price, n * spot, nav)
                if after is not None and after >= floor_pct:
                    suggested = n
                    break
            if suggested >= 1:
                reasons.append(
                    f"可改以 {suggested} 股建倉（維持 BOXX ≥ {BOXX_MIN_NAV_PCT:.0f}%）"
                )
            else:
                reasons.append(
                    f"BOXX 已低於 {BOXX_MIN_NAV_PCT:.0f}% 下限，無可建倉股數"
                )

    if buy <= 0 and not reasons:
        reasons.append("可買股數為 0")

    return RegimeACheck(
        allowed=not reasons,
        reasons=tuple(reasons),
        stage1_shares=stage1,
        buy_shares=buy,
        full_lot_pct=full_lot_pct,
        boxx_after_pct=boxx_after,
        slots_used=used,
        slots_max=slots_max,
        suggested_max_shares=suggested,
        mid_price=is_mid_price(spot),
    )


def check_regime_b_cap(
    stage0_pcts: Optional[Sequence[float]],
    rs_leader_pct: Optional[float],
    candidate_pct: Optional[float],
    *,
    boxx_after_pct: Optional[float] = None,
    existing_stop_loss_pcts: Optional[Sequence[Optional[float]]] = None,
    candidate_stop_loss_pct: Optional[float] = None,
) -> RegimeBCapCheck:
    """體制 B 雙軌合併檢核：曝險 ≤ 22%、買後 BOXX ≥ 78%、停損虧損合計 ≤ 1.4% NAV。

    所有百分比皆為佔 NAV %。existing_stop_loss_pcts 為現有體制 B 部位各自的停損虧損，
    筆數少於現有部位數視為停損未知。任一缺值即阻擋，三項原因各自列出。
    """
    reasons: list[str] = []
    total: Optional[float] = None
    if (
        stage0_pcts is None
        or rs_leader_pct is None
        or candidate_pct is None
        or not all(
            _non_negative(v) for v in (*stage0_pcts, rs_leader_pct, candidate_pct)
        )
    ):
        reasons.append("體制 B 雙軌曝險無法計算（持倉佔比缺值或無效，fail-closed）")
    else:
        stage0_sum = float(sum(stage0_pcts))
        total = stage0_sum + rs_leader_pct + candidate_pct
        if total > REGIME_B_MAX_TOTAL_PCT + CAPITAL_EPS:
            reasons.append(
                f"體制 B 雙軌曝險上限：新增後合計 {total:.2f}% 超過 22%"
                f"（通道2 {stage0_sum:.2f}%・通道3 {rs_leader_pct:.2f}%・"
                f"本筆 {candidate_pct:.2f}%）"
            )

    if boxx_after_pct is None or not _finite(boxx_after_pct):
        reasons.append("體制 B 買進後 BOXX 佔比未知（fail-closed）")
    elif boxx_after_pct < REGIME_B_BOXX_MIN_NAV_PCT - CAPITAL_EPS:
        reasons.append(f"體制 B 買進後 BOXX 佔比 {boxx_after_pct:.2f}% 低於 78% 下限")

    held = len(stage0_pcts or ())
    if rs_leader_pct is not None and _positive(rs_leader_pct):
        held += 1
    losses: list[float] = []
    unknown = (
        existing_stop_loss_pcts is None
        or len(existing_stop_loss_pcts) < held
        or candidate_stop_loss_pct is None
    )
    if existing_stop_loss_pcts is not None:
        for value in (*existing_stop_loss_pcts, candidate_stop_loss_pct):
            if value is not None and _non_negative(value):
                losses.append(value)
            else:
                unknown = True
    if unknown:
        reasons.append("體制 B 停損虧損合計無法計算（部位停損未知或無效，fail-closed）")
    else:
        loss_total = sum(losses)
        if loss_total > REGIME_B_MAX_STOP_LOSS_PCT_NAV + CAPITAL_EPS:
            reasons.append(f"體制 B 停損虧損合計 {loss_total:.2f}% NAV 超過 1.4% 上限")

    return RegimeBCapCheck(
        allowed=not reasons,
        total_pct=total,
        reason="；".join(reasons) if reasons else None,
        reasons=tuple(reasons),
    )


def regime_b_line(
    total_pct: float, ch2_count: int, ch2_max: int, ch3_count: int, ch3_max: int
) -> str:
    return (
        f"體制 B 雙軌曝險 {total_pct:.1f}% / 22%"
        f"（通道2: {ch2_count}/{ch2_max}・通道3: {ch3_count}/{ch3_max}）"
    )
