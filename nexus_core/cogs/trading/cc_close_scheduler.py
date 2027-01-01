"""Covered Call 次交易日平倉排程 Cog（只建議、永不下單）。

- 收盤前 10 分鐘預掃一次、收盤後 15 分起掃描：任一平倉條件（獲利 ≥ 50%、
  DTE ≤ 14、距財報 ≤ 48 小時）成立的短 Call 排入次一交易日。
- 任一短 Call 缺 MID 報價時盤後掃描不算完成，每分鐘重試至 20:00 ET。
- 次一交易日 09:55 ET 預告、10:00–10:15 ET 推播執行卡；兩次都重核仍為短部位。
- 狀態只存 `push_engine_scheduled_actions`（LIVE），以 UNIQUE、狀態轉移與
  當日去重鍵保證重啟與重複 tick 不重送。
- 同日後續掃描出現新觸發種類時併入當日已排的 PENDING 列（每類條件只留一行）。
- 執行日早於今日仍未結案的排程於下一交易日逾期階段取消、不推播。
- 單一不重複訊號：同合約、觸發種類（PROFIT／DTE／EARNINGS／EXPIRY，不比內嵌
  數字的原因字串）未新增，且距前次已送達排程未滿 5 個交易日，不再排程；
  前次已取消、前次過期仍未送達或內容無法解析則放行。
- EXPIRY（執行日 DTE ≤ 2）不受重推窗限制，每日都排。
- Pin Risk（執行日 DTE ≤ 2、現價距履約價 ≤ 1.0%、殘值 > 20%）只在既有平倉卡附加
  原因與強調，不另排卡；缺現價或報價時標註「Pin Risk 未評估」。
- 頻道關閉時排程標記 CANCELLED、不推播；`notify` 回 False（已送過）仍推進狀態。
- 送出前與更新狀態前皆重新確認 leader，非 leader 不改狀態。
- 部位讀取失敗不視為「沒有部位」：不排程、不取消，下一分鐘重試。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import numbers
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, Optional

import market_time
from cogs.trading.push_engine_long_call import ABSENT_SYNCS_TO_CLOSE
from cogs.embed_builders.alert_embeds.cc_close_alerts import (
    create_cc_close_execution_embed,
    create_cc_close_reminder_embed,
)
from cogs.embed_builders.push_engine_embeds import apply_mode_label
from database.portfolio import get_trade_positions_strict
from database.push_engine_state import (
    ACTION_CC_CLOSE,
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_EXECUTED,
    ACTION_STATUS_PENDING,
    ACTION_STATUS_REMINDED,
    MODE_LIVE,
    ScheduledAction,
    get_actions_for_date,
    get_latest_action,
    get_open_actions_before,
    schedule_action,
    update_action_reason,
    update_action_status,
)
from discord.ext import commands, tasks
from market_analysis.push_engine.cc_close_schedule import (
    cc_action_symbol,
    cc_close_reason_kinds,
    cc_close_trigger_reasons,
    cc_profit_pct,
    execution_label,
    next_trading_day,
    reminder_label,
    schedule_phase,
    should_repush_cc_close,
    should_schedule_cc_close,
)
from market_analysis.push_engine.clock import ET_TZ, post_close_scan_time, to_et
from market_analysis.push_engine.exits_hedge_cc import (
    CC_PIN_RISK_LABEL,
    CC_PIN_RISK_MAX_DTE,
    CcPinRisk,
    evaluate_cc_pin_risk,
)
from market_analysis.regime_profile import profile_mode_label
from services import regime_profile_service
from services.intraday_scanner_gate import filter_scanner_users, is_scanner_enabled
from services.notification_dispatcher import is_channel_enabled, notify

logger = logging.getLogger(__name__)


async def _mode_label(user_id: int) -> str:
    """P0 平倉卡的模式前綴（守門參數組）；讀取失敗或查無一律保守標籤。"""
    try:
        profile = await regime_profile_service.get_guard_profile(user_id)
    except Exception as e:
        logger.warning(f"[CcClose] 模式標籤讀取失敗，改用保守標籤 (uid={user_id}): {e}")
        profile = None
    return profile_mode_label(profile)


_SCAN_DEADLINE_ET = time(20, 0)
_PRESCAN_LEAD = timedelta(minutes=10)
_STRIKE_TOLERANCE = 1e-6
# 卡片原因行的顯示順序（以首個空白前的條件名稱分類）
_PROFIT_FAMILY = "獲利"
_REASON_FAMILY_ORDER = (_PROFIT_FAMILY, "DTE", "距財報", CC_PIN_RISK_LABEL)

SendKind = Literal["REMINDER", "EXECUTION"]


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _parse_strike(value: object) -> Optional[float]:
    """履約價（容許 '$150' 字串）；非有限正數回傳 None。"""
    if isinstance(value, str):
        try:
            value = float(value.replace("$", "").replace(",", "").strip())
        except ValueError:
            return None
    strike = _finite(value)
    return strike if strike is not None and strike > 0 else None


def _parse_expiry(value: object) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_call(row: dict[str, Any]) -> bool:
    return str(row.get("opt_type")).lower() == "call"


def _short_contracts(row: dict[str, Any]) -> Optional[float]:
    """短部位口數（正值）；非短部位回傳 None，缺值／無效另記 warning。"""
    quantity = _finite(row.get("quantity"))
    if quantity is None:
        logger.warning(
            f"[CcClose] 部位 {row.get('id')} {row.get('symbol')} 口數缺失或無效，略過"
        )
        return None
    return -quantity if quantity < 0 else None


@dataclass
class _Candidate:
    """單一合約（同一使用者的多筆批次合併）的排程內容。"""

    underlying: str
    expiry: date
    strike: float
    contracts: float
    profit_pct: Optional[float]
    close_mid: Optional[float]
    reasons: tuple[str, ...]
    kinds: tuple[str, ...]
    pin: CcPinRisk
    pin_unevaluated: bool = False

    def add_pin(self, pin: CcPinRisk) -> None:
        """併入另一批次的 Pin Risk 判定：殘值最高者為準，任一批次無法判定即記錄。"""
        self.pin_unevaluated = self.pin_unevaluated or not pin.evaluated
        if pin.reason is not None and (
            self.pin.reason is None
            or (pin.residual_pct or 0.0) > (self.pin.residual_pct or 0.0)
        ):
            self.pin = pin


@dataclass(frozen=True)
class _Payload:
    """排程列 `reason` 欄位的解析結果。"""

    underlying: str
    expiry: str
    strike: float
    contracts: float
    profit_pct: Optional[float]
    reasons: tuple[str, ...]
    pin_unevaluated: bool


def _parse_payload(raw: Optional[str]) -> Optional[_Payload]:
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    underlying = data.get("underlying")
    expiry = data.get("expiry")
    strike = _finite(data.get("strike"))
    contracts = _finite(data.get("contracts"))
    reasons = data.get("reasons")
    if (
        not isinstance(underlying, str)
        or not isinstance(expiry, str)
        or strike is None
        or contracts is None
        or contracts <= 0
        or not isinstance(reasons, list)
        or not reasons
        or not all(isinstance(item, str) for item in reasons)
    ):
        return None
    return _Payload(
        underlying=underlying,
        expiry=expiry,
        strike=strike,
        contracts=contracts,
        profit_pct=_finite(data.get("profit_pct")),
        reasons=tuple(reasons),
        pin_unevaluated=data.get("pin_unevaluated") is True,
    )


def _previous_kinds(raw: Optional[str]) -> Optional[tuple[str, ...]]:
    """前次排程 payload 的觸發種類；缺欄位或無法解析回傳 None（由呼叫端放行）。"""
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None
    kinds = data.get("reason_kinds") if isinstance(data, dict) else None
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
        return None
    return tuple(kinds)


def _reason_family(reason: str) -> str:
    # 「Pin Risk」本身含空白，不能以首個空白切分
    if reason.startswith(CC_PIN_RISK_LABEL):
        return CC_PIN_RISK_LABEL
    return reason.split(" ", 1)[0]


def _family_rank(family: str) -> int:
    if family in _REASON_FAMILY_ORDER:
        return _REASON_FAMILY_ORDER.index(family)
    return len(_REASON_FAMILY_ORDER)


def _merge_payload(raw: Optional[str], item: _Candidate) -> Optional[str]:
    """將本次掃描併入既有排程內容；既有內容無法解析回傳 None（呼叫端不改寫）。

    原因字串內嵌數字（兩次掃描不同），故每類條件只留一行：本次有則取本次，
    否則沿用既有。`profit_pct`／`close_mid` 必須與獲利行出自同一次掃描：沿用
    既有獲利行時兩者一併沿用；其餘情況本次已知取本次，否則沿用既有。
    「Pin Risk 未評估」僅在兩次掃描皆無法判定且沒有 Pin Risk 原因行時保留。
    """
    stored = _parse_payload(raw)
    stored_kinds = _previous_kinds(raw)
    if stored is None or stored_kinds is None:
        return None
    data: dict[str, Any] = json.loads(raw or "")
    lines = {_reason_family(r): r for r in (*stored.reasons, *item.reasons)}
    data["reasons"] = [lines[family] for family in sorted(lines, key=_family_rank)]
    data["reason_kinds"] = list(dict.fromkeys((*stored_kinds, *item.kinds)))
    data["contracts"] = item.contracts
    data["pin_unevaluated"] = (
        stored.pin_unevaluated
        and item.pin_unevaluated
        and CC_PIN_RISK_LABEL not in lines
    )
    keeps_stored_profit_line = any(
        _reason_family(r) == _PROFIT_FAMILY for r in stored.reasons
    ) and not any(_reason_family(r) == _PROFIT_FAMILY for r in item.reasons)
    if not keeps_stored_profit_line:
        if item.profit_pct is not None:
            data["profit_pct"] = item.profit_pct
        if item.close_mid is not None:
            data["close_mid"] = item.close_mid
    return json.dumps(data, ensure_ascii=False)


def _held_contracts(
    rows: list[dict[str, Any]], user_id: int, payload: _Payload
) -> float:
    """目前仍持有的同合約短 Call 口數；缺值列不算持有。"""
    total = 0.0
    for row in rows:
        if row.get("user_id") != user_id or not _is_call(row):
            continue
        if str(row.get("symbol")).upper() != payload.underlying:
            continue
        expiry = _parse_expiry(row.get("expiry"))
        if expiry is None or expiry.isoformat() != payload.expiry:
            continue
        strike = _parse_strike(row.get("strike"))
        if strike is None or abs(strike - payload.strike) > _STRIKE_TOLERANCE:
            continue
        total += _short_contracts(row) or 0.0
    return total


async def _hours_to_earnings(symbol: str) -> Optional[float]:
    """距下一次財報的小時數；無資料、已發布或查詢失敗回傳 None。"""
    try:
        # 模組層匯入會踩到既有匯入環，故延遲匯入
        from services.calendar_service import calendar_service

        day = await calendar_service.lookup_next_earnings_date_strict(symbol)
        if day is None:
            return None
        event = calendar_service._build_earnings_event(symbol, day, None)
        if event is None or event.is_released or event.tte_hours < 0:
            return None
        return float(event.tte_hours)
    except Exception as exc:
        logger.warning(f"[CcClose] {symbol} 財報日查詢失敗，略過財報條件: {exc}")
        return None


async def _spot_price(symbol: str) -> Optional[float]:
    """標的現價；缺值、非正數或查詢失敗回傳 None。"""
    try:
        from services import market_data_service

        quote = await market_data_service.get_quote(symbol)
        spot = _finite(quote.get("c"))
    except Exception as exc:
        logger.warning(f"[CcClose] {symbol} 現價查詢失敗，Pin Risk 無法判定: {exc}")
        return None
    return spot if spot is not None and spot > 0 else None


async def _quote_mid(
    symbol: str, expiry: str, strike: float
) -> tuple[Optional[float], str]:
    """回傳 (MID 中價, 報價來源)；非 MID 或無效中價時中價為 None。"""
    try:
        from market_analysis.portfolio import get_option_chain_quote

        quote = await get_option_chain_quote(symbol, expiry, strike, "call")
        source = str(quote.get("source"))
        mid = _finite(quote.get("mid"))
    except Exception as exc:
        logger.warning(f"[CcClose] {symbol} 期權報價查詢失敗: {exc}")
        return None, "MISSING"
    if source != "MID" or mid is None or mid <= 0:
        return None, source
    return mid, source


def _session_close_et(day: date) -> time:
    """該交易日實際收盤的 ET 時間（半日市為 13:00）。"""
    key = day.isoformat()
    close_utc = market_time.get_session_bounds_utc(day, day)[key][1]
    parsed = datetime.strptime(close_utc, "%Y-%m-%d %H:%M:%S")
    return parsed.replace(tzinfo=timezone.utc).astimezone(ET_TZ).time()


class CcCloseSchedulerCog(commands.Cog):
    """Covered Call 平倉排程與推播。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._scanned_date: Optional[date] = None
        self._prescanned_date: Optional[date] = None
        self._tick_at: Optional[datetime] = None
        # 排程 id → (連續讀不到持倉的次數, 上次計數的 tick 時刻)
        self._absent: dict[int, tuple[int, Optional[datetime]]] = {}
        # 盤後掃描最後一次仍缺報價的 (日期, 合約清單)，供 20:00 記 warning
        self._unquoted: Optional[tuple[date, list[str]]] = None
        self.cc_close_task.start()

    async def cog_unload(self) -> None:
        self.cc_close_task.cancel()

    @tasks.loop(minutes=1)
    async def cc_close_task(self) -> None:
        try:
            await self.run_tick(datetime.now(ET_TZ))
        except Exception:
            logger.exception("[CcClose] 本輪 tick 發生未預期例外")

    @cc_close_task.before_loop
    async def before_cc_close_task(self) -> None:
        await self.bot.wait_until_ready()

    async def run_tick(self, now: datetime) -> None:
        """執行一輪：推播／逾期處理，以及收盤前後的掃描。"""
        if not getattr(self.bot, "_is_leader_instance", False):
            return
        now_et = to_et(now)
        self._tick_at = now_et
        today = now_et.date()
        if not await asyncio.to_thread(market_time.is_nyse_trading_day, today):
            return

        phase = schedule_phase(now_et)
        if phase == "REMINDER":
            await self._send(today, "REMINDER")
        elif phase == "EXECUTION":
            await self._send(today, "EXECUTION")
        elif phase == "EXPIRED":
            await self._expire(today)

        await self._run_scans(today, now_et.time())

    # ── 掃描 ────────────────────────────────────────────────────────
    async def _run_scans(self, today: date, clock: time) -> None:
        if self._scanned_date == today:
            return
        if clock >= _SCAN_DEADLINE_ET:
            if self._unquoted is not None and self._unquoted[0] == today:
                logger.warning(
                    "[CcClose] 20:00 ET 仍缺報價，獲利條件未判定: "
                    + "、".join(self._unquoted[1])
                )
                self._unquoted = None
            return
        try:
            close_et = await asyncio.to_thread(_session_close_et, today)
        except Exception as exc:
            logger.warning(f"[CcClose] 收盤時間查詢失敗: {exc}")
            return

        prescan_at = (datetime.combine(today, close_et) - _PRESCAN_LEAD).time()
        if prescan_at <= clock < close_et:
            # 預掃只做一次；部位讀取失敗不算做過
            if self._prescanned_date != today:
                if await self._scan(today) is not None:
                    self._prescanned_date = today
        elif clock >= post_close_scan_time(close_et):
            if await self._post_close_scan(today):
                self._scanned_date = today
                self._unquoted = None

    async def _post_close_scan(self, today: date) -> bool:
        """盤後掃描；部位讀取失敗或任一短 Call 缺 MID 報價時回傳 False。"""
        unquoted = await self._scan(today)
        if unquoted is None:
            return False
        if unquoted:
            self._unquoted = (today, unquoted)
            return False
        return True

    async def _scan(self, today: date) -> Optional[list[str]]:
        """掃描並排程；回傳缺報價合約清單。

        部位、前次排程或併入時的讀取失敗回傳 None（本輪不算完成，稍後重試）。
        """
        try:
            rows = await asyncio.to_thread(get_trade_positions_strict)
        except Exception as exc:
            logger.error(f"[CcClose] 部位讀取失敗，稍後重試: {exc}")
            return None
        nxt = await asyncio.to_thread(
            next_trading_day, today, market_time.is_nyse_trading_day
        )

        candidate_uids: list[int] = []
        for row in rows:
            raw_uid = row.get("user_id")
            if raw_uid is None:
                continue
            try:
                candidate_uids.append(int(raw_uid))
            except (TypeError, ValueError):
                continue
        enabled_uids = set(
            await filter_scanner_users(candidate_uids, "cc_close_scheduler")
        )

        quotes: dict[tuple[str, str, float], Optional[float]] = {}
        earnings: dict[str, Optional[float]] = {}
        spots: dict[str, Optional[float]] = {}
        unquoted: list[str] = []
        candidates: dict[tuple[int, str], _Candidate] = {}
        for row in rows:
            raw_uid = row.get("user_id")
            if raw_uid is None:
                continue
            try:
                row_uid = int(raw_uid)
            except (TypeError, ValueError):
                continue
            if row_uid not in enabled_uids:
                continue
            if not _is_call(row):
                continue
            contracts = _short_contracts(row)
            if contracts is None:
                continue
            symbol = str(row.get("symbol")).upper()
            expiry = _parse_expiry(row.get("expiry"))
            strike = _parse_strike(row.get("strike"))
            if expiry is None or strike is None:
                logger.warning(
                    f"[CcClose] 部位 {row.get('id')} {symbol} 到期日或履約價無效，略過"
                )
                continue
            # 次一交易日前即到期（含早於今日）者無從排程
            if expiry < nxt:
                continue

            action_symbol = cc_action_symbol(symbol, expiry, strike)
            quote_key = (symbol, expiry.isoformat(), strike)
            if quote_key not in quotes:
                mid, source = await _quote_mid(*quote_key)
                quotes[quote_key] = mid
                if mid is None:
                    unquoted.append(action_symbol)
                    logger.info(f"[CcClose] {action_symbol} 報價缺失（來源 {source}）")
            mid = quotes[quote_key]
            if symbol not in earnings:
                earnings[symbol] = await _hours_to_earnings(symbol)

            profit = cc_profit_pct(_finite(row.get("entry_price")), mid)
            dte = (expiry - today).days
            hours = earnings[symbol]
            if not should_schedule_cc_close(symbol, profit, dte, hours):
                continue
            reasons = cc_close_trigger_reasons(symbol, profit, dte, hours)
            execution_dte = (expiry - nxt).days
            kinds = cc_close_reason_kinds(symbol, profit, dte, hours, execution_dte)
            # Pin Risk 僅在執行日臨近到期時需要現價
            if execution_dte <= CC_PIN_RISK_MAX_DTE and symbol not in spots:
                spots[symbol] = await _spot_price(symbol)
            pin = evaluate_cc_pin_risk(
                execution_dte,
                spots.get(symbol),
                strike,
                mid,
                _finite(row.get("entry_price")),
            )

            key = (row_uid, action_symbol)
            found = candidates.get(key)
            if found is None:
                candidates[key] = _Candidate(
                    symbol,
                    expiry,
                    strike,
                    contracts,
                    profit,
                    mid,
                    reasons,
                    kinds,
                    pin,
                    not pin.evaluated,
                )
                continue
            # 同合約多批次：口數只加總符合條件者，獲利取較低的已知值
            found.contracts += contracts
            found.add_pin(pin)
            # 觸發種類取聯集（刻意：任一批次的觸發都算，與取最低獲利批次的原因文字無關）
            found.kinds = tuple(dict.fromkeys((*found.kinds, *kinds)))
            if profit is not None and (
                found.profit_pct is None or profit < found.profit_pct
            ):
                found.profit_pct = profit
                found.reasons = reasons

        for item in candidates.values():
            if item.pin.reason is not None:
                item.reasons = (*item.reasons, item.pin.reason)
                item.pin_unevaluated = False

        # 先全部判定再寫入：任一前次紀錄讀取失敗即整輪略過（不當成「無前次」）
        to_schedule: list[tuple[int, str, _Candidate]] = []
        for (user_id, action_symbol), item in candidates.items():
            try:
                previous = await asyncio.to_thread(
                    get_latest_action,
                    user_id,
                    MODE_LIVE,
                    action_symbol,
                    ACTION_CC_CLOSE,
                )
            except Exception as exc:
                logger.error(f"[CcClose] 前次排程讀取失敗，本輪略過稍後重試: {exc}")
                return None
            previous_kinds: Optional[tuple[str, ...]] = None
            previous_date: Optional[date] = None
            if previous is not None:
                previous_kinds = _previous_kinds(previous.reason)
                if previous_kinds is None:
                    logger.warning(
                        f"[CcClose] {action_symbol} 前次排程缺觸發種類或無法解析，放行一次"
                    )
                previous_date = _parse_expiry(previous.execute_trade_date)
            if await asyncio.to_thread(
                should_repush_cc_close,
                None if previous is None else previous.status,
                previous_date,
                previous_kinds,
                nxt,
                item.kinds,
                market_time.is_nyse_trading_day,
            ):
                to_schedule.append((user_id, action_symbol, item))
            else:
                logger.info(
                    f"[CcClose] {action_symbol} 觸發未變且仍在重推窗內，不重複排程"
                )

        merge_failed = False
        for user_id, action_symbol, item in to_schedule:
            payload = json.dumps(
                {
                    "underlying": item.underlying,
                    "expiry": item.expiry.isoformat(),
                    "strike": item.strike,
                    "contracts": item.contracts,
                    "profit_pct": item.profit_pct,
                    "close_mid": item.close_mid,
                    "reasons": list(item.reasons),
                    "reason_kinds": list(item.kinds),
                    "pin_unevaluated": item.pin_unevaluated,
                },
                ensure_ascii=False,
            )
            if not self._is_leader():
                return None
            inserted = await schedule_action(
                user_id,
                MODE_LIVE,
                action_symbol,
                ACTION_CC_CLOSE,
                payload,
                today.isoformat(),
                nxt.isoformat(),
            )
            if not inserted and not await self._merge_scheduled(
                user_id, action_symbol, item, today, nxt
            ):
                merge_failed = True
        # 併入讀取失敗：其餘合約照常排完，但本輪不算完成（重跑為冪等）
        return None if merge_failed else unquoted

    async def _merge_scheduled(
        self,
        user_id: int,
        action_symbol: str,
        item: _Candidate,
        today: date,
        nxt: date,
    ) -> bool:
        """今日已排過同一合約：把本次掃描併入仍為 PENDING 的那一列。

        僅讀取失敗回傳 False（呼叫端須重試）；其餘不併入的情況回傳 True。
        """
        try:
            row = await asyncio.to_thread(
                get_latest_action,
                user_id,
                MODE_LIVE,
                action_symbol,
                ACTION_CC_CLOSE,
            )
        except Exception as exc:
            logger.error(f"[CcClose] {action_symbol} 當日排程讀取失敗，稍後重試: {exc}")
            return False
        if (
            row is None
            or row.created_trade_date != today.isoformat()
            or row.execute_trade_date != nxt.isoformat()
            or row.status != ACTION_STATUS_PENDING
        ):
            logger.info(
                f"[CcClose] {action_symbol} 無今日建立的 PENDING 排程可併入，略過"
            )
            return True
        merged = _merge_payload(row.reason, item)
        if merged is None:
            logger.warning(f"[CcClose] 排程 {row.id} 內容無法解析，不併入本次掃描")
            return True
        if not self._is_leader():
            return True
        if await update_action_reason(row.id, merged) == 0:
            logger.warning(f"[CcClose] 排程 {row.id} 已非 PENDING，本次掃描未併入")
        return True

    # ── 推播與逾期 ──────────────────────────────────────────────────
    async def _actions(
        self, today: date, statuses: tuple[str, ...]
    ) -> list[ScheduledAction]:
        actions = await asyncio.to_thread(
            get_actions_for_date, MODE_LIVE, today.isoformat(), statuses
        )
        return [a for a in actions if a.action_kind == ACTION_CC_CLOSE]

    async def _send(self, today: date, kind: SendKind) -> None:
        statuses: tuple[str, ...] = (ACTION_STATUS_PENDING,)
        if kind == "EXECUTION":
            statuses = (ACTION_STATUS_PENDING, ACTION_STATUS_REMINDED)
        actions = await self._actions(today, statuses)
        if not actions:
            return
        # 已關閉掃描的使用者先濾掉，避免只為他們做嚴格部位讀取
        enabled_uids = set(
            await filter_scanner_users(
                [a.user_id for a in actions], "cc_close_scheduler"
            )
        )
        actions = [a for a in actions if a.user_id in enabled_uids]
        if not actions:
            return
        try:
            rows = await asyncio.to_thread(get_trade_positions_strict)
        except Exception as exc:
            logger.error(f"[CcClose] 部位讀取失敗，下一分鐘重試: {exc}")
            return

        for action in actions:
            try:
                await self._send_one(today, kind, action, rows)
            except Exception:
                logger.exception(f"[CcClose] 排程 {action.id} 推播失敗，下一分鐘重試")

    def _is_leader(self) -> bool:
        return bool(getattr(self.bot, "_is_leader_instance", False))

    async def _send_one(
        self,
        today: date,
        kind: SendKind,
        action: ScheduledAction,
        rows: list[dict[str, Any]],
    ) -> None:
        if not self._is_leader():
            return
        if not await is_scanner_enabled(action.user_id, "cc_close_scheduler"):
            return
        payload = _parse_payload(action.reason)
        if payload is None:
            logger.warning(f"[CcClose] 排程 {action.id} 內容無效，已取消")
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)
            return
        held = _held_contracts(rows, action.user_id, payload)
        if held <= 0:
            # 單次讀不到不取消（可能正在刪除後重新登記）；未確認者由本時段內下一分鐘重查
            count, counted_at = self._absent.get(action.id, (0, None))
            if counted_at != self._tick_at:
                count += 1
                self._absent[action.id] = (count, self._tick_at)
            if count >= ABSENT_SYNCS_TO_CLOSE:
                self._absent.pop(action.id, None)
                await update_action_status(action.id, ACTION_STATUS_CANCELLED)
            return
        self._absent.pop(action.id, None)
        contracts = min(payload.contracts, held)

        if kind == "REMINDER":
            embed = create_cc_close_reminder_embed(
                underlying=payload.underlying,
                expiry=payload.expiry,
                strike=payload.strike,
                contracts=contracts,
                profit_pct=payload.profit_pct,
                reasons=payload.reasons,
                pin_unevaluated=payload.pin_unevaluated,
                reminder_label=reminder_label(today),
                execution_label=execution_label(today),
            )
            dedup_key = f"cc_close_remind_{action.user_id}_{action.id}"
            status = ACTION_STATUS_REMINDED
        else:
            embed = create_cc_close_execution_embed(
                underlying=payload.underlying,
                expiry=payload.expiry,
                strike=payload.strike,
                contracts=contracts,
                profit_pct=payload.profit_pct,
                reasons=payload.reasons,
                pin_unevaluated=payload.pin_unevaluated,
                execution_label=execution_label(today),
            )
            dedup_key = f"cc_close_exec_{action.user_id}_{action.id}"
            status = ACTION_STATUS_EXECUTED

        channel_on = await is_channel_enabled(action.user_id, "trim_covered_call")
        # 標籤須在最後一次 leader 檢查之前算好：檢查與 notify 之間不得有 await
        label = await _mode_label(action.user_id)
        if not self._is_leader():
            return
        if not channel_on:
            logger.info(
                f"[CcClose] 排程 {action.id} 使用者 {action.user_id} 已關閉"
                "備兌買權平倉通知，標記取消、不推播"
            )
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)
            return

        apply_mode_label(embed, label)
        # notify 回 False 可能是重啟前已送過（去重鍵已存在），狀態仍須前進
        await notify(
            self.bot,
            action.user_id,
            "trim_covered_call",
            embed=embed,
            dedup_key=dedup_key,
        )
        if not self._is_leader():
            return
        await update_action_status(action.id, status)

    async def _expire(self, today: date) -> None:
        actions = await self._actions(
            today, (ACTION_STATUS_PENDING, ACTION_STATUS_REMINDED)
        )
        for action in actions:
            if not self._is_leader():
                return
            logger.warning(
                f"[CcClose] CC 平倉排程逾時未推播，已取消: {action.id} {action.symbol}"
            )
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)

        # 執行日已過仍未結案（臨時休市、整日停機）：卡片已過時，只取消不推播
        try:
            stale = await asyncio.to_thread(
                lambda: get_open_actions_before(
                    MODE_LIVE, ACTION_CC_CLOSE, today.isoformat()
                )
            )
        except Exception as exc:
            logger.error(f"[CcClose] 過期排程讀取失敗，下一分鐘重試: {exc}")
            return
        for action in stale:
            if not self._is_leader():
                return
            logger.warning(
                f"[CcClose] 執行日 {action.execute_trade_date} 已過仍未結案，已取消: "
                f"{action.id} {action.symbol}"
            )
            await update_action_status(action.id, ACTION_STATUS_CANCELLED)


async def setup_cc_close_scheduler(bot: Any) -> None:
    await bot.add_cog(CcCloseSchedulerCog(bot))
