"""推播引擎 v2.2 狀態（Appendix A）CRUD。

涵蓋每日計數（active_trades_today / has_long_stopout_today）、持倉通道
（CH1 / STAGE0 / RS_LEADER / CH4）、備兌買權旗標、冷卻、排程動作佇列、
乾跑決策日誌、STO 物理封頂兩階段驗證狀態、通道 4 持倉中繼資料與 P1 進場卡帳本
（含持倉同步用的 T+1 P1 實推紀錄讀取）。

- 所有表皆帶 `mode`（`DRY_RUN` | `LIVE`），本輪僅寫入 `DRY_RUN`。
- 每日計數惰性重置：呼叫端傳入 ET `session_date`；已存列的 `trade_date` 不同時，
  讀取回 0 / False，寫入以 UPSERT 同步重置另一欄位。
- 寫入一律經 `database.connection` 的單一寫入者；讀取使用 `get_read_connection()`。
- 標的一律以大寫儲存。時間為 UTC 'YYYY-MM-DD HH:MM:SS'，交易日為 ET 'YYYY-MM-DD'。
- 既有資料來源（僅供參照，本模組不使用）：持倉 `avg_cost`／`acquired_at`
  （`database/holdings.py`）、STOP 委託（v038 active_orders）。
"""

import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence, cast
from zoneinfo import ZoneInfo

from services.bounded_cache import BoundedCache
from database.connection import (
    execute_write_async,
    execute_write_rowcount_async,
    get_read_connection,
)
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    StoCapStatus,
    StoDteBucket,
)

logger = logging.getLogger(__name__)

MODE_DRY_RUN = "DRY_RUN"
MODE_LIVE = "LIVE"

CHANNEL_CH1 = "CH1"
CHANNEL_STAGE0 = "STAGE0"
CHANNEL_RS_LEADER = "RS_LEADER"
CHANNEL_CH4 = "CH4"

SOURCE_ENGINE_P1 = "ENGINE_P1"
SOURCE_T1_P1 = "T1_P1"
CH4_PATHS = ("A", "B", "C")

_ENTRY_CHANNELS = (CHANNEL_CH1, CHANNEL_STAGE0, CHANNEL_RS_LEADER, CHANNEL_CH4)
_ENTRY_SOURCES = (SOURCE_ENGINE_P1, SOURCE_T1_P1)

POSITION_TIER_CODES = ("TIER1_ATTACK", "TIER2_HTF_PROBE", "STAGE0_A", "STAGE0_B")

ACTION_MINUS3X_LIQUIDATE = "MINUS3X_LIQUIDATE"
ACTION_BREAKDOWN_EXECUTE = "BREAKDOWN_EXECUTE"
ACTION_CC_CLOSE = "CC_CLOSE"
ACTION_CH4_TIME_STOP = "CH4_TIME_STOP"
ACTION_LONG_CALL_CLOSE = "LONG_CALL_CLOSE"

ACTION_STATUS_PENDING = "PENDING"
ACTION_STATUS_REMINDED = "REMINDED"
ACTION_STATUS_EXECUTED = "EXECUTED"
ACTION_STATUS_CANCELLED = "CANCELLED"

# push_engine_rule_activation.rule_key
RULE_TIER1_EMA_EXIT = "TIER1_EMA_EXIT"

OPEX_REEVAL_STATUSES = ("PENDING", "ARCHIVED", "DONE", "EXPIRED")

_STO_DTE_BUCKETS: frozenset[str] = frozenset(
    {"WEEKLY_PIN_NOISE", "INTRAWEEK_PRESSURE", "MIDTERM_TWO_STAGE"}
)
_STO_ACTIVE_STATUSES: tuple[StoCapStatus, ...] = (
    "WEEKLY_PIN_NOISE",
    "INTRAWEEK_PRESSURE",
    "PROVISIONAL_CAP_WARNING",
    "PENDING_NEXT_DAY_OI",
    "CONFIRMED_HARD_CAP",
)
_STO_ALL_STATUSES: frozenset[str] = frozenset((*_STO_ACTIVE_STATUSES, "CLEARED"))

_UTC_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class DailyState:
    """單一使用者當日計數（已套用惰性重置）。"""

    trade_date: str
    active_trades_today: int
    has_long_stopout_today: bool


@dataclass(frozen=True)
class EnginePosition:
    """引擎持倉（依通道分類）。"""

    symbol: str
    channel: str
    stage: Optional[int]
    shares: Optional[float]
    avg_cost: Optional[float]
    capital_pct: Optional[float]
    breakout_wall: Optional[float]
    opened_trade_date: Optional[str]
    ch4_path: Optional[str] = None
    stop_price: Optional[float] = None
    call_wall_at_entry: Optional[float] = None
    put_wall_at_entry: Optional[float] = None
    entry_low: Optional[float] = None
    source: Optional[str] = None
    entry_card_id: Optional[int] = None
    breakeven_notified_date: Optional[str] = None  # 保本卡送出的 ET 交易日
    position_tier: Optional[str] = None  # POSITION_TIER_CODES 之一
    # 已送出 21 EMA 提醒的跌破段起始日；只由 set_ema21_reminder 寫入
    ema21_reminder_streak_start: Optional[str] = None
    # 本引擎最後一次親見豁免跌破段仍在 21 EMA 下方的交易日；
    # 只由 set_ema21_exempt_through 寫入
    ema21_exempt_through: Optional[str] = None
    # 部分停利建議卡確認送達的 ET 交易日；只由 mark_partial_profit_notified 寫入
    partial_profit_notified_date: Optional[str] = None
    # 空間耗盡連續交易日數與最後評估日；只由 set_space_evaluation 寫入
    space_exhausted_streak: Optional[int] = None
    space_last_eval_date: Optional[str] = None
    # 本段（連續成立期）優先輪動候選通知確認送達日；只由 mark_space_notified 寫入，
    # 重新起算或歸零時由 set_space_evaluation 清除
    space_notified_date: Optional[str] = None
    # 日線收盤連續低於 8 EMA 的交易日數與評估日；只由 set_ema8_below_streak 寫入
    ema8_below_streak: Optional[int] = None
    ema8_eval_date: Optional[str] = None


@dataclass(frozen=True)
class CooldownEntry:
    """冷卻紀錄；`until_utc` 為帶 UTC 時區的到期時間。"""

    cooldown_key: str
    rank: int
    until_utc: datetime


@dataclass(frozen=True)
class ScheduledAction:
    """排程動作（待於 execute_trade_date 執行或提醒）。"""

    id: int
    user_id: int
    symbol: str
    action_kind: str
    reason: Optional[str]
    created_trade_date: str
    execute_trade_date: str
    status: str


