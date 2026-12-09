from typing import Any
import logging
import asyncio
import numpy as np
from typing import Dict
from services import market_data_service
from database.user_settings import UserContext
import database
from datetime import datetime

logger = logging.getLogger(__name__)


def get_portfolio_exposure_status(
    u_ctx: UserContext, spy_price: float, delta_threshold: float = 50.0
) -> Dict[str, Any]:
    """
    計算投資組合整體的 SPY 等效 Beta-Weighted Delta 曝險與對沖指令。
    當曝險超過使用者定義的門檻 (預設 ±50 Delta) 時，生成具體行動建議。
    """
    total_delta = u_ctx.total_weighted_delta

    directive = "HOLD"
    instruction = "曝險處於安全區間內。"

    if total_delta > delta_threshold:
        directive = "REDUCE_EXPOSURE"
        # 賣出 SPY 現貨以對沖正 Delta 曝險
        shares_to_sell = total_delta
        instruction = f"建議：賣出 {abs(shares_to_sell):.1f} 股 SPY 以中和 Delta 曝險。"
    elif total_delta < -delta_threshold:
        directive = "INCREASE_EXPOSURE"
        # 買入 SPY 現貨以對沖負 Delta 曝險
        shares_to_buy = abs(total_delta)
        instruction = f"建議：買入 {abs(shares_to_buy):.1f} 股 SPY 以中和 Delta 曝險。"

    return {
        "total_beta_delta": round(total_delta, 2),
        "directive": directive,
        "instruction": instruction,
        "threshold": delta_threshold,
    }


def calculate_hedge_requirement(
    total_weighted_delta: float, spy_price: float, target_delta: float = 0.0
) -> dict:
    delta_gap = target_delta - total_weighted_delta
    spy_options_qty = round(delta_gap / (0.50 * 100))
    return {
        "delta_gap": round(delta_gap, 2),
        "spy_shares": round(delta_gap),
        "spy_options_qty": abs(spy_options_qty),
        "option_action": "BTO PUT" if delta_gap < 0 else "BTO CALL",
    }


async def get_market_regime_target(
    spy_price: float, user_capital: float
) -> tuple[float, str]:
    """系統自行判斷：當前市場環境下的理想 Beta-weighted Delta 目標。"""
    sma_200 = await market_data_service.get_sma(symbol="SPY", window=200)
    vix_quote = await market_data_service.get_quote("^VIX")
    vix_c = vix_quote.get("c") if vix_quote else None
    vix_price = float(vix_c) if vix_c is not None else 20.0

    if spy_price > (sma_200 or 0) and vix_price < 25:
        target_delta = user_capital * 0.002
        regime_desc = "Bull Market (SMA200 Up)"
    elif spy_price < (sma_200 or 9999) or vix_price > 35:
        # 空頭/崩盤警戒：目標為 0（完全中性），而非負值。
        #
        # ⚠️ 刻意不給負目標：本函式回傳的是「自主對沖引擎要把組合拉到哪裡」，
        #   它的職責是消除**非預期**的方向性曝險，不是代替使用者建立方向性
        #   觀點。若這裡給負目標，等於系統自己決定要做空。使用者的做空部位
        #   (SHORT_SIDE / Regime V) 是刻意建立的 alpha 曝險，其防守由
        #   anti_washout.py 的做空 SL/TP 矩陣負責，不歸對沖引擎管。
        target_delta = 0.0
        regime_desc = "Bear/Crash Warning (Defensive)"
    else:
        target_delta = user_capital * 0.0005
        regime_desc = "Sideways/Neutral"
    return target_delta, regime_desc


def calculate_autonomous_hedge(
    current_delta: float, target_delta: float, spy_price: float
) -> Any:
    delta_gap = target_delta - current_delta
    if abs(delta_gap) < 50:
        return None
    qty = round(abs(delta_gap) / 50)
    action = "BTO PUT" if delta_gap < 0 else "BTO CALL"
    return {"action": action, "quantity": qty}


