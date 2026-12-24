"""推播引擎 v2.2 排程與即時派發背景 Cog（只建議、永不下單）。

每 5 分鐘（對齊每 5 分鐘邊界後 150 秒）輪詢大盤體制路由與 STOP 觸價；在美東排程節點（09:55 提醒、10:00 執行與
BOXX 歸集、尾盤核心、收盤後 15 分驗證）評估 −3x 清倉、排程動作與體制 C 分派。
每個決策都經過靜默防火牆，即時私訊透過 `services.notification_dispatcher.notify()`
依使用者 `/notif_settings` 頻道開關派發；決策連同卡片內容一律寫入
`push_engine_dry_run_log`（保留 90 天）。日誌列只代表決策過，不代表已送達：出場類去重
另要求 `push_live_*` 持久鍵存在。

安全邊界（刻意設計，不可放寬）：
- 私訊推播一律經 `notify()` 與 `/notif_settings` 頻道開關，不直接呼叫底層私訊佇列。
- −3x 清倉實推由 `Minus3xLiveSchedulerCog` 專責；本 Cog 對 −3x 只保留狀態與稽核記錄，不重複推播。
- 所有資料庫狀態寫入只經 `database.push_engine_state` 的 async writer。
- 非 leader 或記憶體不安全時整輪略過。
- 缺值／NaN／inf／未知旗標一律走保守路徑，不放行 −3x、不漏 CC 紅字、不把缺值當 0。
- 時間判斷一律使用 America/New_York；顯示（卡片頁尾）才轉 Asia/Taipei。
- 同一事件重啟後不重複：排程動作以狀態列去重、−3x 排程以 UNIQUE 去重、
  其餘以當日乾跑日誌列回推（記憶體去重只是第一層）。

行為說明與已知缺口：
- 體制 C：每個交易日第一個 tick 視為「新觀測」，連續多日處於 C 時每日分派一次。
  體制 UNKNOWN（輸入缺失或過期）視為「沒有觀測」：不覆蓋「上一個已知體制」，
  C → UNKNOWN → C 不算再次轉入；C → UNKNOWN → A → C 才算第二次轉入。
- 使用者清單讀取失敗（`get_all_user_ids` 吞例外回空清單）視為失敗而非「沒有使用者」：
  不寫 REGIME 列、不標記節點完成，下一個 tick 重試。
- 熔斷額度只計實際送出的 P1 進場卡（NEW_POSITION／ADD_POSITION，含 T+1，共用 DRY_RUN
  計數）：送出前以 `claim_active_trade` 原子認領（上限依通道與現金情境），認領失敗或寫入
  例外即不推播；`notify()` 回傳 False（頻道關閉、去重）即退回；`notify()` 拋例外時 DM 可能
  已入列，保留認領（寧可多算）。P2 觀察卡與出場（−3x 清倉、通道 4
  時間停損）不占額度；`mark_long_stopout` 亦不增加計數。
- 總經日曆以嚴格讀取取得；讀取失敗一律「空事件＋日曆未知」交給防火牆，非白名單
  訊號（通道 1）因此 fail-closed。
- 通道 1 評估與 OpEx 歸檔／重估見 `cogs/trading/push_engine_ch1.py`。
- 當日乾跑日誌讀取失敗（或筆數達 `LOG_SCAN_LIMIT`，視為讀取不完整）時不當成「沒有紀錄」：
  體制階段整輪中止（不分派、不寫 REGIME 列、不更新記憶體）、BOXX 歸集記為失敗；
  只會多寫 INFO 列的去重（STATE／逾期／資料無效）則改為跳過寫入（寧可少寫、不重複）。
  失敗結果不快取，下一個 tick 重讀。已知限制：`log_dry_run` 自身寫入失敗會被
  `push_engine_state` 吞掉，之後回推時可能使用較舊的 REGIME 基準。
- 持倉股數以 `get_holding_quantities_strict` 嚴格讀取（已補上先前的已知缺口）：
  `get_user_holdings` 會把缺少的 `quantity` 補成 0.0，故僅取其 `avg_cost`／`acquired_at`
  等中繼資料，股數一律取自嚴格讀取；缺值或無效為 NaN（未知、走保守分支），不當成「沒有持倉」。
  嚴格讀取拋例外時沿用各呼叫端既有的讀取失敗路徑。
- 體制 C 分派不建議任何 −3x 開倉或加碼，既有 −3x 只走出場規則。
- 體制參數組（基準／擴張）：新進場與通道 4 的保本觸發、時間停損、總經尾盤例外使用
  出卡當下的生效參數組；通道 4 MDD 強平使用持久化的守門參數組。每位使用者每輪各讀
  一次。守門參數組只在基準門檻判定要強平時才讀取（擴張版門檻較寬）；讀取失敗時沿用
  基準版門檻的判定結果。模式改回固定基準後仍照常讀取守門狀態（降檔遲滯）。
- 總經尾盤的浮盈例外（僅擴張版）要求使用者登錄的同標的 SELL STOP（GTC_90）涵蓋全部
  引擎持股；委託讀取失敗或任一缺值視為沒有保護。
- HY OAS 狀態不可用時，總經尾盤與時間停損改用持久化守門參數組（總經尾盤另併用基準組，
  任一保留即保留）；總經尾盤僅因此而保留的部位不標記節點完成，視窗內重試；今日已保留過
  的部位在讀取恢復前一律不出清倉卡。
- 體制 A→B／C 的撤回核心卡暫停推播（新輪動卡上線前）；HY OAS 觸發的撤回卡照常。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import numbers
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Literal, Optional, Sequence, cast

import pandas as pd

import market_time
from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.push_engine_embeds import (
    apply_mode_label,
    build_push_p0_embed,
    build_push_schedule_embed,
)
from cogs.trading.push_engine_ch1 import (
    CH1_ACCOUNT_TIMEOUT_SECONDS,
    EVENT_OPEX_ARCHIVE,
    Ch1DryRunPhases,
    _extract_sto_candidates,
    _is_last_trading_day_of_week,
    throttled_ch4_card_profile,
)
from cogs.trading.push_engine_cc_sell import CcSellPhase
from database import push_engine_state as push_state
from database.cache import (
    get_kv_cache,
    get_kv_cache_or_raise,
    get_kv_cache_with_updated_at,
    save_kv_cache,
)
from database.calendar_cache import get_macro_month_status, read_macro_events_between
from database.core_rotation_state import save_regime_intraday_c
from database.holdings import get_holding_quantities_strict, get_user_holdings
from database.notification_channels import NotificationKey
from database.orders import get_all_active_orders, get_user_active_orders
from database.portfolio import get_user_portfolio
from database.user_settings import get_all_user_ids, get_cash_reserve_strict
from database.wall_break import get_wall_break_event
from discord.ext import commands, tasks
from market_analysis import vwap_utils
from market_analysis.atr_utils import fetch_atr_1d
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
    PLUS2X_ETF_SYMBOLS,
    evaluate_plus2x_exit,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    resolve_throttle_caps,
    effective_throttle_tier,
    format_hy_oas_summary_lines,
    tier_badge,
)
from market_analysis.index_microstructure import (
    MarketRegimeInputs,
    estimate_symbol_gamma_flip,
    fetch_symbol_gex_metrics,
    get_market_regime_inputs,
)
from market_analysis.push_engine.capital_guard import (
    compute_core_parking_plan,
    evaluate_core_rotation,
)
from market_analysis.push_engine.card_payload import (
    CardRefused,
    P0CardPayload,
    build_ch4_trailing_stop_card,
    build_long_stopout_card,
    build_long_stopout_lock_card,
    build_p0_card,
    build_regime_c_card,
    build_schedule_card,
)
from market_analysis.push_engine.clock import (
    ET_TZ,
    EXECUTION_ET,
    PRE_EXECUTION_REMINDER_ET,
    post_close_scan_time,
    tail_confirm_window_for_date,
    tail_core_time,
    to_et,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_MACRO_KEEP,
    Channel,
    ExitDecision,
    ch4_breakeven_trigger_pct,
    gap_shock_loss_pct_of_nav,
)
from market_analysis.push_engine.exits_hedge_cc import (
    BOXX_SWEEP_MIN_EXCESS,
    MINUS3X_UNDERLYING,
    HoldingView,
    compute_boxx_sweep,
    dispatch_regime_c,
    evaluate_minus3x_liquidation,
)
from market_analysis.push_engine.exits_positions import (
    BREAKDOWN_RECENT_ENTRY_TRADING_DAYS,
    BREAKDOWN_SWING_LOOKBACK_SESSIONS,
    CH4_ACTION_TRAILING_STOP,
    PRICE_EPS,
    StopOrderView,
    compute_sma_10,
    detect_long_stop_touches,
    evaluate_ch4_breakeven_lock,
    evaluate_ch4_regime_or_mdd_exit,
    evaluate_ch4_time_stop,
    evaluate_ch4_trailing_stop,
    evaluate_post_close_breakdown,
    evaluate_rs_leader_regime_exit,
    evaluate_stage0_time_stop,
    evaluate_tail_confirmation,
    is_ch4_profit_protected,
)
from market_analysis.push_engine.router import (
    RegimeDecision,
    relabel_unavailable_hy,
    route_regime,
)
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
    effective_entry_profile,
    format_unlock_switches,
    profile_mode_label,
)
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    CooldownRecord,
    QUOTA_KINDS,
    QUOTA_PRIORITY,
    CashScenario,
    DailyCounters,
    daily_trade_cap,
    GateDecision,
    MacroEvent,
    SessionContext,
    SignalRequest,
    cooldown_key,
    evaluate_ch4_macro_overnight_flatten,
    evaluate_silence_gate,
)
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)
from market_analysis.squeeze_entry.timeframes import fetch_psq_matrix
from market_analysis.trading_orchestration import (
    SAFETY_PAYOUT_BASE,
    get_safety_payout_threshold,
    is_covered_call_unlock_allowed,
)
from market_analysis.uoa_telemetry import UOATradeInput, classify_uoa_trade
from services import (
    market_data_service,
    mdd_guard_service,
    regime_profile_service,
)
from services import escape_valve_service
from services import push_engine_position_sync as position_sync
from services.account_snapshot import load_account_snapshot
from services.bounded_cache import BoundedCache
from services.core_rotation_service import (
    CoreRotationDecision,
    RotationMarketContext,
    decide_core_rotation,
    load_rotation_market_context,
)
from services.hy_oas_service import get_hy_oas_state
from services.intraday_scanner_gate import filter_scanner_users
from services.llm_service import is_memory_safe
from services.market_data_service.quote import get_quote
from services.notification_dispatcher import notify

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN
# 通道 4 保本判定抓取日線 ATR 的逾時（秒）
CH4_ATR_TIMEOUT_SECONDS = 10.0

# ── 節點視窗（皆為美東 ET，半開區間 [start, end)）──────────────────────
# 09:55 提醒與 10:00 執行含 15 分鐘補跑寬限：以「節點時間之後的第一個 tick」為準，
# 仍以 (node, trade_date) 去重，漏 tick 不得整日跳過。
GRACE = timedelta(minutes=15)
REMINDER_WINDOW_END = GRACE  # 09:55 起算 15 分鐘，至 10:10（不含）
EXECUTION_WINDOW_END = GRACE + timedelta(minutes=5)  # 10:00 起算至 10:20（不含）
# 尾盤 [close−30, close−15)、驗證 [close+15, close+30)；冪等由 _done 與 UNIQUE 保證
TAIL_WINDOW = timedelta(minutes=15)
VERIFY_WINDOW = timedelta(minutes=15)
OVERDUE_LOOKBACK_DAYS = 7
_GTC_90_LIFETIME = timedelta(days=90)

NODE_REMINDER = "REMINDER"
NODE_EXECUTION = "EXECUTION"
NODE_TAIL = "TAIL_CORE"
NODE_CH4_TAIL_MACRO = "CH4_TAIL_MACRO"
NODE_VERIFY = "POST_CLOSE_VERIFY"
NODE_CH4_VERIFY = "CH4_POST_CLOSE_VERIFY"
NODE_STO_VERIFY = "STO_POST_CLOSE_VERIFY"
NODE_POS_TAIL = "POS_TAIL_CONFIRM"
NODE_POS_VERIFY = "POS_POST_CLOSE_VERIFY"
NODE_ROTATION_SHADOW = "ROTATION_SHADOW"
# 盤中體制 C 當日已寫入的記憶體記號
NODE_REGIME_INTRADAY_C = "REGIME_INTRADAY_C"

# 核心輪動影子紀錄的逾時（秒）：C 日寫入、單一使用者、整段評估、單檔報價年齡
SHADOW_C_WRITE_TIMEOUT_SECONDS = 5.0
SHADOW_USER_TIMEOUT_SECONDS = 15.0
SHADOW_TOTAL_TIMEOUT_SECONDS = 60.0
SHADOW_QUOTE_TIMEOUT_SECONDS = 2.0
_SHADOW_QUOTE_SYMBOLS = ("BOXX", "SPY", "QQQ")

# 乾跑日誌列的 event_kind
EVENT_REGIME = "REGIME"
EVENT_EXIT = "EXIT"
EVENT_STATE = "STATE"
EVENT_REMINDER = "REMINDER"
EVENT_EXECUTION = "EXECUTION"
EVENT_BOXX = "BOXX_SWEEP"
# 每日計數讀取失敗時的逃生閥封鎖原因（fail-closed）
ESCAPE_VALVE_UNKNOWN_REASON = "逃生閥狀態讀取失敗，暫停新倉"
EVENT_OVERDUE = "OVERDUE_ACTION"
EVENT_DATA_GAP = "EXIT_DATA_INVALID"
EVENT_CH4_MACRO_KEEP = "CH4_MACRO_KEEP"
EVENT_CORE_ROTATION = "CORE_ROTATION"
# 僅供事後比對，刻意不列入 _CONTROL_EVENT_KINDS
EVENT_ROTATION_SHADOW = "CORE_ROTATION_SHADOW"
EVENT_CH4_TRAILING = "CH4_TRAILING_STOP"
# 僅掃描控制面與日結去重所需的事件類別，避免高頻 CH1 / OPEX_REEVAL 列填滿 LOG_SCAN_LIMIT
_CONTROL_EVENT_KINDS: tuple[str, ...] = (
    EVENT_REGIME,
    EVENT_EXIT,
    EVENT_BOXX,
    EVENT_STATE,
    EVENT_DATA_GAP,
    EVENT_OVERDUE,
    EVENT_OPEX_ARCHIVE,
    EVENT_CH4_MACRO_KEEP,
    EVENT_CORE_ROTATION,
    EVENT_CH4_TRAILING,
)

# ── tick 排程（美東 ET）────────────────────────────────────────────────
# 取每 5 分鐘邊界後 150 秒（:02:30、:07:30…）：15m K 棒收盤後 Yahoo 約需 1–2 分鐘
# 定案，晚於此時刻抓到的資料才是定案值。單一 `tasks.loop` 不會重疊執行；某一輪超過
# 5 分鐘時，discord.py 會立刻補跑一次再回到網格。
PUSH_ENGINE_TICK_TIMES: list[time] = [
    time(hour=h, minute=m + 2, second=30, tzinfo=ET_TZ)
    for h in range(24)
    for m in range(0, 60, 5)
]

_TICK_GRID_PERIOD_US = 300 * 1_000_000
_TICK_GRID_OFFSET_US = 150 * 1_000_000
# 啟動時尚非 leader（藍綠部署）時，輪詢晉升狀態以補跑一輪的間隔
LEADER_CATCHUP_POLL_SECONDS = 5.0


def _snap_to_tick_grid(now_et: datetime) -> datetime:
    """向下對齊到最近一個 tick 網格時刻（:02:30、:07:30…）。

    只用於節流比較與時戳（`_Tick.grid_et`）：網格外時刻（例如啟動補跑）的時戳會偏離
    網格，下一輪到期判斷慢一個週期。時段、視窗、卡片與閘門一律用實際時間。
    """
    elapsed_us = (
        (now_et.minute % 5) * 60 + now_et.second
    ) * 1_000_000 + now_et.microsecond
    overshoot = (elapsed_us - _TICK_GRID_OFFSET_US) % _TICK_GRID_PERIOD_US
    return now_et - timedelta(microseconds=overshoot)


_REGULAR_OPEN_ET = time(9, 30)


def _catchup_clock(now_et: datetime) -> datetime:
    """啟動／晉升補跑使用的時鐘：一般為實際時間。

    唯一例外是剛開盤（09:30:00–09:32:29）：實際時間在正規盤內、格點時間仍在盤前時
    沿用格點時間，開盤後首個排程 tick 之前不執行盤中階段。
    """
    grid = _snap_to_tick_grid(now_et)
    if grid.time() < _REGULAR_OPEN_ET <= now_et.time():
        return grid
    return now_et


VERDICT_WOULD_PUSH = "WOULD_PUSH"
VERDICT_SILENCED = "SILENCED"
VERDICT_INFO = "INFO"

# 體制 C 分派列的 channel 標記（重啟後以此回推當日是否已派發）
CHANNEL_REGIME_C = "REGIME_C"
# 多頭停損鎖 P0 卡的 channel 標記
CHANNEL_LONG_STOPOUT = "LONG_STOPOUT"
# HY OAS 觸發退出 +2x ETF（QLD／SSO）的 channel 標記
CHANNEL_PLUS2X_HY_OAS = "PLUS2X_HY_OAS"

# B／C → A 延後核心輪動的待辦（單一列，跨重啟保留）
PENDING_CORE_ROTATION_KV_KEY = "push_engine_core_rotation_pending"
# 總經尾盤已保留部位（值為交易日），HY OAS 讀取失敗期間據此不改出清倉卡
CH4_TAIL_KEPT_KV_PREFIX = "push_engine_ch4_tail_kept_"
CC_UNLOCK_CACHE_MINUTES = 30
LOG_SCAN_LIMIT = 5000
MAX_NEXT_DATE_LOOKAHEAD_DAYS = 10
BOXX_SYMBOL = "BOXX"
# 體制 C 分派只看現貨持倉：−1x／−3x 反向 ETF 與泊車用的 BOXX 不算核心持倉
_NON_CORE_SYMBOLS: frozenset[str] = (
    MINUS1X_ETF_SYMBOLS | MINUS3X_ETF_SYMBOLS | frozenset({BOXX_SYMBOL})
)

_REMINDER_DEADLINE_NOTE = "今日 10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後執行"


# ── 小工具 ───────────────────────────────────────────────────────────
def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _finite_number_or_str(value: object) -> Optional[float]:
    """有限數值或數字字串轉 float；供 JSON 反序列化字串鍵解析。"""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            result = float(text)
        except ValueError:
            return None
        return result if math.isfinite(result) else None
    return _finite(value)


def _json_safe(value: object) -> Optional[float]:
    """日誌 payload 用：非有限值一律寫 None（避免 NaN 進 JSON）。"""
    return _finite(value)


def _window(
    trade_date: date, start: time, length: timedelta
) -> tuple[datetime, datetime]:
    """某交易日的 ET 視窗 [start, start + length)。"""
    begin = datetime.combine(trade_date, start, tzinfo=ET_TZ)
    return begin, begin + length


def _in_window(now_et: datetime, window: tuple[datetime, datetime]) -> bool:
    return window[0] <= now_et < window[1]


def _utc_text_to_et_time(text: str) -> time:
    parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return to_et(parsed).time().replace(microsecond=0)


def _core_reentry_ready(
    decision: RegimeDecision, inputs: Optional[MarketRegimeInputs]
) -> bool:
    """B／C → A 回補核心基地的條件：SPX 緩衝非負且 VTS <= 1.00（缺值視為不成立）。"""
    vts_ratio = inputs.vts_ratio if inputs is not None else None
    return (
        decision.spx_buffer_pct is not None
        and decision.spx_buffer_pct >= -1e-9
        and vts_ratio is not None
        and vts_ratio <= 1.00 + 1e-9
    )


def _month_keys(start: date, end: date) -> list[str]:
    keys: list[str] = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        keys.append(cursor.strftime("%Y-%m"))
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == 12
            else date(cursor.year, cursor.month + 1, 1)
        )
    return keys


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


def _next_trading_date(trade_date: date) -> Optional[date]:
    """trade_date 之後的下一個 NYSE 交易日（同步，須在執行緒中呼叫）。"""
    for offset in range(1, MAX_NEXT_DATE_LOOKAHEAD_DAYS + 1):
        candidate = trade_date + timedelta(days=offset)
        if market_time.is_nyse_trading_day(candidate):
            return candidate
    return None


def _holding_trading_days(acquired_at: object, trade_date: date) -> Optional[int]:
    """已持有交易日數（同步，須在執行緒中呼叫）；acquired_at 無法解析回 None。"""
    acquired = _parse_acquired_date(acquired_at)
    if acquired is None:
        return None
    return market_time.count_nyse_sessions_after(acquired, trade_date)


def _quantity(row: dict[str, Any]) -> float:
    """持倉股數；缺失或無效回 NaN（不當成 0）。

    列資料須經 `_read_holdings_strict` 取得（股數已改為嚴格讀取值）。
    """
    value = _finite(row.get("quantity"))
    return float("nan") if value is None else value


def _read_holdings_strict(user_id: int) -> list[dict[str, Any]]:
    """同步讀取持倉列（須在執行緒中呼叫）；股數取自嚴格讀取，缺值或無效為 NaN。

    中繼資料（avg_cost、acquired_at）仍來自 `get_user_holdings`；其 quantity 會把缺值
    補成 0.0，故以嚴格讀取值覆寫。同標的多列時嚴格值為合計，只保留第一列避免重複計算。
    任一讀取拋例外即向上拋出，由呼叫端視為未知。
    """
    rows = get_user_holdings(user_id)
    strict = get_holding_quantities_strict(user_id)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        symbol = str(row.get("symbol") or "").upper()
        if symbol in seen:
            continue
        seen.add(symbol)
        qty = strict.get(symbol)
        merged = dict(row)
        merged["quantity"] = float("nan") if qty is None else qty
        result.append(merged)
    return result


def _gtc90_still_live(created_at: object, now_utc: datetime) -> bool:
    """GTC_90 委託是否仍在 90 天效期內；`created_at` 缺值或無法解析回 False。

    `created_at` 為 SQLite `CURRENT_TIMESTAMP`（UTC，`YYYY-MM-DD HH:MM:SS`）。
    """
    try:
        created = datetime.strptime(str(created_at), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return now_utc - created.replace(tzinfo=timezone.utc) <= _GTC_90_LIFETIME


def _protective_stop_price(
    orders: list[dict[str, Any]], symbol: str, shares: float, *, now_utc: datetime
) -> Optional[float]:
    """涵蓋全部持股、可保護隔夜部位的 STOP MARKET 賣單之最高停損價；沒有則回 None。

    僅未逾 90 天效期的 GTC_90 能保護隔夜持倉；任一欄位缺值或無效的列不算。
    """
    best: Optional[float] = None
    for order in orders:
        stop = _finite(order.get("stop_price"))
        qty = _finite(order.get("quantity"))
        if (
            str(order.get("symbol") or "").upper() == symbol
            and str(order.get("side") or "").upper() == "SELL"
            and str(order.get("order_type") or "").upper() == "STOP"
            and str(order.get("validity") or "").upper() == "GTC_90"
            and _gtc90_still_live(order.get("created_at"), now_utc)
            and stop is not None
            and stop > 0
            and qty is not None
            and qty >= shares
            and (best is None or stop > best)
        ):
            best = stop
    return best


def _has_stop_market_protection(
    orders: list[dict[str, Any]], symbol: str, shares: float, *, now_utc: datetime
) -> bool:
    """是否有一張涵蓋全部持股、可保護隔夜部位的 STOP MARKET 賣單。"""
    return _protective_stop_price(orders, symbol, shares, now_utc=now_utc) is not None


def _is_minus3x_held(row: dict[str, Any]) -> bool:
    return str(row.get("symbol") or "").upper() in MINUS3X_UNDERLYING


def _cc_flags_from_portfolio(rows: object) -> tuple[dict[str, Optional[bool]], bool]:
    """自 get_user_portfolio 列推出各標的是否有進行中的 short call。

    回傳 (旗標, 是否有無法解析的列)。quantity 無效的 call 列視為「未知」（None），
    除非同標的已確認有 short call；任何無法解析的列（結構錯誤、call 列缺標的）
    都使第二個回傳值為 True，呼叫端須把所有標的視為未知（不得當成沒有 CC）。
    """
    flags: dict[str, Optional[bool]] = {}
    if not isinstance(rows, (list, tuple)):
        return flags, True
    had_error = False
    for row in rows:
        try:
            symbol = str(row[1] or "").upper()
            opt_type = str(row[2] or "").lower()
            raw_qty = row[6]
        except (IndexError, TypeError, KeyError):
            had_error = True
            continue
        if opt_type != "call":
            continue
        if not symbol:
            had_error = True
            continue
        qty = _finite(raw_qty)
        if qty is None:
            if flags.get(symbol) is not True:
                flags[symbol] = None
        elif qty < 0:
            flags[symbol] = True
        else:
            flags.setdefault(symbol, False)
    return flags, had_error


class _LogUnavailable(Exception):
    """當日乾跑日誌讀取失敗或不完整；呼叫端須 fail-closed（不得當成沒有紀錄）。"""


@dataclass
class _RegimeMemory:
    """當日體制記憶：logged 為最近一筆 REGIME 列，known 為最近一個非 UNKNOWN 的體制。"""

    date_text: str
    logged: tuple[str, bool, bool]
    known: Optional[tuple[str, bool, bool]]


# ── 單輪 tick 的暫存狀態（所有外部讀取都在此惰性、單輪一次）──────────────
@dataclass
class _Tick:
    now_et: datetime
    trade_date: date
    session: SessionContext
    regime: str = "UNKNOWN"
    inputs_loaded: bool = False
    inputs: Optional[MarketRegimeInputs] = None
    macro: Optional[tuple[list[MacroEvent], bool]] = None
    log_rows: Optional[list[dict[str, Any]]] = None
    log_failed: bool = False
    momentum: dict[str, Optional[float]] = field(default_factory=dict)
    quotes: dict[str, Optional[float]] = field(default_factory=dict)
    daily: dict[int, DailyCounters] = field(default_factory=dict)
    # 現金情境（A／B）：通道掃描載入帳戶後寫入；缺值一律按 A
    cash_scenarios: dict[int, CashScenario] = field(default_factory=dict)
    # 本輪已放行的通道 1 第 1 段乾跑進場數（佔槽位）
    ch1_slots_reserved: dict[int, int] = field(default_factory=dict)
    # 本輪已放行的體制 B 乾跑進場保留額度（第 0 段、RS Leader 與預估停損佔 NAV %）
    stage0_reserved: dict[int, list[tuple[str, float]]] = field(default_factory=dict)
    rs_leader_reserved: dict[int, tuple[str, float]] = field(default_factory=dict)
    regime_b_stop_loss_reserved: dict[int, list[float]] = field(default_factory=dict)
    regime_decision: Optional[RegimeDecision] = None
    gex_calls: dict[str, Optional[float]] = field(default_factory=dict)
    ch4_force_liquidated: set[tuple[int, str]] = field(default_factory=set)
    # 體制參數組：每位使用者每輪最多讀一次；守門值 None 代表讀取失敗
    entry_profiles: dict[int, RegimeRiskProfile] = field(default_factory=dict)
    guard_profiles: dict[int, Optional[RegimeRiskProfile]] = field(default_factory=dict)
    exit_guard_profiles: dict[int, Optional[RegimeRiskProfile]] = field(
        default_factory=dict
    )
    # HY OAS 三段式曝險節流閥狀態：單輪最多讀取一次，失敗改採不可用狀態
    hy_oas_state: Optional[HyOasState] = None
    hy_oas_loaded: bool = False

    @property
    def date_text(self) -> str:
        return self.trade_date.isoformat()

    @property
    def grid_et(self) -> datetime:
        """節流比較與時戳用的格點時間。"""
        return _snap_to_tick_grid(self.now_et)


_Ch4EmitStatus = Literal["EMITTED", "ALREADY_EMITTED", "LOG_UNAVAILABLE", "REFUSED"]


def _live_ch4_positions(
    positions: Sequence[push_state.EnginePosition],
) -> list[push_state.EnginePosition]:
    """所有仍持有的通道 4 持倉（依代號排序）；出場守衛需逐檔評估。"""
    return sorted(
        (
            p
            for p in positions
            if p.channel == push_state.CHANNEL_CH4
            and not (p.shares is not None and p.shares <= 0)
        ),
        key=lambda p: p.symbol,
    )


class PushEngineDryRunCog(commands.Cog):
    """推播引擎 v2.2 排程與即時派發 Cog（依 /notif_settings 派發，只建議不下單）。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._done: BoundedCache = BoundedCache(max_size=128)
        self._session_cache: BoundedCache = BoundedCache(max_size=16)
        self._stopout_seen: BoundedCache = BoundedCache(max_size=512)
        # 停損 P0 卡已送出記號：(日期, 使用者, 標的) 與 (日期, 使用者)
        self._stopout_card_seen: BoundedCache = BoundedCache(max_size=1024)
        self._ch4_exit_seen: BoundedCache = BoundedCache(max_size=256)
        self._pos_exit_seen: BoundedCache = BoundedCache(max_size=256)
        self._core_rotation_seen: BoundedCache = BoundedCache(max_size=256)
        self._ch4_trailing_seen: BoundedCache = BoundedCache(max_size=256)
        self._plus2x_exit_seen: BoundedCache = BoundedCache(max_size=256)
        self._regime_state: Optional[_RegimeMemory] = None
        # 本實例最後一次完成體制 C 分派的交易日
        self._regime_c_dispatched_date: Optional[str] = None
        # B／C → A 尚未完成的核心輪動：(交易日, 原體制)；記憶體為準，另存一列 kv
        self._pending_core_rotation_from: Optional[tuple[str, str]] = None
        # 本次 B／C → A 轉入中「資料完整且無建議」的使用者去重鍵；新的轉入時清空
        self._core_rotation_no_advice: BoundedCache = BoundedCache(max_size=256)
        # 最後一次成功寫入（或讀到）的 kv 內容
        self._persisted_core_rotation: Optional[tuple[str, str]] = None
        # 推播未交付的使用者去重鍵：重試時不以日誌列視為已完成
        self._core_rotation_undelivered: BoundedCache = BoundedCache(max_size=256)
        # 帳戶快照缺資料已記過 warning 的 seen_key（含日期，故每日一次）
        self._core_rotation_missing_warned: BoundedCache = BoundedCache(max_size=256)
        self._tick_lock = asyncio.Lock()
        self._leader_tick_seen = False
        self._leader_catchup_task: Optional[asyncio.Task[None]] = None
        self._overdue_seen: BoundedCache = BoundedCache(max_size=256)
        self._unattributed_seen: BoundedCache = BoundedCache(max_size=512)
        self._cc_unlock: Optional[tuple[datetime, Optional[bool]]] = None
        self._ch1 = Ch1DryRunPhases(self)
        self._cc_sell = CcSellPhase(self)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self.push_engine_task.start()

    async def cog_unload(self) -> None:
        self.push_engine_task.cancel()
        if self._leader_catchup_task is not None:
            self._leader_catchup_task.cancel()

    @tasks.loop(time=PUSH_ENGINE_TICK_TIMES)
    async def push_engine_task(self) -> None:
        """每 5 分鐘邊界後 150 秒輪詢一次（leader、記憶體、交易日守衛都在 run_tick 內）。"""
        try:
            await self.run_tick(datetime.now(ET_TZ))
        except Exception:
            logger.exception("[PushEngineDryRun] 本輪 tick 發生未預期例外")

    @push_engine_task.before_loop
    async def before_push_engine_task(self) -> None:
        await self.bot.wait_until_ready()
        # 明確時刻排程不會在啟動時立刻跑第一輪；補跑一次，避免重啟落在節點視窗末段時
        # 漏掉該節點。before_loop 拋例外會讓整個迴圈起不來，故在此攔下。
        # 藍綠部署時此刻可能尚未取得 leader：改由背景任務在晉升後補跑，不阻塞迴圈啟動。
        if not getattr(self.bot, "_is_leader_instance", False):
            self._start_leader_catchup_watch()
            return
        try:
            await self.run_tick(_catchup_clock(datetime.now(ET_TZ)))
        except Exception:
            logger.exception("[PushEngineDryRun] 啟動補跑 tick 發生未預期例外")

    def _start_leader_catchup_watch(self) -> None:
        if self._leader_catchup_task is None:
            self._leader_catchup_task = asyncio.create_task(
                self._leader_promotion_catchup()
            )

    async def _leader_promotion_catchup(self) -> None:
        """等到晉升 leader 後補跑一輪；晉升後排程 tick 已先跑過則不重複。

        每個 cog 生命週期只做一次；之後失去又取回租約時，由下一個排程 tick 接手。
        """
        while not getattr(self.bot, "_is_leader_instance", False):
            await asyncio.sleep(LEADER_CATCHUP_POLL_SECONDS)
        if self._leader_tick_seen:
            return
        try:
            await self.run_tick(_catchup_clock(datetime.now(ET_TZ)))
        except Exception:
            logger.exception("[PushEngineDryRun] leader 晉升補跑 tick 發生未預期例外")

    # ── 公開入口 ─────────────────────────────────────────────────────
    async def run_tick(self, now_et: datetime) -> None:
        """執行一輪評估；非 leader、記憶體不安全或非交易日時為 no-op。"""
        if not getattr(self.bot, "_is_leader_instance", False):
            return
        if not is_memory_safe():
            logger.warning("[PushEngineDryRun] VPS 記憶體使用率超標，跳過本輪推播引擎")
            return

        # 晉升補跑與排程 tick 可能重疊，序列化以免重複分派
        async with self._tick_lock:
            # 等鎖期間可能已失去 leader
            if not getattr(self.bot, "_is_leader_instance", False):
                return
            self._leader_tick_seen = True
            now_et = to_et(now_et)
            trade_date = now_et.date()
            session = await self._load_session(trade_date)
            if session is None or not session.is_trading_day:
                return

            enabled_users = await self._all_user_ids()
            if enabled_users is not None and len(enabled_users) == 0:
                logger.debug(
                    "[PushEngineDryRun] 所有已註冊使用者皆已關閉 push_engine 掃描，略過本輪"
                )
                return

            tick = _Tick(now_et=now_et, trade_date=trade_date, session=session)
            if (
                self._regime_state is not None
                and self._regime_state.date_text == tick.date_text
            ):
                tick.regime = self._regime_state.logged[0]
            phases = (
                self._phase_position_sync,
                self._phase_overdue,
                self._phase_stop_touches,
                self._phase_regime,
                self._phase_ch4,
                self._phase_reminder,
                self._phase_execution,
                self._phase_tail,
                self._phase_verify,
                self._phase_ch1,
                self._phase_cc_sell,
                self._phase_opex_archive,
                self._phase_opex_reeval,
                # 必須排最後：影子紀錄不得延後任何卡片
                self._phase_rotation_shadow,
            )
            for phase in phases:
                try:
                    await phase(tick)
                except Exception:
                    logger.exception(
                        f"[PushEngineDryRun] 階段 {phase.__name__} 發生例外"
                    )

    # ── 持倉同步（每輪第一階段）──────────────────────────────────────
    async def _phase_position_sync(self, tick: _Tick) -> None:
        """對齊登記持股與引擎持倉：建立（限可歸因的 P1 進場卡）、更新、移除與 CC 旗標。

        只追蹤多頭持倉（quantity < 0 視為非多頭引擎持倉；== 0 為已平倉）。
        使用者登記 STOP 委託之前，T+3／T+4 時間停損與總經前清倉規則仍然適用。
        任一讀取失敗即略過該使用者（不寫入，下一輪重試）；本階段不發送任何通知。
        """
        users = await self._all_user_ids()
        if users is None:
            return
        for user_id in users:
            try:
                await self._position_sync_user(tick, user_id)
            except Exception:
                logger.exception(f"[PushEngineDryRun] 使用者 {user_id} 持倉同步失敗")

    async def _position_sync_user(self, tick: _Tick, user_id: int) -> None:
        since = (tick.trade_date - timedelta(days=10)).isoformat()
        rows = await asyncio.to_thread(_read_holdings_strict, user_id)
        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        orders = await asyncio.to_thread(get_user_active_orders, user_id)
        sends = await asyncio.to_thread(
            push_state.get_t1_p1_sends, user_id, since, skip_unknown=True
        )
        await position_sync.mirror_t1_sends(user_id, MODE, sends)
        cards = await asyncio.to_thread(
            push_state.get_unconsumed_entry_cards, user_id, MODE, since
        )
        known_cards = await asyncio.to_thread(
            position_sync.read_known_entry_cards,
            user_id,
            MODE,
            [p.entry_card_id for p in positions if p.entry_card_id is not None],
        )
        ch4 = push_state.CHANNEL_CH4
        ch4_symbols = {p.symbol.upper() for p in positions if p.channel == ch4}
        ch4_symbols.update(c.symbol.upper() for c in cards if c.channel == ch4)
        meta_by_symbol: dict[str, push_state.Ch4Meta] = {}
        for symbol in sorted(ch4_symbols):
            meta = await asyncio.to_thread(
                push_state.get_ch4_meta, user_id, MODE, symbol
            )
            if meta is not None:
                meta_by_symbol[symbol] = meta

        now_utc = tick.now_et.astimezone(timezone.utc)
        holdings: list[position_sync.HoldingSnapshot] = []
        protective: dict[str, float] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "").upper()
            if not symbol:
                continue
            qty = _finite(row.get("quantity"))
            avg = _finite(row.get("avg_cost"))
            acquired = row.get("acquired_at")
            holdings.append(
                position_sync.HoldingSnapshot(
                    symbol=symbol,
                    quantity=qty,
                    avg_cost=avg if avg is not None and avg > 0 else None,
                    acquired_at=acquired if isinstance(acquired, str) else None,
                )
            )
            if qty is not None and qty > 0:
                stop = _protective_stop_price(orders, symbol, qty, now_utc=now_utc)
                if stop is not None:
                    protective[symbol] = stop

        plan = position_sync.plan_position_sync(
            holdings,
            positions,
            cards,
            existing_ch4_meta=frozenset(meta_by_symbol),
            excluded_symbols=_NON_CORE_SYMBOLS,
            now_et=tick.now_et,
            is_trading_day=market_time.is_nyse_trading_day,
            protective_stops=protective,
            known_cards=known_cards,
            ch4_meta_by_symbol=meta_by_symbol,
        )
        await position_sync.apply_position_sync(user_id, MODE, plan)
        for symbol in plan.unattributed:
            key = f"{tick.date_text}:{user_id}:{symbol}"
            if key not in self._unattributed_seen:
                self._unattributed_seen[key] = True
                logger.info(
                    f"[PushEngineDryRun] 使用者 {user_id} 持股 {symbol} "
                    "無可歸因的 P1 進場卡，不納入引擎持倉"
                )

        try:
            portfolio = await asyncio.to_thread(get_user_portfolio, user_id)
            flags, parse_error = _cc_flags_from_portfolio(portfolio)
            if parse_error:
                return
            await position_sync.mirror_cc_flags(
                user_id,
                MODE,
                flags,
                position_sync.tracked_symbols_after(positions, plan),
            )
        except Exception:
            logger.exception(f"[PushEngineDryRun] 使用者 {user_id} CC 旗標鏡像失敗")

    # ── 通道 1 與 OpEx（實作在 push_engine_ch1）──────────────────────
    async def _phase_ch1(self, tick: _Tick) -> None:
        await self._ch1.phase_ch1(tick)

    async def _phase_cc_sell(self, tick: _Tick) -> None:
        await self._cc_sell.run(tick)

    async def _phase_opex_archive(self, tick: _Tick) -> None:
        await self._ch1.phase_opex_archive(tick)

    async def _phase_opex_reeval(self, tick: _Tick) -> None:
        await self._ch1.phase_opex_reeval(tick)

    # ── 時段／行事曆 ─────────────────────────────────────────────────
    async def _load_session(self, day: date) -> Optional[SessionContext]:
        key = day.isoformat()
        cached = self._session_cache.get(key)
        if isinstance(cached, SessionContext):
            return cached
        try:
            bounds = await asyncio.to_thread(
                market_time.get_session_bounds_utc, day, day
            )
            if key in bounds:
                open_utc, close_utc = bounds[key]
                session = SessionContext(
                    True,
                    _utc_text_to_et_time(open_utc),
                    _utc_text_to_et_time(close_utc),
                )
            else:
                session = SessionContext(False, time(9, 30), time(16, 0))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取 {key} 交易時段失敗，本輪略過: {exc}"
            )
            return None
        self._session_cache[key] = session
        return session

    def _in_regular_session(self, tick: _Tick) -> bool:
        t = tick.now_et.time()
        return tick.session.session_open_et <= t < tick.session.session_close_et

    # ── 外部資料（每個都包 try/except，失敗回保守值）───────────────────
    async def _regime_inputs(self, tick: _Tick) -> Optional[MarketRegimeInputs]:
        if not tick.inputs_loaded:
            tick.inputs_loaded = True
            try:
                tick.inputs = await get_market_regime_inputs()
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 取得體制輸入失敗: {exc}")
                tick.inputs = None
        return tick.inputs

    async def _unlock_allowed(self, now_et: datetime) -> Optional[bool]:
        """CC 解鎖許可（快取 30 分鐘）；查詢失敗回 None（視同被擋）。"""
        cached = self._cc_unlock
        if cached is not None and now_et - cached[0] < timedelta(
            minutes=CC_UNLOCK_CACHE_MINUTES
        ):
            return cached[1]
        try:
            allowed: Optional[bool] = bool(await is_covered_call_unlock_allowed())
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 查詢 CC 解鎖狀態失敗，視同被擋: {exc}")
            return None
        self._cc_unlock = (now_et, allowed)
        return allowed

    async def _hy_oas_state(self, tick: _Tick) -> HyOasState:
        """取得單輪快取之 HY OAS 節流閥狀態；異常或缺失一律退回不可用狀態（限制新進場）。"""
        if not tick.hy_oas_loaded:
            tick.hy_oas_loaded = True
            try:
                state = await get_hy_oas_state()
                tick.hy_oas_state = (
                    state if state is not None else HY_OAS_UNAVAILABLE_STATE
                )
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 讀取 HY OAS 狀態失敗，暫以警戒處理: {exc}"
                )
                tick.hy_oas_state = HY_OAS_UNAVAILABLE_STATE
        return tick.hy_oas_state or HY_OAS_UNAVAILABLE_STATE

    async def _live_regime(self, tick: _Tick) -> RegimeDecision:
        inputs = await self._regime_inputs(tick)
        unlock = await self._unlock_allowed(tick.now_et)
        hy = await self._hy_oas_state(tick)
        return route_regime(
            inputs.spy_spot if inputs else None,
            inputs.gamma_flip if inputs else None,
            inputs.vix if inputs else None,
            inputs.vts_ratio if inputs else None,
            None if unlock is None else (not unlock),
            hy_oas_tier=hy.effective_tier,
            hy_oas_hysteresis_locked=hy.hysteresis_locked,
            hy_oas_available=hy.data_available,
        )

    async def _entry_profile(
        self, tick: _Tick, user_id: int, regime: Optional[RegimeDecision] = None
    ) -> RegimeRiskProfile:
        """出卡當下生效的參數組；未處於擴張狀態時不查即時體制。"""
        cached = tick.entry_profiles.get(user_id)
        if cached is not None:
            return cached
        mode, state, read_ok = await regime_profile_service.load_effective_inputs(
            user_id
        )
        if (
            not read_ok
            or mode != PROFILE_MODE_AUTO
            or state is None
            or state.entry_profile != "AGGRESSIVE"
        ):
            tick.entry_profiles[user_id] = REGIME_PROFILE_CONSERVATIVE
            return REGIME_PROFILE_CONSERVATIVE
        decision = regime or tick.regime_decision or await self._live_regime(tick)
        hy = await self._hy_oas_state(tick)
        profile = effective_entry_profile(
            state,
            mode=mode,
            live_regime=decision.regime,
            live_unlock_aggressive_equity=decision.unlock_aggressive_equity,
            hy_oas_tier=hy.effective_tier,
            hy_oas_hysteresis_locked=hy.hysteresis_locked,
        )
        tick.entry_profiles[user_id] = profile
        return profile

    async def _guard_profile(
        self, tick: _Tick, user_id: int
    ) -> Optional[RegimeRiskProfile]:
        """進場閘門用的守門參數組：HY OAS 不允許積極模式（含狀態不可用）時回基準版。"""
        hy = await self._hy_oas_state(tick)
        if not resolve_throttle_caps(hy).allow_aggressive_mode:
            return REGIME_PROFILE_CONSERVATIVE
        if user_id not in tick.guard_profiles:
            tick.guard_profiles[
                user_id
            ] = await regime_profile_service.get_guard_profile(user_id)
        return tick.guard_profiles[user_id]

    async def _exit_guard_profile(
        self, tick: _Tick, user_id: int
    ) -> Optional[RegimeRiskProfile]:
        """既有部位出場與燈號用的持久化守門參數組；讀取失敗回 None。

        HY OAS 狀態不可用時沿用持久化值，不得因此收緊清倉線。
        """
        if user_id not in tick.exit_guard_profiles:
            tick.exit_guard_profiles[
                user_id
            ] = await regime_profile_service.get_guard_profile(user_id)
        return tick.exit_guard_profiles[user_id]

    async def _last_price(self, tick: _Tick, symbol: str) -> Optional[float]:
        key = symbol.upper()
        if key not in tick.quotes:
            price: Optional[float] = None
            try:
                quote = await get_quote(key)
                value = _finite(quote.get("c")) if isinstance(quote, dict) else None
                price = value if value is not None and value > 0 else None
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 取得 {key} 報價失敗: {exc}")
            tick.quotes[key] = price
        return tick.quotes[key]

    async def _underlying_momentum(
        self, tick: _Tick, underlying: str
    ) -> Optional[float]:
        if underlying not in tick.momentum:
            value: Optional[float] = None
            try:
                matrix, _ = await fetch_psq_matrix(underlying)
                state = matrix.get("D")
                value = _finite(state.momentum_value) if state is not None else None
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 取得 {underlying} 日線動能失敗: {exc}"
                )
            tick.momentum[underlying] = value
        return tick.momentum[underlying]

    async def _macro_context(self, tick: _Tick) -> tuple[list[MacroEvent], bool]:
        if tick.macro is not None:
            return tick.macro
        events: list[MacroEvent] = []
        known = False
        try:
            lo = tick.trade_date - timedelta(days=1)
            hi = tick.trade_date + timedelta(days=5)

            def _read() -> tuple[list[dict[str, Any]], bool]:
                months_ok = all(
                    get_macro_month_status(key) is not None
                    for key in _month_keys(lo, hi)
                )
                rows = read_macro_events_between(lo.isoformat(), hi.isoformat())
                return rows, months_ok

            rows, known = await asyncio.to_thread(_read)
            for row in rows:
                raw_time = row.get("event_time")
                try:
                    when = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                except ValueError:
                    known = False  # 事件時間無法解析：無法確認黑窗，fail-closed
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                events.append(
                    MacroEvent(
                        name=str(row.get("event") or ""),
                        event_time_utc=when,
                        country=row.get("country"),
                    )
                )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取總經日曆失敗，視為日曆未知: {exc}")
            events, known = [], False
        tick.macro = (events, known)
        return tick.macro

    async def _daily_counters(self, tick: _Tick, user_id: int) -> DailyCounters:
        cached = tick.daily.get(user_id)
        if cached is not None:
            return cached
        try:
            state = await asyncio.to_thread(
                push_state.get_daily_state, user_id, MODE, tick.date_text
            )
            # 停損鎖跨命名空間讀取：LIVE（T+1）記錄的停損同樣鎖住本引擎
            stopout = await asyncio.to_thread(
                push_state.has_long_stopout_any_mode, user_id, tick.date_text
            )
            valve = await escape_valve_service.get_escape_valve_entry_block(user_id)
            counters = DailyCounters(
                state.active_trades_today,
                stopout,
                mdd_red_lockout=await mdd_guard_service.is_red_lockout_active(
                    user_id, tick.trade_date
                ),
                escape_valve_block=None if valve is None else valve.reason,
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 每日計數失敗: {exc}"
            )
            # fail-closed：視為熔斷已滿、今日已停損、MDD 紅燈鎖定且逃生閥封鎖
            counters = DailyCounters(
                DAILY_CIRCUIT_BREAKER_MAX_TRADES,
                True,
                True,
                escape_valve_block=ESCAPE_VALVE_UNKNOWN_REASON,
            )
        tick.daily[user_id] = counters
        return counters

    async def _log_rows(self, tick: _Tick) -> Optional[list[dict[str, Any]]]:
        """當日乾跑日誌（新到舊），每輪最多讀一次。

        讀取失敗或筆數達上限（可能被截斷）回 None，且失敗結果只在本輪內記住、
        不跨輪快取；呼叫端必須把 None 當成「未知」，不得當成「沒有紀錄」。
        """
        if tick.log_failed:
            return None
        if tick.log_rows is None:
            try:
                rows = await asyncio.to_thread(
                    push_state.get_dry_run_log,
                    tick.date_text,
                    None,
                    LOG_SCAN_LIMIT,
                    _CONTROL_EVENT_KINDS,
                )
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 讀取當日乾跑日誌失敗: {exc}")
                tick.log_failed = True
                return None
            if len(rows) >= LOG_SCAN_LIMIT:
                logger.warning(
                    f"[PushEngineDryRun] 當日乾跑日誌筆數達上限 {LOG_SCAN_LIMIT}，"
                    "視為讀取不完整"
                )
                tick.log_failed = True
                return None
            tick.log_rows = rows
        return tick.log_rows

    async def _require_log_rows(self, tick: _Tick) -> list[dict[str, Any]]:
        rows = await self._log_rows(tick)
        if rows is None:
            raise _LogUnavailable("當日乾跑日誌不可用")
        return rows

    async def _was_delivered(self, dedup_key: str) -> bool:
        """持久去重鍵存在才代表 DM 已入列；日誌列在 notify 之前寫入，不能單獨當作已送出。

        讀取失敗拋 `_LogUnavailable`：是否送達未知，呼叫端本輪不出卡、不視為完成。
        """
        try:
            return bool(await asyncio.to_thread(get_kv_cache_or_raise, dedup_key))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取推播去重鍵失敗: {type(exc).__name__}"
            )
            raise _LogUnavailable("推播去重鍵不可讀") from exc

    async def _all_user_ids(self) -> Optional[list[int]]:
        """使用者清單；讀取失敗或為空回 None（fail-closed，呼叫端須視為失敗並重試）。

        `get_all_user_ids` 會吞掉例外並回空清單，因此空清單無法與「真的沒有使用者」
        區分；視為失敗只會造成無害的重試。若存在註冊使用者且全體皆已關閉
        `push_engine` 掃描開關，則回傳空清單 `[]`（表示刻意停用而非讀取失敗）。
        """
        try:
            users = await asyncio.to_thread(get_all_user_ids)
            ids = sorted({int(u) for u in users})
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取使用者清單失敗: {exc}")
            return None
        if not ids:
            logger.warning(
                "[PushEngineDryRun] 使用者清單為空，視為讀取失敗，下一輪重試"
            )
            return None
        return await filter_scanner_users(ids, "push_engine")

    # ── 靜默防火牆＋冷卻＋日誌 ─────────────────────────────────────────
    async def _gate(
        self,
        tick: _Tick,
        user_id: int,
        request: SignalRequest,
        *,
        commit_cooldown: bool = True,
    ) -> GateDecision:
        """讀冷卻 → 評估靜默防火牆 →（若 commit_cooldown）WOULD_PUSH 後寫回冷卻。"""
        events, known = await self._macro_context(tick)
        # 情境於評估時套用（不寫進快取）：較早的出場／P2 評估不得把情境凍結為 None
        counters = replace(
            await self._daily_counters(tick, user_id),
            cash_scenario=tick.cash_scenarios.get(user_id),
        )
        key = cooldown_key(request.symbol, request.channel, request.scope)
        cooldown: Optional[CooldownRecord] = None
        if key is not None:
            try:
                entry = await asyncio.to_thread(
                    push_state.get_cooldown, user_id, MODE, key
                )
                if entry is not None:
                    cooldown = CooldownRecord(entry.rank, entry.until_utc)
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 讀取冷卻失敗 ({key}): {exc}")
                # fail-closed：讀不到冷卻就當作仍在最高階級冷卻內
                cooldown = CooldownRecord(
                    rank=10_000, until_utc=tick.now_et + timedelta(hours=1)
                )
        decision = evaluate_silence_gate(
            request, tick.now_et, tick.session, events, known, counters, cooldown
        )
        if (
            commit_cooldown
            and decision.allowed
            and decision.new_cooldown is not None
            and decision.cooldown_key
        ):
            try:
                await push_state.set_cooldown(
                    user_id,
                    MODE,
                    decision.cooldown_key,
                    decision.new_cooldown.rank,
                    decision.new_cooldown.until_utc,
                )
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 寫入冷卻失敗 ({key}): {exc}")
        return decision

    async def _record(
        self,
        tick: _Tick,
        *,
        user_id: Optional[int],
        event_kind: str,
        verdict: str,
        reasons: tuple[str, ...],
        symbol: Optional[str] = None,
        priority: Optional[str] = None,
        channel: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> bool:
        return await push_state.log_dry_run(
            push_state.DryRunLogEntry(
                trade_date=tick.date_text,
                event_kind=event_kind,
                verdict=verdict,
                reasons=reasons,
                user_id=user_id,
                channel=channel,
                symbol=symbol,
                priority=priority,
                regime=tick.regime,
                payload=payload,
            )
        )

    async def _claim_trade(
        self, tick: _Tick, user_id: int, channel: Optional[str]
    ) -> bool:
        cap = daily_trade_cap(channel, tick.cash_scenarios.get(user_id))
        try:
            return await push_state.claim_active_trade(
                user_id, MODE, tick.date_text, cap
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 認領換倉額度失敗: {exc}"
            )
            return False
        finally:
            tick.daily.pop(user_id, None)

    async def _release_trade(self, tick: _Tick, user_id: int) -> None:
        try:
            await push_state.release_active_trade(user_id, MODE, tick.date_text)
        except Exception as exc:
            # 退回失敗時計數偏高（保守方向）
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 退回換倉額度失敗: {exc}"
            )
        finally:
            tick.daily.pop(user_id, None)

    async def _gate_and_record(
        self,
        tick: _Tick,
        user_id: int,
        request: SignalRequest,
        *,
        event_kind: str,
        reasons: tuple[str, ...],
        payload: dict[str, Any],
        channel: Optional[str] = None,
        embed: Optional[NexusEmbed] = None,
        notif_channel: Optional[NotificationKey] = None,
        dedup_key: Optional[str] = None,
        on_sent: Optional[Callable[[], Awaitable[None]]] = None,
        on_undelivered: Optional[Callable[[], None]] = None,
        record_log: bool = True,
    ) -> GateDecision:
        has_live_dm = embed is not None and notif_channel is not None
        decision = await self._gate(
            tick, user_id, request, commit_cooldown=not has_live_dm
        )
        claimed = False
        if (
            decision.allowed
            and has_live_dm
            and request.priority == QUOTA_PRIORITY
            and request.kind in QUOTA_KINDS
        ):
            claimed = await self._claim_trade(tick, user_id, request.channel)
            if not claimed:
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 未認領到換倉額度，{request.symbol} 不推播"
                )
                decision = replace(
                    decision,
                    allowed=False,
                    reasons=(
                        *decision.reasons,
                        "換倉額度認領失敗（額度已滿或寫入失敗），不推播（fail-closed）",
                    ),
                    new_cooldown=None,
                )
        verdict = VERDICT_WOULD_PUSH if decision.allowed else VERDICT_SILENCED
        all_reasons = (*reasons, *decision.reasons)
        try:
            if record_log:
                await self._record(
                    tick,
                    user_id=user_id,
                    event_kind=event_kind,
                    verdict=verdict,
                    reasons=all_reasons,
                    symbol=request.symbol,
                    priority=request.priority,
                    channel=channel,
                    payload=payload,
                )
        except BaseException:
            # 尚未交給 notify：可安全退回認領
            if claimed:
                await self._release_trade(tick, user_id)
            raise
        if decision.allowed and has_live_dm:
            assert embed is not None and notif_channel is not None
            mode_label = await self._mode_label(tick, user_id, request.priority)
            apply_mode_label(embed, mode_label)
            if (
                request.priority in ("P1", "P2")
                and tick.regime_decision is not None
                and tick.regime_decision.regime == "A"
            ):
                switch_line = format_unlock_switches(
                    tick.regime_decision.unlock_aggressive_equity,
                    tick.regime_decision.unlock_full_cc,
                )
                header_line = f"{mode_label} {switch_line}"
                existing = embed.description or ""
                if switch_line not in existing:
                    embed.description = (
                        f"{existing}\n{header_line}" if existing else header_line
                    )
            sent = False
            maybe_queued = False
            try:
                sent = bool(
                    await notify(
                        self.bot,
                        user_id,
                        notif_channel,
                        embed=embed,
                        dedup_key=dedup_key,
                    )
                )
            except Exception as exc:
                # notify 可能在 DM 已入列後才拋例外：保留認領（寧可多算）
                maybe_queued = True
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 即時推播失敗 ({notif_channel}): {exc}"
                )
            # 拋例外，或因已非 leader 而未入列：需要重試的呼叫端不得視為完成
            if on_undelivered is not None and (
                maybe_queued
                or (not sent and not getattr(self.bot, "_is_leader_instance", False))
            ):
                on_undelivered()
            if claimed and not sent and not maybe_queued:
                await self._release_trade(tick, user_id)
            if sent and decision.new_cooldown is not None and decision.cooldown_key:
                try:
                    await push_state.set_cooldown(
                        user_id,
                        MODE,
                        decision.cooldown_key,
                        decision.new_cooldown.rank,
                        decision.new_cooldown.until_utc,
                    )
                except Exception as exc:
                    logger.warning(
                        f"[PushEngineDryRun] 寫入冷卻失敗 ({decision.cooldown_key}): {exc}"
                    )
            # notify 拋例外時 DM 可能已入列，同樣視為已交付
            if on_sent is not None and (sent or maybe_queued):
                try:
                    await on_sent()
                except Exception as exc:
                    logger.warning(
                        f"[PushEngineDryRun] 使用者 {user_id} 推播後回呼失敗: {exc}"
                    )
        return decision

    async def _mode_label(self, tick: _Tick, user_id: int, priority: str) -> str:
        """卡片標題的模式前綴；P0 用守門參數組，其餘用進場參數組。"""
        try:
            if priority == "P0":
                return profile_mode_label(await self._exit_guard_profile(tick, user_id))
            return profile_mode_label(await self._entry_profile(tick, user_id))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 解析模式標籤失敗，以保守模式標示: {exc}"
            )
            return profile_mode_label(None)

    # ── 第 2 項：STOP 觸價 → mark_long_stopout ──────────────────────────
    async def _phase_stop_touches(self, tick: _Tick) -> None:
        """STOP 觸價 → 同日停損鎖，並推播 P0 停損卡。

        重置語意：停損鎖以美東曆日（`tick.date_text`）為鍵，寫入端（本階段與
        T+1 pipeline）與讀取端都只在正規交易時段（pipeline 另含收盤後 15 分鐘）
        運作，因此實際上於次一交易日 09:30 ET 重置；不使用
        23/5 交易日換日規則，不會在 21:00 ET 換日。
        """
        if not self._in_regular_session(tick):
            return
        orders = await asyncio.to_thread(get_all_active_orders)
        order_uids: list[int] = []
        for order in orders:
            try:
                order_uids.append(int(order["user_id"]))
            except (KeyError, TypeError, ValueError):
                continue
        enabled_uids = set(await filter_scanner_users(order_uids, "push_engine"))
        views: list[StopOrderView] = []
        stop_by_key: dict[tuple[int, str], float] = {}
        skipped_buy = 0
        for order in orders:
            try:
                user_id = int(order["user_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if user_id not in enabled_uids:
                continue
            order_type = str(order.get("order_type") or "").upper()
            side = str(order.get("side") or "").upper()
            if order_type not in ("STOP", "STOP_LIMIT"):
                continue
            if side == "BUY":
                # 只看多單停損（賣出方向；未知方向保守視為賣出）。active_orders.side
                # 預設為 BUY，舊資料可能被略過，故只記數量供觀察（不寫資料庫）。
                skipped_buy += 1
                continue
            stop = _finite(order.get("stop_price"))
            symbol = str(order.get("symbol") or "").upper()
            if not symbol or stop is None:
                continue
            views.append(StopOrderView(user_id, symbol, stop))
            stop_by_key[(user_id, symbol)] = stop
        if skipped_buy:
            logger.info(
                f"[PushEngineDryRun] 略過 {skipped_buy} 張 BUY 方向的 STOP 委託（不視為多單停損）"
            )

        prices: dict[str, float] = {}
        for symbol in sorted({v.symbol for v in views}):
            price = await self._last_price(tick, symbol)
            if price is not None:
                prices[symbol] = price

        for user_id, symbol in detect_long_stop_touches(views, prices):
            seen_key = f"{tick.date_text}:{user_id}:{symbol}"
            if self._stopout_seen.get(seen_key):
                continue
            try:
                await push_state.mark_long_stopout(user_id, MODE, tick.date_text)
                tick.daily.pop(user_id, None)
                if not self._stopout_card_seen.get(seen_key):
                    user_key = f"{tick.date_text}:{user_id}"
                    if await self._stopout_card_already_sent(
                        user_id, symbol, tick.date_text
                    ):
                        # 重啟後記憶體旗標歸零：以持久去重鍵判定已送過，不再重寫 EXIT 日誌
                        self._stopout_card_seen[seen_key] = True
                        self._stopout_card_seen[user_key] = True
                    else:
                        try:
                            await self._emit_stopout_card(
                                tick,
                                user_id,
                                symbol,
                                prices.get(symbol),
                                stop_by_key.get((user_id, symbol)),
                            )
                        except Exception:
                            # 已知限制：單檔卡片失敗時，同一輪由通用鎖卡擔任唯一一張
                            # P0 通知，單檔卡不在程序內重試；若重啟後價格仍在停損價
                            # 以下，單檔卡因去重鍵從未寫入，可能再補送一次。
                            logger.exception(
                                f"[PushEngineDryRun] 使用者 {user_id} {symbol} 停損卡發送失敗，"
                                "改由通用鎖卡通知"
                            )
                            self._stopout_card_seen[seen_key] = True
                        else:
                            self._stopout_card_seen[seen_key] = True
                            self._stopout_card_seen[user_key] = True
                state_rows = await self._log_rows(tick)
                if state_rows is None:
                    continue  # 日誌未知：寧可少寫，不標記已處理，下一輪重試
                already = any(
                    row.get("event_kind") == EVENT_STATE
                    and row.get("user_id") == user_id
                    and row.get("symbol") == symbol
                    for row in state_rows
                )
                if not already:
                    await self._record(
                        tick,
                        user_id=user_id,
                        event_kind=EVENT_STATE,
                        verdict=VERDICT_INFO,
                        reasons=("多單停損單觸價：今日 −3x 買入鎖定",),
                        symbol=symbol,
                        payload={
                            "last_price": _json_safe(prices.get(symbol)),
                            "stop_price": _json_safe(
                                stop_by_key.get((user_id, symbol))
                            ),
                        },
                    )
                self._stopout_seen[seen_key] = True
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 處理使用者 {user_id} {symbol} 停損觸價失敗"
                )

        await self._emit_stopout_lock_cards(tick)

    async def _stopout_card_already_sent(
        self, user_id: int, symbol: str, date_text: str
    ) -> bool:
        """讀持久去重鍵判斷單檔停損卡今日是否已送過；讀取失敗視為未送（notify 仍會去重）。"""
        key = f"push_live_stopout_{user_id}_{symbol}_{date_text}"
        try:
            return bool(await asyncio.to_thread(get_kv_cache, key))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取停損卡去重鍵 {key} 失敗，沿用原流程: {exc}"
            )
            return False

    async def _emit_stopout_card(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        last_price: Optional[float],
        stop_price: Optional[float],
    ) -> None:
        holding_gone = False
        try:
            quantities = await asyncio.to_thread(get_holding_quantities_strict, user_id)
            if symbol not in quantities:
                holding_gone = True
            else:
                qty = _finite(quantities[symbol])
                holding_gone = qty is not None and qty <= 0
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 持股失敗，停損卡不加註: {exc}"
            )
        card = build_long_stopout_card(
            symbol, last_price, stop_price, tick.now_et, holding_gone=holding_gone
        )
        generic_key = f"push_live_stopout_any_{user_id}_{tick.date_text}"

        async def _mark_generic() -> None:
            # 單檔卡已送出：同日通用鎖卡改由持久去重鍵擋下（重啟後亦然）
            try:
                ok = await save_kv_cache(generic_key, True)
                if not ok:
                    logger.warning(
                        f"[PushEngineDryRun] 寫入通用停損鎖卡去重鍵 {generic_key} 未成功"
                    )
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 寫入通用停損鎖卡去重鍵失敗: {exc}")

        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P0",
                kind="EXIT",
                symbol=symbol,
                channel=CHANNEL_LONG_STOPOUT,
            ),
            event_kind=EVENT_EXIT,
            reasons=("多單停損單觸價：今日新倉、加碼與 −3x 買入鎖定",),
            payload=card.to_dict(),
            channel=CHANNEL_LONG_STOPOUT,
            embed=build_push_p0_embed(card),
            notif_channel="push_engine_p0_risk",
            dedup_key=f"push_live_stopout_{user_id}_{symbol}_{tick.date_text}",
            on_sent=_mark_generic,
        )

    async def _emit_stopout_lock_cards(self, tick: _Tick) -> None:
        """停損鎖由其他路徑（T+1 LIVE）寫入時，每位使用者每日補送一張通用 P0 卡。"""
        users = await self._all_user_ids()
        if users is None:
            return
        for user_id in users:
            seen_key = f"{tick.date_text}:{user_id}"
            if self._stopout_card_seen.get(seen_key):
                continue
            generic_key = f"push_live_stopout_any_{user_id}_{tick.date_text}"
            try:
                if await asyncio.to_thread(get_kv_cache, generic_key):
                    # 單檔卡（或通用卡）已送過：不再補送，也不重寫 EXIT 日誌
                    self._stopout_card_seen[seen_key] = True
                    continue
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 讀取通用停損鎖卡去重鍵失敗，沿用原流程: {exc}"
                )
            try:
                locked = await asyncio.to_thread(
                    push_state.has_long_stopout_any_mode, user_id, tick.date_text
                )
                if locked is not True:
                    continue
                card = build_long_stopout_lock_card(tick.now_et)
                await self._gate_and_record(
                    tick,
                    user_id,
                    SignalRequest(
                        priority="P0", kind="EXIT", channel=CHANNEL_LONG_STOPOUT
                    ),
                    event_kind=EVENT_EXIT,
                    reasons=("多單停損鎖已啟用：今日新倉、加碼與 −3x 買入鎖定",),
                    payload=card.to_dict(),
                    channel=CHANNEL_LONG_STOPOUT,
                    embed=build_push_p0_embed(card),
                    notif_channel="push_engine_p0_risk",
                    dedup_key=generic_key,
                )
                self._stopout_card_seen[seen_key] = True
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 停損鎖通知失敗，下一輪重試: {exc}"
                )

    # ── 第 1 項：體制輪詢與轉入 C 分派 ──────────────────────────────────
    async def _regime_memory(self, tick: _Tick) -> Optional[_RegimeMemory]:
        """當日體制記憶；記憶體優先，重啟後由日誌回推（UNKNOWN 列不算已知體制）。"""
        mem = self._regime_state
        if mem is not None and mem.date_text == tick.date_text:
            return mem
        logged: Optional[tuple[str, bool, bool]] = None
        known: Optional[tuple[str, bool, bool]] = None
        for row in await self._require_log_rows(tick):  # 新到舊
            if row.get("event_kind") != EVENT_REGIME:
                continue
            payload = row.get("payload")
            if not (
                isinstance(payload, dict) and isinstance(payload.get("regime"), str)
            ):
                continue
            state = (
                str(payload["regime"]),
                payload.get("unlock_aggressive_equity") is True,
                payload.get("unlock_full_cc") is True,
            )
            if logged is None:
                logged = state
            if state[0] != "UNKNOWN":
                known = state
                break
        if logged is None:
            return None
        return _RegimeMemory(tick.date_text, logged, known)

    async def _phase_regime(self, tick: _Tick) -> None:
        if not self._in_regular_session(tick):
            return
        await self._load_pending_core_rotation(tick)
        inputs = await self._regime_inputs(tick)
        unlock = await self._unlock_allowed(tick.now_et)
        cc_open_blocked: Optional[bool] = None if unlock is None else (not unlock)
        hy = await self._hy_oas_state(tick)
        decision = route_regime(
            inputs.spy_spot if inputs else None,
            inputs.gamma_flip if inputs else None,
            inputs.vix if inputs else None,
            inputs.vts_ratio if inputs else None,
            cc_open_blocked,
            hy_oas_tier=hy.effective_tier,
            hy_oas_hysteresis_locked=hy.hysteresis_locked,
            hy_oas_available=hy.data_available,
        )
        tick.regime = decision.regime
        tick.regime_decision = decision
        current = (
            decision.regime,
            decision.unlock_aggressive_equity,
            decision.unlock_full_cc,
        )
        try:
            mem = await self._regime_memory(tick)
        except _LogUnavailable:
            logger.warning(
                "[PushEngineDryRun] 當日日誌不可用，體制階段本輪中止、下一輪重試"
            )
            return
        previous_logged = mem.logged if mem is not None else None
        previous_known = mem.known if mem is not None else None
        known_now = current if decision.regime != "UNKNOWN" else previous_known
        prev_regime_for_hy = (
            previous_known[0] if previous_known is not None else decision.regime
        )
        # UNKNOWN 視為沒有觀測：以「上一個已知體制」判斷是否轉入 C。
        entered_c = decision.regime == "C" and (
            previous_known is None or previous_known[0] != "C"
        )
        # 本實例今日尚未分派過體制 C（重啟或換 leader 後由日誌回推而非「轉入」）：
        # 補派一次，已送達者由 `_users_already_dispatched` 排除
        if (
            decision.regime == "C"
            and not entered_c
            and self._regime_c_dispatched_date != tick.date_text
        ):
            if await self._dispatch_regime_c_all(tick) == 0:
                self._regime_c_dispatched_date = tick.date_text
        if previous_logged == current:
            self._regime_state = _RegimeMemory(tick.date_text, current, known_now)
            if decision.regime == "C":
                await self._evaluate_rs_leader_regime_c_positions(tick, decision)
            dispatched = await self._retry_pending_core_rotation(
                tick, decision, inputs, hy
            )
            await self._dispatch_hy_oas_overlays(
                tick,
                prev_regime_for_hy,
                decision,
                inputs,
                core_rotation_dispatched=dispatched,
            )
            return

        # 先分派、最後才寫 REGIME 列：中途崩潰時，重啟後仍會偵測到「尚未記錄的轉入」，
        # 並以「晚於基準 REGIME 列的分派列」略過已送達的使用者。
        if entered_c:
            failures = await self._dispatch_regime_c_all(tick)
            if failures:
                logger.warning(
                    f"[PushEngineDryRun] 體制 C 分派有 {failures} 位使用者失敗，下一輪重試"
                )
                return
            self._regime_c_dispatched_date = tick.date_text
        await self._record(
            tick,
            user_id=None,
            event_kind=EVENT_REGIME,
            verdict=VERDICT_INFO,
            reasons=decision.reasons,
            priority=None,
            payload=self._regime_payload(decision, inputs, hy),
        )
        self._regime_state = _RegimeMemory(tick.date_text, current, known_now)
        rotation_dispatched = False
        if previous_known is not None and previous_known[0] != decision.regime:
            reentry = previous_known[0] in ("B", "C") and decision.regime == "A"
            if reentry:
                # 新的轉入：上一次轉入判定無建議的使用者重新評估
                self._core_rotation_no_advice.clear()
                # 先記待辦再分派：中途重啟或部分使用者失敗時仍會重試
                await self._set_pending_core_rotation(
                    (tick.date_text, previous_known[0])
                )
            rotation_dispatched = True
            done = await self._try_core_rotation(
                tick, previous_known[0], decision, inputs
            )
            eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
            if reentry and done and eff_tier not in (TIER_REDUCE, TIER_SYSTEMIC):
                await self._set_pending_core_rotation(None)
        if not rotation_dispatched:
            rotation_dispatched = await self._retry_pending_core_rotation(
                tick, decision, inputs, hy
            )
        elif decision.regime not in ("A", "UNKNOWN"):
            await self._set_pending_core_rotation(None)
        await self._dispatch_hy_oas_overlays(
            tick,
            prev_regime_for_hy,
            decision,
            inputs,
            core_rotation_dispatched=rotation_dispatched,
        )
        if decision.regime == "C":
            await self._evaluate_rs_leader_regime_c_positions(tick, decision)

    async def _try_core_rotation(
        self,
        tick: _Tick,
        prev_regime: str,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
    ) -> bool:
        try:
            return await self._dispatch_core_rotation_all(
                tick, prev_regime, decision, inputs
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 核心基地輪動評估失敗（不阻擋體制階段）: {exc}"
            )
            return False

    async def _set_pending_core_rotation(
        self, value: Optional[tuple[str, str]]
    ) -> None:
        """更新待辦；有變動且仍為 leader 才寫入 kv，寫入失敗以記憶體為準。

        清除前先讀 kv：內容已不是本實例最後寫入（或讀到）的值時（例如失去 leader
        期間由其他實例更新）不覆寫，改由下一次讀取採用。
        """
        self._pending_core_rotation_from = value
        if value == self._persisted_core_rotation:
            return
        if not getattr(self.bot, "_is_leader_instance", False):
            return
        payload = self._core_rotation_payload(value)
        if value is None:
            try:
                stored = await asyncio.to_thread(
                    get_kv_cache_or_raise, PENDING_CORE_ROTATION_KV_KEY
                )
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 清除前讀取核心輪動待辦失敗: {exc}")
                return
            if stored != self._core_rotation_payload(self._persisted_core_rotation):
                self._persisted_core_rotation = None
                return
        try:
            saved = await save_kv_cache(PENDING_CORE_ROTATION_KV_KEY, payload)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 寫入核心輪動待辦失敗: {exc}")
            return
        if not saved:
            logger.warning("[PushEngineDryRun] 寫入核心輪動待辦失敗，僅保留於記憶體")
            return
        self._persisted_core_rotation = value

    @staticmethod
    def _core_rotation_payload(
        value: Optional[tuple[str, str]],
    ) -> Optional[dict[str, str]]:
        return None if value is None else {"date": value[0], "prev_regime": value[1]}

    async def _load_pending_core_rotation(self, tick: _Tick) -> None:
        """記憶體無待辦時自 kv 讀回（重啟或重新取得 leader）；讀取失敗下一輪重試。"""
        if self._pending_core_rotation_from is not None:
            # 先前寫入失敗時補寫（無變動時 setter 直接返回）
            await self._set_pending_core_rotation(self._pending_core_rotation_from)
            return
        persisted = self._persisted_core_rotation
        if persisted is not None and persisted[0] == tick.date_text:
            # 先前的清除沒寫成功：以記憶體為準、補寫，不讀回舊待辦
            await self._set_pending_core_rotation(None)
            if self._persisted_core_rotation is not None:
                return
        try:
            raw = await asyncio.to_thread(
                get_kv_cache_or_raise, PENDING_CORE_ROTATION_KV_KEY
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取核心輪動待辦失敗: {exc}")
            return
        if not isinstance(raw, dict) or raw.get("date") != tick.date_text:
            return
        prev_regime = raw.get("prev_regime")
        if prev_regime not in ("B", "C"):
            return
        if self._pending_core_rotation_from is None:
            self._pending_core_rotation_from = (tick.date_text, str(prev_regime))
            self._persisted_core_rotation = self._pending_core_rotation_from

    async def _retry_pending_core_rotation(
        self,
        tick: _Tick,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
        hy: HyOasState,
    ) -> bool:
        """B／C → A 未完成的核心輪動：同日仍在 A 且條件齊備時補派；回傳是否已呼叫分派。

        全部使用者處理完畢才清除待辦；失敗者下一輪重試。
        """
        pending = self._pending_core_rotation_from
        if pending is None:
            return False
        date_text, prev_regime = pending
        # UNKNOWN 視為沒有觀測，保留待辦
        if date_text != tick.date_text or decision.regime not in ("A", "UNKNOWN"):
            await self._set_pending_core_rotation(None)
            return False
        # HY OAS 撤回期間不回補核心基地
        eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
        if (
            decision.regime != "A"
            or eff_tier in (TIER_REDUCE, TIER_SYSTEMIC)
            or not _core_reentry_ready(decision, inputs)
        ):
            return False
        if await self._try_core_rotation(tick, prev_regime, decision, inputs):
            await self._set_pending_core_rotation(None)
        return True

    async def _dispatch_hy_oas_overlays(
        self,
        tick: _Tick,
        prev_regime: str,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
        *,
        core_rotation_dispatched: bool = False,
    ) -> None:
        """獨立於大盤體制切換，派發 HY OAS 核心基地撤回（REDUCE／SYSTEMIC）與 +2x ETF 退出警報（CAUTION+）。"""
        hy = await self._hy_oas_state(tick)
        eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
        if eff_tier in (TIER_REDUCE, TIER_SYSTEMIC) and not core_rotation_dispatched:
            try:
                await self._dispatch_core_rotation_all(
                    tick, prev_regime, decision, inputs
                )
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] HY OAS 核心基地撤回評估失敗（不阻擋體制階段）: {exc}"
                )
        if eff_tier != TIER_NORMAL:
            try:
                await self._dispatch_plus2x_exit_all(tick, decision, inputs, hy)
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] HY OAS +2x ETF 退出警報評估失敗（不阻擋體制階段）: {exc}"
                )

    async def _dispatch_plus2x_exit_all(
        self,
        tick: _Tick,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
        hy: HyOasState,
    ) -> None:
        """HY OAS 警戒降速以上且持有 +2x ETF（QLD／SSO）時，對每位使用者每日派發一次 P0 退出警報。"""
        eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
        if eff_tier == TIER_NORMAL:
            return
        if not hy.data_available:
            warn_key = f"{tick.date_text}:HY_OAS_UNAVAILABLE"
            if not self._plus2x_exit_seen.get(warn_key):
                self._plus2x_exit_seen[warn_key] = True
                logger.warning(
                    "[PushEngineDryRun] HY OAS 狀態不可用，略過 +2x ETF 退出警報"
                )
            return
        users = await self._all_user_ids()
        if not users:
            return
        rows = await self._log_rows(tick)
        if rows is None:
            return
        vts_ratio = inputs.vts_ratio if inputs is not None else None
        for user_id in users:
            try:
                quantities = await asyncio.to_thread(
                    get_holding_quantities_strict, user_id
                )
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 讀取使用者 {user_id} +2x ETF 持倉失敗: {exc}"
                )
                continue
            for sym in sorted(PLUS2X_ETF_SYMBOLS):
                qty = _finite(quantities.get(sym))
                if qty is None or qty <= 0.0:
                    continue
                seen_key = f"{tick.date_text}:{user_id}:{sym}"
                if self._plus2x_exit_seen.get(seen_key):
                    continue
                dedup_key = f"push_live_plus2x_exit_{user_id}_{sym}_{tick.date_text}"
                if any(
                    row.get("event_kind") == EVENT_EXIT
                    and row.get("user_id") == user_id
                    and row.get("symbol") == sym
                    and row.get("channel") == CHANNEL_PLUS2X_HY_OAS
                    for row in rows
                ):
                    try:
                        delivered = await self._was_delivered(dedup_key)
                    except _LogUnavailable:
                        continue  # 是否送達未知：不標記，下一輪重試
                    if delivered:
                        self._plus2x_exit_seen[seen_key] = True
                        continue
                plus2x_dec = evaluate_plus2x_exit(
                    sym,
                    None,
                    regime=decision.regime,
                    spx_buffer_pct=decision.spx_buffer_pct,
                    vts_ratio=vts_ratio,
                    hy_oas_tier=hy.effective_tier,
                    hy_oas_hysteresis_locked=hy.hysteresis_locked,
                )
                if not plus2x_dec.should_exit:
                    continue
                exit_dec = ExitDecision(
                    symbol=sym,
                    action="退出 +2x ETF（QLD／SSO）",
                    priority="P0",
                    should_act=True,
                    reasons=plus2x_dec.reasons,
                    notes=(
                        plus2x_dec.stop_market_note,
                        *format_hy_oas_summary_lines(hy),
                    ),
                    red_line=(
                        f"HY OAS {tier_badge(eff_tier)}：立即退出 +2x ETF（QLD／SSO），"
                        f"全數清倉 {sym} 轉入 BOXX（鎖定純 1.0x Beta）"
                    ),
                )
                try:
                    card = build_p0_card(exit_dec, tick.now_et)
                except CardRefused as exc:
                    logger.warning(
                        f"[PushEngineDryRun] +2x ETF 退出警報卡被拒絕 ({sym}): {exc}"
                    )
                    continue
                payload = card.to_dict()
                payload.update(
                    {
                        "action": "PLUS2X_HY_OAS_EXIT",
                        "hy_oas_tier": eff_tier,
                        "hy_oas_hysteresis_locked": hy.hysteresis_locked,
                    }
                )
                await self._gate_and_record(
                    tick,
                    user_id,
                    SignalRequest(priority="P0", kind="EXIT", symbol=sym),
                    event_kind=EVENT_EXIT,
                    reasons=exit_dec.reasons,
                    payload=payload,
                    channel=CHANNEL_PLUS2X_HY_OAS,
                    embed=build_push_p0_embed(card),
                    notif_channel="push_engine_p0_risk",
                    dedup_key=dedup_key,
                )
                self._plus2x_exit_seen[seen_key] = True

    async def _dispatch_core_rotation_all(
        self,
        tick: _Tick,
        prev_regime: str,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
    ) -> bool:
        """派發核心輪動建議。

        回傳 True：每位使用者皆已處理（已送出、先前已送或無建議），或本次無事可做。
        回傳 False：回補條件未齊、使用者清單不可用、有使用者失敗或中途失去 leader。
        """
        vts_ratio = inputs.vts_ratio if inputs is not None else None
        hy = await self._hy_oas_state(tick)
        eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
        hy_withdraw = eff_tier in (TIER_REDUCE, TIER_SYSTEMIC)
        if not hy_withdraw:
            # 體制 A→B／C 的撤回核心卡已暫停（新輪動卡上線前）：不推播、不留待辦
            if not (prev_regime in ("B", "C") and decision.regime == "A"):
                return True
            if not _core_reentry_ready(decision, inputs):
                return False

        users = await self._all_user_ids()
        if users is None:
            return False
        if not users:
            return True
        rows = await self._log_rows(tick)
        all_done = True
        reentry = (
            not hy_withdraw and prev_regime in ("B", "C") and decision.regime == "A"
        )
        for user_id in users:
            if hy_withdraw:
                seen_key = f"{tick.date_text}:{user_id}:HY_CORE_TO_BOXX"
                already_logged = rows is not None and any(
                    row.get("event_kind") == EVENT_CORE_ROTATION
                    and row.get("user_id") == user_id
                    and isinstance(row.get("payload"), dict)
                    and row["payload"].get("direction") == "CORE_TO_BOXX"
                    and row["payload"].get("hy_oas_triggered") is True
                    for row in rows
                )
            else:
                seen_key = f"{tick.date_text}:{user_id}:{prev_regime}:{decision.regime}"
                already_logged = rows is not None and any(
                    row.get("event_kind") == EVENT_CORE_ROTATION
                    and row.get("user_id") == user_id
                    and isinstance(row.get("payload"), dict)
                    and row["payload"].get("prev_regime") == prev_regime
                    and row["payload"].get("new_regime") == decision.regime
                    and not row["payload"].get("hy_oas_triggered")
                    for row in rows
                )
            if self._core_rotation_seen.get(
                seen_key
            ) or self._core_rotation_no_advice.get(seen_key):
                continue
            # B/C→A 回補：日誌列在 notify 之前寫入，不代表已送達（重啟或換 leader 後
            # 仍須補送），重送由持久化的 notify 去重鍵阻擋；日誌列只用來避免重寫。
            if (
                already_logged
                and not reentry
                and seen_key not in self._core_rotation_undelivered
            ):
                # 走到這裡只會是 HY OAS 撤回：同樣要求持久去重鍵存在才視為已送出
                try:
                    delivered = await self._was_delivered(
                        f"push_live_core_rotation_hy_{user_id}_{tick.date_text}"
                    )
                except _LogUnavailable:
                    all_done = False
                    continue
                if delivered:
                    self._core_rotation_seen[seen_key] = True
                    continue
            if not getattr(self.bot, "_is_leader_instance", False):
                return False
            try:
                handled = await self._dispatch_core_rotation_user(
                    tick,
                    user_id,
                    prev_regime,
                    decision,
                    vts_ratio,
                    seen_key,
                    hy=hy,
                    hy_withdraw=hy_withdraw,
                    record_log=not (reentry and already_logged),
                )
                if not handled:
                    all_done = False
            except Exception as exc:
                all_done = False
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 核心基地輪動建議失敗（不阻擋體制階段）: {exc}"
                )
        if not getattr(self.bot, "_is_leader_instance", False):
            return False
        return all_done

    async def _dispatch_core_rotation_user(
        self,
        tick: _Tick,
        user_id: int,
        prev_regime: str,
        decision: RegimeDecision,
        vts_ratio: Optional[float],
        seen_key: str,
        *,
        hy: Optional[HyOasState] = None,
        hy_withdraw: bool = False,
        record_log: bool = True,
    ) -> bool:
        """回傳該使用者是否處理完畢；資料缺失或推播未交付回 False（待重試）。"""
        hy_state = hy or await self._hy_oas_state(tick)
        eff_tier = effective_throttle_tier(
            hy_state.effective_tier, hy_state.hysteresis_locked
        )
        snap = await asyncio.wait_for(
            load_account_snapshot(self.bot, user_id, need_nav=True),
            timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
        )
        boxx_shares = _finite(getattr(snap, "boxx_shares", None))
        boxx_price = _finite(getattr(snap, "boxx_price", None))
        boxx_value: Optional[float]
        if boxx_shares is not None and boxx_shares == 0.0:
            boxx_value = 0.0
        elif (
            boxx_shares is not None
            and boxx_shares > 0.0
            and boxx_price is not None
            and boxx_price > 0.0
        ):
            boxx_value = boxx_shares * boxx_price
        else:
            boxx_value = None
        cash = _finite(getattr(snap, "cash", None))
        core_index_equity = _finite(getattr(snap, "core_index_equity", None))
        nav = _finite(getattr(snap, "nav", None))

        advice = evaluate_core_rotation(
            prev_regime,
            decision.regime,
            decision.spx_buffer_pct,
            vts_ratio,
            boxx_value,
            cash,
            core_index_equity,
            red_line=SAFETY_PAYOUT_BASE,
            nav=nav,
            hy_oas_tier=hy_state.effective_tier,
            hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
        )
        if advice.direction == "NONE" or advice.amount <= 0.0:
            reentry = (
                not hy_withdraw and prev_regime in ("B", "C") and decision.regime == "A"
            )
            required: list[Optional[float]] = [core_index_equity]
            if reentry:
                required += [boxx_value, cash]
                # CAUTION 上限以 NAV 為基底，缺 NAV 時的「無建議」不可信
                if eff_tier == TIER_CAUTION:
                    required.append(nav)
            if any(value is None or value < 0.0 for value in required):
                # HY OAS 撤回每個 tick 都評估、回補每 5 分鐘重試：
                # 只有回補路徑當日首次記 warning，其餘記 debug 以免洗版
                warn = reentry and not self._core_rotation_missing_warned.get(seen_key)
                if warn:
                    self._core_rotation_missing_warned[seen_key] = True
                logger.log(
                    logging.WARNING if warn else logging.DEBUG,
                    f"[PushEngineDryRun] 使用者 {user_id} 帳戶快照資料缺失，"
                    f"核心輪動暫無法評估: {getattr(snap, 'unknown_reasons', ())}",
                )
                return False
            if reentry:
                # 資料完整且無建議：同一次轉入內不再重評，避免數小時後補送
                self._core_rotation_no_advice[seen_key] = True
            return True

        if advice.direction == "BOXX_TO_CORE":
            valve = await escape_valve_service.get_escape_valve_entry_block(user_id)
            if valve is not None:
                logger.info(
                    f"[PushEngineDryRun] 使用者 {user_id} 不推播 BOXX→核心輪動："
                    f"{valve.reason}"
                )
                # 讀取失敗回 False 走既有重試；風控封鎖視為本次轉入已處理
                if valve.read_failed:
                    return False
                self._core_rotation_undelivered.pop(seen_key, None)
                self._core_rotation_seen[seen_key] = True
                return True
            target_label = "／".join(advice.target_symbols)
            title = f"[排程] 核心基地輪動｜BOXX → {target_label}"
            action_line = (
                f"體制 {prev_regime} → {decision.regime} 確認："
                f"建議自 BOXX／超額現金輪動 ${advice.amount:,.0f} 至 {target_label}（Beta = 1.0）"
            )
            req_symbol = advice.target_symbols[0] if advice.target_symbols else "SPY"
        elif hy_withdraw:
            title = "[排程] 核心基地輪動｜SPY／QQQ → BOXX（HY OAS 節流）"
            action_line = (
                f"HY OAS {tier_badge(eff_tier)}（體制 {decision.regime}）："
                f"建議將核心指數 SPY／QQQ ${advice.amount:,.0f} 撤回 BOXX 重建防禦水位"
            )
            req_symbol = BOXX_SYMBOL
        else:
            # 非 HY OAS 觸發的撤回一律不推播
            return True

        card = build_schedule_card(
            title,
            (
                action_line,
                f"嚴守安全提領紅線 ${advice.protected_red_line:,.0f} 不得動用",
                *advice.reasons,
            ),
            tick.now_et,
        )
        payload = card.to_dict()
        payload.update(
            {
                "action": advice.direction,
                "direction": advice.direction,
                "amount": _json_safe(advice.amount),
                "protected_red_line": _json_safe(advice.protected_red_line),
                "target_symbols": list(advice.target_symbols),
                "prev_regime": prev_regime,
                "new_regime": decision.regime,
                "hy_oas_tier": eff_tier,
                "hy_oas_triggered": hy_withdraw,
            }
        )
        dedup_key = (
            f"push_live_core_rotation_hy_{user_id}_{tick.date_text}"
            if hy_withdraw
            else f"push_live_core_rotation_{user_id}_{prev_regime}_to_{decision.regime}_{tick.date_text}"
        )
        undelivered: list[bool] = []
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(priority="P2", kind="SCHEDULED_EXECUTION", symbol=req_symbol),
            event_kind=EVENT_CORE_ROTATION,
            reasons=advice.reasons,
            payload=payload,
            embed=build_push_schedule_embed(card),
            notif_channel="push_engine_p2_watch",
            dedup_key=dedup_key,
            on_undelivered=lambda: undelivered.append(True),
            record_log=record_log,
        )
        if undelivered:
            self._core_rotation_undelivered[seen_key] = True
            return False
        self._core_rotation_undelivered.pop(seen_key, None)
        self._core_rotation_seen[seen_key] = True
        return True

    @staticmethod
    def _regime_payload(
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
        hy_oas: Optional[HyOasState] = None,
    ) -> dict[str, Any]:
        return {
            "regime": decision.regime,
            "unlock_aggressive_equity": decision.unlock_aggressive_equity,
            "unlock_full_cc": decision.unlock_full_cc,
            "spx_buffer_pct": _json_safe(decision.spx_buffer_pct),
            "spot": _json_safe(inputs.spy_spot) if inputs else None,
            "gamma_flip": _json_safe(inputs.gamma_flip) if inputs else None,
            "vix": _json_safe(inputs.vix) if inputs else None,
            "vts_ratio": _json_safe(inputs.vts_ratio) if inputs else None,
            "hy_oas_tier": (
                hy_oas.effective_tier if hy_oas is not None else decision.hy_oas_tier
            ),
            "hy_oas_pending_tier": (
                hy_oas.pending_tier if hy_oas is not None else None
            ),
            "hy_oas_hysteresis_locked": (
                hy_oas.hysteresis_locked if hy_oas is not None else False
            ),
            "hy_oas_recovery_streak_days": (
                hy_oas.recovery_streak_days if hy_oas is not None else 0
            ),
        }

    async def _users_already_dispatched(self, tick: _Tick) -> set[int]:
        """本次進入 C 之後已有體制 C 分派列、且 DM 已入列的使用者。

        基準為最近一筆「非 C 且非 UNKNOWN」的 REGIME 列（即進入 C 之前的最後一個已知
        體制），因此中間的 UNKNOWN 列或本次 C 的 REGIME 列都不會切斷判斷。
        """
        rows = await self._require_log_rows(tick)
        baseline = 0
        for row in rows:  # 新到舊
            if row.get("event_kind") != EVENT_REGIME:
                continue
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue  # 與 _regime_memory 對齊：略過格式不符的列
            regime = payload.get("regime")
            if regime not in ("C", "UNKNOWN"):
                baseline = int(row.get("id") or 0)
                break
        done: set[int] = set()
        for row in rows:
            if (
                int(row.get("id") or 0) > baseline
                and row.get("event_kind") == EVENT_EXIT
                and row.get("channel") == CHANNEL_REGIME_C
                and row.get("user_id") is not None
            ):
                done.add(int(row["user_id"]))
        return {
            user_id
            for user_id in done
            if await self._was_delivered(
                f"push_live_regime_c_{user_id}_{tick.date_text}"
            )
        }

    async def _dispatch_regime_c_all(self, tick: _Tick) -> int:
        """對所有使用者派發體制 C；回傳失敗數（使用者清單讀取失敗也算失敗）。"""
        users = await self._all_user_ids()
        if users is None:
            return 1
        try:
            done = await self._users_already_dispatched(tick)
        except _LogUnavailable:
            logger.warning(
                "[PushEngineDryRun] 日誌不可用，無法確認已分派名單，本輪不分派"
            )
            return 1
        failures = 0
        for user_id in users:
            if user_id in done:
                continue
            try:
                await self._dispatch_regime_c_user(tick, user_id)
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 使用者 {user_id} 體制 C 分派失敗")
        return failures

    async def _holding_views(self, user_id: int) -> list[HoldingView]:
        """現貨持倉檢視；讀不到時回一筆「未知」持倉，讓分派走保守分支。"""
        unknown = [HoldingView("?", float("nan"), float("nan"), None)]
        try:
            rows = await asyncio.to_thread(_read_holdings_strict, user_id)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取使用者 {user_id} 持倉失敗: {exc}")
            return unknown
        try:
            portfolio = await asyncio.to_thread(get_user_portfolio, user_id)
            cc_flags, parse_error = _cc_flags_from_portfolio(portfolio)
            portfolio_ok = not parse_error
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 期權部位失敗: {exc}"
            )
            cc_flags = {}
            portfolio_ok = False
        channel_by_symbol: dict[str, str] = {}
        try:
            positions = await asyncio.to_thread(
                push_state.get_engine_positions, user_id, MODE
            )
            channel_by_symbol = {
                p.symbol.upper(): str(p.channel).upper() for p in positions
            }
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 引擎通道失敗: {exc}"
            )
        views: list[HoldingView] = []
        for row in rows:
            symbol = str(row.get("symbol") or "").upper()
            if not symbol or symbol in _NON_CORE_SYMBOLS:
                continue
            shares = _quantity(row)
            avg_cost = _finite(row.get("avg_cost"))
            value = (
                shares * avg_cost
                if avg_cost is not None and math.isfinite(shares)
                else float("nan")
            )
            has_cc: Optional[bool] = (
                cc_flags.get(symbol, False) if portfolio_ok else None
            )
            channel = channel_by_symbol.get(symbol)
            is_ch4 = channel == push_state.CHANNEL_CH4
            views.append(
                HoldingView(
                    symbol,
                    shares,
                    value,
                    has_cc,
                    channel=channel,
                    allow_covered_call=False if is_ch4 else None,
                    allow_inverse_3x=False if is_ch4 else None,
                )
            )
        return views

    async def _dispatch_regime_c_user(self, tick: _Tick, user_id: int) -> None:
        views = await self._holding_views(user_id)
        try:
            # 跨命名空間讀取：LIVE（T+1）記錄的停損同樣生效
            stopout: object = await asyncio.to_thread(
                push_state.has_long_stopout_any_mode, user_id, tick.date_text
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 停損旗標失敗: {exc}"
            )
            stopout = None  # 未知視同已停損（dispatch_regime_c 只放行明確 False）
        dispatch = dispatch_regime_c(views, stopout)
        card = build_regime_c_card(
            dispatch.branch, dispatch.lines, dispatch.red_line, tick.now_et
        )
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(priority="P0", kind="EXIT"),
            event_kind=EVENT_EXIT,
            reasons=(f"體制 C 轉入，分派分支：{dispatch.branch}",),
            payload=card.to_dict(),
            channel=CHANNEL_REGIME_C,
            embed=build_push_p0_embed(card),
            notif_channel="push_engine_p0_risk",
            dedup_key=f"push_live_regime_c_{user_id}_{tick.date_text}",
        )

    # ── 節點共通 ─────────────────────────────────────────────────────
    def _node_done(self, node: str, tick: _Tick) -> bool:
        return bool(self._done.get(f"{node}:{tick.date_text}"))

    def _mark_node(self, node: str, tick: _Tick) -> None:
        self._done[f"{node}:{tick.date_text}"] = True

    # ── 第 3 項：09:55 提醒 ─────────────────────────────────────────────
    async def _phase_reminder(self, tick: _Tick) -> None:
        window = _window(
            tick.trade_date, PRE_EXECUTION_REMINDER_ET, REMINDER_WINDOW_END
        )
        if not _in_window(tick.now_et, window) or self._node_done(NODE_REMINDER, tick):
            return
        actions = await asyncio.to_thread(
            push_state.get_actions_for_date,
            MODE,
            tick.date_text,
            (push_state.ACTION_STATUS_PENDING,),
        )
        enabled_uids = set(
            await filter_scanner_users([a.user_id for a in actions], "push_engine")
        )
        failures = 0
        skipped_disabled = False
        for action in actions:
            if action.user_id not in enabled_uids:
                skipped_disabled = True
                continue
            try:
                updated = await push_state.update_action_status(
                    action.id, push_state.ACTION_STATUS_REMINDED
                )
                if updated <= 0:
                    continue
                card_obj = self._action_card_payload(tick, action, "預執行提醒")
                is_minus3x = action.action_kind == push_state.ACTION_MINUS3X_LIQUIDATE
                await self._gate_and_record(
                    tick,
                    action.user_id,
                    SignalRequest(
                        priority="P0",
                        kind="PRE_EXECUTION_REMINDER",
                        symbol=action.symbol,
                    ),
                    event_kind=EVENT_REMINDER,
                    reasons=(f"排程動作 {action.action_kind} 預執行提醒",),
                    payload=card_obj.to_dict(),
                    embed=None if is_minus3x else build_push_p0_embed(card_obj),
                    notif_channel=None if is_minus3x else "push_engine_p0_risk",
                    dedup_key=(
                        None
                        if is_minus3x
                        else f"push_live_action_reminder_{action.user_id}_{action.id}_{tick.date_text}"
                    ),
                )
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 排程動作 {action.id} 提醒失敗")
        if failures == 0 and not skipped_disabled:
            self._mark_node(NODE_REMINDER, tick)

    @staticmethod
    def _action_card_payload(
        tick: _Tick, action: push_state.ScheduledAction, label: str
    ) -> P0CardPayload:
        reasons = [
            f"排程動作 {action.action_kind}（建立於 {action.created_trade_date}）"
        ]
        if action.reason:
            reasons.append(action.reason)
        decision = ExitDecision(
            symbol=action.symbol,
            action=f"{action.action_kind}｜{label}",
            priority="P0",
            should_act=True,
            reasons=tuple(reasons),
            notes=(_REMINDER_DEADLINE_NOTE,),
        )
        return build_p0_card(decision, tick.now_et)

    @classmethod
    def _action_card(
        cls, tick: _Tick, action: push_state.ScheduledAction, label: str
    ) -> dict[str, Any]:
        return cls._action_card_payload(tick, action, label).to_dict()

    # ── 第 4 項：10:00 執行與 BOXX 歸集 ─────────────────────────────────
    async def _phase_execution(self, tick: _Tick) -> None:
        window = _window(tick.trade_date, EXECUTION_ET, EXECUTION_WINDOW_END)
        if not _in_window(tick.now_et, window) or self._node_done(NODE_EXECUTION, tick):
            return
        actions = await asyncio.to_thread(
            push_state.get_actions_for_date,
            MODE,
            tick.date_text,
            (push_state.ACTION_STATUS_PENDING, push_state.ACTION_STATUS_REMINDED),
        )
        enabled_uids = set(
            await filter_scanner_users([a.user_id for a in actions], "push_engine")
        )
        failures = 0
        skipped_disabled = False
        for action in actions:
            if action.user_id not in enabled_uids:
                skipped_disabled = True
                continue
            try:
                await self._execute_action(tick, action)
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 排程動作 {action.id} 執行失敗")
        failures += await self._boxx_sweep_all(tick)
        if failures == 0 and not skipped_disabled:
            self._mark_node(NODE_EXECUTION, tick)

    async def _still_held(self, user_id: int, symbol: str) -> Optional[bool]:
        """標的是否仍有持倉；讀取失敗或股數無效回 None（未知）。"""
        try:
            rows = await asyncio.to_thread(_read_holdings_strict, user_id)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取使用者 {user_id} 持倉失敗: {exc}")
            return None
        for row in rows:
            if str(row.get("symbol") or "").upper() == symbol.upper():
                qty = _quantity(row)
                return None if not math.isfinite(qty) else qty > 0
        return False

    async def _execute_action(
        self, tick: _Tick, action: push_state.ScheduledAction
    ) -> None:
        if action.action_kind in (
            push_state.ACTION_MINUS3X_LIQUIDATE,
            push_state.ACTION_CH4_TIME_STOP,
            push_state.ACTION_BREAKDOWN_EXECUTE,
        ):
            held = await self._still_held(action.user_id, action.symbol)
            if held is None:
                # 持倉未知：不動排程狀態，留待下一個 tick（寬限內）重試
                raise RuntimeError(f"無法確認 {action.symbol} 是否仍持有")
            if held is False:
                # CANCELLED 後同鍵無法重排（UNIQUE 不含 status），視為已處理
                await push_state.update_action_status(
                    action.id, push_state.ACTION_STATUS_CANCELLED
                )
                await self._record(
                    tick,
                    user_id=action.user_id,
                    event_kind=EVENT_EXECUTION,
                    verdict=VERDICT_INFO,
                    reasons=(f"{action.symbol} 已不在持倉，取消排程的清倉動作",),
                    symbol=action.symbol,
                    priority="P0",
                )
                return
        updated = await push_state.update_action_status(
            action.id, push_state.ACTION_STATUS_EXECUTED
        )
        if updated <= 0:
            return
        card_obj = self._action_card_payload(tick, action, "排程執行")
        is_minus3x = action.action_kind == push_state.ACTION_MINUS3X_LIQUIDATE
        await self._gate_and_record(
            tick,
            action.user_id,
            SignalRequest(
                priority="P0", kind="SCHEDULED_EXECUTION", symbol=action.symbol
            ),
            event_kind=EVENT_EXECUTION,
            reasons=(f"排程動作 {action.action_kind} 執行",),
            payload=card_obj.to_dict(),
            embed=None if is_minus3x else build_push_p0_embed(card_obj),
            notif_channel=None if is_minus3x else "push_engine_p0_risk",
            dedup_key=(
                None
                if is_minus3x
                else f"push_live_action_execution_{action.user_id}_{action.id}_{tick.date_text}"
            ),
        )

    async def _boxx_sweep_all(self, tick: _Tick) -> int:
        """對每位使用者評估 BOXX 歸集；回傳失敗人數。"""
        users = await self._all_user_ids()
        if users is None:
            return 1
        rows = await self._log_rows(tick)
        if rows is None:
            return 1  # 日誌未知：無法去重，視為失敗，EXECUTION 節點不標記完成
        logged = {
            int(r["user_id"])
            for r in rows
            if r.get("event_kind") == EVENT_BOXX and r.get("user_id") is not None
        }
        pending: list[int] = []
        failures = 0
        for user_id in users:
            if user_id in logged:
                try:
                    if await self._was_delivered(
                        f"push_live_boxx_{user_id}_{tick.date_text}"
                    ):
                        continue
                except _LogUnavailable:
                    failures += 1  # 是否送達未知：本輪不出卡，節點不標記完成
                    continue
            pending.append(user_id)
        if not pending:
            return failures
        boxx_price = await self._last_price(tick, BOXX_SYMBOL)
        dynamic_note = await self._dynamic_reserve_note()
        for user_id in pending:
            try:
                await self._boxx_sweep_user(tick, user_id, boxx_price, dynamic_note)
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} BOXX 歸集評估失敗"
                )
        return failures

    async def _dynamic_reserve_note(self) -> Optional[str]:
        """動態保留金僅供參考，寫入 payload 的 note，不作為門檻。"""
        try:
            value = _finite(await asyncio.to_thread(get_safety_payout_threshold))
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取動態保留金失敗: {exc}")
            return None
        if value is None:
            return None
        return f"動態保留金參考值 ${value:,.0f}（僅供參考，門檻固定為 ${SAFETY_PAYOUT_BASE:,.0f}）"

    async def _boxx_sweep_user(
        self,
        tick: _Tick,
        user_id: int,
        boxx_price: Optional[float],
        dynamic_note: Optional[str],
    ) -> None:
        # 嚴格讀取現金儲備：DB 例外往外拋讓 EXECUTION 節點重試，未設定（None）則乾淨略過
        cash = _finite(await asyncio.to_thread(get_cash_reserve_strict, user_id))
        if cash is None:
            return
        regime_decision = tick.regime_decision
        parking_open = regime_decision is not None and regime_decision.regime == "A"
        if parking_open:
            # 逃生閥封鎖時不建議泊入 SPY／QQQ，仍照常評估 BOXX 歸集
            valve = await escape_valve_service.get_escape_valve_entry_block(user_id)
            if valve is not None:
                parking_open = False
                logger.info(
                    f"[PushEngineDryRun] 使用者 {user_id} 不建議核心基地泊車："
                    f"{valve.reason}"
                )
        if parking_open and regime_decision is not None:
            vts_ratio = tick.inputs.vts_ratio if tick.inputs is not None else None
            hy = await self._hy_oas_state(tick)
            eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
            nav: Optional[float] = None
            core_index_value: Optional[float] = 0.0
            if eff_tier == TIER_CAUTION:
                try:
                    snap = await asyncio.wait_for(
                        load_account_snapshot(self.bot, user_id, need_nav=True),
                        timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
                    )
                    nav = _finite(getattr(snap, "nav", None))
                    core_index_value = _finite(getattr(snap, "core_index_equity", None))
                except Exception as exc:
                    logger.warning(
                        f"[PushEngineDryRun] 使用者 {user_id} 讀取核心指數與 NAV 快照失敗（fail-closed）: {exc}"
                    )
                    nav = None
                    core_index_value = None
            parking = compute_core_parking_plan(
                regime_decision.regime,
                regime_decision.spx_buffer_pct,
                vts_ratio,
                0.0,
                cash,
                red_line=SAFETY_PAYOUT_BASE,
                core_index_value=core_index_value,
                nav=nav,
                hy_oas_tier=hy.effective_tier,
                hy_oas_hysteresis_locked=hy.hysteresis_locked,
            )
            parking_reasons = relabel_unavailable_hy(
                parking.reasons, hy_oas_available=hy.data_available
            )
            if parking.allowed and parking.parkable_amount >= BOXX_SWEEP_MIN_EXCESS:
                target_label = "／".join(parking.target_symbols)
                card = build_schedule_card(
                    "[排程] 體制 A 核心基地泊車",
                    (
                        f"超額現金 ${parking.parkable_amount:,.2f}"
                        f"（現金儲備扣除保留金 ${SAFETY_PAYOUT_BASE:,.0f}）",
                        f"體制 A 已確認，建議將超額現金泊入 {target_label} 核心基地（Beta = 1.0），替代 BOXX",
                        *parking_reasons,
                    ),
                    tick.now_et,
                )
                payload = card.to_dict()
                if dynamic_note:
                    payload["note"] = dynamic_note
                payload["parking_plan"] = {
                    "allowed": parking.allowed,
                    "parkable_amount": _json_safe(parking.parkable_amount),
                    "protected_red_line": _json_safe(parking.protected_red_line),
                    "target_symbols": list(parking.target_symbols),
                    "assumed_beta": _json_safe(parking.assumed_beta),
                }
                await self._gate_and_record(
                    tick,
                    user_id,
                    SignalRequest(
                        priority="P2",
                        kind="BOXX_SWEEP",
                        symbol=parking.target_symbols[0]
                        if parking.target_symbols
                        else "SPY",
                    ),
                    event_kind=EVENT_BOXX,
                    reasons=parking_reasons,
                    payload=payload,
                    embed=build_push_schedule_embed(card),
                    notif_channel="push_engine_p2_watch",
                    dedup_key=f"push_live_boxx_{user_id}_{tick.date_text}",
                )
                return
        sweep = compute_boxx_sweep(cash, SAFETY_PAYOUT_BASE, boxx_price)
        if sweep is None:
            return
        card = build_schedule_card(
            "[排程] BOXX 歸集",
            (
                f"超額現金 ${sweep.excess_cash:,.2f}"
                f"（現金儲備扣除保留金 ${SAFETY_PAYOUT_BASE:,.0f}）",
                f"限價買入 BOXX {sweep.shares} 股 @ ${sweep.limit_price:,.2f}",
            ),
            tick.now_et,
        )
        payload = card.to_dict()
        if dynamic_note:
            payload["note"] = dynamic_note
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(priority="P2", kind="BOXX_SWEEP", symbol=BOXX_SYMBOL),
            event_kind=EVENT_BOXX,
            reasons=("閒置現金超過保留金，建議歸集至 BOXX",),
            payload=payload,
            embed=build_push_schedule_embed(card),
            notif_channel="push_engine_p2_watch",
            dedup_key=f"push_live_boxx_{user_id}_{tick.date_text}",
        )

    # ── 第 5 項：尾盤核心與收盤後驗證的 −3x／通道 4／STO 評估 ───────────────
    async def _symbol_call_wall(
        self, tick: _Tick, symbol: str, fallback: Optional[float] = None
    ) -> Optional[float]:
        key = symbol.upper()
        if key not in tick.gex_calls:
            wall: Optional[float] = None
            try:
                gex = await fetch_symbol_gex_metrics(key)
                if isinstance(gex, dict):
                    raw_wall = _finite(gex.get("call_wall"))
                    if raw_wall is not None and raw_wall > 0:
                        wall = raw_wall
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 取得 {key} CallWall 失敗: {exc}")
            tick.gex_calls[key] = wall
        if tick.gex_calls[key] is not None:
            return tick.gex_calls[key]
        fb = _finite(fallback)
        return fb if fb is not None and fb > 0 else None

    async def _emit_ch4_p0_once(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        decision: ExitDecision,
        *,
        profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
        guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    ) -> _Ch4EmitStatus:
        seen_key = f"{tick.date_text}:{user_id}:{symbol}:{decision.action}"
        if self._ch4_exit_seen.get(seen_key):
            return "ALREADY_EMITTED"
        rows = await self._log_rows(tick)
        if rows is None:
            return "LOG_UNAVAILABLE"
        already = any(
            row.get("event_kind") == EVENT_EXIT
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            and row.get("channel") == push_state.CHANNEL_CH4
            and isinstance(row.get("payload"), dict)
            and row["payload"].get("action") == decision.action
            for row in rows
        )
        dedup_key = (
            f"push_live_ch4_p0_{user_id}_{symbol}_{decision.action}_{tick.date_text}"
        )
        if already:
            try:
                delivered = await self._was_delivered(dedup_key)
            except _LogUnavailable:
                return "LOG_UNAVAILABLE"
            if delivered:
                self._ch4_exit_seen[seen_key] = True
                return "ALREADY_EMITTED"
        try:
            card_obj = build_p0_card(
                decision,
                tick.now_et,
                profile=profile,
                guard_profile=guard_profile,
            )
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 通道 4 P0 卡被拒絕 ({symbol}, {decision.action}): {exc}"
            )
            return "REFUSED"
        card["action"] = decision.action
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P0",
                kind="EXIT",
                symbol=symbol,
                channel=push_state.CHANNEL_CH4,
            ),
            event_kind=EVENT_EXIT,
            reasons=decision.reasons,
            payload=card,
            channel=push_state.CHANNEL_CH4,
            embed=build_push_p0_embed(card_obj),
            notif_channel="push_engine_p0_risk",
            dedup_key=dedup_key,
        )
        self._ch4_exit_seen[seen_key] = True
        return "EMITTED"

    async def _phase_ch4(self, tick: _Tick) -> None:
        """盤中通道 4 持倉守護：體制 C／MDD 黃燈線強制清倉與浮盈／首道 CallWall 保本鎖。"""
        if not self._in_regular_session(tick):
            return
        users = await self._all_user_ids()
        if users is None:
            return
        regime_decision = tick.regime_decision
        if regime_decision is None:
            regime_decision = await self._live_regime(tick)
        for user_id in users:
            try:
                await self._ch4_user_intraday(tick, user_id, regime_decision)
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 通道 4 盤中守護失敗"
                )

    async def _ch4_user_intraday(
        self, tick: _Tick, user_id: int, regime_decision: RegimeDecision
    ) -> None:
        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        for ch4_pos in _live_ch4_positions(positions):
            try:
                await self._ch4_position_intraday(
                    tick, user_id, regime_decision, ch4_pos
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {ch4_pos.symbol} 通道 4 盤中守護失敗"
                )

    async def _ch4_position_intraday(
        self,
        tick: _Tick,
        user_id: int,
        regime_decision: RegimeDecision,
        ch4_pos: push_state.EnginePosition,
    ) -> None:
        symbol = ch4_pos.symbol.upper()
        mdd_level: Optional[str] = None
        rolling_30d_mdd: Optional[float] = None
        try:
            view = await mdd_guard_service.get_effective_mdd_view(
                user_id, tick.trade_date
            )
            mdd_level = getattr(view, "state", None)
            rolling_30d_mdd = _finite(getattr(view, "last_dd", None))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} MDD 檢視失敗: {exc}"
            )

        meta = await asyncio.to_thread(push_state.get_ch4_meta, user_id, MODE, symbol)
        entry_price = _finite(ch4_pos.avg_cost)
        breakeven_locked = bool(meta.breakeven_locked) if meta is not None else False
        current_stop_price = _finite(meta.stop_price) if meta is not None else None
        hy = await self._hy_oas_state(tick)

        guard = REGIME_PROFILE_CONSERVATIVE
        liq_decision = evaluate_ch4_regime_or_mdd_exit(
            symbol,
            regime_decision,
            rolling_30d_mdd=rolling_30d_mdd,
            mdd_level=mdd_level,
            hy_oas_tier=hy.effective_tier,
            hy_oas_hysteresis_locked=hy.hysteresis_locked,
            breakeven_locked=breakeven_locked,
            entry_price=entry_price,
            current_stop_price=current_stop_price,
        )
        if liq_decision.should_act:
            # 擴張版門檻較寬：只有基準版判定要強平時才需要讀守門參數組
            loaded = await self._exit_guard_profile(tick, user_id)
            # 讀取失敗（None）沿用上面的基準版判定
            if loaded is not None:
                guard = loaded
                liq_decision = evaluate_ch4_regime_or_mdd_exit(
                    symbol,
                    regime_decision,
                    rolling_30d_mdd=rolling_30d_mdd,
                    mdd_level=mdd_level,
                    guard_profile=guard,
                    hy_oas_tier=hy.effective_tier,
                    hy_oas_hysteresis_locked=hy.hysteresis_locked,
                    breakeven_locked=breakeven_locked,
                    entry_price=entry_price,
                    current_stop_price=current_stop_price,
                )
        if liq_decision.should_act:
            await self._emit_ch4_p0_once(
                tick, user_id, symbol, liq_decision, guard_profile=guard
            )
            tick.ch4_force_liquidated.add((user_id, symbol))
            return

        if (
            meta is None
            or meta.breakeven_locked
            or ch4_pos.breakeven_notified_date is not None
        ):
            return
        spot = await self._last_price(tick, symbol)
        first_call_wall = await self._symbol_call_wall(
            tick, symbol, fallback=ch4_pos.breakout_wall
        )
        profile = await self._entry_profile(tick, user_id, regime_decision)
        initial_stop: Optional[float] = None
        atr_1d: Optional[float] = None
        # 浮盈為正才可能達標，避免每輪無謂抓取進場卡與日線
        if spot is not None and entry_price is not None and spot > entry_price:
            initial_stop = await self._ch4_initial_stop(user_id, ch4_pos)
            atr_1d = await self._ch4_atr_1d(symbol)
        be_decision = evaluate_ch4_breakeven_lock(
            symbol,
            entry_price,
            spot,
            meta.stop_price,
            first_call_wall,
            profile=profile,
            trigger_gain_pct=ch4_breakeven_trigger_pct(ch4_pos.ch4_path, profile),
            initial_stop_price=initial_stop,
            atr_1d=atr_1d,
        )
        if not be_decision.should_act or entry_price is None:
            return
        outcome = await self._emit_ch4_p0_once(
            tick, user_id, symbol, be_decision, profile=profile
        )
        if outcome in ("EMITTED", "ALREADY_EMITTED"):
            # 保本卡每個持倉只送一張；鎖定狀態改由持倉同步依已登記的 STOP 委託決定
            await position_sync.mark_breakeven_notified(
                user_id, MODE, ch4_pos, tick.date_text
            )

    async def _ch4_initial_stop(
        self, user_id: int, ch4_pos: push_state.EnginePosition
    ) -> Optional[float]:
        """進場卡記錄的初始停損；無卡或讀取失敗回 None（不得改用已可能上移的登記停損）。"""
        card_id = ch4_pos.entry_card_id
        if card_id is None:
            return None
        try:
            cards = await asyncio.to_thread(
                push_state.get_entry_cards_by_id, user_id, MODE, [card_id]
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} {ch4_pos.symbol} 進場卡失敗: {exc}"
            )
            return None
        card = cards.get(card_id)
        return _finite(card.stop_price) if card is not None else None

    async def _ch4_atr_1d(self, symbol: str) -> Optional[float]:
        """日線 ATR(14)；逾時、失敗或非正值回 None。"""
        try:
            value = _finite(
                await asyncio.wait_for(
                    fetch_atr_1d(symbol), timeout=CH4_ATR_TIMEOUT_SECONDS
                )
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 取得 {symbol} ATR(1D) 失敗: {exc!r}")
            return None
        return value if value is not None and value > 0 else None

    async def _phase_tail(self, tick: _Tick) -> None:
        start = tail_core_time(tick.session.session_close_et)
        window = _window(tick.trade_date, start, TAIL_WINDOW)
        if _in_window(tick.now_et, window):
            await self._minus3x_node(tick, NODE_TAIL)
            await self._pos_tail_node(tick)
        if self._in_regular_session(tick) and _in_window(
            tick.now_et,
            tail_confirm_window_for_date(
                tick.trade_date, tick.session.session_close_et
            ),
        ):
            await self._ch4_tail_macro_node(tick)

    async def _ch4_rolling_mdd(self, tick: _Tick, user_id: int) -> Optional[float]:
        try:
            view = await mdd_guard_service.get_effective_mdd_view(
                user_id, tick.trade_date
            )
            return _finite(getattr(view, "last_dd", None))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} MDD 檢視失敗: {exc}"
            )
            return None

    async def _ch4_account_nav(self, user_id: int) -> Optional[float]:
        try:
            account = await asyncio.wait_for(
                load_account_snapshot(self.bot, user_id, need_nav=True),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
            return _finite(getattr(account, "nav", None))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} NAV 失敗（fail-closed）: "
                f"{type(exc).__name__}: {exc}"
            )
            return None

    async def _ch4_stop_protected(
        self,
        user_id: int,
        symbol: str,
        shares: Optional[float],
        *,
        now_utc: datetime,
    ) -> bool:
        held = _finite(shares)
        if held is None or held <= 0:
            return False
        try:
            orders = await asyncio.to_thread(get_user_active_orders, user_id)
            return _has_stop_market_protection(orders, symbol, held, now_utc=now_utc)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 委託單失敗，視為沒有停損保護: {exc}"
            )
            return False

    async def _record_ch4_macro_keep(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        decision: ExitDecision,
        mdd_val: Optional[float],
        nav_val: Optional[float],
        notional: Optional[float],
        stop_price: Optional[float],
    ) -> bool:
        """記錄低風險保留 INFO 列（每 trade_date／user／symbol 一筆）；失敗回 False 以重試。"""
        seen_key = f"{tick.date_text}:{user_id}:{symbol}:{decision.action}"
        if self._ch4_exit_seen.get(seen_key):
            return True
        rows = await self._log_rows(tick)
        if rows is None:
            return False
        if any(
            row.get("event_kind") == EVENT_CH4_MACRO_KEEP
            and row.get("user_id") == user_id
            and str(row.get("symbol") or "").upper() == symbol
            for row in rows
        ):
            self._ch4_exit_seen[seen_key] = True
            return True
        gap_pct = gap_shock_loss_pct_of_nav(notional, nav_val)
        ok = await self._record(
            tick,
            user_id=user_id,
            event_kind=EVENT_CH4_MACRO_KEEP,
            verdict=VERDICT_INFO,
            reasons=decision.reasons,
            channel=push_state.CHANNEL_CH4,
            symbol=symbol,
            payload={
                "action": CH4_ACTION_MACRO_KEEP,
                "rolling_30d_mdd": mdd_val,
                "gap_loss_pct_nav": gap_pct,
                "stop_price": stop_price,
            },
        )
        if not ok:
            return False
        if tick.log_rows is not None:
            tick.log_rows.insert(
                0,
                {
                    "event_kind": EVENT_CH4_MACRO_KEEP,
                    "user_id": user_id,
                    "symbol": symbol,
                },
            )
        self._ch4_exit_seen[seen_key] = True
        return True

    async def _mark_ch4_tail_kept(self, tick: _Tick, user_id: int, symbol: str) -> None:
        """記下今日總經尾盤已保留的部位；另寫入 kv，重啟後仍有效（不依賴日誌寫入成功）。"""
        seen_key = f"{tick.date_text}:{user_id}:{symbol}:TAIL_KEPT"
        if self._ch4_exit_seen.get(seen_key):
            return
        try:
            saved = await save_kv_cache(
                f"{CH4_TAIL_KEPT_KV_PREFIX}{user_id}_{symbol}", tick.date_text
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 寫入尾盤保留紀錄失敗: {exc}")
            saved = False
        # 寫入失敗時仍記於記憶體，下一輪保留判定會再補寫
        self._ch4_exit_seen[f"{tick.date_text}:{user_id}:{symbol}:TAIL_KEPT_MEM"] = True
        if saved:
            self._ch4_exit_seen[seen_key] = True

    async def _ch4_tail_kept(self, tick: _Tick, user_id: int, symbol: str) -> bool:
        """今日是否已保留過（記憶體、kv 或日誌列）；kv 讀取失敗視為已保留。"""
        if self._ch4_exit_seen.get(
            f"{tick.date_text}:{user_id}:{symbol}:TAIL_KEPT_MEM"
        ):
            return True
        try:
            stored = await asyncio.to_thread(
                get_kv_cache_or_raise, f"{CH4_TAIL_KEPT_KV_PREFIX}{user_id}_{symbol}"
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取尾盤保留紀錄失敗: {exc}")
            return True
        if stored == tick.date_text:
            return True
        # 日誌不可讀時回 False：出卡路徑本身會回 LOG_UNAVAILABLE 而不推播
        return any(
            row.get("event_kind") == EVENT_CH4_MACRO_KEEP
            and row.get("user_id") == user_id
            and str(row.get("symbol") or "").upper() == symbol
            for row in await self._log_rows(tick) or []
        )

    async def _ch4_tail_macro_node(self, tick: _Tick) -> None:
        if self._node_done(NODE_CH4_TAIL_MACRO, tick):
            return
        users = await self._all_user_ids()
        if users is None:
            return
        events, known = await self._macro_context(tick)
        if not known:
            logger.warning(
                "[PushEngineDryRun] 總經日曆未知，通道 4 總經尾盤平倉檢查將於視窗內重試"
            )
            return
        now_utc = tick.now_et.astimezone(timezone.utc)
        failures = 0
        retry_needed = False
        for user_id in users:
            try:
                positions = await asyncio.to_thread(
                    push_state.get_engine_positions, user_id, MODE
                )
                for ch4_pos in _live_ch4_positions(positions):
                    try:
                        symbol = ch4_pos.symbol.upper()
                        if (user_id, symbol) in tick.ch4_force_liquidated:
                            continue
                        entry_price = _finite(ch4_pos.avg_cost)
                        if entry_price is None or entry_price <= 0:
                            continue
                        meta = await asyncio.to_thread(
                            push_state.get_ch4_meta, user_id, MODE, symbol
                        )
                        stop_price = meta.stop_price if meta is not None else None
                        decision = await asyncio.to_thread(
                            evaluate_ch4_macro_overnight_flatten,
                            symbol,
                            now_utc=now_utc,
                            entry_price=entry_price,
                            stop_price=stop_price,
                            events=events,
                            calendar_known=known,
                            is_trading_day=market_time.is_nyse_trading_day,
                            session_close_et=tick.session.session_close_et,
                        )
                        mdd_val: Optional[float] = None
                        nav_val: Optional[float] = None
                        notional: Optional[float] = None
                        profile = REGIME_PROFILE_CONSERVATIVE
                        baseline_retry = False
                        if decision.should_act:
                            # 惰性載入：僅在首次判定為 P0 時才讀 MDD／NAV／現價，
                            # 以評估低風險保留例外
                            mdd_val = await self._ch4_rolling_mdd(tick, user_id)
                            nav_val = await self._ch4_account_nav(user_id)
                            shares_val = _finite(ch4_pos.shares)
                            last: Optional[float] = None
                            if shares_val is not None and shares_val > 0:
                                last = await self._last_price(tick, symbol)
                                if last is not None and last > 0:
                                    notional = shares_val * last
                            hy = await self._hy_oas_state(tick)
                            if hy.data_available:
                                candidates = [await self._entry_profile(tick, user_id)]
                            else:
                                # 讀取失敗不得新增清倉：持久化守門組或基準組任一保留即保留
                                candidates = [
                                    await self._exit_guard_profile(tick, user_id)
                                    or REGIME_PROFILE_CONSERVATIVE,
                                    REGIME_PROFILE_CONSERVATIVE,
                                ]
                            for profile in candidates:
                                protected = False
                                if profile.ch4_macro_keep_min_gain_pct is not None:
                                    protected = await self._ch4_stop_protected(
                                        user_id, symbol, ch4_pos.shares, now_utc=now_utc
                                    )
                                evaluate = functools.partial(
                                    evaluate_ch4_macro_overnight_flatten,
                                    symbol,
                                    now_utc=now_utc,
                                    entry_price=entry_price,
                                    stop_price=stop_price,
                                    events=events,
                                    calendar_known=known,
                                    is_trading_day=market_time.is_nyse_trading_day,
                                    session_close_et=tick.session.session_close_et,
                                    rolling_30d_mdd=mdd_val,
                                    position_notional=notional,
                                    account_nav=nav_val,
                                    current_price=last,
                                )
                                decision = await asyncio.to_thread(
                                    evaluate,
                                    stop_market_protected=protected,
                                    profile=profile,
                                )
                                if not decision.should_act:
                                    baseline = REGIME_PROFILE_CONSERVATIVE
                                    if not hy.data_available and profile != baseline:
                                        # 基準組會平倉代表僅因讀取失敗而保留：
                                        # 本輪不出平倉卡，節點留待重試
                                        # 基準組沒有浮盈例外，不需讀停損單
                                        baseline_decision = await asyncio.to_thread(
                                            evaluate,
                                            stop_market_protected=False,
                                            profile=baseline,
                                        )
                                        baseline_retry = baseline_decision.should_act
                                    break
                        if baseline_retry:
                            retry_needed = True
                        if decision.action == CH4_ACTION_MACRO_KEEP:
                            await self._mark_ch4_tail_kept(tick, user_id, symbol)
                            if not await self._record_ch4_macro_keep(
                                tick,
                                user_id,
                                symbol,
                                decision,
                                mdd_val,
                                nav_val,
                                notional,
                                stop_price,
                            ):
                                retry_needed = True
                        elif decision.should_act:
                            hy = await self._hy_oas_state(tick)
                            if not hy.data_available and await self._ch4_tail_kept(
                                tick, user_id, symbol
                            ):
                                # 今日已保留過：讀取失敗期間不得改出清倉卡
                                logger.warning(
                                    f"[PushEngineDryRun] 使用者 {user_id} {symbol} "
                                    "今日尾盤已保留且 HY OAS 不可讀，暫不出平倉卡"
                                )
                                retry_needed = True
                                continue
                            outcome = await self._emit_ch4_p0_once(
                                tick, user_id, symbol, decision, profile=profile
                            )
                            if outcome == "LOG_UNAVAILABLE":
                                retry_needed = True
                    except Exception:
                        failures += 1
                        logger.exception(
                            f"[PushEngineDryRun] 使用者 {user_id} {ch4_pos.symbol} "
                            "通道 4 總經尾盤平倉檢查失敗"
                        )
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 通道 4 總經尾盤平倉檢查失敗"
                )
        if failures == 0 and not retry_needed:
            self._mark_node(NODE_CH4_TAIL_MACRO, tick)

    async def _phase_verify(self, tick: _Tick) -> None:
        start = post_close_scan_time(tick.session.session_close_et)
        window = _window(tick.trade_date, start, VERIFY_WINDOW)
        if _in_window(tick.now_et, window):
            await self._minus3x_node(tick, NODE_VERIFY)
            await self._ch4_verify_node(tick)
            await self._pos_verify_node(tick)
            await self._sto_post_close_node(tick)

    # ── 追蹤持倉（CH1 / STAGE0 / RS_LEADER）出場規則接線 ───────────────────
    async def _emit_pos_exit_p0_once(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        channel: str,
        decision: ExitDecision,
        *,
        dedup_key: str,
        extra_reasons: tuple[str, ...] = (),
    ) -> _Ch4EmitStatus:
        seen_key = f"{tick.date_text}:{user_id}:{symbol}:{channel}:{decision.action}"
        if self._pos_exit_seen.get(seen_key):
            return "ALREADY_EMITTED"
        rows = await self._log_rows(tick)
        if rows is None:
            return "LOG_UNAVAILABLE"
        already = any(
            row.get("event_kind") == EVENT_EXIT
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            and row.get("channel") == channel
            and isinstance(row.get("payload"), dict)
            and row["payload"].get("action") == decision.action
            for row in rows
        )
        if already:
            try:
                delivered = await self._was_delivered(dedup_key)
            except _LogUnavailable:
                return "LOG_UNAVAILABLE"
            if delivered:
                self._pos_exit_seen[seen_key] = True
                return "ALREADY_EMITTED"
        try:
            card_obj = build_p0_card(decision, tick.now_et)
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 追蹤持倉 P0 卡被拒絕 ({symbol}, {decision.action}): {exc}"
            )
            return "REFUSED"
        card["action"] = decision.action
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P0",
                kind="EXIT",
                symbol=symbol,
                channel=channel,
            ),
            event_kind=EVENT_EXIT,
            reasons=(*decision.reasons, *extra_reasons),
            payload=card,
            channel=channel,
            embed=build_push_p0_embed(card_obj),
            notif_channel="push_engine_p0_risk",
            dedup_key=dedup_key,
        )
        self._pos_exit_seen[seen_key] = True
        return "EMITTED"

    async def _evaluate_rs_leader_regime_c_positions(
        self, tick: _Tick, regime_decision: RegimeDecision
    ) -> None:
        if regime_decision.regime != "C":
            return
        users = await self._all_user_ids()
        if users is None:
            return
        for user_id in users:
            try:
                positions = await asyncio.to_thread(
                    push_state.get_engine_positions, user_id, MODE
                )
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 讀取使用者 {user_id} 引擎持倉失敗: {exc}"
                )
                continue
            for pos in positions:
                if pos.channel != push_state.CHANNEL_RS_LEADER:
                    continue
                if pos.shares is not None and pos.shares == 0:
                    continue
                symbol = pos.symbol.upper()
                exit_dec = evaluate_rs_leader_regime_exit(
                    symbol, regime_decision.regime
                )
                if not exit_dec.should_act:
                    continue
                await self._emit_pos_exit_p0_once(
                    tick,
                    user_id,
                    symbol,
                    pos.channel,
                    exit_dec,
                    dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_REGIME_C_{tick.date_text}",
                )

    @staticmethod
    def _negative_gex_put_wall(gex: Any) -> Optional[float]:
        if not isinstance(gex, dict):
            return None
        put_wall = _finite(gex.get("put_wall"))
        if put_wall is None or put_wall <= 0:
            return None
        profile = gex.get("gex_profile")
        if not isinstance(profile, dict) or not profile:
            return None
        for k, v in profile.items():
            strike = _finite_number_or_str(k)
            val = _finite(v)
            if (
                strike is not None
                and val is not None
                and math.isclose(strike, put_wall, rel_tol=0.0, abs_tol=1e-4)
            ):
                return put_wall if val < 0 else None
        return None

    @staticmethod
    def _clean_gex_profile(raw: Any) -> dict[float, float]:
        if not isinstance(raw, dict):
            return {}
        out: dict[float, float] = {}
        for k, v in raw.items():
            strike = _finite_number_or_str(k)
            val = _finite(v)
            if strike is not None and val is not None:
                out[strike] = val
        return out

    @staticmethod
    def _swing_low_from_daily_df(
        df_daily: Any,
        trade_date: date,
        sessions: int = BREAKDOWN_SWING_LOOKBACK_SESSIONS,
    ) -> Optional[float]:
        if (
            df_daily is None
            or getattr(df_daily, "empty", True)
            or "Low" not in df_daily.columns
        ):
            return None
        if hasattr(df_daily.index, "date"):
            prior = df_daily[df_daily.index.date < trade_date]
        else:
            prior = df_daily
        lows = pd.to_numeric(prior["Low"], errors="coerce").dropna()
        if lows.empty:
            return None
        val = _finite(float(lows.tail(sessions).min()))
        return val if val is not None and val > 0 else None

    async def _pos_tail_node(self, tick: _Tick) -> None:
        if self._node_done(NODE_POS_TAIL, tick):
            return
        users = await self._all_user_ids()
        if users is None:
            return
        tracked_channels = (
            push_state.CHANNEL_CH1,
            push_state.CHANNEL_STAGE0,
            push_state.CHANNEL_RS_LEADER,
        )
        user_positions: list[tuple[int, push_state.EnginePosition]] = []
        failures = 0
        for user_id in users:
            try:
                positions = await asyncio.to_thread(
                    push_state.get_engine_positions, user_id, MODE
                )
            except Exception as exc:
                failures += 1
                logger.warning(
                    f"[PushEngineDryRun] 讀取使用者 {user_id} 引擎持倉失敗: {exc}"
                )
                continue
            for pos in positions:
                if pos.channel in tracked_channels and (
                    pos.shares is None or pos.shares != 0
                ):
                    user_positions.append((user_id, pos))
        if not user_positions:
            if failures == 0:
                self._mark_node(NODE_POS_TAIL, tick)
            return

        gex_cache: dict[str, Any] = {}
        retry_needed = False
        for user_id, pos in user_positions:
            symbol = pos.symbol.upper()
            try:
                close_price = await self._last_price(tick, symbol)
                d_momentum = await self._underlying_momentum(tick, symbol)
                if symbol not in gex_cache:
                    try:
                        gex_cache[symbol] = await fetch_symbol_gex_metrics(symbol)
                    except Exception as exc:
                        logger.warning(
                            f"[PushEngineDryRun] 取得 {symbol} GEX 指標失敗: {exc}"
                        )
                        gex_cache[symbol] = None
                neg_pw = self._negative_gex_put_wall(gex_cache[symbol])
                breakout_wall = (
                    _finite(pos.breakout_wall)
                    if pos.channel == push_state.CHANNEL_RS_LEADER
                    else None
                )
                decision = evaluate_tail_confirmation(
                    symbol,
                    cast(Channel, pos.channel),
                    close_price,
                    neg_pw,
                    breakout_wall,
                    d_momentum,
                )
                if decision.should_act:
                    outcome = await self._emit_pos_exit_p0_once(
                        tick,
                        user_id,
                        symbol,
                        pos.channel,
                        decision,
                        dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_TAIL_{tick.date_text}",
                    )
                    if outcome == "LOG_UNAVAILABLE":
                        retry_needed = True
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {symbol} 尾盤確認評估失敗"
                )
        if failures == 0 and not retry_needed:
            self._mark_node(NODE_POS_TAIL, tick)

    async def _pos_verify_node(self, tick: _Tick) -> None:
        if self._node_done(NODE_POS_VERIFY, tick):
            return
        next_date = await asyncio.to_thread(_next_trading_date, tick.trade_date)
        if next_date is None:
            logger.warning(
                "[PushEngineDryRun] 找不到下一個交易日，略過追蹤持倉盤後檢核"
            )
            return
        users = await self._all_user_ids()
        if users is None:
            return
        tracked_channels = (
            push_state.CHANNEL_CH1,
            push_state.CHANNEL_STAGE0,
            push_state.CHANNEL_RS_LEADER,
        )
        user_positions: list[tuple[int, push_state.EnginePosition]] = []
        failures = 0
        for user_id in users:
            try:
                positions = await asyncio.to_thread(
                    push_state.get_engine_positions, user_id, MODE
                )
            except Exception as exc:
                failures += 1
                logger.warning(
                    f"[PushEngineDryRun] 讀取使用者 {user_id} 引擎持倉失敗: {exc}"
                )
                continue
            for pos in positions:
                if pos.channel in tracked_channels and (
                    pos.shares is None or pos.shares != 0
                ):
                    user_positions.append((user_id, pos))
        if not user_positions:
            if failures == 0:
                self._mark_node(NODE_POS_VERIFY, tick)
            return

        gex_cache: dict[str, Any] = {}
        swing_cache: dict[str, Optional[float]] = {}
        holdings_cache: dict[int, dict[str, Any]] = {}
        retry_needed = False

        for user_id, pos in user_positions:
            symbol = pos.symbol.upper()
            try:
                opened_raw: Any = pos.opened_trade_date
                if opened_raw is None:
                    if user_id not in holdings_cache:
                        rows = await asyncio.to_thread(get_user_holdings, user_id)
                        holdings_cache[user_id] = {
                            str(r.get("symbol") or "").upper(): r.get("acquired_at")
                            for r in rows
                        }
                    opened_raw = holdings_cache[user_id].get(symbol)
                days = await asyncio.to_thread(
                    _holding_trading_days, opened_raw, tick.trade_date
                )
                close_price = await self._last_price(tick, symbol)

                if pos.channel == push_state.CHANNEL_STAGE0:
                    if symbol not in gex_cache:
                        try:
                            gex_cache[symbol] = await fetch_symbol_gex_metrics(symbol)
                        except Exception as exc:
                            logger.warning(
                                f"[PushEngineDryRun] 取得 {symbol} GEX 指標失敗: {exc}"
                            )
                            gex_cache[symbol] = None
                    gex = gex_cache[symbol]
                    call_wall = (
                        _finite(gex.get("call_wall")) if isinstance(gex, dict) else None
                    )
                    flip: Optional[float] = None
                    if isinstance(gex, dict) and close_price is not None:
                        profile = self._clean_gex_profile(gex.get("gex_profile"))
                        if profile:
                            flip = _finite(
                                estimate_symbol_gamma_flip(profile, close_price)
                            )
                    touched_flip_or_cw = bool(
                        close_price is not None
                        and (
                            (
                                flip is not None
                                and flip > 0
                                and close_price >= flip - PRICE_EPS
                            )
                            or (
                                call_wall is not None
                                and call_wall > 0
                                and close_price >= call_wall - PRICE_EPS
                            )
                        )
                    )
                    event = await asyncio.to_thread(
                        get_wall_break_event,
                        symbol,
                        tick.date_text,
                        "BREAKOUT",
                        "CLOSE_BEYOND",
                    )
                    volume_breakout = bool(
                        event is not None
                        and event.get("t1_verdict") != "FAKE"
                        and (
                            event.get("verdict") == "CANDIDATE"
                            or event.get("t1_verdict") == "CONFIRMED"
                        )
                    )
                    reclaimed_flip = bool(
                        close_price is not None
                        and flip is not None
                        and flip > 0
                        and close_price > flip + PRICE_EPS
                        and volume_breakout
                    )
                    unrealized_pnl: Optional[float] = None
                    avg_cost = _finite(pos.avg_cost)
                    if (
                        close_price is not None
                        and avg_cost is not None
                        and avg_cost > 0
                    ):
                        qty_val = _finite(pos.shares)
                        shares_mul = qty_val if qty_val is not None else 1.0
                        unrealized_pnl = (close_price - avg_cost) * shares_mul
                    s0_dec = evaluate_stage0_time_stop(
                        symbol,
                        days,
                        touched_flip_or_cw,
                        volume_breakout,
                        reclaimed_flip,
                        unrealized_pnl,
                    )
                    if s0_dec.should_act:
                        outcome = await self._emit_pos_exit_p0_once(
                            tick,
                            user_id,
                            symbol,
                            pos.channel,
                            s0_dec,
                            dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{s0_dec.action}_{tick.date_text}",
                        )
                        if outcome == "LOG_UNAVAILABLE":
                            retry_needed = True

                if (
                    days is not None
                    and 0 <= days <= BREAKDOWN_RECENT_ENTRY_TRADING_DAYS
                ):
                    if symbol not in swing_cache:
                        try:
                            df_daily = await market_data_service.get_history_df(
                                symbol, period="1y", interval="1d"
                            )
                            swing_cache[symbol] = self._swing_low_from_daily_df(
                                df_daily, tick.trade_date
                            )
                        except Exception as exc:
                            logger.warning(
                                f"[PushEngineDryRun] 取得 {symbol} 10 日波段低點失敗: {exc}"
                            )
                            swing_cache[symbol] = None
                    bd_dec = evaluate_post_close_breakdown(
                        symbol,
                        cast(Channel, pos.channel),
                        days,
                        close_price,
                        swing_cache[symbol],
                    )
                    if bd_dec.should_act:
                        extra_reasons: tuple[str, ...] = ()
                        if bd_dec.schedule_next_day:
                            try:
                                build_p0_card(bd_dec, tick.now_et)
                            except CardRefused as exc:
                                logger.warning(
                                    f"[PushEngineDryRun] 盤後破底 P0 卡被拒絕 ({symbol}): {exc}"
                                )
                                continue
                            # 先確認日誌可讀，避免排程成功後因日誌失敗重試時重複鍵跳過 P0 警報
                            log_rows = await self._log_rows(tick)
                            if log_rows is None:
                                retry_needed = True
                                continue
                            scheduled = await push_state.schedule_action(
                                user_id,
                                MODE,
                                symbol,
                                push_state.ACTION_BREAKDOWN_EXECUTE,
                                "；".join(bd_dec.reasons),
                                tick.date_text,
                                next_date.isoformat(),
                            )
                            if not scheduled:
                                continue
                            extra_reasons = (f"排程於 {next_date.isoformat()} 砍倉",)
                        outcome = await self._emit_pos_exit_p0_once(
                            tick,
                            user_id,
                            symbol,
                            pos.channel,
                            bd_dec,
                            dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{bd_dec.action}_{tick.date_text}",
                            extra_reasons=extra_reasons,
                        )
                        if outcome == "LOG_UNAVAILABLE":
                            retry_needed = True
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {symbol} 盤後持倉檢核失敗"
                )
        if failures == 0 and not retry_needed:
            self._mark_node(NODE_POS_VERIFY, tick)

    async def _ch4_verify_node(self, tick: _Tick) -> None:
        if self._node_done(NODE_CH4_VERIFY, tick):
            return
        next_date = await asyncio.to_thread(_next_trading_date, tick.trade_date)
        if next_date is None:
            logger.warning(
                "[PushEngineDryRun] 找不到下一個交易日，略過通道 4 T+3 時間停損排程"
            )
            return
        users = await self._all_user_ids()
        if users is None:
            return
        failures = 0
        for user_id in users:
            try:
                await self._ch4_verify_user(tick, user_id, next_date)
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 通道 4 盤後 T+3 檢核失敗"
                )
        if failures == 0:
            self._mark_node(NODE_CH4_VERIFY, tick)

    async def _ch4_verify_user(
        self, tick: _Tick, user_id: int, next_date: date
    ) -> None:
        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        failed: list[str] = []
        for ch4_pos in _live_ch4_positions(positions):
            try:
                await self._ch4_verify_position(tick, user_id, next_date, ch4_pos)
            except Exception:
                failed.append(ch4_pos.symbol)
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {ch4_pos.symbol} 通道 4 T+3 檢核失敗"
                )
        if failed:
            # 全部持倉都評估過後再拋出，讓節點不被標記完成而於視窗內重試
            raise RuntimeError(f"通道 4 T+3 檢核失敗: {', '.join(failed)}")

    async def _ch4_verify_position(
        self,
        tick: _Tick,
        user_id: int,
        next_date: date,
        ch4_pos: push_state.EnginePosition,
    ) -> None:
        symbol = ch4_pos.symbol.upper()
        opened_raw: Any = ch4_pos.opened_trade_date
        if opened_raw is None:
            rows = await asyncio.to_thread(get_user_holdings, user_id)
            for row in rows:
                if str(row.get("symbol") or "").upper() == symbol:
                    opened_raw = row.get("acquired_at")
                    break
        days = await asyncio.to_thread(
            _holding_trading_days, opened_raw, tick.trade_date
        )
        meta = await asyncio.to_thread(push_state.get_ch4_meta, user_id, MODE, symbol)
        breakeven_locked = bool(meta.breakeven_locked) if meta is not None else False
        current_stop_price = meta.stop_price if meta is not None else None
        broke_resistance = False
        wall = _finite(ch4_pos.breakout_wall)
        if wall is not None and wall > 0:
            spot = await self._last_price(tick, symbol)
            if spot is not None and spot > wall:
                broke_resistance = True
        hy = await self._hy_oas_state(tick)
        stop_tier: Optional[HyOasTier] = None
        if hy.data_available:
            profile = await self._entry_profile(tick, user_id)
            card_profile = throttled_ch4_card_profile(profile, hy)
            stop_tier = hy.effective_tier
        else:
            # 讀取失敗不得提早出場：既有部位沿用持久化參數組，不套黃燈持有上限
            profile = (
                await self._exit_guard_profile(tick, user_id)
                or REGIME_PROFILE_CONSERVATIVE
            )
            card_profile = profile
        decision = evaluate_ch4_time_stop(
            symbol,
            days,
            broke_resistance,
            breakeven_locked,
            profile=profile,
            entry_price=ch4_pos.avg_cost,
            current_stop_price=current_stop_price,
            ch4_path=ch4_pos.ch4_path,
            hy_oas_tier=stop_tier,
            hy_oas_hysteresis_locked=hy.data_available and hy.hysteresis_locked,
        )
        if is_ch4_profit_protected(
            breakeven_locked,
            entry_price=ch4_pos.avg_cost,
            current_stop_price=current_stop_price,
            profile=profile,
        ):
            await self._evaluate_ch4_trailing_stop_post_close(
                tick,
                user_id,
                ch4_pos,
                breakeven_locked=breakeven_locked,
                current_stop_price=current_stop_price,
                profile=card_profile,
            )
            return
        if not decision.should_act:
            return
        try:
            card_obj = build_p0_card(decision, tick.now_et, profile=card_profile)
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 通道 4 T+3 時間停損卡被拒絕 ({symbol}): {exc}"
            )
            return
        card["action"] = decision.action
        scheduled = await push_state.schedule_action(
            user_id,
            MODE,
            symbol,
            push_state.ACTION_CH4_TIME_STOP,
            "；".join(decision.reasons),
            tick.date_text,
            next_date.isoformat(),
        )
        if not scheduled:
            return
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P0",
                kind="EXIT",
                symbol=symbol,
                channel=push_state.CHANNEL_CH4,
            ),
            event_kind=EVENT_EXIT,
            reasons=(*decision.reasons, f"排程於 {next_date.isoformat()} 清倉"),
            payload=card,
            channel=push_state.CHANNEL_CH4,
            embed=build_push_p0_embed(card_obj),
            notif_channel="push_engine_p0_risk",
            dedup_key=f"push_live_ch4_timestop_{user_id}_{symbol}_{tick.date_text}",
        )

    async def _evaluate_ch4_trailing_stop_post_close(
        self,
        tick: _Tick,
        user_id: int,
        ch4_pos: push_state.EnginePosition,
        *,
        breakeven_locked: bool,
        current_stop_price: Optional[float],
        profile: RegimeRiskProfile,
    ) -> None:
        symbol = ch4_pos.symbol.upper()
        seen_key = f"{tick.date_text}:{user_id}:{symbol}"
        if self._ch4_trailing_seen.get(seen_key):
            return
        rows = await self._log_rows(tick)
        if rows is None:
            return
        dedup_key = f"push_live_ch4_trailing_{user_id}_{symbol}_{tick.date_text}"
        if any(
            row.get("event_kind") == EVENT_CH4_TRAILING
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            for row in rows
        ):
            # 讀取失敗往外拋：盤後節點不標記完成，視窗內重試
            if await self._was_delivered(dedup_key):
                self._ch4_trailing_seen[seen_key] = True
                return

        sma_10: Optional[float] = None
        try:
            df_daily = await market_data_service.get_history_df(symbol, "1mo")
            if (
                df_daily is not None
                and not getattr(df_daily, "empty", True)
                and "Close" in df_daily.columns
            ):
                if hasattr(df_daily.index, "date"):
                    df_daily = df_daily[df_daily.index.date <= tick.trade_date]
                closes_series = pd.to_numeric(
                    df_daily["Close"], errors="coerce"
                ).dropna()
                sma_10 = compute_sma_10([float(v) for v in closes_series.tolist()])
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 取得 {symbol} 10MA 日線失敗: {exc}")

        spot = await self._last_price(tick, symbol)
        session_vwap: Optional[float] = None
        try:
            raw_vwap = _finite(
                await vwap_utils.fetch_session_vwap(
                    symbol, force_refresh=False, period="5d"
                )
            )
            if raw_vwap is not None and raw_vwap > 0:
                session_vwap = raw_vwap
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 取得 {symbol} Session VWAP 失敗（略過）: {exc}"
            )

        result = evaluate_ch4_trailing_stop(
            symbol,
            entry_price=ch4_pos.avg_cost,
            current_price=spot,
            current_stop_price=current_stop_price,
            breakeven_locked=breakeven_locked,
            sma_10=sma_10,
            session_vwap=session_vwap,
            ch4_path=ch4_pos.ch4_path,
            profile=profile,
        )
        if not result.decision.should_act:
            return
        try:
            card_obj = build_ch4_trailing_stop_card(
                result,
                tick.now_et,
                current_stop_price=current_stop_price,
                profile=profile,
            )
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 通道 4 移動止盈更新卡被拒絕 ({symbol}): {exc}"
            )
            return
        card["action"] = CH4_ACTION_TRAILING_STOP
        card["suggested_stop_price"] = _json_safe(result.suggested_stop_price)
        card["sma_10"] = _json_safe(result.sma_10)
        card["session_vwap"] = _json_safe(result.session_vwap)
        await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P2",
                kind="SCHEDULED_EXECUTION",
                symbol=symbol,
                channel=push_state.CHANNEL_CH4,
            ),
            event_kind=EVENT_CH4_TRAILING,
            reasons=result.decision.reasons,
            payload=card,
            channel=push_state.CHANNEL_CH4,
            embed=build_push_schedule_embed(card_obj),
            notif_channel="push_engine_p2_watch",
            dedup_key=dedup_key,
        )
        self._ch4_trailing_seen[seen_key] = True

    async def _resolve_post_market_sto_flag(
        self,
        tick: _Tick,
        rec: StoCapRecord,
        uoa_by_symbol: dict[str, Any],
        chain_cache: dict[tuple[str, str], Any],
    ) -> Optional[bool]:
        sym = rec.symbol.upper()
        if sym not in uoa_by_symbol:
            try:
                value, updated_at = await asyncio.to_thread(
                    get_kv_cache_with_updated_at, f"uoa_{sym}"
                )
                # 只接受本交易日（美東）寫入的快照；前一交易日或時間未知者忽略
                same_day = (
                    updated_at is not None
                    and updated_at.astimezone(ET_TZ).date() == tick.trade_date
                )
                uoa_by_symbol[sym] = value if same_day else None
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] {sym} 盤後讀取 UOA 快取失敗: {exc}")
                uoa_by_symbol[sym] = None
        for entry in _extract_sto_candidates(uoa_by_symbol[sym]):
            opt = str(entry.get("type") or entry.get("opt_type") or "").strip().upper()
            exp = str(entry.get("expiry") or "").strip()
            strike = _finite(entry.get("strike"))
            if (
                opt == rec.opt_type.upper()
                and exp == rec.expiry
                and strike is not None
                and math.isclose(strike, rec.strike, rel_tol=0.0, abs_tol=1e-4)
            ):
                if isinstance(entry.get("post_market_is_sto"), bool):
                    return bool(entry["post_market_is_sto"])
                action = str(entry.get("action") or "").upper()
                if "STO" in action:
                    return True
                if "BTO" in action:
                    return False

        row = await _find_contract_row(rec, chain_cache)
        if row is None:
            return None
        bid_p = _finite(row.get("bid")) or 0.0
        ask_p = _finite(row.get("ask")) or 0.0
        last_p = _finite(row.get("lastPrice"))
        trade_p = (
            last_p
            if last_p is not None and last_p > 0
            else ((bid_p + ask_p) / 2.0 if ask_p > 0 else (ask_p or bid_p))
        )
        if trade_p <= 0 or (bid_p <= 0 and ask_p <= 0):
            return None
        vol = _finite(row.get("volume"))
        oi = _finite(row.get("openInterest"))
        result = classify_uoa_trade(
            UOATradeInput(
                expiry=rec.expiry,
                strike_price=rec.strike,
                option_type=rec.opt_type.upper(),
                trade_price=trade_p,
                bid_price=bid_p,
                ask_price=ask_p,
                volume=int(vol) if vol is not None and vol >= 0 else rec.sto_volume,
                open_interest=int(oi)
                if oi is not None and oi >= 0
                else rec.prev_day_oi,
                symbol=sym,
            ),
            reference_date=tick.trade_date,
        )
        if "STO" in result.action:
            return True
        if "BTO" in result.action:
            return False
        return None

    async def _sto_post_close_node(self, tick: _Tick) -> None:
        if self._node_done(NODE_STO_VERIFY, tick):
            return
        failures = 0
        try:
            active_caps = await asyncio.to_thread(push_state.get_active_sto_caps, MODE)
            provisional = [
                r for r in active_caps if r.status == "PROVISIONAL_CAP_WARNING"
            ]
            uoa_by_symbol: dict[str, Any] = {}
            chain_cache: dict[tuple[str, str], Any] = {}
            for rec in provisional:
                try:
                    post_sto = await self._resolve_post_market_sto_flag(
                        tick, rec, uoa_by_symbol, chain_cache
                    )
                    reviewed = review_sto_cap_post_market(
                        rec, post_market_is_sto=post_sto
                    )
                    if reviewed != rec:
                        await push_state.upsert_sto_cap(MODE, reviewed)
                except Exception:
                    failures += 1
                    logger.exception(
                        f"[PushEngineDryRun] {rec.symbol} STO 階段 2a 盤後驗證失敗"
                    )
        except Exception:
            failures += 1
            logger.exception("[PushEngineDryRun] 讀取盤後 STO 封頂紀錄失敗")

        try:
            is_last_day = await asyncio.to_thread(
                _is_last_trading_day_of_week, tick.trade_date
            )
            if is_last_day:
                unlocked = await push_state.unlock_weekly_sto_caps(MODE)
                if unlocked:
                    logger.info(
                        f"[PushEngineDryRun] 週尾收盤自動解鎖 {unlocked} 筆短週期 STO 壓制紀錄"
                    )
        except Exception:
            failures += 1
            logger.exception("[PushEngineDryRun] 週尾收盤解鎖短週期 STO 紀錄失敗")

        if failures == 0:
            self._mark_node(NODE_STO_VERIFY, tick)

    async def _minus3x_node(self, tick: _Tick, node: str) -> None:
        if self._node_done(node, tick):
            return
        next_date = await asyncio.to_thread(_next_trading_date, tick.trade_date)
        if next_date is None:
            logger.warning("[PushEngineDryRun] 找不到下一個交易日，略過 −3x 清倉排程")
            return
        users = await self._all_user_ids()
        if users is None:
            return  # 不標記節點完成，視窗內下一個 tick 重試
        failures = 0
        for user_id in users:
            try:
                await self._minus3x_user(tick, node, user_id, next_date)
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} −3x 清倉評估失敗"
                )
        if failures == 0:
            self._mark_node(node, tick)

    async def _minus3x_user(
        self, tick: _Tick, node: str, user_id: int, next_date: date
    ) -> None:
        rows = await asyncio.to_thread(_read_holdings_strict, user_id)
        held: list[dict[str, Any]] = []
        for row in rows:
            if not _is_minus3x_held(row):
                continue
            qty = _quantity(row)
            if not math.isfinite(qty):
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {row.get('symbol')} 股數無效，略過"
                )
                await self._record_unknown_quantity(
                    tick, node, user_id, str(row["symbol"]).upper()
                )
                continue
            if qty > 0:
                held.append(row)
        if not held:
            return
        inputs = await self._regime_inputs(tick)
        for row in held:
            symbol = str(row["symbol"]).upper()
            days = await asyncio.to_thread(
                _holding_trading_days, row.get("acquired_at"), tick.trade_date
            )
            momentum = await self._underlying_momentum(tick, MINUS3X_UNDERLYING[symbol])
            decision = evaluate_minus3x_liquidation(
                symbol,
                None if days is None else float(days),
                inputs.vts_ratio if inputs else None,
                inputs.spy_spot if inputs else None,
                inputs.gamma_flip if inputs else None,
                momentum,
            )
            if not decision.should_act:
                await self._record_data_gap(tick, node, user_id, symbol, decision)
                continue
            # 先組卡：卡片被拒時不得留下沒有 EXIT 列的排程
            try:
                card = build_p0_card(decision, tick.now_et).to_dict()
            except CardRefused as exc:
                logger.warning(f"[PushEngineDryRun] −3x 清倉卡被拒絕 ({symbol}): {exc}")
                continue
            # 再排程：UNIQUE 鍵已存在（含重啟、兩個節點先後觸發、已 CANCELLED）視為已處理
            scheduled = await push_state.schedule_action(
                user_id,
                MODE,
                symbol,
                push_state.ACTION_MINUS3X_LIQUIDATE,
                "；".join(decision.reasons),
                tick.date_text,
                next_date.isoformat(),
            )
            if not scheduled:
                continue
            await self._gate_and_record(
                tick,
                user_id,
                SignalRequest(priority="P0", kind="EXIT", symbol=symbol),
                event_kind=EVENT_EXIT,
                reasons=(*decision.reasons, f"排程於 {next_date.isoformat()} 清倉"),
                payload=card,
            )

    async def _record_unknown_quantity(
        self, tick: _Tick, node: str, user_id: int, symbol: str
    ) -> None:
        """−3x 持倉股數未知：寫 INFO 資料缺口列（每使用者、標的、節點去重），不當成「未持有」。"""
        gap_rows = await self._log_rows(tick)
        if gap_rows is None:
            return  # 日誌未知：寧可少寫，不重複
        for row in gap_rows:
            payload = row.get("payload")
            if (
                row.get("event_kind") == EVENT_DATA_GAP
                and row.get("user_id") == user_id
                and row.get("symbol") == symbol
                and isinstance(payload, dict)
                and payload.get("node") == node
            ):
                return
        await self._record(
            tick,
            user_id=user_id,
            event_kind=EVENT_DATA_GAP,
            verdict=VERDICT_INFO,
            reasons=(f"{symbol} 持股數量資料無效，無法評估清倉（未視為未持有）",),
            symbol=symbol,
            payload={"node": node},
        )

    async def _record_data_gap(
        self,
        tick: _Tick,
        node: str,
        user_id: int,
        symbol: str,
        decision: ExitDecision,
    ) -> None:
        """HOLD 不寫日誌；但決策帶「資料無效」註記時寫一筆 INFO，區分漏判與規則未觸發。"""
        gaps = tuple(n for n in decision.notes if "資料無效" in n)
        if not gaps:
            return
        gap_rows = await self._log_rows(tick)
        if gap_rows is None:
            return  # 日誌未知：寧可少寫，不重複
        for row in gap_rows:
            payload = row.get("payload")
            if (
                row.get("event_kind") == EVENT_DATA_GAP
                and row.get("user_id") == user_id
                and row.get("symbol") == symbol
                and isinstance(payload, dict)
                and payload.get("node") == node
            ):
                return
        await self._record(
            tick,
            user_id=user_id,
            event_kind=EVENT_DATA_GAP,
            verdict=VERDICT_INFO,
            reasons=gaps,
            symbol=symbol,
            payload={"node": node},
        )

    # ── 逾期排程動作：寬限期錯過不得永遠沉默 ─────────────────────────────
    async def _phase_overdue(self, tick: _Tick) -> None:
        statuses = (push_state.ACTION_STATUS_PENDING, push_state.ACTION_STATUS_REMINDED)

        def _read() -> list[push_state.ScheduledAction]:
            found: list[push_state.ScheduledAction] = []
            for back in range(1, OVERDUE_LOOKBACK_DAYS + 1):
                day = (tick.trade_date - timedelta(days=back)).isoformat()
                found.extend(push_state.get_actions_for_date(MODE, day, statuses))
            return found

        actions = await asyncio.to_thread(_read)
        if not actions:
            return
        enabled_uids = set(
            await filter_scanner_users([a.user_id for a in actions], "push_engine")
        )
        for action in actions:
            if action.user_id not in enabled_uids:
                continue
            warn_key = f"warn:{tick.date_text}:{action.id}"
            if not self._overdue_seen.get(warn_key):  # 每筆每日一次 warning
                logger.warning(
                    f"[PushEngineDryRun] 排程動作 {action.id}（使用者 {action.user_id}、"
                    f"{action.symbol}、{action.action_kind}）已逾期未處理："
                    f"預定 {action.execute_trade_date}，狀態 {action.status}"
                )
                self._overdue_seen[warn_key] = True
            row_key = f"row:{tick.date_text}:{action.id}"
            if self._overdue_seen.get(row_key):
                continue
            overdue_rows = await self._log_rows(tick)
            if overdue_rows is None:
                continue  # 日誌未知：寧可少寫，下一輪再試
            logged = any(
                row.get("event_kind") == EVENT_OVERDUE
                and isinstance(row.get("payload"), dict)
                and row["payload"].get("action_id") == action.id
                for row in overdue_rows
            )
            if not logged:
                await self._record(
                    tick,
                    user_id=action.user_id,
                    event_kind=EVENT_OVERDUE,
                    verdict=VERDICT_INFO,
                    reasons=(
                        f"排程動作 {action.action_kind} 已逾期未處理"
                        f"（預定 {action.execute_trade_date}，狀態 {action.status}）",
                    ),
                    symbol=action.symbol,
                    priority="P0",
                    payload={
                        "action_id": action.id,
                        "execute_trade_date": action.execute_trade_date,
                        "status": action.status,
                    },
                )
            self._overdue_seen[row_key] = True

    # ── 核心輪動影子紀錄：只寫紀錄，不推播、不佔額度、不寫冷卻 ──────────
    async def _phase_rotation_shadow(self, tick: _Tick) -> None:
        """記錄盤中體制 C 日期；10:00 視窗內每程序每日記一次新輪動規則的建議。"""
        await self._record_intraday_c(tick)
        window = _window(tick.trade_date, EXECUTION_ET, EXECUTION_WINDOW_END)
        if not _in_window(tick.now_et, window) or self._node_done(
            NODE_ROTATION_SHADOW, tick
        ):
            return
        pending: list[int] = []
        try:
            await asyncio.wait_for(
                self._rotation_shadow_all(tick, pending),
                timeout=SHADOW_TOTAL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            if pending:
                logger.warning(
                    f"[PushEngineDryRun] 輪動影子紀錄整段逾時，未評估的使用者: {pending}"
                )
            else:
                # 清單未讀到（下一輪重試），或逾時時已無待評估者
                logger.warning(
                    "[PushEngineDryRun] 輪動影子紀錄整段逾時，無未評估使用者可列出"
                )

    async def _record_intraday_c(self, tick: _Tick) -> None:
        decision = tick.regime_decision
        if (
            not self._in_regular_session(tick)
            or decision is None
            or decision.regime != "C"
            or self._node_done(NODE_REGIME_INTRADAY_C, tick)
        ):
            return
        try:
            await asyncio.wait_for(
                save_regime_intraday_c(tick.trade_date),
                timeout=SHADOW_C_WRITE_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 寫入盤中體制 C 日期失敗，下一輪重試: "
                f"{type(exc).__name__}"
            )
            return
        self._mark_node(NODE_REGIME_INTRADAY_C, tick)

    async def _rotation_shadow_all(self, tick: _Tick, pending: list[int]) -> None:
        """`pending` 供呼叫端在整段逾時時得知尚未評估的使用者。"""
        users = await self._all_user_ids()
        if users is None:
            return
        pending.extend(users)
        # 不論結果只嘗試一次
        self._mark_node(NODE_ROTATION_SHADOW, tick)
        regime = tick.regime_decision or await self._live_regime(tick)
        market = await load_rotation_market_context(
            live_regime=regime.regime,
            spx_buffer_pct=regime.spx_buffer_pct,
            now=tick.now_et,
        )
        for user_id in users:
            try:
                await asyncio.wait_for(
                    self._rotation_shadow_user(tick, user_id, market),
                    timeout=SHADOW_USER_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                # 只記例外類型：訊息可能含淨值、現金或股數
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 輪動影子紀錄失敗: "
                    f"{type(exc).__name__}"
                )
            pending.remove(user_id)

    async def _rotation_shadow_user(
        self, tick: _Tick, user_id: int, market: RotationMarketContext
    ) -> None:
        decision: CoreRotationDecision = await decide_core_rotation(
            self.bot, user_id, market=market
        )
        logger.info(
            f"[PushEngineDryRun] 輪動影子紀錄 uid={user_id} "
            f"status={decision.status} target={decision.target_key}"
        )
        plan = decision.plan
        quote_ages = await self._shadow_quote_ages()
        await self._record(
            tick,
            user_id=user_id,
            event_kind=EVENT_ROTATION_SHADOW,
            verdict=VERDICT_INFO,
            reasons=decision.reasons,
            payload={
                "status": decision.status,
                "regime": decision.regime,
                "target_key": decision.target_key,
                "boxx_floor": (
                    None
                    if decision.target is None
                    else _json_safe(decision.target.boxx_floor)
                ),
                "orders": [
                    {"symbol": o.symbol, "side": o.side, "shares": o.shares}
                    for o in (plan.orders if plan is not None else ())
                ],
                "cc_blocked": [
                    {"symbol": symbol, "shares": shares}
                    for symbol, shares in (plan.cc_blocked if plan is not None else ())
                ],
                "quote_age_seconds": quote_ages,
            },
        )

    async def _shadow_quote_ages(self) -> dict[str, Optional[int]]:
        """紀錄當下三檔報價的年齡（秒，沿用報價快取）；讀不到為 None。"""
        ages: dict[str, Optional[int]] = {}
        for symbol in _SHADOW_QUOTE_SYMBOLS:
            try:
                quote = await asyncio.wait_for(
                    get_quote(symbol), timeout=SHADOW_QUOTE_TIMEOUT_SECONDS
                )
                stamp = _finite(quote.get("t")) if quote else None
            except Exception:
                stamp = None
            ages[symbol] = (
                None
                if stamp is None or stamp <= 0
                else round(datetime.now(ET_TZ).timestamp() - stamp)
            )
        return ages


async def _find_contract_row(
    rec: StoCapRecord,
    chain_cache: dict[tuple[str, str], Any],
) -> Optional[dict[str, Any]]:
    key = (rec.symbol.upper(), rec.expiry)
    if key not in chain_cache:
        try:
            chain_cache[key] = await market_data_service.get_option_chain(
                rec.symbol.upper(), rec.expiry, prune_pct=None
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] {rec.symbol} {rec.expiry} 期權鏈讀取失敗: {exc}"
            )
            chain_cache[key] = None
    chain = chain_cache[key]
    if chain is None:
        return None
    df = chain.puts if rec.opt_type.upper() == "PUT" else chain.calls
    if df is None:
        return None
    if isinstance(df, list):
        rows: list[dict[str, Any]] = [r for r in df if isinstance(r, dict)]
    elif getattr(df, "empty", True):
        return None
    else:
        rows = [{str(k): v for k, v in row.items()} for row in df.to_dict("records")]
    for row in rows:
        strike_val = _finite(row.get("strike"))
        if strike_val is not None and math.isclose(
            strike_val, rec.strike, rel_tol=0.0, abs_tol=1e-4
        ):
            return row
    return None


