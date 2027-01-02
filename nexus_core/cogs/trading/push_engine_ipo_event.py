"""推播引擎 v2.2：新股輕倉事件例外（IPO Light Event）進場評估階段。

由 `Ch1DryRunPhases` 建立，在確認期（11:30–15:20 ET）既有 Tier 1／RS 龍頭零股／通道 4 與
Tier 2 迴圈完成後逐檔評估。

設計重點：
- 前置快速篩選：僅體制 A 且允許 Tier 1、確認期視窗內、`W` 缺失（有 `W` 至少約 200 交易日）、
  `65m > 0` 且現價站穩 Session VWAP 時，才會查詢公司基本資料；對一般股票零額外 API 負載。
- 惰性牆位探測：僅在 `ipo_needs_room_wall` 為真（資格、體制、時窗、MDD、HY OAS、財報、資料新鮮度、
  65m、VWAP、15m RVOL、停損與股數皆通過）時，才呼叫 `dte5_wall_service.load_entry_call_wall`，
  且同一標的在多使用者迴圈內最多載入一次。
- 重用 `Ch1DryRunPhases._send_entry_card` 與 `_entry_card_recorder`（`CHANNEL_CH1`, `stage=1`,
  `TIER1_ATTACK`），無須資料庫遷移。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Any, Optional

from cogs.embed_builders.push_engine_embeds import build_push_p1_embed
from cogs.trading.push_engine_ch1 import (
    CH1_ACCOUNT_TIMEOUT_SECONDS,
    _classify_pin,
    _confirmed_mdd_level,
    _diagnostics,
    _earnings_date,
    _EntryFunding,
    _note_cash_scenario,
)
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import HyOasState
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    build_p1_card,
    label_p1_buffer_note,
    label_p1_wall_basis,
)
from market_analysis.push_engine.ch1_mechanisms import PinNoiseResult
from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within
from market_analysis.push_engine.common import DataQuality
from market_analysis.push_engine.correlation_caps import CorrelationRoom
from market_analysis.push_engine.ipo_light_event import (
    IPO_MAX_LISTING_TRADING_DAYS,
    IPO_MIN_MARKET_CAP_MILLIONS_USD,
    IpoLightInputs,
    evaluate_ipo_light_event,
    ipo_needs_room_wall,
)
from market_analysis.push_engine.position_tiers import PositionTier
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    DailyCounters,
    SignalRequest,
)
from services.dte5_wall_service import EntryWall, load_entry_call_wall
from services.ipo_event_inputs_service import (
    IpoProfileMeta,
    load_ipo_profile_meta,
    load_ipo_rvol_15m,
)
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from services.stock_slot_service import has_pending_card

if TYPE_CHECKING:
    from cogs.trading.push_engine_ch1 import Ch1DryRunPhases
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

EVENT_IPO_LIGHT = "IPO_LIGHT_EVENT"
_LEDGER_CHANNEL = push_state.CHANNEL_CH1
_LEDGER_STAGE = 1
_EPS = 1e-9


def _positive(value: Optional[float]) -> bool:
    return (
        value is not None
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _passes_prefilter(
    tick: _Tick,
    regime: RegimeDecision,
    snap: Ch1MarketSnapshot,
) -> bool:
    """無外部 I/O 的快速前置過濾，對絕大多數正常股票立即短路。"""
    if regime.regime != "A" or not regime.allow_channel1:
        return False
    if not is_within(tick.now_et, CONFIRMATION_WINDOW_ET):
        return False
    if not _positive(snap.spot):
        return False
    assert snap.spot is not None
    # 擁有週線動能（>= 40 週 ≈ 200 交易日）的標的不可能未滿 60 個交易日
    if snap.momentum.w is not None:
        return False
    if not _positive(snap.momentum.m65):
        return False
    if not _positive(snap.session_vwap):
        return False
    assert snap.session_vwap is not None
    return snap.spot >= snap.session_vwap - _EPS


@dataclass(frozen=True)
class _SymbolSetup:
    """單一標的跨使用者共用的前置資料。"""

    symbol: str
    spot: float
    snap: Ch1MarketSnapshot
    meta: IpoProfileMeta
    rvol_15m: Optional[float]
    earnings: Optional[date]
    pin: PinNoiseResult
    hy: HyOasState


@dataclass(frozen=True)
class _UserContext:
    """單一使用者的帳戶層快照與尚未填入牆位的新股評估輸入。"""

    funding: _EntryFunding
    scenario: Optional[str]
    mdd_level: Optional[str]
    room: CorrelationRoom
    counters: DailyCounters
    inputs: IpoLightInputs


class IpoLightEventPhase:
    """新股輕倉事件例外進場評估階段。"""

    def __init__(self, host: PushEngineDryRunCog, phases: Ch1DryRunPhases) -> None:
        self.host = host
        self.phases = phases

    async def _info(
        self,
        tick: _Tick,
        user_id: Optional[int],
        symbol: str,
        reasons: tuple[str, ...],
        diag: dict[str, Any],
    ) -> None:
        await self.phases._info_channel(
            tick,
            user_id,
            symbol,
            reasons,
            diag,
            event_kind=EVENT_IPO_LIGHT,
            channel=_LEDGER_CHANNEL,
        )

    async def evaluate_symbol(
        self,
        tick: _Tick,
        symbol: str,
        users: list[int],
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
    ) -> None:
        if not users or not _passes_prefilter(tick, regime, snap):
            return
        setup = await self._symbol_setup(tick, symbol, snap)
        if setup is None:
            return

        wall_loaded = False
        cached_wall: Optional[EntryWall] = None

        async def _get_entry_wall() -> EntryWall:
            nonlocal wall_loaded, cached_wall
            if not wall_loaded or cached_wall is None:
                cached_wall = await load_entry_call_wall(
                    setup.symbol, setup.spot, tick.trade_date
                )
                wall_loaded = True
            return cached_wall

        for user_id in users:
            try:
                await self._evaluate_user(tick, user_id, setup, regime, _get_entry_wall)
            except Exception:
                logger.exception(
                    f"[PushEngineIpoEvent] 使用者 {user_id} 的 {symbol} 評估失敗"
                )

    async def _symbol_setup(
        self,
        tick: _Tick,
        symbol: str,
        snap: Ch1MarketSnapshot,
    ) -> Optional[_SymbolSetup]:
        """查詢基本資料、15m RVOL 與嚴格財報日；不符新股資格者靜默返回。"""
        # 延遲匯入：避免與 calendar_service 的潛在匯入環
        from services.calendar_service import calendar_service

        assert snap.spot is not None
        spot = snap.spot
        try:
            meta = await asyncio.wait_for(
                load_ipo_profile_meta(symbol, tick.trade_date),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineIpoEvent] {symbol} 公司基本資料讀取逾時（fail-closed）"
            )
            return None

        if (
            meta.is_etf
            or meta.listing_trading_days is None
            or not (1 <= meta.listing_trading_days < IPO_MAX_LISTING_TRADING_DAYS)
            or meta.market_cap_millions_usd is None
            or meta.market_cap_millions_usd < IPO_MIN_MARKET_CAP_MILLIONS_USD - _EPS
        ):
            return None

        try:
            rvol_15m = await asyncio.wait_for(
                load_ipo_rvol_15m(symbol, tick.trade_date),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineIpoEvent] {symbol} 15m RVOL 讀取逾時（fail-closed）"
            )
            rvol_15m = None

        pin = _classify_pin(snap, tick, spot)
        try:
            strict = await asyncio.wait_for(
                calendar_service.lookup_next_earnings_date_strict(symbol),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(f"[PushEngineIpoEvent] {symbol} 財報日查詢失敗: {exc!r}")
            await self._info(
                tick,
                None,
                symbol,
                ("財報日查詢失敗（fail-closed）",),
                _diagnostics(snap, pin, earnings=None),
            )
            return None

        hy = await self.host._hy_oas_state(tick)
        return _SymbolSetup(
            symbol=symbol,
            spot=spot,
            snap=snap,
            meta=meta,
            rvol_15m=rvol_15m,
            earnings=_earnings_date(strict, snap.earnings_date, tick.trade_date),
            pin=pin,
            hy=hy,
        )

    async def _load_user_context(
        self,
        tick: _Tick,
        user_id: int,
        setup: _SymbolSetup,
        diag: dict[str, Any],
    ) -> Optional[_UserContext]:
        symbol, snap = setup.symbol, setup.snap

        async def _refuse(*reasons: str) -> None:
            await self._info(tick, user_id, symbol, reasons, diag)

        funding = await self.phases._entry_funding(tick, user_id, symbol)
        account = funding.account
        scenario = _note_cash_scenario(tick, user_id, account)
        held_qty = account.held_qty.get(symbol)
        if held_qty is None:
            await _refuse("實際持倉未知（fail-closed）")
            return None
        if held_qty != 0:
            await _refuse("已持有實際部位，新股輕倉例外不加碼或攤平")
            return None
        if await has_pending_card(user_id, symbol) is not False:
            await _refuse("已有待登記進場卡")
            return None

        try:
            mdd_level = await _confirmed_mdd_level(user_id, tick)
        except Exception as exc:
            logger.warning(
                f"[PushEngineIpoEvent] 使用者 {user_id} MDD 狀態讀取失敗: {exc}"
            )
            mdd_level = None

        nav = account.nav
        room = await self.phases._correlation_room(tick, user_id, symbol, nav)
        if not room.ok:
            await _refuse(*room.reasons)
            return None

        counters = await self.host._daily_counters(tick, user_id)
        hy_known = setup.hy.data_available and setup.hy.last_fred_date is not None
        quality = DataQuality(
            max_pain_degraded=snap.max_pain_degraded,
            using_cached_data=snap.gex_is_stale,
            gex_age_minutes=snap.gex_age_minutes,
            micro_15m_available=snap.atr_15m is not None,
        )
        inputs = IpoLightInputs(
            symbol=symbol,
            spot=setup.spot,
            atr_15m=snap.atr_15m,
            session_vwap=snap.session_vwap,
            rvol_15m=setup.rvol_15m,
            momentum=snap.momentum,
            listing_trading_days=setup.meta.listing_trading_days,
            market_cap_millions_usd=setup.meta.market_cap_millions_usd,
            is_etf=setup.meta.is_etf,
            room_call_wall=None,
            trade_date=tick.trade_date,
            earnings_date=setup.earnings,
            quality=quality,
            nav=nav,
            mdd_level=mdd_level,
            hy_oas_available=hy_known,
            hy_oas_tier=setup.hy.effective_tier if hy_known else None,
            sto_cap_records=snap.sto_cap_records,
            correlation_remaining_usd=room.remaining_usd,
        )
        return _UserContext(
            funding=funding,
            scenario=scenario,
            mdd_level=mdd_level,
            room=room,
            counters=counters,
            inputs=inputs,
        )

    async def _evaluate_user(
        self,
        tick: _Tick,
        user_id: int,
        setup: _SymbolSetup,
        regime: RegimeDecision,
        get_entry_wall: Callable[[], Awaitable[EntryWall]],
    ) -> None:
        symbol, spot, snap = setup.symbol, setup.spot, setup.snap
        diag = _diagnostics(snap, setup.pin, earnings=setup.earnings)
        diag["ipo_event"] = {
            "ipo_date": (
                None if setup.meta.ipo_date is None else setup.meta.ipo_date.isoformat()
            ),
            "listing_trading_days": setup.meta.listing_trading_days,
            "market_cap_millions_usd": setup.meta.market_cap_millions_usd,
            "rvol_15m": setup.rvol_15m,
        }

        try:
            ctx = await asyncio.wait_for(
                self._load_user_context(tick, user_id, setup, diag),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineIpoEvent] 使用者 {user_id} 的 {symbol} 帳戶讀取逾時（fail-closed）"
            )
            await self._info(
                tick, user_id, symbol, ("帳戶資料讀取逾時（fail-closed）",), diag
            )
            return
        if ctx is None:
            return

        inputs = ctx.inputs
        entry_wall: Optional[EntryWall] = None
        # 惰性牆位載入：牆位以外條件全過才拉取 DTE≥5 期權鏈
        if ipo_needs_room_wall(inputs, regime, tick.now_et):
            entry_wall = await get_entry_wall()
            inputs = replace(
                inputs,
                room_call_wall=entry_wall.call_wall,
                room_wall_gap=entry_wall.gap,
            )
            diag["wall_basis"] = "DTE5"
            diag["dte5_call_wall"] = entry_wall.call_wall
            diag["dte5_wall_status"] = entry_wall.status

        evaluation = evaluate_ipo_light_event(inputs, regime, tick.now_et)
        if evaluation.status != "ENTRY":
            await self._info(tick, user_id, symbol, evaluation.reasons, diag)
            return

        plan = ctx.funding.plan(evaluation.target_shares * spot)
        if not plan.ok:
            await self._info(tick, user_id, symbol, plan.reasons, diag)
            return

        nav = ctx.funding.account.nav
        compliance = ComplianceSnapshot(
            is_odd_lot=True,
            active_trades_today=ctx.counters.active_trades_today,
            has_long_stopout_today=ctx.counters.has_long_stopout_today,
            stage0_count=0,
            rs_leader_count=0,
            mdd_level=ctx.mdd_level,
            cash_scenario=ctx.scenario,
            ch4_reserve_available=(
                ctx.counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
            ),
            hy_oas_state=setup.hy,
            reserve_after_pct=plan.reserve_pct_after,
            boxx_floor_pct=ctx.funding.boxx_floor_pct,
            correlation=ctx.room,
        )
        try:
            card = build_p1_card(
                evaluation,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, evaluation.target_shares, spot),
                compliance=compliance,
                nav=float("nan") if nav is None else nav,
                is_add_on=False,
            )
            wall_basis = None if entry_wall is None else entry_wall.basis
            card = label_p1_wall_basis(card, wall_basis)
            card = label_p1_buffer_note(card, regime)
        except CardRefused as exc:
            await self._info(tick, user_id, symbol, (str(exc),), diag)
            return

        on_sent = self.phases._entry_card_recorder(
            tick,
            user_id,
            evaluation,
            snap,
            channel=_LEDGER_CHANNEL,
            stage=_LEDGER_STAGE,
            breakout_wall=evaluation.new_call_wall,
            position_tier=PositionTier.TIER1_ATTACK.value,
        )
        await self.phases._send_entry_card(
            tick,
            user_id,
            SignalRequest("P1", "NEW_POSITION", symbol, _LEDGER_CHANNEL, _LEDGER_STAGE),
            ctx.funding,
            plan,
            evaluation.target_shares,
            price=spot,
            event_kind=EVENT_IPO_LIGHT,
            channel=_LEDGER_CHANNEL,
            reasons=evaluation.reasons,
            payload={"card": card.to_dict(), "diagnostics": diag},
            diag=diag,
            embed=build_push_p1_embed(card),
            dedup_key=f"push_live_ipo_event_p1_{user_id}_{symbol}_{tick.date_text}",
            on_sent=on_sent,
            tier=PositionTier.TIER1_ATTACK,
        )
