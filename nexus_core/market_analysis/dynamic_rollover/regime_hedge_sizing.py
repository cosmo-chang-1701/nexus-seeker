"""兩級體制避險部位求解（純計算葉模組，無 I/O、無 async）。

取代 margin_defense.py 的反向 ETF 路由：
- 第一級（大盤 NORMAL、個股跌破 PutWall）只允許 −1x（PSQ／SH），佔 NAV 10–30%。
- 淺負 Gamma 區（SPY 低於 Flip 0%～−1.0% 含）嚴禁 −3x，個股不因大盤體制減碼
  （結構失效者除外），資金依體制配置目標，至多搭配 −1x（PSQ／SH）。
- 第二級（大盤 SHORT_GAMMA_CRITICAL／SYSTEMIC_LIQUIDITY_CRISIS）須通過深層破位
  「−3x 啟動紅線」（VIX ≥ 22.0、VTS > 1.00、SPY 低於 Flip 嚴格 > 1.0%），
  否則凍結轉 BOXX。
- ≥ 100 股核心持倉不因大盤體制減碼，可評估個股單腳 Protective Put，確認無基差
  背離的系統性拋售才部署 −3x；< 100 股零股嚴格排除於 −3x 對沖之外。
- 止損轉空：SQQQ／SPXU 上限 40% NAV（60% 泊入 BOXX）；SOXS 上限 25%–30% NAV。

帳戶為現金帳戶、零融資：多頭現貨市值 + 反向 ETF 市值 + 現金等價物 <= NAV。
買反向 ETF 先用現金等價物，不足才賣多頭現貨。本模組只負責「算」，由引擎負責下單與推播。
"""

import math
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Mapping, Optional, Sequence

from market_analysis.hy_oas_throttle import (
    TIER_NORMAL,
    HyOasTier,
    effective_throttle_tier,
    tier_badge,
)
from market_analysis.regime_profile import RegimeRiskProfile

# 現金等價物（淨 Delta 乘數 0，可動用資金）
CASH_EQUIVALENT_SYMBOLS: frozenset[str] = frozenset({"BOXX", "BIL", "SHV", "SGOV"})
# 反向 ETF 槓桿乘數
INVERSE_ETF_LEVERAGE: dict[str, float] = {
    "PSQ": -1.0,
    "SH": -1.0,
    "SQQQ": -3.0,
    "SPXU": -3.0,
    "SOXS": -3.0,
}
MINUS1X_ETF_SYMBOLS: frozenset[str] = frozenset({"PSQ", "SH"})
MINUS3X_ETF_SYMBOLS: frozenset[str] = frozenset({"SQQQ", "SPXU", "SOXS"})
# +2x 順勢槓桿加速 ETF（僅限擴張模式＋確認體制 A 突破）
PLUS2X_ETF_SYMBOLS: frozenset[str] = frozenset({"QLD", "SSO"})
LEVERAGED_LONG_ETF_LEVERAGE: dict[str, float] = {"QLD": 2.0, "SSO": 2.0}
PLUS2X_MAX_NAV_PCT: float = 30.0
PLUS2X_MIN_SPX_BUFFER_PCT: float = 1.0
PLUS2X_MIN_SWING_TRADING_DAYS: int = 1
PLUS2X_MAX_SWING_TRADING_DAYS: int = 10
PLUS2X_STOP_MARKET_PCT: float = 5.0
# 標普 500 寬基標的（−3x 對沖路由至 SPXU；其餘非半導體路由至 SQQQ）
BROAD_SP500_SYMBOLS: frozenset[str] = frozenset({"SPY", "VOO", "SPX", "IVV", "SPLG"})
# 半導體標的（對沖改用 SOXS；其餘依寬基／科技分別用 SPXU／SQQQ）
SEMICONDUCTOR_SYMBOLS: frozenset[str] = frozenset(
    {
        "NVDA",
        "TSM",
        "AMD",
        "AVGO",
        "MU",
        "INTC",
        "ASML",
        "LRCX",
        "AMAT",
        "TXN",
        "QCOM",
        "ADI",
        "MRVL",
        "ARM",
        "SMH",
        "SOXX",
    }
)

# 等效淨 Delta 守門員（佔 NAV %）
NET_DELTA_FLOOR_PCT: float = -120.0
NET_DELTA_CEILING_PCT: float = 160.0
# 對沖模式目標淨 Delta（0%～-20% 區間中點）
HEDGE_MODE_TARGET_NET_DELTA_PCT: float = -10.0
HEDGE_MODE_NET_DELTA_RANGE_PCT: tuple[float, float] = (-20.0, 0.0)
# 核心部位門檻（股數）：< 100 股零股嚴格排除於 -3x 對沖之外
CORE_HEDGE_MIN_SHARES: int = 100
# 止損轉空：SQQQ/SPXU 上限 40% NAV（= -120% 淨 Delta 紅線，60% 泊入 BOXX）
STOP_SHORT_MAX_INVERSE_PCT: float = 40.0
# 止損轉空：SOXS 單腿上限 25%–30% NAV（防費半隔夜跳空軋空，超出轉 BOXX）
STOP_SHORT_SOXS_MIN_PCT: float = 25.0
STOP_SHORT_SOXS_MAX_PCT: float = 30.0
_SHALLOW_NEG_GAMMA_NOTE: str = (
    "淺負 Gamma 區（0%～−1.0%）：個股不因大盤體制減碼（結構失效者除外），"
    "資金依體制配置目標；至多 −1x PSQ／SH"
)

# 剩餘多頭低於此 NAV % 視為已清倉 → 止損轉空模式
STOP_SHORT_RESIDUAL_LONG_PCT: float = 1.0
# 第一級 −1x（PSQ／SH）佔 NAV 區間
TIER1_PSQ_MIN_PCT: float = 10.0
TIER1_PSQ_MAX_PCT: float = 30.0
# 財報日（美東日期）距今 0–2 天 ≈ 48 小時內視為財報隔離
EARNINGS_ISOLATION_DAYS: int = 2
# 受影響板塊 -3x 腿乘上此係數，削減部分轉 BOXX
EARNINGS_ISOLATION_WEIGHT_FACTOR: float = 0.5
# 各反向 ETF 的 STOP MARKET 距離（%）
STOP_MARKET_PCT: dict[str, float] = {
    "PSQ": 3.5,
    "SH": 3.5,
    "SQQQ": 7.0,
    "SPXU": 7.0,
    "SOXS": 7.0,
}

