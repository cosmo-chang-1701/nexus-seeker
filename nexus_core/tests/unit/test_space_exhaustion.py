"""空間耗盡：純函式、日線快照與 v119 遷移／落庫。"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Generator
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from database import push_engine_state as push_state
from database.core import get_migrations
from market_analysis.push_engine import space_exhaustion as se
from market_analysis.push_engine.dte5_wall import Dte5Wall
from market_analysis.push_engine.sto_cap import StoCapRecord
from services import partial_profit_inputs_service as wall_inputs
from services import space_exhaustion_inputs_service as inputs

MODE = push_state.MODE_DRY_RUN
TODAY = date(2026, 12, 2)
PREV = date(2026, 12, 1)


def _cap(strike: float, expiry: str = "2026-12-11") -> StoCapRecord:
    return StoCapRecord(
        symbol="NVDA",
        expiry=expiry,
        strike=strike,
        detected_trade_date="2026-11-30",
        dte_at_detection=9,
        dte_bucket="MIDTERM_TWO_STAGE",
        status="CONFIRMED_HARD_CAP",
        sto_volume=10000,
        prev_day_oi=1000,
    )


def _evaluate(wall: float, caps: tuple[StoCapRecord, ...] = ()) -> se.SpaceEvaluation:
    # 停損 = max(100-6, 95, 91.5) = 95，風險 5
    return se.evaluate_space(
        close=100.0,
        atr_1d=4.0,
        swing_low=95.0,
        fading="減速",
        ceiling=se.resolve_ceiling(wall, caps, 100.0, TODAY),
    )


@pytest.mark.parametrize(
    "wall,exhausted",
    [(102.49, True), (102.5, False), (102.51, False), (110.0, False)],
)
def test_rr_threshold_is_strict(wall: float, exhausted: bool) -> None:
    assert _evaluate(wall).exhausted is exhausted


def test_sto_cap_below_wall_becomes_ceiling() -> None:
    result = _evaluate(110.0, (_cap(102.0),))
    assert result.exhausted is True and result.detail is not None
    assert result.detail.ceiling == se.Ceiling(102.0, se.BASIS_STO_CAP)
    wall_only = _evaluate(102.0, (_cap(102.0, expiry="2026-12-01"),))
    assert wall_only.detail is not None
    assert wall_only.detail.ceiling.basis == se.BASIS_CALL_WALL


def test_sto_cap_expiring_on_trade_date_is_ignored() -> None:
    result = _evaluate(110.0, (_cap(101.0, expiry=TODAY.isoformat()),))
    assert result.exhausted is False
    next_day = _evaluate(110.0, (_cap(101.0, expiry="2026-12-03"),))
    assert next_day.exhausted is True


def test_close_at_ceiling_has_zero_rr() -> None:
    for result, basis in (
        (_evaluate(100.0), se.BASIS_CALL_WALL),
        (_evaluate(110.0, (_cap(100.0),)), se.BASIS_STO_CAP),
    ):
        assert result.exhausted is True and result.detail is not None
        assert result.detail.rr == 0.0
        assert result.detail.ceiling == se.Ceiling(100.0, basis)
    assert _evaluate(99.0).exhausted is None
    # 到期當日的同價封頂不計；牆缺值仍是缺漏
    expired = _cap(100.0, expiry=TODAY.isoformat())
    assert _evaluate(110.0, (expired,)).exhausted is False
    assert se.resolve_ceiling(None, (_cap(100.0),), 100.0, TODAY) is None


def test_reopened_position_does_not_carry_streak() -> None:
    last = PREV.isoformat()
    assert se.next_space_streak(3, last, TODAY, PREV, True, PREV) == 4
    assert se.next_space_streak(3, last, TODAY, PREV, True, TODAY) == 1
    assert _ema8([60.0], stored=4, last_eval_date=last, opened_date=TODAY) == 1


@pytest.mark.parametrize("low", [100.0, 104.0])
def test_low_not_below_close_uses_floor_ratio(low: float) -> None:
    # 結構低點改為 91.5，1.5 ATR 停損較緊
    assert se.space_risk(100.0, 4.0, low) == pytest.approx(6.0)
    assert se.space_risk(100.0, 10.0, low) == pytest.approx(8.5)


@pytest.mark.parametrize("atr", [None, 0.0, -1.0, math.nan])
def test_invalid_atr_is_gap(atr: float | None) -> None:
    assert se.space_risk(100.0, atr, 95.0) is None
    result = se.evaluate_space(
        close=100.0,
        atr_1d=atr,
        swing_low=95.0,
        fading="減速",
        ceiling=se.Ceiling(101.0, se.BASIS_CALL_WALL),
    )
    assert result.exhausted is None


def test_missing_ceiling_is_gap() -> None:
    assert se.resolve_ceiling(None, (), 100.0, TODAY) is None
    result = se.evaluate_space(
        close=100.0, atr_1d=4.0, swing_low=95.0, fading="減速", ceiling=None
    )
    assert result.exhausted is None


@pytest.mark.parametrize(
    "color,label",
    [
        ("DarkBlue", "減速"),
        ("Red", "轉負"),
        ("LightBlue", None),
        ("Golden", None),
        ("Neutral", None),
        (None, None),
    ],
)
def test_fading_label(color: str | None, label: str | None) -> None:
    assert se.fading_label(color) == label


@pytest.mark.parametrize(
    "stored,last,exhausted,expected",
    [
        (None, None, True, 1),
        (1, PREV.isoformat(), True, 2),
        (4, PREV.isoformat(), True, 5),
        (0, PREV.isoformat(), True, 1),
        (1, "2026-11-30", True, 1),  # 中間有缺漏日
        (3, PREV.isoformat(), False, 0),
        (2, TODAY.isoformat(), True, None),
        (2, TODAY.isoformat(), False, None),
    ],
)
def test_streak_transitions(
    stored: int | None, last: str | None, exhausted: bool, expected: int | None
) -> None:
    assert se.next_space_streak(stored, last, TODAY, PREV, exhausted) == expected


def _series(tail: list[float]) -> tuple[list[float], list[date]]:
    closes = [50.0 + i for i in range(40)] + tail
    stamps = pd.bdate_range(end=pd.Timestamp(TODAY), periods=len(closes))
    return closes, [ts.date() for ts in stamps]


def _ema8(tail: list[float], **kw: Any) -> int | None:
    closes, dates = _series(tail)
    params: dict[str, Any] = {
        "opened_date": dates[0],
        "stored": None,
        "last_eval_date": None,
        "previous_trading_date": PREV,
    }
    params.update(kw)
    return se.next_ema8_streak(closes=closes, dates=dates, **params)


def test_ema8_streak_bootstrap_chain_and_reset() -> None:
    assert _ema8([60.0, 60.0, 60.0]) == 3
    assert _ema8([60.0, 60.0, 60.0], opened_date=PREV) == 2
    assert _ema8([60.0], stored=4, last_eval_date=PREV.isoformat()) == 5
    assert _ema8([120.0], stored=4, last_eval_date=PREV.isoformat()) == 0
    assert _ema8([60.0, 60.0], stored=9, last_eval_date="2026-11-27") == 2
    assert _ema8([60.0], last_eval_date=TODAY.isoformat()) is None
    assert (
        se.next_ema8_streak(
            closes=[1.0] * 10,
            dates=[TODAY] * 10,
            opened_date=TODAY,
            stored=None,
            last_eval_date=None,
            previous_trading_date=PREV,
        )
        is None
    )


def test_fresh_flag() -> None:
    day = TODAY.isoformat()
    assert se.fresh_flag(2, day, day, 2) is True
    assert se.fresh_flag(1, day, day, 2) is False
    assert se.fresh_flag(5, PREV.isoformat(), day, 2) is None
    assert se.fresh_flag(None, day, day, 2) is None
    assert se.fresh_flag(5, day, None, 2) is None


@pytest.mark.parametrize("flag,marker", [(True, "持有"), (None, "無法確認")])
def test_card_lines_have_no_sell_instruction(flag: bool | None, marker: str) -> None:
    detail = _evaluate(102.0).detail
    assert detail is not None
    lines = se.space_card_lines(detail, 3, flag)
    text = "\n".join(lines)
    assert "0.40x" in text and "$102.00" in text and se.BASIS_CALL_WALL in text
    assert "連續 3 個交易日" in text
    assert "備兌排除" in lines[-1] and marker in lines[-1]
    # 唯一出現「賣出」之處是聲明本卡不是賣出指示
    assert text.count("賣") == 1 and "非賣出指示" in text
    assert "股" not in text.replace("持股", "")
    assert not any("備兌" in x for x in se.space_card_lines(detail, 3, False))


# ── 日線快照 ─────────────────────────────────────────────────────────


def _frame(n: int = 80) -> pd.DataFrame:
    index = pd.bdate_range(end=pd.Timestamp(PREV), periods=n)
    closes = [100.0 + 0.2 * i for i in range(n)]
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 1.0 for c in closes],
            "Low": [c - 1.0 for c in closes],
            "Close": closes,
        },
        index=index,
    )


@pytest.fixture
def frame_loader() -> Generator[AsyncMock, None, None]:
    loader = AsyncMock(return_value=_frame())
    with patch.object(inputs, "load_validated_daily_frame", loader):
        yield loader


@pytest.mark.parametrize(
    "values",
    [
        (None, 101.0, 99.0, 100.0),
        (100.0, 0.0, 99.0, 100.0),
        (100.0, 101.0, math.nan, 100.0),
        (100.0, 99.0, 98.0, 100.0),  # 高點低於收盤
        (100.0, 103.0, 101.0, 102.0),  # 低點高於開盤
    ],
)
def test_today_bar_rejects_invalid(values: tuple[Any, ...]) -> None:
    assert inputs.today_bar(*values) is None


async def test_snapshot_appends_today(frame_loader: AsyncMock) -> None:
    bar = inputs.today_bar(116.0, 118.0, 90.0, 117.0)
    assert bar is not None
    snapshot = await inputs.load_daily_snapshot("NVDA", TODAY, bar, 5.0)
    assert snapshot is not None
    assert snapshot.dates[-1] == TODAY and snapshot.closes[-1] == 117.0
    assert snapshot.atr_1d > 0 and snapshot.momentum_color is not None
    # 10 日低點只取 trade_date 之前
    assert snapshot.swing_low == pytest.approx(_frame()["Low"].tail(10).min())


async def test_snapshot_gap(frame_loader: AsyncMock) -> None:
    bar = inputs.TodayBar(116.0, 118.0, 115.0, 117.0)
    bad = _frame()
    bad.iloc[-3, bad.columns.get_loc("High")] = math.nan
    frame_loader.return_value = bad
    assert await inputs.load_daily_snapshot("NVDA", TODAY, bar, 5.0) is None
    frame_loader.return_value = None
    assert await inputs.load_daily_snapshot("NVDA", TODAY, bar, 5.0) is None
    frame_loader.side_effect = RuntimeError("boom")
    assert await inputs.load_daily_snapshot("NVDA", TODAY, bar, 5.0) is None


# ── CallWall 紙牆檢核 ────────────────────────────────────────────────


# `wall_gex` 以每 1% 計；20 日成交額 20 億 → 門檻 200 萬（原始尺度）＝每 1% 2 萬
@pytest.mark.parametrize("gex,usable", [(19_999.0, False), (20_001.0, True)])
async def test_load_wall_thin_threshold_restores_raw_units(
    gex: float, usable: bool
) -> None:
    wall = Dte5Wall("NVDA", 110.0, gex, 100.0, TODAY, (date(2026, 12, 11),))
    history = pd.DataFrame({"Close": [100.0] * 30, "Volume": [2e7] * 30})
    with (
        patch.object(
            wall_inputs, "load_dte5_call_wall", new=AsyncMock(return_value=wall)
        ),
        patch.object(
            wall_inputs.market_data_service,
            "get_history_df",
            new=AsyncMock(return_value=history),
        ),
    ):
        loaded = await inputs.load_wall("NVDA", 100.0, TODAY, 5.0)
    assert (loaded is not None) is usable


# ── v119 與落庫 ──────────────────────────────────────────────────────


def test_v119_registered_and_rerunnable(tmp_path: Path) -> None:
    from database.migrations import v119_add_space_exhaustion_state as mig

    assert mig.version == 119
    assert max(m["version"] for m in get_migrations()) == 121
    conn = sqlite3.connect(tmp_path / "v119.db")
    try:
        conn.execute("CREATE TABLE push_engine_positions (symbol TEXT)")
        mig.migrate_data(conn)
        mig.migrate_data(conn)
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(push_engine_positions)")
        }
    finally:
        conn.close()
    assert {
        "space_exhausted_streak",
        "space_last_eval_date",
        "space_notified_date",
        "ema8_below_streak",
        "ema8_eval_date",
    } <= columns


async def test_state_writes(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM push_engine_positions")
    db_conn.commit()
    position = push_state.EnginePosition(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=1,
        shares=10.0,
        avg_cost=85.0,
        capital_pct=2.0,
        breakout_wall=None,
        opened_trade_date="2026-11-02",
    )
    await push_state.upsert_engine_position(1, MODE, position)

    def _get() -> push_state.EnginePosition:
        (stored,) = push_state.get_engine_positions(1, MODE)
        return stored

    assert _get().space_exhausted_streak is None and _get().ema8_eval_date is None
    await push_state.set_space_evaluation(1, MODE, "nvda", 2, "2026-12-01")
    await push_state.mark_space_notified(1, MODE, "NVDA", "2026-12-01")
    await push_state.set_ema8_below_streak(1, MODE, "NVDA", 3, "2026-12-01")
    # 同日重跑不改寫；持倉同步不覆寫
    assert await push_state.set_space_evaluation(1, MODE, "NVDA", 0, "2026-12-01") == 0
    assert await push_state.set_ema8_below_streak(1, MODE, "NVDA", 0, "2026-12-01") == 0
    await push_state.upsert_engine_position(1, MODE, position)
    stored = _get()
    assert (stored.space_exhausted_streak, stored.space_notified_date) == (
        2,
        "2026-12-01",
    )
    assert (stored.ema8_below_streak, stored.ema8_eval_date) == (3, "2026-12-01")

    await push_state.set_space_evaluation(1, MODE, "NVDA", 3, "2026-12-02")
    assert _get().space_notified_date == "2026-12-01"
    await push_state.set_space_evaluation(1, MODE, "NVDA", 0, "2026-12-03")
    assert _get().space_notified_date is None
    db_conn.execute("DELETE FROM push_engine_positions")
    db_conn.commit()
