"""推播引擎第三層持倉出場規則：尾盤確認、體制強制出場、第 0 段時間停損、盤後破底、停損觸價偵測。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`；日期與時間一律由呼叫端傳入。
所有輸入皆 fail-closed：NaN／None／inf／負值一律回「不動作」並附原因，不拋例外、不放行。
本模組只回傳 ExitDecision，不修改任何既有出場（regime_hedge、anti_washout 等）。
通道 4 的保本觸發與時間停損取自 `profile`，MDD 強平門檻取自 `guard_profile`（省略時皆為基準組）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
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
