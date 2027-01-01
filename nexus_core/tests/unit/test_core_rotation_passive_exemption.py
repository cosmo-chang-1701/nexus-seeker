"""被動配置豁免：個股微觀閘門與停損稽核不套用於核心輪動；額度合併計 1 筆。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest
from database import push_engine_state as push_state
from market_analysis.push_engine.channel1_right_side import evaluate_channel1
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.regime_allocation import RotationOrder
from services.stop_reconciliation_service import load_stop_reconciliation

from tests.unit import test_core_rotation_service as base
from tests.unit.test_core_rotation_dispatch import Env, _decision, env  # noqa: F401
from tests.unit.test_push_engine_channel1 import NOW, _inp, _regime
from tests.unit.test_push_engine_dry_run import WED, at, h  # noqa: F401

# 沿用決策服務測試的假資料來源
src = base.src

_STOP = "services.stop_reconciliation_service"
# 匯入時保存真實函式：派發測試的 harness 會以 mock 取代
_REAL_CLAIM = push_state.claim_active_trade
_REAL_DAILY_STATE = push_state.get_daily_state
_MICRO_WORDS = ("VWAP", "15m", "15 分鐘", "Gamma Flip", "Skew", "偽突破")


async def test_micro_veto_blocks_channel1_but_not_rotation(
    src: base.Sources,
) -> None:
    healthy = _inp(symbol="SPY")
    assert evaluate_channel1(healthy, _regime(), NOW).status == "ENTRY"
    weak = replace(
        healthy,
        session_vwap=101.0,
        momentum=MomentumSnapshot(w=1, d3=1, d=1, m65=1, d_color="LightBlue", m15=-0.1),
        stock_gamma_flip=105.0,
        skew_percentile=95.0,
    )
    vetoed = evaluate_channel1(weak, _regime(), NOW)
    assert vetoed.status != "ENTRY"
    blocked = "\n".join(vetoed.reasons)
    for word in ("VWAP", "15m", "Gamma Flip", "Skew"):
        assert word in blocked

    decision = await base._decide("B")
    assert decision.status == "READY"
    assert {symbol for symbol, side, _ in base._orders(decision) if side == "BUY"} == {
        "SPY",
        "QQQ",
    }
    text = "\n".join((*decision.reasons, *decision.hints))
    assert not any(word in text for word in _MICRO_WORDS)


async def test_core_legs_never_raise_stop_warnings() -> None:
    held: dict[str, Any] = {"SPY": 60.0, "QQQ": 60.0, "NVDA": 60.0}
    with (
        patch(f"{_STOP}.get_holding_quantities_strict", return_value=held),
        patch(f"{_STOP}.get_user_active_orders", return_value=[]),
        patch(f"{_STOP}.get_user_portfolio", return_value=[]),
        patch(f"{_STOP}.get_holding_slot_rows_strict", return_value=[]),
    ):
        result = await load_stop_reconciliation(
            1, now=datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
        )
    assert result.ok
    assert [a.symbol for a in result.anomalies] == ["NVDA"]


async def test_rotation_counts_one_trade_per_et_day(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(push_state, "claim_active_trade", _REAL_CLAIM)
    uid = env.h.user_ids[0]
    mode = push_state.MODE_DRY_RUN
    three = (
        RotationOrder("BOXX", "SELL", 5),
        RotationOrder("SPY", "BUY", 1),
        RotationOrder("QQQ", "BUY", 1),
    )

    def _count(day: date) -> int:
        return _REAL_DAILY_STATE(uid, mode, day.isoformat()).active_trades_today

    env.decide.return_value = _decision(orders=three)
    await env.run()
    assert _count(WED) == 1
    # 再加一筆個股
    assert await push_state.claim_active_trade(uid, mode, WED.isoformat(), 3)
    assert _count(WED) == 2

    tomorrow = WED + timedelta(days=1)
    env.decide.return_value = _decision(orders=three)
    await env.run(now=at(tomorrow, 10, 2))
    assert _count(tomorrow) == 1
