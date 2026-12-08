from dataclasses import dataclass
from typing import Tuple, Optional

from market_analysis.gex_wall_depth import thin_wall_threshold


def classify_putwall_gex(
    put_wall_gex: Optional[float], adv_dollar_20d: Optional[float]
) -> Optional[str]:
    """PutWall 真偽三分類（鏡像 /x）：淨 GEX < 0 助跌、< 薄牆門檻 紙牆、其餘 實牆；未知回傳 None。"""
    if put_wall_gex is None:
        return None
    if put_wall_gex < 0:
        return "助跌"
    if put_wall_gex < thin_wall_threshold(adv_dollar_20d):
        return "紙牆"
    return "實牆"


@dataclass
class RiskInsightsContext:
    symbol: str
    current_price: float
    put_wall: float
    net_gex_status: str  # "POSITIVE_GAMMA" 或 "NEGATIVE_GAMMA_ZONE"
    term_structure: float  # 期限結構近遠月比 (例如 > 1.05 為 Backwardation)
    uoa_institutional_short_call: bool  # 是否偵測到機構賣出 Call 壓制
    iv_rank: float
    max_pain_deviation_pct: float
    can_trade_spreads: bool
    cash_reserve_protection: bool
    expected_move_lower: Optional[float] = None
    expected_move_upper: Optional[float] = None
    sqz_mom: float = 0.0
    has_positive_gamma_support: bool = False
    cb_triggered: bool = False
    volume_pcr: Optional[float] = None
    skew_percentile: Optional[float] = None
    lvn_price: Optional[float] = None
    hvn_price: Optional[float] = None
    positive_gex_below: Optional[float] = None
    overhead_neg_gex_swamp: Optional[Tuple[float, float]] = None
    put_wall_gex: Optional[float] = None
    adv_dollar_20d: Optional[float] = None


class InsightsEngine:
    @staticmethod
    def generate_cro_insight(
        context: RiskInsightsContext,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        核心風控鐵律代碼邏輯：
        回傳 (dmp_label, status_label, suggestion_override)
        """
        # 預設行為
        dmp_label = None
        status_label = None
        suggestion = None

        FIXED_INCOME_WHITE_LIST = ["BOXX", "BIL", "SHV"]
        if context.symbol.upper() in FIXED_INCOME_WHITE_LIST:
            return "(避險資產)", "現金避險部位，風控豁免 🛡️", None

        # 案例 3：PutWall 真偽三分類（助跌區／薄弱紙牆）
        _pw_class = classify_putwall_gex(context.put_wall_gex, context.adv_dollar_20d)
        if _pw_class == "助跌" and context.put_wall > 0:
            dmp_label = "[⚠️ 助跌區]"
            status_label = "⚠️ PutWall 助跌區(淨GEX為負)"
        elif _pw_class == "紙牆" and context.put_wall > 0:
            dmp_label = "[⚠️ 薄弱紙牆]"
            status_label = "⚠️ 薄弱紙牆(無做市商深度)"

        # 案例 1：STX 結構性破位與 Volume PCR 殺盤背離閘道
        if (
            context.put_wall > 0
            and context.current_price < context.put_wall
            and context.volume_pcr is not None
            and context.volume_pcr >= 1.2
        ):
            return (
                "[🚨 破位順向殺盤]",
                f"🚨 破位順向殺盤 (PCR {context.volume_pcr:.2f})",
                "STOP_ALL_BUY",
            )

        # 案例 2：AMAT 跌穿 LVN 20日真空區且正 Gamma 枯竭
        if (
            context.lvn_price is not None
            and context.lvn_price > 0
            and context.current_price < context.lvn_price
            and context.current_price < context.put_wall
            and context.positive_gex_below is not None
            and context.positive_gex_below < 500_000.0
        ):
            return (
                "[🛑 跌穿LVN真空區]",
                "🛑 跌穿LVN真空區(正Gamma枯竭)",
                "STOP_ALL_BUY",
            )

        can_overwrite_dmp = (
            abs(context.max_pain_deviation_pct) > 0.10
        ) or context.cb_triggered
        is_near_max_pain = abs(context.max_pain_deviation_pct) <= 0.05

        # 底牆保衛 (Narrative Trap Override)：須先於多頭突破判斷執行
        if context.put_wall > 0 and context.current_price > 0:
            distance = (
                context.current_price - context.put_wall
            ) / context.current_price

            if distance <= 0.02 and context.net_gex_status == "NEGATIVE_GAMMA_ZONE":
                # 強制覆蓋所有磁吸回升標籤
                return (
                    "[底牆保衛 / 嚴防破位踩踏]",
                    "🛑 底牆保衛 / 嚴防破位踩踏",
                    "STOP_ALL_BUY",
                )

        # 多頭推進 / 蓄力突破 判斷（負 Gamma 區間禁止觸發）
        is_bullish_breakout = False
        if (
            context.net_gex_status != "NEGATIVE_GAMMA_ZONE"
            and context.expected_move_lower is not None
            and context.expected_move_upper is not None
        ):
            em_midpoint = (
                context.expected_move_lower + context.expected_move_upper
            ) / 2.0
            if context.current_price >= em_midpoint and context.sqz_mom > 0:
                is_bullish_breakout = True

        if is_bullish_breakout:
            return (
                "[多頭推進 / 蓄力突破]",
                "🟢 多頭推進 / 蓄力突破",
                None,
            )

        if is_near_max_pain and not status_label:
            status_label = "價格接近最大痛點，維持震盪"

        # 鐵律一：左側禁區破位
        if context.current_price < context.put_wall:
            if context.has_positive_gamma_support:
                if can_overwrite_dmp:
                    dmp_label = "[底牆測試 / 強支撐共振]"
                # 不觸發極端禁區停損指引，維持原本的 status_label
            elif (
                context.expected_move_lower is not None
                and context.current_price >= context.expected_move_lower
            ):
                if can_overwrite_dmp:
                    dmp_label = "[底牆測試 / 區間震盪]"
                # 不觸發極端停損
            elif is_near_max_pain:
                if can_overwrite_dmp:
                    dmp_label = "[底牆測試 / 痛點區間]"
                # 在痛點 +- 5% 內，同步為接近痛點，而非粗暴歸入底牆破位的極端清單
            else:
                if can_overwrite_dmp:
                    dmp_label = "[底牆破位]"
                if context.cash_reserve_protection:
                    status_label = "🛑 觸發鐵律一：左側禁區 0%"
                else:
                    status_label = "🛑 觸發鐵律一：物理封印 0%"
                suggestion = "STOP_ALL_BUY"
        # 鐵律二：高位避險與獲利鎖利牆
        elif (
            context.max_pain_deviation_pct > 0.05
            and context.iv_rank > 0.80
            and context.uoa_institutional_short_call
        ):
            # UOA 偵測到大額 ITM Long Put，判定機構空頭大鱷高位砸盤風險極高。禁止追加任何多頭子彈，強制計算並輸出 Stop Limit
            status_label = f"⚖️ 高位偏離：死守 ${context.current_price * 0.95:.2f} 鎖利"
            suggestion = "STOP_LIMIT"
        elif context.term_structure > 1.05 and context.iv_rank > 0.80:
            status_label = "⚠️ 觸發鐵律二：期權單腿熔斷"
            suggestion = "NO_SINGLE_LEG"

        if not context.can_trade_spreads and suggestion != "STOP_ALL_BUY":
            suggestion = "NO_SPREAD_ALLOW_SPOT"

        return dmp_label, status_label, suggestion
