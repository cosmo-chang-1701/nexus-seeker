import logging
import math
import re
import asyncio
import numpy as np
import pandas as pd
from dataclasses import dataclass
from services import market_data_service
from enum import Enum
from typing import Dict, List, Tuple, Any, Optional
from config import (
    TradeIntent,
    VIX_QUANTILE_BOUNDS,
    get_short_vix_multiplier,
    get_vix_tier,
)
from models.quant import OptimizationResult, MacroRiskMetrics

logger = logging.getLogger(__name__)


class DITMDefenseAction(Enum):
    DEFENSIVE_CLOSE = "DEFENSIVE_CLOSE"
    ROLL_UP_OUT = "ROLL_UP_OUT"
    HOLD = "HOLD"


@dataclass
class MacroContext:
    vix: float
    # 原油未知時為 None（不補 75/85 備援值）；get_macro_modifiers 對未知油價
    # 取最保守的油價修正因子。
    oil_price: Optional[float]
    vix_change: float
    vts_ratio: float = 0.9
    vix_trend_up: bool = False


def evaluate_ditm_defense(
    quantity: float, current_delta: float, dte: int, pnl_pct: float
) -> DITMDefenseAction:
    """
    評估 Deep In-The-Money (DITM) 防禦策略。

    當長部位進入 DITM 時，其凸性 (Convexity) 消失，Delta 接近 1.0，
    此時風險報酬比惡化（變成類現股但有時間價值損耗），系統應介入獲利了結或轉倉。

    Trigger Conditions:
    1. 買方部位 (quantity > 0)
    2. 絕對 Delta >= 0.85
    3. 未實現損益 > 150% (pnl_pct > 1.5)
    4. 距離到期日 <= 21 天
    """
    if quantity <= 0:
        return DITMDefenseAction.HOLD

    abs_delta = abs(current_delta)

    if abs_delta >= 0.85 and pnl_pct > 1.5 and dte <= 21:
        # 剩餘天數較短且獲利豐厚，若 Delta 極高則建議轉倉以回收資金並重新獲得槓桿/凸性
        # 如果 DTE 真的非常短 (例如 < 7)，建議直接關閉以規避 Gamma 風險
        if dte <= 7:
            return DITMDefenseAction.DEFENSIVE_CLOSE
        return DITMDefenseAction.ROLL_UP_OUT

    return DITMDefenseAction.HOLD


def evaluate_defense_status(
    quantity: float, opt_type: str, pnl_pct: float, current_delta: float, dte: int
) -> str:
    if quantity < 0:
        if pnl_pct >= 0.50:
            return "✅ **建議停利** ｜ 獲利達 50% (Buy to Close)"
        if pnl_pct <= -1.50:
            return "☠️ **強制停損** ｜ 虧損達 150% (黑天鵝警戒)"
        if opt_type == "put" and current_delta <= -0.40:
            return "🚨 **動態轉倉** ｜ Put Delta 擴張 (Roll Down & Out)"
        if opt_type == "call" and current_delta >= 0.40:
            return "🚨 **動態轉倉** ｜ Call Delta 擴張 (Roll Up & Out)"
        if dte <= 21:
            return "⚠️ **Gamma 陷阱** ｜ DTE ≤ 21 (建議平倉或轉倉)"
    else:
        if pnl_pct >= 1.0:
            return "✅ **建議停利** ｜ 獲利達 100% (Sell to Close)"
        if pnl_pct <= -0.50:
            return "⚠️ **停損警戒** ｜ 本本金回撤達 50%"
        if dte <= 21:
            return "🚨 **動能衰竭** ｜ DTE ≤ 21 (建議平倉保留殘值)"
    return "⏳ **繼續持有** ｜ 未達防禦觸發條件"


# Beta 估計所需的最少重疊日線筆數。呼叫端應抓取 >= 90 個交易日的日線
# (BETA_HISTORY_PERIOD)，扣除假日/缺值後仍能穩定超過此門檻。
BETA_MIN_OBSERVATIONS: int = 60
BETA_HISTORY_PERIOD: str = "1y"


def calculate_beta_strict(
    df_stock: pd.DataFrame, df_spy: pd.DataFrame
) -> Optional[float]:
    """以日對數報酬估計 Beta；資料不足 (< 60 筆重疊收盤) 或異常時回傳 None。

    呼叫端必須處理 None (標示「Beta 資料不足」)，不可默默當成 1.0——過去
    `refresh_portfolio_greeks` 用 5 日線、盤中審計用 60d (~41 根) 呼叫，資料
    永遠不足，所有 Beta 都被靜默設為 1.0。
    """
    try:
        if df_stock is None or df_spy is None or df_stock.empty or df_spy.empty:
            return None
        combined = pd.merge(
            df_stock["Close"],
            df_spy["Close"],
            left_index=True,
            right_index=True,
            how="inner",
        ).dropna()
        if len(combined) < BETA_MIN_OBSERVATIONS:
            return None
        log_returns = np.log(combined / combined.shift(1)).dropna()
        if log_returns.empty or len(log_returns) < 2:
            return None

        cov_matrix = np.cov(log_returns.iloc[:, 0], log_returns.iloc[:, 1])
        market_variance = cov_matrix[1, 1]
        if not (np.isfinite(market_variance) and np.abs(market_variance) > 1e-9):
            return None
        beta = cov_matrix[0, 1] / market_variance
        if not np.isfinite(beta):
            return None
        return round(float(np.clip(beta, -5.0, 5.0)), 2)
    except Exception:
        return None


