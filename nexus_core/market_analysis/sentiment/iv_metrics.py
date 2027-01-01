from typing import Any
from .history_storage import (
    get_last_stored_iv,
    get_last_stored_iv_with_date,
    save_historical_iv,
)
import logging
import numpy as np
import sqlite3  # noqa: F401
import time
import math
import asyncio
from datetime import datetime, timedelta
from typing import Literal
from services import market_data_service
from models.quant import IVMetrics
from market_time import is_market_open, ny_tz


from services.market_data_service.caches import _EDGE_SNAPSHOT_MAX_AGE_SECONDS
from .cache import _iv_cache, _IV_CACHE_TTL


# IV 來源型別（與 IVMetrics.iv_source 的取值一致）
IvSource = Literal["LIVE_IV", "STORED_IV", "HV_PROXY", "UNAVAILABLE"]

logger = logging.getLogger(__name__)
_TERM_STRUCTURE_MIN_IV = 0.01
# 即時 IV 與跨式反推 IV 相差超過此倍數即視為尺度錯誤（非期限結構差異）。
# 財報週的週度 IV 可達 30D IV 的 2~3 倍，屬正常事件溢價；實盤曾見的
# `ticker.info["impliedVolatility"]` 異常值則落在 4.6~13 倍。
_IV_STRADDLE_SCALE_MISMATCH = 4.0
# 盤中降級 IV (STORED_IV / HV_PROXY) 的記憶體退避秒數：僅避免同時大量重抓，
# 不讓降級值被固定 30 分鐘
_IV_DEGRADED_CACHE_TTL: float = 60.0


def _finite_float(value: Any, default: float = 0.0) -> float:
    """任意值轉為有限 float；None、NaN、inf、pd.NA 或無法轉換時回傳 default。"""
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


class IVContext:
    """Centralized Expected Move context builder shared by UI surfaces."""

    @staticmethod
    def _safe_float(value: Any) -> float:
        try:
            return float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def resolve_reference_price(
        cls, quote: dict | None = None, iv_metrics: Any = None
    ) -> float:
        if isinstance(quote, dict):
            prev_close = cls._safe_float(quote.get("pc"))
            if prev_close > 0.0:
                return prev_close

        if iv_metrics is not None:
            if hasattr(iv_metrics, "reference_spot_price"):
                ref_price = cls._safe_float(getattr(iv_metrics, "reference_spot_price"))
            elif isinstance(iv_metrics, dict):
                ref_price = cls._safe_float(iv_metrics.get("reference_spot_price"))
            else:
                ref_price = 0.0

            if ref_price > 0.0:
                return ref_price

        if isinstance(quote, dict):
            current_price = cls._safe_float(quote.get("c"))
            if current_price > 0.0:
                return current_price

        return 0.0

    @classmethod
    def build_expected_move(
        cls,
        symbol: str,
        *,
        expected_move_weekly: float | None,
        reference_price: float | None,
        current_price: float | None = None,
    ) -> dict:
        em_weekly = cls._safe_float(expected_move_weekly)
        ref_price = cls._safe_float(reference_price)
        spot_price = cls._safe_float(current_price)

        if ref_price > 0.0 and em_weekly > 0.0:
            # Fix floating point precision error ($0.01 deviation) by explicitly rounding
            # to 2 decimal places using Python's native banker's rounding (ROUND_HALF_EVEN).
            # This exactly matches the behavior of `.2f` string formatters in the UI layer.
            ref_rounded = round(ref_price, 2)
            em_rounded = round(em_weekly, 2)
            lower = round(ref_rounded - em_rounded, 2)
            upper = round(ref_rounded + em_rounded, 2)
        else:
            lower = 0.0
            upper = 0.0

        return {
            "symbol": symbol.upper(),
            "reference_price": ref_price,
            "current_price": spot_price,
            "expected_move_weekly": em_weekly,
            "expected_move_lower": lower,
            "expected_move_upper": upper,
        }

    @classmethod
    async def get_expected_move(  # type: ignore
        cls, symbol: str, *, quote: dict | None = None, iv_metrics=None
    ) -> dict:
        symbol = symbol.upper()
        if quote is None:
            quote = await market_data_service.get_quote(symbol)
        if iv_metrics is None:
            iv_metrics = await fetch_and_calculate_iv_metrics(symbol)

        if hasattr(iv_metrics, "expected_move_weekly"):
            em_weekly = getattr(iv_metrics, "expected_move_weekly", None)
        elif isinstance(iv_metrics, dict):
            em_weekly = iv_metrics.get("expected_move_weekly")
        else:
            em_weekly = None

        reference_price = cls.resolve_reference_price(quote, iv_metrics)
        current_price = (
            cls._safe_float(quote.get("c")) if isinstance(quote, dict) else 0.0
        )

        return cls.build_expected_move(
            symbol,
            expected_move_weekly=em_weekly,
            reference_price=reference_price,
            current_price=current_price,
        )


# 週預期波幅的跨式到期日選擇範圍（日曆日）。下限排除 0-DTE／1-DTE：到期前幾小時
# 的跨式只剩日內 Gamma，無法以時間平方根外推成一週。
_STRADDLE_EM_MIN_DTE = 2
_STRADDLE_EM_TARGET_DTE = 7
_STRADDLE_EM_MAX_DTE = 14


