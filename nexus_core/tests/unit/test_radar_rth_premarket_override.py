"""盤中雷達列不採 IV 快取殘留的盤前旗標。"""

from types import SimpleNamespace
from typing import Any

import pytest

from cogs.embed_builders._radar_freshness import assess_radar_row
from cogs.embed_builders.market_embeds import build_radar_scan_embed
from tests.unit.test_radar_stale_note_sources import _scan_row

_IV_KINDS = ("dict", "object")


def _row(iv_kind: str, **extra: Any) -> dict[str, Any]:
    """建立 IV 帶盤前旗標的掃描列；``iv_kind`` 決定 iv_metrics 的型別。"""
    row = _scan_row(premarket=True)
    if iv_kind == "object":
        row["iv_metrics"] = SimpleNamespace(**row["iv_metrics"])
    row.update(extra)
    return row


def _stale_gex_row(iv_kind: str, **extra: Any) -> dict[str, Any]:
    row = _scan_row(premarket=True, gex_stale=True, gex_age=2400.0)
    if iv_kind == "object":
        row["iv_metrics"] = SimpleNamespace(**row["iv_metrics"])
    row.update(extra)
    return row


def _embed_text(row: dict[str, Any]) -> str:
    embeds = build_radar_scan_embed([row], "WATCHLIST", 12345)
    return "\n".join(str(f.value) for e in embeds for f in e.fields)


@pytest.mark.parametrize("iv_kind", _IV_KINDS)
def test_rth_row_ignores_premarket_flag(iv_kind: str) -> None:
    freshness = assess_radar_row(_stale_gex_row(iv_kind, is_rth=True))
    assert freshness.is_premarket is False
    assert freshness.is_benign_premarket is False
    assert freshness.compact_note() == "GEX 40分鐘前"


def test_rth_row_embed_shows_stale_mark() -> None:
    text = _embed_text(_stale_gex_row("dict", is_rth=True))
    assert "🕓 TEST" in text
    assert "🌙 TEST" not in text
    assert "GEX 40分鐘前" in text
    assert "非交易時段沿用最近收盤快照" not in text


@pytest.mark.parametrize("iv_kind", _IV_KINDS)
@pytest.mark.parametrize(
    ("extra", "note", "genuine"),
    [
        ({"gex_missing": True}, "GEX 缺失", True),
        ({"uoa_fetch_failed": True}, "UOA 抓取失敗", True),
        ({"uoa_unpolled": True}, "UOA 待補抓", False),
    ],
)
def test_rth_row_reports_missing_sources(
    iv_kind: str, extra: dict[str, Any], note: str, genuine: bool
) -> None:
    freshness = assess_radar_row(_row(iv_kind, is_rth=True, **extra))
    assert freshness.compact_note() == note
    assert freshness.is_genuine_degradation is genuine
    assert freshness.is_benign_premarket is False


@pytest.mark.parametrize("iv_kind", _IV_KINDS)
@pytest.mark.parametrize("extra", [{}, {"is_rth": False}, {"is_rth": None}])
def test_non_rth_row_keeps_premarket_behaviour(
    iv_kind: str, extra: dict[str, Any]
) -> None:
    row = _stale_gex_row(
        iv_kind,
        gex_missing=False,
        uoa_fetch_failed=True,
        uoa_unpolled=True,
        **extra,
    )
    freshness = assess_radar_row(row)
    assert freshness.is_premarket is True
    assert freshness.is_benign_premarket is True
    assert freshness.compact_note() == "GEX 40分鐘前"


@pytest.mark.parametrize("extra", [{}, {"is_rth": False}])
def test_non_rth_row_embed_keeps_moon_mark(extra: dict[str, Any]) -> None:
    text = _embed_text(_stale_gex_row("dict", **extra))
    assert "🌙 TEST" in text
    assert "🕓 TEST" not in text
