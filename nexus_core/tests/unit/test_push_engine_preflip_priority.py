"""翻多前哨池：不受 15 分鐘間隔限制、每輪最多 3 檔。

移出條件：現價站上 Flip、資料齊全但不再符合、60 分鐘（`PREFLIP_POOL_TTL`）未再命中、
換日；資料缺漏者留池至 TTL 到期。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import MomentumSnapshot
from tests.unit.test_push_engine_dry_run import Harness, at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    c,
    snapshot,
)

__all__ = ["Harness", "c", "h"]

NOW = datetime(2026, 12, 2, 11, 45, tzinfo=ET_TZ)


def _near_flip(symbol: str, now: datetime = NOW, **kw: Any) -> Any:
    """現價在 Flip 下方 1.2%、D +25。"""
    fields: dict[str, Any] = {
        "spot": 100.0,
        "stock_gamma_flip": 101.2,
        "momentum": MomentumSnapshot(d=25.0),
    }
    fields.update(kw)
    return snapshot(symbol, now, **fields)


def _phases() -> ch1.Ch1DryRunPhases:
    return ch1.Ch1DryRunPhases(MagicMock())


def _track(phases: ch1.Ch1DryRunPhases, symbol: str, **kw: Any) -> None:
    phases._track_preflip(NOW.date(), symbol, _near_flip(symbol, **kw), drop=True)


def test_pool_symbol_due_within_interval_and_placed_first() -> None:
    phases = _phases()
    assert phases._select_symbols(["AAA", "ZZZ"], NOW) == ["AAA", "ZZZ"]
    _track(phases, "ZZZ")
    later = NOW + timedelta(minutes=5)
    assert phases._select_symbols(["AAA", "BBB", "ZZZ"], later) == ["ZZZ", "BBB"]


def test_pool_capped_at_three_and_total_at_twelve() -> None:
    phases = _phases()
    pool = [f"P{i}" for i in range(7)]
    others = [f"N{i:02d}" for i in range(27)]  # 三輪各有 9 檔到期
    for symbol in pool:
        _track(phases, symbol)
    symbols = sorted(pool + others)
    seen: set[str] = set()
    for tick in range(3):
        selected = phases._select_symbols(symbols, NOW + timedelta(minutes=5 * tick))
        assert len(selected) == 12
        assert len([s for s in selected if s in pool]) == 3
        seen.update(s for s in selected if s in pool)
    assert seen == set(pool)


def test_pool_clears_on_new_date() -> None:
    phases = _phases()
    _track(phases, "AAA")
    phases._select_symbols(["AAA"], NOW + timedelta(days=1))
    assert phases._preflip_pool == set()


def test_pool_drops_after_cross_evaluated_but_not_in_tail() -> None:
    phases = _phases()
    _track(phases, "AAA")
    crossed = _near_flip("AAA", spot=102.0)
    phases._track_preflip(NOW.date(), "AAA", crossed, drop=False)
    assert phases._preflip_pool == {"AAA"}
    phases._track_preflip(NOW.date(), "AAA", crossed, drop=True)
    assert phases._preflip_pool == set()


@pytest.mark.parametrize(
    "drifted",
    [
        {"spot": 95.0},  # 距 Flip 超過 1.5%
        {"momentum": MomentumSnapshot(d=10.0)},  # 日線動能消失
    ],
)
def test_preflip_pool_evicts_non_qualifying_symbol(drifted: dict[str, Any]) -> None:
    phases = _phases()
    _track(phases, "AAA")
    stale = _near_flip("AAA", **drifted)
    phases._track_preflip(NOW.date(), "AAA", stale, drop=False)
    assert phases._preflip_pool == {"AAA"}
    # 資料缺漏不足以判定不符，留池
    _track(phases, "AAA", momentum=MomentumSnapshot())
    assert phases._preflip_pool == {"AAA"}
    phases._track_preflip(NOW.date(), "AAA", stale, drop=True)
    assert phases._preflip_pool == set()


def test_preflip_pool_expires_after_ttl() -> None:
    phases = _phases()
    _track(phases, "AAA")
    _track(phases, "BBB")
    requalified = _near_flip("BBB", NOW + timedelta(minutes=30))
    phases._track_preflip(NOW.date(), "BBB", requalified, drop=True)
    phases._select_symbols(["AAA", "BBB"], NOW + ch1.PREFLIP_POOL_TTL)
    assert phases._preflip_pool == {"AAA", "BBB"}
    later = NOW + ch1.PREFLIP_POOL_TTL + timedelta(minutes=5)
    phases._select_symbols(["AAA", "BBB"], later)
    assert phases._preflip_pool == {"BBB"}


@pytest.mark.parametrize(
    "fields",
    [
        {"stock_gamma_flip": None},
        {"momentum": MomentumSnapshot()},
        {"momentum": MomentumSnapshot(d=float("nan"))},
        {"spot": None},
    ],
)
def test_missing_data_never_joins_pool(fields: dict[str, Any]) -> None:
    phases = _phases()
    _track(phases, "AAA", **fields)
    assert phases._preflip_pool == set()


async def test_pool_symbol_reevaluated_on_next_tick(c: Ch1Harness) -> None:
    c.snapshot_fields = {
        "spot": 100.0,
        "stock_gamma_flip": 101.2,
        "momentum": MomentumSnapshot(d=25.0),
    }
    cog = c.base.new_cog()
    await cog.run_tick(at(WED, 11, 45))
    await cog.run_tick(at(WED, 11, 50))
    assert c.loaded == ["NVDA", "NVDA"]


async def test_ordinary_symbol_waits_for_interval(c: Ch1Harness) -> None:
    cog = c.base.new_cog()
    await cog.run_tick(at(WED, 11, 45))
    await cog.run_tick(at(WED, 11, 50))
    assert c.loaded == ["NVDA"]


async def test_fast_reevaluation_reuses_skew_and_computes_once(c: Ch1Harness) -> None:
    c.snapshot_fields = {
        "spot": 100.0,
        "stock_gamma_flip": 101.2,
        "momentum": MomentumSnapshot(d=25.0),
    }
    original = c._load

    async def load(symbol: str, now_et: Any, *, include_skew: bool = False) -> Any:
        snap = await original(symbol, now_et, include_skew=include_skew)
        if include_skew:
            return replace(
                snap, skew_percentile=42.0, skew_percentile_source="canonical"
            )
        return snap

    cog = c.base.new_cog()
    with patch(f"{ch1.__name__}.load_ch1_market_snapshot", side_effect=load):
        for minute in (45, 50):
            await cog.run_tick(at(WED, 11, minute))
        await cog.run_tick(at(WED, 12, 15))  # 滿 30 分鐘：重新計算
    assert c.include_skew == [True, False, True]
    assert [i.skew_percentile for i in c.evaluated if not i.uoa_call_sweep_ladder] == [
        42.0,
        42.0,
        42.0,
    ]


async def test_reused_missing_skew_stays_missing(c: Ch1Harness) -> None:
    c.snapshot_fields = {
        "spot": 100.0,
        "stock_gamma_flip": 101.2,
        "momentum": MomentumSnapshot(d=25.0),
    }
    cog = c.base.new_cog()
    await cog.run_tick(at(WED, 11, 45))
    await cog.run_tick(at(WED, 11, 50))
    assert c.include_skew == [True, False]
    assert [i.skew_percentile for i in c.evaluated] == [None] * len(c.evaluated)
    assert "Skew 百分位缺失" in c.ch1_rows()[-1]["payload"]["diagnostics"]["data_gaps"]


@pytest.mark.parametrize(
    "bad",
    [
        {"spot": 0.0},
        {"spot": -1.0},
        {"stock_gamma_flip": 0.0},
        {"stock_gamma_flip": -5.0},
        {"spot": float("nan")},
        {"stock_gamma_flip": float("inf")},
    ],
)
def test_nonpositive_spot_or_flip_stays_in_pool(bad: dict[str, Any]) -> None:
    phases = ch1.Ch1DryRunPhases(MagicMock())
    phases._track_preflip(NOW.date(), "AAA", _near_flip("AAA"), drop=True)
    assert "AAA" in phases._preflip_pool
    phases._track_preflip(NOW.date(), "AAA", _near_flip("AAA", **bad), drop=True)
    assert "AAA" in phases._preflip_pool
