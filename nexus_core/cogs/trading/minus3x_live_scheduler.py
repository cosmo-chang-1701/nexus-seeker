"""−3x 清倉實推排程 Cog（只建議、永不下單）。

啟用條件：於 leader 實例、記憶體安全且為 NYSE 交易日時執行；推播受每位使用者
`/notif_settings` 的 `push_engine_p0_risk` 頻道開關控制（與其他推播引擎 P0 家族一致）。

流程（時間一律 America/New_York，僅 NYSE 交易日，僅 leader、記憶體安全時）：
- 尾盤核心（收盤前 30 分起 15 分鐘）與收盤後 15 分（起 15 分鐘）兩個評估視窗：對每位使用者
  持有且股數已知為正的 −3x（SQQQ／SPXU／SOXS）呼叫 `evaluate_minus3x_liquidation`；
  觸發則排入次一交易日（LIVE `MINUS3X_LIQUIDATE`），並推一張 P0 卡。P0 卡以 `dedup_key`
  去重；排程寫入成功但推播失敗時，同日列仍在 PENDING，下一輪會再試推（不依賴「新排入」）。
  股數為負（空頭部位）不是多頭持有：靜默略過，與已知為 0 相同；缺值、NaN、非數值才是未知。
- 次一交易日 09:55 推預執行提醒（PENDING → REMINDED）；10:00 起重新嚴格確認仍持有後推執行卡
  （→ EXECUTED；清倉屬出場，不占每日熔斷額度）；持倉讀取失敗或股數未知不動狀態、
  寬限內每分鐘重試；不同輪次連續 2 次確認不持有才 CANCELLED（只記 log，不推播）。
- 寬限（10:20）後仍未處理、且執行日在回看窗（7 個日曆日）內的排程，於 09:55 ET 之後推一張
  逾期 P0 卡後標 EXECUTED；確定已不持有者標 CANCELLED。逾期時持倉未知不當成未持有，照推。
  執行日早於回看窗的殘留列不再推播：逐筆標 CANCELLED 並記 log，確保每一筆未結案列
  都會走到終態（絕不永久殘留）。
- 頻道（`push_engine_p0_risk`）關閉：排程標 CANCELLED、不推播；`notify` 回 False（已送過）
  狀態仍前進；送出前與更新狀態前皆重新確認 leader。

資料缺失（決策 D16）：持有 −3x 但股數未知／無效，或評估輸入（VTS、SPY、Gamma Flip、
日線動能、持有日數）缺失而無法判定時，每位使用者、標的、日只推一張「資料缺失，無法判定
−3x 出場」說明卡（非清倉建議）。尾盤視窗只靜默重試（盤後視窗為最終判定），盤後視窗才送缺失卡。

漏跑補送（不得靜默）：以 kv 永久鍵 `minus3x_live_state`（刻意不使用會被 3 日去重清理的
`push_live_` 前綴）記錄「首次啟用日」、各交易日是否評估完成，以及逐「使用者／標的」是否已得到
明確結果（已評估或已送缺失卡）。
- 當日收盤後 30 分仍未完成者，下一個合格 tick 補送。
- 每個交易日第一個 09:55 ET 之後的合格 tick，檢查「前一交易日」是否完成；未完成則對仍持有（或
  股數未知）、且前一交易日尚無明確結果的 −3x 標的補送缺失卡（涵蓋跨午夜停機、週末與連假）。
  只回看到首次啟用日（啟用前的日子不算漏跑）。
- 補送卡只送給「沒有被實際評估過」的使用者／標的；已評估、已排程清倉者不會收到「評估未完成」。
- 永久狀態損毀（讀得到但無法解析，含 JSON 解碼失敗）時重建：保留可解析的首次啟用日（否則取當日）、
  相容欄位 `disabled` 與結構完好的各日完成紀錄，僅丟棄損毀項目後覆寫；讀取失敗（其他例外）不重建，
  下一輪重試。
- 當日已有清倉排程的標的不送資料缺失卡；該列仍 PENDING 且執行日未到時，以原去重鍵補推 P0 卡。

安全邊界（刻意設計，不可放寬）：
- NaN／None／未知股數與輸入一律走保守路徑，不通過判定、不當成 0、不排程清倉。
- 讀取失敗不是「沒有資料」：使用者清單、持倉、排程、完成旗標讀取失敗整輪略過並重試。
- 排程狀態只存 `push_engine_scheduled_actions`（LIVE），以 UNIQUE、狀態轉移與去重鍵保證
  重啟與重複 tick 不重送；推播只經 `notify()`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Final, Literal, Optional

import market_time
from cogs.trading.push_engine_long_call import ABSENT_SYNCS_TO_CLOSE
from cogs.embed_builders.push_engine_embeds import (
    apply_mode_label,
    build_push_p0_embed,
    build_push_schedule_embed,
)
from database.cache import get_kv_cache_or_raise, save_kv_cache
from database.holdings import get_holding_quantities_strict, get_user_holdings
from database.push_engine_state import (
    ACTION_MINUS3X_LIQUIDATE,
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_EXECUTED,
    ACTION_STATUS_PENDING,
    ACTION_STATUS_REMINDED,
    MODE_LIVE,
    ScheduledAction,
    get_actions_for_date,
    get_latest_action,
    get_open_actions_before,
    schedule_action,
    update_action_status,
)
from database.user_settings import get_all_user_ids
from discord.ext import commands, tasks
from market_analysis.index_microstructure import (
    MarketRegimeInputs,
    get_market_regime_inputs,
)
from market_analysis.mdd_guard import previous_trading_day
from market_analysis.push_engine.card_payload import (
    CardRefused,
    P0CardPayload,
    build_p0_card,
    build_schedule_card,
)
from market_analysis.push_engine.cc_close_schedule import next_trading_day
from market_analysis.push_engine.clock import (
    ET_TZ,
    EXECUTION_ET,
    PRE_EXECUTION_REMINDER_ET,
    post_close_scan_time,
    tail_core_time,
    to_et,
)
from market_analysis.push_engine.common import ExitDecision
from market_analysis.push_engine.exits_hedge_cc import (
    MINUS3X_UNDERLYING,
    evaluate_minus3x_liquidation,
)
from market_analysis.squeeze_entry.timeframes import fetch_psq_matrix
from market_analysis.regime_profile import profile_mode_label
from services import regime_profile_service
from services.bounded_cache import BoundedCache
from services.intraday_scanner_gate import filter_scanner_users, is_scanner_enabled
from services.llm_service import is_memory_safe
from services.notification_dispatcher import is_channel_enabled, notify

logger = logging.getLogger(__name__)


async def _mode_label(user_id: int) -> str:
    """P0／排程卡的模式前綴（守門參數組）；讀取失敗或查無一律保守標籤。"""
    try:
        profile = await regime_profile_service.get_guard_profile(user_id)
    except Exception as e:
        logger.warning(
            f"[Minus3xLive] 模式標籤讀取失敗，改用保守標籤 (uid={user_id}): {e}"
        )
        profile = None
    return profile_mode_label(profile)


# 評估視窗長度與 10:00 執行的補跑寬限（半開區間 [start, start + 長度)）
EVAL_WINDOW: Final = timedelta(minutes=15)
EXECUTION_GRACE: Final = timedelta(minutes=20)
OVERDUE_LOOKBACK_DAYS: Final = 7
MAX_NEXT_DATE_LOOKAHEAD_DAYS: Final = 10

_OPEN_STATUSES: Final = (ACTION_STATUS_PENDING, ACTION_STATUS_REMINDED)
_DATA_GAP_MARK: Final = "資料無效"

# 完成旗標與逐標的結果的永久鍵（非 push_live_ 前綴：不會被 3 日去重清理刪除）
STATE_KEY: Final = "minus3x_live_state"
STATE_RETENTION_DAYS: Final = 14

Node = Literal["TAIL", "VERIFY", "MISSED", "PREV"]
Phase = Literal["REMINDER", "EXECUTION", "OVERDUE"]
Held = Literal["HELD", "NOT_HELD", "UNKNOWN"]

_LIQUIDATE_RED_LINE: Final = "−3x 持倉須於次一交易日 10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後全數清倉轉回 BOXX（本系統不自動下單）"
_NO_ADVICE_NOTE: Final = (
    "本卡只說明資料缺失，不構成清倉或續抱建議；"
    "請自行對照 −3x 出場紀律（VTS < 1.00、收復 Gamma Flip、持有滿 10 個交易日）"
)


# ── 小工具 ───────────────────────────────────────────────────────────
def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _parse_acquired_date(raw: object) -> Optional[date]:
    """持倉 acquired_at → 美東日期；無法解析回 None（不猜）。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, datetime):
            return to_et(raw).date() if raw.tzinfo is not None else raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str):
            text = raw.strip()
            if len(text) < 10:
                return None
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return date.fromisoformat(text[:10])
            return to_et(parsed).date() if parsed.tzinfo is not None else parsed.date()
    except (ValueError, OverflowError):
        return None
    return None