@dataclass(frozen=True)
class DryRunLogEntry:
    """乾跑決策日誌輸入。"""

    trade_date: str
    event_kind: str
    verdict: str
    reasons: tuple[str, ...]
    user_id: Optional[int] = None
    channel: Optional[str] = None
    symbol: Optional[str] = None
    priority: Optional[str] = None
    regime: Optional[str] = None
    payload: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class OpexReevalItem:
    """OpEx 後重估清單項目。"""

    mode: str
    symbol: str
    week_key: str
    flagged_trade_date: str
    weekly_call_wall: Optional[float]
    ex_weekly_call_wall: Optional[float]
    monthly_expiry: Optional[str]
    status: str
    result_json: Optional[str]


@dataclass(frozen=True)
class Ch4Meta:
    """通道 4 持倉中繼資料（停損價、保本鎖定、高價橋接與催化劑摘要）。"""

    symbol: str
    stop_price: Optional[float] = None
    breakeven_locked: bool = False
    high_price_bridge: Optional[float] = None
    catalyst_summary: Optional[str] = None


@dataclass(frozen=True)
class EntryCard:
    """已送出的 P1 進場卡（帳本列）。"""

    symbol: str
    channel: str
    stage: int
    sent_trade_date: str
    source: str = SOURCE_ENGINE_P1
    ch4_path: Optional[str] = None
    entry_price: Optional[float] = None
    stop_price: Optional[float] = None
    target_shares: Optional[int] = None
    call_wall_at_entry: Optional[float] = None
    put_wall_at_entry: Optional[float] = None
    breakout_wall: Optional[float] = None
    entry_low: Optional[float] = None
    id: Optional[int] = None
    consumed_at: Optional[str] = None
    position_tier: Optional[str] = None  # POSITION_TIER_CODES 之一


@dataclass(frozen=True)
class T1P1Send:
    """一筆 T+1 P1 准入卡實推紀錄。"""

    symbol: str
    sent_trade_date: str
    old_wall: Optional[float]
    event_close: Optional[float]


def _validate_mode(mode: str) -> None:
    """驗證執行模式，避免未定義模式污染狀態表。"""
    if mode not in (MODE_DRY_RUN, MODE_LIVE):
        raise ValueError(f"未知的 mode: {mode}")


def _finite_or_none(value: Optional[float]) -> Optional[float]:
    """非有限值 (NaN／inf) 視為缺值。"""
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _validate_ch4_path(ch4_path: Optional[str]) -> None:
    """通道 4 路徑僅接受缺值或 A／B／C。"""
    if ch4_path is not None and ch4_path not in CH4_PATHS:
        raise ValueError(f"未知的 ch4_path: {ch4_path}")


def _validate_position_tier(position_tier: Optional[str]) -> None:
    """部位層級僅接受缺值或 POSITION_TIER_CODES。"""
    if position_tier is not None and position_tier not in POSITION_TIER_CODES:
        raise ValueError(f"未知的 position_tier: {position_tier}")


def _entry_card_params(user_id: int, mode: str, card: EntryCard) -> tuple[Any, ...]:
    """驗證進場卡並轉為寫入參數；任一規則不符即拋 ValueError。"""
    _validate_mode(mode)
    symbol = card.symbol.strip().upper()
    if not symbol:
        raise ValueError("標的不可為空")
    if card.channel not in _ENTRY_CHANNELS:
        raise ValueError(f"未知的 channel: {card.channel}")
    stage = card.stage
    if not isinstance(stage, int) or isinstance(stage, bool):
        raise ValueError(f"stage 必須為整數: {stage!r}")
    if card.channel == CHANNEL_CH1:
        if not 1 <= stage <= 3:
            raise ValueError(f"CH1 的 stage 必須為 1–3: {stage}")
    elif stage != 0:
        raise ValueError(f"{card.channel} 的 stage 必須為 0: {stage}")
    if card.ch4_path is not None and card.channel != CHANNEL_CH4:
        raise ValueError("僅 CH4 可帶 ch4_path")
    _validate_ch4_path(card.ch4_path)
    _validate_position_tier(card.position_tier)
    if card.source not in _ENTRY_SOURCES:
        raise ValueError(f"未知的 source: {card.source}")
    # 正規化為 YYYY-MM-DD，確保字串比較與排序正確
    sent_trade_date = date.fromisoformat(card.sent_trade_date).isoformat()
    shares = card.target_shares
    if shares is not None and (
        not isinstance(shares, int) or isinstance(shares, bool) or shares < 0
    ):
        raise ValueError(f"target_shares 必須為非負整數: {shares!r}")
    return (
        user_id,
        mode,
        symbol,
        card.channel,
        stage,
        card.ch4_path,
        card.source,
        _finite_or_none(card.entry_price),
        _finite_or_none(card.stop_price),
        shares,
        _finite_or_none(card.call_wall_at_entry),
        _finite_or_none(card.put_wall_at_entry),
        _finite_or_none(card.breakout_wall),
        _finite_or_none(card.entry_low),
        sent_trade_date,
        card.position_tier,
    )


def _format_utc(dt: datetime) -> str:
    """轉成 UTC 'YYYY-MM-DD HH:MM:SS'；無時區者視為 UTC。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(_UTC_FMT)


def _parse_utc(text: str) -> datetime:
    """解析 UTC 'YYYY-MM-DD HH:MM:SS' 為帶時區 datetime。"""
    return datetime.strptime(text, _UTC_FMT).replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 純函式輔助
# ---------------------------------------------------------------------------


def default_position_tier(channel: str) -> str:
    """未指定部位層級時，依通道給定預設值。"""
    return "STAGE0_A" if channel == CHANNEL_STAGE0 else "TIER1_ATTACK"


def stage0_active_tickers(positions: Sequence[EnginePosition]) -> list[str]:
    """回傳 STAGE0 通道的標的清單（排序、去重）。"""
    return sorted({p.symbol for p in positions if p.channel == CHANNEL_STAGE0})


def rs_leader_position(
    positions: Sequence[EnginePosition],
) -> Optional[EnginePosition]:
    """回傳 RS_LEADER 通道的持倉；同時只允許一檔，多筆時取標的字母序第一檔。"""
    leaders = sorted(
        (p for p in positions if p.channel == CHANNEL_RS_LEADER),
        key=lambda p: p.symbol,
    )
    return leaders[0] if leaders else None


def ch4_position(
    positions: Sequence[EnginePosition],
) -> Optional[EnginePosition]:
    """回傳 CH4 通道的持倉；多筆時取標的字母序第一檔。"""
    ch4 = sorted(
        (p for p in positions if p.channel == CHANNEL_CH4),
        key=lambda p: p.symbol,
    )
    return ch4[0] if ch4 else None


# ---------------------------------------------------------------------------
# 讀取（同步）
# ---------------------------------------------------------------------------


def get_daily_state(user_id: int, mode: str, session_date: str) -> DailyState:
    """讀取當日計數；存列的 trade_date 不等於 session_date 時視為 0 / False。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT trade_date, active_trades_today, has_long_stopout_today
            FROM push_engine_daily_state
            WHERE user_id = ? AND mode = ?
            """,
            (user_id, mode),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] != session_date:
        return DailyState(session_date, 0, False)
    return DailyState(session_date, int(row[1]), bool(row[2]))


def has_long_stopout_any_mode(user_id: int, session_date: str) -> bool:
    """當日任一命名空間（DRY_RUN／LIVE）記有多單停損即回傳 True。

    讀取失敗一律拋出，由呼叫端 fail-closed；不得當成「未停損」。
    """
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT has_long_stopout_today
            FROM push_engine_daily_state
            WHERE user_id = ? AND trade_date = ?
            """,
            (user_id, session_date),
        ).fetchall()
    finally:
        conn.close()
    return any(bool(r[0]) for r in rows)


