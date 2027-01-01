"""多時間框架 PowerSqueeze 矩陣（W／3D／D／65m／15m／5m）。

規格見 `docs/strategies/10_multi_timeframe_squeeze_entry.md` §2.1。

資料來源只有三次抓取：日線（W／3D／D 由此重採樣）、15m、5m（65m 由 5m 重採樣）。
所有判定**只用已收盤 K 棒**——盤中最後一根仍在跳動，擠壓與動能會隨 tick 抖動；
盤中那一根另算一份「未確認預覽」只供顯示，不參與任何規則。

`get_history_df` 回傳 tz-naive US/Eastern 索引（見 AGENTS.md §3），本模組全程沿用。
"""

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from market_analysis.psq_engine import PSQResult, analyze_psq
from services.bounded_cache import BoundedCache
from services.market_data_service.caches import _BAR_SETTLE_GRACE_SECONDS

logger = logging.getLogger(__name__)

TIMEFRAMES: Tuple[str, ...] = ("W", "3D", "D", "65m", "15m", "5m")
HIGHER_TIMEFRAMES: Tuple[str, ...] = ("W", "3D", "D")
INTRADAY_TRIGGER_TIMEFRAMES: Tuple[str, ...] = ("15m", "5m")

# 盤中 T1 觸發回看根數：深度掃描每 30 分鐘（:10/:40 ET）才評估一次，只看最後
# 一根已收盤 K 棒會漏掉兩次評估之間的觸發。因此盤中窗口須涵蓋 ≥ 30 分鐘：
# 5m = 6 根、15m = 2 根。Green Dot（解除後 N 根內仍有效）與 Turbo（翻回淺藍後
# N 根內仍有效）各自設定；未列出的時間框架一律為 1（只認當根）。
GREEN_DOT_LOOKBACK: Dict[str, int] = {
    "W": 2,
    "3D": 3,
    "D": 3,
    "65m": 3,
    "15m": 3,
    "5m": 6,
}
TURBO_LOOKBACK: Dict[str, int] = {"15m": 2, "5m": 6}

# 3D K 棒比照 TradingView 的 Bar alignment：只計交易日，從每年第一個交易日
# 起算、每年重新計數，因此年底最後一根可能不足 3 天。分組邊界每天不變（若以
# 資料視窗起點分組，每多一天整串 3D K 棒都會位移）。

_DAILY_PERIOD = "2y"  # W 需 ≥ 40 根已收盤週線（PSQ length × 2）
_INTRADAY_15M_PERIOD = "5d"  # 與 atr_utils.fetch_atr_15m 同 key，可共乘快取
_INTRADAY_5M_PERIOD = "1mo"  # 65m 需 ≥ 40 根 ≈ 7 個交易日的 5m

# 缺列原因（僅供 /x 顯示，不參與任何規則）
MISSING_FETCH_FAILED = "抓取失敗"
_MIN_CONFIRMED_BARS = 40  # 與 `analyze_psq` 的 length × 2 對齊
_EMPTY_FRAME_RETRY_DELAY_SECONDS = 1.5
_EMPTY_FRAME_THROTTLE_SECONDS = 1800.0
# (symbol, 缺漏來源) → 節流到期的 monotonic 時間；期間內不重試、不重複 WARNING
_empty_frame_throttle = BoundedCache(max_size=1000)
# symbol → 冷卻期 WARNING 抑制到期的 monotonic 時間；只管日誌，不影響重試
_cooldown_warn_throttle = BoundedCache(max_size=1000)


@dataclass(frozen=True)
class TimeframeState:
    """單一時間框架、最後一根已收盤 K 棒的擠壓狀態。"""

    timeframe: str
    squeeze_level: str  # High／Mid／Normal／Release
    is_squeezing: bool
    momentum_value: float
    momentum_color: str  # LightBlue／DarkBlue／Red／Golden／Neutral
    green_dot: bool
    green_dot_bars_ago: Optional[int]
    turbo: bool
    squeeze_range_low: Optional[float]
    sma_20: float
    last_close: float
    bar_ts: str
    # 盤中未收盤那一根的預覽（僅顯示用；無未收盤 K 棒時為 None）
    preview_squeeze_level: Optional[str] = None
    preview_momentum_color: Optional[str] = None


PsqMatrix = Dict[str, TimeframeState]


