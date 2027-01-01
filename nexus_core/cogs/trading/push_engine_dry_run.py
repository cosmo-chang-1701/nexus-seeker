"""推播引擎 v2.2 排程與即時派發背景 Cog（只建議、永不下單）。

每 5 分鐘（對齊每 5 分鐘邊界後 150 秒）輪詢大盤體制路由與 STOP 觸價；在美東排程節點（09:55 提醒、10:00
執行、尾盤核心、收盤後 15 分驗證）評估 −3x 清倉、排程動作與體制 C 分派。
核心輪動卡與 BOXX 歸集卡由 `cogs/trading/push_engine_core_rotation.py` 單一派發（每位使用者
一次決策只出其中一張）：體制 A／B 在 10:00 執行視窗、體制 C 在正規盤任一輪；排在出場階段之後、
進場掃描之前，讓 P0 出場先行、進場看得到當日輪動紀錄與資金指令帳本。同一階段先記錄盤中體制 C
日期（寫入失敗不影響出卡；使用者關閉輪動卡通知頻道時仍照常記錄）。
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
  訊號（Tier 1）因此 fail-closed。
- Tier 1 評估與 OpEx 歸檔／重估見 `cogs/trading/push_engine_ch1.py`。
- 當日乾跑日誌讀取失敗（或筆數達 `LOG_SCAN_LIMIT`，視為讀取不完整）時不當成「沒有紀錄」：
  體制階段整輪中止（不分派、不寫 REGIME 列、不更新記憶體）；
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
- HY OAS 升檔只另發 +2x ETF 退出警報；核心部位的撤回與回補一律由核心輪動卡處理。
- +2x ETF（QLD／SSO）出場卡每個正規盤 tick 評估，不以 HY OAS 燈號為前提：體制 B／C、
  VTS > 1.00、SPX 緩衝 < 0、生效風控模式為保守，或 HY OAS 黃燈以上。資料未知一律不觸發。
  HY 以外的條件有一次性寬限：部位首次檢核即違規時當日只發提醒（不含賣出指示），下一個
  交易日仍違規才出清倉卡；首次檢核紀錄以 kv `push_engine_plus2x_seen_` 跨日保存。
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
from cogs.embed_builders.regime_hedge_embeds import create_plus2x_grace_embed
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
from cogs.trading.push_engine_core_rotation import CoreRotationPhase
from cogs.trading.push_engine_gap_stop import (
    GapStopPhase,
    freeze_washout_protection,
)
from cogs.trading.push_engine_long_call import ABSENT_SYNCS_TO_CLOSE, LongCallPhase
from cogs.trading.push_engine_profit_space import ProfitSpacePhase
from database import gap_stop_state
from database import push_engine_state as push_state
from database.cache import (
    get_kv_cache,
    get_kv_cache_or_raise,
    get_kv_cache_with_updated_at,
    save_kv_cache,
)
from database.calendar_cache import get_macro_month_status, read_macro_events_between
from database.core_rotation_state import save_regime_intraday_c
from database.holdings import (
    get_holding_quantities_strict,
    get_holding_slot_rows_strict,
    get_user_holdings,
)
from database.notification_channels import NotificationKey
from database.orders import get_all_active_orders, get_user_active_orders
from database.mdd_guard_state import load_mdd_state
from database.portfolio import get_user_portfolio
from database.regime_close_daily import load_regime_closes
from database.user_settings import get_all_user_ids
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
    TIER_NORMAL,
    HyOasState,
    HyOasTier,
    resolve_throttle_caps,
    effective_throttle_tier,
    format_hy_oas_summary_lines,
    tier_badge,
)
from market_analysis.mdd_guard import STATE_RED
from market_analysis.index_microstructure import (
    MarketRegimeInputs,
    estimate_symbol_gamma_flip,
    fetch_symbol_gex_metrics,
    get_market_regime_inputs,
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
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_MACRO_KEEP,
    Channel,
    ExitDecision,
    ch4_breakeven_trigger_pct,
    gap_shock_loss_pct_of_nav,
)
from market_analysis.push_engine.exits_hedge_cc import (
    MINUS3X_UNDERLYING,
    HoldingView,
    dispatch_regime_c,
    evaluate_minus3x_liquidation,
)
from market_analysis.push_engine.exits_positions import (
    BREAKDOWN_RECENT_ENTRY_TRADING_DAYS,
    BREAKDOWN_SWING_LOOKBACK_SESSIONS,
    CH4_ACTION_TRAILING_STOP,
    PRICE_EPS,
    TIER1_EMA8_ACT_ACTION,
    TIER1_EMA8_WATCH_ACTION,
    TIER1_EMA21_EXIT_ACTION,
    TIER2_EMA8_ACT_ACTION,
    TIER2_EMA8_WATCH_ACTION,
    TIER2_EMA21_EXIT_ACTION,
    StopOrderView,
    Tier2EmaKind,
    Tier2EmaResult,
    append_tier2_cc_reason,
    below_ema21_last_ok,
    below_ema21_streak_start,
    build_tier1_ema21_exit_decision,
    build_tier2_ema21_exit_decision,
    compute_sma_10,
    detect_long_stop_touches,
    ema_data_gap_card_lines,
    evaluate_ch4_breakeven_lock,
    evaluate_ch4_regime_or_mdd_exit,
    evaluate_ch4_time_stop,
    evaluate_ch4_trailing_stop,
    evaluate_post_close_breakdown,
    evaluate_rs_leader_regime_exit,
    evaluate_stage0_time_stop,
    evaluate_tail_confirmation,
    evaluate_tier2_ema_exit,
    is_ch4_profit_protected,
    prepend_cc_line,
    strip_cc_reason,
    tier1_ema8_card_lines,
    tier1_ema21_carried_reasons,
    tier1_ema21_hold_reasons,
    tier1_ema21_reminder_lines,
    tier2_cc_lines,
    tier2_ema8_card_lines,
)
from market_analysis.push_engine.position_tiers import PositionTier
from market_analysis.push_engine.router import (
    RegimeDecision,
    route_regime,
)
from market_analysis.spx_flip_buffer import BufferResolution, format_buffer_note
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REASON_BUFFER_LOW,
    REASON_HY_OAS_LOCKED,
    REASON_MDD_RED_OR_UNKNOWN,
    REASON_REGIME_NOT_A,
    REASON_UNLOCK_FALSE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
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
from market_analysis.push_engine.tier2_signal import ema_series
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)
from market_analysis.squeeze_entry.timeframes import fetch_psq_matrix
from market_analysis.trading_orchestration import is_covered_call_unlock_allowed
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
from services.dte5_wall_service import load_entry_call_wall
from services.hy_oas_service import get_hy_oas_state
from services.intraday_scanner_gate import filter_scanner_users
from services.llm_service import is_memory_safe
from services.macro_state_service import live_buffer
from services.market_data_service.quote import get_quote
from services.notification_dispatcher import is_channel_enabled, notify
from services.regime_state_service import (
    apply_live_regime_state,
    load_regime_state,
)
from services.tier2_inputs_service import load_tier2_daily_bars
from ui.panel_renderer import truncate_with_boundary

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
# 執行前須確認仍持有的排程種類
_HOLDING_CHECKED_KINDS: tuple[str, ...] = (
    push_state.ACTION_MINUS3X_LIQUIDATE,
    push_state.ACTION_CH4_TIME_STOP,
    push_state.ACTION_BREAKDOWN_EXECUTE,
)
# 逾期仍可在執行窗內補送的出場排程種類，與其回看天數（日曆日）
_RETRIED_EXIT_KINDS: tuple[str, ...] = (
    push_state.ACTION_CH4_TIME_STOP,
    push_state.ACTION_BREAKDOWN_EXECUTE,
)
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
# 盤中體制 C 當日已寫入的記憶體記號
NODE_REGIME_INTRADAY_C = "REGIME_INTRADAY_C"

# 盤中體制 C 日期寫入的逾時（秒）
INTRADAY_C_WRITE_TIMEOUT_SECONDS = 5.0

# 乾跑日誌列的 event_kind
EVENT_REGIME = "REGIME"
EVENT_EXIT = "EXIT"
EVENT_STATE = "STATE"
EVENT_REMINDER = "REMINDER"
EVENT_EXECUTION = "EXECUTION"
# 每日計數讀取失敗時的逃生閥封鎖原因（fail-closed）
ESCAPE_VALVE_UNKNOWN_REASON = "逃生閥狀態讀取失敗，暫停新倉"
EVENT_OVERDUE = "OVERDUE_ACTION"
EVENT_DATA_GAP = "EXIT_DATA_INVALID"
EVENT_CH4_MACRO_KEEP = "CH4_MACRO_KEEP"
EVENT_CH4_TRAILING = "CH4_TRAILING_STOP"
EVENT_TIER2_EMA8 = "TIER2_EMA8_WATCH"
EVENT_TIER1_EMA8 = "TIER1_EMA8_WATCH"
EVENT_EMA21_REMINDER = "EMA21_REMINDER"
EVENT_EMA_DATA_GAP_NOTICE = "EMA_DATA_GAP_NOTICE"
# 僅掃描控制面與日結去重所需的事件類別，避免高頻 CH1 / OPEX_REEVAL 列填滿 LOG_SCAN_LIMIT
_CONTROL_EVENT_KINDS: tuple[str, ...] = (
    EVENT_REGIME,
    EVENT_EXIT,
    EVENT_STATE,
    EVENT_DATA_GAP,
    EVENT_OVERDUE,
    EVENT_OPEX_ARCHIVE,
    EVENT_CH4_MACRO_KEEP,
    EVENT_CH4_TRAILING,
    EVENT_TIER2_EMA8,
    EVENT_TIER1_EMA8,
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
# 退出 +2x ETF（QLD／SSO）出場卡的 channel 標記（各觸發條件共用；沿用舊名以銜接既有日誌列）
CHANNEL_PLUS2X_HY_OAS = "PLUS2X_HY_OAS"
# +2x ETF 出場寬限提醒卡的 channel 標記
CHANNEL_PLUS2X_GRACE = "PLUS2X_GRACE"
# +2x ETF 出場寬限：每部位的首次檢核紀錄（跨日保存，不在每日去重清理白名單內）
PLUS2X_SEEN_KV_PREFIX = "push_engine_plus2x_seen_"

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


def _quote_et_date(raw: object) -> Optional[date]:
    """報價 `t`（epoch 秒）→ 美東日期；缺值、非正值或超出範圍回 None。"""
    stamp = _finite(raw)
    if stamp is None or stamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(stamp, tz=ET_TZ).date()
    except (OverflowError, OSError, ValueError):
        return None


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


def late_exit_marker_key(user_id: int, symbol: str, date_text: str) -> str:
    """當日送出（或嘗試送出）逾期出場卡的 kv 記號。"""
    return f"push_live_late_exit_{user_id}_{symbol.upper()}_{date_text}"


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
    # 當日最低價與報價時間的美東日期（與 quotes 同一次報價取得）
    day_lows: dict[str, Optional[float]] = field(default_factory=dict)
    quote_dates: dict[str, Optional[date]] = field(default_factory=dict)
    day_opens: dict[str, Optional[float]] = field(default_factory=dict)
    day_highs: dict[str, Optional[float]] = field(default_factory=dict)
    daily: dict[int, DailyCounters] = field(default_factory=dict)
    # 現金情境（A／B）：通道掃描載入帳戶後寫入；缺值一律按 A
    cash_scenarios: dict[int, CashScenario] = field(default_factory=dict)
    # 本輪已放行的 Tier 1 第 1 段乾跑進場數（佔槽位）
    ch1_slots_reserved: dict[int, int] = field(default_factory=dict)
    # 本輪已放行的體制 B 乾跑進場保留額度（第 0 段、RS Leader 與預估停損佔 NAV %）
    stage0_reserved: dict[int, list[tuple[str, float]]] = field(default_factory=dict)
    rs_leader_reserved: dict[int, tuple[str, float]] = field(default_factory=dict)
    regime_b_stop_loss_reserved: dict[int, list[float]] = field(default_factory=dict)
    regime_decision: Optional[RegimeDecision] = None
    # 本輪套用收盤狀態後的盤中路由結果（收盤狀態每輪只載入一次）
    live_decision: Optional[RegimeDecision] = None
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


_Ch4EmitStatus = Literal[
    "EMITTED", "ALREADY_EMITTED", "LOG_UNAVAILABLE", "REFUSED", "NOT_DELIVERED"
]
# +2x ETF 出場寬限判定：出清倉卡／只提醒／本輪不動作
_Plus2xStep = Literal["EXIT", "REMIND", "NONE"]
# 送出後的分類：已入列／頻道關閉／頻道開啟但未入列／去重鍵不可讀
_DeliveryState = Literal["DELIVERED", "CHANNEL_OFF", "PENDING", "UNKNOWN"]
# 排程動作兩種卡的訊號類型
_ActionCardKind = Literal["PRE_EXECUTION_REMINDER", "SCHEDULED_EXECUTION"]
# 次日全數出清（非 −3x）的排程動作：提醒與執行卡須帶備兌提醒
_CC_ACTION_KINDS: tuple[str, ...] = (
    push_state.ACTION_BREAKDOWN_EXECUTE,
    push_state.ACTION_CH4_TIME_STOP,
)


# 日線 8／21 EMA 出場涵蓋的 Tier 1 通道（STAGE0 不適用）
_TIER1_EMA_CHANNELS: tuple[str, ...] = (
    push_state.CHANNEL_CH1,
    push_state.CHANNEL_RS_LEADER,
    push_state.CHANNEL_CH4,
)


def _ema_exit_action(pos: push_state.EnginePosition) -> Optional[str]:
    """此部位適用的 21 EMA 全數出清動作代碼；不適用回 None。"""
    if (
        pos.channel == push_state.CHANNEL_CH1
        and pos.position_tier == PositionTier.TIER2_HTF_PROBE.value
    ):
        return TIER2_EMA21_EXIT_ACTION
    if pos.channel not in _TIER1_EMA_CHANNELS:
        return None
    tier = pos.position_tier or push_state.default_position_tier(pos.channel)
    return TIER1_EMA21_EXIT_ACTION if tier == PositionTier.TIER1_ATTACK.value else None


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


def _route_intraday(
    inputs: Optional[MarketRegimeInputs],
    unlock: Optional[bool],
    hy: HyOasState,
) -> RegimeDecision:
    """盤中路由（尚未套用收盤狀態）；緩衝採跨面板解析值。"""
    return route_regime(
        inputs.spy_spot if inputs else None,
        inputs.gamma_flip if inputs else None,
        inputs.vix if inputs else None,
        inputs.vts_ratio if inputs else None,
        None if unlock is None else (not unlock),
        hy_oas_tier=hy.effective_tier,
        hy_oas_hysteresis_locked=hy.hysteresis_locked,
        hy_oas_available=hy.data_available,
        buffer=live_buffer(inputs) if inputs else None,
    )


def _buffer_note(decision: Optional[RegimeDecision]) -> Optional[str]:
    """各面板緩衝不一致而採最小值時的首行註記；否則 None。"""
    if decision is None:
        return None
    return format_buffer_note(
        BufferResolution(
            decision.spx_buffer_pct,
            decision.buffer_fail_safe_applied,
            decision.panel_buffers,
            "MIN",
        )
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
        self._ch4_trailing_seen: BoundedCache = BoundedCache(max_size=256)
        self._plus2x_exit_seen: BoundedCache = BoundedCache(max_size=256)
        # 已交給 notify（已入列或可能已入列）的去重鍵；值為持久鍵是否確認寫入
        self._handed_off: BoundedCache = BoundedCache(max_size=1024)
        self._regime_state: Optional[_RegimeMemory] = None
        # 本實例最後一次完成體制 C 分派的交易日
        self._regime_c_dispatched_date: Optional[str] = None
        self._tick_lock = asyncio.Lock()
        self._leader_tick_seen = False
        self._leader_catchup_task: Optional[asyncio.Task[None]] = None
        self._overdue_seen: BoundedCache = BoundedCache(max_size=256)
        # 排程 id → (連續確認不持有的次數, 上次計數的輪次時刻)
        self._absent_holding: dict[int, tuple[int, datetime]] = {}
        self._unattributed_seen: BoundedCache = BoundedCache(max_size=512)
        self._cc_unlock: Optional[tuple[datetime, Optional[bool]]] = None
        self._ch1 = Ch1DryRunPhases(self)
        self._cc_sell = CcSellPhase(self)
        self._profit_space = ProfitSpacePhase(self)
        self._gap_stop = GapStopPhase(self)
        self._long_call = LongCallPhase(self)
        # (日期, 使用者, 標的) → 本日出場檢核結論：True＝已評估且不出場；False＝出場或處置。
        # 未寫入＝尚未評估完成，部分停利建議須等待
        self._tier1_ema_clear: BoundedCache = BoundedCache(max_size=1024)
        self._ch4_stop_clear: BoundedCache = BoundedCache(max_size=1024)
        # (日期, 使用者, 標的) → 本日已決定出場（不含 8 EMA 處置），供輪動候選通知略過
        self._exit_decided: BoundedCache = BoundedCache(max_size=1024)
        # 單一實例：當日標記存在記憶體內
        self._core_rotation = CoreRotationPhase(self)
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
        # 已認領當日紀錄的派發工作須跑完，不得取消
        await self._core_rotation.drain()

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
            await self._repair_dedup_keys()
            phases = (
                self._phase_position_sync,
                self._phase_overdue,
                # 排在停損觸價之前：盤前判定與 09:55／10:00 稽核
                self._phase_gap_stop,
                self._phase_stop_touches,
                self._phase_regime,
                self._phase_ch4,
                self._phase_reminder,
                self._phase_execution,
                self._phase_long_call_exits,
                self._phase_tail,
                self._phase_verify,
                # 排在出場之後、進場之前：進場要看得到當日輪動紀錄與資金帳本
                self._phase_core_rotation,
                self._phase_ch1,
                self._phase_cc_sell,
                self._phase_long_call_entry,
                self._phase_opex_archive,
                self._phase_opex_reeval,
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
        # 洗盤追蹤中使用者會暫撤委託：保本鎖定與停損價維持暫撤前的值
        washouts = await asyncio.to_thread(
            gap_stop_state.get_open_washouts, user_id, MODE
        )
        if washouts:
            plan = freeze_washout_protection(
                plan,
                positions,
                meta_by_symbol,
                frozenset(w.symbol for w in washouts),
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

    # ── 跳空洗盤與隔夜停損稽核（實作在 push_engine_gap_stop）──────────
    async def _phase_gap_stop(self, tick: _Tick) -> None:
        await self._gap_stop.run(tick)

    # ── Tier 1 與 OpEx（實作在 push_engine_ch1）──────────────────────
    async def _phase_ch1(self, tick: _Tick) -> None:
        await self._ch1.phase_ch1(tick)

    async def _phase_cc_sell(self, tick: _Tick) -> None:
        await self._cc_sell.run(tick)

    # ── Long Call 進出場（實作在 push_engine_long_call）──────────────
    async def _phase_long_call_exits(self, tick: _Tick) -> None:
        await self._long_call.run_exits(tick)

    async def _phase_long_call_entry(self, tick: _Tick) -> None:
        await self._long_call.run_entry(tick)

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
        if tick.live_decision is None:
            inputs = await self._regime_inputs(tick)
            unlock = await self._unlock_allowed(tick.now_et)
            hy = await self._hy_oas_state(tick)
            tick.live_decision = await apply_live_regime_state(
                _route_intraday(inputs, unlock, hy),
                vts_ratio=inputs.vts_ratio if inputs else None,
                now=tick.now_et,
            )
        return tick.live_decision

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
            day_low: Optional[float] = None
            day_open: Optional[float] = None
            day_high: Optional[float] = None
            quote_date: Optional[date] = None
            try:
                quote = await get_quote(key)
                value = _finite(quote.get("c")) if isinstance(quote, dict) else None
                price = value if value is not None and value > 0 else None
                low = _finite(quote.get("l")) if isinstance(quote, dict) else None
                day_low = low if low is not None and low > 0 else None
                day_open = _finite(quote.get("o")) if isinstance(quote, dict) else None
                day_high = _finite(quote.get("h")) if isinstance(quote, dict) else None
                quote_date = _quote_et_date(
                    quote.get("t") if isinstance(quote, dict) else None
                )
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] 取得 {key} 報價失敗: {exc}")
            tick.quotes[key] = price
            tick.day_lows[key] = day_low
            tick.day_opens[key] = day_open
            tick.day_highs[key] = day_high
            tick.quote_dates[key] = quote_date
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
        """DM 是否已入列：記憶體的交付記號或持久去重鍵任一成立。

        日誌列在 notify 之前寫入，不能單獨當作已送出。持久鍵寫入可能失敗、`notify()`
        也可能在入列後拋例外，因此另以 `_handed_off` 記號判定（只在本實例內有效）。
        讀取失敗拋 `_LogUnavailable`：是否送達未知，呼叫端本輪不出卡、不視為完成。
        """
        if dedup_key in self._handed_off:
            await self._restore_dedup_key(dedup_key)
            return True
        try:
            return bool(await asyncio.to_thread(get_kv_cache_or_raise, dedup_key))
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取推播去重鍵失敗: {type(exc).__name__}"
            )
            raise _LogUnavailable("推播去重鍵不可讀") from exc

    def _mark_handed_off(self, dedup_key: str) -> Callable[[], Awaitable[None]]:
        """`_gate_and_record` 的 `on_sent` 回呼：已入列或可能已入列時留下記號。"""

        async def _mark() -> None:
            self._handed_off[dedup_key] = False

        return _mark

    async def _restore_dedup_key(self, dedup_key: str) -> None:
        """已交付但持久鍵不存在時只補寫鍵，不重送 DM；失敗留待下一輪。"""
        if self._handed_off.get(dedup_key):
            return
        try:
            stored = await asyncio.to_thread(get_kv_cache_or_raise, dedup_key)
            if not stored and not await save_kv_cache(dedup_key, True):
                logger.warning(f"[PushEngineDryRun] 補寫推播去重鍵 {dedup_key} 未成功")
                return
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 補寫推播去重鍵失敗: {type(exc).__name__}"
            )
            return
        self._handed_off[dedup_key] = True

    async def _repair_dedup_keys(self) -> None:
        for dedup_key in list(self._handed_off):
            await self._restore_dedup_key(dedup_key)

    async def _delivery_state(
        self, user_id: int, dedup_key: str, channel: NotificationKey
    ) -> _DeliveryState:
        """送出後分類；只有未送達時才查頻道開關。"""
        try:
            if await self._was_delivered(dedup_key):
                return "DELIVERED"
        except _LogUnavailable:
            return "UNKNOWN"
        try:
            enabled = await is_channel_enabled(user_id, channel)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 頻道開關失敗: "
                f"{type(exc).__name__}"
            )
            return "UNKNOWN"
        return "PENDING" if enabled else "CHANNEL_OFF"

    async def _settle_p0_send(
        self, user_id: int, dedup_key: str, decision: GateDecision
    ) -> bool:
        """P0 出場卡送出後是否可結案；False 代表未確認送達、須重送。"""
        return await self._settle_send(
            user_id, dedup_key, decision, "push_engine_p0_risk", "P0"
        )

    async def _settle_send(
        self,
        user_id: int,
        dedup_key: str,
        decision: GateDecision,
        channel: NotificationKey,
        label: str,
    ) -> bool:
        if not decision.allowed:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} {label} 卡被靜默防火牆擋下 "
                f"({dedup_key}): {'；'.join(decision.reasons)}"
            )
            return True
        state = await self._delivery_state(user_id, dedup_key, channel)
        if state == "CHANNEL_OFF":
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 已關閉 {label} 頻道，"
                f"本卡不送出 ({dedup_key})"
            )
        elif state != "DELIVERED":
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} {label} 卡未確認送達 "
                f"({dedup_key}: {state})"
            )
            return False
        return True

    async def _live_cc_flag(self, user_id: int, symbol: str) -> Optional[bool]:
        """依登記部位現況判斷是否有 short call；讀取或解析失敗回 None（走條件句）。

        不用持久化旗標：CC 平倉後它仍停在 True。
        """
        try:
            rows = await asyncio.to_thread(get_user_portfolio, user_id)
            flags, parse_error = _cc_flags_from_portfolio(rows)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 期權部位失敗: {exc}"
            )
            return None
        flag = flags.get(symbol.upper(), False)
        if parse_error and flag is not True:
            return None
        return flag

    async def _with_cc_line(
        self, user_id: int, symbol: str, decision: ExitDecision
    ) -> ExitDecision:
        return prepend_cc_line(decision, await self._live_cc_flag(user_id, symbol))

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
        note_decision: Optional[RegimeDecision] = None,
    ) -> GateDecision:
        # 體制相關卡片傳入 note_decision：面板緩衝不一致時，註記置於首行
        note = _buffer_note(note_decision)
        if note is not None:
            reasons = (note, *reasons)
            payload = {**payload, "buffer_note": note}
            if embed is not None:
                embed.description = truncate_with_boundary(
                    f"{note}\n{embed.description or ''}", 4000
                )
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
        inputs = await self._regime_inputs(tick)
        unlock = await self._unlock_allowed(tick.now_et)
        hy = await self._hy_oas_state(tick)
        if tick.live_decision is None:
            tick.live_decision = await apply_live_regime_state(
                _route_intraday(inputs, unlock, hy),
                vts_ratio=inputs.vts_ratio if inputs else None,
                now=tick.now_et,
            )
        decision = tick.live_decision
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
            if await self._dispatch_regime_c_all(tick) == (0, 0):
                self._regime_c_dispatched_date = tick.date_text
        if previous_logged == current:
            self._regime_state = _RegimeMemory(tick.date_text, current, known_now)
            if decision.regime == "C":
                await self._evaluate_rs_leader_regime_c_positions(tick, decision)
            await self._dispatch_plus2x_exit_safe(tick, decision, inputs)
            return

        # 先分派、最後才寫 REGIME 列：中途崩潰時，重啟後仍會偵測到「尚未記錄的轉入」，
        # 並以「晚於基準 REGIME 列的分派列」略過已送達的使用者。
        if entered_c:
            failures, undelivered = await self._dispatch_regime_c_all(tick)
            if failures:
                logger.warning(
                    f"[PushEngineDryRun] 體制 C 分派有 {failures} 位使用者失敗，下一輪重試"
                )
                await self._dispatch_plus2x_exit_safe(tick, decision, inputs)
                return
            # 未確認送達不擋 REGIME 列與其他出場；不記完成，之後的 tick 由上面的補派重試
            self._regime_c_dispatched_date = None if undelivered else tick.date_text
        note = _buffer_note(decision)
        await self._record(
            tick,
            user_id=None,
            event_kind=EVENT_REGIME,
            verdict=VERDICT_INFO,
            reasons=decision.reasons if note is None else (note, *decision.reasons),
            priority=None,
            payload=self._regime_payload(decision, inputs, hy),
        )
        self._regime_state = _RegimeMemory(tick.date_text, current, known_now)
        await self._dispatch_plus2x_exit_safe(tick, decision, inputs)
        if decision.regime == "C":
            await self._evaluate_rs_leader_regime_c_positions(tick, decision)

    async def _dispatch_plus2x_exit_safe(
        self,
        tick: _Tick,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
    ) -> None:
        """每個正規盤 tick 評估 +2x ETF 出場（與 HY OAS 燈號無關）；例外不阻擋體制階段。"""
        hy = await self._hy_oas_state(tick)
        try:
            await self._dispatch_plus2x_exit_all(tick, decision, inputs, hy)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] +2x ETF 退出警報評估失敗（不阻擋體制階段）: {exc}"
            )

    async def _plus2x_conservative_mode(self, user_id: int) -> Optional[bool]:
        """持久化（含降檔遲滯）的生效風控模式是否為保守；無法確認回 None。

        不使用 `_entry_profile`／`_guard_profile`：兩者在讀取失敗與 HY OAS 回退時也回
        保守版，不得視為模式切換。自動模式下只有最近一次收盤本身呈現已知的真實降檔
        原因才回 True：缺資料收盤寫入的保守版會在下一次正常收盤轉為升檔確認中，不能
        只看守門參數組。
        """
        try:
            mode, state, read_ok = await regime_profile_service.load_effective_inputs(
                user_id
            )
            if not read_ok:
                return None
            if state is not None and state.guard_profile == "AGGRESSIVE":
                return False
            if mode != PROFILE_MODE_AUTO:
                return True
            if state is None or not await self._plus2x_close_downgraded(user_id, state):
                return None
            return True
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 風控模式失敗，視為未知: {exc}"
            )
            return None

    async def _plus2x_close_downgraded(
        self, user_id: int, state: ProfileSelectorState
    ) -> bool:
        """最近一次收盤的原因碼是否為已知的真實降檔（允許清單；其餘一律否）。"""
        if state.last_regime not in ("A", "B", "C"):
            return False
        reason = state.reason_code
        if reason == REASON_REGIME_NOT_A:
            return state.last_regime in ("B", "C")
        if reason == REASON_BUFFER_LOW:
            return True
        if reason == REASON_MDD_RED_OR_UNKNOWN:
            mdd = await asyncio.to_thread(load_mdd_state, user_id)
            return mdd is not None and mdd.state == STATE_RED
        if reason not in (REASON_UNLOCK_FALSE, REASON_HY_OAS_LOCKED):
            return False
        observed = state.last_observed_trade_date
        if observed is None:
            return False
        closes = await asyncio.to_thread(load_regime_closes, until=observed, limit=1)
        close = closes[-1] if closes and closes[-1].trade_date == observed else None
        if reason == REASON_UNLOCK_FALSE:
            return close is not None and close.vts_ratio is not None
        # HY 鎖定會蓋掉市場面原因：當日 VTS 缺值時守門可能是缺資料所致
        return close is None or close.vts_ratio is not None

    async def _plus2x_grace_step(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        *,
        violating: bool,
        complete: bool,
    ) -> _Plus2xStep:
        """HY 以外條件的上線寬限：首次檢核即違規者當日只提醒，下一個交易日起才出清倉卡。

        資料不齊且未違規時不算「已檢核」；紀錄讀寫失敗本輪不動作（下一輪重試）。
        """
        if not violating and not complete:
            return "NONE"
        key = f"{PLUS2X_SEEN_KV_PREFIX}{user_id}_{symbol}"
        try:
            marker = await asyncio.to_thread(get_kv_cache_or_raise, key)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取 +2x 首次檢核紀錄失敗: {type(exc).__name__}"
            )
            return "NONE"
        if not isinstance(marker, dict):
            record = {"first_seen": tick.date_text, "grace": violating}
            if not await save_kv_cache(key, record):
                return "NONE"
            return "REMIND" if violating else "NONE"
        if not violating:
            return "NONE"
        if marker.get("grace") is True and marker.get("first_seen") == tick.date_text:
            return "REMIND"
        return "EXIT"

    async def _end_plus2x_grace(self, tick: _Tick, user_id: int, symbol: str) -> None:
        """HY OAS 出場不受寬限；同時結束該部位的寬限，之後的條件直接出清倉卡。"""
        key = f"{PLUS2X_SEEN_KV_PREFIX}{user_id}_{symbol}"
        try:
            marker = await asyncio.to_thread(get_kv_cache_or_raise, key)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取 +2x 首次檢核紀錄失敗: {type(exc).__name__}"
            )
            return
        if not isinstance(marker, dict) or marker.get("grace") is True:
            await save_kv_cache(key, {"first_seen": tick.date_text, "grace": False})

    async def _clear_plus2x_seen(self, user_id: int, symbol: str) -> None:
        """部位已出清：清掉首次檢核紀錄，下一筆部位重新起算。"""
        key = f"{PLUS2X_SEEN_KV_PREFIX}{user_id}_{symbol}"
        try:
            marker = await asyncio.to_thread(get_kv_cache_or_raise, key)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取 +2x 首次檢核紀錄失敗: {type(exc).__name__}"
            )
            return
        if marker is not None:
            await save_kv_cache(key, None)

    async def _send_plus2x_grace_reminder(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        reasons: tuple[str, ...],
        *,
        note_decision: Optional[RegimeDecision] = None,
    ) -> None:
        """寬限日的提醒卡（不含賣出指示）；未確認送達時下一輪重送。"""
        seen_key = f"grace:{tick.date_text}:{user_id}:{symbol}"
        if self._plus2x_exit_seen.get(seen_key):
            return
        dedup_key = f"push_live_plus2x_grace_{user_id}_{symbol}_{tick.date_text}"
        try:
            if await self._was_delivered(dedup_key):
                self._plus2x_exit_seen[seen_key] = True
                return
        except _LogUnavailable:
            return
        gate = await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(priority="P0", kind="EXIT", symbol=symbol),
            event_kind=EVENT_REMINDER,
            reasons=reasons,
            payload={"action": "PLUS2X_EXIT_GRACE", "lines": list(reasons)},
            channel=CHANNEL_PLUS2X_GRACE,
            embed=create_plus2x_grace_embed(symbol, reasons),
            notif_channel="push_engine_p0_risk",
            dedup_key=dedup_key,
            on_sent=self._mark_handed_off(dedup_key),
            note_decision=note_decision,
        )
        if await self._settle_p0_send(user_id, dedup_key, gate):
            self._plus2x_exit_seen[seen_key] = True

    async def _unconfirmed_b_hold(self, tick: _Tick, decision: RegimeDecision) -> bool:
        """B_HOLD 是否沒有收盤紀錄佐證（無紀錄／過期／讀取失敗），不得單獨作為賣出理由。

        以正面佐證判定：套用時讀取失敗、此處重讀得到 FRESH 體制 A 也視為未佐證。
        """
        if decision.phase != "B_HOLD":
            return False
        state = await load_regime_state(tick.now_et)
        return not (state.status == "FRESH" and state.regime != "A")

    async def _dispatch_plus2x_exit_all(
        self,
        tick: _Tick,
        decision: RegimeDecision,
        inputs: Optional[MarketRegimeInputs],
        hy: HyOasState,
    ) -> None:
        """持有 +2x ETF（QLD／SSO）且任一出場條件成立時，每位使用者每檔每日派發一次 P0 出場卡。"""
        eff_tier = effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
        # HY OAS 讀取失敗不得作為賣出理由；其餘條件照常評估
        hy_active = hy.data_available and eff_tier != TIER_NORMAL
        if not hy.data_available:
            warn_key = f"{tick.date_text}:HY_OAS_UNAVAILABLE"
            if not self._plus2x_exit_seen.get(warn_key):
                self._plus2x_exit_seen[warn_key] = True
                logger.warning(
                    "[PushEngineDryRun] HY OAS 狀態不可用，+2x ETF 出場略過 HY 條件"
                )
        users = await self._all_user_ids()
        if not users:
            return
        rows = await self._log_rows(tick)
        if rows is None:
            return
        vts_ratio = inputs.vts_ratio if inputs is not None else None
        market_known = (
            decision.regime in ("A", "B", "C")
            and _finite(vts_ratio) is not None
            and _finite(decision.spx_buffer_pct) is not None
        )
        unconfirmed_hold: Optional[bool] = None  # 持有 +2x 時才查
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
            conservative: Optional[bool] = None
            mode_loaded = False
            for sym in sorted(PLUS2X_ETF_SYMBOLS):
                if sym not in quantities:
                    await self._clear_plus2x_seen(user_id, sym)
                    continue
                qty = _finite(quantities.get(sym))
                if qty is None:
                    continue
                if qty <= 0.0:
                    await self._clear_plus2x_seen(user_id, sym)
                    continue
                seen_key = f"{tick.date_text}:{user_id}:{sym}"
                if self._plus2x_exit_seen.get(seen_key):
                    continue
                dedup_key = f"push_live_plus2x_exit_{user_id}_{sym}_{tick.date_text}"
                already = any(
                    row.get("event_kind") == EVENT_EXIT
                    and row.get("user_id") == user_id
                    and row.get("symbol") == sym
                    and row.get("channel") == CHANNEL_PLUS2X_HY_OAS
                    for row in rows
                )
                if already or dedup_key in self._handed_off:
                    try:
                        delivered = await self._was_delivered(dedup_key)
                    except _LogUnavailable:
                        continue  # 是否送達未知：不標記，下一輪重試
                    if delivered:
                        self._plus2x_exit_seen[seen_key] = True
                        continue
                if not mode_loaded:
                    mode_loaded = True
                    conservative = await self._plus2x_conservative_mode(user_id)
                if unconfirmed_hold is None:
                    unconfirmed_hold = await self._unconfirmed_b_hold(tick, decision)
                plus2x_dec = evaluate_plus2x_exit(
                    sym,
                    None,
                    # 未佐證的 B_HOLD 回到盤中體制 A；其他出場條件照常
                    regime="A" if unconfirmed_hold else decision.regime,
                    spx_buffer_pct=decision.spx_buffer_pct,
                    vts_ratio=vts_ratio,
                    hy_oas_tier=hy.effective_tier if hy_active else None,
                    hy_oas_hysteresis_locked=hy_active and hy.hysteresis_locked,
                    conservative_mode=conservative is True,
                )
                if hy_active:
                    await self._end_plus2x_grace(tick, user_id, sym)
                else:
                    step = await self._plus2x_grace_step(
                        tick,
                        user_id,
                        sym,
                        violating=plus2x_dec.should_exit,
                        complete=market_known and conservative is not None,
                    )
                    if step == "REMIND":
                        await self._send_plus2x_grace_reminder(
                            tick,
                            user_id,
                            sym,
                            plus2x_dec.reasons,
                            note_decision=decision,
                        )
                    if step != "EXIT":
                        continue
                if not plus2x_dec.should_exit:
                    continue
                trigger = f"HY OAS {tier_badge(eff_tier)}：" if hy_active else ""
                exit_dec = ExitDecision(
                    symbol=sym,
                    action="退出 +2x ETF（QLD／SSO）",
                    priority="P0",
                    should_act=True,
                    reasons=plus2x_dec.reasons,
                    notes=(
                        plus2x_dec.stop_market_note,
                        *(format_hy_oas_summary_lines(hy) if hy_active else ()),
                    ),
                    red_line=(
                        f"{trigger}立即退出 +2x ETF（QLD／SSO），"
                        f"全數清倉 {sym} 轉入 BOXX（鎖定純 1.0x Beta）"
                    ),
                )
                exit_dec = await self._with_cc_line(user_id, sym, exit_dec)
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
                        "action": (
                            "PLUS2X_HY_OAS_EXIT" if hy_active else "PLUS2X_EXIT"
                        ),
                        "hy_oas_tier": eff_tier,
                        "hy_oas_hysteresis_locked": hy.hysteresis_locked,
                    }
                )
                gate = await self._gate_and_record(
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
                    on_sent=self._mark_handed_off(dedup_key),
                    note_decision=decision,
                )
                # 未確認送達不記已送：下一個盤中 tick 重送
                if await self._settle_p0_send(user_id, dedup_key, gate):
                    self._plus2x_exit_seen[seen_key] = True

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
            "phase": decision.phase,
            "hysteresis_alert": decision.hysteresis_alert,
            "effective_buffer_pct": _json_safe(decision.spx_buffer_pct),
            "panel_buffers": {
                name: _json_safe(value) for name, value in decision.panel_buffers
            },
            "buffer_fail_safe_applied": decision.buffer_fail_safe_applied,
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

    async def _dispatch_regime_c_all(self, tick: _Tick) -> tuple[int, int]:
        """對所有使用者派發體制 C；回傳（失敗數, 未確認送達數）。

        使用者清單或日誌讀取失敗也算失敗。
        """
        users = await self._all_user_ids()
        if users is None:
            return 1, 0
        try:
            done = await self._users_already_dispatched(tick)
        except _LogUnavailable:
            logger.warning(
                "[PushEngineDryRun] 日誌不可用，無法確認已分派名單，本輪不分派"
            )
            return 1, 0
        failures = 0
        undelivered = 0
        for user_id in users:
            if user_id in done:
                continue
            try:
                if not await self._dispatch_regime_c_user(tick, user_id):
                    undelivered += 1
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 使用者 {user_id} 體制 C 分派失敗")
        return failures, undelivered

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

    async def _regime_c_cc_lines(
        self, user_id: int, views: list[HoldingView]
    ) -> tuple[str, ...]:
        """體制 C 卡的通道 4 清倉行是賣股指示：依登記部位現況逐檔加備兌提醒。"""
        symbols = sorted(
            {
                v.symbol
                for v in views
                if v.channel == push_state.CHANNEL_CH4 and v.shares != 0
            }
        )
        lines: list[str] = []
        for symbol in symbols:
            flag = await self._live_cc_flag(user_id, symbol)
            lines.extend(f"{symbol}：{line}" for line in tier2_cc_lines(flag))
        return tuple(lines)

    async def _dispatch_regime_c_user(self, tick: _Tick, user_id: int) -> bool:
        """派發一位使用者的體制 C 卡；回傳 False 代表未確認送達、須重送。"""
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
            dispatch.branch,
            (*await self._regime_c_cc_lines(user_id, views), *dispatch.lines),
            dispatch.red_line,
            tick.now_et,
        )
        dedup_key = f"push_live_regime_c_{user_id}_{tick.date_text}"
        # 已交付（持久鍵可能沒寫成功）時只寫稽核列、不重送
        handed_off = dedup_key in self._handed_off
        if handed_off:
            await self._restore_dedup_key(dedup_key)
        gate = await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(priority="P0", kind="EXIT"),
            event_kind=EVENT_EXIT,
            reasons=(f"體制 C 轉入，分派分支：{dispatch.branch}",),
            payload=card.to_dict(),
            channel=CHANNEL_REGIME_C,
            embed=None if handed_off else build_push_p0_embed(card),
            notif_channel=None if handed_off else "push_engine_p0_risk",
            dedup_key=dedup_key,
            on_sent=self._mark_handed_off(dedup_key),
            note_decision=tick.regime_decision,
        )
        return handed_off or await self._settle_p0_send(user_id, dedup_key, gate)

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
                if action.action_kind == push_state.ACTION_MINUS3X_LIQUIDATE:
                    # −3x 由專屬排程推播：此處只改狀態與寫稽核
                    updated = await push_state.update_action_status(
                        action.id, push_state.ACTION_STATUS_REMINDED
                    )
                    if updated > 0:
                        await self._send_action_card(
                            tick,
                            action,
                            card_obj=await self._action_card_for(
                                tick, action, "預執行提醒"
                            ),
                            kind="PRE_EXECUTION_REMINDER",
                            event_kind=EVENT_REMINDER,
                            reason=f"排程動作 {action.action_kind} 預執行提醒",
                            dedup_key=None,
                        )
                elif action.action_kind == push_state.ACTION_LONG_CALL_CLOSE:
                    if not await self._long_call.deliver_action(
                        tick, action, "REMINDER"
                    ):
                        failures += 1
                elif not await self._deliver_action_card(
                    tick,
                    action,
                    label="預執行提醒",
                    kind="PRE_EXECUTION_REMINDER",
                    event_kind=EVENT_REMINDER,
                    reason=f"排程動作 {action.action_kind} 預執行提醒",
                    dedup_key=f"push_live_action_reminder_{action.user_id}_{action.id}_{tick.date_text}",
                    done_status=push_state.ACTION_STATUS_REMINDED,
                ):
                    failures += 1
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 排程動作 {action.id} 提醒失敗")
        if failures == 0 and not skipped_disabled:
            self._mark_node(NODE_REMINDER, tick)

    async def _send_action_card(
        self,
        tick: _Tick,
        action: push_state.ScheduledAction,
        *,
        card_obj: P0CardPayload,
        kind: _ActionCardKind,
        event_kind: str,
        reason: str,
        dedup_key: Optional[str],
    ) -> GateDecision:
        """排程動作的提醒／執行卡；`dedup_key` 為 None 代表只寫稽核、不推播。"""
        live = dedup_key is not None
        return await self._gate_and_record(
            tick,
            action.user_id,
            SignalRequest(priority="P0", kind=kind, symbol=action.symbol),
            event_kind=event_kind,
            reasons=(reason,),
            payload=card_obj.to_dict(),
            embed=build_push_p0_embed(card_obj) if live else None,
            notif_channel="push_engine_p0_risk" if live else None,
            dedup_key=dedup_key,
            on_sent=None if dedup_key is None else self._mark_handed_off(dedup_key),
        )

    async def _deliver_action_card(
        self,
        tick: _Tick,
        action: push_state.ScheduledAction,
        *,
        label: str,
        kind: _ActionCardKind,
        event_kind: str,
        reason: str,
        dedup_key: str,
        done_status: str,
    ) -> bool:
        """送出後才改排程狀態；回傳 False 代表未確認送達、視窗內須重試。"""
        try:
            delivered = await self._was_delivered(dedup_key)
        except _LogUnavailable:
            return False  # 是否送過未知：本輪不出卡、狀態不動
        if not delivered:
            decision = await self._send_action_card(
                tick,
                action,
                card_obj=await self._action_card_for(tick, action, label),
                kind=kind,
                event_kind=event_kind,
                reason=reason,
                dedup_key=dedup_key,
            )
            if not await self._settle_p0_send(action.user_id, dedup_key, decision):
                return False
        await push_state.update_action_status(action.id, done_status)
        return True

    async def _action_card_for(
        self,
        tick: _Tick,
        action: push_state.ScheduledAction,
        label: str,
        *,
        overdue: bool = False,
    ) -> P0CardPayload:
        cc_flag: Optional[bool] = None
        if action.action_kind in _CC_ACTION_KINDS:
            cc_flag = await self._live_cc_flag(action.user_id, action.symbol)
        return self._action_card_payload(
            tick, action, label, cc_flag=cc_flag, overdue=overdue
        )

    @staticmethod
    def _action_card_payload(
        tick: _Tick,
        action: push_state.ScheduledAction,
        label: str,
        *,
        cc_flag: Optional[bool] = None,
        overdue: bool = False,
    ) -> P0CardPayload:
        """全數出清類動作依 `cc_flag`（登記現況；None 走條件句）重組備兌提醒。"""
        stored = action.reason
        cc_lines: tuple[str, ...] = ()
        if action.action_kind in _CC_ACTION_KINDS:
            stored = strip_cc_reason(stored)
            cc_lines = tier2_cc_lines(cc_flag)
        reasons = [
            *(
                (f"逾期未處理：原訂 {action.execute_trade_date} 首輪窗執行",)
                if overdue
                else ()
            ),
            *cc_lines,
            f"排程動作 {action.action_kind}（建立於 {action.created_trade_date}）",
        ]
        if stored:
            reasons.append(stored)
        decision = ExitDecision(
            symbol=action.symbol,
            action=f"{action.action_kind}｜{label}",
            priority="P0",
            should_act=True,
            reasons=tuple(reasons),
            notes=() if overdue else (_REMINDER_DEADLINE_NOTE,),
        )
        return build_p0_card(decision, tick.now_et)

    @classmethod
    def _action_card(
        cls, tick: _Tick, action: push_state.ScheduledAction, label: str
    ) -> dict[str, Any]:
        return cls._action_card_payload(tick, action, label).to_dict()

    # ── 第 4 項：10:00 執行 ─────────────────────────────────────────────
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
        overdue, overdue_ok = await self._overdue_exit_actions(tick)
        failures = 0 if overdue_ok else 1
        actions = [*actions, *overdue]
        enabled_uids = set(
            await filter_scanner_users([a.user_id for a in actions], "push_engine")
        )
        skipped_disabled = False
        for action in actions:
            if action.user_id not in enabled_uids:
                skipped_disabled = True
                continue
            try:
                if not await self._execute_action(tick, action):
                    failures += 1
            except Exception:
                failures += 1
                logger.exception(f"[PushEngineDryRun] 排程動作 {action.id} 執行失敗")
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
    ) -> bool:
        """執行一筆排程動作；回傳 False 代表尚未處理完成、須重試。

        單次讀不到持股不取消：須在不同輪次連續 `ABSENT_SYNCS_TO_CLOSE` 次確認。
        """
        if action.action_kind == push_state.ACTION_LONG_CALL_CLOSE:
            return await self._long_call.deliver_action(tick, action, "EXECUTE")
        if action.action_kind in _HOLDING_CHECKED_KINDS:
            held = await self._still_held(action.user_id, action.symbol)
            if held is None:
                # 持倉未知：不動排程狀態，留待下一個 tick（寬限內）重試
                self._absent_holding.pop(action.id, None)
                raise RuntimeError(f"無法確認 {action.symbol} 是否仍持有")
            if held is True:
                self._absent_holding.pop(action.id, None)
            else:
                count, counted_at = self._absent_holding.get(action.id, (0, None))
                if counted_at != tick.now_et:
                    count += 1
                    self._absent_holding[action.id] = (count, tick.now_et)
                if count < ABSENT_SYNCS_TO_CLOSE:
                    return False
                self._absent_holding.pop(action.id, None)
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
                return True
        if action.action_kind in _RETRIED_EXIT_KINDS:
            return await self._deliver_exit_close(tick, action)
        reason = f"排程動作 {action.action_kind} 執行"
        if action.action_kind != push_state.ACTION_MINUS3X_LIQUIDATE:
            return await self._deliver_action_card(
                tick,
                action,
                label="排程執行",
                kind="SCHEDULED_EXECUTION",
                event_kind=EVENT_EXECUTION,
                reason=reason,
                dedup_key=f"push_live_action_execution_{action.user_id}_{action.id}_{tick.date_text}",
                done_status=push_state.ACTION_STATUS_EXECUTED,
            )
        updated = await push_state.update_action_status(
            action.id, push_state.ACTION_STATUS_EXECUTED
        )
        if updated > 0:
            await self._send_action_card(
                tick,
                action,
                card_obj=await self._action_card_for(tick, action, "排程執行"),
                kind="SCHEDULED_EXECUTION",
                event_kind=EVENT_EXECUTION,
                reason=reason,
                dedup_key=None,
            )
        return True

    async def _overdue_exit_actions(
        self, tick: _Tick
    ) -> tuple[list[push_state.ScheduledAction], bool]:
        """執行日已過仍未結案、本輪執行窗須續辦的 CH4 時間停損／破底出場排程。

        超過 `OVERDUE_LOOKBACK_DAYS` 個日曆日者，以及同使用者同標的（兩種類合併看）已有
        較新排程或同日以後已執行者，不推播直接取消（避免永久擋下升級，也避免重複出場卡）。
        第二個回傳值 False 代表讀取或取消失敗，須重試。
        """

        def _read() -> list[push_state.ScheduledAction]:
            found: list[push_state.ScheduledAction] = []
            for kind in _RETRIED_EXIT_KINDS:
                found.extend(
                    push_state.get_open_actions_before(MODE, kind, tick.date_text)
                )
            return found

        def _read_recent() -> list[push_state.ScheduledAction]:
            found: list[push_state.ScheduledAction] = []
            for back in range(OVERDUE_LOOKBACK_DAYS + 1):
                day = (tick.trade_date - timedelta(days=back)).isoformat()
                found.extend(
                    push_state.get_actions_for_date(
                        MODE,
                        day,
                        (
                            push_state.ACTION_STATUS_PENDING,
                            push_state.ACTION_STATUS_REMINDED,
                            push_state.ACTION_STATUS_EXECUTED,
                        ),
                    )
                )
            return found

        try:
            past = await asyncio.to_thread(_read)
            recent = await asyncio.to_thread(_read_recent)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取逾期出場排程失敗: {exc}")
            return [], False

        def _rank(action: push_state.ScheduledAction) -> tuple[str, bool, int]:
            # 同一執行日以已執行者為最新：兄弟列不得再出第二張全數出清卡
            done = action.status == push_state.ACTION_STATUS_EXECUTED
            return (action.execute_trade_date, done, action.id)

        newest: dict[tuple[int, str], tuple[str, bool, int]] = {}
        for action in (*past, *recent):
            if action.action_kind in _RETRIED_EXIT_KINDS:
                key = (action.user_id, action.symbol.upper())
                newest[key] = max(_rank(action), newest.get(key, _rank(action)))
        cutoff = (tick.trade_date - timedelta(days=OVERDUE_LOOKBACK_DAYS)).isoformat()
        result: list[push_state.ScheduledAction] = []
        ok = True
        for action in past:
            if action.execute_trade_date < cutoff:
                reason = f"逾期超過 {OVERDUE_LOOKBACK_DAYS} 個日曆日"
            elif _rank(action) < newest[(action.user_id, action.symbol.upper())]:
                reason = "已由較新的出場排程取代"
            else:
                result.append(action)
                continue
            try:
                await self._cancel_exit_action(tick, action, reason)
            except Exception:
                ok = False
                logger.exception(
                    f"[PushEngineDryRun] 取消逾期排程 {action.id} 失敗，下一輪重試"
                )
        return result, ok

    async def _cancel_exit_action(
        self, tick: _Tick, action: push_state.ScheduledAction, reason: str
    ) -> None:
        """取消排程並寫稽核列（不推播）。"""
        # CANCELLED 後同鍵無法重排（UNIQUE 不含 status），視為已處理
        await push_state.update_action_status(
            action.id, push_state.ACTION_STATUS_CANCELLED
        )
        await self._record(
            tick,
            user_id=action.user_id,
            event_kind=EVENT_EXECUTION,
            verdict=VERDICT_INFO,
            reasons=(f"{action.symbol} {reason}，取消排程的清倉動作",),
            symbol=action.symbol,
            priority="P0",
        )

    async def _lot_acquired_date(self, user_id: int, symbol: str) -> Optional[date]:
        """目前持倉的建倉日（缺 `acquired_at` 用列建立時間）；讀不到回 None。"""
        try:
            rows = await asyncio.to_thread(_read_holdings_strict, user_id)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取使用者 {user_id} 持倉失敗: {exc}")
            return None
        for row in rows:
            if str(row.get("symbol") or "").upper() == symbol.upper():
                return _parse_acquired_date(
                    row.get("acquired_at")
                ) or _parse_acquired_date(row.get("created_at"))
        return None

    async def _deliver_exit_close(
        self, tick: _Tick, action: push_state.ScheduledAction
    ) -> bool:
        """CH4 時間停損／破底出場的執行卡；只有確認送達才記 `EXECUTED`。

        執行日已過者為逾期補發：須仍是原批次持倉。去重鍵固定用原執行日，跨日不重送。
        """
        late = action.execute_trade_date < tick.date_text
        key = (
            f"push_live_action_execution_{action.user_id}_{action.id}_"
            f"{action.execute_trade_date}"
        )
        try:
            delivered = await self._was_delivered(key)
        except _LogUnavailable:
            return False
        if not delivered:
            if late:
                acquired = await self._lot_acquired_date(action.user_id, action.symbol)
                if acquired is None:
                    return False  # 無法確認批次：不送、不取消
                if acquired.isoformat() > action.created_trade_date:
                    await self._cancel_exit_action(
                        tick, action, "已非排程當時的持倉批次"
                    )
                    return True
                # 先記下「今日有逾期出場卡」供 CC 賣出排除；寫不進去本輪不送
                marker = late_exit_marker_key(
                    action.user_id, action.symbol, tick.date_text
                )
                if not await save_kv_cache(marker, True):
                    return False
            decision = await self._send_action_card(
                tick,
                action,
                card_obj=await self._action_card_for(
                    tick, action, "逾期補發" if late else "排程執行", overdue=late
                ),
                kind="SCHEDULED_EXECUTION",
                event_kind=EVENT_EXECUTION,
                reason=f"排程動作 {action.action_kind} 執行",
                dedup_key=key,
            )
            if not await self._settle_p0_send(action.user_id, key, decision):
                return False
            # 頻道關閉或被防火牆擋下時 `_settle_p0_send` 亦回 True：仍須確認送達
            try:
                if not await self._was_delivered(key):
                    return False
            except _LogUnavailable:
                return False
        await push_state.update_action_status(
            action.id, push_state.ACTION_STATUS_EXECUTED
        )
        return True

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
        note_decision: Optional[RegimeDecision] = None,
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
        if already or dedup_key in self._handed_off:
            try:
                delivered = await self._was_delivered(dedup_key)
            except _LogUnavailable:
                return "LOG_UNAVAILABLE"
            if delivered:
                self._ch4_exit_seen[seen_key] = True
                return "ALREADY_EMITTED"
        # 保本鎖不是賣股指示，不加備兌提醒
        if decision.action != CH4_ACTION_BREAKEVEN_LOCK:
            decision = await self._with_cc_line(user_id, symbol, decision)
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
        gate = await self._gate_and_record(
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
            on_sent=self._mark_handed_off(dedup_key),
            note_decision=note_decision,
        )
        if not await self._settle_p0_send(user_id, dedup_key, gate):
            return "NOT_DELIVERED"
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
            # NOT_DELIVERED 不需另外處理：未設已送記號，下一個盤中 tick 即重送
            await self._emit_ch4_p0_once(
                tick,
                user_id,
                symbol,
                liq_decision,
                guard_profile=guard,
                note_decision=(
                    regime_decision if regime_decision.regime == "C" else None
                ),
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

        def _lock(wall: Optional[float]) -> ExitDecision:
            return evaluate_ch4_breakeven_lock(
                symbol,
                entry_price,
                spot,
                meta.stop_price,
                wall,
                profile=profile,
                trigger_gain_pct=ch4_breakeven_trigger_pct(ch4_pos.ch4_path, profile),
                initial_stop_price=initial_stop,
                atr_1d=atr_1d,
            )

        be_decision = _lock(first_call_wall)
        # DTE>=5 第一道牆（進場價上方）：僅在「觸牆即會上移」時載入，且只在比現行牆位
        # 更近時採用；缺值沿用現行牆位，保護只增不減
        if (
            not be_decision.should_act
            and spot is not None
            and entry_price is not None
            and spot > entry_price
            and _lock(spot).should_act
        ):
            entry_wall = await load_entry_call_wall(
                symbol, entry_price, tick.trade_date
            )
            wall = entry_wall.call_wall
            if wall is not None and (first_call_wall is None or wall < first_call_wall):
                be_decision = _lock(wall)
                be_decision = replace(
                    be_decision,
                    notes=(
                        *be_decision.notes,
                        f"第一 CallWall 基準：{entry_wall.basis}",
                    ),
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
                            if outcome in ("LOG_UNAVAILABLE", "NOT_DELIVERED"):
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
            # 停損複查先行：不受後續節點例外影響
            await self._gap_stop.run_verify(tick)
            await self._minus3x_node(tick, NODE_VERIFY)
            await self._ch4_verify_node(tick)
            await self._pos_verify_node(tick)
            await self._sto_post_close_node(tick)
            await self._long_call.run_verify(tick)
            # 排在所有出場檢核之後
            await self._profit_space.run(tick)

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
        note_decision: Optional[RegimeDecision] = None,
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
        if already or dedup_key in self._handed_off:
            try:
                delivered = await self._was_delivered(dedup_key)
            except _LogUnavailable:
                return "LOG_UNAVAILABLE"
            if delivered:
                self._pos_exit_seen[seen_key] = True
                return "ALREADY_EMITTED"
        decision = await self._with_cc_line(user_id, symbol, decision)
        try:
            card_obj = build_p0_card(decision, tick.now_et)
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 追蹤持倉 P0 卡被拒絕 ({symbol}, {decision.action}): {exc}"
            )
            return "REFUSED"
        card["action"] = decision.action
        gate = await self._gate_and_record(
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
            on_sent=self._mark_handed_off(dedup_key),
            note_decision=note_decision,
        )
        if not await self._settle_p0_send(user_id, dedup_key, gate):
            return "NOT_DELIVERED"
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
                # NOT_DELIVERED 不需另外處理：體制仍為 C 時下一個盤中 tick 即重送
                await self._emit_pos_exit_p0_once(
                    tick,
                    user_id,
                    symbol,
                    pos.channel,
                    exit_dec,
                    dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_REGIME_C_{tick.date_text}",
                    note_decision=regime_decision,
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
                    if outcome in ("LOG_UNAVAILABLE", "NOT_DELIVERED"):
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
        # 啟用日須在任何提早返回之前寫入；失敗時本輪不評估 Tier 1、節點重試
        activated = await self._tier1_activation_date(tick)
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
        # Tier 1 EMA 檢核另列清單（含 CH4），不影響第 0 段／盤後破底迴圈
        tier1_positions: list[tuple[int, push_state.EnginePosition]] = []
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
                if pos.shares is not None and pos.shares == 0:
                    continue
                if pos.channel in tracked_channels:
                    user_positions.append((user_id, pos))
                if _ema_exit_action(pos) == TIER1_EMA21_EXIT_ACTION:
                    tier1_positions.append((user_id, pos))
        if not user_positions and not tier1_positions:
            if failures == 0 and activated is not None:
                self._mark_node(NODE_POS_VERIFY, tick)
            return

        gex_cache: dict[str, Any] = {}
        swing_cache: dict[str, Optional[float]] = {}
        holdings_cache: dict[int, dict[str, Any]] = {}
        retry_needed = activated is None
        # 供後段 EMA 檢核使用：開倉日與本輪盤後破底觸發的部位
        opened_raws: dict[tuple[int, str], Any] = {}
        breakdown_triggered: set[tuple[int, str]] = set()
        breakdown_failed: set[tuple[int, str]] = set()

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
                opened_raws[(user_id, symbol)] = opened_raw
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
                        if outcome in ("LOG_UNAVAILABLE", "NOT_DELIVERED"):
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
                        breakdown_triggered.add((user_id, symbol))
                        extra_reasons: tuple[str, ...] = ()
                        if bd_dec.schedule_next_day:
                            # 排程列的內容須含備兌提醒
                            bd_dec = await self._with_cc_line(user_id, symbol, bd_dec)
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
                            # 列已存在（前一輪寫入）仍要往下送：是否送過由去重鍵判定
                            if not scheduled and await self._ensure_cc_reason(
                                user_id, symbol, next_date
                            ):
                                retry_needed = True
                            extra_reasons = (f"排程於 {next_date.isoformat()} 砍倉",)
                        # 同日 21 EMA 全數出清卡已送達時，不再送第二張全出 P0
                        ema_action = _ema_exit_action(pos)
                        if ema_action is not None:
                            try:
                                ema_sent = await self._was_delivered(
                                    f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{ema_action}_{tick.date_text}"
                                )
                            except _LogUnavailable:
                                retry_needed = True
                                continue
                            if ema_sent:
                                continue
                        outcome = await self._emit_pos_exit_p0_once(
                            tick,
                            user_id,
                            symbol,
                            pos.channel,
                            bd_dec,
                            dedup_key=f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{bd_dec.action}_{tick.date_text}",
                            extra_reasons=extra_reasons,
                        )
                        if outcome in ("LOG_UNAVAILABLE", "NOT_DELIVERED"):
                            retry_needed = True
            except Exception:
                failures += 1
                breakdown_failed.add((user_id, symbol))
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {symbol} 盤後持倉檢核失敗"
                )
        # 另起一輪：上面破底分支的 continue 不得讓 EMA 出場被略過
        for user_id, pos in user_positions:
            if _ema_exit_action(pos) != TIER2_EMA21_EXIT_ACTION:
                continue
            key = (user_id, pos.symbol.upper())
            try:
                if await self._evaluate_tier2_ema_post_close(
                    tick,
                    user_id,
                    pos,
                    opened_date=_parse_acquired_date(
                        opened_raws.get(key, pos.opened_trade_date)
                    ),
                    next_date=next_date,
                    breakdown_triggered=key in breakdown_triggered,
                ):
                    retry_needed = True
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {key[1]} Tier 2 EMA 出場檢核失敗"
                )
        if activated is not None:
            for user_id, pos in tier1_positions:
                key = (user_id, pos.symbol.upper())
                try:
                    opened_raw = opened_raws.get(key, pos.opened_trade_date)
                    if opened_raw is None and key not in opened_raws:
                        # 讀取失敗往外拋：開倉日未確認前不評估
                        rows = await asyncio.to_thread(get_user_holdings, user_id)
                        for row in rows:
                            if str(row.get("symbol") or "").upper() == key[1]:
                                opened_raw = row.get("acquired_at")
                                break
                    if await self._evaluate_tier1_ema_post_close(
                        tick,
                        user_id,
                        pos,
                        activated_date=activated,
                        opened_date=_parse_acquired_date(opened_raw),
                        next_date=next_date,
                        breakdown_triggered=key in breakdown_triggered,
                    ):
                        retry_needed = True
                except Exception:
                    failures += 1
                    logger.exception(
                        f"[PushEngineDryRun] 使用者 {user_id} {key[1]} Tier 1 EMA 出場檢核失敗"
                    )
        # 盤後破底觸發（即使卡片未能送出）或檢核失敗者，覆寫上面的 EMA 結論
        for user_id, symbol in breakdown_triggered:
            self._tier1_ema_clear[(tick.date_text, user_id, symbol)] = False
            self._exit_decided[(tick.date_text, user_id, symbol)] = True
        for user_id, symbol in breakdown_failed:
            self._tier1_ema_clear[(tick.date_text, user_id, symbol)] = None
        if failures == 0 and not retry_needed:
            self._mark_node(NODE_POS_VERIFY, tick)

    # ── Tier 2 日線 8／21 EMA 出場 ──────────────────────────────────────
    async def _ensure_cc_reason(
        self, user_id: int, symbol: str, next_date: date
    ) -> bool:
        """次日清倉排程列補上備兌提醒（先寫入的列可能沒有）；回傳 True 代表須重試。"""
        flag = await self._live_cc_flag(user_id, symbol)
        if flag is False:
            return False
        try:
            actions = await asyncio.to_thread(
                push_state.get_actions_for_date, MODE, next_date.isoformat()
            )
            for action in actions:
                if (
                    action.user_id != user_id
                    or action.symbol.upper() != symbol
                    or action.action_kind not in _CC_ACTION_KINDS
                ):
                    continue
                reason = append_tier2_cc_reason(action.reason, flag)
                if reason is None:
                    continue
                if await push_state.update_action_reason(action.id, reason) <= 0:
                    return True
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} {symbol} 排程列補備兌提醒失敗: {exc}"
            )
            return True
        return False

    async def _evaluate_tier2_ema_post_close(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        *,
        opened_date: Optional[date],
        next_date: date,
        breakdown_triggered: bool,
    ) -> bool:
        """單一 Tier 2 部位的盤後 EMA 檢核；回傳 True 代表本節點須在視窗內重試。

        盤後破底 P0 僅在「確認送達」後才取代 21 EMA 出場；觀察卡則在破底觸發時不出。
        """
        symbol = pos.symbol.upper()
        breakdown_delivered = False
        try:
            breakdown_delivered = await self._was_delivered(
                f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_BREAKDOWN_EXECUTE_{tick.date_text}"
            )
        except _LogUnavailable:
            pass  # 是否送達未知：不得因此略過出場
        retry = False
        if breakdown_triggered or breakdown_delivered:
            retry = await self._ensure_cc_reason(user_id, symbol, next_date)
        if breakdown_delivered:
            return retry

        closes, dates, lows = await self._load_ema_series(tick, symbol)
        result = evaluate_tier2_ema_exit(
            closes,
            ema_series(closes, 8),
            ema_series(closes, 21),
            dates,
            lows,
            opened_date,
            pos.stop_price,
            pos.shares,
        )

        if result.kind is Tier2EmaKind.DATA_GAP:
            await self._handle_ema_data_gap(
                tick, user_id, pos, TIER2_EMA21_EXIT_ACTION, "Tier 2"
            )
            return True
        if result.kind is Tier2EmaKind.EXIT_21:
            retry_exit = await self._emit_tier2_ema21_exit(
                tick,
                user_id,
                pos,
                build_tier2_ema21_exit_decision(
                    symbol, result, await self._live_cc_flag(user_id, symbol)
                ),
                next_date,
            )
            # 排程列可能由破底或前一輪（旗標不同）先寫入
            retry_cc = await self._ensure_cc_reason(user_id, symbol, next_date)
            return retry_exit or retry_cc
        if result.kind is Tier2EmaKind.NONE or breakdown_triggered:
            return retry
        if result.kind is Tier2EmaKind.LOG_8:
            logger.info(
                f"[PushEngineDryRun] 使用者 {user_id} {symbol} 連續 {result.streak} 日低於 8 EMA（僅記錄）"
            )
            return False

        # WATCH_8／ACT_8：以持久去重鍵確認送達，未送達須重試
        dedup_key = f"push_live_tier2_ema8_{user_id}_{symbol}_{tick.date_text}"
        if await self._log_rows(tick) is None:
            return True
        try:
            if await self._was_delivered(dedup_key):
                return False
        except _LogUnavailable:
            return True
        is_act = result.kind is Tier2EmaKind.ACT_8
        await self._send_ema_p2_card(
            tick,
            user_id,
            pos,
            title=f"[盤後掃描] Tier 2 8 EMA {'處置' if is_act else '觀察'}｜{symbol}",
            lines=tier2_ema8_card_lines(
                result, await self._live_cc_flag(user_id, symbol)
            ),
            action=TIER2_EMA8_ACT_ACTION if is_act else TIER2_EMA8_WATCH_ACTION,
            event_kind=EVENT_TIER2_EMA8,
            dedup_key=dedup_key,
        )
        try:
            return not await self._was_delivered(dedup_key)
        except _LogUnavailable:
            return True

    async def _load_ema_series(
        self, tick: _Tick, symbol: str
    ) -> tuple[list[float], list[date], list[Optional[float]]]:
        """含本日的日線收盤、日期、低點；缺日線、缺現價或舊報價回空序列。"""
        bars = await load_tier2_daily_bars(symbol, tick.trade_date)
        close_price = await self._last_price(tick, symbol)
        quote_date = tick.quote_dates.get(symbol)
        if quote_date is not None and quote_date != tick.trade_date:
            logger.warning(
                f"[PushEngineDryRun] {symbol} 報價日期 {quote_date} 非本交易日，EMA 檢核視為缺值"
            )
            close_price = None
        if bars is None or close_price is None:
            return [], [], []
        return (
            [*bars.closes, close_price],
            [*bars.dates, tick.trade_date],
            [*bars.lows, tick.day_lows.get(symbol)],
        )

    async def _send_ema_p2_card(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        *,
        title: str,
        lines: tuple[str, ...],
        action: str,
        event_kind: str,
        dedup_key: str,
    ) -> GateDecision:
        symbol = pos.symbol.upper()
        card_obj = build_schedule_card(title, lines, tick.now_et)
        card = card_obj.to_dict()
        card["action"] = action
        return await self._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P2",
                kind="SCHEDULED_EXECUTION",
                symbol=symbol,
                channel=pos.channel,
            ),
            event_kind=event_kind,
            reasons=lines,
            payload=card,
            channel=pos.channel,
            embed=build_push_schedule_embed(card_obj),
            notif_channel="push_engine_p2_watch",
            dedup_key=dedup_key,
            on_sent=self._mark_handed_off(dedup_key),
        )

    async def _handle_ema_data_gap(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        action: str,
        tier_label: str,
    ) -> None:
        """記錄資料缺漏；視窗最後一輪仍缺資料時，每人每標的每日提醒一次。"""
        symbol = pos.symbol.upper()
        logger.warning(
            f"[PushEngineDryRun] 使用者 {user_id} {symbol} {tier_label} EMA 出場檢核缺日線或收盤價，稍後重試"
        )
        await self._record_data_gap(
            tick,
            NODE_POS_VERIFY,
            user_id,
            symbol,
            ExitDecision(
                symbol=symbol,
                action=action,
                priority="NONE",
                should_act=False,
                reasons=(),
                notes=(
                    f"{symbol} {tier_label} 日線／收盤價資料無效，無法評估 EMA 出場",
                ),
            ),
        )
        window = _window(
            tick.trade_date,
            post_close_scan_time(tick.session.session_close_et),
            VERIFY_WINDOW,
        )
        if tick.now_et + timedelta(minutes=5) < window[1]:
            return  # 視窗內還有下一輪
        dedup_key = f"push_live_ema_data_gap_{user_id}_{symbol}_{tick.date_text}"
        try:
            if await self._was_delivered(dedup_key):
                return
        except _LogUnavailable:
            return
        await self._send_ema_p2_card(
            tick,
            user_id,
            pos,
            title=f"[盤後掃描] 8/21 EMA 資料缺漏｜{symbol}",
            lines=ema_data_gap_card_lines(),
            action="EMA_DATA_GAP",
            event_kind=EVENT_EMA_DATA_GAP_NOTICE,
            dedup_key=dedup_key,
        )

    # ── Tier 1 日線 8／21 EMA 出場 ──────────────────────────────────────
    async def _tier1_activation_date(self, tick: _Tick) -> Optional[date]:
        """寫入（首次為準）並讀回 Tier 1 EMA 出場啟用日；任一步失敗回 None。"""
        try:
            await push_state.record_rule_activation(
                MODE, push_state.RULE_TIER1_EMA_EXIT, tick.date_text
            )
            raw = await asyncio.to_thread(
                push_state.get_rule_activation, MODE, push_state.RULE_TIER1_EMA_EXIT
            )
            if raw is None:
                raise ValueError("啟用日寫入後讀不到")
            return date.fromisoformat(raw)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] Tier 1 EMA 出場啟用日寫入或讀取失敗，本輪不評估: {exc}"
            )
            return None

    async def _buy_and_hold_flag(self, user_id: int, symbol: str) -> Optional[bool]:
        """登記持股的長期持有標記；讀取失敗或查無該持股回 None（未知）。"""
        try:
            rows = await asyncio.to_thread(get_holding_slot_rows_strict, user_id)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 讀取使用者 {user_id} 長期持有標記失敗: {exc}"
            )
            return None
        flags = [r.buy_and_hold for r in rows if r.symbol == symbol]
        if not flags:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 登記持股查無 {symbol}，長期持有標記未知"
            )
            return None
        return any(flags)

    async def _ch4_time_stop_state(
        self, tick: _Tick, user_id: int, symbol: str, next_date: date
    ) -> tuple[bool, bool]:
        """(次一交易日是否已排 CH4 時間停損, 其 P0 今日是否已送達)；排程讀取失敗往外拋。"""
        actions = await asyncio.to_thread(
            push_state.get_actions_for_date,
            MODE,
            next_date.isoformat(),
            (
                push_state.ACTION_STATUS_PENDING,
                push_state.ACTION_STATUS_REMINDED,
                push_state.ACTION_STATUS_EXECUTED,
            ),
        )
        scheduled = any(
            a.user_id == user_id
            and a.symbol.upper() == symbol
            and a.action_kind == push_state.ACTION_CH4_TIME_STOP
            for a in actions
        )
        if not scheduled:
            return False, False
        try:
            delivered = await self._was_delivered(
                f"push_live_ch4_timestop_{user_id}_{symbol}_{tick.date_text}"
            )
        except _LogUnavailable:
            delivered = False  # 是否送達未知：不得因此略過出場
        return True, delivered

    async def _sell_card_logged(self, tick: _Tick, user_id: int, symbol: str) -> bool:
        """本日是否已放行此標的的出場卡（保本鎖不是賣出指示）。

        日誌不可讀回 False：提醒與 8 EMA 卡送出前各自要求日誌可讀。
        """
        rows = await self._log_rows(tick)
        return any(
            row.get("event_kind") == EVENT_EXIT
            and row.get("verdict") == VERDICT_WOULD_PUSH
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            and not (
                isinstance(row.get("payload"), dict)
                and row["payload"].get("action") == CH4_ACTION_BREAKEVEN_LOCK
            )
            for row in rows or []
        )

    async def _evaluate_tier1_ema_post_close(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        *,
        activated_date: date,
        opened_date: Optional[date],
        next_date: date,
        breakdown_triggered: bool,
    ) -> bool:
        """單一 Tier 1 部位的盤後 EMA 檢核；回傳 True 代表本節點須在視窗內重試。

        全數出清只適用於跌破段起始日不早於啟用日與開倉日、且非長期持有的部位；
        其餘跌破 21 EMA 者每段提醒一次。因跌破段本身而豁免時另落庫確認日，之後的歷史
        日線修正不解除豁免。
        """
        symbol = pos.symbol.upper()
        check_key = (tick.date_text, user_id, symbol)
        breakdown_delivered = False
        try:
            breakdown_delivered = await self._was_delivered(
                f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_BREAKDOWN_EXECUTE_{tick.date_text}"
            )
        except _LogUnavailable:
            pass  # 是否送達未知：不得因此略過出場
        retry = False
        if breakdown_triggered or breakdown_delivered:
            retry = await self._ensure_cc_reason(user_id, symbol, next_date)
        if breakdown_delivered:
            self._tier1_ema_clear[check_key] = False
            self._exit_decided[check_key] = True
            return retry
        time_stop_scheduled = False
        if pos.channel == push_state.CHANNEL_CH4:
            time_stop_scheduled, time_stop_sent = await self._ch4_time_stop_state(
                tick, user_id, symbol, next_date
            )
            if time_stop_sent:
                self._tier1_ema_clear[check_key] = False
                self._exit_decided[check_key] = True
                return await self._ensure_cc_reason(user_id, symbol, next_date)

        closes, dates, lows = await self._load_ema_series(tick, symbol)
        ema_21 = ema_series(closes, 21)
        since = (
            activated_date if opened_date is None else max(activated_date, opened_date)
        )
        result = evaluate_tier2_ema_exit(
            closes,
            ema_series(closes, 8),
            ema_21,
            dates,
            lows,
            since,
            pos.stop_price,
            pos.shares,
        )
        if result.kind is Tier2EmaKind.DATA_GAP:
            await self._handle_ema_data_gap(
                tick, user_id, pos, TIER1_EMA21_EXIT_ACTION, "Tier 1"
            )
            return True
        # 已有賣出指示（破底、時間停損或本日其他出場卡）時不再出提醒／8 EMA 卡
        sell_pending = (
            breakdown_triggered
            or time_stop_scheduled
            or await self._sell_card_logged(tick, user_id, symbol)
        )

        if result.kind is Tier2EmaKind.EXIT_21:
            buy_and_hold = await self._buy_and_hold_flag(user_id, symbol)
            if buy_and_hold is None:
                return True
            streak_start = below_ema21_streak_start(closes, ema_21, dates)
            stretch_reasons = tier1_ema21_hold_reasons(
                streak_start, activated_date, opened_date, False
            )
            carried = tier1_ema21_carried_reasons(
                below_ema21_last_ok(dates, streak_start), pos.ema21_exempt_through
            )
            hold_reasons = tier1_ema21_hold_reasons(
                streak_start, activated_date, opened_date, buy_and_hold
            )
            if not stretch_reasons:
                hold_reasons = (*hold_reasons, *carried)
            self._tier1_ema_clear[check_key] = bool(hold_reasons)
            if not hold_reasons:
                self._exit_decided[check_key] = True
                retry_exit = await self._emit_tier2_ema21_exit(
                    tick,
                    user_id,
                    pos,
                    build_tier1_ema21_exit_decision(
                        symbol, result, await self._live_cc_flag(user_id, symbol)
                    ),
                    next_date,
                    schedule=not time_stop_scheduled,
                )
                retry_cc = await self._ensure_cc_reason(user_id, symbol, next_date)
                return retry_exit or retry_cc
            # 豁免確認日與提醒是否送達、賣出指示是否並存無關，須最先落庫
            if stretch_reasons or carried:
                try:
                    await push_state.set_ema21_exempt_through(
                        user_id, MODE, symbol, tick.date_text
                    )
                except Exception as exc:
                    logger.warning(
                        f"[PushEngineDryRun] 使用者 {user_id} {symbol} 寫入 21 EMA 豁免確認日失敗: {exc}"
                    )
                    retry = True
            if sell_pending:
                return retry
            # 僅因延續豁免而不出清：先前已提醒過就不再送
            if (
                carried
                and not stretch_reasons
                and not buy_and_hold
                and pos.ema21_reminder_streak_start is not None
            ):
                return retry
            retry_reminder = await self._send_tier1_ema21_reminder(
                tick, user_id, pos, result, streak_start, hold_reasons
            )
            return retry or retry_reminder

        self._tier1_ema_clear[check_key] = result.kind is not Tier2EmaKind.ACT_8
        if result.kind is Tier2EmaKind.NONE or sell_pending:
            return retry
        if result.kind is Tier2EmaKind.LOG_8:
            logger.info(
                f"[PushEngineDryRun] 使用者 {user_id} {symbol} 連續 {result.streak} 日低於 8 EMA（僅記錄）"
            )
            return retry

        dedup_key = f"push_live_tier1_ema8_{user_id}_{symbol}_{tick.date_text}"
        if await self._log_rows(tick) is None:
            return True
        try:
            if await self._was_delivered(dedup_key):
                return retry
        except _LogUnavailable:
            return True
        buy_and_hold = await self._buy_and_hold_flag(user_id, symbol)
        if buy_and_hold is None:
            return True
        is_act = result.kind is Tier2EmaKind.ACT_8
        label = "處置" if is_act and not buy_and_hold else "觀察"
        await self._send_ema_p2_card(
            tick,
            user_id,
            pos,
            title=f"[盤後掃描] Tier 1 8 EMA {label}｜{symbol}",
            lines=tier1_ema8_card_lines(
                result,
                await self._live_cc_flag(user_id, symbol),
                buy_and_hold=buy_and_hold,
            ),
            action=TIER1_EMA8_ACT_ACTION if is_act else TIER1_EMA8_WATCH_ACTION,
            event_kind=EVENT_TIER1_EMA8,
            dedup_key=dedup_key,
        )
        try:
            return retry or not await self._was_delivered(dedup_key)
        except _LogUnavailable:
            return True

    async def _send_tier1_ema21_reminder(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        result: Tier2EmaResult,
        streak_start: Optional[date],
        hold_reasons: tuple[str, ...],
    ) -> bool:
        """同一跌破段只提醒一次（確認送達後落庫）；回傳 True 代表須重試。"""
        symbol = pos.symbol.upper()
        stretch = (streak_start or date.min).isoformat()
        if pos.ema21_reminder_streak_start == stretch:
            return False
        dedup_key = f"push_live_ema21_reminder_{user_id}_{symbol}_{tick.date_text}"
        try:
            delivered = await self._was_delivered(dedup_key)
        except _LogUnavailable:
            return True
        if not delivered:
            if await self._log_rows(tick) is None:
                return True
            gate = await self._send_ema_p2_card(
                tick,
                user_id,
                pos,
                title=f"[盤後掃描] Tier 1 21 EMA 提醒｜{symbol}",
                lines=tier1_ema21_reminder_lines(
                    result,
                    streak_start,
                    hold_reasons,
                    await self._live_cc_flag(user_id, symbol),
                ),
                action="TIER1_EMA21_REMINDER",
                event_kind=EVENT_EMA21_REMINDER,
                dedup_key=dedup_key,
            )
            if not await self._settle_send(
                user_id, dedup_key, gate, "push_engine_p2_watch", "P2"
            ):
                return True
            try:
                if not await self._was_delivered(dedup_key):
                    return False  # 頻道關閉：不落庫，下一個交易日再試
            except _LogUnavailable:
                return True
        await push_state.set_ema21_reminder(user_id, MODE, symbol, stretch)
        return False

    async def _emit_tier2_ema21_exit(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        decision: ExitDecision,
        next_date: date,
        *,
        schedule: bool = True,
    ) -> bool:
        """排程次日全數出清並發 P0；回傳 True 代表尚未確認送達、須重試。

        `schedule=False`：次日已有通道 4 時間停損排程，不再新增第二列。
        """
        symbol = pos.symbol.upper()
        try:
            build_p0_card(decision, tick.now_et)
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 21 EMA 出場卡被拒絕 ({symbol}, {decision.action}): {exc}"
            )
            return True
        if await self._log_rows(tick) is None:
            return True
        # 排程列已存在（前一輪已寫入或破底已排程）仍要發 P0：未送達不得沉默
        if schedule:
            await push_state.schedule_action(
                user_id,
                MODE,
                symbol,
                push_state.ACTION_BREAKDOWN_EXECUTE,
                "；".join(decision.reasons),
                tick.date_text,
                next_date.isoformat(),
            )
        dedup_key = f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{decision.action}_{tick.date_text}"
        outcome = await self._emit_pos_exit_p0_once(
            tick,
            user_id,
            symbol,
            pos.channel,
            decision,
            dedup_key=dedup_key,
            extra_reasons=(f"排程於 {next_date.isoformat()} 全數出清",),
        )
        if outcome in ("LOG_UNAVAILABLE", "NOT_DELIVERED"):
            return True
        try:
            if await self._was_delivered(dedup_key):
                return False
        except _LogUnavailable:
            pass
        # 走到這裡只剩頻道關閉：本規則沿用視窗內重試，重新開啟即補送
        seen_key = (
            f"{tick.date_text}:{user_id}:{symbol}:{pos.channel}:{decision.action}"
        )
        if seen_key in self._pos_exit_seen:
            del self._pos_exit_seen[seen_key]
        return True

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
        retry_needed = False
        for user_id in users:
            try:
                if await self._ch4_verify_user(tick, user_id, next_date):
                    retry_needed = True
            except Exception:
                failures += 1
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 通道 4 盤後 T+3 檢核失敗"
                )
        if failures == 0 and not retry_needed:
            self._mark_node(NODE_CH4_VERIFY, tick)

    async def _ch4_verify_user(
        self, tick: _Tick, user_id: int, next_date: date
    ) -> bool:
        """回傳 True 代表有時間停損卡未確認送達、節點須重試。"""
        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        failed: list[str] = []
        retry_needed = False
        for ch4_pos in _live_ch4_positions(positions):
            try:
                if await self._ch4_verify_position(tick, user_id, next_date, ch4_pos):
                    retry_needed = True
            except Exception:
                failed.append(ch4_pos.symbol)
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} {ch4_pos.symbol} 通道 4 T+3 檢核失敗"
                )
        if failed:
            # 全部持倉都評估過後再拋出，讓節點不被標記完成而於視窗內重試
            raise RuntimeError(f"通道 4 T+3 檢核失敗: {', '.join(failed)}")
        return retry_needed

    async def _ch4_verify_position(
        self,
        tick: _Tick,
        user_id: int,
        next_date: date,
        ch4_pos: push_state.EnginePosition,
    ) -> bool:
        """回傳 True 代表時間停損卡未確認送達、節點須重試。"""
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
            self._ch4_stop_clear[(tick.date_text, user_id, symbol)] = True
            return await self._evaluate_ch4_trailing_stop_post_close(
                tick,
                user_id,
                ch4_pos,
                breakeven_locked=breakeven_locked,
                current_stop_price=current_stop_price,
                profile=card_profile,
            )
        self._ch4_stop_clear[
            (tick.date_text, user_id, symbol)
        ] = not decision.should_act
        if decision.should_act:
            self._exit_decided[(tick.date_text, user_id, symbol)] = True
        if not decision.should_act:
            return False
        # 同日 Tier 1 21 EMA 全數出清卡已送達：不再送時間停損卡、不新增第二列排程
        try:
            if await self._was_delivered(
                f"push_live_pos_exit_{user_id}_{symbol}_VERIFY_{TIER1_EMA21_EXIT_ACTION}_{tick.date_text}"
            ):
                return await self._ensure_cc_reason(user_id, symbol, next_date)
        except _LogUnavailable:
            return True
        dedup_key = f"push_live_ch4_timestop_{user_id}_{symbol}_{tick.date_text}"
        try:
            if await self._was_delivered(dedup_key):
                # 卡已送過；排程列的備兌提醒若前一輪沒補成功，仍須重試
                return await self._ensure_cc_reason(user_id, symbol, next_date)
        except _LogUnavailable:
            return True
        decision = await self._with_cc_line(user_id, symbol, decision)
        try:
            card_obj = build_p0_card(decision, tick.now_et, profile=card_profile)
            card = card_obj.to_dict()
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] 通道 4 T+3 時間停損卡被拒絕 ({symbol}): {exc}"
            )
            return False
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
        # 列已存在（前一輪寫入）仍要往下送：是否送過已由去重鍵判定
        retry_cc = False
        if not scheduled:
            retry_cc = await self._ensure_cc_reason(user_id, symbol, next_date)
        gate = await self._gate_and_record(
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
            dedup_key=dedup_key,
            on_sent=self._mark_handed_off(dedup_key),
        )
        sent = await self._settle_p0_send(user_id, dedup_key, gate)
        return retry_cc or not sent

    async def _evaluate_ch4_trailing_stop_post_close(
        self,
        tick: _Tick,
        user_id: int,
        ch4_pos: push_state.EnginePosition,
        *,
        breakeven_locked: bool,
        current_stop_price: Optional[float],
        profile: RegimeRiskProfile,
    ) -> bool:
        """回傳 True 代表移動止盈卡未確認送達（或日誌不可用）、節點須重試。"""
        symbol = ch4_pos.symbol.upper()
        seen_key = f"{tick.date_text}:{user_id}:{symbol}"
        if self._ch4_trailing_seen.get(seen_key):
            return False
        rows = await self._log_rows(tick)
        if rows is None:
            return True
        dedup_key = f"push_live_ch4_trailing_{user_id}_{symbol}_{tick.date_text}"
        already = any(
            row.get("event_kind") == EVENT_CH4_TRAILING
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            for row in rows
        )
        if already or dedup_key in self._handed_off:
            # 讀取失敗往外拋：盤後節點不標記完成，視窗內重試
            if await self._was_delivered(dedup_key):
                self._ch4_trailing_seen[seen_key] = True
                return False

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
            # 先前出過卡但未送達：重試時資料暫缺不得讓節點結案
            return already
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
            return False
        card["action"] = CH4_ACTION_TRAILING_STOP
        card["suggested_stop_price"] = _json_safe(result.suggested_stop_price)
        card["sma_10"] = _json_safe(result.sma_10)
        card["session_vwap"] = _json_safe(result.session_vwap)
        gate = await self._gate_and_record(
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
            on_sent=self._mark_handed_off(dedup_key),
        )
        if not await self._settle_send(
            user_id, dedup_key, gate, "push_engine_p2_watch", "P2"
        ):
            return True
        self._ch4_trailing_seen[seen_key] = True
        return False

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

    # ── 核心輪動卡與 BOXX 歸集卡（實作在 push_engine_core_rotation）──────
    async def _phase_core_rotation(self, tick: _Tick) -> None:
        """先記錄盤中體制 C 日期，再派發當日唯一的輪動卡或歸集卡。"""
        # 兩種卡都只在正規盤內派發（10:00 執行視窗亦在盤中）
        if not self._in_regular_session(tick):
            return
        if tick.regime_decision is None:
            tick.regime_decision = await self._live_regime(tick)
        await self._record_intraday_c(tick)
        await self._core_rotation.run(
            tick,
            in_execution_window=_in_window(
                tick.now_et,
                _window(tick.trade_date, EXECUTION_ET, EXECUTION_WINDOW_END),
            ),
            in_regular_session=self._in_regular_session(tick),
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
                timeout=INTRADAY_C_WRITE_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 寫入盤中體制 C 日期失敗，下一輪重試: "
                f"{type(exc).__name__}"
            )
            return
        self._mark_node(NODE_REGIME_INTRADAY_C, tick)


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
