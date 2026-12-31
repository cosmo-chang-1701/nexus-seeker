"""
option_guidance.py — 期權策略指引與可執行期權合約計畫。

從 intraday_pipeline.py 分離，包含：
  - _watchlist_event_risk_multiplier（事件風險乘數）
  - derive_watchlist_option_guidance（策略文字描述）
  - _estimate_watchlist_contract_count（口數估算）
  - build_watchlist_option_plan（完整期權計畫建構）
"""

from datetime import datetime
import logging
from typing import Any, Mapping, Optional

from models.schemas import (
    EnhancedWatchlistMetrics,
    WatchlistEventContext,
    WatchlistLegAction,
    WatchlistOptionLeg,
    WatchlistOptionPlan,
    WatchlistOptionType,
    WatchlistPremiumType,
    WatchlistTacticalPlan,
)
from market_analysis.signal_calculator import (
    _is_mock,
    _get_tactical_model,
    calculate_dynamic_trading_signals,
)

logger = logging.getLogger(__name__)

# IV Rank (%) 低於此值：禁止賣方收租；IV Rank／Percentile 高於高門檻：高位泡沫防禦。
_LOW_IVR_THRESHOLD = 15.0
_HIGH_IVR_THRESHOLD = 80.0


def _watchlist_event_risk_multiplier(
    event_context: WatchlistEventContext | None,
) -> float:
    if event_context is None:
        return 1.0
    multipliers = [1.0]
    if (
        event_context.earnings_tte_hours is not None
        and 0 < event_context.earnings_tte_hours <= 72.0
    ):
        multipliers.append(0.35)
    elif (
        event_context.earnings_tte_hours is not None
        and 0 < event_context.earnings_tte_hours <= 168.0
    ):
        multipliers.append(0.5)

    if (
        event_context.macro_tte_hours is not None
        and 0 < event_context.macro_tte_hours <= 24.0
    ):
        multipliers.append(0.5)
    elif (
        event_context.macro_tte_hours is not None
        and 0 < event_context.macro_tte_hours <= 48.0
    ):
        multipliers.append(0.67)

    return min(multipliers)


