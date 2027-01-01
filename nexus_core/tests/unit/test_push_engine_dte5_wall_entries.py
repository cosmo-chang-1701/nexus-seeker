"""進場／CC 賣出／T+1／保本鎖改用 DTE>=5 CallWall 的接線測試。

近月牆仍供突破偵測；空間、上限與 R/R 用 DTE>=5 牆，缺值或紙牆不出卡。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_ch1 as ch1
from market_analysis.push_engine.channel1_right_side import (
    ch1_needs_room_wall,
    evaluate_channel1,
)
from market_analysis.push_engine.channel1_right_side import (
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    ch4_path_c_needs_room_wall,
    evaluate_channel4_path_c,
)
from market_analysis.wall_break_entry import (
    evaluate_t1_entry_gates,
    t1_needs_room_wall,
)
from services.dte5_wall_service import EntryWall
from tests.unit.test_push_engine_cc_sell_wiring import CcEnv, cc, run_at
from tests.unit.test_push_engine_channel1 import NOW as CH1_NOW
from tests.unit.test_push_engine_channel1 import _inp, _regime, _stage2
from tests.unit.test_push_engine_channel4_path_c import NOW_ET, REGIME_A, _inputs
from tests.unit.test_push_engine_dry_run import WED, Harness, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    Ch1Harness,
    c,
    evaluation,
    only_row,
    run,
)
from tests.unit.test_push_engine_dry_run import (
    _seed_breakeven_card,
    _seed_breakeven_position,
    _tick_breakeven,
)
from tests.unit.test_push_engine_entry_card_ledger import _ch4_snapshot_fields
from tests.unit.test_wall_break_entry import (
    card_for,
    card_text,
    gate,
    inputs,
    regime,
)
from tests.unit.test_wall_break_entry_service import _decide, sources

__all__ = ["c", "cc", "h"]

N = "cogs.trading.push_engine_ch1"
T1 = "services.wall_break_entry_service"
GAP = "DTE≥5 CallWall 缺值（fail-closed）"


def _room(wall: float) -> dict[str, Any]:
    return {"use_room_wall": True, "room_wall": wall}


def _card_text(c_or_cc: Harness) -> str:
    embed = c_or_cc.mocks["notify"].await_args_list[-1].kwargs["embed"]
    return " ".join([embed.description or ""] + [f.value for f in embed.fields])


# ── Tier 1 純函式 ────────────────────────────────────────────────────


def test_ch1_room_and_rr_use_room_wall_not_near_wall() -> None:
    near = _inp(call_wall=102.0)  # 近月牆僅 +2%：空間不足
    assert evaluate_channel1(near, _regime(), CH1_NOW).status == "VETOED"
    result = evaluate_channel1(
        _inp(call_wall=102.0, **_room(110.0)), _regime(), CH1_NOW
    )
    assert result.status == "ENTRY"
    same_wall = evaluate_channel1(_inp(call_wall=110.0), _regime(), CH1_NOW)
    assert result.rr == pytest.approx(same_wall.rr)


def test_ch1_missing_room_wall_is_vetoed_without_near_wall_fallback() -> None:
    result = evaluate_channel1(
        _inp(call_wall=130.0, use_room_wall=True, room_wall_gap=GAP),
        _regime(),
        CH1_NOW,
    )
    assert result.status == "VETOED"
    assert GAP in result.reasons
    assert result.retest is None


def test_ch1_stage2_keeps_near_wall_for_breakout_detection() -> None:
    """段位 2：「站上原 CallWall」仍看近月牆，新頂牆空間改用 DTE>=5 牆。"""
    result = evaluate_channel1(
        _stage2(new_call_wall=111.0, **_room(125.0)), _regime(), CH1_NOW
    )
    assert result.status == "ENTRY"
    same_wall = evaluate_channel1(_stage2(new_call_wall=125.0), _regime(), CH1_NOW)
    assert result.rr == pytest.approx(same_wall.rr)
    assert result.breakout_wall == pytest.approx(106.0)
    assert result.new_call_wall == pytest.approx(111.0)


def test_ch1_needs_room_wall_only_when_other_gates_pass() -> None:
    assert ch1_needs_room_wall(_inp(call_wall=101.0), _regime(), CH1_NOW)
    below_vwap = _inp(spot=98.0)
    assert not ch1_needs_room_wall(below_vwap, _regime(), CH1_NOW)
    assert not ch1_needs_room_wall(_inp(), _regime("B"), CH1_NOW)


# ── Tier 1 接線 ──────────────────────────────────────────────────────


async def test_ch1_loads_wall_and_names_basis_on_card(c: Ch1Harness) -> None:
    c.entry_wall = EntryWall("OK", 120.0, (date(2026, 12, 11),))
    c.result = evaluation("ENTRY", breakout_wall=108.0, new_call_wall=110.0)
    with patch(f"{N}.ch1_needs_room_wall", return_value=True):
        await run(c, WED, 11, 45)
    assert c.entry_wall_calls == [("NVDA", 100.0)]
    used = c.evaluated[0]
    assert used.use_room_wall and used.room_wall == 120.0
    assert used.call_wall == 110.0  # 近月牆仍供偵測
    assert "目標牆基準：DTE≥5 CallWall $120.00" in _card_text(c.base)
    diag = only_row(c)["payload"]["diagnostics"]
    assert diag["wall_basis"] == "DTE5" and diag["dte5_call_wall"] == 120.0


async def test_ch1_missing_wall_sends_no_card_and_logs_gap(
    c: Ch1Harness, caplog: pytest.LogCaptureFixture
) -> None:
    c.entry_wall = EntryWall("MISSING")
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.ch1_needs_room_wall", return_value=True),
        caplog.at_level(logging.INFO),
    ):
        await run(c, WED, 11, 45)
    c.base.mocks["notify"].assert_not_awaited()
    assert any(GAP in str(row["payload"]) for row in c.ch1_rows())


async def test_ch1_other_veto_does_not_load_wall(c: Ch1Harness) -> None:
    c.snapshot_fields = {"session_vwap": 105.0}  # 現價低於 VWAP
    await run(c, WED, 11, 45)
    assert c.entry_wall_calls == []


# ── 通道 4 ──────────────────────────────────────────────────────────


async def _run_ch4(c: Ch1Harness, **fields: Any) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = {**_ch4_snapshot_fields(), **fields}
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 11, 45)


async def test_ch4_card_uses_dte5_wall(c: Ch1Harness) -> None:
    c.entry_wall = EntryWall("OK", 130.0)
    await _run_ch4(c, call_wall=100.5)  # 近月牆貼著現價仍可准入
    c.base.mocks["notify"].assert_awaited_once()
    assert "DTE≥5 CallWall $130.00" in _card_text(c.base)
    card = c.record_entry_card.await_args_list[0].args[2]
    assert card.breakout_wall == 130.0  # 上檔天花板
    assert card.call_wall_at_entry == 100.5  # 近月牆照舊入帳


@pytest.mark.parametrize("status", ["MISSING", "THIN"])
async def test_ch4_unusable_wall_sends_no_card(c: Ch1Harness, status: str) -> None:
    c.entry_wall = EntryWall(status)  # type: ignore[arg-type]
    await _run_ch4(c)
    c.base.mocks["notify"].assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    assert c.entry_wall_calls == [("NVDA", 100.0)]
    rows = c.base.log_entries(ch1.EVENT_CH4)
    assert any(c.entry_wall.gap in str(row) for row in rows), rows


async def test_ch4_other_veto_does_not_load_wall(c: Ch1Harness) -> None:
    await _run_ch4(c, atr_15m=None)
    assert c.entry_wall_calls == []
    c.base.mocks["notify"].assert_not_awaited()


def test_ch4_path_c_room_wall_replaces_monthly_wall() -> None:
    base = _inputs(ex_weekly_call_wall=None, use_room_wall=True)
    assert ch4_path_c_needs_room_wall(base, REGIME_A, NOW_ET)
    missing = evaluate_channel4_path_c(base, REGIME_A, NOW_ET)
    assert missing.status == "VETOED"
    assert any("DTE≥5 Call Wall 缺失" in r for r in missing.reasons)
    ok = evaluate_channel4_path_c(
        _inputs(use_room_wall=True, room_call_wall=560.0), REGIME_A, NOW_ET
    )
    assert ok.status == "ENTRY" and ok.new_call_wall == pytest.approx(560.0)
    other = _inputs(use_room_wall=True, spot=440.0)
    assert not ch4_path_c_needs_room_wall(other, REGIME_A, NOW_ET)


# ── T+1 ─────────────────────────────────────────────────────────────


def test_t1_gates_and_card_use_room_wall() -> None:
    market = inputs(new_call_wall=100.5, use_room_wall=True, room_wall=112.0)
    decision = evaluate_t1_entry_gates(market)
    assert decision.all_passed
    assert decision.target_wall == 112.0 and decision.new_call_wall == 100.5
    text = card_text(card_for(market))
    assert "目標DTE≥5 頂牆 $112.00" in text
    assert "新頂牆 $100.50（近月）" in text


def test_t1_missing_room_wall_blocks_without_fallback() -> None:
    decision = evaluate_t1_entry_gates(
        inputs(new_call_wall=130.0, use_room_wall=True, room_wall_gap=GAP)
    )
    assert not decision.all_passed
    assert GAP in gate(decision, "room_rr").lines


def test_t1_needs_room_wall_only_when_other_gates_pass() -> None:
    assert t1_needs_room_wall(inputs(new_call_wall=100.5))
    assert not t1_needs_room_wall(inputs(regime=regime("B")))
    assert not t1_needs_room_wall(inputs(spot=None))


async def test_t1_service_loads_wall_lazily_and_logs_gap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loader = AsyncMock(return_value=EntryWall("MISSING"))
    with sources(**{f"{T1}.load_entry_call_wall": loader}), caplog.at_level(
        logging.INFO
    ):
        decision = await _decide()
    loader.assert_awaited_once()
    assert not decision.all_passed
    assert GAP in gate(decision, "room_rr").lines
    assert GAP in caplog.text

    loader.reset_mock()
    with sources(
        **{
            f"{T1}.load_entry_call_wall": loader,
            f"{T1}.read_macro_events_between": AsyncMock(side_effect=RuntimeError),
            f"{T1}.get_macro_month_status": lambda key: None,
        }
    ):
        blocked = await _decide()
    loader.assert_not_awaited()
    assert any("未評估" in line for line in gate(blocked, "room_rr").lines)


# ── CC 賣出 ─────────────────────────────────────────────────────────


async def test_cc_sell_uses_dte5_wall_and_names_basis(cc: CcEnv) -> None:
    await run_at(cc, cc.base.new_cog())
    assert cc.wall_calls == [("NVDA", 99.5)]
    assert "牆位基準：DTE≥5 CallWall $100.00" in _card_text(cc.base)


@pytest.mark.parametrize("wall", [None, 110.0])
async def test_cc_sell_no_card_when_wall_missing_or_far(
    cc: CcEnv, wall: float | None, caplog: pytest.LogCaptureFixture
) -> None:
    """缺值不退回進場時牆位（100，原本會出卡）；DTE>=5 牆距離過遠亦不出卡。"""
    cc.wall = wall
    with caplog.at_level(logging.INFO):
        await run_at(cc, cc.base.new_cog())
    assert cc.notify_calls() == []
    assert (GAP in caplog.text) is (wall is None)


# ── Ch4 保本鎖 ──────────────────────────────────────────────────────


async def _breakeven(h: Harness, entry_wall: EntryWall) -> tuple[Any, AsyncMock]:
    """進場價 100、突破牆 120、現價 102（未達保本浮盈門檻 +2.5%）。"""
    await _seed_breakeven_position()
    await _seed_breakeven_card(99.0)
    loader = AsyncMock(return_value=entry_wall)
    with (
        patch("cogs.trading.push_engine_dry_run.load_entry_call_wall", new=loader),
        patch(
            "cogs.trading.push_engine_dry_run.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value={"call_wall": 120.0}),
        ),
    ):
        rows = await _tick_breakeven(h, 102.0)
    return rows, loader


async def test_breakeven_nearer_dte5_wall_triggers_and_names_basis(
    h: Harness,
) -> None:
    rows, loader = await _breakeven(h, EntryWall("OK", 101.5))
    assert [r["payload"]["action"] for r in rows] == ["CH4_BREAKEVEN_LOCK"]
    assert loader.await_args is not None
    assert loader.await_args.args[:2] == ("NVDA", 100.0)  # 以進場價找第一道牆
    assert "第一 CallWall 基準：DTE≥5" in str(rows[0]["payload"])


@pytest.mark.parametrize("entry_wall", [EntryWall("MISSING"), EntryWall("OK", 140.0)])
async def test_breakeven_missing_or_farther_wall_keeps_current_behaviour(
    h: Harness, entry_wall: EntryWall
) -> None:
    rows, _ = await _breakeven(h, entry_wall)
    assert rows == []
