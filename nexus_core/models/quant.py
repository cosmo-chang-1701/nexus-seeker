from pydantic import BaseModel, Field, ConfigDict
from typing import List, Literal, Optional
from enum import Enum


class TradeSide(Enum):
    BTO = "BTO"
    STO = "STO"
    BTC = "BTC"
    STC = "STC"


class AssetType(Enum):
    STOCK = "STOCK"
    OPTION = "OPTION"
    CASH = "CASH"


class PositionRisk(BaseModel):
    """Model for individual position risk metrics."""

    model_config = ConfigDict()

    symbol: str
    quantity: float
    weighted_delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0
    vanna: float = 0.0
    margin_used: float = 0.0
    pnl_unrealized: float = 0.0
    pnl_pct: float = 0.0


class OptimizationResult(BaseModel):
    """Result of NRO position size optimization."""

    model_config = ConfigDict()

    suggested_contracts: int
    exposure_pct: float
    suggested_hedge_spy: float = 0.0
    risk_score: float = 0.0
    warnings: List[str] = Field(default_factory=list)
    # 僅供呈現（0 口原因說明）：單口 IV 調整後 SPY 等值股數與剩餘風險額度股數。
    unit_adj_delta: Optional[float] = None
    risk_budget_shares: Optional[float] = None
    # 僅供呈現（IV 比分母揭露）：個股 IV、參考 IV 與其來源（VIX／預設）。
    iv_ratio_stock_iv: Optional[float] = None
    iv_ratio_ref_iv: Optional[float] = None
    iv_ratio_ref_source: Optional[str] = None
    # 僅供呈現（不參與 sizing）：事件 Vanna 折價係數與資料降級縮減係數。
    event_haircut: Optional[float] = None
    degraded_haircut: Optional[float] = None


PORTFOLIO_BETA_TARGET_MIN: float = 1.05
PORTFOLIO_BETA_TARGET_MAX: float = 1.15


class MacroRiskMetrics(BaseModel):
    """Aggregated macro risk metrics for the entire portfolio."""

    model_config = ConfigDict()

    net_exposure_dollars: float
    exposure_pct: float
    total_beta_delta: float
    gamma_threshold: float
    theta_yield: float
    portfolio_heat: float
    portfolio_heat_limit: float
    total_gamma: float
    total_theta: float
    total_margin_used: float
    total_vega: float = 0.0
    total_vanna: float = 0.0
    portfolio_beta: float = 0.0
    vix_tier_name: str = "N/A"
    vix_scale_multiplier: float = 1.0


class PortfolioSummary(BaseModel):
    """Aggregate portfolio metrics."""

    model_config = ConfigDict()

    total_capital: float
    total_weighted_delta: float
    total_theta: float
    total_gamma: float
    total_vanna: float = 0.0
    total_unrealized_pnl: float
    exposure_pct: float
    margin_utilization: float

    @property
    def is_over_exposed(self) -> bool:
        return abs(self.exposure_pct) > 30.0


class IVMetrics(BaseModel):
    """Model for symbol options implied volatility metrics."""

    model_config = ConfigDict()

    symbol: str
    current_iv: float | None = None  # fraction, e.g. 0.585 for 58.5%
    iv_rank: float | None = None  # 0.0 to 100.0
    iv_percentile: float | None = None  # 0.0 to 100.0
    expected_move_weekly: float | None = None
    iv_status: Literal["Low", "Normal", "High", "Extreme"] | None = "Normal"
    is_premarket: bool = False
    iv_source: Literal["LIVE_IV", "STORED_IV", "HV_PROXY", "UNAVAILABLE"] = "LIVE_IV"
    reference_spot_price: float | None = None
    has_earnings_event: bool = False
    has_macro_event: bool = False
    iv_term_structure_status: str | None = None
    term_structure_ratio: float | None = None
    # current_iv 是否已被套用 1.4x 事件加載係數（見 sentiment/iv_metrics.py）。
    # 只在即時 IV 缺失、改用 STORED_IV / HV_PROXY 且 14 天內有財報或總經事件時為
    # True。呈現層據此揭露「已套用事件加載」，而不是靠 iv_source 反推。
    event_loading_applied: bool = False
    # 由週度跨式 EM 反推的年化 IV；與 current_iv 並列揭露，讓 EM 的定價來源可驗證。
    straddle_implied_iv: float | None = None
    # current_iv 與跨式反推值相差超過 4 倍（尺度錯誤）而被改用跨式反推值。
    iv_scale_corrected: bool = False
    # 14 天內財報日（ISO），以及它是否晚於期限結構的近月到期日（近月不含財報溢價）。
    earnings_date: str | None = None
    earnings_after_near_term: bool = False
    # IVR 母體現有樣本數（含今日）與計算 IVR 所需的最低樣本數；供「樣本累積中 N/60」揭露。
    iv_history_count: int = 0
    iv_history_required: int = 60
    # 20 日已實現波動率（年化）；僅供呈現（IV/HV20），嚴禁混入 IVR 母體。
    hv_20: float | None = None
    # 週預期 EM 所用跨式的到期日與 DTE（呈現標籤用）。
    straddle_expiry: str | None = None
    straddle_dte: int | None = None
    # 近 20 個交易日（不含今日）DB 歷史 IV 的平均；樣本 < 10 筆為 None；僅供委託遙測
    # 定價的 IV 暴噴／崩塌比較，嚴禁混入 HV。
    iv_hist_mean_20d: float | None = None
    # LIVE_IV 所取樣的到期日與 DTE，以及期限結構比值所用的近月／遠月到期日（呈現標籤用）。
    current_iv_expiry: str | None = None
    current_iv_dte: int | None = None
    term_near_expiry: str | None = None
    term_far_expiry: str | None = None
    # iv_source 為 STORED_IV 時，該已存 IV 的資料日期（ISO）；其他來源為 None。
    stored_iv_date: str | None = None
