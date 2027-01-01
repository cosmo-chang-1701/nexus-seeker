"""單一標的深度分析（/x symbol: 互動指令與批次分析警示標的共用資料來源）。"""

import asyncio
import logging
import math
import re
import time
from datetime import date, datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Coroutine,
    List,
    Optional,
    TypeVar,
)

import discord

from database import push_engine_state
from services import market_data_service
from services.macro_state_service import get_shared_macro_state
from services.dte5_wall_service import load_entry_call_wall
from services.market_data_service import _sanitize_ticker
from services.market_data_service.options import x_scope_chain_sharing
from services.push_engine_ch1_inputs import (
    entry_max_pain_expiry,
    low_20d_from_daily_df,
)
from market_analysis.sentiment_engine import SentimentEngine
from market_analysis.sentiment.uoa_detector import last_chain_oi_missing
from market_analysis.psq_engine import analyze_psq
from market_analysis.atr_utils import (
    compute_atr_14_from_daily_df,
    fetch_atr_15m,
    fetch_atr_1d,
)
from market_analysis.vwap_utils import fetch_session_stats
from market_analysis.gex_wall_depth import with_adv_dollar_20d
from market_analysis.price_volume_alert import get_confirmed_15m_bar
from market_analysis.option_expiry_calendar import _EXPIRY_SETTLE_HOUR_ET
from services.rate_gate import GateFailureRecorder, get_gate, record_gate_failures
import market_math

from cogs.embed_builder import create_error_embed, create_tactical_symbol_embed
from cogs.embed_builders._x_channel_route import Stage0bContext
from market_analysis.mdd_guard import STATE_NORMAL
from market_analysis.x_guards import MacroState
from .symbol_view import SymbolBatchHubView, SymbolHubPage, SymbolHubView

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# 第二批（期權鏈類）最多等待第一批關鍵任務（報價、到期日、日線）的秒數；
# 逾時即照常啟動第二批，避免單一關鍵任務過慢拖住整個面板。
_X_STAGE2_MAX_DELAY_S = 6.0
# 缺欄補抓：輪詢 yahoo 互動佇列是否排空的間隔與最長等待（秒）；沒排空就不補。
_GAP_RETRY_POLL_S = 0.5
_GAP_RETRY_DRAIN_MAX_WAIT_S = 10.0
# 只有這些失敗類型值得補抓；冷卻中絕不補。
_GAP_RETRYABLE_KINDS = frozenset({"timeout", "queue_full", "busy"})
# 可歸因／可補抓的欄位：只限 Yahoo 相依欄位（GEX、報價、SPY、擠壓、催化劑、
# Polymarket、DDP、總經不歸因）。
_YAHOO_GAP_FIELDS: tuple[str, ...] = (
    "IV",
    "UOA",
    "MP",
    "月內MP",
    "Skew",
    "PCR",
    "VP",
    "日線",
    "ATR15m",
    "VWAP",
    "15m K",
    "到期日",
)
# 遠月快照列年齡不足此秒數視同即時，省略 snapshot_age_s 鍵。
_SNAPSHOT_AGE_MIN_SHOWN_S = 60.0


def _now_ny() -> Any:
    """目前美東時間（獨立成函式供測試固定時間）。"""
    from datetime import datetime

    from market_time import ny_tz

    return datetime.now(ny_tz)


def _snapshot_age_s(data_as_of: Any) -> Optional[float]:
    """快照資料年齡（秒）；data_as_of 缺失或非有限數值回 None（年齡未知）。"""
    if isinstance(data_as_of, bool) or not isinstance(data_as_of, (int, float)):
        return None
    if not math.isfinite(data_as_of):
        return None
    return max(0.0, time.time() - float(data_as_of))


def _entry_max_pain_fields(rows: Any, expiry: Optional[date]) -> dict[str, Any]:
    """自月內痛點列取進場到期日（與推播引擎同一選法）的值；查無列時留空（閘門視為缺失）。"""
    row: dict[str, Any] = {}
    if expiry is not None:
        row = next(
            (
                r
                for r in rows or []
                if isinstance(r, dict) and r.get("expiry") == expiry.isoformat()
            ),
            {},
        )
    return {
        "entry_max_pain": row.get("max_pain"),
        "entry_max_pain_degraded": bool(row.get("is_degraded") or row.get("is_stale")),
        "entry_max_pain_breaker": bool(row.get("circuit_breaker_triggered")),
        "entry_max_pain_breaker_pct": row.get("breaker_deviation_pct"),
        "entry_max_pain_expiry": expiry,
    }


def _is_gap_value(value: Any, token: str = "") -> bool:
    """欄位是否為「空值」（對應各 fetch 函式真實的失敗回傳值）。

    - 通則：None、空容器／DataFrame、含 error 的 dict（Skew／PCR／Max Pain 失敗且
      無歷史快取時回含 error 的 dict；日線抓不到為 None 或空 DataFrame）。
    - IV：失敗時回 `IVMetrics(current_iv=None, iv_source="UNAVAILABLE")`，不是 None。
    - ATR15m：資料不足或例外一律回 0.0，故非有限值或 ≤ 0 視為缺失。
    - MP（頭條）：dict 的 max_pain 為 None 視為缺失。
    """
    if value is None:
        return True
    if token == "IV":
        return (
            getattr(value, "iv_source", None) == "UNAVAILABLE"
            or getattr(value, "current_iv", None) is None
        )
    if token == "ATR15m":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        return not math.isfinite(value) or value <= 0
    if isinstance(value, dict):
        if not value or "error" in value:
            return True
        return token == "MP" and value.get("max_pain") is None
    empty = getattr(value, "empty", None)
    if isinstance(empty, bool):  # DataFrame／Series
        return empty
    if isinstance(value, (list, tuple, set)):
        return not value
    return False


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


# 關鍵事件判定。與 cogs/embed_builders/_x_track_gate.py（_is_fomc／_short_name／
# _is_earnings）同步；一致性由 stage 2 的 parity 測試保證。
# JOLTs、失業率、密大、ADP 小非農不計；財報只看 type == "EARNINGS"。
_KEY_NONFARM_UPPER: tuple[str, ...] = ("NONFARM", "NON-FARM", "NON FARM")
_KEY_ADP_EXCLUDE: tuple[str, ...] = ("小非農",)
_KEY_PLAIN_UPPER: tuple[str, ...] = ("ISM", "CPI")  # 順序同閘門：非農→ISM→CPI→FOMC→PCE
_KEY_FOMC_KEYWORDS_RAW: tuple[str, ...] = ("利率決議", "利率決策", "聯邦基金利率")
_KEY_FOMC_KEYWORDS_UPPER: tuple[str, ...] = (
    "FOMC",
    "INTEREST RATE DECISION",
    "FED DECISION",
    "FEDERAL FUNDS RATE",
)
_KEY_FOMC_EXCLUDE_RAW: tuple[str, ...] = ("紀要", "記者會")
_KEY_FOMC_EXCLUDE_UPPER: tuple[str, ...] = ("MINUTES",)
_KEY_PCE_UPPER: str = "PCE"


def _event_field(ev: Any, name: str) -> Any:
    return ev.get(name) if isinstance(ev, dict) else getattr(ev, name, None)


def _is_key_economic_name(raw: str) -> bool:
    upper = raw.upper()
    is_adp = any(k in raw for k in _KEY_ADP_EXCLUDE) or "ADP" in upper
    if not is_adp and ("非農" in raw or any(k in upper for k in _KEY_NONFARM_UPPER)):
        return True
    if any(k in upper for k in _KEY_PLAIN_UPPER):
        return True
    if not (
        any(k in raw for k in _KEY_FOMC_EXCLUDE_RAW)
        or any(k in upper for k in _KEY_FOMC_EXCLUDE_UPPER)
    ) and (
        any(k in raw for k in _KEY_FOMC_KEYWORDS_RAW)
        or any(k in upper for k in _KEY_FOMC_KEYWORDS_UPPER)
    ):
        return True
    return _KEY_PCE_UPPER in upper


def _is_key_event(ev: Any) -> bool:
    if _event_field(ev, "type") == "EARNINGS":
        return True
    if isinstance(ev, dict):
        return _is_key_economic_name(str(ev.get("event") or ""))
    if hasattr(ev, "date") and not hasattr(ev, "event"):
        return True
    return _is_key_economic_name(str(getattr(ev, "event", "") or ""))


def nearest_event_tte_hours(catalysts: Any) -> Optional[float]:
    """最近關鍵事件（tte >= 0、財報未公布）的剩餘小時數；沒有則 None。"""
    best: Optional[float] = None
    for ev in catalysts or []:
        if _event_field(ev, "is_released") is True or not _is_key_event(ev):
            continue
        try:
            tte = float(_event_field(ev, "tte_hours"))
        except (TypeError, ValueError):
            continue
        if tte != tte or tte < 0:
            continue
        if best is None or tte < best:
            best = tte
    return best


# /x 多標的（逗號分隔）批次分析的上限與逾時。
_MAX_BATCH_SYMBOLS = 10  # 單次最多標的數（一則訊息逐檔換頁）
_BATCH_CONCURRENCY = 2  # 同時分析的標的數；CPU／記憶體併發上限，非對外 API 限流
# 整批期限：互動 token 壽命 15 分鐘，結果訊息的 View 逾時（300 秒）移除按鈕仍要用
# 原 token，故 540 + 300 < 900。不設單檔逾時：SingleFlight 以 shield 包住抓取，
# 取消等待端並不會停止抓取，單檔逾時後釋放併發名額只會讓背景抓取越疊越多。
_BATCH_DEADLINE_S = 540.0
# 互動佇列深度超過上限的此比例時，暫停啟動第二檔（併發 2 降為 1）；壓力解除後恢復。
# 這只是批次併發的降載，不是對外限流（對外限流仍只走 rate_gate）。
_BATCH_BACKOFF_QUEUE_RATIO = 0.6
_BATCH_BACKOFF_POLL_S = 1.0  # 壓力偏高時重新檢查的間隔
_PROGRESS_EDIT_TIMEOUT_S = 5.0  # 進度訊息編輯的等待上限（撞 webhook 限流時不拖慢整批）

