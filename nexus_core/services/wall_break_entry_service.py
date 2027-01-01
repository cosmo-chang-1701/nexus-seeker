"""「T+1 確認突破」實推卡的資料接線層：蒐集市場輸入、帳戶快照，交給純函式判定。

本模組不做任何資料庫寫入。每項來源個別容錯：失敗一律視為缺值／未知，由
`evaluate_t1_entry_gates` 與 `plan_t1_funding` fail-closed。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time as time_module
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

import market_time
from database.calendar_cache import get_macro_month_status, read_macro_events_between
from database.connection import get_read_connection
from database.holdings import get_holding_quantities_strict
from database.user_settings import get_formal_single_name_cap_strict
from market_analysis import index_microstructure
from market_analysis.hy_oas_throttle import HY_OAS_UNAVAILABLE_STATE, HyOasState
from market_analysis.gex_pin_structure import find_pin_magnet
from market_analysis.push_engine.capital_guard import (
    ch1_limits,
    count_regime_a_slots,
)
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
from market_analysis.push_engine.correlation_caps import (
    CorrelationRoom,
    blocked_room,
)
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.push_engine.router import (
    RegimeDecision,
    route_regime,
)
from market_analysis.push_engine.silence_gate import (
    MacroEvent,
    SessionContext,
    classify_cash_scenario,
)
from market_analysis.regime_allocation import EntryFundingPlan, RotationOrder
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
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
    t1_needs_room_wall,
    t1_sized_shares,
)
from models.schemas import WatchlistEvaluation
from services import mdd_guard_service, regime_profile_service
from services.account_snapshot import AccountSnapshot, load_account_snapshot
from services.calendar_service import calendar_service
from services.core_rotation_service import (
    fund_entry,
    load_live_market_context,
    resolve_user_allocation,
)
from services.core_rotation_target_tracker import record_target_key
from services.dte5_wall_service import load_entry_call_wall
from services.entry_sizing_service import load_entry_sizing_inputs
from services.hy_oas_service import get_hy_oas_state
from services.market_data_service import get_quote
from services.push_engine_ch1_inputs import load_ch1_market_snapshot
from services.regime_state_service import apply_live_regime_state
from services.stock_correlation_service import check_correlation_room
from services.stock_slot_service import check_stock_slot

logger = logging.getLogger(__name__)

_REGULAR_OPEN = time(9, 30)
_REGULAR_CLOSE = time(16, 0)
# 與推播引擎 `CH1_ACCOUNT_TIMEOUT_SECONDS` 相同（自 cog 匯入會形成循環）
T1_SIZING_TIMEOUT_SECONDS = 15.0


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


async def _load_hy_oas_safe(sym: str) -> HyOasState:
    try:
        return await get_hy_oas_state()
    except Exception as e:
        logger.warning(f"[{sym}] T+1 HY OAS 節流狀態讀取失敗: {e}")
        return HY_OAS_UNAVAILABLE_STATE


async def _load_regime(sym: str, now_et: Optional[datetime] = None) -> RegimeDecision:
    """盤中路由結果套用收盤體制狀態；任何失敗回傳未知體制。"""
    hy_state = await _load_hy_oas_safe(sym)
    try:
        inputs = await index_microstructure.get_market_regime_inputs()
        if inputs is not None:
            decision = route_regime(
                inputs.spy_spot,
                inputs.gamma_flip,
                inputs.vix,
                inputs.vts_ratio,
                None,
                hy_oas_tier=hy_state.effective_tier,
                hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
                hy_oas_available=hy_state.data_available,
                buffer=getattr(inputs, "buffer", None),
            )
            return await apply_live_regime_state(
                decision, vts_ratio=inputs.vts_ratio, now=now_et
            )
    except Exception as e:
        logger.warning(f"[{sym}] T+1 體制輸入讀取失敗: {e}")
    return route_regime(
        None,
        None,
        None,
        None,
        None,
        hy_oas_tier=hy_state.effective_tier,
        hy_oas_hysteresis_locked=hy_state.hysteresis_locked,
        hy_oas_available=hy_state.data_available,
    )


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
    regime = await _load_regime(sym, now_et)
    momentum_w, momentum_3d = await _load_momentum(sym)
    session = await _load_session(sym, today)
    macro_events, calendar_known = await _load_macro(sym, today)
    micro = await _load_micro(sym, now_et, spot, call_wall)
    flip, magnet = _flip_and_magnet(sym, evaluation, symbol_gex, spot)
    earnings_date, earnings_failed = await _load_earnings(sym, evaluation, today)
    return await _decide_with_room_wall(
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
        ),
        today,
    )


_ROOM_WALL_NOT_LOADED = "DTE≥5 頂牆空間與 R/R 未評估（其他閘門或結構核對未通過）"


async def _decide_with_room_wall(inp: T1MarketInputs, today: date) -> T1EntryDecision:
    """空間與 R/R 以 DTE>=5 CallWall 判定；僅在其他閘門全過時載入期權鏈。"""
    inp = replace(inp, use_room_wall=True, room_wall_gap=_ROOM_WALL_NOT_LOADED)
    spot = inp.spot
    if spot is not None and t1_needs_room_wall(inp):
        entry = await load_entry_call_wall(inp.symbol, spot, today)
        if entry.gap:
            logger.info(f"[{inp.symbol}] T+1 不出准入卡：{entry.gap}")
        inp = replace(
            inp,
            room_wall=entry.call_wall,
            room_wall_gap=entry.gap,
            room_wall_basis=entry.basis,
        )
    return evaluate_t1_entry_gates(inp)


async def _load_mdd_level(user_id: int, today: date) -> Optional[str]:
    try:
        view = await mdd_guard_service.get_effective_mdd_view(user_id, today)
        return view.state
    except Exception as e:
        logger.warning(f"T+1 MDD 狀態讀取失敗 (UID: {user_id}): {e}")
        return None


def _read_p1_symbols(user_id: int) -> list[Optional[str]]:
    """曾對該使用者送出 T+1 P1 准入卡的標的；事件列已清除者為 None。唯讀。"""
    conn = get_read_connection()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT e.symbol FROM wall_break_t1_sent s
            LEFT JOIN wall_break_events e ON e.id = s.event_id
            WHERE s.user_id = ? AND s.tier = 'P1'
            """,
            (user_id,),
        ).fetchall()
    finally:
        conn.close()
    return [None if row[0] is None else str(row[0]).upper() for row in rows]