def _sum_hedge_only_delta(u_ctx: UserContext) -> float:
    """僅加總標記為 HEDGE 的部位 Beta 加權 Delta。

    用來把「刻意做空的 alpha 曝險」與「為了中和多頭而掛上的對沖」區分開。
    兩者在 `total_weighted_delta` 裡是同一個負號，但語意完全相反：前者是
    使用者的論點，後者是保險。

    分類依據沿用 `analyze_hedge_performance` 既有的 `trade_category == "HEDGE"`
    慣例（於 `cogs/terminal/trades.py` 建倉時寫入）。

    任何資料缺失一律回傳 0.0（視為「沒有可解除的對沖」），fail-safe 方向是
    不發出解除建議——誤發的代價是平掉使用者的部位，遠高於漏發。
    """
    try:
        from database.portfolio import get_user_portfolio

        rows = get_user_portfolio(u_ctx.user_id)
    except Exception:
        return 0.0
    if not rows:
        return 0.0

    total = 0.0
    for row in rows:
        try:
            # get_user_portfolio 的 tuple 佈局：
            # (asset_id, symbol, opt_type, strike, expiry, entry_price,
            #  quantity, stock_cost, weighted_delta, theta, gamma, category)
            category = str(row[11] or "").upper()
            if category != "HEDGE":
                continue
            total += float(row[8] or 0.0)
        except (IndexError, TypeError, ValueError):
            continue
    return total


async def analyze_hedge_performance(
    user_id: int, *, include_virtual: bool = True, include_holdings: bool = False
) -> Dict[str, Any]:
    """分析投資組合的對沖有效性與績效歸因。

    預設（含模擬倉、不含現貨）維持既有行為；盤後報告以
    include_virtual=False, include_holdings=True 只歸因真實部位。
    報價缺失的項目計入 unpriced_count，不靜默當成 0；
    現貨成本缺失或 ≤0 者不計損益、delta 照計，計入 uncosted_count。
    """
    from database.portfolio import get_user_portfolio
    from database.virtual_trading import get_open_virtual_trades
    from market_analysis.portfolio import get_option_chain_mid_iv

    real_trades = await asyncio.to_thread(get_user_portfolio, user_id)
    virtual_trades = (
        await asyncio.to_thread(get_open_virtual_trades, user_id)
        if include_virtual
        else []
    )

    all_trades_normalized = []
    for t in real_trades:
        all_trades_normalized.append(
            {
                "symbol": t[1],
                "opt_type": t[2],
                "strike": t[3],
                "expiry": t[4],
                "entry_price": t[5],
                "quantity": t[6],
                "weighted_delta": t[8] if len(t) > 8 else 0.0,
                "trade_category": t[11] if len(t) > 11 else "SPECULATIVE",
            }
        )
    for t in virtual_trades:
        all_trades_normalized.append(
            {
                "symbol": t["symbol"],
                "opt_type": t["opt_type"],
                "strike": t["strike"],
                "expiry": t["expiry"],
                "entry_price": t["entry_price"],
                "quantity": t["quantity"],
                "weighted_delta": t.get("weighted_delta", 0.0),
                "trade_category": t.get("trade_category", "SPECULATIVE"),
            }
        )

    alpha_pnl, hedge_pnl, alpha_delta, hedge_delta = 0.0, 0.0, 0.0, 0.0
    unpriced_count = 0
    uncosted_count = 0

    for t in all_trades_normalized:
        current_price, _, _bid, _ask = await get_option_chain_mid_iv(
            t["symbol"],
            t["expiry"],
            t["strike"],
            t["opt_type"],
        )
        if not current_price > 0:
            unpriced_count += 1
        pnl = (
            (current_price - t["entry_price"]) * t["quantity"] * 100
            if current_price > 0
            else 0.0
        )
        delta = t["weighted_delta"]
        if t["trade_category"] == "HEDGE":
            hedge_pnl += pnl
            hedge_delta += delta
        else:
            alpha_pnl += pnl
            alpha_delta += delta

    if include_holdings:
        from database.holdings import get_user_holdings

        holdings = await asyncio.to_thread(get_user_holdings, user_id)
        for h in holdings:
            qty = h.get("quantity") or 0.0
            if qty == 0:
                continue
            try:
                quote = await market_data_service.get_quote(h["symbol"])
                price = float(quote["c"])
            except Exception as e:
                logger.warning(
                    f"[Hedging] 使用者 {user_id} 持股 {h['symbol']} 報價取得失敗，"
                    f"未計入損益: {e}"
                )
                price = 0.0
            if not price > 0:
                unpriced_count += 1
                continue
            alpha_delta += h.get("weighted_delta") or 0.0
            avg_cost = h.get("avg_cost") or 0.0
            if avg_cost > 0:
                alpha_pnl += (price - avg_cost) * qty
            else:
                uncosted_count += 1

    net_pnl = alpha_pnl + hedge_pnl
    hedge_ratio = abs(hedge_delta / alpha_delta) if alpha_delta != 0 else 0.0
    effectiveness = (
        max(0.0, min(1.0, 1.0 - (abs(net_pnl) / abs(alpha_pnl))))
        if abs(alpha_pnl) > 0
        else 0.0
    )

    return {
        "net_pnl": round(net_pnl, 2),
        "alpha_contribution": round(alpha_pnl, 2),
        "hedge_contribution": round(hedge_pnl, 2),
        "hedge_ratio": round(hedge_ratio, 4),
        "effectiveness": round(effectiveness, 4),
        "status": "OVER_HEDGED"
        if hedge_ratio > 1.1
        else "UNDER_HEDGED"
        if hedge_ratio < 0.8
        else "OPTIMAL",
        "unpriced_count": unpriced_count,
        "uncosted_count": uncosted_count,
        "scope": "real_and_virtual" if include_virtual else "real_positions_only",
    }


