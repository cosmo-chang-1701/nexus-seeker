"""跨面板 GEX Flip 緩衝解析與路由套用測試。"""

from __future__ import annotations

import math
from typing import Optional

import pytest

from market_analysis.push_engine.router import route_regime
from market_analysis.spx_flip_buffer import (
    BufferSnapshot,
    format_buffer_note,
    resolve_effective_buffer,
    snapshot_from_prices,
)


def _snap(
    buffer: Optional[float],
    spot_ts: Optional[float] = None,
    flip_ts: Optional[float] = None,
) -> BufferSnapshot:
    return BufferSnapshot(buffer, spot_ts, flip_ts)


def _panels(macro: float, holdings: float, watch: float) -> dict[str, BufferSnapshot]:
    return {
        "Macro": _snap(macro),
        "Holdings": _snap(holdings),
        "Watchlist": _snap(watch),
    }


def test_min_of_panels_blocks_aggressive_unlock() -> None:
    res = resolve_effective_buffer(_panels(1.08, 0.66, 0.92))
    assert res.effective_buffer_pct == 0.66
    assert res.fail_safe_applied is True
    assert res.source == "MIN"
    assert res.panel_buffers == (
        ("Macro", 1.08),
        ("Holdings", 0.66),
        ("Watchlist", 0.92),
    )
    decision = route_regime(
        None, None, 15.0, 0.9, False, hy_oas_tier="NORMAL", buffer=res
    )
    assert decision.regime == "A"
    assert decision.spx_buffer_pct == 0.66
    assert decision.unlock_aggressive_equity is False
    assert decision.buffer_fail_safe_applied is True
    assert decision.panel_buffers == res.panel_buffers


def test_agreeing_panels_unlock_aggressive_equity() -> None:
    res = resolve_effective_buffer(_panels(1.08, 1.08, 1.08))
    assert res.fail_safe_applied is False
    assert format_buffer_note(res) is None
    decision = route_regime(
        None, None, 15.0, 0.9, False, hy_oas_tier="NORMAL", buffer=res
    )
    assert decision.unlock_aggressive_equity is True


@pytest.mark.parametrize("other,flagged", [(0.71, False), (0.72, True)])
def test_mismatch_tolerance(other: float, flagged: bool) -> None:
    res = resolve_effective_buffer({"a": _snap(0.66), "b": _snap(other)})
    assert res.fail_safe_applied is flagged
    assert res.effective_buffer_pct == 0.66


def test_note_text() -> None:
    res = resolve_effective_buffer({"即時報價": _snap(1.08), "GEX 快照": _snap(0.66)})
    assert format_buffer_note(res) == (
        "⚠️ 各面板 GEX Flip 緩衝不一致（即時報價 +1.08%／GEX 快照 +0.66%），"
        "已採最小值 +0.66%"
    )


def test_newest_synced_snapshot_is_authoritative() -> None:
    res = resolve_effective_buffer(
        {"quote": _snap(0.4, 1000.0, 400.0), "synced": _snap(0.9, 1000.0, 1000.0)}
    )
    assert (res.source, res.effective_buffer_pct) == ("SYNCED", 0.9)
    assert res.fail_safe_applied is False
    # 對照：同步快照不是最新現價時退回 min
    older = resolve_effective_buffer(
        {"quote": _snap(0.4, 1001.0, 400.0), "synced": _snap(0.9, 1000.0, 1000.0)}
    )
    assert (older.source, older.effective_buffer_pct) == ("MIN", 0.4)
    assert older.fail_safe_applied is True


@pytest.mark.parametrize("bad", [None, math.nan, math.inf])
def test_invalid_panel_ignored(bad: Optional[float]) -> None:
    res = resolve_effective_buffer({"bad": _snap(bad), "ok": _snap(0.8)})
    assert (res.effective_buffer_pct, res.source) == (0.8, "SINGLE")
    assert res.panel_buffers == (("ok", 0.8),)


@pytest.mark.parametrize(
    "spot,flip",
    [
        (math.nan, 100.0),
        (100.0, math.inf),
        (0.0, 100.0),
        (100.0, -1.0),
        (True, 100.0),
        (None, 100.0),
        ("x", 100.0),
    ],
)
def test_snapshot_rejects_bad_prices(spot: object, flip: object) -> None:
    assert snapshot_from_prices(spot, flip, 1.0, 1.0).buffer_pct is None


def test_snapshot_percent_points() -> None:
    snap = snapshot_from_prices("99.65", 100.0, math.nan, 5)
    assert snap.buffer_pct == pytest.approx(-0.35)
    assert (snap.spot_ts, snap.flip_ts) == (None, 5.0)


def test_all_invalid_routes_unknown() -> None:
    res = resolve_effective_buffer({"bad": _snap(None)})
    assert (res.effective_buffer_pct, res.source) == (None, "NONE")
    decision = route_regime(101.0, 100.0, 15.0, 0.9, False, buffer=res)
    assert decision.regime == "UNKNOWN"
    assert decision.spx_buffer_pct is None
    assert decision.allow_channel1 is False


def test_min_spot_ts_and_lag_filter() -> None:
    panels = {"old": _snap(-0.9, 100.0), "new": _snap(0.8, 1100.0), "no_ts": _snap(0.9)}
    res = resolve_effective_buffer(panels)
    assert res.panel_buffers == (("new", 0.8), ("no_ts", 0.9))
    # 對照：落後 900 秒以內保留
    panels["old"] = _snap(-0.9, 200.0)
    assert resolve_effective_buffer(panels).effective_buffer_pct == -0.9
    assert resolve_effective_buffer(panels, min_spot_ts=201.0).panel_buffers == (
        ("new", 0.8),
        ("no_ts", 0.9),
    )


@pytest.mark.parametrize(
    "eff,regime,zone",
    [(0.0, "A", None), (-0.01, "B", "SHALLOW"), (-1.0, "B", "SHALLOW")],
)
def test_route_uses_effective_buffer(
    eff: float, regime: str, zone: Optional[str]
) -> None:
    res = resolve_effective_buffer({"a": _snap(eff)})
    # spot/flip 指向相反體制，仍以解析後緩衝為準
    decision = route_regime(700.0, 600.0, 30.0, 1.2, False, buffer=res)
    assert (decision.regime, decision.regime_b_zone) == (regime, zone)
    assert decision.spx_buffer_pct == eff


def test_route_deep_breach_from_buffer_is_regime_c() -> None:
    res = resolve_effective_buffer({"a": _snap(-1.01)})
    assert route_regime(700.0, 600.0, 22.0, 1.01, False, buffer=res).regime == "C"


def test_route_without_buffer_has_default_metadata() -> None:
    decision = route_regime(612.0, 600.0, 15.0, 0.9, False)
    assert decision.buffer_fail_safe_applied is False
    assert decision.panel_buffers == ()
    assert decision.phase is None
