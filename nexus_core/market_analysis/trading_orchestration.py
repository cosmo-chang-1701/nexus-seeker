import logging
import market_time
import asyncio
import math
import pandas as pd
from dataclasses import dataclass, field
from datetime import datetime, date
from typing import Dict, Any, List, Literal, Optional
from py_vollib.black_scholes_merton.greeks.analytical import delta
from config import RISK_FREE_RATE
from database.holdings import get_user_holdings
from database.orders import get_user_active_orders
from market_analysis.index_microstructure import MACRO_GEX_STALE_MAX_AGE_SECONDS
from market_analysis.sentiment_engine import SentimentEngine
from market_analysis.option_quote import resolve_option_mid
from services.market_data_service import (
    get_history_df,
    get_quote,
    get_all_option_expiries,
    get_option_chain,
)

logger = logging.getLogger(__name__)


def _select_target_expirations_by_dte(
    expirations: List[str], today: date, dte_min: int = 30, dte_max: int = 50
) -> List[str]:
    """篩選 DTE 落於 [dte_min, dte_max] 區間的到期日；若區間內無合適到期日，
    退而求其次選取最近一個 DTE >= dte_min 的到期日以維持系統運作。"""
    target_expirations = []
    for exp in expirations:
        try:
            exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
            dte = (exp_date - today).days
            if dte_min <= dte <= dte_max:
                target_expirations.append(exp)
        except ValueError:
            continue

    if not target_expirations and expirations:
        for exp in expirations:
            try:
                exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
                if (exp_date - today).days >= dte_min:
                    target_expirations.append(exp)
                    break
            except ValueError:
                continue

    return target_expirations


def calculate_new_cost_basis(
    current_shares: float, current_cost: float, grid_orders: List[Dict[str, Any]]
) -> float:
    """計算模擬網格吸籌後的加權平均成本 (New Cost Basis)。"""
    total_shares = current_shares
    total_cost_spent = current_shares * current_cost

    for o in grid_orders:
        validity = o.get("validity", "").upper()
        side = o.get("side", "").upper()
        # 篩選 GTC / 買入掛單
        if "GTC" in validity and side == "BUY":
            price = o.get("limit_price", 0.0)
            if price <= 0.0:
                price = o.get("stop_price", 0.0)
            qty = o.get("quantity", 0.0)
            if qty > 0 and price > 0:
                total_shares += qty
                total_cost_spent += qty * price

    if total_shares <= 0:
        return 0.0
    return round(total_cost_spent / total_shares, 2)


def get_covered_shares(user_id: int, symbol: str) -> tuple[float, List[Dict[str, Any]]]:
    """掃描使用者 TRADE 部位，計算既有 Short Call 已鎖定的股數與明細。

    Raises:
        ValueError: 匹配標的的 call 部位 quantity 非有限值或無法轉成數值。
            不可靜默略過，否則鎖定股數會被低估 (fail-open)。
    """
    from database.portfolio import get_user_portfolio

    symbol = symbol.upper()
    portfolio = get_user_portfolio(user_id)
    covered_shares = 0.0
    existing_calls: List[Dict[str, Any]] = []
    for row in portfolio:
        # row: (asset_id, symbol, opt_type, strike, expiry, entry_price, quantity,
        #       stock_cost, weighted_delta, theta, gamma, category)
        sym = row[1]
        opt_type = row[2]
        strike = row[3]
        expiry = row[4]
        quantity = row[6]
        if not sym or sym.upper() != symbol:
            continue
        if (opt_type or "").lower() != "call" or quantity is None:
            continue
        error_message = f"{symbol} 的 call 部位 quantity 無效: {quantity!r}"
        try:
            qty = float(quantity)
        except (TypeError, ValueError, OverflowError) as e:
            raise ValueError(error_message) from e
        if not math.isfinite(qty):
            raise ValueError(error_message)
        if qty < 0:
            shares = abs(qty) * 100
            covered_shares += shares
            existing_calls.append(
                {
                    "strike": strike,
                    "expiry": expiry,
                    "quantity": qty,
                    "shares_covered": shares,
                }
            )
    return covered_shares, existing_calls


