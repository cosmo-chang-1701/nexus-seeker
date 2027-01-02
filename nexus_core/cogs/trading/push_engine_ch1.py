"""推播引擎 v2.2：Tier 1／通道 4 盤中自選評估、OpEx 週末歸檔與下週重估。

由 `PushEngineDryRunCog` 建立並呼叫；即時私訊派發、日誌、冷卻與靜默防火牆
全部經由宿主 Cog 的 `_gate_and_record` 依 `/notif_settings` 頻道開關執行；
本模組自己的寫入只有 OpEx 重估清單與 STO 盤中初檢狀態
（Tier 1 評估的市場快照另會經 `calculate_skew` 寫入 Skew 歷史樣本）。

行為說明：
- CH1 只在正規交易時段內的確認期（11:30–15:20 ET）評估自選池；同一標的至少間隔
  15 分鐘（到期判斷容差 60 秒），每輪最多 12 檔，依字母序輪轉。
- 讀取失敗一律不當成空值：自選清單失敗中止本輪；引擎持倉、實際持股、財報日查詢
  失敗只寫 INFO、不出卡。
- 翻多前哨（現價在 Flip 下方不到 1.5% 且日線動能 > 20）的標的進當日記憶體池：不受 15 分鐘
  間隔限制、排在最前（每輪最多 3 檔，最久未評估者先）。確認期評估到現價站上 Flip 或
  資料齊全但不再符合條件即移出；60 分鐘（`PREFLIP_POOL_TTL`）未再命中或換日亦移出；
  資料缺漏者留池至 TTL 到期。
  Skew 每檔每 30 分鐘（`SKEW_REFRESH_INTERVAL`，與評估間隔脫鉤）至多即時計算一次（每次計算都寫入 `sentiment_history`），快速重估沿用
  同日上次完整評估的百分位與來源，無值即缺值。
- 本輪到期標的先全部載入快照，再依動態評分（含中價位加分）由高到低評估。
- Tier 1 槽位 = 曾對該使用者送出 T+1 P1 准入卡且目前仍持有的標的，另加本輪已放行
  的乾跑進場；任一讀取失敗或股數未知即阻擋。已知限制：T+1 推送紀錄與事件保留
  180 天，逾期後該部位不再佔槽。
- 已知缺口：UOA 掃單階梯、STO 上限、CallWall 向上重錨定沒有執行期來源，一律以缺值或
  False 交給評估器（fail-closed）。UOA 未接線前，第一段的
  實際判定不可能是 ENTRY 或 WATCH。Skew 百分位取自 `calculate_skew`（降級值視為缺值）。
- 影子評估：僅在實際判定為 VETOED 時，假設 UOA 掃單階梯通過再評估一次，結果只寫
  同一筆紀錄的 `diagnostics.shadow`；不出卡、不過靜默防火牆、不記為會推播、不改變
  實際判定。影子結果為釘住 WATCH 時寫入 OpEx 重估清單，因此歸檔與重估列標示為
  影子樣本。
- 日誌量：VETOED／BLOCKED 每標的 × 每使用者每次評估一筆（一般輪轉每 15 分鐘一次，前哨池
  標的最快每個 tick 一次）。`LOG_SCAN_LIMIT`（5000）只計控制面事件類別
  （`_CONTROL_EVENT_KINDS`），這些評估列不在其中，不會讓控制面讀取達到上限。
- OpEx：當週最後交易日收盤後 15 分歸檔；當週第一個交易日 10:00–15:20 ET 重估。
- 段位股數、槽位與卡片文字依該使用者當下生效的參數組（基準／擴張，
  由宿主 Cog 判定並於單輪內快取）；影子評估使用同一組。
- 進場卡籌資：BOXX 下限取自共用配置目標，依序動用現金、下限以上的 BOXX、未鎖定的
  SPY／QQQ；送卡前記同日資金帳本，未送達即撤銷。配置或籌資未知一律不出卡。
- 個股槽位：四個通道送進場卡前（記資金帳本之前）一律經 `check_stock_slot`（全帳戶 8 檔硬頂、
  長期持有標的不另開倉）；持倉讀取失敗即不出卡。出場卡不受此限。
- 主題／板塊額度：所有個股進場與加碼卡定股前經 `check_correlation_room`（每輪每使用者每標的
  查一次），送卡前不用快取再驗一次；查詢失敗、逾時或額度不足即不出卡。
- 體制 A→B 遲滯警戒態：不開 Tier 1 新倉、不做任何金字塔加碼。
- 浮盈加碼（第 2／3 段）：實際持股不為 0 時，僅引擎部位（有 Tier 1 首批進場卡）經
  `pyramid_gate.evaluate_add_on_gate` 放行後才評估；閘門輸入任一讀取失敗或逾時即拒絕。
  持股標的的非 ENTRY 結果只寫 INFO（不出 P2、不做影子評估、不評估通道 4）。送卡前再讀一次
  MDD（須為正常）與持股數（須與閘門一致）；停損不低於已登記停損且距進場價至少 1%。
- 任何浮盈加碼卡（含 Tier 1）：該標的有待執行的清倉排程（判定同 Tier 2 升級鎖）或排程讀取
  失敗、逾時即拒絕，閘門放行時與送卡前各判定一次。
- Tier 2 升級：Tier 2 持倉僅在其他加碼條件全部成立且通過 `check_tier2_upgrade` 時收到第 2 段
  加碼卡，送卡前再判定一次；卡片帳本列為 Tier 1，登記成交後由持倉同步把部位轉為 Tier 1。
- 保本停損提醒：加碼被拒但 `AddOnGate.breakeven_ready` 時出一張 P2 保護建議卡（每持倉每段一張，
  送達才記錄）；只需帳本、委託讀取成功與日線 ATR，不依賴 MDD 或 65m；任一讀取失敗即不出卡。
- 進場股數與停損：四個通道在原有檢核與原股數籌資都通過後，一律經 `_size_entry_card`
  （`entry_sizing.py` 三取小＋日線停損，第 0 段探針沿用自身停損）。股數不高於原通道股數、停損不低於
  原通道停損；任一輸入缺值即不出卡。卡片、籌資帳本、進場卡帳本與同輪預留共用同一組數值。
- Tier 2 進場卡（`push_engine_tier2.py`）：Tier 1／RS 龍頭零股／通道 4 對本輪全部標的評估完後，才以同一排序
  再跑一輪；非 Tier 1 的進場卡在標的已有待登記進場卡時一律不送。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import numbers
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any, TYPE_CHECKING, Optional

import market_time
from cogs.embed_builders.push_engine_embeds import (
    build_push_p1_embed,
    build_push_p2_embed,
)
from database import push_engine_state as push_state
from database.cache import get_kv_cache_fresh
from database.connection import get_read_connection
from database.holdings import get_holding_quantities_strict
from database.orders import get_all_active_orders, get_user_active_orders
from database.user_settings import get_formal_single_name_cap_strict
from database.wall_break import get_wall_break_event
from database.watchlist import get_all_watchlist
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
)
from market_analysis.uoa_telemetry import is_uoa_direction_flipped
from market_analysis.x_guards import UOA_MAX_AGE_SECONDS
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    StopOrderSummary,
    build_breakeven_reminder_card,
    build_p1_card,
    build_p2_card,
    build_preflip_watch_card,
    correlation_label,
    label_p1_buffer_note,
    label_p1_wall_basis,
    label_p2_wall_basis,
)
from market_analysis.push_engine.capital_guard import (
    ch1_limits,
    count_regime_a_slots,
    evaluate_regime_a_capital,
    is_mid_price,
)
from market_analysis.push_engine.ch1_mechanisms import (
    PinNoiseResult,
    classify_pin_noise,
    spot_geometry,
)
from market_analysis.push_engine.ch1_scoring import (
    Ch1Score,
    Ch1ScoreInputs,
    rank_ch1_candidates,
)
from market_analysis.push_engine.channel1_right_side import (
    CH1_MIN_RR,
    CH1_RISK_ATR15_MULT,
    CH1_RISK_MAX_PCT,
    CH1_RISK_MIN_PCT,
    CH1_WALL_MIN_ROOM_PCT,
    Ch1Inputs,
    ch1_needs_room_wall,
    evaluate_channel1,
)
from market_analysis.push_engine.channel2_stage0 import (
    Ch2Inputs,
    evaluate_channel2,
)
from market_analysis.push_engine.channel3_rs_leader import (
    Ch3Inputs,
    evaluate_channel3,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    CatalystEvidence,
    Ch4Evaluation,
    Ch4Inputs,
    Ch4PathCInputs,
    CH4_PATH_C_MIN_PRICE,
    evaluate_channel4,
    ch4_needs_room_wall,
    ch4_path_c_needs_room_wall,
    evaluate_channel4_path_c,
)
from market_analysis.push_engine.clock import (
    CONFIRMATION_WINDOW_ET,
    EXECUTION_ET,
    TAIL_WINDOW_ET,
    format_utc8,
    is_within,
    post_close_scan_time,
    to_et,
)
from market_analysis.push_engine.common import (
    GEX_MAX_AGE_MINUTES,
    DataQuality,
    EntryEvaluation,
    max_loss_pct_of_nav,
    risk_reward_ratio,
)
from market_analysis.push_engine.correlation_caps import (
    CorrelationRoom,
    blocked_room,
)
from market_analysis.push_engine.entry_sizing import (
    EntrySizingInputs,
    SizedEntry,
    SizingLimits,
    compute_daily_stop,
    resolve_sizing_limits,
    size_entry,
)
from market_analysis.hy_oas_throttle import (
    TIER_NORMAL,
    HyOasState,
    resolve_throttle_caps,
    effective_throttle_tier,
)
from market_analysis.mdd_guard import (
    STATE_NORMAL,
    STATE_RED,
    STATE_YELLOW,
    trading_days_between,
)
from market_analysis.regime_allocation import EntryFundingPlan
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.push_engine.pyramid_gate import (
    ADD_ON_CHANNEL,
    ADD_ON_STAGES,
    BREAKEVEN_STOP_MULTIPLIER,
    MIN_STOP_DISTANCE_PCT,
    WALL_TOLERANCE,
    AddOnCard,
    AddOnInputs,
    breakeven_stop_price,
    evaluate_add_on_gate,
    is_max_positive_support,
    resolve_original_wall,
)
from market_analysis.push_engine.entry_geometry import (
    ch4_momentum_paths,
    pre_flip_watch,
)
from market_analysis.push_engine.position_tiers import PositionTier
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    CashScenario,
    GateDecision,
    SignalRequest,
    classify_cash_scenario,
)
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
)
from services import mdd_guard_service
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.bounded_cache import BoundedCache
from services.dte5_wall_service import EntryWall, load_entry_call_wall
from services.entry_sizing_service import load_entry_sizing_inputs
from services.core_rotation_service import (
    RotationMarketContext,
    UserAllocation,
    fund_entry,
    load_rotation_market_context,
    resolve_user_allocation,
)
from services.core_rotation_target_tracker import (
    record_funding_instruction,
    record_target_key,
    release_funding_instruction,
)
from services.intraday_scanner_gate import filter_scanner_users
from services.option_liquidity import load_option_liquidity
from services.push_engine_ch1_inputs import (
    Ch1MarketSnapshot,
    _retest_dates,
    load_ch1_market_snapshot,
    load_low_20d,
)
from services.push_engine_ch4_pathc_inputs import load_path_c_market_data
from services.push_engine_position_sync import (
    mark_breakeven_notified,
    next_trading_day,
)
from services.pyramid_add_service import load_m65_hold
from services.regime_state_service import apply_live_regime_state
from services.stock_correlation_service import check_correlation_room
from services.stock_slot_service import check_stock_slot, has_pending_card
from services.wall_break_entry_service import funding_orders, ledger_quantities

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN
TIER2_UPGRADE_NOTE = "升級 Tier 2 → Tier 1"

EVENT_CH1 = "CH1_ENTRY"
EVENT_CH2 = "CH2_ENTRY"
EVENT_CH3 = "CH3_ENTRY"
EVENT_CH4 = "CH4_ENTRY"
EVENT_OPEX_ARCHIVE = "OPEX_REEVAL_ARCHIVE"
EVENT_OPEX_REEVAL = "OPEX_REEVAL"
VERDICT_INFO = "INFO"
NODE_OPEX_ARCHIVE = "OPEX_ARCHIVE"
CH3_NEW_ENTRIES_ENABLED = False
"""RS 龍頭零股是否開新倉。

2026-12-28 使用者決定：體制 B 下 RS 龍頭零股不開新倉。關閉時評估器照跑，原本會是 ENTRY／WATCH 者只寫一列 INFO：不送 P1／P2
卡、不寫進場卡帳本、不佔交易額度、不記籌資指令、不預約槽位。既有 RS_LEADER 持倉的
出場與停損不受影響。
"""
_CH3_DISABLED_REASON = (
    "RS 龍頭零股新倉已停用（使用者決定：體制 B 下 RS 龍頭零股不開新倉）"
)

CH1_EVAL_INTERVAL = timedelta(minutes=15)
CH1_MAX_SYMBOLS_PER_TICK = 12
# Skew 即時計算會寫 sentiment_history，和評估間隔脫鉤，維持每檔 30 分最多一次
SKEW_REFRESH_INTERVAL = timedelta(minutes=30)
# tick 時間戳的毫秒級抖動或提早喚醒，不得讓到期標的整整延後一個 tick；
# 值必須遠小於 5 分鐘的 tick 間距
EVAL_DUE_SLACK = timedelta(seconds=60)
# 翻多前哨池每輪最多占用的名額（其餘留給一般輪轉）
PREFLIP_MAX_SYMBOLS_PER_TICK = 3
# PRE_CALIBRATION：池內標的超過此時間未再次符合前哨條件即移出
PREFLIP_POOL_TTL = timedelta(minutes=60)
CH2_EVAL_INTERVAL = timedelta(minutes=10)
CH2_MAX_SYMBOLS_PER_TICK = 12
_SUPPORT_TOUCH_MAX_DIST_PCT = 1.5
CH1_SNAPSHOT_TIMEOUT_SECONDS = 30.0
CH1_ACCOUNT_TIMEOUT_SECONDS = 15.0
ALERT_BLOCK_REASON = "A→B 遲滯警戒態，暫停新開 Tier 1 與加碼"
# 送出前再驗額度時的金額容差（美元）
_ROOM_USD_EPS = 1e-6
# 加碼判定可接受的回撤讀值落後交易日數（同核心輪動），與日曆日硬上限
MDD_MAX_LAG_TRADING_DAYS = 1
MDD_STALE_CALENDAR_DAYS = 14
# 日線停損的最小寬度（%）：Tier 1／RS 龍頭零股與通道 4；第 0 段探針沿用自身停損
SIZING_MIN_STOP_WIDTH_PCT = 2.0
SIZING_CH4_MIN_STOP_WIDTH_PCT = 2.5
# 評估器文字中的通道層級上限（本筆實際上限可能更緊）
_CH4_LIMIT_TEXT = re.compile(r"名目.*≤|單筆風險\s*≤")
_CH4_LIMIT_LABEL = "［通道層級上限］"
# 評估器文字中提及股數者；股數或停損改變後即過期
_SHARE_COUNT_TEXT = re.compile(r"股數|\d\s*股")
OPEX_REEVAL_MAX_PER_TICK = 6
OPEX_EXPIRE_DAYS = 14
ARCHIVE_WINDOW = timedelta(minutes=15)
_EXCLUDED: frozenset[str] = (
    MINUS1X_ETF_SYMBOLS | MINUS3X_ETF_SYMBOLS | frozenset({"BOXX", "BIL"})
)

_STATUS_PENDING = "PENDING"
_STATUS_ARCHIVED = "ARCHIVED"
_MISSING = "缺值"
_HEAVY_PUT_BTO_MIN_VOLUME: int = 5000
_UOA_UNLOADED: object = object()

# 目前只有影子路徑能寫入重估清單，故歸檔／重估列一律以此常數標示來源。
# 接上真實 UOA 來源時，必須改為逐項標示來源。
SHADOW_ASSUMPTION = "UOA_PASSED"
_SHADOW_LABEL = "（影子樣本：假設 UOA 通過）"


# ── 小工具 ───────────────────────────────────────────────────────────
def _is_due(last: Optional[datetime], now: datetime, interval: timedelta) -> bool:
    """從未評估，或距上次已達間隔（扣掉 EVAL_DUE_SLACK 容差）。"""
    return last is None or now - last >= interval - EVAL_DUE_SLACK


def _json_safe(value: Optional[float]) -> Optional[float]:
    return value if value is not None and math.isfinite(value) else None


def _iso(value: Optional[date]) -> Optional[str]:
    return None if value is None else value.isoformat()


def _week_friday(day: date) -> date:
    """該 ET 週的週五（週一 + 4 天），作為 week_key。"""
    return day - timedelta(days=day.weekday()) + timedelta(days=4)


def _is_last_trading_day_of_week(day: date) -> bool:
    """同一 ISO 週內，day 之後沒有交易日（同步，須在執行緒中呼叫）。"""
    return not any(
        market_time.is_nyse_trading_day(day + timedelta(days=k))
        for k in range(1, 7 - day.weekday())
    )


def _is_first_trading_day_of_week(day: date) -> bool:
    """同一 ISO 週內，day 之前沒有交易日（同步，須在執行緒中呼叫）。"""
    return not any(
        market_time.is_nyse_trading_day(day - timedelta(days=k))
        for k in range(1, day.weekday() + 1)
    )


def _earnings_date(
    strict: Optional[date], cached: Optional[date], today: date
) -> Optional[date]:
    return min(
        (d for d in (strict, cached) if d is not None and d >= today), default=None
    )


def _retest_dict(evaluation: Optional[EntryEvaluation]) -> Optional[dict[str, Any]]:
    if evaluation is None or evaluation.retest is None:
        return None
    plan = evaluation.retest
    return {
        "floor": _json_safe(plan.floor),
        "failure_line": _json_safe(plan.failure_line),
        "mid": _json_safe(plan.mid),
        "rr": _json_safe(plan.rr),
        "threshold": _json_safe(plan.threshold),
        "in_zone": plan.in_zone,
        "live_rr": _json_safe(plan.live_rr),
    }


def _wall_diag(entry_wall: Optional[EntryWall]) -> dict[str, Any]:
    """牆位基準的診斷欄位：`rr` 以哪一道牆計算。"""
    if entry_wall is None:
        return {"wall_basis": "NEAR"}
    return {
        "wall_basis": "DTE5",
        "dte5_call_wall": entry_wall.call_wall,
        "dte5_wall_status": entry_wall.status,
    }


def _wall_needed(symbol: str, probe: Callable[[], bool]) -> bool:
    """執行牆位試算；失敗時不載入牆位，正式評估因缺牆而不出卡（fail-closed）。"""
    try:
        return probe()
    except Exception as exc:
        logger.warning(f"[PushEngineDryRun] {symbol} 牆位試算失敗，不載入牆位: {exc}")
        return False


def _diagnostics(
    snap: Ch1MarketSnapshot,
    pin: PinNoiseResult,
    *,
    earnings: Optional[date],
    evaluation: Optional[EntryEvaluation] = None,
) -> dict[str, Any]:
    e = evaluation
    diagnostics: dict[str, Any] = {
        "status": None if e is None else e.status,
        "stage": None if e is None else e.stage,
        "entry_kind": None if e is None else e.entry_kind,
        "watch_kind": None if e is None else e.watch_kind,
        "slow_bull_exempt": None if e is None else e.slow_bull_exempt,
        "rr": None if e is None else _json_safe(e.rr),
        "data_gaps": list(snap.data_gaps),
        "retest": _retest_dict(e),
        "skew_percentile": _json_safe(snap.skew_percentile),
        "skew_percentile_source": snap.skew_percentile_source,
        "sto_cap_status": None if e is None else e.sto_cap_status,
        "sto_cap_strike": None if e is None else _json_safe(e.sto_cap_strike),
        "pin": {
            "status": pin.status,
            "weekly_oi_share": _json_safe(pin.weekly_oi_share),
            "weekly_gex_share": _json_safe(pin.weekly_gex_share),
            "ex_weekly_call_wall": _json_safe(pin.ex_weekly_call_wall),
            "monthly_expiry": _iso(pin.monthly_expiry),
            "reasons": list(pin.reasons),
        },
        "earnings_date": _iso(earnings),
    }
    if isinstance(e, Ch4Evaluation):
        diagnostics["ch4_path"] = e.ch4_path
        diagnostics["momentum_path_a"] = e.momentum_path_a
    return diagnostics


def _classify_pin(snap: Ch1MarketSnapshot, tick: _Tick, spot: float) -> PinNoiseResult:
    edge = snap.pin
    return classify_pin_noise(
        today_et=tick.trade_date,
        now_utc=tick.now_et,
        spot=spot,
        call_wall=snap.call_wall,
        payload_present=snap.pin_payload_present,
        as_of_utc=None if edge is None else edge.as_of_utc,
        as_of_et_date=None if edge is None else edge.as_of_et_date,
        complete=None if edge is None else edge.complete,
        evaluated_call_wall=None if edge is None else edge.call_wall,
        weekly_expiries=() if edge is None else edge.weekly_expiries,
        monthly_expiry=None if edge is None else edge.monthly_expiry,
        monthly_target=snap.monthly_target,
        weekly_oi_share=None if edge is None else edge.weekly_oi_share,
        weekly_gex_share=None if edge is None else edge.weekly_gex_share,
        ex_weekly_call_wall=None if edge is None else edge.ex_weekly_call_wall,
    )


def _t1_p1_symbols(user_id: int) -> set[str]:
    """曾對使用者送出 T+1 P1 准入卡的標的（唯讀）。

    讀取失敗拋出例外；紀錄對不到事件（標的未知）同樣拋出，不得當成沒有紀錄。
    """
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT e.symbol
            FROM wall_break_t1_sent AS s
            LEFT JOIN wall_break_events AS e ON e.id = s.event_id
            WHERE s.user_id = ? AND s.tier = 'P1'
            """,
            (user_id,),
        ).fetchall()
    finally:
        conn.close()
    if any(not row[0] for row in rows):
        raise ValueError("T+1 推送紀錄對不到事件標的")
    return {str(row[0]).upper() for row in rows}