def get_engine_positions(user_id: int, mode: str) -> list[EnginePosition]:
    """讀取使用者全部引擎持倉（依標的排序）。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, channel, stage, shares, avg_cost, capital_pct,
                   breakout_wall, opened_trade_date, ch4_path, stop_price,
                   call_wall_at_entry, put_wall_at_entry, entry_low, source,
                   entry_card_id, breakeven_notified_date, position_tier,
                   ema21_reminder_streak_start, ema21_exempt_through,
                   partial_profit_notified_date, space_exhausted_streak,
                   space_last_eval_date, space_notified_date, ema8_below_streak,
                   ema8_eval_date
            FROM push_engine_positions
            WHERE user_id = ? AND mode = ?
            ORDER BY symbol
            """,
            (user_id, mode),
        ).fetchall()
    finally:
        conn.close()
    return [
        EnginePosition(
            symbol=r[0],
            channel=r[1],
            stage=r[2],
            shares=r[3],
            avg_cost=r[4],
            capital_pct=r[5],
            breakout_wall=r[6],
            opened_trade_date=r[7],
            ch4_path=r[8],
            stop_price=r[9],
            call_wall_at_entry=r[10],
            put_wall_at_entry=r[11],
            entry_low=r[12],
            source=r[13],
            entry_card_id=r[14],
            breakeven_notified_date=r[15],
            position_tier=r[16],
            ema21_reminder_streak_start=r[17],
            ema21_exempt_through=r[18],
            partial_profit_notified_date=r[19],
            space_exhausted_streak=r[20],
            space_last_eval_date=r[21],
            space_notified_date=r[22],
            ema8_below_streak=r[23],
            ema8_eval_date=r[24],
        )
        for r in rows
    ]


def get_rule_activation(mode: str, rule_key: str) -> Optional[str]:
    """讀取規則啟用的交易日；尚未記錄回 None，讀取失敗拋例外。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT activated_trade_date FROM push_engine_rule_activation
            WHERE mode = ? AND rule_key = ?
            """,
            (mode, rule_key),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def get_cc_flags(user_id: int, mode: str) -> dict[str, bool]:
    """讀取各標的是否有進行中的備兌買權。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, has_active_cc FROM push_engine_cc_flags
            WHERE user_id = ? AND mode = ?
            """,
            (user_id, mode),
        ).fetchall()
    finally:
        conn.close()
    return {str(r[0]): bool(r[1]) for r in rows}


def get_cooldown(user_id: int, mode: str, key: str) -> Optional[CooldownEntry]:
    """讀取單一冷卻紀錄；不存在回 None（不判斷是否已過期）。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT cooldown_key, signal_rank, cooldown_until
            FROM push_engine_cooldown
            WHERE user_id = ? AND mode = ? AND cooldown_key = ?
            """,
            (user_id, mode, key),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return CooldownEntry(str(row[0]), int(row[1]), _parse_utc(str(row[2])))


def get_actions_for_date(
    mode: str,
    execute_trade_date: str,
    statuses: Sequence[str] = (ACTION_STATUS_PENDING,),
) -> list[ScheduledAction]:
    """讀取指定執行日、指定狀態的排程動作（依 id 排序）。"""
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(
            f"""
            SELECT id, user_id, symbol, action_kind, reason,
                   created_trade_date, execute_trade_date, status
            FROM push_engine_scheduled_actions
            WHERE mode = ? AND execute_trade_date = ?
              AND status IN ({placeholders})
            ORDER BY id
            """,  # nosec B608 — 佔位符數量由 statuses 長度產生，值仍參數化
            (mode, execute_trade_date, *statuses),
        ).fetchall()
    finally:
        conn.close()
    return [
        ScheduledAction(
            id=int(r[0]),
            user_id=int(r[1]),
            symbol=str(r[2]),
            action_kind=str(r[3]),
            reason=r[4],
            created_trade_date=str(r[5]),
            execute_trade_date=str(r[6]),
            status=str(r[7]),
        )
        for r in rows
    ]


