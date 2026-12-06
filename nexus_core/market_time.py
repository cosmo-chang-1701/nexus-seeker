from typing import Any, Literal
import pandas_market_calendars as mcal
from datetime import date, datetime, time as dtime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo
import logging

logger = logging.getLogger(__name__)

ny_tz = ZoneInfo("America/New_York")
nyse_calendar = mcal.get_calendar("NYSE")


def get_next_market_target_time(
    reference: str = "open", offset_minutes: int = 0, skip_today: bool = False
) -> datetime | None:
    """獲取下一個市場的目標時間"""
    now = datetime.now(ny_tz)

    # 如果指定跳過今天，則從明天開始找
    start_search = now.date() + timedelta(days=1) if skip_today else now.date()
    end_date = now.date() + timedelta(days=14)
    schedule = nyse_calendar.schedule(start_date=start_search, end_date=end_date)

    if schedule.empty:
        return None

    for index, row in schedule.iterrows():
        if reference == "open":
            raw_target = row["market_open"].to_pydatetime()
        else:
            raw_target = row["market_close"].to_pydatetime()

        target_utc: datetime = raw_target
        # Ensure target_utc is timezone-aware (UTC)
        if target_utc.tzinfo is None:
            target_utc = target_utc.replace(tzinfo=timezone.utc)

        target_ny: datetime = target_utc.astimezone(ny_tz) + timedelta(
            minutes=offset_minutes
        )

        if target_ny > (now - timedelta(seconds=1)):
            logger.info(f"Next market {reference} target: {target_ny}")
            return target_ny

    return None


def get_sleep_seconds(target_time: datetime | None) -> float:
    """計算距離目標時間的剩餘秒數（以 UTC 基準計算，避免跨日光節約時間 DST 產生誤差）。"""
    if target_time is None:
        return 3600.0

    if target_time.tzinfo is None:
        target_time = target_time.replace(tzinfo=ny_tz)

    target_utc = target_time.astimezone(timezone.utc)
    now_utc = datetime.now(timezone.utc)
    sleep_secs = (target_utc - now_utc).total_seconds()
    return max(0.0, sleep_secs)


def is_market_open() -> Any:
    """
    判斷當下這一秒，美股是否正在常規交易時間內。
    (精準避開週末、國定假日，以及如感恩節前夕的提前收市)
    """
    # 1. 取得當下的美東時間
    now_ny = datetime.now(ny_tz)

    # 2. 查詢「今天」的紐交所行事曆
    schedule = nyse_calendar.schedule(start_date=now_ny.date(), end_date=now_ny.date())

    # 3. 如果回傳為空，代表今天是週末或國定假日休市
    if schedule.empty:
        return False

    # 4. 取得今天的確切開盤與收盤時間，並強制轉換為美東時區
    row = schedule.iloc[0]
    market_open = row["market_open"].tz_convert(ny_tz).to_pydatetime()
    market_close = row["market_close"].tz_convert(ny_tz).to_pydatetime()

    # 5. 判斷當下時間是否落在開盤與收盤之間
    return market_open <= now_ny <= market_close


# 收盤後評估窗：收盤後 15 分鐘內，最後一根常規盤 15m K 棒（15:45–16:00，半日市
# 12:45–13:00）才剛定案。價量監測 (:02) 與牆突破快速偵測 (:03) 各恰有一個時槽
# 落在窗內（16:02／16:03），再下一個時槽（:17／:18）已在窗外，所以收盤棒只會被
# 評估一次，且不會把盤後時段整個放行。
POST_CLOSE_EVAL_WINDOW_SECONDS: float = 15 * 60.0


