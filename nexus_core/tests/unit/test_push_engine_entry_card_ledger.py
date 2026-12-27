"""單元測試：已送出的 P1 進場卡寫入帳本，以及通道 4 預檢放寬至擴大後的路徑 A。"""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Any, Awaitable, Callable, cast
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.push_engine.card_payload import build_p1_card as real_build_p1_card
from market_analysis.push_engine.channel2_stage0 import (
    evaluate_channel2 as real_evaluate_channel2,
)
from market_analysis.push_engine.channel3_rs_leader import (
    evaluate_channel3 as real_evaluate_channel3,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4 as real_evaluate_channel4,
)
from market_analysis.push_engine.channel1_right_side import (
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.common import EntryEvaluation, MomentumSnapshot
from market_analysis.push_engine.silence_gate import GateDecision
from tests.unit.test_push_engine_ch2_ch3_wiring import (
    _ch2_snapshot,
    _ch3_entry_snapshot,
)
from tests.unit.test_push_engine_dry_run import INPUTS_B, at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    N,
    c,
    evaluation,
    noise_result,
    noise_snapshot_fields,
    run,
)

__all__ = ["c", "h"]

DATE_TEXT = "2026-12-02"


def _ledger_card(c: Ch1Harness) -> push_state.EntryCard:
    c.record_entry_card.assert_awaited_once()
    call = c.record_entry_card.await_args
    assert call is not None
    args = call.args
    assert args[0] == 1
    assert args[1] == ch1.MODE
    card: push_state.EntryCard = args[2]
    return card


def _ch4_snapshot_fields(**momentum: Any) -> dict[str, Any]:
    mom: dict[str, Any] = {"w": -1.0, "d3": -0.5, "d": -0.5, "m65": 0.8, "m15": 0.3}
    mom.update(momentum)
    return {
        "spot": 100.0,
        "atr_15m": 1.0,
        "call_wall": 108.0,
        "put_wall": 92.0,
        "intraday_low": 97.5,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "session_vwap": 99.0,
        "momentum": MomentumSnapshot(**mom),
    }


# ── CH1 ──────────────────────────────────────────────────────────────
async def test_ch1_stage1_sent_records_exact_card(c: Ch1Harness) -> None:
    c.snapshot_fields = {"intraday_low": 97.5}
    c.result = evaluation(
        "ENTRY",
        entry_kind="SLOW_BULL_EXEMPT",
        slow_bull_exempt=True,
        entry_price=100.5,
        stop_price=98.0,
        target_shares=30,
        breakout_wall=108.0,
    )
    await run(c, WED, 11, 45)
    assert _ledger_card(c) == push_state.EntryCard(
        symbol="NVDA",
        channel="CH1",
        stage=1,
        sent_trade_date=DATE_TEXT,
        source="ENGINE_P1",
        ch4_path=None,
        entry_price=100.5,
        stop_price=98.0,
        target_shares=30,
        call_wall_at_entry=110.0,
        put_wall_at_entry=90.0,
        breakout_wall=108.0,
        entry_low=97.5,
        position_tier="TIER1_ATTACK",
    )
    c.base.mocks["notify"].assert_awaited_once()


async def test_ch1_nan_entry_and_stop_fall_back(c: Ch1Harness) -> None:
    c.result = evaluation(
        "ENTRY",
        entry_kind="SLOW_BULL_EXEMPT",
        slow_bull_exempt=True,
        entry_price=float("nan"),
        stop_price=float("nan"),
    )

    def _clean_card(ev: EntryEvaluation, **kwargs: Any) -> Any:
        # 卡片建構本身會拒絕 NaN；此測試只隔離帳本欄位的 NaN 防護
        return real_build_p1_card(
            replace(ev, entry_price=100.0, stop_price=98.0), **kwargs
        )

    with patch(f"{N}.build_p1_card", side_effect=_clean_card):
        await run(c, WED, 11, 45)
    card = _ledger_card(c)
    assert card.entry_price == 100.0  # 退回現價
    assert card.stop_price is None
    assert card.entry_low is None  # 缺值不得當 0


