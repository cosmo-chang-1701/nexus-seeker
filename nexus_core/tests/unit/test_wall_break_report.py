"""GEX 牆突破推播事後走勢評估 (calibration.wall_break_report) 單元測試。"""

import asyncio
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import pytest

from calibration import wall_break_report as wbr
from calibration.__main__ import main

AS_OF = date(2027, 1, 1)


def _days(n: int) -> list[date]:
    out: list[date] = []
    d = date(2026, 1, 5)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _days(80)


def _series(step: float, base: float = 100.0) -> dict[date, float]:
    return {d: base * (1.0 + step) ** i for i, d in enumerate(DAYS)}


FLAT = _series(0.0)
UP = _series(0.01)
DOWN = _series(-0.01)


def _event(
    i: int = 0,
    symbol: str = "AAA",
    direction: str = "BREAKOUT",
    verdict: str = "CANDIDATE",
    t1_verdict: Optional[str] = None,
    t1_i: Optional[int] = None,
    trigger_kind: str = "CLOSE_BEYOND",
    close: float = 100.0,
) -> dict[str, Any]:
    return {
        "id": i,
        "symbol": symbol,
        "trade_date": DAYS[i].isoformat(),
        "direction": direction,
        "trigger_kind": trigger_kind,
        "bar_time": f"{DAYS[i].isoformat()} 10:00",
        "close": close,
        "verdict": verdict,
        "t1_trade_date": None if t1_i is None else DAYS[t1_i].isoformat(),
        "t1_verdict": t1_verdict,
    }


def _build(
    events: list[dict[str, Any]],
    closes: dict[str, Any],
    dispatches: Optional[list[dict[str, Any]]] = None,
    as_of: date = AS_OF,
) -> dict[str, Any]:
    return wbr.build_report(
        events,
        dispatches,
        {"VOO": FLAT, **closes},
        as_of=as_of,
        n_boot=100,
        seed=1,
    )


def _group(
    result: dict[str, Any],
    stage: str,
    group: str,
    direction: str = "BREAKOUT",
    horizon: int = 5,
) -> dict[str, Any]:
    for g in result["groups"]:
        if (g["stage"], g["group"], g["direction"], g["horizon"]) == (
            stage,
            group,
            direction,
            horizon,
        ):
            return dict(g)
    raise AssertionError("找不到分組")


def _pooled(result: dict[str, Any]) -> dict[str, Any]:
    return dict(result["verdicts"][-1])


@pytest.mark.parametrize("direction,sign", [("BREAKOUT", 1), ("BREAKDOWN", -1)])
def test_signed_excess_follows_direction(direction: str, sign: int) -> None:
    result = wbr.build_report(
        [_event(0, direction=direction)],
        None,
        {"VOO": _series(0.001), "AAA": UP},
        as_of=AS_OF,
        n_boot=50,
    )
    g = _group(result, "盤中", "CANDIDATE", direction)
    ret, bench = 1.01**5 - 1, 1.001**5 - 1
    assert g["mean_signed_ret"] == pytest.approx(sign * ret)
    assert g["mean_signed_excess"] == pytest.approx(sign * (ret - bench))
    assert g["ci95_signed_excess"] is None  # 單一交易日


def test_reference_date_per_stage() -> None:
    closes = dict(FLAT)
    closes[DAYS[6]] = 110.0  # 盤中 d0+5 = DAYS[6]；T+1 d0+5 = DAYS[7]
    closes[DAYS[7]] = 120.0
    result = _build([_event(1, t1_verdict="CONFIRMED", t1_i=2)], {"AAA": closes})
    assert _group(result, "盤中", "CANDIDATE")["mean_signed_ret"] == pytest.approx(0.1)
    assert _group(result, "T+1", "CONFIRMED")["mean_signed_ret"] == pytest.approx(0.2)


def test_missing_d0_bar_is_not_shifted() -> None:
    closes = {d: v for d, v in UP.items() if d != DAYS[3]}
    g = _group(_build([_event(3)], {"AAA": closes}), "盤中", "CANDIDATE")
    assert g["n"] == 0
    assert g["excluded"] == {"價格缺漏": 1}


