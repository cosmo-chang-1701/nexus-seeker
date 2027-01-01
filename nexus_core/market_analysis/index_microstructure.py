import httpx
import logging
import math
import time
import config
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, NamedTuple, Optional

# 薄牆門檻定義見 gex_wall_depth.py（stdlib 葉模組，避免循環匯入）；此處重新匯出
# 以維持既有匯入路徑 (`from market_analysis.index_microstructure import ...`)。
from market_analysis.gex_wall_depth import (  # noqa: F401
    GEX_THIN_WALL_THRESHOLD,
    GEX_WALL_MIN_DEPTH_RATIO,
    thin_wall_threshold,
)
from market_analysis.push_engine.sto_cap import is_weekly_pin_noise_sto
from market_analysis.spx_flip_buffer import (
    BufferResolution,
    BufferSnapshot,
    resolve_effective_buffer,
    snapshot_from_prices,
)
from market_analysis.uoa_telemetry import is_uoa_direction_flipped

from services.background_tasks import spawn_background
from services.bounded_cache import BoundedCache
from services.edge_auth import edge_client_kwargs

logger = logging.getLogger(__name__)

# get_market_regime() 快取：該值為全域、與使用者無關的單一市況判讀，但過去完全
# 未快取，導致動態轉倉引擎單一使用者單一 30 分鐘週期內最多被獨立呼叫 4 次
# (Scenario 2/4/5)，且 intraday_pipeline.py 的自選股心跳評估每檔標的又各自呼叫
# 一次，每次呼叫皆會觸發 fetch_gex_metrics()/fetch_liquidity_metrics() 兩支未快取
# 的邊緣爬蟲 HTTP 端點。TTL 刻意設定較短 (60 秒)：此值會直接影響
# SHORT_GAMMA_CRITICAL/SYSTEMIC_LIQUIDITY_CRISIS 期間凍結買方進場等真實交易安全
# 機制，過長的 TTL 會讓危機偵測延遲生效。
_MARKET_REGIME_CACHE_TTL: float = 60.0
_market_regime_cache_value: Optional[str] = None
_market_regime_cache_expiry: float = 0.0


@dataclass(frozen=True)
class MarketRegimeInputs:
    """最近一次 regime 計算所用的輸入快照（Flip 為通過時效與離群閘門後的值）。

    `buffer` 為跨面板解析後的緩衝；`panels` 為未解析的各面板快照（含時間戳）。
    """

    regime: str
    vix: Optional[float]
    vts_ratio: Optional[float]
    spy_spot: Optional[float]
    gamma_flip: Optional[float]
    computed_at: float
    buffer: Optional[BufferResolution] = None
    panels: tuple[tuple[str, BufferSnapshot], ...] = ()


_market_regime_inputs_value: Optional[MarketRegimeInputs] = None

# 無即時報價而以期權鏈現價估算時的面板名稱；收盤紀錄僅在其帶資料時間時採用
CHAIN_ESTIMATE_PANEL = "期權鏈估算"

# fetch_core_macro_metrics() 快取：所有現有呼叫端皆非次秒級時效需求 (排程本身即
# 每 30 分鐘一次，其餘呼叫端僅在 KV 快取為空時才觸發 fallback)，故給予較長 TTL。
_CORE_MACRO_METRICS_CACHE_TTL: float = 150.0
_core_macro_metrics_cache_value: Optional[dict] = None
_core_macro_metrics_cache_expiry: float = 0.0

# get_spx_capped_from_above_signal() 快取：動態轉倉引擎 Scenario 5 的 Covered
# Call Overlay 分支每 30 分鐘週期對每一檔符合條件的 CORE 持倉評估一次，此訊號
# 本身與個別持倉無關 (純大盤 SPY 結構判讀)，TTL 刻意比 get_market_regime()
# 寬鬆 (300 秒，比照 _STRUCTURAL_SIGNALS_CACHE_TTL 的設計理由)：此訊號僅用於
# 門控一個防禦性加碼收租建議，並非即時進場閘門，不需要 60 秒等級的新鮮度，
# 過短的 TTL 只會讓同一輪次內每檔 CORE 持倉各自重複觸發一次 UOA 掃描。
_SPX_CAPPED_SIGNAL_CACHE_TTL: float = 300.0
_spx_capped_signal_cache_value: Optional[dict] = None
_spx_capped_signal_cache_expiry: float = 0.0

# fetch_symbol_gex_metrics() 的 SWR 背景刷新退避：舊實作在快取持續處於過期狀態
# 時，每一次呼叫都會無條件重新 asyncio.create_task 一個新的背景 scrape（即使
# SingleFlightManager 已經在同一瞬間去重併發呼叫，但兩次呼叫只要間隔超過任務
# 完成時間，就會各自觸發一次全新的嘗試）。當上游邊緣爬蟲持續故障時，這會對同一
# 個持續失敗的下游造成密集重試 (thundering herd)。改為記錄每個 symbol 最近一次
# 觸發背景刷新的時間，若距上次嘗試未滿此退避窗口，本次呼叫僅回傳過期快取、不再
# 額外觸發背景刷新，退避窗口本身遠短於 edge 輪詢/心跳週期，故不影響正常情況下
# 的資料新鮮度恢復速度。
_GEX_SWR_REFRESH_BACKOFF_SECONDS: float = 60.0
_gex_swr_last_attempt: BoundedCache = BoundedCache(max_size=300)

# ── 大盤 SPY Gamma Flip 合理性閘門（單一來源）─────────────────────────────
# 非對稱容許區間 [spot × (1 − BELOW), spot × (1 + ABOVE)]：
# - Flip 高於現價 = 現價已跌入負 Gamma（short gamma 方向）。崩跌時 Flip 會遠
#   高於現價（SPY 急跌 12% 時真實 Flip 約高於現價 10–14%），丟掉它等於讓
#   short_gamma_critical 在最需要時失效。上限因此放寬到與 edge
#   `find_gamma_flip()` 搜尋區間（spot ± 20%）一致——edge 不可能算出超過此
#   範圍的合法 Flip，超過者必為資料錯誤。
# - Flip 低於現價 = 正 Gamma 區（long gamma 方向）。誤丟只會讓判定降為未知
#   （fail-closed），誤收遠端雜訊卻會把 regime 確定判成寬鬆，因此維持較嚴的 8%。
# fetch_gex_metrics()、get_market_regime()、/market 面板、交易員終端 header、
# /force_macro_update 共用此閘門；SPY 個股期權鏈備援估算的 bracket 亦同。
MACRO_GEX_FLIP_MAX_BELOW_SPOT_PCT: float = 0.08
MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT: float = 0.20


def is_macro_gamma_flip_outlier(flip: Any, spot: Any) -> bool:
    """大盤 SPY Gamma Flip 是否落在合理區間外（離群雜訊）。

    `flip` 與 `spot` 皆為有效正數時才判定；任一缺值、非數值或 ≤ 0 時回傳
    False（「缺值」與「離群」分開處理，由呼叫端各自決定是否視為未知）。
    `flip` 與 `spot` 須為同一尺度（SPY 對 SPY，或 SPX 對 SPX）。
    """
    if isinstance(flip, bool) or isinstance(spot, bool):
        return False
    try:
        flip_f = float(flip)
        spot_f = float(spot)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(flip_f) and math.isfinite(spot_f)):
        return False
    if flip_f <= 0.0 or spot_f <= 0.0:
        return False
    deviation = (flip_f - spot_f) / spot_f
    if deviation >= 0.0:
        return deviation > MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT
    return -deviation > MACRO_GEX_FLIP_MAX_BELOW_SPOT_PCT


# edge `/api/v1/scrape/macro/gex` 舊版（不帶 `is_fallback`）的靜態備援常數
_LEGACY_EDGE_GEX_FALLBACK: Dict[str, float] = {
    "spy_spot": 510.0,
    "gamma_flip": 515.0,
}


def invalidate_market_regime_cache() -> None:
    """清除 get_market_regime() 的記憶體快取，供 /force_macro_update 等手動刷新
    流程於成功刷新 GEX/流動性數據後呼叫，避免管理員手動強制刷新後仍看到過期的
    市況判讀結果長達一個 TTL 週期。"""
    global _market_regime_cache_value, _market_regime_cache_expiry
    global _market_regime_inputs_value
    _market_regime_cache_value = None
    _market_regime_cache_expiry = 0.0
    _market_regime_inputs_value = None


def invalidate_core_macro_metrics_cache() -> None:
    """清除 fetch_core_macro_metrics() 的記憶體快取，語意同 invalidate_market_regime_cache()。"""
    global _core_macro_metrics_cache_value, _core_macro_metrics_cache_expiry
    _core_macro_metrics_cache_value = None
    _core_macro_metrics_cache_expiry = 0.0


def invalidate_spx_capped_from_above_signal_cache() -> None:
    """清除 get_spx_capped_from_above_signal() 的記憶體快取，語意同
    invalidate_market_regime_cache()。"""
    global _spx_capped_signal_cache_value, _spx_capped_signal_cache_expiry
    _spx_capped_signal_cache_value = None
    _spx_capped_signal_cache_expiry = 0.0


async def fetch_gex_metrics(allow_empty: bool = False) -> Dict[str, float]:
    """呼叫邊緣爬蟲獲取大盤的 Gamma Flip Line 與 Put Wall 價位。

    :param allow_empty: 若為 True，在無有效即時資料且無歷史快取時回傳空 dict {}，
                       供「大盤與總經數據更新」避免使用硬編碼預設值。
    """
    import time
    import asyncio
    from database.cache import save_kv_cache, get_kv_cache

    fallback = {"spy_spot": 510.0, "gamma_flip": 515.0, "put_wall": 505.0}
    cache_key = "macro_gex_metrics_cache"

    async def _last_known_good_or_fallback() -> Dict[str, float]:
        try:
            cached_obj = await asyncio.to_thread(get_kv_cache, cache_key)
        except Exception as e:
            logger.warning(f"讀取 macro GEX 快取失敗: {e}")
            cached_obj = None
        if isinstance(cached_obj, dict) and isinstance(cached_obj.get("data"), dict):
            cached_data = cached_obj["data"]
            # 排除陳舊硬編碼預設值，以及修正前寫入的離群 Flip（與即時路徑同一閘門）
            if _is_edge_fallback_payload(cached_data, _LEGACY_EDGE_GEX_FALLBACK):
                pass
            elif is_macro_gamma_flip_outlier(
                cached_data.get("gamma_flip"), cached_data.get("spy_spot")
            ):
                logger.warning(
                    f"macro GEX 快取的 Gamma Flip ({cached_data.get('gamma_flip')}) "
                    f"偏離快取現價 ({cached_data.get('spy_spot')}) 超出合理區間，"
                    "不作為 last-known-good 採用"
                )
            else:
                return {
                    **cached_data,
                    "_is_stale_cache": True,
                    # 無時間戳的舊快取記為 0.0 (視為已過期)
                    "_cache_timestamp": float(cached_obj.get("timestamp") or 0.0),
                }
        if allow_empty:
            return {}
        return fallback

    if not getattr(config, "TUNNEL_URL", ""):
        await save_kv_cache("macro_gex_is_fallback", 1)
        return await _last_known_good_or_fallback()
    try:
        async with httpx.AsyncClient(timeout=10.0, **edge_client_kwargs()) as client:
            res = await client.get(f"{config.TUNNEL_URL}/api/v1/scrape/macro/gex")
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success" and isinstance(
                    data.get("data"), dict
                ):
                    gex_data = data["data"]
                    try:
                        spy_spot_val = float(gex_data.get("spy_spot") or 0.0)
                        gamma_flip_val = float(gex_data.get("gamma_flip") or 0.0)
                    except (TypeError, ValueError):
                        spy_spot_val, gamma_flip_val = 0.0, 0.0
                    is_outlier = is_macro_gamma_flip_outlier(
                        gamma_flip_val, spy_spot_val
                    )
                    # gamma_flip 缺值或 ≤ 0（edge 搜尋區間內無交叉）同樣不可寫入：
                    # 舊版會寫入預設值 515.0 或 0.0 並把 is_fallback 清為 0。
                    is_fake_fallback = (
                        _is_edge_fallback_payload(gex_data, _LEGACY_EDGE_GEX_FALLBACK)
                        or spy_spot_val <= 0.0
                        or gamma_flip_val <= 0.0
                        or is_outlier
                    )
                    if not is_fake_fallback:
                        await save_kv_cache("macro_spy_spot", spy_spot_val)
                        await save_kv_cache("macro_spy_gamma_flip", gamma_flip_val)
                        await save_kv_cache(
                            "macro_gamma_flip_line", gamma_flip_val * 10.0
                        )
                        await save_kv_cache("macro_gex_is_fallback", 0)
                        await save_kv_cache(
                            cache_key, {"data": gex_data, "timestamp": time.time()}
                        )
                        return gex_data  # type: ignore
                    elif is_outlier:
                        logger.warning(
                            f"Tunnel Scraper 回傳 Gamma Flip ({gamma_flip_val}) 偏離現貨 "
                            f"({spy_spot_val}) 超出合理區間 (下 "
                            f"{MACRO_GEX_FLIP_MAX_BELOW_SPOT_PCT:.0%}／上 "
                            f"{MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT:.0%})，判定為異常"
                            "合約雜訊，拒絕寫入快取"
                        )
                    elif gamma_flip_val <= 0.0 and spy_spot_val > 0.0:
                        logger.warning(
                            "Tunnel Scraper 回傳的 Gamma Flip 缺值或為 0（搜尋區間內"
                            "無交叉），視為備援，不寫入快取"
                        )
                    else:
                        logger.warning(
                            "Tunnel Scraper 回傳靜態預設值 fallback，拒絕作為即時數據採用"
                        )
    except Exception as e:
        logger.warning(f"無法從 Tunnel Scraper 獲取 GEX 數據: {e}")
    await save_kv_cache("macro_gex_is_fallback", 1)
    return await _last_known_good_or_fallback()


