"""部分停利：純函式、資料載入器、UOA DTE 過濾與 v118 遷移。"""

from __future__ import annotations

import asyncio
import time as _time
from collections.abc import Generator
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.trading.push_engine_ch1 import _has_heavy_put_bto
from database import push_engine_state as push_state
from market_analysis.push_engine.dte5_wall import Dte5Wall
from market_analysis.push_engine.partial_profit import (
    MaxPainInput,
    PartialProfitKind,
    PressureInputs,
    PutBtoRow,
    SkewInput,
    TriggerStatus,
    WallInput,
    evaluate_partial_profit,
    is_entry_protected,
    partial_profit_card_lines,
    partial_shares,
)
from market_time import ny_tz
from services import partial_profit_inputs_service as svc

TODAY = date(2026, 12, 2)
SPOT = 100.0
FAR = TODAY + timedelta(days=9)
CLOSE = time(16, 0)

WALL_OK = WallInput(call_wall=110.0, expiries=(FAR,))
PAIN_OK = MaxPainInput(max_pain=95.0, expiry=FAR)
SKEW_OK = SkewInput(percentile=50.0, expiry="2027-01-01")
CLEAN = PressureInputs(wall=WALL_OK, max_pain=PAIN_OK, skew=SKEW_OK, put_bto=())


def _eval(inputs: PressureInputs, **kwargs: Any) -> Any:
    args: dict[str, Any] = {
        "qty": 9.0,
        "avg_cost": 80.0,
        "stop_price": 90.0,
        "spot": SPOT,
        "trade_date": TODAY,
    }
    args.update(kwargs)
    return evaluate_partial_profit(inputs=inputs, **args)


def _with(**kwargs: Any) -> PressureInputs:
    values: dict[str, Any] = {
        "wall": WALL_OK,
        "max_pain": PAIN_OK,
        "skew": SKEW_OK,
        "put_bto": (),
    }
    values.update(kwargs)
    return PressureInputs(**values)


# ── 股數拆分與前提 ───────────────────────────────────────────────────
@pytest.mark.parametrize(
    "qty,expected",
    [
        (1.0, None),
        (2.0, None),
        (3.0, 1),
        (4.0, 1),
        (5.0, 2),
        (8.0, 3),
        (100.0, 33),
        (10.5, 4),
        (2.5, 1),
        (0.9, None),
        (0.0, None),
        (-9.0, None),
        (float("nan"), None),
        (float("inf"), None),
        (None, None),
    ],
)
def test_partial_shares(qty: Optional[float], expected: Optional[int]) -> None:
    assert partial_shares(qty) == expected


def test_protection_boundary() -> None:
    assert is_entry_protected(100.0, 100.2)
    assert not is_entry_protected(100.0, 100.19)
    assert is_entry_protected(33.33, round(33.33 * 1.002, 2))
    assert not is_entry_protected(None, 100.2)
    assert not is_entry_protected(100.0, None)
    assert not is_entry_protected(float("nan"), 100.2)


def test_unprotected_never_triggers() -> None:
    hot = _with(skew=SkewInput(99.0, "x"))
    assert _eval(hot, stop_price=80.15).kind is PartialProfitKind.INELIGIBLE
    assert _eval(hot, stop_price=None).kind is PartialProfitKind.INELIGIBLE
    assert _eval(hot, stop_price=80.16).kind is PartialProfitKind.CARD


# ── 四項觸發與邊界 ───────────────────────────────────────────────────
@pytest.mark.parametrize(
    "inputs,hit",
    [
        (_with(wall=WallInput(101.49, (FAR,))), True),
        (_with(wall=WallInput(101.5, (FAR,))), False),
        (_with(max_pain=MaxPainInput(85.0, FAR)), True),
        (_with(max_pain=MaxPainInput(85.01, FAR)), False),
        (_with(skew=SkewInput(90.0, "x")), True),
        (_with(skew=SkewInput(89.9, "x")), False),
        (_with(put_bto=(PutBtoRow(90.0, 5000.0, "2026-12-18", 14),)), True),
        (_with(put_bto=(PutBtoRow(90.0, 5000.0, "2026-12-15", 13),)), False),
    ],
)
def test_single_trigger_boundaries(inputs: PressureInputs, hit: bool) -> None:
    result = _eval(inputs)
    assert result.kind is (PartialProfitKind.CARD if hit else PartialProfitKind.CLEAN)
    assert len(result.hits) == (1 if hit else 0)


