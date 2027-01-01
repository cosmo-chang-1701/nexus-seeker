"""推播引擎第一層時鐘輔助：ET 視窗、UTC+8 標籤、session 錨點、半日市判斷。

純函式模組：不做 I/O、不讀取系統時間，所有時間由呼叫端傳入。
規格中的 UTC+8 節點皆為固定 ET 時間（冬令 UTC+8 = ET+13，夏令 = ET+12）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")
TW_TZ = ZoneInfo("Asia/Taipei")


@dataclass(frozen=True)
class EtWindow:
    """ET 時間視窗，半開區間 [start, end)。"""

    start: time
    end: time
    label: str


OPEN_SPREAD_WINDOW_ET = EtWindow(time(9, 30), time(10, 0), "開盤價差期")
FIRST_ROUND_EXECUTION_WINDOW_ET = EtWindow(
    time(10, 0), time(10, 15), "首輪例行限價執行期"
)
MOMENTUM_GAP_WINDOW_ET = EtWindow(time(10, 15), time(11, 30), "動能缺口期")
# Long Call P1 新倉進場窗：落在動能缺口期內，靜默防火牆僅對該通道開例外
LONG_CALL_ENTRY_ET_WINDOW = EtWindow(time(10, 45), time(11, 15), "Long Call 進場窗")
CONFIRMATION_WINDOW_ET = EtWindow(time(11, 30), time(15, 20), "確認期")
TAIL_WINDOW_ET = EtWindow(time(15, 20), time(15, 40), "尾盤期")

SESSION_OPEN_ET = time(9, 30)
REGULAR_CLOSE_ET = time(16, 0)
TAIL_CORE_ET = time(15, 30)
PRE_EXECUTION_REMINDER_ET = time(9, 55)
EXECUTION_ET = time(10, 0)
POST_CLOSE_SCAN_ET = time(16, 15)

_TAIL_CORE_OFFSET = timedelta(minutes=30)
_POST_CLOSE_OFFSET = timedelta(minutes=15)
_TAIL_WINDOW_START_OFFSET = timedelta(minutes=40)
_TAIL_WINDOW_END_OFFSET = timedelta(minutes=20)
_NEXT_OPEN_WINDOW_HOURS = 8
_LOOKBACK_DAYS = 10


def to_et(dt: datetime) -> datetime:
    """將帶時區的 datetime 轉為 ET；naive datetime 一律拒絕。"""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime 必須帶時區（naive datetime 不被接受）")
    return dt.astimezone(ET_TZ)


def is_within(now: datetime, window: EtWindow) -> bool:
    """now（轉為 ET 後的時鐘時間）是否落在視窗 [start, end) 內。"""
    t = to_et(now).time()
    return window.start <= t < window.end


def is_half_day(session_close_et: Optional[time]) -> bool:
    """收盤早於 16:00 ET 即為半日市；未知收盤時間視為非半日。"""
    return session_close_et is not None and session_close_et < REGULAR_CLOSE_ET


def _shift(t: time, delta: timedelta) -> time:
    base = datetime.combine(date(2000, 1, 1), t) + delta
    return base.time()


def tail_core_time(session_close_et: Optional[time]) -> time:
    """尾盤核心時間：收盤前 30 分（常規日 15:30）。"""
    close = session_close_et if session_close_et is not None else REGULAR_CLOSE_ET
    return _shift(close, -_TAIL_CORE_OFFSET)


def post_close_scan_time(session_close_et: Optional[time]) -> time:
    """盤後掃描時間：收盤後 15 分（常規日 16:15）。"""
    close = session_close_et if session_close_et is not None else REGULAR_CLOSE_ET
    return _shift(close, _POST_CLOSE_OFFSET)


def is_us_dst(on_date: date) -> bool:
    """該日美東是否處於夏令時間（以正午判斷避開切換時刻）。"""
    noon = datetime.combine(on_date, time(12, 0), tzinfo=ET_TZ)
    dst = noon.dst()
    return dst is not None and dst != timedelta(0)


def format_utc8(dt: datetime) -> str:
    """格式化為 'YYYY-MM-DD HH:MM UTC+8'。"""
    return to_et(dt).astimezone(TW_TZ).strftime("%Y-%m-%d %H:%M") + " UTC+8"


def _et_clock_to_utc8(t: time, on_date: date) -> str:
    dt = datetime.combine(on_date, t, tzinfo=ET_TZ)
    return dt.astimezone(TW_TZ).strftime("%H:%M")


def utc8_window_label(window: EtWindow, on_date: date) -> str:
    """視窗的 UTC+8 標籤，例如 '00:30–04:20 UTC+8（冬令）'。"""
    season = "夏令" if is_us_dst(on_date) else "冬令"
    start = _et_clock_to_utc8(window.start, on_date)
    end = _et_clock_to_utc8(window.end, on_date)
    return f"{start}–{end} UTC+8（{season}）"


def session_anchor_date(now: datetime, is_trading_day: Callable[[date], bool]) -> date:
    """最近的有效交易日 d <= 今日：d < 今日，或今日且 now >= 09:30 ET。

    最多回溯 10 天；找不到則拋出 ValueError。
    """
    now_et = to_et(now)
    today = now_et.date()
    for back in range(_LOOKBACK_DAYS + 1):
        d = today - timedelta(days=back)
        if not is_trading_day(d):
            continue
        if d < today or now_et.time() >= SESSION_OPEN_ET:
            return d
    raise ValueError(f"回溯 {_LOOKBACK_DAYS} 天內找不到交易日")


def tail_confirm_window_for_date(
    trade_date: date, session_close_et: Optional[time] = None
) -> tuple[datetime, datetime]:
    """回傳該交易日尾盤確認視窗的 ET 起訖時間 [close - 40m, close - 20m)。

    常規日為 15:20–15:40 ET；半日市（如 13:00 收盤）為 12:20–12:40 ET。
    """
    close_t = session_close_et if session_close_et is not None else REGULAR_CLOSE_ET
    close_dt = datetime.combine(trade_date, close_t, tzinfo=ET_TZ)
    return (
        close_dt - _TAIL_WINDOW_START_OFFSET,
        close_dt - _TAIL_WINDOW_END_OFFSET,
    )


def tail_confirm_window_utc8_label(on_date: date) -> str:
    """尾盤確認視窗（15:20–15:40 ET）的 UTC+8 標籤（冬令 04:20–04:40／夏令 03:20–03:40）。"""
    return utc8_window_label(TAIL_WINDOW_ET, on_date)


def last_regular_session_before(
    event_time_utc: datetime, is_trading_day: Callable[[date], bool]
) -> Optional[date]:
    """回傳總經事件前最近一個尾盤視窗（15:40 ET）早於事件時間的正規交易日。

    僅當該事件落於下一交易日 09:30 ET 開盤前或開盤後 8 小時內時回傳該交易日；否則回傳 None。
    naive datetime 一律拒絕。
    """
    event_et = to_et(event_time_utc)
    event_date = event_et.date()

    session_date: Optional[date] = None
    for back in range(_LOOKBACK_DAYS + 1):
        d = event_date - timedelta(days=back)
        if not is_trading_day(d):
            continue
        _, tail_end_et = tail_confirm_window_for_date(d)
        if tail_end_et < event_et:
            session_date = d
            break

    if session_date is None:
        return None

    next_session: Optional[date] = None
    for ahead in range(1, _LOOKBACK_DAYS + 1):
        d = session_date + timedelta(days=ahead)
        if is_trading_day(d):
            next_session = d
            break

    if next_session is None:
        return None

    next_open_et = datetime.combine(next_session, SESSION_OPEN_ET, tzinfo=ET_TZ)
    if event_et <= next_open_et + timedelta(hours=_NEXT_OPEN_WINDOW_HOURS):
        return session_date
    return None