async def get_market_regime() -> str:
    """根據 VIX、VTS 比率以及 SPY 現貨價與零 Gamma 線的相對位置，判讀當前市場 Regime。

    全域記憶體快取 (TTL=_MARKET_REGIME_CACHE_TTL)：該值與呼叫端使用者無關，透過
    SingleFlightManager 防止快取未命中時的併發重複抓取。詳見模組頂部快取變數註解。
    """
    global _market_regime_cache_value, _market_regime_cache_expiry

    now = time.time()
    if _market_regime_cache_value is not None and now < _market_regime_cache_expiry:
        return _market_regime_cache_value

    from services.single_flight import SingleFlightManager

    regime = await SingleFlightManager.run(
        "get_market_regime", _compute_market_regime_uncached
    )
    _market_regime_cache_value = regime
    _market_regime_cache_expiry = time.time() + _MARKET_REGIME_CACHE_TTL
    return regime  # type: ignore


async def get_market_regime_inputs() -> Optional[MarketRegimeInputs]:
    """回傳與當前 get_market_regime() 結果一致且未逾 TTL 的輸入快照；否則 None。

    不額外發出網路請求（僅透過 get_market_regime() 取得／刷新快取）。
    """
    regime = await get_market_regime()
    snap = _market_regime_inputs_value
    if snap is None or snap.regime != regime:
        return None
    if time.time() - snap.computed_at > _MARKET_REGIME_CACHE_TTL:
        return None
    return snap


def _record_market_regime_inputs(
    regime: str,
    vix: Optional[float],
    vts_ratio: Optional[float],
    spy_spot: Optional[float],
    gamma_flip: Optional[float],
    panels: tuple[tuple[str, BufferSnapshot], ...] = (),
) -> None:
    global _market_regime_inputs_value
    _market_regime_inputs_value = MarketRegimeInputs(
        regime=regime,
        vix=vix,
        vts_ratio=vts_ratio,
        spy_spot=spy_spot,
        gamma_flip=gamma_flip,
        computed_at=time.time(),
        buffer=resolve_effective_buffer(dict(panels)) if panels else None,
        panels=panels,
    )


# ── 大盤 Gamma Flip 區間與深層破位三重鎖門檻 ─────────────────────────────
GAMMA_FLIP_DEEP_BREACH_PCT: float = 1.0
DEEP_BREAKDOWN_MIN_VIX: float = 22.0
DEEP_BREAKDOWN_MIN_VTS: float = 1.0
_BREACH_EPS: float = 1e-9
_LIQUIDITY_SCRAPE_TIMEOUT_SECONDS: float = 25.0


def compute_gamma_flip_breach_pct(
    spot: Optional[float], gamma_flip: Optional[float]
) -> Optional[float]:
    """計算現貨低於 Gamma Flip 的百分比幅度（正值代表已跌破 Flip）。

    任一輸入缺失、非有限數值或 ≤ 0 時回傳 None。
    """
    if (
        spot is None
        or gamma_flip is None
        or isinstance(spot, bool)
        or isinstance(gamma_flip, bool)
    ):
        return None
    try:
        spot_f = float(spot)
        flip_f = float(gamma_flip)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(spot_f) and math.isfinite(flip_f)):
        return None
    if spot_f <= 0.0 or flip_f <= 0.0:
        return None
    return (flip_f - spot_f) / flip_f * 100.0


def classify_gamma_flip_zone(spot: Optional[float], gamma_flip: Optional[float]) -> str:
    """依現貨相對 Gamma Flip 的偏離幅度分類：
    - "POSITIVE_GAMMA": 現貨 >= Gamma Flip (breach <= 0)
    - "SHALLOW_NEGATIVE_GAMMA": 0% < breach <= 1.0%（淺負 Gamma 區）
    - "DEEP_BREAKDOWN": breach > 1.0%（深層破位）
    - "UNKNOWN": 任一輸入未知或無效
    """
    breach = compute_gamma_flip_breach_pct(spot, gamma_flip)
    if breach is None:
        return "UNKNOWN"
    if breach <= 0.0:
        return "POSITIVE_GAMMA"
    if breach <= GAMMA_FLIP_DEEP_BREACH_PCT + _BREACH_EPS:
        return "SHALLOW_NEGATIVE_GAMMA"
    return "DEEP_BREAKDOWN"


def is_deep_breakdown_triple_lock(
    vix: Optional[float],
    vts_ratio: Optional[float],
    spot: Optional[float],
    gamma_flip: Optional[float],
) -> bool:
    """深層破位三重硬鎖：VIX >= 22.0 且 VTS > 1.00 且現貨低於 Flip > 1.0%。"""
    if (
        vix is None
        or vts_ratio is None
        or isinstance(vix, bool)
        or isinstance(vts_ratio, bool)
    ):
        return False
    try:
        vix_f = float(vix)
        vts_f = float(vts_ratio)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(vix_f) and math.isfinite(vts_f)):
        return False
    breach = compute_gamma_flip_breach_pct(spot, gamma_flip)
    if breach is None:
        return False
    return (
        vix_f >= DEEP_BREAKDOWN_MIN_VIX - _BREACH_EPS
        and vts_f > DEEP_BREAKDOWN_MIN_VTS + _BREACH_EPS
        and breach > GAMMA_FLIP_DEEP_BREACH_PCT + _BREACH_EPS
    )


# 大盤 GEX last-known-good 快取供判定使用的最長時效：涵蓋週末/長假 (週五
# 收盤後 edge 失敗到週一盤中約 2.5 天)，超過即視為未知——OI 結構已換手。
# regime 判定、/market 面板與 /force_macro_update 共用此門檻。
MACRO_GEX_STALE_MAX_AGE_SECONDS: float = 3 * 24 * 3600.0


def _and3(*vals: Optional[bool]) -> Optional[bool]:
    """三值邏輯 AND：任一為 False → False；全部為 True → True；其餘 (含未知) → None。"""
    if any(v is False for v in vals):
        return False
    if all(v is True for v in vals):
        return True
    return None


def _panel_snapshot(spot: Any, flip: Any, spot_ts: Any, flip_ts: Any) -> BufferSnapshot:
    """單一面板快照；離群的 Flip 視為缺值。"""
    if is_macro_gamma_flip_outlier(flip, spot):
        flip = None
    return snapshot_from_prices(spot, flip, spot_ts, flip_ts)


def _load_macro_panel_snapshot() -> Optional[BufferSnapshot]:
    """總經面板使用的 KV 現價與 Flip；缺時間戳或逾 GEX 快取時效回 None。"""
    from database.cache import get_kv_cache_with_updated_at

    spot, spot_at = get_kv_cache_with_updated_at("macro_spy_spot")
    flip, flip_at = get_kv_cache_with_updated_at("macro_spy_gamma_flip")
    if spot_at is None or flip_at is None:
        return None
    if time.time() - flip_at.timestamp() > MACRO_GEX_STALE_MAX_AGE_SECONDS:
        return None
    return _panel_snapshot(spot, flip, spot_at.timestamp(), flip_at.timestamp())


async def _compute_market_regime_uncached() -> str:
    """get_market_regime() 的實際運算邏輯 (無快取)，供快取層與 SingleFlight 呼叫。

    回傳 "SYSTEMIC_LIQUIDITY_CRISIS" | "SHORT_GAMMA_CRITICAL" | "NORMAL" | "UNKNOWN"。

    **未知就是未知**：VIX、VTS、SPY 現價、Gamma Flip、TED Spread 任一抓不到時
    不再補備援常數 (過去 vix 18、vts 0.95、spy 510、flip 515——SPY 實際約 670
    時「SPY < Flip」永遠不成立，危機 regime 永遠不會觸發)。各條件以三值邏輯
    判定：能確定成立 → 對應危機；能確定不成立 → NORMAL；無法確定 → "UNKNOWN"，
    由消費端 fail-closed (不開新倉、不加碼)。
    """
    from services.market_data_service import (
        get_vix_spot_strict,
        get_vix_term_structure,
        get_quote,
    )

    # 1. 大盤 GEX：只採用真實資料或 last-known-good 快取，不採靜態備援值。
    # 即時抓取的快照不帶時間戳，以發出請求的時刻代替；盤外時段其現價可能是
    # 更早的成交價，故此值不代表現價的實際成交時間。
    gex_requested_at = time.time()
    try:
        gex_data = await fetch_gex_metrics(allow_empty=True)
    except Exception as e:
        logger.warning(f"獲取大盤 GEX 失敗: {e}")
        gex_data = {}
    # last-known-good 快取超過 MACRO_GEX_STALE_MAX_AGE_SECONDS 即視為未知：
    # edge 停擺數週後，拿幾週前的 Flip 和即時 SPY 比較會把 regime 確定判成
    # NORMAL (或反向誤判危機)，違反「未知就是未知」。
    if isinstance(gex_data, dict) and gex_data.get("_is_stale_cache"):
        try:
            cache_age = time.time() - float(gex_data.get("_cache_timestamp") or 0.0)
        except (TypeError, ValueError):
            cache_age = float("inf")
        if cache_age > MACRO_GEX_STALE_MAX_AGE_SECONDS:
            logger.warning(
                f"大盤 GEX 快取已過期 ({cache_age / 3600:.1f}h)，Gamma Flip 視為未知"
            )
            gex_data = {}
    gamma_flip: Optional[float] = None
    try:
        gf_raw = gex_data.get("gamma_flip") if isinstance(gex_data, dict) else None
        if gf_raw is not None and float(gf_raw) > 0:
            gamma_flip = float(gf_raw)
    except (TypeError, ValueError):
        gamma_flip = None

    # 2. VIX (即時 quote，未知為 None)
    vix: Optional[float] = None
    try:
        vix = await get_vix_spot_strict()
    except Exception as e:
        logger.warning(f"獲取 VIX 指標失敗: {e}")

    # 3. VTS 期限結構 (is_valid 為 False 視為未知)
    vts_ratio: Optional[float] = None
    try:
        vts = await get_vix_term_structure()
        if vts.get("is_valid") and vts.get("vts_ratio") is not None:
            vts_ratio = float(vts["vts_ratio"])
    except Exception as e:
        logger.warning(f"獲取 VIX 期限結構失敗: {e}")

    # 4. SPY 現貨價 (quote 優先，退回同一份 GEX 資料內的 spot；皆無則未知)
    spy_spot: Optional[float] = None
    quote_spot: Optional[float] = None
    quote_ts: Any = None
    try:
        spy_quote = await get_quote("SPY")
        q_raw = spy_quote.get("c") if spy_quote else None
        if q_raw is not None and float(q_raw) > 0:
            spy_spot = quote_spot = float(q_raw)
            quote_ts = spy_quote.get("t") or None
    except Exception as e:
        logger.warning(f"獲取 SPY 即時報價失敗: {e}")
    if spy_spot is None and isinstance(gex_data, dict):
        try:
            g_spot = gex_data.get("spy_spot")
            if g_spot is not None and float(g_spot) > 0:
                spy_spot = float(g_spot)
        except (TypeError, ValueError):
            spy_spot = None

    # 4a. 大盤 GEX 端點與有效快取皆無法取得有效 Flip 時，比照 /market 與 /force_macro_update
    # 改以 SPY 個股期權鏈備援估算（仍須通過下方 4b 合理性閘門）。
    flip_estimated = False
    chain_spot: Optional[float] = None
    chain_ts: Any = None
    if gamma_flip is None:
        try:
            spy_gex = await fetch_symbol_gex_metrics("SPY", force_live=False)
            spot_calc = float(spy_gex.get("spot", 0.0) or 0.0)
            if spot_calc > 0:
                calc_flip = estimate_macro_spy_gamma_flip(
                    spy_gex.get("gex_profile", {}), spot_calc
                )
                if calc_flip > 0:
                    gamma_flip = calc_flip
                    flip_estimated = True
                    chain_spot = spot_calc
                    chain_ts = spy_gex.get("_data_ts") or None
                    if spy_spot is None:
                        spy_spot = spot_calc
        except Exception as e:
            logger.warning(f"SPY 個股期權鏈備援估算 Gamma Flip 失敗: {e}")

    # 4b. 合理性閘門：Flip 相對現價離群（例如修正前寫入的快取雜訊）視為未知，
    # 與 fetch_gex_metrics() 寫入端、/market 面板共用 is_macro_gamma_flip_outlier()。
    if is_macro_gamma_flip_outlier(gamma_flip, spy_spot):
        logger.warning(
            f"大盤 Gamma Flip ({gamma_flip}) 偏離 SPY 現價 ({spy_spot}) 超出合理區間，"
            "視為未知"
        )
        gamma_flip = None

    # 5. 跨資產流動性 (備援值視為未知，失敗時退回時效內的 last-known-good KV 快取)
    ted_spread: Optional[float] = None
    try:
        liquidity = await fetch_liquidity_metrics()
        if (
            not liquidity.get("_is_fallback")
            and liquidity.get("ted_spread") is not None
        ):
            ted_spread = float(liquidity["ted_spread"])
    except Exception as e:
        err_detail = str(e) or type(e).__name__
        logger.warning(f"獲取流動性指標失敗: {err_detail}")
    if ted_spread is None:
        try:
            import asyncio
            from database.cache import get_kv_cache_with_age

            cached_ted, ted_age = await asyncio.to_thread(
                get_kv_cache_with_age, "macro_ted_spread"
            )
            if (
                cached_ted is not None
                and not isinstance(cached_ted, bool)
                and ted_age is not None
                and ted_age <= MACRO_GEX_STALE_MAX_AGE_SECONDS
            ):
                ted_spread = float(cached_ted)
        except Exception as e:
            err_detail = str(e) or type(e).__name__
            logger.warning(f"讀取 macro_ted_spread KV 快取備援失敗: {err_detail}")

    # 6. 各面板的 Flip 緩衝快照（供跨面板取最小值；單一來源失敗只略過該面板）
    gex_snapshot = gex_data if isinstance(gex_data, dict) else {}
    gex_ts: Any = (
        gex_snapshot.get("_cache_timestamp")
        if gex_snapshot.get("_is_stale_cache")
        else gex_requested_at
    )
    panels: list[tuple[str, BufferSnapshot]] = []
    if quote_spot is None and flip_estimated:
        panels.append(
            (
                CHAIN_ESTIMATE_PANEL,
                _panel_snapshot(chain_spot, gamma_flip, chain_ts, None),
            )
        )
    else:
        panels.append(
            (
                "即時報價",
                _panel_snapshot(
                    quote_spot,
                    gamma_flip,
                    quote_ts,
                    None if flip_estimated else gex_ts,
                ),
            )
        )
    if gex_snapshot:
        panels.append(
            (
                "GEX 快照",
                _panel_snapshot(
                    gex_snapshot.get("spy_spot"),
                    gex_snapshot.get("gamma_flip"),
                    gex_ts,
                    gex_ts,
                ),
            )
        )
    try:
        import asyncio

        macro_panel = await asyncio.to_thread(_load_macro_panel_snapshot)
        if macro_panel is not None:
            panels.append(("總經面板", macro_panel))
    except Exception as e:
        logger.warning(f"讀取總經面板 GEX 快取失敗: {e}")
    panel_snapshots = tuple(panels)

    below_flip: Optional[bool] = (
        spy_spot < gamma_flip
        if (spy_spot is not None and gamma_flip is not None)
        else None
    )
    # 系統性流動性危機 (TED Spread > 0.5 且處於 Negative Gamma)
    # 這裡 0.5 (50 bps) 為 TED Spread 歷史上的警戒水位
    # 未設定 TUNNEL_URL 的部署結構上就沒有 TED 與 GEX 來源 (edge 為選配)，此
    # 條件永遠無法評估；若仍以三值邏輯計入，regime 會恆為 UNKNOWN 而永久鎖死
    # 新倉。此時不評估此條件，regime 僅由 VIX/VTS 條件決定。有 edge 但暫時抓
    # 不到時仍屬「未知」。
    liquidity_crisis: Optional[bool]
    if not getattr(config, "TUNNEL_URL", ""):
        liquidity_crisis = False
    else:
        liquidity_crisis = _and3(
            (ted_spread > 0.5) if ted_spread is not None else None, below_flip
        )
    if liquidity_crisis is True:
        _record_market_regime_inputs(
            "SYSTEMIC_LIQUIDITY_CRISIS",
            vix,
            vts_ratio,
            spy_spot,
            gamma_flip,
            panel_snapshots,
        )
        return "SYSTEMIC_LIQUIDITY_CRISIS"

    # 條件：VIX > 20 且 vts_ratio >= 1.0 (Backwardation) 且 SPY 現貨價 < Gamma Flip Line
    gamma_critical = _and3(
        (vix > 20.0) if vix is not None else None,
        (vts_ratio >= 1.0) if vts_ratio is not None else None,
        below_flip,
    )
    if gamma_critical is True:
        _record_market_regime_inputs(
            "SHORT_GAMMA_CRITICAL",
            vix,
            vts_ratio,
            spy_spot,
            gamma_flip,
            panel_snapshots,
        )
        return "SHORT_GAMMA_CRITICAL"

    if liquidity_crisis is False and gamma_critical is False:
        _record_market_regime_inputs(
            "NORMAL", vix, vts_ratio, spy_spot, gamma_flip, panel_snapshots
        )
        return "NORMAL"

    logger.warning(
        "大盤 Regime 無法判定 (資料不足)："
        f"VIX={vix} VTS={vts_ratio} SPY={spy_spot} Flip={gamma_flip} TED={ted_spread}"
    )
    _record_market_regime_inputs(
        "UNKNOWN", vix, vts_ratio, spy_spot, gamma_flip, panel_snapshots
    )
    return "UNKNOWN"


