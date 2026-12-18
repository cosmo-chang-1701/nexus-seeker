"""單元測試：通道 4 路徑 C 接線（優先於 A/B、卡片標籤、帳本 ch4_path、載入失敗回落）。"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from market_analysis.push_engine.channel1_right_side import (
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    Ch4Evaluation,
    evaluate_channel4 as real_evaluate_channel4,
)
from market_analysis.push_engine.common import MomentumSnapshot
from tests.unit.test_push_engine_dry_run import at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    WED,
    Ch1Harness,
    c,
    run,
)

__all__ = ["c", "h"]


def _fields(spot: float) -> dict[str, Any]:
    return {
        "spot": spot,
        "atr_15m": 1.0,
        "call_wall": spot * 1.08,
        "stock_gamma_flip": spot * 0.95,
        "max_pain": spot,
        "structure_invalidation": spot * 0.97,
        "session_vwap": spot * 0.99,
        # W/3D 為負使真實 CH1 否決，轉由通道 4 評估
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.3),
    }


def _path_c_entry(symbol: str, spot: float) -> Ch4Evaluation:
    """以真實路徑 B 之 ENTRY 為底，改標為路徑 C（卡片與帳本只看評估結果欄位）。"""
    return Ch4Evaluation(
        channel="CH4",
        symbol=symbol,
        status="ENTRY",
        priority="P1",
        stage=None,
        target_shares=40,
        target_capital_pct=4.0,
        entry_price=spot,
        stop_price=spot * 0.97,
        risk_per_share=spot * 0.03,
        reward_per_share=spot * 0.08,
        rr=2.67,
        max_loss_pct_nav=0.2,
        max_pain_premium_pct=0.0,
        breakout_wall=None,
        new_call_wall=spot * 1.08,
        reasons=(),
        notes=("路徑 C 測試",),
        entry_kind="CH4_PEAD",
        session_vwap=spot * 0.99,
        ch4_path="C",
    )


def _setup(c: Ch1Harness, spot: float) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _fields(spot)


async def test_path_c_entry_sends_tagged_card_and_skips_ab(c: Ch1Harness) -> None:
    _setup(c, 500.0)
    path_b = MagicMock(side_effect=real_evaluate_channel4)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(
            f"{N}.evaluate_channel4_path_c", return_value=_path_c_entry("NVDA", 500.0)
        ),
        patch(f"{N}.evaluate_channel4", path_b),
    ):
        await run(c, WED, 11, 45)
    path_b.assert_not_called()
    rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(rows) == 1
    assert rows[0]["verdict"] == "WOULD_PUSH"
    assert "財報後 PEAD 零股（路徑 C）" in rows[0]["payload"]["card"]["items"][4]
    notify = c.base.mocks["notify"]
    assert notify.await_count == 1
    assert notify.await_args.kwargs["dedup_key"] == "push_live_ch4_p1_1_NVDA_2026-12-02"
    recorded = c.record_entry_card
    assert recorded.await_count == 1
    call = recorded.await_args
    assert call is not None
    card_arg = next(a for a in call.args if hasattr(a, "ch4_path"))
    assert card_arg.ch4_path == "C"


async def test_path_c_vetoed_falls_back_to_path_b_entry(c: Ch1Harness) -> None:
    _setup(c, 500.0)
    path_b = MagicMock(side_effect=real_evaluate_channel4)
    veto = replace(_path_c_entry("NVDA", 500.0), status="VETOED", priority=None)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4_path_c", return_value=veto),
        patch(f"{N}.evaluate_channel4", path_b),
    ):
        await run(c, WED, 11, 45)
    path_b.assert_called_once()
    rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(rows) == 1
    assert "路徑 C" not in rows[0]["payload"]["card"]["items"][4]
    assert c.base.mocks["notify"].await_count == 1


async def test_spot_449_does_not_call_loader(c: Ch1Harness) -> None:
    _setup(c, 449.0)
    loader = AsyncMock()
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.load_path_c_market_data", loader),
    ):
        await run(c, WED, 11, 45)
    loader.assert_not_called()
    assert c.base.mocks["notify"].await_count == 1


async def test_loader_raising_still_evaluates_ab(c: Ch1Harness) -> None:
    _setup(c, 500.0)
    path_b = MagicMock(side_effect=real_evaluate_channel4)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.load_path_c_market_data", AsyncMock(side_effect=RuntimeError("x"))),
        patch(f"{N}.evaluate_channel4", path_b),
    ):
        await run(c, WED, 11, 45)
    path_b.assert_called_once()
    assert c.base.mocks["notify"].await_count == 1


async def test_ab_prefilter_failure_skips_path_c_entirely(c: Ch1Harness) -> None:
    """A/B 預檢未過（動能全弱）時，路徑 C 不載入資料、不出卡。"""
    _setup(c, 500.0)
    c.snapshot_fields["momentum"] = MomentumSnapshot(w=-1.0, d3=-0.5, d=-1.0, m65=-0.8)
    loader = AsyncMock()
    path_c = MagicMock()
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.load_path_c_market_data", loader),
        patch(f"{N}.evaluate_channel4_path_c", path_c),
    ):
        await run(c, WED, 11, 45)
    loader.assert_not_called()
    path_c.assert_not_called()
    assert c.base.log_entries(ch1.EVENT_CH4) == []
    assert c.base.mocks["notify"].await_count == 0


async def test_path_c_veto_info_logged_once_per_reason_set(
    c: Ch1Harness, caplog: pytest.LogCaptureFixture
) -> None:
    _setup(c, 500.0)
    veto = replace(
        _path_c_entry("NVDA", 500.0),
        status="VETOED",
        priority=None,
        reasons=("原因甲",),
    )

    def _data(gaps: tuple[str, ...]) -> Any:
        return MagicMock(data_gaps=gaps)

    def _infos() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.INFO and "路徑 C 未准入" in r.getMessage()
        ]

    cog = c.base.new_cog()
    minutes = iter([(11, 45), (12, 0), (12, 15), (12, 30)])

    async def _go(result: Any, gaps: tuple[str, ...]) -> None:
        with (
            patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
            patch(f"{N}.load_path_c_market_data", AsyncMock(return_value=_data(gaps))),
            patch(f"{N}.evaluate_channel4_path_c", return_value=result),
            caplog.at_level(logging.DEBUG),
        ):
            hour, minute = next(minutes)
            await cog.run_tick(at(WED, hour, minute))

    await _go(veto, ())
    assert len(_infos()) == 1
    await _go(veto, ())  # 同鍵重複 → 降為 DEBUG
    assert len(_infos()) == 1
    assert any(
        r.levelno == logging.DEBUG and "路徑 C 未准入" in r.getMessage()
        for r in caplog.records
    )
    await _go(replace(veto, reasons=("原因乙",)), ())  # 理由不同 → 新 INFO
    assert len(_infos()) == 2
    await _go(replace(veto, reasons=("原因乙",)), ("新 UOA 快取缺失",))  # 僅缺口不同
    assert len(_infos()) == 3
