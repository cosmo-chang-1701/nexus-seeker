"""推播引擎持倉同步（reconcile）：把使用者登記的持股對齊到 push_engine_positions。

本模組只含純規劃器與寫入／讀取輔助，不 import `cogs`；由 runner 讀資料後傳入。

規則摘要：
- 只追蹤多頭持倉：quantity < 0 代表「不是多頭引擎持倉」（若已追蹤則移除），
  quantity == 0 代表已平倉（移除）；quantity 未知（None／NaN）一律不動。
- 只為能歸因到近期已送出的 P1 進場卡（帳本或 T+1 P1 實推）的持股建立持倉；
  無法歸因者不追蹤、不通知。
- 停損：持倉 stop_price 取「使用者已登記的保護性 STOP 委託」之最高停損價，否則取進場卡
  的停損價。CH4 的 ch4_meta.stop_price 同值，breakeven_locked 僅在已登記停損
  >= round(avg_cost * 1.002, 2) 時為真。
  結果：使用者登記 STOP 委託之前，T+3／T+4 時間停損與總經前清倉規則仍然適用。
- 所有改寫皆以既有列 `dataclasses.replace` 為基礎，不重設無關欄位。
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Callable, Iterable, Mapping, Optional, Sequence

from database import push_engine_state as push_state
from database.push_engine_state import (
    CHANNEL_CH1,
    CHANNEL_CH4,
    CHANNEL_STAGE0,
    SOURCE_T1_P1,
    Ch4Meta,
    EnginePosition,
    EntryCard,
    T1P1Send,
    default_position_tier,
)
from market_analysis.push_engine.cc_close_schedule import next_trading_day
from market_analysis.push_engine.clock import session_anchor_date
from market_analysis.push_engine.exits_positions import CH4_BREAKEVEN_LOCK_MULT
from market_analysis.push_engine.position_tiers import PositionTier

logger = logging.getLogger(__name__)

_EPS = 1e-9
_ANCHOR_LOOKBACK_DAYS = 10


@dataclass(frozen=True)
class HoldingSnapshot:
    """登記持股的快照；quantity 為 None 代表未知，avg_cost 為 None 代表未登記。"""

    symbol: str
    quantity: Optional[float]
    avg_cost: Optional[float]
    acquired_at: Optional[str]


@dataclass(frozen=True)
class SyncPlan:
    upserts: tuple[EnginePosition, ...] = ()
    removals: tuple[str, ...] = ()
    consumed_card_ids: tuple[int, ...] = ()
    new_ch4_meta: tuple[Ch4Meta, ...] = ()
    unattributed: tuple[str, ...] = ()
    skipped_unknown: tuple[str, ...] = ()
    unconsume_card_ids: tuple[int, ...] = field(default_factory=tuple)

    @property
    def is_empty(self) -> bool:
        """是否沒有任何寫入（不含僅供記錄的 unattributed／skipped_unknown）。"""
        return not (
            self.upserts
            or self.removals
            or self.consumed_card_ids
            or self.new_ch4_meta
            or self.unconsume_card_ids
        )


def _finite(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _same(a: Optional[float], b: Optional[float]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= _EPS


def _parse_iso_date(value: object) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _usable_acquired_date(acquired_at: object, now_et: datetime) -> Optional[date]:
    """可解析且非未來的 acquired_at；否則 None。"""
    parsed = _parse_iso_date(acquired_at)
    if parsed is None or parsed > now_et.date():
        return None
    return parsed


def anchor_entry_trade_date(
    acquired_at: object,
    now_et: datetime,
    is_trading_day: Callable[[date], bool],
) -> date:
    """持股的進場交易日錨點。

    取 acquired_at 前 10 碼；無法解析、非字串或未來日期則退回 session_anchor_date。
    解析出的日期若非交易日，往回找最多 10 天內的前一個交易日，找不到則退回。
    """
    fallback = session_anchor_date(now_et, is_trading_day)
    parsed = _usable_acquired_date(acquired_at, now_et)
    if parsed is None:
        return fallback
    for back in range(_ANCHOR_LOOKBACK_DAYS + 1):
        candidate = date.fromordinal(parsed.toordinal() - back)
        if is_trading_day(candidate):
            return candidate
    return fallback


def _in_window(sent: str, target: date, is_trading_day: Callable[[date], bool]) -> bool:
    """sent <= target <= next_trading_day(sent)（含端點）。"""
    sent_date = _parse_iso_date(sent)
    if sent_date is None:
        return False
    try:
        last = next_trading_day(sent_date, is_trading_day)
    except ValueError:
        return False
    return sent_date <= target <= last


def _pick_card(
    cards: Sequence[EntryCard],
    symbol: str,
    target: date,
    is_trading_day: Callable[[date], bool],
    *,
    channel: Optional[str] = None,
    min_stage: Optional[int] = None,
) -> Optional[EntryCard]:
    """最近 sent_trade_date 優先、同日取較高 id。僅限同標的未消化卡。"""
    best: Optional[EntryCard] = None
    best_key: tuple[str, int] = ("", -1)
    for card in cards:
        if card.consumed_at is not None or card.id is None:
            continue
        if card.symbol.strip().upper() != symbol:
            continue
        if channel is not None and card.channel != channel:
            continue
        if min_stage is not None and card.stage <= min_stage:
            continue
        if not _in_window(card.sent_trade_date, target, is_trading_day):
            continue
        key = (card.sent_trade_date, card.id)
        if key > best_key:
            best, best_key = card, key
    return best


def breakeven_locked(
    protective_stop: Optional[float], avg_cost: Optional[float]
) -> bool:
    """已登記保護性停損且 >= round(avg_cost * 1.002, 2) 才算保本鎖定。"""
    if protective_stop is None or avg_cost is None or avg_cost <= 0:
        return False
    return protective_stop >= round(avg_cost * CH4_BREAKEVEN_LOCK_MULT, 2) - _EPS


def _ch4_meta_for(
    symbol: str,
    stop: Optional[float],
    protective: Optional[float],
    avg_cost: Optional[float],
    current: Optional[Ch4Meta],
) -> Ch4Meta:
    base = current if current is not None else Ch4Meta(symbol=symbol)
    return replace(
        base,
        symbol=symbol,
        stop_price=stop,
        breakeven_locked=breakeven_locked(protective, avg_cost),
    )


def _normalise_holdings(
    holdings: Sequence[HoldingSnapshot],
) -> dict[str, tuple[Optional[float], Optional[float], Optional[str]]]:
    result: dict[str, tuple[Optional[float], Optional[float], Optional[str]]] = {}
    for h in holdings:
        symbol = str(h.symbol or "").strip().upper()
        if not symbol or symbol in result:
            continue
        qty = _finite(h.quantity)
        avg = _finite(h.avg_cost)
        if avg is not None and avg <= 0:
            avg = None
        result[symbol] = (qty, avg, h.acquired_at)
    return result


def plan_position_sync(
    holdings: Sequence[HoldingSnapshot],
    positions: Sequence[EnginePosition],
    cards: Sequence[EntryCard],
    *,
    existing_ch4_meta: frozenset[str],
    excluded_symbols: frozenset[str],
    now_et: datetime,
    is_trading_day: Callable[[date], bool],
    protective_stops: Optional[Mapping[str, float]] = None,
    known_cards: Optional[Mapping[int, EntryCard]] = None,
    ch4_meta_by_symbol: Optional[Mapping[str, Ch4Meta]] = None,
) -> SyncPlan:
    """純函式：比對登記持股與引擎持倉，回傳需要的寫入。

    只追蹤多頭（quantity < 0 視為非多頭引擎持倉，已追蹤則移除；== 0 為已平倉）。
    `protective_stops`：標的 -> 已登記保護性 STOP 的最高停損價。
    `known_cards`：持倉 entry_card_id -> 帳本卡（含已消化），供停損還原與撤銷消化判斷。
    """
    held = _normalise_holdings(holdings)
    stops = {k.upper(): v for k, v in (protective_stops or {}).items()}
    by_id = known_cards or {}
    meta_map = ch4_meta_by_symbol or {}
    anchor = session_anchor_date(now_et, is_trading_day)

    upserts: list[EnginePosition] = []
    removals: list[str] = []
    consumed: list[int] = []
    unconsume: list[int] = []
    metas: list[Ch4Meta] = []
    unattributed: list[str] = []
    skipped: list[str] = []
    tracked: set[str] = set()

    for pos in sorted(positions, key=lambda p: p.symbol):
        symbol = pos.symbol.upper()
        tracked.add(symbol)
        row = held.get(symbol)
        if row is None or (row[0] is not None and row[0] <= 0):
            removals.append(symbol)
            card = by_id.get(pos.entry_card_id) if pos.entry_card_id else None
            if card is not None and card.id is not None:
                try:
                    last = next_trading_day(
                        date.fromisoformat(card.sent_trade_date), is_trading_day
                    )
                except ValueError:
                    continue
                if anchor <= last:
                    unconsume.append(card.id)
            continue
        qty, avg, acquired_at = row
        if qty is None:
            skipped.append(symbol)
            continue

        new = pos
        if pos.shares is None or abs(qty - pos.shares) > _EPS:
            new = replace(new, shares=qty)
        if avg is not None and (pos.avg_cost is None or abs(avg - pos.avg_cost) > _EPS):
            new = replace(new, avg_cost=avg)

        usable = _usable_acquired_date(acquired_at, now_et)
        if usable is not None:
            entry = anchor_entry_trade_date(acquired_at, now_et, is_trading_day)
            if entry.isoformat() != pos.opened_trade_date:
                new = replace(new, opened_trade_date=entry.isoformat())

        if (
            pos.channel == CHANNEL_CH1
            and pos.shares is not None
            and qty > pos.shares
            and pos.shares > 0
        ):
            addon = _pick_card(
                cards,
                symbol,
                anchor,
                is_trading_day,
                channel=CHANNEL_CH1,
                min_stage=pos.stage or 1,
            )
            if addon is not None and addon.id is not None:
                # 加碼推進段數後，保本卡需依新成本重新評估
                new = replace(new, stage=addon.stage, breakeven_notified_date=None)
                # Tier 2 的加碼卡只由升級鎖發出：登記成交後轉為 Tier 1
                if (
                    addon.stage >= 2
                    and pos.position_tier == PositionTier.TIER2_HTF_PROBE.value
                ):
                    new = replace(new, position_tier=PositionTier.TIER1_ATTACK.value)
                consumed.append(addon.id)

        protective = stops.get(symbol)
        card_obj = by_id.get(pos.entry_card_id) if pos.entry_card_id else None
        if protective is not None:
            target_stop: Optional[float] = protective
        elif card_obj is not None and _finite(card_obj.stop_price) is not None:
            target_stop = _finite(card_obj.stop_price)
        else:
            target_stop = pos.stop_price
        if not _same(target_stop, new.stop_price):
            new = replace(new, stop_price=target_stop)

        if new != pos:
            upserts.append(new)

        if pos.channel == CHANNEL_CH4:
            meta = _ch4_meta_for(
                symbol, new.stop_price, protective, new.avg_cost, meta_map.get(symbol)
            )
            current_meta = meta_map.get(symbol)
            if symbol not in existing_ch4_meta or (
                current_meta is not None and meta != current_meta
            ):
                metas.append(meta)

    for symbol in sorted(held):
        if symbol in tracked or symbol in excluded_symbols:
            continue
        qty, avg, acquired_at = held[symbol]
        if qty is None or qty <= 0:
            continue
        entry = anchor_entry_trade_date(acquired_at, now_et, is_trading_day)
        card = _pick_card(cards, symbol, entry, is_trading_day)
        if card is None or card.id is None:
            unattributed.append(symbol)
            continue
        stage: Optional[int]
        if card.channel == CHANNEL_CH1:
            stage = card.stage
        elif card.channel == CHANNEL_STAGE0:
            stage = 0
        else:
            stage = None
        protective = stops.get(symbol)
        stop = protective if protective is not None else _finite(card.stop_price)
        upserts.append(
            EnginePosition(
                symbol=symbol,
                channel=card.channel,
                stage=stage,
                shares=qty,
                avg_cost=avg,
                capital_pct=None,
                breakout_wall=card.breakout_wall,
                opened_trade_date=entry.isoformat(),
                ch4_path=card.ch4_path,
                stop_price=stop,
                # T+1 卡的牆只留在帳本；持倉帶牆會讓備兌卡多出備援牆
                call_wall_at_entry=(
                    None if card.source == SOURCE_T1_P1 else card.call_wall_at_entry
                ),
                put_wall_at_entry=card.put_wall_at_entry,
                entry_low=card.entry_low,
                source=card.source,
                entry_card_id=card.id,
                position_tier=card.position_tier or default_position_tier(card.channel),
            )
        )
        consumed.append(card.id)
        if card.channel == CHANNEL_CH4:
            # 既有 meta 列（舊持倉遺留）也要在建倉當輪重算，保留橋接價與催化劑摘要
            current_meta = meta_map.get(symbol)
            meta = _ch4_meta_for(symbol, stop, protective, avg, current_meta)
            if symbol not in existing_ch4_meta or (
                current_meta is not None and meta != current_meta
            ):
                metas.append(meta)

    return SyncPlan(
        upserts=tuple(upserts),
        removals=tuple(removals),
        consumed_card_ids=tuple(consumed),
        new_ch4_meta=tuple(metas),
        unattributed=tuple(unattributed),
        skipped_unknown=tuple(skipped),
        unconsume_card_ids=tuple(unconsume),
    )


def tracked_symbols_after(
    positions: Sequence[EnginePosition], plan: SyncPlan
) -> list[str]:
    """套用計畫後仍被追蹤的標的。"""
    symbols = {p.symbol.upper() for p in positions}
    symbols.update(p.symbol.upper() for p in plan.upserts)
    symbols.difference_update(plan.removals)
    return sorted(symbols)


def read_known_entry_cards(
    user_id: int, mode: str, card_ids: Iterable[int]
) -> dict[int, EntryCard]:
    """依 id 讀取帳本卡（含已消化）；同步呼叫，讀取失敗向上拋出。"""
    return push_state.get_entry_cards_by_id(user_id, mode, card_ids)


async def apply_position_sync(user_id: int, mode: str, plan: SyncPlan) -> None:
    """套用計畫；任一寫入拋例外即中止並向上拋出（下一輪重試，皆為冪等）。

    順序：新增／更新持倉 → 新 CH4 meta → 標記消化 → 撤銷消化 → 逐標的移除
    （先 CH4 meta、再 CC 旗標、最後才刪持倉列）。持倉列最後刪除，因此移除途中
    任何一步失敗，持倉列仍在，下一輪會重新規劃同一筆移除並補完殘留清理。
    """
    for position in plan.upserts:
        await push_state.upsert_engine_position(user_id, mode, position)
    for meta in plan.new_ch4_meta:
        await push_state.upsert_ch4_meta(user_id, mode, meta)
    for card_id in plan.consumed_card_ids:
        await push_state.mark_entry_card_consumed(card_id)
    for card_id in plan.unconsume_card_ids:
        await push_state.unconsume_entry_card(card_id)
    for symbol in plan.removals:
        await push_state.remove_ch4_meta(user_id, mode, symbol)
        await push_state.remove_cc_flag(user_id, mode, symbol)
        await push_state.remove_engine_position(user_id, mode, symbol)


async def mirror_t1_sends(user_id: int, mode: str, sends: Sequence[T1P1Send]) -> None:
    """把 T+1 P1 實推紀錄鏡像為帳本進場卡；先讀帳本，只寫入缺少的鍵。

    預讀失敗即向上拋出且不寫入。
    """
    if not sends:
        return
    since = min(send.sent_trade_date for send in sends)
    existing = await asyncio.to_thread(
        push_state.get_entry_card_keys, user_id, mode, since
    )
    for send in sends:
        key = (
            send.symbol.strip().upper(),
            CHANNEL_CH1,
            1,
            date.fromisoformat(send.sent_trade_date).isoformat(),
        )
        if key in existing:
            continue
        await push_state.insert_entry_card_if_absent(
            user_id,
            mode,
            EntryCard(
                symbol=send.symbol,
                channel=CHANNEL_CH1,
                stage=1,
                sent_trade_date=send.sent_trade_date,
                source=SOURCE_T1_P1,
                breakout_wall=send.old_wall,
                entry_price=send.event_close,
                position_tier=default_position_tier(CHANNEL_CH1),
            ),
        )
        existing.add(key)


async def mirror_cc_flags(
    user_id: int,
    mode: str,
    flags: Mapping[str, Optional[bool]],
    tracked: Iterable[str],
) -> None:
    """把投資組合的備兌買權旗標鏡像到追蹤標的；None（未知）不寫入。

    先讀已存旗標，只在缺少或不同時才寫入；預讀失敗即向上拋出且不寫入。
    """
    stored = await asyncio.to_thread(push_state.get_cc_flags, user_id, mode)
    stored_upper = {k.upper(): v for k, v in stored.items()}
    for symbol in tracked:
        flag = flags.get(symbol.upper())
        if flag is None:
            continue
        if stored_upper.get(symbol.upper()) == bool(flag):
            continue
        await push_state.set_cc_flag(user_id, mode, symbol, bool(flag))


async def mark_breakeven_notified(
    user_id: int, mode: str, position: EnginePosition, date_text: str
) -> None:
    """記錄保本卡已送出（每個持倉只送一張）；以既有列為基礎，不重設其他欄位。"""
    await push_state.upsert_engine_position(
        user_id, mode, replace(position, breakeven_notified_date=date_text)
    )