async def calculate_daily_effectiveness(user_id: int) -> Any:
    perf = await analyze_hedge_performance(user_id)
    u_ctx = await asyncio.to_thread(database.get_full_user_context, user_id)
    if getattr(u_ctx, "load_failed", False) is True:
        # 帳戶資料讀取失敗：dynamic_tau 為佔位值，不寫入對沖歷史。
        logger.warning(f"[Hedging] 使用者 {user_id} 帳戶資料讀取失敗，略過對沖歷史寫入")
        return perf
    await asyncio.to_thread(
        database.add_hedge_history,
        user_id=user_id,
        date=datetime.now().strftime("%Y-%m-%d"),
        alpha_pnl=perf["alpha_contribution"],
        hedge_pnl=perf["hedge_contribution"],
        effectiveness=perf["effectiveness"],
        tau_applied=u_ctx.dynamic_tau,
    )
    return perf


async def calculate_dynamic_tau(user_id: int, lookback_days: int = 7) -> float:
    history = await asyncio.to_thread(
        database.get_hedge_history, user_id, limit=lookback_days
    )
    if not history or len(history) < 3:
        return 1.0
    scores = [h["effectiveness"] for h in history]
    alpha_pnls = [h["alpha_pnl"] for h in history]
    hedge_pnls = [h["hedge_pnl"] for h in history]
    avg_effectiveness = np.average(scores, weights=np.linspace(0.5, 1.0, len(scores)))
    u_ctx = await asyncio.to_thread(database.get_full_user_context, user_id)
    if getattr(u_ctx, "load_failed", False) is True:
        # 不以佔位 tau 計算或寫回設定；呼叫端會捕捉並記錄。
        raise RuntimeError(f"使用者 {user_id} 帳戶資料讀取失敗，無法調整對沖係數")
    new_tau = u_ctx.dynamic_tau
    if avg_effectiveness < 0.5 and sum(alpha_pnls) > 0 and sum(hedge_pnls) < 0:
        new_tau -= 0.05
    elif sum(alpha_pnls) + sum(hedge_pnls) < 0 and avg_effectiveness < 0.7:
        new_tau += 0.10
    final_tau = float(np.clip(new_tau, 0.5, 1.5))
    if final_tau != u_ctx.dynamic_tau:
        await asyncio.to_thread(
            database.upsert_user_config, user_id, dynamic_tau=final_tau
        )
    return final_tau
