"""個股倉位分級：8 檔硬頂、Tier 2 進場閘門與股數精算、跨層未保本風險、升級 Tier 1（葉模組）。

接線狀態：總檔數上限經 `services/stock_slot_service.py` 接線；Tier 2 接線位於 `cogs/trading/push_engine_tier2.py`。

純函式模組：不做 I/O、不讀資料庫、不讀系統時間、不含任何時間窗；日期與事件狀態由呼叫端傳入。
比例一律用小數（`0.050` = 5%）。缺值、非有限值與布林一律 fail-closed，不當成 0；
`holdings=None` 代表持倉讀取失敗，不等於「無持倉」。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import Enum
from typing import Optional, TypeGuard

from market_analysis.breakeven_gate import BREAKEVEN_MIN_UNREALIZED_R
from market_analysis.dynamic_rollover.constants import (
    INDEX_INVERSE_MAP,
    SECTOR_INVERSE_MAP,
    SINGLE_STOCK_INVERSE_MAP,
)
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
    PLUS2X_ETF_SYMBOLS,
)
from market_analysis.escape_valve import STATUS_INACTIVE
from market_analysis.hy_oas_throttle import TIER_NORMAL, HyOasTier
from market_analysis.mdd_guard import STATE_NORMAL
from market_analysis.push_engine.ch1_mechanisms import WEEKLY_PIN_NOISE_THRESHOLD
from market_analysis.push_engine.common import EARNINGS_LOCK_DAYS
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    Tier2Blackout,
)

# 槽位
MAX_STOCK_SLOTS: int = 8
MAX_TIER1_SLOTS: int = 8
MAX_TIER2_SLOTS: int = 2
MAX_STAGE0_PROBE_SLOTS: int = 1
# 槓桿／反向 ETF（含避險路由表所有商品）
LEVERAGED_ETF_SYMBOLS: frozenset[str] = frozenset(
    {
        "TQQQ",
        "SPXL",
        "SPXS",
        "UPRO",
        "SDS",
        "QID",
        "TZA",
        "TNA",
        "SOXL",
        "NUGT",
        "DUST",
        "LABU",
        "LABD",
        *INDEX_INVERSE_MAP.values(),
        *SECTOR_INVERSE_MAP.values(),
        *(etf for tiers in SINGLE_STOCK_INVERSE_MAP.values() for etf in tiers.values()),
    }
)
# 不占個股槽位的標的；未列名的 ETF 一律當個股計（保守方向）
SLOT_EXCLUDED_SYMBOLS: frozenset[str] = (
    frozenset({"SPY", "QQQ"})
    | CASH_EQUIVALENT_SYMBOLS
    | MINUS1X_ETF_SYMBOLS
    | MINUS3X_ETF_SYMBOLS
    | PLUS2X_ETF_SYMBOLS
    | LEVERAGED_ETF_SYMBOLS
)

# Tier 2 名目與風險上限（佔 NAV 小數）
TIER2_BREAKOUT_SINGLE_PCT: float = 0.015
TIER2_PULLBACK_SINGLE_PCT: float = 0.030
TIER2_TOTAL_MAX_PCT: float = 0.050
TIER2_SINGLE_RISK_PCT: float = 0.0025
TIER2_TOTAL_RISK_PCT: float = 0.0045

# 跨層門檻（體制 B 與 A→B 遲滯警戒態）；NAV 比例皆為小數
CROSS_TIER_OPEN_RISK_MAX_PCT: float = 0.010
LEGACY_TIER1_MV_MAX_PCT: float = 0.40
# 停損觸發價 ÷ 均價達此比值即視為保本（未保本風險 0）
BREAKEVEN_LOCK_RATIO: float = 1.002

# 停損與技術門檻
TIER2_STOP_ATR_MULTIPLE: float = 1.5
TIER2_STOP_FLOOR_RATIO: float = 0.915
TIER2_MIN_HTF_POSITIVE: int = 2

FLAG_TIER2_MACRO_EXEMPT = "TIER2_MACRO_EXEMPT"
CODE_OK = "OK"
CODE_SLOT_CAP = "BLOCK_STOCK_SLOT_CAP"
CODE_CROSS_TIER_RISK = "BLOCK_CROSS_TIER_RISK"
CODE_NO_PYRAMID_REGIME_B = "BLOCK_TIER2_NO_PYRAMID_IN_REGIME_B"
CODE_BUY_AND_HOLD_SYMBOL = "BLOCK_BUY_AND_HOLD_SYMBOL"
CODE_TIER2_UPGRADE_REQUIRED = "BLOCK_TIER2_UPGRADE_REQUIRED"
REASON_SLOT_CAP = f"BLOCKED: 全帳戶個股已達 {MAX_STOCK_SLOTS}/{MAX_STOCK_SLOTS} 硬頂"
REASON_TIER2_SLOT_CAP = (
    f"BLOCKED: Tier 2 已達 {MAX_TIER2_SLOTS}/{MAX_TIER2_SLOTS} 檔上限"
)
REASON_TIER2_BUDGET = f"BLOCKED: Tier 2 {TIER2_TOTAL_MAX_PCT * 100:.1f}% 名目額度已用罄"
REASON_BUY_AND_HOLD_SYMBOL = "BLOCKED: 標的已標記長期持有,不與戰術倉混計"
REASON_TIER2_UPGRADE_REQUIRED = (
    "BLOCKED: 標的為既有 Tier 2 持倉，轉 Tier 1 須走升級檢核"
)

_EPS: float = 1e-9


class PositionTier(str, Enum):
    TIER1_ATTACK = "TIER1_ATTACK"
    TIER2_HTF_PROBE = "TIER2_HTF_PROBE"
    STAGE0_PROBE = "STAGE0_PROBE"


class Tier2Subtype(str, Enum):
    HIGH_COMPRESSION_BREAKOUT = "HIGH_COMPRESSION_BREAKOUT"
    MTF_PS_PULLBACK = "MTF_PS_PULLBACK"


_SINGLE_CAPS: dict[Tier2Subtype, float] = {
    Tier2Subtype.HIGH_COMPRESSION_BREAKOUT: TIER2_BREAKOUT_SINGLE_PCT,
    Tier2Subtype.MTF_PS_PULLBACK: TIER2_PULLBACK_SINGLE_PCT,
}


@dataclass(frozen=True)
class StockHolding:
    """單一持倉列。`market_value`／`open_risk` 為美元；`open_risk` 是觸及停損的虧損額（≥ 0）。"""

    symbol: str
    tier: PositionTier
    quantity: Optional[float]
    market_value: Optional[float]
    open_risk: Optional[float] = None
    unrealized_r: Optional[float] = None
    space_exhausted: Optional[bool] = None
    below_ema8_unreclaimed: Optional[bool] = None
    buy_and_hold: bool = False
    # 未消化加碼卡的預估部位：只計入市值與風險額度，不參與升級檢核與汰弱排序
    pending_add_on: bool = False


@dataclass(frozen=True)
class SlotCounts:
    tier1: int
    tier2: int
    probe: int

    @property
    def total(self) -> int:
        return self.tier1 + self.tier2 + self.probe


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    code: str
    reason: str
    warnings: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Tier2GateDecision(GateDecision):
    tier2_max_nav_pct: float = 0.0
    disable_wall_tp_rr: bool = False

    @property
    def tier2_allowed(self) -> bool:
        return self.allowed


@dataclass(frozen=True)
class Tier2GateInputs:
    """Tier 2 進場閘門輸入。

    `blackout` 由 `silence_gate.tier2_blackout` 產生；`None` 代表總經日曆未知。
    `below_vwap`／`m15_momentum` 僅作註記，不否決 Tier 2；`iv_fetch_failed` 不影響現股。
    """

    symbol: str
    holdings: Optional[Sequence[StockHolding]]
    nav: Optional[float]
    regime: Optional[str]
    hy_tier: Optional[HyOasTier]
    hy_oas_locked: Optional[bool]
    mdd_level: Optional[str]
    escape_valve_status: Optional[str]
    has_long_stopout_today: Optional[bool]
    daily_active_trades: Optional[int]
    w_positive: Optional[bool]
    d3_positive: Optional[bool]
    d_positive: Optional[bool]
    daily_close: Optional[float]
    ema_21: Optional[float]
    blackout: Optional[Tier2Blackout]
    today_et: date
    earnings_date: Optional[date]
    near_dte_share: Optional[float]
    below_vwap: Optional[bool] = None
    m15_momentum: Optional[float] = None
    iv_fetch_failed: bool = False
    # A→B 遲滯警戒態設 True；體制 B 一律套用跨層門檻
    cross_tier_gate: bool = False


@dataclass(frozen=True)
class Tier2Size:
    shares: int
    reason: Optional[str]
    notional: float = 0.0
    risk: float = 0.0


@dataclass(frozen=True)
class Tier2UpgradeInputs:
    """升級輸入。`aggressive_mode` 為體制 A 積極模式是否解鎖；`pyramid_conditions_met` 為金字塔三條件。"""

    symbol: str
    holdings: Optional[Sequence[StockHolding]]
    regime: Optional[str]
    aggressive_mode: Optional[bool]
    pyramid_conditions_met: Optional[bool]
    hy_tier: Optional[HyOasTier]
    hy_oas_locked: Optional[bool]
    mdd_level: Optional[str]
    escape_valve_status: Optional[str]
    has_long_stopout_today: Optional[bool]
    daily_active_trades: Optional[int]


@dataclass(frozen=True)
class Tier2UpgradeDecision(GateDecision):
    symbol: str = ""
    weakest_tier1: tuple[str, ...] = ()


@dataclass(frozen=True)
class CrossTierRisk:
    """跨層門檻檢核結果；`*_pct` 為佔 NAV 小數，`remaining_usd` 為美元。無法計算的欄位為 None。"""

    ok: bool
    legacy_tier1_risk_pct: Optional[float]
    tier2_risk_pct: Optional[float]
    total_pct: Optional[float]
    remaining_usd: Optional[float]
    legacy_tier1_mv_pct: Optional[float]
    reasons: tuple[str, ...]


def _finite(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _positive(value: object) -> TypeGuard[float]:
    return _finite(value) and value > 0


def _norm(symbol: str) -> str:
    return symbol.strip().upper()


def position_open_risk_usd(
    avg_cost: Optional[float],
    stop_trigger: Optional[float],
    shares: Optional[float],
) -> Optional[float]:
    """多頭部位觸及停損的虧損美元；停損達均價 × 1.002 為 0，任一輸入缺值或非正回 None。"""
    if not (_positive(avg_cost) and _positive(stop_trigger) and _positive(shares)):
        return None
    if stop_trigger >= avg_cost * BREAKEVEN_LOCK_RATIO - _EPS:
        return 0.0
    return max(0.0, avg_cost - stop_trigger) * shares


def _is_held(holding: StockHolding) -> bool:
    """股數為帶號數；缺值或無效股數保守視為仍持有。"""
    qty = holding.quantity
    return not _finite(qty) or abs(qty) > _EPS


def _stock_lots(holdings: Sequence[StockHolding]) -> list[StockHolding]:
    return [
        h
        for h in holdings
        if _is_held(h) and _norm(h.symbol) not in SLOT_EXCLUDED_SYMBOLS
    ]


def _slot_lots(holdings: Sequence[StockHolding]) -> list[StockHolding]:
    """占用槽位的批次：排除長期持有。Tier 2 名目額度與風險見 `_charged_lots`。"""
    return [h for h in _stock_lots(holdings) if h.buy_and_hold is not True]


def _effective_tiers(lots: Sequence[StockHolding]) -> dict[str, PositionTier]:
    """每標的一個層級；同標的出現在多層時 Tier 1 優先，其次 Tier 2。"""
    order = (
        PositionTier.TIER1_ATTACK,
        PositionTier.TIER2_HTF_PROBE,
        PositionTier.STAGE0_PROBE,
    )
    tiers: dict[str, PositionTier] = {}
    for lot in lots:
        symbol = _norm(lot.symbol)
        current = tiers.get(symbol)
        if current is None or order.index(lot.tier) < order.index(current):
            tiers[symbol] = lot.tier
    return tiers


def count_stock_slots(
    holdings: Optional[Sequence[StockHolding]],
) -> Optional[SlotCounts]:
    """全帳戶個股槽位（以標的去重，不含長期持有）；持倉讀取失敗回傳 None。"""
    if holdings is None:
        return None
    values = list(_effective_tiers(_slot_lots(holdings)).values())
    return SlotCounts(
        tier1=values.count(PositionTier.TIER1_ATTACK),
        tier2=values.count(PositionTier.TIER2_HTF_PROBE),
        probe=values.count(PositionTier.STAGE0_PROBE),
    )


def check_total_stock_slots(
    holdings: Optional[Sequence[StockHolding]],
    symbol: str,
) -> GateDecision:
    """總檔數硬頂（不分層級）；長期持有標的不得另開戰術倉。"""
    if holdings is None:
        return GateDecision(False, "BLOCK_HOLDINGS_UNKNOWN", "持倉讀取失敗，不開新倉")
    target = _norm(symbol)
    if target in SLOT_EXCLUDED_SYMBOLS:
        return GateDecision(True, CODE_OK, "不占用新槽位")
    if any(
        lot.buy_and_hold is True and _norm(lot.symbol) == target
        for lot in _stock_lots(holdings)
    ):
        return GateDecision(False, CODE_BUY_AND_HOLD_SYMBOL, REASON_BUY_AND_HOLD_SYMBOL)
    counted = _effective_tiers(_slot_lots(holdings))
    if target in counted:
        return GateDecision(True, CODE_OK, "不占用新槽位")
    if len(counted) >= MAX_STOCK_SLOTS:
        return GateDecision(False, CODE_SLOT_CAP, REASON_SLOT_CAP)
    return GateDecision(True, CODE_OK, "槽位可用")


def check_new_stock_slot(
    holdings: Optional[Sequence[StockHolding]],
    symbol: str,
    tier: PositionTier,
) -> GateDecision:
    """總檔數檢查後套用層級限制；同層級已持有者不受限，異層級已持有者仍受子上限。

    既有 Tier 2 標的不得以 Tier 1 進場，須走 `evaluate_tier2_upgrade`。
    """
    total = check_total_stock_slots(holdings, symbol)
    counts = count_stock_slots(holdings)
    if not total.allowed or holdings is None or counts is None:
        return total
    target = _norm(symbol)
    held_tier = _effective_tiers(_slot_lots(holdings)).get(target)
    if target in SLOT_EXCLUDED_SYMBOLS or held_tier == tier:
        return GateDecision(True, CODE_OK, "不占用新槽位")
    if held_tier == PositionTier.TIER2_HTF_PROBE and tier == PositionTier.TIER1_ATTACK:
        return GateDecision(
            False, CODE_TIER2_UPGRADE_REQUIRED, REASON_TIER2_UPGRADE_REQUIRED
        )
    if tier == PositionTier.TIER2_HTF_PROBE and counts.tier2 >= MAX_TIER2_SLOTS:
        return GateDecision(False, "BLOCK_TIER2_SLOT_CAP", REASON_TIER2_SLOT_CAP)
    if tier == PositionTier.STAGE0_PROBE and counts.probe >= MAX_STAGE0_PROBE_SLOTS:
        return GateDecision(
            False, "BLOCK_PROBE_SLOT_CAP", "BLOCKED: 第 0 段探針槽位已占用（1/1）"
        )
    return GateDecision(True, CODE_OK, "槽位可用")


def _notional_lots(holdings: Sequence[StockHolding]) -> list[StockHolding]:
    """計入名目額度的批次：戰術批次，加上標記長期持有的 Tier 2 批次。"""
    return [
        h
        for h in _stock_lots(holdings)
        if h.buy_and_hold is not True or h.tier == PositionTier.TIER2_HTF_PROBE
    ]


def _charged_lots(
    lots: Sequence[StockHolding], tiers: tuple[PositionTier, ...]
) -> list[StockHolding]:
    """`lots` 中批次自身層級或標的生效層級任一屬於 `tiers` 者計費。"""
    effective = _effective_tiers(lots)
    return [
        lot
        for lot in lots
        if lot.tier in tiers or effective[_norm(lot.symbol)] in tiers
    ]


def _used_value(
    holdings: Sequence[StockHolding], tiers: tuple[PositionTier, ...]
) -> Optional[float]:
    """指定層級的市值合計（非 Tier 2 的長期持有批次不計）；任一計費範圍批次市值缺值（含 0）即回傳 None。"""
    lots = _notional_lots(holdings)
    if any(not _finite(lot.market_value) or lot.market_value == 0 for lot in lots):
        return None
    return sum(
        (abs(lot.market_value or 0.0) for lot in _charged_lots(lots, tiers)), 0.0
    )


def tier2_remaining_budget(
    holdings: Optional[Sequence[StockHolding]],
    nav: Optional[float],
    regime: Optional[str],
) -> float:
    """Tier 2 剩餘名目額度（美元），只扣 Tier 2 市值。體制非 A／B 或無法計算回傳 0。"""
    if holdings is None or regime not in ("A", "B") or not _positive(nav):
        return 0.0
    used = _used_value(holdings, (PositionTier.TIER2_HTF_PROBE,))
    if used is None:
        return 0.0
    remaining = nav * TIER2_TOTAL_MAX_PCT - used
    return remaining if remaining > _EPS else 0.0


def _sum_open_risk(lots: Sequence[StockHolding]) -> Optional[float]:
    total = 0.0
    for lot in lots:
        risk = lot.open_risk
        if not _finite(risk) or risk < 0:
            return None
        total += risk
    return total


def _tier2_open_risk(holdings: Sequence[StockHolding]) -> Optional[float]:
    # 風險採全部個股批次（含長期持有）
    return _sum_open_risk(
        _charged_lots(_stock_lots(holdings), (PositionTier.TIER2_HTF_PROBE,))
    )


def evaluate_cross_tier_risk(
    holdings: Optional[Sequence[StockHolding]], nav: Optional[float]
) -> CrossTierRisk:
    """跨層門檻：舊 Tier 1＋Tier 2 未保本風險 ≤ 1.00% NAV，且舊 Tier 1 市值 ≤ 40% NAV。

    舊 Tier 1 不含長期持有與槓桿／反向 ETF；任一所需數值缺失即不放行。
    `ok` 只代表既有部位未超限，本次風險須另以 `remaining_usd` 為上限。
    """
    if holdings is None or not _positive(nav):
        reason = "持倉讀取失敗" if holdings is None else "NAV 缺失或無效"
        return CrossTierRisk(False, None, None, None, None, None, (reason,))

    tier2_lots = _charged_lots(_stock_lots(holdings), (PositionTier.TIER2_HTF_PROBE,))
    legacy = _charged_lots(_slot_lots(holdings), (PositionTier.TIER1_ATTACK,))
    counted = {id(lot) for lot in tier2_lots}
    tier2_risk = _sum_open_risk(tier2_lots)
    legacy_risk = _sum_open_risk([lot for lot in legacy if id(lot) not in counted])

    reasons: list[str] = []
    total: Optional[float] = None
    remaining: Optional[float] = None
    if tier2_risk is None or legacy_risk is None:
        reasons.append("未保本風險未知")
    else:
        total = tier2_risk + legacy_risk
        room = nav * CROSS_TIER_OPEN_RISK_MAX_PCT - total
        remaining = room if room > _EPS else 0.0
        if remaining <= 0:
            reasons.append(
                f"跨層未保本風險 {total / nav * 100:.2f}% 已達 "
                f"{CROSS_TIER_OPEN_RISK_MAX_PCT * 100:.2f}% 上限"
            )

    legacy_mv: Optional[float] = None
    if any(not _finite(h.market_value) or h.market_value == 0 for h in legacy):
        reasons.append("留存舊 Tier 1 市值未知")
    else:
        legacy_mv = sum((abs(h.market_value or 0.0) for h in legacy), 0.0)
        if legacy_mv > nav * LEGACY_TIER1_MV_MAX_PCT + _EPS:
            reasons.append(
                f"留存舊 Tier 1 市值 {legacy_mv / nav * 100:.1f}% 超過 "
                f"{LEGACY_TIER1_MV_MAX_PCT * 100:g}% 上限"
            )

    def pct(value: Optional[float]) -> Optional[float]:
        return None if value is None else value / nav

    return CrossTierRisk(
        ok=not reasons,
        legacy_tier1_risk_pct=pct(legacy_risk),
        tier2_risk_pct=pct(tier2_risk),
        total_pct=pct(total),
        remaining_usd=remaining,
        legacy_tier1_mv_pct=pct(legacy_mv),
        reasons=tuple(reasons),
    )


def _cross_tier_block_reason(state: CrossTierRisk) -> str:
    return f"BLOCKED: {'；'.join(state.reasons)}"


def tier2_remaining_risk(
    holdings: Optional[Sequence[StockHolding]],
    nav: Optional[float],
    *,
    cross_tier: bool = False,
) -> float:
    """Tier 2 風險剩餘額度（美元）；任一必要風險缺值回傳 0。

    `cross_tier=True`（體制 B／遲滯警戒態）另受單筆上限與跨層未保本風險剩餘額度限制。
    """
    if holdings is None or not _positive(nav):
        return 0.0
    used = _tier2_open_risk(holdings)
    if used is None:
        return 0.0
    remaining = nav * TIER2_TOTAL_RISK_PCT - used
    if cross_tier:
        headroom = evaluate_cross_tier_risk(holdings, nav).remaining_usd
        if headroom is None:
            return 0.0
        remaining = min(remaining, headroom, nav * TIER2_SINGLE_RISK_PCT)
    return remaining if remaining > _EPS else 0.0


def _account_state_block(
    *,
    hy_tier: Optional[HyOasTier],
    hy_oas_locked: Optional[bool],
    mdd_level: Optional[str],
    escape_valve_status: Optional[str],
    has_long_stopout_today: Optional[bool],
    daily_active_trades: Optional[int],
) -> Optional[tuple[str, str]]:
    """進場與升級共用的帳戶層阻擋；未知一律阻擋。"""
    if hy_tier != TIER_NORMAL:
        return "BLOCK_HY_OAS", "HY OAS 非 🟢 或未知，Tier 2 關閉（0%）"
    if hy_oas_locked is not False:
        return "BLOCK_HY_OAS_LOCKED", "HY OAS 恢復鎖定中或狀態未知"
    if mdd_level != STATE_NORMAL:
        return "BLOCK_MDD", "MDD 黃／紅燈或狀態未知"
    if escape_valve_status != STATUS_INACTIVE:
        return "BLOCK_ESCAPE_VALVE", "極端防禦逃生閥啟用中或狀態未知"
    if has_long_stopout_today is not False:
        return "BLOCK_LONG_STOPOUT", "今日已有多單停損或狀態未知"
    trades = daily_active_trades
    if not isinstance(trades, int) or isinstance(trades, bool) or trades < 0:
        return "BLOCK_DAILY_TRADES", "當日主動交易筆數未知"
    if trades >= DAILY_CIRCUIT_BREAKER_MAX_TRADES:
        return (
            "BLOCK_DAILY_TRADES",
            f"當日主動交易已達 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆上限",
        )
    return None


def evaluate_tier2_account(
    *,
    regime: Optional[str],
    hy_tier: Optional[HyOasTier],
    hy_oas_locked: Optional[bool],
    mdd_level: Optional[str],
    escape_valve_status: Optional[str],
    has_long_stopout_today: Optional[bool],
    daily_active_trades: Optional[int],
) -> GateDecision:
    """Tier 2 帳戶層閘門（與標的無關）；回傳第一個阻擋原因。"""
    if regime not in ("A", "B"):
        return GateDecision(False, "BLOCK_REGIME", "體制 C 或未知，Tier 2 關閉（0%）")
    state_block = _account_state_block(
        hy_tier=hy_tier,
        hy_oas_locked=hy_oas_locked,
        mdd_level=mdd_level,
        escape_valve_status=escape_valve_status,
        has_long_stopout_today=has_long_stopout_today,
        daily_active_trades=daily_active_trades,
    )
    if state_block is not None:
        return GateDecision(False, *state_block)
    return GateDecision(True, CODE_OK, "Tier 2 開放")


def format_tier2_account_line(
    decision: GateDecision,
    holdings: Optional[Sequence[StockHolding]],
    nav: Optional[float],
    regime: Optional[str],
    *,
    cross_tier: bool = False,
) -> str:
    """帳戶層 Tier 2 狀態單行文字；閘門放行但持倉、NAV、名目／風險額度或槽位不足時仍顯示關閉。

    體制 B 或 `cross_tier=True` 時另套跨層未保本風險與舊 Tier 1 市值門檻。
    """

    def closed(reason: str) -> str:
        return f"Tier 2：關閉（0%）｜{reason or 'N/A'}"

    if not decision.allowed:
        return closed(decision.reason)
    counts = count_stock_slots(holdings)
    if holdings is None or counts is None:
        return closed("持倉讀取失敗，不開新倉")
    if regime not in ("A", "B"):
        return closed("體制 C 或未知，Tier 2 關閉（0%）")
    if not _positive(nav):
        return closed("NAV 缺失或無效")
    if counts.total >= MAX_STOCK_SLOTS:
        return closed(REASON_SLOT_CAP)
    if counts.tier2 >= MAX_TIER2_SLOTS:
        return closed(REASON_TIER2_SLOT_CAP)
    used = _used_value(holdings, (PositionTier.TIER2_HTF_PROBE,))
    if used is None:
        return closed("持倉市值缺失，無法計算 Tier 2 額度")
    remaining = tier2_remaining_budget(holdings, nav, regime)
    if remaining <= 0:
        return closed(REASON_TIER2_BUDGET)
    if _tier2_open_risk(holdings) is None:
        return closed("既有 Tier 2 風險缺值，無法計算風險額度")
    if tier2_remaining_risk(holdings, nav) <= 0:
        return closed(
            f"BLOCKED: Tier 2 {TIER2_TOTAL_RISK_PCT * 100:.2f}% 風險額度已用罄"
        )
    if cross_tier or regime == "B":
        state = evaluate_cross_tier_risk(holdings, nav)
        if not state.ok:
            return closed(_cross_tier_block_reason(state))
    return (
        f"Tier 2：開放 ≤ {TIER2_TOTAL_MAX_PCT * 100:g}%"
        f"（已用 {used / nav * 100:.1f}%／剩餘 {remaining / nav * 100:.1f}%"
        f"｜{counts.tier2}/{MAX_TIER2_SLOTS} 檔）"
    )


def htf_positive_periods(inputs: Tier2GateInputs) -> tuple[str, ...]:
    pairs = (
        ("W", inputs.w_positive),
        ("3D", inputs.d3_positive),
        ("D", inputs.d_positive),
    )
    return tuple(name for name, positive in pairs if positive is True)


def _near_dte_warning(share: Optional[float]) -> Optional[str]:
    if not _finite(share) or not 0.0 <= share <= 1.0 + _EPS:
        return "WARNING: DTE ≤ 2 佔比缺失，不以末日牆計算停利與 R/R"
    if share >= WEEKLY_PIN_NOISE_THRESHOLD - _EPS:
        return f"WARNING: DTE ≤ 2 佔比 {share * 100:.0f}%，不以末日牆計算停利與 R/R"
    return None


def evaluate_tier2_gate(inputs: Tier2GateInputs) -> Tier2GateDecision:
    """Tier 2 進場閘門；回傳第一個阻擋原因。"""
    warnings: list[str] = []
    flags: list[str] = []
    dte_warning = _near_dte_warning(inputs.near_dte_share)
    disable_wall = dte_warning is not None
    if dte_warning is not None:
        warnings.append(dte_warning)

    def block(code: str, reason: str) -> Tier2GateDecision:
        return Tier2GateDecision(
            False,
            code,
            reason,
            tuple(warnings),
            tuple(flags),
            disable_wall_tp_rr=disable_wall,
        )

    holdings = inputs.holdings
    if holdings is None:
        return block("BLOCK_HOLDINGS_UNKNOWN", "持倉讀取失敗，不開新倉")
    account = evaluate_tier2_account(
        regime=inputs.regime,
        hy_tier=inputs.hy_tier,
        hy_oas_locked=inputs.hy_oas_locked,
        mdd_level=inputs.mdd_level,
        escape_valve_status=inputs.escape_valve_status,
        has_long_stopout_today=inputs.has_long_stopout_today,
        daily_active_trades=inputs.daily_active_trades,
    )
    if not account.allowed:
        return block(account.code, account.reason)

    cross_tier = inputs.cross_tier_gate or inputs.regime == "B"
    held_tier = _effective_tiers(_stock_lots(holdings)).get(_norm(inputs.symbol))
    if held_tier == PositionTier.TIER2_HTF_PROBE and cross_tier:
        state_name = "體制 B" if inputs.regime == "B" else "遲滯警戒態"
        return block(CODE_NO_PYRAMID_REGIME_B, f"{state_name}禁止對 Tier 2 加碼")
    if held_tier is not None:
        return block("BLOCK_ALREADY_HELD", "標的已持有，Tier 2 不得加碼")
    if _norm(inputs.symbol) in SLOT_EXCLUDED_SYMBOLS:
        return block("BLOCK_NOT_STOCK", "非個股標的，不適用 Tier 2")
    slot = check_new_stock_slot(holdings, inputs.symbol, PositionTier.TIER2_HTF_PROBE)
    if not slot.allowed:
        return block(slot.code, slot.reason)

    nav = inputs.nav
    if not _positive(nav):
        return block("BLOCK_NAV_UNKNOWN", "NAV 缺失或無效")
    if _used_value(holdings, (PositionTier.TIER2_HTF_PROBE,)) is None:
        return block("BLOCK_MARKET_VALUE_UNKNOWN", "持倉市值缺失，無法計算 Tier 2 額度")
    if tier2_remaining_budget(holdings, nav, inputs.regime) <= 0:
        return block("BLOCK_TIER2_BUDGET", REASON_TIER2_BUDGET)
    if cross_tier:
        cross = evaluate_cross_tier_risk(holdings, nav)
        if not cross.ok:
            return block(CODE_CROSS_TIER_RISK, _cross_tier_block_reason(cross))

    blackout = inputs.blackout
    if blackout is None:
        return block("BLOCK_MACRO_UNKNOWN", "總經日曆未知")
    if blackout.blocking:
        return block("BLOCK_MACRO_EVENT", f"總經黑窗：{blackout.blocking[0]}")
    if blackout.exempted:
        flags.append(FLAG_TIER2_MACRO_EXEMPT)

    if inputs.earnings_date is None:
        warnings.append("財報日未知，放行（請自行確認）")
    else:
        days = (inputs.earnings_date - inputs.today_et).days
        if 0 <= days <= EARNINGS_LOCK_DAYS:
            return block("BLOCK_EARNINGS", f"財報隔離：距財報 {days} 天（≈ 48 小時內）")

    if len(htf_positive_periods(inputs)) < TIER2_MIN_HTF_POSITIVE:
        return block("BLOCK_HTF", "W／3D／D 正向週期不足 2 個")
    close, ema = inputs.daily_close, inputs.ema_21
    if not _positive(close) or not _positive(ema):
        return block("BLOCK_EMA21_UNKNOWN", "日線收盤或 21 EMA 缺失")
    if close < ema - _EPS:
        return block("BLOCK_BELOW_EMA21", "日線收盤跌破 21 EMA")

    if inputs.below_vwap is True:
        warnings.append("現價低於 VWAP（Tier 2 不否決）")
    if _finite(inputs.m15_momentum) and inputs.m15_momentum < 0:
        warnings.append("15m 動能為負（Tier 2 不否決）")
    return Tier2GateDecision(
        True,
        CODE_OK,
        "Tier 2 開放",
        tuple(warnings),
        tuple(flags),
        tier2_max_nav_pct=TIER2_TOTAL_MAX_PCT,
        disable_wall_tp_rr=disable_wall,
    )


def compute_tier2_stop(
    entry_price: Optional[float],
    atr_1d: Optional[float],
    structural_low: Optional[float],
    ch1_stop: Optional[float] = None,
    *,
    min_width_pct: Optional[float] = None,
) -> Optional[float]:
    """初始停損（封頂 -8.5%）；較緊的 Tier 1 停損優先。輸入缺值或無效回傳 None。

    `min_width_pct` 為日線停損的最小寬度（百分點，2.0 = 2%），不套用於 Tier 1 停損；
    非正值或超過 -8.5% 封頂回傳 None。
    """
    if not (_positive(entry_price) and _positive(atr_1d) and _positive(structural_low)):
        return None
    stop = max(
        entry_price - TIER2_STOP_ATR_MULTIPLE * atr_1d,
        structural_low,
        entry_price * TIER2_STOP_FLOOR_RATIO,
    )
    if min_width_pct is not None:
        if not _positive(min_width_pct) or min_width_pct > (
            (1 - TIER2_STOP_FLOOR_RATIO) * 100 + _EPS
        ):
            return None
        stop = min(stop, entry_price * (1 - min_width_pct / 100))
    if ch1_stop is None:
        return stop
    if not _positive(ch1_stop):
        return None
    return max(stop, ch1_stop)


def size_tier2_order(
    *,
    nav: Optional[float],
    subtype: Optional[Tier2Subtype],
    entry_price: Optional[float],
    stop_price: Optional[float],
    remaining_notional: Optional[float],
    remaining_risk: Optional[float],
    tier2_count: Optional[int],
) -> Tier2Size:
    """股數 = floor(min(單檔名目, 剩餘名目, 單筆／剩餘風險 ÷ 停損距離))。"""
    if subtype is None or subtype not in _SINGLE_CAPS:
        return Tier2Size(0, "Tier 2 子類型缺失")
    if not (_positive(nav) and _positive(entry_price) and _positive(stop_price)):
        return Tier2Size(0, "NAV、進場價或停損價缺失或無效")
    if (
        not isinstance(tier2_count, int)
        or isinstance(tier2_count, bool)
        or tier2_count < 0
    ):
        return Tier2Size(0, "Tier 2 檔數未知")
    if tier2_count >= MAX_TIER2_SLOTS:
        return Tier2Size(0, f"Tier 2 已達 {MAX_TIER2_SLOTS}/{MAX_TIER2_SLOTS} 檔上限")
    if not _positive(remaining_notional):
        return Tier2Size(0, "Tier 2 剩餘名目額度為 0 或未知")
    if not _positive(remaining_risk):
        return Tier2Size(0, "Tier 2 剩餘風險額度為 0 或未知")
    distance = entry_price - stop_price
    if distance <= 0:
        return Tier2Size(0, "停損價不低於進場價")
    shares = math.floor(
        min(
            nav * _SINGLE_CAPS[subtype] / entry_price,
            remaining_notional / entry_price,
            min(nav * TIER2_SINGLE_RISK_PCT, remaining_risk) / distance,
        )
        + _EPS
    )
    if shares <= 0:
        return Tier2Size(0, "額度不足 1 股")
    return Tier2Size(shares, None, shares * entry_price, shares * distance)


def rank_weakest_tier1(holdings: Sequence[StockHolding]) -> tuple[str, ...]:
    """汰弱優先序：空間耗盡 → 破 8 EMA 未站回 → 其餘；同層浮盈 R 由低到高（缺值最前）。"""
    real = [h for h in _slot_lots(holdings) if not h.pending_add_on]
    tiers = _effective_tiers(real)
    keys: list[tuple[int, int, float, str]] = []
    for symbol, tier in tiers.items():
        if tier != PositionTier.TIER1_ATTACK:
            continue
        lots = [h for h in real if _norm(h.symbol) == symbol]
        if any(h.space_exhausted is True for h in lots):
            layer = 0
        elif any(h.below_ema8_unreclaimed is True for h in lots):
            layer = 1
        else:
            layer = 2
        values = [h.unrealized_r for h in lots if _finite(h.unrealized_r)]
        missing = len(values) < len(lots)
        keys.append(
            (layer, 0 if missing else 1, 0.0 if missing else min(values), symbol)
        )
    return tuple(key[3] for key in sorted(keys))


def evaluate_tier2_upgrade(inputs: Tier2UpgradeInputs) -> Tier2UpgradeDecision:
    """Tier 2 → Tier 1 升級鎖；全帳戶滿槽時須先汰弱。"""
    symbol = _norm(inputs.symbol)

    def block(
        code: str, reason: str, weakest: tuple[str, ...] = ()
    ) -> Tier2UpgradeDecision:
        return Tier2UpgradeDecision(
            False, code, reason, symbol=symbol, weakest_tier1=weakest
        )

    holdings = inputs.holdings
    if holdings is None:
        return block("BLOCK_HOLDINGS_UNKNOWN", "持倉讀取失敗，不加碼")
    # 未成交的加碼卡不得影響股數與浮盈檢核
    real = [h for h in _stock_lots(holdings) if not h.pending_add_on]
    held_tier = _effective_tiers(real).get(symbol)
    if held_tier != PositionTier.TIER2_HTF_PROBE:
        return block("BLOCK_NOT_TIER2", "標的非既有 Tier 2 持倉")
    if inputs.regime == "B":
        return block(CODE_NO_PYRAMID_REGIME_B, "體制 B 禁止對 Tier 2 加碼")
    if inputs.regime != "A" or inputs.aggressive_mode is not True:
        return block("BLOCK_NOT_AGGRESSIVE", "未解鎖體制 A 積極模式")
    state_block = _account_state_block(
        hy_tier=inputs.hy_tier,
        hy_oas_locked=inputs.hy_oas_locked,
        mdd_level=inputs.mdd_level,
        escape_valve_status=inputs.escape_valve_status,
        has_long_stopout_today=inputs.has_long_stopout_today,
        daily_active_trades=inputs.daily_active_trades,
    )
    if state_block is not None:
        return block(*state_block)
    lots = [h for h in real if _norm(h.symbol) == symbol]
    if not all(_positive(h.quantity) for h in lots):
        return block("BLOCK_INVALID_QUANTITY", "持股數缺失、無效或非多頭部位，不加碼")
    if not all(
        _finite(h.unrealized_r) and h.unrealized_r >= BREAKEVEN_MIN_UNREALIZED_R - _EPS
        for h in lots
    ):
        return block("BLOCK_BELOW_1R", "浮盈未達 +1R 或未知")
    if inputs.pyramid_conditions_met is not True:
        return block("BLOCK_PYRAMID_CONDITIONS", "金字塔加碼三條件未成立")
    counts = count_stock_slots(holdings)
    if counts is None or counts.total >= MAX_STOCK_SLOTS:
        return block(
            "BLOCK_TIER1_FULL",
            f"BLOCKED: 全帳戶個股已滿 {MAX_STOCK_SLOTS}/{MAX_STOCK_SLOTS}，先阻擋、後汰弱",
            rank_weakest_tier1(holdings),
        )
    return Tier2UpgradeDecision(True, CODE_OK, "可升級為 Tier 1", symbol=symbol)


def apply_tier2_upgrade(
    holdings: Sequence[StockHolding], decision: Tier2UpgradeDecision
) -> tuple[StockHolding, ...]:
    """升級獲准時把該標的標籤轉為 Tier 1（釋出 Tier 2 檔數與額度，總檔數不變）。"""
    return tuple(
        replace(h, tier=PositionTier.TIER1_ATTACK)
        if decision.allowed and _norm(h.symbol) == decision.symbol
        else h
        for h in holdings
    )


def format_tier2_status(
    inputs: Tier2GateInputs,
    decision: Tier2GateDecision,
    *,
    subtype: Tier2Subtype,
    stop_price: Optional[float],
) -> str:
    """Tier 2 檢核輸出；無法計算的欄位顯示 N/A。"""
    holdings, nav = inputs.holdings, inputs.nav
    used = remaining = risk = count = "N/A"
    if holdings is not None:
        counts = count_stock_slots(holdings)
        if counts is not None:
            count = f"{counts.tier2}/{MAX_TIER2_SLOTS}"
        if _positive(nav):
            value = _used_value(holdings, (PositionTier.TIER2_HTF_PROBE,))
            if value is not None:
                used = f"{value / nav * 100:.1f}%"
                if inputs.regime in ("A", "B"):
                    left = tier2_remaining_budget(holdings, nav, inputs.regime)
                    remaining = f"{left / nav * 100:.1f}%"
            open_risk = _tier2_open_risk(holdings)
            if open_risk is not None:
                risk = f"{open_risk / nav * 100:.2f}%"
    stop = f"${stop_price:,.2f}" if _positive(stop_price) else "N/A"
    state = "開放" if decision.allowed else "關閉（0%）"
    lines = [
        f"Tier 2 {state}｜{subtype.value}（單檔 ≤ {_SINGLE_CAPS[subtype] * 100:.1f}%）",
        f"名目已用 {used}／剩餘 {remaining}｜檔數 {count}｜風險 {risk}",
        f"HTF 共振：{'／'.join(htf_positive_periods(inputs)) or '無'}",
        f"STOP MARKET (GTC_90)：{stop}",
    ]
    if not decision.allowed:
        lines.append(decision.reason)
    lines.extend(decision.flags)
    lines.extend(decision.warnings)
    lines.append("提醒：體制 B 禁止加碼")
    return "\n".join(lines)