def get_latest_action(
    user_id: int, mode: str, symbol: str, action_kind: str
) -> Optional[ScheduledAction]:
    """讀取同 (使用者, 模式, 合約, 動作種類) 最新一筆排程；從未排過回 None。

    讀取失敗直接拋出，由呼叫端決定 fail-closed，不得當成「沒有紀錄」。
    """
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT id, user_id, symbol, action_kind, reason,
                   created_trade_date, execute_trade_date, status
            FROM push_engine_scheduled_actions
            WHERE user_id = ? AND mode = ? AND symbol = ? AND action_kind = ?
            ORDER BY execute_trade_date DESC, id DESC
            LIMIT 1
            """,
            (user_id, mode, symbol.upper(), action_kind),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return ScheduledAction(
        id=int(row[0]),
        user_id=int(row[1]),
        symbol=str(row[2]),
        action_kind=str(row[3]),
        reason=row[4],
        created_trade_date=str(row[5]),
        execute_trade_date=str(row[6]),
        status=str(row[7]),
    )


def has_open_action(
    user_id: int,
    mode: str,
    action_kind: str,
    min_execute_date: Optional[str] = None,
) -> bool:
    """使用者在指定模式下，是否有該種類尚未結案（PENDING／REMINDED）的排程動作。

    `min_execute_date`（ISO 日期，含）若有給，只計入 `execute_trade_date >= min_execute_date`
    的列，讓太舊、永遠沒人收尾的殘留列不會永久壓制呼叫端（例如體制避險建議）。
    讀取失敗直接拋出，由呼叫端決定 fail-closed，不得當成「沒有未結案動作」。
    """
    _validate_mode(mode)
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT 1
            FROM push_engine_scheduled_actions
            WHERE user_id = ? AND mode = ? AND action_kind = ?
              AND status IN (?, ?)
              AND (? IS NULL OR execute_trade_date >= ?)
            LIMIT 1
            """,
            (
                user_id,
                mode,
                action_kind,
                ACTION_STATUS_PENDING,
                ACTION_STATUS_REMINDED,
                min_execute_date,
                min_execute_date,
            ),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def get_open_actions_before(
    mode: str, action_kind: str, before_execute_date: str
) -> list[ScheduledAction]:
    """所有 `execute_trade_date < before_execute_date` 且尚未結案（PENDING／REMINDED）的排程。

    不設年齡上限（依執行日、id 排序），供排程 Cog 逐筆收尾逾期與殘留列。
    讀取失敗直接拋出，由呼叫端決定 fail-closed，不得當成「沒有未結案動作」。
    """
    _validate_mode(mode)
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, user_id, symbol, action_kind, reason,
                   created_trade_date, execute_trade_date, status
            FROM push_engine_scheduled_actions
            WHERE mode = ? AND action_kind = ?
              AND status IN (?, ?)
              AND execute_trade_date < ?
            ORDER BY execute_trade_date, id
            """,
            (
                mode,
                action_kind,
                ACTION_STATUS_PENDING,
                ACTION_STATUS_REMINDED,
                before_execute_date,
            ),
        ).fetchall()
    finally:
        conn.close()
    return [
        ScheduledAction(
            id=int(r[0]),
            user_id=int(r[1]),
            symbol=str(r[2]),
            action_kind=str(r[3]),
            reason=r[4],
            created_trade_date=str(r[5]),
            execute_trade_date=str(r[6]),
            status=str(r[7]),
        )
        for r in rows
    ]


def get_dry_run_log(
    trade_date: str,
    user_id: Optional[int] = None,
    limit: int = 200,
    event_kinds: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
    """讀取乾跑決策日誌（新到舊）；reasons／payload 已還原為 Python 物件。"""
    if event_kinds is not None and not event_kinds:
        return []
    query = """
        SELECT id, user_id, evaluated_at, trade_date, event_kind, channel, symbol,
               priority, regime, verdict, reasons_json, payload_json
        FROM push_engine_dry_run_log
        WHERE trade_date = ?
    """
    params: list[Any] = [trade_date]
    if user_id is not None:
        query += " AND user_id = ?"
        params.append(user_id)
    if event_kinds is not None:
        placeholders = ",".join("?" for _ in event_kinds)
        query += f" AND event_kind IN ({placeholders})"
        params.extend(event_kinds)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    conn = get_read_connection()
    try:
        conn.row_factory = sqlite3.Row
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(query, tuple(params)).fetchall()  # nosec B608 — 佔位符數量由 event_kinds 長度產生，值仍參數化
    finally:
        conn.close()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        reasons_json = item.pop("reasons_json")
        payload_json = item.pop("payload_json")
        item["reasons"] = json.loads(reasons_json) if reasons_json else []
        item["payload"] = json.loads(payload_json) if payload_json else None
        results.append(item)
    return results


def get_opex_reeval_items(mode: str, statuses: Sequence[str]) -> list[OpexReevalItem]:
    """讀取指定模式與狀態的 OpEx 重估項目（依 week_key、symbol 排序）。

    讀取失敗拋出例外。
    """
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(
            f"""
            SELECT mode, symbol, week_key, flagged_trade_date, weekly_call_wall,
                   ex_weekly_call_wall, monthly_expiry, status, result_json
            FROM push_engine_opex_reeval
            WHERE mode = ? AND status IN ({placeholders})
            ORDER BY week_key, symbol
            """,  # nosec B608 — 佔位符數量由 statuses 長度產生，值仍參數化
            (mode, *statuses),
        ).fetchall()
    finally:
        conn.close()
    return [
        OpexReevalItem(
            mode=str(r[0]),
            symbol=str(r[1]),
            week_key=str(r[2]),
            flagged_trade_date=str(r[3]),
            weekly_call_wall=r[4],
            ex_weekly_call_wall=r[5],
            monthly_expiry=r[6],
            status=str(r[7]),
            result_json=r[8],
        )
        for r in rows
    ]


def _row_to_sto_cap(row: Sequence[Any]) -> StoCapRecord:
    """將資料庫查詢列轉換為 `StoCapRecord`。"""
    bucket_raw = str(row[6])
    status_raw = str(row[7])
    if bucket_raw not in _STO_DTE_BUCKETS:
        raise ValueError(f"未知的 STO DTE 分桶: {bucket_raw}")
    if status_raw not in _STO_ALL_STATUSES:
        raise ValueError(f"未知的 STO 狀態: {status_raw}")
    return StoCapRecord(
        symbol=str(row[0]),
        expiry=str(row[1]),
        strike=float(row[2]),
        opt_type=str(row[3]),
        detected_trade_date=str(row[4]),
        dte_at_detection=int(row[5]),
        dte_bucket=cast(StoDteBucket, bucket_raw),
        status=cast(StoCapStatus, status_raw),
        sto_volume=int(row[8]),
        prev_day_oi=int(row[9]),
        post_market_is_sto=None if row[10] is None else bool(row[10]),
        next_day_oi=None if row[11] is None else int(row[11]),
        oi_delta=None if row[12] is None else int(row[12]),
        confirmed_trade_date=None if row[13] is None else str(row[13]),
    )


def _query_sto_caps(
    mode: str,
    statuses: Sequence[StoCapStatus],
    symbol: Optional[str] = None,
) -> list[StoCapRecord]:
    """依模式、狀態清單與可選標的查詢 STO 物理封頂紀錄。"""
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    query = f"""
        SELECT symbol, expiry, strike, opt_type, detected_trade_date,
               dte_at_detection, dte_bucket, status, sto_volume, prev_day_oi,
               post_market_is_sto, next_day_oi, oi_delta, confirmed_trade_date
        FROM push_engine_sto_caps
        WHERE mode = ? AND status IN ({placeholders})
    """
    params: list[Any] = [mode, *statuses]
    if symbol is not None:
        query += " AND symbol = ?"
        params.append(symbol.strip().upper())
    query += " ORDER BY symbol, expiry, strike, opt_type"
    conn = get_read_connection()
    try:
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        rows = conn.execute(query, tuple(params)).fetchall()  # nosec B608 — 佔位符數量由 statuses 長度產生，值仍參數化
    finally:
        conn.close()
    return [_row_to_sto_cap(r) for r in rows]


def get_active_sto_caps(mode: str, symbol: Optional[str] = None) -> list[StoCapRecord]:
    """讀取尚未解除（非 CLEARED）的 STO 物理封頂紀錄。"""
    return _query_sto_caps(mode, _STO_ACTIVE_STATUSES, symbol=symbol)


def get_confirmed_sto_caps(
    mode: str, symbol: Optional[str] = None
) -> list[StoCapRecord]:
    """讀取已通過兩階段驗證（CONFIRMED_HARD_CAP）的硬封頂紀錄。"""
    return _query_sto_caps(mode, ("CONFIRMED_HARD_CAP",), symbol=symbol)


def get_pending_oi_sto_caps(
    mode: str, symbol: Optional[str] = None
) -> list[StoCapRecord]:
    """讀取待次日開盤前 OI 驗證（PENDING_NEXT_DAY_OI）的紀錄。"""
    return _query_sto_caps(mode, ("PENDING_NEXT_DAY_OI",), symbol=symbol)


def get_ch4_meta(user_id: int, mode: str, symbol: str) -> Optional[Ch4Meta]:
    """讀取單一使用者的通道 4 持倉中繼資料；不存在回 None。"""
    conn = get_read_connection()
    try:
        row = conn.execute(
            """
            SELECT symbol, stop_price, breakeven_locked, high_price_bridge,
                   catalyst_summary
            FROM push_engine_ch4_meta
            WHERE user_id = ? AND mode = ? AND symbol = ?
            """,
            (user_id, mode, symbol.strip().upper()),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return Ch4Meta(
        symbol=str(row[0]),
        stop_price=None if row[1] is None else float(row[1]),
        breakeven_locked=bool(row[2]),
        high_price_bridge=None if row[3] is None else float(row[3]),
        catalyst_summary=None if row[4] is None else str(row[4]),
    )


# ---------------------------------------------------------------------------
# 寫入（async，經單一寫入者）
# ---------------------------------------------------------------------------


async def increment_active_trades(user_id: int, mode: str, session_date: str) -> None:
    """當日進行中交易數 +1；跨日時重置為 1 並清除停損旗標。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_daily_state
            (user_id, mode, trade_date, active_trades_today,
             has_long_stopout_today, updated_at)
        VALUES (?, ?, ?, 1, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode) DO UPDATE SET
            active_trades_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN active_trades_today + 1 ELSE 1 END,
            has_long_stopout_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN has_long_stopout_today ELSE 0 END,
            trade_date = excluded.trade_date,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, session_date),
    )


