from .history_storage import INDEX_SYMBOLS
import logging
import pandas as pd
import sqlite3  # noqa: F401
import asyncio
from datetime import date, datetime
from typing import Dict, Any, List, Optional, Tuple
from market_analysis.intraday_consistency import sanitize_option_trade_price
import market_time
from services import market_data_service
from market_analysis.uoa_telemetry import (
    UOA_DIRECTION_FLIP_TAG,
    UOATradeInput,
    annotate_spread_structures,
    annotate_straddle_structures,
    apply_breached_level,
    classify_uoa_trade,
    extract_uoa_direction_side,
)
from services.bounded_cache import BoundedCache
from market_analysis.greeks import calculate_greeks
from market_analysis.push_engine.sto_cap import classify_sto_dte_bucket


logger = logging.getLogger(__name__)


class UoaFetchError(RuntimeError):
    """UOA 原始資料抓取失敗；只在 strict=True 時拋出，用來與「抓取成功但沒有異常活動」區分。"""


# 合約首次被偵測為 UOA 時的現價錨點：{(symbol, expiry, strike, type, 美東日期):
# (spot, "HH:MM")}。期權鏈的 volume 是全日累積量，同一筆大單會在每次 /x 或心跳
# 被重新分類；若每次都拿**當下**現價判定價內外，股價大漲後原本的「價外投機」
# 會被事後改寫成「價內吸籌」。以首次偵測當下的現價判定才符合下單時的真實語意。
# 程序重啟即重置（重啟後以重啟當下為首次偵測），屬可接受的降級。
# 只在正規交易時段建錨：盤前現價是前收、期權鏈 volume 仍是前一交易日的量，
# 若此時建錨，當日盤中所有成交都會被以前收判定價內外。
_uoa_spot_anchor: BoundedCache = BoundedCache(max_size=2000)

# 同合約（symbol, expiry, strike, type, 美東日期）盤中觀測到的開倉方向集合：
# {"BTO"} / {"STO"} / {"BTO", "STO"}。當同一美東交易日內同時出現 BTO 與 STO，
# 代表全日累積量存在高雜訊流向翻轉，下游方向性策略應視為無效訊號。
_uoa_direction_history: BoundedCache = BoundedCache(max_size=2000)


def clear_uoa_direction_history() -> None:
    """清空盤中 UOA 同合約方向翻轉追蹤快取（供測試隔離使用）。"""
    _uoa_direction_history.clear()


def _record_uoa_direction_flip(
    symbol: str,
    expiry: str,
    strike: float,
    opt_type: str,
    action: Any,
    *,
    trade_date: Optional[date] = None,
) -> bool:
    """記錄同合約當日盤中開倉方向；同美東交易日內同時出現 BTO 與 STO 時回傳 True。"""
    side = extract_uoa_direction_side(action)
    ny_date = (
        trade_date if trade_date is not None else datetime.now(market_time.ny_tz).date()
    )
    key = (
        str(symbol).upper(),
        str(expiry),
        round(float(strike), 4),
        str(opt_type).upper(),
        ny_date,
    )
    observed = _uoa_direction_history.get(key)
    sides: set[str] = set(observed) if isinstance(observed, set) else set()
    if side is not None and side not in sides:
        sides.add(side)
        _uoa_direction_history[key] = sides
    return "BTO" in sides and "STO" in sides


# 夜間／盤前的 Yahoo 期權鏈 OI 與 bid/ask 常為 0，UOA 候選篩選（OI > 0）會得到空清單，
# 與「真的沒有異常活動」無法區分。以「OI > 0 的列數占比」判定 OI 未就緒
# （不用 ΣOI：夜間 NVDA 仍可能有零星 OI）。實測 2026-11-11：夜間 NVDA 2/165、
# TSLA 0/256、MRVL 0/206；日間 90/97、158/179。
_UOA_OI_READY_MIN_ROW_SHARE = 0.10

