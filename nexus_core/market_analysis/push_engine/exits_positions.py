"""推播引擎第三層持倉出場規則：尾盤確認、體制強制出場、第 0 段時間停損、盤後破底、停損觸價偵測。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`；日期與時間一律由呼叫端傳入。
所有輸入皆 fail-closed：NaN／None／inf／負值一律回「不動作」並附原因，不拋例外、不放行。
本模組只回傳 ExitDecision，不修改任何既有出場（regime_hedge、anti_washout 等）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Optional

from market_analysis.push_engine.common import Channel, ExitDecision
from market_analysis.push_engine.router import Regime

# 第 0 段最長持有交易日（含）：達此天數無條件獲利了結轉泊
STAGE0_MAX_HOLD_TRADING_DAYS: int = 5
# 第 0 段提前獲利了結的最少持有交易日
STAGE0_TAKE_PROFIT_MIN_DAYS: int = 3
# 盤後破底只適用於開倉後此交易日數內（含）的部位
BREAKDOWN_RECENT_ENTRY_TRADING_DAYS: int = 5
# 波段低點回看 session 數（文件用常數，供呼叫端計算 swing_low）
BREAKDOWN_SWING_LOOKBACK_SESSIONS: int = 10
# 價格比較容差：避免浮點誤差造成邊界誤判
PRICE_EPS: float = 1e-9

_NO_ACT_PRIORITY = "NONE"
_BREAKDOWN_NOTE = "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET 開盤穩定後無條件砍倉"


def _valid_price(value: Optional[float]) -> bool:
    """有限且為正的價格才有效。"""
    return value is not None and math.isfinite(value) and value > 0


def _hold(symbol: str, action: str, *reasons: str) -> ExitDecision:
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority=_NO_ACT_PRIORITY,
        should_act=False,
        reasons=tuple(reasons),
    )


def _below(price: float, level: float) -> bool:
    """price 嚴格低於 level（扣除容差）；恰好等於或差距在容差內不算。"""
    return price < level - PRICE_EPS


def evaluate_tail_confirmation(
    symbol: str,
    channel: Channel,
    close_price: Optional[float],
    negative_gex_put_wall: Optional[float],
    breakout_wall: Optional[float],
    d_momentum: Optional[float],
) -> ExitDecision:
    """15:30 ET 尾盤確認：收盤價跌破負 GEX PutWall，或（RS_LEADER）跌破突破牆即輪出轉泊 BOXX。

    close == 牆價不觸發；negative_gex_put_wall 須由呼叫端確認為負 GEX 的 PutWall，否則傳 None。
    breakout_wall 僅對 RS_LEADER 生效；D SQZ MOM < 0 時加註「動能加速轉空」。
    """
    action = "ROTATE_TO_BOXX"
    if not _valid_price(close_price):
        return _hold(symbol, action, "收盤價缺失或無效，不動作")
    assert close_price is not None  # 僅供型別收斂：上方已排除 None
    reasons: list[str] = []
    if _valid_price(negative_gex_put_wall):
        assert negative_gex_put_wall is not None
        if _below(close_price, negative_gex_put_wall):
            reasons.append(
                f"尾盤收盤 {close_price:.2f} 跌破負 GEX PutWall {negative_gex_put_wall:.2f}"
            )
    if channel == "RS_LEADER" and _valid_price(breakout_wall):
        assert breakout_wall is not None
        if _below(close_price, breakout_wall):
            reasons.append(f"尾盤收盤 {close_price:.2f} 跌破突破牆 {breakout_wall:.2f}")
    if not reasons:
        return _hold(symbol, action, "尾盤收盤未跌破 PutWall／突破牆，不動作")
    reasons.append("執行主動輪出轉泊 BOXX")
    notes: tuple[str, ...] = ()
    if d_momentum is not None and math.isfinite(d_momentum) and d_momentum < 0:
        notes = ("動能加速轉空",)
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=tuple(reasons),
        notes=notes,
    )


def evaluate_rs_leader_regime_exit(symbol: str, regime: Regime) -> ExitDecision:
    """體制 C 時，RS 龍頭零股立即清倉轉泊 BOXX；其餘體制（含 UNKNOWN）不動作。"""
    action = "LIQUIDATE_ODD_LOT"
    if regime != "C":
        return _hold(symbol, action, f"體制 {regime} 非 C，不強制清倉")
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=("體制 C：RS 龍頭零股立即清倉轉泊 BOXX",),
    )


def evaluate_stage0_time_stop(
    symbol: str,
    holding_trading_days: Optional[int],
    touched_flip_or_first_cw: bool,
    volume_breakout: bool,
    reclaimed_flip_with_volume: bool,
    unrealized_pnl: Optional[float],
) -> ExitDecision:
    """第 0 段時間停損與獲利了結。

    持有 ≥ 5 交易日 → 獲利了結轉泊；第 3 日起若反彈觸及 Flip／第一 CallWall 且無量能突破 → 提前獲利了結。
    若帶量收復 Flip 且帳面獲利（> 0）：未滿 5 日不出場，只加註「提示併入右側第一段」；
    滿 5 日仍出場並附同一註記。
    """
    action = "TAKE_PROFIT_TO_BOXX"
    if holding_trading_days is None or holding_trading_days < 0:
        return _hold(symbol, action, "持有交易日數缺失或無效，不動作")
    in_profit = (
        unrealized_pnl is not None
        and math.isfinite(unrealized_pnl)
        and unrealized_pnl > 0
    )
    reclaimed = reclaimed_flip_with_volume is True and in_profit
    reclaim_note: tuple[str, ...] = ("提示併入右側第一段",) if reclaimed else ()

    reasons: list[str] = []
    if holding_trading_days >= STAGE0_MAX_HOLD_TRADING_DAYS:
        reasons.append(
            f"第 0 段持有 {holding_trading_days} 交易日，達 {STAGE0_MAX_HOLD_TRADING_DAYS} 日時間停損"
        )
    elif (
        not reclaimed
        and holding_trading_days >= STAGE0_TAKE_PROFIT_MIN_DAYS
        and touched_flip_or_first_cw is True
        and volume_breakout is not True
    ):
        reasons.append(
            f"第 0 段持有 {holding_trading_days} 交易日，反彈觸及 Flip／第一 CallWall 且無量能突破，提前獲利了結"
        )
    if not reasons:
        return ExitDecision(
            symbol=symbol,
            action=action,
            priority=_NO_ACT_PRIORITY,
            should_act=False,
            reasons=("第 0 段未達時間停損／獲利了結條件，不動作",),
            notes=reclaim_note,
        )
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=tuple(reasons),
        notes=reclaim_note,
    )


def evaluate_post_close_breakdown(
    symbol: str,
    channel: Channel,
    entry_trading_days_ago: Optional[int],
    close_price: Optional[float],
    swing_low: Optional[float],
) -> ExitDecision:
    """盤後破底：開倉 5 交易日內（CH1／STAGE0／RS_LEADER）收盤跌破波段低點，排程次日砍倉。

    close == swing_low 不觸發；觸發時 schedule_next_day=True。
    """
    action = "BREAKDOWN_EXECUTE"
    if entry_trading_days_ago is None or entry_trading_days_ago < 0:
        return _hold(symbol, action, "開倉交易日數缺失或無效，不動作")
    if entry_trading_days_ago > BREAKDOWN_RECENT_ENTRY_TRADING_DAYS:
        return _hold(
            symbol,
            action,
            f"開倉已 {entry_trading_days_ago} 交易日，超過 {BREAKDOWN_RECENT_ENTRY_TRADING_DAYS} 日，不適用盤後破底",
        )
    if not _valid_price(close_price) or not _valid_price(swing_low):
        return _hold(symbol, action, "收盤價或波段低點缺失或無效，不動作")
    assert close_price is not None and swing_low is not None
    if not _below(close_price, swing_low):
        return _hold(symbol, action, "收盤未跌破波段低點，不動作")
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=(
            f"{channel} 開倉 {entry_trading_days_ago} 交易日內，"
            f"收盤 {close_price:.2f} 跌破波段低點 {swing_low:.2f}",
        ),
        notes=(_BREAKDOWN_NOTE,),
        schedule_next_day=True,
    )


@dataclass(frozen=True)
class StopOrderView:
    """多單停損單檢視。"""

    user_id: int
    symbol: str
    stop_price: float


def detect_long_stop_touches(
    stops: Sequence[StopOrderView],
    last_prices: Mapping[str, float],
) -> tuple[tuple[int, str], ...]:
    """回傳最新價 ≤ 停損價的 (user_id, symbol)；恰好等於即觸及。

    停損價或最新價缺失、非有限值、非正值者一律略過（fail-closed，不視為觸及）；
    同一 (user_id, symbol) 只回傳一次，保留輸入順序。
    """
    seen: set[tuple[int, str]] = set()
    result: list[tuple[int, str]] = []
    for order in stops:
        price = last_prices.get(order.symbol)
        if not _valid_price(order.stop_price) or not _valid_price(price):
            continue
        assert price is not None
        if price <= order.stop_price + PRICE_EPS:
            key = (order.user_id, order.symbol)
            if key not in seen:
                seen.add(key)
                result.append(key)
    return tuple(result)