async def claim_active_trade(
    user_id: int, mode: str, session_date: str, cap: int
) -> bool:
    """原子認領一筆當日額度：計數 < cap（或跨日）才 +1；回傳 False 代表已滿。

    寫入失敗一律拋出，呼叫端須 fail-closed（不推播）。跨日語意同 increment。
    """
    if cap < 1:
        return False
    rowcount = await execute_write_rowcount_async(
        """
        INSERT INTO push_engine_daily_state
            (user_id, mode, trade_date, active_trades_today,
             has_long_stopout_today, updated_at)
        VALUES (?, ?, ?, 1, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode) DO UPDATE SET
            active_trades_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN active_trades_today + 1 ELSE 1 END,
            has_long_stopout_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN has_long_stopout_today ELSE 0 END,
            trade_date = excluded.trade_date,
            updated_at = CURRENT_TIMESTAMP
        WHERE trade_date <> excluded.trade_date OR active_trades_today < ?
        """,
        (user_id, mode, session_date, cap),
    )
    return rowcount == 1


async def release_active_trade(user_id: int, mode: str, session_date: str) -> None:
    """退回一筆認領（卡片未送出）；計數不低於 0，跨日不動。"""
    await execute_write_async(
        """
        UPDATE push_engine_daily_state
        SET active_trades_today = active_trades_today - 1,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND trade_date = ?
            AND active_trades_today > 0
        """,
        (user_id, mode, session_date),
    )


async def mark_long_stopout(user_id: int, mode: str, session_date: str) -> None:
    """標記當日已有多方停損；跨日時重置計數為 0。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_daily_state
            (user_id, mode, trade_date, active_trades_today,
             has_long_stopout_today, updated_at)
        VALUES (?, ?, ?, 0, 1, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode) DO UPDATE SET
            active_trades_today = CASE
                WHEN trade_date = excluded.trade_date
                THEN active_trades_today ELSE 0 END,
            has_long_stopout_today = 1,
            trade_date = excluded.trade_date,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, session_date),
    )


async def upsert_engine_position(
    user_id: int, mode: str, position: EnginePosition
) -> None:
    """新增或更新引擎持倉；更新時保留原 opened_at。非有限值一律存 NULL。"""
    _validate_ch4_path(position.ch4_path)
    _validate_position_tier(position.position_tier)
    await execute_write_async(
        """
        INSERT INTO push_engine_positions
            (user_id, mode, symbol, channel, stage, shares, avg_cost, capital_pct,
             breakout_wall, opened_trade_date, ch4_path, stop_price,
             call_wall_at_entry, put_wall_at_entry, entry_low, source,
             entry_card_id, breakeven_notified_date, position_tier, opened_at,
             updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode, symbol) DO UPDATE SET
            channel = excluded.channel,
            stage = excluded.stage,
            shares = excluded.shares,
            avg_cost = excluded.avg_cost,
            capital_pct = excluded.capital_pct,
            breakout_wall = excluded.breakout_wall,
            opened_trade_date = excluded.opened_trade_date,
            ch4_path = excluded.ch4_path,
            stop_price = excluded.stop_price,
            call_wall_at_entry = excluded.call_wall_at_entry,
            put_wall_at_entry = excluded.put_wall_at_entry,
            entry_low = excluded.entry_low,
            source = excluded.source,
            entry_card_id = excluded.entry_card_id,
            breakeven_notified_date = excluded.breakeven_notified_date,
            position_tier = excluded.position_tier,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            user_id,
            mode,
            position.symbol.upper(),
            position.channel,
            position.stage,
            _finite_or_none(position.shares),
            _finite_or_none(position.avg_cost),
            _finite_or_none(position.capital_pct),
            _finite_or_none(position.breakout_wall),
            position.opened_trade_date,
            position.ch4_path,
            _finite_or_none(position.stop_price),
            _finite_or_none(position.call_wall_at_entry),
            _finite_or_none(position.put_wall_at_entry),
            _finite_or_none(position.entry_low),
            position.source,
            position.entry_card_id,
            position.breakeven_notified_date,
            position.position_tier,
        ),
    )


async def record_rule_activation(mode: str, rule_key: str, trade_date: str) -> None:
    """記錄規則啟用的交易日；首次寫入為準，之後不覆寫。"""
    _validate_mode(mode)
    await execute_write_async(
        """
        INSERT OR IGNORE INTO push_engine_rule_activation
            (mode, rule_key, activated_trade_date)
        VALUES (?, ?, ?)
        """,
        (mode, rule_key, trade_date),
    )


async def set_ema21_reminder(
    user_id: int, mode: str, symbol: str, streak_start: str
) -> int:
    """記錄已送達 21 EMA 提醒的跌破段起始日（只改這一欄），回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET ema21_reminder_streak_start = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
        """,
        (streak_start, user_id, mode, symbol.upper()),
    )


async def set_ema21_exempt_through(
    user_id: int, mode: str, symbol: str, trade_date: str
) -> int:
    """記錄豁免跌破段最後確認仍在 21 EMA 下方的交易日（只改這一欄），回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET ema21_exempt_through = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
        """,
        (trade_date, user_id, mode, symbol.upper()),
    )


