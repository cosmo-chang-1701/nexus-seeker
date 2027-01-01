from dataclasses import dataclass, field
from typing import Any, Optional
from services import market_data_service
from services.market_data_service import get_option_chain
from database.connection import execute_write_many_async
import pandas as pd
import logging
import asyncio
from datetime import datetime
from typing import List, Dict
from .greeks import calculate_greeks
from .option_quote import resolve_option_mid
import market_time

from models.quant import MacroRiskMetrics
from services.hy_oas_service import get_hy_oas_state
from .hy_oas_throttle import HyOasState
from .dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    LEVERAGED_LONG_ETF_LEVERAGE,
)
from .risk_engine import (
    evaluate_defense_status as evaluate_defense_status_core,
    BETA_HISTORY_PERIOD,
    calculate_beta,  # noqa: F401  (re-export：reports.py 等既有匯入路徑)
    calculate_beta_strict,
    get_macro_risk_metrics as get_macro_risk_metrics_core,
    analyze_sector_correlation as analyze_sector_correlation_core,
)
from .margin import calculate_option_margin
from .report_formatter import (
    format_position_report,
    format_macro_risk_report as format_macro_risk_report_core,
    format_correlation_report as format_correlation_report_core,
)

logger = logging.getLogger(__name__)


@dataclass
class PortfolioStatusResult:
    """盤後結算結果：報告文字，加上本次計算的風險指標與逐部位摘要。"""

    report_lines: List[str]
    metrics: Optional[MacroRiskMetrics]  # SPY 現價缺失時為 None
    positions: List[Dict[str, Any]] = field(default_factory=list)


async def run_portfolio_status(
    portfolio_rows: Any, user_capital: float = 50000.0
) -> PortfolioStatusResult:
    """執行盤後結算並回傳報告行、風險指標與逐部位摘要。"""
    if not portfolio_rows:
        return PortfolioStatusResult(report_lines=[], metrics=None, positions=[])

    analyzer = PortfolioStatusOrchestrator(user_capital)
    report_lines = await analyzer.run(portfolio_rows)
    return PortfolioStatusResult(
        report_lines=report_lines,
        metrics=analyzer.metrics,
        positions=analyzer.positions,
    )


async def check_portfolio_status_logic(
    portfolio_rows: Any, user_capital: float = 50000.0
) -> List[str]:
    """
    [Facade] 盤後動態結算與風險管線編排者 (Orchestrator)
    """
    return (await run_portfolio_status(portfolio_rows, user_capital)).report_lines