# {symbol: bool | None}：最近一次偵測的 OI 未就緒判定；None＝未實際取得期權鏈。
_chain_oi_missing_cache: BoundedCache = BoundedCache(max_size=500)


def last_chain_oi_missing(symbol: str) -> Optional[bool]:
    """最近一次 UOA 偵測的期權鏈 OI 是否未就緒（True＝未就緒，None＝無法判定）。"""
    value = _chain_oi_missing_cache.get(symbol)
    return value if isinstance(value, bool) else None


def _record_chain_oi_missing(
    symbol: str, chain_data: List[Tuple[str, "pd.DataFrame", float]]
) -> None:
    """依全部期權鏈的列占比記錄 OI 未就緒狀態。"""
    total_rows = 0
    oi_rows = 0
    for _exp, df, _vol in chain_data:
        total_rows += len(df)
        if "openInterest" in df.columns:
            oi_rows += int((df["openInterest"].fillna(0) > 0).sum())
    if total_rows <= 0:
        _chain_oi_missing_cache[symbol] = None
        return
    _chain_oi_missing_cache[symbol] = (
        oi_rows / total_rows
    ) < _UOA_OI_READY_MIN_ROW_SHARE


def _anchor_spot(
    symbol: str,
    expiry: str,
    strike: float,
    opt_type: str,
    spot: float,
    persist: bool = True,
) -> tuple[float, str]:
    now_ny = datetime.now(market_time.ny_tz)
    key = (symbol, expiry, round(strike, 4), str(opt_type).upper(), now_ny.date())
    anchored = _uoa_spot_anchor.get(key)
    if anchored is None:
        anchored = (spot, now_ny.strftime("%H:%M"))
        if persist:
            _uoa_spot_anchor[key] = anchored
    return anchored


def _is_regular_session() -> bool:
    """建錨用的時段判定；行事曆查詢失敗時保守視為非交易時段（不建錨）。"""
    try:
        return bool(market_time.is_market_open())
    except Exception as e:
        logger.warning(f"NYSE 行事曆查詢失敗，UOA 錨點本次不寫入: {e}")
        return False


async def _fetch_and_combine_chains(
    symbol: str,
    max_expiries: int = 4,
    force_live: bool = False,
    *,
    strict: bool = False,
) -> Tuple[float, List[Tuple[str, "pd.DataFrame", float]]]:
    """抓取現價與多個到期日的完整合併期權鏈（calls+puts 標記 option_type）。

    供 `detect_uoa()` 與 `detect_uoa_with_physical_caps()` 共用，確保兩者對
    同一 symbol 只發動一次期權鏈網路請求（`get_option_chain` 本身有 20 分鐘
    BoundedCache，但共用同一次 gather 可避免重複的 DataFrame 組裝與潛在的
    快取未命中窗口）。

    回傳 (spot_price, [(expiry, df_combined, total_chain_volume), ...])。
    若現價無效或無到期日資料，回傳 (0.0, [])。
    strict=True 時，無到期日、現價無效或任一目標到期日的期權鏈抓取失敗皆拋出
    `UoaFetchError`，且本函式不記 log（由呼叫端記一次）。
    """
    expiries = await market_data_service.get_all_option_expiries(symbol)
    if not expiries:
        if strict:
            raise UoaFetchError(f"[{symbol}] 無法取得期權到期日")
        return 0.0, []

    spot_price = 0.0
    quote_error: Optional[Exception] = None
    try:
        quote = await market_data_service.get_quote(symbol)
        spot_price = quote.get("c", 0.0) if quote else 0.0
    except Exception as e:
        if not strict:
            logger.warning(f"[{symbol}] 取得現價失敗: {e}")
        quote_error = e

    if spot_price <= 0:
        if strict:
            reason = f": {quote_error}" if quote_error else ""
            raise UoaFetchError(
                f"[{symbol}] 現價取得失敗或無效{reason}"
            ) from quote_error
        logger.error(
            f"[{symbol}] 現價異常或為零 ({spot_price})，熔斷期權鏈處理以防 Greeks 誤判。"
        )
        return 0.0, []

    target_expiries = expiries[:max_expiries]
    tasks = [
        market_data_service.get_option_chain(symbol, exp, force_live=force_live)
        for exp in target_expiries
    ]
    chains = await asyncio.gather(*tasks, return_exceptions=True)

    results: List[Tuple[str, pd.DataFrame, float]] = []
    for exp, chain in zip(target_expiries, chains):
        if isinstance(chain, BaseException) or not chain:
            cause = chain if isinstance(chain, BaseException) else None
            if strict:
                reason = f": {cause}" if cause else ""
                raise UoaFetchError(
                    f"[{symbol}] 到期日 {exp} 期權鏈抓取失敗{reason}"
                ) from cause
            if cause:
                logger.error(f"[{symbol}] 獲取到期日 {exp} 期權鏈失敗: {chain}")
            continue

        dfs = []
        total_chain_volume = 0.0

        if chain.calls is not None and not chain.calls.empty:
            df_calls = chain.calls.copy()
            df_calls["option_type"] = "CALL"
            dfs.append(df_calls)
            total_chain_volume += float(df_calls["volume"].sum())

        if chain.puts is not None and not chain.puts.empty:
            df_puts = chain.puts.copy()
            df_puts["option_type"] = "PUT"
            dfs.append(df_puts)
            total_chain_volume += float(df_puts["volume"].sum())

        if not dfs:
            continue

        df_combined = pd.concat(dfs, ignore_index=True)
        results.append((exp, df_combined, total_chain_volume))

    return spot_price, results