def _extract_sto_candidates(raw: Any) -> list[dict[str, Any]]:
    """自 `uoa_{SYM}` 或 `physical_cap_strikes` 結構萃取 STO 候選項目清單。"""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        items: list[dict[str, Any]] = []
        for key in (
            "physical_cap_strikes",
            "sto_strikes",
            "sto_physical_cap_strikes",
            "uoa",
            "uoa_list",
        ):
            val = raw.get(key)
            if isinstance(val, list):
                items.extend(item for item in val if isinstance(item, dict))
        if items:
            return items
        if "strike" in raw:
            return [raw]
    return []


def _parse_pos_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    num = float(value)
    return num if math.isfinite(num) and num > 0 else None


def _parse_nonneg_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    num = float(value)
    return num if math.isfinite(num) and num >= 0 else None


def _price_near_level(
    price: Optional[float],
    level: Optional[float],
    max_dist_pct: float = _SUPPORT_TOUCH_MAX_DIST_PCT,
) -> bool:
    if (
        price is None
        or level is None
        or not (math.isfinite(price) and math.isfinite(level))
        or price <= 0
        or level <= 0
    ):
        return False
    return abs(price - level) / level * 100.0 <= max_dist_pct + 1e-9


def _extract_sto_put_strikes(raw_uoa: Any) -> list[float]:
    """自 `uoa_{SYM}` 唯讀萃取 STO Put 牆履約價清單（供第 0 段探針支撐觸及判斷）。"""
    strikes: list[float] = []
    for entry in _extract_sto_candidates(raw_uoa):
        if is_uoa_direction_flipped(entry):
            continue
        opt_type = str(entry.get("type") or entry.get("opt_type") or "").strip().upper()
        if opt_type != "PUT":
            continue
        action = str(entry.get("action") or "").upper()
        if "STO" not in action:
            continue
        if (
            entry.get("structure_leg") is True
            or entry.get("spread_role") == "SHORT_LEG"
            or entry.get("structure") == "STRADDLE"
        ):
            continue
        strike = _parse_pos_float(entry.get("strike"))
        if strike is None:
            continue
        sto_vol = _parse_nonneg_int(
            entry.get("volume") if "volume" in entry else entry.get("sto_volume")
        )
        if sto_vol is not None and sto_vol <= 0:
            continue
        strikes.append(strike)
    return strikes


def _parse_nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0:
        return None
    return int(num)


async def _load_uoa_cache(symbol: str) -> Any:
    """讀取 `uoa_{SYM}` 快取；不存在、過期、年齡未知或讀取失敗時回傳 None。"""
    try:
        return await asyncio.to_thread(
            get_kv_cache_fresh,
            f"uoa_{symbol.upper()}",
            UOA_MAX_AGE_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"[PushEngineDryRun] {symbol} 讀取 UOA 快取失敗: {exc}")
        return None


def _has_heavy_put_bto(raw_uoa: Any, min_dte: Optional[int] = None) -> bool:
    """檢查 `uoa_{SYM}` 快取是否含未突破、非避險之重倉（>= 5000 口）PUT BTO。

    給定 `min_dte` 時，只計 `dte` 可用且不小於該值的列；預設不看 DTE。
    """
    for entry in _extract_sto_candidates(raw_uoa):
        if is_uoa_direction_flipped(entry):
            continue
        opt_type = str(entry.get("type") or entry.get("opt_type") or "").strip().upper()
        if opt_type != "PUT":
            continue
        action = str(entry.get("action") or "").upper()
        if "BTO" not in action:
            continue
        if "whale_hedge" in str(entry.get("intent") or "").lower():
            continue
        if entry.get("level_breached"):
            continue
        if entry.get("structure") == "STRADDLE":
            continue
        if min_dte is not None:
            dte = _parse_nonneg_int(entry.get("dte"))
            if dte is None or dte < min_dte:
                continue
        vol = _parse_nonneg_int(entry.get("volume"))
        if vol is not None and vol >= _HEAVY_PUT_BTO_MIN_VOLUME:
            return True
    return False


def _sto_cap_key(record: StoCapRecord) -> tuple[str, float, str]:
    return (record.expiry, round(record.strike, 4), record.opt_type.upper())


def _evaluate_with_profile(
    inputs: Ch1Inputs,
    regime: RegimeDecision,
    now: datetime,
    profile: RegimeRiskProfile,
) -> EntryEvaluation:
    """基準版即純函式的預設值，只有擴張版需要明確傳入。"""
    if profile.name == REGIME_PROFILE_CONSERVATIVE.name:
        return evaluate_channel1(inputs, regime, now)
    return evaluate_channel1(inputs, regime, now, profile=profile)


def _evaluate_ch2_with_profile(
    inputs: Ch2Inputs,
    regime: RegimeDecision,
    now: datetime,
    profile: RegimeRiskProfile,
) -> EntryEvaluation:
    if profile.name == REGIME_PROFILE_CONSERVATIVE.name:
        return evaluate_channel2(inputs, regime, now)
    return evaluate_channel2(inputs, regime, now, profile=profile)


def _evaluate_ch3_with_profile(
    inputs: Ch3Inputs,
    regime: RegimeDecision,
    now: datetime,
    profile: RegimeRiskProfile,
) -> EntryEvaluation:
    if profile.name == REGIME_PROFILE_CONSERVATIVE.name:
        return evaluate_channel3(inputs, regime, now)
    return evaluate_channel3(inputs, regime, now, profile=profile)


def throttled_ch4_card_profile(
    profile: RegimeRiskProfile, hy: HyOasState
) -> RegimeRiskProfile:
    """回傳供通道 4 卡片顯示用的節流後設定檔。

    為何需要：`evaluate_channel4` 內部已套用節流上限，但卡片標籤直接讀取設定檔，
    若不收斂會顯示未節流的激進上限（10.0%／0.60%／較長持有天數）。
    僅在實際生效層級非 NORMAL 時，以 `min(...)` 於副本上收斂，絕不調高；
    NORMAL 直接回傳原物件。
    """
    caps = resolve_throttle_caps(hy)
    if caps.effective_tier == TIER_NORMAL:
        return profile
    nominal_cap = caps.ch4_max_nominal_pct
    loss_cap = caps.ch4_max_loss_pct_nav
    hold_cap = caps.ch4_max_hold_trading_days
    return replace(
        profile,
        ch4_max_nominal_pct=(
            profile.ch4_max_nominal_pct
            if nominal_cap is None
            else min(profile.ch4_max_nominal_pct, nominal_cap)
        ),
        ch4_max_loss_pct_nav=(
            profile.ch4_max_loss_pct_nav
            if loss_cap is None
            else min(profile.ch4_max_loss_pct_nav, loss_cap)
        ),
        ch4_max_hold_trading_days=(
            profile.ch4_max_hold_trading_days
            if hold_cap is None
            else min(profile.ch4_max_hold_trading_days, hold_cap)
        ),
    )


def _evaluate_ch4_with_hy_oas(
    inputs: Ch4Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile,
    guard_profile: RegimeRiskProfile,
    hy: HyOasState,
) -> EntryEvaluation:
    """常態且未遲滯鎖定時沿用純函式預設值，僅在節流啟用時顯式傳入 HY OAS 參數。"""
    if hy.effective_tier == TIER_NORMAL and not hy.hysteresis_locked:
        return evaluate_channel4(
            inputs, regime, now, profile=profile, guard_profile=guard_profile
        )
    return evaluate_channel4(
        inputs,
        regime,
        now,
        profile=profile,
        guard_profile=guard_profile,
        hy_oas_tier=hy.effective_tier,
        hy_oas_hysteresis_locked=hy.hysteresis_locked,
        hy_oas_available=hy.data_available,
    )


def _evaluate_ch4_path_c_with_hy_oas(
    inputs: Ch4PathCInputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile,
    guard_profile: RegimeRiskProfile,
    hy: HyOasState,
) -> Ch4Evaluation:
    """常態且未遲滯鎖定時沿用純函式預設值，僅在節流啟用時顯式傳入 HY OAS 參數。"""
    if hy.effective_tier == TIER_NORMAL and not hy.hysteresis_locked:
        return evaluate_channel4_path_c(
            inputs, regime, now, profile=profile, guard_profile=guard_profile
        )
    return evaluate_channel4_path_c(
        inputs,
        regime,
        now,
        profile=profile,
        guard_profile=guard_profile,
        hy_oas_tier=hy.effective_tier,
        hy_oas_hysteresis_locked=hy.hysteresis_locked,
        hy_oas_available=hy.data_available,
    )


@dataclass(frozen=True)
class _RegimeBPortfolioState:
    active_stage0: tuple[tuple[str, float], ...]
    stage0_pcts: Optional[tuple[float, ...]]
    rs_leader_active_ticker: Optional[str]
    rs_leader_pct: Optional[float]
    open_stop_loss_pcts: Optional[tuple[Optional[float], ...]]


def _position_capital_pct(
    pos: push_state.EnginePosition, nav: Optional[float]
) -> Optional[float]:
    cap = _parse_nonneg_float(pos.capital_pct)
    if cap is not None:
        return cap
    shares = _parse_pos_float(pos.shares)
    avg_cost = _parse_pos_float(pos.avg_cost)
    nav_val = _parse_pos_float(nav)
    if shares is not None and avg_cost is not None and nav_val is not None:
        return shares * avg_cost / nav_val * 100.0
    return None


def _note_cash_scenario(
    tick: _Tick, user_id: int, account: AccountSnapshot
) -> CashScenario:
    """依剛載入的帳戶快照記錄現金情境（供靜默防火牆與額度認領使用）。"""
    scenario = classify_cash_scenario(
        account.cash, account.short_put_collateral, account.nav
    )
    tick.cash_scenarios[user_id] = scenario
    return scenario


def _held_ch1_slots(user_id: int, exclude: str) -> Optional[int]:
    """目前仍持有的 T+1 准入標的數；股數未知回傳 None，讀取失敗拋出例外。"""
    admitted = _t1_p1_symbols(user_id)
    holdings = get_holding_quantities_strict(user_id)
    return count_regime_a_slots(
        {s: qty for s, qty in holdings.items() if s in admitted}, exclude=(exclude,)
    )


@dataclass(frozen=True)
class _EntryFunding:
    """單一進場卡的配置目標與帳戶快照（籌資與帳本共用同一份持股）。"""

    allocation: UserAllocation
    account: AccountSnapshot

    def plan(self, buy_usd: float) -> EntryFundingPlan:
        return fund_entry(self.allocation, self.account, buy_usd, now_ts=time.time())

    @property
    def boxx_floor_pct(self) -> Optional[float]:
        target = self.allocation.target
        return None if target is None else target.boxx_floor * 100.0


@dataclass(frozen=True)
class _Sizing:
    """單筆進場的股數計算結果；evaluation 為 None 代表不出卡（原因見 reasons）。"""

    limits: Optional[SizingLimits]
    evaluation: Optional[EntryEvaluation]
    reasons: tuple[str, ...]
    # 三取小的各候選股數，僅供診斷紀錄（不上卡）
    candidates: Mapping[str, int] = field(default_factory=dict)
    # 定股用的主題／板塊額度（不含本單），供卡片合規行
    room: Optional[CorrelationRoom] = None


@dataclass(frozen=True)
class _AddOn:
    """已通過加碼閘門的部位資料（送卡前再核對與定股共用）。"""

    held_qty: float
    avg_cost: float
    registered_stop: float
    original_wall: Optional[float]
    # True 代表本次加碼同時是 Tier 2 → Tier 1 升級
    upgrade: bool = False


def _is_pending_card(card: push_state.EntryCard, trade_date: date) -> bool:
    """未消化且今日仍在送出日或次一交易日內；送出日無法解析即拋出（同步）。"""
    if card.consumed_at is not None:
        return False
    sent = date.fromisoformat(card.sent_trade_date)
    return trade_date <= next_trading_day(sent, market_time.is_nyse_trading_day)


def _mdd_eval_is_current(eval_day: date, now_et: datetime) -> bool:
    """回撤評估日不在未來，且落後最近收盤交易日不超過上限（同步）。"""
    latest = date.fromisoformat(market_time.get_last_completed_trading_date(now_et))
    if eval_day > to_et(now_et).date():
        return False
    if (latest - eval_day).days > MDD_STALE_CALENDAR_DAYS:
        return False
    lag = trading_days_between(eval_day, latest, market_time.is_nyse_trading_day)
    return lag <= MDD_MAX_LAG_TRADING_DAYS


async def _confirmed_mdd_level(user_id: int, tick: _Tick) -> Optional[str]:
    """加碼用 MDD 燈號：僅當出自近期的真實收盤讀值才回傳，否則 None。

    從未評估時燈號預設為 NORMAL，收盤任務沒有讀值時也會沿用舊值，兩者都不得當成正常。
    讀取失敗直接拋出。
    """
    view = await mdd_guard_service.get_effective_mdd_view(user_id, tick.trade_date)
    eval_day = view.last_eval_trade_date
    if view.last_dd is None or not math.isfinite(view.last_dd) or eval_day is None:
        return None
    if not await asyncio.to_thread(_mdd_eval_is_current, eval_day, tick.now_et):
        return None
    if not await mdd_guard_service.has_eod_reading(user_id, eval_day):
        return None
    return view.state


def _breakout_since(symbol: str, today: date, since: date, old_wall: float) -> bool:
    """`since`（含）之後的近期交易日是否有突破 `old_wall` 的放量收盤事件（同步）。

    事件認定與快照的回踩舊牆相同；查無事件或讀取不到一律回 False。
    """
    for day in _retest_dates(today):
        if day < since:
            continue
        event = get_wall_break_event(
            symbol, day.isoformat(), "BREAKOUT", "CLOSE_BEYOND"
        )
        if event is None or event.get("t1_verdict") == "FAKE":
            continue
        if not (
            event.get("verdict") == "CANDIDATE"
            or event.get("t1_verdict") == "CONFIRMED"
        ):
            continue
        wall = _parse_pos_float(event.get("old_wall"))
        if wall is not None and abs(wall - old_wall) <= WALL_TOLERANCE:
            return True
    return False


@dataclass(frozen=True)
class _AddOnLedger:
    """加碼判定所需的帳本、委託與突破事件資料。"""

    first: Optional[push_state.EntryCard]
    cards: tuple[AddOnCard, ...]
    pending: bool
    stop: Optional[float]
    original_wall: Optional[float]
    # `stop` 只認單張涵蓋全部持股的有效 STOP MARKET；以下供保本提醒使用
    live_stops: tuple[tuple[float, float], ...]  # 有效 STOP MARKET 的（停損價, 股數）
    order_summary: StopOrderSummary


def _summarize_stop_orders(
    orders: Sequence[Mapping[str, Any]], symbol: str
) -> StopOrderSummary:
    """彙整標的的停損類委託（不論效期與類型），最高停損價只取 SELL 方向。"""
    sells: list[Mapping[str, Any]] = []
    has_buy = False
    for order in orders:
        if (
            str(order.get("symbol") or "").upper() != symbol
            or "STOP" not in str(order.get("order_type") or "").upper()
        ):
            continue
        side = str(order.get("side") or "").upper()
        if side == "SELL":
            sells.append(order)
        elif side == "BUY":
            has_buy = True
    prices = [_parse_pos_float(order.get("stop_price")) for order in sells]
    return StopOrderSummary(
        has_sell_stop=bool(sells),
        max_sell_stop=max((p for p in prices if p is not None), default=None),
        has_sell_trailing=any(
            "TRAILING" in str(order.get("order_type") or "").upper() for order in sells
        ),
        has_buy_stop=has_buy,
    )


def _read_add_on_ledger(
    user_id: int,
    symbol: str,
    card_id: int,
    held_qty: float,
    now_utc: datetime,
    trade_date: date,
    retest_old_wall: Optional[float],
) -> _AddOnLedger:
    """讀取首批卡、加碼卡、已登記停損與首批卡之後的突破牆（同步，任一失敗即拋出）。"""
    # 延遲匯入：宿主模組在載入時會匯入本模組
    from cogs.trading.push_engine_dry_run import _protective_stop_price

    first = push_state.get_entry_cards_by_id(user_id, MODE, [card_id]).get(card_id)
    if first is not None and (
        first.symbol.upper() != symbol or first.channel != push_state.CHANNEL_CH1
    ):
        first = None
    cards = push_state.get_ch1_add_on_cards(user_id, MODE, symbol, card_id)
    pending = any(_is_pending_card(card, trade_date) for card in cards)
    consumed = tuple(
        AddOnCard(
            stage=card.stage,
            shares=card.target_shares,
            entry_price=card.entry_price,
            sent_trade_date=date.fromisoformat(card.sent_trade_date),
            card_id=card.id,
        )
        for card in cards
        if card.consumed_at is not None
    )
    orders = get_user_active_orders(user_id)
    stop = _protective_stop_price(orders, symbol, held_qty, now_utc=now_utc)
    live_stops: list[tuple[float, float]] = []
    for order in orders:
        price = _protective_stop_price([order], symbol, 0.0, now_utc=now_utc)
        qty = _parse_pos_float(order.get("quantity"))
        if price is not None and qty is not None:
            live_stops.append((price, qty))
    wall: Optional[float] = None
    if first is not None:
        wall = resolve_original_wall(first.call_wall_at_entry, retest_old_wall)
        if wall is not None and not _breakout_since(
            symbol, trade_date, date.fromisoformat(first.sent_trade_date), wall
        ):
            wall = None
    return _AddOnLedger(
        first,
        consumed,
        pending,
        stop,
        wall,
        tuple(live_stops),
        _summarize_stop_orders(orders, symbol),
    )


