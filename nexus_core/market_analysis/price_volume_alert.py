"""個股 15 分鐘價量突破警報 — 分析引擎。

核心職責：取得某標的最近一根「已收盤」的 15 分鐘實體 K 線，並計算其相對
20 根均量的放量倍數。與使用者的目標價/方向門檻比對邏輯刻意分離
(`evaluate_watch_trigger`)，因為同一標的可能被多位使用者監測，K 棒資料
只需抓取一次即可供所有使用者共用比對。

注意：不可沿用已退役的原右側條件一 (`market_analysis/dynamic_rollover/opportunity_cost.py`，2026-10 刪除) 的作法直接取用 `df_15m.iloc[-1]` —— 在盤中查詢時，
yfinance 回傳的最後一根 K 棒通常仍在成型中 (尚未收盤)，必須以「起始時間 +
15 分鐘 <= 現在」排除尚未收盤的最後一根。
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd

import config
import market_time
from database.price_volume_watch import WatchDirection
from services import market_data_service

logger = logging.getLogger(__name__)

_VOLUME_LOOKBACK_BARS: int = 20  # 放量基準所需回看根數（不含確認根）
_HISTORY_PERIOD: str = "5d"  # 遠低於 Yahoo Finance 對 15m 週期約 60 天的保留上限
_HISTORY_INTERVAL: str = "15m"


@dataclass
class Confirmed15mBar:
    """某標的最近一根已收盤的 15 分鐘 K 棒與其相對均量。"""

    symbol: str
    bar_time: datetime
    close: float
    volume: float
    avg_volume: float  # 前 _VOLUME_LOOKBACK_BARS 根（不含本根）均量
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    # 前幾個交易日「同一時段」K 棒的均量（日內 U 型量能季節性基準）；樣本不足為 None。
    tod_avg_volume: Optional[float] = None
    tod_sample_count: int = 0
    # 同時段中位數（抗離群；僅供 /x 呈現，排程推播仍用 tod_avg_volume）。
    tod_median_volume: Optional[float] = None


# 同時段均量至少需要的前日樣本數；5d 週期最多 4 個。
_TOD_MIN_SAMPLES: int = 3


def compute_time_of_day_volume_stats(
    df_confirmed: pd.DataFrame,
) -> tuple[Optional[float], Optional[float], int]:
    """最後一根 K 棒在前幾個交易日同一時段的 (均量, 中位數, 樣本數)。

    20 根滾動均量跨越日內 U 型量能曲線：開盤 09:30 與收盤 15:45 這兩根本來就含
    競價量，對前 20 根（多為午盤）必然「放量」。以同一時段的前日量能作基準，才能
    分辨真正的異常放量與時段季節性。樣本不足 `_TOD_MIN_SAMPLES` 回傳 (None, None, n)；
    均量／中位數不為正時各自為 None。
    """
    try:
        last_ts = df_confirmed.index[-1]
        slot = last_ts.time()
        prior = df_confirmed.iloc[:-1]
        mask = [
            (ts.time() == slot and ts.date() < last_ts.date()) for ts in prior.index
        ]
        same_slot = prior.loc[mask, "Volume"].dropna()
        n = int(len(same_slot))
        if n < _TOD_MIN_SAMPLES:
            return None, None, n
        avg = float(same_slot.mean())
        med = float(same_slot.median())
        return (avg if avg > 0 else None), (med if med > 0 else None), n
    except Exception as e:
        logger.warning(f"同時段量能統計計算失敗: {e}")
        return None, None, 0


def compute_time_of_day_avg_volume(
    df_confirmed: pd.DataFrame,
) -> tuple[Optional[float], int]:
    """同時段前日均量與樣本數（`compute_time_of_day_volume_stats` 的薄包裝）。"""
    avg, _, n = compute_time_of_day_volume_stats(df_confirmed)
    return avg, n


def compute_time_of_day_median_volume(
    df_confirmed: pd.DataFrame,
) -> tuple[Optional[float], int]:
    """同上，但回傳中位數（抗單日離群量）。"""
    _, med, n = compute_time_of_day_volume_stats(df_confirmed)
    return med, n


def trim_to_confirmed_15m_bars(
    df_15m: Optional[pd.DataFrame],
) -> Optional[pd.DataFrame]:
    """將 15m K 線 DataFrame 截斷至「最近一根已收盤 K 棒」為止。

    yfinance 的 15m K 棒索引代表該根的**起始時間**；盤中抓取時最後一根通常
    仍在成型中。任何以 `df.iloc[-1]` 直接取用最後一根的日內邏輯，都會拿到
    尚未收盤的即時價格與**只累積了一部分**的成交量——後者對「縮量」類判定
    尤其危險：一根剛成型的 K 棒必然「縮量」，會讓該類子條件在每根 K 棒的
    前段時間恆為真。

    本函式是 `get_confirmed_15m_bar` 與 `market_analysis/dynamic_rollover/`
    左側進場鐵律、Regime 分類器共用的**單一截斷定義**，避免各處重複實作。

    回傳截斷後的 DataFrame；若截斷後不足 `_VOLUME_LOOKBACK_BARS + 1` 根
    (無法計算均量基準) 則回傳 None。
    """
    if df_15m is None or df_15m.empty:
        return None

    last_idx_raw = df_15m.index[-1]
    if not hasattr(last_idx_raw, "to_pydatetime"):
        # 生產環境的 get_history_df 一律回傳 DatetimeIndex；索引非日期型別代表
        # 無從判定 K 棒是否已收盤，一律 fail-safe 視為資料不可用，而非退回
        # 「假設已收盤」——後者會讓成型中的 K 棒重新溜進判定。
        logger.warning("15m K 線索引非日期型別，無法判定收盤狀態，視為資料不可用")
        return None

    now_ny = datetime.now(market_time.ny_tz).replace(tzinfo=None)
    last_idx = last_idx_raw.to_pydatetime()
    # 只有起始時間 + 15 分鐘已經過去，才代表這根 K 棒真正收盤。
    is_last_bar_closed = (last_idx + timedelta(minutes=15)) <= now_ny
    confirmed_pos = len(df_15m) - 1 if is_last_bar_closed else len(df_15m) - 2

    if confirmed_pos - _VOLUME_LOOKBACK_BARS < 0:
        return None

    return df_15m.iloc[: confirmed_pos + 1]


def get_confirmed_15m_bar_from_stream(symbol: str) -> Optional[Confirmed15mBar]:
    """由 Alpaca 串流取得最近一根已收盤的 15 分 K（IEX 成交量）；條件不足回傳 None。

    只有當該時窗全程資料完整、且前面有 `_VOLUME_LOOKBACK_BARS` 根連續 15 分 K 時
    才回傳（見 `services/alpaca_stream_service.py` 的 coverage 不變式）。
    `bar_time` 轉為 tz-naive 美東時間，與 yfinance 路徑的語意一致。
    """
    try:
        from services.alpaca_stream_service import get_stream_service

        service = get_stream_service()
        if service is None:
            return None
        result = service.get_confirmed_15m_bar(symbol, _VOLUME_LOOKBACK_BARS)
    except Exception as e:
        logger.warning(f"[{symbol}] Alpaca 串流 15m K 棒取得失敗: {e}")
        return None
    if result is None:
        return None
    bar, avg_volume = result
    return Confirmed15mBar(
        symbol=symbol,
        bar_time=bar.start.astimezone(market_time.ny_tz).replace(tzinfo=None),
        close=bar.close,
        volume=bar.volume,
        avg_volume=avg_volume,
        open=bar.open,
        high=bar.high,
        low=bar.low,
    )


def _is_large_cap_stream_symbol(symbol: str) -> bool:
    from services.alpaca_stream_service import to_stream_symbol

    return to_stream_symbol(symbol) in config.ALPACA_LARGE_CAP_SYMBOLS


async def get_confirmed_15m_bar(
    symbol: str, *, include_extended: bool = False
) -> Optional[Confirmed15mBar]:
    """回傳某標的最近一根已收盤的 15 分鐘 K 棒（資料來源分派）。

    IEX 成交量只佔全市場 2~3%，對中小型股的放量倍數雜訊極大，會直接改變警報
    觸發行為，因此：
      * `include_extended=True`（23/5 延長／夜盤時段）：Alpaca IEX 串流僅涵蓋
        常規盤，直接跳過串流並改以 yfinance `prepost=True` 抓取延長時段 K 棒。
      * `ALPACA_PV_ALERT_LIVE=false`（預設，影子模式）：一律以 yfinance 判定；
        串流也有結果時只記錄兩者差異，供上線前比對。
      * `ALPACA_PV_ALERT_LIVE=true`：只有大型股白名單改用串流結果，其餘照舊。
    串流沒有結果時一律退回 yfinance。
    """
    if include_extended:
        return await _get_confirmed_15m_bar_yfinance(symbol, include_extended=True)

    stream_bar = get_confirmed_15m_bar_from_stream(symbol)
    if (
        stream_bar is not None
        and config.ALPACA_PV_ALERT_LIVE
        and _is_large_cap_stream_symbol(symbol)
    ):
        return stream_bar

    yf_bar = await _get_confirmed_15m_bar_yfinance(symbol)
    if stream_bar is not None and yf_bar is not None:
        _log_stream_shadow_diff(stream_bar, yf_bar)
    return yf_bar


def _log_stream_shadow_diff(
    stream_bar: Confirmed15mBar, yf_bar: Confirmed15mBar
) -> None:
    def _ratio(b: Confirmed15mBar) -> float:
        return b.volume / b.avg_volume if b.avg_volume > 0 else 0.0

    logger.info(
        f"📊 [價量影子比對] {yf_bar.symbol} "
        f"yf=({yf_bar.bar_time:%m-%d %H:%M} C={yf_bar.close:.2f} x{_ratio(yf_bar):.2f}) "
        f"stream=({stream_bar.bar_time:%m-%d %H:%M} C={stream_bar.close:.2f} "
        f"x{_ratio(stream_bar):.2f})"
    )


async def _get_confirmed_15m_bar_yfinance(
    symbol: str, *, include_extended: bool = False
) -> Optional[Confirmed15mBar]:
    """抓取並回傳某標的最近一根已收盤的 15 分鐘 K 棒資料（yfinance）。

    傳入 `force_refresh=True` 以表達「需要 bar 級新鮮度」；背景路徑的 intraday
    `force_refresh` 實際由 `get_history_df` 的 bar 對齊快取承接（到期 = 下一根
    15m 收盤 + 60 秒，同輪多模組共用同一份），互動路徑才真的強刷。已收盤判斷
    仍由 `trim_to_confirmed_15m_bars` 負責，不依賴快取。
    `include_extended=True` 時傳入 `prepost=True` 抓取延長／夜盤 K 棒；預設
    `False` 時維持既有呼叫簽名，不額外傳遞 `prepost` 參數。
    """
    try:
        if include_extended:
            df_15m = await market_data_service.get_history_df(
                symbol,
                period=_HISTORY_PERIOD,
                interval=_HISTORY_INTERVAL,
                force_refresh=True,
                prepost=True,
            )
        else:
            df_15m = await market_data_service.get_history_df(
                symbol,
                period=_HISTORY_PERIOD,
                interval=_HISTORY_INTERVAL,
                force_refresh=True,
            )
    except Exception as e:
        logger.warning(f"[{symbol}] 15m K 線抓取失敗: {e}")
        return None

    df_confirmed = trim_to_confirmed_15m_bars(df_15m)
    if df_confirmed is None:
        return None

    confirmed_pos = len(df_confirmed) - 1
    confirmed_bar = df_confirmed.iloc[confirmed_pos]
    lookback = df_confirmed.iloc[confirmed_pos - _VOLUME_LOOKBACK_BARS : confirmed_pos]
    avg_volume = float(lookback["Volume"].mean())

    open_val = (
        float(confirmed_bar["Open"])
        if "Open" in confirmed_bar and pd.notna(confirmed_bar["Open"])
        else None
    )
    high_val = (
        float(confirmed_bar["High"])
        if "High" in confirmed_bar and pd.notna(confirmed_bar["High"])
        else None
    )
    low_val = (
        float(confirmed_bar["Low"])
        if "Low" in confirmed_bar and pd.notna(confirmed_bar["Low"])
        else None
    )

    tod_avg_volume, tod_median_volume, tod_samples = compute_time_of_day_volume_stats(
        df_confirmed
    )

    return Confirmed15mBar(
        symbol=symbol,
        bar_time=df_confirmed.index[confirmed_pos].to_pydatetime(),
        close=float(confirmed_bar["Close"]),
        volume=float(confirmed_bar["Volume"]),
        avg_volume=avg_volume,
        open=open_val,
        high=high_val,
        low=low_val,
        tod_avg_volume=tod_avg_volume,
        tod_sample_count=tod_samples,
        tod_median_volume=tod_median_volume,
    )


def volume_base(bar: Confirmed15mBar) -> tuple[float, str]:
    """放量比較基準：優先同時段（前日同一時段）均量，缺失時退回 20 根均量。

    為什麼：開盤 09:30 與收盤 15:45 兩根含競價量，對前 20 根必然放量；
    同時段基準才能分辨真正的異常放量。回傳 (基準量, 標籤)。
    """
    # 防禦式讀取：部分呼叫端（測試替身）傳入的物件可能沒有 tod_avg_volume 欄位
    tod = getattr(bar, "tod_avg_volume", None)
    if tod is not None and tod > 0:
        return tod, "同時段"
    return bar.avg_volume, "20 根"


def evaluate_watch_trigger(
    bar: Confirmed15mBar,
    target_price: float,
    direction: WatchDirection,
    volume_multiplier: float,
) -> bool:
    """判斷已收盤 K 棒是否同時滿足目標價方向條件與放量條件。"""
    if direction == WatchDirection.ABOVE:
        price_ok = bar.close >= target_price
    else:
        price_ok = bar.close <= target_price

    if volume_multiplier <= 0:
        volume_ok = True
    else:
        base, _label = volume_base(bar)
        volume_ok = base > 0 and bar.volume >= base * volume_multiplier
    return price_ok and volume_ok


__all__: list[str] = [
    "Confirmed15mBar",
    "get_confirmed_15m_bar",
    "evaluate_watch_trigger",
    "volume_base",
]