async def get_hv_30(symbol: str) -> float:
    """計算個股 30 天歷史波動率 (HV) 作為 IV 備用代理。"""
    try:
        df = await get_history_df(symbol, period="3mo")
        if df.empty or len(df) < 30:
            return 0.30
        import numpy as np

        close = df["Close"].astype(float)
        log_returns = np.log(close / close.shift(1))
        std = log_returns.tail(30).std()
        if math.isnan(std) or std <= 0:
            return 0.30
        hv = float(std * math.sqrt(252))
        return hv if hv > 0.01 else 0.30
    except Exception as e:
        logger.warning(f"計算 {symbol} 30天歷史波動率失敗: {e}")
        return 0.30


@dataclass
class _CoveredCallInputs:
    """`recommend_covered_calls` 所需的資料庫讀取結果。"""

    current_shares: float
    current_cost: float
    covered_shares: float = 0.0
    existing_calls: List[Dict[str, Any]] = field(default_factory=list)
    covered_error: Optional[str] = None
    uncovered_shares: float = 0.0
    max_new_contracts: int = 0
    orders: List[Dict[str, Any]] = field(default_factory=list)


def _load_covered_call_inputs(user_id: int, symbol: str) -> _CoveredCallInputs:
    """依序讀取持股、既有 Short Call 與活躍掛單 (同步 SQLite，須於工作執行緒呼叫)。

    無持股、`get_covered_shares` 拋出 `ValueError`、或未覆蓋股數不足 100 股時
    提早回傳，後續資料不再讀取。其他例外一律上拋。`ValueError` 只存訊息字串於
    `covered_error`，不保留例外物件，以免 traceback 經 frame 形成參照循環。
    """
    holdings = get_user_holdings(user_id)
    current_shares = 0.0
    current_cost = 0.0
    for h in holdings:
        if h.get("symbol", "").upper() == symbol:
            current_shares = h.get("quantity", 0.0)
            current_cost = h.get("avg_cost", 0.0)
            break

    inputs = _CoveredCallInputs(current_shares, current_cost)
    if current_shares <= 0:
        return inputs

    try:
        inputs.covered_shares, inputs.existing_calls = get_covered_shares(
            user_id, symbol
        )
    except ValueError as e:
        inputs.covered_error = str(e)
        return inputs
    inputs.uncovered_shares = max(0.0, current_shares - inputs.covered_shares)
    inputs.max_new_contracts = int(inputs.uncovered_shares // 100)
    if inputs.max_new_contracts <= 0:
        return inputs

    inputs.orders = get_user_active_orders(user_id)
    return inputs


async def recommend_covered_calls(
    user_id: int, symbol: str
) -> Optional[Dict[str, Any]]:
    """尋找 7 月中下旬到期、符合 Strike > New Cost Basis 且 Delta < 0.15 的 Covered Call 推薦合約。"""
    if not await is_covered_call_unlock_allowed():
        logger.warning("偵測到 RECESSION_WARNING 狀態，Covered Call 解鎖策略已被阻斷")
        return None

    symbol = symbol.upper()

    # 1. 取得現有持倉、既有 Short Call 與活躍掛單 (併批離開 event loop 讀取)
    inputs = await asyncio.to_thread(_load_covered_call_inputs, user_id, symbol)
    current_shares = inputs.current_shares
    current_cost = inputs.current_cost

    if current_shares <= 0:
        logger.info(f"使用者 {user_id} 目前無 {symbol} 持倉，無需生成解鎖建議。")
        return None

    # 1.5 檢查既有 Short Call 部位，避免對已鎖定股數重複建議備兌
    if inputs.covered_error is not None:
        # 單一使用者的壞資料不得中斷呼叫端的批次迴圈。
        logger.warning(
            f"使用者 {user_id} 的 {symbol} 既有部位讀取失敗，跳過建議 "
            f"(fail-closed): {inputs.covered_error}"
        )
        return None
    covered_shares = inputs.covered_shares
    existing_calls = inputs.existing_calls
    uncovered_shares = inputs.uncovered_shares
    max_new_contracts = inputs.max_new_contracts
    if max_new_contracts <= 0:
        logger.info(
            f"使用者 {user_id} 的 {symbol} 現股已全數被既有 Short Call 覆蓋 "
            f"(持股 {current_shares:.0f} / 已鎖定 {covered_shares:.0f})，無可用裸股，跳過建議。"
        )
        return None

    # 2. 篩選活躍 GTC 網格買單
    orders = inputs.orders
    grid_orders = [
        o
        for o in orders
        if o.get("symbol", "").upper() == symbol
        and "GTC" in o.get("validity", "").upper()
        and o.get("side", "").upper() == "BUY"
    ]

    # 3. 計算新加權成本
    new_cost_basis = calculate_new_cost_basis(current_shares, current_cost, grid_orders)

    # 4. 取得現貨當前價與波動率代理
    quote = await get_quote(symbol)
    current_price = quote.get("c", 0.0) if quote else 0.0
    if current_price <= 0:
        logger.warning(f"無法獲取 {symbol} 即時價，無法生成 Covered Call 建議。")
        return None

    # 取得波動率 (IV 優先，儲存之歷史 IV 次之，最後以 30天 HV 代理)
    stored_iv = await asyncio.to_thread(SentimentEngine.get_last_stored_iv, symbol)
    if stored_iv and stored_iv > 0.01:
        fallback_iv = stored_iv
    else:
        fallback_iv = await get_hv_30(symbol)

    # 5. 基於到期天數 (DTE 30-50 天) 進行動態篩選
    today = datetime.now().date()
    try:
        expirations = await get_all_option_expiries(symbol)
    except Exception as e:
        logger.error(f"獲取 {symbol} 期權到期日失敗: {e}")
        return None

    target_expirations = _select_target_expirations_by_dte(expirations, today)

    recommendations = []
    today_dt = datetime.now()

    for exp in target_expirations:
        try:
            # T 以美東日期差計算 (共用 market_time.years_to_expiry)。過去用
            # 含時分秒的 datetime 相減，`.days` 會少算 1 天，隔天到期時 t=0 被跳過。
            if market_time.days_to_expiry_et(exp, as_of=today_dt) < 0:
                continue
            t_years = market_time.years_to_expiry(exp, as_of=today_dt)

            # 抓取 option chain (不裁減履約價範圍：篩選條件是 Strike > New Cost
            # Basis，股價已大漲時合理的履約價可能落在現價 ±10% 之外)
            opt_chain = await get_option_chain(symbol, exp, prune_pct=None)
            if not opt_chain or opt_chain.calls is None:
                continue
            calls = opt_chain.calls

            for _, row in calls.iterrows():
                strike = float(row["strike"])
                # 篩選 Strike > New Cost Basis
                if strike <= new_cost_basis:
                    continue

                # 估計合約 Delta 值
                iv = float(row["impliedVolatility"])
                if pd.isna(iv) or iv <= 0.01:
                    iv = fallback_iv

                try:
                    d_val = delta(
                        "c", current_price, strike, t_years, RISK_FREE_RATE, iv, q=0.0
                    )
                except Exception:
                    d_val = 0.0

                # 篩選 Delta < 0.15
                if 0.0 < d_val < 0.15:
                    bid = float(row.get("bid", 0.0) or 0.0)
                    ask = float(row.get("ask", 0.0) or 0.0)

                    # 權利金一律用 bid/ask 中間價 (與 get_option_chain_mid_iv 同一
                    # 規則)；零 bid 時 ask/2 並標示，報價缺失則略過——不再用可能
                    # 是數日前成交的 lastPrice 計算年化收益。
                    ref_premium, premium_source = resolve_option_mid(bid, ask)
                    if premium_source == "MISSING":
                        continue

                    # 計算年化收益率
                    ann_yield = (
                        (ref_premium / current_price) / t_years * 100.0
                        if current_price > 0
                        else 0.0
                    )

                    # 篩選條件：年化收益率 >= 10.0% 或單次收租權利金大於現貨的 1%
                    if ann_yield >= 10.0 or ref_premium >= (0.01 * current_price):
                        recommendations.append(
                            {
                                "expiration": exp,
                                "strike": strike,
                                "delta": round(d_val, 3),
                                "premium": round(ref_premium, 2),
                                "premium_source": premium_source,
                                "bid": bid,
                                "ask": ask,
                                "annualized_yield": round(ann_yield, 2),
                                "contractSymbol": row.get("contractSymbol", ""),
                            }
                        )
        except Exception as ex:
            logger.warning(f"處理期權到期日 {exp} 鏈失敗: {ex}")
            continue

    # 按履約價由低到高排序，篩選出最佳選擇 (最高權利金或最貼近 Delta 0.15)
    recommendations.sort(key=lambda x: x["strike"])

    return {
        "symbol": symbol,
        "current_shares": current_shares,
        "current_cost": current_cost,
        "new_cost_basis": new_cost_basis,
        "current_price": current_price,
        "fallback_iv": fallback_iv,
        "covered_shares": covered_shares,
        "uncovered_shares": uncovered_shares,
        "max_new_contracts": max_new_contracts,
        "existing_calls": existing_calls,
        # 最多推薦前 3 個合約，且不超過尚未被既有 Short Call 覆蓋的股數上限
        "recommendations": recommendations[: min(3, max_new_contracts)],
    }


async def filter_cc_recovery_targets(symbol: str) -> Optional[Dict[str, Any]]:
    """
    執行單獨的 Covered Call 篩選與排名，用於 /cc_recovery 指令。
    """
    symbol = symbol.upper()

    # 1. 獲取現貨價格 (優先從 market_cache 中讀取)
    from database.market_cache import get_market_cache

    cache_data = await asyncio.to_thread(get_market_cache, symbol)

    current_price = 0.0
    if cache_data:
        current_price = cache_data.get("reference_spot_price") or 0.0

    # 若快取無現價或現價無效，則向 API 請求最新價格
    if current_price <= 0:
        quote = await get_quote(symbol)
        current_price = quote.get("c", 0.0) if quote else 0.0

    if current_price <= 0:
        # yfinance fallback
        try:
            df_temp = await get_history_df(symbol, period="2d")
            if not df_temp.empty:
                current_price = float(df_temp["Close"].iloc[-1])
        except Exception:
            pass

    if current_price <= 0:
        logger.warning(f"無法獲取 {symbol} 即時現貨價格，無法進行篩選。")
        return None

    # 2. 獲取波動率 (IV 優先，儲存之歷史 IV 次之，最後以 30天 HV 代理)
    stored_iv = await asyncio.to_thread(SentimentEngine.get_last_stored_iv, symbol)
    if stored_iv and stored_iv > 0.01:
        fallback_iv = stored_iv
    else:
        fallback_iv = await get_hv_30(symbol)

    # 3. 獲取所有期權到期日並篩選 DTE 30-50 天的合約
    try:
        expirations = await get_all_option_expiries(symbol)
    except Exception as e:
        logger.error(f"獲取 {symbol} 期權到期日失敗: {e}")
        return None

    today = datetime.now().date()
    target_expirations = _select_target_expirations_by_dte(expirations, today)

    from services.calendar_service import calendar_service

    earnings_event = None
    earnings_unknown = False
    try:
        earnings_event = await calendar_service.get_symbol_earnings(
            symbol, raise_on_error=True
        )
    except Exception as e:
        logger.warning(f"查詢 {symbol} 財報日失敗，保守標記財報風險 (fail-closed): {e}")
        earnings_unknown = True

    earnings_date = None
    if earnings_event and hasattr(earnings_event, "date"):
        try:
            earnings_date = datetime.strptime(earnings_event.date, "%Y-%m-%d").date()
        except Exception as e:
            logger.warning(f"解析 {symbol} 財報日失敗 ({earnings_event.date!r}): {e}")
            earnings_unknown = True

    recommendations = []
    today_dt = datetime.now()

    for exp in target_expirations:
        try:
            # T 以美東日期差計算 (共用 market_time.years_to_expiry)。過去用
            # 含時分秒的 datetime 相減，`.days` 會少算 1 天，隔天到期時 t=0 被跳過。
            if market_time.days_to_expiry_et(exp, as_of=today_dt) < 0:
                continue
            t_years = market_time.years_to_expiry(exp, as_of=today_dt)

            opt_chain = await get_option_chain(symbol, exp)
            if not opt_chain or opt_chain.calls is None:
                continue
            calls = opt_chain.calls

            for _, row in calls.iterrows():
                strike = float(row["strike"])

                # 估計合約 Delta 值
                iv = float(row.get("impliedVolatility", 0.0))
                if pd.isna(iv) or iv <= 0.01:
                    iv = fallback_iv

                try:
                    d_val = delta(
                        "c", current_price, strike, t_years, RISK_FREE_RATE, iv, q=0.0
                    )
                except Exception:
                    d_val = 0.0

                # 篩選條件
                # Risk Boundary: Option Type == CALL and 0 < Delta < 0.15
                if 0.0 < d_val < 0.15:
                    bid = float(row.get("bid", 0.0) or 0.0)
                    ask = float(row.get("ask", 0.0) or 0.0)

                    # 權利金一律用 bid/ask 中間價 (與 get_option_chain_mid_iv 同一
                    # 規則)；零 bid 時 ask/2 並標示，報價缺失則略過——不再用可能
                    # 是數日前成交的 lastPrice 計算年化收益。
                    ref_premium, premium_source = resolve_option_mid(bid, ask)
                    if premium_source == "MISSING":
                        continue

                    # 計算年化收益率
                    ann_yield = (
                        (ref_premium / current_price) / t_years * 100.0
                        if current_price > 0
                        else 0.0
                    )

                    # Performance Hurdle: Annualized Yield >= 10.0%
                    if ann_yield >= 10.0:
                        has_earnings_risk = earnings_unknown
                        if not has_earnings_risk and earnings_date:
                            exp_d = datetime.strptime(exp, "%Y-%m-%d").date()
                            if (
                                exp_d >= earnings_date
                                and (earnings_date - today).days <= 3
                            ):
                                has_earnings_risk = True

                        recommendations.append(
                            {
                                "expiration": exp,
                                "strike": strike,
                                "delta": round(d_val, 3),
                                "premium": round(ref_premium, 2),
                                "premium_source": premium_source,
                                "bid": bid,
                                "ask": ask,
                                "annualized_yield": round(ann_yield, 2),
                                "contractSymbol": row.get("contractSymbol", ""),
                                "has_earnings_risk": has_earnings_risk,
                            }
                        )
        except Exception as ex:
            logger.warning(f"處理期權到期日 {exp} 鏈失敗: {ex}")
            continue

    # 按年化收益率遞減排序 (Sort the qualifying contracts by annualized_yield in descending order)
    recommendations.sort(key=lambda x: x["annualized_yield"], reverse=True)

    return {
        "symbol": symbol,
        "current_price": current_price,
        "fallback_iv": fallback_iv,
        "recommendations": recommendations[:3],  # 限制為前 3 個最優合約
    }


def _optional_finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _optional_positive_float(val: Any) -> Optional[float]:
    f = _optional_finite_float(val)
    return f if f is not None and f > 0 else None


def normalize_us10y_pct(val: Any) -> Optional[float]:
    """將 ^TNX 報價或 KV 快取正規化為百分比點（大於 10.0 時僅於輸入端除以 10.0 一次）。"""
    f = _optional_positive_float(val)
    if f is None:
        return None
    return f / 10.0 if f > 10.0 else f


RECESSION_SAHM_THRESHOLD: float = 0.5
RECESSION_US10Y_THRESHOLD: float = 4.5
RECESSION_VIX_THRESHOLD: float = 20.0
MACRO_US10Y_CACHE_MAX_AGE_SECONDS: float = MACRO_GEX_STALE_MAX_AGE_SECONDS
MACRO_SAHM_CACHE_MAX_AGE_SECONDS: float = 45 * 86400.0


@dataclass(frozen=True)
class RecessionWarningStatus:
    """經濟衰退警告三態判定結果（供 `/market` 面板與 Covered Call 閘門共用）。"""

    state: Literal["WARNING", "NORMAL", "UNKNOWN"]
    triggers: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def is_warning(self) -> bool:
        return self.state == "WARNING"

    @property
    def cc_unlock_allowed(self) -> bool:
        return self.state == "NORMAL"


def evaluate_recession_warning(
    sahm_rule: Optional[float],
    us10y: Optional[float],
    vix: Optional[float],
) -> RecessionWarningStatus:
    """三值 fail-closed 評估經濟衰退警告。

    `us10y` 預期已於輸入端透過 `normalize_us10y_pct()` 正規化為百分比點（本函式不重複除以 10）。
    觸發條件：薩姆規則 >= 0.50，或 (US10Y > 4.5% 且 VIX > 20)。
    - 任一條件確定成立 → `WARNING`（附 triggers 明細）
    - 兩條件皆確定不成立 → `NORMAL`
    - 無法排除衰退（未知或過期輸入導致分支未決）→ `UNKNOWN`（僅列實際阻塞判定之缺失項目）
    """
    sahm = _optional_finite_float(sahm_rule)
    y10 = _optional_positive_float(us10y)
    vix_val = _optional_positive_float(vix)

    triggers_list: list[str] = []
    sahm_flag: Optional[bool] = None
    if sahm is not None:
        sahm_flag = sahm >= RECESSION_SAHM_THRESHOLD
        if sahm_flag:
            triggers_list.append(
                f"薩姆規則 {sahm:.2f} ≥ {RECESSION_SAHM_THRESHOLD:.2f}"
            )

    rate_flag: Optional[bool] = (
        y10 > RECESSION_US10Y_THRESHOLD if y10 is not None else None
    )
    vix_flag: Optional[bool] = (
        vix_val > RECESSION_VIX_THRESHOLD if vix_val is not None else None
    )

    rate_vix_flag: Optional[bool]
    if rate_flag is False or vix_flag is False:
        rate_vix_flag = False
    elif (
        rate_flag is True
        and vix_flag is True
        and y10 is not None
        and vix_val is not None
    ):
        rate_vix_flag = True
        triggers_list.append(
            f"US10Y {y10:.2f}% > {RECESSION_US10Y_THRESHOLD:.1f}% "
            f"& VIX {vix_val:.2f} > {RECESSION_VIX_THRESHOLD:.0f}"
        )
    else:
        rate_vix_flag = None

    if triggers_list:
        return RecessionWarningStatus(
            state="WARNING",
            triggers=tuple(triggers_list),
            missing=(),
        )
    if sahm_flag is False and rate_vix_flag is False:
        return RecessionWarningStatus(
            state="NORMAL",
            triggers=(),
            missing=(),
        )

    missing_list: list[str] = []
    if sahm_flag is None:
        missing_list.append("薩姆規則")
    if rate_vix_flag is None:
        if rate_flag is None:
            missing_list.append("US10Y")
        if vix_flag is None:
            missing_list.append("VIX")
    return RecessionWarningStatus(
        state="UNKNOWN",
        triggers=(),
        missing=tuple(missing_list),
    )


async def is_covered_call_unlock_allowed() -> bool:
    """判斷當前是否允許解鎖 Covered Call。

    RECESSION_WARNING = 薩姆規則 >= 0.5，或 (US10Y > 4.5% 且 VIX > 20)。任一輸入
    未知或過期時以三值邏輯判定，只有在能確定「非衰退」時才放行，無法排除衰退時
    fail-closed 回傳 False。
    """
    from database import get_kv_cache_fresh
    from services.market_data_service import get_quote, get_vix_spot_strict
    from market_analysis.index_microstructure import fetch_core_macro_metrics

    # 1. 取得薩姆規則指標 (月度資料，套用 45 天時效上限)。薩姆值可為 0
    # 或負值 (失業率低於前 12 個月低點)，是有效讀值，不可當成缺值。
    sahm_rule = _optional_finite_float(
        await asyncio.to_thread(
            get_kv_cache_fresh, "macro_sahm_rule", MACRO_SAHM_CACHE_MAX_AGE_SECONDS
        )
    )
    if sahm_rule is None:
        try:
            core_data = await fetch_core_macro_metrics()
            if isinstance(core_data, dict) and not core_data.get("_is_fallback"):
                sahm_rule = _optional_finite_float(core_data.get("sahm_rule"))
        except Exception:
            sahm_rule = None

    # 2. 取得國債收益率 (即時 quote，退回具 3 天時效上限的 KV 快取)
    us10y: Optional[float] = None
    try:
        q = await get_quote("^TNX")
        if isinstance(q, dict):
            us10y = _optional_positive_float(q.get("c"))
    except Exception:
        us10y = None
    if us10y is None:
        us10y = _optional_positive_float(
            await asyncio.to_thread(
                get_kv_cache_fresh, "macro_us10y", MACRO_US10Y_CACHE_MAX_AGE_SECONDS
            )
        )
    us10y = normalize_us10y_pct(us10y)

    # 3. VIX 一律走嚴格即時抓取 (未知為 None)
    try:
        vix = await get_vix_spot_strict()
    except Exception:
        vix = None

    status = evaluate_recession_warning(sahm_rule, us10y, vix)
    if status.state == "WARNING":
        logger.warning(
            "Covered Call 解鎖衰退閘門觸發 (%s)：sahm=%s us10y=%s vix=%s",
            "；".join(status.triggers),
            sahm_rule,
            us10y,
            vix,
        )
    elif status.state == "UNKNOWN":
        logger.warning(
            "Covered Call 解鎖衰退閘門資料不足 (fail-closed，缺少：%s)："
            "sahm=%s us10y=%s vix=%s",
            "、".join(status.missing),
            sahm_rule,
            us10y,
            vix,
        )
    return status.cc_unlock_allowed


# 安全提領紅線（規格：docs/macro_sentiment/01_macro_escape_top_matrix.md §2.6）
SAFETY_PAYOUT_BASE: float = 13000.0  # 常態
SAFETY_PAYOUT_EVENT_WEEK: float = 16500.0  # 4 天內有 FOMC／CPI／PCE
SAFETY_PAYOUT_LIQUIDITY_STRESS: float = 18000.0  # RRP 30 日變動率 > 20%
# RRP 30 日變動率門檻（百分比，edge `rrp_change_30d` 一律為百分比）
RRP_CHANGE_30D_STRESS_PCT: float = 20.0
# RRP 餘額小基數門檻（十億美元）：低於此值時百分比變動失真，不觸發
RRP_MATERIAL_BALANCE_BILLIONS: float = 20.0


def get_safety_payout_threshold() -> float:
    """獲取安全提領/賠付紅線。"""
    from database import get_kv_cache

    # edge `/api/v1/scrape/macro/core_metrics` 的 rrp_change_30d 一律是百分比
    # （(rrp - past) / past × 100）。不再相容「小數比例」：+0.5% 會被誤讀成 +50%。
    rrp_change_raw = get_kv_cache("macro_rrp_change_30d")
    try:
        rrp_change = float(rrp_change_raw) if rrp_change_raw is not None else 0.0
    except (ValueError, TypeError):
        rrp_change = 0.0
    rrp_current = get_kv_cache("macro_rrp")

    # 排除極低水位 (RRP < $20B) 下小基數引起的百分比失真虛警。
    # 歷史高峰為 $2.5T，當前常態趨近 0 ($1.0B 左右)，微幅變動 $0.8B 即會造成 +400% 百分比跳升。
    # 只有當 RRP 餘額具備實質規模 (>= $20B) 時，百分比劇變才代表系統級流動性衝擊。
    # 餘額未知時保守視為具實質規模（不因缺值放寬紅線）。
    has_material_rrp = True
    if rrp_current is not None:
        try:
            has_material_rrp = float(rrp_current) >= RRP_MATERIAL_BALANCE_BILLIONS
        except (ValueError, TypeError):
            has_material_rrp = True

    if has_material_rrp and rrp_change > RRP_CHANGE_30D_STRESS_PCT:
        # 發生實質流動性結構異常，拉高保留現金底線至最高戒備狀態
        return SAFETY_PAYOUT_LIQUIDITY_STRESS

    try:
        from database.calendar_cache import read_macro_events_between
        from datetime import datetime, timedelta

        start_date = datetime.now().strftime("%Y-%m-%d")
        end_date = (datetime.now() + timedelta(days=4)).strftime("%Y-%m-%d")
        events = read_macro_events_between(start_date, end_date)
        for ev in events:
            name = ev.get("event", "").upper()
            if "FOMC" in name or "CPI" in name or "PCE" in name:
                return SAFETY_PAYOUT_EVENT_WEEK
    except Exception as e:
        import logging

        logging.getLogger(__name__).warning(
            f"動態閾值查詢總經事件失敗，保守套用事件週紅線 (fail-closed): {e}"
        )
        return SAFETY_PAYOUT_EVENT_WEEK

    return SAFETY_PAYOUT_BASE
