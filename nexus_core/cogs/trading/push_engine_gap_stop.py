"""推播引擎 v2.2：盤前跳空洗盤與隔夜停損單稽核（只建議、永不下單、不改動委託紀錄）。

由 `PushEngineDryRunCog` 建立，只掛在既有的 tick 上，不新增任何排程：

- 盤前判定：開盤前 `GAP_DETECT_LEAD` 內的 tick（09:22:30、09:27:30 ET），另要求實際時鐘與
  報價時間同在盤前（啟動補跑的格點時間可能落後於實際時間）。
- 首根 15 分 K 確認：既有 09:55 提醒視窗。
- 隔夜停損稽核：既有 10:00 執行視窗，每位使用者每日一次。
- 收盤後複查：既有盤後驗證節點，只看進行中的洗盤列與當日排定出場的標的。

進行狀態存於 `push_engine_gap_washout`（重啟後延續）；卡片以持久去重鍵確認送達，未送達於
同一視窗內重試。缺資料一律視為「停損未確認」，不放行暫撤、不視為已受保護。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

from cogs.embed_builders.push_engine_embeds import (
    build_push_p0_embed,
    build_push_p2_embed,
)
from database import gap_stop_state as gap_state
from database import push_engine_state as push_state
from database.notification_channels import NotificationKey
from market_analysis.dynamic_rollover.regime_hedge_sizing import MINUS3X_ETF_SYMBOLS
from market_analysis.push_engine.card_payload import P0CardPayload, P2CardPayload
from market_analysis.push_engine.clock import (
    ET_TZ,
    EXECUTION_ET,
    PRE_EXECUTION_REMINDER_ET,
    format_utc8,
    post_close_scan_time,
)
from market_analysis.push_engine.exits_positions import tier2_cc_lines
from market_analysis.push_engine.gap_stop import (
    FirstBodyKind,
    P0_STOP_KINDS,
    GapWashoutKind,
    StopAuditKind,
    StopAuditResult,
    anomaly_kind,
    audit_overnight_stop,
    build_gap_data_missing_notice,
    build_gap_withdraw_notice,
    build_manual_exit_notice,
    build_overnight_audit_alert,
    build_pending_rehang_notice,
    build_unfinished_exit_alert,
    confirm_first_15m_body,
    contract_count,
    detect_gap_washout,
    merge_overnight_audit_alerts,
    rehang_price_floor,
    short_call_contracts,
    stop_anomaly_line,
    stop_sell_symbols,
)
from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS
from market_analysis.push_engine.silence_gate import SignalRequest
from market_analysis.squeeze_entry.timeframes import split_intraday_confirmed
from services.bounded_cache import BoundedCache
from services.push_engine_position_sync import SyncPlan

if TYPE_CHECKING:
    from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick

logger = logging.getLogger(__name__)

MODE = push_state.MODE_DRY_RUN

# 盤前判定是既有 tick 上的條件（非新排程）：開盤前這段時間內的 tick 才判定，
# 即 09:22:30 與 09:27:30 ET（09:17:30 不判定）
GAP_DETECT_LEAD = timedelta(minutes=10)
# 相鄰 tick 間距：距視窗結束不足一個間距的 tick 視為該視窗最後一輪
TICK_SPACING = timedelta(minutes=5)
# 盤前報價最舊可接受時間（5 分 K 起始時間戳）
GAP_QUOTE_MAX_AGE = timedelta(minutes=15)
# 合併稽核卡逐檔內容的字數上限（超出者只列代號）
AUDIT_CARD_MAX_CHARS = 3200
# 稽核卡股數異常摘要的字數上限（超出者只列代號）
AUDIT_SUMMARY_MAX_CHARS = 1600

EVENT_GAP = "GAP_WASHOUT"
EVENT_STOP_AUDIT = "OVERNIGHT_STOP"
# 10:00 稽核節點的完成狀態；只有 `_AUDITED` 代表實際稽核過
_AUDITED = "AUDITED"
_UNREADABLE = "UNREADABLE"
_P0_CHANNEL: NotificationKey = "push_engine_p0_risk"
_P2_CHANNEL: NotificationKey = "push_engine_p2_watch"
# 盤前暫撤判定排除的標的
_NO_WITHDRAW_SYMBOLS: frozenset[str] = MINUS3X_ETF_SYMBOLS | frozenset({"BOXX"})
# 代表「今日就要出清」的排程動作
_EXIT_ACTION_KINDS: tuple[str, ...] = (
    push_state.ACTION_BREAKDOWN_EXECUTE,
    push_state.ACTION_CH4_TIME_STOP,
    push_state.ACTION_MINUS3X_LIQUIDATE,
)
_UNREADABLE_LINES: tuple[str, ...] = (
    "無法讀取停損單，請人工確認",
    "請逐一核對每檔持股皆有單一張正確股數的 STOP MARKET (GTC_90)；"
    "若有賣出中的 Covered Call，須扣除備兌股數",
)


@dataclass(frozen=True)
class _Audited:
    """單一標的的稽核結果與呈現所需資訊。"""

    symbol: str
    result: StopAuditResult
    shares: float
    price_floor: Optional[float]
    washout: Optional[gap_state.GapWashout]
    # 當日已記錄停損觸價且未重新掛單
    stopped_out: bool = False


def freeze_washout_protection(
    plan: SyncPlan,
    positions: Sequence[push_state.EnginePosition],
    ch4_meta_by_symbol: Mapping[str, push_state.Ch4Meta],
    symbols: frozenset[str],
) -> SyncPlan:
    """洗盤追蹤中的標的，保護狀態不得因使用者暫撤委託單而倒退。

    持倉與通道 4 meta 的 `stop_price` 只可上調、不可下調或清空；`breakeven_locked`
    為真者維持為真。股數、成本等其他欄位照常同步。
    """
    previous = {p.symbol.upper(): p for p in positions}
    upserts: list[push_state.EnginePosition] = []
    for position in plan.upserts:
        symbol = position.symbol.upper()
        old = previous.get(symbol)
        if (
            symbol in symbols
            and old is not None
            and old.stop_price is not None
            and (position.stop_price is None or position.stop_price < old.stop_price)
        ):
            position = replace(position, stop_price=old.stop_price)
        if position != old:
            upserts.append(position)
    metas: list[push_state.Ch4Meta] = []
    for meta in plan.new_ch4_meta:
        symbol = meta.symbol.upper()
        old_meta = ch4_meta_by_symbol.get(symbol)
        if symbol in symbols and old_meta is not None:
            stops = [p for p in (meta.stop_price, old_meta.stop_price) if p is not None]
            meta = replace(
                meta,
                stop_price=max(stops) if stops else None,
                breakeven_locked=meta.breakeven_locked or old_meta.breakeven_locked,
            )
        if meta != old_meta:
            metas.append(meta)
    return replace(plan, upserts=tuple(upserts), new_ch4_meta=tuple(metas))


def _universe(
    held: Mapping[str, float],
    washouts: Mapping[str, gap_state.GapWashout],
    orders: Sequence[Mapping[str, Any]],
) -> set[str]:
    """隔夜稽核對象：持股、有停損賣單的標的與未結案追蹤列，扣除排除清單。"""
    held_symbols = {s for s, quantity in held.items() if not quantity <= 0}
    return (
        held_symbols | stop_sell_symbols(orders) | set(washouts)
    ) - SLOT_EXCLUDED_SYMBOLS


def _finite(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _live_stop_trigger(
    orders: Sequence[Mapping[str, Any]], symbol: str, now_utc: datetime
) -> Optional[float]:
    """仍有效的 GTC_90 賣出 STOP MARKET 中最高的觸發價。"""
    from cogs.trading.push_engine_dry_run import _gtc90_still_live

    best: Optional[float] = None
    for order in orders:
        stop = _finite(order.get("stop_price"))
        if (
            str(order.get("symbol") or "").upper() == symbol
            and str(order.get("side") or "").upper() == "SELL"
            and str(order.get("order_type") or "").upper() == "STOP"
            and str(order.get("validity") or "").upper() == "GTC_90"
            and _gtc90_still_live(order.get("created_at"), now_utc)
            and stop is not None
            and stop > 0
            and (best is None or stop > best)
        ):
            best = stop
    return best


def _placed_since(
    orders: Sequence[Mapping[str, Any]], symbol: str, since_utc: datetime
) -> bool:
    """是否有該標的、建立時間不早於 `since_utc` 的 STOP 委託（視為重新掛回）。"""
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol:
            continue
        if str(order.get("order_type") or "").upper() != "STOP":
            continue
        try:
            created = datetime.strptime(
                str(order.get("created_at")), "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            continue
        if created.replace(tzinfo=timezone.utc) >= since_utc:
            return True
    return False


class GapStopPhase:
    """跳空洗盤與隔夜停損稽核階段（持有宿主 Cog 以共用閘門與送達判定）。"""

    def __init__(self, host: PushEngineDryRunCog) -> None:
        self.host = host
        # 已結案的去重鍵（已入列、頻道關閉或被靜默）
        self._settled: BoundedCache = BoundedCache(max_size=1024)
        # `節點:日期:使用者` → 本日該節點已完成
        self._done: BoundedCache = BoundedCache(max_size=512)

    def _real_now(self) -> datetime:
        """實際時鐘（`tick.now_et` 在啟動補跑時可能是較早的格點時間）。"""
        return datetime.now(ET_TZ)

    # ── 入口 ─────────────────────────────────────────────────────────
    async def run(self, tick: _Tick) -> None:
        from cogs.trading import push_engine_dry_run as host_mod

        session_open = datetime.combine(
            tick.trade_date, tick.session.session_open_et, tzinfo=ET_TZ
        )
        pre_open = session_open - GAP_DETECT_LEAD <= tick.now_et < session_open
        confirm_start = datetime.combine(
            tick.trade_date, PRE_EXECUTION_REMINDER_ET, tzinfo=ET_TZ
        )
        confirm_end = confirm_start + host_mod.REMINDER_WINDOW_END
        confirming = confirm_start <= tick.now_et < confirm_end
        audit_start = datetime.combine(tick.trade_date, EXECUTION_ET, tzinfo=ET_TZ)
        audit_end = audit_start + host_mod.EXECUTION_WINDOW_END
        auditing = audit_start <= tick.now_et < audit_end
        if not (pre_open or confirming or auditing):
            return
        users = await self.host._all_user_ids()
        if users is None:
            return
        for user_id in users:
            if pre_open:
                try:
                    await self._detect_user(tick, user_id, session_open)
                except Exception:
                    logger.exception(f"[GapStop] 使用者 {user_id} 盤前跳空判定失敗")
            if confirming:
                try:
                    await self._confirm_user(
                        tick, user_id, tick.now_et + TICK_SPACING >= confirm_end
                    )
                except Exception:
                    logger.exception(f"[GapStop] 使用者 {user_id} 首根 K 確認失敗")
            if auditing:
                try:
                    await self._audit_user(
                        tick,
                        user_id,
                        tick.now_et + TICK_SPACING >= audit_end,
                        confirm_end,
                    )
                except Exception:
                    logger.exception(f"[GapStop] 使用者 {user_id} 隔夜停損稽核失敗")

    async def run_verify(self, tick: _Tick) -> None:
        """收盤後複查：呼叫端保證位於盤後驗證視窗內。"""
        from cogs.trading import push_engine_dry_run as host_mod

        users = await self.host._all_user_ids()
        if users is None:
            return
        end = (
            datetime.combine(
                tick.trade_date,
                post_close_scan_time(tick.session.session_close_et),
                tzinfo=ET_TZ,
            )
            + host_mod.VERIFY_WINDOW
        )
        for user_id in users:
            try:
                await self._verify_user(
                    tick, user_id, tick.now_et + TICK_SPACING >= end
                )
            except Exception:
                logger.exception(f"[GapStop] 使用者 {user_id} 收盤後停損複查失敗")

    # ── 共用讀取 ─────────────────────────────────────────────────────
    async def _washouts(self, user_id: int) -> dict[str, gap_state.GapWashout]:
        rows = await asyncio.to_thread(gap_state.get_open_washouts, user_id, MODE)
        return {row.symbol: row for row in rows}

    async def _exit_symbols(self, tick: _Tick, user_id: int) -> Optional[set[str]]:
        """當日排定出清的標的；讀取失敗回 None（不得當作沒有排定出清）。"""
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
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取當日排程動作失敗: {exc}")
            return None
        return {
            action.symbol.upper()
            for action in actions
            if action.user_id == user_id and action.action_kind in _EXIT_ACTION_KINDS
        }

    async def _holdings(self, user_id: int) -> dict[str, float]:
        """標的 → 股數（未知為 NaN）；讀取失敗拋出。"""
        from cogs.trading import push_engine_dry_run as host_mod

        rows = await asyncio.to_thread(host_mod._read_holdings_strict, user_id)
        return {
            str(row.get("symbol") or "").upper(): host_mod._quantity(row)
            for row in rows
            if row.get("symbol")
        }

    async def _orders(self, user_id: int) -> list[dict[str, Any]]:
        from cogs.trading import push_engine_dry_run as host_mod

        orders = await asyncio.to_thread(host_mod.get_all_active_orders)
        return [o for o in orders if str(o.get("user_id")) == str(user_id)]

    async def _engine_stops(self, user_id: int) -> dict[str, Optional[float]]:
        try:
            positions = await asyncio.to_thread(
                push_state.get_engine_positions, user_id, MODE
            )
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 引擎持倉失敗: {exc}")
            return {}
        return {p.symbol.upper(): p.stop_price for p in positions}

    async def _stopped_out(self, tick: _Tick, user_id: int, symbol: str) -> bool:
        """今日是否已記錄該標的的停損觸價。"""
        from cogs.trading import push_engine_dry_run as host_mod

        if self.host._stopout_seen.get(f"{tick.date_text}:{user_id}:{symbol}"):
            return True
        rows = await self.host._log_rows(tick)
        if any(
            row.get("event_kind") == host_mod.EVENT_STATE
            and row.get("user_id") == user_id
            and row.get("symbol") == symbol
            for row in rows or []
        ):
            return True
        return await self.host._stopout_card_already_sent(
            user_id, symbol, tick.date_text
        )

    async def _unreplaced_stopout(
        self,
        tick: _Tick,
        user_id: int,
        symbol: str,
        orders: Sequence[Mapping[str, Any]],
    ) -> bool:
        """今日已觸價且開盤後沒有重新登記 STOP 委託。"""
        open_utc = datetime.combine(
            tick.trade_date, tick.session.session_open_et, tzinfo=ET_TZ
        ).astimezone(timezone.utc)
        return await self._stopped_out(tick, user_id, symbol) and not _placed_since(
            orders, symbol, open_utc
        )

    # ── 送出與送達確認 ───────────────────────────────────────────────
    async def _is_settled(self, key: str) -> Optional[bool]:
        """是否已送過；None 代表去重鍵不可讀（本輪不出卡）。"""
        from cogs.trading import push_engine_dry_run as host_mod

        if self._settled.get(key):
            return True
        try:
            delivered = await self.host._was_delivered(key)
        except host_mod._LogUnavailable:
            return None
        if delivered:
            self._settled[key] = True
        return delivered

    async def _send(
        self,
        tick: _Tick,
        user_id: int,
        key: str,
        *,
        priority: str,
        title: str,
        lines: Sequence[str],
        event_kind: str,
        red_line: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> bool:
        """送出一張卡；回傳 True 代表結案，False 代表視窗內須重試。"""
        settled = await self._is_settled(key)
        if settled is None:
            return False
        if settled:
            return True
        footer = format_utc8(tick.now_et)
        if priority == "P0":
            card = P0CardPayload(
                title=f"[P0 緊急風控] {title}",
                red_line=red_line,
                lines=tuple(lines),
                footer=footer,
            )
            embed = build_push_p0_embed(card)
            payload = card.to_dict()
            request = SignalRequest(priority="P0", kind="EXIT", symbol=symbol)
            channel = _P0_CHANNEL
        else:
            watch = P2CardPayload(
                title=f"[P2 風控提醒] {title}", lines=tuple(lines), footer=footer
            )
            embed = build_push_p2_embed(watch)
            payload = watch.to_dict()
            request = SignalRequest(
                priority="P2", kind="SCHEDULED_EXECUTION", symbol=symbol
            )
            channel = _P2_CHANNEL
        gate = await self.host._gate_and_record(
            tick,
            user_id,
            request,
            event_kind=event_kind,
            reasons=(title,),
            payload=payload,
            embed=embed,
            notif_channel=channel,
            dedup_key=key,
            on_sent=self.host._mark_handed_off(key),
        )
        if not await self.host._settle_send(user_id, key, gate, channel, priority):
            return False
        self._settled[key] = True
        return True

    # ── 盤前判定 ─────────────────────────────────────────────────────
    async def _premarket_price(
        self, tick: _Tick, symbol: str, session_open: datetime
    ) -> Optional[float]:
        """當日盤前且夠新的報價；否則 None。"""
        from cogs.trading import push_engine_dry_run as host_mod

        try:
            quote = await host_mod.get_quote(symbol, include_extended=True)
            price = _finite(quote.get("c"))
            stamp = _finite(quote.get("t"))
            if price is None or price <= 0 or stamp is None or stamp <= 0:
                return None
            quoted = datetime.fromtimestamp(stamp, tz=ET_TZ)
        except Exception as exc:
            logger.warning(f"[GapStop] 取得 {symbol} 盤前報價失敗: {exc}")
            return None
        if (
            quoted.date() != tick.trade_date
            or quoted >= session_open
            or self._real_now() - quoted > GAP_QUOTE_MAX_AGE
        ):
            return None
        return price

    def _still_pre_open(self, session_open: datetime) -> bool:
        return session_open - GAP_DETECT_LEAD <= self._real_now() < session_open

    async def _detect_user(
        self, tick: _Tick, user_id: int, session_open: datetime
    ) -> None:
        if not self._still_pre_open(session_open):
            return
        last_tick = tick.now_et + TICK_SPACING >= session_open
        missing_key = f"push_live_gap_data_{user_id}_{tick.date_text}"
        now_utc = tick.now_et.astimezone(timezone.utc)
        try:
            held = await self._holdings(user_id)
            orders = await self._orders(user_id)
            washouts = await self._washouts(user_id)
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 持股／委託失敗: {exc}")
            if last_tick:
                await self._send_data_missing(
                    tick, user_id, missing_key, "持股與停損單"
                )
            return
        candidates: list[tuple[str, float, float]] = []
        for symbol, quantity in sorted(held.items()):
            if symbol in _NO_WITHDRAW_SYMBOLS or quantity <= 0:
                continue
            stop = _live_stop_trigger(orders, symbol, now_utc)
            if stop is not None:
                candidates.append((symbol, quantity, stop))
        if not candidates:
            return
        exit_symbols = await self._exit_symbols(tick, user_id)
        if exit_symbols is None:
            # 無法排除今日出清中的標的：不給暫撤指引
            if last_tick:
                await self._send_data_missing(
                    tick,
                    user_id,
                    missing_key,
                    "、".join(symbol for symbol, _, _ in candidates),
                )
            return
        missing: list[str] = []
        for symbol, quantity, trigger in candidates:
            if symbol in exit_symbols:
                continue
            try:
                key = f"push_live_gap_washout_{user_id}_{symbol}_{tick.date_text}"
                if await self._is_settled(key) is not False:
                    continue
                price = await self._premarket_price(tick, symbol, session_open)
                kind = detect_gap_washout(price, trigger)
                if math.isnan(quantity) or kind is GapWashoutKind.DATA_MISSING:
                    missing.append(symbol)
                    continue
                if kind is not GapWashoutKind.WITHDRAW_ALLOWED or price is None:
                    continue
                previous = washouts.get(symbol)
                if previous is not None:
                    # 未結案的前次觸發價較高時沿用，不下調停損
                    trigger = max(trigger, previous.trigger_price)
                if not self._still_pre_open(session_open):
                    return
                await gap_state.save_detected(
                    user_id, MODE, symbol, tick.date_text, trigger, price
                )
                await self._send(
                    tick,
                    user_id,
                    key,
                    priority="P0",
                    title=f"{symbol}｜盤前跳空洗盤：可暫撤停損",
                    lines=build_gap_withdraw_notice(symbol, price, trigger),
                    event_kind=EVENT_GAP,
                    symbol=symbol,
                )
            except Exception:
                logger.exception(f"[GapStop] 使用者 {user_id} {symbol} 盤前判定失敗")
        if missing and last_tick:
            await self._send_data_missing(
                tick, user_id, missing_key, "、".join(missing)
            )

    async def _send_data_missing(
        self, tick: _Tick, user_id: int, key: str, subject: str
    ) -> None:
        await self._send(
            tick,
            user_id,
            key,
            priority="P2",
            title="盤前跳空判定資料缺失：保留原停損",
            lines=build_gap_data_missing_notice(subject),
            event_kind=EVENT_GAP,
        )

    # ── 首根 15 分 K 確認 ────────────────────────────────────────────
    async def _first_bar_close(self, tick: _Tick, symbol: str) -> Optional[float]:
        """今日首根 15 分 K（已定案）的收盤價；缺值回 None。"""
        from cogs.trading import push_engine_dry_run as host_mod

        try:
            df = await host_mod.market_data_service.get_history_df(
                symbol, period="5d", interval="15m"
            )
            if df is None or df.empty or "Close" not in df.columns:
                return None
            if df.index.tz is not None:
                df = df.copy()
                df.index = df.index.tz_convert(ET_TZ).tz_localize(None)
            confirmed, _ = split_intraday_confirmed(
                df, 15, tick.now_et.replace(tzinfo=None)
            )
            start = datetime.combine(tick.trade_date, tick.session.session_open_et)
            closes = confirmed.loc[confirmed.index == start, "Close"]
            if closes.empty:
                return None
            value = float(closes.iloc[-1])
        except Exception as exc:
            logger.warning(f"[GapStop] 取得 {symbol} 首根 15 分 K 失敗: {exc}")
            return None
        return value if math.isfinite(value) and value > 0 else None

    async def _confirm_user(self, tick: _Tick, user_id: int, last_tick: bool) -> None:
        washouts = await self._washouts(user_id)
        today = [w for w in washouts.values() if w.trade_date == tick.date_text]
        if not today:
            return
        exit_symbols = await self._exit_symbols(tick, user_id)
        if exit_symbols is None and not last_tick:
            return
        held: Optional[dict[str, float]] = None
        orders: list[dict[str, Any]] = []
        try:
            held = await self._holdings(user_id)
            orders = await self._orders(user_id)
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 持股／委託失敗: {exc}")
        engine_stops = await self._engine_stops(user_id)
        for washout in today:
            symbol = washout.symbol
            if exit_symbols is not None and symbol in exit_symbols:
                continue
            try:
                await self._confirm_symbol(
                    tick,
                    user_id,
                    washout,
                    held,
                    orders,
                    engine_stops,
                    last_tick,
                    exit_symbols is None,
                )
            except Exception:
                logger.exception(f"[GapStop] 使用者 {user_id} {symbol} 首根 K 確認失敗")

    async def _confirm_symbol(
        self,
        tick: _Tick,
        user_id: int,
        washout: gap_state.GapWashout,
        held: Optional[dict[str, float]],
        orders: Sequence[Mapping[str, Any]],
        engine_stops: Mapping[str, Optional[float]],
        last_tick: bool,
        exit_unknown: bool,
    ) -> None:
        symbol = washout.symbol
        key = f"push_live_gap_confirm_{user_id}_{symbol}_{tick.date_text}"
        if await self._is_settled(key) is not False:
            return
        quantity = None if held is None else held.get(symbol, 0.0)
        if quantity is not None and quantity <= 0:
            return
        # 出清清單讀不到時不判定手動出場／重掛，比照缺資料推保守警示
        close = None if exit_unknown else await self._first_bar_close(tick, symbol)
        trigger = washout.trigger_price
        verdict = confirm_first_15m_body(close, trigger)
        if verdict is FirstBodyKind.DATA_MISSING or close is None:
            if last_tick:
                await self._send(
                    tick,
                    user_id,
                    key,
                    priority="P0",
                    title=f"{symbol}｜首根 15 分 K 缺資料：請人工確認停損",
                    lines=build_gap_data_missing_notice(symbol),
                    event_kind=EVENT_GAP,
                    symbol=symbol,
                )
            return
        floor = rehang_price_floor(trigger, engine_stops.get(symbol))
        cc_flag = await self.host._live_cc_flag(user_id, symbol)
        if verdict is FirstBodyKind.EXIT_MANUAL:
            if await self._stopped_out(tick, user_id, symbol):
                return
            await gap_state.set_washout_state(
                user_id, MODE, symbol, gap_state.STATE_EXIT_ADVISED
            )
            # 備兌提醒置於卡片首行（紅字）
            cc_lines = tier2_cc_lines(cc_flag)
            lines = build_manual_exit_notice(symbol, close, trigger, cc_flag, floor)
            await self._send(
                tick,
                user_id,
                key,
                priority="P0",
                title=f"{symbol}｜首根 15 分 K 實體跌破：手動出場",
                red_line=cc_lines[0] if cc_lines else None,
                lines=tuple(line for line in lines if line not in cc_lines),
                event_kind=EVENT_GAP,
                symbol=symbol,
            )
            return
        await gap_state.set_washout_state(
            user_id, MODE, symbol, gap_state.STATE_PENDING_REHANG
        )
        contracts = await self._contracts(tick, user_id)
        result = audit_overnight_stop(
            symbol,
            quantity,
            contract_count(contracts, symbol),
            orders,
            tick.now_et.astimezone(timezone.utc),
        )
        stopped_out = await self._unreplaced_stopout(tick, user_id, symbol, orders)
        await self._send(
            tick,
            user_id,
            key,
            priority="P2",
            title=(
                f"{symbol}｜首根 15 分 K 守住但今日已觸價：請先確認成交"
                if stopped_out
                else f"{symbol}｜首根 15 分 K 守住：待重掛停損"
            ),
            lines=build_pending_rehang_notice(
                symbol,
                close,
                trigger,
                result.required_shares,
                floor,
                result.unprotected_fraction,
                stopped_out,
            ),
            event_kind=EVENT_GAP,
            symbol=symbol,
        )

    # ── 稽核 ─────────────────────────────────────────────────────────
    async def _contracts(self, tick: _Tick, user_id: int) -> Optional[dict[str, float]]:
        from cogs.trading import push_engine_dry_run as host_mod

        try:
            rows = await asyncio.to_thread(host_mod.get_user_portfolio, user_id)
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 期權部位失敗: {exc}")
            return None
        return short_call_contracts(rows, tick.trade_date)

    async def _audit_symbols(
        self,
        tick: _Tick,
        user_id: int,
        symbols: set[str],
        held: Mapping[str, float],
        orders: Sequence[Mapping[str, Any]],
        washouts: Mapping[str, gap_state.GapWashout],
        contracts: Optional[Mapping[str, float]],
    ) -> list[_Audited]:
        """逐標的稽核；洗盤追蹤中的標的排在前面。"""
        engine_stops = await self._engine_stops(user_id)
        now_utc = tick.now_et.astimezone(timezone.utc)
        audited: list[_Audited] = []
        for symbol in sorted(symbols, key=lambda s: (s not in washouts, s)):
            washout = washouts.get(symbol)
            shares = held.get(symbol, 0.0)
            floor = rehang_price_floor(
                None if washout is None else washout.trigger_price,
                engine_stops.get(symbol),
            )
            result = audit_overnight_stop(
                symbol,
                shares,
                contract_count(contracts, symbol),
                orders,
                now_utc,
                # 下限只對洗盤追蹤中的標的生效，其餘僅供卡片顯示
                price_floor=floor if washout is not None else None,
            )
            stopped_out = (
                result.kind is not StopAuditKind.NOT_REQUIRED
                # 已無持股者只需撤單，不給掛回指引
                and not shares <= 0
                and await self._unreplaced_stopout(tick, user_id, symbol, orders)
            )
            audited.append(
                _Audited(symbol, result, shares, floor, washout, stopped_out)
            )
        return audited

    async def _resolve(
        self,
        tick: _Tick,
        user_id: int,
        audited: Sequence[_Audited],
        confirm_end: Optional[datetime],
    ) -> None:
        """受保護或已無持股的洗盤列結案。"""
        for item in audited:
            washout = item.washout
            if washout is None:
                continue
            protected = (
                item.result.kind is StopAuditKind.PROTECTED and not item.stopped_out
            )
            if not (protected or item.shares <= 0):
                continue
            if (
                confirm_end is not None
                and tick.now_et < confirm_end
                and washout.trade_date == tick.date_text
                and not item.shares <= 0
                and not self._settled.get(
                    f"push_live_gap_confirm_{user_id}_{item.symbol}_{tick.date_text}"
                )
            ):
                continue  # 首根 K 確認卡尚未結案：確認視窗結束前不結案
            await gap_state.set_washout_state(
                user_id, MODE, item.symbol, gap_state.STATE_RESOLVED
            )

    async def _retire_excluded_washouts(
        self,
        tick: _Tick,
        user_id: int,
        washouts: Mapping[str, gap_state.GapWashout],
    ) -> None:
        """排除清單標的不稽核：前日遺留的追蹤列直接結案。"""
        for symbol, washout in washouts.items():
            if symbol not in SLOT_EXCLUDED_SYMBOLS:
                continue
            if washout.trade_date == tick.date_text:
                continue
            try:
                await gap_state.set_washout_state(
                    user_id, MODE, symbol, gap_state.STATE_RESOLVED
                )
            except Exception:
                logger.exception(f"[GapStop] 使用者 {user_id} {symbol} 追蹤列結案失敗")

    @staticmethod
    def _summary_lines(
        items: Sequence[_Audited], long_term: set[str]
    ) -> tuple[str, ...]:
        """股數異常摘要（置於稽核卡最前）；排除清單標的不列。

        超出 `AUDIT_SUMMARY_MAX_CHARS` 的標的只列代號。
        """
        lines: list[str] = []
        overflow: list[str] = []
        used = 0
        for item in items:
            result = item.result
            kind = anomaly_kind(result)
            if (
                kind is None
                or item.symbol in SLOT_EXCLUDED_SYMBOLS
                or result.held_shares is None
                or result.required_shares is None
            ):
                continue
            line = stop_anomaly_line(
                item.symbol,
                kind,
                result.held_shares,
                result.required_shares,
                result.ordered_shares,
                covered_shares=result.covered_shares,
                order_count=result.order_count,
                long_term=item.washout is None and item.symbol in long_term,
            )
            if item.stopped_out:
                line += "（今日已記錄停損觸價，請先確認成交）"
            if overflow or used + len(line) + 3 > AUDIT_SUMMARY_MAX_CHARS:
                overflow.append(item.symbol)
                continue
            lines.append(line)
            used += len(line) + 3
        if overflow:
            lines.append(f"另有 {len(overflow)} 檔停損異常：{'、'.join(overflow)}")
        return tuple(lines)

    @staticmethod
    def _alert_lines(
        items: Sequence[_Audited],
        deadline: Optional[str] = None,
        max_chars: int = AUDIT_CARD_MAX_CHARS,
    ) -> tuple[str, ...]:
        alerts: list[tuple[str, Sequence[str]]] = []
        for item in items:
            # 排除清單標的出清後的殘單不另出卡；收盤後複查的 −3x 除外（須撤單）
            if item.symbol in SLOT_EXCLUDED_SYMBOLS and item.shares <= 0:
                if deadline is None or item.symbol not in MINUS3X_ETF_SYMBOLS:
                    continue
            if deadline is None:
                alert = build_overnight_audit_alert(
                    item.symbol,
                    item.result,
                    item.price_floor,
                    stopped_out=item.stopped_out,
                )
            else:
                alert = build_overnight_audit_alert(
                    item.symbol,
                    item.result,
                    item.price_floor,
                    deadline,
                    item.stopped_out,
                )
            if not alert:
                continue
            # `deadline` 只在收盤後複查傳入：−3x 仍持有（含股數不明）時先完成出清；
            # 已無持股的殘單維持撤單指示
            if (
                deadline is not None
                and item.symbol in MINUS3X_ETF_SYMBOLS
                and not item.shares <= 0
            ):
                alert = build_unfinished_exit_alert(item.symbol)
            if item.washout is not None:
                alert = (f"{alert[0]}（跳空洗盤追蹤中）", *alert[1:])
            alerts.append((item.symbol, alert))
        return merge_overnight_audit_alerts(alerts, max_chars)

    def _card_lines(
        self,
        items: Sequence[_Audited],
        long_term: set[str],
        deadline: Optional[str],
    ) -> tuple[str, ...]:
        summary = self._summary_lines(items, long_term)
        budget = AUDIT_CARD_MAX_CHARS - sum(len(line) + 3 for line in summary)
        return summary + self._alert_lines(items, deadline, budget)

    async def _audit_user(
        self,
        tick: _Tick,
        user_id: int,
        last_tick: bool,
        confirm_end: datetime,
    ) -> None:
        done_key = f"AUDIT:{tick.date_text}:{user_id}"
        if self._done.get(done_key):
            return
        try:
            washouts = await self._washouts(user_id)
            held = await self._holdings(user_id)
            orders = await self._orders(user_id)
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 停損稽核資料失敗: {exc}")
            # 獨立去重鍵：讀取失敗卡不算稽核過，收盤後仍會完整稽核
            key = f"push_live_overnight_stop_unreadable_{user_id}_{tick.date_text}"
            if last_tick and await self._send_unreadable(tick, user_id, key):
                self._done[done_key] = _UNREADABLE
            return
        await self._retire_excluded_washouts(tick, user_id, washouts)
        # 出清清單讀不到時不排除任何標的
        symbols = _universe(held, washouts, orders) - (
            await self._exit_symbols(tick, user_id) or set()
        )
        if not symbols:
            self._done[done_key] = _AUDITED
            return
        contracts = await self._contracts(tick, user_id)
        if contracts is None and not last_tick:
            return  # 備兌股數未知：視窗內重試，最後一輪以「無法確認」列出
        audited = await self._audit_symbols(
            tick, user_id, symbols, held, orders, washouts, contracts
        )
        await self._resolve(tick, user_id, audited, confirm_end)
        if await self._send_audit_cards(
            tick,
            user_id,
            audited,
            await self._long_term(user_id),
            key=f"push_live_overnight_stop_{user_id}_{tick.date_text}",
            title="隔夜停損單稽核",
            red_line="以下部位未確認有正確的隔夜停損單，00:30（UTC+8）前須完成",
        ):
            self._done[done_key] = _AUDITED

    async def _long_term(self, user_id: int) -> set[str]:
        """標記為長期持有的標的；讀取失敗回空集合（一律列入 P0）。"""
        from cogs.trading import push_engine_dry_run as host_mod

        try:
            slot_rows = await asyncio.to_thread(
                host_mod.get_holding_slot_rows_strict, user_id
            )
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 長期持有標記失敗: {exc}")
            return set()
        return {row.symbol for row in slot_rows if row.buy_and_hold}

    async def _send_audit_cards(
        self,
        tick: _Tick,
        user_id: int,
        audited: Sequence[_Audited],
        long_term: set[str],
        *,
        key: str,
        title: str,
        red_line: str,
        deadline: Optional[str] = None,
    ) -> bool:
        """P0 合併卡加長期持有部位的 P2 清單；回傳是否兩者皆已結案。"""
        holds = [
            a
            for a in audited
            if a.washout is None
            and a.symbol in long_term
            and a.result.kind not in P0_STOP_KINDS
        ]
        urgent = [a for a in audited if a not in holds]
        settled = True
        lines = self._card_lines(urgent, long_term, deadline)
        if lines:
            settled = await self._send(
                tick,
                user_id,
                key,
                priority="P0",
                title=title,
                red_line=red_line,
                lines=lines,
                event_kind=EVENT_STOP_AUDIT,
            )
        hold_lines = self._card_lines(holds, long_term, deadline)
        if hold_lines:
            settled = (
                await self._send(
                    tick,
                    user_id,
                    f"push_live_overnight_stop_hold_{user_id}_{tick.date_text}",
                    priority="P2",
                    title="長期持有部位停損稽核（僅提醒）",
                    lines=hold_lines,
                    event_kind=EVENT_STOP_AUDIT,
                )
                and settled
            )
        return settled

    async def _send_unreadable(self, tick: _Tick, user_id: int, key: str) -> bool:
        return await self._send(
            tick,
            user_id,
            key,
            priority="P0",
            title="隔夜停損單稽核：資料讀取失敗",
            lines=_UNREADABLE_LINES,
            event_kind=EVENT_STOP_AUDIT,
        )

    async def _audit_settled(self, tick: _Tick, user_id: int) -> bool:
        """今日 10:00 稽核是否已實際完成（重啟後以 P0 去重鍵判定）。"""
        status = self._done.get(f"AUDIT:{tick.date_text}:{user_id}")
        if status is not None:
            return bool(status == _AUDITED)
        key = f"push_live_overnight_stop_{user_id}_{tick.date_text}"
        return await self._is_settled(key) is True

    async def _verify_user(self, tick: _Tick, user_id: int, last_tick: bool) -> None:
        done_key = f"VERIFY:{tick.date_text}:{user_id}"
        if self._done.get(done_key):
            return
        key = f"push_live_overnight_stop_verify_{user_id}_{tick.date_text}"
        exit_symbols = await self._exit_symbols(tick, user_id)
        try:
            if exit_symbols is None:
                raise RuntimeError("當日排程動作不可讀")
            washouts = await self._washouts(user_id)
            # 10:00 稽核未完成者，收盤後稽核完整持股
            full = not await self._audit_settled(tick, user_id)
            symbols = (set(washouts) - SLOT_EXCLUDED_SYMBOLS) | exit_symbols
            if not full and not symbols:
                self._done[done_key] = True
                return
            held = await self._holdings(user_id)
            orders = await self._orders(user_id)
        except Exception as exc:
            logger.warning(f"[GapStop] 讀取使用者 {user_id} 停損複查資料失敗: {exc}")
            if last_tick and await self._send_unreadable(tick, user_id, key):
                self._done[done_key] = True
            return
        await self._retire_excluded_washouts(tick, user_id, washouts)
        if full:
            symbols |= _universe(held, washouts, orders)
        if not symbols:
            self._done[done_key] = True
            return
        contracts = await self._contracts(tick, user_id)
        if contracts is None and not last_tick:
            return
        audited = await self._audit_symbols(
            tick, user_id, symbols, held, orders, washouts, contracts
        )
        await self._resolve(tick, user_id, audited, None)
        long_term = (await self._long_term(user_id)) - exit_symbols if full else set()
        if await self._send_audit_cards(
            tick,
            user_id,
            audited,
            long_term,
            key=key,
            title="收盤後停損單複查",
            red_line="收盤後仍未確認有效停損單，嚴禁無保護單過夜",
            deadline="請立即",
        ):
            self._done[done_key] = True