async def test_ch1_silenced_gate_does_not_record(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    silenced = GateDecision(False, False, ("測試靜默",), None, None)
    with patch.object(
        mod.PushEngineDryRunCog, "_gate", new=AsyncMock(return_value=silenced)
    ):
        await run(c, WED, 11, 45)
    c.base.mocks["notify"].assert_not_awaited()
    c.record_entry_card.assert_not_awaited()


async def test_ch1_notify_false_does_not_record(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    c.base.mocks["notify"].return_value = False
    await run(c, WED, 11, 45)
    c.base.mocks["notify"].assert_awaited_once()
    c.record_entry_card.assert_not_awaited()


async def test_p2_watch_card_does_not_record(c: Ch1Harness) -> None:
    c.snapshot_fields = noise_snapshot_fields(at(WED, 12, 0))
    c.result = evaluation("WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result())
    await run(c, WED, 12, 0)
    assert c.base.mocks["notify"].await_args.args[2] == "push_engine_p2_watch"
    c.record_entry_card.assert_not_awaited()


async def test_ledger_failure_never_escapes_after_notify(
    c: Ch1Harness, caplog: pytest.LogCaptureFixture
) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    c.record_entry_card.side_effect = RuntimeError("db down")
    await run(c, WED, 11, 45)
    c.base.mocks["notify"].assert_awaited_once()
    c.record_entry_card.assert_awaited_once()
    assert any("進場卡帳本寫入失敗" in r.getMessage() for r in caplog.records)


async def test_recorder_build_error_does_not_block_dm(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    with patch.object(push_state, "EntryCard", side_effect=TypeError("bad")):
        await run(c, WED, 11, 45)
    c.base.mocks["notify"].assert_awaited_once()
    c.record_entry_card.assert_not_awaited()


@pytest.mark.parametrize("bad_stop", [0.0, -1.5, "oops"])
async def test_non_positive_stop_recorded_as_none(
    c: Ch1Harness, bad_stop: object
) -> None:
    c.result = evaluation(
        "ENTRY",
        entry_kind="SLOW_BULL_EXEMPT",
        slow_bull_exempt=True,
        entry_price=100.0,
        stop_price=98.0,
    )

    real_replace = replace

    # 卡片建構只看乾淨評估；帳本回呼拿到的是帶壞停損的評估
    original = ch1.Ch1DryRunPhases._entry_card_recorder

    def _recorder(
        self: Any,
        tick: Any,
        user_id: int,
        evaluation_: EntryEvaluation,
        *a: Any,
        **k: Any,
    ) -> Callable[[], Awaitable[None]]:
        bad = real_replace(evaluation_, stop_price=cast(float, bad_stop))
        return original(self, tick, user_id, bad, *a, **k)

    with patch.object(ch1.Ch1DryRunPhases, "_entry_card_recorder", _recorder):
        await run(c, WED, 11, 45)
    assert _ledger_card(c).stop_price is None


async def _drive(c: Ch1Harness, channel: str) -> None:
    """依通道驅動一次會送出 P1 進場卡的評估。"""
    if channel == "CH1":
        c.result = evaluation(
            "ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True
        )
        await run(c, WED, 11, 45)
    elif channel == "STAGE0":
        c.base.inputs = INPUTS_B

        async def _load(sym: str, now: Any, **kw: Any) -> Any:
            return _ch2_snapshot(sym, now)

        with patch(f"{N}.load_ch1_market_snapshot", new=AsyncMock(side_effect=_load)):
            await c.base.new_cog().run_tick(at(WED, 15, 25))
    else:
        c.non_boxx_equity = 0.0
        c.snapshot_fields = _ch4_snapshot_fields()
        with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
            await run(c, WED, 11, 45)


CHANNELS = ["CH1", "STAGE0", "CH4"]


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("mode", ["silenced", "notify_false"])
async def test_ledger_not_recorded_when_not_delivered(
    c: Ch1Harness, channel: str, mode: str
) -> None:
    if mode == "silenced":
        silenced = GateDecision(False, False, ("測試靜默",), None, None)
        with patch.object(
            mod.PushEngineDryRunCog, "_gate", new=AsyncMock(return_value=silenced)
        ):
            await _drive(c, channel)
        c.base.mocks["notify"].assert_not_awaited()
    else:
        c.base.mocks["notify"].return_value = False
        await _drive(c, channel)
        c.base.mocks["notify"].assert_awaited()
    c.record_entry_card.assert_not_awaited()


@pytest.mark.parametrize("channel", CHANNELS)
async def test_ledger_failure_never_escapes_for_each_channel(
    c: Ch1Harness, channel: str, caplog: pytest.LogCaptureFixture
) -> None:
    c.record_entry_card.side_effect = RuntimeError("db down")
    await _drive(c, channel)
    c.base.mocks["notify"].assert_awaited_once()
    c.record_entry_card.assert_awaited_once()
    assert any("進場卡帳本寫入失敗" in r.getMessage() for r in caplog.records)


# ── STAGE0 / RS_LEADER ──────────────────────────────────────────────
async def test_stage0_sent_records_exact_card(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    captured: list[EntryEvaluation] = []

    def _spy(*args: Any, **kwargs: Any) -> EntryEvaluation:
        result = real_evaluate_channel2(*args, **kwargs)
        captured.append(result)
        return result

    async def _load(sym: str, now: Any, **kw: Any) -> Any:
        return _ch2_snapshot(sym, now)

    with (
        patch(f"{N}.load_ch1_market_snapshot", new=AsyncMock(side_effect=_load)),
        patch(f"{N}.evaluate_channel2", side_effect=_spy),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    ev = captured[-1]
    assert ev.status == "ENTRY"
    assert ev.entry_price is not None and ev.stop_price is not None
    assert _ledger_card(c) == push_state.EntryCard(
        symbol="NVDA",
        channel="STAGE0",
        stage=0,
        sent_trade_date=DATE_TEXT,
        source="ENGINE_P1",
        ch4_path=None,
        entry_price=ev.entry_price,
        stop_price=ev.stop_price,
        target_shares=ev.target_shares,
        call_wall_at_entry=106.0,
        put_wall_at_entry=88.0,
        breakout_wall=None,
        entry_low=92.0,
        position_tier="STAGE0_A",
    )


async def test_rs_leader_sent_records_exact_card(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    captured: list[EntryEvaluation] = []

    def _spy(*args: Any, **kwargs: Any) -> EntryEvaluation:
        result = real_evaluate_channel3(*args, **kwargs)
        captured.append(result)
        return result

    async def _load(sym: str, now: Any, **kw: Any) -> Any:
        return replace(_ch3_entry_snapshot(sym, now), put_wall=90.0, intraday_low=101.0)

    with (
        patch(f"{N}.load_ch1_market_snapshot", new=AsyncMock(side_effect=_load)),
        patch(f"{N}.evaluate_channel3", side_effect=_spy),
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    ev = next(e for e in captured if e.status == "ENTRY")
    assert ev.entry_price is not None and ev.stop_price is not None
    assert _ledger_card(c) == push_state.EntryCard(
        symbol="NVDA",
        channel="RS_LEADER",
        stage=0,
        sent_trade_date=DATE_TEXT,
        source="ENGINE_P1",
        ch4_path=None,
        entry_price=ev.entry_price,
        stop_price=ev.stop_price,
        target_shares=ev.target_shares,
        call_wall_at_entry=115.0,
        put_wall_at_entry=90.0,
        breakout_wall=ev.breakout_wall,
        entry_low=101.0,
        position_tier="TIER1_ATTACK",
    )


# ── CH4 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("momentum", "expected_path"),
    [
        ({"d": -0.5, "m65": 0.8}, "B"),
        ({"d": 1.0, "m65": -0.2}, "A"),
    ],
)
async def test_ch4_sent_records_exact_card(
    c: Ch1Harness, momentum: dict[str, Any], expected_path: str
) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _ch4_snapshot_fields(**momentum)
    captured: list[EntryEvaluation] = []

    def _spy(*args: Any, **kwargs: Any) -> EntryEvaluation:
        result = real_evaluate_channel4(*args, **kwargs)
        captured.append(result)
        return result

    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4", side_effect=_spy),
    ):
        await run(c, WED, 11, 45)
    ev = captured[-1]
    assert ev.status == "ENTRY"
    assert ev.entry_price is not None and ev.stop_price is not None
    assert _ledger_card(c) == push_state.EntryCard(
        symbol="NVDA",
        channel="CH4",
        stage=0,
        sent_trade_date=DATE_TEXT,
        source="ENGINE_P1",
        ch4_path=expected_path,
        entry_price=ev.entry_price,
        stop_price=ev.stop_price,
        target_shares=ev.target_shares,
        call_wall_at_entry=108.0,
        put_wall_at_entry=92.0,
        breakout_wall=ev.new_call_wall,
        entry_low=97.5,
        position_tier="TIER1_ATTACK",
    )


# ── CH4 預檢（擴大後的路徑 A）──────────────────────────────────────────
async def test_ch4_prefilter_negative_d_golden_reaches_evaluation(
    c: Ch1Harness,
) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _ch4_snapshot_fields(
        d=-3.0, m65=-1.0, m15=2.0, d_color="Golden"
    )
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4", wraps=real_evaluate_channel4) as spy,
    ):
        await run(c, WED, 11, 45)
    assert spy.call_count == 1


async def test_ch4_prefilter_negative_d_without_color_or_prev_blocked(
    c: Ch1Harness,
) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _ch4_snapshot_fields(d=-3.0, m65=-1.0, m15=2.0)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4", wraps=real_evaluate_channel4) as spy,
    ):
        await run(c, WED, 11, 45)
    spy.assert_not_called()


async def test_ch4_prefilter_path_b_unchanged(c: Ch1Harness) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _ch4_snapshot_fields(d=-3.0, m65=1.0, m15=1.0)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4", wraps=real_evaluate_channel4) as spy,
    ):
        await run(c, WED, 11, 45)
    assert spy.call_count == 1


# ── 文字 ────────────────────────────────────────────────────────────
def test_et_only_text_carries_utc8() -> None:
    source = inspect.getsource(ch1)
    assert (
        "達標，可於 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後依通道 1 正常評估"
        in source
    )