@pytest.mark.parametrize("bad", [float("nan"), None, 0.0])
def test_bad_horizon_close_is_excluded_not_zero(bad: Optional[float]) -> None:
    closes: dict[date, Any] = dict(UP)
    closes[DAYS[5]] = bad
    g = _group(_build([_event(0)], {"AAA": closes}), "盤中", "CANDIDATE")
    assert g["n"] == 0
    assert g["mean_signed_excess"] is None
    assert g["excluded"] == {"價格缺漏": 1}


def test_bar_on_as_of_does_not_complete_window() -> None:
    result = _build([_event(0)], {"AAA": UP}, as_of=DAYS[5])
    assert _group(result, "盤中", "CANDIDATE")["excluded"] == {"視窗未滿": 1}
    assert _group(result, "盤中", "CANDIDATE", horizon=1)["n"] == 1
    assert result["calendar_last_date"] == DAYS[4].isoformat()


def test_d0_after_calendar_end_is_pending_not_missing() -> None:
    result = _build([_event(5)], {"AAA": UP}, as_of=DAYS[5])
    assert _group(result, "盤中", "CANDIDATE", horizon=1)["excluded"] == {"視窗未滿": 1}
    assert result["push_to_close"][0]["excluded"] == {"視窗未滿": 1}


def test_unavailable_symbol_and_benchmark() -> None:
    result = _build([_event(0)], {"AAA": None})
    assert _group(result, "盤中", "CANDIDATE")["excluded"] == {"價格不可得": 1}
    empty: tuple[Optional[dict[date, float]], ...] = (None, {})
    for voo in empty:
        with pytest.raises(ValueError, match="VOO"):
            wbr.build_report([], None, {"VOO": voo}, as_of=AS_OF)


def test_load_closes_maps_failure_and_empty_to_none() -> None:
    async def loader(symbol: str) -> Any:
        if symbol == "ERR":
            raise RuntimeError("boom")
        if symbol == "EMPTY":
            return pd.DataFrame()
        return pd.DataFrame(
            {"Close": [10.0, float("inf"), -1.0]},
            index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
        )

    out = asyncio.run(wbr.load_closes(["ERR", "EMPTY", "OK"], loader))
    assert out == {"ERR": None, "EMPTY": None, "OK": {date(2026, 1, 5): 10.0}}


def test_exclusions_are_counted() -> None:
    rows = [
        _event(0, t1_verdict="EXPIRED"),
        _event(1),
        _event(2, trigger_kind="WICK_REJECT", verdict="FAKE"),
        _event(3, t1_verdict="CONFIRMED"),
        _event(4, verdict="WEIRD", t1_verdict="ODD", t1_i=5),
    ]
    result = _build(rows, {"AAA": UP})
    cov = result["coverage"]
    assert cov["wick_reject"] == 1
    assert cov["close_beyond"] == 4
    assert cov["excluded"] == {
        "T+1：逾期": 1,
        "T+1：未結算": 1,
        "T+1：資料不一致": 1,
    }
    assert cov["errors"] == []
    assert _group(result, "盤中", "其他")["n"] == 1
    assert _group(result, "T+1", "其他")["n"] == 1
    assert _build([_event(0), _event(0)], {"AAA": UP})["coverage"]["errors"]


def _verdict_case(n: int, n_dates: int, closes: dict[date, float]) -> dict[str, Any]:
    rows = [_event(i % n_dates, symbol=f"S{i}") for i in range(n)]
    return _pooled(_build(rows, {f"S{i}": closes for i in range(n)}))


def test_verdict_boundaries() -> None:
    few = _verdict_case(29, 29, UP)
    assert few["verdict"] == wbr.VERDICT_INSUFFICIENT
    assert few["shortfall"] == {"events": 1, "dates": 0}
    narrow = _verdict_case(30, 19, UP)
    assert narrow["verdict"] == wbr.VERDICT_INSUFFICIENT
    assert narrow["shortfall"] == {"events": 0, "dates": 1}
    assert _verdict_case(30, 20, UP)["verdict"] == wbr.VERDICT_KEEP
    assert _verdict_case(30, 20, DOWN)["verdict"] == wbr.VERDICT_DROP
    assert _verdict_case(40, 1, UP)["verdict"] != wbr.VERDICT_KEEP


