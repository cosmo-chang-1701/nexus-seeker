"""Long Call 持倉出場規則（純函式 leaf）：不做 I/O、不呼叫 now()、不接線、不推播。

對映使用者原文區間（常數皆為 PRE_CALIBRATION，對應 D-S6-5/11/14/15）：
- 硬停損：權利金虧損 -40%～-50% 即出場 → 觸發線 -40.0（區間較早端），
  深端 -50.0 僅用於理由標註「不得再延後」。
- 時間停損：剩餘 DTE 21～30 → DTE ≤ 21 無條件出場；21 < DTE ≤ 30 且未達分批止盈線
  或 D 動能 ≤ 0 亦出場。
- 分批止盈：獲利 +50%～+80%、持有 ≥ 2 口 → 先平一半鎖回部分本金（觸發線 +50.0，
  +80.0 為區間上端，僅作理由標註）。
- 全數止盈：+100%，或正股觸及重大 CallWall／Max Pain 過熱區 → 全數了結。
- 結構失效：正股 RTH 收盤跌破失效線（Gamma Flip 或關鍵支撐）→ 全數出場。
- 禁止攤平：虧損中（或損益未知）不得加碼或 Roll Down。

缺值原則：None／NaN／±inf／bool 皆無效；缺值規則回報「不可判定」，不冒充觸發，
也不壓制其他已確定觸發的規則；沒有任何規則確定觸發而有規則不可判定 → UNKNOWN。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Literal, Optional

from market_analysis.push_engine.clock import (
    ET_TZ,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    to_et,
)

# PRE_CALIBRATION D-S6-5：硬停損（區間 -40%～-50%）
LONG_CALL_HARD_STOP_PCT = -40.0
LONG_CALL_HARD_STOP_FLOOR_PCT = -50.0
# PRE_CALIBRATION D-S6-11：時間停損（DTE 21～30）
LONG_CALL_TIME_STOP_HARD_DTE = 21
LONG_CALL_TIME_STOP_SOFT_DTE = 30
# PRE_CALIBRATION D-S6-14：分批止盈（+50%～+80%）／全數止盈（+100%）
LONG_CALL_PARTIAL_TP_PCT = 50.0
LONG_CALL_PARTIAL_TP_UPPER_PCT = 80.0
LONG_CALL_FULL_TP_PCT = 100.0
# PRE_CALIBRATION D-S6-15：Max Pain 過熱（與 common.MAX_PAIN_MAX_PREMIUM_PCT["CH1"] 相等）
LONG_CALL_MAX_PAIN_HOT_PREMIUM_PCT = 15.0

_SCHEDULE_LOOKAHEAD_DAYS = 10
_NO_QUOTE = "權利金報價缺失，無法判定"

Action = Literal["HOLD", "CLOSE_HALF", "CLOSE_ALL", "UNKNOWN"]
_SEVERITY: dict[str, int] = {"HOLD": 0, "UNKNOWN": 0, "CLOSE_HALF": 1, "CLOSE_ALL": 2}


@dataclass(frozen=True)
class LongCallPositionInputs:
    entry_premium: Optional[float]
    mark_premium: Optional[float]
    contracts: Optional[int]
    dte: Optional[int]
    rth_close: Optional[float]
    invalidation_line: Optional[float]
    call_wall: Optional[float]
    spot: Optional[float]
    max_pain: Optional[float]
    d_momentum: Optional[float]
    partial_taken: bool


@dataclass(frozen=True)
class LongCallExitDecision:
    action: Action
    contracts_to_close: int
    reasons: tuple[str, ...]
    schedule_next_first_round: bool


@dataclass(frozen=True)
class _RuleResult:
    """單一規則結果：fired 為 None 代表不可判定。"""

    fired: Optional[Action]
    reason: str
    schedule: bool = False


def _valid(x: object) -> bool:
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and math.isfinite(float(x))
    )


def _positive(x: object) -> bool:
    """有效且大於 0 的數值。"""
    return isinstance(x, (int, float)) and _valid(x) and x > 0


def premium_pnl_pct(entry: Optional[float], mark: Optional[float]) -> Optional[float]:
    """(mark - entry) / entry × 100；缺值或 ≤ 0 → None。"""
    if not (_valid(entry) and _valid(mark)):
        return None
    assert entry is not None and mark is not None
    if entry <= 0 or mark <= 0:
        return None
    return (mark - entry) / entry * 100.0


def is_add_or_roll_down_allowed(pnl_pct: Optional[float]) -> bool:
    """損益 < 0 或未知 → False（加碼與 Roll Down 都禁止）。"""
    if pnl_pct is None or not _valid(pnl_pct):
        return False
    return pnl_pct >= 0


def _hard_stop(pnl: Optional[float]) -> _RuleResult:
    if pnl is None:
        return _RuleResult(None, f"硬停損：{_NO_QUOTE}")
    if pnl <= LONG_CALL_HARD_STOP_PCT:
        note = (
            "；已達 -50% 區間深端，不得再延後"
            if pnl <= LONG_CALL_HARD_STOP_FLOOR_PCT
            else ""
        )
        return _RuleResult(
            "CLOSE_ALL",
            f"硬停損：權利金損益 {pnl:+.1f}% ≤ {LONG_CALL_HARD_STOP_PCT:.0f}%{note}，"
            "排入次日首輪窗全數出場",
            True,
        )
    return _RuleResult("HOLD", "")


def _structure(inp: LongCallPositionInputs) -> _RuleResult:
    if not (_valid(inp.rth_close) and _valid(inp.invalidation_line)):
        return _RuleResult(None, "結構失效：RTH 收盤價或失效線缺值，無法判定")
    assert inp.rth_close is not None and inp.invalidation_line is not None
    if inp.rth_close < inp.invalidation_line:
        return _RuleResult(
            "CLOSE_ALL",
            f"結構失效：RTH 收盤 {inp.rth_close:.2f} 跌破失效線 "
            f"{inp.invalidation_line:.2f}，排入次日首輪窗全數出場",
            True,
        )
    return _RuleResult("HOLD", "")


def _time_stop(inp: LongCallPositionInputs, pnl: Optional[float]) -> _RuleResult:
    dte = inp.dte
    if not _valid(dte):
        return _RuleResult(None, "時間停損：DTE 缺值，無法判定")
    assert dte is not None
    if dte <= LONG_CALL_TIME_STOP_HARD_DTE:
        return _RuleResult(
            "CLOSE_ALL",
            f"時間停損：剩餘 DTE {dte} ≤ {LONG_CALL_TIME_STOP_HARD_DTE}，無條件全數出場",
        )
    if dte > LONG_CALL_TIME_STOP_SOFT_DTE:
        return _RuleResult("HOLD", "")
    mom_ok = _valid(inp.d_momentum)
    mom = inp.d_momentum
    if mom_ok and mom is not None and mom <= 0:
        return _RuleResult(
            "CLOSE_ALL",
            f"軟時間停損：DTE {dte} 落在 21～30 且 D 動能 {mom:.2f} ≤ 0，全數出場",
        )
    if pnl is None:
        return _RuleResult(None, f"軟時間停損：{_NO_QUOTE}")
    if pnl < LONG_CALL_PARTIAL_TP_PCT:
        extra = "" if mom_ok else "（D 動能缺值，以未達標單獨判定）"
        return _RuleResult(
            "CLOSE_ALL",
            f"軟時間停損：DTE {dte} 落在 21～30 且損益 {pnl:+.1f}% "
            f"未達 {LONG_CALL_PARTIAL_TP_PCT:.0f}%{extra}，全數出場",
        )
    if not mom_ok:
        return _RuleResult(
            "HOLD", "軟時間停損：D 動能缺值，以未達標單獨判定，損益已達標故不觸發"
        )
    return _RuleResult("HOLD", "")


def _partial_tp(inp: LongCallPositionInputs, pnl: Optional[float]) -> _RuleResult:
    if pnl is None:
        return _RuleResult(None, f"分批止盈：{_NO_QUOTE}")
    if pnl < LONG_CALL_PARTIAL_TP_PCT or inp.partial_taken:
        return _RuleResult("HOLD", "")
    c = inp.contracts
    if not _valid(c) or c is None or c < 1:
        return _RuleResult(None, "分批止盈：口數缺值，無法判定")
    if c < 2:
        return _RuleResult("HOLD", "分批止盈：持有不足 2 口，不分批")
    upper = (
        f"；已達 +{LONG_CALL_PARTIAL_TP_UPPER_PCT:.0f}% 區間上端"
        if pnl >= LONG_CALL_PARTIAL_TP_UPPER_PCT
        else ""
    )
    return _RuleResult(
        "CLOSE_HALF",
        f"分批止盈：損益 {pnl:+.1f}% ≥ {LONG_CALL_PARTIAL_TP_PCT:.0f}%{upper}，"
        f"平 {c // 2} 口鎖回部分本金",
    )


def _full_tp(inp: LongCallPositionInputs, pnl: Optional[float]) -> list[_RuleResult]:
    out: list[_RuleResult] = []
    if pnl is None:
        out.append(_RuleResult(None, f"全數止盈（損益）：{_NO_QUOTE}"))
    elif pnl >= LONG_CALL_FULL_TP_PCT:
        out.append(
            _RuleResult(
                "CLOSE_ALL",
                f"全數止盈：損益 {pnl:+.1f}% ≥ {LONG_CALL_FULL_TP_PCT:.0f}%",
            )
        )
    spot, wall, pain = inp.spot, inp.call_wall, inp.max_pain
    if not (_positive(spot) and _positive(wall)):
        out.append(
            _RuleResult(
                None, "全數止盈（CallWall）：現價或 CallWall 缺值或無效，無法判定"
            )
        )
    else:
        assert spot is not None and wall is not None
        if spot >= wall:
            out.append(
                _RuleResult(
                    "CLOSE_ALL",
                    f"全數止盈：正股 {spot:.2f} 觸及 CallWall {wall:.2f}",
                )
            )
    if not (_positive(spot) and _positive(pain)):
        out.append(
            _RuleResult(None, "全數止盈（Max Pain）：痛點或現價缺值或無效，無法判定")
        )
    else:
        assert spot is not None and pain is not None
        prem = (spot - pain) / pain * 100.0
        if prem >= LONG_CALL_MAX_PAIN_HOT_PREMIUM_PCT:
            out.append(
                _RuleResult(
                    "CLOSE_ALL",
                    f"全數止盈：Max Pain 過熱，現價相對痛點溢價 {prem:+.1f}% ≥ "
                    f"{LONG_CALL_MAX_PAIN_HOT_PREMIUM_PCT:.0f}%",
                )
            )
    return out


def evaluate_long_call_exit(inp: LongCallPositionInputs) -> LongCallExitDecision:
    """逐規則評估，取已確定觸發者中最嚴的動作；缺值規則只列理由、不壓制其他規則。"""
    pnl = premium_pnl_pct(inp.entry_premium, inp.mark_premium)
    results: list[_RuleResult] = [
        _hard_stop(pnl),
        _structure(inp),
        _time_stop(inp, pnl),
        _partial_tp(inp, pnl),
        *_full_tp(inp, pnl),
    ]
    fired = [r for r in results if r.fired in ("CLOSE_ALL", "CLOSE_HALF")]
    unknown = [r for r in results if r.fired is None]
    notes = [r.reason for r in results if r.fired == "HOLD" and r.reason]
    reasons = tuple(r.reason for r in fired) + tuple(r.reason for r in unknown)
    reasons += tuple(notes)

    action: Action
    if fired:
        action = max((r.fired for r in fired if r.fired), key=lambda a: _SEVERITY[a])
    elif unknown:
        action = "UNKNOWN"
    else:
        action = "HOLD"

    c = inp.contracts if _valid(inp.contracts) and inp.contracts is not None else 0
    if action == "CLOSE_ALL":
        close = max(int(c), 0)
        if close == 0:
            reasons += (
                "口數缺值、無效或不足 1 口，建議平倉口數為 0 口，請確認實際持倉口數",
            )
    elif action == "CLOSE_HALF":
        close = int(c) // 2
    else:
        close = 0
    schedule = any(r.schedule for r in fired)
    return LongCallExitDecision(action, close, reasons, schedule)


def next_first_round_window(
    now: datetime, is_trading_day: Callable[[date], bool]
) -> tuple[datetime, datetime]:
    """now 之後下一個交易日的首輪執行窗（ET 起訖）；naive 拒絕；找不到拋 ValueError。"""
    today = to_et(now).date()
    win = FIRST_ROUND_EXECUTION_WINDOW_ET
    for i in range(1, _SCHEDULE_LOOKAHEAD_DAYS + 1):
        d = today + timedelta(days=i)
        if is_trading_day(d):
            return (
                datetime.combine(d, win.start, tzinfo=ET_TZ),
                datetime.combine(d, win.end, tzinfo=ET_TZ),
            )
    raise ValueError(f"{_SCHEDULE_LOOKAHEAD_DAYS} 天內找不到下一個交易日")