async def mark_partial_profit_notified(
    user_id: int, mode: str, symbol: str, trade_date: str
) -> int:
    """記錄部分停利建議卡已送達（只改這一欄、首次寫入為準），回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET partial_profit_notified_date = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
          AND partial_profit_notified_date IS NULL
        """,
        (trade_date, user_id, mode, symbol.upper()),
    )


async def set_space_evaluation(
    user_id: int, mode: str, symbol: str, streak: int, trade_date: str
) -> int:
    """寫入本交易日的空間耗盡天數（同一交易日首次寫入為準），回傳受影響筆數。

    天數 <= 1 代表重新起算或歸零，一併清除通知日。
    """
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET space_exhausted_streak = ?,
            space_last_eval_date = ?,
            space_notified_date = CASE WHEN ? <= 1 THEN NULL
                                       ELSE space_notified_date END,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
          AND space_last_eval_date IS NOT ?
        """,
        (streak, trade_date, streak, user_id, mode, symbol.upper(), trade_date),
    )


async def mark_space_notified(
    user_id: int, mode: str, symbol: str, trade_date: str
) -> int:
    """記錄優先輪動候選通知已送達（只改這一欄），回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET space_notified_date = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
        """,
        (trade_date, user_id, mode, symbol.upper()),
    )


async def set_ema8_below_streak(
    user_id: int, mode: str, symbol: str, streak: int, trade_date: str
) -> int:
    """寫入本交易日的 8 EMA 連續跌破天數（同一交易日首次寫入為準）。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_positions
        SET ema8_below_streak = ?, ema8_eval_date = ?, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND mode = ? AND symbol = ?
          AND ema8_eval_date IS NOT ?
        """,
        (streak, trade_date, user_id, mode, symbol.upper(), trade_date),
    )


async def remove_engine_position(user_id: int, mode: str, symbol: str) -> int:
    """移除引擎持倉，回傳刪除筆數。"""
    return await execute_write_rowcount_async(
        "DELETE FROM push_engine_positions "
        "WHERE user_id = ? AND mode = ? AND symbol = ?",
        (user_id, mode, symbol.upper()),
    )


async def set_cc_flag(user_id: int, mode: str, symbol: str, active: bool) -> None:
    """設定標的的備兌買權旗標。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_cc_flags
            (user_id, mode, symbol, has_active_cc, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode, symbol) DO UPDATE SET
            has_active_cc = excluded.has_active_cc,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, mode, symbol.upper(), 1 if active else 0),
    )


async def set_cooldown(
    user_id: int, mode: str, key: str, rank: int, until_utc: datetime
) -> None:
    """設定冷卻（覆寫既有紀錄）。"""
    await execute_write_async(
        """
        INSERT INTO push_engine_cooldown
            (user_id, mode, cooldown_key, signal_rank, cooldown_until)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, mode, cooldown_key) DO UPDATE SET
            signal_rank = excluded.signal_rank,
            cooldown_until = excluded.cooldown_until
        """,
        (user_id, mode, key, rank, _format_utc(until_utc)),
    )


async def schedule_action(
    user_id: int,
    mode: str,
    symbol: str,
    action_kind: str,
    reason: Optional[str],
    created_trade_date: str,
    execute_trade_date: str,
) -> bool:
    """排入動作（INSERT OR IGNORE）；已存在相同唯一鍵時回 False。"""
    rowcount = await execute_write_rowcount_async(
        """
        INSERT OR IGNORE INTO push_engine_scheduled_actions
            (user_id, mode, symbol, action_kind, reason,
             created_trade_date, execute_trade_date)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            mode,
            symbol.upper(),
            action_kind,
            reason,
            created_trade_date,
            execute_trade_date,
        ),
    )
    return rowcount > 0


async def update_action_status(action_id: int, status: str) -> int:
    """更新排程動作狀態，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_scheduled_actions
        SET status = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (status, action_id),
    )


async def update_action_reason(action_id: int, reason: str) -> int:
    """改寫仍為 PENDING 的排程動作內容，回傳受影響筆數（其他狀態不動、回 0）。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_scheduled_actions
        SET reason = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND status = ?
        """,
        (reason, action_id, ACTION_STATUS_PENDING),
    )


async def log_dry_run(entry: DryRunLogEntry) -> bool:
    """寫入乾跑決策日誌；成功回 True，失敗只記 log 並回 False，不中斷主流程。"""
    try:
        await execute_write_async(
            """
            INSERT INTO push_engine_dry_run_log
                (user_id, trade_date, event_kind, channel, symbol, priority,
                 regime, verdict, reasons_json, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.user_id,
                entry.trade_date,
                entry.event_kind,
                entry.channel,
                entry.symbol.upper() if entry.symbol else None,
                entry.priority,
                entry.regime,
                entry.verdict,
                json.dumps(list(entry.reasons), ensure_ascii=False),
                (
                    json.dumps(dict(entry.payload), ensure_ascii=False, default=str)
                    if entry.payload is not None
                    else None
                ),
            ),
        )
        return True
    except Exception as e:
        logger.error(
            f"寫入推播引擎乾跑日誌失敗 (event={entry.event_kind}, symbol={entry.symbol}): {e}"
        )
        return False


async def purge_stale_dry_run_log(retention_days: int = 90) -> int:
    """刪除交易日早於（美東今日 − `retention_days` 天）的乾跑日誌列。

    回傳刪除列數；`retention_days` 小於 1 不刪除任何列；失敗只記 log 並回 0。
    """
    if retention_days < 1:
        return 0
    try:
        cutoff = (
            datetime.now(ZoneInfo("America/New_York")).date()
            - timedelta(days=retention_days)
        ).isoformat()
        return await execute_write_rowcount_async(
            "DELETE FROM push_engine_dry_run_log WHERE trade_date < ?", (cutoff,)
        )
    except Exception as e:
        logger.error(f"推播引擎乾跑日誌保留期清理失敗: {type(e).__name__}")
        return 0


async def add_opex_reeval_item(
    mode: str,
    symbol: str,
    week_key: str,
    flagged_trade_date: str,
    weekly_call_wall: Optional[float],
    ex_weekly_call_wall: Optional[float],
    monthly_expiry: Optional[str],
) -> bool:
    """加入 OpEx 重估清單；新增回 True、已存在回 False。寫入錯誤拋出。"""
    if mode not in (MODE_DRY_RUN, MODE_LIVE):
        raise ValueError(f"未知的 mode: {mode}")
    rowcount = await execute_write_rowcount_async(
        """
        INSERT OR IGNORE INTO push_engine_opex_reeval
            (mode, symbol, week_key, flagged_trade_date, weekly_call_wall,
             ex_weekly_call_wall, monthly_expiry)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mode,
            symbol.upper(),
            week_key,
            flagged_trade_date,
            _finite_or_none(weekly_call_wall),
            _finite_or_none(ex_weekly_call_wall),
            monthly_expiry,
        ),
    )
    return rowcount > 0