def is_within_post_close_window(
    window_seconds: float = POST_CLOSE_EVAL_WINDOW_SECONDS,
    now: datetime | None = None,
) -> bool:
    """是否處於「NYSE 交易日收盤後 `window_seconds` 秒內」（`close < now <= close + window`）。

    收盤時刻取自 NYSE 行事曆（半日市為 13:00 ET）；週末、國定假日一律 False。
    恰在收盤時刻回傳 False（仍屬 `is_market_open()` 的範圍）。`now` 為 naive 時
    視為美東時間，預設為現在。行事曆查詢失敗時 fail-safe 回傳 False（不放行）。
    """
    now_ny = _normalize_to_et(now)
    try:
        schedule = nyse_calendar.schedule(
            start_date=now_ny.date(), end_date=now_ny.date()
        )
        if schedule.empty:
            return False
        market_close = (
            schedule.iloc[0]["market_close"].tz_convert(ny_tz).to_pydatetime()
        )
    except Exception as e:
        logger.debug("計算收盤後評估窗失敗: %s", e)
        return False
    return bool(
        market_close < now_ny <= market_close + timedelta(seconds=window_seconds)
    )


OPTIONS_CHAIN_RECOMPUTE_DELAY_MINUTES: int = 30


def get_options_chain_recompute_ready_at(
    now: datetime | None = None,
) -> datetime | None:
    """回傳「開盤後期權鏈重算數據可作為最終依據」的時刻（美東 aware datetime）。

    盤前快照的 GEX／OI 是前一交易日快取（OI 由 OCC 每日公布一次前一日收盤值，
    盤中不更新）；開盤 `OPTIONS_CHAIN_RECOMPUTE_DELAY_MINUTES` 分鐘後重算的
    Gamma Flip／牆位（僅更新現價與 IV）才是進場判斷的最終依據。

    - 今天是交易日且已過「開盤 + 30 分」且未收盤 → None（已可用即時重算數據）。
    - 今天是交易日且尚未到「開盤 + 30 分」 → 今天的開盤 + 30 分。
    - 收盤後、週末、假日 → 下一個交易日（最多往後查 14 天）的開盤 + 30 分。
    - 行事曆查詢例外或找不到交易日 → None（純呈現，不提醒也不阻擋）。
    """
    try:
        now_ny = datetime.now(ny_tz) if now is None else now
        if now_ny.tzinfo is None:
            now_ny = now_ny.replace(tzinfo=ny_tz)
        else:
            now_ny = now_ny.astimezone(ny_tz)

        delay = timedelta(minutes=OPTIONS_CHAIN_RECOMPUTE_DELAY_MINUTES)
        schedule = nyse_calendar.schedule(
            start_date=now_ny.date(),
            end_date=now_ny.date() + timedelta(days=14),
        )
        for _, row in schedule.iterrows():
            market_open = row["market_open"].tz_convert(ny_tz).to_pydatetime()
            market_close = row["market_close"].tz_convert(ny_tz).to_pydatetime()
            ready_at = market_open + delay
            if now_ny <= market_close:
                if now_ny >= ready_at:
                    return None
                return ready_at  # type: ignore[no-any-return]
        return None
    except Exception as e:
        logger.debug("計算期權鏈開盤重算時刻失敗: %s", e)
        return None


def is_nyse_trading_day(day: date) -> bool:
    """`day`（美東日期）是否為 NYSE 交易日（排除週末與國定休市日；半日市視為交易日）。

    與 `is_market_open()` / 盤後 16:15 任務 (`cogs/trading/after_market.py`) 相同，
    以 `nyse_calendar.schedule()` 是否為空判定。
    """
    schedule = nyse_calendar.schedule(start_date=day, end_date=day)
    return not schedule.empty


# ---------------------------------------------------------------------------
# 美股 23/5 全時段（夜盤 / 每日維護 / 盤前 / 常規 / 盤後 / 休市）
# ---------------------------------------------------------------------------
EquitySession = Literal[
    "OVERNIGHT",
    "MAINTENANCE",
    "PRE_MARKET",
    "REGULAR",
    "AFTER_HOURS",
    "CLOSED",
]

PRE_MARKET_START_ET: dtime = dtime(4, 0)
AFTER_HOURS_END_ET: dtime = dtime(20, 0)
AFTER_HOURS_DURATION_HOURS: int = 4
OVERNIGHT_START_ET: dtime = dtime(20, 0)
MAINTENANCE_START_ET: dtime = dtime(3, 0)
MAINTENANCE_END_ET: dtime = dtime(4, 0)