@pytest.mark.parametrize("dte", [0, 1, 2, 4])
def test_near_expiry_wall_and_pain_never_trigger(dte: int) -> None:
    near = TODAY + timedelta(days=dte)
    result = _eval(
        _with(wall=WallInput(100.5, (near,)), max_pain=MaxPainInput(70.0, near))
    )
    assert not result.hits
    assert result.kind is PartialProfitKind.DATA_GAP


def test_all_sources_missing_is_gap_never_clean() -> None:
    result = _eval(PressureInputs())
    assert result.kind is PartialProfitKind.DATA_GAP
    assert [t.status for t in result.triggers] == [TriggerStatus.MISSING] * 4


@pytest.mark.parametrize("source", ["wall", "max_pain", "skew", "put_bto"])
def test_one_missing_source_is_gap(source: str) -> None:
    assert _eval(_with(**{source: None})).kind is PartialProfitKind.DATA_GAP


def test_hit_with_missing_still_sends_and_lists_source() -> None:
    result = _eval(_with(skew=SkewInput(95.0, "2027-01-01"), put_bto=None))
    assert result.kind is PartialProfitKind.CARD
    lines = partial_profit_card_lines(
        result,
        qty=9.0,
        stop_price=90.0,
        next_date=TODAY + timedelta(days=1),
        cc_lines=("先平倉 Covered Call 再賣股",),
    )
    assert lines[0] == "先平倉 Covered Call 再賣股"
    assert "百分位 95.0" in lines[1] and "2027-01-01" in lines[1]
    assert "賣出 3 股" in lines[2] and "33%" in lines[2] and "保留 6 股" in lines[2]
    assert "2026-12-03" in lines[3]
    assert "STOP MARKET（GTC_90）" in lines[4] and "$90.00" in lines[4]
    assert "UOA 重倉 PUT BTO" in lines[5]
    assert len(lines) == 6


def test_no_card_lines_without_card() -> None:
    assert not partial_profit_card_lines(
        _eval(CLEAN), qty=9.0, stop_price=90.0, next_date=TODAY, cc_lines=()
    )


# ── PUT BTO 的 min_dte ───────────────────────────────────────────────
def _row(**kwargs: Any) -> dict[str, Any]:
    row = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "volume": 6000,
        "strike": 90.0,
        "expiry": "2026-12-18",
        "dte": 16,
        "intent": "方向性看跌",
    }
    row.update(kwargs)
    return row


def test_put_bto_min_dte_is_optional() -> None:
    assert _has_heavy_put_bto([_row(dte=1)])
    no_dte = _row()
    del no_dte["dte"]
    assert _has_heavy_put_bto([no_dte])
    assert not _has_heavy_put_bto([no_dte], 14)
    assert not _has_heavy_put_bto([_row(dte="20")], 14)
    assert not _has_heavy_put_bto([_row(dte=13)], 14)
    assert _has_heavy_put_bto([_row(dte=14)], 14)


# ── 資料載入器 ───────────────────────────────────────────────────────
def _as_of(day: date = TODAY) -> float:
    return datetime.combine(day, time(15, 0), tzinfo=ny_tz).timestamp()


def _pain_result(**kwargs: Any) -> dict[str, Any]:
    result = {
        "expiry": FAR.isoformat(),
        "max_pain": 95.0,
        "is_degraded": False,
        "circuit_breaker_triggered": False,
        "is_stale": False,
        "data_as_of": _as_of(),
    }
    result.update(kwargs)
    return result


def _skew_result(**kwargs: Any) -> dict[str, Any]:
    result = {
        "skew_percentile": 50.0,
        "skew_percentile_source": "CANONICAL",
        "is_fallback": False,
        "expiry": "2027-01-01",
    }
    result.update(kwargs)
    return result


def _wall(gex: float = 50_000.0) -> Dte5Wall:
    """`gex` 為 `load_dte5_call_wall` 的尺度（每 1% 價格變動）。"""
    return Dte5Wall("NVDA", 110.0, gex, SPOT, TODAY, (FAR,))


def _written(day: date = TODAY, at: time = time(15, 40)) -> datetime:
    return datetime.combine(day, at, tzinfo=ny_tz).astimezone(timezone.utc)


def _history(volume: float) -> pd.DataFrame:
    return pd.DataFrame({"Close": [SPOT] * 30, "Volume": [volume] * 30})