async def _load_add_on_inputs(
    tick: _Tick,
    user_id: int,
    symbol: str,
    position: push_state.EnginePosition,
    card_id: int,
    held_qty: float,
    snap: Ch1MarketSnapshot,
    spot: float,
    ledger_out: list[_AddOnLedger],
) -> tuple[Optional[AddOnInputs], Optional[float], tuple[str, ...]]:
    """組裝（閘門輸入, 原突破牆, 提前拒絕原因）；任一讀取失敗即拋出。

    缺首批卡、未登記停損或有待消化卡時直接拒絕，不載入行情。帳本讀取成功即放入
    `ledger_out` 供保本提醒使用（之後的行情讀取失敗不影響它）。
    """
    ledger = await asyncio.to_thread(
        _read_add_on_ledger,
        user_id,
        symbol,
        card_id,
        held_qty,
        tick.now_et.astimezone(timezone.utc),
        tick.trade_date,
        snap.retest_old_wall,
    )
    ledger_out.append(ledger)
    first = ledger.first
    early: list[str] = []
    if first is None:
        early.append("缺少首批（第 1 段）進場卡")
    if ledger.stop is None:
        early.append("未登記保護停損")
    if ledger.pending:
        early.append("有待消化的加碼卡")
    if first is None or early:
        return None, None, tuple(early)
    mdd_level = await _confirmed_mdd_level(user_id, tick)
    sizing = await load_entry_sizing_inputs(symbol, tick.trade_date)
    m65 = await load_m65_hold(symbol, to_et(tick.now_et).replace(tzinfo=None))
    inputs = AddOnInputs(
        channel=position.channel,
        stage=position.stage,
        position_tier=position.position_tier,
        first_card_stage=first.stage,
        first_card_stop=first.stop_price,
        first_card_shares=first.target_shares,
        first_card_entry_price=first.entry_price,
        add_on_cards=ledger.cards,
        pending_add_on_card=ledger.pending,
        trade_date=tick.trade_date,
        held_qty=held_qty,
        tracked_qty=position.shares,
        avg_cost=position.avg_cost,
        spot=spot,
        atr_1d=sizing.atr_1d,
        registered_stop=ledger.stop,
        mdd_level=mdd_level,
        d_momentum=snap.momentum.d,
        d3_momentum=snap.momentum.d3,
        m65_close=None if m65 is None else m65.close,
        m65_ema8=None if m65 is None else m65.ema8,
        session_vwap=snap.session_vwap,
    )
    return inputs, ledger.original_wall, ()


async def _add_on_exit_refusal(tick: _Tick, user_id: int, symbol: str) -> Optional[str]:
    """有待執行的清倉排程（或讀不到）時回傳不加碼原因，語意同 Tier 2 升級鎖。"""
    # 延遲匯入：Tier 2 模組在載入時會匯入本模組
    from cogs.trading.push_engine_tier2 import _exit_refusal

    try:
        refusal = await asyncio.wait_for(
            _exit_refusal(tick, user_id, symbol),
            timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 出場排程讀取逾時（fail-closed）"
        )
        return "出場排程讀取逾時，不加碼（fail-closed）"
    return None if refusal is None else refusal.replace("不升級", "不加碼")


async def _check_add_on(
    tick: _Tick,
    user_id: int,
    symbol: str,
    positions: Sequence[push_state.EnginePosition],
    held_qty: float,
    snap: Ch1MarketSnapshot,
    spot: float,
    ledger_out: list[_AddOnLedger],
    host: PushEngineDryRunCog,
    regime: RegimeDecision,
) -> tuple[Optional[_AddOn], tuple[str, ...]]:
    """持股標的的加碼放行判定；回傳（放行資料, 拒絕原因）。

    任何加碼在該標的有待執行清倉排程或排程讀取失敗時一律拒絕。Tier 2 部位在其他條件
    全部成立後，另須通過升級判定才放行（`upgrade=True`，其中已含清倉排程檢查）。
    """
    if regime.hysteresis_alert:
        return None, (ALERT_BLOCK_REASON,)
    if not regime.allow_channel1:
        return None, ("目前體制未開放 Tier 1，不加碼",)
    position = next((p for p in positions if p.symbol.upper() == symbol), None)
    if position is None or position.entry_card_id is None:
        return None, (
            "已持有實際部位，但無引擎進場卡（可能為手動買入），不發加碼卡（fail-closed）",
        )
    if position.channel != ADD_ON_CHANNEL:
        return None, ("非 Tier 1 部位，不發加碼卡",)
    if position.stage not in ADD_ON_STAGES:
        return None, ("目前段數不可加碼",)
    try:
        inputs, original_wall, early = await asyncio.wait_for(
            _load_add_on_inputs(
                tick,
                user_id,
                symbol,
                position,
                position.entry_card_id,
                held_qty,
                snap,
                spot,
                ledger_out,
            ),
            timeout=CH1_SNAPSHOT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 加碼資料讀取逾時（fail-closed）"
        )
        return None, ("加碼資料讀取逾時（fail-closed）",)
    except Exception as exc:
        logger.warning(
            f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 加碼資料讀取失敗: {exc}"
        )
        return None, ("加碼資料讀取失敗（fail-closed）",)
    if inputs is None:
        return None, early
    gate = evaluate_add_on_gate(inputs)
    stop = inputs.registered_stop
    avg = inputs.avg_cost
    upgrade = gate.tier2_conditions_met
    if not (gate.allowed or upgrade) or stop is None or avg is None:
        return None, gate.reasons or ("加碼條件未成立（fail-closed）",)
    if upgrade:
        # 延遲匯入：Tier 2 模組在載入時會匯入本模組
        from cogs.trading.push_engine_tier2 import check_tier2_upgrade

        refusal = await check_tier2_upgrade(host, tick, user_id, symbol, regime)
    else:
        refusal = await _add_on_exit_refusal(tick, user_id, symbol)
    if refusal is not None:
        return None, (refusal,)
    return _AddOn(
        held_qty=held_qty,
        avg_cost=avg,
        registered_stop=stop,
        original_wall=original_wall,
        upgrade=upgrade,
    ), ()


def _sizing_card_note(
    sized: SizedEntry,
    limits: SizingLimits,
    *,
    add_on_total: Optional[float] = None,
    stop: Optional[float] = None,
    room_label: str = "",
) -> str:
    """卡片股數說明：只寫建議股數與以 % NAV 表示的瓶頸，不列其他候選股數。

    `add_on_total` 有值代表加碼卡：改用「單批上限」並附加碼後總股數與合併停損。
    """
    batch_label = "首批上限" if add_on_total is None else "單批上限"
    labels = {
        "legacy": "原通道股數",
        "risk": f"單筆風險 {limits.max_risk_pct:.2f}% NAV",
        "batch": f"{batch_label} {limits.batch_cap_pct:.1f}% NAV",
        "single_name": f"單一個股上限 {limits.single_name_cap_pct:.1f}% NAV",
        "correlation": room_label,
    }
    bottleneck = labels.get(sized.bottleneck or "", _MISSING)
    note = f"建議股數 {sized.shares}（瓶頸：{bottleneck}）"
    if limits.halved:
        note += f"；半額：{'、'.join(limits.halve_reasons)}"
    if add_on_total is not None:
        note += (
            f"；加碼後共 {add_on_total:g} 股，合併停損 ${stop:.2f}"
            "；成交後請於次一交易日前登記持股與均價，否則可能重複收到加碼卡"
        )
    return note


def _sized_diag(diag: dict[str, Any], sizing: _Sizing) -> dict[str, Any]:
    """以定股後的數值改寫診斷；回踩即時 R/R 另保留評估器原值。"""
    assert sizing.evaluation is not None
    rr = _json_safe(sizing.evaluation.rr)
    sized = {**diag, "rr": rr, "sizing_candidates": dict(sizing.candidates)}
    retest = diag.get("retest")
    if retest is not None and retest.get("live_rr") is not None:
        sized["retest"] = {
            **retest,
            "live_rr": rr,
            "evaluator_live_rr": retest["live_rr"],
        }
    return sized


def _restate_texts(
    texts: tuple[str, ...],
    old_shares: int,
    new_shares: int,
    old_stop: float,
    new_stop: float,
) -> tuple[str, ...]:
    """改寫「停損、股數」句；其餘提及原股數的句子移除（由股數說明取代）。"""
    if old_shares == new_shares and old_stop == new_stop:
        return texts
    stale = f"停損 ${old_stop:.2f}、{old_shares} 股"
    fresh = f"停損 ${new_stop:.2f}、{new_shares} 股"
    restated: list[str] = []
    for text in texts:
        if stale in text:
            restated.append(text.replace(stale, fresh))
        elif _SHARE_COUNT_TEXT.search(text) is None:
            restated.append(text)
    return tuple(restated)


def _sized_evaluation(
    evaluation: EntryEvaluation,
    legacy_shares: int,
    spot: float,
    account: AccountSnapshot,
    limits: SizingLimits,
    inputs: EntrySizingInputs,
    add_on: Optional[_AddOn] = None,
    *,
    room: CorrelationRoom,
) -> _Sizing:
    """以取小股數與最終停損改寫評估結果；任一值缺漏即不出卡。

    `add_on` 有值時，已登記停損是最終停損的下限，且停損距進場價至少 1%。
    `room` 為主題／板塊額度；`ok=False` 不出卡。
    """

    def _refuse_all(reasons: tuple[str, ...]) -> _Sizing:
        return _Sizing(limits, None, reasons)

    def _refuse(reason: str) -> _Sizing:
        return _refuse_all((reason,))

    entry = evaluation.entry_price
    channel_stop = evaluation.stop_price
    if entry is None or not (math.isfinite(entry) and entry > 0):
        return _refuse("進場價缺值或無效（fail-closed）")
    if not (math.isfinite(spot) and spot > 0):
        return _refuse("現價缺值或無效（fail-closed）")
    if channel_stop is None or not (math.isfinite(channel_stop) and channel_stop > 0):
        return _refuse("停損價缺值或無效（fail-closed）")
    stop: Optional[float] = channel_stop
    min_width = (
        SIZING_CH4_MIN_STOP_WIDTH_PCT
        if evaluation.channel == "CH4"
        else SIZING_MIN_STOP_WIDTH_PCT
    )
    if evaluation.channel != "STAGE0":
        stop = compute_daily_stop(
            entry,
            inputs.atr_1d,
            inputs.structural_low,
            channel_stop,
            min_width_pct=min_width,
        )
    registered_wins = False
    if add_on is not None and stop is not None:
        floor_stop = math.ceil(add_on.registered_stop * 100.0 - 1e-7) / 100.0
        registered_wins = floor_stop >= stop - 1e-9
        stop = max(stop, floor_stop)
    if stop is None or stop >= entry:
        return _refuse(
            "停損價無法計算（ATR(1D)／結構低點缺值或無效，或停損未低於進場價，fail-closed）"
        )
    if add_on is not None and stop > entry * (1.0 - MIN_STOP_DISTANCE_PCT) + 1e-9:
        return _refuse("合併停損距進場價不足 1%（fail-closed）")
    if not room.ok:
        return _refuse_all(room.reasons)
    nav = account.nav
    price = max(spot, entry)
    room_label = correlation_label(room)
    sized = size_entry(
        legacy_shares=legacy_shares,
        entry=price,
        stop=stop,
        nav=nav,
        held_qty=account.held_qty.get(evaluation.symbol),
        limits=limits,
        correlation_remaining_usd=room.remaining_usd,
        correlation_label=room_label,
    )
    if sized.shares < 1 or nav is None:
        return _Sizing(
            limits, None, sized.reasons or ("可買股數不足 1 股（fail-closed）",)
        )

    risk = evaluation.risk_per_share
    rr = evaluation.rr
    risk_basis = evaluation.risk_basis
    if stop != channel_stop:
        risk = entry - stop
        reward = evaluation.reward_per_share
        if rr is not None:
            rr = None if reward is None else risk_reward_ratio(reward, risk)
    # 高出原停損的進位值一分以上，才視為日線停損較緊
    if stop > math.ceil(channel_stop * 100.0 - 1e-7) / 100.0 + 1e-9:
        risk_basis = (
            "日線停損 max(進場價−1.5×ATR(1D), 10 日結構低點, 進場價×0.915)"
            f"，最小寬度 {min_width:.1f}%"
        )
    if registered_wins:
        risk_basis = f"沿用已登記停損 ${stop:.2f}（停損不下移）"
    notes = _restate_texts(
        evaluation.notes, evaluation.target_shares, sized.shares, channel_stop, stop
    )
    if evaluation.channel == "CH4":
        notes = tuple(
            f"{_CH4_LIMIT_LABEL}{t}" if _CH4_LIMIT_TEXT.search(t) else t for t in notes
        )
    card_note = _sizing_card_note(
        sized,
        limits,
        add_on_total=None if add_on is None else add_on.held_qty + sized.shares,
        stop=stop,
        room_label=room_label,
    )
    return _Sizing(
        limits,
        replace(
            evaluation,
            target_shares=sized.shares,
            target_capital_pct=sized.shares * price / nav * 100.0,
            stop_price=stop,
            risk_per_share=risk,
            rr=rr,
            max_loss_pct_nav=max_loss_pct_of_nav(sized.shares, entry, stop, nav),
            risk_basis=risk_basis,
            sizing_note=card_note,
            reasons=_restate_texts(
                evaluation.reasons,
                evaluation.target_shares,
                sized.shares,
                channel_stop,
                stop,
            ),
            notes=(*notes, card_note),
        ),
        (),
        sized.candidates,
        room,
    )


def _sized_ch4_card_profile(
    profile: RegimeRiskProfile, limits: SizingLimits
) -> RegimeRiskProfile:
    """僅供通道 4 卡片顯示：名目與風險上限收斂至本筆實際適用值。"""
    nominal = min(
        profile.ch4_max_nominal_pct, limits.batch_cap_pct, limits.single_name_cap_pct
    )
    loss = min(profile.ch4_max_loss_pct_nav, limits.max_risk_pct)
    # 基準組的通道標籤是固定文字；上限被收緊時改用非基準名稱，讓標籤讀本副本的數值
    name = "AGGRESSIVE" if nominal < profile.ch4_max_nominal_pct else profile.name
    return replace(
        profile, name=name, ch4_max_nominal_pct=nominal, ch4_max_loss_pct_nav=loss
    )