def calculate_beta(df_stock: pd.DataFrame, df_spy: pd.DataFrame) -> float:
    """相容舊介面：資料不足時回傳 1.0。

    ⚠️ 新程式碼請用 `calculate_beta_strict()` 並在畫面上標示 Beta 未知；本函式
    僅保留給「資料一律為 1y 日線、且已在呼叫端顯示 Beta 值」的既有路徑。
    """
    beta = calculate_beta_strict(df_stock, df_spy)
    return 1.0 if beta is None else beta


async def analyze_sector_correlation(
    symbols: List[str],
) -> Optional[List[Tuple[str, str, float]]]:
    """計算板塊非系統性集中風險 (Async)。

    回傳 `[]` 代表「無可比較標的或無高相關配對」；回傳 `None` 代表「資料不足或
    運算失敗，未能評估」，呼叫端不得把它當成分散性良好。
    """
    if len(symbols) <= 1:
        return []
    try:
        dfs = {}
        tasks = {sym: market_data_service.get_history_df(sym, "6mo") for sym in symbols}
        results = await asyncio.gather(*tasks.values())
        for sym, df in zip(tasks.keys(), results):
            if not df.empty:
                # 取最近 61 筆收盤 → 最多 60 個日報酬
                dfs[sym] = df["Close"].tail(61)
        if len(dfs) <= 1:
            return None
        hist_data = pd.DataFrame(dfs)
        returns = hist_data.pct_change().dropna()
        if len(returns) < 40:
            return None
        corr_matrix = returns.corr()
        high_corr_pairs = []
        for i in range(len(corr_matrix.columns)):
            for j in range(i + 1, len(corr_matrix.columns)):
                rho = corr_matrix.iloc[i, j]
                if rho > 0.75:
                    high_corr_pairs.append(
                        (corr_matrix.columns[i], corr_matrix.columns[j], float(rho))
                    )
        return high_corr_pairs
    except Exception as e:
        logger.error(f"相關性矩陣運算失敗: {e}")
        return None


# 「賣出開倉」字元：STO 必須排除 STOCK (否則 "LONG_STOCK" / "BUY STOCK" 會被
# 誤判為賣出)。早期版本的 `"STO" in strategy` 就有這個缺陷。
_STO_TOKEN_RE = re.compile(r"STO(?!CK)")

# 明確的「看多賣方收權利金」標籤。必須最先比對：Short Put 含 "SHORT"、
# Bull Put 不含 STO，若落到後面的方向性規則會被誤判為做空。
_PREMIUM_SELL_EXPLICIT_TOKENS: Tuple[str, ...] = (
    "COVERED CALL",
    "COVERED_CALL",
    "CSP",
    "CASH-SECURED",
    "CASH_SECURED",
    "SHORT PUT",
    "SHORT_PUT",
    "BULL PUT",
    "BULL_PUT",
)
_DIRECTIONAL_SHORT_TOKENS: Tuple[str, ...] = (
    "BTO_PUT",
    "BTO PUT",
    "LONG_PUT",
    "LONG PUT",
    "BEAR",  # Bear Call Spread (做空鐵律條件六) / Bear Put Spread
    "SHORT_SIDE",
    "SHORT_STOCK",
    "SHORT STOCK",
    "OPEN_SHORT",
    "REGIME_V",
)
# 部位「賣出」該工具的標籤 (對帶號合約 Delta 或無號股數 Delta 需乘 -1)。
_SELL_SIDE_TOKENS: Tuple[str, ...] = (
    "SHORT",  # SHORT_SIDE / SHORT_STOCK / SHORT PUT / SHORT CALL / OPEN_SHORT
    "BEAR CALL",
    "BEAR_CALL",
    "BULL PUT",
    "BULL_PUT",
    "CSP",
    "CASH-SECURED",
    "CASH_SECURED",
    "COVERED CALL",
    "COVERED_CALL",
    "REGIME_V",
)


def classify_trade_intent(strategy: str) -> TradeIntent:
    """把策略字串分類為三種交易意圖 (先命中者勝)。

    VIX 戰情階梯的前提是「高 VIX = 權利金溢價高 = 賣方最佳時機」，只對賣方
    成立；方向性做空在 VIX 極端區面對的是軋空風險，前提相反。早期所有閘門以
    `"STO"` / `"BTO"` 字串為鍵，把 BTO_PUT (方向性做空) 與 BTO_CALL 同等對待。

    1. PREMIUM_SELL (明確看多賣方)：Covered Call / CSP / Short Put / Bull Put
    2. DIRECTIONAL_SHORT：BTO_PUT / Long Put / Bear* / SHORT_SIDE / 空頭現貨 / Regime V
    3. PREMIUM_SELL：其餘 STO / Short Call
    4. DIRECTIONAL_LONG：其餘
    """
    upper = str(strategy).upper()
    if any(t in upper for t in _PREMIUM_SELL_EXPLICIT_TOKENS):
        return "PREMIUM_SELL"
    if any(t in upper for t in _DIRECTIONAL_SHORT_TOKENS):
        return "DIRECTIONAL_SHORT"
    if _STO_TOKEN_RE.search(upper) or "SHORT CALL" in upper or "SHORT_CALL" in upper:
        return "PREMIUM_SELL"
    return "DIRECTIONAL_LONG"