@pytest.fixture
def sources() -> Generator[dict[str, Any], None, None]:
    market = MagicMock()
    market.get_all_option_expiries = AsyncMock(
        return_value=[
            (TODAY + timedelta(days=1)).isoformat(),
            (TODAY + timedelta(days=2)).isoformat(),
            FAR.isoformat(),
        ]
    )
    market.get_history_df = AsyncMock(return_value=_history(1_000))
    mocks: dict[str, Any] = {
        "market": market,
        "wall": AsyncMock(return_value=_wall()),
        "pain": AsyncMock(return_value=_pain_result()),
        "skew": AsyncMock(return_value=_skew_result()),
        "uoa": MagicMock(return_value=([], _written())),
    }
    with (
        patch.object(svc, "market_data_service", market),
        patch.object(svc, "load_dte5_call_wall", mocks["wall"]),
        patch.object(svc, "get_unified_max_pain", mocks["pain"]),
        patch.object(svc, "calculate_skew", mocks["skew"]),
        patch.object(svc, "get_kv_cache_with_updated_at", mocks["uoa"]),
    ):
        yield mocks


async def _load() -> PressureInputs:
    return await svc.load_pressure_inputs(
        "nvda", SPOT, TODAY, CLOSE, _has_heavy_put_bto
    )


async def test_load_all_sources(sources: dict[str, Any]) -> None:
    result = await _load()
    assert result == PressureInputs(
        wall=WallInput(110.0, (FAR,)),
        max_pain=MaxPainInput(95.0, FAR),
        skew=SkewInput(50.0, "2027-01-01"),
        put_bto=(),
    )
    # Max Pain 取第一個 DTE>=5 到期日，略過 DTE<=2
    call = sources["pain"].await_args
    assert call.kwargs["expiry"] == FAR.isoformat()
    assert call.kwargs["max_cache_age_s"] == svc.MAX_PAIN_MAX_AGE_SECONDS


async def test_only_near_expiries_leaves_max_pain_missing(
    sources: dict[str, Any],
) -> None:
    sources["market"].get_all_option_expiries.return_value = [
        (TODAY + timedelta(days=2)).isoformat()
    ]
    assert (await _load()).max_pain is None
    sources["pain"].assert_not_awaited()


@pytest.mark.parametrize("name", ["wall", "pain", "skew", "uoa"])
async def test_exception_is_missing_and_isolated(
    sources: dict[str, Any], name: str
) -> None:
    sources[name].side_effect = RuntimeError("boom")
    result = await _load()
    values = (result.wall, result.max_pain, result.skew, result.put_bto)
    assert sum(v is None for v in values) == 1


# 絕對下限 500K 為原始尺度（每 100%），換成每 1% 即 5,000
@pytest.mark.parametrize("gex,usable", [(4_999.0, False), (5_000.0, True)])
async def test_paper_thin_wall_is_missing(
    sources: dict[str, Any], gex: float, usable: bool
) -> None:
    sources["wall"].return_value = _wall(gex)
    assert ((await _load()).wall is not None) is usable


@pytest.mark.parametrize("gex,usable", [(19_999.0, False), (20_001.0, True)])
async def test_wall_threshold_scales_with_adv(
    sources: dict[str, Any], gex: float, usable: bool
) -> None:
    # 20 日成交額 20 億 → 門檻 1e-5 x ADV x 100 = 200 萬（原始尺度）＝每 1% 2 萬
    sources["market"].get_history_df.return_value = _history(2e9 / SPOT)
    sources["wall"].return_value = _wall(gex)
    assert ((await _load()).wall is not None) is usable


@pytest.mark.parametrize("history", [None, pd.DataFrame(), RuntimeError("boom")])
async def test_unknown_adv_leaves_wall_missing(
    sources: dict[str, Any], history: Any
) -> None:
    """成交額未知時不退回絕對下限，再深的牆也視為缺值。"""
    if isinstance(history, Exception):
        sources["market"].get_history_df.side_effect = history
    else:
        sources["market"].get_history_df.return_value = history
    result = await _load()
    assert result.wall is None
    assert result.max_pain is not None


async def test_hung_source_times_out_and_keeps_earlier_ones(
    sources: dict[str, Any],
) -> None:
    async def _hang(*args: Any) -> None:
        await asyncio.Event().wait()

    sources["skew"].side_effect = _hang
    with patch.object(svc, "SYMBOL_LOAD_TIMEOUT_SECONDS", 0.5):
        result = await _load()
    assert result.wall is not None and result.max_pain is not None
    assert result.skew is None and result.put_bto is None
    sources["uoa"].assert_not_called()