async def archive_opex_reeval_week(mode: str, week_key: str) -> int:
    """將該週 PENDING 項目改為 ARCHIVED，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'ARCHIVED', updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND week_key = ? AND status = 'PENDING'
        """,
        (mode, week_key),
    )


async def complete_opex_reeval_item(
    mode: str, symbol: str, week_key: str, result_json: str
) -> int:
    """將 ARCHIVED 項目改為 DONE 並寫入結果，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'DONE', result_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND symbol = ? AND week_key = ? AND status = 'ARCHIVED'
        """,
        (result_json, mode, symbol.upper(), week_key),
    )


async def expire_opex_reeval_items(mode: str, before_week_key: str) -> int:
    """將早於 before_week_key 的未完成項目改為 EXPIRED，回傳受影響筆數。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_opex_reeval
        SET status = 'EXPIRED', updated_at = CURRENT_TIMESTAMP
        WHERE mode = ? AND week_key < ? AND status IN ('PENDING', 'ARCHIVED')
        """,
        (mode, before_week_key),
    )


async def upsert_sto_cap(mode: str, record: StoCapRecord) -> None:
    """新增或更新 STO 物理封頂驗證狀態紀錄。"""
    _validate_mode(mode)
    if not math.isfinite(record.strike) or record.strike <= 0:
        raise ValueError(f"STO 履約價必須為正有限數值，收到: {record.strike!r}")
    post_market_val: Optional[int] = (
        None
        if record.post_market_is_sto is None
        else (1 if record.post_market_is_sto else 0)
    )
    await execute_write_async(
        """
        INSERT INTO push_engine_sto_caps
            (mode, symbol, expiry, strike, opt_type, detected_trade_date,
             dte_at_detection, dte_bucket, status, sto_volume, prev_day_oi,
             post_market_is_sto, next_day_oi, oi_delta, confirmed_trade_date,
             unlocked_at, updated_at)
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            CASE WHEN ? = 'CLEARED' THEN CURRENT_TIMESTAMP ELSE NULL END,
            CURRENT_TIMESTAMP
        )
        ON CONFLICT(mode, symbol, expiry, strike, opt_type) DO UPDATE SET
            detected_trade_date = excluded.detected_trade_date,
            dte_at_detection = excluded.dte_at_detection,
            dte_bucket = excluded.dte_bucket,
            status = excluded.status,
            sto_volume = excluded.sto_volume,
            prev_day_oi = excluded.prev_day_oi,
            post_market_is_sto = excluded.post_market_is_sto,
            next_day_oi = excluded.next_day_oi,
            oi_delta = excluded.oi_delta,
            confirmed_trade_date = excluded.confirmed_trade_date,
            unlocked_at = CASE
                WHEN excluded.status = 'CLEARED'
                THEN COALESCE(push_engine_sto_caps.unlocked_at, CURRENT_TIMESTAMP)
                ELSE NULL
            END,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            mode,
            record.symbol.strip().upper(),
            record.expiry.strip(),
            float(record.strike),
            record.opt_type.strip().upper() or "CALL",
            record.detected_trade_date.strip(),
            int(record.dte_at_detection),
            record.dte_bucket,
            record.status,
            int(record.sto_volume),
            int(record.prev_day_oi),
            post_market_val,
            record.next_day_oi,
            record.oi_delta,
            record.confirmed_trade_date,
            record.status,
        ),
    )


async def unlock_weekly_sto_caps(mode: str, symbol: Optional[str] = None) -> int:
    """週五收盤解鎖短週期（WEEKLY_PIN_NOISE 與 INTRAWEEK_PRESSURE）紀錄，回傳受影響筆數。"""
    _validate_mode(mode)
    if symbol is None:
        return await execute_write_rowcount_async(
            """
            UPDATE push_engine_sto_caps
            SET status = 'CLEARED',
                unlocked_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE mode = ?
              AND status IN ('WEEKLY_PIN_NOISE', 'INTRAWEEK_PRESSURE')
            """,
            (mode,),
        )
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_sto_caps
        SET status = 'CLEARED',
            unlocked_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE mode = ?
          AND symbol = ?
          AND status IN ('WEEKLY_PIN_NOISE', 'INTRAWEEK_PRESSURE')
        """,
        (mode, symbol.strip().upper()),
    )


async def upsert_ch4_meta(user_id: int, mode: str, meta: Ch4Meta) -> None:
    """新增或更新通道 4 持倉中繼資料；非有限浮點數轉為 NULL。"""
    _validate_mode(mode)
    await execute_write_async(
        """
        INSERT INTO push_engine_ch4_meta
            (user_id, mode, symbol, stop_price, breakeven_locked,
             high_price_bridge, catalyst_summary, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, mode, symbol) DO UPDATE SET
            stop_price = excluded.stop_price,
            breakeven_locked = excluded.breakeven_locked,
            high_price_bridge = excluded.high_price_bridge,
            catalyst_summary = excluded.catalyst_summary,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            user_id,
            mode,
            meta.symbol.strip().upper(),
            _finite_or_none(meta.stop_price),
            1 if meta.breakeven_locked else 0,
            _finite_or_none(meta.high_price_bridge),
            meta.catalyst_summary,
        ),
    )


async def remove_ch4_meta(user_id: int, mode: str, symbol: str) -> int:
    """移除通道 4 持倉中繼資料，回傳刪除筆數。"""
    _validate_mode(mode)
    return await execute_write_rowcount_async(
        "DELETE FROM push_engine_ch4_meta "
        "WHERE user_id = ? AND mode = ? AND symbol = ?",
        (user_id, mode, symbol.strip().upper()),
    )


# ---------------------------------------------------------------------------
# P1 進場卡帳本與持倉同步
# ---------------------------------------------------------------------------

_INSERT_ENTRY_CARD_COLUMNS = """
    (user_id, mode, symbol, channel, stage, ch4_path, source, entry_price,
     stop_price, target_shares, call_wall_at_entry, put_wall_at_entry,
     breakout_wall, entry_low, sent_trade_date, position_tier)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


async def record_entry_card(user_id: int, mode: str, card: EntryCard) -> None:
    """寫入進場卡；同一唯一鍵則更新內容，保留 consumed_at。"""
    params = _entry_card_params(user_id, mode, card)
    await execute_write_async(
        "INSERT INTO push_engine_entry_cards"
        + _INSERT_ENTRY_CARD_COLUMNS
        + """
        ON CONFLICT(user_id, mode, symbol, channel, stage, sent_trade_date)
        DO UPDATE SET
            ch4_path = excluded.ch4_path,
            source = excluded.source,
            entry_price = excluded.entry_price,
            stop_price = excluded.stop_price,
            target_shares = excluded.target_shares,
            call_wall_at_entry = excluded.call_wall_at_entry,
            put_wall_at_entry = excluded.put_wall_at_entry,
            breakout_wall = excluded.breakout_wall,
            entry_low = excluded.entry_low,
            position_tier = COALESCE(
                excluded.position_tier, push_engine_entry_cards.position_tier
            ),
            updated_at = CURRENT_TIMESTAMP
        """,
        params,
    )


async def insert_entry_card_if_absent(user_id: int, mode: str, card: EntryCard) -> bool:
    """僅在唯一鍵不存在時寫入進場卡；有寫入才回 True。"""
    params = _entry_card_params(user_id, mode, card)
    rowcount = await execute_write_rowcount_async(
        "INSERT OR IGNORE INTO push_engine_entry_cards" + _INSERT_ENTRY_CARD_COLUMNS,
        params,
    )
    return rowcount == 1


def get_unconsumed_entry_cards(
    user_id: int, mode: str, since_trade_date: str
) -> list[EntryCard]:
    """讀取自 since_trade_date 起尚未消化的進場卡（新到舊）；讀取失敗一律拋出。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, channel, stage, sent_trade_date, source, ch4_path,
                   entry_price, stop_price, target_shares, call_wall_at_entry,
                   put_wall_at_entry, breakout_wall, entry_low, id, consumed_at,
                   position_tier
            FROM push_engine_entry_cards
            WHERE user_id = ? AND mode = ? AND consumed_at IS NULL
                AND sent_trade_date >= ?
            ORDER BY sent_trade_date DESC, id DESC
            """,
            (user_id, mode, since_trade_date),
        ).fetchall()
    finally:
        conn.close()
    return [EntryCard(*row) for row in rows]