# −3x 波段持有交易日窗口（僅限 1–10 個交易日波段；達上限或 VTS<1／收復 Flip 次日平倉）
MINUS3X_MIN_SWING_TRADING_DAYS: int = 1
MINUS3X_MAX_SWING_TRADING_DAYS: int = 10

# 守門員比較的浮點容差
_GUARD_EPS: float = 1e-9

# −3x 啟動紅線（PRE_CALIBRATION：尚未回測，數值為保守初值）
# VIX 瞬時值下限（含）
MINUS3X_ACTIVATION_MIN_VIX: float = 22.0
# VTS 比率下限（嚴格大於）
MINUS3X_ACTIVATION_MIN_VTS: float = 1.0
# SPY 低於 Gamma Flip 的最小幅度 %（嚴格大於；0%～1.0% 屬淺負 Gamma 禁止 −3x）
MINUS3X_ACTIVATION_MIN_FLIP_BREACH_PCT: float = 1.0
_REDLINE_PREFIX: str = "−3x 啟動紅線未達："


def is_shallow_negative_gamma(
    spy_spot: Optional[float],
    gamma_flip: Optional[float],
) -> bool:
    """SPY 低於 Gamma Flip 落在 0% 至 1.0%（含）之淺負 Gamma 區。"""
    if (
        spy_spot is None
        or gamma_flip is None
        or isinstance(spy_spot, bool)
        or isinstance(gamma_flip, bool)
        or not math.isfinite(spy_spot)
        or not math.isfinite(gamma_flip)
        or spy_spot <= 0.0
        or gamma_flip <= 0.0
    ):
        return False
    breach = (gamma_flip - spy_spot) / gamma_flip * 100.0
    return 0.0 < breach <= MINUS3X_ACTIVATION_MIN_FLIP_BREACH_PCT + _GUARD_EPS


def minus3x_activation_block_reason(
    vix: Optional[float],
    vts_ratio: Optional[float],
    spy_spot: Optional[float],
    gamma_flip: Optional[float],
) -> Optional[str]:
    """−3x 啟動紅線：三條件全過回傳 None，否則回傳列出所有未達／未知條件的原因。"""
    failed: list[str] = []
    if vix is None:
        failed.append("VIX 未知")
    elif vix < MINUS3X_ACTIVATION_MIN_VIX - _GUARD_EPS:
        failed.append(f"VIX {vix:.2f} < {MINUS3X_ACTIVATION_MIN_VIX:.2f}")
    if vts_ratio is None:
        failed.append("VTS 未知")
    elif vts_ratio <= MINUS3X_ACTIVATION_MIN_VTS + _GUARD_EPS:
        failed.append(f"VTS {vts_ratio:.2f} ≤ {MINUS3X_ACTIVATION_MIN_VTS:.2f}")
    if spy_spot is None or spy_spot <= 0 or gamma_flip is None or gamma_flip <= 0:
        failed.append("SPY 低於 Flip 幅度未知")
    else:
        breach = (gamma_flip - spy_spot) / gamma_flip * 100.0
        if breach <= MINUS3X_ACTIVATION_MIN_FLIP_BREACH_PCT + _GUARD_EPS:
            if breach > 0.0:
                failed.append(
                    f"處於淺負 Gamma 區（0%～−1.0% 禁止 −3x）："
                    f"SPY 低於 Flip {breach:.2f}%"
                    f"（需 > {MINUS3X_ACTIVATION_MIN_FLIP_BREACH_PCT:.2f}%）"
                )
            else:
                failed.append(
                    f"SPY 低於 Flip {breach:.2f}%"
                    f"（需 > {MINUS3X_ACTIVATION_MIN_FLIP_BREACH_PCT:.2f}%）"
                )
    if not failed:
        return None
    return _REDLINE_PREFIX + "；".join(failed)


@dataclass(frozen=True)
class HedgePosition:
    symbol: str  # 大寫
    market_value: float  # 帶號市值（現貨；空頭為負）
    shares: Optional[float] = None  # 持倉股數；None 代表未提供（向下相容）
    channel: Optional[str] = None  # 策略通道（如 "CH4"）；None 代表未指定（向下相容）
    allow_inverse_3x: Optional[bool] = None  # 是否允許 −3x 對沖；False 時嚴禁


@dataclass(frozen=True)
class InverseLeg:
    symbol: str  # "PSQ" | "SH" | "SQQQ" | "SPXU" | "SOXS"
    target_value: float  # 本次「新增買進」金額（>=0）
    reference_price: float
    shares: int
    stop_pct: float
    stop_trigger_price: float
    earnings_reduced: bool
    earnings_symbols: tuple[str, ...]


@dataclass(frozen=True)
class HedgePlan:
    tier: int  # 1 | 2
    mode: str  # "TIER1_PSQ" | "SHALLOW_NEG_GAMMA" | "HEDGE" | "STOP_SHORT" | "EXIT_MINUS3X"
    nav: float
    net_delta_before_pct: float
    net_delta_after_pct: float
    legs: tuple[InverseLeg, ...]
    liquidate_symbols: tuple[str, ...]
    liquidate_value: float
    sell_for_funding_value: float
    boxx_target_value: float
    within_guard: bool
    minus3x_frozen_reason: Optional[str]
    notes: tuple[str, ...]
    core_hedge_priority_note: Optional[str] = None


@dataclass(frozen=True)
class Minus3xExitDecision:
    symbol: str
    should_exit: bool
    reasons: tuple[str, ...]
    unconditional_next_day: bool