def _count_slots_sync(user_id: int, sym: str) -> Optional[int]:
    """Tier 1 槽位：收過 P1 准入卡「且」目前仍持有的標的數；無法判定回傳 None。"""
    sent = _read_p1_symbols(user_id)
    if not sent:
        return 0
    holdings = get_holding_quantities_strict(user_id)
    known = {s for s in sent if s is not None}
    if None in sent:
        # 無法辨識的准入紀錄：只要還有其他可能對應的持股，就不得當作未佔槽
        others = {s: q for s, q in holdings.items() if s not in known}
        if count_regime_a_slots(others, exclude=(sym,)) != 0:
            return None
    occupied = {s: q for s, q in holdings.items() if s in known}
    return count_regime_a_slots(occupied, exclude=(sym,))


async def _load_ch1_slots(user_id: int, sym: str) -> Optional[int]:
    try:
        return await asyncio.to_thread(_count_slots_sync, user_id, sym.upper())
    except Exception as e:
        logger.warning(f"[{sym}] T+1 Tier 1 槽位讀取失敗 (UID: {user_id}): {e}")
        return None


async def _load_entry_profile(
    user_id: int, regime: Optional[RegimeDecision]
) -> RegimeRiskProfile:
    """本次准入卡使用的參數組；任一條件不明一律基準版。

    積極權益解鎖已與 CC 開倉（衰退警告）脫鉤，直接依 `regime.unlock_aggressive_equity`
    判定（SPX 緩衝 > +1.0% 且 VTS ≤ 1.00）。
    """
    if regime is None or regime.regime != "A":
        return REGIME_PROFILE_CONSERVATIVE
    inputs = await regime_profile_service.load_effective_inputs(user_id)
    mode, state, read_ok = inputs
    if (
        not read_ok
        or state is None
        or state.entry_profile != "AGGRESSIVE"
        or mode != PROFILE_MODE_AUTO
    ):
        return REGIME_PROFILE_CONSERVATIVE
    return await regime_profile_service.get_entry_profile(
        user_id,
        live_regime=regime.regime,
        live_unlock_aggressive_equity=regime.unlock_aggressive_equity,
        inputs=inputs,
    )


