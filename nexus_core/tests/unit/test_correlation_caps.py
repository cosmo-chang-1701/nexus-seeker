"""細分主題／GICS 大板塊相關性上限純函式。"""

from __future__ import annotations

import math
from typing import Optional

import pytest

from market_analysis.push_engine.correlation_caps import (
    MAX_SUBSECTOR_STOCKS,
    SECTOR_MAX_PCT,
    SUBSECTOR_MAX_PCT,
    UNCLASSIFIED_NAME,
    CorrelationLot,
    CorrelationRoom,
    GroupWeight,
    display_name,
    evaluate_correlation_room,
    summarize_groups,
)

NAV = 100_000.0
SEMI = "Semiconductors"
SOFT = "Software - Infrastructure"
TECH = "Technology"


def lot(
    symbol: str,
    value: Optional[float],
    theme: Optional[str] = SEMI,
    sector: Optional[str] = TECH,
    exempt: bool = False,
    pending: bool = False,
) -> CorrelationLot:
    return CorrelationLot(symbol, value, theme, sector, exempt, pending)


def room(
    lots: list[CorrelationLot],
    symbol: str = "NEW",
    theme: Optional[str] = SEMI,
    sector: Optional[str] = TECH,
    nav: Optional[float] = NAV,
) -> CorrelationRoom:
    return evaluate_correlation_room(
        lots, symbol=symbol, theme=theme, sector=sector, nav=nav
    )


def theme_group(lots: list[CorrelationLot], name: str = SEMI) -> GroupWeight:
    return next(
        g for g in summarize_groups(lots, NAV) if g.kind == "THEME" and g.name == name
    )


def test_constants() -> None:
    assert (MAX_SUBSECTOR_STOCKS, SUBSECTOR_MAX_PCT, SECTOR_MAX_PCT) == (4, 0.5, 0.75)


def test_three_names_forty_pct_leaves_ten() -> None:
    result = room([lot("A", 20_000), lot("B", 10_000), lot("C", 10_000)])
    assert result.ok and result.reasons == ()
    assert result.remaining_usd == pytest.approx(10_000.0)
    assert (result.theme_count, result.theme_pct) == (3, pytest.approx(0.40))
    assert result.sector_pct == pytest.approx(0.40)


def test_four_names_blocks_by_count() -> None:
    held = [lot(s, 8_750) for s in "ABCD"]
    result = room(held)
    assert not result.ok and result.remaining_usd == 0.0
    assert "4/4 檔" in result.reasons[0]
    assert room(held[:3]).ok
    # 既有持股加碼不受檔數限制，僅受權重限制
    add_on = room(held, symbol="A")
    assert add_on.ok and add_on.remaining_usd == pytest.approx(15_000.0)


def test_pending_only_candidate_is_still_subject_to_count() -> None:
    held = [lot(s, 5_000) for s in "ABCD"]
    own_card = lot("NEW", 5_000, pending=True)
    blocked = room([*held, own_card])
    assert not blocked.ok and "4/4 檔" in blocked.reasons[0]
    assert room([*held, lot("NEW", 5_000)]).ok
    # 只有三檔他股時，候選的待登記卡是第四檔
    assert room([*held[:3], own_card]).ok
    # 已持有加上待登記加碼卡仍視為持有
    assert room([*held, lot("NEW", 5_000), own_card]).ok


def test_two_names_at_fifty_pct_blocks_by_weight() -> None:
    result = room([lot("A", 30_000), lot("B", 20_000)])
    assert not result.ok and "50% 上限" in result.reasons[0]
    assert room([lot("A", 30_000), lot("B", 19_999)]).ok


def test_single_name_at_thirty_three_pct_leaves_seventeen() -> None:
    assert room([lot("A", 33_000)]).remaining_usd == pytest.approx(17_000.0)