def _select_straddle_expiry(
    expiries: list[str], today_dt: Any
) -> tuple[int, str] | None:
    """週預期跨式的到期日選擇（單一定義，EM 計算與呈現標籤共用）。

    在 [_STRADDLE_EM_MIN_DTE, _STRADDLE_EM_MAX_DTE] 內取 DTE 最接近 7 天的一檔，
    回傳 (dte, expiry)；找不到合格到期日回傳 None。
    """
    candidates: list[tuple[int, str]] = []
    for exp in expiries:
        try:
            exp_dt = datetime.strptime(exp, "%Y-%m-%d").date()
        except ValueError:
            continue
        dte = (exp_dt - today_dt).days
        if _STRADDLE_EM_MIN_DTE <= dte <= _STRADDLE_EM_MAX_DTE:
            candidates.append((dte, exp))
    if not candidates:
        return None
    return min(candidates, key=lambda c: (abs(c[0] - _STRADDLE_EM_TARGET_DTE), c[0]))


async def _calculate_straddle_implied_em(
    symbol: str, spot_price: float, force_live: bool = False
) -> float | None:
    """以 ATM Straddle 權利金總和計算週預期區間 (1σ)。

    公式: EM_week = Straddle × √(π/2) × √(7 / DTE)，DTE 取最接近 7 天的到期日。
    """
    try:
        expiries = await market_data_service.get_all_option_expiries(symbol)
        if not expiries:
            return None

        # 到期日選擇 (D-03)：在 [_STRADDLE_EM_MIN_DTE, _STRADDLE_EM_MAX_DTE] 內取 DTE
        # 最接近 7 天的一檔，讓 √(7/DTE) 時間縮放趨近 1。
        # 舊實作取「最近一檔」：週五盤中常選到 0-DTE，只剩幾小時的跨式被當成
        # 1 天再乘 √7 放大，權利金裡只剩日內 Gamma 與殘餘時間價值，週 EM 被系統性
        # 低估。找不到合格到期日時回傳 None，由呼叫端退回 IV 公式。
        selected = _select_straddle_expiry(expiries, datetime.now().date())
        if selected is None:
            return None
        target_dte, target_expiry = selected

        chain = await market_data_service.get_option_chain(
            symbol, target_expiry, force_live=force_live
        )
        if chain is None:
            return None

        calls = chain.calls
        puts = chain.puts
        if calls is None or calls.empty or puts is None or puts.empty:
            return None

        # 尋找最接近 ATM 的 Call 和 Put
        call_atm_idx = (calls["strike"] - spot_price).abs().idxmin()
        put_atm_idx = (puts["strike"] - spot_price).abs().idxmin()

        call_atm = calls.loc[call_atm_idx]
        put_atm = puts.loc[put_atm_idx]

        # 使用 mid price (bid+ask)/2，若無 bid/ask 則用 lastPrice
        def _mid(row: Any):  # type: ignore
            bid = float(row.get("bid", 0.0) or 0.0)
            ask = float(row.get("ask", 0.0) or 0.0)
            if bid > 0 and ask > 0:
                return (bid + ask) / 2.0
            return float(row.get("lastPrice", 0.0) or 0.0)

        call_mid = _mid(call_atm)
        put_mid = _mid(put_atm)

        if call_mid <= 0 and put_mid <= 0:
            return None

        straddle_price = call_mid + put_mid
        if straddle_price <= 0:
            return None

        # Expected Move 雙軌維度校正 (ISS-11 & 附錄 A.5)：
        # 對齊標準 1σ 預期移動（68.3% 覆蓋率）：
        # EM_1σ = sqrt(pi / 2) * Straddle ≈ 1.2533 * Straddle
        # 依據時間平方根法則平移至週度 (7 天)：
        # em = Straddle * 1.2533 * sqrt(7.0 / max(1.0, float(target_dte)))
        scale_1sigma = math.sqrt(math.pi / 2.0)
        em = (
            straddle_price * scale_1sigma * math.sqrt(7.0 / max(1.0, float(target_dte)))
        )

        logger.info(
            f"[{symbol}] Straddle-Implied EM (1-sigma 7D): Call_mid=${call_mid:.2f} + "
            f"Put_mid=${put_mid:.2f} = Straddle ${straddle_price:.2f} (DTE: {target_dte}) -> Weekly EM ±${em:.2f}"
        )
        return em  # type: ignore

    except Exception as e:
        logger.warning(f"[{symbol}] Straddle-Implied EM calculation failed: {e}")
        return None


def _select_term_expiries(
    expiries: list[str], today_dt: Any
) -> tuple[str | None, str | None]:
    """期限結構的近月／遠月到期日選取（單一定義，財報溢價判讀共用）。

    期限結構取樣約束 (ISS-09)：近月強制要求 5 <= DTE <= 20，過濾 0-DTE/1-DTE
    微觀噪聲與假倒掛；遠月 21 <= DTE <= 60。
    """
    near_expiry: str | None = None
    far_expiry: str | None = None
    for exp in expiries:
        try:
            days = (datetime.strptime(exp, "%Y-%m-%d").date() - today_dt).days
        except ValueError:
            continue
        if 5 <= days <= 20 and not near_expiry:
            near_expiry = exp
        elif 21 <= days <= 60 and not far_expiry:
            far_expiry = exp
    return near_expiry, far_expiry