def evaluate_minus3x_exit(
    symbol: str,
    holding_trading_days: Optional[int],
    vts_ratio: Optional[float],
    spy_spot: Optional[float],
    gamma_flip: Optional[float],
) -> Minus3xExitDecision:
    """檢查已持有的 −3x 反向 ETF（SQQQ／SPXU／SOXS）是否觸發無條件次日平倉規則。"""
    sym = symbol.upper()
    if sym not in MINUS3X_ETF_SYMBOLS:
        return Minus3xExitDecision(
            symbol=sym, should_exit=False, reasons=(), unconditional_next_day=False
        )

    reasons: list[str] = []
    if (
        vts_ratio is not None
        and not isinstance(vts_ratio, bool)
        and math.isfinite(vts_ratio)
        and vts_ratio < 1.0 - _GUARD_EPS
    ):
        reasons.append(
            f"VTS={vts_ratio:.2f} < 1.00（波動率期限結構回落正價差，觸發次日無條件平倉）"
        )
    if (
        spy_spot is not None
        and gamma_flip is not None
        and not isinstance(spy_spot, bool)
        and not isinstance(gamma_flip, bool)
        and math.isfinite(spy_spot)
        and math.isfinite(gamma_flip)
        and spy_spot > 0.0
        and gamma_flip > 0.0
        and spy_spot >= gamma_flip - _GUARD_EPS
    ):
        reasons.append(
            f"SPY ${spy_spot:.2f} ≥ Gamma Flip ${gamma_flip:.2f}"
            "（收復 Gamma Flip，觸發次日無條件平倉）"
        )
    if (
        holding_trading_days is not None
        and not isinstance(holding_trading_days, bool)
        and holding_trading_days >= MINUS3X_MAX_SWING_TRADING_DAYS
    ):
        reasons.append(
            f"已持有 {holding_trading_days} 個交易日 ≥ 上限 {MINUS3X_MAX_SWING_TRADING_DAYS} 日"
            f"（−3x 僅限 {MINUS3X_MIN_SWING_TRADING_DAYS}–{MINUS3X_MAX_SWING_TRADING_DAYS} 交易日波段，觸發次日無條件平倉）"
        )

    triggered = bool(reasons)
    return Minus3xExitDecision(
        symbol=sym,
        should_exit=triggered,
        reasons=tuple(reasons),
        unconditional_next_day=triggered,
    )


def leverage_multiplier(symbol: str) -> float:
    """現金等價物 0.0；反向 ETF 與 +2x 槓桿 ETF 取其槓桿；其餘 +1.0。"""
    sym = symbol.upper()
    if sym in CASH_EQUIVALENT_SYMBOLS:
        return 0.0
    if sym in INVERSE_ETF_LEVERAGE:
        return INVERSE_ETF_LEVERAGE[sym]
    if sym in LEVERAGED_LONG_ETF_LEVERAGE:
        return LEVERAGED_LONG_ETF_LEVERAGE[sym]
    return 1.0


@dataclass(frozen=True)
class Plus2xBoostDecision:
    """+2x 槓桿 ETF（QLD／SSO）順勢加速進場檢核結果。"""

    symbol: str
    allowed: bool
    approved_value: float
    max_allowed_value: float
    post_trade_plus2x_pct: float
    post_trade_net_delta_pct: float
    stop_market_pct: float
    max_hold_trading_days: int
    margin_used_pct: float
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plus2xExitDecision:
    """+2x 槓桿 ETF（QLD／SSO）1–10 交易日波段出場檢核結果。"""

    symbol: str
    should_exit: bool
    reasons: tuple[str, ...]
    stop_market_note: str


