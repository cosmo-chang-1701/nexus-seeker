"""GEX 牆突破推播事後走勢評估 (`wall-break-report`，docs/architecture/05 §5.21)。

唯讀讀取 snapshot DB 的 `wall_break_events`／`notification_dispatch_log` 與日線收盤，
事後評估推播方向的走勢。只產出報告：不寫任何資料庫、不改參數、不改通知。
缺值一律排除並計數，絕不當作 0。
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from calibration import stats
from database.connection import connect_external_readonly

HORIZONS: tuple[int, ...] = (1, 5, 10)
PRIMARY_HORIZON = 5
MIN_EVENTS = 30
MIN_DATES = 20
BENCHMARK = "VOO"
SPLIT_GUARD: tuple[float, float] = (2 / 3, 1.5)
DEFAULT_BOOTSTRAP = 2000
DEFAULT_SEED = 7

VERDICT_INSUFFICIENT = "樣本不足（僅描述，不判讀）"
VERDICT_KEEP = "支持保留"
VERDICT_DROP = "不支持保留（人工審核）"
VERDICT_UNDECIDED = "無法判定"

REASON_UNAVAILABLE = "價格不可得"
REASON_MISSING = "價格缺漏"
REASON_PENDING = "視窗未滿"
REASON_SPLIT = "價格口徑不符（疑似分割）"
REASON_BAD_REF = "推播價缺值"

STAGE_INTRADAY = "盤中"
STAGE_T1 = "T+1"
PUSHED_GROUP: dict[str, str] = {STAGE_INTRADAY: "CANDIDATE", STAGE_T1: "CONFIRMED"}
GROUP_OTHER = "其他"
POOLED_NAME = "全部推播"
_DIRECTIONS: dict[str, int] = {"BREAKOUT": 1, "BREAKDOWN": -1}
_CHANNEL = "alpha_wall_break"
_ACTION_INTRADAY = "WALL_BREAK_CLOSE_BEYOND"
_ACTION_T1_PREFIX = "WALL_BREAK_T1"
_SENSITIVITY_FLAG = "重疊敏感：方向相反"
FOOTER = "本報告只供人工審核；推播或門檻的調整都必須另開 PR。"

LIMITATIONS: tuple[str, ...] = (
    "使用調整後日線收盤價。",
    "基準價為參考日 (d0) 收盤；推播價到當日收盤的變動僅作描述，不參與判讀。",
    "對 VOO 的超額報酬沒有扣除產業 beta。",
    "樣本涵蓋一段大盤下跌與反彈，不代表其他市況。",
    "事件表只保留 180 天。",
    "牆突破門檻皆為 PRE_CALIBRATION（未校準）。",
    "本報告不改變任何參數、推播或資料庫內容。",
)

Closes = dict[date, float]


def load_events(
    snapshot_db: Path,
) -> tuple[list[dict[str, Any]], Optional[list[dict[str, Any]]]]:
    """唯讀讀取事件表與派送紀錄；只有派送表不存在時第二項回傳 None。"""
    conn = connect_external_readonly(str(snapshot_db))
    try:
        conn.row_factory = sqlite3.Row
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, symbol, trade_date, direction, trigger_kind, bar_time, "
                "close, verdict, t1_trade_date, t1_verdict FROM wall_break_events"
            ).fetchall()
        ]
        dispatches: Optional[list[dict[str, Any]]]
        try:
            dispatches = [
                dict(r)
                for r in conn.execute(
                    "SELECT dispatched_at, trade_date, symbol, scenario, action, price "
                    "FROM notification_dispatch_log WHERE channel = ?",
                    (_CHANNEL,),
                ).fetchall()
            ]
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            dispatches = None
    finally:
        conn.close()
    return events, dispatches


def _valid_price(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out > 0 else None


async def load_closes(
    symbols: Sequence[str],
    loader: Optional[Callable[[str], Any]] = None,
) -> dict[str, Optional[Closes]]:
    """逐檔取日線收盤；抓取失敗或無資料為 None（價格不可得）。"""
    from calibration.macro_forward_report import load_prices

    out: dict[str, Optional[Closes]] = {}
    for sym in symbols:
        try:
            series = (await load_prices([sym], loader))[sym]
            closes = {d: float(v) for d, v in series if _valid_price(v) is not None}
        except Exception:
            closes = {}
        out[sym] = closes or None
    return out


@dataclass(frozen=True)
class _Event:
    stage: str
    group: str
    direction: str
    symbol: str
    d0: date
    event_close: Any
    intraday_pushed: bool = False  # 同一事件列盤中已是 CANDIDATE

    @property
    def in_pooled(self) -> bool:
        """「全部推播」每個事件只取最早的推播階段，不退回後面的階段。"""
        return self.pushed and not (self.stage == STAGE_T1 and self.intraday_pushed)

    @property
    def sign(self) -> int:
        return _DIRECTIONS[self.direction]

    @property
    def pushed(self) -> bool:
        return self.group == PUSHED_GROUP[self.stage]


@dataclass(frozen=True)
class _Obs:
    event: _Event
    i0: int
    signed_ret: float
    signed_excess: float


def _parse_date(value: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _bump(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _classify(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[_Event], dict[str, Any]]:
    """只取 CLOSE_BEYOND，拆成盤中與 T+1 兩階段事件；排除原因一律計數。"""
    excluded: dict[str, int] = {}
    errors: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    events: list[_Event] = []
    n_close = n_wick = n_other_kind = 0
    for row in rows:
        kind = row.get("trigger_kind")
        if kind == "WICK_REJECT":
            n_wick += 1
            continue
        if kind != "CLOSE_BEYOND":
            n_other_kind += 1
            continue
        n_close += 1
        symbol = str(row.get("symbol")).upper()
        direction = str(row.get("direction"))
        key = (symbol, str(row.get("trade_date")), direction)
        if key in seen:
            errors.append(f"CLOSE_BEYOND 事件重複：{'／'.join(key)}")
        seen.add(key)
        if direction not in _DIRECTIONS:
            _bump(excluded, "資料不一致（方向未知）")
            continue
        close = row.get("close")

        verdict = str(row.get("verdict"))
        d0 = _parse_date(row.get("trade_date"))
        if d0 is None:
            _bump(excluded, f"{STAGE_INTRADAY}：資料不一致")
        else:
            group = (
                verdict
                if verdict in ("CANDIDATE", "FAKE", "UNDETERMINED")
                else GROUP_OTHER
            )
            events.append(_Event(STAGE_INTRADAY, group, direction, symbol, d0, close))

        t1_verdict = row.get("t1_verdict")
        if t1_verdict is None:
            _bump(excluded, f"{STAGE_T1}：未結算")
            continue
        if t1_verdict == "EXPIRED":
            _bump(excluded, f"{STAGE_T1}：逾期")
            continue
        t1_date = _parse_date(row.get("t1_trade_date"))
        if t1_date is None:
            _bump(excluded, f"{STAGE_T1}：資料不一致")
            continue
        group = (
            str(t1_verdict)
            if t1_verdict in ("CONFIRMED", "FAKE", "UNDETERMINED")
            else GROUP_OTHER
        )
        events.append(
            _Event(
                STAGE_T1,
                group,
                direction,
                symbol,
                t1_date,
                close,
                intraday_pushed=verdict == PUSHED_GROUP[STAGE_INTRADAY],
            )
        )
    trade_dates = [
        d for d in (_parse_date(r.get("trade_date")) for r in rows) if d is not None
    ]
    coverage = {
        "earliest_trade_date": (min(trade_dates).isoformat() if trade_dates else None),
        "total_rows": len(rows),
        "close_beyond": n_close,
        "wick_reject": n_wick,
        "other_trigger_kind": n_other_kind,
        "excluded": excluded,
        "errors": errors,
    }
    return events, coverage


def _observe(
    event: _Event,
    horizon: int,
    calendar: Sequence[date],
    index: Mapping[date, int],
    voo: Closes,
    closes: Optional[Closes],
) -> tuple[Optional[_Obs], Optional[str]]:
    if not closes:
        return None, REASON_UNAVAILABLE
    if event.d0 > calendar[-1]:
        return None, REASON_PENDING
    i0 = index.get(event.d0)
    if i0 is None:
        return None, REASON_MISSING
    s0 = _valid_price(closes.get(event.d0))
    if s0 is None:
        return None, REASON_MISSING
    if i0 + horizon >= len(calendar):
        return None, REASON_PENDING
    end = calendar[i0 + horizon]
    s1 = _valid_price(closes.get(end))
    if s1 is None:
        return None, REASON_MISSING
    ret = s1 / s0 - 1.0
    bench = voo[end] / voo[event.d0] - 1.0
    return _Obs(event, i0, event.sign * ret, event.sign * (ret - bench)), None


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _finite_ci(lo: float, hi: float) -> Optional[list[float]]:
    return [lo, hi] if math.isfinite(lo) and math.isfinite(hi) else None


def _summarize(obs: Sequence[_Obs], n_boot: int, seed: int) -> dict[str, Any]:
    values = [o.signed_excess for o in obs]
    dates = [o.event.d0 for o in obs]
    n_dates = len(set(dates))
    ci: Optional[list[float]] = None
    # 單一叢集時 helper 回傳零寬度 CI，不得採用
    if n_dates >= 2:
        _, lo, hi = stats.clustered_bootstrap_mean(values, dates, n_boot, seed)
        ci = _finite_ci(lo, hi)
    wins = sum(1 for v in values if v > 0)
    n = len(values)
    return {
        "n": n,
        "n_dates": n_dates,
        "mean_signed_ret": _mean([o.signed_ret for o in obs]),
        "mean_signed_excess": _mean(values),
        "ci95_signed_excess": ci,
        "hit_rate": wins / n if n else None,
        "hit_rate_ci95": list(stats.wilson_interval(wins, n)) if n else None,
    }


def _verdict(summary: Mapping[str, Any]) -> dict[str, Any]:
    n, n_dates = int(summary["n"]), int(summary["n_dates"])
    if n < MIN_EVENTS or n_dates < MIN_DATES:
        return {
            "verdict": VERDICT_INSUFFICIENT,
            "shortfall": {
                "events": max(0, MIN_EVENTS - n),
                "dates": max(0, MIN_DATES - n_dates),
            },
        }
    ci = summary["ci95_signed_excess"]
    verdict = VERDICT_UNDECIDED
    if ci is not None and math.isfinite(ci[0]) and math.isfinite(ci[1]):
        if ci[0] > 0:
            verdict = VERDICT_KEEP
        elif ci[1] <= 0:
            verdict = VERDICT_DROP
    return {"verdict": verdict, "shortfall": None}


def _non_overlap(obs: Sequence[_Obs]) -> list[_Obs]:
    """同 (標的, 方向) 內，只保留與上一筆保留事件相隔 ≥ 主要視窗的事件。

    各分組列本身只含單一階段；「全部推播」列則跨階段一起挑選。
    """
    last: dict[tuple[str, str], int] = {}
    kept: list[_Obs] = []
    for o in sorted(obs, key=lambda x: x.i0):
        key = (o.event.symbol, o.event.direction)
        if key in last and o.i0 < last[key] + PRIMARY_HORIZON:
            continue
        last[key] = o.i0
        kept.append(o)
    return kept


def _sensitivity(obs: Sequence[_Obs]) -> dict[str, Any]:
    kept = _non_overlap(obs)
    main = _mean([o.signed_excess for o in obs])
    mean = _mean([o.signed_excess for o in kept])
    opposite = main is not None and mean is not None and main * mean < 0
    return {
        "n": len(kept),
        "mean_signed_excess": mean,
        "flag": _SENSITIVITY_FLAG if opposite else None,
    }


def _reconcile(
    events: Sequence[_Event],
    dispatches: Sequence[Mapping[str, Any]],
    earliest: Optional[date],
) -> tuple[dict[str, Any], dict[_Event, Mapping[str, Any]]]:
    """派送紀錄對帳；回傳 (摘要, 推播事件 → 最早一筆派送)。多使用者重複只算一次。"""
    pushed: dict[tuple[str, str, date, str], _Event] = {
        (e.stage, e.symbol, e.d0, e.direction): e for e in events if e.pushed
    }
    matched: dict[str, set[_Event]] = {}
    unmatched: dict[str, set[tuple[str, str, str]]] = {}
    first: dict[_Event, Mapping[str, Any]] = {}
    purged: set[tuple[str, str, str, str]] = set()
    ignored = 0
    for row in sorted(dispatches, key=lambda r: str(r.get("dispatched_at"))):
        action = str(row.get("action"))
        if action == _ACTION_INTRADAY:
            stage = STAGE_INTRADAY
        elif action.startswith(_ACTION_T1_PREFIX):
            stage = STAGE_T1
        else:
            ignored += 1
            continue
        direction = (
            "BREAKDOWN" if "BREAKDOWN" in str(row.get("scenario")) else "BREAKOUT"
        )
        symbol = str(row.get("symbol")).upper()
        day = _parse_date(row.get("trade_date"))
        # 早於最早事件日者，事件列可能已被保留期清除，不算對不上
        if day is not None and earliest is not None and day < earliest:
            purged.add((action, symbol, day.isoformat(), direction))
            continue
        event = pushed.get((stage, symbol, day, direction)) if day is not None else None
        if event is None:
            unmatched.setdefault(action, set()).add(
                (symbol, str(row.get("trade_date")), direction)
            )
            continue
        matched.setdefault(action, set()).add(event)
        first.setdefault(event, row)
    actions = {
        action: {
            "matched": len(matched.get(action, set())),
            "unmatched": len(unmatched.get(action, set())),
        }
        for action in sorted(set(matched) | set(unmatched))
    }
    missing = [
        {
            "stage": e.stage,
            "symbol": e.symbol,
            "d0": e.d0.isoformat(),
            "direction": e.direction,
        }
        for e in pushed.values()
        if e not in first
    ]
    return (
        {
            "actions": actions,
            "ignored_rows": ignored,
            "beyond_retention": len(purged),
            "pushed_without_dispatch": missing,
        },
        first,
    )


def _push_to_close(
    events: Sequence[_Event],
    first: Mapping[_Event, Mapping[str, Any]],
    index: Mapping[date, int],
    closes: Mapping[str, Optional[Closes]],
) -> list[dict[str, Any]]:
    """推播價→當日收盤（帶方向的原始報酬，僅描述）。"""
    buckets: dict[tuple[str, str, str], tuple[list[float], dict[str, int]]] = {}
    for e in events:
        if e.stage == STAGE_INTRADAY:
            ref_raw = e.event_close
        elif e.pushed and e in first:
            ref_raw = first[e].get("price")
        else:
            continue
        values, excluded = buckets.setdefault((e.stage, e.group, e.direction), ([], {}))
        series = closes.get(e.symbol)
        if not series:
            _bump(excluded, REASON_UNAVAILABLE)
            continue
        if index and e.d0 > max(index):
            _bump(excluded, REASON_PENDING)
            continue
        s0 = _valid_price(series.get(e.d0)) if e.d0 in index else None
        if s0 is None:
            _bump(excluded, REASON_MISSING)
            continue
        ref = _valid_price(ref_raw)
        if ref is None:
            _bump(excluded, REASON_BAD_REF)
            continue
        ratio = s0 / ref
        if not SPLIT_GUARD[0] <= ratio <= SPLIT_GUARD[1]:
            _bump(excluded, REASON_SPLIT)
            continue
        values.append(e.sign * (ratio - 1.0))
    return [
        {
            "stage": stage,
            "group": group,
            "direction": direction,
            "n": len(values),
            "mean_signed_ret": _mean(values),
            "excluded": excluded,
        }
        for (stage, group, direction), (values, excluded) in sorted(buckets.items())
    ]


def build_report(
    events: Sequence[Mapping[str, Any]],
    dispatches: Optional[Sequence[Mapping[str, Any]]],
    closes: Mapping[str, Optional[Closes]],
    *,
    as_of: date,
    n_boot: int = DEFAULT_BOOTSTRAP,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """純函式：`as_of`（含）之後的 K 棒一律不採用。"""
    voo: Closes = {
        d: v
        for d, v in (closes.get(BENCHMARK) or {}).items()
        if d < as_of and _valid_price(v) is not None
    }
    if not voo:
        raise ValueError(f"基準 {BENCHMARK} 日線收盤不可得，無法產生報告")
    calendar = sorted(voo)
    index = {d: i for i, d in enumerate(calendar)}
    classified, coverage = _classify(events)

    keys = sorted({(e.stage, e.group, e.direction) for e in classified})
    observed: dict[tuple[str, str, str, int], list[_Obs]] = {}
    excluded: dict[tuple[str, str, str, int], dict[str, int]] = {}
    pooled_observed: dict[int, list[_Obs]] = {h: [] for h in HORIZONS}
    pooled_excluded: dict[int, dict[str, int]] = {h: {} for h in HORIZONS}
    for e in classified:
        for h in HORIZONS:
            key = (e.stage, e.group, e.direction, h)
            obs, reason = _observe(e, h, calendar, index, voo, closes.get(e.symbol))
            if obs is not None:
                observed.setdefault(key, []).append(obs)
                if e.in_pooled:
                    pooled_observed[h].append(obs)
            if reason is not None:
                _bump(excluded.setdefault(key, {}), reason)
                if e.in_pooled:
                    _bump(pooled_excluded[h], reason)

    groups: list[dict[str, Any]] = []
    verdicts: list[dict[str, Any]] = []
    for stage, group, direction in keys:
        pushed = group == PUSHED_GROUP[stage]
        for h in HORIZONS:
            obs_list = observed.get((stage, group, direction, h), [])
            row: dict[str, Any] = {
                "stage": stage,
                "group": group,
                "direction": direction,
                "horizon": h,
                "pushed": pushed,
                **_summarize(obs_list, n_boot, seed),
                "excluded": excluded.get((stage, group, direction, h), {}),
            }
            if pushed:
                control = observed.get((stage, "FAKE", direction, h), [])
                diff, lo, hi, _ = stats.clustered_bootstrap_diff(
                    [o.signed_excess for o in obs_list],
                    [o.event.d0 for o in obs_list],
                    [o.signed_excess for o in control],
                    [o.event.d0 for o in control],
                    n_boot,
                    seed,
                )
                row["vs_fake"] = {
                    "diff": diff if math.isfinite(diff) else None,
                    "ci95": _finite_ci(lo, hi),
                }
            groups.append(row)
            if pushed and h == PRIMARY_HORIZON:
                verdicts.append(
                    {
                        "name": f"{stage} {group} {direction}",
                        **{k: row[k] for k in ("n", "n_dates", "mean_signed_excess")},
                        "ci95_signed_excess": row["ci95_signed_excess"],
                        **_verdict(row),
                        "non_overlap": _sensitivity(obs_list),
                    }
                )

    pooled: dict[str, Any] = {}
    pooled_rows: list[dict[str, Any]] = []
    for h in HORIZONS:
        obs_list = pooled_observed[h]
        summary = _summarize(obs_list, n_boot, seed)
        pooled_rows.append({"horizon": h, **summary, "excluded": pooled_excluded[h]})
        if h == PRIMARY_HORIZON:
            pooled = {
                "name": POOLED_NAME,
                **{k: summary[k] for k in ("n", "n_dates", "mean_signed_excess")},
                "ci95_signed_excess": summary["ci95_signed_excess"],
                **_verdict(summary),
                "non_overlap": _sensitivity(obs_list),
            }
    verdicts.append(pooled)

    reconciliation: Optional[dict[str, Any]] = None
    first: dict[_Event, Mapping[str, Any]] = {}
    if dispatches is not None:
        reconciliation, first = _reconcile(
            classified, dispatches, _parse_date(coverage["earliest_trade_date"])
        )

    return {
        "as_of": as_of.isoformat(),
        "calendar_last_date": calendar[-1].isoformat(),
        "coverage": coverage,
        "constants": {
            "horizons": list(HORIZONS),
            "primary_horizon": PRIMARY_HORIZON,
            "min_events": MIN_EVENTS,
            "min_dates": MIN_DATES,
            "benchmark": BENCHMARK,
            "split_guard": list(SPLIT_GUARD),
        },
        "n_boot": n_boot,
        "seed": seed,
        "verdicts": verdicts,
        "groups": groups,
        "pooled": pooled_rows,
        "reconciliation": reconciliation,
        "push_to_close": _push_to_close(classified, first, index, closes),
        "limitations": list(LIMITATIONS),
    }


def _pct(value: Any) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value * 100:+.2f}%"


def _ci(value: Any) -> str:
    return "—" if value is None else f"[{_pct(value[0])}, {_pct(value[1])}]"


def _reasons(counts: Mapping[str, int]) -> str:
    return "、".join(f"{k} {v}" for k, v in sorted(counts.items())) or "—"


def render_markdown(result: Mapping[str, Any]) -> str:
    cov = result["coverage"]
    lines = [
        "# GEX 牆突破推播事後走勢評估",
        "",
        f"- 評估日：{result['as_of']}（日曆最後一日 {result['calendar_last_date']}）",
        f"- 事件列 {cov['total_rows']}：CLOSE_BEYOND {cov['close_beyond']}、"
        f"WICK_REJECT {cov['wick_reject']}（不評估）、"
        f"其他觸發類型 {cov['other_trigger_kind']}",
        f"- bootstrap {result['n_boot']} 次、seed {result['seed']}",
    ]
    lines += [f"- ⚠️ {err}" for err in cov["errors"]]
    lines += [
        "",
        f"## 判讀（推播組與全部推播，{PRIMARY_HORIZON} 日對 VOO 帶方向超額）",
        "",
        "| 分組 | n | 交易日數 | 平均超額 | 95% CI | 判讀 | 尚缺 | 非重疊 n | 非重疊平均 | 註記 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for v in result["verdicts"]:
        short = v["shortfall"]
        shortfall = f"事件 {short['events']}、交易日 {short['dates']}" if short else "—"
        sens = v["non_overlap"]
        lines.append(
            f"| {v['name']} | {v['n']} | {v['n_dates']} "
            f"| {_pct(v['mean_signed_excess'])} | {_ci(v['ci95_signed_excess'])} "
            f"| {v['verdict']} | {shortfall} | {sens['n']} "
            f"| {_pct(sens['mean_signed_excess'])} | {sens['flag'] or '—'} |"
        )
    lines += [
        "",
        "## 各視窗分組",
        "",
        "| 分組 | 視窗 | n | 交易日數 | 平均報酬 | 平均超額 | 95% CI | 勝率 | 對 FAKE 差（僅描述） |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    rows = [
        (f"{g['stage']} {g['group']} {g['direction']}", g) for g in result["groups"]
    ] + [(POOLED_NAME, g) for g in result["pooled"]]
    for name, g in rows:
        hit = "—" if g["hit_rate"] is None else f"{g['hit_rate'] * 100:.1f}%"
        diff = g.get("vs_fake")
        diff_text = f"{_pct(diff['diff'])} {_ci(diff['ci95'])}" if diff else "—"
        lines.append(
            f"| {name} | {g['horizon']} | {g['n']} | {g['n_dates']} "
            f"| {_pct(g['mean_signed_ret'])} | {_pct(g['mean_signed_excess'])} "
            f"| {_ci(g['ci95_signed_excess'])} | {hit} | {diff_text} |"
        )
    lines += [
        "",
        "## 排除筆數",
        "",
        f"- 事件層級：{_reasons(cov['excluded'])}",
        "",
        "| 分組 | 視窗 | 排除原因 |",
        "|---|---|---|",
    ]
    lines += [
        f"| {name} | {g['horizon']} | {_reasons(g['excluded'])} |"
        for name, g in rows
        if g["excluded"]
    ]
    lines += ["", "## 推播對帳", ""]
    rec = result["reconciliation"]
    if rec is None:
        lines.append("- 快照沒有派送紀錄表，略過對帳。")
    else:
        lines += ["| action | 對得上事件 | 對不上 |", "|---|---|---|"]
        lines += [
            f"| `{action}` | {c['matched']} | {c['unmatched']} |"
            for action, c in rec["actions"].items()
        ]
        lines += [
            "",
            f"- 判定應推播但沒有派送紀錄的事件：{len(rec['pushed_without_dispatch'])}",
            f"- 未列入對帳的其他派送列：{rec['ignored_rows']}",
            f"- 超出事件保留期（早於最早事件日，不列入對帳）：{rec['beyond_retention']}",
        ]
    lines += [
        "",
        "## 推播價→當日收盤（僅描述）",
        "",
        "| 分組 | n | 平均帶方向報酬 | 排除 |",
        "|---|---|---|---|",
    ]
    lines += [
        f"| {p['stage']} {p['group']} {p['direction']} | {p['n']} "
        f"| {_pct(p['mean_signed_ret'])} | {_reasons(p['excluded'])} |"
        for p in result["push_to_close"]
    ]
    lines += ["", "## 限制", ""]
    lines += [f"- {item}" for item in result["limitations"]]
    lines += ["", FOOTER, ""]
    return "\n".join(lines)


def write_report(out_dir: Path, result: dict[str, Any]) -> Path:
    """輸出 {out_dir}/calibration/wall-break-report_{stamp}/（寫檔集中在 report.py）。"""
    from calibration.report import write_study_report

    return write_study_report(
        out_dir, "wall-break-report", result, markdown=render_markdown(result)
    )
