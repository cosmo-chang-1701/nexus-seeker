"""推播引擎：核心輪動卡與 BOXX 歸集卡的派發階段。

由宿主 Cog 持有並呼叫；每位使用者的一次決策只會變成一張輪動卡或一張 BOXX
歸集卡。交易時間窗由呼叫端判定後傳入，本模組不定義任何時間常數、不下單。

順序（`asyncio.wait_for` 只包住市場輸入載入與決策，派發以 `asyncio.shield` 保護）：
認領當日紀錄 → 認領單日主動額度 → 記資金指令帳本 → `notify` → 標記已送出。
確定未送達才退回；`notify` 拋例外或標記失敗時保留全部認領（寧可少發、多計）。

半日市（或呼叫端指定的低量假日）不給轉入核心的股數，順延至次一正常交易日；
減碼不順延。順延提醒不認領紀錄與額度。體制 C 個股出清步驟不受單日額度與歸集卡
影響，必要時僅拿掉同卡的非防守指令。

日誌不得含淨值、現金、價格或股數；例外只記類型。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, Optional

from cogs.embed_builders.push_engine_embeds import (
    apply_mode_label,
    build_push_p0_embed,
    build_push_schedule_embed,
)
from database import push_engine_state as push_state
from database.cache import get_kv_cache_or_raise, save_kv_cache
from database.core_rotation_state import (
    CoreRotationRecord,
    claim_core_rotation,
    load_latest_core_rotation,
    mark_core_rotation_sent,
    release_core_rotation,
)
from database.notification_channels import NotificationKey
from market_analysis.push_engine.card_payload import (
    P0CardPayload,
    ScheduleCardPayload,
)
from market_analysis.push_engine.clock import format_utc8, is_half_day
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    SignalRequest,
)
from market_analysis.regime_allocation import (
    BOXX_SYMBOL,
    RotationOrder,
    format_allocation_target,
    format_batch_note,
    resolve_min_trade_usd,
)
from market_analysis.spx_flip_buffer import format_buffer_note
from services.bounded_cache import BoundedCache
from services.core_rotation_service import (
    CoreRotationDecision,
    RotationMarketContext,
    decide_core_rotation,
    load_rotation_market_context,
    parse_plan_json,
)
from services.core_rotation_target_tracker import (
    load_target_changed_since,
    record_funding_instruction,
    record_target_key,
    release_funding_instruction,
)
from services.notification_dispatcher import is_channel_enabled, notify

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN
EVENT_CORE_ROTATION = "CORE_ROTATION"
EVENT_BOXX_SWEEP = "BOXX_SWEEP"
_VERDICT_WOULD_PUSH = "WOULD_PUSH"
_VERDICT_SILENCED = "SILENCED"

# 只限制市場輸入載入與決策；派發不在逾時範圍內
USER_TIMEOUT_SECONDS = 15.0
TOTAL_TIMEOUT_SECONDS = 60.0

_CORE_SYMBOLS = ("SPY", "QQQ")
_SYMBOL_ORDER = (BOXX_SYMBOL, *_CORE_SYMBOLS)
# 前綴刻意不在去重清除白名單內：忽略歸集卡的記憶須跨日保留
_SWEEP_MEMORY_PREFIX = "core_rotation_sweep_"

_FIRST_CARD_LINE = "首次依新配置規則產生，請先核對持股、現金與淨值"
_DEFERRED_LINE = "半日市／低量假日：轉入核心順延至次一正常交易日執行"
_NO_ORDERS_LINE = "今日主動額度已滿或已發歸集卡：本卡不附下單股數"

# DONE：當日此體制桶不再評估；RETRY：下一輪再試；REDECIDE：帳本拒絕，立即重新決策
_Outcome = Literal["DONE", "RETRY", "REDECIDE"]


def _rotation_key(user_id: int, trade_date: date) -> str:
    return f"push_live_core_rotation_{user_id}_{trade_date.isoformat()}"


def _deferral_key(user_id: int, trade_date: date) -> str:
    return f"push_live_core_rotation_defer_{user_id}_{trade_date.isoformat()}"


def _sweep_key(user_id: int, trade_date: date) -> str:
    return f"push_live_boxx_{user_id}_{trade_date.isoformat()}"


def _warn(what: str, user_id: int, error: BaseException) -> None:
    logger.warning(
        "[CoreRotation] %s失敗 (uid=%s): %s", what, user_id, type(error).__name__
    )


def _money(value: float) -> str:
    return f"-${-value:,.2f}" if value < 0 else f"${value:,.2f}"


def _is_defensive(decision: CoreRotationDecision) -> bool:
    """體制 C 且含核心賣單。"""
    return (
        decision.regime == "C"
        and decision.plan is not None
        and any(
            o.side == "SELL" and o.symbol in _CORE_SYMBOLS for o in decision.plan.orders
        )
    )


def _core_conversion(decision: CoreRotationDecision) -> bool:
    """轉入核心類建議：有核心買單且沒有核心賣單。"""
    plan = decision.plan
    if plan is None:
        return False
    sides = {o.side for o in plan.orders if o.symbol in _CORE_SYMBOLS}
    return sides == {"BUY"}


def _without_orders(decision: CoreRotationDecision) -> CoreRotationDecision:
    """拿掉全部股數指令（含紀錄中的指令，之後的卡片才會重新提醒）。"""
    assert decision.plan is not None
    plan_json = decision.plan_json
    if plan_json is not None:
        data = json.loads(plan_json)
        data["orders"] = []
        plan_json = json.dumps(data, allow_nan=False)
    return replace(
        decision,
        plan=replace(decision.plan, orders=(), batch_kind=None),
        plan_json=plan_json,
    )


def _target_line(decision: CoreRotationDecision) -> str:
    target = decision.target
    if target is None:
        return f"體制 {decision.regime}"
    text = format_allocation_target(target.zone, target)
    return f"體制 {decision.regime}｜目標：{text}"


def _card_lines(
    decision: CoreRotationDecision,
    orders: tuple[RotationOrder, ...],
    *,
    is_sweep: bool,
    first: bool,
    buffer_note: Optional[str] = None,
    deferred: bool = False,
    orders_dropped: bool = False,
) -> tuple[str, ...]:
    lines = [] if buffer_note is None else [buffer_note]
    lines.append(_target_line(decision))
    if first:
        lines.append(_FIRST_CARD_LINE)
    if deferred:
        lines.append(_DEFERRED_LINE)
    if orders_dropped:
        lines.append(_NO_ORDERS_LINE)
    regime_c = decision.regime_c
    if regime_c is not None and not is_sweep:
        lines.extend(regime_c.steps)
    account = decision.account
    if not is_sweep and not deferred and account is not None:
        batch = (
            None
            if decision.plan is None
            else format_batch_note(decision.plan, account.nav)
        )
        if batch is not None:
            lines.append(batch)
    for order in sorted(orders, key=lambda o: o.side != "SELL"):
        side = "賣出" if order.side == "SELL" else "買入"
        lines.append(f"{side} {order.symbol} {order.shares:,} 股")
    plan = decision.plan
    if plan is not None:
        for symbol, shares in plan.cc_blocked:
            lines.append(f"{symbol} 有 {shares:,} 股因 CC 鎖定無法賣出，請先平倉 CC")
    gap = decision.collateral_gap_usd
    if gap is None:
        lines.append("擔保金缺口未知")
    elif gap > 0:
        lines.append(f"擔保金缺口 {_money(gap)}")
    if orders:
        if not is_sweep:
            lines.append("整次輪動計 1 筆主動交易")
        lines.append("完成後請先更新持股與現金")
    if decision.regime != "C":
        lines.append("個股不建議賣出")
    lines.extend(decision.hints)
    if account is not None:
        held = "、".join(
            f"{s} {account.quantities[s]:,.10g} 股 @ {_money(account.prices[s])}"
            for s in _SYMBOL_ORDER
        )
        lines.append(f"核對持股與價格：{held}")
        lines.append(
            f"核對帳戶：淨值 {_money(account.nav)}、現金 {_money(account.cash)}、"
            f"Short Put 擔保 {_money(account.short_put_collateral)}"
        )
    if decision.reasons:
        lines.append("原因：" + "；".join(decision.reasons))
    return tuple(lines)


class CoreRotationPhase:
    """核心輪動派發階段（持有宿主 Cog 以共用閘門、紀錄與使用者清單）。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        self.host = host
        self._buffer_note: Optional[str] = None
        self._deferred = False
        # `日期:使用者:體制桶` → 當日已有終局結果
        self._done: BoundedCache = BoundedCache(max_size=512)
        # `日期:使用者` → 已記錄過的資料不足原因
        self._insufficient: BoundedCache = BoundedCache(max_size=256)
        self._orphan_warned: BoundedCache = BoundedCache(max_size=256)
        self._quota_warned: BoundedCache = BoundedCache(max_size=256)
        # `日期:使用者` → 本行程已交給 notify 且可能送達（回 True 或拋例外）
        self._rotation_queued: BoundedCache = BoundedCache(max_size=512)
        self._sweep_queued: BoundedCache = BoundedCache(max_size=512)
        # 持有派發工作的參照，外層取消後仍能跑完
        self._tasks: set[asyncio.Task[_Outcome]] = set()

    async def run(
        self,
        tick: _Tick,
        *,
        in_execution_window: bool,
        in_regular_session: bool,
        is_low_volume_holiday: bool = False,
    ) -> None:
        regime = tick.regime_decision or await self.host._live_regime(tick)
        is_c = regime.regime == "C"
        if not (in_regular_session if is_c else in_execution_window):
            return
        users = await self.host._all_user_ids()
        if not users:
            return
        bucket = "C" if is_c else "AB"
        self._deferred = is_low_volume_holiday or is_half_day(
            tick.session.session_close_et
        )
        # 緩衝用跨面板最小值；不一致時於卡片首行提示
        resolution = None if tick.inputs is None else tick.inputs.buffer
        spx_buffer_pct = regime.spx_buffer_pct
        self._buffer_note = None
        if resolution is not None:
            spx_buffer_pct = resolution.effective_buffer_pct
            self._buffer_note = format_buffer_note(resolution)
        pending = [
            uid for uid in users if f"{tick.date_text}:{uid}:{bucket}" not in self._done
        ]
        if not pending:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TOTAL_TIMEOUT_SECONDS
        try:
            market = await asyncio.wait_for(
                load_rotation_market_context(
                    live_regime=regime.regime,
                    spx_buffer_pct=spx_buffer_pct,
                    now=tick.now_et,
                ),
                timeout=TOTAL_TIMEOUT_SECONDS,
            )
            if isinstance(market, RotationMarketContext) and tick.inputs is not None:
                market = replace(market, vts_ratio=tick.inputs.vts_ratio)
        except Exception as exc:
            logger.warning(
                "[CoreRotation] 市場輸入載入失敗，下一輪重試: %s", type(exc).__name__
            )
            return
        for index, user_id in enumerate(pending):
            # 失去 leader 後不得再為其餘使用者認領或出卡
            if not getattr(self.host.bot, "_is_leader_instance", False):
                return
            if loop.time() >= deadline:
                logger.warning(
                    "[CoreRotation] 整段逾時，未評估的使用者: %s", pending[index:]
                )
                return
            try:
                await self._run_user(
                    tick,
                    user_id,
                    market,
                    bucket=bucket,
                    in_execution_window=in_execution_window,
                    deadline=deadline,
                )
            except Exception as exc:
                _warn("輪動派發", user_id, exc)

    async def drain(self) -> None:
        """等待進行中的派發工作跑完（卸載用）；不取消任何工作。"""
        if self._tasks:
            await asyncio.wait(set(self._tasks))

    # ── 決策 ──────────────────────────────────────────────────────────
    async def _load_decision(
        self, user_id: int, market: RotationMarketContext
    ) -> tuple[CoreRotationDecision, Optional[CoreRotationRecord]]:
        # 讀取失敗往上拋，下一輪重試（不得當成沒有紀錄）
        record = await asyncio.to_thread(load_latest_core_rotation, user_id)
        changed = (
            False
            if record is None
            else await load_target_changed_since(user_id, record.trade_date)
        )
        decision = await decide_core_rotation(
            self.host.bot, user_id, market=market, target_changed_since=changed
        )
        return decision, record

    async def _evaluate(
        self,
        tick: _Tick,
        user_id: int,
        market: RotationMarketContext,
        deadline: float,
    ) -> tuple[CoreRotationDecision, Optional[CoreRotationRecord]]:
        remaining = deadline - asyncio.get_running_loop().time()
        decision, record = await asyncio.wait_for(
            self._load_decision(user_id, market),
            timeout=max(0.0, min(USER_TIMEOUT_SECONDS, remaining)),
        )
        if decision.target_key is not None:
            await record_target_key(user_id, tick.trade_date, decision.target_key)
        return decision, record

    async def _release_orphan(
        self,
        tick: _Tick,
        user_id: int,
        decision: CoreRotationDecision,
        record: CoreRotationRecord,
    ) -> bool:
        """今日仍為 CLAIMED 的紀錄。回傳是否已退回供重發。

        去重鍵存在代表已送達：補標 SENT。本行程可能已送達者不退回。其餘僅在體制 C
        且原卡含賣單時退回重發。去重鍵讀取失敗拋例外（下一輪再查）。
        """
        key = _rotation_key(user_id, tick.trade_date)
        if await asyncio.to_thread(get_kv_cache_or_raise, key):
            await self._mark_sent(tick, user_id)
            return False
        if f"{tick.date_text}:{user_id}" in self._rotation_queued:
            return False
        plan = parse_plan_json(record.plan_json)
        sells = plan is not None and any(side == "SELL" for _, side in plan.orders)
        if decision.regime != "C" or not sells:
            warn_key = f"{tick.date_text}:{user_id}"
            if warn_key not in self._orphan_warned:
                self._orphan_warned[warn_key] = True
                logger.warning(
                    "[CoreRotation] 今日輪動紀錄已認領但未確認送達，不重發 (uid=%s)",
                    user_id,
                )
            return False
        if not await release_funding_instruction(user_id, tick.trade_date, key):
            raise RuntimeError("資金指令撤銷失敗")
        await release_core_rotation(user_id, tick.trade_date)
        return True

    async def _run_user(
        self,
        tick: _Tick,
        user_id: int,
        market: RotationMarketContext,
        *,
        bucket: str,
        in_execution_window: bool,
        deadline: float,
    ) -> None:
        marker = f"{tick.date_text}:{user_id}:{bucket}"
        decision, record = await self._evaluate(tick, user_id, market, deadline)
        if (
            record is not None
            and record.trade_date == tick.trade_date
            and record.status == "CLAIMED"
            and await self._release_orphan(tick, user_id, decision, record)
        ):
            decision, record = await self._evaluate(tick, user_id, market, deadline)

        for attempt in range(2):
            if decision.status == "INSUFFICIENT_DATA":
                log_key = f"{tick.date_text}:{user_id}"
                if self._insufficient.get(log_key) != decision.reasons:
                    self._insufficient[log_key] = decision.reasons
                    logger.info(
                        "[CoreRotation] 資料不足 (uid=%s): %s",
                        user_id,
                        "；".join(decision.reasons),
                    )
                return
            if decision.status in ("READY", "CC_BLOCKED"):
                work = self._dispatch_rotation(tick, user_id, decision)
            elif decision.status == "NO_ACTION" and decision.sweep is not None:
                if not in_execution_window:
                    return
                work = self._dispatch_sweep(tick, user_id, decision, decision.sweep)
            else:
                self._done[marker] = True
                return
            if await self._shielded(marker, work) != "REDECIDE" or attempt:
                return
            decision, record = await self._evaluate(tick, user_id, market, deadline)

    async def _shielded(self, marker: str, work: Any) -> _Outcome:
        async def _run() -> _Outcome:
            outcome: _Outcome = await work
            if outcome == "DONE":
                self._done[marker] = True
            return outcome

        task = asyncio.create_task(_run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(task)

    # ── 派發 ──────────────────────────────────────────────────────────
    def _not_delivered(self) -> _Outcome:
        leader = getattr(self.host.bot, "_is_leader_instance", False)
        return "DONE" if leader else "RETRY"

    async def _release_row(self, tick: _Tick, user_id: int) -> None:
        try:
            await release_core_rotation(user_id, tick.trade_date)
        except Exception as exc:
            _warn("退回輪動紀錄", user_id, exc)

    async def _release_quota(self, tick: _Tick, user_id: int) -> None:
        try:
            await push_state.release_active_trade(user_id, MODE, tick.date_text)
        except Exception as exc:
            _warn("退回主動額度", user_id, exc)
        finally:
            tick.daily.pop(user_id, None)

    async def _release_funding(self, tick: _Tick, user_id: int, card_id: str) -> bool:
        try:
            released = await release_funding_instruction(
                user_id, tick.trade_date, card_id
            )
        except Exception as exc:
            _warn("撤銷資金指令", user_id, exc)
            return False
        if not released:
            logger.warning("[CoreRotation] 資金指令撤銷失敗 (uid=%s)", user_id)
        return released

    async def _release_claims(
        self, tick: _Tick, user_id: int, card_id: str, *, funding: bool, quota: bool
    ) -> bool:
        """退回未送達輪動卡的認領；帳本撤銷失敗時保留紀錄列供下一輪處理。"""
        released = not funding or await self._release_funding(tick, user_id, card_id)
        if quota:
            await self._release_quota(tick, user_id)
        if released:
            await self._release_row(tick, user_id)
        return released

    async def _mark_sent(self, tick: _Tick, user_id: int) -> None:
        try:
            await mark_core_rotation_sent(user_id, tick.trade_date)
        except Exception as exc:
            _warn("標記輪動卡已送出（保留認領）", user_id, exc)

    async def _record_audit(
        self,
        tick: _Tick,
        user_id: int,
        decision: CoreRotationDecision,
        orders: tuple[RotationOrder, ...],
        *,
        event_kind: str,
        verdict: str,
        priority: str,
        reasons: tuple[str, ...],
    ) -> None:
        plan = decision.plan
        await self.host._record(
            tick,
            user_id=user_id,
            event_kind=event_kind,
            verdict=verdict,
            reasons=reasons,
            priority=priority,
            payload={
                "status": decision.status,
                "target_key": decision.target_key,
                "orders": [
                    {"symbol": o.symbol, "side": o.side, "shares": o.shares}
                    for o in orders
                ],
                "cc_blocked": [
                    {"symbol": symbol, "shares": shares}
                    for symbol, shares in (plan.cc_blocked if plan is not None else ())
                ],
            },
        )

    async def _dispatch_rotation(
        self, tick: _Tick, user_id: int, decision: CoreRotationDecision
    ) -> _Outcome:
        host = self.host
        deferred = self._deferred and _core_conversion(decision)
        if deferred:
            decision = _without_orders(decision)
        plan, target_key, regime = decision.plan, decision.target_key, decision.regime
        account = decision.account
        if (
            plan is None
            or target_key is None
            or account is None
            or (regime != "A" and regime != "B" and regime != "C")
        ):
            logger.warning("[CoreRotation] 決策欄位缺漏，不出卡 (uid=%s)", user_id)
            return "RETRY"
        orders = plan.orders
        defensive = _is_defensive(decision)
        stock_step = (
            decision.regime_c is not None and decision.regime_c.stock_exit_usd > 0
        )
        urgent = regime == "C" and (defensive or stock_step or bool(plan.cc_blocked))
        channel: NotificationKey = (
            "push_engine_p0_risk" if urgent else "push_engine_p2_watch"
        )
        if not await is_channel_enabled(user_id, channel):
            return "DONE"
        day_key = f"{tick.date_text}:{user_id}"
        # 當日已發歸集卡者，僅體制 C 的核心賣出（含 CC 受阻）可再出卡；讀取失敗往上拋
        core_sell = regime == "C" and (
            defensive or any(symbol in _CORE_SYMBOLS for symbol, _ in plan.cc_blocked)
        )
        # 個股出清步驟必須送達：歸集卡或額度只能拿掉同卡的非防守指令
        orders_dropped = False
        if not core_sell:
            swept = await asyncio.to_thread(
                get_kv_cache_or_raise, _sweep_key(user_id, tick.trade_date)
            )
            if swept or day_key in self._sweep_queued:
                if not stock_step:
                    return "DONE"
                if orders:
                    decision, orders_dropped = _without_orders(decision), True
                    plan, orders = decision.plan, ()
                    assert plan is not None
        request = (
            SignalRequest("P0", "EXIT", symbol=None)
            if regime == "C"
            else SignalRequest("P2", "SCHEDULED_EXECUTION", symbol=None)
        )
        gate = await host._gate(tick, user_id, request, commit_cooldown=False)
        if not gate.allowed:
            await self._record_audit(
                tick,
                user_id,
                decision,
                orders,
                event_kind=EVENT_CORE_ROTATION,
                verdict=_VERDICT_SILENCED,
                priority=request.priority,
                reasons=(*decision.reasons, *gate.reasons),
            )
            return "DONE"

        # 順延卡沒有指令：不認領當日紀錄，同日的體制 C 減碼卡仍可送出
        if deferred and not stock_step:
            return await self._send_deferral(tick, user_id, decision, channel, request)

        blocked = bool(plan.cc_blocked or plan.short_legs)

        async def _claim(plan_json: Optional[str]) -> bool:
            return await claim_core_rotation(
                user_id,
                tick.trade_date,
                target_key=target_key,
                regime=regime,
                blocked=blocked,
                plan_json=plan_json,
            )

        if not await _claim(decision.plan_json):
            return "DONE"

        card_id = _rotation_key(user_id, tick.trade_date)
        quota = recorded = False
        ready = False
        try:
            if orders:
                try:
                    # 輪動只受單日總上限限制
                    quota = await push_state.claim_active_trade(
                        user_id,
                        MODE,
                        tick.date_text,
                        DAILY_CIRCUIT_BREAKER_MAX_TRADES,
                    )
                except Exception as exc:
                    _warn("認領主動額度", user_id, exc)
                finally:
                    tick.daily.pop(user_id, None)
                if not quota and stock_step and not defensive:
                    decision, orders_dropped = _without_orders(decision), True
                    orders = ()
                    # 紀錄改存不含指令的內容
                    await release_core_rotation(user_id, tick.trade_date)
                    if not await _claim(decision.plan_json):
                        return "DONE"
                elif not quota and not defensive:
                    if day_key not in self._quota_warned:
                        self._quota_warned[day_key] = True
                        logger.warning(
                            "[CoreRotation] 未認領到主動額度，不出卡 (uid=%s)", user_id
                        )
                    return "RETRY"
            # 記帳中途被打斷時帳本可能已寫入，先視為已記
            recorded = True
            recorded = await record_funding_instruction(
                user_id,
                tick.trade_date,
                card_id,
                orders,
                account.ledger_quantities,
                protective=decision.protective_only,
            )
            if not recorded:
                return "REDECIDE"

            lines = _card_lines(
                decision,
                orders,
                is_sweep=False,
                first=decision.previous_trade_date is None,
                buffer_note=self._buffer_note,
                deferred=deferred,
                orders_dropped=orders_dropped,
            )
            footer = format_utc8(tick.now_et)
            embed = (
                build_push_p0_embed(
                    P0CardPayload("核心輪動指令（體制 C 防守）", None, lines, footer)
                )
                if urgent
                else build_push_schedule_embed(
                    ScheduleCardPayload("核心輪動指令", lines, footer)
                )
            )
            apply_mode_label(
                embed, await host._mode_label(tick, user_id, request.priority)
            )
            await self._record_audit(
                tick,
                user_id,
                decision,
                orders,
                event_kind=EVENT_CORE_ROTATION,
                verdict=_VERDICT_WOULD_PUSH,
                priority=request.priority,
                reasons=decision.reasons,
            )
            ready = True
        finally:
            # 尚未交給 notify：全部退回
            if not ready:
                await self._release_claims(
                    tick, user_id, card_id, funding=recorded, quota=quota
                )

        try:
            sent = await notify(
                host.bot, user_id, channel, embed=embed, dedup_key=card_id
            )
        except Exception as exc:
            # DM 可能已入列：保留認領
            self._rotation_queued[day_key] = True
            _warn("輪動卡推播（保留認領）", user_id, exc)
            return "DONE"
        if not sent:
            if not await self._release_claims(
                tick, user_id, card_id, funding=True, quota=quota
            ):
                return "RETRY"
            return self._not_delivered()
        self._rotation_queued[day_key] = True
        await self._mark_sent(tick, user_id)
        return "DONE"

    async def _send_deferral(
        self,
        tick: _Tick,
        user_id: int,
        decision: CoreRotationDecision,
        channel: NotificationKey,
        request: SignalRequest,
    ) -> _Outcome:
        """半日市順延提醒：沒有指令，不認領紀錄與額度，僅以自有去重鍵防重送。"""
        card_id = _deferral_key(user_id, tick.trade_date)
        if await asyncio.to_thread(get_kv_cache_or_raise, card_id):
            return "DONE"
        lines = _card_lines(
            decision,
            (),
            is_sweep=False,
            first=decision.previous_trade_date is None,
            buffer_note=self._buffer_note,
            deferred=True,
        )
        embed = build_push_schedule_embed(
            ScheduleCardPayload("核心輪動指令", lines, format_utc8(tick.now_et))
        )
        apply_mode_label(
            embed, await self.host._mode_label(tick, user_id, request.priority)
        )
        await self._record_audit(
            tick,
            user_id,
            decision,
            (),
            event_kind=EVENT_CORE_ROTATION,
            verdict=_VERDICT_WOULD_PUSH,
            priority=request.priority,
            reasons=decision.reasons,
        )
        try:
            sent = await notify(
                self.host.bot, user_id, channel, embed=embed, dedup_key=card_id
            )
        except Exception as exc:
            _warn("順延提醒推播", user_id, exc)
            return "DONE"
        return "DONE" if sent else self._not_delivered()

    async def _sweep_memory(self, user_id: int) -> Any:
        """上次歸集卡紀錄；無紀錄回 None，毀損回空 dict。讀取失敗拋例外。"""
        try:
            return await asyncio.to_thread(
                get_kv_cache_or_raise, f"{_SWEEP_MEMORY_PREFIX}{user_id}"
            )
        except ValueError:
            return {}

    async def _sweep_ignored(
        self,
        user_id: int,
        decision: CoreRotationDecision,
        sweep: RotationOrder,
        memory: Any,
    ) -> bool:
        """上次歸集卡未被執行，且目標與所需金額都沒有實質改變。"""
        account = decision.account
        if account is None or memory is None:
            return False
        try:
            issued = date.fromisoformat(memory["date"])
            key, held = memory["key"], float(memory["held"])
            shares = int(memory["shares"])
        except (ValueError, TypeError, KeyError):
            logger.warning("[CoreRotation] 歸集紀錄毀損 (uid=%s)", user_id)
            return False
        min_trade = resolve_min_trade_usd(account.nav)
        if (
            min_trade is None
            or key != decision.target_key
            or abs(account.quantities[BOXX_SYMBOL] - held) > 1e-6
            or abs(sweep.shares - shares) * account.prices[BOXX_SYMBOL] >= min_trade
        ):
            return False
        return not await load_target_changed_since(user_id, issued)

    async def _remember_sweep(
        self,
        tick: _Tick,
        user_id: int,
        decision: CoreRotationDecision,
        sweep: RotationOrder,
    ) -> None:
        account = decision.account
        if account is None:
            return
        value = {
            "date": tick.date_text,
            "key": decision.target_key,
            "held": account.quantities[BOXX_SYMBOL],
            "shares": sweep.shares,
        }
        if not await save_kv_cache(f"{_SWEEP_MEMORY_PREFIX}{user_id}", value):
            logger.warning("[CoreRotation] 歸集紀錄寫入失敗 (uid=%s)", user_id)

    async def _dispatch_sweep(
        self,
        tick: _Tick,
        user_id: int,
        decision: CoreRotationDecision,
        sweep: RotationOrder,
    ) -> _Outcome:
        host = self.host
        account = decision.account
        if account is None:
            logger.warning("[CoreRotation] 決策欄位缺漏，不出卡 (uid=%s)", user_id)
            return "RETRY"
        channel: NotificationKey = "push_engine_p2_watch"
        if not await is_channel_enabled(user_id, channel):
            return "DONE"
        card_id = _sweep_key(user_id, tick.trade_date)
        # 已送出者不得再記帳或撤銷（會洗掉已送達卡片的指令）
        if await asyncio.to_thread(get_kv_cache_or_raise, card_id):
            return "DONE"
        memory = await self._sweep_memory(user_id)
        if await self._sweep_ignored(user_id, decision, sweep, memory):
            return "DONE"
        request = SignalRequest("P2", "BOXX_SWEEP", symbol=None)
        gate = await host._gate(tick, user_id, request, commit_cooldown=False)
        orders = (sweep,)
        if not gate.allowed:
            await self._record_audit(
                tick,
                user_id,
                decision,
                orders,
                event_kind=EVENT_BOXX_SWEEP,
                verdict=_VERDICT_SILENCED,
                priority=request.priority,
                reasons=(*decision.reasons, *gate.reasons),
            )
            return "DONE"
        ready = False
        # 記帳中途被打斷時帳本可能已寫入，先視為已記
        recorded = True
        try:
            recorded = await record_funding_instruction(
                user_id, tick.trade_date, card_id, orders, account.ledger_quantities
            )
            if not recorded:
                return "RETRY"
            embed = build_push_schedule_embed(
                ScheduleCardPayload(
                    "BOXX 資金歸集",
                    _card_lines(
                        decision,
                        orders,
                        is_sweep=True,
                        first=decision.previous_trade_date is None and memory is None,
                        buffer_note=self._buffer_note,
                    ),
                    format_utc8(tick.now_et),
                )
            )
            apply_mode_label(
                embed, await host._mode_label(tick, user_id, request.priority)
            )
            await self._record_audit(
                tick,
                user_id,
                decision,
                orders,
                event_kind=EVENT_BOXX_SWEEP,
                verdict=_VERDICT_WOULD_PUSH,
                priority=request.priority,
                reasons=decision.reasons,
            )
            ready = True
        finally:
            if not ready and recorded:
                await self._release_funding(tick, user_id, card_id)

        try:
            sent = await notify(
                host.bot, user_id, channel, embed=embed, dedup_key=card_id
            )
        except Exception as exc:
            _warn("歸集卡推播（保留指令）", user_id, exc)
        else:
            if not sent:
                await self._release_funding(tick, user_id, card_id)
                return self._not_delivered()
        self._sweep_queued[f"{tick.date_text}:{user_id}"] = True
        await self._remember_sweep(tick, user_id, decision, sweep)
        return "DONE"