class Ch1DryRunPhases:
    """Tier 1／第 0 段探針／RS 龍頭零股／通道 4 盤中自選評估與 OpEx 重估的乾跑階段。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        # 延遲匯入：Tier 2 與新股輕倉模組在載入時會匯入本模組
        from cogs.trading.push_engine_ipo_event import IpoLightEventPhase
        from cogs.trading.push_engine_tier2 import Tier2EntryPhase

        self.host = host
        self._tier2 = Tier2EntryPhase(host, self)
        self._ipo_event = IpoLightEventPhase(host, self)
        self._last_eval: BoundedCache = BoundedCache(max_size=256)
        self._last_eval_ch2: BoundedCache = BoundedCache(max_size=256)
        self._first_trading_day_cache: BoundedCache = BoundedCache(max_size=16)
        self._last_trading_day_cache: BoundedCache = BoundedCache(max_size=16)
        self._cursor = ""
        self._cursor_ch2 = ""
        self._preflip_day: Optional[date] = None
        self._preflip_pool: set[str] = set()
        # 標的 → 最近一次符合前哨條件的快照時刻（供 TTL 到期移出）
        self._preflip_qualified_at: dict[str, datetime] = {}
        # 前哨 P2 卡當日已送出鍵（`日期:使用者:標的`）；僅在 DM 放行後寫入
        self._preflip_card_sent: BoundedCache = BoundedCache(max_size=1024)
        # STO 暫定封頂 P2 卡當日已閘門過鍵（日期:使用者:標的:到期:履約價）；僅在放行後寫入
        self._sto_cap_card_sent: BoundedCache = BoundedCache(max_size=1024)
        # CH4 路徑 C 未准入 INFO 日誌節流鍵；重複者降為 DEBUG
        self._path_c_veto_logged: BoundedCache = BoundedCache(max_size=1024)
        # 標的 → (計算時刻, Skew 百分位, 來源)；節流前哨池快速重估的 Skew 計算
        self._skew_cache: BoundedCache = BoundedCache(max_size=256)
        self._reeval_cursor: tuple[str, str] = ("", "")
        # 本輪的配置市場輸入：(tick, 內容)，換輪即重新載入
        self._market: Optional[tuple[_Tick, RotationMarketContext]] = None
        # 本輪的主題／板塊額度：(tick, (使用者, 標的) → 結果)，換輪即清空
        self._rooms: Optional[tuple[_Tick, dict[tuple[int, str], CorrelationRoom]]] = (
            None
        )

    async def _market_context(self, tick: _Tick) -> RotationMarketContext:
        """全體使用者共用的配置市場輸入，每輪最多載入一次。"""
        if self._market is None or self._market[0] is not tick:
            decision = tick.regime_decision
            live = None if decision is None else decision.regime
            context = await load_rotation_market_context(
                live_regime=live if live in ("A", "B", "C") else None,
                spx_buffer_pct=None if decision is None else decision.spx_buffer_pct,
                now=tick.now_et,
            )
            self._market = (tick, context)
        return self._market[1]

    async def _correlation_room(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        nav: Optional[float],
        *,
        fresh: bool = False,
    ) -> CorrelationRoom:
        """主題／板塊剩餘額度；本輪快取，`fresh=True` 一律重查。逾時即不放行。"""
        if self._rooms is None or self._rooms[0] is not tick:
            self._rooms = (tick, {})
        cache = self._rooms[1]
        key = (user_id, symbol.upper())
        if not fresh and key in cache:
            return cache[key]

        async def _price(held: str) -> Optional[float]:
            return await self.host._last_price(tick, held)

        try:
            room = await asyncio.wait_for(
                check_correlation_room(user_id, symbol, nav=nav, price_of=_price),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 主題／板塊額度讀取逾時（fail-closed）"
            )
            room = blocked_room("主題／板塊額度讀取逾時（fail-closed）")
        cache[key] = room
        return room

    async def _entry_funding(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        account: Optional[AccountSnapshot] = None,
    ) -> _EntryFunding:
        """解析配置目標並備妥含帳本標的持股的快照；讀取逾時拋出 `TimeoutError`。"""
        allocation = await resolve_user_allocation(
            user_id, market=await self._market_context(tick)
        )
        await record_target_key(user_id, tick.trade_date, allocation.target_key)
        symbols = tuple(dict.fromkeys((symbol, *allocation.funding_ledger.symbols)))
        if (
            account is None
            or account.rotation_legs is None
            or any(s not in account.held_qty for s in symbols)
        ):
            account = await asyncio.wait_for(
                load_account_snapshot(
                    self.host.bot,
                    user_id,
                    symbols=list(symbols),
                    need_nav=True,
                    need_rotation_legs=True,
                ),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        return _EntryFunding(allocation, account)

    async def _size_entry_card(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        legacy_shares: int,
        spot: float,
        account: AccountSnapshot,
        profile: RegimeRiskProfile,
        *,
        add_on: Optional[_AddOn] = None,
    ) -> _Sizing:
        """四個通道共用的股數與停損計算；載入逾時、失敗或體制未知一律不出卡。"""
        symbol = evaluation.symbol
        try:
            inputs = await asyncio.wait_for(
                load_entry_sizing_inputs(
                    symbol,
                    tick.trade_date,
                    need_daily=evaluation.channel != "STAGE0",
                ),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] {symbol} 股數資料讀取逾時（fail-closed）"
            )
            return _Sizing(None, None, ("股數資料讀取逾時（fail-closed）",))
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} 股數資料讀取失敗: {exc}")
            return _Sizing(None, None, ("股數資料讀取失敗（fail-closed）",))
        aggressive_formal = False
        if profile.name == "AGGRESSIVE":
            try:
                aggressive_formal = await asyncio.to_thread(
                    get_formal_single_name_cap_strict, user_id
                )
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 正式單一個股上限開關讀取失敗"
                    f"（沿用 25%）: {exc}"
                )
        decision = tick.regime_decision
        limits = (
            None
            if decision is None
            else resolve_sizing_limits(
                profile,
                hy_oas_tier=decision.hy_oas_tier,
                spx_buffer_pct=decision.spx_buffer_pct,
                is_quad_witching=inputs.is_quad_witching,
                aggressive_formal=aggressive_formal,
            )
        )
        if limits is None:
            return _Sizing(None, None, ("部位上限無法解析（fail-closed）",))
        room = await self._correlation_room(tick, user_id, symbol, account.nav)
        if not room.ok:
            return _Sizing(None, None, room.reasons)
        return _sized_evaluation(
            evaluation,
            legacy_shares,
            spot,
            account,
            limits,
            inputs,
            add_on,
            room=room,
        )

    async def _room_refusal(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        nav: Optional[float],
        notional: float,
    ) -> tuple[str, ...]:
        """送卡前重查主題／板塊額度（同輪先送出的卡已計入）；空 tuple 代表放行。"""
        room = await self._correlation_room(tick, user_id, symbol, nav, fresh=True)
        if not room.ok:
            return room.reasons
        remaining = room.remaining_usd
        if remaining is None or notional <= remaining + _ROOM_USD_EPS:
            return ()
        return (f"{correlation_label(room)}不足，送出前再驗未通過",)

    async def _send_entry_card(
        self,
        tick: _Tick,
        user_id: int,
        request: SignalRequest,
        funding: _EntryFunding,
        plan: EntryFundingPlan,
        buy_shares: int,
        *,
        price: float,
        event_kind: str,
        channel: str,
        reasons: tuple[str, ...],
        payload: dict[str, Any],
        diag: dict[str, Any],
        embed: Any,
        dedup_key: str,
        on_sent: Callable[[], Awaitable[None]],
        tier: PositionTier = PositionTier.TIER1_ATTACK,
        is_upgrade: bool = False,
    ) -> Optional[GateDecision]:
        """過個股槽位與主題／板塊額度檢查後先記資金指令帳本再送卡；卡片未送達即撤銷。

        `price` 為定股用的每股價格。回傳 None 代表未送卡。
        """
        symbol = request.symbol
        assert symbol is not None  # 進場卡一定帶標的
        refusal: Optional[str] = None
        room_refusal: tuple[str, ...] = ()
        # 新倉與加碼都檢查；已計入槽位的標的本就放行
        slot = await check_stock_slot(user_id, symbol, tier, is_upgrade=is_upgrade)
        if slot.allowed and tier != PositionTier.TIER1_ATTACK:
            # 非 Tier 1 另須通過 Tier 1 檢查：既有 Tier 2 持倉或待登記卡的標的不得改走探針
            slot = await check_stock_slot(user_id, symbol)
        if not slot.allowed:
            refusal = slot.reason
        elif (
            tier != PositionTier.TIER1_ATTACK
            and await has_pending_card(user_id, symbol) is not False
        ):
            refusal = "已有待登記進場卡"
        elif any(
            leg.card_id == dedup_key for leg in funding.allocation.funding_ledger.legs
        ):
            refusal = "本卡今日已發出資金指令，不重複出卡"
        elif room_refusal := await self._room_refusal(
            tick, user_id, symbol, funding.account.nav, buy_shares * price
        ):
            pass
        elif not await record_funding_instruction(
            user_id,
            tick.trade_date,
            dedup_key,
            funding_orders(symbol, plan, buy_shares),
            ledger_quantities(funding.account),
        ):
            refusal = "資金指令無法記錄（他卡指令尚未反映或寫入失敗），不出卡"
        if refusal is not None or room_refusal:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                room_refusal if refusal is None else (refusal,),
                diag,
                event_kind=event_kind,
                channel=channel,
            )
            return None

        delivered = False

        async def _on_sent() -> None:
            nonlocal delivered
            delivered = True
            await on_sent()

        async def _release_if_undelivered() -> None:
            if not delivered and not await release_funding_instruction(
                user_id, tick.trade_date, dedup_key
            ):
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 資金帳本撤銷失敗（今日維持阻擋）"
                )

        # `notify()` 的例外在 `_gate_and_record` 內攔下並視為已交付（保留帳本）；
        # 傳到這裡的一般例外若尚未交付即撤銷，取消（CancelledError）則保留
        try:
            decision = await self.host._gate_and_record(
                tick,
                user_id,
                request,
                event_kind=event_kind,
                reasons=reasons,
                payload=payload,
                channel=channel,
                embed=embed,
                notif_channel="push_engine_p1_entry",
                dedup_key=dedup_key,
                on_sent=_on_sent,
            )
        except Exception:
            await _release_if_undelivered()
            raise
        await _release_if_undelivered()
        return decision

    async def _cached_trading_day_flag(
        self,
        cache: BoundedCache,
        trade_date: date,
        check_fn: Callable[[date], bool],
    ) -> bool:
        """依交易日快取週首／週尾交易日判斷；例外不快取，下輪重試。"""
        key = trade_date.isoformat()
        if key in cache:
            return bool(cache[key])
        result = bool(await asyncio.to_thread(check_fn, trade_date))
        cache[key] = result
        return result

    # ── Tier 1／第 0 段探針／RS 龍頭零股／通道 4 盤中自選掃描 ────────────────────────────────────
    async def phase_ch1(self, tick: _Tick) -> None:
        if not self.host._in_regular_session(tick):
            return
        in_confirm = is_within(tick.now_et, CONFIRMATION_WINDOW_ET)
        in_tail = is_within(tick.now_et, TAIL_WINDOW_ET)
        if not in_confirm and not in_tail:
            return

        hy = await self.host._hy_oas_state(tick)
        regime = tick.regime_decision
        if regime is None:
            inputs = await self.host._regime_inputs(tick)
            unlock = await self.host._unlock_allowed(tick.now_et)
            regime = route_regime(
                inputs.spy_spot if inputs else None,
                inputs.gamma_flip if inputs else None,
                inputs.vix if inputs else None,
                inputs.vts_ratio if inputs else None,
                None if unlock is None else (not unlock),
                hy_oas_tier=hy.effective_tier,
                hy_oas_hysteresis_locked=hy.hysteresis_locked,
                hy_oas_available=hy.data_available,
                buffer=inputs.buffer if inputs else None,
            )
            regime = await apply_live_regime_state(
                regime,
                vts_ratio=inputs.vts_ratio if inputs else None,
                now=tick.now_et,
            )
            tick.regime_decision = regime
        tick.regime = regime.regime

        if in_tail and not regime.allow_channel2:
            return
        entry_open = (
            regime.allow_channel1 or regime.allow_channel3 or regime.allow_channel4
        )
        # 跨層閘門下 Tier 1／RS 龍頭零股／通道 4 全關時仍須評估 Tier 2
        if in_confirm and not (entry_open or regime.cross_tier_gate):
            return

        try:
            rows = await asyncio.to_thread(get_all_watchlist)
            watchers: dict[str, set[int]] = {}
            for uid, sym, _ in rows:
                symbol = str(sym or "").upper()
                if symbol and symbol not in _EXCLUDED:
                    watchers.setdefault(symbol, set()).add(int(uid))
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取自選清單失敗，本輪中止: {exc}")
            return

        if not watchers:
            return
        all_watcher_uids = [uid for uids in watchers.values() for uid in uids]
        enabled_uids = set(await filter_scanner_users(all_watcher_uids, "push_engine"))
        watchers = {
            symbol: kept
            for symbol, uids in watchers.items()
            if (kept := uids & enabled_uids)
        }
        if not watchers:
            return

        if in_tail:
            selected_ch2 = self._select_ch2_symbols(sorted(watchers), tick.grid_et)
            if not selected_ch2:
                return
            for symbol in selected_ch2:
                try:
                    snap = await self._load_snapshot(
                        tick, symbol, include_ch2_inputs=True
                    )
                    if snap is None:
                        continue
                    self._track_preflip(tick.trade_date, symbol, snap, drop=False)
                    await self._ch2_symbol(
                        tick, symbol, sorted(watchers[symbol]), regime, snap
                    )
                except Exception:
                    logger.exception(f"[PushEngineDryRun] {symbol} CH2 評估失敗")
            return

        selected = self._select_symbols(sorted(watchers), tick.grid_et)
        if not selected:
            return
        snapshots: dict[str, Ch1MarketSnapshot] = {}
        candidates: list[Ch1ScoreInputs] = []
        for symbol in selected:
            try:
                snap = await self._load_snapshot(tick, symbol)
                if snap is None:
                    continue
                self._track_preflip(tick.trade_date, symbol, snap, drop=True)
                liquidity: Optional[bool] = None
                if snap.spot is not None and is_mid_price(snap.spot):
                    liquidity = await load_option_liquidity(
                        symbol, snap.spot, tick.trade_date
                    )
                candidates.append(
                    Ch1ScoreInputs(
                        symbol=symbol,
                        spot=snap.spot,
                        call_wall=snap.call_wall,
                        momentum=snap.momentum,
                        net_gex=snap.net_gex,
                        option_liquidity_high=liquidity,
                    )
                )
                snapshots[symbol] = snap
            except Exception:
                logger.exception(f"[PushEngineDryRun] {symbol} 確認期快照讀取失敗")
        ranked = rank_ch1_candidates(candidates)
        for score in ranked if entry_open else ():
            symbol = score.symbol
            try:
                await self._emit_preflip_cards(
                    tick, symbol, sorted(watchers[symbol]), regime, snapshots[symbol]
                )
            except Exception:
                logger.exception(f"[PushEngineDryRun] {symbol} 前哨觀察卡發送失敗")
            try:
                if regime.allow_channel1:
                    await self._ch1_symbol(
                        tick,
                        symbol,
                        sorted(watchers[symbol]),
                        regime,
                        snapshots[symbol],
                        score,
                    )
                else:
                    await self._ch3_symbol(
                        tick,
                        symbol,
                        sorted(watchers[symbol]),
                        regime,
                        snapshots[symbol],
                        score,
                    )
            except Exception:
                logger.exception(f"[PushEngineDryRun] {symbol} 確認期評估失敗")
        # Tier 2 排在 Tier 1／RS 龍頭零股／通道 4 之後：全部標的評估完才開始，額度先給既有通道
        for score in ranked:
            symbol = score.symbol
            try:
                await self._tier2.evaluate_symbol(
                    tick, symbol, sorted(watchers[symbol]), regime, snapshots[symbol]
                )
            except Exception:
                logger.exception(f"[PushEngineDryRun] {symbol} Tier 2 評估失敗")
        # 新股輕倉事件例外排在既有通道與 Tier 2 之後；前置快速篩選確保一般股票零額外查詢
        for score in ranked:
            symbol = score.symbol
            try:
                await self._ipo_event.evaluate_symbol(
                    tick, symbol, sorted(watchers[symbol]), regime, snapshots[symbol]
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] {symbol} 新股輕倉事件例外評估失敗"
                )

    def _reset_preflip(self, day: date) -> None:
        if day != self._preflip_day:
            self._preflip_day = day
            self._preflip_pool.clear()
            self._preflip_qualified_at.clear()

    def _track_preflip(
        self, day: date, symbol: str, snap: Ch1MarketSnapshot, *, drop: bool
    ) -> None:
        """前哨命中即入池。

        移出條件：`drop`（本次快照會走確認期評估）時現價站上 Flip，或資料齊全但不再
        符合前哨條件；最近一次命中起超過 `PREFLIP_POOL_TTL`（60 分鐘）；換日。
        資料缺漏（含現價或 Flip 非有限值、≤ 0）者留池至 TTL 到期。
        """
        self._reset_preflip(day)
        spot, flip, d = snap.spot, snap.stock_gamma_flip, snap.momentum.d
        if (
            pre_flip_watch(spot=spot, effective_gamma_flip=flip, d_momentum=d)
            is not None
        ):
            self._preflip_pool.add(symbol)
            self._preflip_qualified_at[symbol] = snap.now_et
            return
        if not drop or spot is None or flip is None:
            return
        if not all(math.isfinite(v) and v > 0 for v in (spot, flip)):
            return
        complete = d is not None and math.isfinite(d)
        if spot > flip or complete:
            self._evict_preflip(symbol)

    def _evict_preflip(self, symbol: str) -> None:
        self._preflip_pool.discard(symbol)
        self._preflip_qualified_at.pop(symbol, None)

    def _expire_preflip(self, now_et: datetime) -> None:
        expired = [
            symbol
            for symbol, qualified_at in self._preflip_qualified_at.items()
            if now_et - qualified_at > PREFLIP_POOL_TTL
        ]
        for symbol in expired:
            self._evict_preflip(symbol)

    def _select_symbols(self, symbols: list[str], now_et: datetime) -> list[str]:
        """每輪最多 12 檔：前哨池（最多 3 檔、不受 15 分鐘限制）在前，其餘到期標的輪轉。"""
        self._reset_preflip(now_et.date())
        self._expire_preflip(now_et)
        pooled: list[tuple[float, str]] = []
        due: list[str] = []
        for symbol in symbols:
            last = self._last_eval.get(symbol)
            if symbol in self._preflip_pool:
                pooled.append((0.0 if last is None else last.timestamp(), symbol))
            elif _is_due(last, now_et, CH1_EVAL_INTERVAL):
                due.append(symbol)
        priority = [
            symbol
            for _, symbol in sorted(pooled)[
                : min(PREFLIP_MAX_SYMBOLS_PER_TICK, CH1_MAX_SYMBOLS_PER_TICK)
            ]
        ]
        after = [s for s in due if s > self._cursor]
        before = [s for s in due if s <= self._cursor]
        rotated = (after + before)[: CH1_MAX_SYMBOLS_PER_TICK - len(priority)]
        selected = priority + rotated
        for symbol in selected:
            self._last_eval[symbol] = now_et
        if rotated:
            self._cursor = rotated[-1]
        return selected

    def _recent_skew(
        self, symbol: str, now_et: datetime
    ) -> Optional[tuple[datetime, Optional[float], Optional[str]]]:
        """同一 ET 日且未滿 SKEW_REFRESH_INTERVAL（扣容差）的 Skew 紀錄；否則 None（應重算）。"""
        entry: Optional[tuple[datetime, Optional[float], Optional[str]]] = (
            self._skew_cache.get(symbol)
        )
        if entry is None:
            return None
        computed_at = entry[0]
        if (
            computed_at.date() != now_et.date()
            or not timedelta(0)
            <= now_et - computed_at
            < SKEW_REFRESH_INTERVAL - EVAL_DUE_SLACK
        ):
            return None
        return entry

    def _select_ch2_symbols(self, symbols: list[str], now_et: datetime) -> list[str]:
        """尾盤 CH2 輪轉：到期（≥ 10 分鐘，容差 60 秒）標的中取最多 12 檔。"""
        due: list[str] = []
        for symbol in symbols:
            last = self._last_eval_ch2.get(symbol)
            if _is_due(last, now_et, CH2_EVAL_INTERVAL):
                due.append(symbol)
        after = [s for s in due if s > self._cursor_ch2]
        before = [s for s in due if s <= self._cursor_ch2]
        selected = (after + before)[:CH2_MAX_SYMBOLS_PER_TICK]
        for symbol in selected:
            self._last_eval_ch2[symbol] = now_et
        if selected:
            self._cursor_ch2 = selected[-1]
        return selected

    async def _load_snapshot(
        self, tick: _Tick, symbol: str, *, include_ch2_inputs: bool = False
    ) -> Optional[Ch1MarketSnapshot]:
        # 每次 Skew 即時計算都會寫入 sentiment_history：每檔每 SKEW_REFRESH_INTERVAL 至多一次
        cached = None if include_ch2_inputs else self._recent_skew(symbol, tick.grid_et)
        try:
            if include_ch2_inputs:
                coro = load_ch1_market_snapshot(
                    symbol, tick.now_et, include_skew=False, include_ch2_inputs=True
                )
            elif cached is not None:
                coro = load_ch1_market_snapshot(symbol, tick.now_et, include_skew=False)
            else:
                # 先記錄嘗試時刻：逾時或失敗同樣不在間隔內重算（百分位維持缺值）
                self._skew_cache[symbol] = (tick.grid_et, None, None)
                coro = load_ch1_market_snapshot(symbol, tick.now_et, include_skew=True)
            snap = await asyncio.wait_for(
                coro,
                timeout=CH1_SNAPSHOT_TIMEOUT_SECONDS,
            )
            if include_ch2_inputs:
                return snap
            if cached is None:
                self._skew_cache[symbol] = (
                    tick.grid_et,
                    snap.skew_percentile,
                    snap.skew_percentile_source,
                )
                return snap
            _, percentile, source = cached
            gaps = snap.data_gaps
            if percentile is None:
                gaps = (*gaps, "Skew 百分位缺失")
            return replace(
                snap,
                skew_percentile=percentile,
                skew_percentile_source=source,
                data_gaps=gaps,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] {symbol} 市場快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                None,
                symbol,
                ("市場快照讀取逾時（fail-closed）",),
                {"data_gaps": ["市場快照讀取逾時"]},
                event_kind=EVENT_CH2 if include_ch2_inputs else EVENT_CH1,
                channel="STAGE0" if include_ch2_inputs else "CH1",
            )
            return None

    async def _ch1_symbol(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
        score: Ch1Score,
    ) -> None:
        # 模組層匯入會踩到既有匯入環，故延遲匯入
        from services.calendar_service import calendar_service

        spot = float("nan") if snap.spot is None else snap.spot
        raw_uoa = await _load_uoa_cache(symbol)
        has_heavy_put_bto = _has_heavy_put_bto(raw_uoa)
        updated_caps = await self._persist_intraday_sto_caps(
            tick, symbol, snap, raw_uoa=raw_uoa
        )
        if updated_caps != snap.sto_cap_records:
            snap = replace(snap, sto_cap_records=updated_caps)
        try:
            await self._emit_sto_cap_cards(tick, symbol, users, regime, snap)
        except Exception:
            logger.exception(f"[PushEngineDryRun] {symbol} STO 警示卡整體發送失敗")
        pin = _classify_pin(snap, tick, spot)
        try:
            strict = await calendar_service.lookup_next_earnings_date_strict(symbol)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} 財報日查詢失敗: {exc}")
            await self._info(
                tick,
                None,
                symbol,
                ("財報日查詢失敗（fail-closed）",),
                _diagnostics(snap, pin, earnings=None),
            )
            return
        earnings = _earnings_date(strict, snap.earnings_date, tick.trade_date)
        for user_id in users:
            try:
                await self._ch1_user(
                    tick,
                    user_id,
                    symbol,
                    snap,
                    pin,
                    earnings,
                    regime,
                    spot,
                    score,
                    has_heavy_put_bto=has_heavy_put_bto,
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH1 評估失敗"
                )

    async def _emit_sto_cap_cards(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
    ) -> None:
        """今日偵測的 DTE≥5 STO 暫定封頂警示 → P2 觀察卡（不計額度、不改狀態）。"""
        recs = [
            r
            for r in snap.sto_cap_records
            if r.status == "PROVISIONAL_CAP_WARNING"
            and r.detected_trade_date == tick.date_text
        ]
        for rec in recs:
            evaluation = EntryEvaluation(
                channel="CH1",
                symbol=symbol,
                status="WATCH",
                priority="P2",
                stage=None,
                target_shares=0,
                target_capital_pct=None,
                entry_price=None,
                stop_price=None,
                risk_per_share=None,
                reward_per_share=None,
                rr=None,
                max_loss_pct_nav=None,
                max_pain_premium_pct=None,
                breakout_wall=None,
                new_call_wall=None,
                reasons=(),
                notes=(
                    rec.reason,
                    "確認為硬封頂後將納入 Tier 1／RS 龍頭零股／通道 4 上檔空間",
                ),
                watch_kind="STO_PROVISIONAL_CAP",
                sto_cap_status="PROVISIONAL_CAP_WARNING",
                sto_cap_strike=rec.strike,
            )
            for user_id in users:
                key = f"{tick.date_text}:{user_id}:{symbol}:{rec.expiry}:{rec.strike:g}"
                if key in self._sto_cap_card_sent:
                    continue
                try:
                    profile = await self.host._entry_profile(tick, user_id, regime)
                    card = build_p2_card(evaluation, tick.now_et, profile=profile)
                    decision = await self.host._gate_and_record(
                        tick,
                        user_id,
                        SignalRequest(
                            "P2",
                            "NEW_POSITION",
                            symbol,
                            "STO_CAP",
                            scope=f"{rec.expiry}|{rec.strike:g}",
                        ),
                        event_kind=EVENT_CH1,
                        reasons=evaluation.notes,
                        payload={"card": card.to_dict()},
                        channel="STO_CAP",
                        embed=build_push_p2_embed(card),
                        notif_channel="push_engine_p2_watch",
                        dedup_key=(
                            f"push_live_sto_p2_{user_id}_{symbol}_"
                            f"{rec.expiry}_{rec.strike:g}_{tick.date_text}"
                        ),
                    )
                except CardRefused as exc:
                    logger.warning(
                        f"[PushEngineDryRun] {symbol} STO 警示卡拒絕出卡: {exc}"
                    )
                    continue
                except Exception:
                    logger.exception(
                        f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} STO 警示卡發送失敗"
                    )
                    continue
                if decision.allowed:
                    self._sto_cap_card_sent[key] = True

    async def _emit_preflip_cards(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
    ) -> None:
        """前哨命中且通道 4 可用時，每人每標的每日一張 P2 觀察卡（不計額度）。"""
        spot, flip = snap.spot, snap.stock_gamma_flip
        if regime.allow_channel4 is not True or spot is None or flip is None:
            return
        hit = pre_flip_watch(
            spot=spot, effective_gamma_flip=flip, d_momentum=snap.momentum.d
        )
        if hit is None:
            return
        try:
            card = build_preflip_watch_card(symbol, hit, spot, flip, tick.now_et)
        except CardRefused as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} 前哨觀察卡拒絕出卡: {exc}")
            return
        for user_id in users:
            key = f"{tick.date_text}:{user_id}:{symbol}"
            if key in self._preflip_card_sent:
                continue
            try:
                decision = await self.host._gate_and_record(
                    tick,
                    user_id,
                    SignalRequest("P2", "NEW_POSITION", symbol, "PRE_FLIP"),
                    event_kind=EVENT_CH1,
                    reasons=card.lines,
                    payload={"card": card.to_dict()},
                    channel="PRE_FLIP",
                    embed=build_push_p2_embed(card),
                    notif_channel="push_engine_p2_watch",
                    dedup_key=f"push_live_preflip_p2_{user_id}_{symbol}_{tick.date_text}",
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 前哨觀察卡發送失敗"
                )
                continue
            if decision.allowed:
                self._preflip_card_sent[key] = True

    async def _persist_intraday_sto_caps(
        self,
        tick: _Tick,
        symbol: str,
        snap: Ch1MarketSnapshot,
        *,
        raw_uoa: Any = _UOA_UNLOADED,
    ) -> tuple[StoCapRecord, ...]:
        """階段 1：正規盤讀取 `uoa_{SYM}`，將 STO Call 物理封頂候選寫入狀態機。"""
        if not self.host._in_regular_session(tick):
            return snap.sto_cap_records
        if (
            not getattr(snap, "sto_cap_records_ok", True)
            or "STO 封頂狀態讀取失敗" in snap.data_gaps
        ):
            logger.warning(
                f"[PushEngineDryRun] {symbol} STO 封頂狀態讀取失敗，略過盤中初檢寫入（fail-closed）"
            )
            return snap.sto_cap_records
        if raw_uoa is _UOA_UNLOADED:
            raw_uoa = await _load_uoa_cache(symbol)
        candidates = _extract_sto_candidates(raw_uoa)
        if not candidates:
            return snap.sto_cap_records

        existing_map: dict[tuple[str, float, str], StoCapRecord] = {
            _sto_cap_key(rec): rec for rec in snap.sto_cap_records
        }
        persisted: dict[tuple[str, float, str], StoCapRecord] = {}
        for entry in candidates:
            if is_uoa_direction_flipped(entry):
                continue
            opt_type = (
                str(entry.get("type") or entry.get("opt_type") or "").strip().upper()
            )
            if opt_type != "CALL":
                continue
            action = str(entry.get("action") or "").upper()
            if "STO" not in action:
                continue
            if (
                entry.get("structure_leg") is True
                or entry.get("spread_role") == "SHORT_LEG"
                or entry.get("structure") == "STRADDLE"
            ):
                continue

            strike = _parse_pos_float(entry.get("strike"))
            expiry = str(entry.get("expiry") or "").strip()
            if strike is None or not expiry:
                continue
            try:
                exp_date = date.fromisoformat(expiry)
            except ValueError:
                continue

            sto_vol = _parse_nonneg_int(
                entry.get("volume") if "volume" in entry else entry.get("sto_volume")
            )
            prev_oi = _parse_nonneg_int(
                entry.get("oi") if "oi" in entry else entry.get("prev_day_oi")
            )
            if sto_vol is None or prev_oi is None:
                continue

            has_bucket = bool(entry.get("sto_dte_bucket"))
            ratio_raw = entry.get("ratio")
            ratio_val: Optional[float] = (
                float(ratio_raw)
                if isinstance(ratio_raw, numbers.Real)
                and not isinstance(ratio_raw, bool)
                and math.isfinite(float(ratio_raw))
                else (sto_vol / prev_oi if prev_oi > 0 else None)
            )
            if sto_vol <= 0:
                continue
            if not has_bucket and (ratio_val is None or ratio_val < 0.8):
                continue

            dte_val = _parse_nonneg_int(entry.get("dte"))
            if dte_val is None:
                if exp_date < tick.trade_date:
                    continue
                dte_val = (exp_date - tick.trade_date).days

            key = (expiry, round(strike, 4), "CALL")
            existing = existing_map.get(key)
            if existing is not None and existing.status in (
                "PENDING_NEXT_DAY_OI",
                "CONFIRMED_HARD_CAP",
                "CLEARED",
            ):
                continue

            try:
                rec = create_intraday_sto_cap(
                    symbol=symbol,
                    expiry=expiry,
                    strike=strike,
                    dte=dte_val,
                    sto_volume=sto_vol,
                    prev_day_oi=prev_oi,
                    detected_trade_date=tick.date_text,
                    opt_type="CALL",
                )
                await push_state.upsert_sto_cap(MODE, rec)
                persisted[key] = rec
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] {symbol} STO 封頂初檢寫入失敗 ({expiry} {strike}): {exc}"
                )

        if not persisted:
            return snap.sto_cap_records
        merged = dict(existing_map)
        merged.update(persisted)
        return tuple(merged.values())

    async def _info(
        self,
        tick: _Tick,
        user_id: Optional[int],
        symbol: str,
        reasons: tuple[str, ...],
        diag: dict[str, Any],
    ) -> bool:
        return await self._info_channel(
            tick,
            user_id,
            symbol,
            reasons,
            diag,
            event_kind=EVENT_CH1,
            channel="CH1",
        )

    async def _info_channel(
        self,
        tick: _Tick,
        user_id: Optional[int],
        symbol: str,
        reasons: tuple[str, ...],
        diag: dict[str, Any],
        *,
        event_kind: str,
        channel: str,
    ) -> bool:
        return await self.host._record(
            tick,
            user_id=user_id,
            event_kind=event_kind,
            verdict=VERDICT_INFO,
            reasons=reasons,
            symbol=symbol,
            channel=channel,
            payload={"diagnostics": diag},
        )

    async def _regime_b_portfolio_state(
        self,
        tick: _Tick,
        user_id: int,
        positions: Sequence[push_state.EnginePosition],
        nav: Optional[float],
    ) -> _RegimeBPortfolioState:
        """組裝體制 B 合併風控狀態（既有部位 + 本輪同 tick 保留額度 + STOP 委託虧損）。"""
        db_stage0 = [
            p
            for p in positions
            if p.channel == push_state.CHANNEL_STAGE0
            and (p.shares is None or p.shares != 0)
        ]
        db_rs = [
            p
            for p in positions
            if p.channel == push_state.CHANNEL_RS_LEADER
            and (p.shares is None or p.shares != 0)
        ]
        res_stage0 = tick.stage0_reserved.get(user_id, [])
        res_rs = tick.rs_leader_reserved.get(user_id)
        res_stops = tick.regime_b_stop_loss_reserved.get(user_id, [])

        stage0_list: list[tuple[str, float]] = []
        stage0_valid = True
        for pos in db_stage0:
            pct = _position_capital_pct(pos, nav)
            if pct is None:
                stage0_valid = False
                stage0_list.append((pos.symbol.upper(), float("nan")))
            else:
                stage0_list.append((pos.symbol.upper(), pct))
        for sym, pct in res_stage0:
            stage0_list.append((sym.upper(), pct))
        active_stage0 = tuple(stage0_list)
        stage0_pcts = tuple(p for _, p in active_stage0) if stage0_valid else None

        rs_leader_active_ticker: Optional[str] = None
        rs_leader_pct: Optional[float] = 0.0
        if db_rs:
            rs_pos = sorted(db_rs, key=lambda p: p.symbol)[0]
            rs_leader_active_ticker = rs_pos.symbol.upper()
            rs_leader_pct = _position_capital_pct(rs_pos, nav)
        elif res_rs is not None:
            rs_leader_active_ticker = res_rs[0].upper()
            rs_leader_pct = res_rs[1]

        db_regime_b = [*db_stage0, *db_rs]
        open_stop_loss_pcts: Optional[tuple[Optional[float], ...]]
        if not db_regime_b:
            open_stop_loss_pcts = tuple(res_stops)
        else:
            try:
                orders = await asyncio.to_thread(get_all_active_orders)
            except Exception as exc:
                logger.warning(
                    f"[PushEngineDryRun] 讀取使用者 {user_id} 委託單失敗，體制 B 停損總額視為未知（fail-closed）: {exc}"
                )
                open_stop_loss_pcts = None
            else:
                nav_val = _parse_pos_float(nav)
                db_stops: list[Optional[float]] = []
                for pos in db_regime_b:
                    shares = _parse_pos_float(pos.shares)
                    avg_cost = _parse_pos_float(pos.avg_cost)
                    if shares is None or avg_cost is None or nav_val is None:
                        db_stops.append(None)
                        continue
                    sym_u = pos.symbol.upper()
                    covered_qty = 0.0
                    stop_prices: list[float] = []
                    for order in orders:
                        try:
                            order_uid = int(order["user_id"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if order_uid != user_id:
                            continue
                        if str(order.get("symbol") or "").upper() != sym_u:
                            continue
                        if str(order.get("side") or "").upper() != "SELL":
                            continue
                        if str(order.get("order_type") or "").upper() not in (
                            "STOP",
                            "STOP_LIMIT",
                        ):
                            continue
                        stop_p = _parse_pos_float(order.get("stop_price"))
                        qty_p = _parse_pos_float(order.get("quantity"))
                        if stop_p is None or qty_p is None:
                            continue
                        covered_qty += qty_p
                        stop_prices.append(stop_p)
                    if not stop_prices or covered_qty + 1e-9 < shares:
                        db_stops.append(None)
                        continue
                    worst_stop = min(stop_prices)
                    loss_pct = (
                        max(0.0, avg_cost - worst_stop) * shares / nav_val * 100.0
                    )
                    db_stops.append(loss_pct)
                open_stop_loss_pcts = tuple([*db_stops, *res_stops])

        return _RegimeBPortfolioState(
            active_stage0=active_stage0,
            stage0_pcts=stage0_pcts,
            rs_leader_active_ticker=rs_leader_active_ticker,
            rs_leader_pct=rs_leader_pct,
            open_stop_loss_pcts=open_stop_loss_pcts,
        )

    async def _ch1_user(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        snap: Ch1MarketSnapshot,
        pin: PinNoiseResult,
        earnings: Optional[date],
        regime: RegimeDecision,
        spot: float,
        score: Ch1Score,
        *,
        has_heavy_put_bto: bool = False,
    ) -> None:
        base = _diagnostics(snap, pin, earnings=earnings)
        try:
            positions = await asyncio.to_thread(
                push_state.get_engine_positions, user_id, MODE
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取引擎持倉失敗 ({user_id}): {exc}")
            await self._info(
                tick, user_id, symbol, ("引擎持倉讀取失敗（fail-closed）",), base
            )
            return
        held_stage = next(
            (p.stage for p in positions if p.symbol.upper() == symbol), None
        )
        try:
            account = await asyncio.wait_for(
                load_account_snapshot(
                    self.host.bot, user_id, symbols=[symbol], need_nav=False
                ),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info(
                tick, user_id, symbol, ("帳戶快照讀取逾時（fail-closed）",), base
            )
            return
        held_qty = account.held_qty.get(symbol)
        if held_qty is None:
            await self._info(
                tick, user_id, symbol, ("實際持倉未知（fail-closed）",), base
            )
            return
        add_on: Optional[_AddOn] = None
        if held_qty != 0:
            ledgers: list[_AddOnLedger] = []
            add_on, refusal = await _check_add_on(
                tick,
                user_id,
                symbol,
                positions,
                held_qty,
                snap,
                spot,
                ledgers,
                self.host,
                regime,
            )
            if add_on is None:
                await self._info(tick, user_id, symbol, refusal, base)
                if ledgers:
                    await self._breakeven_reminder(
                        tick,
                        user_id,
                        symbol,
                        positions,
                        ledgers[0],
                        held_qty,
                        spot,
                        base,
                    )
                return

        inputs = Ch1Inputs(
            symbol=symbol,
            spot=spot,
            atr_15m=snap.atr_15m,
            call_wall=snap.call_wall,
            sto_cap_price=None,
            structure_invalidation=snap.structure_invalidation,
            stock_gamma_flip=snap.stock_gamma_flip,
            skew_percentile=snap.skew_percentile,
            call_wall_reanchored_up=False,
            uoa_call_sweep_ladder=False,
            momentum=snap.momentum,
            max_pain=snap.max_pain,
            earnings_date=earnings,
            quality=DataQuality(
                max_pain_degraded=snap.max_pain_degraded,
                using_cached_data=snap.gex_is_stale,
                gex_age_minutes=snap.gex_age_minutes,
                micro_15m_available=snap.atr_15m is not None,
            ),
            held_stage=held_stage,
            volume_breakout=snap.volume_breakout,
            prev_call_wall=snap.prev_call_wall,
            gex_profile=snap.gex_profile,
            pin_noise=pin,
            retest_old_wall=snap.retest_old_wall,
            sto_cap_records=snap.sto_cap_records,
            session_vwap=snap.session_vwap,
            has_heavy_put_bto=has_heavy_put_bto,
        )
        if add_on is not None:
            wall = add_on.original_wall
            inputs = replace(
                inputs,
                held_shares=math.ceil(held_qty),
                stage1_avg_cost=add_on.avg_cost,
                total_avg_cost=add_on.avg_cost,
                original_call_wall=wall,
                new_call_wall=snap.call_wall,
                volume_breakout=wall is not None,
                old_wall_flipped_to_support=is_max_positive_support(
                    snap.gex_profile, wall, spot
                ),
                merged_stop_price=add_on.registered_stop,
            )
        profile = await self.host._entry_profile(tick, user_id, regime)
        # 牆位以外的閘門全過時才載入 DTE>=5 CallWall；否則必定否決，沿用近月牆記錄
        entry_wall: Optional[EntryWall] = None
        if ch1_needs_room_wall(inputs, regime, tick.now_et, profile=profile):
            entry_wall = await load_entry_call_wall(symbol, spot, tick.trade_date)
            inputs = replace(
                inputs,
                use_room_wall=True,
                room_wall=entry_wall.call_wall,
                room_wall_gap=entry_wall.gap,
            )
        evaluation = _evaluate_with_profile(inputs, regime, tick.now_et, profile)
        diag = _diagnostics(snap, pin, earnings=earnings, evaluation=evaluation)
        diag.update(_wall_diag(entry_wall))
        wall_basis = None if entry_wall is None else entry_wall.basis
        diag["ch1_score"] = {
            "score": score.score,
            "base_score": score.base_score,
            "mid_price_bonus": score.mid_price_bonus,
            "mid_price": score.mid_price,
            "option_liquidity_high": score.option_liquidity_high,
        }
        if evaluation.status == "ENTRY":
            await self._ch1_entry(
                tick,
                user_id,
                evaluation,
                snap,
                diag,
                profile,
                positions,
                add_on,
                regime=regime,
                wall_basis=wall_basis,
            )
        elif add_on is not None:
            # 持股標的的非 ENTRY 結果只記錄：不出 P2、不做影子評估、不評估通道 4
            await self._info(
                tick,
                user_id,
                symbol,
                evaluation.reasons or evaluation.notes or ("加碼條件未成立",),
                diag,
            )
        else:
            if evaluation.status == "WATCH":
                await self._ch1_watch(
                    tick, user_id, evaluation, pin, diag, profile, wall_basis
                )
            else:
                shadow: Optional[dict[str, Any]] = None
                if evaluation.status == "VETOED":
                    shadow = self._shadow(tick, inputs, regime, profile)
                    diag["shadow"] = shadow
                logged = await self._info(
                    tick, user_id, symbol, evaluation.reasons, diag
                )
                if (
                    logged
                    and shadow is not None
                    and shadow.get("status") == "WATCH"
                    and shadow.get("watch_kind") == "PIN_NOISE"
                ):
                    try:
                        await self._add_reeval_item(tick, symbol, pin)
                    except Exception as exc:
                        logger.warning(
                            f"[PushEngineDryRun] {symbol} 影子重估清單寫入失敗: {exc}"
                        )
            if regime.allow_channel4:
                await self._ch4_entry_eval(
                    tick,
                    user_id,
                    symbol,
                    snap,
                    pin,
                    earnings,
                    regime,
                    spot,
                    positions,
                    profile,
                )

    def _shadow(
        self,
        tick: _Tick,
        inputs: Ch1Inputs,
        regime: RegimeDecision,
        profile: RegimeRiskProfile,
    ) -> dict[str, Any]:
        """假設 UOA 通過的影子評估；純計算診斷欄位，絕不出卡或先寫重估清單。"""
        symbol = inputs.symbol
        try:
            result = _evaluate_with_profile(
                replace(inputs, uoa_call_sweep_ladder=True),
                regime,
                tick.now_et,
                profile,
            )
            return {
                "assumption": SHADOW_ASSUMPTION,
                # 影子評估不另外載入期權鏈：未載入時以近月牆計算，供分析時區分
                "wall_basis": "DTE5" if inputs.use_room_wall else "NEAR",
                "status": result.status,
                "stage": result.stage,
                "entry_kind": result.entry_kind,
                "watch_kind": result.watch_kind,
                "slow_bull_exempt": result.slow_bull_exempt,
                "rr": _json_safe(result.rr),
                "reasons": list(result.reasons),
                "retest": _retest_dict(result),
            }
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} CH1 影子評估失敗: {exc}")
            return {"assumption": SHADOW_ASSUMPTION, "error": True}

    async def _add_reeval_item(
        self, tick: _Tick, symbol: str, pin: PinNoiseResult
    ) -> None:
        """寫入重估清單；INSERT OR IGNORE，重複寫入不覆蓋既有狀態。"""
        await push_state.add_opex_reeval_item(
            MODE,
            symbol,
            _week_friday(tick.trade_date).isoformat(),
            tick.date_text,
            pin.weekly_call_wall,
            pin.ex_weekly_call_wall,
            _iso(pin.monthly_expiry),
        )

    async def _record_entry_card(
        self, tick: _Tick, user_id: int, card: push_state.EntryCard
    ) -> None:
        """把已送出的 P1 進場卡寫入帳本；失敗只記日誌，絕不拋出（推播已送達）。

        加碼卡（第 2／3 段）缺帳本列會重複出卡；Tier 2 卡缺帳本列則持股不會追蹤
        8/21 EMA 退場並被當成 Tier 1。兩者皆重試一次，仍失敗記 ERROR。
        """
        must_record = (
            card.stage >= 2 or card.position_tier == PositionTier.TIER2_HTF_PROBE.value
        )
        for attempt in range(2 if must_record else 1):
            try:
                await push_state.record_entry_card(user_id, MODE, card)
                return
            except Exception as exc:
                log = logger.error if must_record and attempt == 1 else logger.warning
                log(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {card.symbol} 進場卡帳本寫入失敗: {exc}"
                )

    def _entry_card_recorder(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        snap: Ch1MarketSnapshot,
        *,
        channel: str,
        stage: int,
        breakout_wall: Optional[float],
        ch4_path: Optional[str] = None,
        position_tier: Optional[str] = None,
    ) -> Callable[[], Awaitable[None]]:
        """建立 `_gate_and_record(on_sent=...)` 用的回呼：僅在 DM 實際交付後寫帳本。"""

        def _pos(value: object) -> Optional[float]:
            if (
                isinstance(value, bool)
                or not isinstance(value, numbers.Real)
                or not math.isfinite(value)
            ):
                return None
            return float(value)

        async def _on_sent() -> None:
            # 帳本紀錄於 DM 交付後才建構；建構失敗由 `_gate_and_record` 記錄，不影響 DM
            entry = _pos(evaluation.entry_price)
            if entry is None or entry <= 0:
                spot = _pos(snap.spot)
                entry = spot if spot is not None and spot > 0 else None
            stop = _pos(evaluation.stop_price)
            card = push_state.EntryCard(
                symbol=evaluation.symbol,
                channel=channel,
                stage=stage,
                sent_trade_date=tick.date_text,
                source=push_state.SOURCE_ENGINE_P1,
                ch4_path=ch4_path,
                entry_price=entry,
                stop_price=stop if stop is not None and stop > 0 else None,
                target_shares=evaluation.target_shares,
                call_wall_at_entry=_pos(snap.call_wall),
                put_wall_at_entry=_pos(snap.put_wall),
                breakout_wall=_pos(breakout_wall),
                entry_low=_pos(snap.intraday_low),
                position_tier=(
                    position_tier or push_state.default_position_tier(channel)
                ),
            )
            await self._record_entry_card(tick, user_id, card)

        return _on_sent

    async def _breakeven_reminder(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        positions: Sequence[push_state.EnginePosition],
        ledger: _AddOnLedger,
        held_qty: float,
        spot: float,
        diag: dict[str, Any],
    ) -> None:
        """浮盈已達保本下限而停損未上移時，送一張 P2 保護建議卡（不下單、不計額度）。

        呼叫端只在帳本與委託讀取成功時呼叫；缺首批卡、已通知過或 ATR 讀取失敗一律不出卡。
        不低於保本價的有效 STOP MARKET（單張或合計）已涵蓋全部持股時不出卡、不標記。
        """
        position = next((p for p in positions if p.symbol.upper() == symbol), None)
        first = ledger.first
        if (
            position is None
            or first is None
            or position.breakeven_notified_date is not None
        ):
            return
        avg = position.avg_cost
        if avg is not None and avg > 0:
            covered = sum(
                qty
                for price, qty in ledger.live_stops
                if price >= avg * BREAKEVEN_STOP_MULTIPLIER - 1e-9
            )
            if covered >= held_qty - 1e-9:
                return
        try:
            sizing = await asyncio.wait_for(
                load_entry_sizing_inputs(symbol, tick.trade_date),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 保本提醒 ATR 讀取失敗: {exc!r}"
            )
            return
        # 只取 `breakeven_ready`：它僅看部位與停損欄位，其餘欄位留空不影響
        gate = evaluate_add_on_gate(
            AddOnInputs(
                channel=position.channel,
                stage=position.stage,
                position_tier=position.position_tier,
                first_card_stage=first.stage,
                first_card_stop=first.stop_price,
                first_card_shares=first.target_shares,
                first_card_entry_price=first.entry_price,
                add_on_cards=ledger.cards,
                held_qty=held_qty,
                tracked_qty=position.shares,
                avg_cost=position.avg_cost,
                spot=spot,
                atr_1d=sizing.atr_1d,
                registered_stop=ledger.stop,
            )
        )
        if not gate.breakeven_ready:
            return
        stop_price = breakeven_stop_price(position.avg_cost)
        try:
            card = build_breakeven_reminder_card(
                symbol,
                shares=held_qty,
                avg_cost=position.avg_cost,
                spot=spot,
                stop_price=stop_price,
                registered_stop=ledger.stop,
                orders=ledger.order_summary,
                pending_add_on=ledger.pending,
                generated_at=tick.now_et,
            )
        except CardRefused as exc:
            await self._info(tick, user_id, symbol, (str(exc),), diag)
            return

        async def _on_sent() -> None:
            await mark_breakeven_notified(user_id, MODE, position, tick.date_text)

        await self.host._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                "P2", "EXIT", symbol, "CH1", position.stage, scope="BREAKEVEN"
            ),
            event_kind=EVENT_CH1,
            reasons=("浮盈已達保本下限：提醒將停損上移至保本價",),
            payload={"card": card.to_dict(), "diagnostics": diag},
            channel="CH1",
            embed=build_push_p2_embed(card),
            notif_channel="push_engine_p2_watch",
            dedup_key=(
                f"push_live_ch1_be_{user_id}_{symbol}_{position.stage}_{tick.date_text}"
            ),
            on_sent=_on_sent,
        )

    async def _ch1_entry(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        snap: Ch1MarketSnapshot,
        diag: dict[str, Any],
        profile: RegimeRiskProfile,
        positions: Sequence[push_state.EnginePosition] = (),
        add_on: Optional[_AddOn] = None,
        *,
        regime: Optional[RegimeDecision] = None,
        wall_basis: Optional[str] = None,
    ) -> None:
        symbol = evaluation.symbol
        stage = 1 if evaluation.stage is None else evaluation.stage
        try:
            funding = await self._entry_funding(tick, user_id, symbol)
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info(
                tick, user_id, symbol, ("帳戶快照讀取逾時（fail-closed）",), diag
            )
            return
        account = funding.account
        scenario = _note_cash_scenario(tick, user_id, account)
        counters = await self.host._daily_counters(tick, user_id)
        spot = float("nan") if snap.spot is None else snap.spot
        try:
            mdd_level: Optional[str]
            if stage >= 2:
                mdd_level = await _confirmed_mdd_level(user_id, tick)
            else:
                view = await mdd_guard_service.get_effective_mdd_view(
                    user_id, tick.trade_date
                )
                mdd_level = view.state
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} MDD 狀態讀取失敗: {exc}"
            )
            mdd_level = None
        if mdd_level == STATE_RED:
            await self._info(tick, user_id, symbol, ("MDD 紅燈鎖定：禁止新倉",), diag)
            return
        refusal: Optional[str] = None
        if stage >= 2:
            current = account.held_qty.get(symbol)
            if add_on is None:
                refusal = "加碼段未經加碼閘門放行（fail-closed）"
            elif mdd_level != STATE_NORMAL:
                refusal = "帳戶回撤非正常狀態，不加碼（fail-closed）"
            elif current is None or abs(current - add_on.held_qty) > 1e-9:
                refusal = "持股數在加碼判定期間改變（fail-closed）"
            elif stage == 2 and (
                evaluation.entry_kind == "RETEST"
                or add_on.original_wall is None
                or not spot > add_on.original_wall
            ):
                refusal = "第二段僅限現價高於原突破牆，不適用回踩（fail-closed）"
        elif add_on is not None:
            refusal = "持股標的不得出首批卡（fail-closed）"
        upgrade = add_on is not None and add_on.upgrade
        if refusal is None and upgrade and stage != 2:
            refusal = "Tier 2 升級僅限第二段加碼（fail-closed）"
        if refusal is not None:
            await self._info(tick, user_id, symbol, (refusal,), diag)
            return
        try:
            held = await asyncio.to_thread(_held_ch1_slots, user_id, symbol)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 使用者 {user_id} 槽位讀取失敗: {exc}")
            held = None
        slots_used = (
            None if held is None else held + tick.ch1_slots_reserved.get(user_id, 0)
        )
        limits = ch1_limits(mdd_level, profile=profile)
        target = evaluation.target_shares
        if stage == 1 and limits is not None:
            target = min(target, limits.stage1_shares)
        sizing = await self._size_entry_card(
            tick, user_id, evaluation, target, spot, account, profile, add_on=add_on
        )
        if sizing.limits is None:
            await self._info(tick, user_id, symbol, sizing.reasons, diag)
            return
        sized = sizing.evaluation
        check = evaluate_regime_a_capital(
            spot=spot,
            nav=account.nav,
            fund=funding.plan,
            slots_used=slots_used,
            mdd_level=mdd_level,
            buy_shares=target,
            profile=profile,
            single_name_cap_pct=sizing.limits.single_name_cap_pct,
            max_suggested_shares=0 if sized is None else sized.target_shares,
        )
        plan = check.funding
        # 槽位與百股上限只約束第 1 段；加碼段僅要求籌資成立
        if (stage == 1 and not check.allowed) or plan is None or not plan.ok:
            await self._info(
                tick,
                user_id,
                symbol,
                check.reasons or ("籌資方案無法計算（fail-closed）",),
                diag,
            )
            return
        if sized is None:
            await self._info(tick, user_id, symbol, sizing.reasons, diag)
            return
        evaluation = sized
        if upgrade:
            note = evaluation.sizing_note
            evaluation = replace(
                evaluation,
                sizing_note=(
                    TIER2_UPGRADE_NOTE
                    if note is None
                    else f"{note}；{TIER2_UPGRADE_NOTE}"
                ),
                notes=(*evaluation.notes, TIER2_UPGRADE_NOTE),
            )
        target = sized.target_shares
        diag = _sized_diag(diag, sizing)
        plan = funding.plan(target * spot)
        if not plan.ok:
            await self._info(tick, user_id, symbol, plan.reasons, diag)
            return
        shown_slots = slots_used
        if stage == 1 and slots_used is not None:
            shown_slots = slots_used + 1
        stage0_tickers = set(push_state.stage0_active_tickers(positions))
        stage0_tickers.update(sym for sym, _ in tick.stage0_reserved.get(user_id, ()))
        stage0_count = len(stage0_tickers)
        rs_leader_count = (
            1
            if (
                push_state.rs_leader_position(positions) is not None
                or user_id in tick.rs_leader_reserved
            )
            else 0
        )
        hy = await self.host._hy_oas_state(tick)
        card_profile = profile
        if mdd_level == STATE_YELLOW and target < profile.ch1_yellow_stage1_shares:
            # 僅供卡片顯示：黃燈首段股數不得高於建議股數；基準組燈號為固定文字，
            # 改用非基準名稱讓它讀本副本的數值
            card_profile = replace(
                profile, name="AGGRESSIVE", ch1_yellow_stage1_shares=target
            )
        try:
            card = build_p1_card(
                evaluation,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, target, spot),
                compliance=ComplianceSnapshot(
                    is_odd_lot=True,
                    active_trades_today=counters.active_trades_today,
                    has_long_stopout_today=counters.has_long_stopout_today,
                    cash_scenario=scenario,
                    ch4_reserve_available=(
                        counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
                    ),
                    stage0_count=stage0_count,
                    rs_leader_count=rs_leader_count,
                    mdd_level=mdd_level,
                    ch1_slots_used=shown_slots,
                    ch1_slots_max=None if limits is None else limits.max_slots,
                    reserve_after_pct=plan.reserve_pct_after,
                    boxx_floor_pct=funding.boxx_floor_pct,
                    mid_price=check.mid_price,
                    hy_oas_state=hy,
                    correlation=sizing.room,
                ),
                nav=float("nan") if account.nav is None else account.nav,
                is_add_on=stage >= 2,
                profile=card_profile,
            )
            card = label_p1_wall_basis(card, wall_basis)
            card = label_p1_buffer_note(card, tick.regime_decision)
        except CardRefused as exc:
            await self._info(tick, user_id, symbol, (str(exc),), diag)
            return
        if upgrade:
            # 延遲匯入：Tier 2 模組在載入時會匯入本模組
            from cogs.trading.push_engine_tier2 import check_tier2_upgrade

            # 送卡前再判定一次：評估與籌資期間帳戶或持倉狀態可能改變
            late = (
                "體制未知，不升級（fail-closed）"
                if regime is None
                else await check_tier2_upgrade(self.host, tick, user_id, symbol, regime)
            )
            if late is not None:
                await self._info(tick, user_id, symbol, (late,), diag)
                return
        elif add_on is not None:
            # 送卡前再判定一次：評估與籌資期間可能剛排定清倉
            late = await _add_on_exit_refusal(tick, user_id, symbol)
            if late is not None:
                await self._info(tick, user_id, symbol, (late,), diag)
                return
        decision = await self._send_entry_card(
            tick,
            user_id,
            SignalRequest(
                "P1",
                "NEW_POSITION" if stage == 1 else "ADD_POSITION",
                symbol,
                "CH1",
                stage,
            ),
            funding,
            plan,
            target,
            price=max(spot, evaluation.entry_price or spot),
            event_kind=EVENT_CH1,
            channel="CH1",
            reasons=evaluation.notes,
            payload={"card": card.to_dict(), "diagnostics": diag},
            diag=diag,
            embed=build_push_p1_embed(card),
            dedup_key=f"push_live_ch1_p1_{user_id}_{symbol}_{stage}_{tick.date_text}",
            on_sent=self._entry_card_recorder(
                tick,
                user_id,
                evaluation,
                snap,
                channel="CH1",
                stage=stage,
                breakout_wall=evaluation.breakout_wall,
            ),
            is_upgrade=upgrade,
        )
        if decision is not None and decision.allowed and stage == 1:
            tick.ch1_slots_reserved[user_id] = (
                tick.ch1_slots_reserved.get(user_id, 0) + 1
            )

    async def _ch1_watch(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        pin: PinNoiseResult,
        diag: dict[str, Any],
        profile: RegimeRiskProfile,
        wall_basis: Optional[str] = None,
    ) -> None:
        symbol = evaluation.symbol
        try:
            card = label_p2_wall_basis(
                build_p2_card(evaluation, tick.now_et, profile=profile), wall_basis
            )
        except CardRefused as exc:
            await self._info(tick, user_id, symbol, (str(exc),), diag)
            return
        if evaluation.watch_kind == "PIN_NOISE":
            try:
                await self._add_reeval_item(tick, symbol, pin)
            except Exception as exc:
                logger.warning(f"[PushEngineDryRun] {symbol} 重估清單寫入失敗: {exc}")
                await self._info(
                    tick, user_id, symbol, ("重估清單寫入失敗，不出釘住卡",), diag
                )
                return
        watch_kind = evaluation.watch_kind or "WATCH"
        await self.host._gate_and_record(
            tick,
            user_id,
            SignalRequest("P2", "NEW_POSITION", symbol, "CH1", evaluation.stage),
            event_kind=EVENT_CH1,
            reasons=evaluation.notes,
            payload={"card": card.to_dict(), "diagnostics": diag},
            channel="CH1",
            embed=build_push_p2_embed(card),
            notif_channel="push_engine_p2_watch",
            dedup_key=f"push_live_ch1_p2_{user_id}_{symbol}_{watch_kind}_{tick.date_text}",
        )

    async def _ch4_path_c_eval(
        self,
        tick: _Tick,
        symbol: str,
        snap: Ch1MarketSnapshot,
        spot: float,
        regime: RegimeDecision,
        account: AccountSnapshot,
        ch4_active_ticker: Optional[str],
        rolling_30d_mdd: Optional[float],
        mdd_level: Optional[str],
        macro_events: Sequence[Any],
        calendar_known: bool,
        profile: RegimeRiskProfile,
        guard_profile: RegimeRiskProfile,
        loaded_wall: list[EntryWall],
    ) -> Optional[Ch4Evaluation]:
        """評估通道 4 路徑 C；僅 ENTRY 時回傳評估結果，其餘（含載入失敗）回傳 None 讓 A/B 繼續。

        其他閘門全過時載入 DTE>=5 CallWall 作天花板，並放入 `loaded_wall`。
        """
        try:
            hy = await self.host._hy_oas_state(tick)
            raw_uoa = await _load_uoa_cache(symbol)
            data = await load_path_c_market_data(symbol, snap, tick.now_et, raw_uoa)
            inputs = Ch4PathCInputs(
                symbol=symbol,
                spot=spot,
                nav=float("nan") if account.nav is None else account.nav,
                atr_15m=snap.atr_15m,
                session_vwap=snap.session_vwap,
                stock_gamma_flip=snap.stock_gamma_flip,
                near_pos_gex_invalidation_line=(
                    None
                    if snap.invalidation_from_put_wall
                    else snap.structure_invalidation
                ),
                momentum=snap.momentum,
                max_pain=snap.max_pain,
                quality=DataQuality(
                    max_pain_degraded=snap.max_pain_degraded,
                    using_cached_data=snap.gex_is_stale,
                    gex_age_minutes=snap.gex_age_minutes,
                    micro_15m_available=snap.atr_15m is not None,
                ),
                ex_weekly_call_wall=data.ex_weekly_call_wall,
                days_since_t0=data.days_since_t0,
                t0_gap_pct=data.t0_gap_pct,
                double_beat=data.double_beat,
                guidance_raised=data.guidance_raised,
                iv_crush_pct=data.iv_crush_pct,
                ivr=data.ivr,
                orb60_high=data.orb60_high,
                t0_body_mid=data.t0_body_mid,
                rvol_15m=data.rvol_15m,
                has_new_uoa=data.has_new_uoa,
                new_uoa_min_dte=data.new_uoa_min_dte,
                sto_cap_records=snap.sto_cap_records,
                ch4_active_ticker=ch4_active_ticker,
                current_non_boxx_equity=account.non_boxx_equity,
                core_index_equity=account.core_index_equity,
                rolling_30d_mdd=rolling_30d_mdd,
                mdd_level=mdd_level,
                macro_events=tuple(macro_events),
                calendar_known=calendar_known,
                is_trading_day=market_time.is_nyse_trading_day,
                use_room_wall=True,
            )
            # 牆位以外的閘門全過才載入期權鏈；未載入時不帶任何牆位（必定不出卡）
            if _wall_needed(
                symbol,
                partial(
                    ch4_path_c_needs_room_wall,
                    inputs,
                    regime,
                    tick.now_et,
                    profile=profile,
                    guard_profile=guard_profile,
                    hy_oas_tier=hy.effective_tier,
                    hy_oas_hysteresis_locked=hy.hysteresis_locked,
                    hy_oas_available=hy.data_available,
                ),
            ):
                entry_wall = await load_entry_call_wall(symbol, spot, tick.trade_date)
                loaded_wall.append(entry_wall)
                inputs = replace(inputs, room_call_wall=entry_wall.call_wall)
                if entry_wall.gap:
                    logger.info(
                        f"[PushEngineDryRun] {symbol} CH4 路徑 C 不出卡：{entry_wall.gap}"
                    )
            result = _evaluate_ch4_path_c_with_hy_oas(
                inputs,
                regime,
                tick.now_et,
                profile=profile,
                guard_profile=guard_profile,
                hy=hy,
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] {symbol} CH4 路徑 C 評估失敗，改評估路徑 A/B: {exc}"
            )
            return None
        if result.status == "ENTRY":
            return result
        veto_key = (
            tick.date_text,
            symbol,
            result.status,
            "；".join(result.reasons),
            "、".join(data.data_gaps),
        )
        veto_log = logger.debug if veto_key in self._path_c_veto_logged else logger.info
        self._path_c_veto_logged[veto_key] = True
        veto_log(
            f"[PushEngineDryRun] {symbol} CH4 路徑 C 未准入（{result.status}）: "
            f"{'；'.join(result.reasons)}｜資料缺口: {'、'.join(data.data_gaps) or '無'}"
        )
        return None

    async def _ch4_entry_eval(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        snap: Ch1MarketSnapshot,
        pin: PinNoiseResult,
        earnings: Optional[date],
        regime: RegimeDecision,
        spot: float,
        positions: list[push_state.EnginePosition],
        profile: RegimeRiskProfile,
        account: Optional[AccountSnapshot] = None,
    ) -> None:
        """Tier 1 未准入時，依通道 4 雙週期反轉共振或日線動能（路徑 A）評估自選標的並派發 P1 進場卡。

        現價高於 $450 時先評估路徑 C（財報後 PEAD 零股）；其 ENTRY 取代 A/B，否則照舊評估 A/B。
        """
        if not regime.allow_channel4:
            return
        if not (math.isfinite(spot) and spot > 0):
            return
        flip = snap.stock_gamma_flip
        if flip is None or not math.isfinite(flip) or spot <= flip:
            return
        # 路徑 B（65m 共振）或擴大後的路徑 A（日線動能，含 D<0 Golden／收斂）擇一
        paths = ch4_momentum_paths(
            d=snap.momentum.d,
            m65=snap.momentum.m65,
            m15=snap.momentum.m15,
            spot=spot,
            session_vwap=snap.session_vwap,
            d_color=snap.momentum.d_color,
            d_prev=snap.momentum.d_prev,
            d_green_dot=snap.momentum.d_green_dot,
        )
        if not (paths.path_a or paths.path_b):
            return
        vwap = snap.session_vwap
        if vwap is None or not math.isfinite(vwap) or vwap <= 0 or spot < vwap - 1e-9:
            return
        ch4_pos = push_state.ch4_position(positions)
        ch4_active_ticker: Optional[str] = (
            ch4_pos.symbol
            if ch4_pos is not None and (ch4_pos.shares is None or ch4_pos.shares > 0)
            else None
        )
        if ch4_active_ticker is not None:
            return

        if account is None:
            try:
                account = await asyncio.wait_for(
                    load_account_snapshot(
                        self.host.bot,
                        user_id,
                        symbols=[symbol],
                        need_nav=True,
                        need_rotation_legs=True,
                    ),
                    timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH4 帳戶快照讀取逾時（fail-closed）"
                )
                return

        try:
            mdd_view = await mdd_guard_service.get_effective_mdd_view(
                user_id, tick.trade_date
            )
            mdd_level: Optional[str] = getattr(mdd_view, "state", None)
            rolling_30d_mdd: Optional[float] = _json_safe(
                getattr(mdd_view, "last_dd", None)
            )
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} CH4 MDD 狀態讀取失敗（fail-closed）: {exc}"
            )
            return

        loaded_guard = await self.host._guard_profile(tick, user_id)
        guard_profile = (
            REGIME_PROFILE_CONSERVATIVE if loaded_guard is None else loaded_guard
        )
        macro_events, calendar_known = await self.host._macro_context(tick)

        ch4_eval: Optional[EntryEvaluation] = None
        path_c_walls: list[EntryWall] = []
        entry_wall: Optional[EntryWall] = None
        if spot > CH4_PATH_C_MIN_PRICE:
            ch4_eval = await self._ch4_path_c_eval(
                tick,
                symbol,
                snap,
                spot,
                regime,
                account,
                ch4_active_ticker,
                rolling_30d_mdd,
                mdd_level,
                macro_events,
                calendar_known,
                profile,
                guard_profile,
                path_c_walls,
            )
            if ch4_eval is not None and path_c_walls:
                entry_wall = path_c_walls[0]
        ch4_inputs = Ch4Inputs(
            symbol=symbol,
            spot=spot,
            nav=float("nan") if account.nav is None else account.nav,
            atr_15m=snap.atr_15m,
            session_vwap=snap.session_vwap,
            stock_gamma_flip=snap.stock_gamma_flip,
            # 牆位以外的閘門全過才填入 DTE>=5 CallWall（不用近月牆）
            call_wall=None,
            # 遠端 PutWall 備援僅屬 Tier 1，通道 4 只認近端正 GEX 失效線
            near_pos_gex_invalidation_line=(
                None if snap.invalidation_from_put_wall else snap.structure_invalidation
            ),
            momentum=snap.momentum,
            max_pain=snap.max_pain,
            earnings_date=earnings,
            quality=DataQuality(
                max_pain_degraded=snap.max_pain_degraded,
                using_cached_data=snap.gex_is_stale,
                gex_age_minutes=snap.gex_age_minutes,
                micro_15m_available=snap.atr_15m is not None,
            ),
            catalyst=CatalystEvidence(),
            sto_cap_records=snap.sto_cap_records,
            ch4_active_ticker=ch4_active_ticker,
            current_non_boxx_equity=account.non_boxx_equity,
            core_index_equity=account.core_index_equity,
            rolling_30d_mdd=rolling_30d_mdd,
            mdd_level=mdd_level,
            macro_events=tuple(macro_events),
            calendar_known=calendar_known,
            is_trading_day=market_time.is_nyse_trading_day,
        )
        hy = await self.host._hy_oas_state(tick)
        if ch4_eval is None:
            # 僅通道 4 候選才讀日線；讀不到時 Max Pain 上限維持 18%
            try:
                low_20d = await asyncio.wait_for(
                    load_low_20d(symbol, tick.trade_date),
                    timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(f"[PushEngineDryRun] {symbol} 20 日低點讀取逾時")
                low_20d = None
            ch4_inputs = replace(ch4_inputs, low_20d=low_20d)

            if ch4_needs_room_wall(
                ch4_inputs,
                regime,
                tick.now_et,
                profile=profile,
                guard_profile=guard_profile,
                hy_oas_tier=hy.effective_tier,
                hy_oas_hysteresis_locked=hy.hysteresis_locked,
                hy_oas_available=hy.data_available,
            ):
                entry_wall = await load_entry_call_wall(symbol, spot, tick.trade_date)
                ch4_inputs = replace(ch4_inputs, call_wall=entry_wall.call_wall)
            ch4_eval = _evaluate_ch4_with_hy_oas(
                ch4_inputs,
                regime,
                tick.now_et,
                profile=profile,
                guard_profile=guard_profile,
                hy=hy,
            )
            if entry_wall is not None and entry_wall.gap:
                await self._info_channel(
                    tick,
                    user_id,
                    symbol,
                    (entry_wall.gap,),
                    {
                        **_diagnostics(
                            snap, pin, earnings=earnings, evaluation=ch4_eval
                        ),
                        **_wall_diag(entry_wall),
                    },
                    event_kind=EVENT_CH4,
                    channel="CH4",
                )
        if ch4_eval.status != "ENTRY":
            return

        diag = _diagnostics(snap, pin, earnings=earnings, evaluation=ch4_eval)
        diag.update(_wall_diag(entry_wall))
        held_qty = account.held_qty.get(symbol)
        if held_qty is None or held_qty != 0:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                (
                    "實際持倉未知（fail-closed）"
                    if held_qty is None
                    else "已持有實際部位，通道 4 禁止重複建倉或攤平",
                ),
                diag,
                event_kind=EVENT_CH4,
                channel="CH4",
            )
            return
        scenario = _note_cash_scenario(tick, user_id, account)
        counters = await self.host._daily_counters(tick, user_id)
        try:
            funding = await self._entry_funding(tick, user_id, symbol, account)
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH4 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("帳戶快照讀取逾時（fail-closed）",),
                diag,
                event_kind=EVENT_CH4,
                channel="CH4",
            )
            return
        plan = funding.plan(ch4_eval.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH4,
                channel="CH4",
            )
            return
        sizing = await self._size_entry_card(
            tick,
            user_id,
            ch4_eval,
            ch4_eval.target_shares,
            spot,
            funding.account,
            profile,
        )
        if sizing.evaluation is None or sizing.limits is None:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                sizing.reasons,
                diag,
                event_kind=EVENT_CH4,
                channel="CH4",
            )
            return
        ch4_eval = sizing.evaluation
        diag = _sized_diag(diag, sizing)
        plan = funding.plan(ch4_eval.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH4,
                channel="CH4",
            )
            return
        stage0_count = len(push_state.stage0_active_tickers(positions))
        rs_leader_count = (
            1 if push_state.rs_leader_position(positions) is not None else 0
        )
        try:
            card = build_p1_card(
                ch4_eval,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, ch4_eval.target_shares, spot),
                compliance=ComplianceSnapshot(
                    is_odd_lot=True,
                    active_trades_today=counters.active_trades_today,
                    has_long_stopout_today=counters.has_long_stopout_today,
                    cash_scenario=scenario,
                    ch4_reserve_available=(
                        counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
                    ),
                    stage0_count=stage0_count,
                    rs_leader_count=rs_leader_count,
                    mdd_level=mdd_level,
                    ch4_count=0,
                    reserve_after_pct=plan.reserve_pct_after,
                    boxx_floor_pct=funding.boxx_floor_pct,
                    hy_oas_state=hy,
                    correlation=sizing.room,
                ),
                nav=float("nan") if account.nav is None else account.nav,
                is_add_on=False,
                profile=_sized_ch4_card_profile(
                    throttled_ch4_card_profile(profile, hy), sizing.limits
                ),
                guard_profile=guard_profile,
            )
            card = label_p1_wall_basis(
                card, None if entry_wall is None else entry_wall.basis
            )
            card = label_p1_buffer_note(card, regime)
        except CardRefused as exc:
            logger.warning(
                f"[PushEngineDryRun] {symbol} 通道 4 P1 卡片被拒絕（fail-closed）: {exc}"
            )
            return

        ch4_path: str = "B"
        if isinstance(ch4_eval, Ch4Evaluation):
            ch4_path = ch4_eval.ch4_path or ("A" if ch4_eval.momentum_path_a else "B")
        await self._send_entry_card(
            tick,
            user_id,
            SignalRequest("P1", "NEW_POSITION", symbol, "CH4"),
            funding,
            plan,
            ch4_eval.target_shares,
            price=max(spot, ch4_eval.entry_price or spot),
            event_kind=EVENT_CH4,
            channel="CH4",
            reasons=ch4_eval.notes,
            payload={"card": card.to_dict(), "diagnostics": diag},
            diag=diag,
            embed=build_push_p1_embed(card),
            dedup_key=f"push_live_ch4_p1_{user_id}_{symbol}_{tick.date_text}",
            on_sent=self._entry_card_recorder(
                tick,
                user_id,
                ch4_eval,
                snap,
                channel="CH4",
                stage=0,
                breakout_wall=ch4_eval.new_call_wall,
                ch4_path=ch4_path,
            ),
        )

    # ── 尾盤第 0 段探針──────────────────────────────────────
    async def _ch2_symbol(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
    ) -> None:
        from services.calendar_service import calendar_service

        spot = float("nan") if snap.spot is None else snap.spot
        raw_uoa = await _load_uoa_cache(symbol)
        touched_support = snap.touched_support
        support_label = snap.support_label
        for strike in _extract_sto_put_strikes(raw_uoa):
            if _price_near_level(snap.intraday_low, strike) or _price_near_level(
                snap.spot, strike
            ):
                touched_support = True
                sto_label = f"STO PUT 牆 ${strike:g}"
                support_label = (
                    f"{support_label}／{sto_label}" if support_label else sto_label
                )
                break
        pin = _classify_pin(snap, tick, spot)
        try:
            strict = await calendar_service.lookup_next_earnings_date_strict(symbol)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} CH2 財報日查詢失敗: {exc}")
            await self._info_channel(
                tick,
                None,
                symbol,
                ("財報日查詢失敗（fail-closed）",),
                _diagnostics(snap, pin, earnings=None),
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        earnings = _earnings_date(strict, snap.earnings_date, tick.trade_date)
        for user_id in users:
            try:
                await self._ch2_user(
                    tick,
                    user_id,
                    symbol,
                    snap,
                    pin,
                    earnings,
                    regime,
                    spot,
                    touched_support=touched_support,
                    support_label=support_label,
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH2 評估失敗"
                )

    async def _ch2_user(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        snap: Ch1MarketSnapshot,
        pin: PinNoiseResult,
        earnings: Optional[date],
        regime: RegimeDecision,
        spot: float,
        *,
        touched_support: bool,
        support_label: Optional[str],
    ) -> None:
        base = _diagnostics(snap, pin, earnings=earnings)
        try:
            positions = await asyncio.to_thread(
                push_state.get_engine_positions, user_id, MODE
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取引擎持倉失敗 ({user_id}): {exc}")
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("引擎持倉讀取失敗（fail-closed）",),
                base,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        try:
            account = await asyncio.wait_for(
                load_account_snapshot(
                    self.host.bot,
                    user_id,
                    symbols=[symbol],
                    need_nav=True,
                    need_rotation_legs=True,
                ),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH2 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("帳戶快照讀取逾時（fail-closed）",),
                base,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        held_qty = account.held_qty.get(symbol)
        if held_qty is None:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("實際持倉未知（fail-closed）",),
                base,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        if held_qty != 0:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("已持有實際部位，第 0 段探針禁止重複建倉或攤平",),
                base,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return

        reg_b = await self._regime_b_portfolio_state(
            tick, user_id, positions, account.nav
        )
        market = await self.host._regime_inputs(tick)
        hy = await self.host._hy_oas_state(tick)
        try:
            mdd_level = await _confirmed_mdd_level(user_id, tick)
        except Exception as exc:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} MDD 狀態讀取失敗: {exc}"
            )
            mdd_level = None
        inputs = Ch2Inputs(
            symbol=symbol,
            spot=spot,
            nav=float("nan") if account.nav is None else account.nav,
            prev_close=float("nan") if snap.prev_close is None else snap.prev_close,
            today_open=float("nan") if snap.today_open is None else snap.today_open,
            intraday_low=(
                float("nan") if snap.intraday_low is None else snap.intraday_low
            ),
            atr_1d=float("nan") if snap.atr_1d is None else snap.atr_1d,
            touched_support=touched_support,
            support_label=support_label,
            upper_target=snap.upper_target,
            lvn_lower_edge=snap.lvn_lower_edge,
            session_vwap=snap.session_vwap,
            tail_reversal_candle=snap.tail_reversal_candle,
            momentum=snap.momentum,
            weekly_rsi=snap.weekly_rsi,
            is_fundamental_blowup=snap.is_fundamental_blowup,
            max_pain=snap.max_pain,
            earnings_date=earnings,
            quality=DataQuality(
                max_pain_degraded=snap.max_pain_degraded,
                using_cached_data=snap.gex_is_stale,
                gex_age_minutes=snap.gex_age_minutes,
                micro_15m_available=snap.atr_15m is not None,
            ),
            active_stage0=reg_b.active_stage0,
            rs_leader_pct=reg_b.rs_leader_pct,
            open_stop_loss_pcts=reg_b.open_stop_loss_pcts,
            vts_ratio=None if market is None else market.vts_ratio,
            # 尚無任何 FRED 觀測（全新安裝的初始綠燈）與讀取失敗一律視為未知；
            # 綠燈但遲滯鎖定依節流閥語意視為減碼
            hy_oas_tier=(
                effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
                if hy.data_available and hy.last_fred_date is not None
                else None
            ),
            mdd_level=mdd_level,
        )
        profile = await self.host._entry_profile(tick, user_id, regime)
        evaluation = _evaluate_ch2_with_profile(inputs, regime, tick.now_et, profile)
        diag = _diagnostics(snap, pin, earnings=earnings, evaluation=evaluation)
        if evaluation.status != "ENTRY":
            await self._info_channel(
                tick,
                user_id,
                symbol,
                evaluation.reasons,
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return

        scenario = _note_cash_scenario(tick, user_id, account)
        counters = await self.host._daily_counters(tick, user_id)
        try:
            funding = await self._entry_funding(tick, user_id, symbol, account)
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH2 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("帳戶快照讀取逾時（fail-closed）",),
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        plan = funding.plan(evaluation.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        sizing = await self._size_entry_card(
            tick,
            user_id,
            evaluation,
            evaluation.target_shares,
            spot,
            funding.account,
            profile,
        )
        if sizing.evaluation is None:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                sizing.reasons,
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        evaluation = sizing.evaluation
        diag = _sized_diag(diag, sizing)
        plan = funding.plan(evaluation.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return
        nav_val = float("nan") if account.nav is None else account.nav
        cand_pct = (
            evaluation.target_capital_pct
            if evaluation.target_capital_pct is not None
            and math.isfinite(evaluation.target_capital_pct)
            else (
                evaluation.target_shares * spot / nav_val * 100.0
                if math.isfinite(nav_val) and nav_val > 0
                else 0.0
            )
        )
        existing_total = sum(p for _, p in reg_b.active_stage0) + (
            reg_b.rs_leader_pct or 0.0
        )
        ch2_count = len(reg_b.active_stage0) + 1
        ch3_count = 1 if reg_b.rs_leader_active_ticker is not None else 0
        card_eval = (
            replace(evaluation, session_vwap=snap.session_vwap)
            if evaluation.session_vwap is None and snap.session_vwap is not None
            else evaluation
        )
        try:
            card = build_p1_card(
                card_eval,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, evaluation.target_shares, spot),
                compliance=ComplianceSnapshot(
                    is_odd_lot=True,
                    active_trades_today=counters.active_trades_today,
                    has_long_stopout_today=counters.has_long_stopout_today,
                    cash_scenario=scenario,
                    ch4_reserve_available=(
                        counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
                    ),
                    stage0_count=len(reg_b.active_stage0),
                    rs_leader_count=ch3_count,
                    regime_b_total_pct=existing_total + cand_pct,
                    ch2_count=ch2_count,
                    ch3_count=ch3_count,
                    hy_oas_state=hy,
                    reserve_after_pct=plan.reserve_pct_after,
                    boxx_floor_pct=funding.boxx_floor_pct,
                    correlation=sizing.room,
                ),
                nav=nav_val,
                is_add_on=False,
                profile=profile,
            )
            card = label_p1_buffer_note(card, tick.regime_decision)
        except CardRefused as exc:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                (str(exc),),
                diag,
                event_kind=EVENT_CH2,
                channel="STAGE0",
            )
            return

        decision = await self._send_entry_card(
            tick,
            user_id,
            SignalRequest("P1", "NEW_POSITION", symbol, "STAGE0", 0),
            funding,
            plan,
            evaluation.target_shares,
            price=max(spot, evaluation.entry_price or spot),
            event_kind=EVENT_CH2,
            channel="STAGE0",
            reasons=evaluation.notes or evaluation.reasons,
            payload={"card": card.to_dict(), "diagnostics": diag},
            diag=diag,
            embed=build_push_p1_embed(card),
            dedup_key=f"push_live_ch2_p1_{user_id}_{symbol}_{tick.date_text}",
            on_sent=self._entry_card_recorder(
                tick,
                user_id,
                evaluation,
                snap,
                channel="STAGE0",
                stage=0,
                breakout_wall=None,
            ),
            tier=PositionTier.STAGE0_PROBE,
        )
        if decision is not None and decision.allowed:
            tick.stage0_reserved.setdefault(user_id, []).append((symbol, cand_pct))
            loss_pct = evaluation.max_loss_pct_nav
            if (
                loss_pct is None
                and evaluation.entry_price is not None
                and evaluation.stop_price is not None
                and math.isfinite(nav_val)
                and nav_val > 0
            ):
                loss_pct = max_loss_pct_of_nav(
                    evaluation.target_shares,
                    evaluation.entry_price,
                    evaluation.stop_price,
                    nav_val,
                )
            if loss_pct is not None and math.isfinite(loss_pct):
                tick.regime_b_stop_loss_reserved.setdefault(user_id, []).append(
                    loss_pct
                )

    # ── RS 龍頭零股＋ 體制 B 下通道 4 接手 ────────────────────
    async def _ch3_symbol(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
        score: Ch1Score,
    ) -> None:
        from services.calendar_service import calendar_service

        spot = float("nan") if snap.spot is None else snap.spot
        raw_uoa = await _load_uoa_cache(symbol)
        has_heavy_put_bto = _has_heavy_put_bto(raw_uoa)
        updated_caps = await self._persist_intraday_sto_caps(
            tick, symbol, snap, raw_uoa=raw_uoa
        )
        if updated_caps != snap.sto_cap_records:
            snap = replace(snap, sto_cap_records=updated_caps)
        pin = _classify_pin(snap, tick, spot)
        try:
            strict = await calendar_service.lookup_next_earnings_date_strict(symbol)
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] {symbol} CH3 財報日查詢失敗: {exc}")
            await self._info_channel(
                tick,
                None,
                symbol,
                ("財報日查詢失敗（fail-closed）",),
                _diagnostics(snap, pin, earnings=None),
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        earnings = _earnings_date(strict, snap.earnings_date, tick.trade_date)
        for user_id in users:
            try:
                await self._ch3_user(
                    tick,
                    user_id,
                    symbol,
                    snap,
                    pin,
                    earnings,
                    regime,
                    spot,
                    score,
                    has_heavy_put_bto=has_heavy_put_bto,
                )
            except Exception:
                logger.exception(
                    f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH3 評估失敗"
                )

    async def _ch3_user(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        snap: Ch1MarketSnapshot,
        pin: PinNoiseResult,
        earnings: Optional[date],
        regime: RegimeDecision,
        spot: float,
        score: Ch1Score,
        *,
        has_heavy_put_bto: bool = False,
    ) -> None:
        base = _diagnostics(snap, pin, earnings=earnings)
        try:
            positions = await asyncio.to_thread(
                push_state.get_engine_positions, user_id, MODE
            )
        except Exception as exc:
            logger.warning(f"[PushEngineDryRun] 讀取引擎持倉失敗 ({user_id}): {exc}")
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("引擎持倉讀取失敗（fail-closed）",),
                base,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        try:
            account = await asyncio.wait_for(
                load_account_snapshot(
                    self.host.bot,
                    user_id,
                    symbols=[symbol],
                    need_nav=True,
                    need_rotation_legs=True,
                ),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH3 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("帳戶快照讀取逾時（fail-closed）",),
                base,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        held_qty = account.held_qty.get(symbol)
        if held_qty is None:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("實際持倉未知（fail-closed）",),
                base,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        if held_qty != 0:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("已持有實際部位，略過 RS 龍頭零股評估",),
                base,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return

        profile = await self.host._entry_profile(tick, user_id, regime)
        if regime.allow_channel3:
            reg_b = await self._regime_b_portfolio_state(
                tick, user_id, positions, account.nav
            )
            has_breakout_wall = (
                snap.volume_breakout and snap.retest_old_wall is not None
            )
            original_call_wall = (
                snap.retest_old_wall if has_breakout_wall else snap.call_wall
            )
            new_call_wall = snap.call_wall if has_breakout_wall else None
            inputs = Ch3Inputs(
                symbol=symbol,
                spot=spot,
                nav=float("nan") if account.nav is None else account.nav,
                atr_15m=snap.atr_15m,
                original_call_wall=original_call_wall,
                new_call_wall=new_call_wall,
                volume_breakout=snap.volume_breakout,
                momentum=snap.momentum,
                max_pain=snap.max_pain,
                earnings_date=earnings,
                quality=DataQuality(
                    max_pain_degraded=snap.max_pain_degraded,
                    using_cached_data=snap.gex_is_stale,
                    gex_age_minutes=snap.gex_age_minutes,
                    micro_15m_available=snap.atr_15m is not None,
                ),
                rs_leader_active_ticker=reg_b.rs_leader_active_ticker,
                stage0_pcts=reg_b.stage0_pcts,
                open_stop_loss_pcts=reg_b.open_stop_loss_pcts,
                sto_cap_records=snap.sto_cap_records,
                stock_gamma_flip=snap.stock_gamma_flip,
                session_vwap=snap.session_vwap,
                has_heavy_put_bto=has_heavy_put_bto,
            )
            evaluation = _evaluate_ch3_with_profile(
                inputs, regime, tick.now_et, profile
            )
            diag = _diagnostics(snap, pin, earnings=earnings, evaluation=evaluation)
            diag["ch1_score"] = {
                "score": score.score,
                "base_score": score.base_score,
                "mid_price_bonus": score.mid_price_bonus,
                "mid_price": score.mid_price,
                "option_liquidity_high": score.option_liquidity_high,
            }
            if evaluation.status in ("ENTRY", "WATCH") and not CH3_NEW_ENTRIES_ENABLED:
                await self._info_channel(
                    tick,
                    user_id,
                    symbol,
                    (_CH3_DISABLED_REASON, f"原評估結果：{evaluation.status}"),
                    diag,
                    event_kind=EVENT_CH3,
                    channel="RS_LEADER",
                )
                # ENTRY 照舊不往下走。單一標的的流程與停用前相同；但因不再預約槽位，同輪
                # 其他符合 RS 龍頭零股的標的不再轉為 BLOCKED，故也不會往下評估通道 4
                if evaluation.status == "ENTRY":
                    return
            elif evaluation.status == "ENTRY":
                await self._ch3_entry(
                    tick, user_id, evaluation, snap, reg_b, account, diag, profile
                )
                return
            elif evaluation.status == "WATCH":
                await self._ch3_watch(tick, user_id, evaluation, diag, profile)
            else:
                await self._info_channel(
                    tick,
                    user_id,
                    symbol,
                    evaluation.reasons,
                    diag,
                    event_kind=EVENT_CH3,
                    channel="RS_LEADER",
                )

        if regime.allow_channel4:
            await self._ch4_entry_eval(
                tick,
                user_id,
                symbol,
                snap,
                pin,
                earnings,
                regime,
                spot,
                positions,
                profile,
                account=account,
            )

    async def _ch3_entry(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        snap: Ch1MarketSnapshot,
        reg_b: _RegimeBPortfolioState,
        account: Any,
        diag: dict[str, Any],
        profile: RegimeRiskProfile,
    ) -> None:
        symbol = evaluation.symbol
        scenario = _note_cash_scenario(tick, user_id, account)
        counters = await self.host._daily_counters(tick, user_id)
        spot = float("nan") if snap.spot is None else snap.spot
        try:
            funding = await self._entry_funding(tick, user_id, symbol, account)
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] 使用者 {user_id} 的 {symbol} CH3 帳戶快照讀取逾時（fail-closed）"
            )
            await self._info_channel(
                tick,
                user_id,
                symbol,
                ("帳戶快照讀取逾時（fail-closed）",),
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        plan = funding.plan(evaluation.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        sizing = await self._size_entry_card(
            tick,
            user_id,
            evaluation,
            evaluation.target_shares,
            spot,
            funding.account,
            profile,
        )
        if sizing.evaluation is None:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                sizing.reasons,
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        evaluation = sizing.evaluation
        diag = _sized_diag(diag, sizing)
        plan = funding.plan(evaluation.target_shares * spot)
        if not plan.ok:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                plan.reasons,
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        nav_val = float("nan") if account.nav is None else account.nav
        cand_pct = (
            evaluation.target_capital_pct
            if evaluation.target_capital_pct is not None
            and math.isfinite(evaluation.target_capital_pct)
            else (
                evaluation.target_shares * spot / nav_val * 100.0
                if math.isfinite(nav_val) and nav_val > 0
                else 0.0
            )
        )
        existing_total = sum(p for _, p in reg_b.active_stage0) + (
            reg_b.rs_leader_pct or 0.0
        )
        ch2_count = len(reg_b.active_stage0)
        hy = await self.host._hy_oas_state(tick)
        try:
            card = build_p1_card(
                evaluation,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, evaluation.target_shares, spot),
                compliance=ComplianceSnapshot(
                    is_odd_lot=True,
                    active_trades_today=counters.active_trades_today,
                    has_long_stopout_today=counters.has_long_stopout_today,
                    cash_scenario=scenario,
                    ch4_reserve_available=(
                        counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
                    ),
                    stage0_count=ch2_count,
                    rs_leader_count=(
                        1 if reg_b.rs_leader_active_ticker is not None else 0
                    ),
                    regime_b_total_pct=existing_total + cand_pct,
                    ch2_count=ch2_count,
                    ch3_count=1,
                    hy_oas_state=hy,
                    reserve_after_pct=plan.reserve_pct_after,
                    boxx_floor_pct=funding.boxx_floor_pct,
                    correlation=sizing.room,
                ),
                nav=nav_val,
                is_add_on=False,
                profile=profile,
            )
            card = label_p1_buffer_note(card, tick.regime_decision)
        except CardRefused as exc:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                (str(exc),),
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return

        decision = await self._send_entry_card(
            tick,
            user_id,
            SignalRequest("P1", "NEW_POSITION", symbol, "RS_LEADER", None),
            funding,
            plan,
            evaluation.target_shares,
            price=max(spot, evaluation.entry_price or spot),
            event_kind=EVENT_CH3,
            channel="RS_LEADER",
            reasons=evaluation.notes or evaluation.reasons,
            payload={"card": card.to_dict(), "diagnostics": diag},
            diag=diag,
            embed=build_push_p1_embed(card),
            dedup_key=f"push_live_ch3_p1_{user_id}_{symbol}_{tick.date_text}",
            on_sent=self._entry_card_recorder(
                tick,
                user_id,
                evaluation,
                snap,
                channel="RS_LEADER",
                stage=0,
                breakout_wall=evaluation.breakout_wall,
            ),
        )
        if decision is not None and decision.allowed:
            tick.rs_leader_reserved[user_id] = (symbol, cand_pct)
            loss_pct = evaluation.max_loss_pct_nav
            if (
                loss_pct is None
                and evaluation.entry_price is not None
                and evaluation.stop_price is not None
                and math.isfinite(nav_val)
                and nav_val > 0
            ):
                loss_pct = max_loss_pct_of_nav(
                    evaluation.target_shares,
                    evaluation.entry_price,
                    evaluation.stop_price,
                    nav_val,
                )
            if loss_pct is not None and math.isfinite(loss_pct):
                tick.regime_b_stop_loss_reserved.setdefault(user_id, []).append(
                    loss_pct
                )

    async def _ch3_watch(
        self,
        tick: _Tick,
        user_id: int,
        evaluation: EntryEvaluation,
        diag: dict[str, Any],
        profile: RegimeRiskProfile,
    ) -> None:
        symbol = evaluation.symbol
        try:
            card = build_p2_card(evaluation, tick.now_et, profile=profile)
        except CardRefused as exc:
            await self._info_channel(
                tick,
                user_id,
                symbol,
                (str(exc),),
                diag,
                event_kind=EVENT_CH3,
                channel="RS_LEADER",
            )
            return
        await self.host._gate_and_record(
            tick,
            user_id,
            SignalRequest("P2", "NEW_POSITION", symbol, "RS_LEADER", evaluation.stage),
            event_kind=EVENT_CH3,
            reasons=evaluation.notes or evaluation.reasons,
            payload={"card": card.to_dict(), "diagnostics": diag},
            channel="RS_LEADER",
            embed=build_push_p2_embed(card),
            notif_channel="push_engine_p2_watch",
            dedup_key=f"push_live_ch3_p2_{user_id}_{symbol}_{tick.date_text}",
        )

    # ── OpEx 週末歸檔 ────────────────────────────────────────────────
    async def phase_opex_archive(self, tick: _Tick) -> None:
        start = datetime.combine(
            tick.trade_date,
            post_close_scan_time(tick.session.session_close_et),
            tzinfo=tick.now_et.tzinfo,
        )
        if not start <= tick.now_et < start + ARCHIVE_WINDOW:
            return
        if self.host._node_done(NODE_OPEX_ARCHIVE, tick):
            return
        if not await self._cached_trading_day_flag(
            self._last_trading_day_cache, tick.trade_date, _is_last_trading_day_of_week
        ):
            return
        week_key = _week_friday(tick.trade_date).isoformat()
        rows = await self.host._log_rows(tick)
        if rows is None:
            return
        already = any(
            row.get("event_kind") == EVENT_OPEX_ARCHIVE
            and isinstance(row.get("payload"), dict)
            and row["payload"].get("week_key") == week_key
            for row in rows
        )
        if already:
            self.host._mark_node(NODE_OPEX_ARCHIVE, tick)
            return
        # 讀寫例外往外拋：節點不標記，下一個 tick 重試
        await push_state.archive_opex_reeval_week(MODE, week_key)
        items = await asyncio.to_thread(
            push_state.get_opex_reeval_items, MODE, [_STATUS_ARCHIVED]
        )
        symbols = [i.symbol for i in items if i.week_key == week_key]
        label = f"週五盤後歸檔（{format_utc8(tick.now_et)}）{_SHADOW_LABEL}"
        logged = await self.host._record(
            tick,
            user_id=None,
            event_kind=EVENT_OPEX_ARCHIVE,
            verdict=VERDICT_INFO,
            reasons=(label,),
            payload={
                "week_key": week_key,
                "symbols": symbols,
                "label": label,
                "shadow_assumption": SHADOW_ASSUMPTION,
            },
        )
        if logged:
            self.host._mark_node(NODE_OPEX_ARCHIVE, tick)

    # ── OpEx 後重估 ──────────────────────────────────────────────────
    async def phase_opex_reeval(self, tick: _Tick) -> None:
        if not self.host._in_regular_session(tick):
            return
        if not EXECUTION_ET <= tick.now_et.time() < CONFIRMATION_WINDOW_ET.end:
            return
        if not await self._cached_trading_day_flag(
            self._first_trading_day_cache,
            tick.trade_date,
            _is_first_trading_day_of_week,
        ):
            return
        week_key = _week_friday(tick.trade_date).isoformat()

        # 補歸檔：週五歸檔視窗漏跑時，PENDING 列不得直接被過期丟棄。
        # 任何讀寫失敗都往外拋（本輪中止，不執行過期）。
        pending = await asyncio.to_thread(
            push_state.get_opex_reeval_items, MODE, [_STATUS_PENDING]
        )
        for missed in sorted({i.week_key for i in pending if i.week_key < week_key}):
            await push_state.archive_opex_reeval_week(MODE, missed)

        archived = await asyncio.to_thread(
            push_state.get_opex_reeval_items, MODE, [_STATUS_ARCHIVED]
        )
        due = sorted(
            (i for i in archived if i.week_key < week_key),
            key=lambda i: (i.week_key, i.symbol),
        )
        # 輪轉：持續缺資料的項目不得一直佔住每輪名額
        cursor = self._reeval_cursor
        ordered = [i for i in due if (i.week_key, i.symbol) > cursor]
        ordered += [i for i in due if (i.week_key, i.symbol) <= cursor]
        for item in ordered[:OPEX_REEVAL_MAX_PER_TICK]:
            self._reeval_cursor = (item.week_key, item.symbol)
            try:
                await self._reeval_item(tick, item)
            except Exception:
                logger.exception(f"[PushEngineDryRun] {item.symbol} OpEx 重估失敗")

        cutoff = _week_friday(tick.trade_date - timedelta(days=OPEX_EXPIRE_DAYS))
        await push_state.expire_opex_reeval_items(
            MODE, before_week_key=cutoff.isoformat()
        )

    async def _reeval_item(self, tick: _Tick, item: push_state.OpexReevalItem) -> None:
        try:
            snap = await asyncio.wait_for(
                load_ch1_market_snapshot(item.symbol, tick.now_et),
                timeout=CH1_SNAPSHOT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineDryRun] {item.symbol} OpEx 重估市場快照讀取逾時，維持 ARCHIVED 下一輪重試"
            )
            return
        spot, wall, age = snap.spot, snap.call_wall, snap.gex_age_minutes
        if (
            spot is None
            or wall is None
            or snap.gex_is_stale
            or age is None
            or not age <= GEX_MAX_AGE_MINUTES
        ):
            return  # 維持 ARCHIVED，下一輪重試
        room, risk, rr = spot_geometry(
            spot=spot,
            target=wall,
            atr_15m=snap.atr_15m,
            structure_invalidation=snap.structure_invalidation,
            risk_atr_mult=CH1_RISK_ATR15_MULT,
            risk_min_pct=CH1_RISK_MIN_PCT,
            risk_max_pct=CH1_RISK_MAX_PCT,
        )
        meets = (
            room is not None
            and risk is not None
            and rr is not None
            and room >= CH1_WALL_MIN_ROOM_PCT
            and risk <= CH1_RISK_MAX_PCT / 100.0 * spot + 1e-9
            and rr >= CH1_MIN_RR
        )
        room_text = _MISSING if room is None else f"{room:+.2f}%"
        rr_text = _MISSING if rr is None else f"{rr:.2f}"
        verdict_text = (
            "達標，可於 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後依 Tier 1 正常評估"
            if meets
            else "仍未達標"
        )
        label = (
            f"OpEx 後重估{_SHADOW_LABEL}：CallWall ${wall:.2f}（空間 {room_text}）"
            f"R/R {rr_text}（常態門檻 {CH1_MIN_RR:.2f}）→ {verdict_text}"
        )
        payload: dict[str, Any] = {
            "week_key": item.week_key,
            "flagged_weekly_call_wall": _json_safe(item.weekly_call_wall),
            "flagged_ex_weekly_call_wall": _json_safe(item.ex_weekly_call_wall),
            "call_wall_now": _json_safe(wall),
            "room_pct": _json_safe(room),
            "rr": _json_safe(rr),
            "meets_normal": meets,
            "label": label,
            "shadow_assumption": SHADOW_ASSUMPTION,
        }
        await self.host._record(
            tick,
            user_id=None,
            event_kind=EVENT_OPEX_REEVAL,
            verdict=VERDICT_INFO,
            reasons=(label,),
            symbol=item.symbol,
            payload=payload,
        )
        await push_state.complete_opex_reeval_item(
            MODE,
            item.symbol,
            item.week_key,
            json.dumps(payload, ensure_ascii=False, allow_nan=False),
        )