class PortfolioStatusOrchestrator:
    """
    負責協調資料獲取、風險計算與報告生成的編排類。
    """

    def __init__(self, user_capital: float):
        self.user_capital = user_capital
        self.today = datetime.now().date()
        # SPY 現價未知時為 None（不再以 500 冒充）：Beta-Delta 無法換算，
        # 報告標示「資料不足」。
        self.spy_price: Optional[float] = None
        self.spy_hist = pd.DataFrame()
        self.stock_hist_map: Dict[str, pd.DataFrame] = {}
        self.report_lines: List[str] = []
        # 資料品質旗標：於報告尾端彙總標示。
        self.beta_estimated_symbols: List[str] = []
        self.dividend_unknown_symbols: List[str] = []
        self.missing_quote_contracts: List[str] = []

        self.total_beta_delta = 0.0
        self.total_theta = 0.0
        self.total_margin_used = 0.0
        self.total_gamma = 0.0
        self.total_vega = 0.0
        self.total_vanna = 0.0

        # 本次結算產出的風險指標與逐部位摘要（供 LLM raw_data 使用）
        self.metrics: Optional[MacroRiskMetrics] = None
        self.positions: List[Dict[str, Any]] = []

    @staticmethod
    def _position_summary(
        symbol: Any,
        opt_type: Any,
        quantity: Any,
        dte: Optional[int],
        iv: Optional[float],
        iv_rank: Optional[float],
        pnl_pct: Optional[float],
    ) -> Dict[str, Any]:
        """組裝單一部位的摘要（IV / IVR / 損益皆可為 None）。"""
        kind = str(opt_type).lower()
        return {
            "symbol": symbol,
            "type": "STOCK" if kind == "stock" else kind.upper(),
            "direction": "BTO" if quantity >= 0 else "STO",
            "quantity": quantity,
            "dte": dte,
            "iv_pct": round(iv * 100, 1) if iv is not None and iv > 0 else None,
            "iv_rank_pct": round(iv_rank, 1) if iv_rank is not None else None,
            "pnl_pct": round(pnl_pct * 100, 2) if pnl_pct is not None else None,
        }

    async def run(self, portfolio_rows: Any) -> List[str]:
        # 1. 預處理：批次下載資料
        await self._prepare_market_data(portfolio_rows)

        # 2. 按標的分群處理
        positions_by_symbol: dict[str, list[Any]] = {}
        for row in portfolio_rows:
            positions_by_symbol.setdefault(row[0], []).append(row)

        # 3. 遍歷部位計算風險
        for symbol, rows in positions_by_symbol.items():
            await self._process_symbol_positions(symbol, rows)

        # 4. 生成宏觀與相關性報告
        await self._append_final_reports(positions_by_symbol)

        return self.report_lines

    async def _prepare_market_data(self, portfolio_rows: Any) -> None:
        """下載所有必要的行情資料。

        Beta 需要 >= 90 個交易日的日線 (BETA_HISTORY_PERIOD = 1y)；過去的
        "90d" 只有約 62 根，扣除缺值後常落到 60 筆門檻以下，Beta 被靜默設為 1.0。
        """
        unique_symbols = sorted(list(set([row[0] for row in portfolio_rows])))
        all_targets = unique_symbols + ["SPY"]

        tasks = {
            sym: market_data_service.get_history_df(sym, BETA_HISTORY_PERIOD)
            for sym in all_targets
        }
        results = await asyncio.gather(*tasks.values())

        for sym, df in zip(tasks.keys(), results):
            if df.empty:
                continue
            if sym == "SPY":
                self.spy_hist = df
                self.spy_price = float(df["Close"].iloc[-1])
            else:
                self.stock_hist_map[sym] = df

        # 盤後以即時報價為準 (16:15 後即為當日收盤)；抓不到才沿用日線收盤。
        try:
            spy_quote = await market_data_service.get_quote("SPY")
            spy_live = float(spy_quote.get("c") or 0.0) if spy_quote else 0.0
            if spy_live > 0:
                self.spy_price = spy_live
        except Exception as e:
            logger.debug(f"盤後報告 SPY 即時報價抓取失敗，沿用日線收盤: {e}")

    def _weight_factor(self, beta: float, stock_price: float) -> Optional[float]:
        if self.spy_price is None or self.spy_price <= 0:
            return None
        return beta * (stock_price / self.spy_price)

    async def _process_symbol_positions(self, symbol: Any, rows: Any):  # type: ignore
        """處理單一標下的所有持倉。"""
        try:
            stock_hist = self.stock_hist_map.get(symbol, pd.DataFrame())
            stock_info = await self._get_stock_info(symbol, stock_hist)
            current_stock_price = stock_info["price"]
            dividend_yield = stock_info["dividend_yield"]
            beta = stock_info["beta"]

            iv_metrics = None
            try:
                from market_analysis.sentiment_engine import SentimentEngine

                iv_metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(
                    symbol
                )
            except Exception as e:
                logger.error(f"獲取 {symbol} IV指標失敗: {e}")
            # IVR 未知時為 None → 報告顯示 `--`（過去顯示 0.0%）。
            iv_rank_val: Optional[float] = (
                iv_metrics.iv_rank
                if (iv_metrics and iv_metrics.iv_rank is not None)
                else None
            )

            option_chains_cache = {}
            weight_factor = self._weight_factor(beta, current_stock_price)

            for row in rows:
                _, opt_type, strike, expiry, entry_price, quantity, stock_cost, *_ = row

                # 🚀 處理現貨持倉 (HOLDING / STOCK)
                if str(opt_type).lower() == "stock" or expiry == "PERPETUAL":
                    current_price = current_stock_price
                    # 空頭現貨 (quantity < 0) 的損益方向相反：價格下跌才是獲利。
                    # 與下方選擇權分支既有的空頭 P&L 反轉處理對稱。
                    stock_pnl: Optional[float]
                    if entry_price > 0 and current_price > 0:
                        stock_pnl = (
                            (entry_price - current_price) / entry_price
                            if quantity < 0
                            else (current_price - entry_price) / entry_price
                        )
                    elif entry_price > 0:
                        stock_pnl = None  # 現價未知
                    else:
                        stock_pnl = 0.0
                    stock_weighted_delta: Optional[float] = (
                        (quantity / 100.0) * 100 * weight_factor
                        if weight_factor is not None
                        else None
                    )
                    if stock_weighted_delta is not None:
                        self.total_beta_delta += float(stock_weighted_delta)
                    # 空頭現貨佔用 Reg-T 初始保證金；多頭回傳 0.0。不計入的話
                    # 一個純空頭帳戶的 portfolio_heat 會顯示 0%，使 30%/50% 的
                    # 熱度煞車完全失效。
                    self.total_margin_used += calculate_option_margin(
                        "stock",
                        0.0,
                        current_stock_price,
                        0.0,
                        int(quantity),
                        stock_cost,
                    )
                    self.report_lines.append(
                        format_position_report(
                            symbol,
                            "PERPETUAL",
                            entry_price,
                            "stock",
                            "",
                            entry_price,
                            current_price if current_price > 0 else None,
                            stock_pnl,
                            0,
                            stock_weighted_delta,
                            "HOLD",
                            quantity=quantity,
                            iv=None,
                            iv_rank=iv_rank_val,
                        )
                    )
                    self.positions.append(
                        self._position_summary(
                            symbol,
                            "stock",
                            quantity,
                            None,
                            None,
                            iv_rank_val,
                            stock_pnl,
                        )
                    )
                    continue

                if expiry not in option_chains_cache:
                    # 現有持倉可能是遠價外/價內合約，或建倉後現價已大幅偏移，
                    # 故不裁減履約價範圍 (prune_pct=None)，避免真實持倉的合約
                    # 憑空從鏈中消失、破壞 Greeks/P&L 計算。
                    option_chains_cache[expiry] = await get_option_chain(
                        symbol, expiry, prune_pct=None
                    )

                chain = option_chains_cache[expiry]
                if chain is None:
                    continue
                calls, puts = chain.calls, chain.puts
                chain_data = calls if opt_type == "call" else puts

                if chain_data.empty:
                    continue
                contract = chain_data[(chain_data["strike"] - strike).abs() < 0.01]
                if contract.empty:
                    continue

                c_row = contract.iloc[0]
                # 現價一律用 bid/ask 中間價 (與 get_option_chain_mid_iv 同一規則)，
                # 不再用可能是數日前成交的 lastPrice。
                mid, quote_source = resolve_option_mid(
                    c_row.get("bid", 0.0), c_row.get("ask", 0.0)
                )
                current_opt_price: Optional[float] = mid if mid > 0 else None
                price_note = " (ask/2 估)" if quote_source == "ASK_HALF" else ""
                iv = float(c_row.get("impliedVolatility", 0.0) or 0.0)

                dte_days = market_time.days_to_expiry_et(expiry)
                t_years = market_time.years_to_expiry(expiry)

                greeks = calculate_greeks(
                    opt_type, current_stock_price, strike, t_years, iv, dividend_yield
                )
                margin = calculate_option_margin(
                    opt_type,
                    strike,
                    current_stock_price,
                    current_opt_price if current_opt_price is not None else 0.0,
                    quantity,
                    stock_cost,
                )
                self.total_margin_used += margin

                spx_weighted_delta: Optional[float] = None
                if weight_factor is not None:
                    opt_weighted_delta: float = (
                        greeks["delta"] * quantity * 100 * weight_factor
                    )
                    spx_weighted_delta = opt_weighted_delta
                    self.total_beta_delta += opt_weighted_delta
                    pos_gamma = greeks["gamma"] * quantity * 100
                    self.total_gamma += pos_gamma * (weight_factor**2)
                    # Vanna（維持 Beta 加權）
                    self.total_vanna += greeks["vanna"] * quantity * 100 * weight_factor

                # Vega 不做 Beta 加權：定義為「IV 每 +1 點的美元損益」，
                # 且不依賴 SPY 現價。
                self.total_vega += greeks["vega"] * quantity * 100

                # py_vollib 的 analytical theta 已是「每日」值 (原始碼內已除以
                # 365)，不可再除一次——過去重複除 365 使 Theta 被縮小 365 倍。
                daily_theta = greeks["theta"] * quantity * 100
                self.total_theta += daily_theta

                pnl_pct: Optional[float] = None
                if current_opt_price is not None and entry_price > 0:
                    pnl_pct = (
                        (entry_price - current_opt_price) / entry_price
                        if quantity < 0
                        else (current_opt_price - entry_price) / entry_price
                    )
                else:
                    self.missing_quote_contracts.append(
                        f"{symbol} {expiry} {strike}{str(opt_type)[:1].upper()}"
                    )
                status = (
                    evaluate_defense_status_core(
                        quantity, opt_type, pnl_pct, greeks["delta"], dte_days
                    )
                    if pnl_pct is not None
                    else "⚪ 報價缺失，暫不評估"
                )
                cc_tag = " 🛡️(CC)" if (opt_type == "call" and stock_cost > 0.0) else ""

                self.report_lines.append(
                    format_position_report(
                        symbol,
                        expiry,
                        strike,
                        opt_type,
                        cc_tag,
                        entry_price,
                        current_opt_price,
                        pnl_pct,
                        dte_days,
                        spx_weighted_delta,
                        status,
                        quantity=quantity,
                        iv=iv,
                        iv_rank=iv_rank_val,
                        price_note=price_note,
                    )
                )
                self.positions.append(
                    self._position_summary(
                        symbol,
                        opt_type,
                        quantity,
                        dte_days,
                        iv,
                        iv_rank_val,
                        pnl_pct,
                    )
                )
        except Exception as e:
            logger.error(f"Symbol {symbol} 處理失敗: {e}", exc_info=True)

    async def _get_stock_info(self, symbol: str, stock_hist: Any) -> Any:
        """獲取標的價格、Beta 與股息率。

        Beta 算不出來 (資料不足) 時以 1.0 估算並記入 beta_estimated_symbols；
        股息率未知時以 0.0 計算並記入 dividend_unknown_symbols——兩者都在報告
        尾端標示，不再默默冒充真實值 (過去 ETF 股息率一律寫死 1.5%)。
        """
        price = 0.0
        try:
            quote = await market_data_service.get_quote(symbol)
            price = float(quote.get("c", 0.0) or 0.0) if quote else 0.0
        except Exception as e:
            logger.debug(f"[{symbol}] 即時報價抓取失敗: {e}")
        if price <= 0 and not stock_hist.empty:
            price = float(stock_hist["Close"].iloc[-1])

        try:
            dividend_val = await market_data_service.get_dividend_yield_strict(symbol)
        except Exception:
            dividend_val = None
        if dividend_val is None:
            self.dividend_unknown_symbols.append(symbol)
            dividend_yield = 0.0
        else:
            dividend_yield = dividend_val

        sym_upper = symbol.upper()
        if sym_upper in CASH_EQUIVALENT_SYMBOLS:
            beta_val = 0.0
        else:
            beta_strict = calculate_beta_strict(stock_hist, self.spy_hist)
            if beta_strict is None:
                self.beta_estimated_symbols.append(symbol)
                beta_val = LEVERAGED_LONG_ETF_LEVERAGE.get(sym_upper, 1.0)
            else:
                beta_val = beta_strict

        return {"price": price, "dividend_yield": dividend_yield, "beta": beta_val}

    async def _append_final_reports(self, positions_by_symbol: Any):  # type: ignore
        """追加宏觀風險與相關性報告。"""
        if self.spy_price is None or self.spy_price <= 0:
            self.report_lines.append(
                "⚠️ **SPY 現價資料不足**：無法換算 Beta-Delta 曝險，本次略過宏觀風險報告。\n"
            )
        else:
            metrics = get_macro_risk_metrics_core(
                self.total_beta_delta,
                self.total_theta,
                self.total_margin_used,
                self.total_gamma,
                self.user_capital,
                self.spy_price,
                total_vega=self.total_vega,
                total_vanna=self.total_vanna,
            )
            self.metrics = metrics
            hy_oas_state: Optional[HyOasState] = None
            try:
                hy_oas_state = await get_hy_oas_state()
            except Exception as exc:
                logger.warning(f"讀取 HY OAS 節流閥狀態失敗，略過報告頂部顯示: {exc}")
            self.report_lines.extend(
                format_macro_risk_report_core(
                    metrics, self.spy_price, hy_oas_state=hy_oas_state
                )
            )

        quality_notes: List[str] = []
        if self.missing_quote_contracts:
            quality_notes.append(
                "報價缺失 (未計入損益)："
                + "、".join(sorted(set(self.missing_quote_contracts)))
            )
        if self.beta_estimated_symbols:
            quality_notes.append(
                "Beta 資料不足 (暫以 1.0 估算)："
                + "、".join(sorted(set(self.beta_estimated_symbols)))
            )
        if self.dividend_unknown_symbols:
            quality_notes.append(
                "股息率未知 (Greeks 以 0% 計算)："
                + "、".join(sorted(set(self.dividend_unknown_symbols)))
            )
        if quality_notes:
            self.report_lines.append(
                "⚠️ **資料品質提示**\n"
                + "\n".join(f" └─ {n}" for n in quality_notes)
                + "\n"
            )

        symbols = list(positions_by_symbol.keys())
        high_corr_pairs = await analyze_sector_correlation_core(symbols)
        self.report_lines.extend(
            format_correlation_report_core(high_corr_pairs, len(symbols))
        )