_FEAR_GREED_EXTREME_FEAR_BOUND: float = 25.0
_FEAR_GREED_EXTREME_GREED_BOUND: float = 75.0

# CORE 持倉 target_allocation_pct 的總經參考建議值，分為四級市況
# (CRISIS / EXTREME_FEAR / EXTREME_GREED / NORMAL)，僅供 /list_holdings 顯示。
# 市況越差，建議的目標配置上限越高（越傾向續抱防禦性核心部位）。
_TARGET_ALLOC_SUGGEST_BY_TIER: Dict[str, float] = {
    "UNKNOWN": 70.0,
    "CRISIS": 70.0,
    "EXTREME_FEAR": 60.0,
    "EXTREME_GREED": 30.0,
    "NORMAL": 50.0,  # 常見的核心/衛星 50/50 中性基準配置
}


async def _resolve_core_deployment_macro_tier() -> str:
    """評估目標配置總經參考建議所使用的統一市況分級，回傳
    "CRISIS" | "EXTREME_FEAR" | "EXTREME_GREED" | "NORMAL" | "UNKNOWN" 其中之一。"""
    try:
        regime = await get_market_regime()
    except Exception as e:
        logger.warning(f"評估目標配置總經建議值時取得市場 Regime 失敗: {e}")
        regime = "UNKNOWN"

    if regime in ("SYSTEMIC_LIQUIDITY_CRISIS", "SHORT_GAMMA_CRITICAL"):
        return "CRISIS"

    fear_greed: Optional[float] = None
    try:
        core_metrics = await fetch_core_macro_metrics()
        fg_raw = core_metrics.get("fear_greed")
        if fg_raw is not None and not core_metrics.get("_is_fallback"):
            fear_greed = float(fg_raw)
    except Exception as e:
        logger.warning(f"評估目標配置總經建議值時取得 Fear & Greed 指數失敗: {e}")

    # Regime 或 Fear & Greed 未知：不宣稱 NORMAL (過去補 48 → NORMAL)，改採
    # 最保守的建議值 (fail-closed：超額資金優先停泊 BOXX)。
    if regime == "UNKNOWN" or fear_greed is None:
        return "UNKNOWN"

    if fear_greed <= _FEAR_GREED_EXTREME_FEAR_BOUND:
        return "EXTREME_FEAR"
    if fear_greed >= _FEAR_GREED_EXTREME_GREED_BOUND:
        return "EXTREME_GREED"

    return "NORMAL"


async def suggest_target_allocation_pct() -> float:
    """依當前大盤 Gamma Regime 與 Fear & Greed 指數，評估 CORE 持倉 (如 VOO)
    target_allocation_pct 的參考建議值 (0-100)。**僅供 /list_holdings 顯示參考，
    不會自動套用生效**——target_allocation_pct 只有使用者透過 /edit_holding 明確
    設定過才生效（持倉頁超限顯示與提領再平衡權重）。"""
    tier = await _resolve_core_deployment_macro_tier()
    return _TARGET_ALLOC_SUGGEST_BY_TIER[tier]


# 舊版 edge (修正前) 整批失敗時回傳的常數組合。edge 與 core 分開部署，core 先
# 上線時仍可能收到這組值；整組完全相符時視為備援 (單一欄位的常數無法與真實值
# 區分，須升級 edge 才能根除)。
_LEGACY_EDGE_LIQUIDITY_FALLBACK: Dict[str, float] = {
    "ted_spread": 0.15,
    "sofr_90": 5.3,
    "dtb3": 5.15,
    "high_yield_spread": 3.1,
}
_LEGACY_EDGE_CORE_MACRO_FALLBACK: Dict[str, float] = {
    "rrp": 420.5,
    "fed_balance": 7.25,
    "uer": 4.0,
    "sahm_rule": 0.35,
    "fear_greed": 48.0,
}


def _is_edge_fallback_payload(data: Dict[str, Any], legacy: Dict[str, float]) -> bool:
    """edge 回傳的是否為備援值：新版 edge 帶 `is_fallback`；舊版整組常數相符。"""
    if data.get("is_fallback"):
        return True
    return all(data.get(k) == v for k, v in legacy.items())


async def _fetch_liquidity_from_fred() -> Optional[dict[str, Any]]:
    """直接向 FRED（經 rate_gate）抓取 DCPF3M 與 DTB3 計算 TED Spread。

    BAMLH0A0HYM2（高收益債 OAS）採盡力抓取，失敗時不阻斷 TED Spread 計算。
    """
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from services.macro_signal_service import fetch_fred_series

    today = datetime.now(ZoneInfo("America/New_York")).date()
    cp_res, dtb3_res, hy_res = await asyncio.gather(
        fetch_fred_series("DCPF3M", today),
        fetch_fred_series("DTB3", today),
        fetch_fred_series("BAMLH0A0HYM2", today),
        return_exceptions=True,
    )
    for res in (cp_res, dtb3_res, hy_res):
        if isinstance(res, asyncio.CancelledError):
            raise res

    if isinstance(cp_res, BaseException):
        logger.warning(f"直接從 FRED 獲取 DCPF3M 失敗: {cp_res}")
        return None
    if isinstance(dtb3_res, BaseException):
        logger.warning(f"直接從 FRED 獲取 DTB3 失敗: {dtb3_res}")
        return None

    cp_by_date = {
        obs.obs_date: float(obs.value) for obs in cp_res if math.isfinite(obs.value)
    }
    dtb3_by_date = {
        obs.obs_date: float(obs.value) for obs in dtb3_res if math.isfinite(obs.value)
    }
    common_dates = set(cp_by_date) & set(dtb3_by_date)
    if not common_dates:
        logger.warning("FRED DCPF3M 與 DTB3 無共同有效觀測日期")
        return None

    latest_date = max(common_dates)
    cp_val = cp_by_date[latest_date]
    dtb3_val = dtb3_by_date[latest_date]
    ted_spread = round(cp_val - dtb3_val, 4)

    hy_val: Optional[float] = None
    if isinstance(hy_res, BaseException):
        logger.warning(
            f"直接從 FRED 獲取 BAMLH0A0HYM2 失敗（略過高收益債利差）: {hy_res}"
        )
    else:
        finite_hy = [obs for obs in hy_res if math.isfinite(obs.value)]
        if finite_hy:
            hy_val = float(max(finite_hy, key=lambda o: o.obs_date).value)

    return {
        "ted_spread": ted_spread,
        "cp_fin_3m": cp_val,
        "dtb3": dtb3_val,
        "ted_as_of": latest_date.isoformat(),
        "high_yield_spread": hy_val,
        "is_fallback": False,
    }


async def fetch_liquidity_metrics() -> dict[str, Any]:
    """呼叫邊緣爬蟲獲取 TED Spread, 3M 金融商業本票 (DCPF3M), DTB3 與 High Yield Spread 等跨資產流動性指標。

    TED Spread 由 edge 端計算：DCPF3M − DTB3，取兩序列共同的最新日期。
    當未設定 TUNNEL_URL 或 edge 失敗／回傳備援值時，改由 rate-gated 直接向 FRED 抓取
    DCPF3M 與 DTB3 計算；兩者皆失敗才回傳靜態常數備援值並附帶 `_is_fallback: True` 標記
    （語意同 fetch_gex_metrics() 的 `_is_stale_cache`），讓需要如實呈現資料
    來源的呼叫端（如 /force_macro_update）不必以常數值比對猜測是否為備援值。
    僅讀取 `ted_spread` 等數值欄位的呼叫端不受影響。"""
    fallback = {
        "ted_spread": 0.15,
        "cp_fin_3m": 5.3,
        "dtb3": 5.15,
        "high_yield_spread": 3.1,
    }
    from database.cache import save_kv_cache

    tunnel_url = getattr(config, "TUNNEL_URL", "")
    if tunnel_url:
        try:
            async with httpx.AsyncClient(
                timeout=_LIQUIDITY_SCRAPE_TIMEOUT_SECONDS, **edge_client_kwargs()
            ) as client:
                res = await client.get(f"{tunnel_url}/api/v1/scrape/macro/liquidity")
                if res.status_code == 200:
                    data = res.json()
                    liq_data = (
                        data.get("data") if data.get("status") == "success" else None
                    )
                    if (
                        isinstance(liq_data, dict)
                        and not _is_edge_fallback_payload(
                            liq_data, _LEGACY_EDGE_LIQUIDITY_FALLBACK
                        )
                        and liq_data.get("ted_spread") is not None
                    ):
                        await save_kv_cache("macro_ted_spread", liq_data["ted_spread"])
                        await save_kv_cache("macro_liquidity_is_fallback", 0)
                        return liq_data
                    logger.warning(
                        "Tunnel Scraper 回傳流動性備援值，改試直接從 FRED 獲取"
                    )
        except Exception as e:
            err_detail = str(e) or type(e).__name__
            logger.warning(f"無法從 Tunnel Scraper 獲取流動性數據: {err_detail}")

    try:
        fred_data = await _fetch_liquidity_from_fred()
    except Exception as e:
        err_detail = str(e) or type(e).__name__
        logger.warning(f"直接從 FRED 獲取流動性數據失敗: {err_detail}")
        fred_data = None

    if fred_data is not None:
        await save_kv_cache("macro_ted_spread", fred_data["ted_spread"])
        await save_kv_cache("macro_liquidity_is_fallback", 0)
        return fred_data

    await save_kv_cache("macro_liquidity_is_fallback", 1)
    return {**fallback, "_is_fallback": True}