def _is_finite_num(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def evaluate_plus2x_boost(
    symbol: str,
    nav: Optional[float],
    target_value: Optional[float],
    current_plus2x_value: Optional[float],
    positions: Sequence[HedgePosition],
    *,
    profile: Optional[RegimeRiskProfile],
    regime: str,
    spx_buffer_pct: Optional[float],
    vts_ratio: Optional[float],
    has_stop_market: bool = True,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> Plus2xBoostDecision:
    """評估 +2x 槓桿 ETF（QLD／SSO）順勢加速進場資格與上限。

    僅允許於擴張模式（AGGRESSIVE）且確認體制 A 突破（`spx_buffer_pct > +1.0%`
    且 `vts_ratio ≤ 1.00`）且 HY OAS 為常態區（NORMAL，無遲滯鎖定）時啟動；
    總 +2x 配置上限 30% NAV、買後等效淨 Delta 上限 +160% NAV，且強制掛載 STOP MARKET（0.0% 融資）。
    """
    sym = symbol.upper()
    reasons: list[str] = []

    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    hy_oas_blocked = eff_tier != TIER_NORMAL
    if hy_oas_blocked:
        reasons.append(
            f"HY OAS {tier_badge(eff_tier)}：+2x ETF（QLD／SSO）上限收斂至 0%，鎖定純 1.0x Beta"
        )

    if sym not in PLUS2X_ETF_SYMBOLS:
        reasons.append(f"{sym} 非核准 +2x 槓桿 ETF（僅限 QLD／SSO）")
    if profile is None or getattr(profile, "name", None) != "AGGRESSIVE":
        reasons.append("僅擴張模式（AGGRESSIVE）可啟動 +2x 槓桿加速（基準模式禁止）")
    if regime != "A":
        reasons.append(f"目前體制為 {regime}（須為確認體制 A），禁止部署 +2x ETF")
    if not has_stop_market:
        reasons.append(
            "未設定 STOP MARKET 市價停損（強制要求，0.0% 融資），禁止部署 +2x ETF"
        )

    nav_ok = _is_finite_num(nav) and nav is not None and nav > 0.0
    target_ok = (
        _is_finite_num(target_value) and target_value is not None and target_value > 0.0
    )
    current_ok = (
        _is_finite_num(current_plus2x_value)
        and current_plus2x_value is not None
        and current_plus2x_value >= 0.0
    )
    buf_ok = _is_finite_num(spx_buffer_pct) and spx_buffer_pct is not None
    vts_ok = _is_finite_num(vts_ratio) and vts_ratio is not None and vts_ratio >= 0.0
    positions_ok = all(_is_finite_num(p.market_value) for p in positions)

    if not nav_ok:
        reasons.append("總資產（NAV）無效（fail-closed）")
    if not target_ok:
        reasons.append("目標買進金額無效（fail-closed）")
    if not current_ok:
        reasons.append("現有 +2x 持倉市值無效（fail-closed）")
    if not positions_ok:
        reasons.append("既有持倉市值包含無效數值（fail-closed）")
    if not buf_ok:
        reasons.append("SPX 緩衝距離無效（fail-closed）")
    elif (
        spx_buffer_pct is not None
        and spx_buffer_pct <= PLUS2X_MIN_SPX_BUFFER_PCT + _GUARD_EPS
    ):
        reasons.append(
            f"SPX 緩衝 {spx_buffer_pct:.2f}% 未突破 +{PLUS2X_MIN_SPX_BUFFER_PCT:.1f}% 門檻"
        )
    if not vts_ok:
        reasons.append("VTS 比率無效（fail-closed）")
    elif vts_ratio is not None and vts_ratio > 1.0 + _GUARD_EPS:
        reasons.append(f"VTS={vts_ratio:.2f} > 1.00（逆價差未解除），禁止部署 +2x ETF")

    if not (nav_ok and target_ok and current_ok and positions_ok):
        return Plus2xBoostDecision(
            symbol=sym,
            allowed=False,
            approved_value=0.0,
            max_allowed_value=0.0,
            post_trade_plus2x_pct=0.0,
            post_trade_net_delta_pct=0.0,
            stop_market_pct=PLUS2X_STOP_MARKET_PCT,
            max_hold_trading_days=PLUS2X_MAX_SWING_TRADING_DAYS,
            margin_used_pct=0.0,
            reasons=tuple(reasons),
        )

    assert (
        nav is not None
        and target_value is not None
        and current_plus2x_value is not None
    )
    before_net_delta_pct = equivalent_net_delta_pct(positions, nav)
    post_trade_net_delta_pct = equivalent_net_delta_pct(
        [*positions, HedgePosition(symbol=sym, market_value=float(target_value))], nav
    )
    if not (
        _is_finite_num(before_net_delta_pct)
        and _is_finite_num(post_trade_net_delta_pct)
    ):
        reasons.append("等效淨 Delta 計算結果非有限值（fail-closed）")
        return Plus2xBoostDecision(
            symbol=sym,
            allowed=False,
            approved_value=0.0,
            max_allowed_value=0.0,
            post_trade_plus2x_pct=0.0,
            post_trade_net_delta_pct=0.0,
            stop_market_pct=PLUS2X_STOP_MARKET_PCT,
            max_hold_trading_days=PLUS2X_MAX_SWING_TRADING_DAYS,
            margin_used_pct=0.0,
            reasons=tuple(reasons),
        )

    post_trade_plus2x_pct = (
        (float(current_plus2x_value) + float(target_value)) / float(nav) * 100.0
    )

    max_by_cap = max(
        0.0, PLUS2X_MAX_NAV_PCT / 100.0 * float(nav) - float(current_plus2x_value)
    )
    before_delta_dollars = before_net_delta_pct / 100.0 * float(nav)
    max_by_delta = max(
        0.0,
        (NET_DELTA_CEILING_PCT / 100.0 * float(nav) - before_delta_dollars) / 2.0,
    )
    max_allowed_value = min(max_by_cap, max_by_delta)

    if post_trade_plus2x_pct > PLUS2X_MAX_NAV_PCT + _GUARD_EPS:
        reasons.append(
            f"+2x 總配置 {post_trade_plus2x_pct:.2f}% 超過 {PLUS2X_MAX_NAV_PCT:.0f}% NAV 上限"
        )
    if post_trade_net_delta_pct > NET_DELTA_CEILING_PCT + _GUARD_EPS:
        reasons.append(
            f"買進後等效淨 Delta {post_trade_net_delta_pct:.2f}% 超過 +{NET_DELTA_CEILING_PCT:.0f}% 天花板"
        )

    eligible_for_plus2x = (
        not hy_oas_blocked
        and sym in PLUS2X_ETF_SYMBOLS
        and profile is not None
        and getattr(profile, "name", None) == "AGGRESSIVE"
        and regime == "A"
        and buf_ok
        and spx_buffer_pct is not None
        and spx_buffer_pct > PLUS2X_MIN_SPX_BUFFER_PCT + _GUARD_EPS
        and vts_ok
        and vts_ratio is not None
        and vts_ratio <= 1.0 + _GUARD_EPS
        and has_stop_market is True
    )
    allowed = not reasons
    return Plus2xBoostDecision(
        symbol=sym,
        allowed=allowed,
        approved_value=float(target_value) if allowed else 0.0,
        max_allowed_value=max_allowed_value if eligible_for_plus2x else 0.0,
        post_trade_plus2x_pct=post_trade_plus2x_pct,
        post_trade_net_delta_pct=post_trade_net_delta_pct,
        stop_market_pct=PLUS2X_STOP_MARKET_PCT,
        max_hold_trading_days=PLUS2X_MAX_SWING_TRADING_DAYS,
        margin_used_pct=0.0,
        reasons=tuple(reasons),
    )


def evaluate_plus2x_exit(
    symbol: str,
    holding_trading_days: Optional[int],
    *,
    regime: str,
    spx_buffer_pct: Optional[float],
    vts_ratio: Optional[float],
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    conservative_mode: bool = False,
) -> Plus2xExitDecision:
    """檢查已持有的 +2x 槓桿 ETF（QLD／SSO）是否須出場。

    條件：1–10 日波段上限、體制 B／C、VTS 逆價差、SPX 緩衝跌破 0、HY OAS 節流、
    生效風控模式為保守。缺值與未知（體制 UNKNOWN、VTS／緩衝缺值）一律不觸發；
    `conservative_mode` 僅在呼叫端確認模式為保守時傳 True。
    """
    sym = symbol.upper()
    if sym not in PLUS2X_ETF_SYMBOLS:
        return Plus2xExitDecision(
            symbol=sym, should_exit=False, reasons=(), stop_market_note=""
        )

    reasons: list[str] = []
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    if eff_tier != TIER_NORMAL:
        reasons.append(
            f"HY OAS {tier_badge(eff_tier)}：觸發退出 +2x ETF（QLD／SSO），鎖定純 1.0x Beta"
        )
    if (
        holding_trading_days is not None
        and not isinstance(holding_trading_days, bool)
        and holding_trading_days >= PLUS2X_MAX_SWING_TRADING_DAYS
    ):
        reasons.append(
            f"已持有 {holding_trading_days} 個交易日 ≥ 上限 {PLUS2X_MAX_SWING_TRADING_DAYS} 日"
            f"（+2x 僅限 {PLUS2X_MIN_SWING_TRADING_DAYS}–{PLUS2X_MAX_SWING_TRADING_DAYS} 交易日波段，須於次日平倉）"
        )
    if regime in ("B", "C"):
        reasons.append(f"體制轉為 {regime}（非體制 A），觸發 +2x 槓桿 ETF 平倉轉回防禦")
    if (
        vts_ratio is not None
        and not isinstance(vts_ratio, bool)
        and math.isfinite(vts_ratio)
        and vts_ratio > 1.0 + _GUARD_EPS
    ):
        reasons.append(
            f"VTS={vts_ratio:.2f} > 1.00（波動率期限結構轉逆價差），觸發 +2x 槓桿 ETF 平倉"
        )
    if (
        spx_buffer_pct is not None
        and not isinstance(spx_buffer_pct, bool)
        and math.isfinite(spx_buffer_pct)
        and spx_buffer_pct < -_GUARD_EPS
    ):
        reasons.append(
            f"SPX 緩衝 {spx_buffer_pct:.2f}% < 0.00%（跌破關鍵支撐），觸發 +2x 槓桿 ETF 平倉"
        )
    if conservative_mode:
        reasons.append(
            "生效風控模式為保守（基準參數組）：+2x ETF（QLD／SSO）僅限擴張模式持有，觸發平倉"
        )

    stop_market_note = (
        f"全程須掛 STOP MARKET 市價停損（−{PLUS2X_STOP_MARKET_PCT:.1f}%，現金帳戶 0.0% 融資），"
        "禁用窄價差 STOP_LIMIT"
    )
    return Plus2xExitDecision(
        symbol=sym,
        should_exit=bool(reasons),
        reasons=tuple(reasons),
        stop_market_note=stop_market_note,
    )


def equivalent_net_delta_pct(positions: Sequence[HedgePosition], nav: float) -> float:
    """等效淨 Delta（佔 NAV %）。nav <= 0 → 0.0。"""
    if nav <= 0:
        return 0.0
    total = sum(leverage_multiplier(p.symbol) * p.market_value for p in positions)
    return total / nav * 100.0


def is_within_net_delta_guard(net_delta_pct: float) -> bool:
    return (
        NET_DELTA_FLOOR_PCT - _GUARD_EPS
        <= net_delta_pct
        <= NET_DELTA_CEILING_PCT + _GUARD_EPS
    )


def classify_hedge_etf(symbol: str) -> str:
    """半導體 → SOXS；標普 500 寬基（SPY／VOO／SPX）→ SPXU；其餘（那指／大型科技）→ SQQQ。"""
    sym = symbol.upper()
    if sym in SEMICONDUCTOR_SYMBOLS:
        return "SOXS"
    if sym in BROAD_SP500_SYMBOLS:
        return "SPXU"
    # lazy import：避免模組載入時拉進 pandas 等重依賴
    from market_analysis.risk_engine import SECTOR_BENCHMARK_MAP

    if SECTOR_BENCHMARK_MAP.get(sym) == "SMH":
        return "SOXS"
    return "SQQQ"


def _is_long_stock(p: HedgePosition) -> bool:
    return leverage_multiplier(p.symbol) == 1.0 and p.market_value > 0


def _is_ch4_or_inverse_banned(p: HedgePosition) -> bool:
    """通道 4（CH4）或明確設定 allow_inverse_3x=False 的持倉嚴禁參與 −3x 對沖。"""
    return str(p.channel or "").strip().upper() == "CH4" or p.allow_inverse_3x is False


def _is_odd_lot_long(p: HedgePosition) -> bool:
    """多頭現貨未滿 100 股、通道 4（CH4）或禁 −3x 者，嚴格排除於 −3x 對沖之外。"""
    if not _is_long_stock(p):
        return False
    if _is_ch4_or_inverse_banned(p):
        return True
    return (
        p.shares is not None
        and not isinstance(p.shares, bool)
        and math.isfinite(p.shares)
        and 0.0 < p.shares < CORE_HEDGE_MIN_SHARES
    )


def split_long_exposure(positions: Sequence[HedgePosition]) -> dict[str, float]:
    """多頭現貨市值依對沖 ETF 板塊拆分（SOXS／SQQQ 恆在，有標普曝險時含 SPXU）。"""
    out: dict[str, float] = {"SOXS": 0.0, "SQQQ": 0.0}
    for p in positions:
        if _is_long_stock(p):
            etf = classify_hedge_etf(p.symbol)
            out[etf] = out.get(etf, 0.0) + p.market_value
    return out


def earnings_isolated_symbols(
    symbols: Iterable[str],
    earnings_dates: Mapping[str, Optional[date]],
    today_et: date,
) -> tuple[str, ...]:
    """財報日距今 0..EARNINGS_ISOLATION_DAYS 天者（排序）。"""
    hit: set[str] = set()
    for s in symbols:
        d = earnings_dates.get(s)
        if d is None:
            continue
        if 0 <= (d - today_et).days <= EARNINGS_ISOLATION_DAYS:
            hit.add(s)
    return tuple(sorted(hit))


def _make_leg(
    symbol: str,
    target_value: float,
    prices: Mapping[str, float],
    notes: list[str],
    earnings_symbols: tuple[str, ...] = (),
) -> InverseLeg:
    price = float(prices.get(symbol, 0.0) or 0.0)
    if not math.isfinite(price) or price <= 0:
        price = 0.0
        shares = 0
        stop_trigger = 0.0
        notes.append(f"{symbol} 參考價缺失，股數待確認")
    else:
        shares = int(target_value // price)
        stop_trigger = round(price * (1 - STOP_MARKET_PCT[symbol] / 100.0), 2)
    return InverseLeg(
        symbol=symbol,
        target_value=target_value,
        reference_price=price,
        shares=shares,
        stop_pct=STOP_MARKET_PCT[symbol],
        stop_trigger_price=stop_trigger,
        earnings_reduced=bool(earnings_symbols),
        earnings_symbols=earnings_symbols,
    )


def build_tier1_plan(
    positions: Sequence[HedgePosition],
    nav: float,
    broken_symbols: Sequence[str],
    cash_equivalent_value: float,
    prices: Mapping[str, float],
    inverse_symbol: str = "PSQ",
    shallow_negative_gamma: bool = False,
) -> HedgePlan:
    """第一級／淺負 Gamma 區：只允許 −1x（PSQ 或 SH），佔 NAV 10–30%，嚴禁 −3x。"""
    inv_sym = inverse_symbol.upper()
    if inv_sym not in MINUS1X_ETF_SYMBOLS:
        raise ValueError(
            f"第一級／淺負 Gamma 僅允許 -1x 反向 ETF（PSQ 或 SH），禁止 {inverse_symbol}"
        )

    before = equivalent_net_delta_pct(positions, nav)
    notes: list[str] = []
    cash = max(0.0, cash_equivalent_value)
    mode = "SHALLOW_NEG_GAMMA" if shallow_negative_gamma else "TIER1_PSQ"
    frozen_reason: Optional[str] = (
        "處於淺負 Gamma 區（0%～−1.0%），嚴禁 −3x，至多 −1x PSQ／SH；"
        "個股不因大盤體制減碼（結構失效者除外），資金依體制配置目標"
        if shallow_negative_gamma
        else None
    )
    if shallow_negative_gamma:
        notes.append(_SHALLOW_NEG_GAMMA_NOTE)

    def _empty() -> HedgePlan:
        return HedgePlan(
            tier=1,
            mode=mode,
            nav=nav,
            net_delta_before_pct=before,
            net_delta_after_pct=before,
            legs=(),
            liquidate_symbols=(),
            liquidate_value=0.0,
            sell_for_funding_value=0.0,
            boxx_target_value=cash,
            within_guard=is_within_net_delta_guard(before),
            minus3x_frozen_reason=frozen_reason,
            notes=tuple(notes),
        )

    if nav <= 0:
        return _empty()

    broken = {s.upper() for s in broken_symbols}
    broken_value = sum(
        p.market_value
        for p in positions
        if _is_long_stock(p) and p.symbol.upper() in broken
    )
    pct = min(max(broken_value / nav * 100.0, TIER1_PSQ_MIN_PCT), TIER1_PSQ_MAX_PCT)
    existing_1x = sum(
        p.market_value for p in positions if p.symbol.upper() in MINUS1X_ETF_SYMBOLS
    )
    add = max(0.0, pct / 100.0 * nav - existing_1x)
    if add <= 0:
        return _empty()

    sell = 0.0
    if add > cash:
        need = add - cash
        sell = min(need, broken_value)
        if sell > 0:
            notes.append("不足部分由跌破 PutWall 的持股先行減碼支應")
        if need > broken_value:
            add = cash + broken_value
            notes.append(
                f"現金等價物與跌破 PutWall 持股合計不足，{inv_sym} 新增金額縮小至 "
                f"{add:,.0f}"
            )
    if add <= 0:
        return _empty()

    leg = _make_leg(inv_sym, add, prices, notes)
    boxx = max(0.0, cash + sell - add)
    after = before - (sell + add) / nav * 100.0
    return HedgePlan(
        tier=1,
        mode=mode,
        nav=nav,
        net_delta_before_pct=before,
        net_delta_after_pct=after,
        legs=(leg,),
        liquidate_symbols=(),
        liquidate_value=0.0,
        sell_for_funding_value=sell,
        boxx_target_value=boxx,
        within_guard=is_within_net_delta_guard(after),
        minus3x_frozen_reason=frozen_reason,
        notes=tuple(notes),
    )


def build_shallow_negative_gamma_plan(
    positions: Sequence[HedgePosition],
    nav: float,
    liquidate_symbols: Sequence[str],
    broken_symbols: Sequence[str],
    cash_equivalent_value: float,
    prices: Mapping[str, float],
    tier: int = 2,
    inverse_symbol: str = "PSQ",
) -> HedgePlan:
    """淺負 Gamma 區（0%～−1.0%）計畫：僅結構失效者清倉，嚴禁 −3x，至多 −1x（PSQ／SH）。"""
    inv_sym = inverse_symbol.upper()
    if inv_sym not in MINUS1X_ETF_SYMBOLS:
        raise ValueError(
            f"淺負 Gamma 僅允許 -1x 反向 ETF（PSQ 或 SH），禁止 {inverse_symbol}"
        )

    before = equivalent_net_delta_pct(positions, nav)
    cash = max(0.0, cash_equivalent_value)
    frozen_reason = (
        "處於淺負 Gamma 區（0%～−1.0%），嚴禁 −3x，至多 −1x PSQ／SH；"
        "個股不因大盤體制減碼（結構失效者除外），資金依體制配置目標"
    )
    notes: list[str] = [_SHALLOW_NEG_GAMMA_NOTE]
    liq_set = {s.upper() for s in liquidate_symbols}
    broken_set = {s.upper() for s in broken_symbols} - liq_set

    liq_positions = [
        p for p in positions if _is_long_stock(p) and p.symbol.upper() in liq_set
    ]
    kept_positions = [
        p for p in positions if _is_long_stock(p) and p.symbol.upper() not in liq_set
    ]
    liquidate_value = sum(p.market_value for p in liq_positions)
    kept_long = sum(p.market_value for p in kept_positions)
    existing_inverse_delta = sum(
        leverage_multiplier(p.symbol) * p.market_value
        for p in positions
        if p.symbol.upper() in INVERSE_ETF_LEVERAGE
    )
    funds = cash + liquidate_value

    if nav <= 0 or (liquidate_value <= 0 and not broken_set):
        return HedgePlan(
            tier=tier,
            mode="SHALLOW_NEG_GAMMA",
            nav=nav,
            net_delta_before_pct=before,
            net_delta_after_pct=before,
            legs=(),
            liquidate_symbols=(),
            liquidate_value=0.0,
            sell_for_funding_value=0.0,
            boxx_target_value=cash,
            within_guard=is_within_net_delta_guard(before),
            minus3x_frozen_reason=frozen_reason,
            notes=tuple(notes),
        )

    broken_kept_value = sum(
        p.market_value for p in kept_positions if p.symbol.upper() in broken_set
    )
    add = 0.0
    if broken_kept_value > 0 and funds > 0:
        pct = min(
            max(broken_kept_value / nav * 100.0, TIER1_PSQ_MIN_PCT),
            TIER1_PSQ_MAX_PCT,
        )
        existing_1x = sum(
            p.market_value for p in positions if p.symbol.upper() in MINUS1X_ETF_SYMBOLS
        )
        add = min(funds, max(0.0, pct / 100.0 * nav - existing_1x))

    legs: tuple[InverseLeg, ...] = (
        (_make_leg(inv_sym, add, prices, notes),) if add > 0 else ()
    )
    boxx = max(0.0, funds - add)
    after = (kept_long + existing_inverse_delta - add) / nav * 100.0
    return HedgePlan(
        tier=tier,
        mode="SHALLOW_NEG_GAMMA",
        nav=nav,
        net_delta_before_pct=before,
        net_delta_after_pct=after,
        legs=legs,
        liquidate_symbols=tuple(sorted({p.symbol.upper() for p in liq_positions})),
        liquidate_value=liquidate_value,
        sell_for_funding_value=0.0,
        boxx_target_value=boxx,
        within_guard=is_within_net_delta_guard(after),
        minus3x_frozen_reason=frozen_reason,
        notes=tuple(notes),
    )


def build_tier2_plan(
    positions: Sequence[HedgePosition],
    nav: float,
    liquidate_symbols: Sequence[str],
    cash_equivalent_value: float,
    prices: Mapping[str, float],
    earnings_dates: Mapping[str, Optional[date]],
    today_et: date,
    minus3x_frozen_reason: Optional[str] = None,
    systemic_no_basis_divergence: bool = True,
) -> HedgePlan:
    """第二級：對沖（淨 Delta 目標 -10%）或止損轉空（SQQQ／SPXU ≤ 40% NAV、SOXS ≤ 30% NAV）。"""
    before = equivalent_net_delta_pct(positions, nav)
    notes: list[str] = []
    cash = max(0.0, cash_equivalent_value)
    liq_set = {s.upper() for s in liquidate_symbols}

    liq_positions = [
        p for p in positions if _is_long_stock(p) and p.symbol.upper() in liq_set
    ]
    kept_positions = [
        p for p in positions if _is_long_stock(p) and p.symbol.upper() not in liq_set
    ]
    liquidate_value = sum(p.market_value for p in liq_positions)
    kept_long = sum(p.market_value for p in kept_positions)
    existing_inverse_delta = sum(
        leverage_multiplier(p.symbol) * p.market_value
        for p in positions
        if p.symbol.upper() in INVERSE_ETF_LEVERAGE
    )
    existing_minus3x_value = sum(
        p.market_value for p in positions if p.symbol.upper() in MINUS3X_ETF_SYMBOLS
    )
    funds = cash + liquidate_value

    def _empty() -> HedgePlan:
        return HedgePlan(
            tier=2,
            mode="HEDGE",
            nav=nav,
            net_delta_before_pct=before,
            net_delta_after_pct=before,
            legs=(),
            liquidate_symbols=(),
            liquidate_value=0.0,
            sell_for_funding_value=0.0,
            boxx_target_value=cash,
            within_guard=is_within_net_delta_guard(before),
            minus3x_frozen_reason=minus3x_frozen_reason,
            notes=tuple(notes),
        )

    if nav <= 0:
        return _empty()

    residual_low = kept_long < STOP_SHORT_RESIDUAL_LONG_PCT / 100.0 * nav
    if residual_low and liquidate_value <= 0:
        return _empty()
    mode = "STOP_SHORT" if residual_low else "HEDGE"

    odd_lot_kept = [p for p in kept_positions if _is_odd_lot_long(p)]
    ch4_banned_kept = [p for p in odd_lot_kept if _is_ch4_or_inverse_banned(p)]
    size_odd_kept = [p for p in odd_lot_kept if not _is_ch4_or_inverse_banned(p)]
    core_kept = [p for p in kept_positions if not _is_odd_lot_long(p)]
    core_kept_long = sum(p.market_value for p in core_kept)
    core_hedge_priority_note: Optional[str] = None

    eligible_liq = [p for p in liq_positions if not _is_ch4_or_inverse_banned(p)]
    ch4_banned_liq = [p for p in liq_positions if _is_ch4_or_inverse_banned(p)]

    # 板塊權重（HEDGE 模式排除 < 100 股零股與通道 4；STOP_SHORT 模式亦排除通道 4／禁 −3x 持倉）
    weight_src = eligible_liq if mode == "STOP_SHORT" else core_kept
    split = split_long_exposure(weight_src)
    total_split = sum(split.values())
    if total_split > 0:
        weights: dict[str, float] = {
            etf: split.get(etf, 0.0) / total_split for etf in ("SOXS", "SQQQ", "SPXU")
        }
    else:
        weights = {"SOXS": 0.0, "SQQQ": 1.0, "SPXU": 0.0}

    # 求解新增反向名目 S 與減碼 x
    x_cap = 0.0
    if mode == "HEDGE":
        if kept_positions and not core_kept:
            s_amt = 0.0
            if size_odd_kept and ch4_banned_kept:
                odd_syms = "、".join(sorted({p.symbol.upper() for p in size_odd_kept}))
                notes.append(
                    f"未滿 {CORE_HEDGE_MIN_SHARES} 股零股（{odd_syms}）"
                    "不另開 −3x 對沖單，防禦資金轉入 BOXX"
                )
            elif size_odd_kept:
                notes.append(
                    f"留存多頭皆為不足 {CORE_HEDGE_MIN_SHARES} 股零股，"
                    "不另開 −3x 對沖單，防禦資金轉入 BOXX"
                )
            if ch4_banned_kept:
                ch4_syms = "、".join(
                    sorted({p.symbol.upper() for p in ch4_banned_kept})
                )
                notes.append(
                    f"通道 4 零股／禁 −3x 持倉（{ch4_syms}）嚴禁開啟 −3x 反向 ETF 對沖，"
                    "防禦資金轉入 BOXX"
                )
        else:
            if size_odd_kept:
                odd_syms = "、".join(sorted({p.symbol.upper() for p in size_odd_kept}))
                notes.append(
                    f"未滿 {CORE_HEDGE_MIN_SHARES} 股零股（{odd_syms}）已排除於 −3x 對沖計算"
                )
            if ch4_banned_kept:
                ch4_syms = "、".join(
                    sorted({p.symbol.upper() for p in ch4_banned_kept})
                )
                notes.append(
                    f"通道 4 零股／禁 −3x 持倉（{ch4_syms}）嚴禁開啟 −3x 反向 ETF 對沖，"
                    "已排除於 −3x 對沖計算"
                )
            if not systemic_no_basis_divergence:
                s_amt = 0.0
                core_hedge_priority_note = (
                    f"≥{CORE_HEDGE_MIN_SHARES} 股核心：個股不因大盤體制減碼"
                    "（結構失效者除外），資金依體制配置目標；可評估 Protective Put；"
                    "系統性拋售未確認或有基差背離時，暫不部署 −3x"
                )
                notes.append(core_hedge_priority_note)
            else:
                core_hedge_priority_note = (
                    f"≥{CORE_HEDGE_MIN_SHARES} 股核心：個股不因大盤體制減碼"
                    "（結構失效者除外），資金依體制配置目標；可評估 Protective Put；"
                    "已確認系統性拋售且無明顯基差背離方部署 −3x"
                )
                t_nav = HEDGE_MODE_TARGET_NET_DELTA_PCT / 100.0 * nav
                base = core_kept_long + existing_inverse_delta
                s_amt = max(0.0, (base - t_nav) / 3.0)
                if s_amt > funds:
                    x = (base - 3.0 * funds - t_nav) / 4.0
                    x_cap = min(max(x, 0.0), core_kept_long)
                    s_amt = funds + x_cap
    else:
        if ch4_banned_liq:
            ch4_liq_syms = "、".join(sorted({p.symbol.upper() for p in ch4_banned_liq}))
            if not eligible_liq:
                notes.append(
                    f"清倉標的皆為通道 4 零股／禁 −3x 持倉（{ch4_liq_syms}），"
                    "嚴禁開啟 −3x 反向 ETF，全數資金轉入 BOXX"
                )
            else:
                notes.append(
                    f"通道 4 零股／禁 −3x 持倉（{ch4_liq_syms}）已排除於止損轉空 −3x 板塊權重計算"
                )
        if not eligible_liq:
            s_amt = 0.0
        else:
            cap = max(
                0.0, STOP_SHORT_MAX_INVERSE_PCT / 100.0 * nav - existing_minus3x_value
            )
            s_amt = max(0.0, min(cap, funds))

    amounts: dict[str, float] = {k: s_amt * w for k, w in weights.items()}
    earn_syms: dict[str, tuple[str, ...]] = {"SOXS": (), "SQQQ": (), "SPXU": ()}

    # 財報隔離降權
    today_syms = [p.symbol.upper() for p in weight_src]
    for etf in ("SOXS", "SQQQ", "SPXU"):
        sector = [s for s in today_syms if classify_hedge_etf(s) == etf]
        hit = earnings_isolated_symbols(sector, earnings_dates, today_et)
        if hit and amounts[etf] > 0:
            amounts[etf] *= EARNINGS_ISOLATION_WEIGHT_FACTOR
            earn_syms[etf] = hit
            notes.append(
                f"{etf} 腿因 {'、'.join(hit)} 財報隔離（48 小時內），"
                f"部位降為 {EARNINGS_ISOLATION_WEIGHT_FACTOR:.0%}，削減部分轉入 BOXX"
            )

    # 止損轉空模式：SOXS 單腿上限 30% NAV（25%–30% 帶），超出部分轉入 BOXX
    if mode == "STOP_SHORT" and amounts["SOXS"] > 0:
        existing_soxs = sum(
            p.market_value for p in positions if p.symbol.upper() == "SOXS"
        )
        soxs_cap = max(0.0, STOP_SHORT_SOXS_MAX_PCT / 100.0 * nav - existing_soxs)
        if amounts["SOXS"] > soxs_cap:
            excess = amounts["SOXS"] - soxs_cap
            amounts["SOXS"] = soxs_cap
            notes.append(
                f"SOXS 單腿上限 {STOP_SHORT_SOXS_MAX_PCT:.0f}% NAV（防費半隔夜跳空軋空），"
                f"超出 ${excess:,.0f} 轉入 BOXX"
            )

    # 總經事件凍結
    if minus3x_frozen_reason is not None:
        amounts = {"SOXS": 0.0, "SQQQ": 0.0, "SPXU": 0.0}
        notes.append(f"-3x 反向 ETF 已凍結：{minus3x_frozen_reason}")

    def _sell_for(s_final: float) -> float:
        return min(x_cap, max(0.0, s_final - funds))

    def _after_pct(s_final: float) -> float:
        sell = _sell_for(s_final)
        return (kept_long - sell + existing_inverse_delta - 3.0 * s_final) / nav * 100.0

    # 守門員
    s_final = sum(amounts.values())
    if s_final > 0 and _after_pct(s_final) < NET_DELTA_FLOOR_PCT - _GUARD_EPS:
        lo, hi = 0.0, 1.0
        for _ in range(80):
            mid = (lo + hi) / 2.0
            if _after_pct(s_final * mid) >= NET_DELTA_FLOOR_PCT:
                lo = mid
            else:
                hi = mid
        amounts = {k: v * lo for k, v in amounts.items()}
        notes.append(
            f"淨 Delta 守門員：反向部位縮減至等效淨 Delta 不低於 {NET_DELTA_FLOOR_PCT:.0f}%"
        )
        s_final = sum(amounts.values())

    sell = _sell_for(s_final)
    if sell > 0:
        notes.append("現金等價物不足，需賣出部分多頭現貨支應（現金帳戶零融資）")
    boxx = max(0.0, funds + sell - s_final)
    after = _after_pct(s_final)

    legs = tuple(
        _make_leg(etf, amounts[etf], prices, notes, earn_syms[etf])
        for etf in ("SOXS", "SQQQ", "SPXU")
        if amounts[etf] > 0
    )
    return HedgePlan(
        tier=2,
        mode=mode,
        nav=nav,
        net_delta_before_pct=before,
        net_delta_after_pct=after,
        legs=legs,
        liquidate_symbols=tuple(sorted({p.symbol.upper() for p in liq_positions})),
        liquidate_value=liquidate_value,
        sell_for_funding_value=sell,
        boxx_target_value=boxx,
        within_guard=is_within_net_delta_guard(after),
        minus3x_frozen_reason=minus3x_frozen_reason,
        notes=tuple(notes),
        core_hedge_priority_note=core_hedge_priority_note,
    )