async def refresh_portfolio_greeks(
    user_id: int | None = None, manager: Any = None
) -> Any:
    """
    [Unified Asset Lifecycle] 重新整理 Assets 表中所有資產的希臘字母數據。
    包含：TRADE (期權) 與 HOLDING (現貨)。

    - Beta 以 1y 日線計算 (過去用 5d，Beta 永遠是 1.0)；算不出來時以 1.0 估算
      並在 metadata 寫入 `beta_estimated=True`。
    - SPY 現價未知時不更新任何 weighted_delta (不再以 670 冒充)。
    - 期權報價或 IV 失敗時不再保留舊 Greeks 而無標示：寫入 `greeks_stale=True`。
    """
    try:
        from services.asset_manager import AssetManager
        from models.asset import ContextType, TradeMetadata, HoldingMetadata
        from py_vollib.black_scholes_merton.implied_volatility import implied_volatility
        import json

        if manager is None:
            manager = AssetManager()
        # 取得所有非 WATCH 的資產
        query = "SELECT * FROM assets WHERE context_type IN ('TRADE', 'HOLDING')"
        params = []
        if user_id:
            query += " AND user_id = ?"
            params.append(user_id)

        assets_to_update = []
        unique_symbols = set()

        conn = manager._get_conn()
        try:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
        finally:
            conn.close()

        for row in rows:
            data = dict(row)
            data["metadata"] = json.loads(data["metadata"]) if data["metadata"] else {}
            from models.asset import Asset

            asset = Asset(**data)
            assets_to_update.append(asset)
            unique_symbols.add(asset.symbol)

        if not unique_symbols:
            return

        spy_df = await market_data_service.get_history_df("SPY", BETA_HISTORY_PERIOD)
        spy_price: Optional[float] = None
        try:
            spy_quote = await market_data_service.get_quote("SPY")
            spy_live = float(spy_quote.get("c") or 0.0) if spy_quote else 0.0
            if spy_live > 0:
                spy_price = spy_live
        except Exception as e:
            logger.debug(f"refresh_portfolio_greeks SPY 報價失敗: {e}")
        if spy_price is None and not spy_df.empty:
            spy_price = float(spy_df["Close"].iloc[-1])
        if spy_price is None or spy_price <= 0:
            logger.warning(
                "refresh_portfolio_greeks：SPY 現價未知，略過本輪 Greeks 更新 (不以 670 冒充)"
            )
            return

        # 各標的的日線、報價、股息率並行抓取 (Semaphore(3) 限流，同其他背景
        # 掃描)：Hedge Monitor 在 VIX spike 時會為每位使用者呼叫本函式，逐一
        # 序列 await 會讓 N 個標的累積 3N 次網路往返。
        sem = asyncio.Semaphore(3)

        async def _load_stock(sym: str) -> tuple[str, Dict[str, Any]]:
            async with sem:
                df, quote, div_val = await asyncio.gather(
                    market_data_service.get_history_df(sym, BETA_HISTORY_PERIOD),
                    market_data_service.get_quote(sym),
                    market_data_service.get_dividend_yield_strict(sym),
                )
            price = float(quote.get("c") or 0.0) if quote else 0.0
            if price <= 0 and not df.empty:
                price = float(df["Close"].iloc[-1])
            sym_upper = sym.upper()
            beta_val: Optional[float]
            if sym_upper in CASH_EQUIVALENT_SYMBOLS:
                beta_val = 0.0
            else:
                beta_val = calculate_beta_strict(df, spy_df)
            return sym, {
                "price": price,
                "beta": LEVERAGED_LONG_ETF_LEVERAGE.get(sym_upper, 1.0)
                if beta_val is None
                else beta_val,
                "beta_estimated": beta_val is None,
                "div_yield": 0.0 if div_val is None else div_val,
            }

        stock_data: Dict[str, Dict[str, Any]] = dict(
            await asyncio.gather(*(_load_stock(sym) for sym in unique_symbols))
        )

        # 🚀 構建 HOLDING 現貨成本 Map
        holding_map = {}
        for asset in assets_to_update:
            if asset.context_type == ContextType.HOLDING:
                holding_map[(asset.user_id, asset.symbol.upper())] = float(
                    asset.metadata.get("avg_cost", 0.0)
                )

        # ⚠️ 這個迴圈每輪都 `await get_option_chain_mid_iv(...)`（網路請求）。
        # 改寫前它整段跑在一個開啟的連線內，而且第一筆 UPDATE 就會開啟寫入交易，
        # 等於在 N 次網路往返期間**持續持有 SQLite 寫入鎖**——寫入佇列的 worker
        # 只能乾等，正是 `database is locked` 與心跳阻塞的來源之一。
        # 現在先把結果蒐集到記憶體，最後再一次性批次寫入。
        pending_updates: list[tuple[str, Any]] = []
        for asset in assets_to_update:
            s_info = stock_data.get(asset.symbol)
            if not s_info or s_info["price"] <= 0:
                continue

            weight_factor = s_info["beta"] * (s_info["price"] / spy_price)

            if asset.context_type == ContextType.TRADE:
                trade_meta = TradeMetadata(**asset.metadata)
                # 🚀 自動抓取目前持倉數據中的平均成本 (stock_cost)
                trade_meta.stock_cost = holding_map.get(
                    (asset.user_id, asset.symbol.upper()), trade_meta.stock_cost
                )
                mid, iv_raw, _bid, _ask = await get_option_chain_mid_iv(
                    asset.symbol,
                    trade_meta.expiry,
                    trade_meta.strike,
                    trade_meta.opt_type,
                )

                t_years = market_time.years_to_expiry(trade_meta.expiry)
                iv = iv_raw
                if iv <= 0.001 and mid > 0:
                    try:
                        from config import RISK_FREE_RATE

                        # py_vollib BSM 簽名為 (price, S, K, t, r, q, flag)；過去
                        # 漏傳 q，flag 落到 q 的位置而永遠拋例外，IV 反推從未成功。
                        iv = implied_volatility(
                            mid,
                            s_info["price"],
                            trade_meta.strike,
                            t_years,
                            RISK_FREE_RATE,
                            s_info["div_yield"],
                            trade_meta.opt_type[0],
                        )
                    except Exception as e:
                        logger.warning(f"[{asset.symbol}] IV 反推失敗 (mid={mid}): {e}")
                        iv = iv_raw

                if iv <= 0:
                    # 報價/IV 皆不可得：保留舊 Greeks 但明確標示過期。
                    trade_meta.greeks_stale = True
                    pending_updates.append((trade_meta.model_dump_json(), asset.id))
                    continue

                greeks = calculate_greeks(
                    trade_meta.opt_type,
                    s_info["price"],
                    trade_meta.strike,
                    t_years,
                    iv,
                    s_info["div_yield"],
                )

                trade_meta.delta = round(float(greeks["delta"]), 6)
                trade_meta.weighted_delta = round(
                    greeks["delta"] * trade_meta.quantity * 100 * weight_factor, 4
                )
                # 每部位每日 Theta (vollib theta 已是每日值)。
                trade_meta.theta = round(greeks["theta"] * trade_meta.quantity * 100, 4)
                trade_meta.gamma = round(
                    greeks["gamma"] * trade_meta.quantity * 100 * (weight_factor**2),
                    6,
                )
                trade_meta.vega = round(
                    greeks["vega"] * trade_meta.quantity * 100 * weight_factor, 4
                )
                trade_meta.vanna = round(
                    greeks["vanna"] * trade_meta.quantity * 100 * weight_factor, 4
                )
                trade_meta.greeks_stale = False
                trade_meta.beta_estimated = bool(s_info["beta_estimated"])

                pending_updates.append((trade_meta.model_dump_json(), asset.id))

            elif asset.context_type == ContextType.HOLDING:
                holding_meta = HoldingMetadata(**asset.metadata)
                # 現貨 Delta 為 1.0
                holding_meta.weighted_delta = round(
                    1.0 * holding_meta.quantity * weight_factor, 4
                )
                holding_meta.beta_estimated = bool(s_info["beta_estimated"])
                pending_updates.append((holding_meta.model_dump_json(), asset.id))

        if pending_updates:
            await execute_write_many_async(
                [
                    (
                        "UPDATE assets SET metadata = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        pending_updates,
                        True,
                    )
                ]
            )

    except Exception as e:
        logger.error(f"refresh_portfolio_greeks 失敗: {e}", exc_info=True)


