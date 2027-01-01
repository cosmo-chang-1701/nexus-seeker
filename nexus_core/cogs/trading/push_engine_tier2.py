"""推播引擎 v2.2：Tier 2（高時間框架探針）進場卡與升級判定。

由 `Ch1DryRunPhases` 建立，在確認期（11:30–15:20 ET）Tier 1／RS 龍頭零股／通道 4 對本輪**全部**標的評估完
之後，才以第二個迴圈逐檔評估；推播與寫入沿用 Tier 1 的籌資、槽位與帳本流程。

行為說明：
- 僅體制 A／B、HY OAS 🟢（未鎖定且有 FRED 觀測）時讀取資料；缺擠壓矩陣或訊號不成立不寫日誌。
- 體制 B 或 A→B 遲滯警戒態套用跨層未保本風險門檻；股數另受主題／板塊剩餘額度限制。
- 任一缺值、讀取失敗或逾時一律不出卡。逾時只涵蓋送卡前的評估，送卡流程不取消
  （避免 DM 已送出卻沒寫帳本）。
- 每位使用者每輪最多送出 1 張 Tier 2 卡；狀態留在本物件內。
- 出卡與否只受 `/notif_settings` 的 `push_engine_p1_entry` 控制；未送達即撤銷資金指令與換倉額度。
- `check_tier2_upgrade`：既有 Tier 2 持倉走 Tier 1 第二段加碼前的升級鎖（浮盈 ≥ +1R、體制 A
  積極模式、帳戶閘門、Tier 1 未滿、未排定清倉、最近收盤未破 8 EMA）；Tier 1 只在體制 A 執行。
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, replace
from datetime import date, timezone
from typing import TYPE_CHECKING, Any, Optional

from cogs.embed_builders.push_engine_embeds import build_push_p1_embed
from cogs.trading.push_engine_ch1 import (
    CH1_ACCOUNT_TIMEOUT_SECONDS,
    MODE,
    _classify_pin,
    _confirmed_mdd_level,
    _diagnostics,
    _earnings_date,
    _EntryFunding,
    _note_cash_scenario,
)
from database import push_engine_state as push_state
from market_analysis.escape_valve import STATUS_ACTIVE_COOLDOWN, STATUS_INACTIVE
from market_analysis.hy_oas_throttle import TIER_NORMAL, HyOasTier
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    FundingInstruction,
    P1CardPayload,
    Tier2Compliance,
    build_p1_card,
    correlation_label,
    label_p1_buffer_note,
)
from market_analysis.push_engine.ch1_mechanisms import PinNoiseResult
from market_analysis.push_engine.common import (
    EntryEvaluation,
    EntryKind,
    max_loss_pct_of_nav,
)
from market_analysis.push_engine.position_tiers import (
    MAX_TIER2_SLOTS,
    TIER2_TOTAL_MAX_PCT,
    TIER2_TOTAL_RISK_PCT,
    PositionTier,
    StockHolding,
    Tier2GateDecision,
    Tier2GateInputs,
    Tier2Subtype,
    Tier2UpgradeInputs,
    compute_tier2_stop,
    count_stock_slots,
    evaluate_cross_tier_risk,
    evaluate_tier2_gate,
    evaluate_tier2_upgrade,
    htf_positive_periods,
    size_tier2_order,
    tier2_remaining_budget,
    tier2_remaining_risk,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    TIER2_EXEMPT_CHANNEL,
    SignalRequest,
    Tier2Blackout,
    tier2_blackout,
)
from market_analysis.push_engine.tier2_signal import (
    Tier2DailyBars,
    Tier2Signal,
    ema_series,
    evaluate_tier2_signal,
)
from market_analysis.regime_allocation import EntryFundingPlan
from services.entry_sizing_service import load_entry_sizing_inputs
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from services.stock_slot_service import has_pending_card, load_valued_lots
from services.tier2_inputs_service import load_tier2_daily_bars

if TYPE_CHECKING:
    from cogs.trading.push_engine_ch1 import Ch1DryRunPhases
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

EVENT_TIER2 = "TIER2_ENTRY"
# 帳本與日誌沿用 Tier 1（不新增資料庫通道值）；`TIER2` 只用於靜默防火牆與冷卻鍵
_LEDGER_CHANNEL = push_state.CHANNEL_CH1
_LEDGER_STAGE = 1
# 日線停損最小寬度（百分點）
TIER2_MIN_STOP_WIDTH_PCT = 2.0
# 近端到期佔比只看 DTE ≤ 2
_NEAR_DTE_MAX = 2
_CENT_EPS = 1e-7
# 無條件捨去股數前的浮點容差
_SHARE_EPS = 1e-7
# 升級前最近收盤日線須不低於此 EMA
_UPGRADE_EMA_SPAN = 8

_ENTRY_KINDS: dict[Tier2Subtype, EntryKind] = {
    Tier2Subtype.HIGH_COMPRESSION_BREAKOUT: "TIER2_BREAKOUT",
    Tier2Subtype.MTF_PS_PULLBACK: "TIER2_PULLBACK",
}


@dataclass(frozen=True)
class Tier2AccountState:
    """帳戶層 Tier 2 狀態；欄位為 None 代表未知（閘門一律阻擋）。"""

    holdings: tuple[StockHolding, ...]
    hy_tier: Optional[HyOasTier]
    hy_oas_locked: Optional[bool]
    mdd_level: Optional[str]
    escape_valve_status: Optional[str]
    has_long_stopout_today: Optional[bool]
    daily_active_trades: Optional[int]


async def load_tier2_account_state(
    host: PushEngineDryRunCog, tick: _Tick, user_id: int
) -> Optional[Tier2AccountState]:
    """讀取進場與升級共用的帳戶狀態；持倉讀取失敗或任何例外回傳 None。"""

    async def _price(symbol: str) -> Optional[float]:
        return await host._last_price(tick, symbol)

    try:
        holdings = await load_valued_lots(user_id, _price)
        if holdings is None:
            return None
        hy = await host._hy_oas_state(tick)
        hy_known = hy.data_available and hy.last_fred_date is not None
        try:
            mdd_level = await _confirmed_mdd_level(user_id, tick)
        except Exception as exc:
            logger.warning(
                f"[PushEngineTier2] 使用者 {user_id} MDD 狀態讀取失敗: {exc}"
            )
            mdd_level = None
        counters = await host._daily_counters(tick, user_id)
        return Tier2AccountState(
            holdings=holdings,
            hy_tier=hy.effective_tier if hy_known else None,
            hy_oas_locked=hy.hysteresis_locked if hy_known else None,
            mdd_level=mdd_level,
            escape_valve_status=(
                STATUS_INACTIVE
                if counters.escape_valve_block is None
                else STATUS_ACTIVE_COOLDOWN
            ),
            has_long_stopout_today=counters.has_long_stopout_today,
            daily_active_trades=counters.active_trades_today,
        )
    except Exception as exc:
        logger.warning(
            f"[PushEngineTier2] 使用者 {user_id} 帳戶 Tier 2 狀態讀取失敗: {exc}"
        )
        return None


async def _exit_refusal(tick: _Tick, user_id: int, symbol: str) -> Optional[str]:
    """清倉排程擋下升級時回傳原因，否則 None。

    最新一筆排程符合任一即拒絕：執行日為今日或之後且未取消；執行日已過但仍為
    PENDING／REMINDED（出場從未執行）。讀取失敗同樣拒絕。
    """
    try:
        action = await asyncio.to_thread(
            push_state.get_latest_action,
            user_id,
            MODE,
            symbol,
            push_state.ACTION_BREAKDOWN_EXECUTE,
        )
    except Exception as exc:
        logger.warning(
            f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 出場排程讀取失敗: {exc}"
        )
        return "出場排程讀取失敗，不升級（fail-closed）"
    if action is None or action.status == push_state.ACTION_STATUS_CANCELLED:
        return None
    if action.execute_trade_date >= tick.date_text:
        return f"已排定 {action.execute_trade_date} 清倉出場，不升級"
    if action.status in (
        push_state.ACTION_STATUS_PENDING,
        push_state.ACTION_STATUS_REMINDED,
    ):
        return f"{action.execute_trade_date} 清倉出場尚未執行，不升級"
    return None


async def _upgrade_refusal(
    host: PushEngineDryRunCog,
    tick: _Tick,
    user_id: int,
    symbol: str,
    regime: RegimeDecision,
) -> Optional[str]:
    state = await load_tier2_account_state(host, tick, user_id)
    if state is None:
        return "帳戶 Tier 2 狀態讀取失敗（fail-closed）"
    profile = await host._entry_profile(tick, user_id, regime)
    decision = evaluate_tier2_upgrade(
        Tier2UpgradeInputs(
            symbol=symbol,
            holdings=state.holdings,
            regime=regime.regime,
            aggressive_mode=profile.name == "AGGRESSIVE",
            # 呼叫端僅在加碼閘門的其他條件全部成立時呼叫
            pyramid_conditions_met=True,
            hy_tier=state.hy_tier,
            hy_oas_locked=state.hy_oas_locked,
            mdd_level=state.mdd_level,
            escape_valve_status=state.escape_valve_status,
            has_long_stopout_today=state.has_long_stopout_today,
            daily_active_trades=state.daily_active_trades,
        )
    )
    if not decision.allowed:
        if decision.code != "BLOCK_TIER1_FULL":
            return decision.reason
        ranking = "、".join(decision.weakest_tier1) or "無可排序標的"
        logger.info(
            f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 升級受阻，汰弱優先序: {ranking}"
        )
        return f"{decision.reason}；汰弱優先序: {ranking}"
    exit_refusal = await _exit_refusal(tick, user_id, symbol)
    if exit_refusal is not None:
        return exit_refusal
    bars = await load_tier2_daily_bars(symbol, tick.trade_date)
    ema = None if bars is None else ema_series(bars.closes, _UPGRADE_EMA_SPAN)
    if bars is None or not ema:
        return "日線資料不可用，不升級（fail-closed）"
    if bars.closes[-1] < ema[-1]:
        return "最近收盤日線低於 8 EMA，不升級"
    return None


async def check_tier2_upgrade(
    host: PushEngineDryRunCog,
    tick: _Tick,
    user_id: int,
    symbol: str,
    regime: RegimeDecision,
) -> Optional[str]:
    """Tier 2 → Tier 1 升級鎖；回傳拒絕原因，None 代表放行。

    呼叫端須已確認加碼閘門除升級判定外的條件全部成立。缺值、逾時或讀取失敗一律拒絕。
    """
    try:
        return await asyncio.wait_for(
            _upgrade_refusal(host, tick, user_id, symbol, regime),
            timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 升級判定逾時（fail-closed）"
        )
        return "Tier 2 升級判定逾時（fail-closed）"
    except Exception as exc:
        logger.warning(
            f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 升級判定失敗: {exc}"
        )
        return "Tier 2 升級判定讀取失敗（fail-closed）"


def _near_dte_share(pin: PinNoiseResult) -> Optional[float]:
    """DTE ≤ 2 週選的 OI／GEX 佔比取大者；更遠到期為 0，未知為 None。"""
    if pin.weekly_dte is None:
        return None
    if pin.weekly_dte > _NEAR_DTE_MAX:
        return 0.0
    shares = [v for v in (pin.weekly_oi_share, pin.weekly_gex_share) if v is not None]
    return max(shares) if shares else None


def _tier2_stop(
    spot: float, atr_1d: float, structural_low: Optional[float]
) -> Optional[float]:
    """Tier 2 停損（無條件進位到分）；缺值或無法低於現價回傳 None。"""
    if structural_low is None or not structural_low < spot:
        return None
    raw = compute_tier2_stop(
        spot, atr_1d, structural_low, min_width_pct=TIER2_MIN_STOP_WIDTH_PCT
    )
    if raw is None:
        return None
    rounded = math.ceil(raw * 100.0 - _CENT_EPS) / 100.0
    return rounded if 0 < rounded < spot else None


@dataclass(frozen=True)
class _Setup:
    """與使用者無關的標的層資料（訊號已成立）。"""

    symbol: str
    spot: float
    snap: Ch1MarketSnapshot
    signal: Tier2Signal
    structural_low: Optional[float]
    earnings: Optional[date]
    pin: PinNoiseResult


@dataclass(frozen=True)
class _Prepared:
    """單一使用者通過全部檢核、可送出的卡。"""

    evaluation: EntryEvaluation
    card: P1CardPayload
    funding: _EntryFunding
    plan: EntryFundingPlan
    blackout: Tier2Blackout
    diag: dict[str, Any]


class Tier2EntryPhase:
    """Tier 2 進場評估（持有宿主 Cog 與 Tier 1 階段物件以共用籌資與送卡流程）。"""

    def __init__(self, host: PushEngineDryRunCog, phases: Ch1DryRunPhases) -> None:
        self.host = host
        self.phases = phases
        # 本輪已送出 Tier 2 卡的使用者：(tick, 使用者集合)，換輪即清空
        self._sent: Optional[tuple[_Tick, set[int]]] = None

    def _sent_users(self, tick: _Tick) -> set[int]:
        if self._sent is None or self._sent[0] is not tick:
            self._sent = (tick, set())
        return self._sent[1]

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
            event_kind=EVENT_TIER2,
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
        setup = await self._symbol_setup(tick, symbol, regime, snap)
        if setup is None:
            return
        for user_id in users:
            try:
                await self._evaluate_user(tick, user_id, setup, regime)
            except Exception:
                logger.exception(
                    f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 評估失敗"
                )

    async def _load_daily(
        self, symbol: str, trade_date: date
    ) -> tuple[Optional[Tier2DailyBars], Optional[float], Optional[float]]:
        """回傳（已收盤日線, ATR(14), 10 日結構低點）。"""
        bars = await load_tier2_daily_bars(symbol, trade_date)
        sizing = await load_entry_sizing_inputs(symbol, trade_date)
        return bars, sizing.atr_1d, sizing.structural_low

    async def _symbol_setup(
        self,
        tick: _Tick,
        symbol: str,
        regime: RegimeDecision,
        snap: Ch1MarketSnapshot,
    ) -> Optional[_Setup]:
        """任何使用者資料讀取前的標的層檢核。"""
        # 模組層匯入會踩到既有匯入環，故延遲匯入
        from services.calendar_service import calendar_service

        if regime.regime not in ("A", "B"):
            return None
        hy = await self.host._hy_oas_state(tick)
        if not (
            hy.data_available
            and hy.last_fred_date is not None
            and hy.effective_tier == TIER_NORMAL
            and hy.hysteresis_locked is False
        ):
            return None
        spot = snap.spot
        if not snap.psq_matrix or spot is None:
            return None
        try:
            bars, atr_1d, structural_low = await asyncio.wait_for(
                self._load_daily(symbol, tick.trade_date),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineTier2] {symbol} 日線資料讀取逾時（fail-closed）"
            )
            await self._info(
                tick, None, symbol, ("日線資料讀取逾時（fail-closed）",), {}
            )
            return None
        signal, _ = evaluate_tier2_signal(
            snap.psq_matrix, bars=bars, atr_1d=atr_1d, spot=spot
        )
        if signal is None:
            return None
        pin = _classify_pin(snap, tick, spot)
        try:
            strict = await asyncio.wait_for(
                calendar_service.lookup_next_earnings_date_strict(symbol),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(f"[PushEngineTier2] {symbol} 財報日查詢失敗: {exc!r}")
            await self._info(
                tick,
                None,
                symbol,
                ("財報日查詢失敗（fail-closed）",),
                _diagnostics(snap, pin, earnings=None),
            )
            return None
        return _Setup(
            symbol=symbol,
            spot=spot,
            snap=snap,
            signal=signal,
            structural_low=structural_low,
            earnings=_earnings_date(strict, snap.earnings_date, tick.trade_date),
            pin=pin,
        )

    async def _evaluate_user(
        self, tick: _Tick, user_id: int, setup: _Setup, regime: RegimeDecision
    ) -> None:
        sent = self._sent_users(tick)
        if user_id in sent:
            return
        symbol = setup.symbol
        try:
            prepared = await asyncio.wait_for(
                self._prepare(tick, user_id, setup, regime),
                timeout=CH1_ACCOUNT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 評估逾時（fail-closed）"
            )
            await self._info(
                tick,
                user_id,
                symbol,
                ("Tier 2 評估逾時（fail-closed）",),
                _diagnostics(setup.snap, setup.pin, earnings=setup.earnings),
            )
            return
        if prepared is None:
            return
        evaluation = prepared.evaluation
        record = self.phases._entry_card_recorder(
            tick,
            user_id,
            evaluation,
            setup.snap,
            channel=_LEDGER_CHANNEL,
            stage=_LEDGER_STAGE,
            breakout_wall=None,
            position_tier=PositionTier.TIER2_HTF_PROBE.value,
        )

        async def _on_sent() -> None:
            sent.add(user_id)
            await record()

        await self.phases._send_entry_card(
            tick,
            user_id,
            SignalRequest(
                "P1",
                "NEW_POSITION",
                symbol,
                TIER2_EXEMPT_CHANNEL,
                _LEDGER_STAGE,
                exempt_events=prepared.blackout.exempt_terms,
            ),
            prepared.funding,
            prepared.plan,
            evaluation.target_shares,
            price=setup.spot,
            event_kind=EVENT_TIER2,
            channel=_LEDGER_CHANNEL,
            reasons=evaluation.reasons,
            payload={"card": prepared.card.to_dict(), "diagnostics": prepared.diag},
            diag=prepared.diag,
            embed=build_push_p1_embed(prepared.card),
            dedup_key=f"push_live_tier2_p1_{user_id}_{symbol}_{tick.date_text}",
            on_sent=_on_sent,
            tier=PositionTier.TIER2_HTF_PROBE,
        )

    async def _prepare(
        self, tick: _Tick, user_id: int, setup: _Setup, regime: RegimeDecision
    ) -> Optional[_Prepared]:
        """單一使用者的閘門、停損、股數、籌資與卡片；None 代表不出卡（原因已記錄）。"""
        symbol, spot, snap = setup.symbol, setup.spot, setup.snap
        signal = setup.signal
        diag = _diagnostics(snap, setup.pin, earnings=setup.earnings)

        async def _refuse(*reasons: str) -> None:
            await self._info(tick, user_id, symbol, reasons, diag)

        state = await load_tier2_account_state(self.host, tick, user_id)
        if state is None:
            await _refuse("帳戶 Tier 2 狀態讀取失敗（fail-closed）")
            return None
        try:
            funding = await self.phases._entry_funding(tick, user_id, symbol)
        except asyncio.TimeoutError:
            logger.warning(
                f"[PushEngineTier2] 使用者 {user_id} 的 {symbol} 帳戶快照讀取逾時（fail-closed）"
            )
            await _refuse("帳戶快照讀取逾時（fail-closed）")
            return None
        account = funding.account
        scenario = _note_cash_scenario(tick, user_id, account)
        held_qty = account.held_qty.get(symbol)
        if held_qty is None:
            await _refuse("實際持倉未知（fail-closed）")
            return None
        if held_qty != 0:
            await _refuse("已持有實際部位，Tier 2 不得加碼或攤平")
            return None
        if await has_pending_card(user_id, symbol) is not False:
            await _refuse("已有待登記進場卡")
            return None

        nav = account.nav
        holdings = state.holdings
        events, known = await self.host._macro_context(tick)
        blackout = tier2_blackout(events, tick.now_et.astimezone(timezone.utc), known)
        near_dte_share = _near_dte_share(setup.pin)
        vwap = snap.session_vwap
        # 閘門與風險額度共用同一旗標：遲滯警戒態或體制 B 套用跨層門檻
        cross_tier = regime.cross_tier_gate or regime.regime == "B"
        gate_inputs = Tier2GateInputs(
            symbol=symbol,
            holdings=holdings,
            nav=nav,
            regime=regime.regime,
            hy_tier=state.hy_tier,
            hy_oas_locked=state.hy_oas_locked,
            mdd_level=state.mdd_level,
            escape_valve_status=state.escape_valve_status,
            has_long_stopout_today=state.has_long_stopout_today,
            daily_active_trades=state.daily_active_trades,
            w_positive=signal.w_positive,
            d3_positive=signal.d3_positive,
            d_positive=signal.d_positive,
            daily_close=signal.daily_close,
            ema_21=signal.ema_21,
            blackout=blackout,
            today_et=tick.trade_date,
            earnings_date=setup.earnings,
            near_dte_share=near_dte_share,
            below_vwap=None if vwap is None else spot < vwap,
            m15_momentum=snap.momentum.m15,
            cross_tier_gate=cross_tier,
        )
        decision: Tier2GateDecision = evaluate_tier2_gate(gate_inputs)
        if not decision.allowed or blackout is None or nav is None:
            await _refuse(
                decision.reason if not decision.allowed else "總經日曆或 NAV 未知"
            )
            return None
        remaining_risk = tier2_remaining_risk(holdings, nav, cross_tier=cross_tier)
        if not remaining_risk > 0:
            await _refuse("Tier 2 剩餘風險額度為 0 或既有風險未知（fail-closed）")
            return None
        room = await self.phases._correlation_room(tick, user_id, symbol, nav)
        if not room.ok:
            await _refuse(*room.reasons)
            return None

        stop = _tier2_stop(spot, signal.atr_1d, setup.structural_low)
        if stop is None:
            await _refuse("Tier 2 停損價無法計算或未低於現價（fail-closed）")
            return None
        counts = count_stock_slots(holdings)
        remaining_notional = tier2_remaining_budget(holdings, nav, regime.regime)
        size = size_tier2_order(
            nav=nav,
            subtype=signal.subtype,
            entry_price=spot,
            stop_price=stop,
            remaining_notional=remaining_notional,
            remaining_risk=remaining_risk,
            tier2_count=None if counts is None else counts.tier2,
        )
        if size.shares < 1 or counts is None:
            await _refuse(size.reason or "可買股數不足 1 股（fail-closed）")
            return None
        room_flags: tuple[str, ...] = ()
        if room.remaining_usd is not None:
            room_shares = math.floor(room.remaining_usd / spot + _SHARE_EPS)
            if room_shares < size.shares:
                label = correlation_label(room)
                if room_shares < 1:
                    await _refuse(f"{label}不足 1 股")
                    return None
                scale = room_shares / size.shares
                size = replace(
                    size,
                    shares=room_shares,
                    notional=size.notional * scale,
                    risk=size.risk * scale,
                )
                room_flags = (f"股數受{label}限制",)
        plan = funding.plan(size.shares * spot)
        if not plan.ok:
            await _refuse(*plan.reasons)
            return None

        evaluation = EntryEvaluation(
            channel="CH1",
            symbol=symbol,
            status="ENTRY",
            priority="P1",
            stage=_LEDGER_STAGE,
            target_shares=size.shares,
            target_capital_pct=size.notional / nav * 100.0,
            entry_price=spot,
            stop_price=stop,
            risk_per_share=spot - stop,
            reward_per_share=None,
            rr=None,
            max_loss_pct_nav=max_loss_pct_of_nav(size.shares, spot, stop, nav),
            max_pain_premium_pct=None,
            breakout_wall=None,
            new_call_wall=None,
            reasons=(f"Tier 2 訊號成立：{signal.subtype.value}",),
            notes=(*decision.warnings, *decision.flags),
            risk_basis=(
                "Tier 2 停損 max(進場價−1.5×ATR(1D), 10 日結構低點, 進場價×0.915)"
                f"，最小寬度 {TIER2_MIN_STOP_WIDTH_PCT:.1f}%"
            ),
            entry_kind=_ENTRY_KINDS[signal.subtype],
            session_vwap=vwap,
            ema_21=signal.ema_21,
        )
        diag = _diagnostics(
            snap, setup.pin, earnings=setup.earnings, evaluation=evaluation
        )
        diag["tier2"] = {
            "subtype": signal.subtype.value,
            "ema_21": signal.ema_21,
            "atr_1d": signal.atr_1d,
            "structural_low": setup.structural_low,
            "near_dte_share": near_dte_share,
            "warnings": list(decision.warnings),
            "flags": list(decision.flags),
        }

        counters = await self.host._daily_counters(tick, user_id)
        hy = await self.host._hy_oas_state(tick)
        total_pct = TIER2_TOTAL_MAX_PCT * 100.0
        risk_cap_pct = TIER2_TOTAL_RISK_PCT * 100.0
        remaining_pct = remaining_notional / nav * 100.0
        # 開放風險列只計 Tier 2 自身，不受跨層額度收斂影響
        tier2_risk_left = tier2_remaining_risk(holdings, nav)
        cross = evaluate_cross_tier_risk(holdings, nav) if cross_tier else None
        compliance = ComplianceSnapshot(
            is_odd_lot=True,
            active_trades_today=counters.active_trades_today,
            has_long_stopout_today=counters.has_long_stopout_today,
            stage0_count=0,
            rs_leader_count=0,
            mdd_level=state.mdd_level,
            cash_scenario=scenario,
            ch4_reserve_available=(
                counters.active_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES
            ),
            hy_oas_state=hy,
            reserve_after_pct=plan.reserve_pct_after,
            boxx_floor_pct=funding.boxx_floor_pct,
            tier2=Tier2Compliance(
                used_pct=max(0.0, total_pct - remaining_pct),
                remaining_pct=remaining_pct,
                names=counts.tier2,
                max_names=MAX_TIER2_SLOTS,
                open_risk_pct=max(0.0, risk_cap_pct - tier2_risk_left / nav * 100.0),
                max_risk_pct=risk_cap_pct,
                positive_periods=htf_positive_periods(gate_inputs),
                warnings=decision.warnings,
                flags=(*decision.flags, *room_flags),
                stock_slots=counts.total,
                cross_tier=cross_tier,
                cross_tier_risk_pct=(
                    None
                    if cross is None or cross.total_pct is None
                    else cross.total_pct * 100.0
                ),
                legacy_tier1_mv_pct=(
                    None
                    if cross is None or cross.legacy_tier1_mv_pct is None
                    else cross.legacy_tier1_mv_pct * 100.0
                ),
            ),
            correlation=room,
        )
        try:
            card = build_p1_card(
                evaluation,
                generated_at=tick.now_et,
                funding=FundingInstruction(plan, size.shares, spot),
                compliance=compliance,
                nav=nav,
                is_add_on=False,
            )
            card = label_p1_buffer_note(card, regime)
        except CardRefused as exc:
            await _refuse(str(exc))
            return None
        return _Prepared(evaluation, card, funding, plan, blackout, diag)
