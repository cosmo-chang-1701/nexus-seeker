"""推播引擎 v2.2：已登記 Long Call 的出場接線。

由 `PushEngineDryRunCog` 建立並呼叫；只建議、永不下單。即時私訊一律經宿主 Cog 的
`_gate_and_record`，出場類不受進場卡旗標控制。

行為說明：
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
    build_push_p2_embed,
    build_push_schedule_embed,
)
from database import long_call_state
from database import push_engine_state as push_state
from database.long_call_state import LongCallState
from database.notification_channels import NotificationKey
from database.portfolio import get_trade_positions_strict
from market_analysis.index_microstructure import fetch_symbol_gex_metrics
from market_analysis.push_engine.card_payload import P0CardPayload, P2CardPayload
from market_analysis.push_engine.cc_close_schedule import (
    cc_action_symbol,
    next_trading_day,
)
from market_analysis.push_engine.clock import (
    ET_TZ,
    EXECUTION_ET,
    post_close_scan_time,
)
from market_analysis.push_engine.dte5_wall import select_dte5_expiries
from market_analysis.push_engine.long_call_cards import (
    LongCallActionStage,
    build_long_call_action_card,
    build_long_call_exit_card,
    build_long_call_notice_card,
)
from market_analysis.push_engine.long_call_exits import (
    LONG_CALL_TIME_STOP_HARD_DTE,
    LONG_CALL_TIME_STOP_SOFT_DTE,
    LongCallExitDecision,
    LongCallPositionInputs,
    evaluate_long_call_exit,
    next_first_round_window,
)
from market_analysis.push_engine.silence_gate import (
    LONG_CALL_CHANNEL,
    Priority,
    SignalKind,
    SignalRequest,
)
from market_analysis.sentiment.max_pain import get_unified_max_pain
from services import market_data_service
from services.bounded_cache import BoundedCache
from services.intraday_scanner_gate import filter_scanner_users
from services.long_call_inputs_service import (
    LongCallBook,
    LongCallGrouping,
    LongCallPosition,
    group_long_calls,
    load_contract_mark,
    load_daily_momentum_pair,
)

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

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
# 逾期排程回看日曆天數（仍持有者每日補發）
OVERDUE_LOOKBACK_DAYS = 30
# 連續幾次成功同步確認部位不存在才結案
ABSENT_SYNCS_TO_CLOSE = 2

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


def _rank(decision: LongCallExitDecision) -> tuple[int, bool]:
    return (
        _CLOSE_SEVERITY.get(decision.action, 0),
        decision.schedule_next_first_round,
    )


def _code(position: LongCallPosition) -> str:
    return cc_action_symbol(position.symbol, position.expiry, position.strike)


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
    """Long Call 出場階段（持有宿主 Cog 以共用閘門、報價與送達判定）。"""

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

    # ── 公開入口 ─────────────────────────────────────────────────────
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
        """排程平倉的提醒／執行卡；回傳 False 代表尚未處理完成、視窗內須重試。"""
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
            if held is None:
                logger.warning(f"[LongCall] 無法確認 {action.symbol} 是否仍登記")
                return False
            if position is None:
                # 提醒階段單次讀不到不取消（可能正在刪除後重新登記），留待執行階段
                if reminder:
                    logger.info(f"[LongCall] {action.symbol} 目前未登記，略過提醒")
                    return False
                await self._cancel(tick, action)
                return True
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
        states: Optional[dict[tuple[int, str], LongCallState]] = None
        try:
            states = await self._sync_states(tick, grouping)
        except Exception as exc:
            logger.warning(f"[LongCall] 讀取狀態表失敗，下一輪重試: {exc}")
        return _Snapshot(grouping, states)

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
                await self._note_absent(grouping, row)

        for row in opened:
            if row.contract in positions:
                self._absent.pop(row.id, None)
            else:
                await self._note_absent(grouping, row)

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
        self, grouping: LongCallGrouping, row: LongCallState
    ) -> None:
        if not _absence_known(grouping, row.user_id, row.underlying):
            self._absent.pop(row.id, None)
            return
        count = self._absent.get(row.id, 0) + 1
        if count < ABSENT_SYNCS_TO_CLOSE:
            self._absent[row.id] = count
            return
        try:
            await long_call_state.close_long_call(row.id)
        except Exception as exc:
            logger.warning(f"[LongCall] 結案 {row.contract} 失敗: {exc}")
            return
        self._absent.pop(row.id, None)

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
    ) -> Optional[T]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        try:
            return await asyncio.wait_for(
                loader(), timeout=min(remaining, LOAD_TIMEOUT_SECONDS)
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
        mark = await self._guarded(
            f"{symbol} 合約報價",
            lambda: load_contract_mark(
                symbol, position.expiry, position.strike, position.entry_premium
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
        held = _Held(tick.trade_date, position, state, decision, has_short)
        outcome: _Outcome
        try:
            if state is not None and state.source == long_call_state.SOURCE_CARD:
                outcome = await self._send_exit(
                    tick, user_id, position, state, decision, has_short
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
            if position.contracts < held.position.contracts or (
                state is not None and state.partial_notified_date is not None
            ):
                del self._undelivered[key]
                return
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
    ) -> _Outcome:
        """本模組部位：（必要時排程）＋P0；CLOSE_HALF 確認送達後記分批日。"""
        code = _code(position)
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

    # ── 逾期排程 ─────────────────────────────────────────────────────
    async def _run_overdue(self, tick: _Tick, snapshot: _Snapshot) -> None:
        def _read() -> list[push_state.ScheduledAction]:
            statuses = (
                push_state.ACTION_STATUS_PENDING,
                push_state.ACTION_STATUS_REMINDED,
            )
            found: list[push_state.ScheduledAction] = []
            for back in range(1, OVERDUE_LOOKBACK_DAYS + 1):
                day = (tick.trade_date - timedelta(days=back)).isoformat()
                found.extend(
                    a
                    for a in push_state.get_actions_for_date(MODE, day, statuses)
                    if a.action_kind == push_state.ACTION_LONG_CALL_CLOSE
                )
            return found

        actions = await asyncio.to_thread(_read)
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
        # 今日的全數平倉 P0 已送達即涵蓋本次補發
        for suffix in ("SCHED", "NOW"):
            exit_key = f"push_live_long_call_exit_{user_id}_{code}_CLOSE_ALL_{suffix}_{tick.date_text}"
            if await self.host._was_delivered(exit_key):
                return
        key = f"push_live_long_call_overdue_{user_id}_{code}_{tick.date_text}"
        if await self.host._was_delivered(key):
            return
        latest = max(actions, key=lambda a: a.execute_trade_date)
        decision = LongCallExitDecision(
            "CLOSE_ALL",
            position.contracts,
            (
                f"逾期未處理：原訂 {latest.execute_trade_date} 首輪窗平倉，部位仍在登記中",
                *(latest.reason or "").splitlines(),
            ),
            False,
        )
        card = build_long_call_exit_card(
            decision,
            contract=code,
            generated_at=tick.now_et,
            has_short_call=has_short,
        )
        assert isinstance(card, P0CardPayload)
        await self._send(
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