def _holding_trading_days(acquired_at: object, trade_date: date) -> Optional[int]:
    """已持有交易日數（同步，須在執行緒中呼叫）；acquired_at 無法解析回 None。"""
    acquired = _parse_acquired_date(acquired_at)
    if acquired is None:
        return None
    return market_time.count_nyse_sessions_after(acquired, trade_date)


def _session_close_et(day: date) -> time:
    """該交易日實際收盤的 ET 時間（半日市為 13:00）；同步，須在執行緒中呼叫。"""
    key = day.isoformat()
    close_utc = market_time.get_session_bounds_utc(day, day)[key][1]
    parsed = datetime.strptime(close_utc, "%Y-%m-%d %H:%M:%S")
    return parsed.replace(tzinfo=timezone.utc).astimezone(ET_TZ).time()


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=ET_TZ)


@dataclass(frozen=True)
class _Holding:
    """單一 −3x 持倉：quantity 為 None 代表未知（缺值、NaN、非數值），不是 0；負值為空頭部位。"""

    symbol: str
    quantity: Optional[float]
    acquired_at: object


def _read_minus3x_holdings(user_id: int) -> dict[str, _Holding]:
    """同步讀取使用者持有（或持股數未知）的 −3x 標的（須在執行緒中呼叫）。

    股數取自 `get_holding_quantities_strict`（缺值或無效為 None）；`get_user_holdings` 會把
    缺值補成 0.0，故只取其 `acquired_at` 中繼資料。負股數為空頭部位（不是多頭持有，保留原值
    交由 `_classify` 視為未持有）。沒有持倉列的
    標的不會出現在結果中（已知未持有）。任一讀取拋例外即向上拋出，呼叫端須視為未知。
    """
    rows = get_user_holdings(user_id)
    strict = get_holding_quantities_strict(user_id)
    acquired: dict[str, object] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").upper()
        acquired.setdefault(symbol, row.get("acquired_at"))
    result: dict[str, _Holding] = {}
    for symbol, raw_qty in strict.items():
        if symbol not in MINUS3X_UNDERLYING:
            continue
        qty = _finite(raw_qty)
        result[symbol] = _Holding(symbol, qty, acquired.get(symbol))
    return result


def _classify(holding: Optional[_Holding]) -> tuple[Held, float]:
    """持倉狀態與股數：未知與已知持有分開，絕不把未知當成 0；空頭（負值）不是多頭持有。"""
    if holding is None:
        return "NOT_HELD", 0.0
    if holding.quantity is None:
        return "UNKNOWN", 0.0
    if holding.quantity > 0:
        return "HELD", holding.quantity
    # 0 或負值（空頭部位）：本規則只清倉多頭 −3x，皆視為「未持有多頭」
    return "NOT_HELD", 0.0