async def fetch_core_macro_metrics() -> dict:
    """呼叫邊緣爬蟲獲取 RRP, Fed Balance, UER, Sahm Rule, Fear & Greed 等核心總經指標。

    全域記憶體快取 (TTL=_CORE_MACRO_METRICS_CACHE_TTL)，機制同 get_market_regime()。
    """
    global _core_macro_metrics_cache_value, _core_macro_metrics_cache_expiry

    now = time.time()
    if (
        _core_macro_metrics_cache_value is not None
        and now < _core_macro_metrics_cache_expiry
    ):
        return _core_macro_metrics_cache_value

    from services.single_flight import SingleFlightManager

    result = await SingleFlightManager.run(
        "fetch_core_macro_metrics", _fetch_core_macro_metrics_uncached
    )
    _core_macro_metrics_cache_value = result
    _core_macro_metrics_cache_expiry = time.time() + _CORE_MACRO_METRICS_CACHE_TTL
    return result  # type: ignore


async def _fetch_core_macro_metrics_uncached() -> dict:
    """fetch_core_macro_metrics() 的實際運算邏輯 (無快取)，供快取層與 SingleFlight 呼叫。

    無法取得即時數據時，各指標一律回傳 None (**不再回傳 rrp 420.5、uer 4.0、
    sahm 0.35、fear_greed 48 等靜態常數**——那些值會讓下游把「未知」判成
    NORMAL，使 PYRAMID_ADD 等 fail-closed 閘門失效)，並附帶 `_is_fallback: True`
    標記供手動刷新流程如實回報資料來源。"""
    fallback: Dict[str, Optional[Any]] = {
        "rrp": None,
        "fed_balance": None,
        "uer": None,
        "sahm_rule": None,
        "sahm_rule_date": None,
        "fear_greed": None,
    }
    from database.cache import save_kv_cache, save_kv_cache_many

    if not getattr(config, "TUNNEL_URL", ""):
        await save_kv_cache("macro_core_is_fallback", 1)
        return {**fallback, "_is_fallback": True}
    try:
        async with httpx.AsyncClient(timeout=15.0, **edge_client_kwargs()) as client:
            res = await client.get(
                f"{config.TUNNEL_URL}/api/v1/scrape/macro/core_metrics"
            )
            if res.status_code == 200:
                data = res.json()
                core_data = (
                    data.get("data") if data.get("status") == "success" else None
                )
                if not isinstance(core_data, dict) or _is_edge_fallback_payload(
                    core_data, _LEGACY_EDGE_CORE_MACRO_FALLBACK
                ):
                    logger.warning("Tunnel Scraper 回傳核心總經備援值，視為未知")
                else:
                    # 只快取實際存在的欄位：缺欄位時不再以常數補值寫入 KV。
                    for kv_key, field in (
                        ("macro_rrp", "rrp"),
                        ("macro_rrp_change_30d", "rrp_change_30d"),
                        ("macro_fed_balance", "fed_balance"),
                        ("macro_uer", "uer"),
                        ("macro_fear_greed", "fear_greed"),
                    ):
                        if core_data.get(field) is not None:
                            await save_kv_cache(kv_key, core_data.get(field))
                    # 薩姆規則值與其觀測月份成對原子寫入；edge 未帶月份 (尚未重新
                    # 部署) 時月份寫入 None，避免舊月份殘留在新值旁邊。
                    if core_data.get("sahm_rule") is not None:
                        await save_kv_cache_many(
                            {
                                "macro_sahm_rule": core_data["sahm_rule"],
                                "macro_sahm_rule_date": core_data.get("sahm_rule_date"),
                            }
                        )
                    all_core_present = all(
                        core_data.get(field) is not None
                        for field in (
                            "rrp",
                            "fed_balance",
                            "fear_greed",
                            "uer",
                            "sahm_rule",
                        )
                    )
                    await save_kv_cache(
                        "macro_core_is_fallback", 0 if all_core_present else 1
                    )
                    return core_data
    except Exception as e:
        logger.warning(f"無法從 Tunnel Scraper 獲取核心總經數據: {e}")
    await save_kv_cache("macro_core_is_fallback", 1)
    return {**fallback, "_is_fallback": True}


# GEX 降級備援的資料年齡上限：4 天 (96 小時)，足以涵蓋含週末的長假期。超過此
# 上限的快照一律視為不可信，寧可回傳空資料也不顯示舊到失真的牆體與現價。
_GEX_STALE_FALLBACK_MAX_AGE_SECONDS: float = 4 * 86400

# SWR 降級寫回 kv 的最小時間前進量：edge 快照的資料時間是由「現在 − edge 年齡」
# 換算而來，同一快照每次換算會有秒級誤差；超過此容差才視為 edge 比 kv 新，
# 避免同一快照被重複寫入。
_GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS: float = 60.0

# 未過期 kv 的 edge 快照探看（`peek_newer_edge_gex`）：只讀 edge 的 SQLite。
# kv 資料年齡達此值才值得探看。
_GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS: float = 600.0
_GEX_EDGE_PEEK_TIMEOUT_SECONDS: float = 2.0
# 單次回應超過此秒數視為 edge 偏慢，與逾時一樣觸發全域暫停，避免拖慢整輪掃描。
_GEX_EDGE_PEEK_SLOW_SECONDS: float = 1.0
_GEX_EDGE_PEEK_COOLDOWN_SECONDS: float = 120.0
_GEX_EDGE_PEEK_PAUSE_SECONDS: float = 60.0
_gex_edge_peek_last_attempt: BoundedCache = BoundedCache(max_size=300)
_gex_edge_peek_paused_until: float = 0.0


# PRE_CALIBRATION：GEX profile 有效性門檻。夜間 Yahoo OI 未就緒時，edge 只會留下
# 少數遠離現價的履約價，不足以代表近端曝險分布，須視為無效並改用完整快照。
_GEX_VALID_MIN_NEAR_STRIKES: int = 3
_GEX_VALID_NEAR_BAND: float = 0.25


def _has_valid_gex_profile(data: Any) -> bool:
    """有效 = 現價 ±25% 內至少 3 個相異且 |值| > 1e-4 的有限履約價。
    現價缺失/非數值/≤0 時，改為要求全 profile 至少 3 個非零履約價。"""
    if not isinstance(data, dict):
        return False
    prof = data.get("gex_profile", {})
    if not isinstance(prof, dict) or not prof:
        return False
    spot: Optional[float] = None
    try:
        raw_spot = data.get("spot")
        if raw_spot is not None and not isinstance(raw_spot, bool):
            sp = float(raw_spot)
            if math.isfinite(sp) and sp > 0:
                spot = sp
    except (TypeError, ValueError):
        spot = None
    strikes: set[float] = set()
    for k, v in prof.items():
        try:
            strike = float(k)
            val = float(v)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(strike) and math.isfinite(val)):
            continue
        if abs(val) <= 0.0001:
            continue
        if spot is not None and abs(strike - spot) > _GEX_VALID_NEAR_BAND * spot:
            continue
        strikes.add(strike)
    return len(strikes) >= _GEX_VALID_MIN_NEAR_STRIKES


def _empty_gex_fallback() -> dict:
    return {
        "spot": 0.0,
        "net_gex": 0.0,
        "call_wall": 0.0,
        "put_wall": 0.0,
        "gex_profile": {},
    }


def _pick_freshest_gex_fallback(
    candidates: list[tuple[Optional[dict], float]], now_ts: Optional[float] = None
) -> Optional[dict]:
    """從 (資料, 資料產生時間) 候選中挑出最新且有效者，回傳其副本並標記
    _is_stale_cache=True 與 _data_ts。無有效候選，或最新者超過 96 小時上限時
    回傳 None。絕不修改傳入的 dict。"""
    now = time.time() if now_ts is None else now_ts
    best: Optional[tuple[dict, float]] = None
    for data, data_ts in candidates:
        if data is None or not _has_valid_gex_profile(data):
            continue
        if best is None or data_ts > best[1]:
            best = (data, data_ts)
    if best is None:
        return None
    if now - best[1] > _GEX_STALE_FALLBACK_MAX_AGE_SECONDS:
        return None
    return {**best[0], "_is_stale_cache": True, "_data_ts": float(best[1])}


def _edge_gex_candidate(
    edge_cached: Optional[dict], now_ts: float
) -> Optional[tuple[dict, float]]:
    """把 edge 快照 (data + age_seconds) 轉成 (資料, 資料產生時間) 候選。"""
    if not isinstance(edge_cached, dict):
        return None
    data = edge_cached.get("data")
    age = edge_cached.get("age_seconds")
    if not isinstance(data, dict) or age is None:
        return None
    try:
        return data, now_ts - float(age)
    except (TypeError, ValueError):
        return None


def _kv_gex_supersedes(cached_obj: Any, candidate_ts: float) -> bool:
    """kv 現值是否已不比候選快照舊（容差內視為同一份），此時不得覆蓋。

    舊版殘留 (data 帶 _is_stale_cache)、profile 無效或資料時間無法解析者一律
    視為可覆蓋。"""
    if not isinstance(cached_obj, dict):
        return False
    data = cached_obj.get("data")
    if not isinstance(data, dict) or data.get("_is_stale_cache"):
        return False
    if not _has_valid_gex_profile(data):
        return False
    try:
        cached_ts = float(
            cached_obj.get("data_timestamp") or cached_obj.get("timestamp") or 0.0
        )
    except (TypeError, ValueError):
        return False
    return cached_ts >= candidate_ts - _GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS


async def _write_back_edge_gex(
    symbol: str, data: dict, now_ts: float, data_ts: float
) -> None:
    """把 edge 快照寫回 kv。寫入前重讀一次，避免讀取 edge 期間背景即時抓取
    剛寫入的較新資料被蓋掉；現值不比本快照舊（`_kv_gex_supersedes`）就不寫。

    `get_kv_cache()`／`save_kv_cache()` 會自行攔截 DB 例外並記 error：重讀失敗
    回 None，視同無現值而照常寫入；寫入失敗回 False，本函式不另處理。本函式的
    except 只攔截其餘非預期例外（如 to_thread 或 `_kv_gex_supersedes` 本身的錯誤）
    並記警告。"""
    import asyncio
    from database.cache import get_kv_cache, save_kv_cache

    cache_key = f"gex_metrics_{symbol.upper()}"
    try:
        current = await asyncio.to_thread(get_kv_cache, cache_key)
        if _kv_gex_supersedes(current, data_ts):
            return
        await save_kv_cache(
            cache_key,
            {"data": data, "timestamp": now_ts, "data_timestamp": data_ts},
        )
    except Exception as e:
        logger.warning(f"寫回 edge GEX 快照至 kv_cache 失敗 ({symbol}): {e}")


async def _scrape_symbol_gex_raw(
    symbol: str,
    stale_cached_data: Optional[dict] = None,
    stale_data_ts: float = 0.0,
    edge_cached: Optional[dict] = None,
) -> dict:
    """即時抓取個股 GEX。只有即時 profile 有效時才寫入 kv；其餘一律從
    (kv 舊快取, edge 背景快照) 中挑最新且未超過 96 小時者作為降級備援。
    盤中挑到的快照若未滿 `_EDGE_SNAPSHOT_MAX_AGE_SECONDS`，視為新鮮資料
    (不標記 _is_stale_cache，僅保留 _data_ts)。"""
    from database.cache import save_kv_cache
    from services.market_data_service import _EDGE_SNAPSHOT_MAX_AGE_SECONDS

    cache_key = f"gex_metrics_{symbol.upper()}"

    async def _fallback_result(use_edge: bool) -> dict:
        nonlocal edge_cached
        now_ts = time.time()
        if use_edge and edge_cached is None:
            try:
                from services import edge_cache_client

                edge_cached = await edge_cache_client.get_cached_gex(symbol)
            except Exception as e:
                logger.info(f"[{symbol}] 讀取 edge GEX 快照失敗，略過此候選: {e}")
        candidates: list[tuple[Optional[dict], float]] = [
            (stale_cached_data, stale_data_ts)
        ]
        edge_cand = _edge_gex_candidate(edge_cached, now_ts) if use_edge else None
        if edge_cand is not None:
            candidates.append(edge_cand)
        picked = _pick_freshest_gex_fallback(candidates, now_ts)
        if picked is not None:
            data_ts = float(picked["_data_ts"])
            # 與 force_live=False 的新鮮捷徑同一標準：盤中未滿 30 分鐘即為新鮮
            if (
                _gex_session_is_regular()
                and now_ts - data_ts < _EDGE_SNAPSHOT_MAX_AGE_SECONDS
            ):
                fresh = {k: v for k, v in picked.items() if k != "_is_stale_cache"}
                # 同時間戳時挑選結果為 kv 舊快取，不需回寫
                if (
                    edge_cand is not None
                    and data_ts == edge_cand[1]
                    and (stale_cached_data is None or data_ts != stale_data_ts)
                ):
                    await _write_back_edge_gex(
                        symbol,
                        {k: v for k, v in fresh.items() if k != "_data_ts"},
                        now_ts,
                        data_ts,
                    )
                logger.info(f"[{symbol}] 即時 GEX 不可用，改用 30 分鐘內的新鮮快照。")
                return fresh
            logger.warning(
                f"[{symbol}] 即時 GEX 不可用，使用最新有效快照作為降級備援。"
            )
            return picked
        return _empty_gex_fallback()

    if not getattr(config, "TUNNEL_URL", ""):
        return await _fallback_result(use_edge=False)

    try:
        base_url = config.TUNNEL_URL.rstrip("/")
        async with httpx.AsyncClient(
            timeout=15.0, follow_redirects=True, **edge_client_kwargs()
        ) as client:
            res = await client.get(f"{base_url}/api/v1/scrape/options/{symbol}/gex")
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success":
                    result_data = data.get("data", _empty_gex_fallback())
                    # 即時 profile 有效才當作新鮮資料寫入 kv；空/全 0 (盤前、
                    # 夜間常見) 不得寫入，否則會被當成新鮮資料或重設舊資料年齡。
                    if _has_valid_gex_profile(result_data):
                        try:
                            now_ts = time.time()
                            await save_kv_cache(
                                cache_key,
                                {
                                    "data": result_data,
                                    "timestamp": now_ts,
                                    "data_timestamp": now_ts,
                                },
                            )
                        except Exception as e:
                            logger.warning(f"寫入 GEX 快取失敗 ({symbol}): {e}")
                        return result_data  # type: ignore
                    logger.info(f"[{symbol}] API 回傳空 GEX 曝險，改用最新有效快照")
    except Exception as e:
        logger.warning(f"無法從 Tunnel Scraper 獲取 {symbol} GEX 數據: {e}")

    return await _fallback_result(use_edge=True)


