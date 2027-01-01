"""30D 滾動回撤守門服務：唯讀介面（推播攔截、戰報）與收盤 / 盤中判定推播。

推播不得遺失：狀態機在轉換時寫入 `pending_push` 並隨狀態先存檔，只有 `notify()`
回傳 True 才清除；否則下一次盤中或收盤評估重送。系統只提供建議，不下單。

燈號門檻取自守門參數組（guard profile）。收盤任務先以上一次收盤持久化的參數組判定，
之後才觀測體制並更新選擇器，因此切換參數組不會影響當次判定。

參數組狀態讀取失敗分兩種：
- 狀態列毀損（`ValueError` 或 UTF-8 解碼失敗的 `sqlite3.OperationalError`，重試不會恢復）：
  本次以較嚴的基準版門檻判定與重送通知，否則該使用者會永久略過 MDD 守門。盤中不覆寫該列；
  收盤任務（交易日）以保守初始狀態覆寫修復。
- 暫時性錯誤（I/O、資料庫鎖定等）：略過該使用者本輪、下一輪重試，不得以基準版門檻
  代替（擴張版持倉會被較緊的紅燈線誤判清倉，且紅燈鎖定無法撤銷）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Mapping, Optional

import database
import market_time
from cogs.embed_builders.alert_embeds.mdd_alerts import (
    KEPT_CASH_EQUIVALENTS_TEXT,
    create_mdd_red_embed,
    create_mdd_yellow_embed,
)
from database.holdings import _strict_quantity, get_holding_quantities_strict
from database.mdd_guard_state import (
    list_mdd_user_ids,
    list_trade_metadata,
    load_mdd_state,
    save_mdd_state,
)
from database.regime_close_daily import save_regime_close
from database.regime_profile_state import load_profile_state, save_profile_state
from database.user_settings import get_regime_profile_mode_strict
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    HyOasState,
    HyOasTier,
    effective_throttle_tier,
)
from market_analysis.mdd_guard import (
    EVENT_RED_RELEASED,
    EVENT_YELLOW_RELEASED,
    INITIAL_MDD_STATE,
    MDD_WINDOW_SIZE,
    PENDING_RED,
    PENDING_YELLOW,
    STATE_RED,
    STATE_YELLOW,
    DrawdownReading,
    MddSnapshot,
    MddState,
    MddTransition,
    MddView,
    effective_view,
    eod_reading,
    evaluate_mdd,
    format_mdd_report_field,
    intraday_reading,
    previous_trading_day,
    thresholds_for,
)
from market_analysis.push_engine.router import route_regime
from market_analysis.regime_allocation import RegimeClose, RegimeName
from market_analysis.spx_flip_buffer import resolve_effective_buffer
from market_analysis.regime_profile import (
    INITIAL_SELECTOR_STATE,
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileName,
    ProfileObservation,
    ProfileSelectorState,
    RegimeRiskProfile,
    guard_profile_of,
    profile_by_name,
    select_regime_profile,
    yellow_level_label,
)
from services.hy_oas_service import get_hy_oas_state, refresh_and_evaluate_hy_oas
from services.notification_dispatcher import is_channel_enabled, notify
from services.regime_profile_service import get_guard_profile

logger = logging.getLogger(__name__)

_MARKET_CLOSE_HOUR_ET = 16
# 體制觀測的等待上限；逾時視為未知，避免卡住燈號推播
_REGIME_OBSERVATION_TIMEOUT_SECONDS = 60.0
# 收盤觀測接受的現價時間戳：最早為正規盤收盤前 5 分鐘
_CLOSE_SPOT_TOLERANCE_SECONDS = 300.0
_GUARD_READ_FAILED_NOTE = (
    "守門參數讀取失敗：本欄暫以基準門檻（較嚴）顯示；參數列毀損時燈號判定亦改用基準門檻"
)


def _today_et() -> date:
    return datetime.now(market_time.ny_tz).date()


def _load_view_sync(user_id: int, today: date) -> MddView:
    return effective_view(
        load_mdd_state(user_id) or INITIAL_MDD_STATE,
        today,
        market_time.is_nyse_trading_day,
    )


async def get_effective_mdd_view(
    user_id: int, today_et: Optional[date] = None
) -> MddView:
    return await asyncio.to_thread(_load_view_sync, user_id, today_et or _today_et())


async def is_red_lockout_active(user_id: int, today_et: Optional[date] = None) -> bool:
    """紅燈鎖定中回 True；任何讀取失敗一律視為鎖定（fail-closed）。"""
    try:
        view = await get_effective_mdd_view(user_id, today_et)
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} 狀態讀取失敗，視為紅燈鎖定: {e}")
        return True
    return view.state == STATE_RED


def _latest_closed_trading_day(today: date) -> date:
    """`today` 當下最近一個已收盤的交易日。"""
    now = datetime.now(market_time.ny_tz)
    closed_today = today < now.date() or (
        today == now.date() and now.hour >= _MARKET_CLOSE_HOUR_ET
    )
    if closed_today and market_time.is_nyse_trading_day(today):
        return today
    return previous_trading_day(today, market_time.is_nyse_trading_day)


def _load_reading_sync(
    user_id: int, today: date
) -> tuple[Optional[DrawdownReading], bool, date]:
    from services.downside_risk_service import load_mdd_snapshots

    snaps = [
        s
        for s in load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1)
        if s.date <= today.isoformat()
    ]
    cash_unset = bool(snaps) and snaps[-1].cash_unset and not snaps[-1].ok
    reading = eod_reading(snaps, today, market_time.is_nyse_trading_day)
    return reading, cash_unset, _latest_closed_trading_day(today)


def _last_ok_snapshot_date_sync(user_id: int, today: date) -> Optional[date]:
    from services.downside_risk_service import load_mdd_snapshots

    for s in reversed(load_mdd_snapshots(user_id)):
        if s.ok:
            day = date.fromisoformat(s.date)
            if day <= today:
                return day
    return None


async def last_ok_snapshot_date(user_id: int, today: date) -> Optional[date]:
    """today（含）以前最近一筆 ok 快照的日期；查無回傳 None，讀取失敗直接拋出。"""
    return await asyncio.to_thread(_last_ok_snapshot_date_sync, user_id, today)


async def has_eod_reading(user_id: int, trading_date: date) -> bool:
    """該交易日收盤是否算得出回撤讀值；否則 `last_dd` 沿用舊值。讀取失敗直接拋出。"""
    return await asyncio.to_thread(_eod_reading_sync, user_id, trading_date) is not None


def _last_eod_reading_date_sync(user_id: int, today: date) -> Optional[date]:
    from services.downside_risk_service import load_mdd_snapshots

    limit = today.isoformat()
    snaps = [s for s in load_mdd_snapshots(user_id) if s.date <= limit]
    for end in range(len(snaps), 0, -1):
        last = snaps[end - 1]
        if not last.ok:
            continue
        day = date.fromisoformat(last.date)
        if not market_time.is_nyse_trading_day(day):
            continue
        window = snaps[max(0, end - MDD_WINDOW_SIZE - 1) : end]
        if _reading_at(window, day) is not None:
            return day
    return None


async def last_eod_reading_date(user_id: int, today: date) -> Optional[date]:
    """today（含）以前最近一個算得出回撤讀值的交易日；查無回 None，讀取失敗直接拋出。"""
    return await asyncio.to_thread(_last_eod_reading_date_sync, user_id, today)


# ---------------------------------------------------------------------------
# 體制參數組
# ---------------------------------------------------------------------------


async def _load_selector_state(user_id: int) -> ProfileSelectorState:
    """查無列回初始狀態；讀取失敗直接拋出（資料毀損為 `ValueError`）。"""
    return (
        await asyncio.to_thread(load_profile_state, user_id) or INITIAL_SELECTOR_STATE
    )


def _is_utf8_decode_error(error: sqlite3.OperationalError) -> bool:
    """SQLite 讀到非 UTF-8 文字時拋 `OperationalError`，屬資料毀損而非暫時性錯誤。"""
    message = str(error).lower()
    return "utf-8" in message or "decode" in message


async def _load_judgement_selector(user_id: int) -> Optional[ProfileSelectorState]:
    """燈號判定用的選擇器狀態；僅狀態列毀損回 None（呼叫端改用基準版）。

    其他讀取例外直接拋出：呼叫端略過該使用者本輪。
    """
    try:
        return await _load_selector_state(user_id)
    except (ValueError, sqlite3.OperationalError) as e:
        if isinstance(e, sqlite3.OperationalError) and not _is_utf8_decode_error(e):
            raise
        logger.error(
            f"[MddGuard] uid={user_id} 體制參數組狀態列毀損，以基準門檻判定: {e}"
        )
        return None


async def _repair_selector_state(user_id: int) -> None:
    """以保守初始狀態覆寫毀損列；失敗只記錄，不影響 MDD 判定與推播。"""
    try:
        await save_profile_state(user_id, INITIAL_SELECTOR_STATE)
        logger.warning(f"[MddGuard] uid={user_id} 體制參數組狀態列已重置為基準版")
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 體制參數組狀態列修復失敗: {e}")


async def _read_profile_mode(user_id: int) -> Optional[str]:
    """讀取失敗回 None：倉位文字用基準版，收盤作業不推進選擇器。"""
    try:
        return await asyncio.to_thread(get_regime_profile_mode_strict, user_id)
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} 體制風控模式讀取失敗: {e}")
        return None


async def _entry_text_profile(
    user_id: int, state: Optional[ProfileSelectorState] = None
) -> RegimeRiskProfile:
    """倉位文字使用的參數組（不影響燈號門檻）；任何讀取失敗回基準版。"""
    if state is None:
        try:
            state = await _load_selector_state(user_id)
        except Exception as e:
            logger.warning(f"[MddGuard] uid={user_id} 體制參數組狀態讀取失敗: {e}")
            return REGIME_PROFILE_CONSERVATIVE
    if state.entry_profile != "AGGRESSIVE":
        return REGIME_PROFILE_CONSERVATIVE
    if await _read_profile_mode(user_id) != PROFILE_MODE_AUTO:
        return REGIME_PROFILE_CONSERVATIVE
    return profile_by_name(state.entry_profile)


@dataclass(frozen=True)
class _RegimeObservation:
    regime: Optional[str] = None
    spx_buffer_pct: Optional[float] = None
    unlock_aggressive_equity: Optional[bool] = None
    unlock_full_cc: Optional[bool] = None
    vts_ratio: Optional[float] = None
    vix: Optional[float] = None


async def _refresh_hy_oas_safe() -> HyOasState:
    """更新並讀取 HY OAS 節流閥狀態；任何例外不中斷 MDD 判定。"""
    try:
        return await refresh_and_evaluate_hy_oas()
    except Exception as e:
        logger.warning(f"[MddGuard] HY OAS 節流閥更新失敗，改讀既有狀態: {e}")
        try:
            return await get_hy_oas_state()
        except Exception as inner:
            logger.warning(f"[MddGuard] 讀取 HY OAS 既有狀態失敗: {inner}")
            return HY_OAS_UNAVAILABLE_STATE


def _session_close_ts(trading_date: Optional[date]) -> float:
    """該交易日（None＝最近已收盤日）正規盤收盤時刻的 Unix 秒；非交易日拋出例外。"""
    day = trading_date or date.fromisoformat(
        market_time.get_last_completed_trading_date()
    )
    _, close = market_time.get_session_bounds_utc(day, day)[day.isoformat()]
    return (
        datetime.strptime(close, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


async def _fetch_regime_observation(
    *,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    trading_date: Optional[date] = None,
) -> _RegimeObservation:
    from market_analysis import index_microstructure, trading_orchestration

    try:
        inputs = await index_microstructure.get_market_regime_inputs()
    except Exception as e:
        logger.warning(f"[MddGuard] 取得體制輸入失敗: {e}")
        inputs = None
    try:
        unlock: Optional[bool] = bool(
            await trading_orchestration.is_covered_call_unlock_allowed()
        )
    except Exception as e:
        logger.warning(f"[MddGuard] 查詢 CC 解鎖狀態失敗，視同被擋: {e}")
        unlock = None
    # 盤中舊快照不得取代官方收盤；沒有任何夠新的面板時記為未知
    buffer = None
    if inputs is not None and inputs.panels:
        close_ts = await asyncio.to_thread(_session_close_ts, trading_date)
        panels = {}
        for name, snap in inputs.panels:
            if snap.spot_ts is not None:
                # 收盤後現價即官方收盤：時間戳以收盤為上限，讓收盤報價仍參與取最小值
                snap = replace(snap, spot_ts=min(snap.spot_ts, close_ts))
            elif name == index_microstructure.CHAIN_ESTIMATE_PANEL:
                continue
            panels[name] = snap
        buffer = resolve_effective_buffer(
            panels, min_spot_ts=close_ts - _CLOSE_SPOT_TOLERANCE_SECONDS
        )
    decision = route_regime(
        inputs.spy_spot if inputs else None,
        inputs.gamma_flip if inputs else None,
        inputs.vix if inputs else None,
        inputs.vts_ratio if inputs else None,
        None if unlock is None else (not unlock),
        hy_oas_tier=hy_oas_tier,
        hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        buffer=buffer,
    )
    return _RegimeObservation(
        decision.regime,
        decision.spx_buffer_pct,
        decision.unlock_aggressive_equity,
        decision.unlock_full_cc,
        inputs.vts_ratio if inputs else None,
        inputs.vix if inputs else None,
    )


async def _observe_regime(
    *,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
    trading_date: Optional[date] = None,
) -> _RegimeObservation:
    """收盤體制觀測；任何失敗回未知。

    MDD 迴圈僅在有使用者選自動模式時呼叫；收盤體制紀錄與逃生閥每個交易日都需要，
    沿用該次結果，否則收盤任務於迴圈後觀測一次。
    """
    try:
        return await asyncio.wait_for(
            _fetch_regime_observation(
                hy_oas_tier=hy_oas_tier,
                hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
                trading_date=trading_date,
            ),
            _REGIME_OBSERVATION_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.warning(f"[MddGuard] 體制觀測失敗，視為未知: {e!r}")
        return _RegimeObservation()


async def _update_selector(
    user_id: int,
    prev_sel: ProfileSelectorState,
    mode: str,
    observation: _RegimeObservation,
    trade_date: date,
    mdd_state: str,
    reading: Optional[DrawdownReading],
    *,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> None:
    """依本次收盤觀測更新並持久化選擇器；失敗只記錄，不影響 MDD 判定與推播。"""
    try:
        obs = ProfileObservation(
            trade_date=trade_date,
            regime=observation.regime,
            spx_buffer_pct=observation.spx_buffer_pct,
            unlock_aggressive_equity=observation.unlock_aggressive_equity,
            mdd_state=mdd_state,
            last_dd=None if reading is None else reading.dd,
            unlock_full_cc=observation.unlock_full_cc,
            vts_ratio=observation.vts_ratio,
            hy_oas_tier=hy_oas_tier,
            hy_oas_hysteresis_locked=hy_oas_hysteresis_locked,
        )
        new_sel = await asyncio.to_thread(
            select_regime_profile,
            prev_sel,
            obs,
            mode=mode,
            is_trading_day=market_time.is_nyse_trading_day,
        )
        await save_profile_state(user_id, new_sel)
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 體制參數組更新失敗: {e}")


async def build_mdd_report_field(
    user_id: int, today_et: Optional[date] = None
) -> tuple[str, str, bool]:
    """戰報欄位；永不拋例外。"""
    today = today_et or _today_et()
    view: Optional[MddView] = None
    try:
        view = await get_effective_mdd_view(user_id, today)
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} 狀態讀取失敗: {e}")
    reading: Optional[DrawdownReading] = None
    cash_unset = False
    latest_closed: Optional[date] = None
    try:
        reading, cash_unset, latest_closed = await asyncio.to_thread(
            _load_reading_sync, user_id, today
        )
    except Exception as e:
        logger.warning(f"[MddGuard] uid={user_id} NAV 快照讀取失敗: {e}")
    guard = await get_guard_profile(user_id)
    shown = guard or REGIME_PROFILE_CONSERVATIVE
    entry = await _entry_text_profile(user_id)
    name, value, inline = format_mdd_report_field(
        view,
        reading,
        cash_unset=cash_unset,
        latest_closed_date=latest_closed,
        thresholds=thresholds_for(shown),
        yellow_label=yellow_level_label(entry),
    )
    if guard is None:
        value = f"{value}\n{_GUARD_READ_FAILED_NOTE}"
    return name, value, inline


# ---------------------------------------------------------------------------
# 清倉清單
# ---------------------------------------------------------------------------

_LIQUIDATION_READ_FAILED = (
    f"持倉讀取失敗：請自行檢查並清空 {KEPT_CASH_EQUIVALENTS_TEXT} 以外的所有部位"
)
_QTY_EPS = 1e-9


def _option_line(
    symbol: str, raw_metadata: Optional[str], today: date
) -> Optional[str]:
    """單一期權部位的清倉指示；已到期或口數為 0 回 None。缺值一律列出。"""
    try:
        meta = json.loads(raw_metadata or "")
    except ValueError:
        meta = None
    if not isinstance(meta, dict):
        return f"{symbol}：期權資料毀損，口數缺值，請自行核對"
    expiry = meta.get("expiry")
    try:
        if date.fromisoformat(str(expiry)) < today:
            return None
    except ValueError:
        pass  # 到期日無法判讀時仍列出
    strike = meta.get("strike")
    opt_type = str(meta.get("opt_type") or "").upper() or "類型缺值"
    strike_text = (
        f"${strike:g}"
        if isinstance(strike, (int, float))
        and not isinstance(strike, bool)
        and math.isfinite(strike)
        else "履約價缺值"
    )
    label = f"{symbol} {expiry or '到期日缺值'} {strike_text} {opt_type}"
    qty = _strict_quantity(raw_metadata)
    if qty is None:
        return f"{label}：口數缺值，請自行核對"
    if qty < 0:
        return f"{label}：買回平倉 {abs(qty):g} 口"
    if qty > 0:
        return f"{label}：賣出平倉 {qty:g} 口"
    return None


def _liquidation_lines_sync(user_id: int, today: date) -> list[str]:
    lines: list[str] = []
    for symbol, raw_metadata in list_trade_metadata(user_id):
        line = _option_line(symbol, raw_metadata, today)
        if line is not None:
            lines.append(line)
    for symbol, qty in sorted(get_holding_quantities_strict(user_id).items()):
        if symbol in CASH_EQUIVALENT_SYMBOLS:
            continue
        if qty is None:
            lines.append(f"{symbol}：持股數量缺值（請自行確認並清倉）")
        elif qty > _QTY_EPS:
            lines.append(f"{symbol}：賣出 {qty:g} 股")
        elif qty < -_QTY_EPS:
            lines.append(f"{symbol}：買回回補 {abs(qty):g} 股（空頭部位）")
    return lines


async def _liquidation_lines(user_id: int, today: Optional[date] = None) -> list[str]:
    try:
        return await asyncio.to_thread(
            _liquidation_lines_sync, user_id, today or _today_et()
        )
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 持倉讀取失敗: {e}")
        return [_LIQUIDATION_READ_FAILED]


async def _is_account_flat(user_id: int, trading_date: date) -> bool:
    """嚴格持倉讀取下清倉清單為空才算零部位；讀取失敗回 False（fail-closed）。"""
    try:
        lines = await asyncio.to_thread(_liquidation_lines_sync, user_id, trading_date)
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 持倉讀取失敗，不視為零部位: {e}")
        return False
    return not lines


async def is_account_flat_strict(user_id: int, today: date) -> bool:
    """對外唯讀版的零部位判定；讀取失敗回 False。"""
    return await _is_account_flat(user_id, today)


# ---------------------------------------------------------------------------
# 判定與推播
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MddEodContext:
    """收盤判定交給逃生閥的輸入（`guard_mode` 取自更新選擇器之前）。"""

    guard_mode: Optional[ProfileName]
    reading: Optional[DrawdownReading]
    red_today: Optional[bool]
    locked: Optional[bool]


def mdd_context_of(
    guard_mode: Optional[ProfileName],
    reading: Optional[DrawdownReading],
    state: MddState,
    trading_date: date,
) -> MddEodContext:
    """`red_today` 僅限紅燈觸發的那個交易日；鎖定期間其後各日為 False。"""
    locked = state.state == STATE_RED
    return MddEodContext(
        guard_mode,
        reading,
        locked and state.red_lockout_trigger_date == trading_date,
        locked,
    )


async def _is_trading_day_safe(trading_date: date) -> bool:
    try:
        return await asyncio.to_thread(market_time.is_nyse_trading_day, trading_date)
    except Exception as e:
        logger.error(f"[MddGuard] 交易日判定失敗，本次不更新體制參數組與逃生閥: {e}")
        return False


_KNOWN_REGIMES: tuple[RegimeName, ...] = ("A", "B", "C")


async def _record_regime_close_safe(
    trading_date: date, observation: _RegimeObservation, hy_state: HyOasState
) -> None:
    """寫入當日收盤體制（觀測不到記為 UNKNOWN）；任何失敗只記 log。"""
    try:
        regime: RegimeName = "UNKNOWN"
        for known in _KNOWN_REGIMES:
            if observation.regime == known:
                regime = known
        await save_regime_close(
            RegimeClose(
                trading_date,
                regime,
                observation.spx_buffer_pct,
                observation.vix,
                observation.vts_ratio,
                effective_throttle_tier(
                    hy_state.effective_tier, hy_state.hysteresis_locked
                )
                # 從未取得 FRED 觀測值時，初始狀態的綠燈不算數
                if hy_state.data_available and hy_state.last_fred_date is not None
                else None,
            )
        )
    except Exception as e:
        logger.error(f"[MddGuard] 收盤體制紀錄寫入失敗: {e}")


async def _run_escape_valve_safe(
    bot: Any,
    trading_date: date,
    holders: list[int],
    tracked: list[int],
    contexts: Mapping[int, MddEodContext],
    hy_state: HyOasState,
    observation: Optional[_RegimeObservation],
) -> None:
    """逃生閥收盤評估；任何例外不得影響 MDD 守門。"""
    try:
        # 延後匯入：escape_valve_service 反向依賴本模組
        from services.escape_valve_service import run_escape_valve_eod

        await run_escape_valve_eod(
            bot,
            trading_date,
            holders=holders,
            tracked=tracked,
            contexts=contexts,
            hy_state=hy_state,
            observation=observation,
        )
    except Exception as e:
        logger.error(f"[MddGuard] 逃生閥收盤評估失敗: {e}")


def _job_allowed(bot: Any) -> bool:
    if not getattr(bot, "_is_leader_instance", True):
        return False
    from services.llm_service import is_memory_safe

    if not is_memory_safe():
        logger.warning("[MddGuard] 記憶體水位過高，跳過本輪回撤守門判定。")
        return False
    return True


async def _dispatch_events(
    bot: Any,
    user_id: int,
    transition: MddTransition,
    reading: Optional[DrawdownReading],
    today_et: date,
    guard: RegimeRiskProfile,
    entry: RegimeRiskProfile,
) -> None:
    """送出 `pending_push` 所指的通知（含先前未送達者）。

    呼叫前 `transition.state` 必須已存檔。燈號已不符 `pending_push` 或去重旗標已存在
    時清除旗標而不送；頻道關閉時保留旗標。過期的紅燈鎖定絕不發出清倉訊息。
    `guard` 為本次判定實際使用的參數組，`entry` 只用於倉位文字。
    """
    for event in transition.events:
        if event in (EVENT_YELLOW_RELEASED, EVENT_RED_RELEASED):
            logger.info(f"[MddGuard] uid={user_id} {event}")
    state = transition.state
    pending = state.pending_push
    if pending not in (PENDING_YELLOW, PENDING_RED):
        return
    delivered_state = replace(state, pending_push=None)
    try:
        view = await asyncio.to_thread(
            effective_view, state, today_et, market_time.is_nyse_trading_day
        )
        if view.state != (STATE_RED if pending == PENDING_RED else STATE_YELLOW):
            logger.warning(
                f"[MddGuard] uid={user_id} 燈號已為 {view.state}，放棄未送達的 {pending} 通知"
            )
            await save_mdd_state(user_id, delivered_state)
            return
        if not await is_channel_enabled(user_id, "risk_portfolio_downside"):
            return
        if pending == PENDING_RED:
            # view 為紅燈時 effective_view 已保證觸發日與解除日存在
            trigger = state.red_lockout_trigger_date
            assert trigger is not None
            dedup = f"mdd_guard_red_{user_id}_{trigger:%Y%m%d}"
        else:
            dedup = f"mdd_guard_yellow_{user_id}_{today_et:%Y%m%d}"
        if await asyncio.to_thread(database.get_kv_cache, dedup):
            await save_mdd_state(user_id, delivered_state)
            return
        report_field = format_mdd_report_field(
            view,
            reading,
            thresholds=thresholds_for(guard),
            yellow_label=yellow_level_label(entry),
        )
        if pending == PENDING_RED:
            assert state.red_lockout_until is not None
            embed = create_mdd_red_embed(
                reading,
                state.red_lockout_until,
                await _liquidation_lines(user_id, today_et),
                report_field,
                profile=guard,
            )
        else:
            embed = create_mdd_yellow_embed(
                reading, report_field, profile=guard, entry_profile=entry
            )
        if await notify(
            bot, user_id, "risk_portfolio_downside", embed=embed, dedup_key=dedup
        ):
            await save_mdd_state(user_id, delivered_state)
    except Exception as e:
        logger.error(f"[MddGuard] uid={user_id} 推播失敗，保留待下次重送: {e}")


async def _load_previous_state(user_id: int) -> MddState:
    """讀取失敗直接拋出：呼叫端略過該使用者，不得以 INITIAL 覆寫。"""
    return await asyncio.to_thread(load_mdd_state, user_id) or INITIAL_MDD_STATE


def _eod_reading_sync(user_id: int, trading_date: date) -> Optional[DrawdownReading]:
    from services.downside_risk_service import load_mdd_snapshots

    date_str = trading_date.isoformat()
    snaps = [
        s
        for s in load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1)
        if s.date <= date_str
    ]
    return _reading_at(snaps, trading_date)


def _reading_at(
    snaps: list[MddSnapshot], trading_date: date
) -> Optional[DrawdownReading]:
    date_str = trading_date.isoformat()
    # 本日列缺漏或不完整時不得以前一日讀值轉換狀態
    if not snaps or snaps[-1].date != date_str or not snaps[-1].ok:
        return None
    return eod_reading(
        snaps,
        trading_date,
        market_time.is_nyse_trading_day,
        cash_equivalents=CASH_EQUIVALENT_SYMBOLS,
    )


async def run_mdd_eod_job(bot: Any, trading_date: date) -> None:
    """16:15 ET：NAV 快照寫入後判定回撤燈號、記錄收盤體制，最後評估逃生閥。"""
    if not _job_allowed(bot):
        if getattr(bot, "_is_leader_instance", True):
            logger.warning(
                "[MddGuard] 記憶體閘門擋下收盤作業，本日逃生閥未評估、收盤體制未記錄"
            )
        return
    from services.downside_risk_service import get_users_with_positions

    try:
        holders = await asyncio.to_thread(get_users_with_positions)
        tracked = await asyncio.to_thread(list_mdd_user_ids)
    except Exception as e:
        logger.error(f"[MddGuard] 使用者清單讀取失敗: {e}")
        # 逃生閥另有自己的名單來源，仍須評估；收盤體制照常記錄
        if await _is_trading_day_safe(trading_date):
            hy_state = await _refresh_hy_oas_safe()
            fallback = await _observe_regime(
                hy_oas_tier=hy_state.effective_tier,
                hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
                trading_date=trading_date,
            )
            await _record_regime_close_safe(trading_date, fallback, hy_state)
            await _run_escape_valve_safe(
                bot, trading_date, [], [], {}, hy_state, fallback
            )
        return
    # 非交易日不更新選擇器（否則下一交易日的升檔連續天數會重算）
    selector_day = await _is_trading_day_safe(trading_date)
    # 先刷新今日最新 FRED HY OAS 節流閥狀態，再推進收盤選擇器（不影響當次 MDD 既有門檻）
    hy_state = await _refresh_hy_oas_safe()
    observation: Optional[_RegimeObservation] = None  # 每輪只觀測一次
    contexts: dict[int, MddEodContext] = {}
    for uid in sorted(set(holders) | set(tracked)):
        try:
            try:
                reading = await asyncio.to_thread(_eod_reading_sync, uid, trading_date)
            except Exception as e:
                # 讀值缺漏仍需推進鎖定期與重送未送達的通知
                logger.error(f"[MddGuard] uid={uid} NAV 快照讀取失敗: {e}")
                reading = None
            prev = await _load_previous_state(uid)
            # 沒有當日讀值時，以嚴格持倉讀取判定是否已無部位
            flat = (
                reading is None
                and prev.state in (STATE_YELLOW, STATE_RED)
                and await _is_account_flat(uid, trading_date)
            )
            # 先以上一次收盤持久化的參數組判定，之後才更新選擇器
            prev_sel = await _load_judgement_selector(uid)
            guard = (
                REGIME_PROFILE_CONSERVATIVE
                if prev_sel is None
                else guard_profile_of(prev_sel)
            )
            transition = await asyncio.to_thread(
                evaluate_mdd,
                prev,
                reading,
                trading_date,
                eod=True,
                is_trading_day=market_time.is_nyse_trading_day,
                thresholds=thresholds_for(guard),
                flat_account=flat,
            )
            await save_mdd_state(uid, transition.state)
            # 存檔成功後才交給逃生閥：守門卡送不出時不得抑制逃生閥的卡片
            contexts[uid] = mdd_context_of(
                None if prev_sel is None else guard.name,
                reading,
                transition.state,
                trading_date,
            )
            entry = (
                REGIME_PROFILE_CONSERVATIVE
                if prev_sel is None
                else await _entry_text_profile(uid, prev_sel)
            )
            # 毀損列僅以保守初始狀態覆寫修復，不得由它推進出擴張版
            if selector_day and prev_sel is None:
                await _repair_selector_state(uid)
            # HY OAS 不可用時不推進選擇器，避免讀取失敗改動持久化的守門參數組
            elif selector_day and prev_sel is not None and hy_state.data_available:
                mode = await _read_profile_mode(uid)
                # 模式讀取失敗同樣不推進，避免重置守門參數組與升檔計數
                if mode is not None:
                    user_observation = _RegimeObservation()
                    if mode == PROFILE_MODE_AUTO:
                        if observation is None:
                            observation = await _observe_regime(
                                hy_oas_tier=hy_state.effective_tier,
                                hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
                                trading_date=trading_date,
                            )
                        user_observation = observation
                    await _update_selector(
                        uid,
                        prev_sel,
                        mode,
                        user_observation,
                        trading_date,
                        transition.state.state,
                        reading,
                        hy_oas_tier=hy_state.effective_tier,
                        hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
                    )
            await _dispatch_events(
                bot, uid, transition, reading, trading_date, guard, entry
            )
        except Exception as e:
            logger.error(f"[MddGuard] 收盤判定 uid={uid} 失敗: {e}")

    if selector_day:
        # 放在使用者迴圈之後，避免觀測延後 MDD 卡片
        if observation is None:
            observation = await _observe_regime(
                hy_oas_tier=hy_state.effective_tier,
                hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
                trading_date=trading_date,
            )
        await _record_regime_close_safe(trading_date, observation, hy_state)
        await _run_escape_valve_safe(
            bot, trading_date, holders, tracked, contexts, hy_state, observation
        )


def _intraday_reading_sync(
    user_id: int, quotes: Mapping[str, tuple[float, float]], today: date
) -> Optional[DrawdownReading]:
    from services.downside_risk_service import load_mdd_snapshots

    return intraday_reading(
        load_mdd_snapshots(user_id, MDD_WINDOW_SIZE + 1),
        quotes,
        today.isoformat(),
        CASH_EQUIVALENT_SYMBOLS,
        market_time.is_nyse_trading_day,
    )


async def run_mdd_intraday_checks(
    bot: Any,
    quotes: Mapping[str, tuple[float, float]],
    now_et: Optional[datetime] = None,
) -> None:
    """盤中判定；`quotes[sym] = (現價, 報價源的前收)`。可獨立呼叫。"""
    if not _job_allowed(bot):
        return
    if not await asyncio.to_thread(market_time.is_market_open):
        return
    from services.downside_risk_service import get_users_with_positions
    from services.intraday_scanner_gate import filter_scanner_users

    if now_et is None:
        today = _today_et()
    else:
        aware = now_et.utcoffset() is not None
        today = (now_et.astimezone(market_time.ny_tz) if aware else now_et).date()
    try:
        uids = await asyncio.to_thread(get_users_with_positions)
    except Exception as e:
        logger.error(f"[MddGuard] 使用者清單讀取失敗: {e}")
        return
    uids = await filter_scanner_users(uids, "portfolio_risk_monitor")
    if not uids:
        return
    for uid in uids:
        try:
            try:
                reading = await asyncio.to_thread(
                    _intraday_reading_sync, uid, quotes, today
                )
            except Exception as e:
                logger.error(f"[MddGuard] uid={uid} 盤中讀值失敗: {e}")
                reading = None
            prev = await _load_previous_state(uid)
            if reading is None and prev.pending_push is None:
                continue
            selector = await _load_judgement_selector(uid)
            guard = (
                REGIME_PROFILE_CONSERVATIVE
                if selector is None
                else guard_profile_of(selector)
            )
            transition = await asyncio.to_thread(
                evaluate_mdd,
                prev,
                reading,
                today,
                eod=False,
                is_trading_day=market_time.is_nyse_trading_day,
                thresholds=thresholds_for(guard),
            )
            if transition.changed:
                await save_mdd_state(uid, transition.state)
            entry = (
                REGIME_PROFILE_CONSERVATIVE
                if selector is None or transition.state.pending_push is None
                else await _entry_text_profile(uid)
            )
            await _dispatch_events(bot, uid, transition, reading, today, guard, entry)
        except Exception as e:
            logger.error(f"[MddGuard] 盤中判定 uid={uid} 失敗: {e}")
