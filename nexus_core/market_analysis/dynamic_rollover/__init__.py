"""Facade for the Dynamic Rollover Engine (動態轉倉引擎).

Public import path stays `market_analysis.dynamic_rollover`. Scenario logic is
split across sibling modules (fundamental_thesis / opportunity_cost（現僅剩條件五與轉倉／做空目標挑選） /
anti_washout / margin_defense / structural_signals); this file assembles
`DynamicRolloverEngine` and re-exports the public API + the module-attribute
names that existing tests patch via `@patch("market_analysis.dynamic_rollover.X")`.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from config import LLM_MODEL_NAME
from database.user_settings import get_full_user_context
from market_analysis.gamma_cliff_confirmation import is_gamma_cliff_confirmed
from market_analysis.ivr_strategy_gate import is_selling_locked_by_ivr
from services.llm_service import client, is_memory_safe
from services.market_data_service import BoundedCache

logger = logging.getLogger(__name__)

from .anti_washout import (  # noqa: E402
    _AntiWashoutMixin,
    apply_ivr_strategy_overlay_impl,
    check_satellite_rebalancing_impl,
)
from .constants import CORE_DEFENSE_ETF_SYMBOLS  # noqa: E402
from .core_deployment import _CoreDeploymentMixin  # noqa: E402
from .covered_call_profit_lock import _CoveredCallProfitLockMixin  # noqa: E402
from .fundamental_thesis import evaluate_fundamental_thesis_impl  # noqa: E402
from .macro_top_escape_defense import evaluate_macro_top_escape_defense_impl  # noqa: E402
from .margin_defense import _MarginDefenseMixin, evaluate_margin_defense_impl  # noqa: E402
from .models import (  # noqa: E402
    FundamentalThesisResult,
    RolloverInstruction,
    RolloverScenario,
)
from .opportunity_cost import _OpportunityCostMixin  # noqa: E402
from .regime_hedge import evaluate_regime_hedge_impl  # noqa: E402
from .short_entry_deployment import ShortCandidateInput, _ShortEntryMixin  # noqa: E402
from .structural_signals import (  # noqa: E402
    _resolve_canonical_anchor_base,
    _scan_gex_walls,
    compute_structural_breakdown_signals_impl,
)

__all__ = [
    "DynamicRolloverEngine",
    "CORE_DEFENSE_ETF_SYMBOLS",
    "FundamentalThesisResult",
    "RolloverInstruction",
    "RolloverScenario",
    "ShortCandidateInput",
    "_resolve_canonical_anchor_base",
    "_scan_gex_walls",
]


class DynamicRolloverEngine(
    _OpportunityCostMixin,
    _AntiWashoutMixin,
    _MarginDefenseMixin,
    _CoreDeploymentMixin,
    _CoveredCallProfitLockMixin,
    _ShortEntryMixin,
):
    def __init__(self) -> None:
        self._structural_signals_cache: BoundedCache = BoundedCache(max_size=256)
        # SHORT_ENTRY 做空評估結果 (與使用者無關)，以 (symbol, 15m bar) 記憶。
        self._short_entry_eval_cache: BoundedCache = BoundedCache(max_size=64)

    async def evaluate_fundamental_thesis(
        self,
        symbol: str,
        fundamental_text: str,
        form_type: str = "",
        sections: Optional[Dict[str, str]] = None,
    ) -> Optional[FundamentalThesisResult]:
        """
        邏輯 (1): 原型假設破滅
        傳入 FastAPI 爬取的法說會或財報文本，使用 LLM 判定基本面護城河是否流失。
        `form_type` (10-K/10-Q/8-K/NEWS) 與 `sections` (結構化擷取段落) 為選填，
        用於依財報或新聞格式客製化 LLM 分析框架；留空則行為與未區分格式時完全一致。
        """
        return await evaluate_fundamental_thesis_impl(
            client,
            is_memory_safe,
            LLM_MODEL_NAME,
            symbol,
            fundamental_text,
            form_type=form_type,
            sections=sections,
        )

    def _apply_ivr_strategy_overlay(
        self, options_strategy: str, strategy_override: str, ivr: Optional[float]
    ) -> str:
        """
        IVR 策略防禦與微調。
        NOTE: strategy_override 傳入非空字串時會【完全取代】IVR 鎖定後綴邏輯 (elif，
        而非疊加)，供未來需要完整自訂策略文字的戰術覆寫場景使用（該場景下
        strategy_override 本身的文字已包含完整防守資訊，故刻意跳過 IVR 後綴）。
        """
        return apply_ivr_strategy_overlay_impl(
            is_selling_locked_by_ivr, options_strategy, strategy_override, ivr
        )

    async def _compute_structural_breakdown_signals(
        self,
        symbol: str,
        spot: float,
        put_wall: float,
        gamma_flip: float,
        atr_14: float,
        sqz_mom: float,
        skew: float,
        price_15m_close: float,
        gex_profile_data: Optional[Dict[str, Any]],
        asset_class: str,
        call_wall: float = 0.0,
        hvn: float = 0.0,
        uoa_list: Optional[list] = None,
    ) -> Tuple[bool, bool, float, float, float, float]:
        """
        共用結構性破位 / 主力空頭封殺訊號計算，供 Scenario 3/4 共同呼叫。
        詳見 structural_signals.compute_structural_breakdown_signals_impl。
        """
        return await compute_structural_breakdown_signals_impl(
            self,
            is_gamma_cliff_confirmed,
            symbol,
            spot,
            put_wall,
            gamma_flip,
            atr_14,
            sqz_mom,
            skew,
            price_15m_close,
            gex_profile_data,
            asset_class,
            call_wall=call_wall,
            hvn=hvn,
            uoa_list=uoa_list,
        )

    async def check_satellite_rebalancing(
        self,
        user_id: int,
        portfolio_assets: List[Dict[str, Any]],
        total_account_value: float,
        vix_spot: Optional[float] = None,
    ) -> List[RolloverInstruction]:
        """
        邏輯 (3): 核心與衛星比例再平衡 + 深度微觀結構與選擇權籌碼驅動
        包含勝率傾斜與雜訊避險等高階戰術。

        vix_spot：供內部 PYRAMID_ADD (pyramid_add.py) 倉位計算使用；未提供時
        （例如既有測試沿用舊呼叫簽章）視為 VIX 未知，倉位退回保守預設乘數。
        """
        return await check_satellite_rebalancing_impl(
            self,
            get_full_user_context,
            user_id,
            portfolio_assets,
            total_account_value,
            vix_spot,
        )

    async def evaluate_margin_defense(
        self,
        user_id: int,
        portfolio_assets: List[Dict[str, Any]],
        already_flagged_symbols: Optional[set] = None,
    ) -> List[RolloverInstruction]:
        """
        邏輯 (4): 槓桿與保證金防禦 (Leverage & Margin Defense)
        """
        return await evaluate_margin_defense_impl(
            self,
            get_full_user_context,
            user_id,
            portfolio_assets,
            already_flagged_symbols,
        )

    async def evaluate_regime_hedge(
        self,
        user_id: int,
        portfolio_assets: List[Dict[str, Any]],
        already_flagged_symbols: Optional[set] = None,
    ) -> List[RolloverInstruction]:
        """
        兩級體制避險 (Regime Hedge)：NORMAL 個股跌破 PutWall → 第一級 PSQ；
        大盤危機 → 第二級結構失效者清倉轉 BOXX（不建議任何 −3x 反向 ETF）。
        """
        return await evaluate_regime_hedge_impl(
            self,
            get_full_user_context,
            user_id,
            portfolio_assets,
            already_flagged_symbols,
        )

    async def evaluate_macro_top_escape_defense(
        self,
        user_id: int,
        portfolio_assets: List[Dict[str, Any]],
        already_flagged_symbols: Optional[set] = None,
    ) -> List[RolloverInstruction]:
        """
        邏輯 (6): 宏觀逃頂前瞻防禦 (Macro Top-Escape Anticipatory Defense)
        """
        return await evaluate_macro_top_escape_defense_impl(
            get_full_user_context,
            user_id,
            portfolio_assets,
            already_flagged_symbols,
        )
