"""MDD 紅燈推播判定（純函式）與 margin_defense 目標恆為 CASH 的不變量。"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.mdd_lockout_policy import (
    RED_LOCKOUT_EXIT_NOTE,
    RED_LOCKOUT_PUSH_BLOCK_REASON,
    extract_mdd_quotes,
    red_lockout_block_reason,
    redirect_exit_instruction,
)
from tests.unit.test_dynamic_rollover import _GTC_DEFICIT_ORDERS


@pytest.mark.parametrize(
    "ins",
    [
        {"scenario": "PYRAMID_ADD", "action": "OPEN_PYRAMID"},
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "target_core": "SQQQ",
        },
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "target_core": "SQQQ",
            "hedge_plan": SimpleNamespace(legs=()),
        },
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "target_core": "BOXX",
            "hedge_plan": SimpleNamespace(legs=(SimpleNamespace(symbol="SQQQ"),)),
        },
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "hedge_plan": SimpleNamespace(legs=()),
        },
        {"scenario": "CORE_DEPLOYMENT", "action": "HOLD"},
        {"scenario": "SHORT_ENTRY", "action": "OPEN_SHORT"},
        {"scenario": "REGIME_HEDGE", "action": "HEDGE_TIER1"},
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER1",
            "symbol": "PORTFOLIO",
            "target_core": "PSQ",
            "hedge_plan": SimpleNamespace(legs=(SimpleNamespace(symbol="PSQ"),)),
        },
        {"scenario": "MACRO_TOP_ESCAPE_DEFENSE", "action": "BUY_PROTECTIVE_PUT"},
        {
            "scenario": "MARGIN_DEFENSE",
            "action": "LIQUIDATE",
            "symbol": "TSLA",
            "target_core": "SQQQ",
        },
    ],
)
def test_opening_instructions_blocked(ins: dict[str, Any]) -> None:
    reason = red_lockout_block_reason(ins)
    assert reason is not None and reason.startswith(RED_LOCKOUT_PUSH_BLOCK_REASON)


@pytest.mark.parametrize(
    "ins",
    [
        {
            "scenario": "MARGIN_DEFENSE",
            "action": "LIQUIDATE",
            "symbol": "TSLA",
            "target_core": "CASH",
        },
        {"scenario": "REGIME_HEDGE", "action": "EXIT_MINUS3X"},
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "target_core": "BOXX",
            "hedge_plan": SimpleNamespace(legs=(), liquidate_symbols=("NVDA",)),
        },
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER1",
            "symbol": "PORTFOLIO",
            "target_core": "BOXX",
            "hedge_plan": SimpleNamespace(legs=()),
        },
        {
            "scenario": "REGIME_HEDGE",
            "action": "HEDGE_TIER2",
            "symbol": "PORTFOLIO",
            "target_core": "SHV",
        },
        {"scenario": "COVERED_CALL_PROFIT_LOCK", "action": "LIQUIDATE"},
        {"scenario": "SATELLITE_REBALANCE", "action": "REDUCE", "target_core": "BOXX"},
    ],
)
def test_exit_instructions_allowed(ins: dict[str, Any]) -> None:
    assert red_lockout_block_reason(ins) is None


def test_redirect_exit_instruction() -> None:
    ins = {
        "symbol": "NVDA",
        "action": "LIQUIDATE",
        "sell_ratio": 0.5,
        "target_core": "VOO",
        "reason": "轉入 VOO",
        "suggested_strategy": "50% LIQUIDATE (轉入 VOO)",
        "trigger_condition_text": "全數買入 VOO",
        "limit_price": 500.0,
    }
    out = redirect_exit_instruction(ins)
    assert out["target_core"] == "BOXX" and out["sell_ratio"] == 0.5
    assert "VOO" not in str(out)
    assert out["reason"].startswith(RED_LOCKOUT_EXIT_NOTE)
    assert ins["target_core"] == "VOO"
    for target in ("", "CASH", "NVDA", "BOXX"):
        same = {"symbol": "NVDA", "target_core": target, "reason": "r"}
        assert redirect_exit_instruction(same) == same


def test_extract_mdd_quotes_requires_both_finite_positive() -> None:
    def q(c: Any, pc: Any) -> dict[str, Any]:
        return {"quote": {"c": c, "pc": pc}}

    quotes = extract_mdd_quotes(
        {
            "nvda": q(101, 100.0),
            "A": q(None, 100.0),
            "B": q(100.0, None),
            "C": q(True, 100.0),
            "D": q(float("nan"), 100.0),
            "E": q(100.0, float("inf")),
            "F": q(0.0, 100.0),
            "G": q(100.0, -1.0),
            "H": {"quote": {"c": 100.0}},
            "I": None,
            "J": {},
        }
    )
    assert quotes == {"NVDA": (101.0, 100.0)}


@pytest.mark.asyncio
@patch(
    "market_analysis.index_microstructure.get_market_regime",
    new_callable=AsyncMock,
    return_value="SHORT_GAMMA_CRITICAL",
)
@patch("database.orders.get_user_active_orders", return_value=_GTC_DEFICIT_ORDERS)
@patch("market_analysis.dynamic_rollover.get_full_user_context")
async def test_margin_defense_only_targets_cash_and_never_blocked(
    mock_ctx: MagicMock, mock_orders: MagicMock, mock_regime: AsyncMock
) -> None:
    mock_ctx.return_value = MagicMock(cash_reserve=1000.0)
    portfolio = [
        {
            "symbol": symbol,
            "asset_class": "SATELLITE",
            "current_value": 5000.0,
            "quantity": 10.0,
            "instrument_type": "SPOT",
            "spot_price": 100.0,
            "sqz_mom": -5.0,
            "skew": -0.5,
            "uoa": [
                {
                    "type": "PUT",
                    "action": "BTO",
                    "ratio": 2.0,
                    "notional_value": 600_000.0,
                    "strike": 100.0,
                }
            ],
        }
        for symbol in ("NVDA", "TSLA")
    ]
    result = await DynamicRolloverEngine().evaluate_margin_defense(1, portfolio)
    assert [i["action"] for i in result] == ["LIQUIDATE", "LIQUIDATE"]
    for ins in result:
        assert ins["target_core"] == "CASH"
        assert red_lockout_block_reason(ins) is None
