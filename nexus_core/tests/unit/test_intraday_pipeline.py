from typing import Any
from collections.abc import Iterator
import pytest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from market_analysis.intraday_pipeline import (
    IntradayScanPipeline,
    build_watchlist_skew_rule_commentary,
)
from cogs.embed_builders.portfolio_embeds import get_scenario_guidance
from tests.unit.network_guard import NetworkGuard


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    """攔截所有對外連線；即使呼叫端吞掉例外，teardown 仍會讓測試失敗。"""
    guard = NetworkGuard()
    guard.install(monkeypatch)
    yield guard
    guard.assert_clean()


@pytest.fixture
def intraday_pipeline() -> Any:
    return IntradayScanPipeline(MagicMock())


@pytest.fixture
def _offline_evaluation_externals() -> Iterator[None]:
    """單標的評估中與受測閘門無關的外部資料：無事件上下文、現價無漲跌幅。"""
    from models.schemas import WatchlistEventContext

    with patch(
        "market_analysis.intraday_pipeline.build_watchlist_event_context",
        new_callable=AsyncMock,
        return_value=WatchlistEventContext(risk_mode="normal", summary="Normal"),
    ), patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"c": 200.0, "dp": 0.0},
    ):
        yield


def _build_skew_test_metrics(**overrides: Any) -> Any:
    from models.schemas import EnhancedWatchlistMetrics

    payload: dict[str, Any] = dict(
        symbol="TEST",
        exchange="NASDAQ",
        current_price=100.0,
        buy_zone_status="Wait",
        buy_price_phase1=90.0,
        buy_price_phase2=80.0,
        buy_price_phase3=70.0,
        sell_zone_status="Wait",
        sell_price_phase1=110.0,
        sell_price_phase2=120.0,
        sell_price_phase3=130.0,
        rsi_14=50.0,
        atr_14=2.0,
        beta=1.0,
        ma20=100.0,
        ma50=100.0,
        ma200=100.0,
        iv_rank=40.0,
        iv_percentile=40.0,
        option_skew=0.0,
        skew_percentile=50.0,
        option_skew_state="正常",
        pcr=1.0,
        volume_poc=100.0,
        gex_max_put_wall=100.0,
        vanna_sensitivity=0.1,
        relative_strength_spy=1.0,
        squeeze_momentum=None,
    )
    payload.update(overrides)
    return EnhancedWatchlistMetrics(**payload)


def _build_skew_test_tactical(**overrides: Any) -> Any:
    from models.schemas import WatchlistTacticalPlan

    payload: dict[str, Any] = dict(
        scenario="wait",
        sddm_route="WAIT (正常)",
        action_guideline="指引",
        dynamic_grid_step=1.0,
        hidden_delta_risk=0.0,
        hedge_instruction=None,
        hedge_allocation_shares=0,
        alert_level="yellow",
    )
    payload.update(overrides)
    return WatchlistTacticalPlan(**payload)


def test_skew_commentary_badge_syncs_with_tactical_route() -> None:
    metrics = _build_skew_test_metrics(
        option_skew=6.25, skew_percentile=85.0, option_skew_state="左偏保護"
    )
    tactical = _build_skew_test_tactical(
        scenario="premium-harvest", sddm_route="SHIELD"
    )

    result = build_watchlist_skew_rule_commentary(metrics, tactical)

    assert "🔴" in result
    assert "✅ 與操盤路由同向 (SDDM: SHIELD)" in result
    # 型態字串已移到呈現層的「Skew: ⋯ ｜ {型態}」表頭，判讀本文不再重複附掛。
    assert "（Skew 型態：左偏保護）" not in result


def test_skew_commentary_badge_diverges_from_tactical_route() -> None:
    metrics = _build_skew_test_metrics(
        option_skew=6.25, skew_percentile=85.0, option_skew_state="左偏保護"
    )
    tactical = _build_skew_test_tactical(scenario="wait", sddm_route="STANDBY")

    result = build_watchlist_skew_rule_commentary(metrics, tactical)

    assert "⚠️ 訊號不同步，建議以操盤路由為準 (SDDM: STANDBY)" in result


def test_skew_commentary_flags_momentum_divergence() -> None:
    metrics = _build_skew_test_metrics(
        option_skew=-5.0,
        skew_percentile=15.0,
        option_skew_state="右偏亢奮",
        squeeze_momentum=-3.0,
    )

    result = build_watchlist_skew_rule_commentary(metrics, tactical=None)

    assert "🟢" in result
    assert "🔻 動能背離：SQZ MOM 轉負，建議降低倉位確認" in result


def test_skew_commentary_without_tactical_stays_backward_compatible() -> None:
    metrics = _build_skew_test_metrics(option_skew=0.5, skew_percentile=50.0)

    result = build_watchlist_skew_rule_commentary(metrics)

    assert "SDDM" not in result
    assert "🟡" in result


