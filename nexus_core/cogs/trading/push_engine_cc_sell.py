"""推播引擎 v2.2：Covered Call 賣出卡（P1）盤中接線。

由 `PushEngineDryRunCog` 建立並呼叫；即時私訊一律經宿主 Cog 的 `_gate_and_record`
（頻道 `push_engine_p1_entry`），本模組不下單、不寫入任何狀態。

行為說明：
- 只在正規交易時段內的確認期（`CONFIRMATION_WINDOW_ET`，11:30–15:20 ET）執行，
  且完整 CC 已解鎖（`unlock_full_cc is True`）；時間窗常數由 `clock.py` 讀取、不在此修改。
- 對每位使用者的非通道 4、非 Tier 2 引擎持倉，持股（嚴格讀取）≥ 100 股、且確認無進行中的 short call
  才評估；旗標為 None（未知）或登記資料無法解析一律略過，不當成「沒有 CC」。
- 同一（使用者、標的）每 30 分鐘最多評估一次；當日送出後不再評估。
- 合約由既有篩選器挑選（IV 下限依 VIX、DTE 25–35、Delta 依參數組）；無合格合約只寫 INFO。
- 牆位一律用 DTE>=5 CallWall（`load_entry_call_wall`），缺值或紙牆不出卡，不退回近月牆
  或進場時牆位。
- 任何讀取失敗只略過該使用者或該標的，不視為空值。
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

from cogs.embed_builders.push_engine_embeds import build_push_p1_embed
from database import push_engine_state as push_state
from database.cache import get_kv_cache_or_raise
from market_analysis.greeks import calculate_greeks
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ComplianceSnapshot,
    build_cc_sell_card,
    label_p1_wall_basis,
)
from market_analysis.push_engine.cc_contract_screen import (
    CC_OPEN_DTE_MAX,
    CC_OPEN_DTE_MIN,
    CcCandidate,
    select_cc_contract,
)
from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within
from market_analysis.push_engine.exits_hedge_cc import evaluate_cc_sell
from market_analysis.push_engine.position_tiers import PositionTier
from market_analysis.push_engine.silence_gate import SignalRequest
from market_analysis.regime_profile import REGIME_PROFILE_CONSERVATIVE
from services import market_data_service
from services.bounded_cache import BoundedCache
from services.dte5_wall_service import load_entry_call_wall

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN
EVENT_CC_SELL = "CC_SELL"
CC_SELL_EVAL_INTERVAL = timedelta(minutes=30)
# tick 時間戳的抖動不得讓到期標的整整延後一個 tick（與 Tier 1 相同的容差）
EVAL_DUE_SLACK = timedelta(seconds=60)
_MIN_SHARES = 100.0
_CHAIN_PRUNE_PCT = 0.2


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、非數值、NaN、inf 回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _positive(value: object) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _candidate_delta(
    row: dict[str, Any],
    spot: float,
    strike: float,
    dte: int,
    iv_decimal: Optional[float],
) -> Optional[float]:
    """優先採欄位 delta（有限且非 0）；否則以 Black-Scholes 計算，0 或非有限視為缺值。"""
    column = _finite(row.get("delta"))
    if column is not None and column != 0.0:
        return column
    if iv_decimal is None or iv_decimal <= 0.0:
        return None
    try:
        computed = _finite(
            calculate_greeks("call", spot, strike, dte / 365.0, iv_decimal, 0.0).get(
                "delta"
            )
        )
    except Exception:
        return None
    return computed if computed is not None and computed != 0.0 else None


def _chain_candidates(
    calls: Any, expiry: date, dte: int, spot: float
) -> list[CcCandidate]:
    """期權鏈 calls DataFrame 轉候選合約；缺值一律為 None（不補 0）。"""
    candidates: list[CcCandidate] = []
    if calls is None or getattr(calls, "empty", True):
        return candidates
    for row in calls.to_dict("records"):
        strike = _positive(row.get("strike"))
        if strike is None:
            continue
        iv_decimal = _positive(row.get("impliedVolatility"))
        candidates.append(
            CcCandidate(
                expiry=expiry,
                strike=strike,
                opt_type="CALL",
                delta=_candidate_delta(row, spot, strike, dte, iv_decimal),
                iv_pct=None if iv_decimal is None else iv_decimal * 100.0,
                bid=_finite(row.get("bid")),
                ask=_finite(row.get("ask")),
            )
        )
    return candidates


class CcSellPhase:
    """Covered Call 賣出卡階段（持有宿主 Cog 以共用閘門、報價與參數組）。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        self.host = host
        # `日期:使用者:標的` → 上次評估時刻／當日已送出旗標
        self._last_eval: BoundedCache = BoundedCache(max_size=512)
        self._sent: BoundedCache = BoundedCache(max_size=512)
        # `日期:使用者[:標的]` → 當日已記錄完整 traceback（之後只寫單行警告）
        self._error_logged: BoundedCache = BoundedCache(max_size=512)

    def _log_failure(self, key: str, prefix: str, exc: Exception) -> None:
        """同一 key 當日第一次寫完整 traceback，之後只寫單行警告（需在 except 內呼叫）。"""
        if key in self._error_logged:
            logger.warning(f"{prefix} {type(exc).__name__}: {exc}")
            return
        self._error_logged[key] = True
        logger.exception(prefix)

    async def run(self, tick: _Tick) -> None:
        host = self.host
        if not host._in_regular_session(tick):
            return
        if not is_within(tick.now_et, CONFIRMATION_WINDOW_ET):
            return
        user_ids = await host._all_user_ids()
        if not user_ids:
            return
        regime = await host._live_regime(tick)
        if regime.unlock_full_cc is not True:
            return
        inputs = await host._regime_inputs(tick)
        vix = None if inputs is None else inputs.vix
        for user_id in user_ids:
            try:
                await self._run_user(tick, user_id, vix)
            except Exception as exc:
                self._log_failure(
                    f"{tick.date_text}:{user_id}",
                    f"[PushEngineCcSell] 使用者 {user_id} 評估發生例外",
                    exc,
                )

    async def _run_user(self, tick: _Tick, user_id: int, vix: Optional[float]) -> None:
        # 延遲匯入：宿主模組在載入時會匯入本模組
        from cogs.trading import push_engine_dry_run as host_mod

        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        # Tier 2 探針部位不賣 Covered Call
        targets = [
            p
            for p in positions
            if p.channel != push_state.CHANNEL_CH4
            and p.position_tier != PositionTier.TIER2_HTF_PROBE.value
        ]
        if not targets:
            return
        # 今日排定全數出清（破底／時間停損）、仍有逾期未結案出場排程，或今日送過逾期
        # 出場卡的標的不賣 CC（兩張照做會變成裸賣）；讀取失敗本輪略過該使用者
        exit_kinds = (
            push_state.ACTION_BREAKDOWN_EXECUTE,
            push_state.ACTION_CH4_TIME_STOP,
        )

        def _overdue() -> list[push_state.ScheduledAction]:
            found: list[push_state.ScheduledAction] = []
            for kind in exit_kinds:
                found.extend(
                    push_state.get_open_actions_before(MODE, kind, tick.date_text)
                )
            return found

        try:
            actions = await asyncio.to_thread(
                push_state.get_actions_for_date,
                MODE,
                tick.date_text,
                (
                    push_state.ACTION_STATUS_PENDING,
                    push_state.ACTION_STATUS_REMINDED,
                    push_state.ACTION_STATUS_EXECUTED,
                ),
            )
            actions = [*actions, *await asyncio.to_thread(_overdue)]
            late_sent = {
                p.symbol.upper()
                for p in targets
                if await asyncio.to_thread(
                    get_kv_cache_or_raise,
                    host_mod.late_exit_marker_key(user_id, p.symbol, tick.date_text),
                )
            }
        except Exception as exc:
            self._log_failure(
                f"{tick.date_text}:{user_id}:actions",
                f"[PushEngineCcSell] 使用者 {user_id} 排程讀取失敗，略過本輪",
                exc,
            )
            return
        exiting = {
            a.symbol.upper()
            for a in actions
            if a.user_id == user_id and a.action_kind in exit_kinds
        } | late_sent
        targets = [p for p in targets if p.symbol.upper() not in exiting]
        if not targets:
            return
        rows = await asyncio.to_thread(host_mod._read_holdings_strict, user_id)
        quantities: dict[str, float] = {}
        for row in rows:
            qty = _finite(row.get("quantity"))
            if qty is not None:
                quantities[str(row.get("symbol") or "").upper()] = qty
        portfolio = await asyncio.to_thread(host_mod.get_user_portfolio, user_id)
        flags, parse_error = host_mod._cc_flags_from_portfolio(portfolio)
        if parse_error:
            logger.info(
                f"[PushEngineCcSell] 使用者 {user_id} 選擇權登記無法解析，略過 CC 評估"
            )
            return
        stage0_count = sum(
            1 for p in positions if p.channel == push_state.CHANNEL_STAGE0
        )
        rs_leader_count = sum(
            1 for p in positions if p.channel == push_state.CHANNEL_RS_LEADER
        )
        for pos in targets:
            sym = pos.symbol.upper()
            qty = quantities.get(sym)
            if qty is None or qty < _MIN_SHARES:
                continue
            # 旗標 None＝未知、True＝已有 short call：都不出卡（無 call 列才視為沒有）
            if flags.get(sym, False) is not False:
                continue
            try:
                await self._run_symbol(
                    tick, user_id, pos, qty, vix, stage0_count, rs_leader_count
                )
            except Exception as exc:
                self._log_failure(
                    f"{tick.date_text}:{user_id}:{sym}",
                    f"[PushEngineCcSell] 使用者 {user_id} {sym} 評估發生例外",
                    exc,
                )

    async def _load_candidates(
        self, tick: _Tick, sym: str, spot: float
    ) -> Optional[list[CcCandidate]]:
        """DTE 25–35 的候選合約；到期日或期權鏈任一失敗回 None（略過本輪）。"""
        expiries = await market_data_service.get_all_option_expiries(sym)
        if not expiries:
            return None
        candidates: list[CcCandidate] = []
        for text in expiries:
            try:
                expiry = date.fromisoformat(str(text))
            except ValueError:
                continue
            dte = (expiry - tick.trade_date).days
            if not CC_OPEN_DTE_MIN <= dte <= CC_OPEN_DTE_MAX:
                continue
            chain = await market_data_service.get_option_chain(
                sym, expiry.isoformat(), prune_pct=_CHAIN_PRUNE_PCT
            )
            if chain is None:
                return None
            candidates.extend(_chain_candidates(chain.calls, expiry, dte, spot))
        return candidates

    async def _run_symbol(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        qty: float,
        vix: Optional[float],
        stage0_count: int,
        rs_leader_count: int,
    ) -> None:
        host = self.host
        sym = pos.symbol.upper()
        key = f"{tick.date_text}:{user_id}:{sym}"
        if key in self._sent:
            return
        last: Optional[datetime] = self._last_eval.get(key)
        if (
            last is not None
            and tick.grid_et - last < CC_SELL_EVAL_INTERVAL - EVAL_DUE_SLACK
        ):
            return
        self._last_eval[key] = tick.grid_et

        spot = await host._last_price(tick, sym)
        if spot is None:
            return
        # 以現價當牆試算：牆位以外的條件全過才載入 DTE>=5 CallWall
        if not evaluate_cc_sell(
            sym, True, qty, spot, spot, channel=pos.channel
        ).should_act:
            return
        entry_wall = await load_entry_call_wall(sym, spot, tick.trade_date)
        call_wall = entry_wall.call_wall
        if call_wall is None:
            logger.info(f"[PushEngineCcSell] {sym} 不出 CC 賣出卡：{entry_wall.gap}")
            return
        decision = evaluate_cc_sell(
            sym, True, qty, spot, call_wall, channel=pos.channel
        )
        if not decision.should_act:
            return
        try:
            candidates = await self._load_candidates(tick, sym, spot)
        except Exception as exc:
            logger.warning(f"[PushEngineCcSell] 取得 {sym} 期權鏈失敗，略過本輪: {exc}")
            return
        if candidates is None:
            logger.info(f"[PushEngineCcSell] {sym} 期權鏈不可用，略過本輪")
            return
        profile = await host._entry_profile(tick, user_id)
        pick = select_cc_contract(
            candidates,
            today=tick.trade_date,
            spot=spot,
            call_wall=call_wall,
            unlock_full_cc=True,
            shares=qty,
            vix=vix,
            profile=profile,
        )
        contract = pick.contract
        if contract is None:
            logger.info(
                f"[PushEngineCcSell] {sym} 無合格 CC 合約: {'；'.join(pick.reasons)}"
            )
            return
        delta = _finite(contract.delta)
        iv = _finite(contract.iv_pct)
        if delta is None or iv is None:
            return
        contract_line = (
            f"建議賣出 {pick.contracts} 口 {contract.expiry.isoformat()} "
            f"${contract.strike:.2f} Call（Δ {delta:.2f}、IV {iv:.1f}%）"
        )
        decision2 = replace(
            decision, notes=(*decision.notes, *pick.reasons, contract_line)
        )
        counters = await host._daily_counters(tick, user_id)
        hy = await host._hy_oas_state(tick)
        compliance = ComplianceSnapshot(
            is_odd_lot=False,
            active_trades_today=counters.active_trades_today,
            has_long_stopout_today=counters.has_long_stopout_today,
            stage0_count=stage0_count,
            rs_leader_count=rs_leader_count,
            mdd_level=None,
            hy_oas_state=hy,
        )
        guard = await host._guard_profile(tick, user_id) or REGIME_PROFILE_CONSERVATIVE
        try:
            card = build_cc_sell_card(
                decision2,
                generated_at=tick.now_et,
                compliance=compliance,
                spot=spot,
                call_wall=call_wall,
                profile=profile,
                guard_profile=guard,
            )
            card = label_p1_wall_basis(card, entry_wall.basis)
        except CardRefused as exc:
            logger.info(f"[PushEngineCcSell] {sym} CC 賣出卡被拒: {exc}")
            return
        gate = await host._gate_and_record(
            tick,
            user_id,
            SignalRequest("P1", "CC_SELL", sym, pos.channel),
            event_kind=EVENT_CC_SELL,
            reasons=decision2.reasons,
            payload=card.to_dict(),
            channel=pos.channel,
            embed=build_push_p1_embed(card),
            notif_channel="push_engine_p1_entry",
            dedup_key=f"push_live_cc_sell_{user_id}_{sym}_{tick.date_text}",
        )
        if gate.allowed:
            self._sent[key] = True
