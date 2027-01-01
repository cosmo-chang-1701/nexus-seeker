import asyncio
import logging
import math
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

import market_time
from market_analysis import ddp_rules as rules
from services import market_data_service
from services.market_data_service import fundamentals as _fundamentals

_NY_TZ = ZoneInfo("America/New_York")
_TRANSIENT_PREFIX = "資料暫不可用"
_PE_HISTORY_QUARTERS = 12
_PE_HISTORY_MIN_QUARTERS = 8
_PE_UPPER_CAP = 500.0
_EPS_GROWTH_MIN = 0.15
_REV_GROWTH_FALLBACK_MIN = 0.10
_TTM_QUARTERS = 4
_REVISION_MAX_AGE_DAYS = 7
_DOUBLE_BEAT_QUARTERS = 2
_EXCLUDED_SECTORS = ("Energy", "Basic Materials")
_FISCAL_QUARTER_RE = re.compile(r"(\d{4})-Q([1-4])")

# 等級高低：同一財季已有同級或更高級時，不再寫入訊號歷史、也不再發送給該使用者
_TIER_RANK: Dict[str, int] = {
    rules.WATCHLIST: 0,
    rules.ACTIONABLE_LOCKED: 1,
    rules.ACTIONABLE: 2,
}

logger = logging.getLogger(__name__)


def tier_covered(sent_tiers: set[str], level: str) -> bool:
    """已送過同級或更高級時回傳 True。"""
    return any(_TIER_RANK.get(tier, 0) >= _TIER_RANK[level] for tier in sent_tiers)