def derive_watchlist_option_guidance(
    metrics: EnhancedWatchlistMetrics,
    tactical: Mapping[str, Any] | WatchlistTacticalPlan,
    event_context: WatchlistEventContext | None = None,
    has_position: bool = False,
    suitable_buy_price: float | None = None,
    suitable_sell_price: float | None = None,
) -> str:
    if _is_mock(metrics) or _is_mock(tactical):
        return "Mock 策略指引：IV 穩定，適合賣方收租。"

    tactical_model = _get_tactical_model(tactical)

    # 文案與 SDDM 路由剛性同步：WAIT 狀態下禁止任何期權開倉建議
    if tactical_model.scenario == "wait" or "WAIT" in tactical_model.sddm_route.upper():
        return "價格仍在防守框架內，維持現貨 $1.00×$ 零槓桿死守，將雙手嚴格離開期權開倉鍵。"

    # Pre-market/degraded IV check: forbid all deterministic options strategies (e.g. Short Straddle/Iron Butterfly/selling premium)
    iv_source = getattr(metrics, "iv_source", "UNAVAILABLE")
    is_premarket = getattr(
        metrics, "is_premarket", False
    ) or "[盤前數據未更新]" in getattr(metrics, "option_skew_state", "")
    if iv_source in ["HV_PROXY", "UNAVAILABLE"] or is_premarket:
        return "⚠️ 盤前或波動率數據退化，為防範風險，嚴禁輸出任何確定性期權策略建議（如 Short Straddle / Iron Butterfly / 賣方收租）。請以現貨無槓桿死守為主。"

    # 金融常識約束模組 (Financial Sanity Guardrails)
    # Low IV Buyer's Edge: IV Rank < 15% 時強制封鎖賣方收租策略，避免 Vega 擴張風險
    iv_rank = float(getattr(metrics, "iv_rank", 0.0) or 0.0)
    iv_percentile = float(getattr(metrics, "iv_percentile", 0.0) or 0.0)

    if iv_rank > 0.0 and iv_rank < _LOW_IVR_THRESHOLD:
        return (
            f"IVR 處於絕對低位 ({iv_rank:.1f}%)，具備高盈虧比的買方建倉條件。"
            "建議僅以單腿買入看漲期權 (Long Call) 參與，"
            "避免 Vega 擴張風險。嚴禁部署任何賣方收租策略 (含 CSP)。"
        )

    # High IV Bubble Defense: IV Rank/Percentile > 80% 時禁止單腿買方策略
    if iv_rank > _HIGH_IVR_THRESHOLD or iv_percentile > _HIGH_IVR_THRESHOLD:
        iv_warning = (
            f"⚠️ IV 泡沫警告 (IV Rank: {iv_rank:.1f}% / IV Pctl: {iv_percentile:.1f}%)："
            f"當前隱含波動率已進入歷史高位泡沫區，波動率收縮 (IV Crush) 風險極高。"
            f"禁止觸發任何單腿買入 Put/Call 策略。"
        )
        if has_position:
            return (
                f"{iv_warning} "
                f"已持倉：建議以 Covered Call 高位收租，"
                f"嚴格執行 1.00x 純現貨無槓桿防守。"
            )
        else:
            return (
                f"{iv_warning} "
                f"未持倉：建議觀望等待 IV 回落。"
                f"禁止裸買任何單腿期權合約。"
            )

    # 確保取得適合 the 買賣點價位 (如未提供，則以默認資金參數在線計算)
    # scale_atr_to_15m=True 與 intraday_pipeline 的主路徑一致：自選標的的防洗盤
    # 緩衝是 15 分鐘尺度，日線 ATR 須除以 √26 (D-01)，否則後備路徑算出的
    # 買點會比主路徑低約 5 倍 ATR₁₅ₘ。
    if has_position and suitable_sell_price is None:
        sig = calculate_dynamic_trading_signals(
            metrics,
            tactical_model,
            has_position=True,
            capital=100000.0,
            risk_limit=15.0,
            scale_atr_to_15m=True,
        )
        suitable_sell_price = sig.get("suitable_sell_price", metrics.current_price)
    elif not has_position and suitable_buy_price is None:
        sig = calculate_dynamic_trading_signals(
            metrics,
            tactical_model,
            has_position=False,
            capital=100000.0,
            risk_limit=15.0,
            scale_atr_to_15m=True,
        )
        suitable_buy_price = sig.get("suitable_buy_price", metrics.current_price)

    # 1.00x pure equity cash-backed strategy option guidance
    if has_position:
        sell_val = (
            suitable_sell_price if not isinstance(suitable_sell_price, str) else 0.0
        )
        return (
            f"已持有現貨部位，建議於阻力位 ${float(sell_val or 0.0):.2f} "
            f"建立 Covered Call (拋補看漲選擇權) 進行鎖利收租，並嚴格執行 1.00x 純現貨無槓桿防守。"
        )
    else:
        if isinstance(suitable_buy_price, str):
            return f"⚠️ {suitable_buy_price}"
        return (
            f"目前未持倉，建議於安全買點 ${float(suitable_buy_price or 0.0):.2f} "
            f"建立 Cash-Secured Put (現金擔保賣出賣權) 進行建倉收租，嚴禁任何單邊買入或價差期權策略。"
        )


def is_spread_illiquid(bid: float, ask: float, threshold: float = 0.15) -> bool:
    """Bid-Ask 點差流動性閘門：Spread Ratio = (Ask - Bid) / Mid，超過 threshold 判定為不流動。"""
    if bid <= 0.0 or ask <= bid:
        return False
    spread_ratio = (ask - bid) / ((ask + bid) / 2)
    return spread_ratio > threshold


