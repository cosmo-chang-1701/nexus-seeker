"""推播引擎 v2.2：Long Call 的出場與第 1 批進場接線。

由 `PushEngineDryRunCog` 建立並呼叫；只建議、永不下單。即時私訊一律經宿主 Cog 的
`_gate_and_record`，是否推播只由使用者的 `/notif_settings` 頻道開關控制。

進場（`run_entry`）：只在進場窗 [10:45, 11:15) ET 對自選標的評估，任何輸入缺值、過期或
讀取失敗一律不出卡；現金情境 A 或未知不出卡。先寫 `PENDING` 列（凍結失效線）再送卡，
確定未送出才刪除該列。送卡前以即時報價（不讀快照）重查入選合約，並以即時報價重跑
所有與權利金相關的檢查；即時報價缺失或單邊不出卡、本日進場窗內可重試。

出場行為說明：
- 部位以 `get_trade_positions_strict` ＋ `group_long_calls` 取得（避險部位不算）。任一
  讀取失敗都視為「未知」：不結案、不取消排程，下一輪重試；盤後最後一輪仍失敗時通知
  狀態表或記憶體中已知有部位的使用者。
- 狀態表同步：`PENDING` 卡先比對登記部位（待登記期到送出日的次一交易日，履約價不同
  也歸屬該卡並沿用失效線），其餘建為 `OBSERVED`；連續 2 次成功同步確認不存在才結案。
- 本模組出卡的部位發 P0（硬停損／結構失效另排次一交易日首輪窗）；其他已登記部位只發
  P2 每日提醒、不排程。狀態表讀不到時一律走 P2 提醒，不靜默。
- 今日已排定平倉且首輪執行窗未結束時，不另發排程類出場卡、也不再排程。
- 未確認送達的平倉決策保留到當日結束前逐輪重送（不因下一輪規則不再成立而消失），
  直到送達、頻道關閉或確認部位已不在；盤後仍送不出的即時 `CLOSE_ALL` 改排次一交易日。
- 排定的執行卡送出前查無部位，須在不同輪次連續 2 次確認不存在才取消排程；未確認前保持
  未結案、逐輪重試（合約重新出現即送卡；過了執行窗由逾期補發接手）。讀取失敗不計。
- 排程平倉只有確認送達才改狀態：P0 頻道關閉時列維持未結案，逾期補發不設回看上限，
  重開後送出。
- `CARD` 部位的全數平倉出場卡因 P0 頻道關閉未送出時記於狀態列（跨重啟）；重開後由
  正規時段的出場階段補發，附原觸發時間與原因；部位確認移除即隨結案取消。
- 全數平倉指示（即時出場卡、排程執行卡、逾期補發卡）送達後記於狀態列；部位仍登記時，
  次一交易日起每日一張 P0，直到結案（連續兩次確認不存在）。同日已有其他全數平倉卡不重複。
- 持倉合約報價先即時抓取，失敗才回退一般路徑（可讀 Edge Snapshot）。
- `run_exits` 僅正規交易時段，每合約約 30 分鐘評估一次，未確認送達者下一輪重試；盤中
  沒有 RTH 收盤價，結構失效僅在 `run_verify`（收盤後驗證視窗）判定。
- 市場資料載入有單一項目與整階段時限；缺值一律為 None，不補 0。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Optional, TypeVar

import market_time
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.push_engine_embeds import (
    build_push_p0_embed,
    build_push_p1_embed,
    build_push_p2_embed,
    build_push_schedule_embed,
)
from cogs.trading.push_engine_ch1 import (
    _EXCLUDED,
    _classify_pin,
    _confirmed_mdd_level,
    _earnings_date,
    _note_cash_scenario,
)
from database import long_call_state
from database import push_engine_state as push_state
from database.long_call_state import LongCallState
from database.notification_channels import NotificationKey
from database.portfolio import get_trade_positions_strict
from database.watchlist import get_all_watchlist
from market_analysis.index_microstructure import fetch_symbol_gex_metrics
from market_analysis.push_engine.card_payload import (
    CardRefused,
    P0CardPayload,
    P1CardPayload,
    P2CardPayload,
)
from market_analysis.push_engine.cc_close_schedule import (
    cc_action_symbol,
    next_trading_day,
)
from market_analysis.push_engine.clock import (
    ET_TZ,
    EXECUTION_ET,
    format_utc8,
    is_half_day,
    post_close_scan_time,
)
from market_analysis.push_engine.common import GEX_MAX_AGE_MINUTES
from market_analysis.push_engine.dte5_wall import select_dte5_expiries
from market_analysis.push_engine.long_call_cards import (
    LongCallActionStage,
    build_long_call_action_card,
    build_long_call_entry_card,
    build_long_call_exit_card,
    build_long_call_notice_card,
    without_schedule_wording,
)
from market_analysis.push_engine.long_call_contract_screen import (
    LongCallCandidate,
    LongCallPick,
    screen_long_call_candidates,
)
from market_analysis.push_engine.long_call_exits import (
    LONG_CALL_TIME_STOP_HARD_DTE,
    LONG_CALL_TIME_STOP_SOFT_DTE,
    LongCallExitDecision,
    LongCallPositionInputs,
    evaluate_long_call_exit,
    next_first_round_window,
)
from market_analysis.push_engine.long_call_gate import (
    LONG_CALL_EARNINGS_BLOCK_DAYS,
    LONG_CALL_SKEW_MAX_PERCENTILE,
    LongCallCaps,
    LongCallMarketInputs,
    LongCallSymbolInputs,
    evaluate_long_call_budget,
    evaluate_long_call_market_gate,
    evaluate_long_call_symbol_filters,
    is_within_long_call_entry_window,
)
from market_analysis.push_engine.silence_gate import (
    LONG_CALL_CHANNEL,
    Priority,
    SignalKind,
    SignalRequest,
    active_macro_blackout,
)
from market_analysis.sentiment.max_pain import get_unified_max_pain
from services import market_data_service, mdd_guard_service
from services.account_snapshot import load_account_snapshot
from services.bounded_cache import BoundedCache
from services.core_rotation_target_tracker import load_funding_ledger, unreflected_legs
from services.dte5_wall_service import load_entry_call_wall
from services.intraday_scanner_gate import filter_scanner_users
from services.long_call_inputs_service import (
    LongCallBook,
    LongCallGrouping,
    LongCallPosition,
    classify_overhead_swamp,
    group_long_calls,
    load_contract_mark,
    load_daily_momentum_pair,
    load_entry_candidates,
    load_ivr,
    load_live_candidate,
    resolve_invalidation,
)

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick
    from services.push_engine_ch1_inputs import Ch1MarketSnapshot

logger = logging.getLogger(__name__)

T = TypeVar("T")

MODE = push_state.MODE_DRY_RUN
EVENT_LONG_CALL_EXIT = "LONG_CALL_EXIT"
EVENT_LONG_CALL_ACTION = "LONG_CALL_ACTION"
EVENT_LONG_CALL_NOTICE = "LONG_CALL_NOTICE"
EVAL_INTERVAL = timedelta(minutes=30)
# tick 時間戳的抖動不得讓到期合約整整延後一個 tick
EVAL_DUE_SLACK = timedelta(seconds=60)
# 與宿主 tick 間距相同，用來判定驗證視窗的最後一輪
TICK_SPACING = timedelta(minutes=5)
# 單一 tick 內本階段可用於載入市場資料的總秒數；用盡後其餘合約下一輪再評估
TICK_LOAD_BUDGET_SECONDS: float = 90.0
LOAD_TIMEOUT_SECONDS: float = 20.0
MAX_PAIN_MAX_AGE_SECONDS: float = 4 * 3600
# 連續幾次成功同步確認部位不存在才結案
ABSENT_SYNCS_TO_CLOSE = 2
# 查詢未結案排程時涵蓋任何執行日
_ANY_DATE = "9999-12-31"
EVENT_LONG_CALL_ENTRY = "LONG_CALL_ENTRY"
# 進場：每輪最多評估的標的數、整階段時限、單一快照時限（不短於快照自身的預算）
ENTRY_MAX_SYMBOLS_PER_TICK = 8
ENTRY_PHASE_BUDGET_SECONDS: float = 90.0
ENTRY_SNAPSHOT_TIMEOUT_SECONDS: float = 35.0
_SHARES_PER_CONTRACT = 100
# asyncio 計時器可能提早一個時脈解析度觸發
_DEADLINE_SLACK_SECONDS = 0.05
_TIME_BUDGET_REASON = "本輪進場時限用盡，下一輪再評估"
# 只用來向額度函式取得單筆上限的試探權利金
_BUDGET_PROBE_PREMIUM = 0.01
_LINE_SOURCE_LABEL: dict[str, str] = {
    "FLIP": "個股 Gamma Flip",
    "STRUCTURE": "結構失效線",
}

_CLOSE_SEVERITY: dict[str, int] = {"CLOSE_HALF": 1, "CLOSE_ALL": 2}
# 送卡結果：已結案／未確認送達須保留重送／今日排程尚未走完、本輪不處理
_Outcome = Literal["SETTLED", "UNDELIVERED", "DEFERRED"]


@dataclass(frozen=True)
class _Snapshot:
    """一次同步的結果；states 為 None 代表狀態表讀取失敗（未知）。"""

    grouping: LongCallGrouping
    states: Optional[dict[tuple[int, str], LongCallState]]

    def state_for(self, user_id: int, contract: str) -> Optional[LongCallState]:
        return None if self.states is None else self.states.get((user_id, contract))


@dataclass(frozen=True)
class _Held:
    """未確認送達的平倉決策（僅保留到當日）。"""

    trade_date: date
    position: LongCallPosition
    state: Optional[LongCallState]
    decision: LongCallExitDecision
    has_short: bool
    # 本決策首次觸發時刻（重送與同級重評沿用）
    triggered_at: datetime


def _rank(decision: LongCallExitDecision) -> tuple[int, bool]:
    return (
        _CLOSE_SEVERITY.get(decision.action, 0),
        decision.schedule_next_first_round,
    )


def _code(position: LongCallPosition) -> str:
    return cc_action_symbol(position.symbol, position.expiry, position.strike)


def _deferred_key(user_id: int, contract: str, day: str) -> str:
    return f"push_live_long_call_deferred_{user_id}_{contract}_{day}"


def _positive(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _row_symbol(row: object) -> str:
    if not isinstance(row, Mapping):
        return ""
    return str(row.get("symbol") or "").strip().upper()


def _absence_known(grouping: LongCallGrouping, user_id: int, underlying: str) -> bool:
    """找不到合約時能否確定它不存在：有無法辨識或無法解析的列即為未知。"""
    if grouping.orphan_rows:
        return False
    book = grouping.books.get(user_id)
    if book is None:
        return True
    return all(_row_symbol(r) not in ("", underlying) for r in book.unparsed_rows)


def _lookup(
    grouping: LongCallGrouping, user_id: int, contract: str
) -> tuple[Optional[bool], Optional[LongCallPosition], bool]:
    """回傳（是否仍登記；None 為未知, 部位, 同標的是否有賣出 Call）。"""
    underlying = (contract.split() or [""])[0]
    book = grouping.books.get(user_id)
    has_short = book is not None and underlying in book.short_call_symbols
    if book is not None:
        for position in book.positions:
            if _code(position) == contract:
                return True, position, has_short
    known = _absence_known(grouping, user_id, underlying)
    return (False if known else None), None, has_short


def _schedule_window(now: datetime) -> Optional[tuple[datetime, datetime]]:
    try:
        return next_first_round_window(now, market_time.is_nyse_trading_day)
    except Exception as exc:
        logger.warning(f"[LongCall] 找不到下一個首輪執行窗: {exc}")
        return None


class LongCallPhase:
    """Long Call 進出場階段（持有宿主 Cog 以共用閘門、報價與送達判定）。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        self.host = host
        # (使用者, 合約) → 上次完成評估／上次嘗試評估的時刻
        self._evaluated: BoundedCache = BoundedCache(max_size=2048)
        self._attempted: BoundedCache = BoundedCache(max_size=2048)
        # (日期, 使用者, 合約) → 本日盤後完整評估的缺漏欄位
        self._verified: BoundedCache = BoundedCache(max_size=2048)
        # 狀態列 id → 連續成功同步中確認不存在的次數
        self._absent: dict[int, int] = {}
        # 使用者 → 最近一次成功讀取時持有的合約（讀取失敗時的通知對象）
        self._known: dict[int, set[str]] = {}
        # (使用者, 合約) → 未確認送達的平倉決策；本輪已嘗試送出的鍵不在同輪重送
        self._undelivered: dict[tuple[int, str], _Held] = {}
        self._dispatched: set[tuple[int, str]] = set()
        self._held_absent: dict[tuple[int, str], int] = {}
        # 逾期排程：(使用者, 合約) → 連續確認部位不存在的次數
        self._overdue_absent: dict[tuple[int, str], int] = {}
        # 今日排程執行：(使用者, 合約) → (連續確認不存在的次數, 上次計數的輪次時刻)
        self._scheduled_absent: dict[tuple[int, str], tuple[int, datetime]] = {}
        # 未送達的減半決策：連續讀到口數減少的次數
        self._held_reduced: dict[tuple[int, str], int] = {}
        self._entry = _LongCallEntry(self)

    # ── 公開入口 ─────────────────────────────────────────────────────
    async def run_entry(self, tick: _Tick) -> None:
        """第 1 批進場卡；進場窗外直接返回。"""
        await self._entry.run(tick)

    async def run_exits(self, tick: _Tick) -> None:
        """正規交易時段的出場評估與逾期排程補發。"""
        if not self.host._in_regular_session(tick):
            return
        self._dispatched.clear()
        snapshot = await self._sync(tick)
        if snapshot is None:
            await self._resend_undelivered(tick, None)
            return
        books = snapshot.grouping.books
        enabled = await self._enabled(list(books))
        # 先補發：其後同日的出場卡以補發鍵去重
        await self._run_deferred(tick, snapshot, enabled)
        due: list[tuple[datetime, int, str, LongCallBook, LongCallPosition]] = []
        oldest = datetime.min.replace(tzinfo=ET_TZ)
        for user_id, book in books.items():
            if user_id not in enabled:
                continue
            for position in book.positions:
                key = (user_id, _code(position))
                if self._is_due(tick, key):
                    attempted = self._attempted.get(key) or oldest
                    due.append((attempted, user_id, key[1], book, position))
        # 最久未嘗試者優先，避免慢標的長期占用時限
        due.sort(key=lambda item: item[:3])
        deadline = asyncio.get_running_loop().time() + TICK_LOAD_BUDGET_SECONDS
        for _, user_id, contract, book, position in due:
            if asyncio.get_running_loop().time() >= deadline:
                logger.warning("[LongCall] 本輪載入時限用盡，其餘合約下一輪再評估")
                break
            try:
                await self._evaluate_intraday(
                    tick, snapshot, user_id, book, position, deadline
                )
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} {contract} 出場評估失敗")
        await self._resend_undelivered(tick, snapshot)
        try:
            await self._run_overdue(tick, snapshot)
        except Exception:
            logger.exception("[LongCall] 逾期排程處理失敗")
        await self._run_unclosed(tick, snapshot, enabled)

    async def run_verify(self, tick: _Tick) -> None:
        """收盤後驗證：呼叫端保證位於盤後驗證視窗內。"""
        try:
            await self._verify(tick)
        except Exception:
            logger.exception("[LongCall] 收盤後驗證失敗")

    async def deliver_action(
        self,
        tick: _Tick,
        action: push_state.ScheduledAction,
        stage: LongCallActionStage,
    ) -> bool:
        """排程平倉的提醒／執行卡；回傳 False 代表尚未處理完成、視窗內須重試。

        只有確認送達才改排程狀態：頻道關閉時不送卡、列維持未結案，重開後補發。
        """
        reminder = stage == "REMINDER"
        done_status = (
            push_state.ACTION_STATUS_REMINDED
            if reminder
            else push_state.ACTION_STATUS_EXECUTED
        )
        key = (
            f"push_live_long_call_reminder_{action.user_id}_{action.id}_{tick.date_text}"
            if reminder
            else f"push_live_long_call_execution_{action.user_id}_{action.id}_{tick.date_text}"
        )
        try:
            delivered = await self.host._was_delivered(key)
        except Exception:
            return False
        if not delivered:
            try:
                rows = await asyncio.to_thread(get_trade_positions_strict)
                grouping = group_long_calls(rows)
            except Exception as exc:
                logger.warning(f"[LongCall] 讀取部位失敗，排程動作暫不處理: {exc}")
                return False
            held, position, has_short = _lookup(grouping, action.user_id, action.symbol)
            absent_key = (action.user_id, action.symbol)
            if held is None:
                self._scheduled_absent.pop(absent_key, None)
                logger.warning(f"[LongCall] 無法確認 {action.symbol} 是否仍登記")
                return False
            if position is None:
                # 提醒階段單次讀不到不取消（可能正在刪除後重新登記），留待執行階段
                if reminder:
                    logger.info(f"[LongCall] {action.symbol} 目前未登記，略過提醒")
                    return False
                # 單次讀不到不取消；同一輪內的重試不重複計數
                count, counted_at = self._scheduled_absent.get(absent_key, (0, None))
                if counted_at != tick.now_et:
                    count += 1
                    self._scheduled_absent[absent_key] = (count, tick.now_et)
                if count < ABSENT_SYNCS_TO_CLOSE:
                    logger.info(f"[LongCall] {action.symbol} 目前未登記，下一輪再確認")
                    return False
                await self._cancel(tick, action)
                self._scheduled_absent.pop(absent_key, None)
                return True
            self._scheduled_absent.pop(absent_key, None)
            if not await self._p0_enabled(action.user_id):
                return False
            card = build_long_call_action_card(
                stage=stage,
                contract=action.symbol,
                action="CLOSE_ALL",
                contracts_to_close=position.contracts,
                generated_at=tick.now_et,
                reasons=tuple((action.reason or "").splitlines()),
                has_short_call=has_short,
            )
            if not await self._send(
                tick,
                action.user_id,
                position.symbol,
                key,
                priority="P0",
                kind=("PRE_EXECUTION_REMINDER" if reminder else "SCHEDULED_EXECUTION"),
                notif_channel="push_engine_p0_risk",
                embed=build_push_schedule_embed(card),
                payload=card.to_dict(),
                reasons=(f"Long Call 排程平倉 {action.symbol}",),
                event_kind=EVENT_LONG_CALL_ACTION,
            ):
                return False
            try:
                if not await self.host._was_delivered(key):
                    return False
            except Exception:
                return False
        if not reminder and not await self._note_action_close_all(tick, action):
            return False
        await push_state.update_action_status(action.id, done_status)
        return True

    # ── 同步 ─────────────────────────────────────────────────────────
    async def _sync(self, tick: _Tick) -> Optional[_Snapshot]:
        """讀部位並同步狀態表；部位讀取失敗回 None（不動任何資料）。"""
        try:
            rows = await asyncio.to_thread(get_trade_positions_strict)
            grouping = group_long_calls(rows)
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取部位失敗，下一輪重試: {exc}")
            return None
        if grouping.orphan_rows:
            logger.warning("[LongCall] 有無法辨識使用者的部位列，本輪不結案任何部位")
        self._remember(grouping)
        self._reset_absence(grouping)
        states: Optional[dict[tuple[int, str], LongCallState]] = None
        try:
            states = await self._sync_states(tick, grouping)
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取狀態表失敗，下一輪重試: {exc}")
        return _Snapshot(grouping, states)

    def _reset_absence(self, grouping: LongCallGrouping) -> None:
        """任何一次讀到部位都中斷「連續讀不到」的計數。"""
        for user_id, book in grouping.books.items():
            for position in book.positions:
                key = (user_id, _code(position))
                self._held_absent.pop(key, None)
                self._overdue_absent.pop(key, None)
                self._scheduled_absent.pop(key, None)
                held = self._undelivered.get(key)
                if held is not None and position.contracts >= held.position.contracts:
                    self._held_reduced.pop(key, None)

    def _remember(self, grouping: LongCallGrouping) -> None:
        if not grouping.orphan_rows:
            for user_id in list(self._known):
                if user_id not in grouping.books:
                    del self._known[user_id]
        for user_id, book in grouping.books.items():
            codes = {_code(p) for p in book.positions}
            if book.unparsed_rows:
                self._known.setdefault(user_id, set()).update(codes)
            elif codes:
                self._known[user_id] = codes
            else:
                self._known.pop(user_id, None)

    async def _sync_states(
        self, tick: _Tick, grouping: LongCallGrouping
    ) -> dict[tuple[int, str], LongCallState]:
        rows = await asyncio.to_thread(long_call_state.get_open_long_calls, None, MODE)
        by_user: dict[int, list[LongCallState]] = {}
        for row in rows:
            by_user.setdefault(row.user_id, []).append(row)
        # 已比對到卡片但轉 OPEN 失敗的部位：本輪仍按卡片部位處理
        unconverted: dict[tuple[int, str], LongCallState] = {}
        for user_id in sorted(set(grouping.books) | set(by_user)):
            try:
                await self._sync_user(
                    tick, grouping, user_id, by_user.get(user_id, []), unconverted
                )
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} 狀態同步失敗")
        fresh = await asyncio.to_thread(long_call_state.get_open_long_calls, None, MODE)
        result: dict[tuple[int, str], LongCallState] = {}
        for row in fresh:
            key = (row.user_id, row.contract)
            if row.status == long_call_state.STATUS_OPEN:
                result[key] = row
            else:
                result.setdefault(key, row)
        result.update(unconverted)
        return result

    async def _sync_user(
        self,
        tick: _Tick,
        grouping: LongCallGrouping,
        user_id: int,
        rows: list[LongCallState],
        unconverted: dict[tuple[int, str], LongCallState],
    ) -> None:
        book = grouping.books.get(user_id)
        positions = {} if book is None else {_code(p): p for p in book.positions}
        opened = [r for r in rows if r.status == long_call_state.STATUS_OPEN]
        open_codes = {r.contract for r in opened}
        claimed: set[str] = set()
        unmatched: list[LongCallState] = []
        for row in rows:
            if row.status != long_call_state.STATUS_PENDING:
                continue
            if row.contract in positions and row.contract not in open_codes:
                claimed.add(row.contract)
                self._absent.pop(row.id, None)
                await self._attribute(row, positions[row.contract], unconverted)
            else:
                unmatched.append(row)

        for row in unmatched:
            if self._within_registration_window(row, tick.trade_date):
                candidates = sorted(
                    code
                    for code, position in positions.items()
                    if position.symbol == row.underlying
                    and code not in open_codes
                    and code not in claimed
                )
                if candidates:
                    claimed.add(candidates[0])
                    await self._attribute(row, positions[candidates[0]], unconverted)
            elif row.contract not in positions:
                await self._note_absent(tick, grouping, row)

        for row in opened:
            if row.contract in positions:
                self._absent.pop(row.id, None)
            else:
                await self._note_absent(tick, grouping, row)

        for code, position in positions.items():
            if code in open_codes or code in claimed:
                continue
            try:
                await long_call_state.add_observed_position(
                    user_id,
                    MODE,
                    code,
                    position.symbol,
                    position.expiry.isoformat(),
                    position.strike,
                    initial_contracts=position.contracts,
                )
            except Exception as exc:
                logger.warning(f"[LongCall] 記錄部位 {code} 失敗: {exc}")

    async def _attribute(
        self,
        row: LongCallState,
        position: LongCallPosition,
        unconverted: dict[tuple[int, str], LongCallState],
    ) -> None:
        """`PENDING` 卡轉 `OPEN`（實際合約可與卡片不同，失效線沿用）。"""
        code = _code(position)
        try:
            count = await long_call_state.mark_open(
                row.id,
                position.contracts,
                contract=code,
                expiry=position.expiry.isoformat(),
                strike=position.strike,
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 卡片部位 {code} 轉為持有失敗: {exc}")
            count = 0
        if count == 0:
            unconverted[(row.user_id, code)] = row

    def _within_registration_window(self, row: LongCallState, today: date) -> bool:
        """待登記期：到送出日的次一交易日（含）。無法判定時視為仍在期內。"""
        if row.sent_trade_date is None:
            return False
        try:
            sent = date.fromisoformat(row.sent_trade_date)
            return today <= next_trading_day(sent, market_time.is_nyse_trading_day)
        except Exception as exc:
            logger.warning(f"[LongCall] 無法判定 {row.contract} 待登記期: {exc}")
            return True

    async def _note_absent(
        self, tick: _Tick, grouping: LongCallGrouping, row: LongCallState
    ) -> None:
        if not _absence_known(grouping, row.user_id, row.underlying):
            self._absent.pop(row.id, None)
            return
        count = self._absent.get(row.id, 0) + 1
        if count < ABSENT_SYNCS_TO_CLOSE:
            self._absent[row.id] = count
            return
        try:
            # 先取消排程再結案：取消失敗時列保持未結案，下一輪重試
            await self._cancel_open_actions(tick, row.user_id, row.contract)
            await long_call_state.close_long_call(row.id)
        except Exception as exc:
            logger.warning(f"[LongCall] 結案 {row.contract} 失敗: {exc}")
            return
        self._absent.pop(row.id, None)

    async def _cancel_open_actions(
        self, tick: _Tick, user_id: int, contract: str
    ) -> None:
        """取消該合約所有未結案排程（含今日與未來），避免套到重新登記的部位。"""
        actions = await asyncio.to_thread(
            push_state.get_open_actions_before,
            MODE,
            push_state.ACTION_LONG_CALL_CLOSE,
            _ANY_DATE,
        )
        for action in actions:
            if action.user_id == user_id and action.symbol == contract:
                await self._cancel(tick, action)

    # ── 評估 ─────────────────────────────────────────────────────────
    def _is_due(self, tick: _Tick, key: tuple[int, str]) -> bool:
        last: Optional[datetime] = self._evaluated.get(key)
        return (
            last is None
            or last.date() != tick.trade_date
            or tick.now_et - last >= EVAL_INTERVAL - EVAL_DUE_SLACK
        )

    async def _guarded(
        self,
        label: str,
        loader: Callable[[], Awaitable[Optional[T]]],
        deadline: float,
        timeout: Optional[float] = None,
    ) -> Optional[T]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        try:
            return await asyncio.wait_for(
                loader(),
                timeout=min(
                    remaining, LOAD_TIMEOUT_SECONDS if timeout is None else timeout
                ),
            )
        except asyncio.TimeoutError:
            logger.warning(f"[LongCall] 取得 {label} 逾時")
        except Exception as exc:
            logger.warning(f"[LongCall] 取得 {label} 失敗: {exc}")
        return None

    async def _load_wall(self, symbol: str) -> Optional[float]:
        gex = await fetch_symbol_gex_metrics(symbol)
        # 過期剖面的牆位是以舊價格定義的，拿來判定觸及會誤出清倉卡
        stale = isinstance(gex, dict) and bool(gex.get("_is_stale_cache"))
        wall = (
            _positive(gex.get("call_wall"))
            if isinstance(gex, dict) and not stale
            else None
        )
        if wall is None:
            reason = "GEX 快照過期" if stale else "GEX 無有效牆位"
            logger.warning(f"[LongCall] {symbol} CallWall 不可用：{reason}")
        return wall

    async def _load_max_pain(self, symbol: str, trade_date: date) -> Optional[float]:
        """DTE≥5 最近到期日的 Max Pain；降級、過期、斷路器觸發一律視為缺值。"""
        expiries = await market_data_service.get_all_option_expiries(symbol)
        selected = select_dte5_expiries(expiries or [], trade_date)
        if not selected:
            return None
        result = await get_unified_max_pain(
            symbol,
            expiry=selected[0].isoformat(),
            max_cache_age_s=MAX_PAIN_MAX_AGE_SECONDS,
        )
        if not isinstance(result, dict):
            return None
        flags = ("is_degraded", "circuit_breaker_triggered", "is_stale")
        if any(result.get(flag) is not False for flag in flags):
            return None
        return _positive(result.get("max_pain"))

    async def _load_inputs(
        self,
        tick: _Tick,
        position: LongCallPosition,
        state: Optional[LongCallState],
        deadline: float,
        *,
        after_close: bool,
    ) -> LongCallPositionInputs:
        symbol = position.symbol
        price = await self._guarded(
            f"{symbol} 現價",
            lambda: self.host._last_price(tick, symbol),
            deadline,
        )
        # 非本交易日的報價不得當作現價或收盤價
        spot = (
            _positive(price)
            if tick.quote_dates.get(symbol) == tick.trade_date
            else None
        )
        # 內層時限略短於 _guarded，讓快照回退先於外層逾時結束
        mark_budget = 0.95 * min(
            deadline - asyncio.get_running_loop().time(), LOAD_TIMEOUT_SECONDS
        )
        mark = await self._guarded(
            f"{symbol} 合約報價",
            lambda: load_contract_mark(
                symbol,
                position.expiry,
                position.strike,
                position.entry_premium,
                mark_budget,
            ),
            deadline,
        )
        mark = _positive(mark)
        dte = (position.expiry - tick.trade_date).days
        momentum: Optional[float] = None
        if LONG_CALL_TIME_STOP_HARD_DTE < dte <= LONG_CALL_TIME_STOP_SOFT_DTE:

            async def _momentum() -> Optional[float]:
                return (await load_daily_momentum_pair(symbol, tick.trade_date)).d

            momentum = await self._guarded(f"{symbol} 日線動能", _momentum, deadline)
            if momentum is not None and not math.isfinite(momentum):
                momentum = None
        wall = await self._guarded(
            f"{symbol} CallWall", lambda: self._load_wall(symbol), deadline
        )
        pain = await self._guarded(
            f"{symbol} Max Pain",
            lambda: self._load_max_pain(symbol, tick.trade_date),
            deadline,
        )
        partial_taken = state is not None and (
            state.partial_notified_date is not None
            or (
                state.initial_contracts is not None
                and position.contracts < state.initial_contracts
            )
        )
        return LongCallPositionInputs(
            entry_premium=position.entry_premium,
            mark_premium=mark,
            contracts=position.contracts,
            dte=dte,
            rth_close=spot if after_close else None,
            invalidation_line=None if state is None else state.invalidation_line,
            call_wall=wall,
            spot=spot,
            max_pain=pain,
            d_momentum=momentum,
            partial_taken=partial_taken,
        )

    async def _evaluate_intraday(
        self,
        tick: _Tick,
        snapshot: _Snapshot,
        user_id: int,
        book: LongCallBook,
        position: LongCallPosition,
        deadline: float,
    ) -> None:
        key = (user_id, _code(position))
        self._attempted[key] = tick.now_et
        state = snapshot.state_for(*key)
        inputs = await self._load_inputs(
            tick, position, state, deadline, after_close=False
        )
        # 時限截斷的缺值不算完成評估
        truncated = asyncio.get_running_loop().time() >= deadline
        outcome = await self._dispatch(
            tick,
            user_id,
            position,
            state,
            evaluate_long_call_exit(inputs),
            position.symbol in book.short_call_symbols,
        )
        # 狀態未知時只送得出提醒，下一輪須重新評估
        if outcome == "SETTLED" and not truncated and snapshot.states is not None:
            self._evaluated[key] = tick.now_et

    async def _dispatch(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        state: Optional[LongCallState],
        decision: LongCallExitDecision,
        has_short: bool,
    ) -> _Outcome:
        """依部位來源送卡；未確認送達者保留決策供後續重送。"""
        if decision.action not in _CLOSE_SEVERITY:
            return "SETTLED"
        key = (user_id, _code(position))
        self._dispatched.add(key)
        previous_held = self._undelivered.get(key)
        triggered_at = (
            previous_held.triggered_at
            if previous_held is not None
            and previous_held.trade_date == tick.trade_date
            and _rank(previous_held.decision) == _rank(decision)
            else tick.now_et
        )
        held = _Held(
            tick.trade_date, position, state, decision, has_short, triggered_at
        )
        outcome: _Outcome
        try:
            if state is not None and state.source == long_call_state.SOURCE_CARD:
                outcome = await self._send_exit(
                    tick, user_id, position, state, decision, has_short, triggered_at
                )
            elif await self._send_remind(tick, user_id, position, decision, has_short):
                outcome = "SETTLED"
            else:
                outcome = "UNDELIVERED"
        except Exception:
            self._hold(key, held)
            raise
        if outcome == "UNDELIVERED":
            self._hold(key, held)
        elif outcome == "SETTLED":
            previous = self._undelivered.get(key)
            if previous is not None and _rank(decision) >= _rank(previous.decision):
                del self._undelivered[key]
        return outcome

    def _hold(self, key: tuple[int, str], held: _Held) -> None:
        previous = self._undelivered.get(key)
        if (
            previous is None
            or previous.trade_date != held.trade_date
            or _rank(held.decision) >= _rank(previous.decision)
        ):
            self._undelivered[key] = held

    async def _resend_undelivered(
        self, tick: _Tick, snapshot: Optional[_Snapshot]
    ) -> None:
        """重送當日未確認送達的決策；只有確認部位已不在才放棄。"""
        for key, held in list(self._undelivered.items()):
            if held.trade_date != tick.trade_date:
                del self._undelivered[key]
        pending = [k for k in self._undelivered if k not in self._dispatched]
        if not pending:
            return
        enabled = await self._enabled(sorted({user_id for user_id, _ in pending}))
        for key in pending:
            user_id, contract = key
            if user_id not in enabled:
                continue
            try:
                await self._resend_one(tick, snapshot, key, self._undelivered[key])
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} {contract} 重送失敗")

    async def _resend_one(
        self,
        tick: _Tick,
        snapshot: Optional[_Snapshot],
        key: tuple[int, str],
        held: _Held,
    ) -> None:
        position, state, has_short = held.position, held.state, held.has_short
        if snapshot is not None:
            present, current, short = _lookup(snapshot.grouping, *key)
            if present is False:
                # 單次讀不到不放棄（可能正在刪除後重新登記），該輪也不送
                count = self._held_absent.get(key, 0) + 1
                if count < ABSENT_SYNCS_TO_CLOSE:
                    self._held_absent[key] = count
                    return
                self._held_absent.pop(key, None)
                del self._undelivered[key]
                return
            self._held_absent.pop(key, None)
            if current is not None:
                position, has_short = current, short
            state = snapshot.state_for(*key) or state
        decision = held.decision
        if decision.action == "CLOSE_HALF":
            # 口數已減少或已記分批：使用者已處理過，不再建議平一半
            if state is not None and state.partial_notified_date is not None:
                del self._undelivered[key]
                return
            if position.contracts < held.position.contracts:
                # 單次讀到口數減少不放棄（可能正在刪除後重新登記），該輪也不送
                count = self._held_reduced.get(key, 0) + 1
                if count < ABSENT_SYNCS_TO_CLOSE:
                    self._held_reduced[key] = count
                    return
                self._held_reduced.pop(key, None)
                del self._undelivered[key]
                return
            self._held_reduced.pop(key, None)
            to_close = position.contracts // 2
        else:
            to_close = position.contracts
        await self._dispatch(
            tick,
            key[0],
            position,
            state,
            replace(decision, contracts_to_close=to_close),
            has_short,
        )

    async def _todays_close_open(
        self, tick: _Tick, user_id: int, contract: str
    ) -> Optional[bool]:
        """今日排定平倉且首輪執行窗尚未結束；讀取失敗回 None（不得當成沒有排程）。"""
        from cogs.trading import push_engine_dry_run as host_mod

        window_end = (
            datetime.combine(tick.trade_date, EXECUTION_ET, tzinfo=ET_TZ)
            + host_mod.EXECUTION_WINDOW_END
        )
        if tick.now_et >= window_end:
            return False
        # 含 EXECUTED：執行卡剛送出的同一窗內，不得又改口叫使用者隔日再平
        statuses = (
            push_state.ACTION_STATUS_PENDING,
            push_state.ACTION_STATUS_REMINDED,
            push_state.ACTION_STATUS_EXECUTED,
        )
        try:
            actions = await asyncio.to_thread(
                push_state.get_actions_for_date, MODE, tick.date_text, statuses
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取今日排程失敗，下一輪重試: {exc}")
            return None
        return any(
            a.user_id == user_id
            and a.symbol == contract
            and a.action_kind == push_state.ACTION_LONG_CALL_CLOSE
            for a in actions
        )

    async def _send_exit(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        state: LongCallState,
        decision: LongCallExitDecision,
        has_short: bool,
        triggered_at: datetime,
    ) -> _Outcome:
        """本模組部位：（必要時排程）＋P0；CLOSE_HALF 確認送達後記分批日。"""
        code = _code(position)
        # 今日的補發全數平倉卡涵蓋其後任何出場卡與排程（含分批止盈）
        try:
            if await self.host._was_delivered(
                _deferred_key(user_id, code, tick.date_text)
            ):
                return "SETTLED"
        except Exception:
            return "UNDELIVERED"
        window: Optional[tuple[datetime, datetime]] = None
        scheduled_ok = True
        if decision.schedule_next_first_round:
            today_open = await self._todays_close_open(tick, user_id, code)
            if today_open is None:
                return "UNDELIVERED"
            if today_open:
                return "DEFERRED"
            window = _schedule_window(tick.now_et)
            scheduled_ok = await self._schedule(
                tick, user_id, code, decision.reasons, window
            )
        sched_key = f"push_live_long_call_exit_{user_id}_{code}_{decision.action}_SCHED_{tick.date_text}"
        now_key = f"push_live_long_call_exit_{user_id}_{code}_{decision.action}_NOW_{tick.date_text}"
        key = sched_key if decision.schedule_next_first_round else now_key
        try:
            # 已送出的排程版卡片涵蓋即時版
            delivered = await self.host._was_delivered(sched_key) or (
                key == now_key and await self.host._was_delivered(now_key)
            )
        except Exception:
            return "UNDELIVERED"
        if not delivered:
            card = build_long_call_exit_card(
                decision,
                contract=code,
                generated_at=tick.now_et,
                schedule_window=window,
                has_short_call=has_short,
            )
            assert isinstance(card, P0CardPayload)
            if not await self._send(
                tick,
                user_id,
                position.symbol,
                key,
                priority="P0",
                kind="EXIT",
                notif_channel="push_engine_p0_risk",
                embed=build_push_p0_embed(card),
                payload=card.to_dict(),
                reasons=decision.reasons,
                event_kind=EVENT_LONG_CALL_EXIT,
            ):
                # 盤後的即時卡今日未必還送得出：同時排到次一交易日（唯一鍵冪等）
                if (
                    decision.action == "CLOSE_ALL"
                    and not decision.schedule_next_first_round
                    and not self.host._in_regular_session(tick)
                ):
                    await self._schedule(
                        tick,
                        user_id,
                        code,
                        decision.reasons,
                        _schedule_window(tick.now_et),
                    )
                return "UNDELIVERED"
            if not await self._keep_if_channel_off(
                tick, user_id, state, decision, key, triggered_at
            ):
                return "UNDELIVERED"
        if (
            decision.action == "CLOSE_ALL"
            and not decision.schedule_next_first_round
            and state.close_all_sent_date is None
        ):
            try:
                # 只認即時版送達；排程版由排程執行卡起算
                if await self.host._was_delivered(
                    now_key
                ) and not await self._record_close_all(
                    state, tick.date_text, "\n".join(decision.reasons)
                ):
                    return "UNDELIVERED"
            except Exception as exc:
                logger.warning(f"[LongCall] 確認 {code} 平倉卡送達失敗: {exc}")
                return "UNDELIVERED"
        if decision.action == "CLOSE_HALF" and state.partial_notified_date is None:
            try:
                # 頻道關閉時兩者皆為 False：不記分批日
                if await self.host._was_delivered(
                    key
                ) or await self.host._was_delivered(sched_key):
                    await long_call_state.record_partial_notified(
                        state.id, tick.date_text
                    )
            except Exception as exc:
                logger.warning(f"[LongCall] 記錄 {code} 分批日失敗: {exc}")
                return "UNDELIVERED"
        return "SETTLED" if scheduled_ok else "UNDELIVERED"

    async def _keep_if_channel_off(
        self,
        tick: _Tick,
        user_id: int,
        state: LongCallState,
        decision: LongCallExitDecision,
        key: str,
        triggered_at: datetime,
    ) -> bool:
        """送卡流程結束但未送達時，頻道關閉的全數平倉卡記為待補發。

        回傳 False 代表尚未妥善處理（開關或去重鍵不可讀、寫入失敗），須重試。
        """
        if (
            decision.action != "CLOSE_ALL"
            or state.source != long_call_state.SOURCE_CARD
            or state.close_all_sent_date is not None
        ):
            return True
        try:
            if await self.host._was_delivered(key):
                return True
        except Exception:
            return False
        enabled = await self._p0_switch(user_id)
        # 開著卻未送達：開關剛重開或被閘門擋下，留待重送
        if enabled is not False:
            return False
        try:
            await long_call_state.record_close_all_pending(
                state.id,
                triggered_at.isoformat(),
                "\n".join(decision.reasons),
                decision.schedule_next_first_round,
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 記錄待補發平倉卡失敗，下一輪重試: {exc}")
            return False
        return True

    async def _schedule(
        self,
        tick: _Tick,
        user_id: int,
        contract: str,
        reasons: tuple[str, ...],
        window: Optional[tuple[datetime, datetime]],
    ) -> bool:
        """排入次一交易日首輪窗；回傳 False 代表沒有有效排程、須重試。"""
        if window is None:
            return False
        execute_date = window[0].date().isoformat()
        try:
            if await push_state.schedule_action(
                user_id,
                MODE,
                contract,
                push_state.ACTION_LONG_CALL_CLOSE,
                "\n".join(reasons),
                tick.date_text,
                execute_date,
            ):
                return True
            return await self._confirm_scheduled(user_id, contract, execute_date)
        except Exception as exc:
            logger.warning(f"[LongCall] 排程 {contract} 平倉失敗，下一輪重試: {exc}")
            return False

    async def _confirm_scheduled(
        self, user_id: int, contract: str, execute_date: str
    ) -> bool:
        """唯一鍵已存在時確認該列仍有效；曾取消者（部位重新登記）恢復為待執行。"""
        statuses = (
            push_state.ACTION_STATUS_PENDING,
            push_state.ACTION_STATUS_REMINDED,
            push_state.ACTION_STATUS_EXECUTED,
            push_state.ACTION_STATUS_CANCELLED,
        )
        actions = await asyncio.to_thread(
            push_state.get_actions_for_date, MODE, execute_date, statuses
        )
        for action in actions:
            if (
                action.user_id == user_id
                and action.symbol == contract
                and action.action_kind == push_state.ACTION_LONG_CALL_CLOSE
            ):
                if action.status != push_state.ACTION_STATUS_CANCELLED:
                    return True
                return (
                    await push_state.update_action_status(
                        action.id, push_state.ACTION_STATUS_PENDING
                    )
                    > 0
                )
        logger.warning(f"[LongCall] {contract} 排程未寫入也查無既有列")
        return False

    async def _send_remind(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        decision: LongCallExitDecision,
        has_short: bool,
    ) -> bool:
        """非本模組部位：每日 P2 提醒，不排程、不記分批。"""
        code = _code(position)
        key = f"push_live_long_call_remind_{user_id}_{code}_{decision.action}_{tick.date_text}"
        try:
            if await self.host._was_delivered(key):
                return True
        except Exception:
            return False
        card = build_long_call_exit_card(
            decision,
            contract=code,
            generated_at=tick.now_et,
            schedule_window=(
                _schedule_window(tick.now_et)
                if decision.schedule_next_first_round
                else None
            ),
            has_short_call=has_short,
            remind_only=True,
        )
        assert isinstance(card, P2CardPayload)
        return await self._send(
            tick,
            user_id,
            position.symbol,
            key,
            priority="P2",
            kind="EXIT",
            notif_channel="push_engine_p2_watch",
            embed=build_push_p2_embed(card),
            payload=card.to_dict(),
            reasons=decision.reasons,
            event_kind=EVENT_LONG_CALL_EXIT,
        )

    async def _send(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        key: str,
        *,
        priority: Priority,
        kind: SignalKind,
        notif_channel: NotificationKey,
        embed: NexusEmbed,
        payload: dict[str, Any],
        reasons: tuple[str, ...],
        event_kind: str,
    ) -> bool:
        """經閘門送出；回傳 False 代表未確認送達、須重送。"""
        gate = await self.host._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority=priority,
                kind=kind,
                symbol=symbol,
                channel=LONG_CALL_CHANNEL,
            ),
            event_kind=event_kind,
            reasons=reasons,
            payload=payload,
            channel=LONG_CALL_CHANNEL,
            embed=embed,
            notif_channel=notif_channel,
            dedup_key=key,
            on_sent=self.host._mark_handed_off(key),
        )
        return await self.host._settle_send(user_id, key, gate, notif_channel, priority)

    # ── 全數平倉指示送達後 ───────────────────────────────────────────
    async def _p0_enabled(self, user_id: int) -> bool:
        """P0 頻道是否開啟；讀取失敗視為不可送（保留待辦、下一輪重試）。"""
        return await self._p0_switch(user_id) is True

    async def _p0_switch(self, user_id: int) -> Optional[bool]:
        """P0 頻道開關；讀取失敗回 None。"""
        from cogs.trading import push_engine_dry_run as host_mod

        try:
            return bool(
                await host_mod.is_channel_enabled(user_id, "push_engine_p0_risk")
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取使用者 {user_id} 頻道開關失敗: {exc}")
            return None

    async def _record_close_all(
        self, state: LongCallState, trade_date: str, reason: str
    ) -> bool:
        """只記本模組部位（`CARD`）；無卡部位不起算每日提醒，視為完成。"""
        if state.source != long_call_state.SOURCE_CARD:
            return True
        try:
            await long_call_state.record_close_all_sent(state.id, trade_date, reason)
        except Exception as exc:
            logger.warning(f"[LongCall] 記錄平倉指示送達失敗，下一輪重試: {exc}")
            return False
        return True

    async def _note_action_close_all(
        self, tick: _Tick, action: push_state.ScheduledAction
    ) -> bool:
        """排程執行卡送達後記錄；找不到狀態列或讀寫失敗回 False（排程列保持未結案）。"""
        try:
            rows = await asyncio.to_thread(
                long_call_state.get_open_long_calls, action.user_id, MODE
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取狀態表失敗，下一輪重試: {exc}")
            return False
        matches = [r for r in rows if r.contract == action.symbol]
        if not matches:
            logger.warning(f"[LongCall] {action.symbol} 查無狀態列，排程暫不結案")
            return False
        for row in matches:
            if not await self._record_close_all(
                row, tick.date_text, action.reason or ""
            ):
                return False
        return True

    async def _close_card_today(
        self, tick: _Tick, user_id: int, contract: str
    ) -> Optional[bool]:
        """今日是否已送達（或首輪窗內仍將送達）全數平倉卡；讀取失敗回 None。"""
        pending = await self._todays_close_open(tick, user_id, contract)
        if pending is None or pending:
            return pending
        return await self._close_card_sent(tick, user_id, contract)

    async def _close_card_sent(
        self, tick: _Tick, user_id: int, contract: str
    ) -> Optional[bool]:
        """今日是否已送達任一全數平倉卡；讀取失敗回 None。"""
        day = tick.date_text
        tail = f"{user_id}_{contract}"
        keys = [
            f"push_live_long_call_exit_{tail}_CLOSE_ALL_SCHED_{day}",
            f"push_live_long_call_exit_{tail}_CLOSE_ALL_NOW_{day}",
            f"push_live_long_call_overdue_{tail}_{day}",
            f"push_live_long_call_unclosed_{tail}_{day}",
            _deferred_key(user_id, contract, day),
        ]
        statuses = (
            push_state.ACTION_STATUS_PENDING,
            push_state.ACTION_STATUS_REMINDED,
            push_state.ACTION_STATUS_EXECUTED,
            push_state.ACTION_STATUS_CANCELLED,
        )
        try:
            actions = await asyncio.to_thread(
                push_state.get_actions_for_date, MODE, day, statuses
            )
            keys.extend(
                f"push_live_long_call_execution_{user_id}_{a.id}_{day}"
                for a in actions
                if a.user_id == user_id
                and a.symbol == contract
                and a.action_kind == push_state.ACTION_LONG_CALL_CLOSE
            )
            for key in keys:
                if await self.host._was_delivered(key):
                    return True
        except Exception as exc:
            logger.warning(f"[LongCall] 無法確認今日平倉卡，下一輪重試: {exc}")
            return None
        return False

    async def _run_unclosed(
        self, tick: _Tick, snapshot: _Snapshot, enabled: set[int]
    ) -> None:
        """平倉指示已送達、部位仍登記：每交易日一張 P0，直到移除登記。"""
        if snapshot.states is None:
            return
        for user_id, book in snapshot.grouping.books.items():
            if user_id not in enabled:
                continue
            for position in book.positions:
                state = snapshot.state_for(user_id, _code(position))
                if (
                    state is None
                    or state.source != long_call_state.SOURCE_CARD
                    or state.close_all_sent_date is None
                ):
                    continue
                # 送達當日不重複
                if state.close_all_sent_date >= tick.date_text:
                    continue
                try:
                    await self._send_unclosed(
                        tick,
                        user_id,
                        position,
                        state,
                        position.symbol in book.short_call_symbols,
                    )
                except Exception:
                    logger.exception(
                        f"[LongCall] 使用者 {user_id} {_code(position)} 未平倉提醒失敗"
                    )

    async def _send_unclosed(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        state: LongCallState,
        has_short: bool,
    ) -> None:
        code = _code(position)
        # 本日出場評估尚未輪到者先等，避免與隨後的出場卡重複
        attempted: Optional[datetime] = self._attempted.get((user_id, code))
        if attempted is None or attempted.date() != tick.trade_date:
            return
        held = self._undelivered.get((user_id, code))
        if held is not None and held.decision.action == "CLOSE_ALL":
            return
        if not await self._p0_enabled(user_id):
            return
        if await self._close_card_today(tick, user_id, code) is not False:
            return
        decision = LongCallExitDecision(
            "CLOSE_ALL",
            position.contracts,
            (
                f"{state.close_all_sent_date} 已送出全數平倉指示，部位仍在登記中",
                "請平倉；成交後以 /remove_trade 移除登記即停止本每日提醒",
                *(state.close_all_reason or "").splitlines(),
            ),
            False,
        )
        await self._send_p0_exit(
            tick,
            user_id,
            position,
            decision,
            f"push_live_long_call_unclosed_{user_id}_{code}_{tick.date_text}",
            has_short,
        )

    async def _send_p0_exit(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        decision: LongCallExitDecision,
        key: str,
        has_short: bool,
        window: Optional[tuple[datetime, datetime]] = None,
    ) -> bool:
        card = build_long_call_exit_card(
            decision,
            contract=_code(position),
            generated_at=tick.now_et,
            schedule_window=window,
            has_short_call=has_short,
        )
        assert isinstance(card, P0CardPayload)
        return await self._send(
            tick,
            user_id,
            position.symbol,
            key,
            priority="P0",
            kind="EXIT",
            notif_channel="push_engine_p0_risk",
            embed=build_push_p0_embed(card),
            payload=card.to_dict(),
            reasons=decision.reasons,
            event_kind=EVENT_LONG_CALL_EXIT,
        )

    # ── 頻道關閉期間未送出的全數平倉卡 ──────────────────────────────
    async def _run_deferred(
        self, tick: _Tick, snapshot: _Snapshot, enabled: set[int]
    ) -> None:
        """同一 `CARD` 部位仍登記時補發；任何讀取失敗都不改變紀錄。"""
        if snapshot.states is None:
            return
        for user_id, book in snapshot.grouping.books.items():
            if user_id not in enabled:
                continue
            for position in book.positions:
                state = snapshot.state_for(user_id, _code(position))
                if (
                    state is None
                    or state.source != long_call_state.SOURCE_CARD
                    or state.close_all_pending_at is None
                    or state.close_all_sent_date is not None
                ):
                    continue
                try:
                    await self._send_deferred(
                        tick,
                        user_id,
                        position,
                        state,
                        state.close_all_pending_at,
                        position.symbol in book.short_call_symbols,
                    )
                except Exception:
                    logger.exception(
                        f"[LongCall] 使用者 {user_id} {_code(position)} 平倉卡補發失敗"
                    )

    async def _send_deferred(
        self,
        tick: _Tick,
        user_id: int,
        position: LongCallPosition,
        state: LongCallState,
        triggered_at: str,
        has_short: bool,
    ) -> None:
        code = _code(position)
        if not await self._p0_enabled(user_id):
            return
        # 今日排程的首輪窗未結束：由排程卡涵蓋
        if await self._todays_close_open(tick, user_id, code) is not False:
            return
        sent = await self._close_card_sent(tick, user_id, code)
        if sent is None:
            return
        reason = state.close_all_pending_reason or ""
        key = _deferred_key(user_id, code, tick.date_text)
        triggered = datetime.fromisoformat(triggered_at)
        # 「次一交易日」只在觸發當日仍成立；之後一律即時執行
        next_round = (
            state.close_all_pending_next_round and triggered.date() == tick.trade_date
        )
        overdue = state.close_all_pending_next_round and not next_round
        if not sent:
            lines = reason.splitlines()
            if overdue:
                lines = [
                    "原排程已逾期，請立即全數平倉，不會再發排程執行卡",
                    *(without_schedule_wording(line) for line in lines),
                ]
            window = _schedule_window(tick.now_et) if next_round else None
            decision = LongCallExitDecision(
                "CLOSE_ALL",
                position.contracts,
                (
                    f"補發：{format_utc8(triggered)} 觸發，當時 P0 通知頻道關閉",
                    *lines,
                ),
                next_round,
            )
            if not await self._send_p0_exit(
                tick, user_id, position, decision, key, has_short, window
            ):
                return
            if not await self.host._was_delivered(key):
                return
        # 已到期的排程由本卡涵蓋；卡上寫明不再發執行卡者連未來排程一併結案。
        # 先結案排程，失敗時保留紀錄下一輪重試
        before = (
            _ANY_DATE
            if overdue and await self.host._was_delivered(key)
            else (tick.trade_date + timedelta(days=1)).isoformat()
        )
        due = await asyncio.to_thread(
            push_state.get_open_actions_before,
            MODE,
            push_state.ACTION_LONG_CALL_CLOSE,
            before,
        )
        for action in due:
            if action.user_id == user_id and action.symbol == code:
                await push_state.update_action_status(
                    action.id, push_state.ACTION_STATUS_EXECUTED
                )
        await self._record_close_all(state, tick.date_text, reason)

    # ── 逾期排程 ─────────────────────────────────────────────────────
    async def _run_overdue(self, tick: _Tick, snapshot: _Snapshot) -> None:
        # 不設回看上限：頻道關閉期間累積的排程，重開後仍須補發
        actions = await asyncio.to_thread(
            push_state.get_open_actions_before,
            MODE,
            push_state.ACTION_LONG_CALL_CLOSE,
            tick.date_text,
        )
        if not actions:
            return
        grouped: dict[tuple[int, str], list[push_state.ScheduledAction]] = {}
        for action in actions:
            grouped.setdefault((action.user_id, action.symbol), []).append(action)
        enabled = await self._enabled(sorted({uid for uid, _ in grouped}))
        for (user_id, code), items in grouped.items():
            if user_id not in enabled:
                continue
            try:
                await self._resend_overdue(tick, snapshot, user_id, code, items)
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} {code} 逾期補發失敗")

    async def _resend_overdue(
        self,
        tick: _Tick,
        snapshot: _Snapshot,
        user_id: int,
        code: str,
        actions: list[push_state.ScheduledAction],
    ) -> None:
        held, position, has_short = _lookup(snapshot.grouping, user_id, code)
        if held is None:
            self._overdue_absent.pop((user_id, code), None)
            return
        if position is None:
            count = self._overdue_absent.get((user_id, code), 0) + 1
            if count < ABSENT_SYNCS_TO_CLOSE:
                self._overdue_absent[(user_id, code)] = count
                return
            self._overdue_absent.pop((user_id, code), None)
            for action in actions:
                await self._cancel(tick, action)
            return
        self._overdue_absent.pop((user_id, code), None)
        latest = max(actions, key=lambda a: a.execute_trade_date)
        key = f"push_live_long_call_overdue_{user_id}_{code}_{tick.date_text}"
        if not await self.host._was_delivered(key):
            if not await self._p0_enabled(user_id):
                return
            # 今日已有全數平倉卡（或首輪窗仍將送達）即涵蓋本次補發
            if await self._close_card_today(tick, user_id, code) is not False:
                return
            decision = LongCallExitDecision(
                "CLOSE_ALL",
                position.contracts,
                (
                    f"逾期未處理：原訂 {latest.execute_trade_date} 首輪窗平倉，部位仍在登記中",
                    *(latest.reason or "").splitlines(),
                ),
                False,
            )
            if not await self._send_p0_exit(
                tick, user_id, position, decision, key, has_short
            ):
                return
            if not await self.host._was_delivered(key):
                return
        # 送達後改由每日未平倉提醒接手；狀態未知時排程保持未結案、明日再補發
        state = snapshot.state_for(user_id, code)
        if state is None or not await self._record_close_all(
            state, tick.date_text, latest.reason or ""
        ):
            return
        for action in actions:
            await push_state.update_action_status(
                action.id, push_state.ACTION_STATUS_EXECUTED
            )

    async def _cancel(self, tick: _Tick, action: push_state.ScheduledAction) -> None:
        """部位確定已不在：取消排程並記錄。"""
        await push_state.update_action_status(
            action.id, push_state.ACTION_STATUS_CANCELLED
        )
        await self.host._record(
            tick,
            user_id=action.user_id,
            event_kind=EVENT_LONG_CALL_ACTION,
            verdict="INFO",
            reasons=(f"{action.symbol} 已不在登記部位，取消排程的平倉動作",),
            symbol=(action.symbol.split() or [action.symbol])[0],
            priority="P0",
        )

    # ── 收盤後驗證 ───────────────────────────────────────────────────
    async def _verify(self, tick: _Tick) -> None:
        from cogs.trading import push_engine_dry_run as host_mod

        end = (
            datetime.combine(
                tick.trade_date,
                post_close_scan_time(tick.session.session_close_et),
                tzinfo=ET_TZ,
            )
            + host_mod.VERIFY_WINDOW
        )
        final = tick.now_et + TICK_SPACING >= end
        self._dispatched.clear()
        snapshot = await self._sync(tick)
        if snapshot is None:
            await self._resend_undelivered(tick, None)
            if final:
                await self._notify_read_failure(tick)
            return
        books = snapshot.grouping.books
        enabled = await self._enabled(list(books))
        queue = [
            (user_id, _code(position), book, position)
            for user_id, book in books.items()
            if user_id in enabled
            for position in book.positions
        ]
        # 本日尚未評估者優先：時限用盡時，下一輪先補沒輪到的合約
        oldest = datetime.min.replace(tzinfo=ET_TZ)
        queue.sort(
            key=lambda item: (self._attempted.get(item[:2]) or oldest, item[0], item[1])
        )
        deadline = asyncio.get_running_loop().time() + TICK_LOAD_BUDGET_SECONDS
        missing: dict[int, list[tuple[str, list[str]]]] = {}
        for user_id, code, book, position in queue:
            try:
                fields = await self._verify_position(
                    tick, snapshot, user_id, book, position, deadline
                )
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} {code} 盤後評估失敗")
                fields = ["評估結果（系統錯誤）"]
            if fields:
                missing.setdefault(user_id, []).append((code, fields))
        await self._resend_undelivered(tick, snapshot)
        if not final:
            return
        for user_id, book in books.items():
            if user_id not in enabled:
                continue
            entries = sorted(missing.get(user_id, []))
            entries.extend(
                (_row_symbol(row) or "未知標的", ["完整的登記欄位（無法解析）"])
                for row in book.unparsed_rows
            )
            if not entries:
                continue
            try:
                await self._send_notice(tick, user_id, entries)
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} 彙整卡送出失敗")

    async def _verify_position(
        self,
        tick: _Tick,
        snapshot: _Snapshot,
        user_id: int,
        book: LongCallBook,
        position: LongCallPosition,
        deadline: float,
    ) -> list[str]:
        """以收盤價評估全部規則；回傳缺少的資料名稱。"""
        code = _code(position)
        verified_key = (tick.trade_date, user_id, code)
        if asyncio.get_running_loop().time() >= deadline:
            previous: Optional[list[str]] = self._verified.get(verified_key)
            if previous is None:
                return ["市場資料（載入時限用盡，未評估）"]
            return previous
        self._attempted[(user_id, code)] = tick.now_et
        state = snapshot.state_for(user_id, code)
        inputs = await self._load_inputs(
            tick, position, state, deadline, after_close=True
        )
        await self._dispatch(
            tick,
            user_id,
            position,
            state,
            evaluate_long_call_exit(inputs),
            position.symbol in book.short_call_symbols,
        )
        fields = [
            label
            for label, value in (
                ("權利金報價", inputs.mark_premium),
                ("收盤價", inputs.rth_close),
                ("失效線", inputs.invalidation_line),
                ("DTE", inputs.dte),
            )
            if value is None
        ]
        if snapshot.states is None:
            fields.append("持倉狀態（讀取失敗）")
        # 時限截斷的缺值不沿用
        if snapshot.states is not None and asyncio.get_running_loop().time() < deadline:
            self._verified[verified_key] = fields
        return fields

    async def _notify_read_failure(self, tick: _Tick) -> None:
        """最後一輪部位仍讀不到：通知已知有部位的使用者。"""
        known = {uid: set(codes) for uid, codes in self._known.items()}
        try:
            rows = await asyncio.to_thread(
                long_call_state.get_open_long_calls, None, MODE
            )
            for row in rows:
                # PENDING 卡不代表已持有
                if row.status == long_call_state.STATUS_OPEN:
                    known.setdefault(row.user_id, set()).add(row.contract)
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取狀態表失敗: {exc}")
        enabled = await self._enabled(sorted(known))
        for user_id in sorted(enabled):
            if not known.get(user_id):
                continue
            try:
                await self._send_notice(
                    tick,
                    user_id,
                    [
                        (code, ["持倉資料（讀取失敗）"])
                        for code in sorted(known[user_id])
                    ],
                )
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} 讀取失敗通知送出失敗")

    async def _send_notice(
        self,
        tick: _Tick,
        user_id: int,
        missing: list[tuple[str, list[str]]],
    ) -> None:
        """每人每日一張「無法判定」彙整 P2。"""
        key = f"push_live_long_call_notice_{user_id}_{tick.date_text}"
        if await self.host._was_delivered(key):
            return
        card = build_long_call_notice_card(missing, tick.now_et)
        await self._send(
            tick,
            user_id,
            LONG_CALL_CHANNEL,
            key,
            priority="P2",
            kind="EXIT",
            notif_channel="push_engine_p2_watch",
            embed=build_push_p2_embed(card),
            payload=card.to_dict(),
            reasons=("Long Call 出場規則無法完整判定",),
            event_kind=EVENT_LONG_CALL_NOTICE,
        )

    async def _enabled(self, user_ids: list[int]) -> set[int]:
        """開啟推播引擎掃描的使用者；開關讀取失敗時不排除任何人。"""
        try:
            return set(await filter_scanner_users(user_ids, "push_engine"))
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取掃描開關失敗，不排除任何使用者: {exc}")
            return set(user_ids)


