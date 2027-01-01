"""使用者指定的兩條放寬准入：通道 4 日線動能（路徑 A）與 Tier 1 遠端負 GEX PutWall 失效線。

缺值、NaN 或讀不到的輸入一律不得准入；其他鎖維持原樣。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from market_analysis.push_engine.channel1_right_side import evaluate_channel1
from market_analysis.push_engine.channel4_catalyst_rebound import (
    CatalystEvidence,
    Ch4Evaluation,
    evaluate_channel4,
)
from market_analysis.push_engine.common import (
    DataQuality,
    EntryEvaluation,
    MomentumSnapshot,
)
from tests.unit.test_push_engine_ch1_inputs import _Env, _gex, _load, env
from tests.unit.test_push_engine_channel1 import NOW as CH1_NOW
from tests.unit.test_push_engine_channel1 import _inp, _regime
from tests.unit.test_push_engine_channel4 import (
    NOW_ET,
    REGIME_A,
    REGIME_B_DEEP_VTS_INV,
    _base_inputs,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    N,
    c,
    h,
    real_evaluate_channel1,
    run,
)

__all__ = ["c", "env", "h"]

NAN = float("nan")


def _path_a_momentum(**over: Any) -> MomentumSnapshot:
    values: dict[str, Any] = {"w": -5.0, "d3": -3.0, "d": 1.2, "m65": -0.5, "m15": 0.4}
    values.update(over)
    return MomentumSnapshot(**values)


def _ch4(**over: Any) -> EntryEvaluation:
    fields: dict[str, Any] = {
        "momentum": _path_a_momentum(),
        "catalyst": CatalystEvidence(),
    }
    fields.update(over)
    return evaluate_channel4(_base_inputs(**fields), REGIME_A, NOW_ET)


# ── 通道 4 路徑 A（評估器）────────────────────────────────────────────
def test_path_a_entry_without_catalyst_or_65m() -> None:
    r = _ch4()
    assert r.status == "ENTRY"
    assert r.entry_kind == "CH4_DUAL_RESONANCE"
    assert r.rr is not None and r.rr >= 1.0
    assert any("路徑 A" in n for n in r.notes)
    assert any("保本鎖" in n for n in r.notes)
    assert any("路徑 A" in reason for reason in r.reasons)
    assert isinstance(r, Ch4Evaluation) and r.momentum_path_a is True
    assert not any("雙週期" in text for text in (*r.reasons, *r.notes))


def test_dual_resonance_is_not_marked_path_a() -> None:
    r = _ch4(momentum=_path_a_momentum(m65=0.5))
    assert r.status == "ENTRY"
    assert isinstance(r, Ch4Evaluation) and r.momentum_path_a is False


def test_path_a_spot_equal_to_vwap_enters() -> None:
    assert _ch4(session_vwap=200.0).status == "ENTRY"


@pytest.mark.parametrize("d", [None, 0.0, -1.0, NAN, float("inf")])
def test_path_a_requires_positive_daily_momentum(d: float | None) -> None:
    r = _ch4(momentum=_path_a_momentum(d=d))
    assert r.status == "VETOED"
    assert not any("路徑 A（日線動能）准入" in n for n in r.notes)


@pytest.mark.parametrize("m15", [None, 0.0, -0.1, NAN])
def test_path_a_requires_positive_15m(m15: float | None) -> None:
    assert _ch4(momentum=_path_a_momentum(m15=m15)).status == "VETOED"


def test_path_a_spot_below_vwap_vetoed() -> None:
    r = _ch4(session_vwap=200.5)
    assert r.status == "VETOED"
    assert any("低於當日 VWAP" in x for x in r.reasons)


@pytest.mark.parametrize("vwap", [None, 0.0, NAN])
def test_path_a_vwap_missing_vetoed(vwap: float | None) -> None:
    r = _ch4(session_vwap=vwap)
    assert r.status == "VETOED"
    assert any("VWAP 缺失" in x for x in r.reasons)


def test_path_a_rr_below_one_vetoed() -> None:
    # 風險 5.00（2.5% 下限）、空間 2.0%（4.00）→ 只有 R/R 不過
    r = _ch4(call_wall=204.0)
    assert r.status == "VETOED"
    assert r.rr == pytest.approx(0.8)
    assert len(r.reasons) >= 1
    assert any("R/R 0.80x" in x for x in r.reasons)
    assert not any("上方有效空間" in x for x in r.reasons)


def test_path_a_room_below_two_pct_vetoed() -> None:
    r = _ch4(call_wall=203.0)
    assert r.status == "VETOED"
    assert any("上方有效空間 1.50%" in x for x in r.reasons)


@pytest.mark.parametrize(
    "over",
    [
        {"stock_gamma_flip": 200.0},
        {"stock_gamma_flip": None},
        {"max_pain": 150.0},
        {"earnings_date": date(2026, 12, 4)},
        {"quality": DataQuality(False, False, 10_000.0, True)},
        {"near_pos_gex_invalidation_line": 180.0},
        {"atr_15m": None},
    ],
)
def test_path_a_does_not_bypass_other_locks(over: dict[str, Any]) -> None:
    assert _ch4(**over).status != "ENTRY"


def test_path_a_does_not_bypass_vts_inversion() -> None:
    inputs = _base_inputs(momentum=_path_a_momentum(), catalyst=CatalystEvidence())
    r = evaluate_channel4(inputs, REGIME_B_DEEP_VTS_INV, NOW_ET)
    assert r.status == "BLOCKED"


# ── 通道 4 路徑 A（實盤預檢）──────────────────────────────────────────
def _live_fields(**momentum: Any) -> dict[str, Any]:
    return {
        "spot": 100.0,
        "atr_15m": 1.0,
        "call_wall": 108.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "session_vwap": 99.0,
        "momentum": _path_a_momentum(**momentum),
    }


async def _run_live(c: Ch1Harness) -> list[dict[str, Any]]:
    c.non_boxx_equity = 0.0
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 11, 45)
    return c.base.log_entries(ch1.EVENT_CH4)


async def test_live_prefilter_passes_path_a(c: Ch1Harness) -> None:
    c.snapshot_fields = _live_fields()
    rows = await _run_live(c)
    assert len(rows) == 1
    assert rows[0]["verdict"] == "WOULD_PUSH"
    compliance_line = rows[0]["payload"]["card"]["items"][4]
    assert "日線動能（路徑 A）" in compliance_line
    assert "雙週期" not in str(rows[0]["payload"]["card"])
    c.base.mocks["notify"].assert_awaited()


@pytest.mark.parametrize(
    "momentum",
    [{"d": None}, {"d": 0.0}, {"d": -1.0}, {"d": NAN}, {"m15": None}, {"m15": -0.1}],
)
async def test_live_prefilter_blocks_missing_momentum(
    c: Ch1Harness, momentum: dict[str, Any]
) -> None:
    c.snapshot_fields = _live_fields(**momentum)
    assert await _run_live(c) == []
    assert c.nav_calls == 0
    c.base.mocks["notify"].assert_not_awaited()


async def test_live_ch4_ignores_far_put_wall_line(c: Ch1Harness) -> None:
    """Tier 1 的 PutWall 備援線（停損寬度 10%）不得成為通道 4 的停損依據。"""
    c.snapshot_fields = {
        **_live_fields(),
        "structure_invalidation": 90.0,
        "invalidation_from_put_wall": True,
    }
    rows = await _run_live(c)
    assert len(rows) == 1
    assert rows[0]["channel"] == "CH4"


# ── Tier 1 遠端負 GEX PutWall 失效線 ──────────────────────────────────
# 現價 101；預設 GEX 的正向支撐移除，只留 PutWall 節點
def _wall_gex(wall: float, gex: float = -1.0e6) -> dict[str, Any]:
    return _gex(put_wall=wall, gex_profile={str(wall): gex, "110": 4.0e6})


FAR_WALL = 101.0 * 0.95
NEAR_WALL = 101.0 * 0.975


async def _ch1_eval(env: _Env) -> tuple[Any, EntryEvaluation]:
    snap = await _load()
    result = evaluate_channel1(
        _inp(
            spot=101.0,
            atr_15m=snap.atr_15m,
            call_wall=115.0,
            structure_invalidation=snap.structure_invalidation,
        ),
        _regime(),
        CH1_NOW,
    )
    return snap, result


def _missing_line(result: EntryEvaluation) -> bool:
    return any("結構失效線缺失" in r for r in result.reasons)


async def test_far_negative_put_wall_gives_line_and_entry(env: _Env) -> None:
    env.gex.return_value = _wall_gex(FAR_WALL)
    snap, result = await _ch1_eval(env)
    assert snap.structure_invalidation == pytest.approx(FAR_WALL - 0.25 * 2.0)
    assert snap.invalidation_from_put_wall is True
    assert "結構失效線缺失" not in snap.data_gaps
    assert result.status == "ENTRY"


async def test_near_support_wins_over_put_wall(env: _Env) -> None:
    snap = await _load()
    assert snap.invalidation_from_put_wall is False
    env.atr_1d.assert_not_awaited()


@pytest.mark.parametrize(
    "gex",
    [
        _wall_gex(NEAR_WALL),
        _wall_gex(FAR_WALL, 1.0e6),
        _wall_gex(FAR_WALL, 0.0),
        _gex(put_wall=None, gex_profile={"110": 4.0e6}),
    ],
)
async def test_ineligible_put_wall_stays_vetoed(env: _Env, gex: dict[str, Any]) -> None:
    env.gex.return_value = gex
    snap, result = await _ch1_eval(env)
    assert snap.structure_invalidation is None
    assert result.status != "ENTRY"
    assert _missing_line(result)


@pytest.mark.parametrize("atr_1d", [0.0, NAN, None, RuntimeError("x")])
async def test_atr1d_unavailable_stays_vetoed(env: _Env, atr_1d: Any) -> None:
    env.gex.return_value = _wall_gex(FAR_WALL)
    if isinstance(atr_1d, Exception):
        env.atr_1d.side_effect = atr_1d
    else:
        env.atr_1d.return_value = atr_1d
    snap, result = await _ch1_eval(env)
    assert snap.structure_invalidation is None
    assert snap.invalidation_from_put_wall is False
    assert result.status != "ENTRY"
    assert _missing_line(result)


@pytest.mark.parametrize("atr_15m", [0.0, NAN, None])
async def test_atr15_missing_never_admits_via_put_wall(
    env: _Env, atr_15m: float | None
) -> None:
    env.gex.return_value = _wall_gex(FAR_WALL)
    env.atr.return_value = atr_15m
    snap, result = await _ch1_eval(env)
    assert snap.structure_invalidation is None
    assert result.status != "ENTRY"
    env.atr_1d.assert_not_awaited()


def test_channel1_without_atr15_is_not_entry_even_with_line() -> None:
    r = evaluate_channel1(
        replace(_inp(), atr_15m=None, structure_invalidation=94.0), _regime(), CH1_NOW
    )
    assert r.status != "ENTRY"
