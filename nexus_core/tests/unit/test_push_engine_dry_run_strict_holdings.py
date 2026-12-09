"""單元測試：乾跑 Cog 以嚴格讀取取得持倉股數（缺值為未知，不是「沒有持倉」）。

`get_user_holdings` 會把缺少的 quantity 補成 0.0；這裡讓它回 0.0、嚴格讀取回 None，
模擬 metadata 缺 quantity 的真實情況，驗證三個讀取點走保守分支。
"""

from __future__ import annotations

import math
from typing import Any, Optional
from unittest.mock import patch

from tests.unit.test_push_engine_dry_run import (
    INPUTS_C,
    WED,
    Harness,
    M,
    _fire_inputs,
    at,
    h,  # noqa: F401  (pytest fixture)
    minus3x_row,
    stock_row,
)


def _strict(mapping: dict[str, Optional[float]]) -> Any:
    return patch(f"{M}.get_holding_quantities_strict", return_value=mapping)


async def test_missing_quantity_gives_nan_shares_not_zero(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("AAPL", 0.0)]  # 舊讀取補 0.0 的樣子
    cog = h.new_cog()
    with _strict({"AAPL": None}):
        views = await cog._holding_views(1)
    assert [v.symbol for v in views] == ["AAPL"]
    assert math.isnan(views[0].shares)
    assert math.isnan(views[0].market_value)


async def test_symbol_absent_from_strict_map_is_unknown(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("AAPL", 10.0)]
    with _strict({}):
        views = await h.new_cog()._holding_views(1)
    assert math.isnan(views[0].shares)


async def test_regime_c_missing_quantity_is_not_pure_short(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("AAPL", 0.0)]
    h.inputs = INPUTS_C
    with _strict({"AAPL": None}):
        await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "PURE_SHORT" not in " ".join(row["reasons"])
    assert "ODD_LOT_ONLY" in " ".join(row["reasons"])


async def test_strict_value_replaces_metadata_quantity(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("AAPL", 0.0, 100.0)]
    with _strict({"AAPL": 25.0}):
        views = await h.new_cog()._holding_views(1)
    assert views[0].shares == 25.0
    assert views[0].market_value == 2500.0


async def test_strict_read_exception_follows_unreadable_path(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("AAPL", 10.0)]
    with patch(f"{M}.get_holding_quantities_strict", side_effect=RuntimeError("db")):
        views = await h.new_cog()._holding_views(1)
        held = await h.new_cog()._still_held(1, "AAPL")
    assert [v.symbol for v in views] == ["?"]
    assert math.isnan(views[0].shares)
    assert held is None


async def test_still_held_unknown_quantity_is_none(h: Harness) -> None:  # noqa: F811
    h.holdings[1] = [stock_row("NVDA", 0.0)]
    cog = h.new_cog()
    with _strict({"NVDA": None}):
        assert await cog._still_held(1, "NVDA") is None
    with _strict({"NVDA": 0.0}):
        assert await cog._still_held(1, "NVDA") is False
    with _strict({"NVDA": 5.0}):
        assert await cog._still_held(1, "NVDA") is True


async def test_minus3x_unknown_quantity_records_data_gap_no_schedule(
    h: Harness,  # noqa: F811
) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row("SQQQ", 0.0)]
    with _strict({"SQQQ": None}):
        await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    gaps = h.log_entries("EXIT_DATA_INVALID")
    assert len(gaps) == 1
    assert gaps[0]["symbol"] == "SQQQ"
    assert gaps[0]["user_id"] == 1
    assert gaps[0]["verdict"] == "INFO"