# 合法代號不含這些分隔字元（見 quote.py `_TICKER_PATTERN`）
_SYMBOL_SPLIT_RE = re.compile(r"[,，、;；\s]+")


def _yahoo_interactive_pressure_high() -> bool:
    """yahoo 互動佇列深度是否超過上限的 `_BATCH_BACKOFF_QUEUE_RATIO`。

    任何例外（取得閘門失敗等）一律視為無壓力，不影響批次分析。
    """
    try:
        from services.rate_gate import get_gate

        gate = get_gate("yahoo")
        return bool(
            gate.queue_depth("interactive")
            > _BATCH_BACKOFF_QUEUE_RATIO * gate.policy.max_depth("interactive")
        )
    except Exception as e:
        logger.debug(f"讀取 yahoo 互動佇列壓力失敗（視為無壓力）: {e}")
        return False


def _oi_pcr_degraded_reason(pcr_data: Any) -> Optional[str]:
    """OI PCR 降級原因：即時值缺失時，有可呈現的快取回「僅快取」，否則「缺失」。

    取值與缺值定義與呈現層 (portfolio_embeds) 相同；快取條件同為 oi_pcr_cached > 0。
    即時值正常回 None。
    """
    if not isinstance(pcr_data, dict):
        return "OI PCR 缺失"
    live = pcr_data.get("oi_pcr", pcr_data.get("pcr"))
    if live is not None and _safe_float(live, 0.0) > 0:
        return None
    cached = pcr_data.get("oi_pcr_cached")
    if cached is not None and _safe_float(cached, 0.0) > 0:
        return "OI PCR 僅快取"
    return "OI PCR 缺失"


def parse_symbol_list(raw: str) -> list[str]:
    """將 /x symbol 參數切成代號清單：支援半／全形逗號、頓號、分號與空白分隔，
    逐段清洗（去 `$`、轉大寫）、丟棄空段，並保序去重。"""
    seen: set[str] = set()
    result: list[str] = []
    for part in _SYMBOL_SPLIT_RE.split(raw or ""):
        sym = _sanitize_ticker(part)
        if sym and sym not in seen:
            seen.add(sym)
            result.append(sym)
    return result


def select_sizing_iv(
    current_iv: float,
    straddle_iv: Optional[float],
    iv_source: Any,
    current_iv_dte: Any,
    iv_scale_corrected: bool,
) -> tuple[float, Optional[str]]:
    """/x 倉位用 IV 的選擇（規則與呈現層 portfolio_embeds 的跨式取代完全一致）。

    近到期 (LIVE_IV 且 DTE <= 2 且未做尺度修正) 或與跨式 IV 背離 >= 2 倍時，
    以跨式反推 IV 取代；近到期但沒有跨式可校驗時沿用原值並回傳降級原因。
    Returns: (sizing_iv, degraded_reason)
    """
    from cogs.embed_builders.portfolio_embeds import _iv_diverged_from_straddle

    near_expiry = (
        iv_source == "LIVE_IV"
        and current_iv_dte is not None
        and int(current_iv_dte) <= 2
        and not iv_scale_corrected
    )
    if straddle_iv and (
        near_expiry or _iv_diverged_from_straddle(current_iv, straddle_iv)
    ):
        return float(straddle_iv), None
    if near_expiry:
        return current_iv, "近到期 IV 未校驗"
    return current_iv, None


# /x 的 Kelly 欄位以「賣出 16Δ Put」為參考單位（單口 Delta 再乘 β×S/SPY×100 換成 SPY 等值股數）
_KELLY_REF_SHORT_PUT_DELTA = 0.16


async def _evaluate_squeeze_for_panel(
    symbol: str, quote_task: "asyncio.Task[Any]"
) -> Optional[Any]:
    """/x 用的多時間框架擠壓評估；沿用 entry_advisor._evaluate_squeeze_long 的否決／降級，
    但刻意不呼叫 evaluation_recorder（互動指令不寫 DB）。失敗回傳 None。"""
    try:
        from market_analysis.squeeze_entry import evaluate_symbol
        from market_analysis.squeeze_entry.vetoes import resolve_long_entry_vetoes

        quote = await quote_task
        spot = _safe_float((quote or {}).get("c"), 0.0)
        if spot <= 0:
            return None
        vetoes, downgrade = await resolve_long_entry_vetoes(symbol)
        return await evaluate_symbol(symbol, spot, vetoes, downgrade)
    except Exception as e:
        logger.warning(f"[{symbol}] /x 擠壓評估失敗: {e}")
        return None


async def _is_mdd_known(user_id: int) -> Optional[bool]:
    """30 日滾動回撤是否可得（唯讀）；讀取失敗視為未知（False）。"""
    try:
        from services import mdd_guard_service

        view = await mdd_guard_service.get_effective_mdd_view(user_id)
        dd = view.last_dd
        return (
            isinstance(dd, (int, float))
            and not isinstance(dd, bool)
            and math.isfinite(dd)
        )
    except Exception as e:
        logger.warning(f"/x 讀取 MDD 狀態失敗 (uid={user_id}): {e}")
        return False


async def _load_valve_blocked(user_id: int) -> Optional[bool]:
    """逃生閥是否封鎖新倉；讀取失敗回 None。"""
    try:
        from services.escape_valve_service import get_escape_valve_entry_block

        block = await get_escape_valve_entry_block(user_id)
    except Exception as e:
        logger.warning(f"/x 讀取逃生閥狀態失敗 (uid={user_id}): {e}")
        return None
    if block is None:
        return False
    return None if block.read_failed else True


async def _load_mdd_level(user_id: int, now_et: datetime) -> Optional[str]:
    """MDD 燈號；非正常燈號直接回傳，正常燈號須出自近期的真實收盤讀值。

    判定條件同推播引擎的加碼燈號；未知（含讀取失敗）回 None。
    """
    try:
        from cogs.trading.push_engine_ch1 import _mdd_eval_is_current
        from services import mdd_guard_service

        view = await mdd_guard_service.get_effective_mdd_view(user_id, now_et.date())
        if view.state != STATE_NORMAL:
            return view.state
        eval_day = view.last_eval_trade_date
        if view.last_dd is None or not math.isfinite(view.last_dd) or eval_day is None:
            return None
        if not await asyncio.to_thread(_mdd_eval_is_current, eval_day, now_et):
            return None
        if not await mdd_guard_service.has_eod_reading(user_id, eval_day):
            return None
    except Exception as e:
        logger.warning(f"/x 讀取 MDD 燈號失敗 (uid={user_id}): {e}")
        return None
    return view.state


async def _load_stage0b_context(
    user_id: int, symbol: str, spot: float, now_et: datetime, macro: Any
) -> Optional[Stage0bContext]:
    """第 0 段 B 提示資料；體制不放行通道 4 時不抓取。"""
    if not isinstance(macro, MacroState) or not macro.allow_channel4:
        return None
    wall, valve_blocked, mdd_level = await asyncio.gather(
        load_entry_call_wall(symbol, spot, now_et.date()),
        _load_valve_blocked(user_id),
        _load_mdd_level(user_id, now_et),
    )
    return Stage0bContext(
        entry_call_wall=wall.call_wall,
        valve_blocked=valve_blocked,
        mdd_level=mdd_level,
    )


async def _load_ch4_active_ticker(user_id: int) -> Optional[str]:
    """使用者持有中的通道 4 標的（唯讀、off-loop）；讀取失敗回 None。"""
    try:
        positions = await asyncio.to_thread(
            push_engine_state.get_engine_positions,
            user_id,
            push_engine_state.MODE_DRY_RUN,
        )
        pos = push_engine_state.ch4_position(positions)
    except Exception as e:
        logger.warning(f"讀取通道 4 持倉失敗 ({user_id}): {e}")
        return None
    if pos is not None and (pos.shares is None or pos.shares > 0):
        return pos.symbol
    return None


async def _load_pin_noise(symbol: str, gex_data: Any) -> Optional[Any]:
    """edge 的 pin_noise（剔週選 CallWall）。GEX 來源沒有該鍵（即時抓取備援）時
    讀 edge 背景快取，不觸發爬蟲；任何失敗回 None。"""
    try:
        from services.push_engine_ch1_inputs import parse_edge_pin_noise

        source = gex_data if isinstance(gex_data, dict) else {}
        if "pin_noise" not in source:
            from services import edge_cache_client

            cached = await edge_cache_client.get_cached_gex(symbol)
            source = cached["data"] if cached else {}
        return parse_edge_pin_noise(source.get("pin_noise"))
    except Exception as e:
        logger.warning(f"[{symbol}] /x 讀取 pin_noise 失敗: {e}")
        return None


async def _throttled_volume_profile(symbol: str) -> Any:
    """Volume Profile 為同步 yfinance 直連：套 Yahoo 預算閘門；冷卻／排隊逾時
    時回 None（面板略過該欄），不得讓例外中斷整個 gather。"""
    from market_analysis.volume_profile import calculate_volume_profile

    try:
        async with market_data_service.yahoo_slot():
            return await asyncio.to_thread(calculate_volume_profile, symbol)
    except (
        market_data_service.YahooRateLimitedError,
        market_data_service.YahooEdgeBusyError,
    ):
        return None