# RTH 快照的收盤寬限：edge 於收盤後 16:00–16:35 ET 仍會抓一輪收盤快照，故收盤後
# 40 分鐘內產生的資料仍視為該交易時段的快照。
_GEX_RTH_SNAPSHOT_CLOSE_GRACE_SECONDS: float = 2400.0
# 往前查找最近交易時段的日曆天數（足以跨越任何連假）。
_GEX_RTH_SESSION_LOOKBACK_DAYS: int = 10


def _gex_session_is_regular() -> bool:
    """現在是否為常規交易時段；行事曆查詢失敗視為否（不重算 GEX）。測試掛鉤。"""
    try:
        import market_time

        return bool(market_time.is_market_open())
    except Exception as e:
        logger.warning(f"判斷交易時段失敗，視為非常規交易時段: {e}")
        return False


def _last_rth_session(now: Optional[datetime] = None) -> Optional[tuple[float, float]]:
    """最近一個已開盤交易時段的 (開盤, 收盤) 時間戳；查詢失敗或查無時段回 None。
    now 未帶時區時視為 UTC。"""
    try:
        import market_time

        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        today_et = current.astimezone(market_time.ny_tz).date()
        bounds = market_time.get_session_bounds_utc(
            today_et - timedelta(days=_GEX_RTH_SESSION_LOOKBACK_DAYS), today_et
        )
        sessions: list[tuple[float, float]] = []
        for open_str, close_str in bounds.values():
            open_ts, close_ts = (
                datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
                .replace(tzinfo=timezone.utc)
                .timestamp()
                for s in (open_str, close_str)
            )
            if open_ts <= current.timestamp():
                sessions.append((open_ts, close_ts))
        return max(sessions) if sessions else None
    except Exception as e:
        logger.warning(f"查詢最近交易時段失敗: {e}")
        return None


def get_last_rth_close_ts(now: Optional[datetime] = None) -> Optional[float]:
    """最近一個已開盤交易時段的收盤時間戳（盤中即今日預定收盤）；查詢失敗回 None。"""
    session = _last_rth_session(now)
    return None if session is None else session[1]


def is_last_rth_snapshot_ts(data_ts: float, now: Optional[datetime] = None) -> bool:
    """資料時間是否落在最近一個交易時段內（含收盤後寬限）。fail-closed：資料時間
    非有限值或 <= 0、行事曆查詢失敗一律回 False。"""
    if not math.isfinite(data_ts) or data_ts <= 0:
        return False
    session = _last_rth_session(now)
    if session is None:
        return False
    open_ts, close_ts = session
    return open_ts <= data_ts <= close_ts + _GEX_RTH_SNAPSHOT_CLOSE_GRACE_SECONDS


async def _rth_locked_gex(
    symbol: str, kv_data: Optional[dict], kv_data_ts: float
) -> dict:
    """非常規交易時段：只讀既有快照（kv 與 edge 背景快照），絕不即時抓取、
    不走 SingleFlight、不排背景任務。回傳值一律帶 _rth_locked=True；不是最近
    交易時段的快照時另帶 _is_stale_cache=True。"""
    edge_cached: Optional[dict] = None
    try:
        from services import edge_cache_client

        edge_cached = await edge_cache_client.get_cached_gex(symbol)
    except Exception as e:
        logger.info(f"[{symbol}] 讀取 edge GEX 快照失敗，略過此候選: {e}")

    now = time.time()
    candidates: list[tuple[Optional[dict], float]] = [(kv_data, kv_data_ts)]
    edge_cand = _edge_gex_candidate(edge_cached, now)
    if edge_cand is not None:
        candidates.append(edge_cand)

    best: Optional[tuple[dict, float]] = None
    for data, data_ts in candidates:
        if data is None or not _has_valid_gex_profile(data):
            continue
        if not is_last_rth_snapshot_ts(data_ts):
            continue
        if best is None or data_ts > best[1]:
            best = (data, data_ts)

    if best is None:
        picked = _pick_freshest_gex_fallback(candidates, now)
        if picked is None:
            picked = {**_empty_gex_fallback(), "_is_stale_cache": True}
        return {**picked, "_rth_locked": True}

    snapshot = {
        k: v
        for k, v in best[0].items()
        if k not in ("_is_stale_cache", "_data_ts", "_rth_locked")
    }
    # edge 的 RTH 快照比 kv 新時以真實資料時間寫回，供直接讀 kv 的呼叫端使用。
    if (
        edge_cand is not None
        and best[0] is edge_cand[0]
        and best[1] - kv_data_ts > _GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS
    ):
        await _write_back_edge_gex(symbol, snapshot, now, best[1])
    return {
        **snapshot,
        "_rth_locked": True,
        "_data_ts": float(best[1]),
        "_is_stale_cache": False,
    }