def _finite_number(value: Any) -> Optional[float]:
    """有限浮點數；None、無法轉換、NaN、Infinity（含字串）一律回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _cell(frame: pd.DataFrame, row: str, column: int) -> Optional[float]:
    if row not in frame.index or frame.shape[1] <= column:
        return None
    return _finite_number(frame.loc[row].iloc[column])


def _ttm_sum(frame: pd.DataFrame, row: str, columns: List[Any]) -> Optional[float]:
    """指定四個財季欄位的合計；任一季缺欄或缺值回 None。"""
    if len(columns) < _TTM_QUARTERS or row not in frame.index:
        return None
    total = 0.0
    for column in columns:
        if column not in frame.columns:
            return None
        value = _finite_number(frame.at[row, column])
        if value is None:
            return None
        total += value
    return total


def _margin_expanding(
    q_inc: pd.DataFrame, row: str, rev_curr: float, rev_year_ago: float
) -> Optional[bool]:
    """利潤率 YoY 是否擴張（第 0 欄對第 4 欄）；缺值回 None。"""
    curr, prior = _cell(q_inc, row, 0), _cell(q_inc, row, 4)
    if curr is None or prior is None or rev_curr <= 0 or rev_year_ago <= 0:
        return None
    return curr / rev_curr > prior / rev_year_ago


def _quarter_index(fiscal_period: str) -> Optional[int]:
    match = _FISCAL_QUARTER_RE.fullmatch(fiscal_period)
    if match is None:
        return None
    return int(match.group(1)) * 4 + int(match.group(2))


class DDPInspector:
    """
    Davis Double Play (DDP) Detection Engine v2.0.
    Formula: Price = EPS * P/E
    硬門檻（依序，便宜的先做）：
    1. 產業排除、季報完整
    2. EPS YoY >= 15%、營收加速
    3. TTM P/E 歷史 >= 8 季、0 < Forward P/E < TTM P/E、P/E 分位 <= 25
    4. 最新一季營業現金流 > 0
    評分與分級規則見 `market_analysis/ddp_rules.py`。
    """

    def __init__(self, bot: Any = None):
        self.bot = bot
        # 最近一次 inspect_symbol 未通過的原因（symbol → 繁中原因），供 /x 揭露；
        # inspect_symbol 的回傳型別不變，避免動到 run_scan 與其他呼叫端。
        self.last_fail_reason: Dict[str, str] = {}
        # run_scan 專用記憶：symbol → (美東日期|最近完成交易日, 結果, 失敗原因)。
        # 季報一季才變一次，排程每 15 分鐘重抓 Yahoo 沒有意義；inspect_symbol 不使用。
        self._daily_memo: Dict[str, Tuple[str, Optional[Dict[str, Any]], str]] = {}

    def _fail(self, symbol: str, reason: str) -> None:
        self.last_fail_reason[symbol] = reason

    async def run_scan(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """執行 DDP 掃描並回傳符合條件的標的"""
        results = []
        # 收盤後技術面換日，記憶鍵須含最近完成交易日
        stamp = (
            f"{datetime.now(_NY_TZ).strftime('%Y%m%d')}|"
            f"{market_time.get_last_completed_trading_date()}"
        )
        for sym in symbols:
            memo = self._daily_memo.get(sym)
            if memo and memo[0] == stamp:
                if memo[1] and memo[1].get("is_ddp"):
                    results.append(memo[1])
                elif memo[2]:
                    self._fail(sym, memo[2])
                continue
            try:
                report = await self.inspect_symbol(sym)
                reason = self.last_fail_reason.get(sym, "")
                # 日線或 SPY 缺失屬暫時性，不得把降級結果固定到隔日
                degraded = report is not None and (
                    not report.get("technicals_ok", True)
                    or rules.NOTE_NO_SPY in report.get("degraded_fields", [])
                )
                if not degraded and not reason.startswith(_TRANSIENT_PREFIX):
                    # 暫時性失敗不記憶；較早日期的項目被覆蓋，不會無限成長
                    self._daily_memo[sym] = (stamp, report, reason)
                if report and report.get("is_ddp"):
                    results.append(report)
            except Exception as e:
                logger.error(f"DDP 掃描標的 {sym} 失敗: {e}")
            # 避免過快請求
            await asyncio.sleep(0.5)
        return results

    async def _fetch_cashflow(self, symbol: str) -> Optional[pd.DataFrame]:
        """季度現金流量表；例外或空表一律視為暫時性失敗回 None。"""
        try:
            q_cash = await market_data_service.call_yf(
                lambda sym: yf.Ticker(sym).quarterly_cashflow,
                symbol,
                _endpoint="quarterly_cashflow",
            )
            if q_cash is not None and not q_cash.empty:
                return q_cash
            # yfinance 會吞掉抓取錯誤改回空表，不可當成「沒有資料」記憶整天
            self._fail(symbol, "資料暫不可用（現金流抓取失敗）")
        except market_data_service.YahooRateLimitedError:
            self._fail(symbol, "資料暫不可用（Yahoo 限流冷卻中）")
        except market_data_service.YahooEdgeBusyError:
            self._fail(symbol, "資料暫不可用（Yahoo 排隊逾時）")
        except Exception as e:
            logger.info(f"[{symbol}] DDP 現金流抓取失敗: {e}")
            self._fail(symbol, "資料暫不可用（現金流抓取失敗）")
        return None

    async def _daily_history(self, symbol: str) -> pd.DataFrame:
        try:
            return await market_data_service.get_history_df(symbol, period="1y")
        except Exception as e:
            logger.info(f"[{symbol}] DDP 日線抓取失敗: {e}")
            return pd.DataFrame()

    async def _revision_score(self, symbol: str) -> Optional[float]:
        """30 日 EPS 修正分數；逾 7 個日曆日或讀取失敗回 None。"""
        try:
            from database.fundamental_pipeline import get_latest_revision_score

            record = await asyncio.to_thread(get_latest_revision_score, symbol)
            if record is None:
                return None
            recorded = date.fromisoformat(record.trading_date[:10])
            age = (datetime.now(_NY_TZ).date() - recorded).days
            if age > _REVISION_MAX_AGE_DAYS:
                return None
            return _finite_number(record.score_30d)
        except Exception as e:
            logger.warning(f"[{symbol}] DDP EPS 上修讀取失敗: {e}")
            return None

    async def _double_beat(self, symbol: str) -> Optional[bool]:
        """最近兩個連續財季的 EPS 與營收是否皆 Beat；資料不齊回 None。

        最新一季（任何狀態）尚未 PROCESSED 時也回 None，不以更早的兩季代替。
        """
        try:
            from database.fundamental_pipeline import (
                get_latest_earnings_surprise,
                get_recent_processed_earnings_surprises,
            )

            records = await asyncio.to_thread(
                get_recent_processed_earnings_surprises, symbol, _DOUBLE_BEAT_QUARTERS
            )
            if len(records) < _DOUBLE_BEAT_QUARTERS:
                return None
            latest = await asyncio.to_thread(get_latest_earnings_surprise, symbol)
            if latest is None or latest.fiscal_period != records[0].fiscal_period:
                return None
            newer = _quarter_index(records[0].fiscal_period)
            older = _quarter_index(records[1].fiscal_period)
            if newer is None or older is None or newer - older != 1:
                return None
            surprises = [
                _finite_number(value)
                for record in records[:_DOUBLE_BEAT_QUARTERS]
                for value in (record.eps_surprise_pct, record.revenue_surprise_pct)
            ]
            if any(value is None for value in surprises):
                return None
            return all(value is not None and value > 0 for value in surprises)
        except Exception as e:
            logger.warning(f"[{symbol}] DDP 雙 Beat 讀取失敗: {e}")
            return None

    async def inspect_symbol(self, symbol: str) -> Optional[Dict[str, Any]]:
        """分析單一標的是否符合 DDP 條件"""

        def _fetch_info_and_income(sym: str) -> tuple[Dict[str, Any], Any]:
            t = yf.Ticker(sym)
            return t.info, t.quarterly_income_stmt

        self.last_fail_reason.pop(symbol, None)
        try:
            info, q_inc = await market_data_service.call_yf(
                _fetch_info_and_income, symbol, _endpoint="info_income"
            )
        except market_data_service.YahooRateLimitedError:
            # Yahoo 429 冷卻中：fail-safe 回 None，不可讓例外中斷 /x 的 gather 或排程
            logger.info(f"[{symbol}] DDP 略過：Yahoo 限流冷卻中")
            self._fail(symbol, "資料暫不可用（Yahoo 限流冷卻中）")
            return None
        except market_data_service.YahooEdgeBusyError:
            # Yahoo 閘門排隊逾時／佇列已滿：暫時性失敗，同樣 fail-safe 回 None
            logger.info(f"[{symbol}] DDP 略過：Yahoo 請求排隊逾時")
            self._fail(symbol, "資料暫不可用（Yahoo 排隊逾時）")
            return None

        # 1. 產業過濾
        sector = info.get("sector")
        industry = info.get("industry")
        if sector in _EXCLUDED_SECTORS:
            logger.info(f"[{symbol}] DDP Fail: Sector {sector} is highly cyclical")
            self._fail(symbol, "不適用（景氣循環產業）")
            return None

        # 2. 獲取財務報表
        if q_inc.empty:
            logger.info(f"[{symbol}] DDP Fail: quarterly_income_stmt is empty")
            self._fail(symbol, "資料不足（無季報）")
            return None

        try:
            # EPS Momentum Check (YoY)
            if "Diluted EPS" in q_inc.index:
                eps_row, eps_yoy_basis = "Diluted EPS", "稀釋 EPS YoY"
            elif "Basic EPS" in q_inc.index:
                eps_row, eps_yoy_basis = "Basic EPS", "基本 EPS YoY"
            elif "Net Income" in q_inc.index:
                eps_row, eps_yoy_basis = "Net Income", "淨利 YoY（無 EPS 資料）"
            else:
                logger.info(f"[{symbol}] DDP Fail: No EPS/Net Income data")
                self._fail(symbol, "資料不足（無 EPS 資料）")
                return None
            eps_series = q_inc.loc[eps_row]

            if q_inc.shape[1] < 5:
                self._fail(symbol, "資料不足（季報未滿 5 季，新上市）")
                return None

            rev = q_inc.loc["Total Revenue"] if "Total Revenue" in q_inc.index else None
            if rev is None or len(rev) < 5:
                self._fail(symbol, "資料不足（季報未滿 5 季，新上市）")
                return None

            curr_eps_val = float(eps_series.iloc[0])
            prev_y_eps_val = float(eps_series.iloc[4])
            rev_vals = [float(rev.iloc[i]) for i in (0, 1, 4)]
            if not all(
                math.isfinite(v) for v in (curr_eps_val, prev_y_eps_val, *rev_vals)
            ):
                logger.info(f"[{symbol}] DDP Fail: NaN in EPS/revenue columns")
                self._fail(symbol, "資料不足（季報缺值）")
                return None

            # EPS 基期防護與 ZeroDivisionError 防護
            if prev_y_eps_val <= 0:
                logger.info(f"[{symbol}] DDP Fail: Base EPS <= 0 ({prev_y_eps_val})")
                self._fail(symbol, "不適用（去年同期 EPS ≤ 0）")
                return None

            eps_growth = (curr_eps_val - prev_y_eps_val) / prev_y_eps_val

            if eps_growth < _EPS_GROWTH_MIN:
                logger.info(f"[{symbol}] DDP Fail: EPS growth {eps_growth:.2%} < 15%")
                self._fail(symbol, f"未達門檻（EPS 年增 {eps_growth:.0%} < 15%）")
                return None

            # Revenue Acceleration Check & ZeroDivision 防護
            rev_curr, rev_1, rev_4 = rev_vals
            if rev_4 <= 0:
                self._fail(symbol, "不適用（去年同期營收 ≤ 0）")
                return None
            curr_rev_growth = (rev_curr - rev_4) / rev_4

            prev_rev_growth: Optional[float] = None
            rev_5 = _cell(q_inc, "Total Revenue", 5)
            if rev_5 is not None and rev_5 > 0:
                prev_rev_growth = (rev_1 - rev_5) / rev_5
                rev_accel = curr_rev_growth > prev_rev_growth
            else:
                # 第 6 欄不存在／缺值／非正：改走 5 季備案，不可退化成「成長 > 0」
                rev_accel = curr_rev_growth > _REV_GROWTH_FALLBACK_MIN

            if not rev_accel:
                logger.info(f"[{symbol}] DDP Fail: Revenue growth not accelerating")
                self._fail(symbol, "未達門檻（營收未加速）")
                return None

            # 3. P/E Analysis（目前 P/E 與歷史同源：Finnhub peTTM，缺值才用 Yahoo）
            profile = await _fundamentals.get_pe_ttm_profile(symbol)
            if profile is None:
                self._fail(symbol, "資料暫不可用（Finnhub 本益比歷史）")
                return None
            fh_pe, pe_hist_all = profile
            curr_pe = (
                fh_pe
                if fh_pe is not None and fh_pe > 0
                else _finite_number(info.get("trailingPE"))
            )
            if curr_pe is None or curr_pe <= 0 or curr_pe > _PE_UPPER_CAP:
                self._fail(symbol, "不適用（P/E 無效）")
                return None

            pe_hist = pe_hist_all[:_PE_HISTORY_QUARTERS]
            if len(pe_hist) < _PE_HISTORY_MIN_QUARTERS:
                self._fail(symbol, "資料不足（歷史本益比不足 3 年）")
                return None

            # Forward Alignment：缺值不放行
            fwd_pe = _finite_number(info.get("forwardPE"))
            if fwd_pe is None:
                self._fail(symbol, "資料不足（無 Forward P/E）")
                return None
            if fwd_pe <= 0:
                logger.info(f"[{symbol}] DDP Fail: Forward P/E <= 0 ({fwd_pe})")
                self._fail(symbol, "未達門檻（Forward P/E ≤ 0，預期虧損）")
                return None
            if fwd_pe >= curr_pe:
                logger.info(f"[{symbol}] DDP Fail: Forward P/E >= Trailing P/E")
                self._fail(symbol, "未達門檻（Forward P/E ≥ Trailing P/E）")
                return None

            # 估值壓縮：目前 TTM P/E 在近 12 季 TTM P/E 的分位 <= 25
            pe_rank = rules.pe_percentile_rank(curr_pe, pe_hist)
            if pe_rank is None or pe_rank > rules.PE_RANK_GATE:
                logger.info(f"[{symbol}] DDP Fail: P/E not below 25th percentile")
                self._fail(symbol, "未達門檻（估值未壓縮）")
                return None
            pe_25th = float(np.percentile(pe_hist, rules.PE_RANK_GATE))
            pe_mean = float(
                np.median(pe_hist)
            )  # 中位數：抗離群值（鍵名沿用 pe_mean_3y）

            # 4. 盈餘品質：最新一季營業現金流必須為正
            q_cash = await self._fetch_cashflow(symbol)
            if q_cash is None:
                return None
            # OCF 必須與損益表最新一季同期，不以較早季度代替
            latest_quarter = q_inc.columns[0]
            if latest_quarter not in q_cash.columns:
                self._fail(symbol, "資料不足（最新一季現金流尚未公布）")
                return None
            latest_ocf = (
                _finite_number(q_cash.at["Operating Cash Flow", latest_quarter])
                if "Operating Cash Flow" in q_cash.index
                else None
            )
            if latest_ocf is None:
                self._fail(symbol, "資料不足（無現金流資料）")
                return None
            if latest_ocf <= 0:
                logger.info(f"[{symbol}] DDP Fail: OCF <= 0 ({latest_ocf})")
                self._fail(symbol, "未達門檻（營業現金流非正）")
                return None

            fiscal_period = pd.Timestamp(q_inc.columns[0]).strftime("%Y-%m-%d")

            # FCF 與 OCF/淨利用近四季合計，三者取同一組財季
            ttm_columns = list(q_inc.columns[:_TTM_QUARTERS])
            ttm_ocf = _ttm_sum(q_cash, "Operating Cash Flow", ttm_columns)
            ttm_fcf = _ttm_sum(q_cash, "Free Cash Flow", ttm_columns)
            ttm_income = _ttm_sum(q_inc, "Net Income", ttm_columns)
            ttm_revenue = _ttm_sum(q_inc, "Total Revenue", ttm_columns)
            fcf_margin = (
                ttm_fcf / ttm_revenue
                if ttm_fcf is not None and ttm_revenue is not None and ttm_revenue > 0
                else None
            )

            gross_expanding = _margin_expanding(q_inc, "Gross Profit", rev_curr, rev_4)
            operating_expanding = _margin_expanding(
                q_inc, "Operating Income", rev_curr, rev_4
            )

            # 5. 日線技術面（僅用已完成交易日）
            df_1d = await self._daily_history(symbol)
            spy_df = await self._daily_history("SPY")
            technicals = rules.evaluate_technicals(
                df_1d,
                spy_df,
                date.fromisoformat(market_time.get_last_completed_trading_date()),
            )

            forward_growth = rules.forward_eps_growth(
                _finite_number(info.get("forwardEps")),
                _finite_number(info.get("trailingEps")),
            )
            basis_mismatch = rules.is_basis_mismatch(curr_pe, fwd_pe)
            peg_result = rules.compute_peg(fwd_pe, forward_growth)
            peg = peg_result.value if peg_result is not None else None
            rule_of_40_value = rules.rule_of_40(curr_rev_growth, fcf_margin)
            is_cyclical = rules.is_strong_cyclical(symbol, sector, industry)
            revision_score = await self._revision_score(symbol)
            double_beat = await self._double_beat(symbol)

            result = rules.score_ddp(
                technicals=technicals,
                pe_rank=pe_rank,
                fwd_pe=fwd_pe,
                peg=peg,
                forward_growth=forward_growth,
                revision_score_30d=revision_score,
                basis_mismatch=basis_mismatch,
                revenue_accelerating=rev_accel,
                gross_margin_expanding=gross_expanding,
                operating_margin_expanding=operating_expanding,
                fcf=ttm_fcf,
                ocf=ttm_ocf,
                net_income=ttm_income,
                double_beat=double_beat,
                software=rules.is_software(sector, industry),
                strong_cyclical=is_cyclical,
                eps_yoy=eps_growth,
                rule_of_40_value=rule_of_40_value,
            )
            tier = rules.classify_tier(
                technicals,
                result.score,
                cycle_peak=rules.is_cycle_peak(is_cyclical, fwd_pe, eps_growth),
            )

            # P/B 與 EV/Sales 僅供顯示，不計分
            price_to_book = _finite_number(info.get("priceToBook"))
            if price_to_book is not None and price_to_book <= 0:
                price_to_book = None
            pb_hist = _fundamentals.get_pb_history(symbol)[:_PE_HISTORY_QUARTERS]
            price_to_book_rank = (
                rules.pe_percentile_rank(price_to_book, pb_hist)
                if len(pb_hist) >= _PE_HISTORY_MIN_QUARTERS
                else None
            )
            ev_to_sales = _finite_number(info.get("enterpriseToRevenue"))

            optional_fields: List[Tuple[str, bool]] = [
                ("前瞻 EPS 成長率與 PEG", forward_growth is None),
                ("30 日 EPS 上修", revision_score is None),
                ("連續兩季雙 Beat", double_beat is None),
                ("毛利率 YoY", gross_expanding is None),
                ("營業利益率 YoY", operating_expanding is None),
                (
                    "現金流品質（近四季 FCF、OCF、淨利）",
                    None in (ttm_fcf, ttm_ocf, ttm_income),
                ),
                ("FCF 利潤率（Rule of 40）", fcf_margin is None),
                ("P/B 現值", is_cyclical and price_to_book is None),
                ("P/B 歷史位階", is_cyclical and price_to_book_rank is None),
                ("EV/Sales", is_cyclical and ev_to_sales is None),
                ("日線技術面（缺失或過期）", not technicals.ok),
                ("RVOL", technicals.ok and technicals.rvol is None),
                ("50 日均線", technicals.ok and technicals.ma50 is None),
                ("200 日均線", technicals.ok and technicals.ma200 is None),
                (rules.NOTE_NO_SPY, bool(rules.tier_notes(technicals))),
            ]

            logger.info(f"[{symbol}] DDP PASS!（{tier}，{result.score}）")
            return {
                "symbol": symbol,
                "is_ddp": True,
                "current_pe": curr_pe,
                "pe_mean_3y": pe_mean,
                "pe_25th": pe_25th,
                "eps_growth": eps_growth,
                "forward_pe": fwd_pe,
                "rev_accel": rev_accel,
                "curr_rev_growth": curr_rev_growth,
                "prev_rev_growth": prev_rev_growth,
                "confidence_score": result.score,
                "rvol": technicals.rvol,
                "has_margin_bonus": operating_expanding is True,
                "fiscal_period": fiscal_period,
                "pe_history_quarters": len(pe_hist),
                "tier": tier,
                "pe_basis": "TTM",
                "pe_percentile_rank": pe_rank,
                "forward_eps_growth": forward_growth,
                "eps_yoy_basis": eps_yoy_basis,
                "peg": peg,
                "basis_mismatch": basis_mismatch,
                "rule_of_40": rule_of_40_value,
                "price_to_book": price_to_book,
                "price_to_book_rank": price_to_book_rank,
                "ev_to_sales": ev_to_sales,
                "is_cyclical": is_cyclical,
                "score_components": result.components,
                "penalties": result.penalties,
                "warnings": list(result.warnings),
                "technicals": technicals,
                "technicals_ok": technicals.ok,
                "degraded_fields": [
                    name for name, missing in optional_fields if missing
                ],
            }

        except Exception as e:
            logger.info(f"[{symbol}] DDP 深度分析跳過: {e}")
            self._fail(symbol, "資料不足（計算失敗）")
            return None

    async def record_signal(
        self, report: Dict[str, Any], level: Optional[str] = None
    ) -> bool:
        """將信號存入訊號歷史；僅在寫入新列時回傳 True（不作為推播閘門）。

        同一 (symbol, 財季) 已有同級或更高級的列時不寫入
        （WATCHLIST < ACTIONABLE_LOCKED < ACTIONABLE）。
        """
        try:
            from database.connection import execute_write_rowcount_async

            tier = level or report.get("tier") or rules.WATCHLIST
            rowcount = await execute_write_rowcount_async(
                """
                INSERT OR IGNORE INTO ddp_signals
                    (symbol, current_pe, pe_mean_3y, eps_growth, rev_accel_status,
                     confidence_score, fiscal_period, tier)
                SELECT ?, ?, ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM ddp_signals
                    WHERE symbol = ? AND fiscal_period IS ?
                      AND CASE tier
                              WHEN 'ACTIONABLE' THEN 2
                              WHEN 'ACTIONABLE_LOCKED' THEN 1
                              ELSE 0
                          END >= ?
                )
            """,
                (
                    report["symbol"],
                    report["current_pe"],
                    report["pe_mean_3y"],
                    report["eps_growth"],
                    "加速 (Accelerating)" if report["rev_accel"] else "穩定 (Stable)",
                    report["confidence_score"],
                    report.get("fiscal_period"),
                    tier,
                    report["symbol"],
                    report.get("fiscal_period"),
                    _TIER_RANK[tier],
                ),
            )
            return bool(rowcount and rowcount > 0)
        except Exception as e:
            logger.error(f"記錄 DDP 信號失敗: {e}")
            return False