async def test_spent_budget_loads_nothing(sources: dict[str, Any]) -> None:
    result = await svc.load_pressure_inputs(
        "nvda", SPOT, TODAY, CLOSE, _has_heavy_put_bto, timeout_seconds=-1.0
    )
    assert result == PressureInputs()
    sources["wall"].assert_not_awaited()
    sources["skew"].assert_not_awaited()


@pytest.mark.parametrize(
    "override",
    [
        {"is_degraded": True},
        {"circuit_breaker_triggered": True},
        {"is_stale": True},
        {"max_pain": None},
        {"data_as_of": None},
        {"data_as_of": _as_of(TODAY - timedelta(days=1))},
        {"expiry": "2027-01-15"},
    ],
)
async def test_bad_max_pain_is_missing(
    sources: dict[str, Any], override: dict[str, Any]
) -> None:
    sources["pain"].return_value = _pain_result(**override)
    assert (await _load()).max_pain is None


@pytest.mark.parametrize(
    "override",
    [
        {"is_fallback": True},
        {"error": "boom"},
        {"skew_percentile": None},
        {"skew_percentile": float("nan")},
        {"skew_percentile": 101.0},
        {"skew_percentile_source": "INTRADAY_FALLBACK"},
    ],
)
async def test_bad_skew_is_missing(
    sources: dict[str, Any], override: dict[str, Any]
) -> None:
    sources["skew"].return_value = _skew_result(**override)
    assert (await _load()).skew is None


@pytest.mark.parametrize(
    "value,updated,usable",
    [
        ([], _written(), True),
        ([], _written(at=time(15, 0)), True),
        ([], _written(at=time(14, 59)), False),
        ([], _written(TODAY - timedelta(days=1)), False),
        ([], None, False),
        (None, None, False),
        ({"uoa": []}, _written(), False),
    ],
)
async def test_uoa_staleness(
    sources: dict[str, Any], value: Any, updated: Any, usable: bool
) -> None:
    sources["uoa"].return_value = (value, updated)
    assert ((await _load()).put_bto is not None) is usable


async def test_uoa_hit_rows_and_unknown_dte(sources: dict[str, Any]) -> None:
    no_dte = _row()
    del no_dte["dte"]
    sources["uoa"].return_value = ([_row(), _row(dte=5), no_dte], _written())
    assert (await _load()).put_bto == (PutBtoRow(90.0, 6000.0, "2026-12-18", 16),)
    # 只剩 DTE 不可用的合格列：缺值，不是觸發也不是沒有
    sources["uoa"].return_value = ([no_dte, _row(dte=5)], _written())
    assert (await _load()).put_bto is None
    sources["uoa"].return_value = ([_row(dte=5)], _written())
    assert (await _load()).put_bto == ()


# ── v118 與落庫 ──────────────────────────────────────────────────────
def test_v118_registered_and_rerunnable(tmp_path: Path) -> None:
    import sqlite3

    from database.core import get_migrations
    from database.migrations import v118_add_partial_profit_state as mig

    assert mig.version == 118
    assert 118 in [m["version"] for m in get_migrations()]
    conn = sqlite3.connect(tmp_path / "v118.db")
    try:
        conn.execute("CREATE TABLE push_engine_positions (symbol TEXT)")
        mig.migrate_data(conn)
        mig.migrate_data(conn)
        columns = [
            r[1] for r in conn.execute("PRAGMA table_info(push_engine_positions)")
        ]
    finally:
        conn.close()
    assert columns.count("partial_profit_notified_date") == 1


async def test_mark_is_first_write_wins_and_upsert_preserves() -> None:
    uid = int(_time.time_ns() % 1_000_000_000)
    position = push_state.EnginePosition(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=1,
        shares=9.0,
        avg_cost=80.0,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date="2026-11-02",
    )
    mode = push_state.MODE_DRY_RUN
    await push_state.upsert_engine_position(uid, mode, position)
    try:
        assert (
            await push_state.mark_partial_profit_notified(
                uid, mode, "nvda", "2026-12-02"
            )
            == 1
        )
        assert (
            await push_state.mark_partial_profit_notified(
                uid, mode, "NVDA", "2026-12-03"
            )
            == 0
        )
        await push_state.upsert_engine_position(uid, mode, position)
        (stored,) = push_state.get_engine_positions(uid, mode)
        assert stored.partial_profit_notified_date == "2026-12-02"
    finally:
        await push_state.remove_engine_position(uid, mode, "NVDA")
