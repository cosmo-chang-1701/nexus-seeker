"""雷達「逼近 Flip 重點盯盤名單」與 R/R (停損) 儲存格。"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import discord
import pytest

from cogs.embed_builders.market_embeds import (
    _format_pre_flip_watch,
    _format_rr_stop_cell,
    build_radar_scan_embed,
)
from market_analysis.x_guards import MacroState
from tests.unit.test_radar_insights_grouping import _build as _build_insight_page
from tests.unit.test_radar_insights_grouping import _row as _insight_row

_FIELD = "🎯 逼近 Flip 重點盯盤名單"


def _row(
    symbol: str = "NVDA",
    *,
    price: Optional[float] = 100.0,
    flip: Optional[float] = 101.2,
    d: Optional[float] = 25.0,
) -> dict[str, Any]:
    matrix = {
        tf: {"momentum_value": 1.0, "momentum_color": "LightBlue"}
        for tf in ("W", "3D", "65m", "15m")
    }
    matrix["D"] = {"momentum_value": d, "momentum_color": "LightBlue"}
    return {
        "symbol": symbol,
        "is_rth": True,
        "quote": {"c": price, "dp": 1.0, "pc": 99.0},
        "iv_metrics": {"iv_rank": 40.0, "expected_move_weekly": 5.0},
        "max_pain": {"max_pain": 100.0},
        "gex_metrics": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gamma_flip": flip,
        },
        "gex_profile_data": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {"95.0": 10_000_000.0, "120.0": 9_000_000.0},
            "gamma_flip": flip,
        },
        "psq_result": {"momentum": 5.0, "direction": "Long", "is_squeezing": False},
        "psq_matrix": matrix,
        "uoa": [],
        "atr_15m": 1.0,
    }


def _render(rows: list[dict[str, Any]]) -> list[discord.Embed]:
    with (
        patch("database.orders.get_user_active_orders", return_value=[]),
        patch(
            "database.get_full_user_context",
            return_value=SimpleNamespace(
                can_trade_spreads=True, cash_reserve_protection=True
            ),
        ),
        patch(
            "market_analysis.insights_engine.InsightsEngine.generate_cro_insight",
            return_value=(None, None, None),
        ),
    ):
        return build_radar_scan_embed(
            rows, "WATCHLIST", 1, macro_state=MacroState("A", 1.2)
        )


def _fields(embed: discord.Embed, name: str) -> list[str]:
    return [str(f.value) for f in embed.fields if f.name == name]


@pytest.mark.parametrize(
    "price, flip, d",
    [(100.0, 101.49, 20.01), (100.0, 101.2, 25.0)],
)
def test_included(price: float, flip: float, d: float) -> None:
    body = _format_pre_flip_watch([_row(price=price, flip=flip, d=d)])
    assert body is not None and "NVDA 距 Flip" in body


@pytest.mark.parametrize(
    "price, flip, d",
    [
        (100.0, 101.5, 25.0),  # 距離恰為 1.5%
        (100.0, 101.0, 20.0),  # D 恰為 20.0
        (102.0, 101.0, 25.0),  # 已在 Flip 上方
        (100.0, 100.0, 25.0),  # 正好在 Flip
        (math.nan, 101.0, 25.0),
        (None, 101.0, 25.0),
        (100.0, math.nan, 25.0),
        (100.0, 101.0, math.nan),
        (100.0, 101.0, None),
    ],
)
def test_excluded(
    price: Optional[float], flip: Optional[float], d: Optional[float]
) -> None:
    row = _row(price=price, flip=flip, d=d)
    row["gex_profile_data"]["gex_profile"] = {}
    assert _format_pre_flip_watch([row]) is None


def test_radar_renders_field_with_distance_and_momentum() -> None:
    (embed,) = _render([_row()])
    (body,) = _fields(embed, _FIELD)
    assert "NVDA 距 Flip +1.20%｜D +25.0" in body
    assert "D 動能為價格尺度" in body


def test_field_omitted_when_empty() -> None:
    (embed,) = _render([_row(d=10.0)])
    assert _fields(embed, _FIELD) == []


def test_full_pages_cap_rows_and_stay_within_budget() -> None:
    rows = [_row(f"SY{i:02d}") for i in range(14)]
    embeds = _render(rows)
    assert len(embeds) == 2
    (body,) = _fields(embeds[0], _FIELD)
    assert body.count("距 Flip +") == 10
    assert "其餘 4 檔" in body
    assert len(body) <= 1024
    assert _fields(embeds[1], _FIELD) == []
    assert all(len(e) <= 6000 for e in embeds)
    table = "".join(str(f.value) for f in embeds[0].fields)
    assert all(f"SY{i:02d}" in table for i in range(10))
    assert any("雷達圖例" in str(f.name) for f in embeds[0].fields)


def test_too_wide_cell_shows_width_and_rr() -> None:
    # 1.5 × 6.0 = 9.0% 寬；R/R = 20 / 9 = 2.22
    assert _format_rr_stop_cell(100.0, 120.0, 6.0, None, None) == "⛔寬9.00% 2.22x"
    assert _format_rr_stop_cell(100.0, 0.0, 6.0, None, None) == "⛔寬9.00% --"


def test_width_just_over_cap_never_shows_the_cap() -> None:
    cell = _format_rr_stop_cell(100.0, 120.0, 8.51 / 1.5, None, None)
    assert cell.startswith("⛔寬8.51% ")
    # 原始寬度超限、進位至分後恰為 8.50
    cell = _format_rr_stop_cell(100.0, 120.0, 8.503 / 1.5, None, None)
    assert cell.startswith("⛔寬>8.50% ")


@pytest.mark.parametrize(
    "spot, atr",
    [(10.05, 0.8543 / 1.5), (20.03, 1.7028 / 1.5)],
)
def test_low_priced_over_cap_width_below_cap_shows_marker(
    spot: float, atr: float
) -> None:
    # 原始距離超限，但進位至分後的寬度低於 8.5%
    cell = _format_rr_stop_cell(spot, spot * 1.2, atr, None, None)
    assert cell.startswith("⛔寬>8.50% ")


@pytest.mark.parametrize(
    "flip, text",
    [
        (101.497, "距 Flip +1.49%"),
        (100.001, "距 Flip <0.01%"),
        (101.12, "距 Flip +1.12%"),
    ],
)
def test_distance_never_shows_excluded_values(flip: float, text: str) -> None:
    body = _format_pre_flip_watch([_row(flip=flip)])
    assert body is not None and text in body


@pytest.mark.parametrize(
    "d, text", [(20.001, "D +20.01"), (20.04, "D +20.04"), (25.0, "D +25.0")]
)
def test_momentum_never_shows_the_threshold(d: float, text: str) -> None:
    body = _format_pre_flip_watch([_row(d=d)])
    assert body is not None and text in body


def test_full_page_with_insights_and_hits_stays_within_budget() -> None:
    rows = []
    for i in range(10):
        row = _insight_row(f"T{i}", 77.5, 100.0, put_wall=80.0, vol_pcr=1.8, hvn=77.6)
        row["gex_metrics"]["gamma_flip"] = 78.4
        row["psq_matrix"] = {"D": {"momentum_value": 25.0}}
        rows.append(row)
    (embed,) = _build_insight_page(rows)
    (body,) = _fields(embed, _FIELD)
    assert body.count("距 Flip +") == 10
    insights = "".join(
        str(f.value) for f in embed.fields if "即時聯動警示" in str(f.name)
    )
    assert len(insights) > 500
    assert len(embed) <= 5300
    assert len(embed.fields) <= 25


def test_cell_without_call_wall_keeps_stop_price() -> None:
    assert _format_rr_stop_cell(100.0, 0.0, 1.0, None, None) == "--（$97.5）"


@pytest.mark.parametrize("atr", [None, 0.0, math.nan])
def test_cell_missing_atr(atr: Optional[float]) -> None:
    assert _format_rr_stop_cell(100.0, 120.0, atr, 99.0, None) == "--"


def test_row_without_atr15_does_not_derive_from_daily_atr() -> None:
    row = _row()
    del row["atr_15m"]
    row["atr_14"] = 5.0
    (embed,) = _render([row])
    table = "".join(str(f.value) for f in embed.fields)
    assert "($97.5)" not in table
    assert "x ($" not in table


def test_far_support_is_ignored() -> None:
    # 支撐距現價 6% → 停損寬 2.5%
    assert _format_rr_stop_cell(100.0, 120.0, 1.0, 94.0, None) == "✅8.00x ($97.5)"