def _select_uoa_candidate_rows(
    df_combined: "pd.DataFrame", vol_oi_ratio: float, min_volume: int
) -> "pd.DataFrame":
    """雙軌 UOA 候選篩選：(1) Sweep 異動 Volume/OI 比值, (2) Whale Block 巨額名義價值。"""
    price_col = (
        df_combined["lastPrice"].fillna(0.0)
        if "lastPrice" in df_combined.columns
        else pd.Series(0.0, index=df_combined.index)
    )
    nominal_proxy = df_combined["volume"] * price_col * 100.0

    sweep_mask = (
        (df_combined["openInterest"] > 0)
        & (df_combined["volume"] > vol_oi_ratio * df_combined["openInterest"])
        & (df_combined["volume"] >= min_volume)
    )
    whale_block_mask = (
        (df_combined["openInterest"] > 0)
        & (df_combined["volume"] >= 500)
        & (nominal_proxy >= 250_000.0)
    )
    return df_combined[sweep_mask | whale_block_mask]


def _process_uoa_candidate_rows(
    symbol: str,
    exp: str,
    today_dt: date,
    df_uoa_candidates: "pd.DataFrame",
    total_chain_volume: float,
    spot_price: float,
    max_non_index_nominal: float,
    trading_day_elapsed_fraction: float = 1.0,
    anchor_enabled: bool = True,
    trade_date_ny: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """對已篩選出的候選列執行風控驗證、Greeks 計算與意圖分類，回傳結果 dict 列表。

    trading_day_elapsed_fraction: 由呼叫端 (`detect_uoa`/`detect_uoa_with_
    physical_caps`) 透過 `market_time.get_trading_day_elapsed_fraction()`
    計算一次後傳入（同一次偵測呼叫內所有候選列共用同一個時間點，避免逐列
    重複查詢 NYSE 行事曆）。用於將原始 `ratio` (Volume/OI) 正規化為
    `paced_ratio`——OI 是前一交易日收盤的固定值，Volume 卻隨盤中時間持續
    累積，同一個原始比值在開盤 10 分鐘與收盤前 10 分鐘代表的「異常程度」
    並不相同；`paced_ratio = ratio / trading_day_elapsed_fraction` 換算為
    「以目前速度外推至全天收盤的預估比值」，讓門檻在一天中任何時間點的意義
    趨於一致。預設 1.0（不正規化，等同原始 ratio）以維持向後相容。

    anchor_enabled: 是否允許寫入首次偵測現價錨點；呼叫端於非正規交易時段
    傳 False（既有錨點仍會沿用）。
    """
    results: List[Dict[str, Any]] = []
    ny_date = (
        trade_date_ny
        if trade_date_ny is not None
        else datetime.now(market_time.ny_tz).date()
    )

    try:
        exp_dt = datetime.strptime(exp, "%Y-%m-%d").date()
        dte = max((exp_dt - today_dt).days, 0.5)
        t_years = dte / 365.0
    except Exception as parse_err:
        logger.error(f"[{symbol}] 到期日格式解析失敗 {exp}: {parse_err}")
        return results

    for _, row in df_uoa_candidates.iterrows():
        vol = float(row["volume"])
        oi = float(row["openInterest"])
        strike = float(row["strike"])
        opt_type = row["option_type"]

        # 風控檢驗 1：總量守恆定律 (Data Cleanse)
        if vol > total_chain_volume:
            logger.warning(
                f"[{symbol}] 異常資料：單一合約成交量 ({vol}) 大於全鏈總量 ({total_chain_volume})。予以剔除。"
            )
            continue

        trade_price = (
            float(row["lastPrice"])
            if "lastPrice" in row
            and pd.notna(row["lastPrice"])
            and float(row["lastPrice"]) > 0
            else (
                (float(row["bid"]) + float(row["ask"])) / 2.0
                if "bid" in row
                and "ask" in row
                and pd.notna(row["bid"])
                and pd.notna(row["ask"])
                and float(row["ask"]) > 0
                else (
                    float(row.get("ask", 0.0) or 0.0)
                    or float(row.get("bid", 0.0) or 0.0)
                )
            )
        )

        # 風控檢驗 1.5：無套利下界。lastPrice 可能是現價大幅移動之前的舊成交，
        # 權利金低於內含價值時改用當下中價（方向分類隨之歸為 MIDPOINT），
        # 中價也不合理則剔除——舊成交價同時會污染名目金額與 BTO/STO 判定。
        row_bid = float(row["bid"]) if "bid" in row and pd.notna(row["bid"]) else 0.0
        row_ask = float(row["ask"]) if "ask" in row and pd.notna(row["ask"]) else 0.0
        sane_price = sanitize_option_trade_price(
            trade_price,
            row_bid,
            row_ask,
            strike,
            spot_price,
            str(opt_type).upper() == "CALL",
        )
        if sane_price is None:
            logger.warning(
                f"[{symbol}] 合約 {exp} {opt_type} {strike} 成交價 {trade_price:.2f} "
                f"低於內含價值且無合理報價，疑為過時成交，予以剔除。"
            )
            continue
        trade_price = sane_price

        # 風控檢驗 2：非指數虛擬名義價值過濾與 UOA 門檻 (一般標的 >= $50k，極端高波 IV > 80% 標的動態提升至 >= $250k 且成交量 >= 1000 口以過濾散戶雜訊)
        nominal_val = vol * trade_price * 100.0
        iv_val = float(row.get("impliedVolatility", 0.0) or 0.0)
        is_high_iv_noise = iv_val > 0.80
        min_nominal_threshold = 250_000.0 if is_high_iv_noise else 50_000.0
        min_vol_threshold = 1000.0 if is_high_iv_noise else 300.0

        if nominal_val < min_nominal_threshold or vol < min_vol_threshold:
            continue

        is_index = symbol in INDEX_SYMBOLS or symbol.startswith("^")
        if nominal_val > max_non_index_nominal and not is_index:
            logger.warning(
                f"[{symbol}] UOA 名義價值 ${nominal_val:,.2f} 超過限制。予以剔除。"
            )
            continue

        # 風控檢驗 3：異常 IV 熔斷與 Delta 深價內過濾

        # 報告精髓：防範非交易時段 SQLite 快取導致的 15.5% 等低 IV 異常
        if iv_val <= 0.02:  # IV 低於 2% 通常為異常快取或無流動性報價
            logger.warning(
                f"[{symbol}] 合約 {exp} {opt_type} {strike} 偵測到異常低 IV ({iv_val:.2f})，跳過 Greeks 計算。"
            )
            d_val = 0.0
        else:
            greeks = calculate_greeks(
                opt_type.lower(),
                spot_price,
                strike,
                t_years,
                iv_val,
                0.0,  # 假設無風險利率為 0 或外部傳入
            )
            d_val = greeks.get("delta", 0.0)

        # 深價內 (ITM) 排除邏輯（防止除權息或異常調整數據污染）
        # 閾值放寬至 0.95：0.70 會誤傷合法的深度避險 Put/Call (Whale_Hedge
        # 分類需要 Delta < -0.65 的深價內 Put 存活到分類邏輯，見
        # uoa_telemetry.py::classify_uoa_trade)，僅過濾真正異常值 (>0.95)。
        if abs(d_val) > 0.95:
            logger.warning(
                f"[{symbol}] 深價內合約 Delta ({d_val:.2f}) 疑似除權息未調整資料。予以剔除。"
            )
            continue

        # 6. 分類與結果封裝
        trade_type = row.get("trade_type")
        trade_type_inferred = not trade_type
        oi_change_is_proxy = not pd.notna(row.get("oi_change_net"))
        if not trade_type:
            trade_type = "BLOCK" if (vol > 1500 and int(vol) % 100 == 0) else "SWEEP"

        oi_change_net = (
            int(row.get("oi_change_net"))
            if pd.notna(row.get("oi_change_net"))
            else int(vol - oi)
        )

        trade_input = UOATradeInput(
            expiry=exp,
            strike_price=strike,
            option_type=opt_type,
            trade_price=trade_price,
            bid_price=float(row["bid"])
            if "bid" in row and pd.notna(row["bid"])
            else 0.0,
            ask_price=float(row["ask"])
            if "ask" in row and pd.notna(row["ask"])
            else 0.0,
            volume=int(vol),
            open_interest=int(oi),
            symbol=symbol,
        )

        anchor_spot, anchor_time = _anchor_spot(
            symbol, exp, strike, opt_type, spot_price, persist=anchor_enabled
        )
        class_delta = d_val
        if anchor_spot != spot_price and iv_val > 0.02:
            class_delta = calculate_greeks(
                opt_type.lower(), anchor_spot, strike, t_years, iv_val, 0.0
            ).get("delta", d_val)
        result = classify_uoa_trade(
            trade_input, current_price=anchor_spot, delta=class_delta
        )
        # 錨點價判為地板／天花板，但現價已穿越履約價 → 改寫為失效（錨點本身不動）
        intent_text, level_breached = apply_breached_level(
            result.intent,
            result.option_type,
            result.action,
            result.strike_price,
            spot_price,
        )
        is_flipped = _record_uoa_direction_flip(
            symbol,
            exp,
            strike,
            opt_type,
            result.action,
            trade_date=ny_date,
        )
        if is_flipped and UOA_DIRECTION_FLIP_TAG not in intent_text:
            intent_text += f"｜⚠️ {UOA_DIRECTION_FLIP_TAG}"
        direction_note = result.direction_note or (
            UOA_DIRECTION_FLIP_TAG if is_flipped else ""
        )

        basis_note = ""
        if spot_price > 0 and abs(anchor_spot - spot_price) / spot_price > 0.001:
            basis_note = (
                f"（價內外判定基準：首次偵測 {anchor_time} 現價 ${anchor_spot:.2f}）"
            )
            intent_text += basis_note
        paced_ratio = (
            result.ratio / trading_day_elapsed_fraction
            if trading_day_elapsed_fraction > 0
            else result.ratio
        )

        results.append(
            {
                "symbol": symbol,
                "expiry": exp,
                "strike": result.strike_price,
                "type": result.option_type,
                "volume": result.volume,
                "oi": result.open_interest,
                "ratio": result.ratio,
                "ratio_str": result.ratio_str,
                # 盤中時段進度正規化後的 Volume/OI 比值（外推至全天收盤的預估
                # 值）。刻意不取代既有 `ratio`（SWEEP/BLOCK 分類、物理封頂/
                # 進場鐵律等既有已校準門檻皆維持原始 ratio 語意不變），僅供
                # 新的消費端 (SL-主力對沖) 選用。
                "paced_ratio": round(paced_ratio, 4),
                "trade_price": result.trade_price,
                "bid_price": result.bid_price,
                "ask_price": result.ask_price,
                "action": result.action,
                "intent": intent_text,
                "classified_spot": anchor_spot,
                "level_breached": level_breached,
                # 價差標註改寫 intent 時據此保留判定基準註記
                "moneyness_basis_note": basis_note,
                "iv": round(iv_val, 4),
                "trade_type": trade_type,
                # 呈現層據此標「日累積」：資料源無逐筆 tape，trade_type 是量體推斷值
                "trade_type_inferred": trade_type_inferred,
                "oi_change_is_proxy": oi_change_is_proxy,
                "direction_note": direction_note,
                "direction_flipped": is_flipped,
                "direction_noise_tag": UOA_DIRECTION_FLIP_TAG if is_flipped else "",
                "direction_unverified": bool(oi_change_is_proxy),
                "oi_change_net": oi_change_net,
                "delta": result.delta,
                "dte": result.dte,
                "notional_value": nominal_val,
            }
        )

    return results


async def detect_uoa(
    symbol: str,
    max_expiries: int = 4,
    vol_oi_ratio: float = 3.0,
    min_volume: int = 300,
    max_non_index_nominal: float = 500_000_000.0,
    force_live: bool = False,
    *,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """
    偵測異常期權活動 (Unusual Options Activity)。
    支援雙軌判定：(1) 高量與未平倉比 (Sweep 異動), (2) 巨額名義價值機構大單 (Whale Block)。
    經過高並發 I/O 與 Pandas 向量化優化，並加入異常數據風控機制。
    strict=True 時抓取或偵測失敗拋出 `UoaFetchError`，預設回傳空清單。
    """
    try:
        spot_price, chain_data = await _fetch_and_combine_chains(
            symbol, max_expiries, force_live=force_live, strict=strict
        )
        if spot_price <= 0 or not chain_data:
            _chain_oi_missing_cache[symbol] = None
            return []
        _record_chain_oi_missing(symbol, chain_data)

        uoa_list: List[Dict[str, Any]] = []
        today_dt = datetime.now().date()
        today_ny = datetime.now(market_time.ny_tz).date()
        # 同一次偵測呼叫內所有候選列共用同一個交易時段進度快照，避免逐列
        # 重複查詢 NYSE 行事曆 (供 paced_ratio 正規化使用)。
        elapsed_fraction = market_time.get_trading_day_elapsed_fraction()
        in_session = _is_regular_session()

        for exp, df_combined, total_chain_volume in chain_data:
            df_uoa_candidates = _select_uoa_candidate_rows(
                df_combined, vol_oi_ratio, min_volume
            )
            if df_uoa_candidates.empty:
                continue

            uoa_list.extend(
                _process_uoa_candidate_rows(
                    symbol,
                    exp,
                    today_dt,
                    df_uoa_candidates,
                    total_chain_volume,
                    spot_price,
                    max_non_index_nominal,
                    trading_day_elapsed_fraction=elapsed_fraction,
                    anchor_enabled=in_session,
                    trade_date_ny=today_ny,
                )
            )

        # 價差配對必須在截斷前五大之前做，否則另一腿可能已被截掉
        annotate_spread_structures(uoa_list)
        annotate_straddle_structures(uoa_list)
        # 依權利金金額（名目價值）降序排列，取前 5 大，更能反映真實機構資金規模
        return sorted(uoa_list, key=lambda x: x["notional_value"], reverse=True)[:5]

    except Exception as e:
        _chain_oi_missing_cache[symbol] = None
        # strict 抓取失敗由呼叫端記一次，偵測器不重複記錄。
        if strict and isinstance(e, UoaFetchError):
            raise
        logger.error(f"[{symbol}] UOA 偵測嚴重失敗: {e}", exc_info=True)
        if strict:
            raise UoaFetchError(f"[{symbol}] UOA 偵測嚴重失敗: {e}") from e
        return []


async def detect_uoa_with_physical_caps(
    symbol: str,
    max_expiries: int = 4,
    vol_oi_ratio: float = 3.0,
    min_volume: int = 300,
    max_non_index_nominal: float = 500_000_000.0,
    physical_cap_ratio: float = 0.8,
    physical_cap_min_volume: int = 500,
    force_live: bool = False,
    *,
    strict: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """偵測異常期權活動，並額外對完整期權鏈（非僅前 5 大 UOA）掃描 STO 物理封頂。

    回傳 (top5_uoa_list, physical_cap_strikes)：
    - top5_uoa_list：與 `detect_uoa()` 完全相同的前 5 大 UOA 清單。
    - physical_cap_strikes：全期權鏈中 Bid-side Volume/OI 比例 >= physical_cap_ratio
      (預設 0.8x) 且成交量 >= physical_cap_min_volume (預設 500 口)，且啟發式分類
      (`classify_uoa_trade`) 判定為 STO(Bid) 的履約價清單。此為「Bid-side 成交量」
      的啟發式代理指標（yfinance/edge scraper 未提供真實買方分邊成交量 tape），
      供「現貨重砲」等進場建議的一票否決旗標使用。

    與 `detect_uoa()` 共用同一次期權鏈抓取 (`_fetch_and_combine_chains`)，
    不發動額外網路請求。
    strict=True 時抓取或偵測失敗拋出 `UoaFetchError`，預設回傳 ([], [])。
    """
    try:
        spot_price, chain_data = await _fetch_and_combine_chains(
            symbol, max_expiries, force_live=force_live, strict=strict
        )
        if spot_price <= 0 or not chain_data:
            _chain_oi_missing_cache[symbol] = None
            return [], []
        _record_chain_oi_missing(symbol, chain_data)

        uoa_list: List[Dict[str, Any]] = []
        physical_cap_strikes: List[Dict[str, Any]] = []
        today_dt = datetime.now().date()
        today_ny = datetime.now(market_time.ny_tz).date()
        elapsed_fraction = market_time.get_trading_day_elapsed_fraction()
        in_session = _is_regular_session()

        for exp, df_combined, total_chain_volume in chain_data:
            df_uoa_candidates = _select_uoa_candidate_rows(
                df_combined, vol_oi_ratio, min_volume
            )
            if not df_uoa_candidates.empty:
                uoa_list.extend(
                    _process_uoa_candidate_rows(
                        symbol,
                        exp,
                        today_dt,
                        df_uoa_candidates,
                        total_chain_volume,
                        spot_price,
                        max_non_index_nominal,
                        trading_day_elapsed_fraction=elapsed_fraction,
                        anchor_enabled=in_session,
                        trade_date_ny=today_ny,
                    )
                )

            # 全鏈 STO 物理封頂掃描（非僅前 5 大候選）：
            # ratio = volume/OI >= physical_cap_ratio 改寫為乘法比較，避免除以 0。
            cap_mask = (
                (df_combined["openInterest"] > 0)
                & (df_combined["volume"] >= physical_cap_min_volume)
                & (
                    df_combined["volume"]
                    >= physical_cap_ratio * df_combined["openInterest"]
                )
            )
            df_cap_candidates = df_combined[cap_mask]
            for _, row in df_cap_candidates.iterrows():
                vol = float(row["volume"])
                oi = float(row["openInterest"])
                strike = float(row["strike"])
                opt_type = row["option_type"]
                bid_p = (
                    float(row["bid"]) if "bid" in row and pd.notna(row["bid"]) else 0.0
                )
                ask_p = (
                    float(row["ask"]) if "ask" in row and pd.notna(row["ask"]) else 0.0
                )
                trade_price = (
                    float(row["lastPrice"])
                    if "lastPrice" in row
                    and pd.notna(row["lastPrice"])
                    and float(row["lastPrice"]) > 0
                    else ((bid_p + ask_p) / 2.0 if ask_p > 0 else (ask_p or bid_p))
                )

                sane_cap_price = sanitize_option_trade_price(
                    trade_price,
                    bid_p,
                    ask_p,
                    strike,
                    spot_price,
                    str(opt_type).upper() == "CALL",
                )
                if sane_cap_price is None:
                    continue
                trade_price = sane_cap_price

                cap_trade_input = UOATradeInput(
                    expiry=exp,
                    strike_price=strike,
                    option_type=opt_type,
                    trade_price=trade_price,
                    bid_price=bid_p,
                    ask_price=ask_p,
                    volume=int(vol),
                    open_interest=int(oi),
                    symbol=symbol,
                )
                cap_result = classify_uoa_trade(
                    cap_trade_input, current_price=spot_price
                )
                is_cap_flipped = _record_uoa_direction_flip(
                    symbol,
                    exp,
                    strike,
                    opt_type,
                    cap_result.action,
                    trade_date=today_ny,
                )
                if (
                    cap_result.action == "🔴 賣出開倉 (STO - Bid)"
                    and not is_cap_flipped
                ):
                    cap_dte = max(0, int(cap_result.dte))
                    physical_cap_strikes.append(
                        {
                            "strike": strike,
                            "type": opt_type,
                            "ratio": cap_result.ratio,
                            "volume": int(vol),
                            "oi": int(oi),
                            "expiry": exp,
                            "dte": cap_dte,
                            "sto_dte_bucket": classify_sto_dte_bucket(cap_dte),
                            "action": "STO",
                            "notional_value": vol * trade_price * 100.0,
                        }
                    )

        annotate_spread_structures(uoa_list)
        annotate_straddle_structures(uoa_list)
        top5_uoa_list = sorted(
            uoa_list, key=lambda x: x["notional_value"], reverse=True
        )[:5]

        # 跨式／價差賣出腿不是方向性地板或天花板：標記供呈現層過濾
        def _leg_key(e: dict) -> tuple:
            return (
                e.get("expiry"),
                float(e.get("strike", 0.0)),
                str(e.get("type", "")).upper(),
            )

        leg_keys = {
            _leg_key(e)
            for e in uoa_list
            if e.get("structure") == "STRADDLE" or e.get("spread_role") == "SHORT_LEG"
        }
        # 貸方價差（Bear Call／Bull Put）賣出腿另記，供呈現層與影子判定使用
        credit_keys = {
            _leg_key(e)
            for e in uoa_list
            if e.get("spread_role") == "SHORT_LEG" and e.get("spread_credit")
        }
        for cap in physical_cap_strikes:
            _ck = _leg_key(cap)
            if _ck in leg_keys:
                cap["structure_leg"] = True
                if _ck in credit_keys:
                    cap["spread_credit"] = True
        return top5_uoa_list, physical_cap_strikes

    except Exception as e:
        _chain_oi_missing_cache[symbol] = None
        # strict 抓取失敗由呼叫端記一次，偵測器不重複記錄。
        if strict and isinstance(e, UoaFetchError):
            raise
        logger.error(f"[{symbol}] UOA 物理封頂偵測嚴重失敗: {e}", exc_info=True)
        if strict:
            raise UoaFetchError(f"[{symbol}] UOA 物理封頂偵測嚴重失敗: {e}") from e
        return [], []