# 賣出 Put 類策略標籤：無負 β 對沖折抵。價差 (Bull Put) 另列，擔保金為價差寬度。
_SHORT_PUT_TOKENS: Tuple[str, ...] = (
    "STO_PUT",
    "STO PUT",
    "CSP",
    "SHORT PUT",
    "SHORT_PUT",
    "CASH SECURED PUT",
    "CASH-SECURED PUT",
    "CASH_SECURED_PUT",
    "CASH-SECURED",
    "CASH_SECURED",
)
_PUT_CREDIT_SPREAD_TOKENS: Tuple[str, ...] = (
    "BULL PUT",
    "BULL_PUT",
    "PUT CREDIT",
    "PUT_CREDIT",
)


def is_put_credit_spread_strategy(strategy: str) -> bool:
    """是否為 Bull Put／Put credit 價差 (擔保金為價差寬度，非 strike × 100)。"""
    upper = str(strategy).upper()
    return any(t in upper for t in _PUT_CREDIT_SPREAD_TOKENS)


def is_short_put_strategy(strategy: str) -> bool:
    """是否為賣出 Put 類策略 (含 Bull Put 價差)。

    僅這類策略適用「無負 β 對沖折抵」：賣 Put 的下行風險是個股被指派，
    統計上 ≈ 0 或為負的 β 並不會對沖它。Short Call／Covered Call 不屬此類。
    """
    upper = str(strategy).upper()
    return any(t in upper for t in _SHORT_PUT_TOKENS) or is_put_credit_spread_strategy(
        upper
    )


def is_cash_secured_put_strategy(strategy: str) -> bool:
    """裸賣／現金擔保 Put (不含價差)：每口需 strike × 100 現金擔保。"""
    return is_short_put_strategy(strategy) and not is_put_credit_spread_strategy(
        strategy
    )


# 現金擔保上限無法套用時的提示（≤ 20 字，/x embed 字數餘裕極小）。
CASH_RESERVE_UNSET_WARNING = "未設現金儲備：無擔保上限"
POSITIONS_READ_FAILED_WARNING = "持倉讀取失敗：無擔保上限"


def compute_available_collateral(
    cash_reserve: float, trades: List[Dict[str, Any]]
) -> Optional[float]:
    """可動用現金 = 現金儲備 − 未平倉 Short Put 擔保金（與 /dash 同定義）。

    現金儲備未設定 (<= 0) 回傳 None，表示不套用擔保上限。
    """
    if cash_reserve <= 0:
        return None
    from market_analysis.payout_coverage import short_put_collateral

    return float(cash_reserve) - short_put_collateral(trades)


