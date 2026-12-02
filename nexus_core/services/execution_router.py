from typing import Literal, Union
from models.execution import (
    MarketCondition,
    ExecutionDecision,
    GridParameters,
    PositionSizing,
    ExitStrategy,
    Signal,
)
from market_analysis.ivr_strategy_gate import is_selling_locked_by_ivr
from market_analysis.kelly_priors import (
    KELLY_PRIOR_CAP,
    KELLY_PRIOR_ODDS,
    KELLY_PRIOR_SCALE,
    get_win_rate_prior,
)
from market_analysis.risk_engine import kelly_position_fraction
from market_analysis.sentiment.skew_taxonomy import (
    SKEW_DIVERGENCE_HIGH_PERCENTILE,
    is_long_gamma_sqz_callwall_exempt,
)


class ExecutionRouter:
    """
    執行決策路由服務 (Gatekeeper)。
    負責根據市場狀況將交易路由至 Module A (SHIELD: 網格防禦) 或 Module B (SPEAR: 期權攻擊)。
    採用無狀態設計，優化低記憶體環境下的運行效率。
    """

    def evaluate_market(
        self, condition: MarketCondition
    ) -> Union[ExecutionDecision, Signal]:
        """
        評估市場狀況並返回執行決策。

        邏輯優先級：
        1. 系統性風險偵測 (SHIELD)
        2. 異常機會偵測 (SPEAR)
        3. 中性觀望 (STANDBY)
        """
        import logging

        logger = logging.getLogger(__name__)

        try:
            if condition is None:
                logger.debug("MarketCondition is None, skipping evaluation.")
                return Signal.SKIP

            import math

            # Validate core indicators defensively
            if (
                math.isnan(condition.asset_price)
                or math.isnan(condition.ma20)
                or condition.ma20 <= 0
                or condition.asset_price <= 0
            ):
                logger.debug(
                    f"Invalid indicators found: price={condition.asset_price}, ma20={condition.ma20}"
                )
                return Signal.SKIP

            # 計算價格偏離度 (乖離率)
            deviation = abs(condition.asset_price - condition.ma20) / condition.ma20

            # --- SHIELD 觸發條件 (Gatekeeper 邏輯) ---
            # 1. 高波動 (VIX > 25)
            # 2. 尾端風險增加 (Skew 絕對值 > 5%)
            # 3. 超買超賣導致的均線偏離 (> 10%)

            # ━━━ 微觀背離防護攔截 (Micro-Divergence Gate) ━━━
            sqz_mom = getattr(condition, "sqz_mom", 0.0) or 0.0
            # 分位未知 (None) 時跳過此閘門，不補 50 冒充中性。
            skew_percentile = getattr(condition, "skew_percentile", None)
            is_skew_exempt = is_long_gamma_sqz_callwall_exempt(
                getattr(condition, "net_gex", None),
                sqz_mom,
                call_wall=getattr(condition, "call_wall", None),
                previous_call_wall=getattr(condition, "previous_call_wall", None),
                call_wall_reanchored_up=bool(
                    getattr(condition, "call_wall_reanchored_up", False)
                ),
            )
            if (
                sqz_mom > 0
                and skew_percentile is not None
                and skew_percentile >= SKEW_DIVERGENCE_HIGH_PERCENTILE
                and not is_skew_exempt
            ):
                logger.warning(
                    f"Micro-Divergence Gate 觸發 (SQZ={sqz_mom:.2f}, Skew_Pct={skew_percentile:.1f}%): "
                    f"散戶追高/機構買 Put 防禦之偽突破。"
                )
                return ExecutionDecision(
                    decision_type="STANDBY",
                    trigger_reason=(
                        f"⚠️ 微觀背離：散戶追高/機構買 Put 防禦 (Skew 分位={skew_percentile:.1f}%)。"
                        f"判定為假突破，已封鎖單腿看多建議。"
                    ),
                    grid_params=None,
                    position_sizing=None,
                    exit_strategy=None,
                )

            # ━━━ IVR 賣方策略鎖死閘門 ━━━
            ivr = getattr(condition, "ivr", None)
            if ivr is not None and is_selling_locked_by_ivr(ivr):
                logger.info(
                    f"IVR 底層硬鎖啟動 (IVR={ivr:.1f}%): "
                    f"ExecutionRouter 拒絕所有 SPEAR/SHIELD STO 路由，"
                    f"僅允許現貨或 ITM Call BTO"
                )
                return ExecutionDecision(
                    decision_type="STANDBY",
                    trigger_reason=(
                        f"⚠️ IVR 極低位硬鎖 ({ivr:.1f}%): "
                        f"所有賣方策略已被系統封鎖。僅允許現貨買入或 ITM Call BTO。"
                    ),
                    grid_params=None,
                    position_sizing=None,
                    exit_strategy=None,
                )

            if condition.vix > 25:
                return ExecutionDecision(
                    decision_type="SHIELD",
                    trigger_reason=f"市場波動率過高 (VIX: {condition.vix:.2f})，啟動防禦性網格策略 (SHIELD) 以對沖風險。",
                    grid_params=self._calculate_atr_grid(condition),
                    position_sizing=None,
                    exit_strategy=self._define_trailing_stop(condition, "SHIELD"),
                )

            if abs(condition.skew_percent) > 0.05 and not (
                is_skew_exempt and condition.skew_percent > 0
            ):
                return ExecutionDecision(
                    decision_type="SHIELD",
                    trigger_reason=f"市場偏度異常 (Skew: {condition.skew_percent * 100:.2f}%)，防範潛在黑天鵝事件。",
                    grid_params=self._calculate_atr_grid(condition),
                    position_sizing=None,
                    exit_strategy=self._define_trailing_stop(condition, "SHIELD"),
                )

            # --- SPEAR 戰術路由優先判定 (極端強勢標的) ---
            # 價格/MA20 Deviation > 10% 且 RSI > 65，但相對強度 RS > 1.2
            is_overextended_bullish = (
                (condition.asset_price - condition.ma20) / condition.ma20 > 0.10
            ) and (condition.rsi_14 > 65)
            if is_overextended_bullish and condition.relative_strength > 1.2:
                return ExecutionDecision(
                    decision_type="SPEAR",
                    trigger_reason=(
                        f"標的價格與20MA乖離率 ({(condition.asset_price - condition.ma20) / condition.ma20 * 100:.1f}%) "
                        f"達超買區且 RSI ({condition.rsi_14:.1f}) > 65，但其相對行業板塊強度 RS "
                        f"({condition.relative_strength:.2f}) > 1.2 呈極端強勢，戰術路由至 SPEAR 模式"
                        f"（建議以賣權價差/Bull Put Spread或價外看漲備兌/OTM Covered Call進行操作，取代直接放空）。"
                    ),
                    grid_params=None,
                    position_sizing=self._calculate_kelly_size(condition),
                    exit_strategy=self._define_trailing_stop(condition, "SPEAR"),
                )

            if deviation > 0.10:
                return ExecutionDecision(
                    decision_type="SHIELD",
                    trigger_reason=f"價格嚴重偏離 20MA (乖離率: {deviation * 100:.2f}%)，進入震盪修復網格模式。",
                    grid_params=self._calculate_atr_grid(condition),
                    position_sizing=None,
                    exit_strategy=self._define_trailing_stop(condition, "SHIELD"),
                )

            # --- SPEAR 觸發條件 (Gatekeeper 邏輯) ---
            # 1. 偵測到異常期權流 (UOA)
            # 2. 且市場環境相對穩定 (未觸發 SHIELD)

            if condition.uoa_detected:
                return ExecutionDecision(
                    decision_type="SPEAR",
                    trigger_reason="偵測到大宗異常期權流 (UOA)，市場情緒支撐攻擊性期權策略 (SPEAR)。",
                    grid_params=None,
                    position_sizing=self._calculate_kelly_size(condition),
                    exit_strategy=self._define_trailing_stop(condition, "SPEAR"),
                )

            # --- STANDBY 默認狀態 ---
            return ExecutionDecision(
                decision_type="STANDBY",
                trigger_reason="當前市場指標處於平衡區間，無明顯技術面或情緒面觸發信號。",
                grid_params=None,
                position_sizing=None,
                exit_strategy=None,
            )
        except Exception as e:
            logger.debug(f"ExecutionRouter evaluate_market error: {e}", exc_info=True)
            return Signal.SKIP

    def _calculate_atr_grid(self, condition: MarketCondition) -> GridParameters:
        """
        根據 ATR 計算動態網格步長。
        步長公式：(ATR_14 * 1.2) / 當前價格，最小 0.5%，最大 3%。
        """
        raw_step = (condition.atr_14 * 1.2) / condition.asset_price
        final_step = max(0.005, min(raw_step, 0.03))

        return GridParameters(
            base_price=condition.asset_price, dynamic_step_percent=final_step
        )

    def _calculate_kelly_size(self, condition: MarketCondition) -> PositionSizing:
        """
        利用凱利公式計算倉位百分比，並實施風險上限控制。
        """
        # 勝率先驗依方向查表 (kelly_priors.py 單一來源)。多頭路徑與改動前位元
        # 一致：RSI < 50 → 0.55、否則 0.45；賠率 1.8；Half-Kelly 封頂 15%。
        side = condition.side
        expected_win_rate = get_win_rate_prior(side, condition.rsi_14)
        safe_percentage = kelly_position_fraction(
            win_prob=expected_win_rate,
            odds=KELLY_PRIOR_ODDS[side],
            kelly_scale=KELLY_PRIOR_SCALE,
            cap=KELLY_PRIOR_CAP[side],
        )

        return PositionSizing(
            kelly_percentage=safe_percentage,
            max_capital_allocation=5000.0,  # 基礎分配額
            max_theta_exposure=30.0,  # 每日最大 Theta 消耗金額
        )

    def _define_trailing_stop(
        self, condition: MarketCondition, mode: Literal["SHIELD", "SPEAR"]
    ) -> ExitStrategy:
        """
        定義出場策略與移動止損觸發點。
        """
        if mode == "SHIELD":
            # 防禦模式：價格回歸均線即視為修正完成
            return ExitStrategy(
                trailing_stop_active=True,
                trigger_price=condition.ma20,
                condition_type="MA20_BREAK",
            )
        else:
            # 攻擊模式：RSI 轉弱 (超買回落) 或跌破支撐止損 (套用四大實戰法則)
            base_stop_loss = (
                (condition.put_wall - 1.5 * condition.atr_14)
                if condition.put_wall > 0
                else (condition.asset_price * 0.94)
            )

            # 法則 1: LVN 避險
            if (
                condition.lvn > 0
                and abs(base_stop_loss - condition.lvn) / condition.lvn <= 0.015
            ):
                defensive_wall = (
                    min(condition.hvn, condition.put_wall)
                    if (condition.hvn > 0 and condition.put_wall > 0)
                    else max(condition.hvn, condition.put_wall)
                )
                if defensive_wall > 0 and defensive_wall < condition.lvn:
                    base_stop_loss = defensive_wall - 1.5 * condition.atr_14
                else:
                    base_stop_loss = base_stop_loss * 0.985

            # 法則 4: 末日結算容忍度
            if condition.dte <= 1:
                base_stop_loss = base_stop_loss - 1.5 * condition.atr_14

            return ExitStrategy(
                trailing_stop_active=True,
                trigger_price=base_stop_loss,
                condition_type="RSI_DROP",
            )
