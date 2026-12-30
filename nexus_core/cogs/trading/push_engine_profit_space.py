"""推播引擎 v2.2：Tier 1 盤後部分停利建議卡（P2）。

由 `PushEngineDryRunCog` 建立，於盤後驗證節點（`_phase_verify`）的最後呼叫；
只建議、永不下單，不建立任何排程動作。即時私訊經宿主 Cog 的 `_gate_and_record`
（頻道 `push_engine_p2_watch`）。

行為說明：
- 對象：`CH1`／`RS_LEADER`／`CH4` 且生效層級為 Tier 1、非長期持有、本段部位尚未建議過。
- 出場優先：該標的本日 EMA 檢核未完成（含資料缺漏）一律等下一輪；本日已出 8 EMA
  處置卡、其他賣出卡，或本日／次一交易日有清倉排程者不出卡。
- 前提為「登記中的 STOP MARKET（GTC_90）停損已不低於成本 x 1.002」且股數可拆分；
  兩者不成立時不抓任何期權資料。
- 卡片確認送達後才寫入 `partial_profit_notified_date`；未送達於視窗內重試。送出前另查
  前一交易日的去重鍵，避免落庫失敗造成第二張卡。
- 市場資料載入有單一標的與每輪總時限，避免拖延下一輪 tick 的 P0 出場重試。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timezone
from typing import TYPE_CHECKING, Any, Optional

import market_time
from cogs.embed_builders.push_engine_embeds import build_push_schedule_embed
from cogs.trading.push_engine_ch1 import _has_heavy_put_bto
from database import push_engine_state as push_state
from market_analysis.mdd_guard import previous_trading_day
from market_analysis.push_engine.card_payload import build_schedule_card
from market_analysis.push_engine.exits_positions import (
    PRICE_EPS,
    TIER1_EMA8_ACT_ACTION,
    TIER1_EMA21_EXIT_ACTION,
    ExitDecision,
    tier2_cc_lines,
)
from market_analysis.push_engine.partial_profit import (
    SOURCE_LABELS,
    PartialProfitEvaluation,
    PartialProfitKind,
    PressureInputs,
    evaluate_partial_profit,
    partial_profit_card_lines,
    shares_for_position,
)
from market_analysis.push_engine.silence_gate import SignalRequest
from services.bounded_cache import BoundedCache
from services.partial_profit_inputs_service import load_pressure_inputs

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN
# 單一 tick 內本階段可用於載入市場資料的總秒數；用盡後其餘標的視為缺值、下一輪再試
TICK_LOAD_BUDGET_SECONDS: float = 90.0
EVENT_PARTIAL_PROFIT = "PARTIAL_PROFIT"
NODE_PARTIAL_PROFIT = "PARTIAL_PROFIT"
ACTION_PARTIAL_PROFIT = "PARTIAL_PROFIT"
_EXIT_ACTION_KINDS: tuple[str, ...] = (
    push_state.ACTION_BREAKDOWN_EXECUTE,
    push_state.ACTION_CH4_TIME_STOP,
)


def _dedup_key(user_id: int, symbol: str, date_text: str) -> str:
    return f"push_live_partial_profit_{user_id}_{symbol}_{date_text}"


class ProfitSpacePhase:
    """部分停利建議階段（持有宿主 Cog 以共用閘門、報價與送達判定）。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        self.host = host
        # `日期:使用者:標的` → 本日已有結論（已出卡、無觸發或不得出卡）
        self._settled: BoundedCache = BoundedCache(max_size=1024)
        # `(日期, 標的)` → 可沿用的市場資料（有觸發或四項齊全）
        self._inputs: BoundedCache = BoundedCache(max_size=256)
        # `(日期, 標的)` → 本日已嘗試載入次數；少者優先，避免慢標的長期占用預算
        self._attempts: BoundedCache = BoundedCache(max_size=256)
        # 本輪載入預算截止時間（event loop 時鐘）
        self._load_deadline: float = 0.0

    async def run(self, tick: _Tick) -> None:
        # 延遲匯入：宿主模組在載入時會匯入本模組
        from cogs.trading import push_engine_dry_run as host_mod

        host = self.host
        next_date = await asyncio.to_thread(
            host_mod._next_trading_date, tick.trade_date
        )
        if next_date is None:
            return
        prev_date = await asyncio.to_thread(
            previous_trading_day, tick.trade_date, market_time.is_nyse_trading_day
        )
        users = await host._all_user_ids()
        if not users:
            return
        self._load_deadline = (
            asyncio.get_running_loop().time() + TICK_LOAD_BUDGET_SECONDS
        )
        queue: list[tuple[int, push_state.EnginePosition]] = []
        for user_id in users:
            try:
                queue.extend((user_id, p) for p in await self._targets(user_id))
            except Exception:
                logger.exception(
                    f"[PushEngineProfitSpace] 使用者 {user_id} 部分停利檢核失敗"
                )
        queue.sort(
            key=lambda item: self._attempts.get(
                (tick.date_text, item[1].symbol.upper()), 0
            )
        )
        for user_id, pos in queue:
            try:
                await self._run_position(tick, user_id, pos, prev_date, next_date)
            except Exception:
                logger.exception(
                    f"[PushEngineProfitSpace] 使用者 {user_id} {pos.symbol} 部分停利檢核失敗"
                )

    async def _targets(self, user_id: int) -> list[push_state.EnginePosition]:
        from cogs.trading import push_engine_dry_run as host_mod

        positions = await asyncio.to_thread(
            push_state.get_engine_positions, user_id, MODE
        )
        return [
            p
            for p in positions
            if host_mod._ema_exit_action(p) == TIER1_EMA21_EXIT_ACTION
            and not (p.shares is not None and p.shares == 0)
            and p.partial_profit_notified_date is None
        ]

    async def _run_position(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        prev_date: date,
        next_date: date,
    ) -> None:
        from cogs.trading import push_engine_dry_run as host_mod

        host = self.host
        symbol = pos.symbol.upper()
        key = f"{tick.date_text}:{user_id}:{symbol}"
        if key in self._settled:
            return
        dedup_key = _dedup_key(user_id, symbol, tick.date_text)
        # 前一交易日已送達但落庫失敗時補記；前一交易日後才建立的部位屬新生命週期
        sent_dates = [tick.date_text]
        prev_text = prev_date.isoformat()
        if not (pos.opened_trade_date and pos.opened_trade_date > prev_text):
            sent_dates.append(prev_text)
        for sent_date in sent_dates:
            try:
                delivered = await host._was_delivered(
                    _dedup_key(user_id, symbol, sent_date)
                )
            except host_mod._LogUnavailable:
                return
            if delivered:
                await self._mark(user_id, symbol, sent_date, key)
                return

        # 出場檢核未完成（None）就等下一輪；結論為出場／8 EMA 處置則本日不出卡
        check_key = (tick.date_text, user_id, symbol)
        checks = [host._tier1_ema_clear.get(check_key)]
        if pos.channel == push_state.CHANNEL_CH4:
            checks.append(host._ch4_stop_clear.get(check_key))
        if any(c is False for c in checks):
            self._settled[key] = True
            return
        if any(c is None for c in checks):
            return
        if await self._exit_pending(tick, user_id, symbol, next_date):
            return

        rows = await asyncio.to_thread(host_mod._read_holdings_strict, user_id)
        holding: Optional[dict[str, Any]] = next(
            (r for r in rows if str(r.get("symbol") or "").upper() == symbol), None
        )
        if holding is None:
            return
        qty = host_mod._finite(holding.get("quantity"))
        if qty is None or qty <= 0:
            return
        avg_cost = host_mod._finite(holding.get("avg_cost"))
        orders = await asyncio.to_thread(host_mod.get_user_active_orders, user_id)
        stop = host_mod._protective_stop_price(
            orders, symbol, qty, now_utc=tick.now_et.astimezone(timezone.utc)
        )
        if stop is None or shares_for_position(qty, avg_cost, stop) is None:
            return
        buy_and_hold = await host._buy_and_hold_flag(user_id, symbol)
        if buy_and_hold is None:
            return
        if buy_and_hold:
            self._settled[key] = True
            return

        spot = await host._last_price(tick, symbol)
        if spot is None or tick.quote_dates.get(symbol) != tick.trade_date:
            logger.warning(
                f"[PushEngineProfitSpace] {symbol} 缺本交易日收盤報價，稍後重試"
            )
            return
        # 收盤已不高於停損：屬停損處置，不再建議部分停利
        if spot <= stop + PRICE_EPS:
            return

        cache_key = (tick.date_text, symbol)
        inputs: Optional[PressureInputs] = self._inputs.get(cache_key)
        if inputs is None:
            remaining = self._load_deadline - asyncio.get_running_loop().time()
            # 沒分到預算不算嘗試過，下一輪排在前面
            if remaining > 0:
                self._attempts[cache_key] = self._attempts.get(cache_key, 0) + 1
            inputs = await load_pressure_inputs(
                symbol,
                spot,
                tick.trade_date,
                tick.session.session_close_et,
                _has_heavy_put_bto,
                timeout_seconds=remaining,
            )
        evaluation = evaluate_partial_profit(
            qty=qty,
            avg_cost=avg_cost,
            stop_price=stop,
            spot=spot,
            trade_date=tick.trade_date,
            inputs=inputs,
        )
        if evaluation.kind is PartialProfitKind.DATA_GAP:
            await self._record_gap(tick, user_id, symbol, evaluation)
            return
        self._inputs[cache_key] = inputs
        if evaluation.kind is not PartialProfitKind.CARD:
            if evaluation.kind is PartialProfitKind.CLEAN:
                self._settled[key] = True
            return
        await self._send(
            tick, user_id, pos, evaluation, qty, stop, next_date, dedup_key, key
        )

    async def _exit_pending(
        self, tick: _Tick, user_id: int, symbol: str, next_date: date
    ) -> bool:
        """本日／次日清倉排程、本日賣出卡或 8 EMA 處置卡存在（或無法確認）時回傳 True。

        排程讀取失敗直接拋出，由呼叫端下一輪重試。
        """
        from cogs.trading import push_engine_dry_run as host_mod

        host = self.host
        open_statuses = (
            push_state.ACTION_STATUS_PENDING,
            push_state.ACTION_STATUS_REMINDED,
        )
        upcoming = await asyncio.to_thread(
            push_state.get_actions_for_date, MODE, next_date.isoformat(), open_statuses
        )
        # 本日排定的清倉（含已回報成交者）同樣擋下，即使收盤已站回均線
        due_today = await asyncio.to_thread(
            push_state.get_actions_for_date,
            MODE,
            tick.date_text,
            (*open_statuses, push_state.ACTION_STATUS_EXECUTED),
        )
        if any(
            a.user_id == user_id
            and a.symbol.upper() == symbol
            and a.action_kind in _EXIT_ACTION_KINDS
            for a in (*upcoming, *due_today)
        ):
            return True
        rows = await host._log_rows(tick)
        if rows is None:
            return True
        if await host._sell_card_logged(tick, user_id, symbol):
            return True
        return any(
            row.get("event_kind") == host_mod.EVENT_TIER1_EMA8
            and row.get("verdict") == host_mod.VERDICT_WOULD_PUSH
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            and isinstance(row.get("payload"), dict)
            and row["payload"].get("action") == TIER1_EMA8_ACT_ACTION
            for row in rows
        )

    async def _record_gap(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        evaluation: PartialProfitEvaluation,
    ) -> None:
        names = "、".join(SOURCE_LABELS[t.source] for t in evaluation.missing)
        logger.warning(
            f"[PushEngineProfitSpace] {symbol} 部分停利資料缺漏（{names}），稍後重試"
        )
        await self.host._record_data_gap(
            tick,
            NODE_PARTIAL_PROFIT,
            user_id,
            symbol,
            ExitDecision(
                symbol=symbol,
                action=ACTION_PARTIAL_PROFIT,
                priority="NONE",
                should_act=False,
                reasons=(),
                notes=(f"{symbol} 部分停利資料無效／缺漏：{names}",),
            ),
        )

    async def _send(
        self,
        tick: _Tick,
        user_id: int,
        pos: push_state.EnginePosition,
        evaluation: PartialProfitEvaluation,
        qty: float,
        stop: float,
        next_date: date,
        dedup_key: str,
        key: str,
    ) -> None:
        from cogs.trading import push_engine_dry_run as host_mod

        host = self.host
        symbol = pos.symbol.upper()
        cc_flag = await host._live_cc_flag(user_id, symbol)
        if cc_flag is False:
            # 本日已發過賣出 CC 建議、登記尚未更新：改附條件式平倉提醒
            try:
                if await host._was_delivered(
                    f"push_live_cc_sell_{user_id}_{symbol}_{tick.date_text}"
                ):
                    cc_flag = None
            except host_mod._LogUnavailable:
                cc_flag = None
        lines = partial_profit_card_lines(
            evaluation,
            qty=qty,
            stop_price=stop,
            next_date=next_date,
            cc_lines=tier2_cc_lines(cc_flag),
        )
        card_obj = build_schedule_card(
            f"[盤後掃描] Tier 1 部分停利建議｜{symbol}", lines, tick.now_et
        )
        card = card_obj.to_dict()
        card["action"] = ACTION_PARTIAL_PROFIT
        gate = await host._gate_and_record(
            tick,
            user_id,
            SignalRequest(
                priority="P2",
                kind="SCHEDULED_EXECUTION",
                symbol=symbol,
                channel=pos.channel,
            ),
            event_kind=EVENT_PARTIAL_PROFIT,
            reasons=lines,
            payload=card,
            channel=pos.channel,
            embed=build_push_schedule_embed(card_obj),
            notif_channel="push_engine_p2_watch",
            dedup_key=dedup_key,
            on_sent=host._mark_handed_off(dedup_key),
        )
        if not await host._settle_send(
            user_id, dedup_key, gate, "push_engine_p2_watch", "P2"
        ):
            return
        try:
            delivered = await host._was_delivered(dedup_key)
        except host_mod._LogUnavailable:
            return
        if delivered:
            await self._mark(user_id, symbol, tick.date_text, key)
        else:
            # 頻道關閉：不落庫，下一個交易日再評估
            self._settled[key] = True

    async def _mark(self, user_id: int, symbol: str, sent_date: str, key: str) -> None:
        await push_state.mark_partial_profit_notified(user_id, MODE, symbol, sent_date)
        self._settled[key] = True
