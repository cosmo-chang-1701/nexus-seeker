"""Max Pain 磁吸判讀只採 DTE >= 5 的到期日。"""

from datetime import date, datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders.market_embeds import build_radar_scan_embed
from cogs.embed_builders.portfolio_embeds import get_scenario_guidance
from market_analysis.insight_generator import compute_realtime_insights
from market_analysis.sentiment.max_pain import MAGNET_MIN_DTE, select_magnet_pain
from market_time import ny_tz
from tests.unit.test_embed_builder import (
    _triple_confluence_base_result,
    _triple_confluence_patches,
    get_embed_text,
)

_TODAY = date(2026, 12, 1)


def _expiry(dte: int, today: Optional[date] = None) -> str:
    base = today or datetime.now(ny_tz).date()
    return (base + timedelta(days=dte)).isoformat()


def _mp(dte: int, strike: float = 100.0, today: date = _TODAY) -> dict[str, Any]:
    return {"expiry": _expiry(dte, today), "max_pain": strike}


@pytest.mark.parametrize(("dte", "usable"), [(0, False), (4, False), (5, True)])
def test_min_dte_boundary(dte: int, usable: bool) -> None:
    assert MAGNET_MIN_DTE == 5
    assert (select_magnet_pain(_mp(dte), [], _TODAY) is not None) is usable


def test_falls_back_to_nearest_eligible_month_entry() -> None:
    picked = select_magnet_pain(
        _mp(2, 100.0), [_mp(12, 130.0), _mp(7, 120.0), _mp(4, 110.0)], _TODAY
    )
    assert picked == {"expiry": _expiry(7, _TODAY), "max_pain": 120.0, "dte": 7}


@pytest.mark.parametrize(
    "item",
    [
        {"max_pain": 100.0},
        {"expiry": None, "max_pain": 100.0},
        {"expiry": "WEEKLY", "max_pain": 100.0},
        {"expiry": "2026-12-11", "max_pain": float("nan")},
        {"expiry": "2026-12-11", "max_pain": float("inf")},
        {"expiry": "2026-12-11", "max_pain": True},
        {"expiry": "2026-12-11", "max_pain": 0.0},
        {"expiry": "2026-12-11", "max_pain": None},
        {
            "expiry": "2026-12-11",
            "max_pain": 100.0,
            "circuit_breaker_triggered": True,
        },
        100.0,
    ],
)
def test_unusable_inputs(item: Any) -> None:
    assert select_magnet_pain(item, [item], _TODAY) is None