# ── 進場（第 1 批）────────────────────────────────────────────────────


class _NoCard(Exception):
    """不出卡；retry 為 True 代表資料缺漏或讀取失敗，本日稍後可再評估。"""

    def __init__(self, *reasons: str, retry: bool = False) -> None:
        super().__init__(*reasons)
        self.reasons = reasons
        self.retry = retry


@dataclass(frozen=True)
class _EntryUser:
    """單一使用者本輪的額度；只在市況閘門放行且所有帳務資料皆已知時建立。"""

    caps: LongCallCaps
    nav: float
    cash: float  # 可用現金＝現金 − 賣出 Put 擔保
    open_premium: float  # 已登記＋待登記卡
    open_count: int
    per_trade_cap: float
    # 已有 Long Call、待登記卡、狀態列或賣出 Call 的標的
    held: frozenset[str]


@dataclass(frozen=True)
class _EntryMarket:
    """單一標的本輪的市場資料（全體使用者共用）。"""

    spot: float
    line: float
    line_source: str
    exit_wall: float  # 出場規則使用的 CallWall
    entry_wall: float  # DTE≥5 CallWall
    wall_basis: str
    has_swamp: bool
    swamp_strike: Optional[float]
    candidates: tuple[LongCallCandidate, ...]
    max_pain: float
    filter_basis: str