def _parse_finite_quantity(value: Any) -> Optional[float]:
    """嚴格解析部位口數：排除 None、bool、NaN、Inf 與非數值，避免以 0 冒充。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


async def load_available_collateral(
    user_id: int, cash_reserve: float
) -> Tuple[Optional[float], Optional[str]]:
    """讀取使用者未平倉部位並計算可動用現金。

    Returns:
        (available_collateral, warning)：未設現金儲備、部位讀取失敗或部位缺乏
        有效 quantity 時 available 為 None（不套用上限），並附繁中提示。
    """
    if cash_reserve <= 0:
        return None, CASH_RESERVE_UNSET_WARNING
    try:
        from services.asset_manager import AssetManager
        from models.asset import ContextType

        assets = await asyncio.to_thread(
            AssetManager().get_assets, user_id, ContextType.TRADE
        )
        trades: List[Dict[str, Any]] = []
        for a in assets:
            m = getattr(a, "metadata", None) or {}
            if not m.get("opt_type"):
                continue
            qty = _parse_finite_quantity(m.get("quantity"))
            if qty is None:
                logger.warning(
                    "可動用現金計算失敗：部位 %s 缺少有效 quantity (%r, user=%s)",
                    getattr(a, "symbol", "?"),
                    m.get("quantity"),
                    user_id,
                )
                return None, POSITIONS_READ_FAILED_WARNING
            trades.append(
                {
                    "symbol": a.symbol,
                    "opt_type": m.get("opt_type"),
                    "strike": m.get("strike"),
                    "expiry": m.get("expiry"),
                    "quantity": qty,
                }
            )
        return compute_available_collateral(cash_reserve, trades), None
    except Exception as e:
        logger.warning(f"可動用現金計算失敗 (user={user_id}): {e}")
        return None, POSITIONS_READ_FAILED_WARNING


def position_delta_sign(strategy: str) -> int:
    """候選交易的部位方向乘數，乘在**帶號合約 Delta** 或無號股數 Delta 上。

    回答的是「這筆交易是買進還是賣出該工具」，**不是**「方向看多還是看空」：

    * 買進 Put (BTO_PUT / Long Put)：合約 Delta 本身已為負 (bs_delta, flag="p")，
      乘數必須是 +1。`a801d5e` 曾以 `-1 if is_short_exposure_strategy(...)` 投影，
      使 `-0.5 × -1 = +0.5`，NRO 把買進的 Put 當成多頭 Delta 編列預算。
    * 賣出 Put (STO_PUT / Short Put)：合約 Delta 為負，乘 -1 得正——看多，正確。
    * 空頭現貨 (SHORT_SIDE)：無號股數 Delta 為正，乘 -1 得負。
    """
    upper = str(strategy).upper()
    if _STO_TOKEN_RE.search(upper) or any(t in upper for t in _SELL_SIDE_TOKENS):
        return -1
    return 1


def is_short_exposure_strategy(strategy: str) -> bool:
    """由策略字串判定該筆交易的**淨方向**是否為空頭 (布林方向旗標)。

    ⚠️ 這是一個**代理判定**，不是權威來源。權威來源是部位的 `quantity` 正負
    號（見 `cogs/trading/portfolio_monitor.py` 既有的 `quantity < 0` 慣例），
    但「尚未成交的候選交易」還沒有 quantity，只有策略標籤，故仍需本函式。

    ⚠️ **不要拿本函式當 Delta 乘數**——那是 `position_delta_sign()` 的工作。
    `a801d5e` 曾把兩個語意混為一談：買進 Put 是淨空頭 (本函式 True)，但它的
    合約 Delta 已經是負的，乘數必須是 +1。

    淨空頭 = 方向性做空意圖，或賣出 Call (賣方收權利金但淨 Delta 為負)。
    Short Put / CSP 是看多的賣方，回傳 False。
    """
    intent = classify_trade_intent(strategy)
    if intent == "DIRECTIONAL_SHORT":
        return True
    if intent == "PREMIUM_SELL":
        upper = str(strategy).upper()
        return "CALL" in upper and "COVERED" not in upper
    return False


def simulate_exposure_impact(
    current_total_delta: float,
    new_trade_data: Dict[str, Any],
    user_capital: float,
    spy_price: float,
    suggested_contracts: int = 1,
) -> Tuple[float, float]:
    strategy = new_trade_data.get("strategy", "")
    side_multiplier = position_delta_sign(strategy)
    new_trade_weighted_delta = (
        new_trade_data.get("weighted_delta", 0.0)
        * side_multiplier
        * suggested_contracts
    )
    projected_total_delta = current_total_delta + new_trade_weighted_delta
    projected_exposure_pct = (
        (projected_total_delta * spy_price) / user_capital * 100
        if user_capital > 0
        else 0
    )
    return projected_total_delta, projected_exposure_pct


# 原油價格未知時的油價修正因子：取階梯中最保守的一級 (fail-closed)，不以
# 備援油價冒充真實值。
_OIL_UNKNOWN_WEIGHT: float = 0.5


def build_macro_context(macro_raw: Optional[Dict[str, Any]]) -> Optional[MacroContext]:
    """由 `get_macro_environment()` 的結果組裝 MacroContext；VIX 未知回傳 None。

    VIX 是 NRO 倉位計算的核心輸入，未知時整個 MacroContext 不成立，呼叫端
    應改傳 `vix_unknown=True` 給 optimize_position_risk (fail-closed)。
    """
    if not macro_raw:
        return None
    vix_raw = macro_raw.get("vix")
    if vix_raw is None:
        return None
    try:
        vix_val = float(vix_raw)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(vix_val) or vix_val <= 0:
        return None
    oil_raw = macro_raw.get("oil")
    oil_val: Optional[float] = None
    if oil_raw is not None:
        try:
            oil_f = float(oil_raw)
            oil_val = oil_f if np.isfinite(oil_f) and oil_f > 0 else None
        except (TypeError, ValueError):
            oil_val = None
    change_raw = macro_raw.get("vix_change")
    try:
        vix_change = float(change_raw) if change_raw is not None else 0.0
    except (TypeError, ValueError):
        vix_change = 0.0
    return MacroContext(vix=vix_val, oil_price=oil_val, vix_change=vix_change)


def get_macro_modifiers(
    macro: MacroContext, pcr: Optional[float] = 0.8, skew: float = 0.0
) -> Tuple[float, float, float]:
    """計算宏觀環境風險修正因子。

    VIX 戰情階梯邏輯 (攻守互換):
    ...
    """
    if macro.vix >= 35:
        w_vix = 2.0
    elif macro.vix >= 30:
        w_vix = 1.5
    elif macro.vix >= 24:
        w_vix = 1.2
    elif macro.vix >= 18:
        w_vix = 1.0
    elif macro.vix >= 15:
        w_vix = 0.5
    else:
        w_vix = 0.0

    w_oil = (
        _OIL_UNKNOWN_WEIGHT
        if macro.oil_price is None
        else 1.0
        if macro.oil_price < 75
        else 0.9
        if macro.oil_price < 85
        else 0.7
        if macro.oil_price < 95
        else 0.5
    )
    w_regime = 0.6 if (macro.vts_ratio >= 1.0 or macro.vix_trend_up) else 1.0

    # 整合 PCR 與 Skew 修正 (PCR 未知時不做 PCR 修正)
    if pcr is not None and pcr > 1.2:
        w_regime *= 0.8  # PCR 過高，情緒過於悲觀，縮減賣方曝險
    if skew > 10:
        w_regime *= 0.9  # Skew 過大，尾端風險對沖成本過高

    return w_vix, w_oil, w_regime


def kelly_position_fraction(
    win_prob: float, odds: float, kelly_scale: float, cap: float
) -> float:
    """
    凱利公式核心計算: f* = p - (1-p)/b (等價於 (p*b - (1-p))/b)，
    經 kelly_scale 縮放（例如 Half-Kelly=0.5、Quarter-Kelly=0.25）並鉗制於 [0, cap]。

    此為 services/execution_router.py 與 market_analysis/strategy.py 共用的唯一凱利公式
    實作來源，避免同一數學公式在多處各自重複、可能各自漂移。

    刻意不涵蓋的範圍：
    - optimize_position_risk() 下方的「動態 Kelly 縮放」是以 VIX 分位數對
      risk_limit 做的啟發式倍率調整，並非基於勝率/賠率的凱利公式計算，概念上
      是完全不同的倉位模型，僅共用「Kelly」一詞作為保守倉位哲學的命名慣例。
    - 其他以訊號強度分級的固定基礎倉位比例同理，非公式計算。
    這些模型均刻意不與此函式合併，比照本專案對三種刻意分歧的 gamma_cliff_level
    公式的既有處理原則：概念不同的模型不應為了「去重」而強行統一。
    """
    if odds <= 0:
        return 0.0
    kelly_f = win_prob - (1.0 - win_prob) / odds
    return max(0.0, min(kelly_f * kelly_scale, cap))


# 期權決策數據降級 (IV/IVR/PCR 缺失或僅快取、GEX 快取) 時的風險額度縮減係數。
_DATA_DEGRADED_HAIRCUT: float = 0.5


def optimize_position_risk(
    current_delta: float,
    unit_weighted_delta: float,
    user_capital: float,
    spy_price: float,
    stock_iv: float,
    strategy: str,
    macro_data: Optional[MacroContext] = None,
    risk_limit: float = 15.0,
    is_high_tail_risk: bool = False,
    vix_spot: Optional[float] = None,
    pcr: Optional[float] = 0.8,
    skew: float = 0.0,
    event_tte_hours: Optional[float] = None,
    vix_unknown: bool = False,
    stock_iv_unknown: bool = False,
    data_degraded_reasons: Optional[List[str]] = None,
    collateral_per_contract: Optional[float] = None,
    available_collateral: Optional[float] = None,
    iv_ratio_adjust: bool = True,
) -> OptimizationResult:
    """NRO 風險優化器：根據宏觀環境與日曆事件計算安全持倉口數。

    Args:
        vix_spot: VIX 即時價格。
        vix_unknown: VIX 抓取失敗 (未知)。為 True 時 fail-closed：賣方新倉
            一律 0 口；做空套用 SHORT_VIX_UNKNOWN_MULTIPLIER；做多買方不放大
            (風險額度維持 risk_limit 基準，不套用任何 >1 的 VIX 乘數)。
        pcr: 買賣權比率。
        skew: 期權偏斜度。
        event_tte_hours: 距離重大事件 (如財報) 的剩餘小時數。
        stock_iv_unknown: 個股真實 IV 取不到（`stock_iv` 只是佔位值）。賣方新倉
            fail-closed 為 0 口——權利金與保證金都由 IV 推導，以佔位值算出的
            口數沒有意義；其他方向視同一項資料降級 (×_DATA_DEGRADED_HAIRCUT)。
        data_degraded_reasons: 期權決策數據的降級原因 (IVR／PCR 缺失或「OI PCR 僅快取」、
            GEX 快取降級等)。非空即對風險額度套用 _DATA_DEGRADED_HAIRCUT，
            並以繁中原因列入 warnings。
        collateral_per_contract: 每口現金擔保 (strike × 100)。
        available_collateral: 可動用現金 (現金儲備 − 未平倉 Short Put 擔保金)。
            兩者皆給且僅限裸賣／現金擔保 Put 時，口數不得超過
            floor(available / per_contract)；價差與其他策略不受影響。
        iv_ratio_adjust: 是否將單口 Delta 乘上 IV÷參考 IV 比。預設 True（既有行為）；
            False 時僅用 β 加權 Delta，避免 Beta 與 IV 雙重計量，且不回傳 iv_ratio_*。
    """
    if spy_price <= 0:
        return OptimizationResult(suggested_contracts=0, exposure_pct=0.0)

    spy_iv, current_risk_limit = 0.16, risk_limit
    spy_iv_source = "預設"  # 僅供呈現：IV 比分母來源
    warnings = []
    intent = classify_trade_intent(strategy)
    is_directional_short = intent == "DIRECTIONAL_SHORT"

    # 方向性做空走倒 U 形乘數：VIX 極端區 (>= 35) 係數為 0，直接拒絕新空單。
    # 刻意在 macro_data 區塊之外判定——宏觀資料缺失不能讓做空繞過這道閘門。
    if is_directional_short:
        short_vix_ref = (
            vix_spot
            if vix_spot is not None
            else (macro_data.vix if macro_data is not None else None)
        )
        short_vix_multiplier = get_short_vix_multiplier(short_vix_ref)
        if short_vix_multiplier <= 0:
            logger.info(
                f"NRO Reject: VIX {short_vix_ref} Extreme tier. Directional short entry forbidden."
            )
            return OptimizationResult(
                suggested_contracts=0,
                exposure_pct=0.0,
                warnings=["VIX Extreme: 做空新倉暫停（軋空／投降區）"],
            )

    if stock_iv_unknown and intent == "PREMIUM_SELL":
        return OptimizationResult(
            suggested_contracts=0,
            exposure_pct=0.0,
            warnings=["個股 IV 資料不足：暫停賣方新倉 (fail-closed)"],
        )

    if vix_unknown:
        # VIX 未知：不可用備援值冒充真實 VIX 去推導倉位 (fail-closed)。
        if intent == "PREMIUM_SELL":
            return OptimizationResult(
                suggested_contracts=0,
                exposure_pct=0.0,
                warnings=["VIX 資料不足：暫停賣方新倉 (fail-closed)"],
            )
        macro_data = None
        vix_spot = None
        warnings.append("VIX 資料不足：倉位不套用 VIX 放大乘數")

    # ------------------ Calendar-Aware Vanna Weighting ------------------
    vanna_weight = 1.0
    if event_tte_hours is not None and event_tte_hours < 72.0:
        vanna_weight = 1.5 + max(0, (72.0 - event_tte_hours) / 72.0)
        logger.info(
            f"NRO Calendar Guard: Event TTE {event_tte_hours:.1f}h. Vanna weighting boosted to {vanna_weight:.2f}"
        )
    # --------------------------------------------------------------------

    if macro_data:
        # ---------- VIX < 15.0 Dormant Tier Enforcement ----------
        if macro_data.vix < 15.0 and intent == "PREMIUM_SELL":
            logger.info(
                f"NRO Reject: VIX {macro_data.vix:.1f} is in Dormant tier. STO entry forbidden."
            )
            return OptimizationResult(
                suggested_contracts=0,
                exposure_pct=0.0,
                warnings=["VIX Dormant: STO 禁用（大盤 VIX < 15）"],
            )
        # --------------------------------------------------------

        d_vix, d_oil, d_regime = get_macro_modifiers(macro_data, pcr, skew)
        if is_directional_short:
            # 賣方階梯的 w_vix 在 VIX 極端區放大到 2.0，對追空方向相反。
            d_vix = short_vix_multiplier

        # 整合 PCR 與 Skew 的進一步細節。PCR 過低 = 多頭過熱，只縮減「做多」
        # 買方；早期以 "BTO" 比對，連 BTO_PUT (做空) 也被砍，方向相反。
        if pcr is not None and pcr < 0.6 and intent == "DIRECTIONAL_LONG":
            # 市場過熱，警告但不一定硬拒，此處微幅縮減買方額度
            d_regime *= 0.8
            warnings.append("PCR 低位: 市場過熱，買方倉位縮減")

        # All-in 模式 (VIX > 35): 繞過宏觀修正因子的衰減效應，
        # 直接使用 risk_limit * d_vix 以最大化風險額度。
        # 方向性做空不適用：做空在此區係數為 0，已於上方拒絕；即使未來校準
        # 放寬，也不應繞過油價與 Regime 衰減。
        if vix_spot is not None and vix_spot >= 35.0 and not is_directional_short:
            current_risk_limit = risk_limit * d_vix  # d_vix=2.0 at this tier
            warnings.append("VIX Extreme: All-in 模式啟動")
        else:
            current_risk_limit = risk_limit * d_vix * d_oil * d_regime
        spy_iv = macro_data.vix / 100.0
        spy_iv_source = "VIX"

    if vix_unknown and is_directional_short:
        # macro 區塊已被略過，做空的 VIX 未知保守乘數須在此套用。
        current_risk_limit *= short_vix_multiplier

    if is_high_tail_risk:
        current_risk_limit *= 0.5  # Tail risk haircut
        warnings.append("尾端風險警告: Gamma 脆性高")

    # 資料降級縮減：必須在 All-in 模式重設 current_risk_limit 之後套用，否則會被覆寫。
    degraded = list(data_degraded_reasons or [])
    degraded_haircut_applied: Optional[float] = None
    if stock_iv_unknown:
        degraded.insert(0, "個股 IV 缺失")
    if degraded:
        degraded_haircut_applied = _DATA_DEGRADED_HAIRCUT
        current_risk_limit *= _DATA_DEGRADED_HAIRCUT
        warnings.append(f"期權數據降級（{'、'.join(degraded)}）：倉位減半")

    # 動態 Kelly 縮放：VIX 超過 upper_10 (29.5) 時，
    # 從 1/4 Kelly 向 1/2 Kelly 線性插值。
    if vix_spot is not None and not is_directional_short:
        upper_10 = VIX_QUANTILE_BOUNDS.get("upper_10", 29.5)
        if vix_spot > upper_10:
            # 以 VIX 45 為插值上限 (避免無窮外推)
            vix_ceiling = 45.0
            t = min((vix_spot - upper_10) / (vix_ceiling - upper_10), 1.0)
            kelly_scale = 1.0 + t * 0.5  # 從 1.0x 到 1.5x current_risk_limit
            current_risk_limit *= kelly_scale
            warnings.append(
                f"動態 Kelly 縮放: VIX {vix_spot:.1f} (Scale: {kelly_scale:.2f}x)"
            )

    # ------------------ Hidden Delta Haircut ------------------
    event_haircut_applied: Optional[float] = None
    if vanna_weight > 1.0:
        event_haircut_applied = round(1.0 / vanna_weight, 4)
        # Conservative reduction of effective risk limit to account for Hidden Delta (Vanna)
        current_risk_limit *= 1.0 / vanna_weight
    # ---------------------------------------------------------

    # 方向乘數：乘在帶號合約 Delta 上，回答「買進或賣出該工具」(見
    # position_delta_sign)。不可用 is_short_exposure_strategy——買進 Put 是淨
    # 空頭，但合約 Delta 已為負，再乘 -1 會被投影成多頭。
    if iv_ratio_adjust:
        val_adj_unit_delta = (
            unit_weighted_delta
            * (stock_iv / max(spy_iv, 0.01))
            * position_delta_sign(strategy)
        )
    else:
        val_adj_unit_delta = unit_weighted_delta * position_delta_sign(strategy)
    # 賣 Put 無負 β 對沖折抵：β ≤ 0 時帶號 Delta 為負，原本會走 else 分支把既有
    # 多頭部位算進預算。賣方指派風險不被 ≈0／負 β 對沖，故一律取量值消耗多頭預算。
    is_short_put = is_short_put_strategy(strategy)
    if is_short_put and val_adj_unit_delta < 0:
        val_adj_unit_delta = abs(val_adj_unit_delta)
    max_safe_shares = (user_capital * (current_risk_limit / 100)) / spy_price
    safe_qty = (
        int((max_safe_shares - current_delta) // val_adj_unit_delta)
        if val_adj_unit_delta > 0
        else int((-max_safe_shares - current_delta) // val_adj_unit_delta)
        if val_adj_unit_delta < 0
        else 0
    )
    proj_delta = current_delta + (val_adj_unit_delta * max(0, safe_qty))
    suggested_hedge_spy = (
        proj_delta - max_safe_shares
        if proj_delta > max_safe_shares
        else proj_delta + max_safe_shares
        if proj_delta < -max_safe_shares
        else 0.0
    )

    suggested_contracts = int(max(0, safe_qty))

    # 現金擔保硬上限：僅裸賣／現金擔保 Put；|β| → 0 時 Delta 預算不再限制口數。
    if (
        is_cash_secured_put_strategy(strategy)
        and collateral_per_contract is not None
        and available_collateral is not None
        and collateral_per_contract > 0
    ):
        cap = max(0, int(available_collateral // collateral_per_contract))
        if suggested_contracts > cap:
            suggested_contracts = cap
            if cap >= 1:
                warnings.append(
                    f"擔保上限 {cap} 口（現金 ${max(available_collateral, 0.0):,.0f}）"
                )
            else:
                warnings.append("現金擔保不足：暫停賣方新倉")
            proj_delta = current_delta + (val_adj_unit_delta * suggested_contracts)
            suggested_hedge_spy = (
                proj_delta - max_safe_shares
                if proj_delta > max_safe_shares
                else proj_delta + max_safe_shares
                if proj_delta < -max_safe_shares
                else 0.0
            )

    exposure_pct = (
        (abs(proj_delta) * spy_price / user_capital * 100) if user_capital > 0 else 0
    )

    # 僅供呈現（0 口原因）：不參與上方任何 sizing 計算。
    risk_budget_shares: Optional[float] = None
    if val_adj_unit_delta > 0:
        risk_budget_shares = round(float(max_safe_shares - current_delta), 2)
    elif val_adj_unit_delta < 0:
        risk_budget_shares = round(float(max_safe_shares + current_delta), 2)

    return OptimizationResult(
        suggested_contracts=suggested_contracts,
        exposure_pct=round(exposure_pct, 2),
        suggested_hedge_spy=round(float(suggested_hedge_spy), 2),
        warnings=warnings,
        unit_adj_delta=round(abs(float(val_adj_unit_delta)), 2),
        risk_budget_shares=risk_budget_shares,
        iv_ratio_stock_iv=(
            None if (stock_iv_unknown or not iv_ratio_adjust) else float(stock_iv)
        ),
        iv_ratio_ref_iv=float(max(spy_iv, 0.01)) if iv_ratio_adjust else None,
        iv_ratio_ref_source=spy_iv_source if iv_ratio_adjust else None,
        event_haircut=event_haircut_applied,
        degraded_haircut=degraded_haircut_applied,
    )


def get_macro_risk_metrics(
    total_beta_delta: float,
    total_theta: float,
    total_margin_used: float,
    total_gamma: float,
    user_capital: float,
    spy_price: float,
    vix_spot: Optional[float] = None,
    total_vega: float = 0.0,
    total_vanna: float = 0.0,
) -> MacroRiskMetrics:
    """計算組合級宏觀風險指標。

    Args:
        vix_spot: VIX 即時價格。若提供則附帶 VIX 戰情階梯資訊。
        total_vega: 組合總 Vega 曝險。
        total_vanna: 組合總 Vanna 曝險。
    """
    net_exposure_dollars = total_beta_delta * spy_price
    exposure_pct = (
        (net_exposure_dollars / user_capital) * 100 if user_capital > 0 else 0
    )

    # VIX 階梯附加資訊
    vix_tier = get_vix_tier(vix_spot) if vix_spot is not None else None
    vix_tier_name = vix_tier["name"] if vix_tier else "N/A"
    portfolio_heat = (total_margin_used / user_capital) * 100 if user_capital > 0 else 0

    # 動態 Portfolio Heat 上限：根據 VIX 階梯調整
    if vix_tier:
        heat_limit = 80.0 * vix_tier.get("sizing_multiplier", 1.0)
    else:
        heat_limit = 80.0  # 預設上限

    # 🚀 NRO Telemetry Enhancement (Task 1)
    # 提供計算細節以便稽核對沖指令
    vix_scale_multiplier = vix_tier.get("sizing_multiplier", 1.0) if vix_tier else 1.0
    portfolio_beta = (
        round(net_exposure_dollars / user_capital, 2) if user_capital > 0 else 0.0
    )

    return MacroRiskMetrics(
        net_exposure_dollars=round(net_exposure_dollars, 2),
        exposure_pct=round(exposure_pct, 2),
        total_beta_delta=round(total_beta_delta, 2),
        gamma_threshold=round((user_capital / 10000.0) * 2.0, 2),
        theta_yield=round(
            (total_theta / user_capital) * 100 if user_capital > 0 else 0, 4
        ),
        portfolio_heat=round(portfolio_heat, 2),
        portfolio_heat_limit=round(heat_limit, 2),
        total_gamma=round(total_gamma, 4),
        total_theta=round(total_theta, 2),
        total_margin_used=round(total_margin_used, 2),
        total_vega=round(total_vega, 2),
        total_vanna=round(total_vanna, 2),
        portfolio_beta=portfolio_beta,
        vix_tier_name=vix_tier_name,
        vix_scale_multiplier=vix_scale_multiplier,
    )


def calculate_vega_adjusted_delta(
    total_delta: float,
    total_vanna: float,
    vol_change: float,
    event_multiplier: float = 1.0,
) -> float:
    """
    計算考慮 Vega 影響後的調整後 Delta (Hidden Delta)。
    Delta_adj = Delta + (Vanna * event_multiplier) * Delta_Vol
    """
    return total_delta + (total_vanna * event_multiplier * vol_change)


def calculate_hedge_instruction(
    total_beta_delta: float, hedge_instrument_delta: float = -1.0
) -> int:
    """
    計算達成 Delta 中性所需的對沖合約數量。
    N = -Total_Delta / Hedge_Instrument_Delta
    """
    if abs(hedge_instrument_delta) < 0.01:
        return 0
    qty = -total_beta_delta / hedge_instrument_delta
    return int(round(qty))


SECTOR_BENCHMARK_MAP = {
    # Semiconductors
    "MU": "SMH",
    "NVDA": "SMH",
    "AMD": "SMH",
    "INTC": "SMH",
    "TSM": "SMH",
    "AVGO": "SMH",
    "ASML": "SMH",
    "LRCX": "SMH",
    "AMAT": "SMH",
    "TXN": "SMH",
    "QCOM": "SMH",
    "ADI": "SMH",
    # Technology / Software
    "AAPL": "XLK",
    "MSFT": "XLK",
    "ORCL": "XLK",
    "CRM": "XLK",
    "ADBE": "XLK",
    "PANW": "XLK",
    "FTNT": "XLK",
    # Financials
    "JPM": "XLF",
    "BAC": "XLF",
    "MS": "XLF",
    "GS": "XLF",
    "C": "XLF",
    "WFC": "XLF",
    # Energy
    "XOM": "XLE",
    "CVX": "XLE",
    "SLB": "XLE",
    "COP": "XLE",
    # Health Care
    "JNJ": "XLV",
    "LLY": "XLV",
    "UNH": "XLV",
    "PFE": "XLV",
    "ABBV": "XLV",
    # Retail / Consumer Discretionary
    "AMZN": "XLY",
    "TSLA": "XLY",
    "HD": "XLY",
    "MCD": "XLY",
    "NKE": "XLY",
    # Industrials
    "CAT": "XLI",
    "GE": "XLI",
    "HON": "XLI",
    "UNP": "XLI",
}


def get_sector_benchmark(symbol: str) -> str:
    """獲取標的所屬的行業板塊 ETF，預設回傳 SPY。"""
    return SECTOR_BENCHMARK_MAP.get(symbol.upper(), "SPY")


def calculate_relative_strength_index(
    df_stock: pd.DataFrame, df_benchmark: pd.DataFrame, n: int = 20
) -> float:
    """
    計算 Ticker 相對於 Benchmark ETF 在過去 n 天的相對強度 (Relative Strength Index)。
    RS = (Price_Ticker(t) / Price_Ticker(t-n)) / (Price_Benchmark(t) / Price_Benchmark(t-n))
    """
    try:
        if len(df_stock) < n + 1 or len(df_benchmark) < n + 1:
            return 1.0

        stock_t = float(df_stock["Close"].iloc[-1])
        stock_t_n = float(df_stock["Close"].iloc[-(n + 1)])

        bench_t = float(df_benchmark["Close"].iloc[-1])
        bench_t_n = float(df_benchmark["Close"].iloc[-(n + 1)])

        if stock_t_n <= 0 or bench_t_n <= 0 or bench_t <= 0:
            return 1.0

        rs = (stock_t / stock_t_n) / (bench_t / bench_t_n)
        return round(rs, 4)
    except Exception as e:
        logger.error(f"RS 計算失敗: {e}")
        return 1.0