def _retrieve_child_exception(task: "asyncio.Task[Any]") -> None:
    """``done_callback``：取走子任務例外並以 debug 記錄。

    作法比照 ``SingleFlightManager._discard``。呼叫端只會拋出第一個失敗的原例外；
    其餘子任務（含被取消時才拋錯者）的例外若無人取回，asyncio 會在 GC 期印出
    "Task exception was never retrieved"。
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug(f"[深度分析] 子任務以例外結束（已取回）: {exc!r}")


async def _cancel_and_reap(tasks: list["asyncio.Task[Any]"]) -> None:
    """子任務收尾：取消尚未完成者、等它們結束，並取回所有例外。

    刻意不用 ``asyncio.TaskGroup``：它會把子任務例外包成 ``ExceptionGroup``，
    改變呼叫端收到的例外型別；呼叫端必須拿到原本的例外物件。

    取消的語意：經 SingleFlight（``asyncio.shield``）的抓取只代表本函式不再等待，
    共享任務照常跑完並寫回快取；``asyncio.to_thread`` 的執行緒同樣會跑完，
    僅結果被丟棄。
    """
    for task in tasks:
        # 先掛回呼再取消：建立任務中途失敗時 gather 尚未建立，被取消時才拋錯的子任務
        # 沒有其他人取回例外。其餘情形 gather 清單內的子任務由 gather 取回，此回呼一併
        # 作為後備，即使下方的等待被第二次取消打斷，也不會出現
        # "Task exception was never retrieved"。
        task.add_done_callback(_retrieve_child_exception)
    pending = [t for t in tasks if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending)


class SymbolDeepDiveMixin:
    if TYPE_CHECKING:
        bot: Any

    async def _fetch_single_symbol_data_raw(self, symbol: str) -> dict:
        """
        獲取單一標的所需的所有重型量化數據與外部情緒分析。
        供 SingleFlightManager 調度使用。

        這是 `/x symbol:` 互動指令、批次掃描「⚡ 批次分析警示標的」按鈕，以及
        SymbolHubView 分頁切換共用的唯一深度分析資料來源，呼叫端一律已透過
        Discord `interaction.response.defer()` 取得最長 15 分鐘的 followup
        視窗，不再受 3 秒互動逾時限制。因此期權鏈/GEX/IV/Max Pain/Skew/PCR/UOA
        等量化數據一律以 force_live=True 或等效的 force_refresh=True 抓取，
        略過 Edge Snapshot（最舊可能 30 分鐘）與各自的記憶體/SQLite 快取層，
        保證回傳即時資料。標的本身的 1y 日線同樣以 force_refresh=True 抓取：
        面板的「動能與擠壓狀態」以最後一根（盤中為今日成型中）日線計算，
        走 6 小時 `_history_cache` 會讓盤中一直停在盤前預熱寫入的前一日收盤。
        現價/SPY 歷史/總經/Polymarket/基本面論點等其餘數據維持既有
        快取策略不變。

        流程重點：
        1. 範圍共用：整個抓取包在 `x_scope_chain_sharing()` 內（於本函式內進入，
           因此 SingleFlight 的 flight task 與互動指令直呼都各自取得新範圍），
           同一次 /x 內各期權鏈消費者共用 90 秒內即時抓到的鏈。
        2. 分段啟動：第一批（到期日、SPY、總經、報價、擠壓、日線、GEX、ATR15m、
           VWAP、15m K、催化劑、Polymarket、DDP）先跑；待關鍵任務（報價、到期日、
           日線，皆受 Yahoo 閘門管轄）完成，或等滿 `_X_STAGE2_MAX_DELAY_S` 後，
           才啟動第二批（Skew、PCR、UOA、Max Pain、IV、月內 Max Pain、Volume
           Profile），避免期權鏈類請求一開始就把互動佇列塞滿。僅在關鍵任務過慢時
           才會多等最多 `_X_STAGE2_MAX_DELAY_S`（6 秒）。等待迴圈結束前，第一批
           任一任務失敗（含非關鍵者；到期日例外沿用既有語意被吞掉）即立刻收尾並
           拋出原例外，第二批不會啟動。若非關鍵任務（如 Polymarket、DDP）在關鍵
           任務完成或逾時之後才失敗，第二批已啟動，原例外仍經 gather 外拋，兄弟
           任務照常收尾。
        3. 遠月快照：30 天內到期日中，除最近一個未結算者以外，Max Pain 改走 edge
           快照（年齡上限 `_EDGE_SNAPSHOT_MAX_AGE_SECONDS`），並於列上帶
           `snapshot_age_s`。
        4. 缺欄標示：Yahoo 相依欄位因閘門逾時、佇列已滿、冷卻或 edge 忙碌而缺失時，
           以 `fetch_gaps`（欄位代號 → 失敗類型）記錄，僅供面板呈現。
        5. 自動補抓：佇列排空後對可補抓的缺欄（逾時／佇列已滿／忙碌）補抓一次；
           VIX 未知時於同一流程再抓一次總經（僅以非 None 的新值合併，不列入
           `fetch_gaps`）；冷卻中不補；沒有缺欄且 VIX 正常時零額外等待。
        """
        with x_scope_chain_sharing(), record_gate_failures() as symbol_rec:
            return await self._fetch_symbol_raw_in_scope(symbol, symbol_rec)

    async def _fetch_symbol_raw_in_scope(
        self, symbol: str, symbol_rec: GateFailureRecorder
    ) -> dict:
        """`_fetch_single_symbol_data_raw` 的實作主體（已在 /x 範圍與失敗記錄器內）。"""
        from market_analysis.ddp_inspector import DDPInspector
        from market_time import ny_tz
        from datetime import datetime
        from market_analysis.index_microstructure import fetch_symbol_gex_metrics
        from services.calendar_service import calendar_service

        ddp_inspector = DDPInspector(self.bot)
        poly_service = getattr(self.bot, "polymarket_service", None)

        async def _safe_get_poly_markets() -> list:
            if poly_service:
                return await poly_service.get_market_snapshot(limit=0)  # type: ignore
            return []

        owned: list[asyncio.Task[Any]] = []
        # 依完成順序記錄失敗的任務（到期日例外沿用既有語意，不算失敗）。
        failed_order: list[asyncio.Task[Any]] = []
        expiries_holder: list["asyncio.Task[Any]"] = []

        def _on_child_done(task: "asyncio.Task[Any]") -> None:
            if task.cancelled():
                return
            exc = task.exception()  # 順便取回例外
            if exc is not None and not (expiries_holder and task is expiries_holder[0]):
                failed_order.append(task)

        def _spawn(coro: Coroutine[Any, Any, _T]) -> "asyncio.Task[_T]":
            """建立子任務並登記，供失敗或取消時統一收尾。"""
            task = asyncio.create_task(coro)
            owned.append(task)
            task.add_done_callback(_on_child_done)
            return task

        # 逐欄失敗記錄器：欄位代號 → 該欄子任務內的 GateFailureRecorder。
        field_recs: dict[str, GateFailureRecorder] = {}

        async def _tracked(token: str, factory: Callable[[], Awaitable[_T]]) -> _T:
            """在子任務內開啟逐欄記錄器；例外照原樣往外拋，不吞。"""
            with record_gate_failures() as rec:
                try:
                    return await factory()
                finally:
                    field_recs[token] = rec

        def _spawn_tracked(
            token: str, coro: Coroutine[Any, Any, _T]
        ) -> "asyncio.Task[_T]":
            """首次抓取：與舊版相同在建立任務當下就建立協程（建立失敗即時外拋）。
            任務若在開始前被取消，協程由完成回呼關閉，避免 never awaited 警告。"""
            task = _spawn(_tracked(token, lambda: coro))
            task.add_done_callback(lambda _t: coro.close())
            return task

        # 抓取失敗不得與「沒有異常活動」混為一談（供 /x fail-closed）
        uoa_failures: list[str] = []

        async def _get_uoa_with_physical_caps() -> tuple[list, list]:
            try:
                return await SentimentEngine.detect_uoa_with_physical_caps(  # type: ignore[no-any-return]
                    symbol, force_live=True, strict=True
                )
            except Exception as e:
                logger.warning(f"[{symbol}] 獲取 UOA/物理封頂 STO 失敗: {e}")
                uoa_failures.append(type(e).__name__)
                return [], []

        async def _get_daily_history() -> tuple[Any, datetime]:
            # 抓取時間在日線回來當下記錄，而非等整個 gather（Polymarket 等慢任務）結束
            df = await market_data_service.get_history_df(
                symbol, period="1y", interval="1d", force_refresh=True
            )
            return df, datetime.now(ny_tz)

        async def _fetch_month_max_pains(
            get_expiries: Callable[[], Awaitable[Any]],
        ) -> list[dict[str, Any]]:
            try:
                expiries = await get_expiries()
            except Exception as e:
                logger.warning(f"[{symbol}] Failed to fetch expiries: {e}")
                return []

            if not expiries:
                return []

            now_ny = _now_ny()
            today = now_ny.date()
            valid_expiries: list[str] = []
            for exp in expiries:
                try:
                    exp_dt = datetime.strptime(exp, "%Y-%m-%d").date()
                    if 0 <= (exp_dt - today).days <= 30:
                        valid_expiries.append(exp)
                except ValueError:
                    continue

            if not valid_expiries:
                return []
            valid_expiries.sort()

            # 「最近一個未結算」到期日走即時；其餘走 edge 快照（≤ 上限年齡）。
            # 結算判定同 option_expiry_calendar.nearest_weekly_and_monthly。
            live_exp: Optional[str] = None
            for exp in valid_expiries:
                dte = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days
                if dte == 0 and now_ny.hour >= _EXPIRY_SETTLE_HOUR_ET:
                    continue
                live_exp = exp
                break

            def _call(exp: str) -> Awaitable[Any]:
                if exp == live_exp:
                    return SentimentEngine.get_unified_max_pain(
                        symbol, expiry=exp, force_refresh=True
                    )
                return SentimentEngine.get_unified_max_pain(
                    symbol,
                    expiry=exp,
                    force_refresh=False,
                    max_cache_age_s=market_data_service._EDGE_SNAPSHOT_MAX_AGE_SECONDS,
                )

            mp_results = await asyncio.gather(
                *[_call(exp) for exp in valid_expiries], return_exceptions=True
            )

            month_max_pains: list[dict[str, Any]] = []
            for exp, res in zip(valid_expiries, mp_results):
                if isinstance(res, dict) and "error" not in res:
                    row: dict[str, Any] = {
                        "expiry": exp,
                        "max_pain": res.get("max_pain"),
                        "distance_pct": res.get("distance_pct", 0.0),
                        "is_degraded": bool(res.get("is_degraded", 0)),
                        "calculation_mode": res.get("calculation_mode", "OI"),
                    }
                    # 通道閘門需要的旗標；僅在成立時帶上
                    for key in ("is_stale", "circuit_breaker_triggered"):
                        if res.get(key):
                            row[key] = True
                    if res.get("breaker_deviation_pct") is not None:
                        row["breaker_deviation_pct"] = res["breaker_deviation_pct"]
                    if exp != live_exp:
                        age = _snapshot_age_s(res.get("data_as_of"))
                        # 年齡未知＝None（面板顯示「(快照)」）；< 60 秒視同即時，省略該鍵。
                        if age is None or age >= _SNAPSHOT_AGE_MIN_SHOWN_S:
                            row["snapshot_age_s"] = age
                    month_max_pains.append(row)
            return month_max_pains

        # 任一子任務失敗（含建立中途失敗）或本函式被取消時，取消並收回其餘子任務，
        # 原例外原樣往上拋；gather 本身不會取消失敗者的兄弟任務。
        try:
            # 1. 第一批（t=0 並行）：基礎行情、總經與不經期權鏈的任務
            expiries_task = _spawn_tracked(
                "到期日", market_data_service.get_all_option_expiries(symbol)
            )
            expiries_holder.append(expiries_task)
            spy_task = _spawn(market_data_service.get_spy_history_df("1y"))
            macro_task = _spawn(market_data_service.get_macro_environment())
            quote_task = _spawn(market_data_service.get_quote(symbol))
            squeeze_task = _spawn(_evaluate_squeeze_for_panel(symbol, quote_task))
            df_hist_task = _spawn_tracked("日線", _get_daily_history())
            gex_profile_task = _spawn(fetch_symbol_gex_metrics(symbol, force_live=True))
            # 刻意不在此並行 fetch_atr_1d：它內部走的是 get_history_df(symbol, "1y",
            # "1d")——與上方 df_hist_task 同一個 cache key，而 get_history_df 沒有
            # single-flight 去重（快取寫入在 await 之後），兩者同時於 t=0 查快取會在
            # 冷啟動時發出兩次相同的 yfinance/Edge 請求。日線 ATR 改由
            # _process_symbol_hub_data 以 compute_atr_14_from_daily_df 純記憶體計算，
            # 真的算不出來時才在那裡惰性 await（此時快取已被 df_hist_task 寫暖）。
            # atr_15m_task 走 force_refresh=True + 5d/15m 不同 key，不是冗餘，保留。
            atr_15m_task = _spawn_tracked("ATR15m", fetch_atr_15m(symbol))
            # VWAP 與當日區間極值出自同一份 K 線（見 intraday_consistency.py）
            vwap_task = _spawn_tracked("VWAP", fetch_session_stats(symbol))
            bar_15m_task = _spawn_tracked("15m K", get_confirmed_15m_bar(symbol))
            catalysts_task = _spawn(
                calendar_service.get_symbol_catalysts(symbol, days=14)
            )
            poly_task = _spawn(_safe_get_poly_markets())
            ddp_task = _spawn(ddp_inspector.inspect_symbol(symbol))

            batch1 = list(owned)
            critical = (quote_task, expiries_task, df_hist_task)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _X_STAGE2_MAX_DELAY_S

            def _first_failure() -> Optional[BaseException]:
                for t in failed_order:
                    return t.exception()
                for t in batch1:  # 後備：回呼尚未執行的已完成任務（如 eager 工廠）
                    if (
                        t.done()
                        and not t.cancelled()
                        and t is not expiries_task
                        and t.exception() is not None
                    ):
                        return t.exception()
                return None

            # 等關鍵任務完成；期間第一批任一任務失敗即立刻拋原例外（第二批不啟動）。
            while True:
                failure = _first_failure()
                if failure is not None:
                    raise failure
                if all(t.done() for t in critical):
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.wait(
                    [t for t in batch1 if not t.done()],
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )

            # 2. 第二批：期權結構分析任務 (SingleFlight 自動合併相同到期日)
            # 深度分析路徑：一律 force_live/force_refresh=True，保證即時性。
            skew_task = _spawn_tracked(
                "Skew", SentimentEngine.calculate_skew(symbol, force_live=True)
            )
            pcr_task = _spawn_tracked(
                "PCR", SentimentEngine.calculate_pcr(symbol, force_live=True)
            )
            uoa_task = _spawn_tracked("UOA", _get_uoa_with_physical_caps())
            mp_task = _spawn_tracked(
                "MP", SentimentEngine.calculate_max_pain(symbol, _retry=True)
            )
            iv_task = _spawn_tracked(
                "IV",
                SentimentEngine.fetch_and_calculate_iv_metrics(
                    symbol, force_refresh=True
                ),
            )
            month_mp_task = _spawn_tracked(
                "月內MP", _fetch_month_max_pains(lambda: expiries_task)
            )
            vp_task = _spawn_tracked("VP", _throttled_volume_profile(symbol))

            # 3. 全量 Gather
            (
                df_spy,
                macro_raw,
                quote,
                df_hist_pair,
                gex_profile_data,
                vp_data,
                atr_15m_data,
                session_stats_data,
                bar_15m_data,
                catalysts,
                poly_markets,
                ddp_report,
                skew_data,
                pcr_data,
                uoa_pair,
                max_pain_data,
                iv_metrics,
                month_max_pains,
                squeeze_eval,
            ) = await asyncio.gather(
                spy_task,
                macro_task,
                quote_task,
                df_hist_task,
                gex_profile_task,
                vp_task,
                atr_15m_task,
                vwap_task,
                bar_15m_task,
                catalysts_task,
                poly_task,
                ddp_task,
                skew_task,
                pcr_task,
                uoa_task,
                mp_task,
                iv_task,
                month_mp_task,
                squeeze_task,
            )

            # 完整期權到期日清單（任務已完成，僅取結果）：供 /x 推定 GEX 涵蓋的到期日，
            # 不可用 month_max_pains——它會漏掉 Max Pain 計算失敗的到期日。
            try:
                expiries_val: Any = await expiries_task
            except Exception:
                expiries_val = None

            values: dict[str, Any] = {
                "到期日": expiries_val,
                "日線": df_hist_pair,
                "ATR15m": atr_15m_data,
                "VWAP": session_stats_data,
                "15m K": bar_15m_data,
                "Skew": skew_data,
                "PCR": pcr_data,
                "UOA": uoa_pair,
                "MP": max_pain_data,
                "IV": iv_metrics,
                "月內MP": month_max_pains,
                "VP": vp_data,
            }

            def _empty(token: str) -> bool:
                if token == "UOA":
                    # 空 list 代表「沒有異常活動」；只有抓取失敗才算缺欄。
                    return bool(uoa_failures)
                value = values[token]
                if token == "日線":
                    value = value[0]
                return _is_gap_value(value, token)

            def _kind_for(token: str) -> Optional[str]:
                rec = field_recs.get(token)
                own = rec.primary_kind("yahoo") if rec is not None else None
                if own is not None:
                    return own
                if market_data_service.is_yahoo_rate_limited():
                    return "cooldown"  # 冷卻快速路徑不經記錄點
                return symbol_rec.primary_kind("yahoo")  # 涵蓋 SingleFlight 共乘者

            fetch_gaps: dict[str, str] = {}
            for token in _YAHOO_GAP_FIELDS:
                if _empty(token):
                    kind = _kind_for(token)
                    if kind is not None:
                        fetch_gaps[token] = kind

            # 4. 佇列排空後自動補抓一次（冷卻中不補；沒有缺欄且 VIX 正常時零額外等待）
            retry_tokens = [
                t for t, k in fetch_gaps.items() if k in _GAP_RETRYABLE_KINDS
            ]
            retry_macro = macro_raw is None or macro_raw.get("vix") is None
            if (
                retry_tokens or retry_macro
            ) and not market_data_service.is_yahoo_rate_limited():
                gate = get_gate("yahoo")
                drain_deadline = loop.time() + _GAP_RETRY_DRAIN_MAX_WAIT_S
                while gate.queue_depth("interactive") != 0:
                    if loop.time() >= drain_deadline:
                        retry_tokens = []
                        retry_macro = False
                        break
                    await asyncio.sleep(_GAP_RETRY_POLL_S)
                if market_data_service.is_yahoo_rate_limited():
                    retry_tokens = []
                    retry_macro = False
            else:
                retry_tokens = []
                retry_macro = False

            macro_retry_task = None
            if retry_macro:
                # 首輪失敗結果仍在報價快取中；佇列已排空，清掉失敗結果才是真的重抓
                # （不受共用層的重試冷卻限制）。期間別人寫入的成功報價保留。
                market_data_service.drop_failed_quote_cache("^VIX")
                macro_retry_task = _spawn(market_data_service.get_macro_environment())

            if retry_tokens:

                async def _retry_uoa() -> tuple[list, list]:
                    uoa_failures.clear()
                    return await _get_uoa_with_physical_caps()

                factories: dict[str, Callable[[], Awaitable[Any]]] = {
                    "到期日": lambda: market_data_service.get_all_option_expiries(
                        symbol
                    ),
                    "日線": _get_daily_history,
                    "ATR15m": lambda: fetch_atr_15m(symbol),
                    "VWAP": lambda: fetch_session_stats(symbol),
                    "15m K": lambda: get_confirmed_15m_bar(symbol),
                    "Skew": lambda: SentimentEngine.calculate_skew(
                        symbol, force_live=True
                    ),
                    "PCR": lambda: SentimentEngine.calculate_pcr(
                        symbol, force_live=True
                    ),
                    "UOA": _retry_uoa,
                    "MP": lambda: SentimentEngine.calculate_max_pain(
                        symbol, _retry=True
                    ),
                    "IV": lambda: SentimentEngine.fetch_and_calculate_iv_metrics(
                        symbol, force_refresh=True
                    ),
                    # 不依賴已完成的到期日任務：重新取得到期日。
                    "月內MP": lambda: _fetch_month_max_pains(
                        lambda: market_data_service.get_all_option_expiries(symbol)
                    ),
                    "VP": lambda: _throttled_volume_profile(symbol),
                }
                retry_tasks = [
                    _spawn(_tracked(token, factories[token])) for token in retry_tokens
                ]
                retry_results = await asyncio.gather(
                    *retry_tasks, return_exceptions=True
                )
                for token, res in zip(retry_tokens, retry_results):
                    if isinstance(res, BaseException):
                        logger.warning(
                            f"[{symbol}] /x 缺欄補抓失敗（{token}）: {res!r}"
                        )
                        if token == "UOA" and not uoa_failures:
                            uoa_failures.append(type(res).__name__)
                        new_kind = _kind_for(token)
                        if new_kind is not None:
                            fetch_gaps[token] = new_kind
                        continue
                    values[token] = res
                    if _empty(token):
                        new_kind = _kind_for(token)
                        if new_kind is not None:
                            fetch_gaps[token] = new_kind
                        else:
                            fetch_gaps.pop(token, None)
                    else:
                        fetch_gaps.pop(token, None)

            if macro_retry_task is not None:
                try:
                    macro_res = await macro_retry_task
                except Exception as e:
                    logger.warning(f"[{symbol}] /x 總經 (VIX) 補抓失敗: {e!r}")
                else:
                    # 只以非 None 的新值合併，不得蓋掉首輪已取得的油價。
                    fresh = {
                        k: v for k, v in (macro_res or {}).items() if v is not None
                    }
                    if fresh:
                        macro_raw = {**(macro_raw or {}), **fresh}
        except BaseException:
            await _cancel_and_reap(owned)
            raise

        df_hist_1d, df_hist_fetched_at = values["日線"]
        uoa_data, sto_physical_cap_strikes = values["UOA"]
        expiries_final = values["到期日"]
        option_expiries = [str(e) for e in (expiries_final or [])]
        session_stats_data = values["VWAP"]

        return {
            "df_spy": df_spy,
            "macro_raw": macro_raw,
            "quote": quote,
            "skew_data": values["Skew"],
            "pcr_data": values["PCR"],
            "uoa_data": uoa_data,
            "uoa_fetch_failed": bool(uoa_failures),
            # 期權鏈 OI 未就緒（夜間／盤前）旗標；僅供 /x 空狀態文案區分。
            "uoa_oi_missing": last_chain_oi_missing(symbol),
            "sto_physical_cap_strikes": sto_physical_cap_strikes,
            "max_pain_data": values["MP"],
            "iv_metrics": values["IV"],
            "poly_markets": poly_markets,
            "ddp_report": ddp_report,
            "ddp_reason": ddp_inspector.last_fail_reason.get(symbol),
            "squeeze_eval": squeeze_eval,
            "df_hist_1d": df_hist_1d,
            "df_hist_fetched_at": df_hist_fetched_at,
            "month_max_pains": values["月內MP"],
            "option_expiries": option_expiries,
            "gex_profile_data": gex_profile_data,
            "volume_profile": values["VP"],
            "atr_15m": values["ATR15m"],
            "session_vwap": (
                session_stats_data.vwap if session_stats_data is not None else 0.0
            ),
            "session_stats": session_stats_data,
            "bar_15m": values["15m K"],
            "catalysts": catalysts,
            "fetch_gaps": fetch_gaps,
        }

    async def _process_symbol_hub_data(
        self, symbol: str, user_id: int, data: dict[str, Any]
    ) -> dict[str, Any]:
        """將原始抓取的量化與社群數據轉換為標的深度分析 (Tactical Deep-Dive) 統一資料模型。"""
        from services.asset_manager import AssetManager
        from models.asset import ContextType
        from market_analysis.risk_engine import (
            load_available_collateral,
            optimize_position_risk,
        )
        from cogs.unified_terminal.utils import (
            find_matching_polymarket_odds,
            calculate_polymarket_weighted_odds,
        )
        import database

        manager = AssetManager()
        assets = await asyncio.to_thread(
            manager.get_assets, user_id, ContextType.HOLDING
        )
        stock_cost_raw = next(
            (a.metadata.get("avg_cost", 0.0) for a in assets if a.symbol == symbol),
            0.0,
        )
        stock_cost = _safe_float(stock_cost_raw, 0.0)

        df_spy = data["df_spy"]
        macro_raw = data["macro_raw"]
        quote = data["quote"]
        skew_data = data["skew_data"]
        pcr_data = data["pcr_data"]
        uoa_data = data["uoa_data"]
        sto_physical_cap_strikes = data.get("sto_physical_cap_strikes", [])
        max_pain_data = data["max_pain_data"]
        iv_metrics = data["iv_metrics"]
        poly_markets = data["poly_markets"]
        ddp_report = data["ddp_report"]
        df_hist_1d = data["df_hist_1d"]
        gex_profile_data = data.get("gex_profile_data")
        vp_data = data.get("volume_profile")
        catalysts = data.get("catalysts", [])

        # SPY / VIX 未知時為 None（不補 670 / 18.0 / 75.0 備援常數）。
        spy_price: Optional[float] = (
            _safe_float(df_spy["Close"].iloc[-1], 0.0) or None
            if df_spy is not None and not df_spy.empty
            else None
        )
        from market_analysis.risk_engine import build_macro_context

        macro_data = build_macro_context(macro_raw or {})
        vix_now = macro_data.vix if macro_data is not None else None

        # 並行執行技術指標分析與 Polymarket 機率解析
        math_task = market_math.analyze_symbol(
            symbol, stock_cost, df_spy, spy_price, vix_spot=vix_now
        )
        poly_task = find_matching_polymarket_odds(symbol, poly_markets, bot=self.bot)
        poly_summary_task = calculate_polymarket_weighted_odds(
            symbol, poly_markets, bot=self.bot
        )

        result_math, poly_odds, poly_summary = await asyncio.gather(
            math_task, poly_task, poly_summary_task
        )
        result: dict[str, Any] = (
            result_math
            if isinstance(result_math, dict) and result_math
            else {"symbol": symbol, "stock_cost": stock_cost, "price": 0.0}
        )

        from market_analysis.squeeze_entry.timeframes import GREEN_DOT_LOOKBACK

        psq_result = analyze_psq(
            df_hist_1d, vix_spot=vix_now, green_dot_lookback=GREEN_DOT_LOOKBACK["D"]
        )
        if psq_result:
            result["psq_result"] = psq_result
            is_df_valid = df_hist_1d is not None and not df_hist_1d.empty
            result["price"] = (
                _safe_float(df_hist_1d["Close"].iloc[-1], 0.0)
                if is_df_valid
                else _safe_float(result.get("price"), 0.0)
            )

        # 日高低點與 VWAP／15m K 棒必須出自可相容的資料源：Tier 0 報價是 IEX
        # 單一交易所成交，極值比全市場窄，這裡以同一份全市場 K 線放寬之。
        from datetime import datetime as _dt

        from market_analysis.intraday_consistency import (
            assess_15m_bar,
            is_vwap_within_range,
            reconcile_daily_range,
        )
        from market_time import get_23x5_session_date, is_market_open, ny_tz

        now_ny = _dt.now(ny_tz)

        # 擠壓欄位的資料時間：最後一根日線（tz-naive US/Eastern）與抓取時刻。
        # 今日那一根在盤中仍在成型，呈現層須標明，避免誤讀為已收盤定案。
        if psq_result and df_hist_1d is not None and not df_hist_1d.empty:
            last_bar_ts = df_hist_1d.index[-1]
            if hasattr(last_bar_ts, "date"):
                psq_bar_date = last_bar_ts.date()
                result["psq_bar_date"] = psq_bar_date
                result["psq_bar_is_live"] = psq_bar_date == now_ny.date() and bool(
                    is_market_open()
                )
            result["psq_fetched_at"] = data.get("df_hist_fetched_at")

        session_stats = data.get("session_stats")
        if isinstance(quote, dict) and session_stats is not None:
            quote, range_fixed = reconcile_daily_range(
                quote,
                session_stats.high,
                session_stats.low,
                session_stats.session_date,
                now_ny.date(),
            )
            if range_fixed:
                logger.info(
                    f"[{symbol}] 報價日高低點以全市場 15m K 線校正: "
                    f"H={quote.get('h')} L={quote.get('l')}"
                )
        result["quote"] = quote

        safe_skew = skew_data if isinstance(skew_data, dict) else {}
        result["skew"] = _safe_float(safe_skew.get("skew"), 0.0)
        # calculate_skew() 已在同一個 dict 內回傳分位（與它寫入歷史的那筆值同源）。
        # 舊實作拿 _safe_float(..., 0.0) 的結果再查一次 DB 重算，缺資料時等於用
        # 假的 0.0 去排名；直接沿用上游回傳值即可，順帶省下一次查詢。
        result["skew_percentile"] = safe_skew.get("skew_percentile")
        result["skew_sample_size"] = safe_skew.get("skew_sample_size")
        # 母體來源與分位同源（同一個 calculate_skew 結果）；僅供前向蒐集記錄，
        # 不顯示於任何 embed。取不到（快取／中性回退）則為 None。
        result["skew_percentile_source"] = safe_skew.get("skew_percentile_source")

        result["pcr"] = pcr_data if pcr_data is not None else {}
        result["uoa"] = uoa_data if uoa_data is not None else []
        result["uoa_oi_missing"] = data.get("uoa_oi_missing")
        result["uoa_fetch_failed"] = bool(data.get("uoa_fetch_failed"))
        result["fetch_gaps"] = dict(data.get("fetch_gaps") or {})
        result["sto_physical_cap_strikes"] = (
            sto_physical_cap_strikes if sto_physical_cap_strikes is not None else []
        )

        result["iv_data"] = iv_metrics
        iv_rank_raw = (
            iv_metrics.get("iv_rank")
            if isinstance(iv_metrics, dict)
            else getattr(iv_metrics, "iv_rank", None)
        )
        # 樣本不足時保留 None（未知）；補 0.0 會讓下游把它當成「極低 IVR」
        result["iv_rank"] = (
            _safe_float(iv_rank_raw, 0.0) if iv_rank_raw is not None else None
        )
        raw_em_context = await SentimentEngine.get_expected_move(
            symbol, quote=quote, iv_metrics=iv_metrics
        )
        em_context: dict[str, Any] = (
            raw_em_context if isinstance(raw_em_context, dict) else {}
        )
        # 跨式以定價當下的現價（盤後為最新收盤）為中心，而非昨日前收。
        if isinstance(iv_metrics, dict):
            _ref_spot = _safe_float(iv_metrics.get("reference_spot_price"), 0.0)
        else:
            _ref_spot = _safe_float(
                getattr(iv_metrics, "reference_spot_price", None), 0.0
            )
        if (
            em_context
            and _ref_spot > 0
            and _safe_float(em_context.get("expected_move_weekly"), 0.0) > 0
        ):
            from market_analysis.sentiment.iv_metrics import IVContext

            em_context = IVContext.build_expected_move(
                symbol,
                expected_move_weekly=_safe_float(
                    em_context.get("expected_move_weekly")
                ),
                reference_price=_ref_spot,
                current_price=_safe_float(em_context.get("current_price"), 0.0),
            )
            em_context["reference_label"] = "現價" if is_market_open() else "最新收盤"
        elif em_context:
            em_context["reference_label"] = "前收"
        result["expected_move_context"] = em_context

        safe_mp = max_pain_data if isinstance(max_pain_data, dict) else {}
        result["max_pain"] = _safe_float(safe_mp.get("max_pain"), 0.0)
        # 30% 斷路器：max_pain 仍維持 0.0（fail-closed），另帶旗標與帶號偏離值供呈現
        result["max_pain_breaker"] = bool(safe_mp.get("circuit_breaker_triggered"))
        _bk_pct = safe_mp.get("breaker_deviation_pct")
        result["max_pain_breaker_pct"] = (
            float(_bk_pct)
            if isinstance(_bk_pct, (int, float))
            and not isinstance(_bk_pct, bool)
            and math.isfinite(_bk_pct)
            else None
        )
        # 頭條 Max Pain 實際鎖定的到期日：結算前 1σ 必須用同一檔的 DTE
        result["max_pain_expiry"] = safe_mp.get("expiry")
        result["max_pain_degraded"] = bool(
            not isinstance(max_pain_data, dict)
            or safe_mp.get("is_stale")
            or safe_mp.get("is_degraded")
            or safe_mp.get("calculation_mode") == "Volume"
            or "error" in safe_mp
        )
        result["month_max_pains"] = data.get("month_max_pains", [])
        result["option_expiries"] = data.get("option_expiries", [])
        # 通道閘門的 Max Pain 與推播引擎同一到期日與 20 日低點；面板頭條痛點不變
        result.update(
            _entry_max_pain_fields(
                result["month_max_pains"],
                entry_max_pain_expiry(result["option_expiries"], now_ny.date()),
            )
        )
        result["low_20d"] = low_20d_from_daily_df(df_hist_1d, now_ny.date())
        # 與雷達同源注入 20 日平均成交額（淺拷貝，不改共用快取；見 with_adv_dollar_20d）。
        gex_profile_data = with_adv_dollar_20d(
            gex_profile_data, df_hist_1d, _safe_float(result.get("price"), 0.0)
        )
        prev_call_wall_val: Optional[float] = None
        raw_prev_cw = data.get("previous_call_wall")
        if raw_prev_cw is None and isinstance(gex_profile_data, dict):
            raw_prev_cw = gex_profile_data.get("previous_call_wall")
        if raw_prev_cw is not None:
            parsed_prev_cw = _safe_float(raw_prev_cw, 0.0)
            if parsed_prev_cw > 0.0:
                prev_call_wall_val = parsed_prev_cw
        if prev_call_wall_val is None:
            try:
                from database.market_cache import (
                    WALL_TRACKING_EXPIRY,
                    get_market_cache,
                )

                mc = await asyncio.to_thread(
                    get_market_cache, symbol, WALL_TRACKING_EXPIRY
                )
                if isinstance(mc, dict) and mc.get("previous_call_wall") is not None:
                    parsed_mc_cw = _safe_float(mc.get("previous_call_wall"), 0.0)
                    if parsed_mc_cw > 0.0:
                        prev_call_wall_val = parsed_mc_cw
            except Exception as e:
                logger.debug(f"[{symbol}] 讀取 previous_call_wall 快取失敗: {e}")

        result["previous_call_wall"] = prev_call_wall_val
        if isinstance(gex_profile_data, dict) and prev_call_wall_val is not None:
            gex_profile_data = {
                **gex_profile_data,
                "previous_call_wall": prev_call_wall_val,
            }
        result["gex_profile_data"] = gex_profile_data

        market_regime_val = data.get("market_regime")
        if not market_regime_val:
            try:
                from market_analysis.index_microstructure import get_market_regime

                market_regime_val = await get_market_regime()
            except Exception as e:
                logger.debug(f"[{symbol}] 取得 market_regime 失敗: {e}")
                market_regime_val = None
        result["market_regime"] = market_regime_val
        result["macro_state"] = await get_shared_macro_state(user_id)
        (
            result["macro_mdd_known"],
            result["pin_noise"],
            result["stage0b_context"],
            result["ch4_active_ticker"],
        ) = await asyncio.gather(
            _is_mdd_known(user_id),
            _load_pin_noise(symbol, gex_profile_data),
            _load_stage0b_context(
                user_id,
                symbol,
                _safe_float(result.get("price"), 0.0),
                now_ny,
                result["macro_state"],
            ),
            _load_ch4_active_ticker(user_id),
        )

        # STO 封頂追蹤恆為啟用（讀取失敗仍不等於沒有封頂）
        result["sto_tracking_enabled"] = True
        try:
            result["sto_cap_records"] = tuple(
                await asyncio.to_thread(
                    push_engine_state.get_active_sto_caps,
                    push_engine_state.MODE_DRY_RUN,
                    symbol,
                )
            )
            result["sto_cap_records_ok"] = True
        except Exception as e:
            logger.warning(f"[{symbol}] 讀取 STO 封頂狀態失敗: {e}")
            result["sto_cap_records"] = ()
            result["sto_cap_records_ok"] = False
        result["catalysts"] = catalysts

        safe_ddp = ddp_report if isinstance(ddp_report, dict) else {}
        result["is_ddp"] = bool(safe_ddp.get("is_ddp", False))
        result["ddp_reason"] = data.get("ddp_reason")
        squeeze_eval_obj = data.get("squeeze_eval")
        result["squeeze_eval"] = squeeze_eval_obj
        rsi_reentry = getattr(squeeze_eval_obj, "rsi_reentry", None)
        if rsi_reentry is None and df_hist_1d is not None and not df_hist_1d.empty:
            from market_analysis.rsi_reentry import compute_rsi_reentry

            rsi_reentry = compute_rsi_reentry(df_hist_1d, now_ny.date())
        result["rsi_reentry"] = rsi_reentry
        result["vix"] = vix_now
        result["spy_price"] = spy_price

        result["polymarket_odds"] = poly_odds
        result["polymarket_summary"] = poly_summary

        safe_vp = vp_data if isinstance(vp_data, dict) else {}
        result["volume_profile"] = safe_vp
        result["atr_15m"] = _safe_float(data.get("atr_15m"), 0.0)
        session_vwap_val = _safe_float(data.get("session_vwap"), 0.0)
        safe_quote = quote if isinstance(quote, dict) else {}
        day_high = _safe_float(safe_quote.get("h"), 0.0)
        day_low = _safe_float(safe_quote.get("l"), 0.0)
        if (
            session_vwap_val > 0
            and day_high > 0
            and day_low > 0
            and not is_vwap_within_range(session_vwap_val, day_high, day_low)
        ):
            # 放寬區間後仍在區間外 → 兩源不屬於同一時段，寧可顯示缺失也不給假錨點
            logger.warning(
                f"[{symbol}] Session VWAP {session_vwap_val:.2f} 超出當日區間 "
                f"[{day_low:.2f}, {day_high:.2f}]，視為資料異常"
            )
            session_vwap_val = 0.0
        result["session_vwap"] = session_vwap_val

        # ATR₁D 取數階梯（刻意「先用手上已有的，最後才發網路請求」）：
        #   1. 已 gather 到的日線 frame 就地純記憶體計算
        #   2. 呼叫端顯式帶入的 atr_1d / atr_14（0.01 為 EnhancedWatchlistMetrics
        #      的佔位值，須視為缺失）
        #   3. 惰性 await fetch_atr_1d()——此時 df_hist_task 已把 1y/1d 快取寫暖，
        #      快樂路徑是快取命中零網路；df_hist 真的抓失敗時這層提供一次重試。
        # 少了第 3 層，日線抓取失敗就會讓下游「上檔壓力」欄位回到
        # ⚠ 數據缺失（ATR₁D）的降級揭露。
        atr_14_val = compute_atr_14_from_daily_df(df_hist_1d)
        if atr_14_val <= 0.0 or abs(atr_14_val - 0.01) < 1e-6:
            c_1d = _safe_float(data.get("atr_1d"), 0.0)
            c_14 = _safe_float(data.get("atr_14"), 0.0)
            candidate = c_1d if (c_1d > 0.0 and abs(c_1d - 0.01) >= 1e-6) else c_14
            if candidate > 0.0 and abs(candidate - 0.01) >= 1e-6:
                atr_14_val = candidate
        if atr_14_val <= 0.0 or abs(atr_14_val - 0.01) < 1e-6:
            try:
                lazy_atr_1d = await fetch_atr_1d(symbol)
            except Exception as e:  # pragma: no cover - fetch 端已 fail-safe
                logger.warning(f"[{symbol}] ATR₁D 惰性回抓失敗: {e}")
                lazy_atr_1d = 0.0
            if lazy_atr_1d > 0.0 and abs(lazy_atr_1d - 0.01) >= 1e-6:
                atr_14_val = lazy_atr_1d
        result["atr_14"] = atr_14_val
        result["atr_1d"] = atr_14_val

        bar_15m = data.get("bar_15m")
        result["bar_15m"] = bar_15m
        if bar_15m is not None:

            def _extract_val(k: str) -> Any:
                if hasattr(bar_15m, k):
                    return getattr(bar_15m, k, None)
                if isinstance(bar_15m, dict):
                    return bar_15m.get(k)
                return None

            def _clean_float(v: Any) -> Optional[float]:
                if v is None:
                    return None
                try:
                    f = float(v)
                    return None if math.isnan(f) else f
                except (TypeError, ValueError):
                    return None

            c_15m = _clean_float(_extract_val("close"))
            o_15m = _clean_float(_extract_val("open"))
            h_15m = _clean_float(_extract_val("high"))
            l_15m = _clean_float(_extract_val("low"))
            v_15m = _clean_float(_extract_val("volume"))
            sma_15m = _clean_float(
                _extract_val("avg_volume")
                if _extract_val("avg_volume") is not None
                else _extract_val("volume_15m_sma20")
            )
            rvol = (
                (v_15m / sma_15m)
                if (v_15m is not None and sma_15m is not None and sma_15m > 0)
                else None
            )

            bar_time_raw = _extract_val("bar_time")
            bar_time = bar_time_raw if isinstance(bar_time_raw, _dt) else None
            assessment = assess_15m_bar(
                bar_time,
                h_15m,
                l_15m,
                v_15m,
                now_ny=now_ny,
                market_open=bool(is_market_open()),
                day_high=day_high,
                day_low=day_low,
                session_date=(
                    session_stats.session_date if session_stats is not None else None
                ),
                session_volume=(
                    session_stats.volume if session_stats is not None else None
                ),
                session_bar_count=(
                    session_stats.bar_count if session_stats is not None else 0
                ),
            )
            result["bar_15m_time"] = bar_time
            result["bar_15m_notes"] = assessment.notes
            tod_avg = _clean_float(_extract_val("tod_avg_volume"))
            # /x 以同時段中位數為基準（抗單日離群）；沒有時退回平均。
            tod_median = _clean_float(_extract_val("tod_median_volume"))
            tod_base = tod_median if tod_median is not None else tod_avg
            # 面板標籤必須如實標示實際採用的統計（中位數缺失而退回平均時不得標中位數）
            result["tod_stat"] = "median" if tod_median is not None else "mean"
            rvol_tod = (
                (v_15m / tod_base)
                if (v_15m is not None and tod_base is not None and tod_base > 0)
                else None
            )
            if assessment.is_prior_session:
                # 前一交易日的最後一根（收盤競價）量比不是今日即時量比
                rvol = None
                rvol_tod = None
            if assessment.is_stale or assessment.is_anomalous:
                # 凍結或合併的 K 棒量比沒有意義，不得當成「放量」呈現
                rvol = None
                rvol_tod = None
                logger.warning(
                    f"[{symbol}] 15m K 棒一致性檢查未通過: {assessment.notes}"
                )

            result["open_15m"] = o_15m
            result["high_15m"] = h_15m
            result["low_15m"] = l_15m
            result["close_15m"] = c_15m
            result["volume_15m"] = v_15m
            result["volume_15m_sma20"] = sma_15m
            result["rvol_15m"] = rvol
            result["volume_15m_tod_avg"] = tod_avg
            result["rvol_15m_tod"] = rvol_tod
            result["tod_sample_count"] = _extract_val("tod_sample_count") or 0
            # 盤前／休市／跨午夜夜盤改比對 23/5 交易日，避免 20:00–00:00 ET K 棒跨日被誤判為前日
            result["bar_15m_is_prior_session"] = (
                bar_time is not None
                and get_23x5_session_date(bar_time) != get_23x5_session_date(now_ny)
            )

        result["session_vwap_date"] = (
            session_stats.session_date if session_stats is not None else None
        )

        # TDP 估值三擊判斷: 現價 < EMA 21 且 現價 < Max Pain 且 現價 < V-POC
        ema_21 = (
            df_hist_1d["Close"].ewm(span=21, adjust=False).mean().iloc[-1]
            if df_hist_1d is not None and not df_hist_1d.empty
            else 0.0
        )
        vpoc = _safe_float(safe_vp.get("hvn"), 0.0)
        max_pain = _safe_float(result.get("max_pain"), 0.0)
        price = _safe_float(result.get("price"), 0.0)

        if result.get("is_ddp"):
            if price > 0 and ema_21 > 0 and max_pain > 0 and vpoc > 0:
                if price < ema_21 and price < max_pain and price < vpoc:
                    result["is_ddp"] = True
                    result["tdp_activated"] = True

                    psq_res = result.get("psq_result", {})
                    is_sqz = (
                        psq_res.get("is_squeezing", False)
                        if isinstance(psq_res, dict)
                        else getattr(psq_res, "is_squeezing", False)
                    )
                    if is_sqz:
                        result["tdpq_activated"] = True
        ctx = await asyncio.to_thread(database.get_full_user_context, user_id)

        try:
            user_capital = _safe_float(getattr(ctx, "capital", 100000.0), 100000.0)
            # risk_limit 是百分比單位 (DB 預設 15.0)；舊備援值 0.05 會被當成 0.05%。
            risk_limit = _safe_float(getattr(ctx, "risk_limit", 15.0), 15.0)
            raw_stock_iv = (
                iv_metrics.get("current_iv")
                if isinstance(iv_metrics, dict)
                else getattr(iv_metrics, "current_iv", None)
            )
            stock_iv_val = _safe_float(raw_stock_iv, 0.0)

            def _iv_field(name: str) -> Any:
                return (
                    iv_metrics.get(name)
                    if isinstance(iv_metrics, dict)
                    else getattr(iv_metrics, name, None)
                )

            # 倉位用 IV：近到期或與跨式背離時改用跨式 IV（同呈現層規則）。
            stock_iv_val, sizing_iv_reason = select_sizing_iv(
                stock_iv_val,
                _safe_float(_iv_field("straddle_implied_iv"), 0.0) or None,
                _iv_field("iv_source"),
                _iv_field("current_iv_dte"),
                bool(_iv_field("iv_scale_corrected")),
            )
            # 0.40 只是讓公式可算的佔位值；真實 IV 缺失以 stock_iv_unknown 交給引擎 fail-closed。
            stock_iv_unknown = stock_iv_val <= 0
            stock_iv = stock_iv_val if stock_iv_val > 0 else 0.40
            # PCR 缺值為 None (NRO 不做 PCR 修正)，不補 0.8。
            vol_pcr: Optional[float] = (
                _safe_float(pcr_data.get("volume_pcr"))
                if isinstance(pcr_data, dict) and pcr_data.get("volume_pcr") is not None
                else None
            )
            skew_val = _safe_float(safe_skew.get("skew"), 0.0)

            degraded_reasons: list[str] = []
            if sizing_iv_reason:
                degraded_reasons.append(sizing_iv_reason)
            if result.get("iv_rank") is None:
                degraded_reasons.append("IV Rank 缺失")
            if vol_pcr is None:
                degraded_reasons.append("Volume PCR 缺失")
            oi_pcr_reason = _oi_pcr_degraded_reason(pcr_data)
            if oi_pcr_reason:
                degraded_reasons.append(oi_pcr_reason)
            if isinstance(gex_profile_data, dict) and gex_profile_data.get(
                "_is_stale_cache"
            ):
                degraded_reasons.append("GEX 快取逾時")

            # 單口 β 加權 Delta（SPY 等值股數），與 strategy/analyze.py 同定義：
            # Δ × β × (股價/SPY) × 100。舊版寫死 0.16 少乘了後三項。
            from market_analysis.risk_engine import calculate_beta_strict

            beta = (
                calculate_beta_strict(df_hist_1d, df_spy)
                if df_hist_1d is not None and df_spy is not None
                else None
            )
            if beta is None:
                degraded_reasons.append("Beta 資料不足（以 1.0 計）")
            beta_eff = beta if beta is not None else 1.0
            px = _safe_float(safe_quote.get("c"), 0.0) or _safe_float(
                result.get("price"), 0.0
            )
            unit_wd = (
                _KELLY_REF_SHORT_PUT_DELTA * beta_eff * (px / spy_price) * 100.0
                if spy_price and px > 0
                else 0.0
            )
            result["kelly_beta"] = beta
            event_tte = nearest_event_tte_hours(catalysts)
            result["kelly_event_tte_hours"] = event_tte
            # 引擎吃帶號合約 Delta（賣 Put 的 Delta 為負）；顯示值維持量值。
            result["kelly_unit_weighted_delta"] = abs(unit_wd)

            # 帳戶資料讀取失敗：不以佔位資金定倉，fail closed 為 0 口 + 警示。
            if getattr(ctx, "load_failed", False) is True:
                from models.quant import OptimizationResult
                from database.user_settings import USER_CONTEXT_LOAD_FAILED_WARNING

                result["kelly_sizing"] = OptimizationResult(
                    suggested_contracts=0,
                    exposure_pct=0.0,
                    warnings=[USER_CONTEXT_LOAD_FAILED_WARNING],
                )
                return result

            # 現金擔保上限：可動用現金 = 現金儲備 − 未平倉 Short Put 擔保金。
            cash_reserve = _safe_float(getattr(ctx, "cash_reserve", 0.0), 0.0)
            available_collateral, collateral_warning = await load_available_collateral(
                user_id, cash_reserve
            )

            opt_result = optimize_position_risk(
                current_delta=0.0,
                unit_weighted_delta=-unit_wd,
                user_capital=user_capital,
                spy_price=spy_price if spy_price is not None else 0.0,
                stock_iv=stock_iv,
                strategy="STO_PUT",
                macro_data=macro_data,
                risk_limit=risk_limit,
                vix_spot=vix_now,
                pcr=vol_pcr,
                skew=skew_val,
                vix_unknown=macro_data is None,
                stock_iv_unknown=stock_iv_unknown,
                data_degraded_reasons=degraded_reasons,
                collateral_per_contract=px * 100.0 if px > 0 else None,
                available_collateral=available_collateral,
                iv_ratio_adjust=False,
                event_tte_hours=event_tte,
            )
            if collateral_warning:
                opt_result.warnings.append(collateral_warning)
            result["kelly_sizing"] = opt_result
        except Exception as e:
            logger.warning(f"[{symbol}] Kelly sizing calculation skipped: {e}")

        return result

    async def _build_symbol_hub_page(self, symbol: str, user_id: int) -> SymbolHubPage:
        """建構單一標的的分析頁；任何失敗皆回傳錯誤頁（base_data 為 None），不拋例外。

        單檔與多檔流程共用。例外細節只寫入日誌，不顯示給使用者。
        """
        # 與 market_data_service 各抓取函式同一套清洗規則（去空白、去 `$` 前後綴、
        # 轉大寫，保留 BRK.B 的 `.`）。只做 upper() 會讓 " nvda" 以 " NVDA" 通過
        # validate_symbol（其內部自行 strip），卻以帶空白的代號組 SingleFlight 鍵、
        # 比對持倉成本、傳給不自行清洗的下游；"$NVDA" 則會被誤判為無效代號。
        symbol = _sanitize_ticker(symbol)
        try:
            if not symbol or not await market_data_service.validate_symbol(symbol):
                error_emb = create_error_embed(
                    (
                        f"無效的標的代號: `{symbol}`"
                        if symbol
                        else "請輸入有效的股票代號（例如 NVDA、BRK.B）。"
                    ),
                    title="輸入錯誤",
                )
                return SymbolHubPage(symbol, None, error_emb)

            # 🚀 Task 2 Hook: Coalesced fetch using SingleFlightManager
            from services.single_flight import SingleFlightManager

            data = await SingleFlightManager.run(
                f"single_hub_{symbol}",
                self._fetch_single_symbol_data_raw,
                symbol,
            )

            result = await self._process_symbol_hub_data(symbol, user_id, data)

            main_embed = create_tactical_symbol_embed(result)
            return SymbolHubPage(symbol, result, main_embed)

        except Exception as e:
            logger.exception(f"Symbol Hub Error for {symbol}: {e}")
            error_emb = create_error_embed(
                f"載入 `{symbol}` 資料時發生錯誤，請稍後再試。"
            )
            return SymbolHubPage(symbol, None, error_emb)

    @market_data_service.interactive
    async def _run_single_symbol_hub(
        self,
        interaction: discord.Interaction,
        symbol: str,
        user_id: int,
        embeds_accumulator: Optional[List[discord.Embed]] = None,
    ) -> Any:
        page = await self._build_symbol_hub_page(symbol, user_id)

        if embeds_accumulator is not None:
            embeds_accumulator.append(page.embed)
            return

        if page.base_data is None:
            return await interaction.followup.send(embed=page.embed, ephemeral=True)

        view = SymbolHubView(page.symbol, user_id, self.bot)
        view.base_data = page.base_data
        # wait=True：讓 View 以 message id 登記。未帶時會以 message_id=None 登記，
        # 而 SymbolHubView 的 custom_id 固定，後送出的 /x 會覆蓋前一個 View，
        # 點舊訊息的按鈕會作用在最新那個 View 上。
        await interaction.followup.send(
            embed=page.embed, view=view, ephemeral=True, wait=True
        )

    async def _gather_symbol_hub_pages(
        self,
        symbols: list[str],
        user_id: int,
        on_progress: Callable[[int, int], Awaitable[None]],
    ) -> list[SymbolHubPage]:
        """並行分析多檔並依輸入順序回傳分頁（逾時／例外者為錯誤頁）。

        `on_progress(done, total)` 由此處依序呼叫（數字單調遞增）；其例外與逾時
        皆被吞掉，不拖慢整批。供 /x 多標的與批次雷達的警示按鈕共用。
        """
        from services.llm_service import is_memory_safe

        total = len(symbols)
        # CPU／記憶體併發上限，不是對外 API 限流（對外限流仍由 rate_gate 負責）。
        # 名額持有到該檔抓取真正結束（不設單檔逾時），背景抓取數因此不超過此值。
        sem = asyncio.Semaphore(_BATCH_CONCURRENCY)
        # 目前正在抓取的標的數；互動佇列壓力高時，已有一檔在跑就不啟動下一檔。
        active = [0]
        backoff_logged = [False]
        # 放行排隊鎖（FIFO）：同一時間只有隊首檢查壓力，後到者不得越過等待中的標的
        admission = asyncio.Lock()

        def _error_page(sym: str, message: str, title: str) -> SymbolHubPage:
            return SymbolHubPage(sym, None, create_error_embed(message, title=title))

        async def _analyze(sym: str) -> SymbolHubPage:
            async with sem:
                if not is_memory_safe():
                    return _error_page(
                        sym, f"記憶體水位過高，已略過 `{sym}`。", "資源不足"
                    )
                async with admission:
                    while active[0] > 0 and _yahoo_interactive_pressure_high():
                        if not backoff_logged[0]:
                            backoff_logged[0] = True
                            logger.info(
                                "/x 多標的：yahoo 互動佇列壓力偏高，暫停啟動下一檔，"
                                "待壓力解除後再繼續"
                            )
                        await asyncio.sleep(_BATCH_BACKOFF_POLL_S)
                    # 最後一次檢查與計數之間不得 await，確保原子性
                    active[0] += 1
                try:
                    return await self._build_symbol_hub_page(sym, user_id)
                finally:
                    active[0] -= 1

        tasks = [asyncio.create_task(_analyze(sym)) for sym in symbols]

        # 進度更新由此處依序送出（數字單調遞增），不佔用各檔任務的時間
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BATCH_DEADLINE_S
        pending: set[asyncio.Task[SymbolHubPage]] = set(tasks)
        while pending:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            _, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            if pending:
                try:
                    await asyncio.wait_for(
                        on_progress(total - len(pending), total),
                        _PROGRESS_EDIT_TIMEOUT_S,
                    )
                except Exception as e:
                    logger.debug(f"多檔進度更新失敗（忽略）: {e}")
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        # 依輸入順序重組；未完成者為逾時頁，例外者為一般錯誤頁
        pages: list[SymbolHubPage] = []
        for sym, t in zip(symbols, tasks):
            if t.cancelled():
                pages.append(
                    _error_page(sym, f"⏱️ `{sym}` 分析逾時，請改為單獨查詢。", "逾時")
                )
            elif t.exception() is not None:
                logger.error(f"多檔分析任務例外 {sym}: {t.exception()!r}")
                pages.append(
                    _error_page(
                        sym, f"載入 `{sym}` 資料時發生錯誤，請稍後再試。", "錯誤"
                    )
                )
            else:
                pages.append(t.result())
        return pages

    @staticmethod
    def _all_failed_embed(pages: list[SymbolHubPage]) -> discord.Embed:
        """全部標的皆載入失敗時，逐檔列出原因（無效代號／資源不足／逾時），
        避免使用者誤以為系統故障。"""
        reasons = "\n".join(
            f"• {p.symbol or '（空白）'}：{p.embed.description or '載入失敗'}"
            for p in pages
        )
        return create_error_embed(f"以下標的皆無法載入：\n{reasons}", title="載入失敗")

    @market_data_service.interactive
    async def _run_multi_symbol_hub(
        self,
        interaction: discord.Interaction,
        symbols: list[str],
        user_id: int,
    ) -> Any:
        """多標的深度分析：全程不使用 followup，結果以單則訊息逐檔換頁呈現。"""

        async def _progress(done: int, total: int) -> None:
            await interaction.edit_original_response(
                content=f"⏳ 分析中 {done}/{total}…"
            )

        pages = await self._gather_symbol_hub_pages(symbols, user_id, _progress)

        first_ok = next(
            (i for i, p in enumerate(pages) if p.base_data is not None), None
        )
        if first_ok is None:
            await interaction.edit_original_response(
                content=None, embed=self._all_failed_embed(pages)
            )
            return

        view = SymbolBatchHubView(pages, user_id, self.bot, start_index=first_ok)
        view.last_interaction = interaction
        await interaction.edit_original_response(
            content=None, embed=view.current_embed(), view=view
        )

    @market_data_service.interactive
    async def _run_warning_symbols_hub(
        self,
        interaction: discord.Interaction,
        symbols: list[str],
        user_id: int,
    ) -> Any:
        """批次雷達警示按鈕：以單一 followup 訊息逐檔換頁呈現（不逐檔 followup，
        避免撞 Discord 40094）。

        與 `_run_multi_symbol_hub` 的差別：`interaction` 是掃描結果訊息上的按鈕點擊，
        其原始回應是掃描訊息本身，不能拿來編輯結果；因此另送一則 followup 訊息
        承載進度與換頁 View，進度與最終結果都編輯這則訊息。
        """
        capped = symbols[:_MAX_BATCH_SYMBOLS]
        note = (
            f"（僅分析前 {_MAX_BATCH_SYMBOLS} 檔，其餘 {len(symbols) - len(capped)} 檔略過）"
            if len(symbols) > len(capped)
            else ""
        )
        # wait=True 取得 WebhookMessage，後續進度與結果皆編輯這則訊息
        status_msg = await interaction.followup.send(
            f"🔄 正在批次分析以下 {len(capped)} 個警示標的: {', '.join(capped)}...{note}",
            ephemeral=True,
            wait=True,
        )

        async def _progress(done: int, total: int) -> None:
            await status_msg.edit(content=f"⏳ 分析中 {done}/{total}…{note}")

        pages = await self._gather_symbol_hub_pages(capped, user_id, _progress)

        first_ok = next(
            (i for i, p in enumerate(pages) if p.base_data is not None), None
        )
        if first_ok is None:
            await status_msg.edit(content=None, embed=self._all_failed_embed(pages))
            return

        view = SymbolBatchHubView(pages, user_id, self.bot, start_index=first_ok)
        # 此 interaction 的原始回應是掃描訊息，逾時移除按鈕必須改編輯結果訊息
        view.message = status_msg
        await status_msg.edit(
            content=note or None, embed=view.current_embed(), view=view
        )
