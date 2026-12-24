"""30D 滾動回撤守門的純邏輯：現金流中性淨值指數、回撤讀值與燈號狀態機。

無 I/O、無 DB、無時鐘；交易日曆由呼叫端注入。

指數只採用 `positions_json.mdd.v == 1` 且 `ok` 的 NAV 列。相鄰兩列的報酬為
Σ 前列股數 × 前列收盤 × 本列個股報酬 ÷ 前列 NAV；個股報酬取自同一次抓取的日線
序列（同一還原口徑），因此入金 / 提領 / 股票分割都不會被算成損益。任何缺值一律
回傳 None（不轉換狀態），絕不當 0。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Callable, Mapping, Optional, Sequence

from market_analysis.downside_monitor import NavSnapshot
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

MDD_WINDOW_SIZE = 30
MDD_YELLOW_DD = REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd
MDD_RED_DD = REGIME_PROFILE_CONSERVATIVE.mdd_red_dd
MDD_EPS = 1e-12
RED_LOCKOUT_TRADING_DAYS = 3
MDD_MIN_LIVE_COVERAGE = 0.8

STATE_NORMAL = "NORMAL"
STATE_YELLOW = "YELLOW_COOLDOWN"
STATE_RED = "RED_LOCKOUT"
MDD_STATES = frozenset({STATE_NORMAL, STATE_YELLOW, STATE_RED})

EVENT_YELLOW_ENTERED = "YELLOW_ENTERED"
EVENT_RED_ENTERED = "RED_ENTERED"
EVENT_YELLOW_RELEASED = "YELLOW_RELEASED"
EVENT_RED_RELEASED = "RED_RELEASED"

PENDING_YELLOW = "YELLOW"
PENDING_RED = "RED"

MDD_FIELD_NAME = "🛡️ 30D 滾動回撤守門"
MDD_LEVEL_LABELS = {
    STATE_NORMAL: "正常",
    STATE_YELLOW: "黃燈降檔 首段 15 股・單槽",
    STATE_RED: "紅燈鎖定",
}
_INSUFFICIENT = "資料不足（NAV 快照少於 2 筆）"
# 往回找交易日的日曆天上限（30 個交易日約 45 天）
_MAX_LOOKBACK_DAYS = 90

TradingDayPredicate = Callable[[date], bool]


@dataclass(frozen=True)
class MddThresholds:
    """燈號門檻（≤ 0 的小數）；`red_dd` 同時是紅燈再武裝線。"""

    yellow_dd: float
    red_dd: float


CONSERVATIVE_THRESHOLDS = MddThresholds(MDD_YELLOW_DD, MDD_RED_DD)


def thresholds_for(profile: RegimeRiskProfile) -> MddThresholds:
    return MddThresholds(profile.mdd_yellow_dd, profile.mdd_red_dd)


@dataclass(frozen=True)
class MddSnapshot(NavSnapshot):
    """帶有 `positions_json.mdd` 資料的 NAV 快照。"""

    ok: bool = False
    base_date: Optional[str] = None
    returns: Mapping[str, float] = field(default_factory=dict)
    cash_unset: bool = False
    open_options: bool = False


@dataclass(frozen=True)
class DrawdownReading:
    as_of: str
    dd: float
    peak_index: float
    current_index: float
    current_nav: Optional[float]
    window_values: int
    intraday: bool
    # 從窗口內最近一筆零部位快照起算的回撤（僅黃燈使用）；無零部位快照為 None
    yellow_dd: Optional[float] = None


@dataclass(frozen=True)
class MddState:
    state: str
    red_armed: bool
    red_lockout_trigger_date: Optional[date]
    red_lockout_until: Optional[date]
    red_lockout_remaining_trading_days: int
    peak_index: Optional[float]
    last_dd: Optional[float]
    last_eval_trade_date: Optional[date]
    pending_push: Optional[str] = None


INITIAL_MDD_STATE = MddState(STATE_NORMAL, True, None, None, 0, None, None, None)


@dataclass(frozen=True)
class MddTransition:
    state: MddState
    events: tuple[str, ...]
    changed: bool


@dataclass(frozen=True)
class MddView:
    state: str
    stored_state: str
    red_armed: bool
    red_lockout_until: Optional[date]
    remaining_trading_days: int
    last_dd: Optional[float]
    # None 代表從未評估，呼叫端不得把它當成健康的 NORMAL
    last_eval_trade_date: Optional[date] = None


def _finite(x: object) -> Optional[float]:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        value = float(x)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _positive(x: object) -> Optional[float]:
    value = _finite(x)
    return value if value is not None and value > 0.0 else None


# ---------------------------------------------------------------------------
# 交易日曆
# ---------------------------------------------------------------------------


def nth_trading_day_after(
    day: date, n: int, is_trading_day: TradingDayPredicate, max_lookahead: int = 30
) -> date:
    found = 0
    for offset in range(1, max_lookahead + 1):
        candidate = day + timedelta(days=offset)
        if is_trading_day(candidate):
            found += 1
            if found == n:
                return candidate
    raise ValueError(f"{day} 之後 {max_lookahead} 天內找不到第 {n} 個交易日")


def trading_days_between(
    start_exclusive: date, end_inclusive: date, is_trading_day: TradingDayPredicate
) -> int:
    count = 0
    day = start_exclusive + timedelta(days=1)
    while day <= end_inclusive:
        if is_trading_day(day):
            count += 1
        day += timedelta(days=1)
    return count


def previous_trading_day(day: date, is_trading_day: TradingDayPredicate) -> date:
    for offset in range(1, _MAX_LOOKBACK_DAYS + 1):
        candidate = day - timedelta(days=offset)
        if is_trading_day(candidate):
            return candidate
    raise ValueError(f"{day} 之前找不到交易日")


def window_start(today: date, is_trading_day: TradingDayPredicate) -> date:
    """含 `today` 往回數第 `MDD_WINDOW_SIZE` 個交易日。"""
    found = 0
    for offset in range(_MAX_LOOKBACK_DAYS):
        candidate = today - timedelta(days=offset)
        if is_trading_day(candidate):
            found += 1
            if found == MDD_WINDOW_SIZE:
                return candidate
    raise ValueError(f"{today} 往回找不到 {MDD_WINDOW_SIZE} 個交易日")


# ---------------------------------------------------------------------------
# 淨值指數與回撤
# ---------------------------------------------------------------------------


def nav_index_series(
    snapshots: Sequence[MddSnapshot],
) -> Optional[list[tuple[str, float]]]:
    ordered = sorted((s for s in snapshots if s.ok), key=lambda s: s.date)
    if not ordered:
        return None
    index = 1.0
    out = [(ordered[0].date, index)]
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.base_date != prev.date:
            return None
        nav = _positive(prev.nav)
        if nav is None:
            return None
        pnl = 0.0
        for sym, raw_qty in prev.shares.items():
            qty = _finite(raw_qty)
            if qty is None:
                return None
            if qty == 0.0:
                continue
            close = _positive(prev.closes.get(sym))
            ret = _finite(cur.returns.get(sym))
            if close is None or ret is None:
                return None
            pnl += qty * close * ret
        r = _finite(pnl / nav)
        if r is None or r <= -1.0:
            return None
        index *= 1.0 + r
        out.append((cur.date, index))
    return out


def rolling_drawdown(values: Sequence[float]) -> Optional[tuple[float, float]]:
    """回傳 `(dd, peak)`；少於 2 個值或任一值非有限正數時為 None。"""
    if len(values) < 2 or any(_positive(v) is None for v in values):
        return None
    peak = float(max(values))
    return float(values[-1]) / peak - 1.0, peak


def is_flat_snapshot(snap: MddSnapshot, cash_equivalents: frozenset[str]) -> bool:
    """沒有未平倉期權，且除現金等價物外沒有任何非零部位；數量非有限值一律不算零部位。"""
    if snap.open_options:
        return False
    for sym, raw_qty in snap.shares.items():
        qty = _finite(raw_qty)
        if qty is None or (qty != 0.0 and sym.upper() not in cash_equivalents):
            return False
    return True


def _yellow_drawdown(
    window: Sequence[MddSnapshot],
    values: Sequence[float],
    cash_equivalents: frozenset[str],
) -> Optional[float]:
    """從最近一筆零部位快照起算的回撤；`values` 可比 `window` 多一個盤中即時值。"""
    for i in range(len(window) - 1, -1, -1):
        if is_flat_snapshot(window[i], cash_equivalents):
            return float(values[-1]) / float(max(values[i:])) - 1.0
    return None


def eod_reading(
    snapshots: Sequence[MddSnapshot],
    today: date,
    is_trading_day: TradingDayPredicate,
    *,
    cash_equivalents: Optional[frozenset[str]] = None,
) -> Optional[DrawdownReading]:
    start = window_start(today, is_trading_day).isoformat()
    end = today.isoformat()
    window = sorted(
        (s for s in snapshots if s.ok and start <= s.date <= end),
        key=lambda s: s.date,
    )
    index = nav_index_series(window)
    if index is None:
        return None
    values = [v for _, v in index]
    result = rolling_drawdown(values)
    if result is None:
        return None
    last = window[-1]
    return DrawdownReading(
        as_of=last.date,
        dd=result[0],
        peak_index=result[1],
        current_index=values[-1],
        current_nav=_positive(last.nav),
        window_values=len(values),
        intraday=False,
        yellow_dd=(
            None
            if cash_equivalents is None
            else _yellow_drawdown(window, values, cash_equivalents)
        ),
    )


def intraday_reading(
    snapshots: Sequence[MddSnapshot],
    quotes: Mapping[str, tuple[float, float]],
    today: str,
    cash_equivalents: frozenset[str],
    is_trading_day: TradingDayPredicate,
) -> Optional[DrawdownReading]:
    """`quotes[sym] = (現價, 報價源的前收)`；以兩者比值計酬，免疫股票分割。"""
    today_date = date.fromisoformat(today)
    start = window_start(today_date, is_trading_day).isoformat()
    kept = sorted(
        (s for s in snapshots if s.ok and start <= s.date < today),
        key=lambda s: s.date,
    )
    index = nav_index_series(kept)
    if index is None:
        return None
    base = kept[-1]
    if base.date != previous_trading_day(today_date, is_trading_day).isoformat():
        return None
    nav = _positive(base.nav)
    if nav is None:
        return None
    total = covered = pnl = 0.0
    for sym, raw_qty in base.shares.items():
        qty = _finite(raw_qty)
        if qty is None:
            return None
        if qty == 0.0:
            continue
        close = _positive(base.closes.get(sym))
        if close is None:
            return None
        weight = abs(qty * close)
        total += weight
        quote = quotes.get(sym)
        live = _positive(quote[0]) if quote is not None else None
        prev_close = _positive(quote[1]) if quote is not None else None
        if live is not None and prev_close is not None:
            pnl += qty * close * (live / prev_close - 1.0)
            covered += weight
        elif sym in cash_equivalents:
            covered += weight
    coverage = covered / total if total > 0.0 else 1.0
    if not math.isfinite(coverage) or coverage < MDD_MIN_LIVE_COVERAGE - MDD_EPS:
        return None
    r = _finite(pnl / nav)
    if r is None or r <= -1.0:
        return None
    values = [v for _, v in index]
    values.append(values[-1] * (1.0 + r))
    result = rolling_drawdown(values)
    if result is None:
        return None
    return DrawdownReading(
        as_of=today,
        dd=result[0],
        peak_index=result[1],
        current_index=values[-1],
        current_nav=nav * (1.0 + r),
        window_values=len(values),
        intraday=True,
        yellow_dd=_yellow_drawdown(kept, values, cash_equivalents),
    )


# ---------------------------------------------------------------------------
# 狀態機
# ---------------------------------------------------------------------------


def evaluate_mdd(
    prev: MddState,
    reading: Optional[DrawdownReading],
    trade_date: date,
    *,
    eod: bool,
    is_trading_day: TradingDayPredicate,
    thresholds: MddThresholds = CONSERVATIVE_THRESHOLDS,
    flat_account: bool = False,
) -> MddTransition:
    """`flat_account` 僅在無讀值的收盤評估使用：已無部位時解除黃燈。"""
    s = prev
    events: list[str] = []

    def _done() -> MddTransition:
        return MddTransition(s, tuple(events), s != prev)

    if reading is not None and _finite(reading.dd) is None:
        reading = None

    # 紅燈鎖定期滿：只有收盤評估能解除
    if (
        s.state == STATE_RED
        and s.red_lockout_until is not None
        and trade_date > s.red_lockout_until
    ):
        if not eod:
            return _done()
        s = replace(
            s,
            state=STATE_YELLOW,
            red_armed=False,
            red_lockout_trigger_date=None,
            red_lockout_until=None,
            red_lockout_remaining_trading_days=0,
        )
        events.append(EVENT_RED_RELEASED)

    if s.state == STATE_RED:
        if eod:
            if s.red_lockout_until is None:
                raise ValueError("紅燈鎖定狀態缺少解除日期")
            s = replace(
                s,
                red_lockout_remaining_trading_days=trading_days_between(
                    trade_date, s.red_lockout_until, is_trading_day
                ),
                last_eval_trade_date=trade_date,
            )
            if reading is not None:
                s = replace(s, last_dd=reading.dd, peak_index=reading.peak_index)
        return _done()

    if reading is None:
        if eod:
            if flat_account and s.state == STATE_YELLOW:
                s = replace(
                    s,
                    state=STATE_NORMAL,
                    pending_push=(
                        None if s.pending_push == PENDING_YELLOW else s.pending_push
                    ),
                )
                events.append(EVENT_YELLOW_RELEASED)
            s = replace(s, last_eval_trade_date=trade_date)
        return _done()

    dd = reading.dd
    # 黃燈進出改看零部位快照起算的回撤；紅燈一律看完整 30D 回撤
    yellow = _finite(reading.yellow_dd)
    ydd = dd if yellow is None else yellow
    if eod and not s.red_armed and dd > thresholds.red_dd + MDD_EPS:
        s = replace(s, red_armed=True)

    if s.red_armed and dd <= thresholds.red_dd + MDD_EPS:
        until = nth_trading_day_after(
            trade_date, RED_LOCKOUT_TRADING_DAYS, is_trading_day
        )
        s = replace(
            s,
            state=STATE_RED,
            red_armed=False,
            red_lockout_trigger_date=trade_date,
            red_lockout_until=until,
            red_lockout_remaining_trading_days=trading_days_between(
                trade_date, until, is_trading_day
            ),
            pending_push=PENDING_RED,
        )
        events.append(EVENT_RED_ENTERED)
    elif s.state == STATE_NORMAL and ydd <= thresholds.yellow_dd + MDD_EPS:
        # 尚未送達的紅燈推播不得被黃燈覆蓋
        s = replace(
            s,
            state=STATE_YELLOW,
            pending_push=(
                PENDING_RED if s.pending_push == PENDING_RED else PENDING_YELLOW
            ),
        )
        events.append(EVENT_YELLOW_ENTERED)
    elif eod and s.state == STATE_YELLOW and ydd >= -MDD_EPS:
        s = replace(
            s,
            state=STATE_NORMAL,
            # 完整回撤仍在紅燈線以下時不得強制武裝，否則下一次評估立即紅燈
            red_armed=s.red_armed or dd > thresholds.red_dd + MDD_EPS,
            pending_push=(None if s.pending_push == PENDING_YELLOW else s.pending_push),
        )
        events.append(EVENT_YELLOW_RELEASED)

    s = replace(s, last_dd=dd, peak_index=reading.peak_index)
    if eod:
        s = replace(s, last_eval_trade_date=trade_date)
    return _done()


def effective_view(
    stored: MddState, today: date, is_trading_day: TradingDayPredicate
) -> MddView:
    last_dd = _finite(stored.last_dd)
    if stored.state == STATE_RED:
        trigger = stored.red_lockout_trigger_date
        until = stored.red_lockout_until
        if trigger is None or until is None:
            raise ValueError("紅燈鎖定狀態缺少觸發日或解除日")
        if today > until:
            return MddView(
                STATE_YELLOW,
                STATE_RED,
                False,
                None,
                0,
                last_dd,
                stored.last_eval_trade_date,
            )
        first = max(today, trigger + timedelta(days=1))
        remaining = trading_days_between(
            first - timedelta(days=1), until, is_trading_day
        )
        return MddView(
            STATE_RED,
            STATE_RED,
            stored.red_armed,
            until,
            remaining,
            last_dd,
            stored.last_eval_trade_date,
        )
    return MddView(
        stored.state,
        stored.state,
        stored.red_armed,
        stored.red_lockout_until,
        0,
        last_dd,
        stored.last_eval_trade_date,
    )


# ---------------------------------------------------------------------------
# 呈現
# ---------------------------------------------------------------------------


def mdd_level_label(
    view: MddView, *, yellow_label: str = MDD_LEVEL_LABELS[STATE_YELLOW]
) -> str:
    if view.state == STATE_RED:
        return f"{MDD_LEVEL_LABELS[STATE_RED]}（剩 {view.remaining_trading_days} 個交易日）"
    if view.state == STATE_YELLOW:
        return yellow_label
    return MDD_LEVEL_LABELS[view.state]


def format_mdd_report_field(
    view: Optional[MddView],
    reading: Optional[DrawdownReading],
    *,
    cash_unset: bool = False,
    latest_closed_date: Optional[date] = None,
    thresholds: MddThresholds = CONSERVATIVE_THRESHOLDS,
    yellow_label: str = MDD_LEVEL_LABELS[STATE_YELLOW],
) -> tuple[str, str, bool]:
    if reading is not None:
        dd = reading.dd
        nav = reading.current_nav
        peak = (
            f"${nav / (1.0 + dd):,.2f}"
            if nav is not None and 1.0 + dd > 0.0
            else "缺值"
        )
        dd_text = f"{dd * 100:.2f}%"
        yellow = f"{(dd - thresholds.yellow_dd) * 100:+.2f}%"
        red = f"{(dd - thresholds.red_dd) * 100:+.2f}%"
    else:
        dd_text = peak = yellow = red = _INSUFFICIENT

    if view is None:
        level = "讀取失敗（新倉推播暫停，fail-closed）"
    elif cash_unset:
        level = "現金儲備未設定，MDD 守門停用"
    else:
        level = mdd_level_label(view, yellow_label=yellow_label)

    lines = [
        f"30D 回撤：{dd_text}",
        f"30D 峰值淨值：{peak}",
        f"距 {thresholds.yellow_dd * 100:.1f}% 黃燈安全空間：{yellow}",
        f"距 {thresholds.red_dd * 100:.1f}% 紅燈安全空間：{red}",
        f"目前 MDD 等級：{level}",
    ]
    if reading is not None:
        line = (
            f"資料日期：{reading.as_of}（{'盤中即時' if reading.intraday else '收盤'}）"
        )
        if (
            latest_closed_date is not None
            and not reading.intraday
            and reading.as_of < latest_closed_date.isoformat()
        ):
            line += "（資料過舊）"
        lines.append(line)
    return MDD_FIELD_NAME, "\n".join(lines), False
