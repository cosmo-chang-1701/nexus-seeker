"""「T+1 確認突破」實推卡的資料接線層：蒐集市場輸入、帳戶快照，交給純函式判定。

本模組不做任何資料庫寫入。每項來源個別容錯：失敗一律視為缺值／未知，由
`evaluate_t1_entry_gates` 與 `plan_t1_funding` fail-closed。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

import market_time
from database.calendar_cache import get_macro_month_status, read_macro_events_between
from market_analysis import index_microstructure
from market_analysis.gex_pin_structure import find_pin_magnet
from market_analysis.push_engine.ch1_mechanisms import (
    classify_pin_noise,
    is_pin_weekday,
)
from market_analysis.push_engine.clock import (
    CONFIRMATION_WINDOW_ET,
    is_within,
    to_et,
    utc8_window_label,
)
from market_analysis.push_engine.common import momentum_from_matrix
from market_analysis.push_engine.router import RegimeDecision, route_regime
from market_analysis.push_engine.silence_gate import MacroEvent, SessionContext
from market_analysis.squeeze_entry import timeframes
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import (
    T1AccountInputs,
    T1Card,
    T1EntryDecision,
    T1Funding,
    T1MarketInputs,
    T1Structure,
    build_t1_card,
    evaluate_t1_entry_gates,
    plan_t1_funding,
)
from models.schemas import WatchlistEvaluation
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.calendar_service import calendar_service
from services.push_engine_ch1_inputs import load_ch1_market_snapshot

logger = logging.getLogger(__name__)

_REGULAR_OPEN = time(9, 30)
_REGULAR_CLOSE = time(16, 0)


@dataclass(frozen=True)
class _MicroInputs:
    max_pain: Optional[float] = None
    max_pain_degraded: bool = True
    gex_age_minutes: Optional[float] = None
    gex_is_stale: bool = False
    pin_status: str = "UNKNOWN"
    ex_weekly_call_wall: Optional[float] = None
    monthly_expiry: Optional[date] = None


def _positive(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


async def _load_regime(sym: str) -> RegimeDecision:
    try:
        inputs = await index_microstructure.get_market_regime_inputs()
        if inputs is not None:
            return route_regime(
                inputs.spy_spot,
                inputs.gamma_flip,
                inputs.vix,
                inputs.vts_ratio,
                None,
            )
    except Exception as e:
        logger.warning(f"[{sym}] T+1 體制輸入讀取失敗: {e}")
    return route_regime(None, None, None, None, None)


async def _load_momentum(sym: str) -> tuple[Optional[float], Optional[float]]:
    try:
        matrix, _ = await timeframes.fetch_psq_matrix(sym)
        momentum = momentum_from_matrix(matrix)
        return momentum.w, momentum.d3
    except Exception as e:
        logger.warning(f"[{sym}] T+1 大週期動能讀取失敗: {e}")
        return None, None


def _utc_text_to_et_time(text: str) -> time:
    parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return to_et(parsed).time().replace(microsecond=0)


async def _load_session(sym: str, day: date) -> SessionContext:
    """讀取失敗視同非交易日（會被靜默防火牆擋下）。"""
    try:
        bounds = await asyncio.to_thread(market_time.get_session_bounds_utc, day, day)
        key = day.isoformat()
        if key in bounds:
            open_utc, close_utc = bounds[key]
            return SessionContext(
                True,
                _utc_text_to_et_time(open_utc),
                _utc_text_to_et_time(close_utc),
            )
    except Exception as e:
        logger.warning(f"[{sym}] T+1 交易時段讀取失敗: {e}")
    return SessionContext(False, _REGULAR_OPEN, _REGULAR_CLOSE)


def _read_macro(lo: date, hi: date) -> tuple[list[dict[str, Any]], bool]:
    months = {lo.strftime("%Y-%m"), hi.strftime("%Y-%m")}
    months_ok = all(get_macro_month_status(key) is not None for key in months)
    return read_macro_events_between(lo.isoformat(), hi.isoformat()), months_ok


async def _load_macro(sym: str, today: date) -> tuple[list[MacroEvent], bool]:
    try:
        rows, known = await asyncio.to_thread(
            _read_macro, today - timedelta(days=1), today + timedelta(days=1)
        )
        events: list[MacroEvent] = []
        for row in rows:
            try:
                when = datetime.fromisoformat(
                    str(row.get("event_time")).replace("Z", "+00:00")
                )
            except ValueError:
                known = False  # 事件時間無法解析：無法確認黑窗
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
        return events, known
    except Exception as e:
        logger.warning(f"[{sym}] T+1 總經日曆讀取失敗，視為日曆未知: {e}")
        return [], False


async def _load_micro(
    sym: str, now_et: datetime, spot: Optional[float], call_wall: Optional[float]
) -> _MicroInputs:
    today = to_et(now_et).date()
    try:
        snap = await load_ch1_market_snapshot(sym, now_et)
        pin = snap.pin
        result = classify_pin_noise(
            today_et=today,
            now_utc=now_et.astimezone(timezone.utc),
            spot=float("nan") if spot is None else spot,
            call_wall=call_wall,
            payload_present=snap.pin_payload_present,
            as_of_utc=None if pin is None else pin.as_of_utc,
            as_of_et_date=None if pin is None else pin.as_of_et_date,
            complete=None if pin is None else pin.complete,
            evaluated_call_wall=None if pin is None else pin.call_wall,
            weekly_expiries=() if pin is None else pin.weekly_expiries,
            monthly_expiry=None if pin is None else pin.monthly_expiry,
            monthly_target=snap.monthly_target,
            weekly_oi_share=None if pin is None else pin.weekly_oi_share,
            weekly_gex_share=None if pin is None else pin.weekly_gex_share,
            ex_weekly_call_wall=None if pin is None else pin.ex_weekly_call_wall,
        )
        age = snap.gex_age_minutes
        return _MicroInputs(
            max_pain=snap.max_pain,
            max_pain_degraded=snap.max_pain_degraded,
            gex_age_minutes=None if age is None or not age >= 0 else age,
            gex_is_stale=snap.gex_is_stale,
            pin_status=result.status,
            ex_weekly_call_wall=result.ex_weekly_call_wall,
            monthly_expiry=result.monthly_expiry,
        )
    except Exception as e:
        logger.warning(f"[{sym}] T+1 微觀結構輸入讀取失敗: {e}")
        return _MicroInputs(
            pin_status="UNKNOWN" if is_pin_weekday(today) else "NOT_APPLICABLE"
        )


def _earnings_date(sym: str, evaluation: WatchlistEvaluation) -> Optional[date]:
    try:
        raw = evaluation.event_context.earnings_date
        return None if raw is None else date.fromisoformat(raw)
    except Exception as e:
        logger.warning(f"[{sym}] T+1 財報日解析失敗: {e}")
        return None


async def _load_earnings(
    sym: str, evaluation: WatchlistEvaluation, today: date
) -> tuple[Optional[date], bool]:
    """回傳（今日起最近的財報日, 嚴格查詢是否失敗）。"""
    strict: Optional[date] = None
    failed = False
    try:
        strict = await calendar_service.lookup_next_earnings_date_strict(sym)
    except Exception as e:
        logger.warning(f"[{sym}] T+1 財報日查詢失敗: {e}")
        failed = True
    upcoming = [
        day
        for day in (strict, _earnings_date(sym, evaluation))
        if day is not None and day >= today
    ]
    return min(upcoming, default=None), failed


def _flip_and_magnet(
    sym: str,
    evaluation: WatchlistEvaluation,
    symbol_gex: dict[str, Any],
    spot: Optional[float],
) -> tuple[Optional[float], Optional[float]]:
    # 延遲匯入：wall_break_service 於模組層匯入本模組
    from services.wall_break_service import parse_gex_profile

    flip: Optional[float] = None
    magnet: Optional[float] = None
    profile = parse_gex_profile(symbol_gex.get("gex_profile"))
    if spot is None or not profile:
        return flip, magnet
    try:
        flip = _positive(index_microstructure.estimate_symbol_gamma_flip(profile, spot))
    except Exception as e:
        logger.warning(f"[{sym}] T+1 Gamma Flip 估算失敗: {e}")
    try:
        magnet = find_pin_magnet(profile, spot, evaluation.metrics.atr_14)
    except Exception as e:
        logger.warning(f"[{sym}] T+1 Pin Magnet 計算失敗: {e}")
    return flip, magnet


async def evaluate_t1_market(
    sym: str,
    evaluation: WatchlistEvaluation,
    symbol_gex: dict[str, Any],
    now_et: datetime,
    old_wall: Optional[float],
) -> T1EntryDecision:
    today = to_et(now_et).date()
    spot = _positive(evaluation.metrics.current_price)
    call_wall = _positive(symbol_gex.get("call_wall"))
    regime = await _load_regime(sym)
    momentum_w, momentum_3d = await _load_momentum(sym)
    session = await _load_session(sym, today)
    macro_events, calendar_known = await _load_macro(sym, today)
    micro = await _load_micro(sym, now_et, spot, call_wall)
    flip, magnet = _flip_and_magnet(sym, evaluation, symbol_gex, spot)
    earnings_date, earnings_failed = await _load_earnings(sym, evaluation, today)
    return evaluate_t1_entry_gates(
        T1MarketInputs(
            symbol=sym,
            now=now_et,
            spot=spot,
            new_call_wall=call_wall,
            atr_15m=_positive(evaluation.metrics.atr_15m),
            regime=regime,
            momentum_w=momentum_w,
            momentum_3d=momentum_3d,
            session=session,
            macro_events=macro_events,
            calendar_known=calendar_known,
            earnings_date=earnings_date,
            earnings_read_failed=earnings_failed,
            gamma_flip=flip,
            pin_magnet=magnet,
            old_wall=old_wall,
            max_pain=micro.max_pain,
            max_pain_degraded=micro.max_pain_degraded,
            gex_age_minutes=micro.gex_age_minutes,
            gex_is_stale=micro.gex_is_stale or bool(symbol_gex.get("_is_stale_cache")),
            pin_status=micro.pin_status,
            ex_weekly_call_wall=micro.ex_weekly_call_wall,
            monthly_expiry=micro.monthly_expiry,
        )
    )


async def build_t1_user_card_with_account(
    bot: Any,
    user_id: int,
    sym: str,
    event_row: Mapping[str, Any],
    metrics: Optional[T1StructureMetrics],
    decision: T1EntryDecision,
    now_et: datetime,
    p1_sent_today: Optional[int],
    has_long_stopout_today: Optional[bool] = False,
    account: Optional[AccountSnapshot] = None,
) -> tuple[T1Card, Optional[AccountSnapshot]]:
    funding: Optional[T1Funding] = None
    funding_reasons: tuple[str, ...] = ()
    window_reason: Optional[str] = None
    loaded_account = account
    if decision.all_passed:
        if is_within(now_et, CONFIRMATION_WINDOW_ET):
            if loaded_account is None:
                loaded_account = await load_account_snapshot(
                    bot, user_id, symbols=[sym], need_nav=True
                )
            funding, funding_reasons = plan_t1_funding(
                decision,
                T1AccountInputs(
                    nav=loaded_account.nav,
                    boxx_shares=loaded_account.boxx_shares,
                    boxx_price=loaded_account.boxx_price,
                    symbol_held_qty=loaded_account.held_qty.get(sym.upper()),
                    red_line=loaded_account.red_line,
                    unknown_reasons=loaded_account.unknown_reasons,
                ),
            )
        else:
            # 純函式只限制到收盤；准入指令僅限確認期，期外一律不給資金試算
            window = utc8_window_label(CONFIRMATION_WINDOW_ET, to_et(now_et).date())
            window_reason = f"非 T+1 當日確認期 {window}，不發准入指令"
    structure = T1Structure(
        symbol=sym,
        event_date=str(event_row["trade_date"]),
        old_wall=float(event_row["old_wall"]),
        metrics=metrics,
    )
    card = build_t1_card(
        structure,
        decision,
        funding,
        funding_reasons,
        now_et,
        p1_sent_today,
        has_long_stopout_today=has_long_stopout_today,
        window_reason=window_reason,
    )
    return card, loaded_account


async def build_t1_user_card(
    bot: Any,
    user_id: int,
    sym: str,
    event_row: Mapping[str, Any],
    metrics: Optional[T1StructureMetrics],
    decision: T1EntryDecision,
    now_et: datetime,
    p1_sent_today: Optional[int],
    has_long_stopout_today: Optional[bool] = False,
    account: Optional[AccountSnapshot] = None,
) -> T1Card:
    card, _ = await build_t1_user_card_with_account(
        bot,
        user_id,
        sym,
        event_row,
        metrics,
        decision,
        now_et,
        p1_sent_today,
        has_long_stopout_today=has_long_stopout_today,
        account=account,
    )
    return card