@pytest.mark.asyncio
@pytest.mark.slow
async def test_run_loop_exception_isolation(intraday_pipeline: Any):  # type: ignore
    from datetime import datetime
    from zoneinfo import ZoneInfo

    # Setup mocks
    intraday_pipeline.is_running = True
    mock_now = datetime(2026, 6, 5, 10, 0, 0, tzinfo=ZoneInfo("America/New_York"))

    called_tickers = []

    async def mock_evaluate(ticker: Any):  # type: ignore
        called_tickers.append(ticker)
        if ticker == "AAPL":
            raise ValueError("Mock AAPL Exception")
        return None

    intraday_pipeline.evaluate_watchlist_symbol = mock_evaluate

    # is_market_open (from market_time) and datetime (stdlib) are imported at
    # module top in intraday_pipeline/pipeline.py, which is where _run_loop()
    # actually calls them, so the patch must target that submodule.
    with patch(
        "market_analysis.intraday_pipeline.pipeline.is_market_open", return_value=True
    ), patch(
        "market_analysis.intraday_pipeline.pipeline.datetime"
    ) as mock_datetime_class, patch(
        "database.get_all_user_ids", return_value=[42]
    ), patch("database.get_full_user_context") as mock_ctx, patch(
        "database.get_user_watchlist", return_value=[("AAPL", 1), ("MSFT", 1)]
    ), patch("services.llm_service.is_memory_safe", return_value=True):
        mock_datetime_class.now.return_value = mock_now

        user_ctx = SimpleNamespace(
            user_id=42,
            enable_analyst_agent=True,
            capital=100000.0,
            risk_limit=15.0,
            monthly_expense=5000.0,
            cash_reserve=20000.0,
        )
        mock_ctx.return_value = user_ctx

        async def mock_sleep(secs: Any):  # type: ignore
            intraday_pipeline.is_running = False

        with patch("asyncio.sleep", side_effect=mock_sleep):
            await intraday_pipeline._run_loop()

    assert "AAPL" in called_tickers
    assert "MSFT" in called_tickers
    assert intraday_pipeline.is_running is False


