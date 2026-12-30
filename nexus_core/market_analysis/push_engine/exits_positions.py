"""推播引擎第三層持倉出場規則：尾盤確認、體制強制出場、第 0 段時間停損、盤後破底、停損觸價偵測。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`；日期與時間一律由呼叫端傳入。
所有輸入皆 fail-closed：NaN／None／inf／負值一律回「不動作」並附原因，不拋例外、不放行。
本模組只回傳 ExitDecision，不修改任何既有出場（regime_hedge、anti_washout 等）。
通道 4 的保本觸發與時間停損取自 `profile`，MDD 強平門檻取自 `guard_profile`（省略時皆為基準組）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Optional, TypeGuard

from market_analysis.breakeven_gate import can_move_breakeven_stop
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    resolve_throttle_caps,
    tier_badge,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_TIME_STOP,
    Channel,
    ExitDecision,
)
from market_analysis.push_engine.router import (
    Regime,
    RegimeDecision,
    is_channel4_force_liquidate,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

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
# 通道 4 保本鎖利門檻（+2.5%）與上移倍率（+0.2%）
CH4_BREAKEVEN_TRIGGER_GAIN_PCT: float = 2.5
CH4_BREAKEVEN_LOCK_MULT: float = 1.002
# 通道 4 最長持有交易日（T+3）
CH4_MAX_HOLD_TRADING_DAYS: int = 3
# 通道 4 保本後移動止盈動作代碼與均線視窗
CH4_ACTION_TRAILING_STOP: str = "CH4_TRAILING_STOP"
CH4_TRAILING_SMA_WINDOW: int = 10

_TICK_CENT: Decimal = Decimal("0.01")

_NO_ACT_PRIORITY = "NONE"
_BREAKDOWN_NOTE = "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後無條件砍倉"
_CH4_TIME_STOP_NOTE = (
    "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）推播預備提醒，"
    "10:00–10:15 ET（冬令 23:00–23:15／夏令 22:00–22:15 UTC+8）開盤穩定後執行清倉轉泊 BOXX"
)


def _valid_price(value: Optional[float]) -> TypeGuard[float]:
    """有限且為正的非布林價格才有效。"""
    return (
        value is not None
        and not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def _quantize_cent(value: float) -> float:
    """依 US $0.01 Tick（ROUND_HALF_UP）量化價格。"""
    return float(Decimal(str(value)).quantize(_TICK_CENT, rounding=ROUND_HALF_UP))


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


def evaluate_ch4_breakeven_lock(
    symbol: str,
    entry_price: Optional[float],
    current_price: Optional[float],
    current_stop_price: Optional[float],
    first_call_wall: Optional[float],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    trigger_gain_pct: Optional[float] = None,
    initial_stop_price: Optional[float] = None,
    atr_1d: Optional[float] = None,
) -> ExitDecision:
    """通道 4 保本鎖定判定：浮盈 ≥ +2.5%（或 profile 設定值）或觸及第一 CallWall（且現價嚴格高於保本目標）時，建議將 STOP MARKET 上移至 +0.2%。

    上述觸發成立後，另須浮盈達 +1R（以進場卡初始停損 `initial_stop_price` 計）或 1.0×ATR(1D)；
    兩者皆缺（預設值）一律不動作。
    若既有停損價已達標（≥ round(entry_price × 1.002, 2)）則不再重複觸發；輸入無效一律 fail-closed 不動作。
    """
    action = CH4_ACTION_BREAKEVEN_LOCK
    if (
        isinstance(entry_price, bool)
        or isinstance(current_price, bool)
        or not _valid_price(entry_price)
        or not _valid_price(current_price)
    ):
        return _hold(symbol, action, "進場價或現價缺失／無效，不動作")
    if current_stop_price is not None and (
        isinstance(current_stop_price, bool) or not _valid_price(current_stop_price)
    ):
        return _hold(symbol, action, "目前停損價無效，不動作")
    if first_call_wall is not None and isinstance(first_call_wall, bool):
        return _hold(symbol, action, "第一 CallWall 參數無效，不動作")

    assert entry_price is not None and current_price is not None
    breakeven_stop = round(entry_price * CH4_BREAKEVEN_LOCK_MULT, 2)
    if (
        current_stop_price is not None
        and current_stop_price >= breakeven_stop - PRICE_EPS
    ):
        return _hold(
            symbol,
            action,
            f"通道 4 停損 {current_stop_price:.2f} 已達保本鎖定目標 {breakeven_stop:.2f}，不重複動作",
        )

    gain_pct = (current_price - entry_price) / entry_price * 100.0
    trigger_pct = profile.ch4_breakeven_trigger_gain_pct
    if (
        trigger_gain_pct is not None
        and not isinstance(trigger_gain_pct, bool)
        and math.isfinite(trigger_gain_pct)
        and trigger_gain_pct > 0
    ):
        trigger_pct = trigger_gain_pct
    hit_gain = gain_pct >= trigger_pct - PRICE_EPS
    wall_touched = (
        first_call_wall is not None
        and _valid_price(first_call_wall)
        and current_price >= first_call_wall - PRICE_EPS
    )
    hit_wall = wall_touched and current_price > breakeven_stop + PRICE_EPS
    if not (hit_gain or hit_wall):
        if wall_touched and first_call_wall is not None:
            return _hold(
                symbol,
                action,
                f"通道 4 雖觸及第一 CallWall {first_call_wall:.2f}，但現價 {current_price:.2f} 未嚴格高於保本目標 {breakeven_stop:.2f}，暫不上移停損",
            )
        return _hold(
            symbol,
            action,
            f"通道 4 尚未達保本鎖定條件（浮盈 {gain_pct:+.2f}% < +{trigger_pct:.1f}%，且未觸及第一 CallWall）",
        )

    gate = can_move_breakeven_stop(
        entry_price=entry_price,
        current_price=current_price,
        initial_stop=initial_stop_price,
        atr_1d=atr_1d,
    )
    if not gate.allowed:
        return _hold(symbol, action, f"通道 4 {gate.reason}")

    reasons: list[str] = []
    if hit_gain:
        reasons.append(f"通道 4 帳面浮盈 {gain_pct:+.2f}% ≥ +{trigger_pct:.1f}%")
    if hit_wall and first_call_wall is not None:
        reasons.append(
            f"現價 {current_price:.2f} 觸及第一 CallWall {first_call_wall:.2f}"
        )
    reasons.append(gate.reason)
    reasons.append(
        f"建議將 STOP MARKET 上移至 {breakeven_stop:.2f}（+0.2% 保本鎖），或部分獲利了結轉泊 BOXX"
    )
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=tuple(reasons),
        notes=(
            f"STOP MARKET 上移目標：{breakeven_stop:.2f}",
            "亦可選擇部分鎖利轉泊 BOXX",
            "上移後即符合浮盈金字塔加碼條件 1",
        ),
        red_line=f"STOP MARKET {breakeven_stop:.2f}",
    )


def compute_sma_10(closes: Sequence[float]) -> Optional[float]:
    """計算最近 10 個有效正收盤價的簡單移動平均（$0.01 ROUND_HALF_UP）；缺值或無效一律回傳 None。"""
    if isinstance(closes, (str, bytes)) or len(closes) < CH4_TRAILING_SMA_WINDOW:
        return None
    window = closes[-CH4_TRAILING_SMA_WINDOW:]
    if not all(_valid_price(c) for c in window):
        return None
    total = sum(Decimal(str(c)) for c in window)
    mean = (total / Decimal(CH4_TRAILING_SMA_WINDOW)).quantize(
        _TICK_CENT, rounding=ROUND_HALF_UP
    )
    return float(mean)


def is_ch4_profit_protected(
    breakeven_locked: bool,
    *,
    entry_price: Optional[float] = None,
    current_price: Optional[float] = None,
    current_stop_price: Optional[float] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> bool:
    """判定通道 4 部位是否已進入保本鎖利保護狀態；未明確達標或輸入無效一律 fail-closed 回傳 False。"""
    if breakeven_locked is True:
        return True
    if not _valid_price(entry_price) or not _valid_price(current_stop_price):
        return False
    if current_price is not None and not _valid_price(current_price):
        return False
    breakeven_stop = round(entry_price * CH4_BREAKEVEN_LOCK_MULT, 2)
    stop_locked = current_stop_price >= breakeven_stop - PRICE_EPS
    if not stop_locked:
        return False
    # 停損已鎖在 +0.2% 保本價以上即屬受保護狀態；profile 保留供後續門檻對齊
    _ = profile.ch4_breakeven_trigger_gain_pct
    return True


def evaluate_ch4_time_stop(
    symbol: str,
    holding_trading_days: Optional[int],
    broke_resistance: bool,
    breakeven_locked: bool,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    entry_price: Optional[float] = None,
    current_price: Optional[float] = None,
    current_stop_price: Optional[float] = None,
    ch4_path: Optional[str] = None,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> ExitDecision:
    """通道 4 T+3（擴張組 T+4；HY OAS 節流時一律收斂至 T+3）時間停損判定：未鎖保本且未突破阻力則排程次日清倉；已保本則取消時間停損並轉入移動止盈。"""
    action = CH4_ACTION_TIME_STOP
    if (
        holding_trading_days is None
        or isinstance(holding_trading_days, bool)
        or holding_trading_days < 0
    ):
        return _hold(symbol, action, "持有交易日數缺失或無效，不動作")
    caps = resolve_throttle_caps(
        tier=hy_oas_tier, hysteresis_locked=hy_oas_hysteresis_locked
    )
    max_days = profile.ch4_max_hold_trading_days
    if caps.ch4_max_hold_trading_days is not None:
        max_days = min(max_days, caps.ch4_max_hold_trading_days)
    if holding_trading_days < max_days:
        return _hold(
            symbol,
            action,
            f"通道 4 持有 {holding_trading_days} 交易日，未達 T+{max_days} 時間停損",
        )
    if broke_resistance is True:
        return _hold(
            symbol, action, f"通道 4 已突破上方阻力，免除 T+{max_days} 時間停損"
        )
    has_trailing_context = (
        entry_price is not None
        or current_price is not None
        or current_stop_price is not None
        or ch4_path is not None
    )
    if breakeven_locked is True and not has_trailing_context:
        if caps.ch4_max_hold_trading_days is not None:
            return _hold(
                symbol,
                action,
                f"通道 4 已鎖定保本停損（+0.2%），取消 T+{max_days} 時間停損，轉入 Session VWAP／10MA 移動止盈追蹤",
            )
        # 保留基準回歸測試釘住的原始文案
        return _hold(
            symbol,
            action,
            f"通道 4 已鎖定保本停損（+0.2%），免除 T+{max_days} 時間停損",
        )
    if is_ch4_profit_protected(
        breakeven_locked,
        entry_price=entry_price,
        current_price=current_price,
        current_stop_price=current_stop_price,
        profile=profile,
    ):
        path_tag = "（路徑 C PEAD）" if ch4_path == "C" else ""
        return _hold(
            symbol,
            action,
            f"通道 4{path_tag}已鎖定保本停損（+0.2%），取消 T+{max_days} 時間停損，轉入 Session VWAP／10MA 移動止盈追蹤",
        )
    notes: tuple[str, ...] = (
        (
            f"HY OAS {tier_badge(caps.effective_tier)}：未保本部位時間停損收斂至 T+{max_days}",
            _CH4_TIME_STOP_NOTE,
        )
        if caps.ch4_max_hold_trading_days is not None
        else (_CH4_TIME_STOP_NOTE,)
    )
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=(
            f"通道 4 持有達 T+{holding_trading_days} 交易日（≥ T+{max_days}），"
            "未突破阻力且未鎖定保本停損，觸發時間停損清倉轉泊 BOXX",
        ),
        notes=notes,
        schedule_next_day=True,
    )


@dataclass(frozen=True)
class Ch4TrailingStopResult:
    """通道 4 保本後移動止盈評估結果。"""

    decision: ExitDecision
    suggested_stop_price: Optional[float]
    raised: bool
    sma_10: Optional[float]
    session_vwap: Optional[float]
    near_support: Optional[float]


def evaluate_ch4_trailing_stop(
    symbol: str,
    entry_price: Optional[float],
    current_price: Optional[float],
    current_stop_price: Optional[float],
    breakeven_locked: bool,
    sma_10: Optional[float],
    *,
    session_vwap: Optional[float] = None,
    near_support: Optional[float] = None,
    ch4_path: Optional[str] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> Ch4TrailingStopResult:
    """通道 4 保本後移動止盈上移判定：以保本價、10MA 與近端支撐之最高值為候選，只升不降。"""
    action = CH4_ACTION_TRAILING_STOP
    clean_sma = sma_10 if _valid_price(sma_10) else None
    clean_vwap = session_vwap if _valid_price(session_vwap) else None
    clean_support = near_support if _valid_price(near_support) else None

    if not _valid_price(entry_price) or not _valid_price(current_price):
        return Ch4TrailingStopResult(
            decision=_hold(symbol, action, "進場價或現價缺失／無效，不動作"),
            suggested_stop_price=None,
            raised=False,
            sma_10=clean_sma,
            session_vwap=clean_vwap,
            near_support=clean_support,
        )
    if current_stop_price is not None and not _valid_price(current_stop_price):
        return Ch4TrailingStopResult(
            decision=_hold(symbol, action, "目前停損價無效，不動作"),
            suggested_stop_price=None,
            raised=False,
            sma_10=clean_sma,
            session_vwap=clean_vwap,
            near_support=clean_support,
        )
    if not is_ch4_profit_protected(
        breakeven_locked,
        entry_price=entry_price,
        current_price=current_price,
        current_stop_price=current_stop_price,
        profile=profile,
    ):
        return Ch4TrailingStopResult(
            decision=_hold(
                symbol,
                action,
                "通道 4 尚未鎖定保本停損（+0.2%），暫不啟動移動止盈追蹤",
            ),
            suggested_stop_price=None,
            raised=False,
            sma_10=clean_sma,
            session_vwap=clean_vwap,
            near_support=clean_support,
        )

    max_days = profile.ch4_max_hold_trading_days
    breakeven_stop = round(entry_price * CH4_BREAKEVEN_LOCK_MULT, 2)
    # 只採納量化後仍嚴格低於現價的支撐候選價位，避免建議立即可成交的停損價
    candidates: list[tuple[float, str]] = []
    q_breakeven = _quantize_cent(breakeven_stop)
    if 0 < q_breakeven < current_price - PRICE_EPS:
        candidates.append((q_breakeven, f"保本鎖定線 {q_breakeven:.2f}"))
    if clean_sma is not None:
        q_sma = _quantize_cent(clean_sma)
        if 0 < q_sma < current_price - PRICE_EPS:
            candidates.append((q_sma, f"10MA {q_sma:.2f}"))
    if clean_support is not None:
        q_support = _quantize_cent(clean_support)
        if 0 < q_support < current_price - PRICE_EPS:
            candidates.append((q_support, f"近端支撐 {q_support:.2f}"))

    if not candidates:
        if current_stop_price is not None:
            return Ch4TrailingStopResult(
                decision=_hold(
                    symbol,
                    action,
                    f"現價 {current_price:.2f} 未高於可用移動止盈候選價位，維持原停損 {current_stop_price:.2f}（已取消 T+{max_days} 時間停損）",
                ),
                suggested_stop_price=current_stop_price,
                raised=False,
                sma_10=clean_sma,
                session_vwap=clean_vwap,
                near_support=clean_support,
            )
        return Ch4TrailingStopResult(
            decision=_hold(
                symbol,
                action,
                "現價未高於保本或移動止盈候選價位，暫不上移停損",
            ),
            suggested_stop_price=None,
            raised=False,
            sma_10=clean_sma,
            session_vwap=clean_vwap,
            near_support=clean_support,
        )

    candidate, best_label = max(candidates, key=lambda item: item[0])
    effective_stop = (
        max(candidate, current_stop_price)
        if current_stop_price is not None
        else candidate
    )
    raised = (
        current_stop_price is None or effective_stop > current_stop_price + PRICE_EPS
    )

    notes_list: list[str] = [
        f"10MA：{clean_sma:.2f}" if clean_sma is not None else "10MA：缺值",
        (
            f"短線參考 Session VWAP：{clean_vwap:.2f}"
            if clean_vwap is not None
            else "短線參考 Session VWAP：缺值"
        ),
    ]
    if clean_support is not None:
        notes_list.append(f"近端支撐：{clean_support:.2f}")
    notes_list.append(f"已取消 T+{max_days} 時間停損到期強制平倉")
    notes = tuple(notes_list)

    if not raised:
        assert (
            current_stop_price is not None
        )  # current_stop_price 為 None 時 raised 必為 True
        return Ch4TrailingStopResult(
            decision=ExitDecision(
                symbol=symbol,
                action=action,
                priority=_NO_ACT_PRIORITY,
                should_act=False,
                reasons=(
                    f"通道 4 目前停損 {current_stop_price:.2f} 已高於或等於候選移動止盈價 {candidate:.2f}，維持原單不上移（已取消 T+{max_days} 時間停損）",
                ),
                notes=notes,
            ),
            suggested_stop_price=effective_stop,
            raised=False,
            sma_10=clean_sma,
            session_vwap=clean_vwap,
            near_support=clean_support,
        )

    path_tag = "（路徑 C PEAD）" if ch4_path == "C" else ""
    return Ch4TrailingStopResult(
        decision=ExitDecision(
            symbol=symbol,
            action=action,
            priority="P2",
            should_act=True,
            reasons=(
                f"通道 4{path_tag}已鎖定保本停損（+0.2%），已取消 T+{max_days} 時間停損",
                f"建議將 STOP MARKET 上移至 {effective_stop:.2f}（依據：{best_label}）",
            ),
            notes=notes,
            red_line=f"STOP MARKET {effective_stop:.2f}",
        ),
        suggested_stop_price=effective_stop,
        raised=True,
        sma_10=clean_sma,
        session_vwap=clean_vwap,
        near_support=clean_support,
    )


def evaluate_ch4_regime_or_mdd_exit(
    symbol: str,
    regime: RegimeDecision,
    *,
    rolling_30d_mdd: Optional[float] = None,
    mdd_level: Optional[str] = None,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    breakeven_locked: bool = False,
    entry_price: Optional[float] = None,
    current_price: Optional[float] = None,
    current_stop_price: Optional[float] = None,
) -> ExitDecision:
    """通道 4 體制 C 與 MDD（≤ guard 黃燈線／黃紅燈）強制清倉判定；體制 B 深負與 HY OAS 警戒／實質減碼且未觸發體制 C／MDD 時免市價強平。"""
    action = CH4_ACTION_LIQUIDATE
    liquidate, reasons = is_channel4_force_liquidate(
        regime,
        rolling_30d_mdd=rolling_30d_mdd,
        mdd_level=mdd_level,
        guard_profile=guard_profile,
    )
    if liquidate:
        return ExitDecision(
            symbol=symbol,
            action=action,
            priority="P0",
            should_act=True,
            reasons=reasons,
            notes=("立即清倉通道 4 零股並將資金轉泊 BOXX",),
        )
    caps = resolve_throttle_caps(
        tier=hy_oas_tier, hysteresis_locked=hy_oas_hysteresis_locked
    )
    if caps.effective_tier in (TIER_CAUTION, TIER_REDUCE):
        protected = is_ch4_profit_protected(
            breakeven_locked,
            entry_price=entry_price,
            current_price=current_price,
            current_stop_price=current_stop_price,
            profile=guard_profile,
        )
        if protected:
            return _hold(
                symbol,
                action,
                f"HY OAS {tier_badge(caps.effective_tier)}（未觸發體制 C 與 MDD 強平）："
                "不對通道 4 發動市價清倉，已鎖保本贏家（浮盈 ≥ +2.5%、停損 ≥ 進場價 × 1.002）"
                "維持 Session VWAP／10MA 移動止盈追蹤",
            )
        return _hold(
            symbol,
            action,
            f"HY OAS {tier_badge(caps.effective_tier)}（未觸發體制 C 與 MDD 強平）："
            "不對通道 4 發動市價清倉（已鎖保本贏家〔浮盈 ≥ +2.5%、停損 ≥ 進場價 × 1.002〕"
            "維持 Session VWAP／10MA 移動止盈追蹤；未保本部位依 T+3 時間停損收斂）",
        )
    if caps.effective_tier == TIER_SYSTEMIC:
        return _hold(
            symbol,
            action,
            f"HY OAS {tier_badge(caps.effective_tier)}（高度疑似體制 C 風險，惟未觸發體制 C 三鎖且 MDD 健康）："
            "不觸發體制 C 市價強制清倉，由既有停損、T+3 收斂或 Session VWAP／10MA 移動止盈控管",
        )
    if regime.regime == "B" and regime.regime_b_zone == "DEEP":
        if not regime.allow_channel4:
            return _hold(
                symbol,
                action,
                "體制 B 深負區域（< -1.0%）且 VTS 期限倒掛（> 1.00），但 MDD 健康：僅封鎖通道 4 新倉，既有部位續抱免強平",
            )
        return _hold(
            symbol,
            action,
            "體制 B 深負區域（< -1.0%）且 VTS ≤ 1.00、MDD 健康：通道 4 既有部位續抱免強平",
        )
    return _hold(
        symbol,
        action,
        f"體制 {regime.regime} 未觸發體制 C 且 MDD 健康，通道 4 既有部位不強制清倉",
    )


# ── Tier 2 日線 8／21 EMA 出場 ────────────────────────────────────────
# 全數出清動作代碼（排程沿用 BREAKDOWN_EXECUTE）
TIER2_EMA21_EXIT_ACTION: str = "TIER2_EMA21_EXIT"
# 跌破 8 EMA 的觀察卡／處置卡動作代碼
TIER2_EMA8_WATCH_ACTION: str = "TIER2_EMA8_WATCH"
TIER2_EMA8_ACT_ACTION: str = "TIER2_EMA8_ACT"
# Tier 1 沿用同一組判定，動作代碼與去重鍵分開
TIER1_EMA21_EXIT_ACTION: str = "TIER1_EMA21_EXIT"
TIER1_EMA8_WATCH_ACTION: str = "TIER1_EMA8_WATCH"
TIER1_EMA8_ACT_ACTION: str = "TIER1_EMA8_ACT"

_TIER2_EXIT_NOTE = "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後全數出清"
_TIER2_CC_ACTIVE = "先平倉 Covered Call 再賣股"
_TIER2_CC_UNKNOWN = "若有賣出中的 Covered Call，請先平倉再賣股"
_TIER2_UNKNOWN_STOP = "目前停損未知：請勿下調任何既有停損"
_TIER1_OVERRIDE = (
    "本卡優先於同日任何移動停損卡（含通道 4 10MA 移動止盈線更新）："
    "依本卡全數出清，出清前保留既有停損單，不得下調"
)
_NOT_A_SELL = "本卡不是賣出指示：維持既有停損，不得下調"
_RAISE_ONLY_STOP = "停損只可上移：若券商既有停損已高於本卡價位，維持既有停損"


class Tier2EmaKind(str, Enum):
    NONE = "NONE"
    EXIT_21 = "EXIT_21"  # 收盤跌破 21 EMA：次日全數出清
    WATCH_8 = "WATCH_8"  # 第 1 日收盤低於 8 EMA：觀察
    ACT_8 = "ACT_8"  # 第 2 日仍未站回：減半或上移停損
    LOG_8 = "LOG_8"  # 第 3 日起：僅記錄
    DATA_GAP = "DATA_GAP"


@dataclass(frozen=True)
class Tier2EmaResult:
    """Tier 2 日線 EMA 出場判定。

    `streak` 為開倉後連續收盤低於當日 8 EMA 的日數；`breakdown_low` 為其首日低點；
    `new_stop` 僅在上移停損不會下調且低於今日收盤時給值。
    """

    kind: Tier2EmaKind
    close: Optional[float] = None
    ema_8: Optional[float] = None
    ema_21: Optional[float] = None
    streak: int = 0
    breakdown_low: Optional[float] = None
    shares: Optional[float] = None
    halve_shares: Optional[int] = None
    new_stop: Optional[float] = None
    stop_known: bool = False


def evaluate_tier2_ema_exit(
    closes: Sequence[float],
    ema_8: Optional[Sequence[float]],
    ema_21: Optional[Sequence[float]],
    dates: Sequence[date],
    lows: Sequence[Optional[float]],
    opened_date: Optional[date],
    current_stop_price: Optional[float],
    shares: Optional[float],
) -> Tier2EmaResult:
    """以含今日的日線判定 Tier 2 的 8／21 EMA 出場。

    `closes`、`dates`、`lows` 由舊到新且等長；`ema_8`／`ema_21` 與 `closes` 尾端對齊。
    「跌破」為嚴格低於（扣除容差）。`opened_date` 未知時以整段序列計算連續日數。
    資料缺漏回 `DATA_GAP`（不得當成「不需出場」）。
    """
    if (
        not closes
        or len(dates) != len(closes)
        or len(lows) != len(closes)
        or not ema_8
        or not ema_21
        or len(ema_8) > len(closes)
        or len(ema_21) > len(closes)
    ):
        return Tier2EmaResult(Tier2EmaKind.DATA_GAP)
    close, fast, slow = closes[-1], ema_8[-1], ema_21[-1]
    if not _valid_price(close) or not _valid_price(fast) or not _valid_price(slow):
        return Tier2EmaResult(Tier2EmaKind.DATA_GAP)

    streak = 0
    for back in range(1, len(ema_8) + 1):
        if opened_date is not None and dates[-back] < opened_date:
            break
        if not _below(closes[-back], ema_8[-back]):
            break
        streak += 1

    if _below(close, slow):
        kind = Tier2EmaKind.EXIT_21
    elif streak == 0:
        kind = Tier2EmaKind.NONE
    elif streak == 1:
        kind = Tier2EmaKind.WATCH_8
    elif streak == 2:
        kind = Tier2EmaKind.ACT_8
    else:
        kind = Tier2EmaKind.LOG_8

    breakdown_low: Optional[float] = None
    if streak:
        low = lows[-streak]
        breakdown_low = low if _valid_price(low) else None
    stop_known = _valid_price(current_stop_price)
    new_stop: Optional[float] = None
    if (
        breakdown_low is not None
        and _below(breakdown_low, close)
        and (
            current_stop_price is None
            or not stop_known
            or _below(current_stop_price, breakdown_low)
        )
    ):
        new_stop = breakdown_low

    held = shares if _valid_price(shares) else None
    halve = math.floor(held / 2) if held is not None else 0
    return Tier2EmaResult(
        kind=kind,
        close=close,
        ema_8=fast,
        ema_21=slow,
        streak=streak,
        breakdown_low=breakdown_low,
        shares=held,
        halve_shares=halve if halve >= 1 else None,
        new_stop=new_stop,
        stop_known=stop_known,
    )


def tier2_cc_lines(cc_flag: Optional[bool]) -> tuple[str, ...]:
    """賣股指示前置的備兌提醒；`None`（無紀錄或讀取失敗）視為可能持有。"""
    if cc_flag is False:
        return ()
    return (_TIER2_CC_ACTIVE if cc_flag else _TIER2_CC_UNKNOWN,)


def append_tier2_cc_reason(
    reason: Optional[str], cc_flag: Optional[bool]
) -> Optional[str]:
    """在既有排程內容後補上備兌提醒；不需改寫回 None（可重複呼叫）。"""
    lines = tier2_cc_lines(cc_flag)
    if not lines:
        return None
    text = reason or ""
    if lines[0] in text or _TIER2_CC_ACTIVE in text:
        return None
    return f"{text}；{lines[0]}" if text else lines[0]


_CC_LINES = (_TIER2_CC_ACTIVE, _TIER2_CC_UNKNOWN)


def prepend_cc_line(decision: ExitDecision, cc_flag: Optional[bool]) -> ExitDecision:
    """賣股決策的第一條原因補上備兌提醒；已有提醒或明確沒有 CC 時原樣回傳。"""
    lines = tier2_cc_lines(cc_flag)
    if not lines or any(r in _CC_LINES for r in decision.reasons):
        return decision
    return replace(decision, reasons=(*lines, *decision.reasons))


def strip_cc_reason(reason: Optional[str]) -> str:
    """移除排程內容裡的備兌提醒（出卡當下另以登記現況重新判定）。"""
    return "；".join(p for p in (reason or "").split("；") if p and p not in _CC_LINES)


def build_tier2_ema21_exit_decision(
    symbol: str,
    result: Tier2EmaResult,
    cc_flag: Optional[bool],
    *,
    tier_label: str = "Tier 2",
    action: str = TIER2_EMA21_EXIT_ACTION,
) -> ExitDecision:
    """`EXIT_21` → P0 全數出清決策（`reasons` 同時作為排程動作內容）。"""
    if result.kind is not Tier2EmaKind.EXIT_21:
        return _hold(symbol, action, "未跌破 21 EMA，不動作")
    return ExitDecision(
        symbol=symbol,
        action=action,
        priority="P0",
        should_act=True,
        reasons=(
            f"{tier_label} 收盤 {result.close:.2f} 跌破日線 21 EMA {result.ema_21:.2f}，"
            "次一交易日首輪執行窗全數出清",
            *tier2_cc_lines(cc_flag),
            "出清後請撤銷該標的停損單",
        ),
        notes=(_TIER2_EXIT_NOTE,),
        schedule_next_day=True,
    )


def tier2_ema8_card_lines(
    result: Tier2EmaResult, cc_flag: Optional[bool]
) -> tuple[str, ...]:
    """`WATCH_8`／`ACT_8` 觀察卡內文；其他判定回空 tuple。"""
    if result.kind not in (Tier2EmaKind.WATCH_8, Tier2EmaKind.ACT_8):
        return ()
    low_text = (
        "缺值" if result.breakdown_low is None else f"${result.breakdown_low:,.2f}"
    )
    lines = [
        f"收盤 {result.close:.2f} 連續 {result.streak} 日低於日線 8 EMA {result.ema_8:.2f}"
        f"（仍未跌破 21 EMA {result.ema_21:.2f}）",
        f"跌破日低點：{low_text}",
        *tier2_cc_lines(cc_flag),
    ]
    if result.shares is None:
        halve_text: Optional[str] = "減半（股數未知，依實際持股向下取整）"
    elif result.halve_shares is None:
        halve_text = None
        lines.append(f"持股 {result.shares:g} 股，無法減半")
    else:
        halve_text = f"減半（賣出 {result.halve_shares} 股）"

    options: list[str] = []
    if halve_text is not None:
        options.append(halve_text)
    if result.new_stop is not None:
        options.append(f"把停損移至跌破日低點 ${result.new_stop:,.2f}")
    else:
        lines.append("跌破日低點缺值、未高於現有停損或不低於收盤：不建議移動停損")

    if result.kind is Tier2EmaKind.WATCH_8:
        if options:
            lines.append(f"若下一交易日收盤未站回 8 EMA，{'或'.join(options)}")
        else:
            lines.append(
                "若下一交易日收盤未站回 8 EMA，請重新評估部位（維持現有停損，勿下調）"
            )
    elif options:
        lines.append(f"未站回 8 EMA，請執行：{'或'.join(options)}")
    else:
        lines.append("未站回 8 EMA：無可執行的減量選項，維持現有停損，勿下調")

    if halve_text is not None:
        lines.append(
            "減半後請撤銷舊停損單，為全部剩餘股數重掛一張 STOP MARKET（GTC_90），"
            "停損價不得低於原停損"
        )
    if result.new_stop is not None:
        lines.append("移動停損時先撤銷舊單，僅保留一張 STOP MARKET（GTC_90）")
    if not result.stop_known:
        lines.append(_TIER2_UNKNOWN_STOP)
    return tuple(lines)


# ── Tier 1 日線 8／21 EMA 出場 ────────────────────────────────────────
def below_ema21_streak_start(
    closes: Sequence[float],
    ema_21: Optional[Sequence[float]],
    dates: Sequence[date],
) -> Optional[date]:
    """到今日為止連續收盤嚴格低於 21 EMA 的那一段的起始日。

    `closes`、`dates` 由舊到新且等長；`ema_21` 與 `closes` 尾端對齊。
    今日未跌破或資料不符回 None。可取得的均線全部都在跌破中時起始日未知，回
    `date.min`（一律視為早於規則啟用日，不得據此全數出清）。
    """
    if not closes or len(dates) != len(closes) or not ema_21:
        return None
    if len(ema_21) > len(closes):
        return None
    start: Optional[date] = None
    for back in range(1, len(ema_21) + 1):
        if not _below(closes[-back], ema_21[-back]):
            return start
        start = dates[-back]
    return date.min


def tier1_ema21_hold_reasons(
    streak_start: Optional[date],
    activated_date: date,
    opened_date: Optional[date],
    buy_and_hold: bool,
) -> tuple[str, ...]:
    """Tier 1 跌破 21 EMA 時不出全數出清卡的原因；空 tuple 代表應全數出清。

    開倉日未知時不以它判定。
    """
    reasons: list[str] = []
    if buy_and_hold:
        reasons.append("已標記為長期持有")
    if streak_start is None or streak_start == date.min:
        reasons.append("本段跌破的起始日早於可取得的日線資料")
    else:
        if streak_start < activated_date:
            reasons.append(
                f"本段跌破始於 Tier 1 EMA 出場規則啟用日 {activated_date.isoformat()} 之前"
            )
        if opened_date is not None and streak_start < opened_date:
            reasons.append(f"本段跌破始於建倉日 {opened_date.isoformat()} 之前")
    return tuple(reasons)


def below_ema21_last_ok(
    dates: Sequence[date], streak_start: Optional[date]
) -> Optional[date]:
    """跌破段起始日的前一根日線日期（最後一次收在 21 EMA 上方）；起始日未知回 None。"""
    if streak_start is None or streak_start == date.min:
        return None
    earlier = [d for d in dates if d < streak_start]
    return earlier[-1] if earlier else None


def tier1_ema21_carried_reasons(
    last_ok: Optional[date], exempt_through: Optional[str]
) -> tuple[str, ...]:
    """延續既有豁免的原因；空 tuple 代表沒有可延續的豁免。

    `exempt_through` 是本引擎最後一次親見豁免段仍在跌破中的交易日（ISO 日期）。
    只有日期晚於它的日線站回 21 EMA 才解除豁免；歷史日線事後修正不解除。
    """
    if exempt_through is None:
        return ()
    if last_ok is not None and last_ok.isoformat() > exempt_through:
        return ()
    return (
        f"系統最後於 {exempt_through} 確認本標的處於不出清的跌破段，"
        "其後未見站回 21 EMA",
    )


def build_tier1_ema21_exit_decision(
    symbol: str, result: Tier2EmaResult, cc_flag: Optional[bool]
) -> ExitDecision:
    """Tier 1 的 `EXIT_21` → P0 全數出清決策；備兌提醒置於第一行。"""
    decision = build_tier2_ema21_exit_decision(
        symbol,
        result,
        False,
        tier_label="Tier 1",
        action=TIER1_EMA21_EXIT_ACTION,
    )
    if not decision.should_act:
        return decision
    return prepend_cc_line(
        replace(decision, reasons=(*decision.reasons, _TIER1_OVERRIDE)), cc_flag
    )


def tier1_ema21_reminder_lines(
    result: Tier2EmaResult,
    streak_start: Optional[date],
    hold_reasons: Sequence[str],
    cc_flag: Optional[bool],
) -> tuple[str, ...]:
    """跌破 21 EMA 但不出清時的提醒卡內文。"""
    since = (
        ""
        if streak_start is None or streak_start == date.min
        else f"（本段自 {streak_start.isoformat()} 起）"
    )
    lines = [
        f"收盤 {result.close:.2f} 低於日線 21 EMA {result.ema_21:.2f}{since}",
        f"不出全數出清卡：{'、'.join(hold_reasons)}",
        *tier2_cc_lines(cc_flag),
        _NOT_A_SELL,
    ]
    if not result.stop_known:
        lines.append(_TIER2_UNKNOWN_STOP)
    return tuple(lines)


def tier1_ema8_card_lines(
    result: Tier2EmaResult, cc_flag: Optional[bool], *, buy_and_hold: bool
) -> tuple[str, ...]:
    """Tier 1 的 8 EMA 卡內文；長期持有只提醒、不給減量或移動停損指示。"""
    if result.kind not in (Tier2EmaKind.WATCH_8, Tier2EmaKind.ACT_8):
        return ()
    if not buy_and_hold:
        lines = tier2_ema8_card_lines(result, cc_flag)
        if result.new_stop is None:
            return lines
        return (*lines, _RAISE_ONLY_STOP)
    reminder = [
        f"收盤 {result.close:.2f} 連續 {result.streak} 日低於日線 8 EMA {result.ema_8:.2f}"
        f"（仍未跌破 21 EMA {result.ema_21:.2f}）",
        "已標記為長期持有：僅提醒，不建議減量",
        _NOT_A_SELL,
    ]
    if not result.stop_known:
        reminder.append(_TIER2_UNKNOWN_STOP)
    return tuple(reminder)


def ema_data_gap_card_lines() -> tuple[str, ...]:
    """盤後視窗結束前仍無法評估 8／21 EMA 時的提醒內文。"""
    return ("今日無法評估 8/21 EMA，請人工檢查", _NOT_A_SELL)
