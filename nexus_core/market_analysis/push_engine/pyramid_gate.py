"""浮盈加碼卡的放行閘門：引擎部位能否收到加碼卡的純判定。

純函式模組：不做 I/O、不讀資料庫、不讀系統時間；持倉、帳本卡與行情皆由呼叫端傳入。
缺值、NaN、inf、布林與非正值的價格一律視為缺失並 fail-closed（不發卡）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Optional, TypeGuard

from market_analysis.breakeven_gate import can_move_breakeven_stop
from market_analysis.mdd_guard import STATE_NORMAL
from market_analysis.push_engine.position_tiers import PositionTier

# 可加碼的通道與目前段數
ADD_ON_CHANNEL: str = "CH1"
ADD_ON_STAGES: tuple[int, ...] = (1, 2)
# 保本停損相對均價的倍數（含來回成本緩衝）
BREAKEVEN_STOP_MULTIPLIER: float = 1.002
# 第 1 段時，追蹤均價與首批卡進場價的最大偏離
STAGE1_AVG_COST_TOLERANCE: float = 0.03
# 第 2 段時，追蹤均價低於已消化卡加權均價的容許幅度
ADDED_AVG_COST_TOLERANCE: float = 0.005
# 已登記停損距現價的最小距離
MIN_STOP_DISTANCE_PCT: float = 0.01
# 牆價比對容差（美元）
WALL_TOLERANCE: float = 0.01
# Tier 2 部位一律不由本閘門放行，須另過升級鎖（`evaluate_tier2_upgrade`）
REASON_TIER2_UPGRADE_CHECK: str = "Tier 2 須先通過升級判定"
# 可評估加碼條件的部位層級
_ADD_ON_TIERS: tuple[str, ...] = (
    PositionTier.TIER1_ATTACK.value,
    PositionTier.TIER2_HTF_PROBE.value,
)

_QTY_EPS: float = 1e-9
_EPS: float = 1e-9
# 進位到分之前的浮點容差（分）
_CENT_EPS: float = 1e-7


@dataclass(frozen=True)
class AddOnCard:
    """一張已消化的加碼卡；缺欄為 None。"""

    stage: Optional[int] = None
    shares: Optional[float] = None
    entry_price: Optional[float] = None
    sent_trade_date: Optional[date] = None
    card_id: Optional[int] = None


@dataclass(frozen=True)
class AddOnInputs:
    """加碼閘門輸入；None 代表缺值或讀取失敗。

    `stage` 是部位目前已完成的段數；`first_card_stop` 必須是首批卡的原始停損，
    不得傳入之後上移過的停損。`add_on_cards` 只放已消化的加碼卡，
    「沒有任何加碼卡」傳空序列，None 代表帳本讀取失敗。
    `registered_stop` 為 None 只代表「讀取成功、沒有停損單」；停損單讀取失敗時
    呼叫端不得評估本閘門（否則會誤判為 `breakeven_ready`）。
    """

    channel: Optional[str] = None
    stage: Optional[int] = None
    position_tier: Optional[str] = None
    first_card_stage: Optional[int] = None
    first_card_stop: Optional[float] = None
    first_card_shares: Optional[float] = None
    first_card_entry_price: Optional[float] = None
    add_on_cards: Optional[Sequence[AddOnCard]] = None
    pending_add_on_card: Optional[bool] = None
    trade_date: Optional[date] = None
    held_qty: Optional[float] = None
    tracked_qty: Optional[float] = None
    avg_cost: Optional[float] = None
    spot: Optional[float] = None
    atr_1d: Optional[float] = None
    registered_stop: Optional[float] = None
    mdd_level: Optional[str] = None
    d_momentum: Optional[float] = None
    d3_momentum: Optional[float] = None
    m65_close: Optional[float] = None
    m65_ema8: Optional[float] = None
    session_vwap: Optional[float] = None


@dataclass(frozen=True)
class AddOnGate:
    """閘門結果。

    `breakeven_ready` 代表部位其他條件已達標、只差把停損上移到保本價；
    `reasons` 為全部拒絕原因，`allowed` 為 True 時為空。
    `tier2_conditions_met` 僅在部位為 Tier 2 且除升級判定外沒有其他拒絕原因時為 True；
    此時 `allowed` 仍為 False。
    """

    allowed: bool
    breakeven_ready: bool
    reasons: tuple[str, ...]
    tier2_conditions_met: bool = False


def _finite(value: Optional[float]) -> TypeGuard[float]:
    return value is not None and not isinstance(value, bool) and math.isfinite(value)


def _positive(value: Optional[float]) -> TypeGuard[float]:
    return _finite(value) and value > 0


def _is_stage(value: Optional[int], allowed: tuple[int, ...]) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value in allowed


def breakeven_stop_price(avg_cost: Optional[float]) -> Optional[float]:
    """回傳保本停損價：均價 ×1.002 無條件進位到分；均價缺失回 None。"""
    if not _positive(avg_cost):
        return None
    return math.ceil(avg_cost * BREAKEVEN_STOP_MULTIPLIER * 100 - _CENT_EPS) / 100


def resolve_original_wall(
    entry_call_wall: Optional[float], recent_broken_wall: Optional[float]
) -> Optional[float]:
    """回傳可作為加碼依據的已突破牆價，否則 None。

    只有近期突破的牆不低於首批進場當下的 Call Wall 時才回傳它；
    首批自身的突破不得重複計算，更低的牆一律不算。
    """
    if not _positive(entry_call_wall) or not _positive(recent_broken_wall):
        return None
    if recent_broken_wall >= entry_call_wall - WALL_TOLERANCE - _EPS:
        return recent_broken_wall
    return None


def is_max_positive_support(
    gex_profile: Optional[Mapping[str, float] | Mapping[float, float]],
    wall: Optional[float],
    spot: Optional[float],
) -> bool:
    """現價以下（含）正 GEX 最大的履約價是否就是 `wall`；同值取較高履約價。"""
    if not gex_profile or not _positive(wall) or not _positive(spot):
        return False
    best: Optional[tuple[float, float]] = None
    for raw_strike, raw_value in gex_profile.items():
        if isinstance(raw_strike, bool) or isinstance(raw_value, bool):
            return False
        try:
            strike = float(raw_strike)
            value = float(raw_value)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(strike):
            return False
        if strike > spot + _EPS:
            continue
        if not math.isfinite(value):
            return False
        if value > 0 and (best is None or (value, strike) > best):
            best = (value, strike)
    return best is not None and abs(best[1] - wall) <= WALL_TOLERANCE + _EPS


def _newest_card(cards: Sequence[AddOnCard], stage: int) -> Optional[AddOnCard]:
    """取指定段數最新的一張卡；任一張缺送出日而無法排序時回 None。"""
    matched = [c for c in cards if c.stage == stage]
    dated = [
        (c.sent_trade_date, c.card_id if c.card_id is not None else -1, i, c)
        for i, c in enumerate(matched)
        if c.sent_trade_date is not None
    ]
    if not dated or len(dated) != len(matched):
        return None
    return max(dated, key=lambda item: item[:3])[3]


def _position_reasons(inputs: AddOnInputs) -> list[str]:
    """部位本身的拒絕原因（`breakeven_ready` 與 `allowed` 共用）。"""
    reasons: list[str] = []
    if inputs.channel != ADD_ON_CHANNEL:
        reasons.append("非 Tier 1 部位")
    stage = inputs.stage
    if not _is_stage(stage, ADD_ON_STAGES):
        reasons.append("目前段數不可加碼")
    if inputs.position_tier not in _ADD_ON_TIERS:
        reasons.append("非 Tier 1 進攻部位")

    avg = inputs.avg_cost
    spot = inputs.spot
    first_stop = inputs.first_card_stop
    first_shares = inputs.first_card_shares
    first_entry = inputs.first_card_entry_price
    held = inputs.held_qty

    if not _is_stage(inputs.first_card_stage, (1,)):
        reasons.append("缺少首批（第 1 段）進場卡")
    if not _positive(first_stop):
        reasons.append("首批停損缺失")
    elif _positive(avg) and first_stop >= avg:
        reasons.append("首批停損不低於均價")
    if not _positive(first_shares):
        reasons.append("首批股數缺失")
    if not _positive(first_entry):
        reasons.append("首批進場價缺失")
    if not _positive(avg):
        reasons.append("均價缺失")
    if not _positive(spot):
        reasons.append("現價缺失")

    if not _positive(held):
        reasons.append("持股數缺失或為零")
    if not _positive(inputs.tracked_qty):
        reasons.append("追蹤股數缺失")
    elif _positive(held) and abs(held - inputs.tracked_qty) > _QTY_EPS:
        reasons.append("持股數與追蹤股數不符")

    # 股數上限與均價：首批卡加上每一段最新的一張已消化加碼卡
    if inputs.add_on_cards is None:
        reasons.append("加碼卡帳本讀取失敗")
    elif _is_stage(stage, ADD_ON_STAGES) and stage is not None:
        ceiling: Optional[float] = first_shares if _positive(first_shares) else None
        cost: Optional[float] = (
            first_shares * first_entry
            if _positive(first_shares) and _positive(first_entry)
            else None
        )
        for added_stage in range(2, stage + 1):
            card = _newest_card(inputs.add_on_cards, added_stage)
            shares = card.shares if card is not None else None
            price = card.entry_price if card is not None else None
            if not _positive(shares) or not _positive(price):
                reasons.append(f"第 {added_stage} 段加碼卡資料缺失")
                ceiling = None
                cost = None
                break
            ceiling = None if ceiling is None else ceiling + shares
            cost = None if cost is None else cost + shares * price
        if ceiling is not None and _positive(held) and held > ceiling + _QTY_EPS:
            reasons.append("持股數超過引擎出卡總股數")
        if _positive(avg):
            if stage == 1:
                if _positive(first_entry) and abs(avg - first_entry) > (
                    first_entry * STAGE1_AVG_COST_TOLERANCE + _EPS
                ):
                    reasons.append("均價與首批進場價偏離超過 3%")
            elif ceiling is not None and cost is not None:
                weighted = cost / ceiling
                if avg < weighted * (1 - ADDED_AVG_COST_TOLERANCE) - _EPS:
                    reasons.append("加碼後均價未更新或加碼未足額成交")

    if _positive(spot) and _positive(avg) and spot <= avg:
        reasons.append("現價未高於均價")
    breakeven = can_move_breakeven_stop(
        entry_price=avg,
        current_price=spot,
        initial_stop=first_stop,
        atr_1d=inputs.atr_1d,
    )
    if not breakeven.allowed:
        reasons.append(breakeven.reason)
    return reasons


def _stop_reasons(inputs: AddOnInputs) -> list[str]:
    """已登記停損的拒絕原因。"""
    stop = inputs.registered_stop
    if not _positive(stop):
        return ["未登記保護停損"]
    reasons: list[str] = []
    avg = inputs.avg_cost
    spot = inputs.spot
    if _positive(avg) and stop < avg * BREAKEVEN_STOP_MULTIPLIER - _EPS:
        reasons.append("停損低於保本價")
    if _positive(spot):
        if stop >= spot:
            reasons.append("停損不低於現價")
        elif stop > spot * (1 - MIN_STOP_DISTANCE_PCT) + _EPS:
            reasons.append("停損距現價不足 1%")
    return reasons


def _timing_reasons(inputs: AddOnInputs) -> list[str]:
    """待消化卡、同日段數與帳戶回撤的拒絕原因。"""
    reasons: list[str] = []
    if inputs.pending_add_on_card is not False:
        reasons.append("有待消化的加碼卡或狀態未知")
    if inputs.trade_date is None:
        reasons.append("交易日缺失")
    elif inputs.stage == 2 and inputs.add_on_cards is not None:
        card = _newest_card(inputs.add_on_cards, 2)
        sent = card.sent_trade_date if card is not None else None
        if sent is None or sent >= inputs.trade_date:
            reasons.append("第 2 段加碼卡非前一交易日以前送出")
    if inputs.mdd_level != STATE_NORMAL:
        reasons.append("帳戶回撤非正常狀態")
    return reasons


def _momentum_reasons(inputs: AddOnInputs) -> list[str]:
    """日線、3D 與 65m 動能的拒絕原因。"""
    reasons: list[str] = []
    if not (_finite(inputs.d_momentum) and inputs.d_momentum > 0):
        reasons.append("日線動能未大於零")
    if not (_finite(inputs.d3_momentum) and inputs.d3_momentum > 0):
        reasons.append("3D 動能未大於零")
    close = inputs.m65_close
    if not _positive(close):
        reasons.append("65m 收盤價缺失")
    elif not any(
        _positive(ref) and close >= ref - _EPS
        for ref in (inputs.session_vwap, inputs.m65_ema8)
    ):
        reasons.append("65m 收盤未站上當日 VWAP 或 65m EMA8")
    return reasons


def evaluate_add_on_gate(inputs: AddOnInputs) -> AddOnGate:
    """判定引擎部位能否收到加碼卡；收集全部拒絕原因。"""
    position = _position_reasons(inputs)
    stop = inputs.registered_stop
    avg = inputs.avg_cost
    spot = inputs.spot
    target = breakeven_stop_price(avg)
    stop_too_low = not _positive(stop) or (
        _positive(avg) and stop < avg * BREAKEVEN_STOP_MULTIPLIER - _EPS
    )
    breakeven_ready = (
        not position
        and stop_too_low
        and target is not None
        and _positive(spot)
        and target <= spot * (1 - MIN_STOP_DISTANCE_PCT) + _EPS
    )
    reasons = (
        position
        + _stop_reasons(inputs)
        + _timing_reasons(inputs)
        + _momentum_reasons(inputs)
    )
    tier2_conditions_met = False
    if inputs.position_tier == PositionTier.TIER2_HTF_PROBE.value:
        tier2_conditions_met = not reasons
        reasons.append(REASON_TIER2_UPGRADE_CHECK)
    return AddOnGate(not reasons, breakeven_ready, tuple(reasons), tier2_conditions_met)
