from __future__ import annotations

from models.schemas import EnhancedWatchlistMetrics, WatchlistTacticalPlan


class WatchlistRiskController:
    """將 watchlist 技術位階轉譯為 SDDM 戰術路由。"""

    @staticmethod
    def process_metrics(metrics: EnhancedWatchlistMetrics) -> WatchlistTacticalPlan:
        dynamic_grid_step = round(metrics.atr_14 * 0.5, 2)
        plan = None
        high_ivr_put_ban = False

        if metrics.current_price <= metrics.buy_price_phase2:
            plan = WatchlistTacticalPlan(
                scenario="hard-hedge",
                sddm_route="SHIELD (全面防禦中)",
                action_guideline=(
                    "現貨部位已進入 Hard-Hedge 全數出清路由，"
                    "無需執行 SPY 指數對沖，確保流動性完全回歸。"
                ),
                dynamic_grid_step=dynamic_grid_step,
                hidden_delta_risk=0.00,
                hedge_instruction=None,
                hedge_allocation_shares=0,
                alert_level="red",
            )
        elif (
            metrics.current_price <= metrics.buy_price_phase1
            and metrics.iv_rank is not None
            and 65.0 < metrics.iv_rank <= 80.0
        ):
            plan = WatchlistTacticalPlan(
                scenario="premium-harvest",
                sddm_route="SHIELD (防禦網格 - 左側權利金收集)",
                action_guideline=(
                    f"IV Rank {metrics.iv_rank:.1f}% 偏高，建議以 Phase 2 "
                    f"(${metrics.buy_price_phase2:.2f}) 為履約價建立 Cash-Secured Put，"
                    "優先收租而非直接承接現股刀口。"
                ),
                dynamic_grid_step=dynamic_grid_step,
                hidden_delta_risk=0.0,
                hedge_instruction="觀察權利金擴張，等待更深支撐再決定是否轉現股。",
                hedge_allocation_shares=0,
                alert_level="yellow",
            )
        elif (
            metrics.current_price <= metrics.buy_price_phase1
            and metrics.iv_rank is not None
            and metrics.iv_rank > 80.0
        ):
            high_ivr_put_ban = True
            plan = WatchlistTacticalPlan(
                scenario="wait",
                sddm_route="WAIT (IV 高位 - 禁賣 Put)",
                action_guideline=(
                    f"IV Rank {metrics.iv_rank:.1f}% 超過 80%，禁賣 Put："
                    "未持股觀望；已持股僅考慮 Covered Call。"
                ),
                dynamic_grid_step=dynamic_grid_step,
                hidden_delta_risk=0.0,
                hedge_instruction=None,
                hedge_allocation_shares=0,
                # 維持 yellow：alert_level 決定 UOA 是否刷新
                alert_level="yellow",
            )
        else:
            plan = WatchlistTacticalPlan(
                scenario="wait",
                sddm_route="WAIT (觀望 / 待機)",
                action_guideline=(
                    "價格仍在防守框架內，維持現貨 $1.00×$ 零槓桿死守，將雙手嚴格離開期權開倉鍵。"
                ),
                dynamic_grid_step=dynamic_grid_step,
                hidden_delta_risk=0.0,
                hedge_instruction=None,
                hedge_allocation_shares=0,
                alert_level="green",
            )

        if getattr(metrics, "iv_term_structure_status", None) == "Backwardation":
            backwardation_warning = " ⚠️ [IV Crush 警告] 期限結構呈現 Backwardation (倒掛)，短天期波動率定價極端昂貴，強烈建議避開單腿買方策略 (Long Call/Put) 避免開牌後遭波動率潰縮重擊。"
            if plan.scenario == "premium-harvest" or high_ivr_put_ban:
                plan = WatchlistTacticalPlan(
                    scenario="wait",
                    sddm_route="WAIT (⚠️ 總經事件防禦期 - IV Backwardation)",
                    action_guideline=(
                        "IV 期限結構呈現 Backwardation (近月波動率高於次月)，"
                        "反映市場正為即將到來的總經/事件風險定價，"
                        "全面禁止左側限價接刀 (含 Cash-Secured Put 收租)，嚴守觀望。"
                        + backwardation_warning
                    ),
                    dynamic_grid_step=plan.dynamic_grid_step,
                    hidden_delta_risk=plan.hidden_delta_risk,
                    hedge_instruction=None,
                    hedge_allocation_shares=0,
                    alert_level="red",
                )
            else:
                plan.action_guideline += backwardation_warning

        return plan
