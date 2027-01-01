"""通道 4 因 R/R／空間被擋時附加的第 0 段 B 單行檢查。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import pytest

from cogs.embed_builders._core import _MAX_TOTAL_LEN
from cogs.embed_builders._x_channel_route import (
    Stage0bContext,
    build_stage0b_hint,
)
from cogs.embed_builders.squeeze_entry_embeds import create_squeeze_entry_embed
from cogs.unified_terminal.symbol_deep_dive import (
    _load_mdd_level,
    _load_stage0b_context,
    _load_valve_blocked,
)
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_SYSTEMIC,
)
from market_analysis.squeeze_entry import (
    ResistanceContext,
    ResistanceZone,
    SqueezeEvaluation,
    evaluate_squeeze_entry,
)
from market_analysis.squeeze_entry.evaluator import apply_channel_stop
from market_time import ny_tz
from services.dte5_wall_service import EntryWall
from tests.unit.test_x_channel_route import (
    MACRO_B,
    _build,
    _cap,
    _data,
    _matrix,
    _pin,
    _render,
    _tab,
)
from tests.unit.test_x_panel_timeframe_coherence import _worst_case_data

PREFIX = "🐟 第 0 段 B 檢查："
HY_OK = replace(
    INITIAL_HY_OAS_STATE,
    effective_tier=TIER_NORMAL,
    hysteresis_locked=False,
    data_available=True,
    last_fred_date=date(2026, 12, 14),
)
MACRO_OK = replace(MACRO_B, hy_oas_state=HY_OK)


def _hint(**over: Any) -> str:
    args: dict[str, Any] = {
        "spot": 108.3,
        "low_20d": 100.0,
        "momentum_65m": 0.42,
        "rvol_15m": 1.7,
        "rr": 0.72,
        "regime": "B",
        "vts_ratio": 0.94,
        "hy_oas_tier": TIER_NORMAL,
        "valve_blocked": False,
        "mdd_level": "NORMAL",
    }
    args.update(over)
    return build_stage0b_hint(**args)


def test_format_all_pass() -> None:
    assert _hint() == (
        "🐟 第 0 段 B 檢查：20D乖離 +8.3% (✅ ≤+12%)｜65m 0.42 (✅ >0)｜"
        "15m量比 1.7x (✅ ≥1.5x)｜R/R 0.72x (✅ ≥0.60x) → 符合候選"
    )


@pytest.mark.parametrize(
    "over",
    [{"spot": 112.1}, {"momentum_65m": 0.0}, {"rvol_15m": 1.49}, {"rr": 0.59}],
)
def test_each_check_alone_fails(over: dict[str, Any]) -> None:
    text = _hint(**over)
    assert text.endswith("→ 未達標")
    assert text.count("❌") == 1


@pytest.mark.parametrize(
    "over",
    [{"spot": 112.0}, {"momentum_65m": 1e-6}, {"rvol_15m": 1.5}, {"rr": 0.60}],
)
def test_boundaries_pass(over: dict[str, Any]) -> None:
    assert _hint(**over).endswith("→ 符合候選")


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf")])
@pytest.mark.parametrize(
    "key,label",
    [
        ("spot", "20D乖離"),
        ("low_20d", "20D乖離"),
        ("momentum_65m", "65m"),
        ("rvol_15m", "15m量比"),
        ("rr", "R/R"),
    ],
)
def test_missing_value_is_na_and_fails(key: str, label: str, bad: Any) -> None:
    text = _hint(**{key: bad})
    assert f"{label} N/A (❌ " in text
    assert text.endswith("→ 未達標")


@pytest.mark.parametrize(
    "over",
    [
        {"regime": "C"},
        {"vts_ratio": 1.01},
        {"hy_oas_tier": TIER_SYSTEMIC},
        {"valve_blocked": True},
        {"mdd_level": "YELLOW"},
    ],
)
def test_red_lines_close_stage0(over: dict[str, Any]) -> None:
    assert _hint(**over).endswith("→ [第 0 段已關閉]")


@pytest.mark.parametrize(
    "over", [{"vts_ratio": 1.0}, {"hy_oas_tier": TIER_CAUTION}, {"regime": "A"}]
)
def test_red_line_controls_stay_open(over: dict[str, Any]) -> None:
    assert _hint(**over).endswith("→ 符合候選")


@pytest.mark.parametrize(
    "key", ["regime", "vts_ratio", "hy_oas_tier", "valve_blocked", "mdd_level"]
)
def test_unknown_state_closes_stage0(key: str) -> None:
    assert _hint(**{key: None}).endswith("→ [第 0 段已關閉]（狀態未知）")


# ── 路由附加行 ─────────────────────────────────────────────────────────
def _route_lines(**over: Any) -> list[str]:
    args: dict[str, Any] = {
        "macro": MACRO_OK,
        "low_20d": 140.0,
        "rvol_15m": 1.7,
        "stage0b": Stage0bContext(
            entry_call_wall=151.70, valve_blocked=False, mdd_level="NORMAL"
        ),
    }
    args.update(over)
    route = _build(**args)
    assert route is not None and route.channel == "CH4"
    return [x for x in route.detail_lines if x.startswith(PREFIX)]


def test_line_added_when_rr_blocks() -> None:
    # 首牆 152.40：空間 2.27% 通過、R/R 0.91x 未過
    lines = _route_lines(call_wall=152.40)
    assert len(lines) == 1
    assert "R/R 0.72x (✅ ≥0.60x) → 符合候選" in lines[0]


def test_line_added_when_room_blocks() -> None:
    # 首牆 151.11：空間 1.40%
    assert len(_route_lines(call_wall=151.11)) == 1


def test_no_line_when_rr_and_room_pass() -> None:
    assert _route_lines(call_wall=155.0) == []
    assert _route_lines(call_wall=155.0, ch4_active_ticker="AMD") == []


def test_wall_missing_is_na_without_weekly_fallback() -> None:
    lines = _route_lines(stage0b=Stage0bContext(None, False, "NORMAL"))
    assert "R/R N/A (❌ " in lines[0]


def test_sto_read_failure_voids_stage0b_rr() -> None:
    assert "R/R N/A" in _route_lines(sto_records_ok=False)[0]


def test_unknown_hy_marks_closed() -> None:
    assert _route_lines(macro=MACRO_B)[0].endswith("[第 0 段已關閉]（狀態未知）")


@pytest.mark.parametrize(
    "over",
    [{"hysteresis_locked": True}, {"last_fred_date": None}, {"data_available": False}],
)
def test_hy_follows_live_throttle_semantics(over: dict[str, Any]) -> None:
    macro = replace(MACRO_B, hy_oas_state=replace(HY_OK, **over))
    assert "[第 0 段已關閉]" in _route_lines(call_wall=152.40, macro=macro)[0]
    assert _route_lines(call_wall=152.40)[0].endswith("→ 符合候選")


def test_panel_passes_context() -> None:
    data = _data(
        macro_state=MACRO_OK,
        stage0b_context=Stage0bContext(151.70, False, "NORMAL"),
        rvol_15m=1.7,
        low_20d=140.0,
    )
    _render(data)
    assert PREFIX in _tab(data)


def _worst_tab() -> tuple[discord.Embed, list[str]]:
    """以最壞情況資料組出 🔐 進場檢核頁籤（含通道路由明細）。"""
    data = _worst_case_data(extreme=True)
    spot = float(data["price"])
    matrix = _matrix()
    resistance = ResistanceContext(
        atr_1d=14.14,
        overhead=ResistanceZone(bottom=290.0, top=295.0, touches=4),
        is_approaching=True,
        broken=ResistanceZone(bottom=270.0, top=275.0, touches=3),
    )
    data.update(
        macro_state=MACRO_OK,
        squeeze_eval=SqueezeEvaluation(
            evaluate_squeeze_entry(matrix, resistance, spot=spot),
            matrix,
            resistance,
            spot=spot,
        ),
        stage0b_context=Stage0bContext(320.0, None, None),
        low_20d=260.0,
        sto_cap_records=(_cap(320.0),),
        pin_noise=_pin(ex_weekly_call_wall=300.0),
    )
    _render(data)
    route = data["x_channel_route"]
    ev = apply_channel_stop(
        data["squeeze_eval"],
        stop=route.stop_price,
        max_stop_width_pct=route.stop_cap_pct,
        spot=spot,
    )
    lines: list[str] = data["x_channel_route_lines"]
    embed = create_squeeze_entry_embed(
        "MRVL",
        ev,
        passed=ev.result.passed,
        reason=ev.result.reason,
        entry_price=spot,
        stop_loss=ev.result.stop,
        trading_strategy="DYNAMIC",
        dynamic_regime="REGIME_I_PULLBACK",
        gate_note=data["track_gate_verdict"].line(),
        route_lines=lines,
        route_label=route.gate.label,
        max_stop_width_pct=route.stop_cap_pct,
        iv_failed=True,
    )
    return embed, lines


def test_entry_tab_worst_case_budget() -> None:
    embed, lines = _worst_tab()
    assert any(x.startswith(PREFIX) for x in lines)
    text = "\n".join(f.value or "" for f in embed.fields)
    for line in lines:
        assert line in text, line

    sent = embed.to_dict()
    assert [f["value"] for f in sent["fields"]] == [f.value for f in embed.fields]
    assert all(len(f["value"]) <= 1024 for f in sent["fields"])
    total = len(sent.get("title") or "") + len(sent.get("description") or "")
    total += len(sent["footer"]["text"])
    total += sum(len(f["name"]) + len(f["value"]) for f in sent["fields"])
    assert total <= _MAX_TOTAL_LEN, total


# ── 深度分析頁預取 ─────────────────────────────────────────────────────
_VALVE = "services.escape_valve_service.get_escape_valve_entry_block"
_MDD = "services.mdd_guard_service.get_effective_mdd_view"
_WALL = "cogs.unified_terminal.symbol_deep_dive.load_entry_call_wall"


@pytest.mark.asyncio
async def test_valve_blocked_values() -> None:
    for block, expected in (
        (None, False),
        (SimpleNamespace(read_failed=False), True),
        (SimpleNamespace(read_failed=True), None),
    ):
        with patch(_VALVE, new=AsyncMock(return_value=block)):
            assert await _load_valve_blocked(1) is expected
    with patch(_VALVE, new=AsyncMock(side_effect=RuntimeError("x"))):
        assert await _load_valve_blocked(1) is None


_EOD = "services.mdd_guard_service.has_eod_reading"
_NOW_ET = datetime(2026, 12, 15, 11, 0, tzinfo=ny_tz)
_LAST_CLOSE = date(2026, 12, 14)


def _view(**over: Any) -> SimpleNamespace:
    args: dict[str, Any] = {
        "state": "NORMAL",
        "last_dd": -0.01,
        "last_eval_trade_date": _LAST_CLOSE,
    }
    args.update(over)
    return SimpleNamespace(**args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over,eod,expected",
    [
        ({}, True, "NORMAL"),
        ({"last_eval_trade_date": None}, True, None),
        ({"last_eval_trade_date": date(2026, 12, 1)}, True, None),
        ({"last_eval_trade_date": date(2026, 12, 16)}, True, None),
        ({}, False, None),
        ({"last_dd": None}, True, None),
        ({"last_dd": float("nan")}, True, None),
        ({"state": "RED", "last_dd": None, "last_eval_trade_date": None}, False, "RED"),
    ],
)
async def test_mdd_level_values(
    over: dict[str, Any], eod: bool, expected: str | None
) -> None:
    with (
        patch(_MDD, new=AsyncMock(return_value=_view(**over))),
        patch(_EOD, new=AsyncMock(return_value=eod)),
    ):
        assert await _load_mdd_level(1, _NOW_ET) == expected


@pytest.mark.asyncio
async def test_mdd_level_read_failure_is_unknown() -> None:
    with patch(_MDD, new=AsyncMock(side_effect=RuntimeError("x"))):
        assert await _load_mdd_level(1, _NOW_ET) is None
    with (
        patch(_MDD, new=AsyncMock(return_value=_view())),
        patch(_EOD, new=AsyncMock(side_effect=RuntimeError("x"))),
    ):
        assert await _load_mdd_level(1, _NOW_ET) is None


@pytest.mark.asyncio
async def test_context_only_fetched_when_channel4_allowed() -> None:
    wall = AsyncMock(return_value=EntryWall("OK", 155.0))
    with (
        patch(_WALL, new=wall),
        patch(_VALVE, new=AsyncMock(return_value=None)),
        patch(_MDD, new=AsyncMock(side_effect=RuntimeError("x"))),
    ):
        closed = replace(MACRO_B, allow_channel4=False)
        assert await _load_stage0b_context(1, "SPCX", 149.0, _NOW_ET, closed) is None
        assert wall.await_count == 0
        ctx = await _load_stage0b_context(1, "SPCX", 149.0, _NOW_ET, MACRO_B)
    assert ctx == Stage0bContext(155.0, False, None)
