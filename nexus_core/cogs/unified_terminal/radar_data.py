"""單一標的雷達數據抓取（快取縫合的 Fast Track / 即時計算的 Slow Track）。"""

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional
from market_analysis.push_engine.sto_cap import is_weekly_pin_noise_sto
from market_analysis.sentiment.skew_taxonomy import (
    SKEW_DIVERGENCE_HIGH_PERCENTILE,
    SKEW_DIVERGENCE_LOW_PERCENTILE,
    is_long_gamma_sqz_callwall_exempt,
)
from market_analysis.x_guards import UOA_MAX_AGE_SECONDS
from services.background_tasks import spawn_background
from services.bounded_cache import BoundedCache
from services.rate_gate import mark_background_request

logger = logging.getLogger(__name__)

_SWR_REVALIDATE_SEM = asyncio.Semaphore(3)
_active_swr_tasks: set[str] = set()
# 各標的上次發動 GEX 背景自癒的時間（monotonic）；無期權的標的每次開雷達都會缺值，
# 需冷卻以免反覆即時抓取。
_gex_revalidate_last_attempt: BoundedCache = BoundedCache(max_size=300)

# 逾期 UOA 重抓與冷快取自癒分開限流：一次只跑一檔、在途（含排隊）有上限，
# 且走背景通道，不擠占互動指令的額度。
_UOA_OVERDUE_SEM = asyncio.Semaphore(1)
_UOA_OVERDUE_MAX_IN_FLIGHT = 6
_UOA_OVERDUE_COOLDOWN_SECONDS = 300.0
_active_uoa_overdue: set[str] = set()
_uoa_overdue_last_attempt: BoundedCache = BoundedCache(max_size=300)

# Max Pain 重算失敗的退避：各標的上次失敗時間（monotonic）。
_MP_REVALIDATE_BACKOFF_SECONDS = 1200.0
_mp_revalidate_failed_at: BoundedCache = BoundedCache(max_size=300)


def _mp_revalidation_backing_off(sym: str) -> bool:
    """該標的 Max Pain 重算是否仍在失敗退避期內。"""
    failed_at = _mp_revalidate_failed_at.get(sym.upper())
    return (
        failed_at is not None
        and time.monotonic() - failed_at < _MP_REVALIDATE_BACKOFF_SECONDS
    )


async def _revalidate_uoa(sym: str) -> None:
    """重抓 UOA 並寫回 kv；抓取失敗時略過寫入、保留舊快照。"""
    try:
        from database.cache import save_kv_cache
        from market_analysis.sentiment_engine import SentimentEngine

        # 抓取失敗拋 UoaFetchError
        uoa_res = await SentimentEngine.detect_uoa(sym, strict=True)
        await save_kv_cache(f"uoa_{sym.upper()}", list(uoa_res) if uoa_res else [])
    except Exception as ex:
        logger.warning(f"[{sym}] Async SWR UOA 快取自癒失敗: {ex}")


def _schedule_uoa_revalidation(sym: str, *, overdue: bool) -> None:
    """排程 UOA 背景重抓（同一標的在途時不重複）。

    overdue=False 為冷快取自癒；overdue=True 為逾期重抓，另受冷卻與在途上限約束，
    超過上限時本次略過且不記冷卻。"""
    key = f"uoa_{sym.upper()}"
    if key in _active_swr_tasks:
        return
    if overdue:
        if len(_active_uoa_overdue) >= _UOA_OVERDUE_MAX_IN_FLIGHT:
            return
        last_attempt = _uoa_overdue_last_attempt.get(key)
        if (
            last_attempt is not None
            and time.monotonic() - last_attempt < _UOA_OVERDUE_COOLDOWN_SECONDS
        ):
            return
        # 以嘗試時間起算冷卻，失敗也算
        _uoa_overdue_last_attempt[key] = time.monotonic()
        _active_uoa_overdue.add(key)
    _active_swr_tasks.add(key)

    async def _run() -> None:
        try:
            if overdue:
                with mark_background_request():
                    async with _UOA_OVERDUE_SEM:
                        await _revalidate_uoa(sym)
            else:
                async with _SWR_REVALIDATE_SEM:
                    await _revalidate_uoa(sym)
        finally:
            _active_swr_tasks.discard(key)
            _active_uoa_overdue.discard(key)

    spawn_background(_run())


def _compute_rvol(current_volume: Any, avg_vol_20d: Any) -> Optional[float]:
    """相對成交量 = 今日成交量 / 20 日均量；任一未知回傳 None。

    Finnhub `/quote` 沒有成交量欄位，雷達 fast path 過去讀到 0 → rvol 恆為 0
    (被當成「無量」)。未知時回傳 None，不冒充 0。
    """
    try:
        cur = float(current_volume) if current_volume is not None else None
        avg = float(avg_vol_20d) if avg_vol_20d is not None else 0.0
    except (TypeError, ValueError):
        return None
    if cur is None or cur <= 0 or avg <= 0:
        return None
    return cur / avg


class _KvSnapshot:
    """單一標的所需 kv_cache 鍵值的一次性快照。

    這條路徑原本逐 key 呼叫 `get_kv_cache()` / `get_kv_cache_with_age()`，每次都
    connect-query-close 一條新連線；單一標的十餘條，再乘上整個 watchlist 的
    `asyncio.gather`，等於每輪心跳在 event loop 上連開數百條 SQLite 連線。
    改為一次批次查詢後全部走記憶體查表。

    rows 為 `{key: (value, updated_at)}`，updated_at 是 kv 的寫入時間（aware UTC）；
    年齡於讀取時才由 updated_at 換算，交易日新鮮度則直接用 updated_at 判斷。
    """

    __slots__ = ("_rows", "_loaded_at")

    def __init__(self, rows: dict[str, tuple[Any, Optional[datetime]]]) -> None:
        self._rows = rows
        self._loaded_at = datetime.now(timezone.utc)

    def get(self, key: str) -> Any:
        row = self._rows.get(key)
        return row[0] if row else None

    def get_with_age(self, key: str) -> tuple[Any, Optional[float]]:
        row = self._rows.get(key)
        if not row:
            return (None, None)
        updated_at = row[1]
        age = (
            (self._loaded_at - updated_at).total_seconds()
            if updated_at is not None
            else None
        )
        return (row[0], age)

    def get_session_fresh(self, key: str) -> Any:
        """同 get()，但套用「最近已收盤交易日」有效性（Vol POC 等價位型回退）。

        與 `get_cached_volume_poc` 共用 `database.cache.session_fresh_value`，避免雷達
        繞過上限讀到過舊的價位。行事曆查詢由 `market_time` 的日級快取承擔，
        整輪雷達不會每個標的都重算 NYSE schedule。
        """
        from database.cache import session_fresh_value

        row = self._rows.get(key)
        if not row:
            return None
        return session_fresh_value(row[0], row[1])


def _radar_kv_keys(sym: str, today_str: str) -> list[str]:
    """雷達路徑會用到的所有 kv_cache 鍵（皆可由 symbol 與日期決定）。"""
    up = sym.upper()
    return [
        f"radar_terminal_{up}",
        f"gex_metrics_{up}",
        f"uoa_{up}",
        f"volume_poc_{up}",
        f"iv_metrics_{up}_{today_str}",
        f"month_mp_{up}",
        f"month_max_pains_{up}",
        f"ma20_{up}",
        f"psq_matrix_{up}",
    ]


_MTF_MATRIX_KEYS: tuple[str, ...] = ("W", "3D", "D", "65m", "15m", "5m")