def get_ch1_add_on_cards(
    user_id: int, mode: str, symbol: str, after_card_id: int
) -> list[EntryCard]:
    """讀取 Tier 1 加碼卡（stage >= 2 且 id > after_card_id，含已消化，新到舊）。

    讀取失敗一律拋出。
    """
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, channel, stage, sent_trade_date, source, ch4_path,
                   entry_price, stop_price, target_shares, call_wall_at_entry,
                   put_wall_at_entry, breakout_wall, entry_low, id, consumed_at,
                   position_tier
            FROM push_engine_entry_cards
            WHERE user_id = ? AND mode = ? AND symbol = ? AND channel = ?
                AND stage >= 2 AND id > ?
            ORDER BY sent_trade_date DESC, id DESC
            """,
            (user_id, mode, symbol.strip().upper(), CHANNEL_CH1, after_card_id),
        ).fetchall()
    finally:
        conn.close()
    return [EntryCard(*row) for row in rows]


def get_entry_cards_by_id(
    user_id: int, mode: str, card_ids: Iterable[int]
) -> dict[int, EntryCard]:
    """依 id 讀取帳本卡（含已消化）；讀取失敗一律拋出。"""
    ids = sorted({int(i) for i in card_ids})
    result: dict[int, EntryCard] = {}
    if not ids:
        return result
    conn = get_read_connection()
    try:
        for card_id in ids:
            row = conn.execute(
                """
                SELECT symbol, channel, stage, sent_trade_date, source, ch4_path,
                       entry_price, stop_price, target_shares, call_wall_at_entry,
                       put_wall_at_entry, breakout_wall, entry_low, id, consumed_at,
                   position_tier
                FROM push_engine_entry_cards
                WHERE user_id = ? AND mode = ? AND id = ?
                """,
                (user_id, mode, card_id),
            ).fetchone()
            if row is not None:
                result[card_id] = EntryCard(*row)
    finally:
        conn.close()
    return result


def get_entry_card_keys(
    user_id: int, mode: str, since_trade_date: str
) -> set[tuple[str, str, int, str]]:
    """讀取自 since_trade_date 起帳本的唯一鍵（含已消化）；讀取失敗一律拋出。

    鍵為 (symbol 大寫, channel, stage, sent_trade_date)。
    """
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT symbol, channel, stage, sent_trade_date
            FROM push_engine_entry_cards
            WHERE user_id = ? AND mode = ? AND sent_trade_date >= ?
            """,
            (user_id, mode, since_trade_date),
        ).fetchall()
    finally:
        conn.close()
    return {(str(r[0]).upper(), str(r[1]), int(r[2]), str(r[3])) for r in rows}


async def mark_entry_card_consumed(card_id: int) -> int:
    """標記進場卡已消化；回傳影響筆數（已消化或不存在為 0）。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_entry_cards
        SET consumed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND consumed_at IS NULL
        """,
        (card_id,),
    )


async def unconsume_entry_card(card_id: int) -> int:
    """撤銷消化標記；回傳影響筆數（未消化或不存在為 0）。"""
    return await execute_write_rowcount_async(
        """
        UPDATE push_engine_entry_cards
        SET consumed_at = NULL, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND consumed_at IS NOT NULL
        """,
        (card_id,),
    )


_T1_MALFORMED_WARNED: BoundedCache = BoundedCache(max_size=256)


def get_t1_p1_sends(
    user_id: int, since_trade_date: str, *, skip_unknown: bool = False
) -> list[T1P1Send]:
    """讀取自 since_trade_date 起的 T+1 P1 實推紀錄（唯讀，新到舊）。

    讀取失敗拋出例外；紀錄對不到事件（標的未知）預設同樣拋出，不得當成沒有紀錄。
    skip_unknown=True（僅持倉同步使用）：略過對不到標的的畸形列，
    每個（使用者, 起算日）每個程序只記一則 WARNING。
    """
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT e.symbol, s.sent_et_date, e.old_wall, e.close
            FROM wall_break_t1_sent AS s
            LEFT JOIN wall_break_events AS e ON e.id = s.event_id
            WHERE s.user_id = ? AND s.tier = 'P1' AND s.sent_et_date >= ?
            ORDER BY s.sent_et_date DESC
            """,
            (user_id, since_trade_date),
        ).fetchall()
    finally:
        conn.close()
    bad = sum(1 for row in rows if not row[0])
    if bad:
        if not skip_unknown:
            raise ValueError("T+1 推送紀錄對不到事件標的")
        warn_key = (user_id, since_trade_date)
        if warn_key not in _T1_MALFORMED_WARNED:
            _T1_MALFORMED_WARNED[warn_key] = True
            logger.warning(
                f"[PushEngineState] 使用者 {user_id} 有 {bad} 筆 T+1 推送紀錄"
                f"對不到事件標的，已略過（起算日 {since_trade_date}）"
            )
        rows = [row for row in rows if row[0]]
    return [
        T1P1Send(
            symbol=str(row[0]).upper(),
            sent_trade_date=str(row[1]),
            old_wall=_finite_or_none(row[2]),
            event_close=_finite_or_none(row[3]),
        )
        for row in rows
    ]


async def remove_cc_flag(user_id: int, mode: str, symbol: str) -> int:
    """刪除標的的備兌買權旗標，回傳刪除筆數。"""
    return await execute_write_rowcount_async(
        "DELETE FROM push_engine_cc_flags "
        "WHERE user_id = ? AND mode = ? AND symbol = ?",
        (user_id, mode, symbol.upper()),
    )