@pytest.mark.asyncio
async def test_run_loop_skips_round_when_memory_unsafe(intraday_pipeline: Any) -> None:
    """記憶體水位過高 (is_memory_safe=False) 時整輪略過，不讀使用者、不做任何評估。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    intraday_pipeline.is_running = True
    intraday_pipeline.evaluate_watchlist_symbol = AsyncMock(return_value=None)
    mock_now = datetime(2026, 6, 5, 10, 0, 0, tzinfo=ZoneInfo("America/New_York"))
    slept: list[Any] = []

    async def _stop(secs: Any) -> None:
        slept.append(secs)
        intraday_pipeline.is_running = False

    with patch(
        "market_analysis.intraday_pipeline.pipeline.is_market_open", return_value=True
    ), patch(
        "market_analysis.intraday_pipeline.pipeline.datetime"
    ) as mock_datetime_class, patch(
        "services.llm_service.is_memory_safe", return_value=False
    ), patch("database.get_all_user_ids") as mock_users, patch(
        "asyncio.sleep", side_effect=_stop
    ):
        mock_datetime_class.now.return_value = mock_now
        await intraday_pipeline._run_loop()

    mock_users.assert_not_called()
    intraday_pipeline.evaluate_watchlist_symbol.assert_not_awaited()
    # 10:00 ET 睡到下一個 :10 時間點 (600 秒)
    assert slept == [600.0]


@pytest.mark.asyncio
async def test_evaluate_watchlist_symbol_iv_suppression() -> None:
    from market_analysis.intraday_pipeline import evaluate_watchlist_symbol
    from unittest.mock import AsyncMock, patch
    from models.schemas import (
        EnhancedWatchlistMetrics,
        WatchlistTacticalPlan,
        WatchlistEventContext,
    )

    mock_metrics = EnhancedWatchlistMetrics(
        symbol="AAPL",
        exchange="NASDAQ",
        current_price=100.0,
        buy_zone_status="Wait",
        buy_price_phase1=90.0,
        buy_price_phase2=80.0,
        buy_price_phase3=70.0,
        sell_zone_status="Wait",
        sell_price_phase1=110.0,
        sell_price_phase2=120.0,
        sell_price_phase3=130.0,
        rsi_14=50.0,
        atr_14=2.0,
        beta=1.0,
        ma20=100.0,
        ma50=100.0,
        ma200=100.0,
        iv_rank=10.0,  # < 15%
        iv_percentile=10.0,
        option_skew=0.0,
        skew_percentile=50.0,
        option_skew_state="Normal",
        pcr=1.0,
        volume_poc=100.0,
        gex_max_put_wall=100.0,
        vanna_sensitivity=0.1,
        relative_strength_spy=1.0,
    )

    mock_event = WatchlistEventContext(
        earnings_date=None,
        earnings_tte_hours=None,
        macro_event=None,
        macro_event_time=None,
        macro_tte_hours=None,
        risk_mode="normal",
        summary="Normal",
    )

    dummy_tactical = WatchlistTacticalPlan(
        scenario="wait",
        sddm_route="WAIT (正常)",
        action_guideline="指引",
        dynamic_grid_step=1.0,
        hidden_delta_risk=0.0,
        hedge_instruction=None,
        hedge_allocation_shares=0,
        alert_level="yellow",
    )

    with patch(
        "market_analysis.intraday_pipeline.build_enhanced_watchlist_metrics",
        new_callable=AsyncMock,
        return_value=mock_metrics,
    ), patch(
        "market_analysis.intraday_pipeline.build_watchlist_event_context",
        new_callable=AsyncMock,
        return_value=mock_event,
    ), patch(
        "market_analysis.intraday_pipeline.WatchlistRiskController.process_metrics",
        return_value=dummy_tactical,
    ), patch(
        "market_analysis.index_microstructure.get_market_regime",
        new_callable=AsyncMock,
        return_value="NORMAL",
    ), patch(
        "services.market_data_service.get_quote",
        new_callable=AsyncMock,
        return_value={"dp": -5.0},  # < -3%
    ):
        res = await evaluate_watchlist_symbol("AAPL")
        assert res is not None
        assert res.tactical.alert_level == "red"
        assert "IV 壓抑背離" in res.tactical.sddm_route


def test_avgo_positive_gamma_support_avoids_forbidden_zone() -> None:
    from market_analysis.insights_engine import RiskInsightsContext, InsightsEngine

    # Mocking AVGO data (現價 $370.78, PutWall $372.50, 有大額正 Gamma, 預期區間 $363.75 ~ $377.81)
    context = RiskInsightsContext(
        symbol="AVGO",
        current_price=370.78,
        put_wall=372.50,
        net_gex_status="POSITIVE_GAMMA",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=-0.04,  # -4% means it's within +-5%
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=363.75,
        has_positive_gamma_support=True,
        cb_triggered=False,
    )

    dmp_label, status_label, suggestion = InsightsEngine.generate_cro_insight(context)

    # 斷言 該標的在批次雷達中不會觸發 🛑 觸發鐵律一：左側禁區 0%
    if status_label:
        assert "🛑 觸發鐵律一：左側禁區 0%" not in status_label

    # 斷言 該標的的風控指引顯示為 價格接近最大痛點，維持震盪
    assert status_label == "價格接近最大痛點，維持震盪"


def test_fixed_income_hedging_whitelist() -> None:
    """測試 BOXX 等避險資產的白名單豁免邏輯"""
    from market_analysis.insights_engine import RiskInsightsContext, InsightsEngine

    context = RiskInsightsContext(
        symbol="BOXX",
        current_price=117.30,
        put_wall=117.30,
        net_gex_status="NEGATIVE_GAMMA_ZONE",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.0,
        max_pain_deviation_pct=0.0,
        can_trade_spreads=False,
        cash_reserve_protection=True,
        expected_move_lower=None,
        expected_move_upper=None,
        sqz_mom=0.0,
    )

    dmp_label, status_label, suggestion = InsightsEngine.generate_cro_insight(context)
    assert dmp_label == "(避險資產)"
    assert status_label == "現金避險部位，風控豁免 🛡️"
    assert "底牆保衛" not in (status_label or "")


def test_bullish_momentum_tag_priority() -> None:
    """測試正 Gamma 強勢突破標的正確短路，且負 Gamma 區間禁止回傳多頭推進。"""
    from market_analysis.insights_engine import RiskInsightsContext, InsightsEngine

    context = RiskInsightsContext(
        symbol="AVGO",
        current_price=388.69,
        put_wall=360.0,  # fallback putwall
        net_gex_status="POSITIVE_GAMMA",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=0.029,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=377.29,
        expected_move_upper=400.09,
        sqz_mom=9.2,  # 🟢 多頭
    )

    dmp_label, status_label, suggestion = InsightsEngine.generate_cro_insight(context)
    assert status_label == "🟢 多頭推進 / 蓄力突破"
    assert "底牆保衛" not in (status_label or "")

    neg_context = RiskInsightsContext(
        symbol="AVGO",
        current_price=388.69,
        put_wall=360.0,
        net_gex_status="NEGATIVE_GAMMA_ZONE",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=0.029,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=377.29,
        expected_move_upper=400.09,
        sqz_mom=9.2,
    )
    _, neg_status, _ = InsightsEngine.generate_cro_insight(neg_context)
    assert neg_status != "🟢 多頭推進 / 蓄力突破"


def test_gex_empty_heatmap_degradation() -> Any:
    """測試 GEX Profile 全為 0 時，是否正確觸發 [GEX 鏈盤前未刷新] 降級"""
    display_strikes = [385.0, 390.0, 395.0, 400.0]
    gex_prof = {str(k): 0.0 for k in display_strikes}
    gex_putwall = 394.06

    def _safe_gex(k_val: float) -> float:
        val = gex_prof.get(str(k_val), gex_prof.get(k_val))  # type: ignore
        try:
            return float(val) if val is not None else 0.0
        except (ValueError, TypeError):
            return 0.0

    is_gex_empty = all(abs(_safe_gex(k)) == 0.0 for k in display_strikes)
    has_putwall = gex_putwall and float(gex_putwall) > 0

    assert is_gex_empty is True
    assert has_putwall is True


def test_max_pain_calendar_label() -> Any:
    """測試非週五到期的 DTE <= 7 合約是否正確標記為 [期中特約/末日週線]"""
    # 假設今天是 2026-07-09 (週四)
    today = date(2026, 7, 9)

    def get_calendar_label(today_date: Any, exp_date: Any) -> Any:
        dte = (exp_date - today_date).days
        is_friday = exp_date.weekday() == 4
        if dte <= 7:
            if is_friday:
                return "週五即期"
            else:
                return "期中特約/末日週線"
        elif dte <= 14:
            return "次週主力"
        else:
            return "月線主力"

    # 測試週五到期 (2026-07-10, DTE 1)
    friday_exp = date(2026, 7, 10)
    assert get_calendar_label(today, friday_exp) == "週五即期"

    # 測試下週三到期 (2026-07-15, DTE 6)
    wed_exp = date(2026, 7, 15)
    assert get_calendar_label(today, wed_exp) == "期中特約/末日週線"


def test_scenario_guidance_above_max_pain() -> None:
    guidance = get_scenario_guidance(394.39, 375.00, magnet_available=True)
    assert "價格高於最大痛點，結算日前需防範向痛點震盪拉回" in guidance


def test_scenario_guidance_below_max_pain() -> None:
    guidance = get_scenario_guidance(350.00, 375.00, magnet_available=True)
    assert "價格遠低於最大痛點，具備磁吸效應回升動能" in guidance


@pytest.mark.asyncio
@pytest.mark.usefixtures("_offline_evaluation_externals")
@patch("database.market_cache.get_fundamental_cache")
@patch("market_analysis.intraday_pipeline.build_enhanced_watchlist_metrics")
@patch("market_analysis.index_microstructure.get_market_regime")
@patch("market_analysis.index_microstructure.fetch_symbol_gex_metrics")
async def test_global_defense_gate_blocks_bullish_signals(
    mock_fetch_gex: AsyncMock,
    mock_get_regime: AsyncMock,
    mock_build_metrics: AsyncMock,
    mock_get_fc: MagicMock,
) -> None:
    mock_fetch_gex.return_value = {"net_gex": 0.0, "call_wall": 0.0, "put_wall": 0.0}
    from market_analysis.intraday_pipeline import evaluate_watchlist_symbol

    from models.schemas import EnhancedWatchlistMetrics

    # Set up mock metrics that would normally trigger a bullish "spear" mode
    mock_metrics = EnhancedWatchlistMetrics(
        symbol="TSLA",
        exchange="NASDAQ",
        current_price=200.0,
        buy_zone_status="buy",
        buy_price_phase1=195.0,
        buy_price_phase2=190.0,
        buy_price_phase3=185.0,
        sell_zone_status="wait",
        sell_price_phase1=210.0,
        sell_price_phase2=220.0,
        sell_price_phase3=230.0,
        atr_14=5.0,
        skew_percentile=50.0,
        pcr=1.0,
        beta=1.2,
        option_skew_state="normal",
        volume_poc=195.0,
        relative_strength_spy=1.1,
        gex_max_put_wall=180.0,
        iv_rank=30.0,
        is_premarket=False,
    )

    mock_build_metrics.return_value = mock_metrics
    mock_get_regime.return_value = "NORMAL"

    # CASE 1: Thesis is NOT broken
    mock_get_fc.return_value = {"is_broken": 0, "reasoning": "Still good"}

    res_healthy = await evaluate_watchlist_symbol("TSLA")

    assert res_healthy is not None
    # Should normally not be "wait" if it passes conditions (it might be Spear or Shield, but definitely not LIQUIDATE)
    assert "LIQUIDATE (基本面破滅強制清算)" not in res_healthy.tactical.sddm_route

    # CASE 2: Thesis IS broken with high confidence (>= 0.75)
    mock_get_fc.return_value = {
        "is_broken": 1,
        "confidence": 0.85,
        "reasoning": "Deteriorating margins and lost market share.",
    }

    res_broken = await evaluate_watchlist_symbol("TSLA")

    assert res_broken is not None
    # Global Defense Gate should override
    assert res_broken.tactical.scenario == "wait"
    assert res_broken.tactical.sddm_route == "LIQUIDATE (基本面破滅強制清算)"
    assert "LLM 護城河破滅警告" in res_broken.tactical.action_guideline
    assert "Deteriorating margins" in res_broken.tactical.action_guideline
    assert res_broken.tactical.alert_level == "red"

    # CASE 3: Thesis IS broken but low confidence (< 0.75) -> Suppressed
    mock_get_fc.return_value = {
        "is_broken": 1,
        "confidence": 0.60,
        "reasoning": "Vague rumor without hard evidence.",
    }

    res_low_conf = await evaluate_watchlist_symbol("TSLA")
    assert res_low_conf is not None
    assert "LIQUIDATE (基本面破滅強制清算)" not in res_low_conf.tactical.sddm_route


def _build_squeeze_test_metrics(**overrides: Any) -> Any:
    from models.schemas import EnhancedWatchlistMetrics

    payload: dict[str, Any] = dict(
        symbol="TSLA",
        exchange="NASDAQ",
        current_price=185.0,
        buy_zone_status="wait",
        buy_price_phase1=170.0,
        buy_price_phase2=160.0,
        buy_price_phase3=150.0,
        sell_zone_status="wait",
        sell_price_phase1=200.0,
        sell_price_phase2=210.0,
        sell_price_phase3=220.0,
        atr_14=5.0,
        skew_percentile=50.0,
        pcr=1.0,
        beta=1.2,
        option_skew_state="normal",
        volume_poc=195.0,
        relative_strength_spy=1.1,
        gex_max_put_wall=150.0,
        iv_rank=60.0,
        oi_pcr=1.2,
        is_premarket=False,
    )
    payload.update(overrides)
    return EnhancedWatchlistMetrics(**payload)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_offline_evaluation_externals")
@patch("database.cache.save_kv_cache", new_callable=AsyncMock)
@patch("database.cache.get_kv_cache")
@patch("database.market_cache.get_fundamental_cache")
@patch("market_analysis.intraday_pipeline.build_enhanced_watchlist_metrics")
@patch("market_analysis.index_microstructure.get_market_regime")
@patch("market_analysis.index_microstructure.fetch_symbol_gex_metrics")
async def test_squeeze_warning_requires_gamma_flip_pcr_and_iv_confirmation(
    mock_fetch_gex: AsyncMock,
    mock_get_regime: AsyncMock,
    mock_build_metrics: AsyncMock,
    mock_get_fc: MagicMock,
    mock_get_kv: MagicMock,
    mock_save_kv: AsyncMock,
) -> None:
    """Item 4：軋空預警校正，須同時滿足 GEX Flip 翻轉 + OI PCR>=1.0 + IV 隨價同步走揚。"""
    from market_analysis.intraday_pipeline import evaluate_watchlist_symbol

    mock_get_regime.return_value = "NORMAL"
    mock_get_fc.return_value = {"is_broken": 0, "reasoning": "ok"}

    # gex_profile: GEX(90)=-1M (負), GEX(150)=0.0 (非負), GEX(200)=+2M (正)
    # 逐履約價偵測: (90,-1M)→(150,0.0): prev<0 且 0<=0 → 符號翻轉於 K=150
    # -> estimate_symbol_gamma_flip 估算 gamma_flip = 150.0
    gex_profile = {"90": -1_000_000.0, "150": 0.0, "200": 2_000_000.0}

    # CASE 1：在正 Gamma 區間 (net_gex > 0) 造市商壓制波動，不觸發軋空預警
    mock_fetch_gex.return_value = {
        "net_gex": 2_000_000.0,
        "call_wall": 150.0,
        "put_wall": 100.0,
        "gex_profile": gex_profile,
    }
    mock_build_metrics.return_value = _build_squeeze_test_metrics(
        current_price=155.0, gex_max_put_wall=100.0, oi_pcr=0.4
    )
    mock_get_kv.return_value = 40.0

    res_old_condition = await evaluate_watchlist_symbol("TSLA")
    assert res_old_condition is not None
    assert "軋空預警" not in res_old_condition.tactical.action_guideline

    # CASE 2：處於負 Gamma 但散戶未狂買 Call (oi_pcr > 0.60)，fail-safe 不觸發
    mock_fetch_gex.return_value = {
        "net_gex": -500_000.0,
        "call_wall": 150.0,
        "put_wall": 100.0,
        "gex_profile": {},
    }
    mock_build_metrics.return_value = _build_squeeze_test_metrics(
        current_price=160.0, gex_max_put_wall=100.0, oi_pcr=1.5
    )
    mock_get_kv.return_value = 30.0

    res_no_flip = await evaluate_watchlist_symbol("TSLA")
    assert res_no_flip is not None
    assert "軋空預警" not in res_no_flip.tactical.action_guideline

    # CASE 3：三條件皆滿足 (負 Gamma 區間 + Call 狂熱 oi_pcr <= 0.60 + IV 走揚) -> 觸發軋空預警
    mock_fetch_gex.return_value = {
        "net_gex": -500_000.0,
        "call_wall": 190.0,
        "put_wall": 150.0,
        "gex_profile": gex_profile,
    }
    mock_build_metrics.return_value = _build_squeeze_test_metrics(
        current_price=205.0, gex_max_put_wall=150.0, iv_rank=60.0, oi_pcr=0.45
    )
    mock_get_kv.return_value = 40.0  # prev iv_rank (40.0) < 目前 60.0 -> IV 走揚

    res_confirmed = await evaluate_watchlist_symbol("TSLA")
    assert res_confirmed is not None
    assert "軋空預警" in res_confirmed.tactical.action_guideline
    assert "Gamma Flip" in res_confirmed.tactical.action_guideline


def test_evaluate_advanced_filters_excludes_whale_hedge_and_low_dte_uoa() -> None:
    """Item 3：net_uoa_delta 加總須排除 Whale_Hedge 標記與 DTE<7 的雜訊項目。"""
    from market_analysis.intraday_pipeline import evaluate_advanced_filters
    from models.schemas import ScanParams

    metrics = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=100.0,
    )
    params = ScanParams(min_net_uoa_delta=0.5)

    uoa_data = [
        # 應排除：Whale_Hedge (深價內避險 Put)，即使 DTE 合格
        {
            "trade_type": "SWEEP",
            "delta": 0.90,
            "intent": "Whale_Hedge (巨鯨避險)",
            "dte": 10,
        },
        # 應排除：DTE < 7 雜訊
        {"trade_type": "SWEEP", "delta": 0.80, "intent": "一般買盤", "dte": 2},
        # 應納入：跨週期且非避險標記
        {"trade_type": "SWEEP", "delta": 0.70, "intent": "一般買盤", "dte": 10},
    ]

    passed, _tags = evaluate_advanced_filters(metrics, {}, uoa_data, params)
    # net_uoa_delta 僅計入第三筆 (0.70) >= min_net_uoa_delta(0.5) -> 通過
    assert passed is True

    # 若移除唯一合格項目，net_uoa_delta 應歸零而無法達標
    uoa_data_without_valid = uoa_data[:2]
    passed_without_valid, _tags2 = evaluate_advanced_filters(
        metrics, {}, uoa_data_without_valid, params
    )
    assert passed_without_valid is False


def test_scan_params_defaults_apply_no_filter() -> None:
    """ScanParams 的欄位代表使用者選取的條件：預設全部不過濾，動能衰竭剔除需明確啟用。"""
    from market_analysis.intraday_pipeline import evaluate_advanced_filters
    from models.schemas import ScanParams

    metrics = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=-6.0,
        current_price=100.0,
    )

    assert ScanParams().momentum_decay_rejection is False
    passed, _tags = evaluate_advanced_filters(metrics, {}, [], ScanParams())
    assert passed is True

    passed_rejected, _ = evaluate_advanced_filters(
        metrics, {}, [], ScanParams(momentum_decay_rejection=True)
    )
    assert passed_rejected is False


def test_evaluate_advanced_filters_tdp_signal_with_volume_poc() -> None:
    """驗證 TDP 估值三擊過濾器以 volume_poc 為依歸的正確性。"""
    from market_analysis.intraday_pipeline import evaluate_advanced_filters
    from models.schemas import ScanParams

    params = ScanParams(require_tdp_signal=True)

    # 滿足條件：現價 < MA20, 現價 < Max Pain, 現價 < Volume-POC
    metrics_pass = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=90.0,
        ma20=100.0,
        max_pain=100.0,
        volume_poc=100.0,
    )
    passed, tags = evaluate_advanced_filters(metrics_pass, {}, [], params)
    assert passed is True
    assert "[🔵 TDP 三擊]" in tags

    # 現價 >= Volume-POC -> 不符條件
    metrics_fail_vp = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=105.0,
        ma20=110.0,
        max_pain=110.0,
        volume_poc=100.0,
    )
    passed, tags = evaluate_advanced_filters(metrics_fail_vp, {}, [], params)
    assert passed is False
    assert "[🔵 TDP 三擊]" not in tags

    # 指標全為 None 防呆
    metrics_none = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=90.0,
        ma20=None,
        max_pain=None,
        volume_poc=None,
    )
    passed, tags = evaluate_advanced_filters(metrics_none, {}, [], params)
    assert passed is False


def test_evaluate_advanced_filters_tdp_signal_backward_compatible_with_dp_poc() -> None:
    """驗證當僅提供舊版 dp_poc 時，TDP 估值三擊能正確向下相容回退。"""
    from market_analysis.intraday_pipeline import evaluate_advanced_filters
    from models.schemas import ScanParams

    params = ScanParams(require_tdp_signal=True)

    # 僅有 dp_poc (無 volume_poc 屬性)
    metrics_legacy = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=90.0,
        ma20=100.0,
        max_pain=100.0,
        dp_poc=100.0,
    )
    passed, tags = evaluate_advanced_filters(metrics_legacy, {}, [], params)
    assert passed is True
    assert "[🔵 TDP 三擊]" in tags


# ---------------------------------------------------------------------------
# 心跳資料正確性回歸測試
# ---------------------------------------------------------------------------


def test_skew_commentary_missing_pcr_does_not_fire_fomo_alert() -> None:
    """PCR 缺資料時不得誤觸「FOMO 情緒泡沫」防守路由。

    `calculate_pcr()` 在期權鏈抓取失敗時回傳 pcr=None、在分母 (call volume) 為 0
    時回傳 0.0。過去這裡一律 `float(... or 0.0)`，兩種情況都會滿足 `pcr < 0.35`
    而輸出「檢測到極端追漲行為」——那是憑空生成的訊號，不是市場狀態。
    """
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    for missing_pcr in (None, 0.0):
        metrics = _build_skew_test_metrics(
            pcr=missing_pcr, skew_percentile=95.0, iv_rank=40.0, option_skew=1.0
        )
        commentary = build_watchlist_skew_rule_commentary(metrics, None)
        assert "FOMO" not in commentary, f"pcr={missing_pcr} 仍誤觸 FOMO 分支"

    # 對照組：PCR 真的極低、且分位方向一致（右偏低分位）時仍應正常觸發。
    # 原對照組用 skew_percentile=95.0（極端 Put 恐慌）搭 pcr=0.20 斷言 FOMO，
    # 鎖住的正是被修掉的方向矛盾——見下方 test_..._respects_skew_direction。
    metrics_real = _build_skew_test_metrics(
        pcr=0.20, skew_percentile=10.0, iv_rank=40.0, option_skew=-1.0
    )
    assert "FOMO" in build_watchlist_skew_rule_commentary(metrics_real, None)


def test_skew_commentary_fomo_respects_skew_direction() -> None:
    """極端 Put 恐慌分位不得被判成「極端追漲」。

    FOMO 分支的條件只有 `pcr < 0.35`，且排在結構性背離之前。因為 30-70 已被
    上游濾掉，skew_percentile=95（機構大舉買 Put）配 pcr=0.2 會輸出
    「檢測到極端追漲行為」——方向完全相反；同一封 embed 裡 evaluation.py 的
    閘門卻正確判成「結構性情緒背離」。
    """
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    metrics = _build_skew_test_metrics(
        pcr=0.20, skew_percentile=95.0, iv_rank=40.0, option_skew=1.0
    )
    commentary = build_watchlist_skew_rule_commentary(metrics, None)

    assert "FOMO" not in commentary
    assert "結構性情緒背離" in commentary


def test_skew_commentary_high_percentile_without_ivr_avoids_selling() -> None:
    """分位 >90 但 IVR 缺失/偏低時，不得建議開立賣方收租結構。

    「收租主動路由」的前提是 IV 已膨脹到有溢價可收。舊實作在 iv_rank 為 None
    時靜默落入下一支分支，等於用一個未經檢查的前提做了方向性建議。
    """
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    missing_ivr = _build_skew_test_metrics(
        pcr=0.8, skew_percentile=95.0, iv_rank=None, option_skew=6.0
    )
    missing_ivr_commentary = build_watchlist_skew_rule_commentary(missing_ivr, None)
    assert "收租主動路由" not in missing_ivr_commentary
    assert "IV Rank 數據缺失" in missing_ivr_commentary

    low_ivr = _build_skew_test_metrics(
        pcr=0.8, skew_percentile=95.0, iv_rank=30.0, option_skew=6.0
    )
    commentary = build_watchlist_skew_rule_commentary(low_ivr, None)
    assert "收租主動路由" not in commentary
    assert "防禦路由" in commentary

    # 對照組：IVR 真的膨脹時仍走收租
    high_ivr = _build_skew_test_metrics(
        pcr=0.8, skew_percentile=95.0, iv_rank=85.0, option_skew=6.0
    )
    assert "收租主動路由" in build_watchlist_skew_rule_commentary(high_ivr, None)


def test_skew_commentary_discloses_capital_retreat_gate() -> None:
    """資金退守閘門啟動時，判讀必須明講不構成加碼依據。

    evaluation.py 的 skew>90 / 負 Gamma 閘門會設 capital_retreat_required，
    而本模組的「收租主動路由」等分支可能同時建議開倉賣方，同一封 embed 兩邊打架。
    """
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    metrics = _build_skew_test_metrics(
        pcr=0.8, skew_percentile=95.0, iv_rank=85.0, option_skew=6.0
    )
    tactical = _build_skew_test_tactical(capital_retreat_required=True)

    assert "資金退守閘門已啟動" in build_watchlist_skew_rule_commentary(
        metrics, tactical
    )


def test_skew_commentary_neutral_badge_does_not_confirm_route() -> None:
    """中性判讀不得對操盤路由回報「✅ 同向」。

    舊實作讓任何 neutral 徽章都回報同向，包括紅燈 WAIT 路由——會被讀成
    系統兩邊都同意可以動作。
    """
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    metrics = _build_skew_test_metrics(skew_percentile=50.0, option_skew=0.5)
    tactical = _build_skew_test_tactical(scenario="wait", sddm_route="WAIT (尾部風險)")

    result = build_watchlist_skew_rule_commentary(metrics, tactical)

    assert "✅ 與操盤路由同向" not in result
    assert "不構成對操盤路由的確認" in result


def test_skew_commentary_missing_percentile_is_reported_as_missing() -> None:
    """Skew 分位缺資料應明講「數據缺失」，而不是報成「常態，已抑制警報」。"""
    from market_analysis.intraday_pipeline import build_watchlist_skew_rule_commentary

    metrics = _build_skew_test_metrics(skew_percentile=None, option_skew=None)
    commentary = build_watchlist_skew_rule_commentary(metrics, None)
    assert "數據缺失" in commentary
    assert "屬常態" not in commentary


def test_calculate_dynamic_trading_signals_tolerates_none_option_skew() -> None:
    """option_skew 為 None（無歷史樣本）不得讓整則心跳因 TypeError 消失。"""
    from market_analysis.signal_calculator import calculate_dynamic_trading_signals

    metrics = _build_skew_test_metrics(option_skew=None, skew_percentile=None)
    tactical = _build_skew_test_tactical(scenario="premium-harvest")

    signals = calculate_dynamic_trading_signals(
        metrics, tactical, has_position=False, capital=100000.0, risk_limit=15.0
    )
    assert isinstance(signals["suitable_buy_price"], float)
    assert signals["suitable_buy_price"] > 0.0


def test_atr_buffer_rationale_reports_actual_amount() -> None:
    """買賣建議的 ATR 揭露必須是實際金額，不能只宣稱「已疊加」。

    過去 metrics.atr_14 被硬編為 0.01，緩衝實際只有 $0.015，文案卻寫「已疊加
    1.5x ATR 防洗盤緩衝」，屬於不實揭露。
    """
    from market_analysis.signal_calculator import calculate_dynamic_trading_signals

    metrics = _build_skew_test_metrics(atr_14=2.5)
    tactical = _build_skew_test_tactical(scenario="premium-harvest")

    signals = calculate_dynamic_trading_signals(
        metrics, tactical, has_position=False, capital=100000.0, risk_limit=15.0
    )
    assert "1.5×ATR = $3.75" in signals["buy_rationale"]


def test_compute_daily_trend_levels_uses_real_atr_and_long_mas() -> None:
    """ATR(14) / MA50 / MA200 必須由日線 frame 實算，而非硬編佔位值。"""
    import numpy as np
    import pandas as pd

    from market_analysis.intraday_pipeline.metrics import _compute_daily_trend_levels

    rng = np.random.default_rng(7)
    closes = 100.0 + np.cumsum(rng.normal(0.0, 1.0, 260))
    df = pd.DataFrame(
        {
            "High": closes + 2.0,
            "Low": closes - 2.0,
            "Close": closes,
            "Volume": np.full(260, 1_000_000.0),
        }
    )

    atr_14, ma50, ma200 = _compute_daily_trend_levels(df)
    assert atr_14 > 0.5, "ATR 應反映約 4 美元的真實日內波動，而非 0.01 佔位值"
    assert ma50 == pytest.approx(float(df["Close"].tail(50).mean()))
    assert ma200 == pytest.approx(float(df["Close"].tail(200).mean()))
    assert ma50 != ma200


def test_compute_daily_trend_levels_fails_safe_on_short_frame() -> None:
    """資料不足時三個值皆回傳 0.0，由呼叫端決定佔位值（不猜測）。"""
    import pandas as pd

    from market_analysis.intraday_pipeline.metrics import _compute_daily_trend_levels

    df = pd.DataFrame({"High": [1.0], "Low": [0.5], "Close": [0.8], "Volume": [10.0]})
    assert _compute_daily_trend_levels(df) == (0.0, 0.0, 0.0)


@pytest.mark.asyncio
async def test_scheduler_starts_pipeline_even_when_not_yet_leader() -> None:
    """cog 建構時不得以 leader 旗標決定是否啟動 pipeline。

    cog 在 setup_hook 載入，而 `_is_leader_instance` 要到 on_ready 才選舉
    （bot.py 建構時固定為 False），在建構時 gate 住 start() 等於永遠不啟動整條
    pipeline。leader 判定必須改在 _run_loop 的每輪迴圈內——leader 身分本來就會
    隨 _leader_lock_loop 在執行期間變動。
    """
    from discord.ext import tasks as discord_tasks

    from cogs.trading.scheduler import SchedulerCog

    bot = MagicMock()
    bot._is_leader_instance = False  # 建構當下必為 False（尚未選舉）

    with patch.object(discord_tasks.Loop, "start", return_value=None), patch(
        "market_analysis.intraday_pipeline.IntradayScanPipeline.start"
    ) as mock_pipeline_start:
        SchedulerCog(bot)

    mock_pipeline_start.assert_called_once()


@pytest.mark.asyncio
async def test_pipeline_run_loop_skips_when_not_leader() -> None:
    """非 leader 實例的每輪迴圈必須直接跳過，不執行任何掃描或推播。"""
    from market_analysis.intraday_pipeline import IntradayScanPipeline

    bot = MagicMock()
    bot._is_leader_instance = False
    pipeline = IntradayScanPipeline(bot)
    pipeline.is_running = True

    async def _stop_after_first(_seconds: float) -> None:
        pipeline.is_running = False

    with patch("asyncio.sleep", side_effect=_stop_after_first), patch(
        "market_time.is_market_open", return_value=True
    ) as mock_market_open, patch("database.get_all_user_ids") as mock_users:
        await pipeline._run_loop()

    mock_market_open.assert_not_called()
    mock_users.assert_not_called()


@pytest.mark.parametrize(
    "hh,mm,ss,expected",
    [
        (10, 9, 0, 60.0),  # 距 :10 僅 60 秒，剛好等於下限
        (10, 9, 30, 60.0),  # 不足 60 秒，套用下限
        (10, 11, 0, 29 * 60.0),  # 下一個為 :40
        (10, 40, 0, 30 * 60.0),  # 恰在時間點上，取下一個 (11:10)
        (10, 41, 0, 29 * 60.0),  # 跨小時到 11:10
        (10, 10, 0, 30 * 60.0),
    ],
)
def test_seconds_until_next_slot(hh: int, mm: int, ss: int, expected: float) -> None:
    from datetime import datetime

    from market_analysis.intraday_pipeline.pipeline import _seconds_until_next_slot
    from market_time import ny_tz

    now = datetime(2026, 10, 7, hh, mm, ss, tzinfo=ny_tz)
    assert _seconds_until_next_slot(now) == expected


@pytest.mark.parametrize(
    "start,now,expected",
    [
        # 09:38 開始、09:39:30 結束：09:40 距開始僅 2 分鐘，須睡到 10:10
        ((9, 38, 0), (9, 39, 30), 30 * 60.0 + 30.0),
        # 09:10 開始、09:29 結束：最早 09:30，下一個時槽 09:40 合法
        ((9, 10, 0), (9, 29, 0), 11 * 60.0),
        # 10:10 開始、10:15 結束：10:40 距開始 30 分鐘，合法
        ((10, 10, 0), (10, 15, 0), 25 * 60.0),
        # 09:55 開始、09:56 結束：最早 10:15，下一個時槽 10:40
        ((9, 55, 0), (9, 56, 0), 44 * 60.0),
    ],
)
def test_seconds_until_next_slot_min_gap(
    start: tuple[int, int, int], now: tuple[int, int, int], expected: float
) -> None:
    from datetime import datetime

    from market_analysis.intraday_pipeline.pipeline import _seconds_until_next_slot
    from market_time import ny_tz

    last = datetime(2026, 10, 7, *start, tzinfo=ny_tz)
    cur = datetime(2026, 10, 7, *now, tzinfo=ny_tz)
    assert _seconds_until_next_slot(cur, last_scan_start=last) == expected


@pytest.mark.asyncio
async def test_build_watchlist_event_context_earnings_failure_surfaces_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """財報查詢失敗時不中斷總經事件查詢，且在 summary 明確揭露財報未知警告。"""
    import logging
    from market_analysis.intraday_pipeline.events import build_watchlist_event_context

    mock_earn = AsyncMock(side_effect=RuntimeError("Finnhub 429"))
    mock_macro = AsyncMock(return_value=None)
    with (
        patch(
            "services.calendar_service.calendar_service.get_symbol_earnings",
            mock_earn,
        ),
        patch(
            "services.calendar_service.calendar_service.get_next_high_impact_event",
            mock_macro,
        ),
        caplog.at_level(
            logging.WARNING, logger="market_analysis.intraday_pipeline.events"
        ),
    ):
        ctx = await build_watchlist_event_context("NVDA")

    mock_earn.assert_awaited_once_with("NVDA", raise_on_error=True)
    mock_macro.assert_awaited_once_with(days=7)
    assert ctx.earnings_date is None
    assert "財報日查詢失敗" in ctx.summary
    assert "未偵測到近期需調整參數的重大事件" not in ctx.summary
    assert "財報日查詢失敗" in caplog.text

    # 總經事件存在時也不應被財報失敗中斷，且兩者警語皆保留
    mock_macro_active = AsyncMock(
        return_value=SimpleNamespace(
            event="FOMC Rate Decision",
            time=None,
            tte_hours=12.0,
        )
    )
    with (
        patch(
            "services.calendar_service.calendar_service.get_symbol_earnings",
            AsyncMock(side_effect=RuntimeError("Finnhub 429")),
        ),
        patch(
            "services.calendar_service.calendar_service.get_next_high_impact_event",
            mock_macro_active,
        ),
    ):
        ctx_macro = await build_watchlist_event_context("NVDA")

    assert ctx_macro.risk_mode == "macro-guard"
    assert "FOMC Rate Decision" in ctx_macro.summary
    assert "財報日查詢失敗" in ctx_macro.summary


@pytest.mark.asyncio
async def test_first_user_failure_still_records_evaluated_symbol(
    intraday_pipeline: Any,
) -> None:
    """首位使用者評估失敗時，各使用者的 evaluated 清單仍須一致。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    intraday_pipeline.is_running = True
    mock_now = datetime(2026, 6, 5, 10, 0, 0, tzinfo=ZoneInfo("America/New_York"))
    evaluate = AsyncMock(side_effect=ValueError("boom"))
    dispatch = AsyncMock()
    intraday_pipeline.evaluate_watchlist_symbol = evaluate
    intraday_pipeline._dispatch_wall_break_alerts = dispatch

    async def mock_sleep(secs: Any) -> None:
        intraday_pipeline.is_running = False

    with patch(
        "market_analysis.intraday_pipeline.pipeline.is_market_open", return_value=True
    ), patch(
        "market_analysis.intraday_pipeline.pipeline.datetime"
    ) as mock_datetime, patch(
        "database.get_all_user_ids", return_value=[41, 42]
    ), patch(
        "database.get_full_user_context",
        return_value=SimpleNamespace(load_failed=False),
    ), patch("database.get_user_watchlist", return_value=[("AAPL", 1)]), patch(
        "services.llm_service.is_memory_safe", return_value=True
    ), patch("asyncio.sleep", side_effect=mock_sleep):
        mock_datetime.now.return_value = mock_now
        await intraday_pipeline._run_loop()

    evaluate.assert_awaited_once_with("AAPL")
    assert [c.args for c in dispatch.await_args_list] == [
        (41, "AAPL", None),
        (42, "AAPL", None),
    ]
