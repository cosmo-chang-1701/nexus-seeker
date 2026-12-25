"""體制 B 進場與通道 4 權益預算：核心部位排除、未知核心一律阻擋。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from market_analysis.hy_oas_throttle import TIER_REDUCE, TIER_SYSTEMIC
from market_analysis.push_engine import capital_guard as cg
from market_analysis.push_engine.channel2_stage0 import evaluate_channel2
from market_analysis.push_engine.channel3_rs_leader import evaluate_channel3
from market_analysis.push_engine.channel4_catalyst_rebound import (
    Ch4Inputs,
    Ch4PathCInputs,
    evaluate_channel4,
    evaluate_channel4_path_c,
)
from tests.unit import test_push_engine_channel2 as c2
from tests.unit import test_push_engine_channel3 as c3
from tests.unit import test_push_engine_channel4 as c4
from tests.unit import test_push_engine_channel4_path_c as c4c
from tests.unit.push_engine_ch4_fixtures import base_ch4_inputs

_UNKNOWN_CORE = "核心指數部位未知（fail-closed）"
_ROOT = Path(__file__).resolve().parents[2]


def test_ch2_entry_with_full_core_in_b() -> None:
    # 核心 100%、無 BOXX：評估器不再以 BOXX 佔比阻擋（下限由進場籌資把關）
    r = evaluate_channel2(c2._cap_inputs(), c2._regime(), c2._now())
    assert r.status == "ENTRY", r.reasons


def test_ch3_entry_with_full_core_in_b() -> None:
    r = evaluate_channel3(c3._cap_inp(), c3._regime(), c3.NOW)
    assert r.status == "ENTRY", r.reasons


@pytest.mark.parametrize(
    ("regime", "tier", "expected"),
    [
        ("A", None, 55_000.0),
        ("B", None, 20_000.0),
        ("A", TIER_REDUCE, 55_000.0),
        ("B", TIER_REDUCE, 20_000.0),
    ],
)
def test_ch4_budget_excludes_core_in_a_b_and_reduce(
    regime: str, tier: object, expected: float
) -> None:
    # 非 BOXX 100%，其中核心 95% → 衛星僅 5%
    budget = cg.available_equity_budget(
        regime,
        100_000.0,
        100_000.0,
        core_index_equity=95_000.0,
        hy_oas_tier=tier,  # type: ignore[arg-type]
    )
    assert budget == pytest.approx(expected)
    assert (
        cg.available_equity_budget(
            regime,
            100_000.0,
            100_000.0,
            core_index_equity=None,
            hy_oas_tier=tier,  # type: ignore[arg-type]
        )
        is None
    )


def test_unknown_core_blocks_ch4() -> None:
    assert Ch4Inputs.__dataclass_fields__["core_index_equity"].default is None
    ok = evaluate_channel4(base_ch4_inputs(), c4.REGIME_A, c4.NOW_ET)
    assert ok.status == "ENTRY", ok.reasons
    r = evaluate_channel4(
        base_ch4_inputs(core_index_equity=None), c4.REGIME_A, c4.NOW_ET
    )
    assert r.status == "VETOED"
    assert r.reasons == (_UNKNOWN_CORE,)


def test_unknown_core_blocks_ch4_path_c() -> None:
    assert Ch4PathCInputs.__dataclass_fields__["core_index_equity"].default is None
    ok = evaluate_channel4_path_c(c4c._inputs(), c4.REGIME_A, c4c.NOW_ET)
    assert ok.status == "ENTRY", ok.reasons
    r = evaluate_channel4_path_c(
        c4c._inputs(core_index_equity=None), c4.REGIME_A, c4c.NOW_ET
    )
    assert r.status == "VETOED"
    assert r.reasons == (_UNKNOWN_CORE,)


def test_wiring_passes_none_not_zero() -> None:
    source = (_ROOT / "cogs/trading/push_engine_ch1.py").read_text(encoding="utf-8")
    values = [
        ast.unparse(node.value)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.keyword) and node.arg == "core_index_equity"
    ]
    assert values == ["account.core_index_equity"] * 2


def test_22pct_and_stop_loss_caps_unchanged() -> None:
    over = cg.check_regime_b_cap(
        (6.0, 6.0),
        0.0,
        10.01,
        existing_stop_loss_pcts=(0.5, 0.5),
        candidate_stop_loss_pct=0.41,
    )
    assert not over.allowed
    assert len(over.reasons) == 2
    assert "超過 22%" in over.reasons[0] and "超過 1.4% 上限" in over.reasons[1]
    edge = cg.check_regime_b_cap(
        (6.0, 6.0),
        0.0,
        10.0,
        existing_stop_loss_pcts=(0.5, 0.5),
        candidate_stop_loss_pct=0.4,
    )
    assert edge.allowed, edge.reasons


@pytest.mark.parametrize("regime", ["A", "B", "C"])
def test_systemic_budget_is_zero(regime: str) -> None:
    assert (
        cg.available_equity_budget(
            regime,
            100_000.0,
            0.0,
            core_index_equity=0.0,
            hy_oas_tier=TIER_SYSTEMIC,
        )
        == 0.0
    )