async def _radar_text(row: dict[str, Any]) -> str:
    with patch("database.user_settings.get_full_user_context") as ctx:
        ctx.return_value = MagicMock(can_trade_spreads=True)
        with (
            patch("database.orders.get_user_active_orders", return_value=[]),
            patch(
                "market_analysis.sentiment_engine.SentimentEngine."
                "fetch_and_calculate_iv_metrics",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            embeds = build_radar_scan_embed([row], "ALL", 1)
            return "\n".join(get_embed_text(e) for e in embeds)


def _row(
    headline_dte: int,
    month: Optional[list[dict[str, Any]]] = None,
    price: float = 88.0,
    net_gex: float = 1_000_000.0,
) -> dict[str, Any]:
    today = datetime.now(ny_tz).date()
    return {
        "symbol": "TEST",
        "quote": {"c": price, "dp": -1.0},
        "iv_metrics": {"iv_rank": 35.0, "expected_move_weekly": 5.0},
        "dte_er": 40,
        "skew": 0.5,
        "skew_percentile": 60.0,
        "max_pain": _mp(headline_dte, 100.0, today),
        "month_max_pains": month or [],
        "uoa": [],
        "gex_metrics": {"put_wall": 50.0, "call_wall": 0.0, "net_gex": net_gex},
        "psq_result": {"is_squeezing": False, "momentum": 0.0},
        "psq_matrix": {
            "D": {"momentum_value": 0.0, "momentum_color": "Neutral"},
            "15m": {"momentum_value": 0.0, "momentum_color": "Neutral"},
        },
    }


@pytest.mark.parametrize("dte", [0, 2, 4])
async def test_radar_mutes_magnet_near_expiry(dte: int) -> None:
    text = await _radar_text(_row(dte))
    assert "磁吸" not in text


async def test_radar_uses_far_expiry_when_headline_near() -> None:
    today = datetime.now(ny_tz).date()
    text = await _radar_text(_row(2, [_mp(7, 110.0, today)]))
    assert "超跌磁吸" in text
    assert "$110.0" in text


async def test_radar_keeps_negative_gamma_warning_near_expiry() -> None:
    text = await _radar_text(_row(2, price=94.0, net_gex=-5e8))
    assert "負 Gamma，勿抄底" in text
    assert "磁吸" not in text


@pytest.mark.parametrize("available", [True, False])
def test_insight_magnet_wording_follows_flag(available: bool) -> None:
    text = compute_realtime_insights(
        {"symbol": "TEST", "spot": 88.0, "max_pain": 100.0, "iv_rank": 10.0},
        magnet_available=available,
    )
    assert ("磁吸" in text) is available


def test_insight_magnet_defaults_to_unavailable() -> None:
    text = compute_realtime_insights(
        {"symbol": "TEST", "spot": 112.0, "max_pain": 100.0}
    )
    assert "磁吸" not in text
    assert "拉回修正" not in text


def test_scenario_guidance_states_level_only_when_unavailable() -> None:
    assert get_scenario_guidance(88.0, 100.0) == "最大痛點 $100.00。"
    assert "磁吸" in get_scenario_guidance(88.0, 100.0, magnet_available=True)


async def test_radar_keeps_put_wall_crisis_when_magnet_deviation_is_small() -> None:
    """主痛點 DTE 2（偏離 -12%）、磁吸痛點 DTE 9（偏離 -7%）：底牆危機警示不得消失。"""
    today = datetime.now(ny_tz).date()
    row = _row(2, [_mp(9, 95.0, today)], price=88.0, net_gex=-5e8)
    row["gex_metrics"]["put_wall"] = 87.0
    text = await _radar_text(row)
    assert "嚴禁任何左側接刀行為" in text
    assert "強支撐" not in text


@pytest.mark.parametrize(("dte", "expected"), [(1, False), (4, False), (5, True)])
def test_far_pain_warning_and_confluence_require_min_dte(
    dte: int, expected: bool
) -> None:
    row = _triple_confluence_base_result(
        skew_percentile=98.0,
        month_max_pains=[_mp(dte, 95.0, datetime.now(ny_tz).date())],
        uoa=[],
    )
    with _triple_confluence_patches():
        embeds = build_radar_scan_embed([row], "ALL", 1)
    text = "\n".join(get_embed_text(e) for e in embeds)
    assert ("下行磁吸預警" in text) is expected
    assert ("三重結構性風險合流" in text) is expected


async def test_radar_no_pullback_wording_above_near_expiry_pain() -> None:
    text = await _radar_text(_row(2, price=120.0))
    assert "籌碼斷層" not in text
    assert "壓回" not in text


@pytest.mark.parametrize(
    "extra",
    [{"skew_percentile": 90.0}, {"uoa_calls_vol": 900.0, "uoa_puts_vol": 100.0}],
)
def test_insight_unavailable_magnet_is_defensive_below_pain(
    extra: dict[str, float],
) -> None:
    text = compute_realtime_insights(
        {"symbol": "TEST", "spot": 88.0, "max_pain": 100.0, "iv_rank": 40.0, **extra}
    )
    assert "操作上建議保持現貨防禦，嚴禁單腿操作" in text
    for banned in ("磁吸", "CSP", "Bull Put Spread", "逢低吸納"):
        assert banned not in text


@pytest.mark.parametrize("spot", [88.0, 112.0])
def test_insight_low_ivr_unavailable_magnet_gives_no_option_buy(spot: float) -> None:
    text = compute_realtime_insights(
        {"symbol": "TEST", "spot": spot, "max_pain": 100.0, "iv_rank": 10.0}
    )
    assert "避免賣出期權的 Vega 擴張風險" in text
    assert "Long Put" not in text
    assert "Long Call" not in text
