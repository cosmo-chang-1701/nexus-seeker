"""賣 Put 禁令：負 Gamma、GEX 未知、IVR > 80 或未知、財報 14 日內皆不得建議 CSP。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

import market_time
from cogs.embed_builders.market_embeds import build_radar_scan_embed
from market_analysis.index_microstructure import _empty_gex_fallback
from market_analysis.insight_generator import compute_realtime_insights
from market_analysis.intraday_pipeline.evaluation import evaluate_watchlist_symbol
from models.schemas import (
    EnhancedWatchlistMetrics,
    WatchlistEvaluation,
    WatchlistEventContext,
)
from risk_engine.nro import WatchlistRiskController

_EVAL = "market_analysis.intraday_pipeline"
_CSP = "Cash-Secured Put"


def _metrics(**overrides: Any) -> EnhancedWatchlistMetrics:
    payload: dict[str, Any] = dict(
        symbol="TEST",
        exchange="NASDAQ",
        current_price=100.0,
        buy_zone_status="Wait",
        buy_price_phase1=105.0,
        buy_price_phase2=90.0,
        buy_price_phase3=85.0,
        sell_zone_status="Wait",
        sell_price_phase1=110.0,
        sell_price_phase2=120.0,
        sell_price_phase3=130.0,
        atr_14=2.0,
        beta=1.0,
        option_skew_state="正常",
        volume_poc=100.0,
        relative_strength_spy=1.0,
        iv_rank=70.0,
    )
    payload.update(overrides)
    return EnhancedWatchlistMetrics(**payload)


async def _evaluate(
    gex: Any, *, earnings_hours: Optional[float] = None, iv_rank: float = 70.0
) -> WatchlistEvaluation:
    event = WatchlistEventContext(
        risk_mode="normal", summary="無重大事件", earnings_tte_hours=earnings_hours
    )
    fetch = (
        AsyncMock(side_effect=gex)
        if isinstance(gex, Exception)
        else AsyncMock(return_value=gex)
    )
    with patch(
        f"{_EVAL}.build_enhanced_watchlist_metrics",
        new=AsyncMock(return_value=_metrics(iv_rank=iv_rank)),
    ), patch(
        f"{_EVAL}.build_watchlist_event_context", new=AsyncMock(return_value=event)
    ), patch(
        "market_analysis.index_microstructure.get_market_regime",
        new=AsyncMock(return_value="NORMAL"),
    ), patch(
        "market_analysis.index_microstructure.fetch_symbol_gex_metrics", new=fetch
    ), patch("database.market_cache.get_fundamental_cache", return_value=None), patch(
        "services.market_data_service.get_quote",
        new=AsyncMock(return_value={"dp": 0.0}),
    ):
        result = await evaluate_watchlist_symbol("TEST")
    assert result is not None
    return result


def _gex(net_gex: Any = 100_000.0, put_wall: Any = 95.0) -> dict[str, Any]:
    return {
        "spot": 100.0,
        "net_gex": net_gex,
        "call_wall": 110.0,
        "put_wall": put_wall,
        "gex_profile": {},
    }


@pytest.mark.parametrize("iv_rank", [65.1, 80.0])
def test_nro_csp_within_ivr_band(iv_rank: float) -> None:
    plan = WatchlistRiskController.process_metrics(_metrics(iv_rank=iv_rank))
    assert plan.scenario == "premium-harvest"
    assert _CSP in plan.action_guideline


def test_nro_ivr_above_80_waits() -> None:
    plan = WatchlistRiskController.process_metrics(_metrics(iv_rank=80.1))
    assert plan.scenario == "wait"
    assert plan.alert_level == "yellow"
    assert "未持股觀望；已持股僅考慮 Covered Call" in plan.action_guideline
    assert _CSP not in plan.action_guideline


def test_nro_ivr_unknown_no_csp() -> None:
    plan = WatchlistRiskController.process_metrics(_metrics(iv_rank=None))
    assert _CSP not in plan.action_guideline


def test_nro_ivr_above_80_backwardation_stays_red() -> None:
    plan = WatchlistRiskController.process_metrics(
        _metrics(iv_rank=85.0, iv_term_structure_status="Backwardation")
    )
    assert plan.scenario == "wait"
    assert plan.alert_level == "red"


@pytest.mark.asyncio
async def test_positive_gamma_keeps_csp() -> None:
    tactical = (await _evaluate(_gex())).tactical
    assert tactical.scenario == "premium-harvest"
    assert _CSP in tactical.action_guideline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gex,reason",
    [
        (_gex(net_gex=-100_000.0, put_wall=95.0), "負 Gamma"),
        (_gex(net_gex=-100_000.0, put_wall=99.0), "負 Gamma"),
        (_gex(put_wall=101.0), "現價低於 Put Wall"),
        (_gex(net_gex=None), "GEX 資料缺失"),
        (_gex(put_wall=0.0), "GEX 資料缺失"),
        ({}, "GEX 資料缺失"),
        (RuntimeError("boom"), "GEX 資料缺失"),
    ],
)
async def test_csp_removed(gex: Any, reason: str) -> None:
    tactical = (await _evaluate(gex)).tactical
    assert _CSP not in tactical.action_guideline
    assert "禁賣 Put，觀望" in tactical.action_guideline
    assert reason in tactical.action_guideline
    assert tactical.scenario == "wait"
    assert tactical.hedge_instruction is None


@pytest.mark.asyncio
async def test_earnings_within_10_days_removes_csp() -> None:
    tactical = (await _evaluate(_gex(), earnings_hours=240.0)).tactical
    assert _CSP not in tactical.action_guideline
    assert "財報 14 日內" in tactical.action_guideline
    assert tactical.scenario == "wait"


@pytest.mark.asyncio
async def test_moat_liquidation_not_overridden() -> None:
    with patch(
        "database.market_cache.get_fundamental_cache",
        return_value={"is_broken": True, "confidence": 0.9, "reasoning": "x"},
    ):
        event = WatchlistEventContext(risk_mode="normal", summary="無重大事件")
        with patch(
            f"{_EVAL}.build_enhanced_watchlist_metrics",
            new=AsyncMock(return_value=_metrics()),
        ), patch(
            f"{_EVAL}.build_watchlist_event_context", new=AsyncMock(return_value=event)
        ), patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ), patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value=_gex(net_gex=-1.0)),
        ), patch(
            "services.market_data_service.get_quote",
            new=AsyncMock(return_value={"dp": 0.0}),
        ):
            result = await evaluate_watchlist_symbol("TEST")
    assert result is not None
    assert result.tactical.sddm_route == "LIQUIDATE (基本面破滅強制清算)"
    assert result.tactical.alert_level == "red"
    assert "護城河破滅" in result.tactical.action_guideline
    assert _CSP not in result.tactical.action_guideline


@pytest.mark.parametrize(
    "iv_rank,net_gex,allowed",
    [
        (70.0, 500_000.0, True),
        (None, 500_000.0, False),
        (85.0, 500_000.0, False),
        (70.0, None, False),
    ],
)
def test_insight_csp_gate(
    iv_rank: Optional[float], net_gex: Optional[float], allowed: bool
) -> None:
    text = compute_realtime_insights(
        {
            "symbol": "TEST",
            "spot": 80.0,
            "max_pain": 100.0,
            "skew_percentile": 90.0,
            "iv_rank": iv_rank,
            "net_gex": net_gex,
        },
        magnet_available=True,
    )
    assert ("賣出 CSP" in text) is allowed
    if not allowed:
        assert "建議觀望；持股者僅考慮 Covered Call" in text


@pytest.mark.asyncio
async def test_hedging_symbol_gex_is_unknown() -> None:
    event = WatchlistEventContext(risk_mode="normal", summary="無重大事件")
    with patch(
        f"{_EVAL}.build_enhanced_watchlist_metrics",
        new=AsyncMock(return_value=_metrics(symbol="BOXX")),
    ), patch(
        f"{_EVAL}.build_watchlist_event_context", new=AsyncMock(return_value=event)
    ), patch(
        "market_analysis.index_microstructure.get_market_regime",
        new=AsyncMock(return_value="NORMAL"),
    ), patch("database.market_cache.get_fundamental_cache", return_value=None), patch(
        "services.market_data_service.get_quote",
        new=AsyncMock(return_value={"dp": 0.0}),
    ):
        result = await evaluate_watchlist_symbol("BOXX")
    assert result is not None
    assert _CSP not in result.tactical.action_guideline
    assert "GEX 資料缺失" in result.tactical.action_guideline


def _render_radar(
    gex: dict[str, Any],
    dte_er: Optional[int] = None,
    *,
    iv_rank: Optional[float] = 70.0,
    price: float = 80.0,
    momentum: float = 1.5,
) -> str:
    """偏離 Max Pain 且高 Skew 的雷達列，即建議函式會考慮 CSP 的情境。"""
    row: dict[str, Any] = {
        "symbol": "TEST",
        "quote": {"c": price, "dp": 0.5},
        "iv_metrics": {"iv_rank": iv_rank},
        "skew": 5.0,
        "skew_percentile": 90.0,
        # 磁吸判讀需要 DTE 足夠的痛點到期日
        "max_pain": {
            "max_pain": 100.0,
            "expiry": (
                datetime.now(market_time.ny_tz).date() + timedelta(days=30)
            ).isoformat(),
        },
        "uoa": [],
        "gex_profile_data": gex,
        "psq_result": {
            "is_squeezing": False,
            "momentum": momentum,
            "signal_direction": "🟢" if momentum > 0 else "🔴",
        },
    }
    if dte_er is not None:
        row["dte_er"] = dte_er
    with patch(
        "database.notifications.get_user_notification_settings",
        return_value={
            "radar_macro_edge": False,
            "radar_alpha_signals": True,
            "radar_risk_defenses": True,
        },
    ), patch("database.orders.get_user_active_orders", return_value=[]), patch(
        "database.get_full_user_context",
        return_value=SimpleNamespace(
            can_trade_spreads=True, cash_reserve_protection=True
        ),
    ), patch(
        "market_analysis.insights_engine.InsightsEngine.generate_cro_insight",
        return_value=(None, None, None),
    ):
        embeds = build_radar_scan_embed([row], "ALL", 12345)
    parts: list[str] = []
    for e in embeds:
        parts.append(str(e.description or ""))
        parts.extend(str(f.value) for f in e.fields)
    return "\n".join(parts)


_RADAR_GEX = {"put_wall": 70.0, "call_wall": 130.0, "net_gex": 10_000_000.0}


def test_radar_positive_gex_allows_csp() -> None:
    assert "賣出 CSP" in _render_radar(_RADAR_GEX)


@pytest.mark.parametrize(
    "gex,dte_er",
    [
        (_empty_gex_fallback(), None),
        ({"put_wall": 70.0, "call_wall": 130.0, "net_gex": None}, None),
        (_RADAR_GEX, 10),
        (_RADAR_GEX, 14),
    ],
)
def test_radar_blocks_csp(gex: dict[str, Any], dte_er: Optional[int]) -> None:
    text = _render_radar(gex, dte_er)
    assert "賣出 CSP" not in text
    assert "建議觀望；持股者僅考慮 Covered Call" in text


@pytest.mark.parametrize(
    "gex,iv_rank,label",
    [
        (_RADAR_GEX, 70.0, "🟢適宜賣方"),
        (_RADAR_GEX, 80.0, "🟢適宜賣方"),
        (_RADAR_GEX, 80.1, "⚠️高IV禁賣Put"),
        (_empty_gex_fallback(), 70.0, "⚪GEX 資料不足"),
        ({"put_wall": 70.0, "call_wall": 130.0}, 70.0, "⚪GEX 資料不足"),
    ],
)
def test_radar_seller_label(gex: dict[str, Any], iv_rank: float, label: str) -> None:
    text = _render_radar(gex, iv_rank=iv_rank)
    assert label in text
    if label != "🟢適宜賣方":
        assert "適宜賣方" not in text


def _render_capped(
    gex: dict[str, Any],
    dte_er: Optional[int] = None,
    iv_rank: Optional[float] = 70.0,
) -> str:
    """現價觸及 Call Wall 且 SQZ 動能轉弱。"""
    return _render_radar(gex, dte_er, iv_rank=iv_rank, price=131.0, momentum=-1.5)


def test_call_wall_allows_sell_put() -> None:
    assert "Sell Put 獲利落袋" in _render_capped(_RADAR_GEX)


@pytest.mark.parametrize(
    "gex,dte_er,iv_rank",
    [
        ({**_RADAR_GEX, "net_gex": -10_000_000.0}, None, 70.0),
        ({**_RADAR_GEX, "net_gex": None}, None, 70.0),
        (_RADAR_GEX, None, 85.0),
        (_RADAR_GEX, None, None),
        (_RADAR_GEX, 10, 70.0),
    ],
)
def test_call_wall_blocks_sell_put(
    gex: dict[str, Any], dte_er: Optional[int], iv_rank: Optional[float]
) -> None:
    text = _render_capped(gex, dte_er, iv_rank)
    assert "Sell Put" not in text
    assert "獲利落袋" in text