def test_verdict_mixed_is_undecided() -> None:
    rows = [_event(i, symbol="U" if i % 2 else "D") for i in range(30)]
    assert (
        _pooled(_build(rows, {"U": UP, "D": DOWN}))["verdict"] == wbr.VERDICT_UNDECIDED
    )


def test_single_date_has_no_ci() -> None:
    summary = {"n": 40, "n_dates": 25, "ci95_signed_excess": None}
    assert wbr._verdict(summary)["verdict"] == wbr.VERDICT_UNDECIDED
    nan = {**summary, "ci95_signed_excess": [float("nan"), float("nan")]}
    assert wbr._verdict(nan)["verdict"] == wbr.VERDICT_UNDECIDED


def test_pooled_counts_each_event_once() -> None:
    rows = [
        _event(i, symbol=f"S{i}", t1_verdict="CONFIRMED", t1_i=i + 1) for i in range(15)
    ]
    result = _build(rows, {f"S{i}": UP for i in range(15)})
    pooled = _pooled(result)
    assert (pooled["n"], pooled["n_dates"]) == (15, 15)
    assert pooled["verdict"] == wbr.VERDICT_INSUFFICIENT
    assert pooled["shortfall"] == {"events": 15, "dates": 5}
    assert [p["n"] for p in result["pooled"]] == [15, 15, 15]


def test_pooled_does_not_fall_back_and_uses_t1_only_events() -> None:
    closes = {d: v for d, v in UP.items() if d != DAYS[0]}
    rows = [
        _event(0, t1_verdict="CONFIRMED", t1_i=1),  # 盤中缺價，不退回 T+1
        _event(2, symbol="BBB", verdict="FAKE", t1_verdict="CONFIRMED", t1_i=3),
    ]
    result = _build(rows, {"AAA": closes, "BBB": UP})
    primary = result["pooled"][1]
    assert (primary["n"], primary["n_dates"]) == (1, 1)
    assert primary["excluded"] == {"價格缺漏": 1}


def test_non_calendar_date_inside_range_is_missing() -> None:
    row = {**_event(0), "trade_date": "2026-01-10"}  # 週六
    result = _build([row], {"AAA": UP})
    assert _group(result, "盤中", "CANDIDATE")["excluded"] == {"價格缺漏": 1}


def test_dispatches_before_earliest_event_are_beyond_retention() -> None:
    dispatches = [
        _dispatch(0, "WALL_BREAK_CLOSE_BEYOND"),
        _dispatch(0, "WALL_BREAK_CLOSE_BEYOND", at="10:01"),
        _dispatch(2, "WALL_BREAK_CLOSE_BEYOND"),
    ]
    rec = _build([_event(2)], {"AAA": UP}, dispatches)["reconciliation"]
    assert rec["beyond_retention"] == 1
    assert rec["actions"] == {"WALL_BREAK_CLOSE_BEYOND": {"matched": 1, "unmatched": 0}}


def test_non_overlap_selection() -> None:
    rows = [_event(i) for i in (0, 1, 4, 5, 9, 10)]
    result = _build(rows, {"AAA": UP})
    assert _pooled(result)["non_overlap"]["n"] == 3  # 0、5、10
    assert _pooled(result)["non_overlap"]["flag"] is None


def test_non_overlap_flags_opposite_sign() -> None:
    closes = dict(FLAT)
    closes[DAYS[5]] = 90.0  # d0=0：-10%
    closes[DAYS[6]] = 120.0  # d0=1：+20%
    sens = _pooled(_build([_event(0), _event(1)], {"AAA": closes}))["non_overlap"]
    assert sens["flag"] == "重疊敏感：方向相反"


def _dispatch(
    i: int,
    action: str,
    scenario: str = "TRUE_BREAKOUT",
    at: str = "10:00",
    price: Optional[float] = 100.0,
    symbol: str = "AAA",
) -> dict[str, Any]:
    return {
        "dispatched_at": f"{DAYS[i].isoformat()} {at}",
        "trade_date": DAYS[i].isoformat(),
        "symbol": symbol,
        "scenario": scenario,
        "action": action,
        "price": price,
    }