class AnnotatedPsqMatrix(Dict[str, TimeframeState]):
    """附帶缺列原因的 PSQ 矩陣；當一般 dict 使用時行為不變。"""

    def __init__(self, states: PsqMatrix, missing_reasons: Dict[str, str]) -> None:
        super().__init__(states)
        self.missing_reasons: Dict[str, str] = missing_reasons


# ---------------------------------------------------------------------------
# 重採樣與已收盤截斷（純函式，可單元測試）
# ---------------------------------------------------------------------------
_OHLCV_AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}


def _agg(df: pd.DataFrame, key: pd.Series) -> pd.DataFrame:
    cols = {c: f for c, f in _OHLCV_AGG.items() if c in df.columns}
    if "Volume" in df.columns:
        cols["Volume"] = "sum"
    out = df.groupby(key, sort=True).agg(cols)
    return out.dropna(subset=["Close"])


def split_daily_confirmed(
    df_daily: pd.DataFrame, today: date
) -> Tuple[pd.DataFrame, bool]:
    """回傳 (已收盤日線, 是否有今日未確認 K 棒)。

    今日那一根一律視為未確認：盤中仍在成型；收盤後 `get_history_df` 的日線
    快取在盤中抓到者封頂於收盤後 60 秒（不跨過收盤）；收盤後 30 分內再抓則快取 5 分鐘，之後到次日 08:30 ET，這些窗口內仍可能含尚未定案的盤中快照。代價是收盤後到隔日之間 D 判定落後一根，
    這是刻意的保守取捨。
    """
    if df_daily.empty:
        return df_daily, False
    is_today = [ts.date() == today for ts in df_daily.index]
    keep = [not t for t in is_today]
    return df_daily.loc[keep], any(is_today)


def resample_weekly(df_daily: pd.DataFrame, today: date) -> Tuple[pd.DataFrame, bool]:
    """日線 → 週線（週五為界）。回傳 (已收盤週線, 最後一週是否未完成)。

    `df_daily` 必須是含今日在內的完整日線；本週尚未結束（週五 >= 今日）的那一根
    視為未確認。
    """
    if df_daily.empty:
        return df_daily, False
    week_end = pd.Series(
        [
            (ts + pd.offsets.Week(weekday=4)).normalize()
            if ts.weekday() != 4
            else ts.normalize()
            for ts in df_daily.index
        ],
        index=df_daily.index,
    )
    weekly = _agg(df_daily, week_end)
    if weekly.empty:
        return weekly, False
    last_end = weekly.index[-1].date()
    live = last_end >= today
    return (weekly.iloc[:-1] if live else weekly), live


def three_day_group_keys(
    index: pd.Index, session_ordinal: Dict[date, int]
) -> pd.Series:
    """`session_ordinal` 為「當年第幾個交易日」（0 起算）；分組鍵 = 年 × 1000 +
    序號 // 3。找不到序號的日期回傳 -1（會被丟棄）。"""
    return pd.Series(
        [
            ts.year * 1000 + session_ordinal[ts.date()] // 3
            if ts.date() in session_ordinal
            else -1
            for ts in index
        ],
        index=index,
    )


def resample_three_day(
    df_daily: pd.DataFrame, session_ordinal: Dict[date, int], today: date
) -> Tuple[pd.DataFrame, bool]:
    """日線 → 3D 線。回傳 (已收盤 3D 線, 最後一組是否未完成)。

    最後一組若含今日，或當年尚未結束且未湊滿 3 個交易日，視為未確認；已結束
    年度的年底短組（不足 3 日）視為已完成，與 TradingView 一致。
    """
    if df_daily.empty:
        return df_daily, False
    keys = three_day_group_keys(df_daily.index, session_ordinal)
    valid = keys >= 0
    df = df_daily.loc[valid]
    keys = keys.loc[valid]
    if df.empty:
        return df, False
    grouped = _agg(df, keys)
    counts = keys.value_counts()
    last_key = int(keys.iloc[-1])
    last_dates = [ts.date() for ts in df.index[keys == last_key]]
    year_open = last_key // 1000 >= today.year
    live = today in last_dates or (int(counts.get(last_key, 0)) < 3 and year_open)
    out = grouped.iloc[:-1] if live else grouped
    # 以每組最後一個交易日當作索引，方便顯示
    last_ts = df.groupby(keys).apply(lambda g: g.index[-1])
    out.index = pd.DatetimeIndex([last_ts[k] for k in out.index])
    return out, live