ACTIVE_23X5_SESSIONS: frozenset[str] = frozenset(
    {"OVERNIGHT", "PRE_MARKET", "REGULAR", "AFTER_HOURS"}
)
EXTENDED_23X5_SESSIONS: frozenset[str] = frozenset(
    {"OVERNIGHT", "PRE_MARKET", "AFTER_HOURS"}
)


def _resolve_23x5_session(
    now: datetime | None = None,
) -> tuple[EquitySession, datetime | None]:
    """解析美股 23/5 當前時段與該活躍子時段之結束時刻（美東 aware datetime）。

    將時段分類與結束時刻集中於單一邏輯，避免呼叫端各自計算而漂移；
    `MAINTENANCE` 與 `CLOSED` 無活躍視窗，結束時刻回傳 None。
    行事曆查詢失敗時 fail-safe 回傳 `("CLOSED", None)`。
    """
    now_ny = _normalize_to_et(now)
    today = now_ny.date()
    now_t = now_ny.time()
    try:
        schedule = nyse_calendar.schedule(start_date=today, end_date=today)
        if not schedule.empty:
            if now_t < MAINTENANCE_START_ET:
                return (
                    "OVERNIGHT",
                    datetime.combine(today, MAINTENANCE_START_ET, tzinfo=ny_tz),
                )
            if now_t < MAINTENANCE_END_ET:
                return ("MAINTENANCE", None)

            row = schedule.iloc[0]
            open_dt: datetime = row["market_open"].tz_convert(ny_tz).to_pydatetime()
            close_dt: datetime = row["market_close"].tz_convert(ny_tz).to_pydatetime()
            if now_ny < open_dt:
                return ("PRE_MARKET", open_dt)
            if now_ny <= close_dt:
                return ("REGULAR", close_dt)

            ah_hard_cap = datetime.combine(today, AFTER_HOURS_END_ET, tzinfo=ny_tz)
            after_hours_end = min(
                close_dt + timedelta(hours=AFTER_HOURS_DURATION_HOURS),
                ah_hard_cap,
            )
            if now_ny < after_hours_end:
                return ("AFTER_HOURS", after_hours_end)

        if now_t >= OVERNIGHT_START_ET:
            tomorrow = today + timedelta(days=1)
            if is_nyse_trading_day(tomorrow):
                return (
                    "OVERNIGHT",
                    datetime.combine(tomorrow, MAINTENANCE_START_ET, tzinfo=ny_tz),
                )
    except Exception as e:
        logger.debug("判定美股 23/5 交易時段失敗: %s", e)
        return ("CLOSED", None)

    return ("CLOSED", None)


def get_equity_session(now: datetime | None = None) -> EquitySession:
    """取得美東時間 `now` 所屬的美股 23/5 時段分類。

    - `OVERNIGHT`：交易日 `00:00–03:00 ET`，或前一日 `20:00–24:00 ET` 且隔日為 NYSE 交易日（含週日 20:00）。
    - `MAINTENANCE`：交易日每日結算維護空窗 `03:00–04:00 ET`。
    - `PRE_MARKET`：交易日 `04:00 ET` 至 `market_open`（不含）。
    - `REGULAR`：交易日 `market_open` 至 `market_close`（含兩端，支援半日市 13:00 收盤）。
    - `AFTER_HOURS`：交易日收盤後至 `min(market_close + 4h, 20:00 ET)`（半日市止於 `17:00 ET`）。
    - `CLOSED`：其餘休市時間（含週五 20:00–週日 20:00、國定假日及半日市 17:00–20:00）。
    """
    session, _ = _resolve_23x5_session(now)
    return session


def is_equity_23x5_open(now: datetime | None = None) -> bool:
    """美股 23/5 是否處於可交易時段（排除 `MAINTENANCE` 與 `CLOSED`）。"""
    return get_equity_session(now) in ACTIVE_23X5_SESSIONS


