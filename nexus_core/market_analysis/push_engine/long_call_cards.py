"""Long Call 推播卡片文字組裝（純函式）：進場卡、出場卡、排程卡、無法判定彙整卡。

不做 I/O、不呼叫 `now()`；時間由呼叫端傳入，頁尾一律為 UTC+8。
沿用 card_payload 的卡片型別，版面由 push_engine_embeds 建構。
價格、口數、失效線缺失或無效時拒絕出卡（fail-closed）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, Optional, TypeGuard

from market_analysis.push_engine.card_payload import (
    CardRefused,
    P0CardPayload,
    P1CardPayload,
    P2CardPayload,
    ScheduleCardPayload,
)
from market_analysis.push_engine.clock import (
    ET_TZ,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    format_utc8,
    to_et,
)
from market_analysis.push_engine.long_call_contract_screen import LongCallPick
from market_analysis.push_engine.long_call_exits import (
    LONG_CALL_FULL_TP_PCT,
    LONG_CALL_HARD_STOP_PCT,
    LONG_CALL_PARTIAL_TP_PCT,
    LONG_CALL_TIME_STOP_HARD_DTE,
    LONG_CALL_TIME_STOP_SOFT_DTE,
    Action,
    LongCallExitDecision,
)

LongCallActionStage = Literal["REMINDER", "EXECUTE"]

REGISTRATION_NOTE: str = "成交後請以 /add_trade 登記，否則無法追蹤出場"
QUOTA_NOTE: str = "已占用今日一筆換倉額度"
SHORT_CALL_WARNING: str = "⚠️ 同標的有賣出 Call：請先平掉賣出 Call，再平 Long Call"
CONFIRM_CONTRACTS_NOTE: str = "請確認實際口數"
REMIND_ONLY_NOTE: str = (
    "僅為提醒：系統未建立任何排程，也不會再發執行卡，是否平倉由您自行決定"
)
# 彙整卡最多逐列顯示的合約數
NOTICE_MAX_ROWS: int = 10

_STAGE_LABEL: dict[str, str] = {"REMINDER": "排程提醒", "EXECUTE": "排程執行"}
# 出場規則理由中，口數未知時的附註（與卡片的口數提示矛盾，不顯示）
_ZERO_CONTRACTS_PREFIX: str = "口數缺值、無效或不足 1 口"
# 不可判定或未觸發的規則附註，標為「備註」而非「理由」
_NOTE_MARKERS: tuple[str, ...] = ("無法判定", "不分批", "不觸發")
_SCHEDULED_WORDING = re.compile("排入次(?:一交易)?日首輪窗")


def without_schedule_wording(reason: str) -> str:
    """排程已逾期時，把理由中的「排入次日首輪窗」改為「立即」。"""
    return _SCHEDULED_WORDING.sub("立即", reason)


def _positive(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _require_text(value: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise CardRefused(f"Long Call 卡缺少{name}，拒絕出卡")
    return text


def _close_text(action: Action, contracts: int) -> str:
    """平倉動作與口數；僅 CLOSE_ALL 允許口數未知（0）。"""
    if action not in ("CLOSE_ALL", "CLOSE_HALF"):
        raise CardRefused(f"動作 {action} 不是平倉，拒絕出卡")
    if isinstance(contracts, bool) or not isinstance(contracts, int) or contracts < 0:
        raise CardRefused("平倉口數無效，拒絕出卡")
    if contracts == 0:
        if action != "CLOSE_ALL":
            raise CardRefused("分批平倉口數為 0，拒絕出卡")
        return f"動作：全數平倉（賣出平倉）｜{CONFIRM_CONTRACTS_NOTE}"
    label = "全數平倉" if action == "CLOSE_ALL" else "分批平倉"
    return f"動作：{label}（賣出平倉）｜{contracts} 口"


def _clock_text() -> str:
    win = FIRST_ROUND_EXECUTION_WINDOW_ET
    return f"{win.start:%H:%M}–{win.end:%H:%M} ET"


def _utc8_range(start: datetime, end: datetime) -> str:
    return f"（{format_utc8(start)} 起，至 {format_utc8(end)}）"


def _next_window_text(window: Optional[tuple[datetime, datetime]]) -> str:
    """次一交易日首輪執行窗；窗未知時列出冬夏令兩組 UTC+8 時間。"""
    if window is None:
        return (
            f"次一交易日 {_clock_text()}"
            "（UTC+8：冬令 23:00–23:15／夏令 22:00–22:15）"
        )
    start, end = window
    return (
        f"次一交易日 {to_et(start):%Y-%m-%d} {_clock_text()}{_utc8_range(start, end)}"
    )


def _reason_lines(reasons: Sequence[str], *, remind_only: bool = False) -> list[str]:
    """觸發理由標「理由」，不可判定或未觸發者標「備註」。"""
    lines: list[str] = []
    for reason in reasons:
        if reason.startswith(_ZERO_CONTRACTS_PREFIX):
            continue
        label = "備註" if any(k in reason for k in _NOTE_MARKERS) else "理由"
        text = _SCHEDULED_WORDING.sub("建議", reason) if remind_only else reason
        lines.append(f"{label}：{text}")
    return lines


def build_long_call_entry_card(
    pick: LongCallPick,
    *,
    symbol: str,
    generated_at: datetime,
    nav: float,
    invalidation_line: float,
    line_source: str,
    ceiling: float,
    ceiling_basis: str,
    quoted_at: datetime,
) -> P1CardPayload:
    """組裝第 1 批 Long Call 進場卡（P1 固定 6 項）。

    `line_source` 與 `ceiling_basis` 為可直接顯示的繁體中文來源說明；`quoted_at` 為
    `pick` 所用即時報價的抓取時間。

    Raises:
        CardRefused: 標的或來源說明為空、口數非正、任一價格／金額／NAV 無效。
    """
    sym = _require_text(symbol, "標的代號").upper()
    source = _require_text(line_source, "失效線來源")
    basis = _require_text(ceiling_basis, "履約價上限依據")
    c = pick.candidate
    ask, bid, delta, strike = c.ask, c.bid, c.delta, c.strike
    total = pick.premium_total_usd
    if pick.contracts < 1:
        raise CardRefused("口數必須為正，拒絕出卡")
    if not (_positive(ask) and _positive(strike) and _positive(total)):
        raise CardRefused("限價、履約價或權利金總額無效，拒絕出卡")
    if not (_positive(nav) and _positive(invalidation_line) and _positive(ceiling)):
        raise CardRefused("NAV、失效線或履約價上限無效，拒絕出卡")

    contract = f"{sym} {c.expiry.isoformat()} C{strike:g}"
    total_pct = total / nav * 100.0
    stop_premium = ask * (1.0 + LONG_CALL_HARD_STOP_PCT / 100.0)
    stop_loss = total * abs(LONG_CALL_HARD_STOP_PCT) / 100.0
    rr = LONG_CALL_FULL_TP_PCT / abs(LONG_CALL_HARD_STOP_PCT)
    delta_text = (
        f"{delta:.2f}" if delta is not None and math.isfinite(delta) else "缺值"
    )
    bid_text = f"${bid:,.2f}" if _positive(bid) else "缺值"

    item1 = (
        f"{contract}｜第 1 批進場｜買進 {pick.contracts} 口單腿 Call\n"
        f"入選理由：{pick.reason.strip() or '通過 DTE、Delta 與履約價上限篩選'}"
    )
    item2 = (
        f"限價 ${ask:,.2f}（ask）｜權利金總額 ${total:,.2f}"
        f"（NAV {total_pct:.2f}%）｜以現金支付"
    )
    item3 = (
        f"失效線 ${invalidation_line:,.2f}（{source}），出卡時固定\n"
        f"出場規則：權利金 {LONG_CALL_HARD_STOP_PCT:.0f}%（約 ${stop_premium:,.2f}）"
        "或 RTH 收盤跌破失效線 → 次一交易日首輪窗全數出場；"
        f"DTE ≤ {LONG_CALL_TIME_STOP_HARD_DTE} 全數出場"
        f"（DTE ≤ {LONG_CALL_TIME_STOP_SOFT_DTE} 且未達標或動能轉弱亦出場）；"
        f"+{LONG_CALL_PARTIAL_TP_PCT:.0f}% 且持有 ≥ 2 口先平一半；"
        f"+{LONG_CALL_FULL_TP_PCT:.0f}% 或正股觸及 CallWall／Max Pain 過熱全數出場"
    )
    item4 = (
        f"盈虧比 {rr:.2f}（+{LONG_CALL_FULL_TP_PCT:.0f}%／"
        f"{LONG_CALL_HARD_STOP_PCT:.0f}%）｜硬停損預估虧損 ${stop_loss:,.2f}｜"
        f"最大虧損 ${total:,.2f}（NAV {total_pct:.2f}%，權利金歸零）"
    )
    item5 = f"僅限單腿 Call｜{QUOTA_NOTE}\n{REGISTRATION_NOTE}"
    item6 = (
        f"bid {bid_text}／ask ${ask:,.2f}｜Delta {delta_text}｜DTE {pick.dte}\n"
        f"履約價上限 ${ceiling:,.2f}（依據：{basis}）｜以限價單掛單，勿用市價單\n"
        f"即時報價時間 {format_utc8(quoted_at)}"
    )
    return P1CardPayload(
        title=f"[P1 Long Call 進場] {sym}",
        items=(item1, item2, item3, item4, item5, item6),
        red_line=None,
        footer=format_utc8(generated_at),
    )


def build_long_call_exit_card(
    decision: LongCallExitDecision,
    *,
    contract: str,
    generated_at: datetime,
    schedule_window: Optional[tuple[datetime, datetime]] = None,
    has_short_call: bool = False,
    remind_only: bool = False,
) -> P0CardPayload | P2CardPayload:
    """組裝出場卡：預設 P0；`remind_only` 為舊部位用的 P2 提醒。

    `schedule_window` 為 `next_first_round_window` 的結果，僅排程類決策使用。

    Raises:
        CardRefused: 合約為空、動作非 CLOSE_*、或口數無效。
    """
    name = _require_text(contract, "合約代號")
    action_line = _close_text(decision.action, decision.contracts_to_close)
    footer = format_utc8(generated_at)
    if remind_only:
        lines = [SHORT_CALL_WARNING] if has_short_call else []
        lines.append(REMIND_ONLY_NOTE)
        lines.append(f"建議{action_line}")
        if decision.schedule_next_first_round:
            lines.append(f"建議時點：{_next_window_text(schedule_window)}")
        lines.extend(_reason_lines(decision.reasons, remind_only=True))
        return P2CardPayload(
            title=f"[P2 Long Call 出場提醒] {name}",
            lines=tuple(lines),
            footer=footer,
        )
    lines = [action_line]
    if decision.schedule_next_first_round:
        lines.append(f"請於{_next_window_text(schedule_window)}執行")
    lines.extend(_reason_lines(decision.reasons))
    return P0CardPayload(
        title=f"[P0 Long Call 出場] {name}",
        red_line=SHORT_CALL_WARNING if has_short_call else None,
        lines=tuple(lines),
        footer=footer,
    )


def build_long_call_action_card(
    *,
    stage: LongCallActionStage,
    contract: str,
    action: Action,
    contracts_to_close: int,
    generated_at: datetime,
    reasons: Sequence[str] = (),
    has_short_call: bool = False,
) -> ScheduleCardPayload:
    """組裝排程平倉的提醒卡與執行卡；執行窗日期取 `generated_at` 的 ET 日期。

    Raises:
        CardRefused: 合約為空、階段未知、動作非 CLOSE_*、或口數無效。
    """
    label = _STAGE_LABEL.get(stage)
    if label is None:
        raise CardRefused(f"未知的排程階段 {stage}，拒絕出卡")
    name = _require_text(contract, "合約代號")
    win = FIRST_ROUND_EXECUTION_WINDOW_ET
    day = to_et(generated_at).date()
    window = _clock_text() + _utc8_range(
        datetime.combine(day, win.start, tzinfo=ET_TZ),
        datetime.combine(day, win.end, tzinfo=ET_TZ),
    )
    lines = [SHORT_CALL_WARNING] if has_short_call else []
    lines.append(_close_text(action, contracts_to_close))
    if stage == "REMINDER":
        lines.append(f"首輪執行窗 {window} 即將開始，請預掛限價賣出平倉單")
    else:
        lines.append(f"首輪執行窗 {window}：請以限價賣出平倉")
    lines.extend(_reason_lines(reasons))
    return ScheduleCardPayload(
        title=f"[{label}] Long Call 平倉｜{name}",
        lines=tuple(lines),
        footer=format_utc8(generated_at),
    )


def build_long_call_notice_card(
    missing: Sequence[tuple[str, Sequence[str]]],
    generated_at: datetime,
) -> P2CardPayload:
    """組裝無法判定彙整卡；`missing` 為（合約, 缺少的資料）清單。

    Raises:
        CardRefused: 清單為空。
    """
    if not missing:
        raise CardRefused("沒有無法判定的合約，拒絕出卡")
    lines = [
        f"{contract}：缺少 {'、'.join(fields) or '未知資料'}"
        for contract, fields in missing[:NOTICE_MAX_ROWS]
    ]
    rest = len(missing) - NOTICE_MAX_ROWS
    if rest > 0:
        lines.append(f"其餘 {rest} 筆未列出")
    lines.append("以上合約本日出場規則無法完整判定，請自行檢查")
    return P2CardPayload(
        title="[P2 Long Call 無法判定彙整]",
        lines=tuple(lines),
        footer=format_utc8(generated_at),
    )
