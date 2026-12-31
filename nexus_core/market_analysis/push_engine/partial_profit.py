"""Tier 1 部分停利建議的純函式：股數拆分、前提條件、四項壓力觸發與卡片文字。

不做任何 I/O、不讀資料庫、不看時鐘；只建議、永不下單。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Optional

from market_analysis.push_engine.dte5_wall import DTE5_WALL_MIN_DTE
from market_analysis.push_engine.entry_geometry import room_pct
from market_analysis.sentiment.skew_taxonomy import SKEW_HIGH_DEFENSE_PERCENTILE

# 建議賣出比例：固定 1/3（分批落袋、保留 2/3 續抱趨勢）
PARTIAL_PROFIT_FRACTION: float = 1.0 / 3.0
# 整股取整後的實際比例容許範圍；超出代表股數太少、無法合理拆分
PARTIAL_PROFIT_MIN_RATIO: float = 0.25
PARTIAL_PROFIT_MAX_RATIO: float = 0.40
# DTE>=5 CallWall 上方空間嚴格低於此百分點視為貼牆
WALL_ROOM_PCT: float = 1.5
# 現價高於 DTE>=5 Max Pain 的幅度（以現價為分母）達此百分點視為引力回落壓力；
# Max Pain 斷路器在偏離 30% 以上時會作廢該值，故實際有效區間為 15%–30%
MAX_PAIN_DEVIATION_PCT: float = 15.0
# 重倉 PUT BTO 僅計 DTE 不小於此值的部位（排除短天期投機與避險）
PUT_BTO_MIN_DTE: int = 14
# 停損須不低於成本 x 此倍數（與通道 4 保本鎖定價一致）才算已保護本金
PROTECTED_STOP_MULT: float = 1.002

_EPS: float = 1e-9

SOURCE_CALL_WALL = "CALL_WALL"
SOURCE_MAX_PAIN = "MAX_PAIN"
SOURCE_SKEW = "SKEW"
SOURCE_PUT_BTO = "PUT_BTO"

SOURCE_LABELS: dict[str, str] = {
    SOURCE_CALL_WALL: "DTE≥5 CallWall",
    SOURCE_MAX_PAIN: "DTE≥5 Max Pain",
    SOURCE_SKEW: "25Δ Skew 歷史百分位",
    SOURCE_PUT_BTO: "UOA 重倉 PUT BTO",
}


class TriggerStatus(Enum):
    HIT = "HIT"
    MISS = "MISS"
    MISSING = "MISSING"


class PartialProfitKind(Enum):
    INELIGIBLE = "INELIGIBLE"  # 前提不成立或股數無法拆分
    CARD = "CARD"
    CLEAN = "CLEAN"  # 四項皆取得且皆未觸發
    DATA_GAP = "DATA_GAP"  # 無觸發但有資料源缺漏


@dataclass(frozen=True)
class WallInput:
    """可用（具實質深度）的 DTE>=5 CallWall。"""

    call_wall: float
    expiries: tuple[date, ...]


@dataclass(frozen=True)
class MaxPainInput:
    max_pain: float
    expiry: date


@dataclass(frozen=True)
class SkewInput:
    percentile: float
    expiry: str


@dataclass(frozen=True)
class PutBtoRow:
    """一筆符合條件的重倉 PUT BTO。"""

    strike: Optional[float]
    volume: Optional[float]
    expiry: str
    dte: int


@dataclass(frozen=True)
class PressureInputs:
    """單一標的的市場資料；None 一律代表該資料源缺漏（MISSING）。"""

    wall: Optional[WallInput] = None
    max_pain: Optional[MaxPainInput] = None
    skew: Optional[SkewInput] = None
    # 空 tuple＝快取可用但沒有符合的部位
    put_bto: Optional[tuple[PutBtoRow, ...]] = None


@dataclass(frozen=True)
class TriggerResult:
    source: str
    status: TriggerStatus
    detail: str = ""


@dataclass(frozen=True)
class PartialProfitEvaluation:
    kind: PartialProfitKind
    shares_to_sell: Optional[int] = None
    triggers: tuple[TriggerResult, ...] = ()

    @property
    def hits(self) -> tuple[TriggerResult, ...]:
        return tuple(t for t in self.triggers if t.status is TriggerStatus.HIT)

    @property
    def missing(self) -> tuple[TriggerResult, ...]:
        return tuple(t for t in self.triggers if t.status is TriggerStatus.MISSING)


def _positive(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool) or not math.isfinite(value):
        return None
    return float(value) if value > 0 else None


def partial_shares(qty: Optional[float]) -> Optional[int]:
    """最接近 qty/3 的整股數；實際比例超出 25%–40% 回傳 None。"""
    held = _positive(qty)
    if held is None:
        return None
    k = math.floor(held * PARTIAL_PROFIT_FRACTION + 0.5)
    ratio = k / held
    if k < 1 or not (
        PARTIAL_PROFIT_MIN_RATIO - _EPS <= ratio <= PARTIAL_PROFIT_MAX_RATIO + _EPS
    ):
        return None
    return k


def is_entry_protected(avg_cost: Optional[float], stop_price: Optional[float]) -> bool:
    """登記中的停損是否已不低於成本 x 1.002；任一值缺漏視為未保護。"""
    cost = _positive(avg_cost)
    stop = _positive(stop_price)
    if cost is None or stop is None:
        return False
    return stop >= round(cost * PROTECTED_STOP_MULT, 2) - _EPS


def shares_for_position(
    qty: Optional[float], avg_cost: Optional[float], stop_price: Optional[float]
) -> Optional[int]:
    """前提（停損已保護本金）與股數拆分皆成立時回傳建議賣出股數。"""
    if not is_entry_protected(avg_cost, stop_price):
        return None
    return partial_shares(qty)


def _dte_ok(expiry: date, trade_date: date) -> bool:
    return (expiry - trade_date).days >= DTE5_WALL_MIN_DTE


def _wall_trigger(
    wall: Optional[WallInput], spot: float, trade_date: date
) -> TriggerResult:
    missing = TriggerResult(SOURCE_CALL_WALL, TriggerStatus.MISSING)
    if wall is None or not wall.expiries:
        return missing
    if not all(_dte_ok(e, trade_date) for e in wall.expiries):
        return missing
    room = room_pct(spot, wall.call_wall)
    if room is None:
        return missing
    if room >= WALL_ROOM_PCT - _EPS:
        return TriggerResult(SOURCE_CALL_WALL, TriggerStatus.MISS)
    expiries = "、".join(e.isoformat() for e in wall.expiries)
    return TriggerResult(
        SOURCE_CALL_WALL,
        TriggerStatus.HIT,
        f"貼近 CallWall：收盤 ${spot:,.2f} 距 CallWall ${wall.call_wall:,.2f} 僅 "
        f"{room:.2f}%（門檻 < {WALL_ROOM_PCT}%；彙總到期日 {expiries}）",
    )


def _max_pain_trigger(
    pain: Optional[MaxPainInput], spot: float, trade_date: date
) -> TriggerResult:
    missing = TriggerResult(SOURCE_MAX_PAIN, TriggerStatus.MISSING)
    if pain is None or _positive(pain.max_pain) is None:
        return missing
    if not _dte_ok(pain.expiry, trade_date):
        return missing
    deviation = (spot - pain.max_pain) / spot * 100.0
    if deviation < MAX_PAIN_DEVIATION_PCT - _EPS:
        return TriggerResult(SOURCE_MAX_PAIN, TriggerStatus.MISS)
    return TriggerResult(
        SOURCE_MAX_PAIN,
        TriggerStatus.HIT,
        f"遠離 Max Pain：收盤 ${spot:,.2f} 高於 Max Pain ${pain.max_pain:,.2f} 達 "
        f"{deviation:.1f}%（門檻 ≥ {MAX_PAIN_DEVIATION_PCT:.0f}%；"
        f"到期日 {pain.expiry.isoformat()}）",
    )


def _skew_trigger(skew: Optional[SkewInput]) -> TriggerResult:
    if skew is None or not (0.0 <= skew.percentile <= 100.0):
        return TriggerResult(SOURCE_SKEW, TriggerStatus.MISSING)
    if skew.percentile < SKEW_HIGH_DEFENSE_PERCENTILE:
        return TriggerResult(SOURCE_SKEW, TriggerStatus.MISS)
    return TriggerResult(
        SOURCE_SKEW,
        TriggerStatus.HIT,
        f"下檔避險需求極高：25Δ Skew 歷史百分位 {skew.percentile:.1f}"
        f"（門檻 ≥ {SKEW_HIGH_DEFENSE_PERCENTILE:.0f}；到期日 {skew.expiry}）",
    )


def _put_bto_trigger(rows: Optional[tuple[PutBtoRow, ...]]) -> TriggerResult:
    if rows is None:
        return TriggerResult(SOURCE_PUT_BTO, TriggerStatus.MISSING)
    valid = [r for r in rows if r.dte >= PUT_BTO_MIN_DTE]
    if not valid:
        return TriggerResult(SOURCE_PUT_BTO, TriggerStatus.MISS)
    parts = []
    for row in valid:
        strike = "履約價缺值" if row.strike is None else f"${row.strike:,.2f}"
        volume = "量缺值" if row.volume is None else f"{row.volume:,.0f} 口"
        parts.append(f"{strike} Put {volume}（到期日 {row.expiry}、DTE {row.dte}）")
    return TriggerResult(
        SOURCE_PUT_BTO,
        TriggerStatus.HIT,
        f"重倉 PUT 買盤（DTE ≥ {PUT_BTO_MIN_DTE}）：{'；'.join(parts)}",
    )


def evaluate_partial_profit(
    *,
    qty: Optional[float],
    avg_cost: Optional[float],
    stop_price: Optional[float],
    spot: Optional[float],
    trade_date: date,
    inputs: PressureInputs,
) -> PartialProfitEvaluation:
    """任一觸發即出卡；無觸發但有缺漏回 DATA_GAP（不得視為安全）。"""
    shares = shares_for_position(qty, avg_cost, stop_price)
    price = _positive(spot)
    if shares is None or price is None:
        return PartialProfitEvaluation(PartialProfitKind.INELIGIBLE)
    triggers = (
        _wall_trigger(inputs.wall, price, trade_date),
        _max_pain_trigger(inputs.max_pain, price, trade_date),
        _skew_trigger(inputs.skew),
        _put_bto_trigger(inputs.put_bto),
    )
    if any(t.status is TriggerStatus.HIT for t in triggers):
        kind = PartialProfitKind.CARD
    elif any(t.status is TriggerStatus.MISSING for t in triggers):
        kind = PartialProfitKind.DATA_GAP
    else:
        kind = PartialProfitKind.CLEAN
    return PartialProfitEvaluation(kind, shares, triggers)


def _shares_text(value: float) -> str:
    """股數文字：整數不帶小數，零股最多 4 位。"""
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def partial_profit_card_lines(
    evaluation: PartialProfitEvaluation,
    *,
    qty: float,
    stop_price: float,
    next_date: date,
    cc_lines: Sequence[str],
) -> tuple[str, ...]:
    """建議卡內文（順序固定）；非 CARD 結果回傳空 tuple。"""
    shares = evaluation.shares_to_sell
    if evaluation.kind is not PartialProfitKind.CARD or shares is None:
        return ()
    remaining = _shares_text(qty - shares)
    lines = [
        *cc_lines,
        *(t.detail for t in evaluation.hits),
        f"建議部分停利：賣出 {shares} 股（持股 {_shares_text(qty)} 股的 "
        f"{shares / qty * 100:.0f}%），保留 {remaining} 股",
        f"執行時點：次一交易日 {next_date.isoformat()} 首個執行時段"
        "（10:00 ET，冬令 23:00／夏令 22:00 UTC+8）",
        f"停損調整：賣出時取消舊停損單，為剩餘 {remaining} 股改掛單一 "
        f"STOP MARKET（GTC_90），停損價不得低於現有 ${stop_price:,.2f}",
    ]
    if evaluation.missing:
        names = "、".join(SOURCE_LABELS[t.source] for t in evaluation.missing)
        lines.append(f"以下資料源無法取得、未納入判斷：{names}")
    return tuple(lines)
