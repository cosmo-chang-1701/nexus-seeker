"""services/mdd_guard_service.py 唯讀介面，與收盤任務到回撤讀值的整合測試。"""

import json
from datetime import date
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import database
from market_analysis.mdd_guard import DrawdownReading, eod_reading, intraday_reading
from services import downside_risk_service as dsvc
from services import mdd_guard_service as svc

D0, D1, D2 = date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23)


def weekday(d: date) -> bool:
    return d.weekday() < 5


@pytest.mark.asyncio
async def test_no_row_is_normal(db_conn: Any) -> None:
    view = await svc.get_effective_mdd_view(6001, D0)
    assert view.state == "NORMAL"
    assert await svc.is_red_lockout_active(6001, D0) is False


@pytest.mark.asyncio
async def test_read_failure_is_fail_closed_and_report_never_raises() -> None:
    with (
        patch.object(svc, "load_mdd_state", side_effect=RuntimeError("boom")),
        patch.object(dsvc, "load_mdd_snapshots", side_effect=RuntimeError("boom")),
    ):
        assert await svc.is_red_lockout_active(6002, D0) is True
        _, value, _ = await svc.build_mdd_report_field(6002, D0)
    assert "讀取失敗" in value
    assert "資料不足" in value


# ---------------------------------------------------------------------------
# 收盤任務 → 指數
# ---------------------------------------------------------------------------


def _set_holding(db_conn: Any, uid: int, sym: str, qty: Optional[float]) -> None:
    db_conn.execute("DELETE FROM assets WHERE user_id = ? AND symbol = ?", (uid, sym))
    meta: dict[str, float] = {"avg_cost": 1.0}
    if qty is not None:
        meta["quantity"] = qty
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'HOLDING', ?)",
        (uid, sym, json.dumps(meta)),
    )
    db_conn.commit()


def _series(prices: dict[date, float]) -> pd.Series:
    history = {date(2026, 9, 18): next(iter(prices.values())), **prices}
    return pd.Series(
        list(history.values()),
        index=pd.DatetimeIndex([pd.Timestamp(d) for d in history]),
        dtype=float,
    )


async def _run(day: date, closes: dict[str, pd.Series]) -> None:
    bot = MagicMock()
    bot._is_leader_instance = True
    bot.queue_dm = AsyncMock()
    dsvc.clear_series_cache()
    with (
        patch.object(dsvc, "_fetch_closes", new=AsyncMock(return_value=closes)),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("market_time.is_market_open", return_value=False),
    ):
        await dsvc.run_daily_downside_job(bot, day)


def _reading(uid: int, today: date) -> Optional[DrawdownReading]:
    return eod_reading(dsvc.load_mdd_snapshots(uid), today, weekday)


def _mdd(db_conn: Any, uid: int, day: date) -> dict[str, Any]:
    row = db_conn.execute(
        "SELECT positions_json FROM portfolio_nav_daily "
        "WHERE user_id = ? AND date = ?",
        (uid, day.isoformat()),
    ).fetchone()
    assert row is not None
    result: dict[str, Any] = json.loads(row[0])["mdd"]
    return result


@pytest.mark.asyncio
async def test_sold_position_loss_stays_in_index(db_conn: Any) -> None:
    uid = 6101
    database.upsert_user_config(uid, cash_reserve=0.0)
    _set_holding(db_conn, uid, "AAA", 10)
    _set_holding(db_conn, uid, "BBB", 10)
    flat = _series({D0: 100.0, D1: 100.0})
    await _run(D0, {"AAA": _series({D0: 100.0}), "BBB": _series({D0: 100.0})})
    db_conn.execute("DELETE FROM assets WHERE user_id = ? AND symbol = 'BBB'", (uid,))
    db_conn.commit()
    await _run(D1, {"AAA": flat, "BBB": _series({D0: 100.0, D1: 90.0})})
    r = _reading(uid, D1)
    assert r is not None and r.dd == pytest.approx(-0.05)


@pytest.mark.asyncio
async def test_missing_base_bar_marks_not_ok_then_catches_up(db_conn: Any) -> None:
    uid = 6102
    database.upsert_user_config(uid, cash_reserve=0.0)
    _set_holding(db_conn, uid, "AAA", 10)
    await _run(D0, {"AAA": _series({D0: 100.0})})
    await _run(D1, {"AAA": _series({D1: 90.0})})  # 缺 base 日 K 棒
    assert _mdd(db_conn, uid, D1)["ok"] is False
    assert len(dsvc.load_nav_snapshots(uid)) == 2
    await _run(D2, {"AAA": _series({D0: 100.0, D1: 90.0, D2: 90.0})})
    assert _mdd(db_conn, uid, D2)["base_date"] == D0.isoformat()
    r = _reading(uid, D2)
    assert r is not None and r.dd == pytest.approx(-0.10)


@pytest.mark.asyncio
async def test_stale_last_bar_marks_not_ok(db_conn: Any) -> None:
    uid = 6103
    database.upsert_user_config(uid, cash_reserve=0.0)
    _set_holding(db_conn, uid, "AAA", 10)
    await _run(D0, {"AAA": _series({D0: 100.0})})
    await _run(D1, {"AAA": _series({D0: 100.0})})
    assert _mdd(db_conn, uid, D1)["ok"] is False
    assert _mdd(db_conn, uid, D1)["returns"] == {}