def test_theme_drift_locks_new_and_add_on_without_reduction_wording() -> None:
    drifted = [lot("A", 54_000)]
    group = theme_group(drifted)
    assert group.locked and group.drifted
    assert group.weight_pct == pytest.approx(0.54)
    for symbol in ("NEW", "A"):
        result = room(drifted, symbol=symbol)
        assert not result.ok and result.remaining_usd == 0.0
        assert "減" not in "".join(result.reasons)
    safe = theme_group([lot("A", 40_000)])
    assert not safe.locked and not safe.drifted


def test_sector_drift_locks_other_theme() -> None:
    held = [lot("A", 40_000), lot("B", 36_000, theme=SOFT)]
    sector = next(g for g in summarize_groups(held, NAV) if g.kind == "SECTOR")
    assert sector.locked and sector.drifted and sector.count == 2
    result = room(held, theme="Consumer Electronics")
    assert not result.ok and "板塊「資訊科技」" in result.reasons[0]
    assert room(held, theme="Banks", sector="Financial Services").ok


def test_sector_headroom_smaller_than_theme_wins() -> None:
    held = [lot("A", 10_000), lot("B", 60_000, theme=SOFT)]
    assert room(held).remaining_usd == pytest.approx(5_000.0)


def test_unknown_candidate_classification_blocks() -> None:
    for theme, sector in ((None, TECH), (SEMI, None)):
        result = room([], theme=theme, sector=sector)
        assert not result.ok
        assert result.reasons == ("細分主題／板塊資料未知",)
    assert room([]).ok


def test_unknown_holding_classification_counts_in_both() -> None:
    unknown = [lot("X", 45_000, theme=None, sector=None)]
    result = room(unknown, theme=SEMI)
    assert result.theme_pct == pytest.approx(0.45)
    assert result.sector_pct == pytest.approx(0.45)
    assert result.remaining_usd == pytest.approx(5_000.0)
    known = [lot("X", 45_000, theme="Banks", sector="Financial Services")]
    assert room(known).remaining_usd == pytest.approx(50_000.0)


@pytest.mark.parametrize("value", [None, math.nan, math.inf, 0.0])
def test_unknown_market_value_blocks(value: Optional[float]) -> None:
    assert not room([lot("A", value)]).ok
    assert room([lot("A", 1_000.0)]).ok


@pytest.mark.parametrize("nav", [None, math.nan, 0.0, -1.0])
def test_invalid_nav_blocks(nav: Optional[float]) -> None:
    assert not room([], nav=nav).ok


def test_exempt_lots_and_core_symbols_are_ignored() -> None:
    held = [
        lot("ETF", 90_000, exempt=True),
        lot("SPY", 90_000),
        lot("QQQ", 90_000),
        lot("BOXX", None),
        lot("TQQQ", None),
    ]
    result = room(held)
    assert result.ok
    assert result.theme_count == 0
    assert result.remaining_usd == pytest.approx(50_000.0)
    assert summarize_groups(held, NAV) == ()
    assert room([], symbol="SPY", theme=None, sector=None).remaining_usd is None


def test_lots_of_one_symbol_merge() -> None:
    held = [lot("A", 10_000), lot("a", 5_000)]
    result = room(held)
    assert result.theme_count == 1
    assert result.remaining_usd == pytest.approx(35_000.0)
    assert not room([lot("A", 10_000), lot("A", None)]).ok


def test_summary_marks_unknown_values_and_unclassified() -> None:
    groups = summarize_groups(
        [lot("A", None), lot("X", 60_000, theme=None, sector=None)], NAV
    )
    by_key = {(g.kind, g.name): g for g in groups}
    assert by_key[("THEME", SEMI)].weight_pct is None
    assert by_key[("THEME", SEMI)].locked
    unclassified = by_key[("SECTOR", UNCLASSIFIED_NAME)]
    assert unclassified.weight_pct == pytest.approx(0.6)
    assert not unclassified.locked and not unclassified.drifted


def test_display_name_falls_back_to_source() -> None:
    assert display_name(SEMI) == "半導體"
    assert display_name("Leisure") == "Leisure"