def _serialize_psq_matrix(matrix: Any) -> dict[str, dict[str, Any]]:
    """將 PsqMatrix（TimeframeState 或 dict）序列化為精簡 JSON 字典供快取與雷達呈現。"""
    if not isinstance(matrix, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for tf in _MTF_MATRIX_KEYS:
        st = matrix.get(tf)
        if st is None:
            continue
        if isinstance(st, dict):
            mv = st.get("momentum_value", st.get("momentum"))
            mc = st.get("momentum_color")
            sq = st.get("is_squeezing")
            lvl = st.get("squeeze_level")
        else:
            mv = getattr(st, "momentum_value", None)
            mc = getattr(st, "momentum_color", None)
            sq = getattr(st, "is_squeezing", None)
            lvl = getattr(st, "squeeze_level", None)
        entry: dict[str, Any] = {}
        if mv is not None and not isinstance(mv, bool):
            try:
                mv_f = float(mv)
                if math.isfinite(mv_f):
                    entry["momentum_value"] = mv_f
            except (TypeError, ValueError):
                pass
        if isinstance(mc, str) and mc:
            entry["momentum_color"] = mc
        if isinstance(sq, bool):
            entry["is_squeezing"] = sq
        if isinstance(lvl, str) and lvl:
            entry["squeeze_level"] = lvl
        if entry:
            out[tf] = entry
    return out


def _has_cached_earnings_record(sym: str) -> bool:
    """判斷 earnings_calendar_cache 是否已有該標的之財報日期紀錄（含已公布）。"""
    try:
        from database.calendar_cache import get_cached_earnings

        earnings = get_cached_earnings(sym)
        return bool(earnings and earnings.get("earnings_date"))
    except Exception:
        return False


def _load_cached_earnings_timing(sym: str) -> tuple[Optional[int], Optional[float]]:
    """從 SQLite earnings_calendar_cache 讀取快取財報日並換算 (dte_er, earnings_tte_hours)。"""
    try:
        import market_time
        from database.calendar_cache import get_cached_earnings
        from services.calendar_service import calendar_service

        earnings = get_cached_earnings(sym)
        if not earnings or not earnings.get("earnings_date"):
            return None, None
        earn_date_str = str(earnings["earnings_date"])[:10]
        earn_date = datetime.strptime(earn_date_str, "%Y-%m-%d").date()
        today_ny = datetime.now(market_time.ny_tz).date()
        days = (earn_date - today_ny).days
        if days < 0:
            return None, None
        ev = calendar_service._build_earnings_event(
            sym.upper(), earn_date, earnings.get("hour")
        )
        if ev is not None and ev.is_released:
            return None, None
        tte_hours: Optional[float] = None
        if ev is not None and ev.tte_hours >= 0:
            tte_hours = float(ev.tte_hours)
        return days, tte_hours
    except Exception:
        return None, None


def _parse_iso_date(value: Any) -> Optional[str]:
    """僅當 value 為可用 %Y-%m-%d 解析的字串時原樣回傳，否則 None（如 "WEEKLY"）。"""
    if not isinstance(value, str):
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return value


def _positive_number(value: Any) -> Optional[float]:
    """value 為大於 0 的數值時回傳 float，否則 None（bool 不算數值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _is_gex_missing(
    put_wall: Any, call_wall: Any, net_gex: Any, gex_profile: Any
) -> bool:
    """四類 GEX 結構欄位全數缺席才視為缺值（僅有單邊牆位仍算有資料）。

    抓取失敗時 `_empty_gex_fallback()` 回傳的是全零值而非空 dict，雷達快照也會
    原樣保存，故 net_gex 為 0.0 與牆位為 0.0 一樣視為缺席。
    """
    return not (put_wall or call_wall or net_gex or gex_profile)


def _has_option_evidence(
    sym: str, kv: _KvSnapshot, market_cache: Any, *live_results: Any
) -> bool:
    """任何「該標的有期權」的已知跡象；有跡象就不套用無期權豁免。

    查 UOA 快取、market_cache 的到期日與 Max Pain、``gex_metrics_{SYM}``、雷達快照；
    ``live_results`` 為本輪取得、與 market_cache 同欄位名的結果（如 Max Pain）。
    """
    up = sym.upper()
    radar = kv.get(f"radar_terminal_{up}")
    radar = radar if isinstance(radar, dict) else {}
    if kv.get(f"uoa_{up}") or radar.get("uoa"):
        return True
    for row in (market_cache, *live_results):
        if isinstance(row, dict) and (
            _positive_number(row.get("max_pain")) or _parse_iso_date(row.get("expiry"))
        ):
            return True
    # 快照保存的牆位／淨 GEX 同樣是期權存在證據（全零不算）。
    if not _is_gex_missing(
        radar.get("put_wall_strike"),
        radar.get("call_wall_strike"),
        radar.get("net_gex"),
        None,
    ):
        return True
    if _positive_number(radar.get("mp_near")) or _parse_iso_date(
        radar.get("mp_near_expiry")
    ):
        return True
    gex_row = kv.get(f"gex_metrics_{up}")
    data = gex_row.get("data") if isinstance(gex_row, dict) else None
    return isinstance(data, dict) and not _is_gex_missing(
        data.get("put_wall"),
        data.get("call_wall"),
        data.get("net_gex"),
        data.get("gex_profile"),
    )


def _updated_at_age_seconds(updated_at: str) -> float:
    """market_cache.updated_at（UTC，"%Y-%m-%d %H:%M:%S"）距今秒數；格式不符時拋出例外。"""
    updated_dt = datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    )
    return (datetime.now(timezone.utc) - updated_dt).total_seconds()


_SENTIMENT_HISTORY_MAX_AGE_SECONDS = 5 * 86400  # PRE_CALIBRATION: 5 calendar days


def _load_history_reads(
    sym: str, need_last_iv: bool
) -> tuple[Optional[float], Optional[float], Any, Optional[float]]:
    """在 worker 執行緒內一次讀齊 history_storage 的同步 SQLite 查詢。

    回傳 (last_iv, stored_skew, stored_skew_pct_detail, stored_volume_pcr)。
    維持以模組屬性路徑呼叫，測試對 history_storage 的 patch 才會生效。
    """
    from market_analysis.sentiment.history_storage import (
        get_last_stored_sentiment,
        get_indicator_percentile_detail,
        get_last_stored_iv,
    )
    from market_analysis.sentiment.skew_taxonomy import SKEW_INDICATOR

    last_iv = get_last_stored_iv(sym) if need_last_iv else None
    try:
        stored_skew = get_last_stored_sentiment(
            sym, SKEW_INDICATOR, max_age_seconds=_SENTIMENT_HISTORY_MAX_AGE_SECONDS
        )
    except TypeError:
        # 相容測試中定義為二參數之 mock patch (lambda s, i: ...)
        stored_skew = get_last_stored_sentiment(sym, SKEW_INDICATOR)

    stored_pct = (
        get_indicator_percentile_detail(sym, SKEW_INDICATOR, stored_skew)
        if stored_skew is not None
        else None
    )

    try:
        volume_pcr = get_last_stored_sentiment(
            sym, "PCR", max_age_seconds=_SENTIMENT_HISTORY_MAX_AGE_SECONDS
        )
    except TypeError:
        # 相容測試中定義為二參數之 mock patch (lambda s, i: ...)
        volume_pcr = get_last_stored_sentiment(sym, "PCR")
    return last_iv, stored_skew, stored_pct, volume_pcr


def _load_symbol_caches(sym: str, today_str: str) -> tuple[_KvSnapshot, Any, Any]:
    """在單一 worker 執行緒內一次取齊 kv_cache / market_cache / squeeze_cache。"""
    from database.cache import get_kv_cache_many_with_updated_at
    from database.market_cache import get_market_cache
    from database.squeeze_cache import get_squeeze_cache

    kv = _KvSnapshot(get_kv_cache_many_with_updated_at(_radar_kv_keys(sym, today_str)))
    return kv, get_market_cache(sym, near_term=True), get_squeeze_cache(sym)


def _to_ny_naive_df(raw_df: Any, tz: Any) -> Any:
    """將非空的 DatetimeIndex K 線 DataFrame 正規化為 tz-naive 美東時間。"""
    import pandas as pd

    if raw_df is None or raw_df.empty or not isinstance(raw_df.index, pd.DatetimeIndex):
        return None
    if raw_df.index.tz is not None:
        df_copy = raw_df.copy()
        df_copy.index = df_copy.index.tz_convert(tz).tz_localize(None)
        return df_copy
    return raw_df


async def _fetch_rth_session_vwap(sym: str, today_ny: Any) -> Optional[float]:
    """RTH 抓取當日 Session VWAP；非今日 session 或失敗回傳 None。"""
    from market_analysis import vwap_utils

    try:
        stats = await vwap_utils.fetch_session_stats(sym, force_refresh=False)
    except Exception as e:
        logger.warning(f"[{sym}] 抓取 RTH Session VWAP 失敗: {e}")
        return None
    if (
        stats is None
        or stats.session_date != today_ny
        or not isinstance(stats.vwap, (int, float))
        or isinstance(stats.vwap, bool)
        or not math.isfinite(float(stats.vwap))
        or float(stats.vwap) <= 0.0
    ):
        return None
    return float(stats.vwap)


async def _fetch_sto_caps_state(sym: str) -> tuple[bool, tuple[Any, ...], bool]:
    """讀取該標的尚未解除的 STO 封頂紀錄。"""
    from database import push_engine_state

    tracking_enabled = True
    try:
        records = await asyncio.to_thread(
            push_engine_state.get_active_sto_caps,
            push_engine_state.MODE_DRY_RUN,
            sym,
        )
        return tracking_enabled, tuple(records), True
    except Exception as e:
        logger.warning(f"[{sym}] 讀取 STO 封頂狀態失敗: {e}")
        return tracking_enabled, (), False


class RadarDataMixin:
    async def _async_revalidate_market_cache(self, sym: str, price: float) -> bool:
        """重算 Max Pain；拋例外、只拿到舊值或沒有可用痛點時回傳 False。"""
        try:
            from market_analysis.sentiment_engine import SentimentEngine

            logger.info(f"🔄 [SWR] Background revalidating market cache for {sym}...")
            # This calls the unified method, calculates, saves to SQLite cache, and handles CB/degradation:
            result = await SentimentEngine.get_unified_max_pain(sym, force_refresh=True)
            if isinstance(result, dict) and (
                result.get("is_stale")
                or (
                    _positive_number(result.get("max_pain")) is None
                    and not result.get("circuit_breaker_triggered")
                )
            ):
                logger.warning(f"[{sym}] Max Pain 背景重算未取得新值，暫停重試")
                return False
            logger.info(f"✅ [SWR] Background revalidation complete for {sym}")
            return True
        except Exception as e:
            logger.error(f"❌ [SWR] Background revalidation failed for {sym}: {e}")
            return False

    def _schedule_market_cache_revalidation(self, sym: str, price: float) -> bool:
        """排程 Market Cache 背景重算；同一標的已在重算或失敗退避中時回傳 False。

        快速與慢速路徑共用：以模組層級 `_active_swr_tasks`（鍵 `mc_{SYM}`）去重，
        並受 `_SWR_REVALIDATE_SEM` 併發上限約束。
        """
        mc_key = f"mc_{sym.upper()}"
        if mc_key in _active_swr_tasks or _mp_revalidation_backing_off(sym):
            return False
        _active_swr_tasks.add(mc_key)

        async def _revalidate_mc(s: str, p: float, k: str) -> None:
            try:
                async with _SWR_REVALIDATE_SEM:
                    ok = await self._async_revalidate_market_cache(s, p)
                if ok is False:
                    _mp_revalidate_failed_at[s.upper()] = time.monotonic()
                else:
                    _mp_revalidate_failed_at.pop(s.upper(), None)
            finally:
                _active_swr_tasks.discard(k)

        spawn_background(_revalidate_mc(sym, price, mc_key))
        return True

    async def _fetch_sym_radar_data_fast(self, sym: str) -> Any:
        from services.single_flight import SingleFlightManager

        return await SingleFlightManager.run(
            f"analyze_{sym}_fast", self._fetch_sym_radar_data_fast_raw, sym
        )

    async def _fetch_sym_radar_data_slow(
        self, sym: str, force_refresh: bool = False
    ) -> Any:
        from services.single_flight import SingleFlightManager

        if force_refresh:
            # 強制重算使用獨立的 single-flight key，避免併入一般呼叫的快取結果。
            return await SingleFlightManager.run(
                f"analyze_{sym}_slow_force",
                self._fetch_sym_radar_data_slow_raw,
                sym,
                force_refresh=True,
            )
        return await SingleFlightManager.run(
            f"analyze_{sym}_slow", self._fetch_sym_radar_data_slow_raw, sym
        )

    async def _fetch_sym_radar_data_fast_raw(self, sym: str) -> Any:
        """
        Fast Track 讀取：抓取即時報價並從多個 SQLite 快取 (radar, market, kv, squeeze) 縫合數據。
        """
        from services import market_data_service
        from services.market_data_service import _EDGE_SNAPSHOT_MAX_AGE_SECONDS
        from datetime import datetime
        from market_analysis import index_microstructure
        from market_time import ny_tz

        is_rth = index_microstructure._gex_session_is_regular()
        now_ny_dt = datetime.now(ny_tz)
        today_str = now_ny_dt.strftime("%Y-%m-%d")
        today_ny = now_ny_dt.date()

        quote = await market_data_service.get_quote(sym)
        price = quote.get("c", 0.0) if quote else 0.0
        current_volume = quote.get("volume") if quote else None

        # 所有 SQLite 讀取與（僅 RTH）VWAP 抓取組裝在同輪 await 中完成，不佔用 event loop。
        async def _no_vwap() -> Optional[float]:
            return None

        (
            (kv, market_cache_row, squeeze_cache),
            (sto_tracking_enabled, sto_cap_records, sto_cap_records_ok),
            session_vwap,
        ) = await asyncio.gather(
            asyncio.to_thread(_load_symbol_caches, sym, today_str),
            _fetch_sto_caps_state(sym),
            _fetch_rth_session_vwap(sym, today_ny) if is_rth else _no_vwap(),
        )
        radar_key = f"radar_terminal_{sym.upper()}"
        radar_raw, radar_age_seconds = kv.get_with_age(radar_key)
        radar_cache = radar_raw or {}
        # 快照過舊（或不明年齡）時，由快照回退的牆位／UOA 不得顯示為新鮮。
        radar_is_stale = (
            radar_age_seconds is None
            or radar_age_seconds > _EDGE_SNAPSHOT_MAX_AGE_SECONDS
        )
        market_cache = market_cache_row or {}

        # Market Cache（Max Pain / 預期區間）SWR 自癒檢查：快取缺失、標記
        # is_stale，或 updated_at 已超過絕對 TTL（見 max_pain.py 的
        # _MARKET_CACHE_MAX_AGE_SECONDS）都視為過期，觸發背景重算並寫回，
        # 期間仍先用資料庫裡的舊值（若有）即時回應，比照下方 UOA / Squeeze
        # 既有的自癒模式，重用既有的 _async_revalidate_market_cache()。
        ttl_updated_str: Optional[str] = None
        if market_cache:
            if not market_cache.get("is_stale", 0):
                ttl_updated_str = market_cache.get("updated_at")
        else:
            # 沒有近月列時，以 WEEKLY 列的 updated_at 節流背景重算。該列有兩種身分：
            # 預設到期日計算失敗時寫入的「最後一次失敗紀錄」，以及牆位追蹤列。
            # save_wall_levels 新建的列帶紀元時間戳，年齡遠超 TTL，不會被節流。
            # is_stale 不影響節流；此列僅供節流判斷，其數值不得併入 market_cache。
            from database.market_cache import WALL_TRACKING_EXPIRY, get_market_cache

            try:
                weekly_row = await asyncio.to_thread(
                    get_market_cache, sym, WALL_TRACKING_EXPIRY
                )
            except Exception as read_err:
                logger.warning(f"[{sym}] 讀取 market_cache 失敗紀錄列失敗: {read_err}")
                weekly_row = None
            if weekly_row:
                ttl_updated_str = weekly_row.get("updated_at")

        market_cache_is_stale = True
        if ttl_updated_str:
            try:
                from market_analysis.sentiment.max_pain import (
                    _MARKET_CACHE_MAX_AGE_SECONDS,
                )

                market_cache_is_stale = (
                    _updated_at_age_seconds(ttl_updated_str)
                    >= _MARKET_CACHE_MAX_AGE_SECONDS
                )
            except Exception as ts_err:
                logger.warning(f"[{sym}] 解析 market_cache 時間戳記失敗: {ts_err}")

        if market_cache_is_stale:
            self._schedule_market_cache_revalidation(sym, price)
        gex_cached = kv.get(f"gex_metrics_{sym.upper()}") or {}
        gex_data = gex_cached.get("data", {}) if isinstance(gex_cached, dict) else {}
        # Fast path 讀取 gex_metrics_{sym} 為未經 fetch_symbol_gex_metrics() 的原始
        # kv_cache 讀取，繞過了該函式內建的新鮮度檢查；這裡直接利用信封本身已內含的
        # data_timestamp（若無則退回 timestamp；寫入端見 index_microstructure.py）
        # 自行判斷是否過期，門檻沿用與該函式相同的 _EDGE_SNAPSHOT_MAX_AGE_SECONDS，
        # 避免此層另立不同步的門檻。若 gex_data 帶有 _is_stale_cache 標記亦視為過期。
        gex_ts = float(
            (gex_cached.get("data_timestamp") or gex_cached.get("timestamp") or 0.0)
            if isinstance(gex_cached, dict)
            else 0.0
        )
        gex_rth_snapshot_ok: Optional[bool] = None
        if not is_rth:
            last_close_ts = index_microstructure.get_last_rth_close_ts()
            if (
                not gex_cached
                or bool(gex_data.get("_is_stale_cache"))
                or (last_close_ts is not None and gex_ts < last_close_ts)
            ):
                fetched_gex = await index_microstructure.fetch_symbol_gex_metrics(sym)
                if isinstance(fetched_gex, dict) and fetched_gex:
                    gex_data = fetched_gex
                    fetched_ts = fetched_gex.get("_data_ts")
                    if (
                        isinstance(fetched_ts, (int, float))
                        and not isinstance(fetched_ts, bool)
                        and float(fetched_ts) > 0.0
                    ):
                        gex_ts = float(fetched_ts)
                    elif fetched_gex.get("_is_stale_cache"):
                        gex_ts = 0.0
            gex_rth_snapshot_ok = (
                not bool(gex_data.get("_is_stale_cache"))
            ) and index_microstructure.is_last_rth_snapshot_ts(gex_ts)
            gex_is_stale = not gex_rth_snapshot_ok
        else:
            if gex_data:
                # 降級殘留的信封時間不可信，只認 `_data_ts`（缺則視為未知）
                kv_data_ts = (
                    _positive_number(gex_data.get("_data_ts")) or 0.0
                    if gex_data.get("_is_stale_cache")
                    else gex_ts
                )
                if (
                    time.time() - kv_data_ts
                    > index_microstructure._GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS
                ):
                    newer = await index_microstructure.peek_newer_edge_gex(
                        sym, kv_data_ts
                    )
                    if newer is not None:
                        gex_data, gex_ts = newer
            gex_is_stale = (
                bool(gex_cached)
                and (time.time() - gex_ts > _EDGE_SNAPSHOT_MAX_AGE_SECONDS)
            ) or bool(gex_data.get("_is_stale_cache"))

        uoa_data: list[Any] = []
        uoa_from_radar = False
        # 快速路徑不發動抓取，冷快取屬「尚未輪詢」而非抓取失敗。
        uoa_fetch_failed = False
        uoa_unpolled = False
        uoa_cached, uoa_age_seconds = kv.get_with_age(f"uoa_{sym.upper()}")
        if uoa_cached is not None and isinstance(uoa_cached, list):
            uoa_data = list(uoa_cached)
        elif radar_cache.get("uoa") is not None and isinstance(
            radar_cache.get("uoa"), list
        ):
            uoa_data = list(radar_cache["uoa"])
            uoa_from_radar = True
            # 回退值的真實年齡就是快照年齡；None 會被嵌入層視為新鮮。
            uoa_age_seconds = radar_age_seconds
        else:
            uoa_unpolled = True
            # UOA 快取未命中：不阻塞主流程，啟動非同步 SWR 自癒任務寫回快取（去重與節流）
            _schedule_uoa_revalidation(sym, overdue=False)

        # 盤中快取／快照逾期：仍先回舊資料與真實年齡，背景重抓供下次掃描使用
        if (
            is_rth
            and not uoa_unpolled
            and (
                uoa_age_seconds > UOA_MAX_AGE_SECONDS
                if uoa_age_seconds is not None
                else uoa_from_radar
            )
        ):
            from cogs.embed_builders._radar_freshness import FIXED_INCOME_SYMBOLS

            if (
                sym.upper() not in FIXED_INCOME_SYMBOLS
                and market_data_service.is_confirmed_no_options(sym) is not True
            ):
                _schedule_uoa_revalidation(sym, overdue=True)

        # Squeeze Cache 自癒檢查：若完全未命中或已過期且無歷史數值
        if (
            not squeeze_cache
            or squeeze_cache.get("is_expired", False)
            or "momentum" not in squeeze_cache
        ):
            # 若 radar_cache 中已有歷史數值，作為即時 fallback
            sqz_is_sq = bool(radar_cache.get("is_squeezing", False))
            sqz_m = float(radar_cache.get("squeeze_momentum", 0.0) or 0.0)
            sqz_d = str(radar_cache.get("squeeze_direction", "⚪") or "⚪")
            squeeze_cache = {
                "is_squeezing": sqz_is_sq,
                "momentum": sqz_m,
                "direction": sqz_d,
                "is_expired": False,
            }

            # 啟動非同步 SWR 自癒計算，不阻塞即時互動指令（去重與節流）
            sqz_key = f"sqz_{sym.upper()}"
            if sqz_key not in _active_swr_tasks:
                _active_swr_tasks.add(sqz_key)

                async def _revalidate_sqz(s: str, k: str) -> None:
                    try:
                        async with _SWR_REVALIDATE_SEM:
                            from database.squeeze_cache import save_squeeze_cache
                            from market_analysis.psq_engine import analyze_psq

                            df_hist = await market_data_service.get_history_df(
                                s, period="6mo", interval="1d"
                            )
                            if df_hist is not None and not df_hist.empty:
                                psq_obj = analyze_psq(df_hist)
                                if psq_obj:
                                    p_is_sq = psq_obj.is_squeezing
                                    p_m = psq_obj.momentum_value
                                    p_d = (
                                        "🟢"
                                        if psq_obj.signal_direction == "Long"
                                        else (
                                            "🔴"
                                            if psq_obj.signal_direction == "Short"
                                            else "⚪"
                                        )
                                    )
                                    await save_squeeze_cache(s, p_is_sq, p_m, p_d)
                    except Exception as ex:
                        logger.warning(f"[{s}] Async SWR SQZ 快取自癒計算失敗: {ex}")
                    finally:
                        _active_swr_tasks.discard(k)

                spawn_background(_revalidate_sqz(sym, sqz_key))

        if not squeeze_cache:
            squeeze_cache = {}

        # 快照的 hvn_price 僅在快照屬最近已收盤交易日內才採用，否則退回 volume_poc 鍵。
        radar_hvn = (
            radar_cache.get("hvn_price")
            if kv.get_session_fresh(radar_key) is not None
            else None
        )
        vpoc_val = radar_hvn or kv.get_session_fresh(f"volume_poc_{sym.upper()}")
        volume_poc = float(vpoc_val) if vpoc_val is not None else 0.0

        iv_metrics = kv.get(f"iv_metrics_{sym.upper()}_{today_str}") or {}

        # history_storage 的四次同步 SQLite 讀取集中在一次 to_thread，不佔用 event loop。
        (
            last_iv,
            stored_skew,
            stored_pct,
            stored_volume_pcr,
        ) = await asyncio.to_thread(
            _load_history_reads, sym, not iv_metrics or "iv_rank" not in iv_metrics
        )

        if not iv_metrics or "iv_rank" not in iv_metrics:
            if last_iv is not None and not iv_metrics:
                iv_metrics = {
                    "current_iv": last_iv,
                    # 雷達快取沒有 IVR 時為 None (未知)，不再補 50.0。
                    "iv_rank": radar_cache.get("iv_rank"),
                }

        if "expected_move_lower" not in iv_metrics:
            iv_metrics["expected_move_lower"] = market_cache.get(
                "expected_move_lower", 0.0
            )
        if "expected_move_upper" not in iv_metrics:
            iv_metrics["expected_move_upper"] = market_cache.get(
                "expected_move_upper", 0.0
            )
        if "term_structure_ratio" not in iv_metrics and radar_cache.get(
            "term_structure_ratio"
        ):
            iv_metrics["term_structure_ratio"] = radar_cache.get("term_structure_ratio")
        if "iv_term_structure_status" not in iv_metrics and radar_cache.get(
            "iv_term_structure_status"
        ):
            iv_metrics["iv_term_structure_status"] = radar_cache.get(
                "iv_term_structure_status"
            )

        avg_vol_20d = radar_cache.get("avg_vol_20d", 0.0)
        rvol = _compute_rvol(current_volume, avg_vol_20d)
        # 20 日平均成交額：薄牆門檻依此正規化 (gex_wall_depth.thin_wall_threshold)
        adv_dollar_20d = (
            float(avg_vol_20d) * float(price) if avg_vol_20d > 0 and price > 0 else None
        )

        # Max Pain：若市場快取標記斷路器觸發，痛點與到期日均置為 None（不沿用快照舊痛點）。
        # 否則 market_cache 受 SWR 重算（≤ 6 h）且 is_stale/updated_at 描述的就是它，
        # 故優先採用；快照 mp_near 僅作回退。到期日只在確實已知時才配對。
        if market_cache and bool(market_cache.get("circuit_breaker_triggered", 0)):
            mp_near = None
            mp_near_expiry = None
        else:
            mc_mp = _positive_number(market_cache.get("max_pain"))
            if mc_mp is not None:
                mp_near = mc_mp
                mp_near_expiry = _parse_iso_date(market_cache.get("expiry"))
                if mp_near_expiry is None and radar_cache.get("mp_near") == mc_mp:
                    mp_near_expiry = _parse_iso_date(radar_cache.get("mp_near_expiry"))
            else:
                mp_near = radar_cache.get("mp_near") or market_cache.get("max_pain")
                mp_near_expiry = _parse_iso_date(radar_cache.get("mp_near_expiry"))

        # 讀取真實 Skew 與分位點
        # 分位需要足夠樣本，樣本不足時百分位為 None；
        # 此時視同「沒有可用的真實 Skew」，往下走既有的快取/中性回退路徑。
        stored_percentile = stored_pct.percentile if stored_pct else None
        skew_val: Optional[float] = None
        skew_percentile: Optional[float] = None
        # 母體來源 (CANONICAL / INTRADAY_FALLBACK)，供前向蒐集分組；
        # 走快取或中性回退時來源未知。
        skew_percentile_source: Optional[str] = None
        if stored_skew is not None:
            skew_val = stored_skew
            if stored_percentile is not None and stored_pct is not None:
                skew_percentile = stored_percentile
                skew_percentile_source = stored_pct.source
            else:
                skew_percentile = (
                    radar_cache.get("skew_percentile")
                    if (
                        radar_age_seconds is None
                        or radar_age_seconds <= _SENTIMENT_HISTORY_MAX_AGE_SECONDS
                    )
                    else None
                )
        elif "skew" in radar_cache and (
            radar_age_seconds is None
            or radar_age_seconds <= _SENTIMENT_HISTORY_MAX_AGE_SECONDS
        ):
            raw_skew = radar_cache.get("skew")
            skew_val = float(raw_skew) if raw_skew is not None else None
            raw_sp = radar_cache.get("skew_percentile")
            skew_percentile = float(raw_sp) if raw_sp is not None else None
        else:
            # 無任何 Skew 來源：維持 None (未知)，下游跳過 Skew 指標。過去補
            # skew 0.0 / -0.5 與分位 50.0，冒充「中性」或「極端」。
            skew_val = None
            skew_percentile = None

        # GEX Wall 解析（優先從 gex_metrics 快取讀取）
        put_wall = gex_data.get("put_wall") or radar_cache.get("put_wall_strike")
        call_wall = gex_data.get("call_wall") or radar_cache.get("call_wall_strike")
        net_gex = (
            gex_data.get("net_gex")
            if gex_data.get("net_gex") is not None
            else radar_cache.get("net_gex")
        )
        # 牆位／淨 GEX 由快照回退（無 gex_metrics 或其無牆位）時，沿用快照年齡判斷新鮮度。
        gex_from_radar = bool(
            (not gex_data.get("put_wall") and radar_cache.get("put_wall_strike"))
            or (not gex_data.get("call_wall") and radar_cache.get("call_wall_strike"))
            or (
                gex_data.get("net_gex") is None
                and radar_cache.get("net_gex") is not None
            )
        )
        if gex_from_radar and radar_is_stale:
            gex_is_stale = True

        gex_missing = _is_gex_missing(
            put_wall, call_wall, net_gex, gex_data.get("gex_profile")
        )

        # Yahoo 確認無期權且沒有任何期權跡象：GEX／UOA 本就不存在，不標缺失或過期。
        no_options_exempt = (
            gex_missing
            and market_data_service.is_confirmed_no_options(sym) is True
            and not _has_option_evidence(sym, kv, market_cache)
        )
        if no_options_exempt:
            gex_missing = False
            gex_is_stale = False
            gex_rth_snapshot_ok = None
            uoa_unpolled = False
            uoa_fetch_failed = False

        # 盤中 GEX 過期或缺值時不阻塞主流程，啟動非同步 SWR 自癒（去重與節流）
        if is_rth and not no_options_exempt and (gex_is_stale or gex_missing):
            gex_key = f"gex_{sym.upper()}"
            last_attempt = _gex_revalidate_last_attempt.get(gex_key)
            cooling_down = last_attempt is not None and (
                time.monotonic() - last_attempt
                < index_microstructure._GEX_SWR_REFRESH_BACKOFF_SECONDS
            )
            if gex_key not in _active_swr_tasks and not cooling_down:
                _active_swr_tasks.add(gex_key)
                _gex_revalidate_last_attempt[gex_key] = time.monotonic()

                async def _revalidate_gex(s: str, k: str) -> None:
                    try:
                        async with _SWR_REVALIDATE_SEM:
                            await index_microstructure.fetch_symbol_gex_metrics(s)
                    except Exception as ex:
                        logger.warning(f"[{s}] Async SWR GEX 快取自癒失敗: {ex}")
                    finally:
                        _active_swr_tasks.discard(k)

                spawn_background(_revalidate_gex(sym, gex_key))

        atr_14 = float(radar_cache.get("atr_14", 0.0) or 0.0)

        # SQZ 動能與方向
        sqz_mom = squeeze_cache.get(
            "momentum", radar_cache.get("squeeze_momentum", 0.0)
        )
        sqz_is_squeezing = squeeze_cache.get(
            "is_squeezing", radar_cache.get("is_squeezing", False)
        )
        sqz_dir = squeeze_cache.get(
            "direction", radar_cache.get("squeeze_direction", "⚪")
        )

        # 讀取 PCR (買賣權成交量比 / 未平倉比)
        volume_pcr = stored_volume_pcr
        if volume_pcr is None and (
            radar_age_seconds is None
            or radar_age_seconds <= _SENTIMENT_HISTORY_MAX_AGE_SECONDS
        ):
            volume_pcr = radar_cache.get("volume_pcr")
        oi_pcr = radar_cache.get("oi_pcr")

        # 做市商正 Gamma 深度、負 Gamma 泥淖與底牆厚度
        from market_analysis.index_microstructure import (
            calculate_positive_gex_depth_below,
            find_overhead_negative_gex_swamp,
            estimate_symbol_gamma_flip,
        )

        pos_gex_below = radar_cache.get("positive_gex_below")
        if pos_gex_below is None and gex_data.get("gex_profile"):
            pos_gex_below = calculate_positive_gex_depth_below(
                gex_data["gex_profile"], price
            )

        overhead_neg_swamp = radar_cache.get("overhead_neg_gex_swamp")
        if overhead_neg_swamp is None and gex_data.get("gex_profile"):
            overhead_neg_swamp = find_overhead_negative_gex_swamp(
                gex_data["gex_profile"], price
            )

        put_wall_gex = radar_cache.get("put_wall_gex")
        if put_wall_gex is None and gex_data.get("gex_profile") and put_wall:
            put_wall_gex = float(
                gex_data["gex_profile"].get(
                    str(put_wall), gex_data["gex_profile"].get(str(int(put_wall)), 0.0)
                )
            )

        gamma_flip = radar_cache.get("gamma_flip")
        if (gamma_flip is None or gamma_flip == 0.0) and gex_data.get("gex_profile"):
            gamma_flip = estimate_symbol_gamma_flip(gex_data["gex_profile"], price)
        gamma_flip = float(gamma_flip or 0.0)

        # 多週期 Max Pain (month_max_pains) 與 MA20 快取縫合
        month_max_pains = (
            radar_cache.get("month_max_pains")
            or kv.get(f"month_mp_{sym.upper()}")
            or kv.get(f"month_max_pains_{sym.upper()}")
            or []
        )
        if not month_max_pains and mp_near and mp_near_expiry:
            # 只在到期日確實已知時合成單一筆；不再以今日冒充到期日，也不產生 "far" 筆。
            month_max_pains = [{"expiry": mp_near_expiry, "max_pain": float(mp_near)}]

        ma20_val = radar_cache.get("ma20") or kv.get(f"ma20_{sym.upper()}")

        _mc_updated = market_cache.get("updated_at")
        _mc_age: float | None = None
        if _mc_updated:
            try:
                from datetime import datetime, timezone as _tz2

                _mc_age = (
                    datetime.now(_tz2.utc)
                    - datetime.strptime(_mc_updated, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=_tz2.utc
                    )
                ).total_seconds()
            except Exception:
                pass
        mp_is_stale = bool(market_cache.get("is_stale", 0))
        if not mp_is_stale and _mc_age is not None:
            from market_analysis.sentiment.max_pain import (
                _MARKET_CACHE_MAX_AGE_SECONDS,
            )

            # 快取已逾 TTL 又重算不出新值時，呈現端需知道這是舊值（不寫 DB）
            mp_is_stale = (
                _mc_age >= _MARKET_CACHE_MAX_AGE_SECONDS
                and _mp_revalidation_backing_off(sym)
            )
        _f_ages = [
            a for a in [_mc_age, uoa_age_seconds, radar_age_seconds] if a is not None
        ]
        # GEX 自身的資料年齡（供雷達 🕓 註記使用）
        gex_age_seconds: Optional[float] = None
        if gex_data and gex_ts > 0:
            gex_age_seconds = time.time() - gex_ts
        if gex_data.get("_is_stale_cache"):
            # 降級資料只信任真實資料時間 `_data_ts`；缺該欄的舊版殘留其信封時間
            # 被重新蓋章過，年齡不可信。
            data_ts = _positive_number(gex_data.get("_data_ts"))
            gex_age_seconds = (
                max(0.0, time.time() - data_ts)
                if data_ts is not None and math.isfinite(data_ts)
                else None
            )
            if gex_age_seconds is not None and gex_from_radar:
                # 部分欄位來自快照時同樣取兩者較舊者；快照年齡不明則整體不明
                gex_age_seconds = (
                    None
                    if radar_age_seconds is None
                    else max(radar_age_seconds, gex_age_seconds)
                )
        elif gex_from_radar:
            # 部分欄位來自快照時取兩者較舊者；快照年齡不明則整體不明
            gex_age_seconds = (
                None
                if radar_age_seconds is None
                else max(radar_age_seconds, gex_age_seconds or 0.0)
            )
        if uoa_from_radar:
            uoa_is_stale = radar_is_stale
        else:
            uoa_is_stale = uoa_cached is None or (
                uoa_age_seconds is not None
                and uoa_age_seconds > _EDGE_SNAPSHOT_MAX_AGE_SECONDS
            )

        if no_options_exempt:
            gex_age_seconds = None
            uoa_age_seconds = None
            uoa_is_stale = False

        kv_matrix = _serialize_psq_matrix(kv.get(f"psq_matrix_{sym.upper()}"))
        rc_matrix = _serialize_psq_matrix(radar_cache.get("psq_matrix"))
        if "D" in kv_matrix and "15m" in kv_matrix:
            psq_matrix_fast: Optional[dict[str, dict[str, Any]]] = kv_matrix
        elif "D" in rc_matrix and "15m" in rc_matrix:
            psq_matrix_fast = rc_matrix
        else:
            merged_cached = dict(rc_matrix)
            merged_cached.update(kv_matrix)
            psq_matrix_fast = merged_cached or None

        if (
            not psq_matrix_fast
            or "D" not in psq_matrix_fast
            or "15m" not in psq_matrix_fast
        ):
            try:
                from market_analysis.squeeze_entry import timeframes as _tf

                async with _SWR_REVALIDATE_SEM:
                    fetched_matrix, _ = await _tf.fetch_psq_matrix(sym)
                serialized_backfill = _serialize_psq_matrix(fetched_matrix)
                if serialized_backfill:
                    merged_backfill = dict(psq_matrix_fast or {})
                    merged_backfill.update(serialized_backfill)
                    psq_matrix_fast = merged_backfill
                    from database.cache import save_kv_cache

                    await save_kv_cache(f"psq_matrix_{sym.upper()}", psq_matrix_fast)
            except Exception as mtf_err:
                logger.debug(f"[{sym}] Fast path 補抓 PSQ matrix 失敗: {mtf_err}")

        dte_er_fast, earnings_tte_hours_fast = await asyncio.to_thread(
            _load_cached_earnings_timing, sym
        )
        if (
            dte_er_fast is None
            and earnings_tte_hours_fast is None
            and not radar_is_stale
            and (
                radar_cache.get("dte_er") is not None
                or radar_cache.get("earnings_tte_hours") is not None
            )
            and not await asyncio.to_thread(_has_cached_earnings_record, sym)
        ):
            dte_er_fast = radar_cache.get("dte_er")
            earnings_tte_hours_fast = radar_cache.get("earnings_tte_hours")

        prev_call_wall_fast = float(
            gex_data.get("previous_call_wall")
            or market_cache.get("previous_call_wall")
            or radar_cache.get("previous_call_wall")
            or 0.0
        )
        prev_put_wall_fast = float(
            gex_data.get("previous_put_wall")
            or market_cache.get("previous_put_wall")
            or radar_cache.get("previous_put_wall")
            or 0.0
        )
        d_entry_fast = (psq_matrix_fast or {}).get("D") or {}
        d_mom_color_fast = radar_cache.get(
            "squeeze_momentum_color"
        ) or d_entry_fast.get("momentum_color")
        is_sqz_exp_fast: Optional[bool] = (
            radar_cache.get("is_sqz_expanding")
            if isinstance(radar_cache.get("is_sqz_expanding"), bool)
            else (
                True
                if d_mom_color_fast == "LightBlue"
                else (False if d_mom_color_fast == "DarkBlue" else None)
            )
        )

        return {
            "_freshness": {
                "mp_age_seconds": _mc_age,
                "uoa_age_seconds": uoa_age_seconds,
                "radar_age_seconds": radar_age_seconds,
                "gex_age_seconds": gex_age_seconds,
                "oldest_age_seconds": max(_f_ages) if _f_ages else None,
                "is_any_stale": mp_is_stale or gex_is_stale or uoa_is_stale,
            },
            "symbol": sym,
            "quote": quote,
            "rvol": rvol,
            "radar_cache": radar_cache,
            "skew": skew_val,
            "skew_percentile": skew_percentile,
            "skew_percentile_source": skew_percentile_source,
            "volume_pcr": volume_pcr,
            "oi_pcr": oi_pcr,
            "positive_gex_below": pos_gex_below,
            "overhead_neg_gex_swamp": overhead_neg_swamp,
            "put_wall_gex": put_wall_gex,
            "max_pain": {
                "max_pain": mp_near,
                "expiry": mp_near_expiry,
                # 與 sentiment/max_pain.py 的 distance_pct 同一守衛：報價失敗
                # (price=0) 時不得算出 -100% 的假偏離（會被 exclude_martial_law
                # 誤剔除，並在雷達上顯示極端偏離）。
                "distance_pct": ((price - mp_near) / mp_near) * 100
                if mp_near and mp_near > 0 and price and price > 0
                else 0.0,
                "is_stale": mp_is_stale,
                "calculation_mode": market_cache.get("calculation_mode", "OI"),
                "is_degraded": bool(market_cache.get("is_degraded", 0)),
                "circuit_breaker_triggered": bool(
                    market_cache.get("circuit_breaker_triggered", 0)
                ),
                "updated_at": market_cache.get("updated_at"),
            },
            "iv_metrics": iv_metrics,
            "iv_data": iv_metrics,
            "dte_er": dte_er_fast,
            "earnings_tte_hours": earnings_tte_hours_fast,
            "uoa": uoa_data,
            "uoa_age_seconds": uoa_age_seconds,
            "uoa_fetch_failed": uoa_fetch_failed,
            "uoa_unpolled": uoa_unpolled,
            "gex_missing": gex_missing,
            "is_rth": is_rth,
            "session_vwap": session_vwap,
            "sto_tracking_enabled": sto_tracking_enabled,
            "sto_cap_records": sto_cap_records,
            "sto_cap_records_ok": sto_cap_records_ok,
            "gex_rth_snapshot_ok": gex_rth_snapshot_ok,
            "atr_14": atr_14,
            "atr_15m": float(radar_cache.get("atr_15m") or 0.0),
            "ma20": float(ma20_val) if ma20_val is not None else None,
            "month_max_pains": month_max_pains,
            "psq_result": {
                "is_squeezing": sqz_is_squeezing,
                "momentum": sqz_mom,
                "momentum_value": sqz_mom,
                "signal_direction": sqz_dir,
                "direction": sqz_dir,
                **({"momentum_color": d_mom_color_fast} if d_mom_color_fast else {}),
                **(
                    {"is_sqz_expanding": is_sqz_exp_fast}
                    if is_sqz_exp_fast is not None
                    else {}
                ),
            },
            "psq_matrix": psq_matrix_fast,
            "previous_call_wall": prev_call_wall_fast,
            "previous_put_wall": prev_put_wall_fast,
            "gex_metrics": {
                "put_wall": put_wall,
                "call_wall": call_wall,
                "previous_call_wall": prev_call_wall_fast,
                "net_gex": net_gex,
                "put_wall_gex": put_wall_gex,
                "gamma_flip": gamma_flip,
                "_is_stale_cache": gex_is_stale,
            },
            "gex_profile_data": {
                "put_wall": put_wall,
                "call_wall": call_wall,
                "previous_call_wall": prev_call_wall_fast,
                "net_gex": net_gex,
                "gex_profile": gex_data.get("gex_profile", {}),
                "put_wall_gex": put_wall_gex,
                "positive_gex_below": pos_gex_below,
                "overhead_neg_gex_swamp": overhead_neg_swamp,
                "gamma_flip": gamma_flip,
                "adv_dollar_20d": adv_dollar_20d,
                "net_gex_dte_le2": gex_data.get("net_gex_dte_le2"),
                "net_gex_dte_gt2": gex_data.get("net_gex_dte_gt2"),
                "_is_stale_cache": gex_is_stale,
            },
            "vp_data": {
                "hvn": float(
                    radar_hvn
                    or kv.get_session_fresh(f"volume_poc_{sym.upper()}")
                    or 0.0
                ),
                "lvn": float(radar_cache.get("lvn_price") or 0.0),
            },
            "volume_poc": volume_poc,
            "dp_poc": volume_poc,
        }

    async def _fetch_sym_radar_data_slow_raw(
        self, sym: str, force_refresh: bool = False
    ) -> Any:
        """
        獲取單一標的的雷達量化數據。
        採用統一的 get_unified_max_pain 方法讀取與重算快取。

        呼叫端為 08:45 ET 盤前預熱、持倉監控、進場顧問與雷達的更新按鈕。
        除更新按鈕（互動觸發）以 `force_refresh` opt-in 外，其餘呼叫端為背景
        排程。本函式並非互動指令的即時深度分析路徑，因此刻意維持預設的
        force_live=False / force_refresh=False，繼續吃 Edge Snapshot 與
        IV/Max Pain 自身的快取，避免背景排程每輪都對每個使用者、每個標的重複
        發動即時網路請求。`/x symbol:` 與批次掃描的「⚡ 批次分析警示標的」按鈕
        走的是完全獨立的 `_fetch_single_symbol_data_raw`，那裡才是保證即時性的
        地方。

        例外：`force_refresh=True`（僅供「更新逾 30 分鐘標的」按鈕等明確要求重算的
        呼叫端 opt-in）會強制重算 Max Pain、IV 指標與 PSQ（不沿用 squeeze 快取並
        重新寫回）；GEX 仍走 Edge Snapshot。預設 False 行為與上述完全一致。
        """
        import market_time
        from market_analysis import index_microstructure
        from market_analysis.sentiment_engine import SentimentEngine
        from services import market_data_service

        is_rth = index_microstructure._gex_session_is_regular()
        today_ny = datetime.now(market_time.ny_tz).date()

        # 1. 取得 quote (必須即時，因為是價格)
        quote = await market_data_service.get_quote(sym)
        price = quote.get("c", 0.0) if quote else 0.0

        from market_analysis.index_microstructure import (
            calculate_positive_gex_depth_below,
            find_overhead_negative_gex_swamp,
            estimate_symbol_gamma_flip,
        )
        from market_analysis.atr_utils import fetch_atr_15m

        async def _get_uoa_with_physical_caps(
            symbol: str,
        ) -> tuple[list[Any], list[dict[str, Any]], bool]:
            """第三個值為抓取是否成功；失敗時呼叫端不得把空清單寫入任何快取。"""
            try:
                top5, caps = await SentimentEngine.detect_uoa_with_physical_caps(
                    symbol, strict=True
                )
                return top5, caps, True
            except Exception as e:
                logger.error(f"[{symbol}] Batch Scan 獲取 UOA/物理封頂 失敗: {e}")
                return [], [], False

        # 2. 情緒 (Skew)、UOA/物理封頂、IV、Max Pain、GEX、PCR
        # 彼此互不依賴，一律併入同一個 gather 平行執行，避免先前 Skew/UOA
        # 序列等待再進入 gather 造成的不必要延遲疊加（純效能修正，與快取新鮮度
        # 政策無關，背景排程任務一樣受益）。
        skew_task = SentimentEngine.calculate_skew(sym)
        uoa_task = _get_uoa_with_physical_caps(sym)
        if force_refresh:
            iv_task = SentimentEngine.fetch_and_calculate_iv_metrics(
                sym, force_refresh=True
            )
            mp_task = SentimentEngine.get_unified_max_pain(sym, force_refresh=True)
        else:
            iv_task = SentimentEngine.fetch_and_calculate_iv_metrics(sym)
            mp_task = SentimentEngine.get_unified_max_pain(sym)
        gex_task = index_microstructure.fetch_symbol_gex_metrics(sym)
        pcr_task = SentimentEngine.calculate_pcr(sym)
        atr_15m_task = fetch_atr_15m(sym)
        sto_task = _fetch_sto_caps_state(sym)

        async def _no_vwap_slow() -> Optional[float]:
            return None

        vwap_task = (
            _fetch_rth_session_vwap(sym, today_ny) if is_rth else _no_vwap_slow()
        )

        (
            skew_data,
            (uoa_data, physical_cap_strikes, uoa_fetched),
            iv_m,
            mp_data,
            gex_data,
            pcr_data,
            atr_15m,
            (sto_tracking_enabled, sto_cap_records, sto_cap_records_ok),
            session_vwap,
        ) = await asyncio.gather(
            skew_task,
            uoa_task,
            iv_task,
            mp_task,
            gex_task,
            pcr_task,
            atr_15m_task,
            sto_task,
            vwap_task,
        )

        # calculate_skew() 已在同一個 dict 內回傳 skew_percentile（且與它實際
        # 寫入歷史的那筆值同源）。舊實作在這裡拿 skew_data.get("skew", 0.0)
        # ——缺資料時預設 0.0——再查一次 DB 重算，等於用一個假值去排名。
        skew_val = skew_data.get("skew") if isinstance(skew_data, dict) else None
        skew_percentile = (
            skew_data.get("skew_percentile") if isinstance(skew_data, dict) else None
        )
        skew_percentile_source = (
            skew_data.get("skew_percentile_source")
            if isinstance(skew_data, dict)
            else None
        )

        volume_pcr = (
            pcr_data.get("volume_pcr")
            if isinstance(pcr_data, dict)
            else (pcr_data.get("pcr") if isinstance(pcr_data, dict) else None)
        )
        oi_pcr = pcr_data.get("oi_pcr") if isinstance(pcr_data, dict) else None
        physical_cap_above_spot = any(
            str(s.get("type", "")).upper().startswith("C")
            and float(s.get("strike", 0.0) or 0.0) > price
            and (not s.get("structure_leg") or bool(s.get("spread_credit")))
            and not is_weekly_pin_noise_sto(s)
            for s in physical_cap_strikes
        )
        gex_prof = gex_data.get("gex_profile", {}) if isinstance(gex_data, dict) else {}
        gamma_flip = estimate_symbol_gamma_flip(gex_prof, price)
        pos_gex_below = calculate_positive_gex_depth_below(gex_prof, price)
        overhead_neg_swamp = find_overhead_negative_gex_swamp(gex_prof, price)
        pw_strike = gex_data.get("put_wall", 0.0) if isinstance(gex_data, dict) else 0.0
        pw_gex = (
            float(gex_prof.get(str(pw_strike), gex_prof.get(str(int(pw_strike)), 0.0)))
            if pw_strike
            else 0.0
        )

        # 持久化 call_wall / put_wall 至 market_cache 供做市商牆體跨週期遷移
        # 追蹤 (多頭 TP2 用阻力牆向上遷移、做空 TP2 用支撐牆向下遷移)
        c_wall_val = (
            float(gex_data.get("call_wall", 0.0) or 0.0)
            if isinstance(gex_data, dict)
            else 0.0
        )
        p_wall_val = float(pw_strike or 0.0)
        prev_call_wall_val = 0.0
        prev_put_wall_val = 0.0
        if c_wall_val > 0 or p_wall_val > 0:
            try:
                from database.market_cache import (
                    WALL_TRACKING_EXPIRY,
                    get_market_cache,
                    save_wall_levels,
                )

                # 只更新牆位專用列（WALL_TRACKING_EXPIRY）的牆位欄位：不得動 updated_at／
                # reference_spot_price，否則會讓 Max Pain 的 6h TTL 與 2% 偏離基準失效
                # （get_market_cache(sym) 取 updated_at 最新列，見 save_wall_levels）。
                await save_wall_levels(
                    sym, call_wall=c_wall_val or None, put_wall=p_wall_val or None
                )
                cached_mc = await asyncio.to_thread(
                    get_market_cache, sym, WALL_TRACKING_EXPIRY
                )
                if cached_mc:
                    if cached_mc.get("previous_call_wall") is not None:
                        prev_call_wall_val = float(
                            cached_mc["previous_call_wall"] or 0.0
                        )
                    if cached_mc.get("previous_put_wall") is not None:
                        prev_put_wall_val = float(cached_mc["previous_put_wall"] or 0.0)
            except Exception as cw_err:
                logger.warning(f"[{sym}] 寫入 market_cache 牆體失敗: {cw_err}")

        # 異步預警：若返回資料標記為 stale，啟動背景重新驗證
        # （與快速路徑共用同一 mc_{SYM} 去重與 Semaphore(3) 併發上限）
        if mp_data.get("is_stale"):
            self._schedule_market_cache_revalidation(sym, price)

        raw_em_context = await SentimentEngine.get_expected_move(
            sym, quote=quote, iv_metrics=iv_m
        )
        em_context = raw_em_context if isinstance(raw_em_context, dict) else {}

        # 取得 IV 數據
        def _safe_em_float(value: Any) -> float:
            try:
                return float(value) if value is not None else 0.0
            except (TypeError, ValueError):
                return 0.0

        # IVR 未知 (樣本不足/抓取失敗) 時為 None——過去存成 0.0，下游把它當成
        # 「IVR 0%」：IVR 驟降 (IV 崩塌) 誤判、Covered Call 零溢價阻斷。
        iv_rank_val: Optional[float] = None
        em_weekly = _safe_em_float(em_context.get("expected_move_weekly"))
        em_lower = _safe_em_float(em_context.get("expected_move_lower"))
        em_upper = _safe_em_float(em_context.get("expected_move_upper"))

        if iv_m:
            iv_rank_val = iv_m.iv_rank

        mock_iv = {
            "iv_rank": iv_rank_val,
            "expected_move_weekly": em_weekly,
            "reference_price": _safe_em_float(em_context.get("reference_price")),
            "expected_move_lower": em_lower,
            "expected_move_upper": em_upper,
            "term_structure_ratio": iv_m.term_structure_ratio if iv_m else None,
            "iv_term_structure_status": iv_m.iv_term_structure_status if iv_m else None,
        }

        # 取得 DTE-ER (距離財報天數) 與精確倒數小時
        dte_er, earnings_tte_hours = await asyncio.to_thread(
            _load_cached_earnings_timing, sym
        )

        # 取得 PSQ 與真實 20 日 SMA
        from services.market_data_service import get_history_df

        df_hist = await get_history_df(sym, period="1y", interval="1d")
        psq_res: dict[str, Any] = {}
        psq_matrix_serialized: Optional[dict[str, dict[str, Any]]] = None
        ma20_val: Optional[float] = None
        atr_14 = 0.0
        if df_hist is not None and not df_hist.empty:
            if len(df_hist) >= 20:
                sma20 = df_hist["Close"].rolling(20).mean().iloc[-1]
                if sma20 is not None and not math.isnan(float(sma20)):
                    ma20_val = float(sma20)
            try:
                import pandas_ta as ta

                atr_series = ta.atr(
                    df_hist["High"], df_hist["Low"], df_hist["Close"], length=14
                )
                if atr_series is not None and not atr_series.empty:
                    atr_14 = float(atr_series.iloc[-1])
            except Exception:
                pass
            from database.squeeze_cache import get_squeeze_cache, save_squeeze_cache
            from market_analysis.psq_engine import analyze_psq

            sc = await asyncio.to_thread(get_squeeze_cache, sym)
            if sc and not sc.get("is_expired") and not force_refresh:
                psq_res = {
                    "is_squeezing": sc.get("is_squeezing", False),
                    "momentum_value": sc.get("momentum", 0.0),
                    "signal_direction": sc.get("direction", "⚪"),
                }
            else:
                psq_obj = analyze_psq(df_hist)
                if psq_obj:
                    psq_res = {
                        "is_squeezing": psq_obj.is_squeezing,
                        "momentum_value": psq_obj.momentum_value,
                        "signal_direction": "🟢"
                        if psq_obj.signal_direction == "Long"
                        else ("🔴" if psq_obj.signal_direction == "Short" else "⚪"),
                        "squeeze_level": psq_obj.squeeze_level,
                        "momentum_color": psq_obj.momentum_color,
                        "is_sqz_expanding": (
                            True
                            if psq_obj.momentum_color == "LightBlue"
                            else (
                                False if psq_obj.momentum_color == "DarkBlue" else None
                            )
                        ),
                    }
                    await save_squeeze_cache(
                        sym,
                        psq_res["is_squeezing"],
                        psq_res["momentum_value"],
                        psq_res["signal_direction"],
                    )

            try:
                import pandas as pd

                if isinstance(df_hist.index, pd.DatetimeIndex):
                    import market_time
                    from market_analysis.squeeze_entry.timeframes import (
                        _session_ordinals,
                        build_matrix,
                    )
                    from services.llm_service import is_memory_safe

                    df_daily_naive = _to_ny_naive_df(df_hist, market_time.ny_tz)
                    now_ny = datetime.now(market_time.ny_tz).replace(tzinfo=None)
                    df_15m_naive: Optional[pd.DataFrame] = None
                    df_5m_naive: Optional[pd.DataFrame] = None
                    if is_memory_safe():
                        gather_frames: tuple[Any, Any] = await asyncio.gather(
                            get_history_df(sym, period="5d", interval="15m"),
                            get_history_df(sym, period="1mo", interval="5m"),
                            return_exceptions=True,
                        )
                        raw_15m, raw_5m = gather_frames[0], gather_frames[1]
                        if not isinstance(raw_15m, BaseException):
                            df_15m_naive = _to_ny_naive_df(raw_15m, market_time.ny_tz)
                        if not isinstance(raw_5m, BaseException):
                            df_5m_naive = _to_ny_naive_df(raw_5m, market_time.ny_tz)
                    ordinals = await asyncio.to_thread(
                        _session_ordinals,
                        df_daily_naive.index[0].date(),
                        now_ny.date(),
                    )
                    raw_matrix = await asyncio.to_thread(
                        build_matrix,
                        df_daily_naive,
                        df_15m_naive,
                        df_5m_naive,
                        now_ny,
                        ordinals,
                    )
                    serialized = _serialize_psq_matrix(raw_matrix)
                    if serialized:
                        psq_matrix_serialized = serialized
                        d_entry = serialized.get("D") or {}
                        if "momentum_color" not in psq_res and d_entry.get(
                            "momentum_color"
                        ):
                            d_mc = d_entry["momentum_color"]
                            psq_res["momentum_color"] = d_mc
                            if d_mc == "LightBlue":
                                psq_res["is_sqz_expanding"] = True
                            elif d_mc == "DarkBlue":
                                psq_res["is_sqz_expanding"] = False
            except Exception as mtf_err:
                logger.debug(f"[{sym}] Slow path PSQ matrix 計算失敗: {mtf_err}")

        # 重複利用 df_hist 計算 Volume Profile (HVN/LVN)
        from market_analysis.volume_profile import calculate_volume_profile_from_df

        vp_data = (
            calculate_volume_profile_from_df(df_hist, days=20, is_hourly=False)
            if df_hist is not None
            else None
        )

        # 讀取 Volume-POC：取已計算之 vp_data.hvn 或 volume_poc_{sym} 快取
        from database.cache import get_kv_cache_session_fresh

        up = sym.upper()
        vpoc_fresh = (vp_data or {}).get("hvn")
        # 備援值套用與 get_cached_volume_poc 相同的交易日有效性，逾期視為缺值
        vpoc_cached = (
            None
            if vpoc_fresh
            else await asyncio.to_thread(get_kv_cache_session_fresh, f"volume_poc_{up}")
        )
        vpoc_val = vpoc_fresh or vpoc_cached
        volume_poc = float(vpoc_val) if vpoc_val is not None else 0.0

        # 計算 20 日均量與當前 K 棒成交量
        vol_data = {"current_volume": 0.0, "avg_volume_20": 0.0}
        if df_hist is not None and not df_hist.empty and "Volume" in df_hist.columns:
            try:
                vol_data["current_volume"] = float(df_hist["Volume"].iloc[-1])
                if len(df_hist) >= 20:
                    vol_data["avg_volume_20"] = float(df_hist["Volume"].tail(20).mean())
                else:
                    vol_data["avg_volume_20"] = float(df_hist["Volume"].mean())
            except Exception:
                pass

        gex_rth_snapshot_ok_slow: Optional[bool] = (
            (
                isinstance(gex_data, dict)
                and bool(gex_data.get("_rth_locked"))
                and not bool(gex_data.get("_is_stale_cache"))
            )
            if not is_rth
            else None
        )

        # 與快速路徑同一定義。
        gex_missing_slow = not isinstance(gex_data, dict) or _is_gex_missing(
            gex_data.get("put_wall"),
            gex_data.get("call_wall"),
            gex_data.get("net_gex"),
            gex_data.get("gex_profile"),
        )

        # 與快速路徑同一豁免條件。底層快取讀取函式遇 DB 錯誤會自行吞掉並回傳空值，
        # 此時視同沒有已存證據（仍可能豁免）；下方 try 只攔其餘非預期例外。
        no_options_exempt = False
        if (
            gex_missing_slow
            and market_data_service.is_confirmed_no_options(sym) is True
        ):
            try:
                kv, market_cache_row, _ = await asyncio.to_thread(
                    _load_symbol_caches, sym, today_ny.strftime("%Y-%m-%d")
                )
                no_options_exempt = not uoa_data and not _has_option_evidence(
                    sym, kv, market_cache_row, mp_data
                )
            except Exception as ev_err:
                logger.warning(f"[{sym}] 讀取期權存在證據失敗: {ev_err}")
        if no_options_exempt:
            gex_missing_slow = False
            gex_rth_snapshot_ok_slow = None

        result = {
            "symbol": sym,
            "quote": quote,
            "iv_metrics": mock_iv,
            "dte_er": dte_er,
            "earnings_tte_hours": earnings_tte_hours,
            "expected_move_context": em_context,
            "skew": skew_val,
            "skew_percentile": skew_percentile,
            "skew_percentile_source": skew_percentile_source,
            "volume_pcr": volume_pcr,
            "oi_pcr": oi_pcr,
            "positive_gex_below": pos_gex_below,
            "overhead_neg_gex_swamp": overhead_neg_swamp,
            "put_wall_gex": pw_gex,
            "max_pain": mp_data,
            "uoa": uoa_data,
            "uoa_age_seconds": 0.0,
            "uoa_fetch_failed": not uoa_fetched and not no_options_exempt,
            "uoa_unpolled": False,
            "gex_missing": gex_missing_slow,
            "is_rth": is_rth,
            "session_vwap": session_vwap,
            "sto_tracking_enabled": sto_tracking_enabled,
            "sto_cap_records": sto_cap_records,
            "sto_cap_records_ok": sto_cap_records_ok,
            "gex_rth_snapshot_ok": gex_rth_snapshot_ok_slow,
            "previous_call_wall": prev_call_wall_val,
            "previous_put_wall": prev_put_wall_val,
            "gex_profile_data": {
                "put_wall": gex_data.get("put_wall")
                if isinstance(gex_data, dict)
                else 0.0,
                "call_wall": gex_data.get("call_wall")
                if isinstance(gex_data, dict)
                else 0.0,
                "previous_call_wall": prev_call_wall_val,
                "previous_put_wall": prev_put_wall_val,
                "net_gex": gex_data.get("net_gex")
                if isinstance(gex_data, dict)
                else 0.0,
                "gex_profile": gex_prof,
                "put_wall_gex": pw_gex,
                "positive_gex_below": pos_gex_below,
                "overhead_neg_gex_swamp": overhead_neg_swamp,
                "gamma_flip": gamma_flip,
                "adv_dollar_20d": (
                    vol_data["avg_volume_20"] * price
                    if vol_data.get("avg_volume_20", 0.0) > 0 and price > 0
                    else None
                ),
                "net_gex_dte_le2": gex_data.get("net_gex_dte_le2")
                if isinstance(gex_data, dict)
                else None,
                "net_gex_dte_gt2": gex_data.get("net_gex_dte_gt2")
                if isinstance(gex_data, dict)
                else None,
                "_is_stale_cache": bool(gex_data.get("_is_stale_cache", False))
                if isinstance(gex_data, dict) and not no_options_exempt
                else False,
            },
            "gex_metrics": {
                "put_wall": gex_data.get("put_wall")
                if isinstance(gex_data, dict)
                else 0.0,
                "call_wall": gex_data.get("call_wall")
                if isinstance(gex_data, dict)
                else 0.0,
                "previous_call_wall": prev_call_wall_val,
                "previous_put_wall": prev_put_wall_val,
                "net_gex": gex_data.get("net_gex")
                if isinstance(gex_data, dict)
                else 0.0,
                "put_wall_gex": pw_gex,
                "gamma_flip": gamma_flip,
                "_is_stale_cache": bool(gex_data.get("_is_stale_cache", False))
                if isinstance(gex_data, dict) and not no_options_exempt
                else False,
            },
            "psq_result": psq_res,
            "psq_matrix": psq_matrix_serialized,
            "volume_poc": volume_poc,
            "dp_poc": volume_poc,
            "ma20": ma20_val,
            "atr_14": atr_14,
            "atr_15m": atr_15m,
            "vp_data": vp_data or {},
            "vol_data": vol_data,
        }

        # Save to kv_cache
        from database.cache import save_kv_cache, get_kv_cache_with_age

        # 抓取失敗時不寫入，保留舊快照與其 updated_at。
        real_uoa_age: float | None = result["uoa_age_seconds"]
        if uoa_fetched:
            await save_kv_cache(f"uoa_{sym.upper()}", uoa_data or [])
            # 讀回剛寫入的 updated_at，必須是即時查詢（不可用前面的快照）。
            _, real_uoa_age = await asyncio.to_thread(
                get_kv_cache_with_age, f"uoa_{sym.upper()}"
            )
            result["uoa_age_seconds"] = real_uoa_age
        else:
            # 抓取失敗：沿用舊快照並帶真實年齡，不可回報年齡 0；本路徑只讀不寫。
            stale_uoa, stale_age = await asyncio.to_thread(
                get_kv_cache_with_age, f"uoa_{sym.upper()}"
            )
            real_uoa_age = None
            if isinstance(stale_uoa, list) and stale_age is not None:
                real_uoa_age = stale_age
                # 過期成交不可餵給決策端（is_uoa_sweep），只保留年齡供面板標示。
                if stale_age <= UOA_MAX_AGE_SECONDS:
                    result["uoa"] = list(stale_uoa)
            result["uoa_age_seconds"] = None if no_options_exempt else real_uoa_age

        # 只在 POC 為本次新計算（vp_data.hvn）時寫入；備援值若存回會刷新自己的
        # updated_at，使交易日有效性永遠不會到期。
        if vpoc_fresh and float(vpoc_fresh) > 0:
            await save_kv_cache(f"volume_poc_{sym.upper()}", float(vpoc_fresh))

        mom_val = None
        if isinstance(psq_res, dict):
            mom_val = psq_res.get("momentum_value")
            if mom_val is None:
                mom_val = psq_res.get("momentum")

        is_mom_positive = False
        sqz_mom_val = 0.0
        if mom_val is not None and not isinstance(mom_val, bool):
            try:
                parsed_mom = float(mom_val)
                if math.isfinite(parsed_mom):
                    sqz_mom_val = parsed_mom
                    is_mom_positive = parsed_mom > 0
            except (TypeError, ValueError):
                pass

        is_sqz_exp_val: Optional[bool] = (
            psq_res.get("is_sqz_expanding")
            if isinstance(psq_res, dict)
            and isinstance(psq_res.get("is_sqz_expanding"), bool)
            else None
        )
        w_entry = (psq_matrix_serialized or {}).get("W") or {}
        d3_entry = (psq_matrix_serialized or {}).get("3D") or {}
        m15_entry = (psq_matrix_serialized or {}).get("15m") or {}
        has_overhead_swamp = (
            isinstance(overhead_neg_swamp, (tuple, list))
            and len(overhead_neg_swamp) > 0
            and float(overhead_neg_swamp[0] or 0.0) > 0.0
        )
        near_neg_pw = (
            p_wall_val > 0.0
            and price > 0.0
            and (price - p_wall_val) / price <= 0.02
            and pw_gex < 0.0
        )
        is_skew_exempt_val = is_long_gamma_sqz_callwall_exempt(
            gex_data.get("net_gex") if isinstance(gex_data, dict) else 0.0,
            sqz_mom_val if mom_val is not None else None,
            call_wall=c_wall_val if c_wall_val > 0 else None,
            previous_call_wall=prev_call_wall_val if prev_call_wall_val > 0 else None,
            is_sqz_expanding=is_sqz_exp_val,
            spot=price if price > 0 else None,
            gamma_flip=gamma_flip if gamma_flip > 0 else None,
            w_momentum=w_entry.get("momentum_value"),
            d3_momentum=d3_entry.get("momentum_value"),
            m15_momentum=m15_entry.get("momentum_value"),
            m15_color=m15_entry.get("momentum_color"),
            has_overhead_neg_swamp=has_overhead_swamp,
            near_neg_put_wall=near_neg_pw,
        )

        radar_terminal_payload: dict[str, Any] = {
            "put_wall_strike": gex_data.get("put_wall")
            if isinstance(gex_data, dict)
            else 0.0,
            "call_wall_strike": gex_data.get("call_wall")
            if isinstance(gex_data, dict)
            else 0.0,
            "previous_call_wall": prev_call_wall_val,
            "previous_put_wall": prev_put_wall_val,
            "net_gex": gex_data.get("net_gex") if isinstance(gex_data, dict) else 0.0,
            "put_wall_gex": pw_gex,
            "gamma_flip": gamma_flip,
            "positive_gex_below": pos_gex_below,
            "overhead_neg_gex_swamp": overhead_neg_swamp,
            "volume_pcr": volume_pcr,
            "oi_pcr": oi_pcr,
            "sto_strikes": physical_cap_strikes,
            "physical_cap_above_spot": physical_cap_above_spot,
            "mp_near": mp_data.get("max_pain") if isinstance(mp_data, dict) else 0.0,
            # 僅在到期日為真實日期時記錄；快取命中常回傳 "WEEKLY"，一律存 None。
            "mp_near_expiry": _parse_iso_date(
                mp_data.get("expiry") if isinstance(mp_data, dict) else None
            ),
            # skew_percentile 可能為 None（樣本不足/期權鏈抓取失敗）；
            # 分位缺失時這兩個極端旗標一律 False（fail-safe，不憑空觸發）；
            # LONG_GAMMA + SQZ 擴張 + CallWall 上移豁免者不設 is_divergence。
            "is_divergence": (not is_skew_exempt_val)
            and skew_percentile is not None
            and skew_percentile > SKEW_DIVERGENCE_HIGH_PERCENTILE
            and is_mom_positive,
            "is_skew_extreme": skew_percentile is not None
            and (
                skew_percentile > SKEW_DIVERGENCE_HIGH_PERCENTILE
                or skew_percentile < SKEW_DIVERGENCE_LOW_PERCENTILE
            ),
            "hvn_price": (vp_data or {}).get("hvn", 0.0),
            "lvn_price": (vp_data or {}).get("lvn", 0.0),
            "avg_vol_20d": vol_data.get("avg_volume_20", 0.0),
            "skew": skew_val,
            "skew_percentile": skew_percentile,
            "ma20": ma20_val,
            "atr_14": atr_14,
            "atr_15m": atr_15m,
            "iv_rank": iv_rank_val,
            "term_structure_ratio": iv_m.term_structure_ratio if iv_m else None,
            "iv_term_structure_status": iv_m.iv_term_structure_status if iv_m else None,
            "squeeze_momentum": sqz_mom_val,
            "is_squeezing": psq_res.get("is_squeezing", False),
            "squeeze_direction": psq_res.get("signal_direction", "⚪"),
            "dte_er": dte_er,
            "earnings_tte_hours": earnings_tte_hours,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }
        if uoa_fetched:
            radar_terminal_payload["uoa"] = uoa_data
        if psq_res.get("momentum_color"):
            radar_terminal_payload["squeeze_momentum_color"] = psq_res["momentum_color"]
        if is_sqz_exp_val is not None:
            radar_terminal_payload["is_sqz_expanding"] = is_sqz_exp_val
        if psq_matrix_serialized:
            radar_terminal_payload["psq_matrix"] = psq_matrix_serialized
            await save_kv_cache(f"psq_matrix_{sym.upper()}", psq_matrix_serialized)

        await save_kv_cache(f"radar_terminal_{sym.upper()}", radar_terminal_payload)

        _mp_updated_str = (
            mp_data.get("updated_at") if isinstance(mp_data, dict) else None
        )
        _mp_age_s: float | None = None
        if _mp_updated_str:
            try:
                _mp_age_s = (
                    datetime.now(timezone.utc)
                    - datetime.strptime(_mp_updated_str, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=timezone.utc
                    )
                ).total_seconds()
            except Exception:
                pass
        _ages_s: list[float] = [a for a in [_mp_age_s, real_uoa_age] if a is not None]
        # 只有降級備援的 GEX 帶有真實資料時間 `_data_ts`；其餘年齡不明
        _gex_data_ts = (
            _positive_number(gex_data.get("_data_ts"))
            if isinstance(gex_data, dict)
            else None
        )
        result["_freshness"] = {
            "mp_age_seconds": _mp_age_s,
            "uoa_age_seconds": real_uoa_age,
            "gex_age_seconds": time.time() - _gex_data_ts
            if _gex_data_ts is not None
            else None,
            "oldest_age_seconds": max(_ages_s) if _ages_s else None,
            "is_any_stale": bool(mp_data.get("is_stale", False))
            if isinstance(mp_data, dict)
            else False,
        }

        return result
