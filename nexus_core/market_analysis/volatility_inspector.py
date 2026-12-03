from typing import Any
import logging
import asyncio
import pandas as pd
import numpy as np
from datetime import datetime
from typing import Dict, Optional, List

from services import market_data_service
from .psq_engine import analyze_psq
from .strategy import evaluate_ema_trend
from market_analysis.greeks import calculate_greeks
from market_analysis.sentiment import SentimentEngine
from market_time import ny_tz
from database.user_settings import get_full_user_context

logger = logging.getLogger(__name__)


class VolatilityInspector:
    """
    IV Opportunity Detection Agent (Volatility Strategist).
    Mission: Identify "Cheap Volatility" in the watchlist.
    """

    def __init__(self, bot: Any = None):
        self.bot = bot

    async def run_scan(self, symbols: List[str], user_id: int) -> List[Dict[str, Any]]:
        """執行波動率優勢掃描"""
        results = []
        # 使用 to_thread 因為 get_full_user_context 是同步資料庫讀取
        user_ctx = await asyncio.to_thread(get_full_user_context, user_id)

        for sym in symbols:
            try:
                report = await self.inspect_symbol(sym, user_ctx)
                if report and (
                    report.get("is_opportunity") or report.get("is_high_risk_vol")
                ):
                    results.append(report)
            except Exception as e:
                logger.error(f"IV 掃描標的 {sym} 失敗: {e}")
            await asyncio.sleep(0.5)
        return results

    async def inspect_symbol(
        self, symbol: str, user_ctx: Any
    ) -> Optional[Dict[str, Any]]:
        """分析單一標的是否具備波動率優勢或高風險事件"""

        # 1. 獲取歷史數據 (252天) 用於 HV 與 IVP
        df = await market_data_service.get_history_df(symbol, period="1y")
        if df.empty or len(df) < 252:
            return None

        # 2. 計算 20天 HV 序列（僅供 HV20 呈現與 IV < HV 比較，不參與 IV Rank）
        df["Log_Ret"] = np.log(df["Close"] / df["Close"].shift(1))
        # 滾動 HV (20天窗口)
        df["HV_20"] = df["Log_Ret"].rolling(window=20).std() * np.sqrt(252)
        hv_current = df["HV_20"].iloc[-1]

        if pd.isna(hv_current):
            return None

        # 3. 正典 IV / IV Rank（SentimentEngine，30 分鐘快取）。
        #    IV Rank 未知（樣本 < 60／盤前／退化）或非 LIVE_IV 來源時 fail-closed，
        #    在昂貴的 EMA / GEX / 到期日呼叫之前提早返回。
        m = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)
        if (
            m is None
            or m.iv_rank is None
            or m.current_iv is None
            or m.current_iv <= 0
            or m.iv_source != "LIVE_IV"
        ):
            return None
        ivr = float(m.iv_rank)
        iv_current = float(m.current_iv)
        if m.hv_20 is not None:
            hv_current = float(m.hv_20)

        price = (
            float(m.reference_spot_price)
            if m.reference_spot_price and m.reference_spot_price > 0
            else float(df["Close"].iloc[-1])
        )

        # 5. 財報事件與 IV Crush 偵測
        from services.calendar_service import calendar_service

        try:
            earnings_info = await calendar_service.get_symbol_earnings(
                symbol, raise_on_error=True
            )
        except Exception as err:
            logger.warning(
                f"[{symbol}] 財報日查詢失敗，波動率偵測保守略過 (fail-closed): {err}"
            )
            return None
        tte_hours = earnings_info.tte_hours if earnings_info else 9999.0

        # IV Crush 警示僅限「尚未公布且 24 小時內」的財報（已公布者 tte 為負值）
        is_high_risk_vol = bool(
            ivr > 80.0
            and earnings_info is not None
            and earnings_info.is_imminent
            and not earnings_info.is_released
        )

        # 6. Momentum Alignment (EMA / PSQ)
        ema_eval = await evaluate_ema_trend(symbol, price)
        psq_res = analyze_psq(df)

        has_momentum = (ema_eval["trend"] == "BULLISH_STRONG") or (
            psq_res and psq_res.signal_direction == "Long"
        )

        # 7. 判定是否為機會
        # 機會定義：IVP < 25% 且 IV < HV 且具備趨勢動能
        iv_p = ivr
        is_opportunity = iv_p < 25.0 and iv_current < hv_current and has_momentum

        if not is_opportunity and not is_high_risk_vol:
            return None

        # 建議策略（高風險事件優先，其次財報在即的價差，最後單邊 Call）
        days_to_earnings = tte_hours / 24.0
        if is_high_risk_vol:
            strategy = "風險中性 (Risk Neutral / Defensive)"
            trigger_logic = f"⚠️ **高風險波動率事件**：IV Rank ({ivr:.1f}%) 極高且財報將於 {tte_hours:.1f} 小時內發布。建議進入防禦模式，嚴防 IV Crush 導致的權利金暴跌。"
        elif 0 <= days_to_earnings <= 7:
            strategy = "牛市價差 (Bull Call Spread)"
            trigger_logic = f"IV 處於歷史極低位且具備看漲動能，但因財報在即 ({days_to_earnings:.1f}天內)，建議使用價差以規避潛在的 IV Crush 並降低成本。"
        else:
            strategy = "單邊 Call (BTO)"
            trigger_logic = "IV 處於歷史極低位且低於歷史波動率 (IV < HV)，同時價格呈現看漲突破，適合利用廉價權利金建立槓桿部位。"

        # 8. Runway Impact (NRO)
        # 30DTE ATM Call 每口（100 股）每日 Theta 損耗（正值幅度）
        theta_per_share = calculate_greeks(
            "call", price, price, 30 / 365, iv_current, 0.0
        )["theta"]
        daily_theta = abs(theta_per_share) * 100.0
        runway_impact_days = 0
        if user_ctx.cash_reserve > 0 and user_ctx.monthly_expense > 0:
            daily_burn = user_ctx.monthly_expense / 30.0
            runway_impact_days = (daily_theta / daily_burn) if daily_burn > 0 else 0

        # 9. 動態停損 (套用四大實戰防守法則)
        atr_14 = 0.0
        try:
            import pandas_ta as ta

            atr_series = ta.atr(df["High"], df["Low"], df["Close"], length=14)
            if atr_series is not None and not atr_series.empty:
                atr_14 = float(atr_series.iloc[-1])
        except Exception:
            pass

        from .volume_profile import calculate_volume_profile_from_df

        vp_data = calculate_volume_profile_from_df(df, days=20, is_hourly=False)
        hvn = (vp_data or {}).get("hvn", 0.0)
        lvn = (vp_data or {}).get("lvn", 0.0)

        from market_analysis.index_microstructure import fetch_symbol_gex_metrics

        gex_data = await fetch_symbol_gex_metrics(symbol)
        put_wall = float(
            gex_data.get("put_wall", 0.0) if isinstance(gex_data, dict) else 0.0
        )

        dte = 99
        try:
            exp = await market_data_service.get_all_option_expiries(symbol)
            if exp:
                today_dt = datetime.now(ny_tz).date()
                for e in exp:
                    try:
                        diff = (datetime.strptime(e, "%Y-%m-%d").date() - today_dt).days
                        if diff >= 0:
                            dte = diff if dte == 99 else min(dte, diff)
                    except ValueError:
                        pass
        except Exception:
            pass

        base_stop_loss = (put_wall - 1.5 * atr_14) if put_wall > 0 else (price * 0.95)
        if lvn > 0 and abs(base_stop_loss - lvn) / lvn <= 0.015:
            defensive_wall = (
                min(hvn, put_wall) if (hvn > 0 and put_wall > 0) else max(hvn, put_wall)
            )
            if defensive_wall > 0 and defensive_wall < lvn:
                base_stop_loss = defensive_wall - 1.5 * atr_14
            else:
                base_stop_loss = base_stop_loss * 0.985
        if dte <= 1:
            base_stop_loss = base_stop_loss - 1.5 * atr_14

        final_stop_loss = round(base_stop_loss, 2)

        return {
            "symbol": symbol,
            "price": price,
            "iv_current": round(iv_current * 100, 1),
            "hv_current": round(hv_current * 100, 1),
            "iv_rank": round(ivr, 1),
            "iv_source": m.iv_source,
            "iv_history_count": m.iv_history_count,
            "is_opportunity": is_opportunity,
            "is_high_risk_vol": is_high_risk_vol,
            "tte_hours": tte_hours,
            "strategy": strategy,
            "trigger_logic": trigger_logic,
            "trend": ema_eval["trend"],
            "psq_signal": psq_res.signal_direction if psq_res else "None",
            "runway_impact": round(runway_impact_days, 1),
            # Compatibility keys for create_volatility_embed
            "iv": round(iv_current * 100, 1),
            "iv_p": round(ivr, 1),
            "hv": round(hv_current * 100, 1),
            "status": "高風險事件"
            if is_high_risk_vol
            else ("波動率極低" if is_opportunity else "波動率正常"),
            "days_to_earnings": round(days_to_earnings, 1),
            "stop_loss": final_stop_loss,
            "daily_theta": round(daily_theta, 2),
        }