def straddle_implied_annual_iv(em_weekly: float, spot: float) -> float | None:
    """由週度 1σ 跨式 EM 反推年化 IV（與 em_from_iv 的 √(7/365) 同一換算）。"""
    if em_weekly <= 0 or spot <= 0:
        return None
    return em_weekly / (spot * math.sqrt(7.0 / 365.0))


def _should_apply_event_loading(
    *, iv_source: IvSource, has_event: bool, iv_scale_corrected: bool
) -> bool:
    """是否對 IV 套用 1.4x 事件加載。

    不變式：跨式反推 IV（`straddle_implied_iv`）已內含事件定價，絕不再加載；
    `iv_scale_corrected` 為真代表 current_iv 已改用跨式反推值，故同樣排除。
    """
    return (
        iv_source in ["STORED_IV", "HV_PROXY"]
        and has_event
        and not iv_scale_corrected  # 跨式反推值已含事件定價，不可再 ×1.4
    )


async def _calculate_iv_term_structure(
    symbol: str, spot_price: float, force_live: bool = False
) -> tuple[str | None, float | None]:
    """計算 IV 期限結構 (Term Structure)。

    提取近月 (Near Term: <= 14 days) 與遠月 (Far Term: 15-60 days) 的 ATM IV。
    若 Near IV > Far IV * 1.05，視為 Backwardation (倒掛，短期風險極高，買 Call 易受 IV Crush)。
    若 Near IV < Far IV * 0.95，視為 Contango (正價差)。
    否則為 Normal。
    """
    try:
        expiries = await market_data_service.get_all_option_expiries(symbol)
        if not expiries:
            return None, None

        near_expiry, far_expiry = _select_term_expiries(expiries, datetime.now().date())

        if not near_expiry or not far_expiry:
            return None, None

        near_chain, far_chain = await asyncio.gather(
            market_data_service.get_option_chain(
                symbol, near_expiry, force_live=force_live
            ),
            market_data_service.get_option_chain(
                symbol, far_expiry, force_live=force_live
            ),
        )

        def _get_atm_iv(chain: Any) -> float | None:
            if chain is None or chain.calls.empty or chain.puts.empty:
                return None
            call_idx = (chain.calls["strike"] - spot_price).abs().idxmin()
            put_idx = (chain.puts["strike"] - spot_price).abs().idxmin()
            call_iv = float(
                chain.calls.loc[call_idx].get("impliedVolatility", 0.0) or 0.0
            )
            put_iv = float(chain.puts.loc[put_idx].get("impliedVolatility", 0.0) or 0.0)
            if call_iv > 0 and put_iv > 0:
                return (call_iv + put_iv) / 2.0
            return call_iv if call_iv > 0 else (put_iv if put_iv > 0 else None)

        near_iv = _get_atm_iv(near_chain)
        far_iv = _get_atm_iv(far_chain)

        if not near_iv or near_iv < _TERM_STRUCTURE_MIN_IV:
            return None, None

        if not far_iv or far_iv < _TERM_STRUCTURE_MIN_IV:
            logger.warning(
                f"[{symbol}] IV Term Structure degraded: far IV missing or below threshold "
                f"({far_iv if far_iv is not None else 'None'} < {_TERM_STRUCTURE_MIN_IV:.2f})"
            )
            return None, None

        ratio = near_iv / far_iv
        if ratio > 1.05:
            status = "Backwardation"
        elif ratio < 0.95:
            status = "Contango"
        else:
            status = "Normal"

        logger.info(
            f"[{symbol}] IV Term Structure: Near({near_expiry})={near_iv:.1%}, Far({far_expiry})={far_iv:.1%}, Ratio={ratio:.2f} -> {status}"
        )
        return status, ratio

    except Exception as e:
        logger.warning(f"[{symbol}] IV Term Structure calculation failed: {e}")
        return None, None


def _recent_iv_mean(
    db_ivs: dict[str, float], window: int = 20, min_samples: int = 10
) -> float | None:
    """取最近 `window` 個日期的 DB 歷史 IV 算術平均；樣本不足 `min_samples` 回傳 None。

    只吃 DB 歷史 IV（與 current_iv 同單位），嚴禁混入 HV。
    """
    recent_keys = sorted(db_ivs, key=lambda k: str(k), reverse=True)[:window]
    values = [float(db_ivs[k]) for k in recent_keys if db_ivs[k] is not None]
    if len(values) < min_samples:
        return None
    return sum(values) / len(values)