async def run_preopen_sto_oi_verification(
    trade_date: Optional[date] = None,
    *,
    now_et: Optional[datetime] = None,
) -> int:
    """盤前階段 2b（08:45 ET）：驗證 PENDING_NEXT_DAY_OI 之次日 OI 增量並更新狀態。"""
    et_now = to_et(now_et) if now_et is not None else datetime.now(ET_TZ)
    if time(3, 0) <= et_now.time() < time(4, 0):
        return 0
    target_date = trade_date or et_now.date()

    pending = await asyncio.to_thread(push_state.get_pending_oi_sto_caps, MODE)
    if not pending:
        return 0

    chain_cache: dict[tuple[str, str], Any] = {}
    processed = 0
    date_text = target_date.isoformat()
    for rec in pending:
        try:
            row = await _find_contract_row(rec, chain_cache)
            next_oi: Optional[int] = None
            if row is not None:
                oi_val = _finite(row.get("openInterest"))
                if oi_val is not None and oi_val >= 0:
                    next_oi = int(oi_val)
            updated = verify_sto_cap_next_day_oi(
                rec,
                next_day_oi=next_oi,
                confirmed_trade_date=date_text,
            )
            await push_state.upsert_sto_cap(MODE, updated)
            processed += 1
            logger.info(
                f"[PushEngineDryRun] {rec.symbol} {rec.expiry} ${rec.strike:.2f} "
                f"盤前 OI 驗證完成：{updated.status}（{updated.reason}）"
            )
        except Exception:
            logger.exception(
                f"[PushEngineDryRun] {rec.symbol} {rec.expiry} ${rec.strike:.2f} "
                "盤前 OI 驗證失敗"
            )
    return processed


async def setup_push_engine_dry_run(bot: Any) -> None:
    await bot.add_cog(PushEngineDryRunCog(bot))