def resample_65m(df_5m: pd.DataFrame) -> pd.DataFrame:
    """5m → 65m：每個交易日自 09:30 起每 65 分鐘一根（一天恰好 6 根）。

    只取常規交易時段 09:30–16:00；索引為每根的起始時間。
    """
    if df_5m.empty:
        return df_5m
    idx = df_5m.index
    minutes = pd.Series(
        [(ts.hour * 60 + ts.minute) - (9 * 60 + 30) for ts in idx], index=idx
    )
    rth = (minutes >= 0) & (minutes < 390)
    df = df_5m.loc[rth]
    minutes = minutes.loc[rth]
    if df.empty:
        return df
    starts = pd.Series(
        [
            ts.normalize()
            + timedelta(hours=9, minutes=30)
            + timedelta(minutes=65 * (m // 65))
            for ts, m in zip(df.index, minutes)
        ],
        index=df.index,
    )
    out = _agg(df, starts)
    out.index = pd.DatetimeIndex(out.index)
    return out


def split_intraday_confirmed(
    df: pd.DataFrame, bar_minutes: int, now_ny: datetime
) -> Tuple[pd.DataFrame, bool]:
    """回傳 (已確認日內 K 棒, 最後一根是否未確認)；索引為 K 棒起始時間。

    K 棒收盤後還要再過 Yahoo 定案寬限（`_BAR_SETTLE_GRACE_SECONDS`）才算已確認：
    深度心跳的 :10/:40 剛好落在 5m 邊界（與 11:40 的 65m 邊界），剛收盤的那一根
    可能尚未定案，寬限內一律歸入「未確認預覽」。
    """
    if df.empty:
        return df, False
    settle = pd.Timedelta(minutes=bar_minutes, seconds=_BAR_SETTLE_GRACE_SECONDS)
    closed = df.index + settle <= pd.Timestamp(now_ny)
    return df.loc[closed], bool((~closed).any())


# ---------------------------------------------------------------------------
# PSQ 矩陣
# ---------------------------------------------------------------------------
def _to_state(
    tf: str, res: PSQResult, df: pd.DataFrame, preview: Optional[PSQResult]
) -> TimeframeState:
    return TimeframeState(
        timeframe=tf,
        squeeze_level=res.squeeze_level,
        is_squeezing=res.is_squeezing,
        momentum_value=res.momentum_value,
        momentum_color=res.momentum_color,
        green_dot=res.green_dot,
        green_dot_bars_ago=res.green_dot_bars_ago,
        turbo=res.turbo,
        squeeze_range_low=res.squeeze_range_low,
        sma_20=res.sma_20,
        last_close=float(df["Close"].iloc[-1]),
        bar_ts=str(df.index[-1]),
        preview_squeeze_level=preview.squeeze_level if preview else None,
        preview_momentum_color=preview.momentum_color if preview else None,
    )


def compute_state(
    tf: str, confirmed: pd.DataFrame, full: Optional[pd.DataFrame] = None
) -> Optional[TimeframeState]:
    """對已收盤 K 棒計算 PSQ；`full`（含未收盤那一根）只用來產生預覽。"""
    if confirmed is None or confirmed.empty:
        return None
    res = analyze_psq(
        confirmed,
        green_dot_lookback=GREEN_DOT_LOOKBACK.get(tf, 1),
        turbo_lookback=TURBO_LOOKBACK.get(tf, 1),
    )
    if res is None:
        return None
    preview = None
    if full is not None and len(full) > len(confirmed):
        preview = analyze_psq(full)
    return _to_state(tf, res, confirmed, preview)


def _is_empty(df: Optional[pd.DataFrame]) -> bool:
    return df is None or df.empty


def _is_empty_frame_throttled(symbol: str, missing: List[str]) -> bool:
    key = (symbol, tuple(missing))
    if key not in _empty_frame_throttle:
        return False
    if time.monotonic() < _empty_frame_throttle[key]:
        return True
    del _empty_frame_throttle[key]
    return False


def _clear_stale_empty_throttle(symbol: str, missing: List[str]) -> None:
    """資料恢復（缺漏組合改變）時移除舊節流紀錄。"""
    current = (symbol, tuple(missing))
    for key in list(_empty_frame_throttle):
        if key[0] == symbol and key != current:
            del _empty_frame_throttle[key]


def _log_cooldown_miss(symbol: str, missing: List[str]) -> None:
    """冷卻期缺資料：同一標的每個節流窗最多一次 WARNING，其餘記 DEBUG。"""
    message = (
        f"[{symbol}] 多時間框架 K 線抓取失敗（{'、'.join(missing)}）："
        "Yahoo 限流冷卻中，略過重試"
    )
    now = time.monotonic()
    if symbol in _cooldown_warn_throttle and now < _cooldown_warn_throttle[symbol]:
        logger.debug(message)
        return
    logger.warning(message)
    _cooldown_warn_throttle[symbol] = now + _EMPTY_FRAME_THROTTLE_SECONDS


def _build_matrix_detail(
    df_daily: Optional[pd.DataFrame],
    df_15m: Optional[pd.DataFrame],
    df_5m: Optional[pd.DataFrame],
    now_ny: datetime,
    session_ordinal: Dict[date, int],
) -> Tuple[PsqMatrix, Dict[str, str]]:
    """組裝六欄 PSQ 矩陣，並回傳缺席時間框架的原因（原因不明者不列）。"""
    matrix: PsqMatrix = {}
    reasons: Dict[str, str] = {}
    today = now_ny.date()

    def _add(
        tf: str, confirmed: pd.DataFrame, full: Optional[pd.DataFrame] = None
    ) -> None:
        st = compute_state(tf, confirmed, full)
        if st:
            matrix[tf] = st
        elif 0 < len(confirmed) < _MIN_CONFIRMED_BARS:
            if tf == "W":
                # 日線抓 2 年，週線不足通常代表上市時間短（也可能是資料缺漏）
                reasons[tf] = (
                    f"週線不足 {_MIN_CONFIRMED_BARS} 週"
                    f"（現 {len(confirmed)} 週，可能為新上市）"
                )
            else:
                reasons[tf] = f"K 棒不足 {len(confirmed)}/{_MIN_CONFIRMED_BARS}"

    if df_daily is not None and not df_daily.empty:
        d_conf, _ = split_daily_confirmed(df_daily, today)
        _add("D", d_conf, df_daily)

        w_conf, w_live = resample_weekly(df_daily, today)
        if w_live:
            w_full, _ = resample_weekly(df_daily, today + timedelta(days=7))
        else:
            w_full = None
        _add("W", w_conf, w_full)

        t_conf, _ = resample_three_day(df_daily, session_ordinal, today)
        _add("3D", t_conf)

    if df_5m is not None and not df_5m.empty:
        m65 = resample_65m(df_5m)
        m65_conf, _ = split_intraday_confirmed(m65, 65, now_ny)
        _add("65m", m65_conf, m65)
        m5_conf, _ = split_intraday_confirmed(df_5m, 5, now_ny)
        _add("5m", m5_conf, df_5m)

    if df_15m is not None and not df_15m.empty:
        m15_conf, _ = split_intraday_confirmed(df_15m, 15, now_ny)
        _add("15m", m15_conf, df_15m)

    for frame, tfs in (
        (df_daily, HIGHER_TIMEFRAMES),
        (df_5m, ("65m", "5m")),
        (df_15m, ("15m",)),
    ):
        if _is_empty(frame):
            reasons.update({tf: MISSING_FETCH_FAILED for tf in tfs})

    return matrix, reasons


def build_matrix(
    df_daily: Optional[pd.DataFrame],
    df_15m: Optional[pd.DataFrame],
    df_5m: Optional[pd.DataFrame],
    now_ny: datetime,
    session_ordinal: Dict[date, int],
) -> PsqMatrix:
    """由三份原始 K 線組裝六欄 PSQ 矩陣；資料不足的時間框架直接缺席。"""
    matrix, _ = _build_matrix_detail(df_daily, df_15m, df_5m, now_ny, session_ordinal)
    return matrix


def _session_ordinals(start: date, end: date) -> Dict[date, int]:
    """每個 NYSE 交易日是「當年第幾個交易日」（0 起算）。"""
    from market_time import nyse_calendar

    days = nyse_calendar.valid_days(start_date=date(start.year, 1, 1), end_date=end)
    out: Dict[date, int] = {}
    year, i = -1, 0
    for ts in days:
        d = ts.date()
        if d.year != year:
            year, i = d.year, 0
        out[d] = i
        i += 1
    return out


async def fetch_psq_matrix(
    symbol: str, now_ny: Optional[datetime] = None
) -> Tuple[PsqMatrix, Optional[pd.DataFrame]]:
    """抓取並組裝 PSQ 矩陣；回傳 (矩陣, 原始日線) 供壓力區偵測重用同一份日線。

    記憶體超過 85% 時回傳空矩陣（呼叫端視為資料不足、fail-closed）。
    抓到空資料的來源在 Yahoo 未冷卻時重抓一次；矩陣為 `AnnotatedPsqMatrix`。
    重抓後仍空的組合會節流 30 分鐘（不再重抓、不重複 WARNING）。
    冷卻中不重抓、不寫入上述節流紀錄（冷卻結束後仍會重試），也不清除既有紀錄；
    WARNING 每個標的每 30 分鐘最多一次，其餘記 DEBUG。
    """
    import asyncio

    import market_time
    from services.llm_service import is_memory_safe
    from services.market_data_service import get_history_df, is_yahoo_rate_limited

    if not is_memory_safe():
        logger.warning(f"[{symbol}] 記憶體過載，略過多時間框架擠壓計算")
        return {}, None

    if now_ny is None:
        now_ny = datetime.now(market_time.ny_tz).replace(tzinfo=None)

    requests: Dict[str, Dict[str, Any]] = {
        "1d": {"period": _DAILY_PERIOD, "interval": "1d"},
        # 15m／5m 的 force_refresh 在背景路徑由 bar 對齊快取承接（到期 = 下一根 bar
        # 收盤 + 60 秒），同輪多模組共用同一份；互動路徑才真的強刷。
        "15m": {
            "period": _INTRADAY_15M_PERIOD,
            "interval": "15m",
            "force_refresh": True,
        },
        "5m": {
            "period": _INTRADAY_5M_PERIOD,
            "interval": "5m",
            "force_refresh": True,
        },
    }

    async def _fetch(names: List[str]) -> Dict[str, pd.DataFrame]:
        results = await asyncio.gather(
            *(get_history_df(symbol, **requests[n]) for n in names)
        )
        return dict(zip(names, results))

    frames = await _fetch(list(requests))
    missing = [n for n in requests if _is_empty(frames[n])]
    skipped_for_cooldown = False
    if missing and not _is_empty_frame_throttled(symbol, missing):
        if is_yahoo_rate_limited():
            # 沒有實際重試，不能據此判定為持續缺資料
            skipped_for_cooldown = True
            _log_cooldown_miss(symbol, missing)
        else:
            await asyncio.sleep(_EMPTY_FRAME_RETRY_DELAY_SECONDS)
            frames.update(await _fetch(missing))
            missing = [n for n in missing if _is_empty(frames[n])]
            if missing and not _is_empty_frame_throttled(symbol, missing):
                logger.warning(
                    f"[{symbol}] 多時間框架 K 線抓取失敗"
                    f"（{'、'.join(missing)}）：重試一次後仍為空"
                )
                _empty_frame_throttle[(symbol, tuple(missing))] = (
                    time.monotonic() + _EMPTY_FRAME_THROTTLE_SECONDS
                )
    # 冷卻期缺漏組合可能只是暫時擴大，不可因此刪掉仍有效的節流紀錄
    if not skipped_for_cooldown:
        _clear_stale_empty_throttle(symbol, missing)
    df_daily, df_15m, df_5m = frames["1d"], frames["15m"], frames["5m"]

    ordinals: Dict[date, int] = {}
    if df_daily is not None and not df_daily.empty:
        try:
            ordinals = await asyncio.to_thread(
                _session_ordinals, df_daily.index[0].date(), now_ny.date()
            )
        except Exception as e:
            logger.warning(f"[{symbol}] NYSE 交易日序號計算失敗，略過 3D: {e}")

    matrix, reasons = await asyncio.to_thread(
        _build_matrix_detail, df_daily, df_15m, df_5m, now_ny, ordinals
    )
    return AnnotatedPsqMatrix(matrix, reasons), df_daily