async def _load_sizing(sym: str, trade_date: date) -> Optional[EntrySizingInputs]:
    """股數資料；逾時或任何失敗回傳 None（fail-closed），取消照常往外拋。"""
    try:
        return await asyncio.wait_for(
            load_entry_sizing_inputs(sym, trade_date),
            timeout=T1_SIZING_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.warning(f"[{sym}] T+1 股數資料讀取失敗或逾時: {e!r}")
        return None


async def _load_aggressive_formal(user_id: int) -> bool:
    """正式期單檔上限開關；讀取失敗一律視為關閉。"""
    try:
        return await asyncio.to_thread(get_formal_single_name_cap_strict, user_id)
    except Exception as e:
        logger.warning(f"T+1 正式期單檔上限設定讀取失敗 (UID: {user_id}): {e}")
        return False


async def _quote_price(symbol: str) -> Optional[float]:
    quote = await get_quote(symbol)
    return _positive(quote.get("c")) if isinstance(quote, dict) else None


async def _load_correlation(
    user_id: int, sym: str, nav: Optional[float]
) -> CorrelationRoom:
    """主題／板塊剩餘額度；逾時即不放行。"""
    try:
        return await asyncio.wait_for(
            check_correlation_room(user_id, sym, nav=nav, price_of=_quote_price),
            timeout=T1_SIZING_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(f"[{sym}] T+1 主題／板塊額度讀取逾時 (UID: {user_id})")
        return blocked_room("主題／板塊額度讀取逾時（fail-closed）")


def funding_orders(
    symbol: str, plan: EntryFundingPlan, buy_shares: int
) -> tuple[RotationOrder, ...]:
    """一張進場卡寫入資金帳本的全部股數指令（籌資賣單＋個股買進）。"""
    return (*plan.sells, RotationOrder(symbol.upper(), "BUY", buy_shares))


def ledger_quantities(account: AccountSnapshot) -> dict[str, Optional[float]]:
    """資金帳本核對用持股：查詢標的＋輪動三檔。"""
    quantities = dict(account.held_qty)
    for symbol, leg in (account.rotation_legs or {}).items():
        quantities[symbol] = leg.quantity
    return quantities


async def _load_funding(
    bot: Any,
    user_id: int,
    sym: str,
    now_et: datetime,
    account: Optional[AccountSnapshot],
) -> tuple[
    AccountSnapshot, Optional[Callable[[float], EntryFundingPlan]], Optional[float]
]:
    """回傳（快照, 籌資函式, BOXX 下限 %）；配置目標不可用時籌資函式回傳拒絕方案。"""
    market = await load_live_market_context(now_et)
    allocation = await resolve_user_allocation(user_id, market=market)
    await record_target_key(user_id, to_et(now_et).date(), allocation.target_key)
    symbols = tuple(dict.fromkeys((sym.upper(), *allocation.funding_ledger.symbols)))
    if (
        account is None
        or account.rotation_legs is None
        or any(s not in account.held_qty for s in symbols)
    ):
        account = await load_account_snapshot(
            bot,
            user_id,
            symbols=list(symbols),
            need_nav=True,
            need_rotation_legs=True,
        )
    snapshot = account

    def _fund(buy_usd: float) -> EntryFundingPlan:
        return fund_entry(allocation, snapshot, buy_usd, now_ts=time_module.time())

    target = allocation.target
    floor = None if target is None else target.boxx_floor * 100.0
    return snapshot, _fund, floor


async def build_t1_user_card_with_account(
    bot: Any,
    user_id: int,
    sym: str,
    event_row: Mapping[str, Any],
    metrics: Optional[T1StructureMetrics],
    decision: T1EntryDecision,
    now_et: datetime,
    p1_sent_today: Optional[int],
    has_long_stopout_today: Optional[bool] = None,
    account: Optional[AccountSnapshot] = None,
    shared_trades_today: Optional[int] = None,
) -> tuple[T1Card, Optional[AccountSnapshot], RegimeRiskProfile]:
    funding: Optional[T1Funding] = None
    funding_reasons: tuple[str, ...] = ()
    window_reason: Optional[str] = None
    sized_shares: Optional[int] = None
    loaded_account = account
    mdd_level = await _load_mdd_level(user_id, to_et(now_et).date())
    profile = await _load_entry_profile(user_id, decision.regime)
    limits = ch1_limits(mdd_level, profile=profile)
    stage1_shares = (
        limits.stage1_shares
        if limits is not None and limits.stage1_shares > 0
        else profile.ch1_stage_shares[0]
    )
    if decision.all_passed:
        if is_within(now_et, CONFIRMATION_WINDOW_ET):
            loaded_account, fund, floor_pct = await _load_funding(
                bot, user_id, sym, now_et, loaded_account
            )
            correlation = await _load_correlation(user_id, sym, loaded_account.nav)
            inputs = T1AccountInputs(
                nav=loaded_account.nav,
                symbol_held_qty=loaded_account.held_qty.get(sym.upper()),
                unknown_reasons=loaded_account.unknown_reasons,
                fund=fund,
                boxx_floor_pct=floor_pct,
                mdd_level=mdd_level,
                ch1_slots_used=await _load_ch1_slots(user_id, sym),
                profile=profile,
                stock_slot=await check_stock_slot(user_id, sym),
                sizing=await _load_sizing(sym, to_et(now_et).date()),
                aggressive_formal=await _load_aggressive_formal(user_id),
                correlation=correlation,
            )
            funding, funding_reasons = plan_t1_funding(decision, inputs)
            sized_shares = t1_sized_shares(decision, inputs)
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
        stage1_shares=stage1_shares,
        shared_trades_today=shared_trades_today,
        sized_shares=sized_shares,
        cash_scenario=(
            "A"
            if loaded_account is None
            else classify_cash_scenario(
                loaded_account.cash,
                loaded_account.short_put_collateral,
                loaded_account.nav,
            )
        ),
    )
    return card, loaded_account, profile


async def build_t1_user_card(
    bot: Any,
    user_id: int,
    sym: str,
    event_row: Mapping[str, Any],
    metrics: Optional[T1StructureMetrics],
    decision: T1EntryDecision,
    now_et: datetime,
    p1_sent_today: Optional[int],
    has_long_stopout_today: Optional[bool] = None,
    account: Optional[AccountSnapshot] = None,
    shared_trades_today: Optional[int] = None,
) -> T1Card:
    card, _, _ = await build_t1_user_card_with_account(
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
        shared_trades_today=shared_trades_today,
    )
    return card