async def get_option_chain_quote(
    symbol: Any, expiry: Any, strike: Any, opt_type: Any, force_live: bool = False
) -> Dict[str, Any]:
    """回傳單一合約報價 `{mid, iv, bid, ask, source}`。

    source 為 "MID" | "ASK_HALF" | "MISSING"（見 resolve_option_mid）；找不到
    合約、opt_type 非 call／put（不分大小寫）或例外時 mid=0.0、source="MISSING"。
    force_live=True 時略過 Edge Snapshot 與 60 秒快取（見 get_option_chain）。
    """
    missing: Dict[str, Any] = {
        "mid": 0.0,
        "iv": 0.0,
        "bid": 0.0,
        "ask": 0.0,
        "source": "MISSING",
    }
    side = str(opt_type or "").strip().lower()
    if side not in ("call", "put"):
        return missing
    try:
        opt_chain = await get_option_chain(
            symbol, expiry, prune_pct=None, force_live=force_live
        )
        if opt_chain is None:
            return missing
        chain = opt_chain.calls if side == "call" else opt_chain.puts
        # 彈性匹配：尋找最接近的履約價 (防止浮點數誤差)
        contract = chain[(chain["strike"] - strike).abs() < 0.01]

        if not contract.empty:
            c = contract.iloc[0]
            bid = float(c.get("bid", 0.0) or 0.0)
            ask = float(c.get("ask", 0.0) or 0.0)
            mid, source = resolve_option_mid(bid, ask)
            iv = float(c.get("impliedVolatility", 0.0) or 0.0)
            return {"mid": mid, "iv": iv, "bid": bid, "ask": ask, "source": source}
    except Exception as e:
        logger.debug(f"get_option_chain_quote 異常: {e}")
    return missing


async def get_option_chain_mid_iv(symbol: Any, expiry: Any, strike: Any, opt_type: Any):  # type: ignore
    """回傳 (mid, iv, bid, ask)。bid/ask 為合約原始報價 (供流動性點差判斷用，
    非 mid)；找不到匹配合約、報價缺失或例外時 mid=0.0——呼叫端必須把
    mid<=0 視為「報價缺失」而非價格 0。需要報價來源 (ask/2 估) 時改用
    get_option_chain_quote()。"""
    q = await get_option_chain_quote(symbol, expiry, strike, opt_type)
    return q["mid"], q["iv"], q["bid"], q["ask"]