def is_equity_extended_hours(now: datetime | None = None) -> bool:
    """是否處於美股延長交易時段（`OVERNIGHT`、`PRE_MARKET` 或 `AFTER_HOURS`）。"""
    return get_equity_session(now) in EXTENDED_23X5_SESSIONS


def get_equity_23x5_window_end_et(now: datetime | None = None) -> datetime | None:
    """回傳當前活躍 23/5 子時段的結束時刻（美東 aware datetime）；`MAINTENANCE` 或 `CLOSED` 回傳 None。"""
    _, window_end = _resolve_23x5_session(now)
    return window_end


def get_23x5_session_date(as_of: datetime | None = None) -> date:
    """取得 23/5 交易日歸屬日期（將跨午夜夜盤 20:00–24:00 ET 歸屬至隔日交易日）。

    當美東時間 `>= 20:00` 且隔日為 NYSE 交易日時回傳 `today + 1d`，其餘（含行事曆異常）
    回傳 `today`。用於避免跨午夜夜盤的去重鍵與 K 棒比較被拆成兩個日曆日。
    """
    now_ny = _normalize_to_et(as_of)
    today = now_ny.date()
    if now_ny.time() >= OVERNIGHT_START_ET:
        tomorrow = today + timedelta(days=1)
        try:
            if is_nyse_trading_day(tomorrow):
                return tomorrow
        except Exception as e:
            logger.debug("計算 23/5 交易日歸屬日期失敗: %s", e)
            return today
    return today


def count_nyse_sessions_after(start: date, end: date) -> int:
    """`start`（不含）之後到 `end`（含）之間的 NYSE 交易日數；`end <= start` 時回傳 0。

    例：週一公布財報、當週五收盤後計算 → 4（週二至週五）。供 PEAD 60 交易日窗口使用。
    以 `nyse_calendar.schedule()` 一次取區間，半日市視為交易日。
    """
    if end <= start:
        return 0
    schedule = nyse_calendar.schedule(
        start_date=start + timedelta(days=1), end_date=end
    )
    return int(len(schedule))


def get_trading_day_elapsed_fraction(min_fraction: float = 0.05) -> float:
    """回傳「今日交易時段已經過的比例」(0.0-1.0)，供成交量類指標的盤中時段
    進度正規化使用（例如 UOA 的 Volume/OI 比值：OI 是前一交易日收盤的固定值，
    Volume 卻隨盤中時間持續累積，同一個原始比值在開盤 10 分鐘與收盤前 10 分鐘
    代表的「異常程度」並不相同）。

    沿用 `is_market_open()` 相同的 NYSE 行事曆查詢方式（精準處理週末/假日/
    提前收市，如感恩節前夕）。非交易時間（盤前/盤後/週末/假日）或計算失敗時
    一律回傳 1.0——等同不做任何正規化，直接使用原始比值，避免對「非交易時段」
    這個未定義的情境做出誤導性的假設。

    開盤後極短時間內（實際經過比例 < min_fraction）鉗制至 min_fraction（預設
    5%，約開盤後 20 分鐘），避免分母趨近於零時把早盤極少量成交爆量放大成失真
    的巨大倍數，犧牲一點早盤靈敏度換取數值穩定性。
    """
    now_ny = datetime.now(ny_tz)
    try:
        schedule = nyse_calendar.schedule(
            start_date=now_ny.date(), end_date=now_ny.date()
        )
        if schedule.empty:
            return 1.0

        row = schedule.iloc[0]
        market_open = row["market_open"].tz_convert(ny_tz).to_pydatetime()
        market_close = row["market_close"].tz_convert(ny_tz).to_pydatetime()

        if now_ny <= market_open or now_ny >= market_close:
            return 1.0

        total_secs = (market_close - market_open).total_seconds()
        if total_secs <= 0:
            return 1.0

        elapsed_secs = (now_ny - market_open).total_seconds()
        fraction = float(elapsed_secs) / float(total_secs)
        return max(min_fraction, min(1.0, fraction))
    except Exception as e:
        logger.warning(f"計算交易時段進度失敗，回退為 1.0 (不正規化): {e}")
        return 1.0