async def fetch_and_calculate_iv_metrics(
    symbol: str,
    force_refresh: bool = False,
    min_history_records: int = 60,
) -> IVMetrics:
    """
    獲取並計算隱含波動率 (IV) 相關指標，包括 IV Rank, IV Percentile, 週預期震盪區間。
    具備 30 分鐘記憶體快取（對齊 edge 期權快照週期）與資料庫持久化儲存；
    盤中 SQLite kv 快取年齡逾 30 分鐘視為 miss 並重算，盤外日鍵整日有效。

    force_refresh=True 時完全略過記憶體快取與 SQLite kv_cache 讀取，並要求所有
    下游期權鏈抓取略過 Edge Snapshot 分層，保證回傳即時資料。僅供已透過 Discord
    defer（不受 3 秒互動逾時限制）的深度分析路徑使用。
    """
    symbol = symbol.upper()
    current_time = time.time()

    # 0. 預先獲取現價，用於快取失效比對
    spot_price = 0.0
    try:
        quote = await market_data_service.get_quote(symbol)
        spot_price = quote.get("c", 0.0) if quote else 0.0
        if spot_price <= 0.0:
            # 嘗試 yfinance fallback 價格
            df_temp = await market_data_service.get_history_df(symbol, period="2d")
            if not df_temp.empty:
                spot_price = float(df_temp["Close"].iloc[-1])
    except Exception as e:
        logger.warning(f"[{symbol}] 預先取得現價失敗: {e}")

    # Check cache
    if not force_refresh and symbol in _iv_cache:
        cached_val, expiry = _iv_cache[symbol]
        if current_time < expiry:
            # If cached during pre-market, but now the market is open, bypass memory cache
            if getattr(cached_val, "is_premarket", False) and is_market_open():
                logger.info(
                    f"[{symbol}] Cached IV metrics are from pre-market, but market is now open. "
                    f"Bypassing memory cache to get fresh live IV."
                )
            else:
                ref_price = getattr(cached_val, "reference_spot_price", None)
                if ref_price and ref_price > 0 and spot_price > 0:
                    deviation = abs(spot_price - ref_price) / ref_price
                    if deviation <= 0.02:
                        return cached_val  # type: ignore
                    else:
                        logger.warning(
                            f"[{symbol}] Spot price shifted from {ref_price} to {spot_price} "
                            f"(dev={deviation:.2%}), invalidating memory cache"
                        )
                else:
                    return cached_val  # type: ignore

    # Check SQLite kv_cache next for same-day warm cache
    from database.cache import get_kv_cache_with_age, save_kv_cache
    from datetime import datetime

    today_str = datetime.now(ny_tz).strftime("%Y-%m-%d")
    cache_key = f"iv_metrics_{symbol}_{today_str}"
    cached: Any = None
    kv_age: float | None = None
    if not force_refresh:
        # 同步 SQLite 讀取移出 event loop
        cached, kv_age = await asyncio.to_thread(get_kv_cache_with_age, cache_key)
    # 盤中：上游 edge 期權快照約 30 分鐘才換一次，kv 快取若更舊就不能再當「今日現值」
    if (
        cached is not None
        and is_market_open()
        and (kv_age is None or kv_age > _EDGE_SNAPSHOT_MAX_AGE_SECONDS)
    ):
        logger.info(f"[{symbol}] kv IV 快取已逾 30 分鐘，盤中重算")
        cached = None
    if cached is not None:
        try:
            metrics = IVMetrics(**cached)
            # 盤中：盤前資料或降級來源 (非 LIVE_IV) 的 kv 快取一律略過重抓
            if is_market_open() and (
                getattr(metrics, "is_premarket", False)
                or getattr(metrics, "iv_source", "LIVE_IV") != "LIVE_IV"
            ):
                logger.info(
                    f"[{symbol}] kv IV 快取為盤前或降級資料 "
                    f"(來源={metrics.iv_source})，盤中略過快取改抓即時 IV。"
                )
                use_cache = False
            else:
                ref_price = getattr(metrics, "reference_spot_price", None)
                use_cache = True
                if ref_price and ref_price > 0 and spot_price > 0:
                    deviation = abs(spot_price - ref_price) / ref_price
                    if deviation > 0.02:
                        logger.warning(
                            f"[{symbol}] Spot price shifted from {ref_price} to {spot_price} "
                            f"(dev={deviation:.2%}), invalidating kv_cache"
                        )
                        use_cache = False
            if use_cache:
                # 盤中：記憶體到期要扣掉 kv 年齡，否則 28 分鐘舊的 kv 資料會再被
                # 記憶體多撐 30 分鐘；盤外日鍵整日有效，維持完整 TTL
                mem_ttl: float = _IV_CACHE_TTL
                if is_market_open() and kv_age is not None:
                    mem_ttl = max(0, _IV_CACHE_TTL - kv_age)
                _iv_cache[symbol] = (metrics, current_time + mem_ttl)
                return metrics
        except Exception as e:
            logger.warning(f"[{symbol}] Failed to restore IVMetrics from kv_cache: {e}")

    try:
        if spot_price <= 0.0:
            raise ValueError(f"無法取得 {symbol} 的現價，無法計算預期震盪區間")

        # 2. 獲取當前 IV
        current_iv: float | None = None
        iv_source: IvSource = "UNAVAILABLE"
        is_market_active = is_market_open()
        current_iv_expiry: str | None = None
        current_iv_dte: int | None = None
        stored_iv_date: str | None = None
        _expiries_memo: list[list[str]] = []

        async def _option_expiries() -> list[str]:
            # 同一次計算內只取一次到期日清單（跨式／期限結構／財報比對共用）
            if not _expiries_memo:
                _expiries_memo.append(
                    await market_data_service.get_all_option_expiries(symbol) or []
                )
            return _expiries_memo[0]

        # A. Live IV Calculation (Preferred)
        # IV 定義統一為「最近到期日、現價 ±20% 內合約之 (OI+量)/距離 加權 IV」
        # (docs/valuation_pricing/04 §2.1 的日線 IV 觀測樣本)。過去優先採用
        # yfinance ticker.info 的 impliedVolatility——不同的、來源不明的定義——
        # 與本加權值混入同一條 historical_iv 序列，使 IV Rank 母體不一致。
        if is_market_active:
            try:
                expirations = await _option_expiries()
                # 剔除已到期日；清單中完全沒有可解析的 ISO 日期時才沿用原清單
                iso_expiries: list[str] = []
                for exp in expirations:
                    try:
                        datetime.strptime(exp, "%Y-%m-%d")
                    except ValueError:
                        continue
                    iso_expiries.append(exp)
                candidates = (
                    [e for e in iso_expiries if e >= today_str]
                    if iso_expiries
                    else expirations
                )
                # 即時 IV 不可用的原因（依出現順序、不重複），供迴圈後一次記錄
                miss_reasons: list[str] = [] if candidates else ["無到期日"]
                # 第一檔取不到有效合約時，再試下一檔一次
                for expiry in candidates[:2]:
                    chain = await market_data_service.get_option_chain(
                        symbol, expiry, prune_pct=0.20, force_live=force_refresh
                    )
                    if not chain:
                        if "無期權鏈" not in miss_reasons:
                            miss_reasons.append("無期權鏈")
                        continue
                    all_options: list[tuple[float, float]] = []
                    for df in [chain.calls, chain.puts]:
                        if df is not None and not df.empty:
                            for _, row in df.iterrows():
                                # 缺值或非有限的 IV／履約價歸 0，由下方門檻剔除；
                                # 缺值、非有限或負的 OI／量以 0 計
                                iv_val = _finite_float(row.get("impliedVolatility"))
                                strike_val = _finite_float(row.get("strike"))
                                oi = max(0.0, _finite_float(row.get("openInterest")))
                                vol = max(0.0, _finite_float(row.get("volume")))
                                if iv_val > 0.01 and strike_val > 0.0:
                                    distance_pct = (
                                        abs(strike_val - spot_price) / spot_price
                                    )
                                    if distance_pct <= 0.20:
                                        weight = (oi + vol + 1.0) / (
                                            distance_pct * 100.0 + 1.0
                                        )
                                        all_options.append((iv_val, weight))
                    total_weight = sum(w for _, w in all_options)
                    chain_iv = (
                        sum(iv * w for iv, w in all_options) / total_weight
                        if total_weight > 0
                        else 0.0
                    )
                    if not (math.isfinite(chain_iv) and chain_iv > 0):
                        if "無有效合約" not in miss_reasons:
                            miss_reasons.append("無有效合約")
                        continue
                    current_iv = chain_iv
                    iv_source = "LIVE_IV"
                    current_iv_expiry = expiry
                    try:
                        current_iv_dte = (
                            datetime.strptime(expiry, "%Y-%m-%d").date()
                            - datetime.now(ny_tz).date()
                        ).days
                    except ValueError:
                        current_iv_dte = None
                    break
                if iv_source != "LIVE_IV":
                    message = (
                        f"[{symbol}] 即時 IV 不可用，原因：{'、'.join(miss_reasons)}"
                    )
                    # 已確認無期權的標的屬預期狀況，不以警告干擾
                    if (
                        miss_reasons == ["無到期日"]
                        and market_data_service.is_confirmed_no_options(symbol) is True
                    ):
                        logger.debug(message)
                    else:
                        logger.warning(message)
            except Exception as opt_err:
                logger.warning(
                    f"[{symbol}] VIX-style weighted IV calculation failed: {opt_err}"
                )

        # B. Fallback path
        if not current_iv or math.isnan(current_iv) or current_iv <= 0:
            last_db_iv = await asyncio.to_thread(get_last_stored_iv, symbol)
            if last_db_iv and not math.isnan(last_db_iv) and last_db_iv > 0:
                current_iv = last_db_iv
                iv_source = "STORED_IV"
                stored = await asyncio.to_thread(get_last_stored_iv_with_date, symbol)
                stored_iv_date = stored[1] if stored else None
            else:
                df_temp = await market_data_service.get_history_df(symbol, period="1mo")
                if not df_temp.empty and len(df_temp) >= 20:
                    df_temp["Log_Ret"] = np.log(
                        df_temp["Close"] / df_temp["Close"].shift(1)
                    )
                    current_iv = float(df_temp["Log_Ret"].std() * np.sqrt(252))
                    iv_source = "HV_PROXY"

        if not current_iv or math.isnan(current_iv) or current_iv <= 0:
            raise ValueError(f"無法獲取 {symbol} 的 IV，且歷史波動率數據不足")

        # 跨式 EM 與期限結構提前到寫入 DB 之前：跨式反推 IV 用來攔截尺度錯誤的
        # 即時 IV，錯誤值一旦寫入 historical_iv 就會永久污染 IV Rank 母體。
        straddle_em, (term_status, term_ratio) = await asyncio.gather(
            _calculate_straddle_implied_em(
                symbol, spot_price, force_live=force_refresh
            ),
            _calculate_iv_term_structure(symbol, spot_price, force_live=force_refresh),
        )
        straddle_iv = (
            straddle_implied_annual_iv(straddle_em, spot_price)
            if straddle_em and straddle_em > 0
            else None
        )
        iv_scale_corrected = False
        if (
            iv_source == "LIVE_IV"
            and straddle_iv is not None
            and (
                current_iv * _IV_STRADDLE_SCALE_MISMATCH < straddle_iv
                or current_iv > straddle_iv * _IV_STRADDLE_SCALE_MISMATCH
            )
        ):
            logger.warning(
                f"[{symbol}] 即時 IV {current_iv:.4f} 與跨式反推 IV {straddle_iv:.4f} "
                f"相差超過 {_IV_STRADDLE_SCALE_MISMATCH:.0f} 倍，判定為尺度錯誤，改用跨式反推值"
            )
            current_iv = straddle_iv
            iv_scale_corrected = True
            # IV 值已改為跨式反推，tenor 標籤必須跟著換成跨式的到期日
            try:
                _sel_fix = _select_straddle_expiry(
                    await _option_expiries(), datetime.now().date()
                )
                if _sel_fix is not None:
                    current_iv_dte, current_iv_expiry = _sel_fix
                else:
                    current_iv_dte, current_iv_expiry = None, None
            except Exception as e:
                current_iv_dte, current_iv_expiry = None, None
                logger.debug(f"[{symbol}] 尺度修正後跨式到期日取得失敗: {e}")

        # 3. 儲存至 database historical_iv：**只寫入盤中即時 IV (LIVE_IV)**。
        # LIVE_IV 只在 is_market_open() 時產生，因此必為交易日；STORED_IV (前值
        # 搬運) 與 HV_PROXY (已實現波動率) 不寫入——過去兩者都以「今天」日期寫入，
        # 週末會多出重複列、HV 混入 IV Rank 母體。日期一律取美東日期。
        today_str = datetime.now(ny_tz).strftime("%Y-%m-%d")
        if iv_source == "LIVE_IV":
            await save_historical_iv(symbol, current_iv, today_str)

        has_earnings_event = False
        has_macro_event = False
        event_loading_applied = False
        earnings_date_str: str | None = None

        try:
            from database.calendar_cache import (
                get_cached_earnings,
                get_macro_events_between,
            )

            today_dt = datetime.now().date()

            earnings = get_cached_earnings(symbol)
            if earnings and earnings.get("earnings_date"):
                try:
                    earn_date = datetime.strptime(
                        earnings["earnings_date"][:10], "%Y-%m-%d"
                    ).date()
                    if today_dt <= earn_date <= today_dt + timedelta(days=14):
                        has_earnings_event = True
                        earnings_date_str = earn_date.isoformat()
                except Exception:
                    pass

            start_date_str = today_dt.strftime("%Y-%m-%d")
            end_date_str = (today_dt + timedelta(days=14)).strftime("%Y-%m-%d")
            macro_events = get_macro_events_between(start_date_str, end_date_str)
            for evt in macro_events:
                event_name = evt.get("event", "").upper()
                if evt.get("impact", "").upper() == "HIGH" or any(
                    term in event_name
                    for term in [
                        "FOMC",
                        "INTEREST RATE",
                        "CPI",
                        "NFP",
                        "FED DECISION",
                    ]
                ):
                    has_macro_event = True
                    break
        except Exception:
            pass

        # 財報日是否落在期限結構近月到期日之後：若是，近月合約本來就不含財報
        # 溢價，Contango 與「臨近財報」並存並不矛盾，呈現層需據此改寫文案。
        earnings_after_near_term = False
        if earnings_date_str and term_status is not None:
            try:
                near_expiry, _ = _select_term_expiries(
                    await _option_expiries(),
                    datetime.now().date(),
                )
                earnings_after_near_term = bool(
                    near_expiry and earnings_date_str > near_expiry
                )
            except Exception as e:
                logger.debug(f"[{symbol}] 財報日與近月到期日比對失敗: {e}")

        # Apply Event Loading Factor (1.4x) if fallback used and event near
        if _should_apply_event_loading(
            iv_source=iv_source,
            has_event=has_earnings_event or has_macro_event,
            iv_scale_corrected=iv_scale_corrected,
        ):
            orig = current_iv
            current_iv = current_iv * 1.4
            # 這是刻意的事件風險補償（快取/HV 代理值無法反映即將到來的事件
            # 定價），但放大後的值會一路流入 IV Rank、Expected Move 與所有
            # IVR 閘門，因此必須讓呈現層有辦法據實揭露，而不是讓使用者以為
            # 看到的是原始觀測值。
            event_loading_applied = True
            logger.warning(
                f"[{symbol}] Real-time IV missing. Applied 1.4x Event Loading Factor to {iv_source}: {orig:.4f} -> {current_iv:.4f}"
            )

        # 4. 取得 DB 歷史 IV：窗口為「最近 252 個交易日」(含今天)，而非 252
        # 列資料 (舊版 LIMIT 252 會把週末/假日重複列算進樣本數)。非交易日的
        # 殘留列一律排除。今天的列與過往分開保存：db_ivs 不含今天。
        db_ivs = {}
        db_today_iv: float | None = None
        try:
            from database.connection import get_read_connection
            import market_time as _mt

            window_dates = set(_mt.get_recent_trading_dates(252))
            today_is_trading = today_str in window_dates
            window_dates.discard(today_str)
            start_date = min(window_dates) if window_dates else today_str
            conn = get_read_connection()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT date, iv FROM historical_iv WHERE symbol = ? "
                    "AND date >= ? AND date <= ? ORDER BY date DESC",
                    (symbol, start_date, today_str),
                )
                db_rows = cursor.fetchall()
            finally:
                conn.close()
            db_ivs = {
                row[0]: row[1]
                for row in db_rows
                if str(row[0])[:10] in window_dates and row[1] is not None
            }
            if today_is_trading:
                db_today_iv = next(
                    (row[1] for row in db_rows if str(row[0])[:10] == today_str),
                    None,
                )
        except Exception as e:
            logger.error(f"讀取資料庫歷史 IV 失敗: {e}")

        iv_hist_mean_20d: float | None = None
        try:
            iv_hist_mean_20d = _recent_iv_mean(db_ivs)
        except Exception as e:
            logger.debug(f"[{symbol}] 近 20 日歷史 IV 均值計算失敗: {e}")

        # 5. 取得 1y K-line history 做 HV 代理 (僅供 Expected Move fallback 使用，嚴禁混入 IV Rank)
        df_hist = await market_data_service.get_history_df(symbol, period="1y")
        if not df_hist.empty:
            df_hist["Log_Ret"] = np.log(df_hist["Close"] / df_hist["Close"].shift(1))
            df_hist["HV_20"] = df_hist["Log_Ret"].rolling(window=20).std() * np.sqrt(
                252
            )

        # 6. 計算純 IV 基準視窗 (ISS-06)
        # 嚴格隔離 HV 與 IV：禁止將已實現歷史波動率 (HV) 混入隱含波動率 (IV) 窗口中。
        # 由於 VRP (Variance Risk Premium) 恆正，HV 常態顯著小於 IV，混入會使 low_iv 虛低，
        # 人為放大 IV Rank 達 20%~40%。純以 DB 歷史 IV 計算，若歷史樣本不足 60 天則標註為 None。
        # 今日值只認即時 IV：STORED_IV / HV_PROXY (可能已事件加載) 不得進入母體；
        # 非即時時改採 DB 今天的列 (historical_iv 只存 LIVE_IV，例如收盤後)。
        history_map = dict(db_ivs)
        if iv_source == "LIVE_IV":
            history_map[today_str] = current_iv
        elif db_today_iv is not None:
            history_map[today_str] = db_today_iv
        pure_iv_values = list(history_map.values())

        iv_rank: float | None = None
        iv_percentile: float | None = None

        if pure_iv_values and len(pure_iv_values) >= min_history_records:
            low_iv = min(pure_iv_values)
            high_iv = max(pure_iv_values)
            if high_iv > low_iv:
                iv_rank = ((current_iv - low_iv) / (high_iv - low_iv)) * 100.0
                lower_count = sum(1 for iv in pure_iv_values if iv < current_iv)
                iv_percentile = (lower_count / len(pure_iv_values)) * 100.0
            else:
                # 整個窗口 IV 完全相同 (樣本退化，多為資料問題)：IVR 無定義，
                # 標為未知而不是補 50 冒充「中位」。
                logger.warning(
                    f"[{symbol}] 歷史 IV 窗口高低相同 ({high_iv:.4f})，IV Rank/Percentile 標註為 None。"
                )
            if iv_rank is not None:
                iv_rank = max(0.0, min(100.0, iv_rank))
            if iv_percentile is not None:
                iv_percentile = max(0.0, min(100.0, iv_percentile))
        else:
            logger.info(
                f"[{symbol}] 歷史 IV 樣本不足 {min_history_records} 天 (當前 {len(pure_iv_values)} 筆)，IV Rank/Percentile 處於數據積累期標註為 None。"
            )

        # Rule 4: If IV_Rank > 70%, current_iv cannot physically scale down to near-zero levels (<1.0%).
        # [ISS-14]: 放寬超低波標的 (如短債 ETF BIL、SHY) IV 衝突門檻至 1.0% (0.01)，防範超低波正常定價被誤殺。
        if iv_rank is not None and iv_rank > 70.0 and current_iv < 0.01:
            raise ValueError(
                f"Conflict detected: IV Rank is high ({iv_rank:.1f}%) but Implied Volatility is suspiciously low ({current_iv * 100:.1f}%)."
            )

        # 10. 計算 Expected Move Weekly
        em_from_iv = (
            spot_price * current_iv * math.sqrt(7.0 / 365.0)
            if current_iv > 0.001
            else 0.0
        )

        if straddle_em and straddle_em > 0:
            # 優先採用真實期權市場定價之 Straddle 預期波動 (ISS-11)
            expected_move_weekly = straddle_em
        elif em_from_iv > 0:
            expected_move_weekly = em_from_iv
        else:
            hv_proxy = 0.0
            if not df_hist.empty and "HV_20" in df_hist.columns:
                last_hv = df_hist["HV_20"].dropna()
                if not last_hv.empty:
                    hv_proxy = float(last_hv.iloc[-1])
            expected_move_weekly = (
                spot_price * max(hv_proxy, 0.15) * math.sqrt(7.0 / 365.0)
            )

        if expected_move_weekly <= 0 and spot_price > 0:
            expected_move_weekly = spot_price * 0.15 * math.sqrt(7.0 / 365.0)
            logger.warning(
                f"[{symbol}] CRITICAL: All EM fallbacks exhausted, "
                f"using 15% floor. EM=${expected_move_weekly:.2f}"
            )

        # 呈現用：EM 所用跨式的到期日／DTE（選法與 _calculate_straddle_implied_em 相同）
        straddle_expiry: str | None = None
        straddle_dte: int | None = None
        if straddle_em and straddle_em > 0:
            try:
                sel = _select_straddle_expiry(
                    await _option_expiries(),
                    datetime.now().date(),
                )
                if sel is not None:
                    straddle_dte, straddle_expiry = sel
            except Exception as e:
                logger.debug(f"[{symbol}] 跨式到期日標示取得失敗: {e}")

        term_near_expiry: str | None = None
        term_far_expiry: str | None = None
        if term_status is not None:
            try:
                term_near_expiry, term_far_expiry = _select_term_expiries(
                    await _option_expiries(),
                    datetime.now().date(),
                )
            except Exception as e:
                logger.debug(f"[{symbol}] 期限結構到期日標示取得失敗: {e}")

        hv_20_val: float | None = None
        if not df_hist.empty and "HV_20" in df_hist.columns:
            _hv = df_hist["HV_20"].dropna()
            if not _hv.empty:
                hv_20_val = float(_hv.iloc[-1])

        # 11. 判斷狀態
        iv_status: Literal["Low", "Normal", "High", "Extreme"] | None
        if iv_rank is None:
            iv_status = "Normal"
        elif iv_rank < 30.0:
            iv_status = "Low"
        elif iv_rank <= 70.0:
            iv_status = "Normal"
        elif iv_rank <= 90.0:
            iv_status = "High"
        else:
            iv_status = "Extreme"

        metrics = IVMetrics(
            symbol=symbol,
            current_iv=current_iv,
            iv_rank=iv_rank,
            iv_percentile=iv_percentile,
            expected_move_weekly=expected_move_weekly,
            iv_status=iv_status,
            is_premarket=not is_market_active,
            iv_source=iv_source,
            reference_spot_price=spot_price,
            has_earnings_event=has_earnings_event,
            has_macro_event=has_macro_event,
            iv_term_structure_status=term_status,
            term_structure_ratio=term_ratio,
            event_loading_applied=event_loading_applied,
            straddle_implied_iv=straddle_iv,
            iv_scale_corrected=iv_scale_corrected,
            earnings_date=earnings_date_str,
            earnings_after_near_term=earnings_after_near_term,
            iv_history_count=len(pure_iv_values),
            iv_history_required=min_history_records,
            hv_20=hv_20_val,
            straddle_expiry=straddle_expiry,
            straddle_dte=straddle_dte,
            iv_hist_mean_20d=iv_hist_mean_20d,
            current_iv_expiry=current_iv_expiry,
            current_iv_dte=current_iv_dte,
            stored_iv_date=stored_iv_date,
            term_near_expiry=term_near_expiry,
            term_far_expiry=term_far_expiry,
        )

        # 12. 寫入快取
        if is_market_active and iv_source != "LIVE_IV":
            # 盤中降級值只做短暫記憶體退避，絕不寫入 kv_cache
            _iv_cache[symbol] = (metrics, current_time + _IV_DEGRADED_CACHE_TTL)
            return metrics
        _iv_cache[symbol] = (metrics, current_time + _IV_CACHE_TTL)
        try:
            await save_kv_cache(cache_key, metrics.model_dump())
        except Exception as e:
            logger.warning(f"[{symbol}] Failed to save IVMetrics to kv_cache: {e}")
        return metrics

    except ValueError as ve:
        logger.warning(f"[{symbol}] IV 指標計算退級: {ve}")
        # 用真實市場狀態判斷 is_premarket，而非無條件寫死 True：否則盤中一次暫時性
        # 抓取失敗（網路抖動/DB 讀取錯誤）也會被誤標成「盤前」徽章文案。
        return IVMetrics(
            symbol=symbol,
            current_iv=None,
            iv_rank=None,
            iv_percentile=None,
            expected_move_weekly=None,
            iv_status="Normal",
            is_premarket=not is_market_open(),
            iv_source="UNAVAILABLE",
            reference_spot_price=spot_price,
            has_earnings_event=False,
            has_macro_event=False,
            iv_term_structure_status=None,
            term_structure_ratio=None,
        )
    except Exception as e:
        logger.error(f"[{symbol}] IV 指標計算失敗: {e}")
        return IVMetrics(
            symbol=symbol,
            current_iv=None,
            iv_rank=None,
            iv_percentile=None,
            expected_move_weekly=None,
            iv_status="Normal",
            is_premarket=not is_market_open(),
            iv_source="UNAVAILABLE",
            reference_spot_price=spot_price,
            has_earnings_event=False,
            has_macro_event=False,
            iv_term_structure_status=None,
            term_structure_ratio=None,
        )
