"""高 Skew 在 LONG_GAMMA + 日線 SQZ 擴張 + CallWall 動態上移情境下之豁免與 #1 優先追蹤測試。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cogs.embed_builders.portfolio_embeds import (
    create_strategic_dash_embed,
    create_tactical_symbol_embed,
)
from market_analysis.insight_generator import compute_realtime_insights
from market_analysis.intraday_pipeline import (
    build_watchlist_skew_rule_commentary,
    evaluate_watchlist_symbol,
)
from market_analysis.intraday_pipeline.pipeline import (
    IntradayScanPipeline,
    _is_evaluation_skew_exempt,
    _sort_watchlist_by_priority,
)
from market_analysis.sentiment.skew_taxonomy import (
    PRIORITY_TRACKING_BADGE,
    is_broad_market_positive,
    is_long_gamma_sqz_callwall_exempt,
    priority_tracking_rank,
)
from market_analysis.squeeze_entry.shadow_vetoes import compute_shadow_vetoes
from market_analysis.wall_break import (
    BarSnapshot,
    OptionsSnapshot,
    WallBreakTrigger,
    classify_wall_break,
)
from models.execution import ExecutionDecision, MarketCondition, Signal
from models.schemas import (
    EnhancedWatchlistMetrics,
    WatchlistEvaluation,
    WatchlistEventContext,
    WatchlistTacticalPlan,
)
from services.execution_router import ExecutionRouter


def _metrics(**overrides: Any) -> EnhancedWatchlistMetrics:
    payload: dict[str, Any] = {
        "symbol": "NVDA",
        "exchange": "NASDAQ",
        "current_price": 140.0,
        "buy_zone_status": "🟢 觀察區",
        "buy_price_phase1": 130.0,
        "buy_price_phase2": 124.0,
        "buy_price_phase3": 118.0,
        "sell_zone_status": "⚪ 觀察",
        "sell_price_phase1": 150.0,
        "sell_price_phase2": 155.0,
        "sell_price_phase3": 160.0,
        "rsi_14": 58.0,
        "atr_14": 4.0,
        "beta": 1.3,
        "ma20": 135.0,
        "ma50": 130.0,
        "ma200": 120.0,
        "iv_rank": 45.0,
        "iv_percentile": 50.0,
        "option_skew": 5.0,
        "skew_percentile": 95.0,
        "option_skew_state": "左偏 (Put 昂貴)",
        "pcr": 0.25,
        "volume_poc": 134.0,
        "gex_max_put_wall": 128.0,
        "gex_max_call_wall": 150.0,
        "relative_strength_spy": 1.1,
        "squeeze_status": False,
        "squeeze_momentum": 1.8,
    }
    payload.update(overrides)
    return EnhancedWatchlistMetrics(**payload)


def _event(earnings_tte_hours: float | None = None) -> WatchlistEventContext:
    return WatchlistEventContext(
        earnings_tte_hours=earnings_tte_hours,
        risk_mode="event-lock" if earnings_tte_hours is not None else "normal",
        summary="事件風控測試",
    )


def _tactical(**overrides: Any) -> WatchlistTacticalPlan:
    payload: dict[str, Any] = {
        "scenario": "wait",
        "sddm_route": "WAIT (觀望 / 待機)",
        "action_guideline": "價格仍在防守框架內",
        "dynamic_grid_step": 2.0,
        "alert_level": "green",
        "capital_retreat_required": False,
    }
    payload.update(overrides)
    return WatchlistTacticalPlan(**payload)


# ------------------------------------------------------------------ 1. SSOT


def test_ssot_exemption_requires_all_three_conditions() -> None:
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 1.5, call_wall=155.0, previous_call_wall=145.0
        )
        is True
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 0.2, call_wall_reanchored_up=True
        )
        is True
    )
    # 負/零/缺失 Net GEX
    assert (
        is_long_gamma_sqz_callwall_exempt(
            -1.0, 1.5, call_wall=155.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            0.0, 1.5, call_wall=155.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            None, 1.5, call_wall=155.0, previous_call_wall=145.0
        )
        is False
    )
    # SQZ 未擴張 / 負值 / 缺失
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 0.0, call_wall=155.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, -0.5, call_wall=155.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0,
            1.5,
            call_wall=155.0,
            previous_call_wall=145.0,
            is_sqz_expanding=False,
        )
        is False
    )
    # CallWall 未上移（持平、下移、缺值或前值 <= 0）
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 1.5, call_wall=145.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 1.5, call_wall=140.0, previous_call_wall=145.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 1.5, call_wall=155.0, previous_call_wall=None
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 1.5, call_wall=155.0, previous_call_wall=0.0
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            float("nan"), 1.5, call_wall_reanchored_up=True
        )
        is False
    )


def test_ssot_exemption_deterioration_overrides() -> None:
    """F-11 回歸：低於 Gamma Flip、W/3D 轉負、15m 轉負或減速、上方負泥淖、逼近負 PutWall 一律取消豁免。"""
    base_kwargs: dict[str, Any] = {
        "call_wall": 380.0,
        "previous_call_wall": 370.0,
        "spot": 372.0,
        "gamma_flip": 370.0,
        "w_momentum": 1.2,
        "d3_momentum": 0.8,
        "m15_momentum": 0.4,
        "m15_color": "LightBlue",
        "has_overhead_neg_swamp": False,
        "near_neg_put_wall": False,
    }
    assert is_long_gamma_sqz_callwall_exempt(1_000_000.0, 2.0, **base_kwargs) is True

    # NET：現價 $367.73 低於 Gamma Flip $370
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "spot": 367.73, "gamma_flip": 370.0}
        )
        is False
    )
    # 哨兵值 0.0 不應誤觸發低於 Flip
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "spot": 367.73, "gamma_flip": 0.0}
        )
        is True
    )

    # NET：15m 黃燈減速 (DarkBlue) 與上方負 Gamma 泥淖 ($375 / 84.3M)
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "m15_color": "DarkBlue"}
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "has_overhead_neg_swamp": True}
        )
        is False
    )

    # INTC / SNDK：週線或 3 日線動能為負
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "w_momentum": -1.5}
        )
        is False
    )
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "d3_momentum": -0.4}
        )
        is False
    )

    # INTC：逼近負 Gamma 助跌 PutWall ($55.60 vs $55)
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "near_neg_put_wall": True}
        )
        is False
    )

    # SKHY：15m 動能轉負
    assert (
        is_long_gamma_sqz_callwall_exempt(
            1_000_000.0, 2.0, **{**base_kwargs, "m15_momentum": -0.3}
        )
        is False
    )


def test_broad_market_positive_and_priority_rank() -> None:
    assert is_broad_market_positive("NORMAL") is True
    assert is_broad_market_positive("SHORT_GAMMA_CRITICAL") is False
    assert is_broad_market_positive("SYSTEMIC_LIQUIDITY_CRISIS") is False
    assert is_broad_market_positive(None) is False

    assert priority_tracking_rank(True, "NORMAL") == 1
    assert priority_tracking_rank(True, "SHORT_GAMMA_CRITICAL") is None
    assert priority_tracking_rank(False, "NORMAL") is None


# ------------------------------------------------------------------ 2. evaluation.py


async def _run_eval(
    metrics: EnhancedWatchlistMetrics,
    symbol_gex: dict[str, Any],
    *,
    market_regime: str = "NORMAL",
    earnings_tte_hours: float | None = None,
) -> WatchlistEvaluation | None:
    with (
        patch(
            "market_analysis.intraday_pipeline.build_enhanced_watchlist_metrics",
            new_callable=AsyncMock,
            return_value=metrics,
        ),
        patch(
            "market_analysis.intraday_pipeline.build_watchlist_event_context",
            new_callable=AsyncMock,
            return_value=_event(earnings_tte_hours),
        ),
        patch("database.market_cache.get_fundamental_cache", return_value=None),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value=market_regime,
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new_callable=AsyncMock,
            return_value=symbol_gex,
        ),
        patch("database.cache.get_kv_cache", return_value=None),
        patch("database.cache.save_kv_cache", new_callable=AsyncMock),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 140.0, "dp": 1.2},
        ),
    ):
        return await evaluate_watchlist_symbol("NVDA")


@pytest.mark.asyncio
async def test_evaluation_exempt_preserves_green_and_tags_priority_1() -> None:
    res = await _run_eval(
        _metrics(skew_percentile=95.0, pcr=0.25, squeeze_momentum=2.1),
        {
            "net_gex": 500_000.0,
            "call_wall": 155.0,
            "previous_call_wall": 145.0,
            "put_wall": 125.0,
            "gex_profile": {},
        },
        market_regime="NORMAL",
        earnings_tte_hours=48.0,
    )
    assert res is not None
    assert res.tactical.alert_level == "green"
    assert res.tactical.capital_retreat_required is False
    assert (
        "建議立即提高現金比重或退守大盤流動性資產" not in res.tactical.action_guideline
    )
    assert "僅限現貨防守減碼" not in res.tactical.action_guideline
    assert "豁免高 Skew 恐慌賣出" in res.tactical.action_guideline
    assert PRIORITY_TRACKING_BADGE in res.tactical.action_guideline


@pytest.mark.asyncio
async def test_evaluation_non_exempt_triggers_red_and_retreat() -> None:
    # CallWall 未上移（持平）-> 不豁免
    res = await _run_eval(
        _metrics(skew_percentile=95.0, pcr=0.25, squeeze_momentum=2.1),
        {
            "net_gex": 500_000.0,
            "call_wall": 145.0,
            "previous_call_wall": 145.0,
            "put_wall": 125.0,
            "gex_profile": {},
        },
        market_regime="NORMAL",
    )
    assert res is not None
    assert res.tactical.alert_level == "red"
    assert res.tactical.capital_retreat_required is True
    assert "建議立即提高現金比重或退守大盤流動性資產" in res.tactical.action_guideline


@pytest.mark.asyncio
async def test_evaluation_crisis_still_locks_exempt_ticker_and_omits_rank1() -> None:
    res = await _run_eval(
        _metrics(skew_percentile=95.0, pcr=0.25, squeeze_momentum=2.1),
        {
            "net_gex": 500_000.0,
            "call_wall": 155.0,
            "previous_call_wall": 145.0,
            "put_wall": 125.0,
            "gex_profile": {},
        },
        market_regime="SYSTEMIC_LIQUIDITY_CRISIS",
    )
    assert res is not None
    assert res.tactical.alert_level == "red"
    assert res.tactical.capital_retreat_required is True
    assert PRIORITY_TRACKING_BADGE not in res.tactical.action_guideline
    assert "不觸發資金撤退" not in res.tactical.action_guideline


@pytest.mark.asyncio
async def test_evaluation_market_cache_fallback_propagates_to_downstream_consumers() -> (
    None
):
    orig_gex: dict[str, Any] = {
        "net_gex": 500_000.0,
        "call_wall": 155.0,
        "put_wall": 125.0,
        "gex_profile": {},
    }
    with patch(
        "database.market_cache.get_market_cache",
        return_value={"previous_call_wall": 145.0},
    ):
        res = await _run_eval(
            _metrics(
                skew_percentile=95.0, pcr=0.25, iv_rank=85.0, squeeze_momentum=2.1
            ),
            orig_gex,
            market_regime="NORMAL",
            earnings_tte_hours=48.0,
        )

    assert "previous_call_wall" not in orig_gex
    assert res is not None
    assert isinstance(res.symbol_gex, dict)
    assert res.symbol_gex.get("previous_call_wall") == 145.0
    assert res.tactical.alert_level == "green"
    assert res.tactical.capital_retreat_required is False
    assert _is_evaluation_skew_exempt(res) is True

    commentary = build_watchlist_skew_rule_commentary(
        res.metrics,
        res.tactical,
        event_context=res.event_context,
        symbol_gex=res.symbol_gex,
        market_regime="NORMAL",
    )
    assert "正 Gamma 強勢豁免" in commentary
    assert PRIORITY_TRACKING_BADGE in commentary
    assert "僅限現貨防守減碼" not in commentary


@pytest.mark.asyncio
async def test_evaluation_malformed_previous_call_wall_falls_back_safely() -> None:
    metrics = _metrics(skew_percentile=95.0, pcr=0.25, squeeze_momentum=2.1)
    with patch(
        "database.market_cache.get_market_cache",
        return_value={"previous_call_wall": "not-a-number"},
    ):
        res = await _run_eval(
            metrics,
            {
                "net_gex": 500_000.0,
                "call_wall": 155.0,
                "previous_call_wall": "malformed",
                "put_wall": 131.0,
                "gex_profile": {},
            },
            market_regime="NORMAL",
        )

    assert res is not None
    assert res.metrics.gex_max_put_wall == 131.0
    assert res.tactical.alert_level == "red"
    assert res.tactical.capital_retreat_required is True


# ------------------------------------------------------------------ 3. skew_commentary.py


def test_skew_commentary_exemption_and_fallback() -> None:
    m = _metrics(skew_percentile=95.0, pcr=0.25, iv_rank=85.0, squeeze_momentum=1.5)
    t = _tactical()
    ev = _event(earnings_tte_hours=72.0)

    exempt_txt = build_watchlist_skew_rule_commentary(
        m,
        t,
        event_context=ev,
        net_gex=100_000.0,
        call_wall=155.0,
        previous_call_wall=145.0,
        market_regime="NORMAL",
    )
    assert "僅限現貨防守減碼" not in exempt_txt
    assert "防禦" not in exempt_txt
    assert "正 Gamma 強勢豁免" in exempt_txt
    assert PRIORITY_TRACKING_BADGE in exempt_txt

    # 未豁免（call_wall 缺失）保留既有防禦/背離邏輯
    non_exempt_txt = build_watchlist_skew_rule_commentary(m, t, event_context=ev)
    assert "結構性情緒背離" in non_exempt_txt


# ------------------------------------------------------------------ 4. pipeline.py


def test_sort_watchlist_by_priority_promotes_exempt_only_when_normal() -> None:
    ev_normal = WatchlistEvaluation(
        metrics=_metrics(symbol="AAA", squeeze_momentum=-1.0),
        tactical=_tactical(),
        event_context=_event(),
        symbol_gex={"net_gex": -100.0, "call_wall": 150.0, "previous_call_wall": 145.0},
    )
    ev_exempt = WatchlistEvaluation(
        metrics=_metrics(symbol="BBB", squeeze_momentum=2.0),
        tactical=_tactical(),
        event_context=_event(),
        symbol_gex={
            "net_gex": 500_000.0,
            "call_wall": 155.0,
            "previous_call_wall": 145.0,
        },
    )
    ev_exempt_2 = WatchlistEvaluation(
        metrics=_metrics(symbol="CCC", squeeze_momentum=1.0),
        tactical=_tactical(),
        event_context=_event(),
        symbol_gex={
            "net_gex": 200_000.0,
            "call_wall": 160.0,
            "previous_call_wall": 150.0,
        },
    )

    items: list[tuple[str, WatchlistEvaluation | None]] = [
        ("AAA", ev_normal),
        ("BBB", ev_exempt),
        ("CCC", ev_exempt_2),
    ]
    sorted_normal = _sort_watchlist_by_priority(items, "NORMAL")
    assert [sym for sym, _ in sorted_normal] == ["BBB", "CCC", "AAA"]

    sorted_crisis = _sort_watchlist_by_priority(items, "SHORT_GAMMA_CRITICAL")
    assert [sym for sym, _ in sorted_crisis] == ["AAA", "BBB", "CCC"]


def test_is_evaluation_skew_exempt_handles_lightweight_simple_namespace() -> None:
    empty_stub: Any = SimpleNamespace()
    partial_stub: Any = SimpleNamespace(
        metrics=SimpleNamespace(squeeze_momentum=1.5),
    )
    assert _is_evaluation_skew_exempt(empty_stub) is False
    assert _is_evaluation_skew_exempt(partial_stub) is False


@pytest.mark.asyncio
async def test_pipeline_run_loop_dispatches_exempt_first_and_keeps_advisor() -> None:
    pipe = IntradayScanPipeline(MagicMock())
    pipe.is_running = True

    ev_plain = WatchlistEvaluation(
        metrics=_metrics(symbol="AAA", squeeze_momentum=-1.0),
        tactical=_tactical(),
        event_context=_event(),
        symbol_gex={"net_gex": -100.0, "call_wall": 140.0, "previous_call_wall": 145.0},
    )
    ev_exempt = WatchlistEvaluation(
        metrics=_metrics(symbol="BBB", squeeze_momentum=2.0),
        tactical=_tactical(),
        event_context=_event(),
        symbol_gex={
            "net_gex": 500_000.0,
            "call_wall": 155.0,
            "previous_call_wall": 145.0,
        },
    )

    dispatched: list[str] = []

    async def _mock_eval(ticker: str) -> WatchlistEvaluation:
        return ev_exempt if ticker == "BBB" else ev_plain

    async def _mock_advisor(
        uid: int, ticker: str, watchlist_eval: Any, ctx: Any, now_ny: Any
    ) -> None:
        dispatched.append(ticker)

    async def _stop(_secs: Any) -> None:
        pipe.is_running = False

    now_ny = datetime(2026, 6, 5, 10, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    with (
        patch(
            "market_analysis.intraday_pipeline.pipeline.is_market_open",
            return_value=True,
        ),
        patch("market_analysis.intraday_pipeline.pipeline.datetime") as dt_cls,
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch("database.get_all_user_ids", return_value=[1]),
        patch(
            "database.get_full_user_context",
            return_value=SimpleNamespace(user_id=1, load_failed=False),
        ),
        patch("database.get_user_holdings", return_value=[]),
        patch("database.get_all_trade_positions", return_value=[]),
        patch("database.get_user_watchlist", return_value=[("AAA", 1), ("BBB", 1)]),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
        patch("market_analysis.evaluation_recorder.flush_evaluations", AsyncMock()),
        patch(
            "services.notification_dispatch_recorder.flush_dispatch_records",
            AsyncMock(),
        ),
        patch("asyncio.sleep", side_effect=_stop),
        patch.object(pipe, "evaluate_watchlist_symbol", side_effect=_mock_eval),
        patch.object(pipe, "_dispatch_entry_advisor_alert", side_effect=_mock_advisor),
        patch.object(pipe, "_dispatch_wall_break_alerts", new_callable=AsyncMock),
    ):
        dt_cls.now.return_value = now_ny
        await pipe._run_loop()

    assert dispatched == ["BBB", "AAA"]


@pytest.mark.asyncio
async def test_pipeline_advisor_not_suppressed_for_skew_only_red_when_exempt() -> None:
    pipe = IntradayScanPipeline(MagicMock())
    ev_skew_red = WatchlistEvaluation(
        metrics=_metrics(symbol="NVDA", squeeze_momentum=2.0),
        tactical=_tactical(
            alert_level="red", sddm_route="WAIT (機構避險背離/尾部風險警戒)"
        ),
        event_context=_event(),
        symbol_gex={
            "net_gex": 500_000.0,
            "call_wall": 155.0,
            "previous_call_wall": 145.0,
        },
    )
    called = False

    async def _fake_resolve(_sym: str) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    with (
        patch.object(pipe, "_resolve_candidate_radar", side_effect=_fake_resolve),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "market_analysis.intraday_pipeline.entry_advisor.evaluate_entry_advice",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(passed=False),
        ),
    ):
        await pipe._dispatch_entry_advisor_alert(
            1,
            "NVDA",
            ev_skew_red,
            SimpleNamespace(trading_strategy="RIGHT_SIDE"),
            datetime(2026, 6, 5, 10, 15, 0),
        )
    assert called is True


# ------------------------------------------------------------------ 5. wall_break


def test_wall_break_skew_gate_exempt_on_breakout() -> None:
    trig = WallBreakTrigger(
        direction="BREAKOUT",
        trigger="CLOSE_BEYOND",
        old_wall=145.0,
        buffer=0.5,
        penetration=1.5,
        anchor_trade_date="2026-10-28",
        bar_time=datetime(2026, 10, 29, 11, 15),
        close=147.0,
    )
    bar = BarSnapshot(
        bar_time=datetime(2026, 10, 29, 11, 15),
        open=144.5,
        high=147.5,
        low=144.4,
        close=147.0,
        volume=5000.0,
        avg_volume_20=1000.0,
        projected_day_volume=5000.0,
        daily_volume_sma20=1000.0,
    )
    opt_exempt = OptionsSnapshot(
        gex_profile={145.0: 5000.0},
        skew_percentile=92.0,
        skew_is_fallback=False,
        uoa=[{"type": "CALL", "action": "BTO", "strike": 155.0}],
        net_gex=500_000.0,
        sqz_momentum=1.5,
        call_wall=155.0,
        previous_call_wall=145.0,
    )
    res_exempt = classify_wall_break(trig, bar, opt_exempt)
    skew_gate = next(g for g in res_exempt.gates if g.key == "skew")
    assert skew_gate.status == "UNKNOWN"
    assert "豁免高 Skew 否決" in skew_gate.detail
    assert res_exempt.verdict != "FAKE"

    # 負面案例：SQZ 未擴張 -> 仍為 FAIL -> FAKE
    opt_non_exempt = OptionsSnapshot(
        gex_profile={145.0: 5000.0},
        skew_percentile=92.0,
        skew_is_fallback=False,
        uoa=[{"type": "CALL", "action": "BTO", "strike": 155.0}],
        net_gex=500_000.0,
        sqz_momentum=-0.5,
        call_wall=155.0,
        previous_call_wall=145.0,
    )
    res_non_exempt = classify_wall_break(trig, bar, opt_non_exempt)
    assert next(g for g in res_non_exempt.gates if g.key == "skew").status == "FAIL"
    assert res_non_exempt.verdict == "FAKE"


@pytest.mark.asyncio
async def test_wall_break_service_passes_exemption_fields_to_options_snapshot() -> None:
    from services.wall_break_service import WallBreakMonitor

    mon = WallBreakMonitor(detect_only=True)
    evaluation = SimpleNamespace(
        metrics=SimpleNamespace(
            symbol="NVDA",
            current_price=147.0,
            skew_percentile=92.0,
            skew_is_fallback=False,
            squeeze_momentum=1.8,
        ),
        symbol_gex={
            "call_wall": 155.0,
            "put_wall": 125.0,
            "net_gex": 500_000.0,
            "previous_call_wall": 145.0,
            "gex_profile": {"145": 5000.0, "155": 9000.0},
            "expiry": "2026-10-30",
        },
    )
    idx = pd.to_datetime(["2026-10-28 15:45", "2026-10-29 11:00", "2026-10-29 11:15"])
    df_15m = pd.DataFrame(
        [
            {
                "Open": 143.0,
                "High": 144.0,
                "Low": 142.5,
                "Close": 143.5,
                "Volume": 1000.0,
            },
            {
                "Open": 144.0,
                "High": 144.5,
                "Low": 143.8,
                "Close": 144.2,
                "Volume": 1000.0,
            },
            {
                "Open": 144.5,
                "High": 147.5,
                "Low": 144.4,
                "Close": 147.0,
                "Volume": 5000.0,
            },
        ],
        index=idx,
    )
    df_1d = pd.DataFrame(
        {"Volume": [1000.0] * 25},
        index=pd.date_range(end="2026-10-28", periods=25, freq="D"),
    )

    async def _hist(
        sym: str, period: str = "1y", interval: str = "1d", **kw: Any
    ) -> pd.DataFrame:
        return df_15m if interval == "15m" else df_1d

    captured_opts: list[OptionsSnapshot] = []
    real_classify = classify_wall_break

    def _spy_classify(trig: Any, bar: Any, opts: OptionsSnapshot) -> Any:
        captured_opts.append(opts)
        return real_classify(trig, bar, opts)

    now_et = datetime(2026, 10, 29, 11, 30, tzinfo=ZoneInfo("America/New_York"))
    with (
        patch("services.wall_break_service._now_et", return_value=now_et),
        patch(
            "services.wall_break_service.trim_to_confirmed_15m_bars",
            side_effect=lambda d: d,
        ),
        patch(
            "services.wall_break_service.market_time.get_last_completed_trading_date",
            return_value="2026-10-28",
        ),
        patch(
            "services.wall_break_service.get_latest_wall_anchor_before",
            return_value={
                "trade_date": "2026-10-28",
                "call_wall": 145.0,
                "put_wall": 125.0,
            },
        ),
        patch("services.wall_break_service.get_wall_break_event", return_value=None),
        patch(
            "services.wall_break_service.insert_wall_break_event",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "services.wall_break_service.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"h": 147.5, "l": 143.5},
        ),
        patch(
            "services.wall_break_service.market_data_service.get_history_df",
            side_effect=_hist,
        ),
        patch(
            "services.wall_break_service.SentimentEngine.detect_uoa",
            new_callable=AsyncMock,
            return_value=[{"type": "CALL", "action": "BTO", "strike": 155.0}],
        ),
        patch(
            "services.wall_break_service.classify_wall_break", side_effect=_spy_classify
        ),
    ):
        out = await mon.process_symbol("NVDA", evaluation)  # type: ignore[arg-type]

    assert len(captured_opts) == 1
    assert captured_opts[0].net_gex == 500_000.0
    assert captured_opts[0].sqz_momentum == 1.8
    assert captured_opts[0].call_wall == 155.0
    assert captured_opts[0].previous_call_wall == 145.0
    assert out.intraday[0].verdict != "FAKE"


# ------------------------------------------------------------------ 6. shadow_vetoes


def test_shadow_vetoes_clears_sv_f_skew_when_exempt() -> None:
    out_exempt = compute_shadow_vetoes(
        140.0,
        {"gex_profile_data": {"net_gex": 500_000.0, "call_wall": 155.0}},
        3.0,
        133.0,
        90.0,
        None,
        True,
        date(2026, 10, 29),
        net_gex=500_000.0,
        sqz_momentum=1.5,
        call_wall=155.0,
        previous_call_wall=145.0,
    )
    assert out_exempt["sv_f_skew"] is False

    out_reanchored = compute_shadow_vetoes(
        140.0,
        None,
        3.0,
        133.0,
        90.0,
        None,
        True,
        date(2026, 10, 29),
        net_gex=500_000.0,
        sqz_momentum=1.5,
        call_wall_reanchored_up=True,
    )
    assert out_reanchored["sv_f_skew"] is False

    out_fail = compute_shadow_vetoes(
        140.0,
        None,
        3.0,
        133.0,
        90.0,
        None,
        True,
        date(2026, 10, 29),
        net_gex=-100.0,
        sqz_momentum=1.5,
        call_wall_reanchored_up=True,
    )
    assert out_fail["sv_f_skew"] is True


# ------------------------------------------------------------------ 7. execution_router


def test_execution_router_exempt_bypasses_fakeout_and_high_put_skew_shield() -> None:
    router = ExecutionRouter()
    exempt_cond = MarketCondition(
        vix=16.0,
        skew_percent=0.07,
        asset_price=142.0,
        ma20=140.0,
        atr_14=3.0,
        rsi_14=55.0,
        uoa_detected=True,
        relative_strength=1.0,
        sqz_mom=1.5,
        skew_percentile=92.0,
        net_gex=500_000.0,
        call_wall=155.0,
        previous_call_wall=145.0,
    )
    decision = router.evaluate_market(exempt_cond)
    assert isinstance(decision, ExecutionDecision)
    assert decision.decision_type == "SPEAR"

    non_exempt_cond = exempt_cond.model_copy(update={"previous_call_wall": 160.0})
    blocked = router.evaluate_market(non_exempt_cond)
    assert isinstance(blocked, ExecutionDecision)
    assert blocked.decision_type == "STANDBY"
    assert "假突破" in blocked.trigger_reason


@pytest.mark.asyncio
async def test_trading_service_wires_gex_and_callwall_into_market_condition() -> None:
    from services.trading_service import TradingService

    svc = TradingService(MagicMock())
    df_hist = pd.DataFrame(
        {
            "Open": [100.0 + i * 0.5 for i in range(40)],
            "High": [101.0 + i * 0.5 for i in range(40)],
            "Low": [99.0 + i * 0.5 for i in range(40)],
            "Close": [100.5 + i * 0.5 for i in range(40)],
            "Volume": [1000.0] * 40,
        },
        index=pd.date_range("2026-08-01", periods=40),
    )
    captured: list[MarketCondition] = []

    def _capture(cond: MarketCondition) -> Signal:
        captured.append(cond)
        return Signal.SKIP

    with (
        patch(
            "services.market_data_service.get_macro_environment",
            new_callable=AsyncMock,
            return_value={"vix": 16.0},
        ),
        patch(
            "services.market_data_service.get_history_df",
            new_callable=AsyncMock,
            return_value=df_hist,
        ),
        patch(
            "market_analysis.sentiment.SentimentEngine.calculate_skew",
            new_callable=AsyncMock,
            return_value={"skew": 4.0, "skew_percentile": 92.0},
        ),
        patch(
            "market_analysis.sentiment.SentimentEngine.detect_uoa",
            new_callable=AsyncMock,
            return_value=[{"type": "CALL"}],
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new_callable=AsyncMock,
            return_value={
                "net_gex": 500_000.0,
                "call_wall": 155.0,
                "previous_call_wall": 145.0,
            },
        ),
        patch.object(svc.execution_router, "evaluate_market", side_effect=_capture),
    ):
        await svc.get_execution_decision("NVDA")

    assert len(captured) == 1
    assert captured[0].net_gex == 500_000.0
    assert captured[0].call_wall == 155.0
    assert captured[0].previous_call_wall == 145.0
    assert captured[0].skew_percentile == 92.0


# ------------------------------------------------------------------ 8. insight_generator


def test_insight_generator_exempt_replaces_defensive_covered_call_guidance() -> None:
    base_data: dict[str, Any] = {
        "symbol": "NVDA",
        "spot": 160.0,
        "max_pain": 140.0,  # dist_pct > +10%
        "put_wall": 130.0,
        "gex_status": "POSITIVE",
        "skew_percentile": 95.0,
        "iv_rank": 50.0,
        "net_gex": 500_000.0,
        "sqz_momentum": 1.8,
        "call_wall": 170.0,
        "previous_call_wall": 160.0,
        "market_regime": "NORMAL",
    }
    exempt_txt = compute_realtime_insights(base_data)
    assert "賣出 OTM Call" not in exempt_txt
    assert "買入 Put" not in exempt_txt
    assert "現貨續抱追蹤" in exempt_txt
    assert PRIORITY_TRACKING_BADGE in exempt_txt

    non_exempt = dict(base_data, previous_call_wall=175.0)
    non_exempt_txt = compute_realtime_insights(non_exempt)
    assert "賣出 OTM Call" in non_exempt_txt


# ------------------------------------------------------------------ 9. embeds & deep dive


def test_dash_regime_hedge_copy_includes_spxu_and_shallow_gamma_lock() -> None:
    ctx = SimpleNamespace(
        total_theta=0.0,
        monthly_expense=0.0,
        cash_reserve=10000.0,
        is_professional_mode=True,
        total_vanna=0.0,
        total_weighted_delta=10.0,
        capital=100000.0,
    )
    with patch(
        "market_analysis.trading_orchestration.get_safety_payout_threshold",
        lambda: 1000.0,
    ):
        embed = create_strategic_dash_embed(
            ctx,
            {},
            spy_price=600.0,
            vix_spot=24.0,
            market_regime="SHORT_GAMMA_CRITICAL",
        )
    nro = next(str(f.value) for f in embed.fields if "NRO" in str(f.name))
    assert "SQQQ／SPXU／SOXS" in nro
    assert "0%～−1.0%" in nro
    assert "三重硬鎖" in nro


def test_x_panel_exempt_suppresses_high_skew_defense_and_shows_rank1() -> None:
    data: dict[str, Any] = {
        "symbol": "NVDA",
        "price": 150.0,
        "quote": {
            "c": 150.0,
            "dp": 1.5,
            "d": 2.2,
            "o": 148.0,
            "h": 151.0,
            "l": 147.5,
            "pc": 147.8,
        },
        "skew": 4.5,
        "skew_percentile": 95.0,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": 0.25},
        "iv_data": {
            "iv_rank": 50.0,
            "current_iv": 0.45,
            "iv_percentile": 55.0,
            "iv_status": "Normal",
            "has_earnings_event": True,
        },
        "gex_profile_data": {
            "put_wall": 135.0,
            "call_wall": 160.0,
            "previous_call_wall": 150.0,
            "net_gex": 500_000.0,
            "gex_profile": {"140.0": 200_000.0, "160.0": 300_000.0},
        },
        "psq_result": {
            "momentum_value": 1.8,
            "is_squeezing": True,
            "squeeze_level": "Mid",
            "direction": "Long",
        },
        "market_regime": "NORMAL",
    }
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        embed = create_tactical_symbol_embed(data)
    text = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    assert "結構背離" not in text
    # 非豁免對照：CallWall 未上移（前值 >= 現值）時同一組數據必須標示背離
    control: dict[str, Any] = {
        **data,
        "previous_call_wall": 0.0,
        "gex_profile_data": {**data["gex_profile_data"], "previous_call_wall": 170.0},
    }
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        flagged = create_tactical_symbol_embed(control)
    assert "⚠️ 結構背離" in "\n".join(f"{f.name}\n{f.value}" for f in flagged.fields)


@pytest.mark.asyncio
async def test_symbol_deep_dive_populates_previous_call_wall_and_market_regime() -> (
    None
):
    from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin

    class _DD(SymbolDeepDiveMixin):
        def __init__(self) -> None:
            self.bot = MagicMock()

    df_hist = pd.DataFrame(
        {
            "Open": [100.0 + i * 0.5 for i in range(40)],
            "High": [101.0 + i * 0.5 for i in range(40)],
            "Low": [99.0 + i * 0.5 for i in range(40)],
            "Close": [100.5 + i * 0.5 for i in range(40)],
            "Volume": [1000.0] * 40,
        },
        index=pd.date_range("2026-08-01", periods=40),
    )
    raw = {
        "df_spy": df_hist,
        "macro_raw": {"vix": 16.0},
        "quote": {"c": 120.0, "dp": 1.0, "h": 121.0, "l": 119.0},
        "skew_data": {"skew": 4.0, "skew_percentile": 94.0},
        "pcr_data": {"volume_pcr": 0.25},
        "uoa_data": [],
        "max_pain_data": {"max_pain": 115.0},
        "iv_metrics": {"current_iv": 0.4, "iv_rank": 50.0},
        "poly_markets": [],
        "ddp_report": {},
        "df_hist_1d": df_hist,
        "gex_profile_data": {
            "call_wall": 130.0,
            "put_wall": 110.0,
            "net_gex": 500_000.0,
        },
        "volume_profile": {"hvn": 115.0, "lvn": 108.0},
        "catalysts": [],
    }
    with (
        patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
        patch(
            "market_math.analyze_symbol",
            new_callable=AsyncMock,
            return_value={"symbol": "NVDA", "price": 120.0},
        ),
        patch(
            "cogs.unified_terminal.utils.find_matching_polymarket_odds",
            new_callable=AsyncMock,
            return_value="N/A",
        ),
        patch(
            "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
            new_callable=AsyncMock,
            return_value="N/A",
        ),
        patch(
            "database.get_full_user_context",
            return_value=SimpleNamespace(
                capital=100000.0,
                risk_limit=15.0,
                cash_reserve=10000.0,
                load_failed=False,
            ),
        ),
        patch(
            "market_analysis.risk_engine.load_available_collateral",
            new_callable=AsyncMock,
            return_value=(10000.0, None),
        ),
        patch(
            "database.market_cache.get_market_cache",
            return_value={"previous_call_wall": 120.0},
        ),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
    ):
        res = await _DD()._process_symbol_hub_data("NVDA", 1, raw)

    assert res["previous_call_wall"] == 120.0
    assert res["gex_profile_data"]["previous_call_wall"] == 120.0
    assert res["market_regime"] == "NORMAL"


def test_zero_sentinel_top_level_previous_call_wall_falls_back_to_nested_gex() -> None:
    insight_data: dict[str, Any] = {
        "symbol": "NVDA",
        "spot": 160.0,
        "max_pain": 140.0,
        "put_wall": 130.0,
        "gex_status": "POSITIVE",
        "skew_percentile": 95.0,
        "iv_rank": 50.0,
        "sqz_momentum": 1.8,
        "previous_call_wall": 0.0,
        "gex_profile_data": {
            "net_gex": 500_000.0,
            "call_wall": 170.0,
            "previous_call_wall": 160.0,
        },
        "market_regime": "NORMAL",
    }
    insight_txt = compute_realtime_insights(insight_data)
    assert "現貨續抱追蹤" in insight_txt
    assert "賣出 OTM Call" not in insight_txt

    embed_data: dict[str, Any] = {
        "symbol": "NVDA",
        "price": 150.0,
        "quote": {
            "c": 150.0,
            "dp": 1.5,
            "d": 2.2,
            "o": 148.0,
            "h": 151.0,
            "l": 147.5,
            "pc": 147.8,
        },
        "skew": 4.5,
        "skew_percentile": 95.0,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": 0.25},
        "iv_data": {
            "iv_rank": 50.0,
            "current_iv": 0.45,
            "iv_percentile": 55.0,
            "iv_status": "Normal",
            "has_earnings_event": True,
        },
        "previous_call_wall": 0.0,
        "gex_profile_data": {
            "put_wall": 135.0,
            "call_wall": 160.0,
            "previous_call_wall": 150.0,
            "net_gex": 500_000.0,
            "gex_profile": {"140.0": 200_000.0, "160.0": 300_000.0},
        },
        "psq_result": {
            "momentum_value": 1.8,
            "is_squeezing": True,
            "squeeze_level": "Mid",
            "direction": "Long",
        },
        "market_regime": "NORMAL",
    }
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        embed = create_tactical_symbol_embed(embed_data)
    text = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    assert "結構背離" not in text
    # 非豁免對照：CallWall 未上移（前值 >= 現值）時同一組數據必須標示背離
    control: dict[str, Any] = {
        **embed_data,
        "previous_call_wall": 0.0,
        "gex_profile_data": {
            **embed_data["gex_profile_data"],
            "previous_call_wall": 170.0,
        },
    }
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        flagged = create_tactical_symbol_embed(control)
    assert "⚠️ 結構背離" in "\n".join(f"{f.name}\n{f.value}" for f in flagged.fields)
