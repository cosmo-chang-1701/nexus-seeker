from datetime import datetime
from typing import Any, Dict, List

import market_time

from ._shared import format_cash_impact
from .constants import (
    _COVERED_CALL_FULL_CLOSE_DECAY_PCT,
    _COVERED_CALL_FULL_CLOSE_EPS,
    _COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT,
    _COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT,
    _COVERED_CALL_PROFIT_LOCK_PARTIAL_RATIO,
    _HOLDING_DTE_FORCED_SETTLEMENT_THRESHOLD,
)
from .models import RolloverInstruction, RolloverScenario
from .structural_signals import evaluate_option_dte_tier


class _CoveredCallProfitLockMixin:
    """賣方期權權利金衰減停利 (Short Option Premium Decay Profit-Lock)。

    支援空頭 CALL (Covered Call) 與空頭 PUT (Cash-Secured Put, CSP)。
    CALL：衰減 >= 50% 即 100% 全額平倉；PUT：>= 80% 全額、>= 50% 局部 50%。
    與 Scenario 2/3/5 的機會成本/再平衡/核心部署完全獨立，只回答「既有空頭
    期權部位是否該提前 BTC 回補了結」這一個問題，不涉及任何轉倉/開倉決策，
    因此不參與 already_flagged_symbols 排除邏輯。

    呼叫端 (cogs/trading/portfolio_monitor.py) 需預先透過既有
    market_analysis.portfolio.get_option_chain_mid_iv() 批次抓取每筆部位的
    current_premium 併入 short_positions 各筆 dict 再傳入（比照既有
    long_option_trades 的 Semaphore(3) 批次抓取模式，避免序列化 I/O）；本函式
    本身純運算、零額外網路請求。
    """

    async def evaluate_short_option_profit_lock(
        self,
        user_id: int,
        short_positions: List[Dict[str, Any]],
    ) -> List[RolloverInstruction]:
        del user_id  # 目前判斷邏輯不依賴，保留供未來個人化門檻擴充
        instructions: List[RolloverInstruction] = []

        for pos in short_positions:
            symbol = str(pos.get("symbol", "")).upper()
            entry_premium = float(pos.get("entry_price", 0.0) or 0.0)
            if entry_premium <= 0:
                continue  # fail-safe：無有效原始權利金，無法計算衰減幅度

            expiry = str(pos.get("expiry", ""))
            try:
                exp_dt = datetime.strptime(expiry, "%Y-%m-%d").date()
                dte = market_time.days_to_expiry_et(exp_dt)
            except (ValueError, TypeError):
                continue  # fail-safe：到期日無法解析，安全起見不產生指令

            def _parse_strike(val: Any) -> float:
                if val is None:
                    return 0.0
                if isinstance(val, (int, float)):
                    return float(val)
                try:
                    clean = str(val).replace("$", "").strip()
                    return float(clean) if clean else 0.0
                except (ValueError, TypeError):
                    return 0.0

            strike = pos.get("strike")
            strike_float = _parse_strike(strike)
            quantity = float(pos.get("quantity", 0.0) or 0.0)
            current_premium = float(pos.get("current_premium", 0.0) or 0.0)
            decay_pct = (
                (entry_premium - current_premium) / entry_premium
                if current_premium > 0
                else 0.0
            )

            opt_type = str(pos.get("opt_type", "CALL")).upper()
            is_csp = opt_type == "PUT"
            strategy_label = "Cash-Secured Put (CSP)" if is_csp else "Covered Call"

            dte_tier = evaluate_option_dte_tier(dte, "MANAGE_EXISTING")
            if dte_tier == "EXPIRATION_SETTLEMENT_ALERT":
                # 末日結算保護：無論權利金衰減幅度或報價是否可得，一律強制
                # 100% BTC 回補，與變更一的結算保護邏輯一致。
                btc_ratio = 1.0
                premium_desc = (
                    f"現價權利金 ${current_premium:.2f}（衰減 {decay_pct:.0%}）"
                    if current_premium > 0
                    else "現價權利金報價暫缺"
                )
                margin_released = (
                    strike_float * 100.0 * abs(quantity) * btc_ratio if is_csp else 0.0
                )
                margin_note = (
                    f"，預估釋放現金擔保金 ${margin_released:,.2f}" if is_csp else ""
                )
                reason = (
                    f"🆘 **末日結算保護 ({strategy_label} Forced Settlement)**\n"
                    f"{symbol} {strategy_label} DTE={dte}"
                    f"（<= {_HOLDING_DTE_FORCED_SETTLEMENT_THRESHOLD}），"
                    f"無論權利金衰減幅度，強制 100% BTC 回補了結{margin_note}。{premium_desc}"
                )
            elif current_premium <= 0:
                continue  # fail-safe：報價缺失，不猜測衰減幅度
            elif not is_csp:
                # Covered Call：50% 硬性全額平倉；未達門檻（含 NaN）不產生指令。
                if not (
                    decay_pct
                    >= _COVERED_CALL_FULL_CLOSE_DECAY_PCT - _COVERED_CALL_FULL_CLOSE_EPS
                ):
                    continue
                btc_ratio = 1.0
                reason = (
                    f"💡 **Covered Call 權利金衰減停利（50% 硬性全額平倉）**\n"
                    f"{symbol} 原始權利金 ${entry_premium:.2f} → 現價權利金 "
                    f"${current_premium:.2f}，衰減 {decay_pct:.1%}（達 50% 硬性平倉門檻），"
                    f"建議 100% BTC 全額回補，嚴禁 Roll Down 凹單。"
                )
            elif decay_pct >= _COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT:
                btc_ratio = 1.0
                margin_released = strike_float * 100.0 * abs(quantity) * btc_ratio
                margin_note = f"並釋放現金擔保金 ${margin_released:,.2f}"
                reason = (
                    f"💡 **{strategy_label} 權利金衰減停利 (全額)**\n"
                    f"{symbol} 原始權利金 ${entry_premium:.2f} → 現價權利金 "
                    f"${current_premium:.2f}，衰減 {decay_pct:.0%} "
                    f"(達 {_COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT:.0%} 全額門檻)，"
                    f"時間價值收租已完成，建議全額 BTC 回補{margin_note}。"
                )
            elif decay_pct >= _COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT:
                btc_ratio = _COVERED_CALL_PROFIT_LOCK_PARTIAL_RATIO
                margin_released = strike_float * 100.0 * abs(quantity) * btc_ratio
                margin_note = f"，預估釋放現金擔保金 ${margin_released:,.2f}"
                reason = (
                    f"💡 **{strategy_label} 權利金衰減停利 (局部)**\n"
                    f"{symbol} 原始權利金 ${entry_premium:.2f} → 現價權利金 "
                    f"${current_premium:.2f}，衰減 {decay_pct:.0%} "
                    f"(達 {_COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT:.0%} 局部門檻)，"
                    f"建議 BTC 回補 {btc_ratio:.0%} 部位局部鎖定收益{margin_note}。"
                )
            else:
                continue  # 未達任何衰減門檻，不產生指令

            cash_impact = format_cash_impact(
                abs(quantity) * btc_ratio * current_premium * 100
            )
            margin_released_val = (
                strike_float * 100.0 * abs(quantity) * btc_ratio if is_csp else 0.0
            )

            instructions.append(
                {
                    "symbol": symbol,
                    "action": "LIQUIDATE" if btc_ratio >= 1.0 else "REDUCE",
                    "sell_ratio": btc_ratio,
                    "target_core": symbol,
                    "reason": reason,
                    "suggested_strategy": f"{btc_ratio:.0%} BTC (Buy To Close)",
                    "sell_action": "BTC",
                    "scenario": RolloverScenario.COVERED_CALL_PROFIT_LOCK.value,
                    "is_manual_override_required": False,
                    "cash_impact": cash_impact,
                    "limit_price": current_premium if current_premium > 0 else None,
                    "extreme_stop_loss": None,
                    "is_extreme_tick_breach": False,
                    "extreme_breach_detail_block": None,
                    "instrument_type": "OPTIONS",
                    "strike": f"${strike_float:.2f}" if strike_float > 0 else "N/A",
                    "expiry": expiry or "N/A",
                    "is_covered_call_profit_lock": True,
                    "is_short_option_profit_lock": True,
                    "is_csp": is_csp,
                    "opt_type": opt_type,
                    "margin_released": margin_released_val,
                    "entry_premium": entry_premium,
                    "current_premium": current_premium,
                    "decay_pct": decay_pct,
                    "dte": dte,
                }
            )
        return instructions

    async def evaluate_covered_call_profit_lock(
        self,
        user_id: int,
        short_call_positions: List[Dict[str, Any]],
    ) -> List[RolloverInstruction]:
        """向後相容別名：轉呼叫 evaluate_short_option_profit_lock。"""
        return await self.evaluate_short_option_profit_lock(
            user_id, short_call_positions
        )