def _clock_now() -> datetime:
    """實際時鐘（送卡前確認仍在進場窗內）。"""
    return datetime.now(ET_TZ)


def _out_of_time(deadline: float) -> bool:
    return asyncio.get_running_loop().time() >= deadline - _DEADLINE_SLACK_SECONDS


def _load_failure(reason: str, deadline: float) -> _NoCard:
    """載入失敗的拒絕原因；因整階段時限用盡而中斷者另行標示。"""
    return _NoCard(
        _TIME_BUDGET_REASON if _out_of_time(deadline) else reason, retry=True
    )


def _finite_number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class _LongCallEntry:
    """Long Call 第 1 批進場卡：任何缺值一律不出卡。"""

    def __init__(self, phase: LongCallPhase) -> None:
        self.phase = phase
        self.host = phase.host
        # (日期, 使用者, 標的) → 本日已有確定結論
        self._done: BoundedCache = BoundedCache(max_size=4096)
        # 本日已寫過的不出卡原因鍵（見 `_note`）
        self._logged: BoundedCache = BoundedCache(max_size=4096)
        # 標的 → 上次嘗試時刻（輪轉用）
        self._attempted: BoundedCache = BoundedCache(max_size=1024)

    async def run(self, tick: _Tick) -> None:
        host = self.host
        if not host._in_regular_session(tick):
            return
        if not is_within_long_call_entry_window(tick.now_et):
            return
        if is_half_day(tick.session.session_close_et):
            await self._note(tick, None, LONG_CALL_CHANNEL, ("半日市：全日禁止新倉",))
            return
        events, known = await host._macro_context(tick)
        blackout = active_macro_blackout(events, tick.now_et, known)
        if blackout is not None:
            await self._note(tick, None, LONG_CALL_CHANNEL, (blackout,))
            return
        deadline = asyncio.get_running_loop().time() + ENTRY_PHASE_BUDGET_SECONDS
        try:
            pending = await self._pending_symbols(tick)
            if not pending:
                return
            rows = await asyncio.to_thread(get_trade_positions_strict)
            grouping = group_long_calls(rows)
            states = await asyncio.to_thread(
                long_call_state.get_open_long_calls, None, MODE
            )
        except Exception as exc:
            logger.warning(
                f"[LongCall] 讀取自選、部位或狀態表失敗，本輪不出進場卡: "
                f"{type(exc).__name__}"
            )
            await self._note(
                tick,
                None,
                LONG_CALL_CHANNEL,
                ("讀取自選、部位或狀態表失敗，持倉未知",),
            )
            return
        if grouping.orphan_rows:
            await self._note(
                tick,
                None,
                LONG_CALL_CHANNEL,
                ("有無法辨識使用者的部位列，持倉未知",),
            )
            return

        users: dict[int, _EntryUser] = {}
        for user_id in sorted(pending):
            if _out_of_time(deadline):
                await self._note_time_budget(tick)
                break
            try:
                users[user_id] = await self._user(
                    tick, user_id, grouping, states, deadline
                )
            except _NoCard as refusal:
                await self._note(
                    tick,
                    user_id,
                    LONG_CALL_CHANNEL,
                    refusal.reasons,
                    retry=refusal.retry,
                )
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} 進場條件讀取失敗")
        if not users:
            return

        # 已持有或待登記的標的直接定案，不載入市場資料
        for user_id, user in users.items():
            for symbol in sorted(pending[user_id] & user.held):
                await self._settle(
                    tick,
                    user_id,
                    symbol,
                    _NoCard("同標的已有 Long Call、待登記卡或賣出 Call"),
                )
                pending[user_id].discard(symbol)

        oldest = datetime.min.replace(tzinfo=ET_TZ)
        queue = sorted(
            {s for user_id in users for s in pending[user_id]},
            key=lambda s: (self._attempted.get(s) or oldest, s),
        )
        # 每人每輪最多一張
        sent: set[int] = set()
        for symbol in queue[:ENTRY_MAX_SYMBOLS_PER_TICK]:
            targets = [u for u in users if symbol in pending[u] and u not in sent]
            if not targets:
                continue
            # 剩餘時間不足以完整讀完快照就不開始：中斷的讀取會影響 Tier 1 的 Skew 快取
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining < ENTRY_SNAPSHOT_TIMEOUT_SECONDS:
                await self._note_time_budget(tick)
                break
            self._attempted[symbol] = tick.now_et
            try:
                await self._symbol(tick, symbol, targets, users, sent, deadline)
            except Exception:
                logger.exception(f"[LongCall] {symbol} 進場評估失敗")

    async def _pending_symbols(self, tick: _Tick) -> dict[int, set[str]]:
        """使用者 → 本日尚未定案的自選標的；讀取失敗直接拋出。"""
        rows = await asyncio.to_thread(get_all_watchlist)
        watched: dict[int, set[str]] = {}
        for user_id, raw, _ in rows:
            symbol = str(raw or "").strip().upper()
            if symbol and symbol not in _EXCLUDED:
                watched.setdefault(int(user_id), set()).add(symbol)
        enabled = await filter_scanner_users(sorted(watched), "push_engine")
        result: dict[int, set[str]] = {}
        for user_id in enabled:
            symbols = {
                s
                for s in watched[user_id]
                if (tick.date_text, user_id, s) not in self._done
            }
            if symbols:
                result[user_id] = symbols
        return result

    async def _note(
        self,
        tick: _Tick,
        user_id: Optional[int],
        symbol: str,
        reasons: tuple[str, ...],
        *,
        retry: bool = False,
    ) -> None:
        """不出卡原因寫入乾跑日誌。

        標的層每日最多兩列：可重試（缺資料）與定案各一，前者不得蓋掉後者；使用者層與
        市況層（標的為 `LONG_CALL`）則相同原因每日一列。
        """
        scope: object = reasons if symbol == LONG_CALL_CHANNEL else retry
        key = (tick.date_text, user_id, symbol, scope)
        if key in self._logged:
            return
        if await self.host._record(
            tick,
            user_id=user_id,
            event_kind=EVENT_LONG_CALL_ENTRY,
            verdict="INFO",
            reasons=reasons,
            symbol=symbol,
            channel=LONG_CALL_CHANNEL,
        ):
            self._logged[key] = True

    async def _note_time_budget(self, tick: _Tick) -> None:
        logger.warning(f"[LongCall] {_TIME_BUDGET_REASON}")
        await self._note(
            tick, None, LONG_CALL_CHANNEL, (_TIME_BUDGET_REASON,), retry=True
        )

    async def _settle(
        self, tick: _Tick, user_id: int, symbol: str, refusal: _NoCard
    ) -> None:
        if not refusal.retry:
            self._done[(tick.date_text, user_id, symbol)] = True
        await self._note(tick, user_id, symbol, refusal.reasons, retry=refusal.retry)

    # ── 使用者層 ─────────────────────────────────────────────────────
    async def _user(
        self,
        tick: _Tick,
        user_id: int,
        grouping: LongCallGrouping,
        states: list[LongCallState],
        deadline: float,
    ) -> _EntryUser:
        """市況閘門＋額度；不放行或任何帳務資料未知即拋 `_NoCard`。"""
        host = self.host
        ledger = await load_funding_ledger(user_id, tick.trade_date)
        if ledger.read_failed:
            raise _NoCard("資金帳本讀取失敗", retry=True)
        account = await self.phase._guarded(
            "帳戶快照",
            lambda: load_account_snapshot(
                host.bot,
                user_id,
                symbols=list(ledger.symbols),
                need_nav=True,
                need_rotation_legs=True,
            ),
            deadline,
        )
        if account is None:
            raise _load_failure("帳戶快照讀取失敗", deadline)
        if unreflected_legs(ledger, account.held_qty):
            raise _NoCard("當日有未反映的資金指令", retry=True)

        nav = _positive(account.nav)
        cash = _finite_number(account.cash)
        collateral = _finite_number(account.short_put_collateral)
        scenario: Optional[str] = None
        if nav is not None and cash is not None and collateral is not None:
            if collateral >= 0:
                scenario = _note_cash_scenario(tick, user_id, account)

        mdd_level: Optional[str] = None
        rolling: Optional[float] = None
        try:
            mdd_level = await _confirmed_mdd_level(user_id, tick)
            if mdd_level is not None:
                view = await mdd_guard_service.get_effective_mdd_view(
                    user_id, tick.trade_date
                )
                rolling = _finite_number(view.last_dd)
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取 MDD 狀態失敗: {type(exc).__name__}")
            mdd_level = None

        guard = await host._guard_profile(tick, user_id)
        if guard is None:
            raise _NoCard("守門參數組讀取失敗", retry=True)
        regime = tick.regime_decision or await host._live_regime(tick)
        inputs = await host._regime_inputs(tick)
        counters = await host._daily_counters(tick, user_id)
        gate = evaluate_long_call_market_gate(
            LongCallMarketInputs(
                regime=regime.regime,
                vts_ratio=None if inputs is None else inputs.vts_ratio,
                hy_state=await host._hy_oas_state(tick),
                mdd_level=mdd_level,
                rolling_30d_mdd=rolling,
                has_long_stopout_today=counters.has_long_stopout_today,
                today=tick.trade_date,
                active_trades_today=counters.active_trades_today,
                cash_scenario=scenario,
                escape_valve_active=counters.escape_valve_block is not None,
                hysteresis_alert=regime.hysteresis_alert,
            ),
            guard_profile=guard,
        )
        if gate.caps is None:
            raise _NoCard(*gate.reasons)
        if scenario != "B" or nav is None or cash is None or collateral is None:
            raise _NoCard("現金情境為 A 或未知，不出 Long Call 卡")

        book = grouping.books.get(user_id)
        premium = 0.0
        count = 0
        held: set[str] = set()
        if book is not None:
            if book.total_premium_usd is None or book.contract_count is None:
                raise _NoCard("登記部位有無法解析的列，持倉未知", retry=True)
            premium = book.total_premium_usd
            count = book.contract_count
            held.update(p.symbol for p in book.positions)
            held.update(book.short_call_symbols)
        for row in states:
            if row.user_id != user_id:
                continue
            held.add(row.underlying)
            if row.status != long_call_state.STATUS_PENDING:
                continue
            if row.sent_trade_date is None:
                raise _NoCard("待登記卡缺送出日，額度未知", retry=True)
            if not self.phase._within_registration_window(row, tick.trade_date):
                continue
            contracts = row.card_contracts
            price = _positive(row.card_premium)
            if contracts is None or contracts <= 0 or price is None:
                raise _NoCard("待登記卡資料不完整，額度未知", retry=True)
            premium += contracts * price * _SHARES_PER_CONTRACT
            count += 1

        available = cash - collateral
        probe = evaluate_long_call_budget(
            gate.caps, nav, available, premium, count, _BUDGET_PROBE_PREMIUM
        )
        if not probe.allowed or probe.max_premium_usd is None:
            raise _NoCard("Long Call 額度已用盡（可用現金、總權利金或檔數）")
        return _EntryUser(
            caps=gate.caps,
            nav=nav,
            cash=available,
            open_premium=premium,
            open_count=count,
            per_trade_cap=probe.max_premium_usd,
            held=frozenset(held),
        )

    # ── 標的層 ───────────────────────────────────────────────────────
    async def _symbol(
        self,
        tick: _Tick,
        symbol: str,
        targets: list[int],
        users: dict[int, _EntryUser],
        sent: set[int],
        deadline: float,
    ) -> None:
        try:
            market = await self._market(tick, symbol, deadline)
        except _NoCard as refusal:
            for user_id in targets:
                await self._settle(tick, user_id, symbol, refusal)
            return
        for user_id in targets:
            try:
                await self._user_symbol(
                    tick, user_id, users[user_id], symbol, market, sent, deadline
                )
            except _NoCard as refusal:
                await self._settle(tick, user_id, symbol, refusal)
            except Exception:
                logger.exception(f"[LongCall] 使用者 {user_id} {symbol} 進場評估失敗")

    async def _market(self, tick: _Tick, symbol: str, deadline: float) -> _EntryMarket:
        """先跑便宜條件，再載入 IVR、牆位與期權鏈；不成立即拋 `_NoCard`。"""
        # 模組層匯入會踩到既有匯入環，故延遲匯入
        from services.calendar_service import calendar_service

        host = self.host
        guarded = self.phase._guarded
        snap: Optional[Ch1MarketSnapshot]
        try:
            snap = await guarded(
                f"{symbol} 市場快照",
                lambda: host._ch1._load_snapshot(tick, symbol),
                deadline,
                ENTRY_SNAPSHOT_TIMEOUT_SECONDS,
            )
        finally:
            self._drop_empty_skew(symbol)
        if snap is None:
            raise _load_failure("市場快照讀取失敗", deadline)
        spot = _positive(snap.spot)
        quote = await guarded(
            f"{symbol} 現價", lambda: host._last_price(tick, symbol), deadline
        )
        if (
            spot is None
            or _positive(quote) is None
            or tick.quote_dates.get(symbol) != tick.trade_date
        ):
            raise _load_failure("現價缺值或非本交易日報價", deadline)
        age = _finite_number(snap.gex_age_minutes)
        if (
            snap.gex_is_stale is not False
            or age is None
            or not 0 <= age <= GEX_MAX_AGE_MINUTES
        ):
            raise _NoCard("GEX 資料過期或時間未知", retry=True)
        prev_close = _positive(snap.prev_close)
        if prev_close is None:
            raise _NoCard("前收缺值，當日漲幅未知", retry=True)
        skew = _finite_number(snap.skew_percentile)
        if skew is None:
            raise _NoCard("Skew 百分位缺值", retry=True)
        if skew > LONG_CALL_SKEW_MAX_PERCENTILE:
            raise _NoCard(
                f"Skew 百分位 {skew:.0f} > {LONG_CALL_SKEW_MAX_PERCENTILE:.0f}"
            )

        try:
            strict = await asyncio.wait_for(
                calendar_service.lookup_next_earnings_date_strict(symbol),
                timeout=max(
                    0.0,
                    min(
                        LOAD_TIMEOUT_SECONDS,
                        deadline - asyncio.get_running_loop().time(),
                    ),
                ),
            )
        except Exception as exc:
            logger.warning(f"[LongCall] {symbol} 財報日查詢失敗: {type(exc).__name__}")
            raise _load_failure("財報日查詢失敗", deadline) from exc
        earnings = _earnings_date(strict, snap.earnings_date, tick.trade_date)
        if earnings is None:
            raise _NoCard("財報日未知")
        days_to_earnings = (earnings - tick.trade_date).days
        if days_to_earnings <= LONG_CALL_EARNINGS_BLOCK_DAYS:
            raise _NoCard(f"距財報 {days_to_earnings} 日，封鎖")

        # 遠端 PutWall 備援失效線僅供 Tier 1，這裡不沿用
        line, source = resolve_invalidation(
            snap.stock_gamma_flip,
            None if snap.invalidation_from_put_wall else snap.structure_invalidation,
            spot,
        )
        if line is None or source is None:
            raise _NoCard("無低於現價的失效線", retry=True)
        exit_wall = _positive(snap.call_wall)
        if exit_wall is None:
            raise _NoCard("CallWall 缺值", retry=True)

        ivr = await guarded(f"{symbol} IVR", lambda: load_ivr(symbol), deadline)
        if _finite_number(ivr) is None:
            raise _load_failure("IVR 缺值", deadline)
        net_gex = _finite_number(snap.net_gex)
        if net_gex is None:
            raise _NoCard("淨 GEX 缺值", retry=True)
        m65: Optional[float] = None
        momentum_d: Optional[float] = None
        momentum_prev: Optional[float] = None
        if net_gex <= 0:
            # 淨 GEX 非正時只剩跌深反轉一途，才需要動能
            pair = await guarded(
                f"{symbol} 日線動能",
                lambda: load_daily_momentum_pair(symbol, tick.trade_date),
                deadline,
            )
            m65 = _finite_number(snap.momentum.m65)
            if pair is not None:
                momentum_d = _finite_number(pair.d)
                momentum_prev = _finite_number(pair.d_prev)
            if m65 is None or momentum_d is None or momentum_prev is None:
                raise _load_failure("動能資料缺值", deadline)

        wall = await guarded(
            f"{symbol} DTE≥5 CallWall",
            lambda: load_entry_call_wall(symbol, spot, tick.trade_date),
            deadline,
        )
        if wall is None or wall.status == "MISSING":
            raise _load_failure("DTE≥5 CallWall 缺值", deadline)
        entry_wall = _positive(wall.call_wall)
        if wall.status != "OK" or entry_wall is None:
            raise _NoCard(wall.gap or "DTE≥5 CallWall 不可用")
        pin = _classify_pin(snap, tick, spot)
        verdict = evaluate_long_call_symbol_filters(
            LongCallSymbolInputs(
                ivr=ivr,
                skew_percentile=skew,
                days_to_earnings=days_to_earnings,
                net_gex=net_gex,
                momentum_65m=m65,
                momentum_d=momentum_d,
                momentum_d_prev=momentum_prev,
                price=spot,
                day_change_pct=(spot - prev_close) / prev_close * 100.0,
                call_wall=entry_wall,
                weekly_pin_noise=(
                    None if pin.status == "UNKNOWN" else pin.is_weekly_pin_noise
                ),
                # 已持有者在載入市場資料前就已排除
                has_open_long_call=False,
                open_long_call_pnl=None,
            )
        )
        if not verdict.passed or verdict.basis is None:
            raise _NoCard(*verdict.reasons)
        has_swamp, swamp_strike = classify_overhead_swamp(snap.gex_profile, spot, True)
        if has_swamp is None:
            raise _NoCard("現價上方負 Gamma 泥淖有無未知", retry=True)

        candidates = await guarded(
            f"{symbol} Long Call 候選合約",
            lambda: load_entry_candidates(symbol, spot, tick.trade_date),
            deadline,
        )
        if candidates is None:
            raise _load_failure("期權鏈讀取失敗", deadline)
        if not candidates:
            raise _NoCard("沒有 DTE 60–120 的 Call 合約")
        pain = await guarded(
            f"{symbol} Max Pain",
            lambda: self.phase._load_max_pain(symbol, tick.trade_date),
            deadline,
        )
        if pain is None:
            raise _load_failure("Max Pain 缺值、降級或斷路器觸發", deadline)
        return _EntryMarket(
            spot=spot,
            line=line,
            line_source=source,
            exit_wall=exit_wall,
            entry_wall=entry_wall,
            wall_basis=wall.basis or "DTE≥5 CallWall",
            has_swamp=has_swamp,
            swamp_strike=swamp_strike,
            candidates=candidates,
            max_pain=pain,
            filter_basis=verdict.basis,
        )

    def _drop_empty_skew(self, symbol: str) -> None:
        """移除缺值的 Skew 快取，避免本階段讓 Tier 1 或下一輪重試沿用缺值。"""
        cache = self.host._ch1._skew_cache
        entry = cache.get(symbol)
        if entry is not None and entry[1] is None:
            del cache[symbol]

    # ── 使用者 × 標的 ────────────────────────────────────────────────
    async def _user_symbol(
        self,
        tick: _Tick,
        user_id: int,
        user: _EntryUser,
        symbol: str,
        market: _EntryMarket,
        sent: set[int],
        deadline: float,
    ) -> None:
        chosen = self._pick(tick, user, market, market.candidates)
        if chosen is None:
            raise _NoCard("無合格合約（DTE、Delta、履約價上限、報價或單筆上限）")
        # 快照只用來選約；出卡的限價、口數與額度一律以即時報價重算
        live, quoted_at = await self._live_quote(
            tick, symbol, market, chosen.candidate, deadline
        )
        pick = self._pick(tick, user, market, (live,))
        if pick is None:
            raise _NoCard("即時報價未通過合約篩選（Delta、報價或單筆上限）", retry=True)
        budget = evaluate_long_call_budget(
            user.caps,
            user.nav,
            user.cash,
            user.open_premium,
            user.open_count,
            pick.premium_total_usd,
        )
        if not budget.allowed:
            raise _NoCard("合約權利金超出剩餘的 Long Call 額度", retry=True)
        self._simulate_exit(market, pick)

        if market.swamp_strike is not None and market.swamp_strike < market.entry_wall:
            ceiling, ceiling_basis = market.swamp_strike, "現價上方負 Gamma 泥淖"
        else:
            ceiling, ceiling_basis = market.entry_wall, market.wall_basis
        try:
            card = build_long_call_entry_card(
                pick,
                symbol=symbol,
                generated_at=tick.now_et,
                nav=user.nav,
                invalidation_line=market.line,
                line_source=_LINE_SOURCE_LABEL[market.line_source],
                ceiling=ceiling,
                ceiling_basis=ceiling_basis,
                quoted_at=quoted_at,
            )
        except CardRefused as exc:
            raise _NoCard(f"進場卡拒絕組裝：{exc}") from exc
        await self._send_entry(tick, user_id, symbol, market, pick, card, sent)

    def _pick(
        self,
        tick: _Tick,
        user: _EntryUser,
        market: _EntryMarket,
        candidates: tuple[LongCallCandidate, ...],
    ) -> Optional[LongCallPick]:
        return screen_long_call_candidates(
            candidates,
            tick.trade_date,
            user.per_trade_cap,
            nav=user.nav,
            allow_deep_otm_exception=False,
            dte5_call_wall=market.entry_wall,
            has_overhead_neg_gamma_swamp=market.has_swamp,
            neg_gamma_swamp_strike=market.swamp_strike,
        ).best

    async def _live_quote(
        self,
        tick: _Tick,
        symbol: str,
        market: _EntryMarket,
        candidate: LongCallCandidate,
        deadline: float,
    ) -> tuple[LongCallCandidate, datetime]:
        """入選合約的即時雙邊報價與抓取時間；缺失或單邊一律不出卡（可重試）。"""
        live = await self.phase._guarded(
            f"{symbol} 即時合約報價",
            lambda: load_live_candidate(
                symbol,
                market.spot,
                tick.trade_date,
                candidate.expiry,
                candidate.strike,
            ),
            deadline,
        )
        if live is None or _positive(live.bid) is None or _positive(live.ask) is None:
            raise _load_failure("即時合約報價缺失或單邊", deadline)
        return live, _clock_now()

    def _simulate_exit(self, market: _EntryMarket, pick: LongCallPick) -> None:
        """以候選合約模擬持倉跑出場規則；不是 HOLD（含 CLOSE_*）即不出卡。"""
        ask = _positive(pick.candidate.ask)
        bid = _positive(pick.candidate.bid)
        if ask is None or bid is None:
            raise _NoCard("候選合約報價缺值", retry=True)
        decision = evaluate_long_call_exit(
            LongCallPositionInputs(
                entry_premium=ask,
                mark_premium=(bid + ask) / 2.0,
                contracts=pick.contracts,
                dte=pick.dte,
                rth_close=market.spot,
                invalidation_line=market.line,
                call_wall=market.exit_wall,
                spot=market.spot,
                max_pain=market.max_pain,
                d_momentum=None,
                partial_taken=False,
            )
        )
        if decision.action == "UNKNOWN":
            raise _NoCard("模擬持倉的出場規則無法判定，不出卡", retry=True)
        if decision.action != "HOLD":
            raise _NoCard("模擬持倉即觸發出場規則，不出卡", retry=True)

    async def _send_entry(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        market: _EntryMarket,
        pick: LongCallPick,
        card: P1CardPayload,
        sent: set[int],
    ) -> None:
        """寫 `PENDING` 列後送卡；確定未送出才刪列，是否送出未知則保留。"""
        host = self.host
        done_key = (tick.date_text, user_id, symbol)
        key = f"push_live_long_call_entry_{user_id}_{symbol}_{tick.date_text}"
        try:
            if await host._was_delivered(key):
                self._done[done_key] = True
                return
        except Exception as exc:
            raise _NoCard("推播去重鍵不可讀", retry=True) from exc
        now = _clock_now()
        if now.date() != tick.trade_date or not is_within_long_call_entry_window(now):
            raise _NoCard("送出前已超過進場窗", retry=True)
        contract = cc_action_symbol(
            symbol, pick.candidate.expiry, pick.candidate.strike
        )
        ask = pick.candidate.ask
        assert ask is not None  # 進場卡已驗證限價
        try:
            added = await long_call_state.add_pending_card(
                user_id,
                MODE,
                contract,
                symbol,
                pick.candidate.expiry.isoformat(),
                pick.candidate.strike,
                sent_trade_date=tick.date_text,
                card_contracts=pick.contracts,
                card_premium=ask,
                invalidation_line=market.line,
                line_source=market.line_source,
            )
        except Exception as exc:
            logger.warning(f"[LongCall] 寫入待登記卡失敗: {type(exc).__name__}")
            raise _NoCard("待登記卡寫入失敗", retry=True) from exc
        if not added:
            raise _NoCard("該合約已有未結案紀錄")

        sent.add(user_id)
        handed_off = False
        mark = host._mark_handed_off(key)

        async def _on_sent() -> None:
            nonlocal handed_off
            handed_off = True
            await mark()

        try:
            gate = await host._gate_and_record(
                tick,
                user_id,
                SignalRequest(
                    priority="P1",
                    kind="NEW_POSITION",
                    symbol=symbol,
                    channel=LONG_CALL_CHANNEL,
                ),
                event_kind=EVENT_LONG_CALL_ENTRY,
                reasons=(f"Long Call 第 1 批進場條件成立（{market.filter_basis}）",),
                payload=card.to_dict(),
                channel=LONG_CALL_CHANNEL,
                embed=build_push_p1_embed(card),
                notif_channel="push_engine_p1_entry",
                dedup_key=key,
                on_sent=_on_sent,
            )
        except Exception:
            # notify 的例外在閘門內攔下；傳到這裡且未交付即確定沒有送出
            if not handed_off:
                await self._discard(user_id, contract)
            raise
        if not gate.allowed:
            await self._discard(user_id, contract)
            self._done[done_key] = True
            return
        state = await host._delivery_state(user_id, key, "push_engine_p1_entry")
        if state in ("CHANNEL_OFF", "PENDING"):
            await self._discard(user_id, contract)
            if state == "CHANNEL_OFF":
                self._done[done_key] = True
            return
        self._done[done_key] = True

    async def _discard(self, user_id: int, contract: str) -> None:
        """刪除本輪新增且確定未送出的待登記卡。"""
        try:
            await long_call_state.delete_pending_card(user_id, MODE, contract)
        except Exception as exc:
            # 刪除失敗時該列保留並占額度（保守方向）
            logger.warning(f"[LongCall] 刪除未送出的待登記卡失敗: {type(exc).__name__}")