def get_trading_days_ago_utc(n_trading_days: int, for_purge: bool = False) -> str:
    """回傳「往回數第 `n_trading_days` 個交易日的開盤時刻」之 UTC 字串
    (`'%Y-%m-%d %H:%M:%S'`)，供 SQLite 以 `observed_at >= ?` 做時間窗過濾。

    為什麼用交易日而非日曆日：UOA 只在開盤時段產生。以日曆日回看 5 天，遇到
    週末就只剩 3 個交易日、遇到連假只剩 2 個——同一個「5 日回看窗」在一週內
    不同日子代表的樣本量會相差近一倍，門檻等於隨機漂移。

    `n_trading_days=1` 代表「今天（或最近一個交易日）開盤以來」。

    行事曆查詢失敗時 fail-safe 回退為 `n_trading_days` 個**日曆日**前——這個
    方向是保守的（日曆日窗必然短於或等於同數量的交易日窗），寧可少撈到歷史
    紀錄而讓條件四維持嚴格，也不要因為行事曆異常而意外放寬進場門檻。

    `for_purge=True` 供保留期清理使用，fallback 方向必須反過來：清理的截止點
    越早越安全（寧可少刪），因此退回同樣足以涵蓋連假的 `n * 2 + 10` 日曆日長窗，
    而不是會提前誤刪的 `n` 日曆日短窗。
    """
    now_ny = datetime.now(ny_tz)
    n = max(1, int(n_trading_days))
    try:
        # 往回抓足夠長的日曆窗：n 個交易日最壞情況（連假）約需 n * 2 + 10 天。
        start = now_ny.date() - timedelta(days=n * 2 + 10)
        schedule = nyse_calendar.schedule(start_date=start, end_date=now_ny.date())
        if not schedule.empty:
            opens = list(schedule["market_open"])
            # 只保留已經開盤的交易日：盤前執行時「今天」雖在行事曆內但尚未
            # 產生任何 UOA，把它算進回看窗會實質縮短一天。
            elapsed = [
                o for o in opens if o.tz_convert(ny_tz).to_pydatetime() <= now_ny
            ]
            if elapsed:
                target = elapsed[-min(n, len(elapsed))]
                return str(
                    target.tz_convert(timezone.utc)
                    .to_pydatetime()
                    .strftime("%Y-%m-%d %H:%M:%S")
                )
    except Exception as e:
        logger.warning(f"NYSE 行事曆回看 {n} 個交易日失敗，退回日曆日: {e}")

    fallback_days = (n * 2 + 10) if for_purge else n
    return (datetime.now(timezone.utc) - timedelta(days=fallback_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _normalize_to_et(as_of: datetime | None) -> datetime:
    """as_of 正規化為帶美東時區的 datetime（None＝現在；naive 視為美東時間）。

    `get_last_completed_trading_date` 與 `is_updated_within_last_session` 共用，
    避免兩處各自複製一份時區處理而漂移。
    """
    if as_of is None:
        return datetime.now(ny_tz)
    if as_of.tzinfo is None:
        return as_of.replace(tzinfo=ny_tz)
    return as_of.astimezone(ny_tz)


@lru_cache(maxsize=8)
def _recent_session_closes(today_et: date) -> tuple[datetime, ...]:
    """截至 `today_et`（含）近 20 個日曆日內各交易日的收盤時刻（UTC，由舊到新）。

    以 ET 日期為 key 做日級快取：NYSE schedule 一天只會變一次，雷達整輪（數十個
    標的、每標的多次交易日判斷）只需建一次，不必每次同步重算行事曆。快取內只存
    收盤「時刻」而非判斷結果，因此盤中／收盤後的切換仍由呼叫端與 now 比較得出，
    不會被日級快取卡在舊答案。行事曆查詢失敗時直接拋出例外（lru_cache 不快取
    例外，下次呼叫會重試）。
    """
    schedule = nyse_calendar.schedule(
        start_date=today_et - timedelta(days=20), end_date=today_et
    )
    return tuple(
        c.tz_convert(timezone.utc).to_pydatetime() for c in schedule["market_close"]
    )


def get_last_completed_trading_date(as_of: datetime | None = None) -> str:
    """回傳最近一個**已收盤**交易日的美東日期 (`'YYYY-MM-DD'`)。

    收盤時刻取自 NYSE 行事曆（半日市為 13:00 ET），所以收盤後呼叫會回傳當天，
    盤前或盤中呼叫則回傳前一個交易日，週末與國定假日會自動跳過。`as_of` 若為
    naive datetime，視為美東時間。

    行事曆查詢失敗時，fail-safe 退回「前一個平日」：只能跳過週末、無法辨識
    國定假日，但呼叫端（canonical 日級快照補寫）對一個沒有盤中資料的日期只會
    寫入 0 筆，不會產生錯誤資料。
    """
    now_ny = _normalize_to_et(as_of)

    try:
        closes = _recent_session_closes(now_ny.date())
        completed = [c for c in closes if c <= now_ny]
        if completed:
            return completed[-1].astimezone(ny_tz).strftime("%Y-%m-%d")
    except Exception as e:
        logger.warning(f"取得最近已收盤交易日失敗，退回前一個平日: {e}")

    fallback = now_ny.date() - timedelta(days=1)
    while fallback.weekday() >= 5:
        fallback -= timedelta(days=1)
    return fallback.strftime("%Y-%m-%d")


def is_updated_within_last_session(
    updated_at: datetime | None, as_of: datetime | None = None
) -> bool:
    """快取資料是否寫於「最近一個已收盤交易日當天或之後」（以交易日為準的新鮮度）。

    用於 Vol POC／GEX PutWall 這類「價位」型回退：固定小時數上限（如 24h）會被
    週末、連假吃掉（週五寫入、週一讀取已逾 48h），但價位的參考性其實只隨「交易
    日數」衰減。規則：kv 的 `updated_at`（UTC）轉成美東日期，須 >=
    `get_last_completed_trading_date(as_of)`。例如週一盤中讀取，上一個已收盤交易日
    為週五，週五寫入有效；週五盤中讀取，上一個已收盤交易日為週四，週三寫入無效。

    時間基準：直接以 `updated_at`（UTC、aware）轉 ET 日期，不再用「now − age」
    反推——後者在 DST 切換日前後會因 ET 本地時間減法差一小時而誤判日期。
    `as_of` 只用來決定「上一個已收盤交易日」，與寫入日期無關；naive 視為美東時間，
    預設為現在。`updated_at` 為 None（無法解析）一律回傳 False；naive 的
    `updated_at` 視為 UTC（kv 的 CURRENT_TIMESTAMP 即 UTC）。
    """
    if updated_at is None:
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    written_date = updated_at.astimezone(ny_tz).strftime("%Y-%m-%d")
    return written_date >= get_last_completed_trading_date(as_of)


def get_session_bounds_utc(
    start_date: Any, end_date: Any
) -> dict[str, tuple[str, str]]:
    """回傳區間內每個 NYSE 交易日的 `{美東日期: (開盤 UTC, 收盤 UTC)}`。

    時間字串格式為 `'%Y-%m-%d %H:%M:%S'`，與 SQLite `CURRENT_TIMESTAMP` 相同，
    可以直接做字串比較。非交易日不會出現在結果中；半日市的收盤時刻為實際的
    13:00 ET。行事曆查詢失敗時直接拋出例外——呼叫端寧可放棄這次重採樣，也不要
    用猜的交易時段寫入規範歷史。
    """
    schedule = nyse_calendar.schedule(start_date=start_date, end_date=end_date)
    bounds: dict[str, tuple[str, str]] = {}
    fmt = "%Y-%m-%d %H:%M:%S"
    for _, row in schedule.iterrows():
        market_open = row["market_open"]
        market_close = row["market_close"]
        trade_date = market_open.tz_convert(ny_tz).strftime("%Y-%m-%d")
        bounds[trade_date] = (
            market_open.tz_convert(timezone.utc).strftime(fmt),
            market_close.tz_convert(timezone.utc).strftime(fmt),
        )
    return bounds


_TRADING_DATES_CACHE_MAX: int = 32
_trading_dates_cache: dict[tuple[Any, int], tuple[str, ...]] = {}


def get_recent_trading_dates(n: int, as_of: datetime | None = None) -> list[str]:
    """回傳截至 as_of (含當天，若為交易日) 的最近 n 個 NYSE 交易日 (ET 日期字串，
    由舊到新)。行事曆查詢失敗時退回「平日」(只排除週末，無法排除國定假日)。

    供 IV Rank 母體以「交易日」而非「資料列數」定義 252 日窗口。

    行事曆結果依 (ET 日期, n) 快取：IV 指標熱路徑每個標的都會呼叫一次，結果
    一天只變一次，不必每次重建約 500 天的 NYSE schedule。退回平日近似的結果
    不快取，下次呼叫會重試行事曆。
    """
    today = _to_et_date(as_of)
    n = max(1, int(n))
    cache_key = (today, n)
    cached = _trading_dates_cache.get(cache_key)
    if cached is not None:
        return list(cached)
    start = today - timedelta(days=n * 2 + 10)
    try:
        schedule = nyse_calendar.schedule(start_date=start, end_date=today)
        if not schedule.empty:
            dates = [
                ts.tz_convert(ny_tz).strftime("%Y-%m-%d")
                for ts in schedule["market_open"]
            ]
            result = tuple(dates[-n:])
            if len(_trading_dates_cache) >= _TRADING_DATES_CACHE_MAX:
                _trading_dates_cache.clear()
            _trading_dates_cache[cache_key] = result
            return list(result)
    except Exception as e:
        logger.warning(f"NYSE 行事曆查詢失敗，交易日退回平日近似: {e}")
    out: list[str] = []
    d = today
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)
    return list(reversed(out))


# ---------------------------------------------------------------------------
# 期權到期時間 (DTE / T) 的單一計算來源
# ---------------------------------------------------------------------------
# 0DTE 的年化時間下限（日曆日）。盤中 0DTE 合約剩餘時間不足一天，但 BSM 在
# T→0 時 Greeks 發散；全 repo 統一以 1 個日曆日作為下限（與既有多數呼叫端的
# `max(days, 1) / 365` 慣例一致）。
MIN_T_DAYS: float = 1.0


def _to_et_date(as_of: datetime | None) -> Any:
    if as_of is None:
        return datetime.now(ny_tz).date()
    if as_of.tzinfo is None:
        return as_of.date()  # naive 一律視為美東時間
    return as_of.astimezone(ny_tz).date()


def days_to_expiry_et(expiry: Any, as_of: datetime | None = None) -> int:
    """合約到期日與「今天 (美東日期)」的日曆日差。

    `expiry` 可為 `'YYYY-MM-DD'` 字串、`date` 或 `datetime`。以 ET 日期相減，
    不受時分秒影響（`datetime - datetime` 的 `.days` 會在到期前一天盤中少算
    1 天）。已過期回傳負值，由呼叫端決定如何處理。
    """
    from datetime import date as _date

    if isinstance(expiry, datetime):
        exp_d = expiry.date()
    elif isinstance(expiry, _date):
        exp_d = expiry
    else:
        exp_d = datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date()
    return int((exp_d - _to_et_date(as_of)).days)


def years_to_expiry(expiry: Any, as_of: datetime | None = None) -> float:
    """BSM 用年化到期時間 T = max(DTE, MIN_T_DAYS) / 365（DTE 以 ET 日期計）。"""
    return max(float(days_to_expiry_et(expiry, as_of)), MIN_T_DAYS) / 365.0