@dataclass
class _PassData:
    """單次評估的暫存：外部輸入單輪只讀一次。"""

    inputs_loaded: bool = False
    inputs: Optional[MarketRegimeInputs] = None
    momentum: dict[str, Optional[float]] = field(default_factory=dict)


def _parse_day_entry(entry: object) -> Optional[dict[str, Any]]:
    """單日紀錄須為 `{"complete": bool, "handled": list[str]}`；結構不符回 None。"""
    if not isinstance(entry, dict):
        return None
    complete = entry.get("complete")
    handled = entry.get("handled")
    if (
        not isinstance(complete, bool)
        or not isinstance(handled, list)
        or not all(isinstance(h, str) for h in handled)
    ):
        return None
    return {"complete": complete, "handled": list(handled)}


def _is_day_key(key: object) -> bool:
    """單日紀錄的鍵必須是標準 ISO 日期（`prune` 以字串比較，壞鍵永遠清不掉）。"""
    if not isinstance(key, str):
        return False
    try:
        return date.fromisoformat(key).isoformat() == key
    except ValueError:
        return False


@dataclass
class _State:
    """永久狀態（kv `minus3x_live_state`）：首次啟用日、各日完成旗標、逐標的明確結果。

    `days[YYYY-MM-DD] = {"complete": bool, "handled": ["uid:SYMBOL", ...]}`；
    `handled` 代表該使用者／標的當日已得到明確結果（已評估，或已送資料缺失卡）。
    `disabled` 代表旗標關閉期間明確記下的「刻意停用」；重新啟用時首次啟用日改為當日。
    """

    since: Optional[date] = None
    days: dict[str, dict[str, Any]] = field(default_factory=dict)
    disabled: bool = False
    dirty: bool = False

    def _day(self, day: date) -> dict[str, Any]:
        return self.days.setdefault(day.isoformat(), {"complete": False, "handled": []})

    def is_complete(self, day: date) -> bool:
        entry = self.days.get(day.isoformat())
        return bool(entry and entry.get("complete") is True)

    def set_complete(self, day: date) -> None:
        if not self.is_complete(day):
            self._day(day)["complete"] = True
            self.dirty = True

    @staticmethod
    def _key(user_id: int, symbol: str) -> str:
        return f"{user_id}:{symbol.upper()}"

    def is_handled(self, day: date, user_id: int, symbol: str) -> bool:
        entry = self.days.get(day.isoformat())
        return bool(entry and self._key(user_id, symbol) in entry.get("handled", []))

    def mark_handled(self, day: date, user_id: int, symbol: str) -> None:
        if not self.is_handled(day, user_id, symbol):
            self._day(day)["handled"].append(self._key(user_id, symbol))
            self.dirty = True

    def set_since(self, day: date) -> None:
        self.since = day
        self.disabled = False
        self.dirty = True

    def prune(self, today: date) -> None:
        cutoff = (today - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
        stale = [k for k in self.days if k < cutoff]
        for key in stale:
            del self.days[key]
            self.dirty = True

    def to_json(self) -> dict[str, Any]:
        return {
            "since": None if self.since is None else self.since.isoformat(),
            "days": self.days,
            "disabled": self.disabled,
        }

    @classmethod
    def from_json(cls, raw: object) -> Optional["_State"]:
        """解析永久狀態；結構不符回 None（呼叫端以 `rebuilt` 重建，不當成空狀態）。"""
        if not isinstance(raw, dict):
            return None
        since_raw = raw.get("since")
        days_raw = raw.get("days")
        disabled = raw.get("disabled", False)
        if not isinstance(days_raw, dict) or not isinstance(disabled, bool):
            return None
        since: Optional[date] = None
        if since_raw is not None:
            if not isinstance(since_raw, str):
                return None
            try:
                since = date.fromisoformat(since_raw)
            except ValueError:
                return None
        days: dict[str, dict[str, Any]] = {}
        for key, entry in days_raw.items():
            parsed = _parse_day_entry(entry)
            if not _is_day_key(key) or parsed is None:
                return None
            days[key] = parsed
        return cls(since=since, days=days, disabled=disabled)

    @classmethod
    def rebuilt(cls, raw: object, fallback_since: Optional[date]) -> "_State":
        """由損毀內容重建：保留可解析的首次啟用日、明確的停用紀錄與結構完好的單日紀錄。"""
        since = fallback_since
        disabled = False
        days: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            since_raw = raw.get("since")
            if isinstance(since_raw, str):
                try:
                    since = date.fromisoformat(since_raw)
                except ValueError:
                    logger.error("[Minus3xLive] 首次啟用日無法解析，不沿用")
            disabled = raw.get("disabled") is True
            days_raw = raw.get("days")
            if isinstance(days_raw, dict):
                for key, entry in days_raw.items():
                    parsed = _parse_day_entry(entry)
                    if _is_day_key(key) and parsed is not None:
                        days[key] = parsed
        return cls(since=since, days=days, disabled=disabled, dirty=True)


class Minus3xLiveSchedulerCog(commands.Cog):
    """−3x 清倉實推：尾盤／盤後決策、次日提醒與執行卡。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._done: BoundedCache = BoundedCache(max_size=64)
        # 排程 id → (連續確認不持有的次數, 上次計數的 tick 時刻)
        self._absent: dict[int, tuple[int, datetime]] = {}
        self.minus3x_live_task.start()

    async def cog_unload(self) -> None:
        self.minus3x_live_task.cancel()

    @tasks.loop(minutes=1)
    async def minus3x_live_task(self) -> None:
        try:
            await self.run_tick(datetime.now(ET_TZ))
        except Exception:
            logger.exception("[Minus3xLive] 本輪 tick 發生未預期例外")

    @minus3x_live_task.before_loop
    async def before_minus3x_live_task(self) -> None:
        await self.bot.wait_until_ready()

    def _is_leader(self) -> bool:
        return getattr(self.bot, "_is_leader_instance", False) is True

    # ── 公開入口 ─────────────────────────────────────────────────────
    async def run_tick(self, now: datetime) -> None:
        """執行一輪；非 leader、記憶體不安全或非交易日時為 no-op。"""
        if not self._is_leader():
            return
        if not is_memory_safe():
            logger.warning("[Minus3xLive] VPS 記憶體使用率超標，跳過本輪")
            return
        now_et = to_et(now)
        today = now_et.date()
        if not await asyncio.to_thread(market_time.is_nyse_trading_day, today):
            return

        await self._ensure_since(today)
        await self._run_actions(today, now_et)
        await self._run_evaluations(today, now_et)
        await self._run_prev_day_catchup(today, now_et)

    # ── 永久狀態 ─────────────────────────────────────────────────────
    async def _load_state(self, fallback_since: Optional[date]) -> Optional[_State]:
        """讀取永久狀態；讀取失敗回 None（呼叫端不得當成「沒有紀錄」）。

        結構損毀則重建（標為 dirty，下次儲存即覆寫），避免漏跑補送永久停擺。
        """
        try:
            raw = await asyncio.to_thread(get_kv_cache_or_raise, STATE_KEY)
        except json.JSONDecodeError as exc:
            logger.error(
                f"[Minus3xLive] 永久狀態內容損毀（JSON 無法解析），重建狀態: {exc}"
            )
            return _State.rebuilt(None, fallback_since)
        except Exception as exc:
            logger.warning(f"[Minus3xLive] 狀態讀取失敗，本輪略過: {exc}")
            return None
        if raw is None:
            return _State()
        state = _State.from_json(raw)
        if state is None:
            logger.error("[Minus3xLive] 永久狀態結構無效，重建狀態（僅丟棄損毀的紀錄）")
            return _State.rebuilt(raw, fallback_since)
        return state

    async def _save_state(self, state: Optional[_State], today: date) -> bool:
        """有變更才寫入；僅在寫入失敗時回 False。"""
        if state is None or not state.dirty:
            return True
        state.prune(today)
        if await save_kv_cache(STATE_KEY, state.to_json()):
            state.dirty = False
            return True
        logger.warning("[Minus3xLive] 狀態寫入失敗（重啟後可能補送缺失卡）")
        return False

    async def _ensure_since(self, today: date) -> None:
        """首次合格 tick 記下「首次啟用日」：啟用之前的日子不算漏跑，不送假警報。

        停用後重新啟用同理：首次啟用日改為當日。讀寫失敗不記節點，下一分鐘重試。
        """
        if self._node_done("SINCE", today):
            return
        state = await self._load_state(today)
        if state is None:
            return
        if state.since is None or state.disabled:
            state.set_since(today)
        if not await self._save_state(state, today):
            return
        self._mark_node("SINCE", today)

    # ── 次日提醒／執行／逾期 ─────────────────────────────────────────
    async def _read_actions(self, day: date) -> Optional[list[ScheduledAction]]:
        """某執行日尚未結案的 −3x 排程；讀取失敗回 None（不得當成沒有排程）。"""
        try:
            actions = await asyncio.to_thread(
                get_actions_for_date, MODE_LIVE, day.isoformat(), _OPEN_STATUSES
            )
        except Exception as exc:
            logger.error(f"[Minus3xLive] 排程讀取失敗（{day}），下一分鐘重試: {exc}")
            return None
        return [a for a in actions if a.action_kind == ACTION_MINUS3X_LIQUIDATE]

    async def _read_past_actions(self, today: date) -> Optional[list[ScheduledAction]]:
        """執行日早於今日、尚未結案的全部 −3x 排程（不設年齡上限）；讀取失敗回 None。"""
        try:
            return await asyncio.to_thread(
                get_open_actions_before,
                MODE_LIVE,
                ACTION_MINUS3X_LIQUIDATE,
                today.isoformat(),
            )
        except Exception as exc:
            logger.error(f"[Minus3xLive] 逾期排程讀取失敗，下一分鐘重試: {exc}")
            return None

    async def _close_stale(self, action: ScheduledAction) -> None:
        """執行日早於回看窗的殘留列：不再推播，逐筆標 CANCELLED（確保走到終態）。"""
        try:
            if not self._is_leader():
                return
            logger.info(
                f"[Minus3xLive] 排程 {action.id}（使用者 {action.user_id}、{action.symbol}、"
                f"預定 {action.execute_trade_date}）已超過 {OVERDUE_LOOKBACK_DAYS} 個日曆日"
                "未收尾，標記取消（不推播）"
            )
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)
        except Exception:
            logger.exception(
                f"[Minus3xLive] 殘留排程 {action.id} 收尾失敗，下一分鐘重試"
            )

    async def _run_actions(self, today: date, now_et: datetime) -> None:
        reminder_at = _at(today, PRE_EXECUTION_REMINDER_ET)
        execution_at = _at(today, EXECUTION_ET)
        execution_end = execution_at + EXECUTION_GRACE
        stale_before = today - timedelta(days=OVERDUE_LOOKBACK_DAYS)

        # 更早日期仍未結案者：回看窗內補逾期卡（09:55 ET 之前不推），更舊者逐筆收尾
        for action in await self._read_past_actions(today) or []:
            try:
                exec_day: Optional[date] = date.fromisoformat(action.execute_trade_date)
            except ValueError:
                exec_day = None
            if exec_day is None or exec_day < stale_before:
                await self._close_stale(action)
            elif now_et >= reminder_at:
                await self._handle(now_et, "OVERDUE", action)

        if now_et < reminder_at:
            return
        phase: Phase
        if now_et < execution_at:
            phase = "REMINDER"
        elif now_et < execution_end:
            phase = "EXECUTION"
        else:
            phase = "OVERDUE"
        current = await self._read_actions(today)
        for action in current or []:
            if phase == "REMINDER" and action.status != ACTION_STATUS_PENDING:
                continue
            await self._handle(now_et, phase, action)

    async def _held_state(self, user_id: int, symbol: str) -> tuple[Held, float]:
        """嚴格確認是否仍持有；讀取失敗、股數缺值或無效為 UNKNOWN。"""
        try:
            holdings = await asyncio.to_thread(_read_minus3x_holdings, user_id)
        except Exception as exc:
            logger.warning(f"[Minus3xLive] 使用者 {user_id} 持倉讀取失敗: {exc}")
            return "UNKNOWN", 0.0
        return _classify(holdings.get(symbol.upper()))

    async def _handle(
        self, now_et: datetime, phase: Phase, action: ScheduledAction
    ) -> None:
        try:
            await self._handle_one(now_et, phase, action)
        except Exception:
            logger.exception(f"[Minus3xLive] 排程 {action.id} 處理失敗，下一分鐘重試")

    async def _handle_one(
        self, now_et: datetime, phase: Phase, action: ScheduledAction
    ) -> None:
        if not self._is_leader():
            return
        if not await is_scanner_enabled(action.user_id, "minus3x_live_scheduler"):
            return
        quantity: Optional[float] = None
        if phase in ("EXECUTION", "OVERDUE"):
            held, qty = await self._held_state(action.user_id, action.symbol)
            if held != "NOT_HELD":
                self._absent.pop(action.id, None)
            if held == "UNKNOWN" and phase == "EXECUTION":
                # 持倉未知：不動狀態，寬限內下一分鐘重試（不當成未持有）
                logger.warning(
                    f"[Minus3xLive] 無法確認使用者 {action.user_id} 是否仍持有 "
                    f"{action.symbol}，寬限內重試"
                )
                return
            if held == "NOT_HELD":
                # 單次讀不到不取消（可能正在刪除後重新登記）
                count, counted_at = self._absent.get(action.id, (0, None))
                if counted_at != now_et:
                    count += 1
                    self._absent[action.id] = (count, now_et)
                if count < ABSENT_SYNCS_TO_CLOSE:
                    return
                self._absent.pop(action.id, None)
                logger.info(
                    f"[Minus3xLive] 使用者 {action.user_id} 已不持有 {action.symbol}，"
                    f"取消排程 {action.id}（不推播）"
                )
                if self._is_leader():
                    await update_action_status(action.id, ACTION_STATUS_CANCELLED)
                return
            quantity = qty if held == "HELD" else None
            if not self._is_leader():
                return

        if phase == "REMINDER":
            embed = build_push_p0_embed(self._reminder_card(action, now_et))
            dedup_key = f"push_live_minus3x_remind_{action.user_id}_{action.id}"
            status = ACTION_STATUS_REMINDED
        elif phase == "EXECUTION":
            embed = build_push_p0_embed(self._execution_card(action, quantity, now_et))
            dedup_key = f"push_live_minus3x_exec_{action.user_id}_{action.id}"
            status = ACTION_STATUS_EXECUTED
        else:
            embed = build_push_p0_embed(self._overdue_card(action, quantity, now_et))
            dedup_key = f"push_live_minus3x_overdue_{action.user_id}_{action.id}"
            status = ACTION_STATUS_EXECUTED

        channel_on = await is_channel_enabled(action.user_id, "push_engine_p0_risk")
        # 標籤須在最後一次 leader 檢查之前算好：檢查與 notify 之間不得有 await
        label = await _mode_label(action.user_id)
        if not self._is_leader():
            return
        if not channel_on:
            logger.info(
                f"[Minus3xLive] 使用者 {action.user_id} 已關閉推播引擎 P0 通知頻道，"
                f"排程 {action.id} 標記取消、不推播"
            )
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)
            return

        apply_mode_label(embed, label)
        # notify 回 False 可能是重啟前已送過（去重鍵已存在），狀態仍須前進
        await notify(
            self.bot,
            action.user_id,
            "push_engine_p0_risk",
            embed=embed,
            dedup_key=dedup_key,
        )
        if not self._is_leader():
            return
        await update_action_status(action.id, status)

    @staticmethod
    def _reason_line(action: ScheduledAction) -> str:
        return f"決策原因：{action.reason}" if action.reason else "決策原因：未記錄"

    def _reminder_card(
        self, action: ScheduledAction, now_et: datetime
    ) -> P0CardPayload:
        decision = ExitDecision(
            symbol=action.symbol,
            action="−3x 無條件清倉｜預執行提醒",
            priority="P0",
            should_act=True,
            reasons=(
                f"{action.created_trade_date} 決策：{action.symbol} 須無條件清倉",
                self._reason_line(action),
            ),
            notes=(
                "今日 10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後執行；若已出清可忽略本提醒",
            ),
            red_line=_LIQUIDATE_RED_LINE,
        )
        return build_p0_card(decision, now_et)

    def _execution_card(
        self, action: ScheduledAction, quantity: Optional[float], now_et: datetime
    ) -> P0CardPayload:
        qty_text = "全數" if quantity is None else f"全數（目前持有 {quantity:g} 股）"
        decision = ExitDecision(
            symbol=action.symbol,
            action="−3x 無條件清倉｜執行",
            priority="P0",
            should_act=True,
            reasons=(
                f"10:00 ET（冬令 23:00／夏令 22:00 UTC+8）已到：請{qty_text}清倉 {action.symbol} 轉回 BOXX",
                self._reason_line(action),
            ),
            notes=("本系統不自動下單，請自行於券商執行",),
            red_line=_LIQUIDATE_RED_LINE,
        )
        return build_p0_card(decision, now_et)

    def _overdue_card(
        self, action: ScheduledAction, quantity: Optional[float], now_et: datetime
    ) -> P0CardPayload:
        held_text = (
            "持倉讀取未確認，請自行確認是否仍持有"
            if quantity is None
            else f"目前仍持有 {quantity:g} 股"
        )
        decision = ExitDecision(
            symbol=action.symbol,
            action="−3x 無條件清倉｜逾期未處理",
            priority="P0",
            should_act=True,
            reasons=(
                f"預定 {action.execute_trade_date} 的 {action.symbol} 清倉"
                "未能在寬限內推出執行卡，已逾時",
                held_text,
                self._reason_line(action),
            ),
            notes=("請盡快自行確認並處理；本系統不自動下單",),
            red_line=_LIQUIDATE_RED_LINE,
        )
        return build_p0_card(decision, now_et)

    # ── 尾盤／盤後評估 ───────────────────────────────────────────────
    def _node_done(self, node: str, day: date) -> bool:
        return bool(self._done.get(f"{node}:{day.isoformat()}"))

    def _mark_node(self, node: str, day: date) -> None:
        self._done[f"{node}:{day.isoformat()}"] = True

    async def _run_evaluations(self, today: date, now_et: datetime) -> None:
        try:
            close_et = await asyncio.to_thread(_session_close_et, today)
        except Exception as exc:
            logger.warning(f"[Minus3xLive] 收盤時間查詢失敗，本輪略過評估: {exc}")
            return
        tail_start = _at(today, tail_core_time(close_et))
        verify_start = _at(today, post_close_scan_time(close_et))
        verify_end = verify_start + EVAL_WINDOW

        node: Optional[Node] = None
        if tail_start <= now_et < tail_start + EVAL_WINDOW:
            node = "TAIL"
        elif verify_start <= now_et < verify_end:
            node = "VERIFY"
        if node is not None:
            if self._node_done(node, today):
                return
            # 狀態讀取失敗時仍照常評估（決策冪等），但不記完成：視窗內下一分鐘重試，
            # 否則之後的漏跑補送會對實際已評估者送「評估未完成」
            state = await self._load_state(today)
            done = await self._evaluate_pass(today, now_et, node, state)
            if done and state is not None:
                self._mark_node(node, today)
                state.set_complete(today)
                await self._save_state(state, today)
            return

        if now_et >= verify_end and not self._node_done("MISSED", today):
            await self._catchup(today, today, now_et, "MISSED")

    async def _run_prev_day_catchup(self, today: date, now_et: datetime) -> None:
        """每個交易日 09:55 ET 之後的第一個合格 tick：檢查前一交易日是否評估完成。

        涵蓋跨午夜停機、週末與連假；只回看到首次啟用日（啟用之前不算漏跑）。
        """
        if now_et < _at(today, PRE_EXECUTION_REMINDER_ET):
            return
        if self._node_done("PREV", today):
            return
        try:
            prev = await asyncio.to_thread(
                previous_trading_day, today, market_time.is_nyse_trading_day
            )
        except ValueError:
            logger.warning("[Minus3xLive] 找不到前一個交易日，略過漏跑補送")
            return
        state = await self._load_state(today)
        if state is None:
            return
        if state.disabled:
            return  # 停用紀錄尚未重設（寫入失敗），下一分鐘重試
        if state.since is None:
            state.set_since(today)
            await self._save_state(state, today)
        if state.since is not None and prev < state.since:
            self._mark_node("PREV", today)
            return
        await self._catchup(prev, today, now_et, "PREV")

    async def _catchup(
        self, day: date, today: date, now_et: datetime, node: Node
    ) -> None:
        """`day` 的尾盤與盤後評估都沒完成：只對「沒有明確結果」的持有 −3x 標的補送缺失卡。"""
        state = await self._load_state(today)
        if state is None:
            return  # 完成旗標未知：寧可不送，下一分鐘重試
        if state.is_complete(day):
            self._mark_node(node, today)
            return
        if await self._evaluate_pass(day, now_et, node, state):
            state.set_complete(day)
            await self._save_state(state, today)
            self._mark_node(node, today)

    async def _all_user_ids(self) -> Optional[list[int]]:
        """使用者清單；讀取失敗或為空回 None（fail-closed，視為失敗並重試）。

        若存在註冊使用者且全體皆已關閉 `minus3x_live_scheduler` 掃描開關，
        則回傳空清單 `[]`。
        """
        try:
            users = await asyncio.to_thread(get_all_user_ids)
            ids = sorted({int(u) for u in users})
        except Exception as exc:
            logger.warning(f"[Minus3xLive] 讀取使用者清單失敗: {exc}")
            return None
        if not ids:
            logger.warning("[Minus3xLive] 使用者清單為空，視為讀取失敗，下一輪重試")
            return None
        return await filter_scanner_users(ids, "minus3x_live_scheduler")

    async def _evaluate_pass(
        self, day: date, now_et: datetime, node: Node, state: Optional[_State]
    ) -> bool:
        """對所有使用者評估一輪；全部完成回 True，任何讀取失敗或待重試回 False。"""
        users = await self._all_user_ids()
        if not users:
            return False
        next_date: Optional[date] = None
        if node in ("TAIL", "VERIFY"):
            try:
                next_date = await asyncio.to_thread(
                    next_trading_day,
                    day,
                    market_time.is_nyse_trading_day,
                    MAX_NEXT_DATE_LOOKAHEAD_DAYS,
                )
            except ValueError:
                logger.warning("[Minus3xLive] 找不到下一個交易日，略過本輪評估")
                return False
        data = _PassData()
        complete = True
        for user_id in users:
            if not self._is_leader():
                return False
            try:
                if not await self._evaluate_user(
                    day, now_et, node, user_id, next_date, data, state
                ):
                    complete = False
            except Exception:
                complete = False
                logger.exception(f"[Minus3xLive] 使用者 {user_id} −3x 評估失敗")
            # 逐使用者落地結果：之後一位失敗不會抹掉已評估者的紀錄
            await self._save_state(state, day)
        return complete

    async def _regime_inputs(self, data: _PassData) -> Optional[MarketRegimeInputs]:
        if not data.inputs_loaded:
            data.inputs_loaded = True
            try:
                data.inputs = await get_market_regime_inputs()
            except Exception as exc:
                logger.warning(f"[Minus3xLive] 取得體制輸入失敗: {exc}")
                data.inputs = None
        return data.inputs

    async def _momentum(self, data: _PassData, underlying: str) -> Optional[float]:
        if underlying not in data.momentum:
            value: Optional[float] = None
            try:
                matrix, _ = await fetch_psq_matrix(underlying)
                state = matrix.get("D")
                value = _finite(state.momentum_value) if state is not None else None
            except Exception as exc:
                logger.warning(f"[Minus3xLive] 取得 {underlying} 日線動能失敗: {exc}")
            data.momentum[underlying] = value
        return data.momentum[underlying]

    async def _evaluate_user(
        self,
        day: date,
        now_et: datetime,
        node: Node,
        user_id: int,
        next_date: Optional[date],
        data: _PassData,
        state: Optional[_State],
    ) -> bool:
        """單一使用者；回傳是否完成（False 代表視窗內須重試）。"""
        try:
            holdings = await asyncio.to_thread(_read_minus3x_holdings, user_id)
        except Exception as exc:
            logger.warning(
                f"[Minus3xLive] 使用者 {user_id} 持倉讀取失敗，稍後重試: {exc}"
            )
            return False
        complete = True
        for symbol in sorted(holdings):
            held, _ = _classify(holdings[symbol])
            if held == "NOT_HELD":
                continue  # 已知未持有多頭（0 或空頭部位）：靜默略過
            if node in ("MISSED", "PREV"):
                ok = await self._catchup_symbol(
                    day, now_et, node, user_id, symbol, held, state
                )
            elif held == "UNKNOWN":
                # 股數未知不是 0：尾盤靜默重試，盤後才送資料缺失卡
                ok = node != "TAIL" and await self._send_gap_unless_scheduled(
                    day,
                    now_et,
                    user_id,
                    symbol,
                    ("持股數量資料缺失或無效，無法判定是否須清倉（未視為未持有）",),
                )
                if ok and state is not None:
                    state.mark_handled(day, user_id, symbol)
            else:
                ok = next_date is not None and await self._evaluate_symbol(
                    day, now_et, node, user_id, next_date, holdings[symbol], data
                )
                if ok and state is not None:
                    state.mark_handled(day, user_id, symbol)
            if not ok:
                complete = False
        return complete

    async def _catchup_symbol(
        self,
        day: date,
        now_et: datetime,
        node: Node,
        user_id: int,
        symbol: str,
        held: Held,
        state: Optional[_State],
    ) -> bool:
        """漏跑補送：已有明確結果（已評估、已送缺失卡、已排程清倉）者不送缺失卡。"""
        if state is None:
            return False
        if state.is_handled(day, user_id, symbol):
            return True
        read_ok, row = await self._same_day_action(day, user_id, symbol)
        if not read_ok:
            return False
        if row is not None:
            ok = await self._settle_scheduled(day, now_et, user_id, symbol, row)
            if ok:
                state.mark_handled(day, user_id, symbol)
            return ok
        label = "今日" if node == "MISSED" else f"前一交易日（{day.isoformat()}）"
        reasons = [f"{label}尾盤與盤後 −3x 評估皆未完成（系統停機、重啟或資源不足）"]
        if held == "UNKNOWN":
            reasons.append("且持股數量資料缺失或無效（未視為未持有）")
        ok = await self._send_gap(day, now_et, user_id, symbol, tuple(reasons))
        if ok:
            state.mark_handled(day, user_id, symbol)
        return ok

    async def _evaluate_symbol(
        self,
        day: date,
        now_et: datetime,
        node: Node,
        user_id: int,
        next_date: date,
        holding: _Holding,
        data: _PassData,
    ) -> bool:
        symbol = holding.symbol
        inputs = await self._regime_inputs(data)
        days = await asyncio.to_thread(_holding_trading_days, holding.acquired_at, day)
        momentum = await self._momentum(data, MINUS3X_UNDERLYING[symbol])
        decision = evaluate_minus3x_liquidation(
            symbol,
            None if days is None else float(days),
            inputs.vts_ratio if inputs else None,
            inputs.spy_spot if inputs else None,
            inputs.gamma_flip if inputs else None,
            momentum,
        )
        if not decision.should_act:
            gaps = tuple(n for n in decision.notes if _DATA_GAP_MARK in n)
            if not gaps:
                return True  # 規則評估完成且未觸發
            if node == "TAIL":
                return False  # 尾盤只重試；盤後視窗為最終判定
            return await self._send_gap_unless_scheduled(
                day, now_et, user_id, symbol, gaps
            )

        # 先組卡：卡片被拒時不得留下沒有推播的排程
        liquidation = replace(
            decision,
            action="−3x 無條件清倉",
            red_line=_LIQUIDATE_RED_LINE,
        )
        try:
            card = build_p0_card(liquidation, now_et)
        except CardRefused as exc:
            logger.error(f"[Minus3xLive] −3x 清倉卡被拒絕 ({symbol}): {exc}")
            if node == "TAIL":
                return False
            return await self._send_gap_unless_scheduled(
                day, now_et, user_id, symbol, ("清倉卡產生失敗，無法推出決策",)
            )

        if not self._is_leader():
            return False
        scheduled = await schedule_action(
            user_id,
            MODE_LIVE,
            symbol,
            ACTION_MINUS3X_LIQUIDATE,
            "；".join(decision.reasons),
            day.isoformat(),
            next_date.isoformat(),
        )
        if not scheduled:
            # UNIQUE 鍵已存在（兩個視窗先後觸發、重啟、已 CANCELLED）。若是「同日排入、仍 PENDING」
            # 的列，可能是上一輪寫入成功但推播失敗：notify 以 dedup_key 冪等，補推一次不會重複。
            try:
                latest = await asyncio.to_thread(
                    get_latest_action,
                    user_id,
                    MODE_LIVE,
                    symbol,
                    ACTION_MINUS3X_LIQUIDATE,
                )
            except Exception as exc:
                logger.error(f"[Minus3xLive] 排程讀取失敗，稍後重試: {exc}")
                return False
            if (
                latest is None
                or latest.created_trade_date != day.isoformat()
                or latest.execute_trade_date != next_date.isoformat()
                or latest.status != ACTION_STATUS_PENDING
            ):
                return True
        label = await _mode_label(user_id)
        if not self._is_leader():
            return False
        await self._notify_p0(day, user_id, symbol, card, label=label)
        return True

    async def _notify_p0(
        self,
        day: date,
        user_id: int,
        symbol: str,
        card: P0CardPayload,
        label: Optional[str] = None,
    ) -> None:
        """推 −3x 清倉 P0 卡；同一使用者、標的、決策日共用去重鍵（重推冪等）。

        label 由呼叫端在最後一次 leader 檢查前算好傳入；None 時才自行解析（僅供直接呼叫）。
        """
        if label is None:
            label = await _mode_label(user_id)
        embed = apply_mode_label(build_push_p0_embed(card), label)
        await notify(
            self.bot,
            user_id,
            "push_engine_p0_risk",
            embed=embed,
            dedup_key=f"push_live_minus3x_p0_{user_id}_{symbol}_{day:%Y%m%d}",
        )

    async def _same_day_action(
        self, day: date, user_id: int, symbol: str
    ) -> tuple[bool, Optional[ScheduledAction]]:
        """`day` 排入的清倉列：回 (讀取是否成功, 列或 None)。讀取失敗不是「沒有排程」。"""
        try:
            latest = await asyncio.to_thread(
                get_latest_action, user_id, MODE_LIVE, symbol, ACTION_MINUS3X_LIQUIDATE
            )
        except Exception as exc:
            logger.error(f"[Minus3xLive] 排程讀取失敗，稍後重試: {exc}")
            return False, None
        if latest is None or latest.created_trade_date != day.isoformat():
            return True, None
        return True, latest

    async def _settle_scheduled(
        self,
        day: date,
        now_et: datetime,
        user_id: int,
        symbol: str,
        row: ScheduledAction,
    ) -> bool:
        """當日已排程清倉：仍 PENDING 且執行日未到者補推 P0 卡（已送過由去重鍵擋下）。

        執行日當天起不補推（09:55 提醒接手，且去重鍵可能已被清理）。回傳是否完成。
        """
        if (
            row.status != ACTION_STATUS_PENDING
            or row.execute_trade_date <= now_et.date().isoformat()
        ):
            return True
        decision = ExitDecision(
            symbol=symbol,
            action="−3x 無條件清倉",
            priority="P0",
            should_act=True,
            reasons=(row.reason or "決策原因：未記錄",),
            red_line=_LIQUIDATE_RED_LINE,
        )
        try:
            card = build_p0_card(decision, now_et)
        except CardRefused as exc:
            logger.error(f"[Minus3xLive] −3x 清倉卡補推被拒絕 ({symbol}): {exc}")
            return True  # 09:55 預執行提醒仍會送出
        label = await _mode_label(user_id)
        if not self._is_leader():
            return False
        await self._notify_p0(day, user_id, symbol, card, label=label)
        return True

    async def _send_gap_unless_scheduled(
        self,
        day: date,
        now_et: datetime,
        user_id: int,
        symbol: str,
        reasons: tuple[str, ...],
    ) -> bool:
        """評估視窗的缺失卡：當日已排程清倉者不送（避免與清倉卡矛盾）。"""
        read_ok, row = await self._same_day_action(day, user_id, symbol)
        if not read_ok:
            return False
        if row is not None:
            return await self._settle_scheduled(day, now_et, user_id, symbol, row)
        return await self._send_gap(day, now_et, user_id, symbol, reasons)

    async def _send_gap(
        self,
        day: date,
        now_et: datetime,
        user_id: int,
        symbol: str,
        reasons: tuple[str, ...],
    ) -> bool:
        """D16：資料缺失說明卡（每使用者、標的、日一張；非清倉建議）。回傳是否完成。"""
        if not self._is_leader():
            return False
        card = build_schedule_card(
            f"[資料缺失] {symbol}｜資料缺失，無法判定 −3x 出場",
            (*reasons, _NO_ADVICE_NOTE),
            now_et,
        )
        embed = apply_mode_label(
            build_push_schedule_embed(card), await _mode_label(user_id)
        )
        if not self._is_leader():
            return False
        await notify(
            self.bot,
            user_id,
            "push_engine_p0_risk",
            embed=embed,
            dedup_key=f"push_live_minus3x_gap_{user_id}_{symbol}_{day:%Y%m%d}",
        )
        return True


async def setup_minus3x_live_scheduler(bot: Any) -> None:
    await bot.add_cog(Minus3xLiveSchedulerCog(bot))