def _estimate_watchlist_contract_count(
    *,
    premium_type: str,
    estimated_net_premium: float,
    short_strike: float,
    capital: float,
    risk_limit: float,
    risk_budget_multiplier: float = 1.0,
) -> tuple[int, float]:
    """估算建議口數與風險配額。

    原本另有一個 `width` 參數用於價差結構的最大風險計算，但唯一呼叫端
    (`build_watchlist_option_plan`) 只路由單腿結構、width 恆為 0.0，該分支從未
    執行過；隨價差對沖腿一併移除。
    """
    base_budget = max(capital * min(max(risk_limit, 1.0), 15.0) / 100.0 * 0.1, 500.0)
    base_budget *= max(min(risk_budget_multiplier, 1.0), 0.2)

    if premium_type == "debit":
        risk_per_contract = max(estimated_net_premium * 100.0, 1.0)
    else:
        risk_per_contract = max((short_strike - estimated_net_premium) * 100.0, 1.0)

    suggested = max(1, min(int(base_budget // risk_per_contract) or 1, 3))
    return suggested, round(risk_per_contract * suggested, 2)


async def build_watchlist_option_plan(
    metrics: EnhancedWatchlistMetrics,
    tactical: Mapping[str, Any] | WatchlistTacticalPlan,
    *,
    capital: float,
    risk_limit: float,
    event_context: WatchlistEventContext | None = None,
    has_position: bool = False,
) -> Optional[WatchlistOptionPlan]:
    from market_analysis.strategy import find_best_contract
    from market_analysis.strategy.indicators import SHORT_OPTION_MIN_ENTRY_DTE

    if _is_mock(metrics) or _is_mock(tactical):
        return None

    tactical_model = _get_tactical_model(tactical)

    # SDDM 文案剛性同步：WAIT 狀態下不輸出任何可執行期權合約
    if tactical_model.scenario == "wait" or "WAIT" in tactical_model.sddm_route.upper():
        return None

    # Pre-market/degraded IV check: forbid all deterministic options strategies (e.g. Short Straddle/Iron Butterfly/selling premium)
    iv_source = getattr(metrics, "iv_source", "UNAVAILABLE")
    is_premarket = getattr(
        metrics, "is_premarket", False
    ) or "[盤前數據未更新]" in getattr(metrics, "option_skew_state", "")
    if iv_source in ["HV_PROXY", "UNAVAILABLE"] or is_premarket:
        return None

    stock_action = derive_watchlist_option_guidance(
        metrics, tactical_model, event_context=event_context, has_position=has_position
    )

    iv_rank_raw = float(getattr(metrics, "iv_rank", 0.0) or 0.0)
    iv_percentile = float(getattr(metrics, "iv_percentile", 0.0) or 0.0)

    # Low IVR block: IVR < 15% 時禁止路由任何賣方收租合約 (CSP / Credit Spread)
    # 此時應使用買方策略 (單腿 Long Call)，但此函式不負責買方選約。
    if iv_rank_raw > 0.0 and iv_rank_raw < _LOW_IVR_THRESHOLD:
        return None

    # 未持股且 IV 高位泡沫：stock_action 已寫「觀望」，計畫必須一致為 0 口 WAIT，
    # 不得改以曝險更高的裸賣／CSP 取代。
    if not has_position and (
        iv_rank_raw > _HIGH_IVR_THRESHOLD or iv_percentile > _HIGH_IVR_THRESHOLD
    ):
        wait_reason = (
            f"⚠️ IV 高位泡沫 (IV Rank: {iv_rank_raw:.1f}% / IV Pctl: {iv_percentile:.1f}%)："
            "未持股建議觀望等待 IV 回落，本輪不輸出可執行合約。"
        )
        if event_context is not None and event_context.risk_mode != "normal":
            wait_reason = f"{wait_reason} {event_context.summary}"
        return WatchlistOptionPlan(
            strategy_name="WAIT (IV 高位泡沫，未持股觀望)",
            premium_type="credit",
            estimated_net_premium=0.0,
            suggested_contracts=0,
            max_risk_amount=0.0,
            rationale=wait_reason,
            stock_action=stock_action,
            legs=[],
        )

    iv_bubble = iv_percentile > 90.0

    # 本函式目前只路由兩種單腿信用結構（Covered Call / Cash-Secured Put），
    # 因此 premium_type 恆為 "credit"、legs 恆為 1 腿。過去這裡另外維護了
    # hedge_leg / cover_direction / width / chain_opt_type 與一段
    # `if "Spread" in strategy_name`
    # 的價差對沖腿選取，但 strategy_name 永遠不含 "Spread"，整段從未執行過；
    # 一併移除的還有 `iv_bubble and premium_type == "debit"` 的買方封鎖。
    # 若日後要恢復價差路由，應連同 strategy_name 的產生邏輯一起設計，而不是
    # 留著一段永遠碰不到的分支讓讀者誤以為它會生效。
    strategy_name: str | None = None
    premium_type: WatchlistPremiumType | None = None
    primary_leg: dict[str, float | str] | None = None
    primary_action: WatchlistLegAction = "BUY"
    leg_opt_type: WatchlistOptionType = "PUT"

    event_lock = event_context is not None and event_context.risk_mode == "event-lock"

    if has_position:
        strategy_name = "Covered Call (拋補看漲期權 / 高位收租)"
        premium_type = "credit"
        leg_opt_type = "CALL"
        primary_leg = await find_best_contract(
            metrics.symbol, "STO_CALL", 0.20, SHORT_OPTION_MIN_ENTRY_DTE, 45
        )
        primary_action = "SELL"
    else:
        strategy_name = "Cash-Secured Put"
        premium_type = "credit"
        leg_opt_type = "PUT"
        primary_leg = await find_best_contract(metrics.symbol, "STO_PUT", -0.20, 30, 45)
        primary_action = "SELL"

    if primary_leg is None or strategy_name is None or premium_type is None:
        return None

    expiry_str = str(primary_leg.get("expiry", ""))
    is_opex = False
    if expiry_str:
        try:
            exp_dt = datetime.strptime(expiry_str, "%Y-%m-%d").date()
            if exp_dt.weekday() == 4 and 15 <= exp_dt.day <= 21:
                is_opex = True
        except Exception:
            pass

    # Earnings Jump Risk 跨期防護 (ISSUE-1.6)：
    # 若合約到期日跨越已知即將公布的財報日，賣方收租暴露於巨大跳空缺口與 IV Crush，
    # 強制阻斷裸賣方推薦並轉為嚴格 WAIT 計畫。
    crosses_earnings = False
    if event_context is not None and event_context.earnings_date and expiry_str:
        try:
            earn_dt = datetime.strptime(event_context.earnings_date, "%Y-%m-%d").date()
            exp_dt = datetime.strptime(expiry_str, "%Y-%m-%d").date()
            if exp_dt >= earn_dt and (
                event_context.earnings_tte_hours is None
                or event_context.earnings_tte_hours > 0
            ):
                crosses_earnings = True
        except Exception:
            pass

    if (
        not event_lock
        and crosses_earnings
        and premium_type == "credit"
        and event_context is not None
    ):
        jump_reason = (
            f"🛑 【Earnings Jump Risk 財報跳空風控】：候選合約到期日 ({expiry_str}) 跨越財報公布日 "
            f"({event_context.earnings_date})，賣方收租暴露於巨大跳空與 IV 不對稱風險，期權計畫轉為嚴格 WAIT 狀態。"
            f" {event_context.summary}"
        )
        return WatchlistOptionPlan(
            strategy_name=f"WAIT ({strategy_name} 跨越財報日，防範跳空風險)",
            premium_type="credit",
            estimated_net_premium=0.0,
            suggested_contracts=0,
            max_risk_amount=0.0,
            rationale=jump_reason,
            stock_action=f"⚠️ 合約跨越財報日 ({event_context.earnings_date})，禁開賣方收租合約。",
            legs=[],
            is_opex=is_opex,
            crosses_earnings=True,
        )

    # Option pricing and liquidity verification (Guideline Four)
    # Formula: OTM Call Premium << |Strike - Spot|
    # Also verify contradictions where IV Rank is 0.0% but OTM Call Premium is extremely expensive
    strike_val = float(primary_leg.get("strike", 0.0))
    mid_val = float(primary_leg.get("mid", 0.0))
    is_call_leg = leg_opt_type == "CALL"
    is_otm_leg = (is_call_leg and strike_val >= metrics.current_price) or (
        not is_call_leg and strike_val <= metrics.current_price
    )

    is_illiquid = False
    if is_otm_leg:
        distance_val = abs(strike_val - metrics.current_price)
        if (
            distance_val > 0.0
            and mid_val >= distance_val * 0.7
            and metrics.iv_rank == 0.0
        ):
            is_illiquid = True

    bid_val = float(primary_leg.get("bid", 0.0))
    ask_val = float(primary_leg.get("ask", 0.0))
    if is_spread_illiquid(bid_val, ask_val):
        is_illiquid = True

    if is_illiquid:
        return WatchlistOptionPlan(
            strategy_name="WAIT (期權鏈流動性不足，點差過大，拒絕路由)",
            premium_type="credit",
            estimated_net_premium=0.0,
            suggested_contracts=0,
            max_risk_amount=0.0,
            rationale="⚠️ 【期權鏈流動性不足，點差過大，拒絕路由】",
            stock_action="⚠️ 【期權鏈流動性不足，點差過大，拒絕路由】",
            legs=[],
            is_opex=is_opex,
            crosses_earnings=crosses_earnings,
        )

    legs = [
        WatchlistOptionLeg(
            action=primary_action,
            opt_type=leg_opt_type,
            strike=float(primary_leg["strike"]),
            expiry=str(primary_leg["expiry"]),
            mid_price=float(primary_leg["mid"]),
        )
    ]

    estimated_net_premium = float(primary_leg["mid"])

    suggested_contracts, max_risk_amount = _estimate_watchlist_contract_count(
        premium_type=premium_type,
        estimated_net_premium=estimated_net_premium,
        short_strike=float(primary_leg["strike"]),
        capital=capital,
        risk_limit=risk_limit,
        risk_budget_multiplier=_watchlist_event_risk_multiplier(event_context),
    )

    # Macro 高衝擊事件倒數：剛性縮口數，避免事件前過度曝險
    if (
        event_context is not None
        and event_context.macro_tte_hours is not None
        and 0 < event_context.macro_tte_hours <= 24.0
    ):
        suggested_contracts = min(int(suggested_contracts), 1)

    # iv_rank / option_skew 皆為 Optional：calculate_skew() 在無歷史樣本時會回傳
    # skew=None，直接進 f-string 會拋 TypeError 並讓整則心跳靜默消失。
    iv_rank_text = f"{metrics.iv_rank:.1f}%" if metrics.iv_rank is not None else "--"
    skew_text = (
        f"{metrics.option_skew:+.2f}%" if metrics.option_skew is not None else "--"
    )
    rationale = (
        f"依據 {strategy_name} 路由，結合 IV Rank {iv_rank_text}、"
        f"Skew {skew_text} 與當前技術位階自動選約。"
    )
    if is_opex:
        rationale = f"🏛️ 【月度 OPEX 結算日】：合約到期日 {expiry_str} 為月度期權結算日，請注意盤中結算波動放大。\n{rationale}"

    if event_context is not None and event_context.risk_mode != "normal":
        rationale = f"{rationale} {event_context.summary}"

    if iv_bubble:
        rationale = (
            "🚨 當前隱含波動率已高度泡沫化，強烈預警造市商波動率扼殺 (IV Crush) 陷阱，全面關閉買方路由。 "
            + rationale
        )
    # 財報 72 小時內 (event-lock) 一律不輸出信用（賣方）結構——event_context 的
    # 文案本身就寫明「禁做賣方、僅保留單腿保護性 Put」。
    # 過去這裡比對的是 `"Credit" in strategy_name`，但 strategy_name 只會是
    # "Covered Call (拋補看漲期權 / 高位收租)" 或 "Cash-Secured Put"，永遠不含
    # "Credit"，導致這道風控從未生效、財報前仍會建議裸賣 CSP。改判 premium_type。
    #
    # 回傳一個 0 口的 WAIT 計畫而非 None：讓使用者看得到「為什麼這三天沒有可執行
    # 合約」，而不是期權區塊無聲消失。本函式目前只路由賣方結構，沒有可替代的
    # 買方選約邏輯，因此這裡不嘗試自行降級成其他結構。
    if event_lock and premium_type == "credit":
        lock_reason = (
            f"⛔ 財報事件鎖定 (event-lock)：{metrics.symbol} 距財報 72 小時內，"
            f"依風控規則禁做賣方結構（{strategy_name}），本輪不輸出可執行合約。"
        )
        if event_context is not None:
            lock_reason = f"{lock_reason} {event_context.summary}"
        return WatchlistOptionPlan(
            strategy_name="WAIT (財報事件鎖定，禁做賣方)",
            premium_type="credit",
            estimated_net_premium=0.0,
            suggested_contracts=0,
            max_risk_amount=0.0,
            rationale=lock_reason,
            stock_action=stock_action,
            legs=[],
            is_opex=is_opex,
            crosses_earnings=crosses_earnings,
        )
    return WatchlistOptionPlan(
        strategy_name=strategy_name,
        premium_type=premium_type,
        estimated_net_premium=round(estimated_net_premium, 4),
        suggested_contracts=suggested_contracts,
        max_risk_amount=max_risk_amount,
        rationale=rationale,
        stock_action=stock_action,
        legs=legs,
        is_opex=is_opex,
        crosses_earnings=crosses_earnings,
    )