def test_reconciliation_with_p2_and_multi_user_dedupe() -> None:
    rows = [
        _event(0, t1_verdict="CONFIRMED", t1_i=1),
        _event(2, direction="BREAKDOWN"),
    ]
    dispatches = [
        _dispatch(0, "WALL_BREAK_CLOSE_BEYOND"),
        _dispatch(0, "WALL_BREAK_CLOSE_BEYOND", at="10:01"),
        _dispatch(1, "WALL_BREAK_T1_P2", "TRUE_BREAKOUT_T1_P2", at="10:30", price=50.0),
        _dispatch(1, "WALL_BREAK_T1_P2", "TRUE_BREAKOUT_T1_P2", at="10:10"),
        _dispatch(3, "WALL_BREAK_CLOSE_BEYOND"),
    ]
    result = _build(rows, {"AAA": FLAT}, dispatches)
    rec = result["reconciliation"]
    assert rec["actions"] == {
        "WALL_BREAK_CLOSE_BEYOND": {"matched": 1, "unmatched": 1},
        "WALL_BREAK_T1_P2": {"matched": 1, "unmatched": 0},
    }
    assert [m["direction"] for m in rec["pushed_without_dispatch"]] == ["BREAKDOWN"]
    t1 = [p for p in result["push_to_close"] if p["stage"] == "T+1"]
    assert t1[0]["n"] == 1
    assert t1[0]["mean_signed_ret"] == pytest.approx(0.0)  # 取最早一筆 (price=100)


def test_split_guard_and_bad_price() -> None:
    rows = [_event(0, close=1000.0), _event(1, close=float("nan")), _event(2)]
    (row,) = _build(rows, {"AAA": FLAT})["push_to_close"]
    assert row["n"] == 1
    assert row["excluded"] == {"價格口徑不符（疑似分割）": 1, "推播價缺值": 1}


def _make_db(path: Path, with_dispatch: bool) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE wall_break_events (id INTEGER, symbol TEXT, trade_date TEXT, "
            "direction TEXT, trigger_kind TEXT, bar_time TEXT, close REAL, "
            "verdict TEXT, t1_trade_date TEXT, t1_verdict TEXT)"
        )
        conn.execute(
            "INSERT INTO wall_break_events VALUES (1,'AAA','2026-01-05','BREAKOUT',"
            "'CLOSE_BEYOND','2026-01-05 10:00',100,'CANDIDATE',NULL,NULL)"
        )
        if with_dispatch:
            conn.execute(
                "CREATE TABLE notification_dispatch_log (dispatched_at TEXT, "
                "trade_date TEXT, channel TEXT, symbol TEXT, scenario TEXT, "
                "action TEXT, price REAL)"
            )
            for channel in ("alpha_wall_break", "other"):
                conn.execute(
                    "INSERT INTO notification_dispatch_log VALUES "
                    "('t','2026-01-05',?,'AAA','s','a',1.0)",
                    (channel,),
                )
        conn.commit()
    finally:
        conn.close()


def test_load_events_with_and_without_dispatch_table(tmp_path: Path) -> None:
    full, partial = tmp_path / "full.db", tmp_path / "partial.db"
    _make_db(full, True)
    _make_db(partial, False)
    events, dispatches = wbr.load_events(full)
    assert events[0]["symbol"] == "AAA"
    assert dispatches is not None and len(dispatches) == 1
    assert wbr.load_events(partial)[1] is None
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    with pytest.raises(sqlite3.OperationalError):
        wbr.load_events(empty)


def test_write_report_outputs_both_files(tmp_path: Path) -> None:
    result = _build([_event(0)], {"AAA": UP}, [])
    path = wbr.write_report(tmp_path, result)
    assert path.parent.name.startswith("wall-break-report_")
    assert json.loads(path.read_text(encoding="utf-8"))["seed"] == 1
    text = (path.parent / "report.md").read_text(encoding="utf-8")
    for heading in (
        "## 判讀",
        "## 各視窗分組",
        "## 排除筆數",
        "## 推播對帳",
        "## 限制",
    ):
        assert heading in text
    assert text.rstrip().endswith(wbr.FOOTER)


def test_cli_requires_snapshot_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["wall-break-report", "--force", "--out", str(tmp_path)]
    base += ["--cache-dir", str(tmp_path / "cache")]
    assert main(base) == 2
    assert "--snapshot-db" in capsys.readouterr().err
    assert main(base + ["--snapshot-db", "x.db", "--offline"]) == 2
    assert "不支援 --offline" in capsys.readouterr().err
