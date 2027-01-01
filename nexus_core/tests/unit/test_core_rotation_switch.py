"""單元測試：推播引擎切換到核心輪動派發階段後的接線。

輪動卡與歸集卡走真實 `notify()` 與真實 KV／狀態表；決策服務與市場輸入為替身。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_core_rotation as core
from cogs.trading import push_engine_dry_run as mod
from database.core_rotation_state import load_latest_core_rotation
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE, TIER_REDUCE
from market_analysis.regime_allocation import RotationOrder
from services import core_rotation_target_tracker as tracker
from services.account_snapshot import AccountSnapshot
from services.notification_dispatcher import notify as real_notify

from tests.unit.test_core_rotation_dispatch import (
    BOXX_CARD,
    CARD,
    UID,
    _clean,
    _decision,
    _status,
    _sweep,
)
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_B,
    INPUTS_C,
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,  # noqa: F401  （fixture）
    stock_row,
)

_C_SELL = (RotationOrder("SPY", "SELL", 7), RotationOrder("BOXX", "BUY", 30))
_B_BUY = (RotationOrder("SPY", "BUY", 5), RotationOrder("QQQ", "BUY", 6))


@pytest.fixture
async def s(
    h: Harness,  # noqa: F811
    db_conn: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await _clean()
    h.user_ids = [UID]
    h.bot.queue_dm = AsyncMock()
    monkeypatch.setattr(core, "notify", real_notify)
    yield h
    await _clean()


def _dms(h: Harness) -> list[str]:  # noqa: F811
    """輪動階段實際入列的私訊（其他階段的 notify 為替身，不會進 queue_dm）。"""
    result = []
    for call in h.bot.queue_dm.await_args_list:
        embed = call.kwargs["embed"]
        result.append(f"{embed.title}\n{embed.description}")
    return result


def _legacy_keys(h: Harness) -> list[str]:  # noqa: F811
    return [str(c.kwargs.get("dedup_key")) for c in h.mocks["notify"].await_args_list]


def _snapshot(**kwargs: Any) -> Any:
    values: dict[str, Any] = {
        "nav": 200_000.0,
        "boxx_shares": 200.0,
        "boxx_price": 100.0,
        "held_qty": {},
        "unknown_reasons": (),
        "cash": 100_000.0,
        "core_index_equity": 45_000.0,
        **kwargs,
    }
    return patch(
        f"{M}.load_account_snapshot",
        new=AsyncMock(return_value=AccountSnapshot(**values)),
    )


def _hy_red() -> Any:
    return patch(
        f"{M}.get_hy_oas_state",
        new=AsyncMock(
            return_value=replace(INITIAL_HY_OAS_STATE, effective_tier=TIER_REDUCE)
        ),
    )


# ── 出卡 ──────────────────────────────────────────────────────────────
async def test_b_confirmed_sends_one_card_at_ten(s: Harness) -> None:
    s.inputs = INPUTS_B
    s.mocks["decide"].return_value = _decision("B", _B_BUY)
    cog = s.new_cog()
    await cog.run_tick(at(WED, 9, 32))
    assert _dms(s) == []
    for minute in (2, 7, 12):
        await cog.run_tick(at(WED, 10, minute))
    (text,) = _dms(s)
    assert "買入 SPY 5 股" in text and "買入 QQQ 6 股" in text
    assert load_latest_core_rotation(UID).status == "SENT"  # type: ignore[union-attr]


async def test_c_intraday_sends_defensive_card(s: Harness) -> None:
    s.inputs = INPUTS_C
    s.mocks["decide"].return_value = _decision("C", _C_SELL)
    await s.new_cog().run_tick(at(WED, 11, 0))
    (text,) = _dms(s)
    assert "體制 C 防守" in text and "賣出 SPY 7 股" in text


async def test_c_card_at_first_regular_tick_before_ten(s: Harness) -> None:
    s.inputs = INPUTS_C
    s.mocks["decide"].return_value = _decision("C", _C_SELL)
    cog = s.new_cog()
    await cog.run_tick(at(WED, 9, 32))
    assert len(_dms(s)) == 1
    await cog.run_tick(at(WED, 10, 2))
    assert len(_dms(s)) == 1


async def test_c_sweep_still_waits_for_ten(s: Harness) -> None:
    s.inputs = INPUTS_C
    s.mocks["decide"].return_value = _sweep(regime="C")
    cog = s.new_cog()
    await cog.run_tick(at(WED, 9, 32))
    assert _dms(s) == []
    await cog.run_tick(at(WED, 10, 2))
    (text,) = _dms(s)
    assert "BOXX 資金歸集" in text


async def test_insufficient_data_sends_nothing(s: Harness) -> None:
    s.mocks["decide"].return_value = _status("INSUFFICIENT_DATA", "缺淨值")
    cog = s.new_cog()
    await cog.run_tick(at(WED, 10, 2))
    s.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 0))
    assert s.mocks["decide"].await_count >= 2
    assert _dms(s) == []
    assert load_latest_core_rotation(UID) is None
    assert not any(k.startswith("push_live_boxx_") for k in _legacy_keys(s))


# ── 舊派發路徑已移除 ──────────────────────────────────────────────────
async def test_hy_red_no_longer_withdraws_all_core(s: Harness) -> None:
    s.inputs = INPUTS_A
    s.holdings[UID] = [stock_row("SPY", 90.0, 500.0)]
    cog = s.new_cog()
    with _hy_red(), _snapshot():
        for minute in (0, 5):
            await cog.run_tick(at(WED, 11, minute))
        await cog.run_tick(at(WED, 10, 2))
    assert _dms(s) == []
    assert s.log_entries("CORE_ROTATION") == []
    assert not any(k.startswith("push_live_core_rotation") for k in _legacy_keys(s))


async def test_plus2x_exit_still_sent(s: Harness) -> None:
    s.inputs = INPUTS_A
    s.holdings[UID] = [stock_row("QLD", 50.0, 80.0)]
    cog = s.new_cog()
    with _hy_red():
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
    assert _legacy_keys(s) == [f"push_live_plus2x_exit_{UID}_QLD_{WED.isoformat()}"]
    assert _dms(s) == []


async def test_no_parking_or_red_line_card(s: Harness) -> None:
    """大量閒置現金不再產生泊車卡或紅線歸集卡；唯一的歸集卡來自新決策。"""
    s.inputs = INPUTS_A
    s.prices["BOXX"] = 100.0
    with _snapshot():
        await s.new_cog().run_tick(at(WED, 10, 2))
    assert _dms(s) == [] and _legacy_keys(s) == []
    assert s.log_entries("BOXX_SWEEP") == []

    s.mocks["decide"].return_value = _sweep()
    with _snapshot():
        await s.new_cog().run_tick(at(WED, 10, 7))
    (text,) = _dms(s)
    assert "紅線" not in text and "泊車" not in text


# ── 順序、節點與重啟 ──────────────────────────────────────────────────
async def test_rotation_runs_before_ch1_and_after_exits(s: Harness) -> None:
    order: list[str] = []
    cog = s.new_cog()
    names = [n for n in dir(cog) if n.startswith("_phase_")]
    assert "_phase_rotation_shadow" not in names

    def _spy(name: str) -> Any:
        async def _run(tick: Any) -> None:
            order.append(name)

        return _run

    for name in names:
        setattr(cog, name, _spy(name))
    await cog.run_tick(at(WED, 10, 2))
    index = order.index("_phase_core_rotation")
    assert order[index - 1] == "_phase_verify"
    assert order[index + 1] == "_phase_ch1"
    for name in ("_phase_stop_touches", "_phase_regime", "_phase_ch4"):
        assert order.index(name) < index
    assert order.index("_phase_execution") < index
    assert order.count("_phase_core_rotation") == 1


async def test_ch1_sees_record_and_ledger_in_same_tick(s: Harness) -> None:
    s.mocks["decide"].return_value = _decision()
    cog = s.new_cog()
    seen: list[tuple[Any, int]] = []

    async def _ch1(tick: Any) -> None:
        record = load_latest_core_rotation(UID)
        ledger = await tracker.load_funding_ledger(UID, WED)
        seen.append((None if record is None else record.status, len(ledger.legs)))

    with patch.object(cog._ch1, "phase_ch1", _ch1):
        await cog.run_tick(at(WED, 10, 2))
    assert seen == [("SENT", 2)]


async def test_execution_node_done_without_sweep(s: Harness) -> None:
    """執行節點只看排程動作：使用者清單讀不到也不再因歸集而重試。"""
    s.user_ids = []
    cog = s.new_cog()
    await cog.run_tick(at(WED, 10, 2))
    assert cog._node_done(mod.NODE_EXECUTION, await _tick_at(cog, at(WED, 10, 7)))


async def test_restart_does_not_resend(s: Harness) -> None:
    s.mocks["decide"].return_value = _decision()
    await s.new_cog().run_tick(at(WED, 10, 2))
    await s.new_cog().run_tick(at(WED, 10, 7))
    assert len(_dms(s)) == 1


async def test_restart_does_not_resend_sweep(s: Harness) -> None:
    s.mocks["decide"].return_value = _sweep()
    await s.new_cog().run_tick(at(WED, 10, 2))
    await s.new_cog().run_tick(at(WED, 10, 7))
    assert len(_dms(s)) == 1


async def test_sweep_then_c_sell_sends_defensive_card(s: Harness) -> None:
    s.mocks["decide"].return_value = _sweep()
    cog = s.new_cog()
    await cog.run_tick(at(WED, 10, 2))
    s.inputs = INPUTS_C
    # 歸集指令尚未反映：比照決策服務，只列防守賣出
    s.mocks["decide"].return_value = replace(
        _decision("C", (RotationOrder("SPY", "SELL", 7),)), protective_only=True
    )
    await cog.run_tick(at(WED, 11, 0))
    await s.new_cog().run_tick(at(WED, 11, 5))
    assert len(_dms(s)) == 2
    assert "賣出 SPY 7 股" in _dms(s)[1]


async def test_sweep_then_c_without_core_sell_sends_nothing(s: Harness) -> None:
    s.mocks["decide"].return_value = _sweep()
    cog = s.new_cog()
    await cog.run_tick(at(WED, 10, 2))
    s.inputs = INPUTS_C
    s.mocks["decide"].return_value = _decision("C", (RotationOrder("BOXX", "BUY", 3),))
    await cog.run_tick(at(WED, 11, 0))
    assert len(_dms(s)) == 1
    assert load_latest_core_rotation(UID) is None
    ledger = await tracker.load_funding_ledger(UID, WED)
    assert [leg.symbol for leg in ledger.legs] == ["BOXX"]


async def test_dedup_keys_are_per_user_per_day(s: Harness) -> None:
    s.mocks["decide"].return_value = _decision()
    cog = s.new_cog()
    with patch.object(core, "notify", new=AsyncMock(return_value=True)) as sent:
        await cog.run_tick(at(WED, 10, 2))
    assert sent.await_args is not None
    assert sent.await_args.kwargs["dedup_key"] == CARD != BOXX_CARD


async def test_unload_waits_for_inflight_dispatch(s: Harness) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def _queue(*args: Any, **kwargs: Any) -> None:
        started.set()
        await release.wait()

    s.bot.queue_dm = AsyncMock(side_effect=_queue)
    s.mocks["decide"].return_value = _decision()
    cog = s.new_cog()
    tick = asyncio.create_task(cog.run_tick(at(WED, 10, 2)))
    await started.wait()
    tick.cancel()
    unload = asyncio.create_task(cog.cog_unload())
    await asyncio.sleep(0)
    assert not unload.done()
    release.set()
    await unload
    assert load_latest_core_rotation(UID).status == "SENT"  # type: ignore[union-attr]


# ── 盤中體制 C 日期 ───────────────────────────────────────────────────
async def test_intraday_c_recorded_once(h: Harness) -> None:  # noqa: F811
    cog = h.new_cog()
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(WED, 11, 5))
    h.inputs = INPUTS_A
    await cog.run_tick(at(WED, 14, 0))
    h.mocks["save_c"].assert_awaited_once_with(WED)


async def test_intraday_c_recorded_when_channels_disabled(
    s: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "is_channel_enabled", AsyncMock(return_value=False))
    s.inputs = INPUTS_C
    s.mocks["decide"].return_value = _decision("C", _C_SELL)
    await s.new_cog().run_tick(at(WED, 11, 0))
    s.mocks["save_c"].assert_awaited_once_with(WED)
    s.mocks["decide"].assert_awaited()
    assert load_latest_core_rotation(UID) is None
    assert _dms(s) == []


async def test_c_outside_regular_hours_not_recorded(
    h: Harness,  # noqa: F811
) -> None:
    h.inputs = INPUTS_C
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 0))
    await cog.run_tick(at(WED, 16, 20))
    h.mocks["save_c"].assert_not_called()


async def test_failed_c_write_retries_and_does_not_block_card(s: Harness) -> None:
    s.inputs = INPUTS_C
    s.mocks["save_c"].side_effect = [RuntimeError("db"), None, None]
    s.mocks["decide"].return_value = _decision("C", _C_SELL)
    cog = s.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    assert len(_dms(s)) == 1
    for minute in (5, 10):
        await cog.run_tick(at(WED, 11, minute))
    assert s.mocks["save_c"].await_count == 2