@pytest.mark.asyncio
async def test_full_liquidation_writes_cash_row(db_conn: Any) -> None:
    uid = 6104
    database.upsert_user_config(uid, cash_reserve=1_000.0)
    _set_holding(db_conn, uid, "AAA", 10)
    await _run(D0, {"AAA": _series({D0: 100.0})})
    db_conn.execute("DELETE FROM assets WHERE user_id = ?", (uid,))
    db_conn.commit()
    database.upsert_user_config(uid, cash_reserve=1_900.0)
    await _run(D1, {"AAA": _series({D0: 100.0, D1: 90.0})})
    last = dsvc.load_nav_snapshots(uid)[-1]
    assert (last.date, last.nav, dict(last.shares)) == (D1.isoformat(), 1_900.0, {})
    r = _reading(uid, D1)
    assert r is not None and r.dd == pytest.approx(-0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", [2, 10])
async def test_split_has_zero_drawdown(db_conn: Any, ratio: int) -> None:
    uid = 6105
    database.upsert_user_config(uid, cash_reserve=0.0)
    _set_holding(db_conn, uid, "AAA", 10)
    await _run(D0, {"AAA": _series({D0: 100.0})})
    price = 100.0 / ratio
    _set_holding(db_conn, uid, "AAA", 10 * ratio)
    # 分割後抓取的序列為同一還原口徑
    await _run(D1, {"AAA": _series({D0: price, D1: price})})
    r = _reading(uid, D1)
    assert r is not None and r.dd == pytest.approx(0.0)
    live = intraday_reading(
        dsvc.load_mdd_snapshots(uid),
        {"AAA": (price, price)},
        D2.isoformat(),
        frozenset(),
        weekday,
    )
    assert live is not None and live.dd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_legacy_rows_give_insufficient_data(db_conn: Any) -> None:
    uid = 6106
    for day, price in ((D0, 100.0), (D1, 50.0)):
        db_conn.execute(
            "INSERT INTO portfolio_nav_daily (user_id, date, nav, positions_json) "
            "VALUES (?, ?, ?, ?)",
            (
                uid,
                day.isoformat(),
                price,
                json.dumps({"shares": {"A": 1.0}, "closes": {"A": price}}),
            ),
        )
    db_conn.commit()
    assert dsvc.load_mdd_snapshots(uid) == []
    assert _reading(uid, D1) is None
    _, value, _ = await svc.build_mdd_report_field(uid, D1)
    assert "資料不足" in value
    assert "目前 MDD 等級：正常" in value


@pytest.mark.asyncio
async def test_report_shows_cash_unset(db_conn: Any) -> None:
    uid = 6107
    _set_holding(db_conn, uid, "AAA", 10)
    await _run(D0, {"AAA": _series({D0: 100.0})})
    assert _mdd(db_conn, uid, D0)["ok"] is False
    _, value, _ = await svc.build_mdd_report_field(uid, D0)
    assert "現金儲備未設定，MDD 守門停用" in value


# ---------------------------------------------------------------------------
# 回撤讀值判定（真實實作與測試資料庫）
# ---------------------------------------------------------------------------


def _nav_row(
    db_conn: Any, uid: int, day: date, *, base: Optional[date] = None, ok: bool = True
) -> None:
    payload: dict[str, Any] = {
        "shares": {},
        "closes": {},
        "mdd": {
            "v": 1,
            "ok": ok,
            "base_date": None if base is None else base.isoformat(),
            "returns": {},
            "cash_unset": False,
        },
    }
    db_conn.execute(
        "INSERT OR REPLACE INTO portfolio_nav_daily "
        "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
        (uid, day.isoformat(), 1000.0, json.dumps(payload)),
    )
    db_conn.commit()


@pytest.mark.asyncio
async def test_has_eod_reading_real_implementation(db_conn: Any) -> None:
    uid = 6101
    assert await svc.has_eod_reading(uid, D1) is False
    _nav_row(db_conn, uid, D0)
    # 只有一筆算不出回撤
    assert await svc.has_eod_reading(uid, D0) is False
    _nav_row(db_conn, uid, D1, base=D0)
    assert await svc.has_eod_reading(uid, D1) is True
    assert await svc.has_eod_reading(uid, D2) is False
    _nav_row(db_conn, uid, D2, base=D1, ok=False)
    assert await svc.has_eod_reading(uid, D2) is False


@pytest.mark.asyncio
async def test_last_eod_reading_date_skips_carried_values(db_conn: Any) -> None:
    uid = 6102
    assert await svc.last_eod_reading_date(uid, D2) is None
    _nav_row(db_conn, uid, D0)
    assert await svc.last_eod_reading_date(uid, D2) is None
    _nav_row(db_conn, uid, D1, base=D0)
    _nav_row(db_conn, uid, D2, base=D1, ok=False)
    assert await svc.last_eod_reading_date(uid, D2) == D1
    assert await svc.last_eod_reading_date(uid, D0) is None