async def peek_newer_edge_gex(
    symbol: str, kv_data_ts: float
) -> Optional[tuple[dict, float]]:
    """盤中讀取 edge 背景快照（不觸發即時爬取），比 kv 新才採用。

    回傳 (資料副本, 資料產生時間)，採用時以真實資料時間寫回 kv；非盤中、冷卻／
    暫停中、快照不合格或任何失敗一律回 None，不拋例外。"""
    global _gex_edge_peek_paused_until
    import asyncio

    if not _gex_session_is_regular():
        return None
    key = symbol.upper()
    started = time.monotonic()
    if started < _gex_edge_peek_paused_until:
        return None
    last_attempt = _gex_edge_peek_last_attempt.get(key)
    if (
        last_attempt is not None
        and started - last_attempt < _GEX_EDGE_PEEK_COOLDOWN_SECONDS
    ):
        return None
    _gex_edge_peek_last_attempt[key] = started

    try:
        from services import edge_cache_client

        try:
            edge_cached = await asyncio.wait_for(
                edge_cache_client.get_cached_gex(symbol),
                _GEX_EDGE_PEEK_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            _gex_edge_peek_paused_until = (
                time.monotonic() + _GEX_EDGE_PEEK_PAUSE_SECONDS
            )
            logger.info(f"[{symbol}] 探看 edge GEX 快照逾時，暫停探看")
            return None
        finished = time.monotonic()
        if finished - started > _GEX_EDGE_PEEK_SLOW_SECONDS:
            _gex_edge_peek_paused_until = finished + _GEX_EDGE_PEEK_PAUSE_SECONDS
            logger.info(f"[{symbol}] 探看 edge GEX 快照回應偏慢，暫停探看")

        now_ts = time.time()
        candidate = _edge_gex_candidate(edge_cached, now_ts)
        if candidate is None:
            return None
        data, data_ts = candidate
        if not (
            _has_valid_gex_profile(data)
            and data_ts - kv_data_ts > _GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS
            and now_ts - data_ts <= _GEX_STALE_FALLBACK_MAX_AGE_SECONDS
        ):
            return None
        snapshot = {
            k: v
            for k, v in data.items()
            if k not in ("_is_stale_cache", "_data_ts", "_rth_locked")
        }
        await _write_back_edge_gex(symbol, snapshot, now_ts, data_ts)
        return snapshot, data_ts
    except Exception as e:
        logger.info(f"[{symbol}] 探看 edge GEX 快照失敗: {e}")
        return None


async def fetch_symbol_gex_metrics(symbol: str, force_live: bool = False) -> dict:
    """呼叫邊緣爬蟲獲取個股的 Net GEX, Call Wall, Put Wall 與 GEX Profile。

    force_live=True 時略過「新鮮快取直接回傳」的捷徑，直接進行即時 Playwright
    scrape（仍透過 SingleFlight 防止併發重複掃描）；即時抓取失敗或回傳空 profile
    時，降級為 kv 舊快取與 edge 背景快照中最新且有效者（上限 96 小時），並標記
    _is_stale_cache=True 與 _data_ts。僅供已透過 Discord defer（不受 3 秒互動
    逾時限制）的深度分析路徑使用。

    非常規交易時段（含週末與假日）force_live 失效，一律回傳最近交易時段的快照
    （見 `_rth_locked_gex`）。"""
    import asyncio
    from database.cache import get_kv_cache
    from services.single_flight import SingleFlightManager
    from services.market_data_service import _EDGE_SNAPSHOT_MAX_AGE_SECONDS

    cache_key = f"gex_metrics_{symbol.upper()}"
    stale_cached_data: dict | None = None
    stale_data_ts = 0.0
    is_regular_session = _gex_session_is_regular()
    try:
        cached_obj = await asyncio.to_thread(get_kv_cache, cache_key)
        if cached_obj and isinstance(cached_obj, dict):
            data = cached_obj.get("data")
            if isinstance(data, dict):
                # 快取有效期與下方 Edge Snapshot 共用同一個新鮮度閾值常數
                # （_EDGE_SNAPSHOT_MAX_AGE_SECONDS），避免此層獨立設定更長
                # 的門檻而遮蔽 edge 背景輪詢器早已寫入的更新鮮資料。
                cached_data_ts = float(
                    cached_obj.get("data_timestamp")
                    or cached_obj.get("timestamp")
                    or 0.0
                )
                # 舊版程式（#185 前）降級時會把舊資料以「現在」重新蓋章並在 data 內
                # 落地 _is_stale_cache=True，其信封時間不可信：視為資料時間未知，
                # 不走新鮮捷徑，也不與 edge 快照比新舊（未知時間會被 96 小時上限排除）。
                is_legacy_restamped = bool(data.get("_is_stale_cache"))
                if (
                    is_regular_session
                    and not force_live
                    and not is_legacy_restamped
                    and time.time() - cached_data_ts < _EDGE_SNAPSHOT_MAX_AGE_SECONDS
                    and _has_valid_gex_profile(data)
                ):
                    # 未過期但已有一段時間：探看 edge 是否已有更新的背景快照
                    if (
                        time.time() - cached_data_ts
                        >= _GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS
                    ):
                        newer = await peek_newer_edge_gex(symbol, cached_data_ts)
                        if newer is not None:
                            return newer[0]
                    return data
                # 快取已過期（或 force_live 要求略過），保留作為降級備援，並記住其真實資料時間
                stale_cached_data = data
                stale_data_ts = 0.0 if is_legacy_restamped else cached_data_ts
    except Exception as e:
        logger.warning(f"讀取 GEX 快取失敗 ({symbol}): {e}")

    if not is_regular_session:
        return await _rth_locked_gex(symbol, stale_cached_data, stale_data_ts)

    edge_cached: Optional[dict] = None
    if not force_live:
        # 優先讀取 edge 背景排程寫入的 GEX 快照（毫秒級 SQLite 讀取），
        # 命中且夠新鮮就直接採用，跳過下方即時 Playwright scrape。
        from services import edge_cache_client

        edge_cached = await edge_cache_client.get_cached_gex(symbol)
        if edge_cached is not None:
            edge_age = edge_cached.get("age_seconds")
            # 與選擇權鏈共用同一顆 edge 背景輪詢器（約 30 分鐘輪完一輪），
            # 故沿用同一個新鮮度閾值常數，避免兩處各自維護不同步的數值。
            if (
                edge_age is not None
                and edge_age < _EDGE_SNAPSHOT_MAX_AGE_SECONDS
                and _has_valid_gex_profile(edge_cached.get("data"))
            ):
                edge_data = edge_cached["data"]
                now_ts = time.time()
                data_ts = now_ts - float(edge_age)
                await _write_back_edge_gex(symbol, edge_data, now_ts, data_ts)
                return edge_data  # type: ignore

        # 已有 kv 舊快取：立即以 kv 舊快取與過期 edge 快照中最新且未超過
        # 96 小時者作為 SWR 回傳，並在背景非同步更新，避免阻塞主排程。
        # 觸發背景刷新前先檢查退避窗口，避免上游持續故障時每次呼叫都重新發起嘗試。
        if stale_cached_data is not None:
            now = time.time()
            edge_cand = _edge_gex_candidate(edge_cached, now)
            # edge 快照比 kv 新且有效時，以其真實資料時間寫回 kv（不標記為新鮮），
            # 讓直接讀 kv 的 /x 批次雷達追上最新快照。上面的比較基準是本次開頭讀到
            # 的 kv，讀取 edge 期間先前排程的背景抓取可能已寫入更新的即時資料，故
            # 寫入前會再重讀比對一次；本次的背景抓取則在寫回完成後才排程。
            if (
                edge_cand is not None
                and _has_valid_gex_profile(edge_cand[0])
                and edge_cand[1] - stale_data_ts
                > _GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS
                and now - edge_cand[1] <= _GEX_STALE_FALLBACK_MAX_AGE_SECONDS
            ):
                await _write_back_edge_gex(
                    symbol,
                    {
                        k: v
                        for k, v in edge_cand[0].items()
                        if k not in ("_is_stale_cache", "_data_ts")
                    },
                    now,
                    edge_cand[1],
                )
            last_attempt = _gex_swr_last_attempt.get(symbol.upper(), 0.0)
            if now - last_attempt >= _GEX_SWR_REFRESH_BACKOFF_SECONDS:
                _gex_swr_last_attempt[symbol.upper()] = now
                spawn_background(
                    SingleFlightManager.run(
                        f"scrape_gex_{symbol.upper()}",
                        _scrape_symbol_gex_raw,
                        symbol,
                        stale_cached_data,
                        stale_data_ts,
                        edge_cached,
                    )
                )
            swr_candidates: list[tuple[Optional[dict], float]] = [
                (stale_cached_data, stale_data_ts)
            ]
            if edge_cand is not None:
                swr_candidates.append(edge_cand)
            return _pick_freshest_gex_fallback(swr_candidates) or _empty_gex_fallback()

    # force_live=True：不使用任何快取捷徑，直接同步等待即時掃描結果。
    # 非 force_live 且無任何歷史快取（冷啟動）：透過 SingleFlight 執行防重疊查詢。
    return await SingleFlightManager.run(  # type: ignore
        f"scrape_gex_{symbol.upper()}",
        _scrape_symbol_gex_raw,
        symbol,
        stale_cached_data,
        stale_data_ts,
        edge_cached,
    )


def find_overhead_negative_gex_swamp(
    gex_profile: dict, spot: float, min_negative_threshold: float = -5_000_000.0
) -> tuple[float, float]:
    """
    檢索現價上方最大的負 GEX 峰值（負 Gamma 泥淖）。
    若現價上方聚集龐大負 GEX（<= min_negative_threshold），反彈時做市商將順向拋售壓制。
    回傳: (swamp_strike, swamp_gex)，若無則回傳 (0.0, 0.0)
    """
    if not gex_profile or spot <= 0:
        return 0.0, 0.0
    swamp_strike = 0.0
    min_gex_val = 0.0
    for k, v in gex_profile.items():
        try:
            strike = float(k)
            gex = float(v)
            if strike > spot and gex <= min_negative_threshold:
                if gex < min_gex_val:
                    min_gex_val = gex
                    swamp_strike = strike
        except (ValueError, TypeError):
            continue
    return swamp_strike, min_gex_val


def calculate_positive_gex_depth_below(gex_profile: dict, spot: float) -> float:
    """
    計算現價下方所有履約價的正 GEX 總厚度。
    若數值極低 (< 500K)，代表現價下方做市商被動買盤緩衝極度枯竭，失守支撐易引發無量滑步暴跌。
    """
    if not gex_profile or spot <= 0:
        return 0.0
    total_pos = 0.0
    for k, v in gex_profile.items():
        try:
            strike = float(k)
            gex = float(v)
            if strike < spot and gex > 0:
                total_pos += gex
        except (ValueError, TypeError):
            continue
    return total_pos


def classify_gex_wall(
    strike_gex: float,
    max_positive_gex: float,
    is_heavy_otm_call: bool = False,
    min_effective_gex: float = 0.0,
) -> str:
    """
    GEX 與做市商意圖映射引擎 (GEX Mapping Engine)

    Args:
        strike_gex: 該履約價的 GEX 曝險值
        max_positive_gex: 該標的整體選擇權鏈中的最大正 GEX 值
        is_heavy_otm_call: 是否為深度價外大量 Call 的異常堆積
        min_effective_gex: 底牆最低有效深度門檻 (預設 0.0)

    Returns:
        str: 映射出的對沖屬性分類 (SUPPORT_GEX_WALL, THIN_SUPPORT_WALL, RESISTANCE_CALL_WALL, 或 NEUTRAL)
    """
    # 當 GEX 為正，且數值等於最大正 GEX 牆時，視為底牆
    if strike_gex > 0 and abs(strike_gex - max_positive_gex) < 1e-6:
        if min_effective_gex > 0 and strike_gex < min_effective_gex:
            return "THIN_SUPPORT_WALL"
        return "SUPPORT_GEX_WALL"  # 做市商護盤底牆 (逢低對沖買盤)

    # 當 GEX 為負 (造市商呈負 Gamma 需追漲殺跌)，或是出現價外 Call 異常堆積時，視為天花板壓制
    elif strike_gex < 0 or is_heavy_otm_call:
        return "RESISTANCE_CALL_WALL"  # 上方壓制天花板

    return "NEUTRAL"


def detect_uoa_sto_call_physical_cap(
    uoa_list: list,
    spot: float,
    ratio_threshold: float = 1.0,
    wall_reference: Optional[float] = None,
    *,
    include_credit_short_legs: bool = False,
) -> tuple[bool, float]:
    """掃描 UOA (異常期權活動) 清單，偵測是否存在單筆 ratio (成交量/未平倉量)
    超過 ratio_threshold 的 STO Call 物理封頂 (即機構單筆巨量賣出開倉 Call，物理上
    鎖死上方空間)。回傳 (has_physical_cap, capping_strike)，找不到則為 (False, 0.0)。

    strike 的位置判定基準預設為 spot，但呼叫端可傳入 wall_reference (例如個股
    Call Wall) 取代 spot 作為「封頂位置」的基準 —— 用更具結構意義的阻力位而非
    單純現價，降低一般 STO 平倉/避險單被誤判為物理封頂的假警報率。
    wall_reference 為 None 或 <=0 時完全比照舊行為退回使用 spot，確保
    get_spx_capped_from_above_signal() 這類未傳入該參數的既有呼叫端行為不變。

    歷史出處：原抽自 dynamic_rollover/opportunity_cost.py 的
    原右側六重鐵律條件三的封頂判定 (該函式已於 2026-10 隨右側六重鐵律
    退役而刪除；僅取其 STO ratio 封頂偵測邏輯，不含該函式另外疊加的 Call Wall
    緊貼現價判定 —— 那部分是個股特有的 call_wall 概念，SPY/SPX 等大盤代理標的沒有
    對應語意)。現行僅 get_spx_capped_from_above_signal() 使用本邏輯，確保「什麼算
    STO 物理封頂」的定義集中於此。現行呼叫者為 get_spx_capped_from_above_signal()
    與 regime_classifier.py（個股 Regime IV 封頂判定）；函式名稱為
    detect_uoa_sto_call_physical_cap。刻意放在 index_microstructure.py
    而非 dynamic_rollover/ 內，維持既有的單向依賴方向
    (dynamic_rollover 已經 import index_microstructure，反向則不然)。

    include_credit_short_legs（僅前向紀錄的影子判定用，預設 False 行為不變）：
    為 True 時，貸方價差（Bear Call）的賣出腿 (`spread_credit`) 不再被 SHORT_LEG 排除。
    """
    position_ref = wall_reference if wall_reference and wall_reference > 0 else spot
    for entry in uoa_list:
        if not isinstance(entry, dict) or is_uoa_direction_flipped(entry):
            continue
        if str(entry.get("type", "")).upper() != "CALL":
            continue
        if "STO" not in str(entry.get("action", "")):
            continue
        # 價差組合的賣出腿是價差的獲利上限，不是機構獨立封頂
        # (uoa_telemetry.annotate_spread_structures)
        if entry.get("spread_role") == "SHORT_LEG" and not (
            include_credit_short_legs and entry.get("spread_credit")
        ):
            continue
        if is_weekly_pin_noise_sto(entry):
            continue
        strike = float(entry.get("strike", 0.0) or 0.0)
        ratio = float(entry.get("ratio", 0.0) or 0.0)
        if strike > position_ref and ratio > ratio_threshold:
            return True, strike
    return False, 0.0


async def get_spx_capped_from_above_signal() -> dict:
    """判讀大盤 SPX (以 SPY 為可交易代理標的) 是否「受制於上方負 Gamma 泥淖與
    STO 封頂、缺乏向上爆發力」—— 動態轉倉引擎 Scenario 5 Covered Call Overlay
    分支 (核心持倉加碼賣出備兌買權收租) 的門控訊號。

    觸發條件 (三者同時成立)：
    1. get_market_regime() == "NORMAL"（危機模式下不建議賣方策略，交由
       Scenario 4 槓桿防禦處理）。
    2. SPY 選擇權鏈存在現價上方的負 Gamma 泥淖 (find_overhead_negative_gex_swamp)。
    3. SPY 存在現價上方的 STO Call 物理封頂 (detect_uoa_sto_call_physical_cap)。

    回傳 dict：
    {
        "is_capped": bool,
        "regime": str,
        "swamp_strike": float,       # 0.0 代表未偵測到
        "swamp_gex": float,
        "has_uoa_physical_cap": bool,
        "capping_strike": float,     # 0.0 代表未偵測到
        "reason": str,                # 逐項判定說明，供呼叫端組裝 reason 文字
    }

    全域記憶體快取 (TTL=_SPX_CAPPED_SIGNAL_CACHE_TTL)，機制同 get_market_regime()。
    """
    global _spx_capped_signal_cache_value, _spx_capped_signal_cache_expiry

    now = time.time()
    if (
        _spx_capped_signal_cache_value is not None
        and now < _spx_capped_signal_cache_expiry
    ):
        return _spx_capped_signal_cache_value

    from services.single_flight import SingleFlightManager

    result = await SingleFlightManager.run(
        "get_spx_capped_from_above_signal",
        _compute_spx_capped_from_above_signal_uncached,
    )
    _spx_capped_signal_cache_value = result
    _spx_capped_signal_cache_expiry = time.time() + _SPX_CAPPED_SIGNAL_CACHE_TTL
    return result  # type: ignore


async def _compute_spx_capped_from_above_signal_uncached() -> dict:
    """get_spx_capped_from_above_signal() 的實際運算邏輯 (無快取)。"""
    regime = await get_market_regime()

    swamp_strike = 0.0
    swamp_gex = 0.0
    has_uoa_physical_cap = False
    capping_strike = 0.0

    if regime == "NORMAL":
        try:
            gex_data = await fetch_symbol_gex_metrics("SPY")
            spy_spot = float(gex_data.get("spot", 0.0) or 0.0)
            gex_profile = gex_data.get("gex_profile")
            if spy_spot > 0 and isinstance(gex_profile, dict):
                swamp_strike, swamp_gex = find_overhead_negative_gex_swamp(
                    gex_profile, spy_spot
                )
        except Exception as e:
            logger.warning(f"[SPX 結構訊號] SPY GEX Profile 抓取失敗: {e}")
            spy_spot = 0.0

        if swamp_strike > 0:
            try:
                from market_analysis.sentiment.uoa_detector import detect_uoa

                uoa_list = await detect_uoa("SPY")
                has_uoa_physical_cap, capping_strike = detect_uoa_sto_call_physical_cap(
                    list(uoa_list) if uoa_list else [], spy_spot
                )
            except Exception as e:
                logger.warning(f"[SPX 結構訊號] SPY UOA 抓取失敗: {e}")

    is_capped = regime == "NORMAL" and swamp_strike > 0 and has_uoa_physical_cap

    reason_parts = [f"大盤 Regime: `{regime}`"]
    if swamp_strike > 0:
        reason_parts.append(f"SPY 上方負 Gamma 泥淖 @ ${swamp_strike:.2f}")
    else:
        reason_parts.append("SPY 上方未偵測到負 Gamma 泥淖")
    if has_uoa_physical_cap:
        reason_parts.append(f"SPY STO Call 物理封頂 @ ${capping_strike:.2f}")
    else:
        reason_parts.append("SPY 未偵測到 STO Call 物理封頂")

    return {
        "is_capped": is_capped,
        "regime": regime,
        "swamp_strike": swamp_strike,
        "swamp_gex": swamp_gex,
        "has_uoa_physical_cap": has_uoa_physical_cap,
        "capping_strike": capping_strike,
        "reason": "，".join(reason_parts),
    }


def estimate_symbol_gamma_flip(
    gex_profile: dict,
    spot: float,
    bracket_pct: float = 0.30,
    bracket_above_pct: Optional[float] = None,
) -> float:
    """
    個股 Gamma Flip 輕量客戶端估算（逐履約價 Net GEX 符號變化零交叉點）。

    個股 GEX 端點（`fetch_symbol_gex_metrics`）目前不提供現成的 `gamma_flip`
    欄位（僅 SPY 總經端點 `/api/v1/scrape/macro/gex` 才有）。此函式複用已抓取
    的 `gex_profile`（履約價 -> GEX 曝險值）估算 Gamma Flip，不發動額外網路
    請求：依履約價由低到高排序，對相鄰履約價對掃描 **個別** Net GEX 值的符號
    變化（`GEX(K_i) < 0 <= GEX(K_{i+1})`），找出由負轉非負的履約價
    K_{i+1} 作為做市商由負轉正 Gamma 的臨界點估計值。

    舊實作採用「全鏈累積加總後找轉正點」，但現實選擇權市場中，Put 主導的低
    履約價讓累積值深度探底，Call 主導的高履約價才拉回正值，數學上使得累積
    零交叉點幾乎必然落在現價之上（strike > spot）。在 LONG_GAMMA 鏈中再疊上
    「候選點須 <= spot」的方向性過濾，唯一的候選點被清空，函數恆回傳 0.0。
    本次修正改採逐履約價的符號變化偵測，忠實反映個別履約價的 GEX 曝險方向。

    這是輕量估算，非如 SPY 端點那樣與官方數據源比對的精算值。找不到交叉點
    （例如全數為正、全數為負，或 profile 為空/格式異常）一律回傳 0.0，
    由呼叫端 fail-safe 處理（視為無法確認，不應作為判斷依據）。

    Bracket 防禦：僅接受落在 `[spot*(1.0-bracket_pct), spot*(1.0+above)]`
    區間內的交叉履約價作為候選（`above` 為 `bracket_above_pct`，未指定時等於
    `bracket_pct`，即預設對稱 ±30%），避免深度價外雜訊合約產生偏離現價極遠的
    失真交叉判定被誤用為 Gamma Flip。大盤 SPY 備援估算請改用
    `estimate_macro_spy_gamma_flip()`（非對稱 bracket，與大盤合理性閘門一致）。
    `spot <= 0` 時無法定義合理的 bracket，退回不限制
    bracket 的行為。bracket 內找不到交叉點一律回傳 0.0。

    最近交叉點選取：若 bracket 內存在多次負轉正零交叉，優先回傳其中距現價
    最近者，避免因遠離現價的局部交叉遮蔽了真正臨近的翻轉線。

    Net GEX Regime 一致性驗證：以所有履約價的 Net GEX 加總（等於呼叫端的
    `net_gex`）判定鏈的整體 Regime：
    - LONG_GAMMA（total_gex > 0）：Flip 線理應在現價之下或等於現價，
      只接受 `strike <= spot` 的候選；
    - SHORT_GAMMA（total_gex < 0）：Flip 線理應在現價之上或等於現價，
      只接受 `strike >= spot` 的候選。
    方向不符的候選視為不可信並剔除；剔除後若無候選，回傳 0.0，優於呈現
    自相矛盾的翻轉線。total_gex == 0 或 spot <= 0 時跳過此檢查。
    """
    if not gex_profile:
        return 0.0
    try:
        sorted_strikes = sorted((float(k), float(v)) for k, v in gex_profile.items())
    except (ValueError, TypeError):
        return 0.0
    if not sorted_strikes:
        return 0.0

    pct_below = abs(bracket_pct) if bracket_pct != 0 else 0.30
    pct_above = (
        abs(bracket_above_pct)
        if bracket_above_pct is not None and bracket_above_pct != 0
        else pct_below
    )
    if spot > 0:
        bracket_low, bracket_high = spot * (1.0 - pct_below), spot * (1.0 + pct_above)
    else:
        bracket_low, bracket_high = float("-inf"), float("inf")

    # Scan adjacent pairs for per-strike Net GEX sign change (neg → non-neg).
    # This is the correct Gamma Flip definition: the strike at which the
    # dealer's per-strike GEX exposure flips from short to long Gamma.
    candidates: list[float] = []
    prev_gex: Optional[float] = None
    for strike, gex in sorted_strikes:
        if prev_gex is not None and prev_gex < 0 <= gex:
            if bracket_low <= strike <= bracket_high:
                candidates.append(strike)
        prev_gex = gex

    # Compute total_gex for directional consistency check (equivalent to
    # summing all gex values, identical to the net_gex the caller holds).
    total_gex = sum(gex for _, gex in sorted_strikes)

    if spot > 0 and total_gex != 0:
        if total_gex > 0:
            # LONG_GAMMA: flip line should be at or below spot
            candidates = [s for s in candidates if s <= spot]
        else:
            # SHORT_GAMMA: flip line should be at or above spot
            candidates = [s for s in candidates if s >= spot]

    if not candidates:
        return 0.0
    if spot > 0:
        return min(candidates, key=lambda k: abs(k - spot))
    return candidates[0]


def estimate_macro_spy_gamma_flip(gex_profile: dict, spot: float) -> float:
    """大盤 SPY 個股期權鏈備援估算的 Gamma Flip（大盤 GEX 端點缺值或離群時用）。

    與 `estimate_symbol_gamma_flip()` 同一套五步流程，bracket 改為與大盤合理性
    閘門相同的非對稱區間：現價下方 `MACRO_GEX_FLIP_MAX_BELOW_SPOT_PCT`、上方
    `MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT`。崩跌時（SHORT_GAMMA，Flip 須 ≥ 現價）
    真實 Flip 可能高於現價 10% 以上，對稱 ±8% 會讓備援在最需要時失敗。
    """
    return estimate_symbol_gamma_flip(
        gex_profile,
        spot,
        bracket_pct=MACRO_GEX_FLIP_MAX_BELOW_SPOT_PCT,
        bracket_above_pct=MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT,
    )


def interpolate_gamma_flip_zero(gex_profile: dict, flip_strike: float) -> float:
    """`estimate_symbol_gamma_flip()` 回傳值對應的內插零軸（僅供呈現）。

    閘門用的 Gamma Flip 是離散的「由負轉非負履約價」$K_{(i)}$；真正的零軸落在
    $K_{(i-1)}$ 與 $K_{(i)}$ 之間。以與 `analyze_local_gamma_regime()` 相同的
    相鄰履約價線性內插求出：
        K* = K₁ + (0 − G₁)·(K₂ − K₁)/(G₂ − G₁)
    `flip_strike` 不在 profile 中、沒有前一檔、或前一檔不為負時回傳 0.0。
    """
    if not gex_profile or flip_strike <= 0:
        return 0.0
    try:
        points = sorted((float(k), float(v)) for k, v in gex_profile.items())
    except (ValueError, TypeError):
        return 0.0
    for (k1, g1), (k2, g2) in zip(points, points[1:]):
        if math.isclose(k2, flip_strike, abs_tol=1e-6):
            if not (g1 < 0 <= g2) or g2 == g1 or not math.isfinite(g1 + g2):
                return 0.0
            return k1 + (0.0 - g1) * (k2 - k1) / (g2 - g1)
    return 0.0


class LocalGammaRegime(NamedTuple):
    """現價附近的局部 Gamma 體制（`analyze_local_gamma_regime` 的輸出）。"""

    local_gex: float  # 現價處的淨 GEX（相鄰履約價線性內插）
    is_short_gamma: bool
    flip_strike: float  # 離現價最近的零交叉（內插值）；找不到為 0.0
    flip_side: str  # "SHORT_ABOVE"：交叉點以上為負 Gamma；"SHORT_BELOW"；或 ""


def analyze_local_gamma_regime(
    gex_profile: dict, spot: float
) -> Optional[LocalGammaRegime]:
    """現價附近的局部 Gamma 體制與最近零交叉（雙向）。

    `estimate_symbol_gamma_flip()` 只偵測「由負轉正」的交叉點、並以全鏈總和限制
    方向，是給進場閘門用的「站上即受做市商穩定」門檻線；對「下方正 Gamma、上方
    負 Gamma」的鏈型（現價上方已全數進入負 Gamma 區）它一律回傳 0。本函式補上
    呈現層需要的另一個問題：**現價此刻落在正還是負 Gamma 區、最近的翻轉線在哪**。
    刻意另立函式、不改動 `estimate_symbol_gamma_flip()`：後者的定義被十餘個進場／
    停損閘門共用，改動需先經 calibration 比對。

    交叉點以相鄰履約價 (K₁, G₁)、(K₂, G₂) 線性內插：
        K* = K₁ + (0 − G₁)·(K₂ − K₁)/(G₂ − G₁)
    只考慮 spot ± 30% 內的交叉。profile 無效或現價超出履約價範圍時回傳 None。
    """
    if not gex_profile or spot <= 0:
        return None
    try:
        points = sorted((float(k), float(v)) for k, v in gex_profile.items())
    except (ValueError, TypeError):
        return None
    points = [(k, v) for k, v in points if math.isfinite(k) and math.isfinite(v)]
    if len(points) < 2 or not (points[0][0] <= spot <= points[-1][0]):
        return None

    local_gex = points[0][1]
    for (k1, g1), (k2, g2) in zip(points, points[1:]):
        if k1 <= spot <= k2:
            local_gex = g1 if k2 == k1 else g1 + (g2 - g1) * (spot - k1) / (k2 - k1)
            break

    best_strike = 0.0
    best_side = ""
    for (k1, g1), (k2, g2) in zip(points, points[1:]):
        if (g1 > 0 > g2) or (g1 < 0 < g2):
            k_star = k1 + (0.0 - g1) * (k2 - k1) / (g2 - g1)
            if not (spot * 0.7 <= k_star <= spot * 1.3):
                continue
            if best_strike == 0.0 or abs(k_star - spot) < abs(best_strike - spot):
                best_strike = k_star
                best_side = "SHORT_ABOVE" if g1 > 0 > g2 else "SHORT_BELOW"
    return LocalGammaRegime(
        local_gex=local_gex,
        is_short_gamma=local_gex < 0,
        flip_strike=best_strike,
        flip_side=best_side,
    )


# Gamma Flip 重要性門檻（docs/microstructure/03 §5.6）。離線比較的候選門檻；
# 閘門仍用 `estimate_symbol_gamma_flip()` 的無門檻定義，切換前須經 calibration。
GAMMA_FLIP_MATERIALITY_CANDIDATES: tuple[float, ...] = (0.02, 0.05, 0.10)
# 呈現層「雜訊交叉」標註門檻：未經校準、只用於呈現與前向記錄分組，不得用於閘門。
GAMMA_FLIP_MATERIALITY_DISPLAY = 0.05


class GammaFlipMateriality(NamedTuple):
    """閘門 Gamma Flip 交叉點的重要性（`gamma_flip_materiality` 的輸出）。"""

    flip_strike: float  # estimate_symbol_gamma_flip() 的結果（閘門用）
    neg_peak: float  # 交叉點下方連續負值區段的最大 |GEX|
    window_max_abs: float  # spot ± 30% 視窗內最大 |GEX|（至少為 neg_peak）
    ratio: float  # neg_peak / window_max_abs，介於 0–1


def _gamma_flip_crossings(
    sorted_strikes: list[tuple[float, float]], bracket_low: float, bracket_high: float
) -> list[tuple[float, float]]:
    """負轉非負交叉點與其負側峰值：[(K_i, 連續負值區段最大 |GEX|)]。

    交叉判定與 `estimate_symbol_gamma_flip()` 完全相同（`g(K_{i-1}) < 0 <= g(K_i)`
    且 K_i 在 bracket 內）；負側峰值取 K_{i-1} 往下延伸的連續負值區段，避免
    「−5B、−10M、+4B」這種鏈型因緊鄰一檔很小而被誤判為雜訊。
    """
    out: list[tuple[float, float]] = []
    prev_gex: Optional[float] = None
    run_peak = 0.0
    for strike, gex in sorted_strikes:
        if prev_gex is not None and prev_gex < 0 <= gex:
            if bracket_low <= strike <= bracket_high:
                out.append((strike, run_peak))
        if gex < 0:
            run_peak = max(
                run_peak if prev_gex is not None and prev_gex < 0 else 0.0, -gex
            )
        prev_gex = gex
    return out


def _parse_flip_inputs(
    gex_profile: dict, spot: float
) -> Optional[tuple[list[tuple[float, float]], float, float]]:
    """與 `estimate_symbol_gamma_flip()` 相同的解析與 bracket；無效時回傳 None。"""
    if not gex_profile:
        return None
    try:
        sorted_strikes = sorted((float(k), float(v)) for k, v in gex_profile.items())
    except (ValueError, TypeError):
        return None
    if not sorted_strikes:
        return None
    if spot > 0:
        return sorted_strikes, spot * 0.7, spot * 1.3
    return sorted_strikes, float("-inf"), float("inf")


def gamma_flip_materiality(
    gex_profile: dict, spot: float
) -> Optional[GammaFlipMateriality]:
    """閘門 Gamma Flip 交叉點的相對量級重要性（僅供呈現與校準）。

    ratio = 交叉點下方連續負值區段最大 |GEX| ÷ spot ± 30% 視窗內最大 |GEX|。
    例：MU $1072.5 為 −9.4M、夾在 $1070 +4.16B 與 $1075 +3.78B 之間，ratio ≈ 0.2%，
    閘門仍判為 Flip $1075。閘門 Flip 為 0 或 profile 無效時回傳 None。
    """
    flip = estimate_symbol_gamma_flip(gex_profile, spot)
    if flip <= 0:
        return None
    parsed = _parse_flip_inputs(gex_profile, spot)
    if parsed is None:
        return None
    sorted_strikes, low, high = parsed
    neg_peak = next(
        (
            peak
            for strike, peak in _gamma_flip_crossings(sorted_strikes, low, high)
            if math.isclose(strike, flip, abs_tol=1e-6)
        ),
        None,
    )
    if neg_peak is None or not math.isfinite(neg_peak):
        return None
    window_abs = [
        abs(g) for k, g in sorted_strikes if low <= k <= high and math.isfinite(g)
    ]
    window_max = max([neg_peak, *window_abs])
    ratio = neg_peak / window_max if window_max > 0 else 0.0
    return GammaFlipMateriality(
        flip_strike=flip, neg_peak=neg_peak, window_max_abs=window_max, ratio=ratio
    )


def estimate_material_gamma_flip(
    gex_profile: dict, spot: float, min_ratio: float
) -> float:
    """過濾雜訊交叉後的 Gamma Flip（僅供呈現與校準，不得用於閘門）。

    與 `estimate_symbol_gamma_flip()` 同一套五步流程（bracket、方向一致性、
    最近距離），只多一條：交叉候選的重要性比（見 `gamma_flip_materiality`）
    須 ≥ `min_ratio`。`min_ratio <= 0` 時結果與閘門版完全相同。
    """
    parsed = _parse_flip_inputs(gex_profile, spot)
    if parsed is None:
        return 0.0
    sorted_strikes, low, high = parsed
    crossings = _gamma_flip_crossings(sorted_strikes, low, high)
    if min_ratio > 0:
        window_abs = [
            abs(g) for k, g in sorted_strikes if low <= k <= high and math.isfinite(g)
        ]
        window_max = max(window_abs, default=0.0)
        crossings = [
            (k, peak)
            for k, peak in crossings
            if math.isfinite(peak)
            and (peak / max(window_max, peak) if peak > 0 else 0.0) >= min_ratio
        ]
    candidates = [k for k, _ in crossings]

    total_gex = sum(gex for _, gex in sorted_strikes)
    if spot > 0 and total_gex != 0:
        if total_gex > 0:
            candidates = [s for s in candidates if s <= spot]
        else:
            candidates = [s for s in candidates if s >= spot]

    if not candidates:
        return 0.0
    if spot > 0:
        return min(candidates, key=lambda k: abs(k - spot))
    return candidates[0]


def evaluate_escape_window_regime(
    prob: float | None = None,
    cpi_dev: float | None = None,
    wti: float | None = None,
    vts_ratio: float | None = None,
    is_negative_gamma: bool | None = False,
) -> tuple[int, int, str, str, str]:
    """
    評估四因子宏觀流動性矩陣，回傳流動性狀態（收縮／寬鬆／均衡）。

    Args:
        prob: FedWatch 鷹派傾向強度分數 (0.05~0.95，壓縮後的加息/降息傾向指標，非嚴格機率總和)
        cpi_dev: CPI 偏差值 (%)
        wti: WTI 原油價格
        vts_ratio: VIX 期限結構比例 (VIX / VIX3M)
        is_negative_gamma: 是否處於負 Gamma 踩踏區間；None 表示 Gamma Flip 未知
            （如大盤 GEX 快取過期），該因子不計分

    任一因子輸入未知 (None) 時，該因子不計入收縮或寬鬆分數——不再以 CPI 0、
    WTI 75、VTS 0.88 之類偏寬鬆的常數補值，以免把「資料缺失」算成寬鬆。

    Returns:
        tuple[int, int, str, str, str]:
            (tightening_score, easing_score, direction, tier_title, short_status_desc)
            direction ∈ {"收縮", "寬鬆", "均衡"}；不再產生任何天數位移。
    """

    def _known(val: Any, positive: bool = False) -> float | None:
        try:
            f = float(val)
        except (ValueError, TypeError):
            return None
        if f != f or (positive and f <= 0):
            return None
        return f

    safe_prob = _known(prob)
    cpi_known = _known(cpi_dev)
    wti_known = _known(wti, positive=True)
    vts_known = _known(vts_ratio, positive=True)
    is_hawkish = safe_prob is not None and safe_prob > 0.70
    is_dovish = safe_prob is not None and safe_prob <= 0.40

    tightening_score = 0
    easing_score = 0

    # Factor 1: FedWatch 利率定價
    if is_hawkish:
        tightening_score += 1
    elif is_dovish:
        easing_score += 1

    # Factor 2: 通膨與能源 (CPI / WTI)：任一已知值超標即收縮；兩者皆已知且
    # 平穩才算寬鬆
    if (cpi_known is not None and cpi_known > 0.1) or (
        wti_known is not None and wti_known > 85.0
    ):
        tightening_score += 1
    elif (
        cpi_known is not None
        and wti_known is not None
        and cpi_known <= 0.0
        and wti_known <= 80.0
    ):
        easing_score += 1

    # Factor 3: VIX 期限結構 (VTS)
    if vts_known is not None and vts_known >= 1.0:
        tightening_score += 1
    elif vts_known is not None and vts_known < 0.90:
        easing_score += 1

    # Factor 4: 大盤微觀結構 Net GEX（未知不計分）
    if is_negative_gamma is True:
        tightening_score += 1
    elif is_negative_gamma is False:
        easing_score += 1

    # 三階矩陣狀態評估
    if tightening_score >= 2 or (is_hawkish and is_negative_gamma is True):
        direction = "收縮"
        tier_title = "🚨 收縮警戒 (Tightening Contraction)"

        # 歸因：每個計入緊縮分的因子各一個標籤，門檻與上方計分完全一致，因此
        # 標籤數 == tightening_score（因子 2 的 CPI 與 WTI 合併為一個標籤）。
        # 全數列出、不截斷：T ≥ 3 時截成兩個會把第三個實際觸發的因子藏起來。
        cpi_hot = cpi_known is not None and cpi_known > 0.1
        wti_hot = wti_known is not None and wti_known > 85.0
        drivers: list[str] = []
        if is_hawkish:
            drivers.append("高利率")
        if cpi_hot and wti_hot:
            drivers.append("通膨油價雙升")
        elif cpi_hot:
            drivers.append("通膨升溫")
        elif wti_hot:
            drivers.append("高油價")
        if vts_known is not None and vts_known >= 1.0:
            drivers.append("波動倒掛")
        if is_negative_gamma is True:
            drivers.append("結構承壓")

        reason = "+".join(drivers) if drivers else "宏觀承壓"
        short_status_desc = f"⚠️ 收縮 ({reason})"
    elif is_dovish and easing_score >= 2 and tightening_score == 0:
        direction = "寬鬆"
        tier_title = "🟢 寬鬆擴張 (Liquidity Expansion)"
        short_status_desc = "🟢 寬鬆擴張 (流動性擴張)"
    else:
        direction = "均衡"
        tier_title = "🟡 中性平衡 (Neutral Balance)"
        short_status_desc = "🟢 均衡"

    return (
        tightening_score,
        easing_score,
        direction,
        tier_title,
        short_status_desc,
    )


_MACRO_ESCAPE_WATCH_THRESHOLD: int = 1
_MACRO_ESCAPE_ELEVATED_THRESHOLD: int = 2
_MACRO_ESCAPE_CRITICAL_THRESHOLD: int = 3
_MACRO_ESCAPE_BREADTH_TRIGGER_RATIO: float = 0.5


def evaluate_macro_top_escape_score(
    vts_ratio: float | None = None,
    fear_greed: float | None = None,
    prob: float | None = None,
    is_negative_gamma: bool | None = None,
    satellite_euphoria_ratio: float | None = None,
    prob_stale: bool = False,
) -> tuple[int, str, str, list[tuple[str, str]]]:
    """
    評估宏觀逃頂綜合評分：獨立於 evaluate_escape_window_regime() 的利率擇時矩陣，
    額外疊加 Fear & Greed 極度貪婪與 (可選的) 衛星持倉亢奮廣度，組合成一個純粹的
    「多頭過熱/逃頂警戒」分級指標。本函式為純函式，不主動觸發任何轉倉/減碼動作，
    僅供顯示層與 Dynamic Rollover Scenario 6 (MACRO_TOP_ESCAPE_DEFENSE) 共同消費。

    Args:
        vts_ratio: VIX 期限結構比例 (VIX / VIX3M)，>= 1.0 代表逆價差 (Backwardation)
        fear_greed: CNN Fear & Greed 指數 (0-100)
        prob: FedWatch 鷹派傾向強度分數 (0.05~0.95，壓縮後的加息/降息傾向指標，非嚴格機率總和)
        is_negative_gamma: 是否處於負 Gamma 踩踏區間 (SHORT_GAMMA_CRITICAL regime)
        satellite_euphoria_ratio: 使用者衛星持倉中，個別已符合 Scenario 3 亢奮出場
            條件 (現貨觸及 Call Wall 或 Skew 百分位 <= 20) 的比例 (0.0-1.0)。傳入
            None 代表此因子不參與評分 (例如脫離使用者持倉脈絡的呼叫路徑)。
        prob_stale: FedWatch 快取「有值但已逾年齡上限」。兩種語意由 prob 是否為 None 區分：
            * `prob is None`（進場閘門／簡報，fail-closed）：該因子不計分，文字為
              「FedWatch 資料過期（逾 N 小時），不計分」，已知分數為 NORMAL 時 tier
              為 UNKNOWN。
            * `prob` 非 None（避險端沿用最後已知值，fail-safe for hedging）：照常計分，
              文字附註「FedWatch 資料過期（逾 N 小時），沿用最後值」，tier 以含此因子
              的分數判定。避險寧可多算一個風險因子，也不因資料過期而少算。
            N 由 `FEDWATCH_PROB_MAX_AGE_SECONDS` 推導。

    Returns:
        tuple[int, str, str, list[tuple[str, str]]]:
            (score, tier, tier_title, factor_breakdown)

    未知輸入 (vts_ratio / fear_greed / prob / is_negative_gamma 為 None) 不計分、
    顯示「資料不足」。分數因而只是下限：若把未知因子全部計入後可能落入更高
    分級，且已知分數僅為 NORMAL，回傳 tier="UNKNOWN" (不得宣稱常態)，讓
    PYRAMID_ADD 等以 NORMAL 為放行條件的閘門 fail-closed。
    """
    safe_prob: Optional[float]
    try:
        safe_prob = float(prob) if prob is not None else None
    except (ValueError, TypeError):
        safe_prob = None

    score = 0
    unknown_factors = 0
    factor_breakdown: list[tuple[str, str]] = []
    unknown_val = "\u001b[1;33m⚪ 資料不足 (不計分)\u001b[0m"

    # Factor 1: VIX 期限結構逆價差
    if vts_ratio is None:
        unknown_factors += 1
        f1_val = unknown_val
    elif vts_ratio >= 1.0:
        score += 1
        f1_val = f"\u001b[1;31m🚨 期限倒掛 (VTS: {vts_ratio:.3f})\u001b[0m"
    else:
        f1_val = f"\u001b[1;32m🟢 期限正常 (VTS: {vts_ratio:.3f})\u001b[0m"
    factor_breakdown.append(("VIX 期限結構逆價差", f1_val))

    # Factor 2: Fear & Greed 極度貪婪
    if fear_greed is None:
        unknown_factors += 1
        f2_val = unknown_val
    elif fear_greed >= _FEAR_GREED_EXTREME_GREED_BOUND:
        score += 1
        f2_val = f"\u001b[1;31m🚨 極度貪婪 (F&G: {fear_greed:.0f})\u001b[0m"
    else:
        f2_val = f"\u001b[1;32m🟢 情緒正常 (F&G: {fear_greed:.0f})\u001b[0m"
    factor_breakdown.append(("市場情緒 (Fear & Greed)", f2_val))

    # Factor 3: FedWatch 鷹派傾向分數過高
    from database.cache import FEDWATCH_PROB_MAX_AGE_HOURS

    if safe_prob is None:
        unknown_factors += 1
        f3_val = (
            f"\u001b[1;33m⚪ FedWatch 資料過期（逾 {FEDWATCH_PROB_MAX_AGE_HOURS} 小時），不計分\u001b[0m"
            if prob_stale
            else unknown_val
        )
    else:
        # prob_stale 且 prob 非 None＝避險端沿用最後已知值：照常計分並附註過期
        stale_note = (
            f"；FedWatch 資料過期（逾 {FEDWATCH_PROB_MAX_AGE_HOURS} 小時），沿用最後值"
            if prob_stale
            else ""
        )
        if safe_prob > 0.70:
            score += 1
            f3_val = f"\u001b[1;31m🚨 鷹派傾向偏高 ({safe_prob * 100:.1f}%{stale_note})\u001b[0m"
        else:
            f3_val = (
                f"\u001b[1;32m🟢 定價均衡 ({safe_prob * 100:.1f}%{stale_note})\u001b[0m"
            )
    factor_breakdown.append(("FOMC 鷹派傾向分數 (FedWatch)", f3_val))

    # Factor 4: 大盤負 Gamma 狀態
    if is_negative_gamma is None:
        unknown_factors += 1
        f4_val = unknown_val
    elif is_negative_gamma:
        score += 1
        f4_val = "\u001b[1;31m🚨 負 Gamma 踩踏加速區\u001b[0m"
    else:
        f4_val = "\u001b[1;32m🟢 未達踩踏條件\u001b[0m"
    factor_breakdown.append(("大盤微觀結構 (SPY GEX)", f4_val))

    # Factor 5 (可選): 衛星持倉亢奮廣度 — 由呼叫端聚合 Scenario 3 的單一標的
    # 亢奮判定結果傳入，None 代表此因子在當前呼叫路徑下不參與評分
    if satellite_euphoria_ratio is not None:
        if satellite_euphoria_ratio >= _MACRO_ESCAPE_BREADTH_TRIGGER_RATIO:
            score += 1
            f5_val = (
                f"\u001b[1;31m🚨 廣泛亢奮 "
                f"({satellite_euphoria_ratio * 100:.0f}% 衛星持倉觸頂)\u001b[0m"
            )
        else:
            f5_val = (
                f"\u001b[1;32m🟢 結構健康 "
                f"({satellite_euphoria_ratio * 100:.0f}% 衛星持倉觸頂)\u001b[0m"
            )
        factor_breakdown.append(("衛星持倉亢奮廣度", f5_val))

    if score >= _MACRO_ESCAPE_CRITICAL_THRESHOLD:
        tier = "CRITICAL"
        tier_title = "🚨🚨 逃頂確認 (Top-Escape Critical)"
    elif score >= _MACRO_ESCAPE_ELEVATED_THRESHOLD:
        tier = "ELEVATED"
        tier_title = "🚨 逃頂警戒 (Top-Escape Elevated)"
    elif score >= _MACRO_ESCAPE_WATCH_THRESHOLD:
        tier = "WATCH"
        tier_title = "⚠️ 前哨觀察 (Top-Escape Watch)"
    else:
        tier = "NORMAL"
        tier_title = "🟢 常態 (Normal)"

    if (
        tier == "NORMAL"
        and unknown_factors > 0
        and score + unknown_factors >= _MACRO_ESCAPE_WATCH_THRESHOLD
    ):
        tier = "UNKNOWN"
        tier_title = "⚪ 資料不足 (Insufficient Data)"

    return score, tier, tier_title, factor_breakdown
