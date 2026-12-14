"""批次量化雷達 10 欄升級、高 Skew 豁免 / #1 優先追蹤、MTF/R-R/事件痛點與 /market 淺負 Gamma 測試。"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pandas as pd
import pytest

from cogs.embed_builders.market_embeds import (
    build_market_macro_overview_embed,
    build_radar_scan_embed,
)
from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.radar_data import (
    _KvSnapshot,
    _load_cached_earnings_timing,
)
from cogs.unified_terminal.utils import get_macro_overview_data
from market_analysis.push_engine.sto_cap import StoCapRecord, classify_sto_dte_bucket
from market_analysis.x_guards import MacroState


def _table_lines(embed: discord.Embed) -> list[str]:
    lines: list[str] = []
    for f in embed.fields:
        if "核心 AI" in (f.name or "") and f.value:
            for ln in str(f.value).splitlines():
                if ln.startswith("|"):
                    lines.append(ln)
    return lines


def _all_text(embeds: list[discord.Embed]) -> str:
    parts: list[str] = []
    for e in embeds:
        parts.append(str(e.title or ""))
        parts.append(str(e.description or ""))
        for f in e.fields:
            parts.append(str(f.name or ""))
            parts.append(str(f.value or ""))
    return "\n".join(parts)


def _base_row(sym: str = "NVDA", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": sym,
        "quote": {"c": 100.0, "dp": 1.25},
        "iv_metrics": {
            "iv_rank": 40.0,
            "expected_move_weekly": 5.0,
            "expected_move_lower": 95.0,
            "expected_move_upper": 105.0,
            "term_structure_ratio": 0.95,
        },
        "max_pain": {"max_pain": 100.0},
        "gex_metrics": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        "gex_profile_data": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        "psq_result": {
            "is_squeezing": False,
            "momentum": 12.4,
            "signal_direction": "🟢",
        },
        "psq_matrix": {
            "D": {"momentum_value": 12.4, "momentum_color": "LightBlue"},
            "15m": {"momentum_value": 1.0, "momentum_color": "LightBlue"},
        },
        "uoa": [],
        "skew": 0.5,
        "skew_percentile": 50.0,
        "atr_14": 2.0,
        "atr_15m": 0.8,
    }
    row.update(over)
    return row


def _build(
    rows: list[dict[str, Any]], *, market_regime: str | None = None
) -> list[discord.Embed]:
    macro_state = (
        MacroState("A", 1.0)
        if market_regime == "NORMAL"
        else (MacroState("C", -2.0) if market_regime is not None else None)
    )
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
            rows,
            "WATCHLIST",
            12345,
            market_regime=market_regime,
            macro_state=macro_state,
        )


# ---------------------------------------------------------------------------
# 1. 10-column schema, MTF resonance, R/R (停損), 事件/痛點, merged IV / EM-Z
# ---------------------------------------------------------------------------


def test_radar_table_strictly_10_columns_and_renders_new_columns() -> None:
    near_exp = (date.today() + timedelta(days=3)).isoformat()
    row = _base_row(
        "NVDA",
        quote={"c": 100.0, "dp": 2.0},
        gex_metrics={"put_wall": 96.0, "call_wall": 110.0, "net_gex": 5_000_000.0},
        gex_profile_data={
            "put_wall": 96.0,
            "call_wall": 110.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {"96.0": 1_000_000.0},
        },
        psq_matrix={
            "W": {"momentum_color": "LightBlue", "momentum_value": 5.0},
            "3D": {"momentum_color": "LightBlue", "momentum_value": 4.0},
            "D": {"momentum_color": "LightBlue", "momentum_value": 12.4},
            "65m": {"momentum_color": "DarkBlue", "momentum_value": 1.2},
            "15m": {"momentum_color": "LightBlue", "momentum_value": 1.0},
        },
        psq_result={"is_squeezing": False, "momentum": 12.4, "signal_direction": "🟢"},
        earnings_tte_hours=36.0,
        month_max_pains=[{"expiry": near_exp, "max_pain": 80.0}],
        atr_15m=0.8,
    )
    embeds = _build([row])
    lines = _table_lines(embeds[0])
    assert len(lines) == 3  # header + separator + 1 row

    header_cols = [c.strip() for c in lines[0].strip("|").split("|")]
    assert len(header_cols) == 10
    assert header_cols == [
        "標的",
        "現價 (漲跌%)",
        "G/P-Wall / Neg-GEX",
        "Skw%",
        "MTF共振",
        "R/R (停損)",
        "事件/痛點",
        "IV / EM-Z",
        "STO / Top UOA",
        "戰術建議",
    ]
    row_cols = [c.strip() for c in lines[2].strip("|").split("|")]
    assert len(row_cols) == 10

    # MTF共振: 🟢🟢🟢🟡 +12.4
    assert row_cols[4] == "🟢🟢🟢🟡 +12.4"
    # R/R: reward = 110 - 100 = 10; structural_line = 96 - 0.4 = 95.6;
    # risk = max(2.5*0.8=2.0, 100*0.02=2.0, 100-95.6=4.4) = 4.4 -> rr=2.27 >= 2.20
    assert row_cols[5] == "✅2.27x ($95.6)"
    # 事件/痛點: 36h🚨 and MP+25.0%🚨
    assert row_cols[6] == "E:36h🚨 / MP+25.0%🚨"
    # IV / EM-Z
    assert row_cols[7] == "🟢適宜賣方 / +0.00σ"


def test_rr_column_hard_cap_sto_and_sub10_formatting_and_threshold() -> None:
    future_exp = (date.today() + timedelta(days=14)).isoformat()
    confirmed_cap = StoCapRecord(
        symbol="RCAT",
        expiry=future_exp,
        strike=10.0,
        detected_trade_date=date.today().isoformat(),
        dte_at_detection=14,
        dte_bucket=classify_sto_dte_bucket(14),
        status="CONFIRMED_HARD_CAP",
        sto_volume=500,
        prev_day_oi=100,
    )
    # Sub-$10 ticker capped by CONFIRMED_HARD_CAP ($10.0) closer than call_wall ($12.0)
    row_low = _base_row(
        "RCAT",
        quote={"c": 8.0, "dp": 0.5},
        gex_metrics={"put_wall": 7.6, "call_wall": 12.0, "net_gex": 500_000.0},
        gex_profile_data={
            "put_wall": 7.6,
            "call_wall": 12.0,
            "net_gex": 500_000.0,
            "gex_profile": {"7.6": 200_000.0},
        },
        sto_cap_records=(confirmed_cap,),
        atr_14=0.0,
        atr_15m=0.1,
    )
    # reward = 10.0 - 8.0 = 2.0; structural = 7.6 - 0.05 = 7.55 (risk=0.45);
    # risk = max(0.15, 0.20, 0.45) = 0.45 -> rr = 4.44x, stop = $7.55 (<10 -> .2f)
    embeds_low = _build([row_low])
    cols_low = [c.strip() for c in _table_lines(embeds_low[0])[2].strip("|").split("|")]
    assert cols_low[5] == "✅4.44x ($7.55)"

    # Just below 2.20x -> ⛔
    row_fail_rr = _base_row(
        "FAILRR",
        quote={"c": 100.0, "dp": 0.0},
        gex_metrics={"put_wall": 95.0, "call_wall": 105.0, "net_gex": 500_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 105.0,
            "net_gex": 500_000.0,
            "gex_profile": {"95.0": 500_000.0},
        },
        atr_15m=0.8,
    )
    # reward=5.0; structural_line = 95.0 - 0.5*0.8 = 94.6 -> risk = 100.0 - 94.6 = 5.4
    # rr = 5.0 / 5.4 = 0.93x < 2.20 -> ⛔0.93x ($94.6)
    embeds_fail = _build([row_fail_rr])
    cols_fail = [
        c.strip() for c in _table_lines(embeds_fail[0])[2].strip("|").split("|")
    ]
    assert cols_fail[5] == "⛔0.93x ($94.6)"

    # No overhead target -> --
    row_no_target = _base_row(
        "NOTGT",
        gex_metrics={"put_wall": 95.0, "call_wall": 0.0, "net_gex": 500_000.0},
        gex_profile_data={"put_wall": 95.0, "call_wall": 0.0, "net_gex": 500_000.0},
    )
    embeds_none = _build([row_no_target])
    cols_none = [
        c.strip() for c in _table_lines(embeds_none[0])[2].strip("|").split("|")
    ]
    assert cols_none[5] == "--"


def test_event_max_pain_tiers_and_far_expiry_handling() -> None:
    far_exp = (date.today() + timedelta(days=20)).isoformat()
    row_warn = _base_row(
        "WARN",
        earnings_tte_hours=120.0,
        dte_er=5,
        month_max_pains=[{"expiry": far_exp, "max_pain": 90.0}],
        max_pain={"max_pain": 90.0, "expiry": far_exp},
    )
    row_far = _base_row(
        "FAR",
        dte_er=14,
        max_pain={"max_pain": 98.0},
        quote={"c": 100.0, "dp": 0.0},
    )
    embeds = _build([row_warn, row_far])
    lines = _table_lines(embeds[0])
    warn_cols = [c.strip() for c in lines[2].strip("|").split("|")]
    far_cols = [c.strip() for c in lines[3].strip("|").split("|")]
    # WARN: 120h -> E:5d⚠️; only far_exp (>7 DTE) -> MP:--
    assert warn_cols[6] == "E:5d⚠️ / MP:--"
    # FAR: dte_er=14 -> E:14d; max_pain without far expiry falls back -> MP+2.0%
    assert far_cols[6] == "E:14d / MP+2.0%"


def test_macro_backwardation_moved_to_embed_description() -> None:
    row = _base_row(
        "MACRO",
        dte_er=40,
        iv_metrics={
            "iv_rank": 40.0,
            "expected_move_weekly": 5.0,
            "expected_move_lower": 95.0,
            "expected_move_upper": 105.0,
            "term_structure_ratio": 1.2,
        },
    )
    embeds = _build([row])
    assert "⚠️總經事件防禦期" in (embeds[0].description or "")
    cols = [c.strip() for c in _table_lines(embeds[0])[2].strip("|").split("|")]
    assert cols[7] == "⚠️期限倒掛 / +0.00σ"
    assert "總經事件防禦期" not in cols[7]


# ---------------------------------------------------------------------------
# 2. High-Skew Exemption & #1 Priority Tracking
# ---------------------------------------------------------------------------


def test_high_skew_exempt_skips_fakeout_and_retreat_and_promotes_rank1() -> None:
    non_exempt = _base_row(
        "AAPL",
        quote={"c": 115.0, "dp": 0.5},
        max_pain={
            "max_pain": 100.0
        },  # |dist_pct| > 10 -> triggers compute_realtime_insights
        skew_percentile=95.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        gex_profile_data={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        previous_call_wall=120.0,  # flat -> not exempt
        psq_result={"momentum": 5.0, "direction": "🟢", "is_squeezing": False},
    )
    exempt = _base_row(
        "NVDA",
        quote={"c": 115.0, "dp": 1.5},
        max_pain={"max_pain": 100.0},
        skew_percentile=95.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 130.0, "net_gex": 5_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 130.0,
            "previous_call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        previous_call_wall=120.0,
        psq_result={
            "momentum": 8.0,
            "direction": "🟢",
            "is_squeezing": False,
            "momentum_color": "LightBlue",
        },
        radar_cache={"is_divergence": True, "is_skew_extreme": True},
    )

    # Broad market positive ("NORMAL"): exempt sorted first with 🥇#1 badge
    embeds_pos = _build([non_exempt, exempt], market_regime="NORMAL")
    lines_pos = _table_lines(embeds_pos[0])
    first_row_cols = [c.strip() for c in lines_pos[2].strip("|").split("|")]
    second_row_cols = [c.strip() for c in lines_pos[3].strip("|").split("|")]
    assert "🥇#1" in first_row_cols[0] and "NVDA" in first_row_cols[0]
    assert "⚠️" not in first_row_cols[9]
    assert "防洗盤處置" not in first_row_cols[9]
    assert "🥇#1" not in second_row_cols[0] and "AAPL" in second_row_cols[0]
    assert "防洗盤處置" in second_row_cols[9]

    text_pos = _all_text(embeds_pos)
    assert "豁免高 Skew" in text_pos
    assert "偽突破" in text_pos  # from AAPL only, verify NVDA block does not have it
    nvda_block = text_pos.split("NVDA", 2)[-1].split("AAPL")[0]
    assert "偽突破" not in nvda_block

    # Crisis / non-positive broad market: NO #1 badge, NO re-sorting, still exempt from fakeout
    embeds_neg = _build([non_exempt, exempt], market_regime="SHORT_GAMMA_CRITICAL")
    lines_neg = _table_lines(embeds_neg[0])
    assert "AAPL" in lines_neg[2].split("|")[1]
    assert "NVDA" in lines_neg[3].split("|")[1]
    assert "🥇#1" not in _all_text(embeds_neg)


def test_dark_blue_contracting_sqz_is_not_skew_exempt() -> None:
    row = _base_row(
        "DARK",
        skew_percentile=95.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 130.0, "net_gex": 5_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 130.0,
            "previous_call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        psq_result={
            "momentum": 8.0,
            "direction": "🟢",
            "is_squeezing": False,
            "momentum_color": "DarkBlue",
        },
    )
    embeds = _build([row], market_regime="NORMAL")
    text = _all_text(embeds)
    assert "🥇#1" not in text
    assert "防洗盤處置" in text
    assert "偽突破" in text


@pytest.mark.asyncio
async def test_radar_data_slow_path_exempts_is_divergence_and_attaches_mtf() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    dates = pd.date_range("2025-01-02", periods=260, freq="B")
    df_daily = pd.DataFrame(
        {
            "Open": [100.0 + i * 0.2 for i in range(260)],
            "High": [102.0 + i * 0.2 for i in range(260)],
            "Low": [99.0 + i * 0.2 for i in range(260)],
            "Close": [101.0 + i * 0.2 for i in range(260)],
            "Volume": [1_000_000.0] * 260,
        },
        index=dates,
    )
    saved: dict[str, Any] = {}

    async def _save_kv(k: str, v: Any) -> None:
        saved[k] = v

    se = "market_analysis.sentiment_engine.SentimentEngine."
    with (
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 150.0, "volume": 1000},
        ),
        patch("services.market_data_service.get_history_df", return_value=df_daily),
        patch("database.squeeze_cache.get_squeeze_cache", return_value=None),
        patch("database.squeeze_cache.save_squeeze_cache", new=AsyncMock()),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            return_value={
                "put_wall": 140.0,
                "call_wall": 165.0,
                "net_gex": 5_000_000.0,
            },
        ),
        patch("market_analysis.atr_utils.fetch_atr_15m", return_value=1.0),
        patch(se + "detect_uoa_with_physical_caps", return_value=([], [])),
        patch(se + "calculate_pcr", return_value={}),
        patch(
            se + "calculate_skew",
            return_value={"skew": 4.0, "skew_percentile": 95.0},
        ),
        patch(se + "fetch_and_calculate_iv_metrics", return_value=None),
        patch(se + "get_unified_max_pain", return_value={"max_pain": 150.0}),
        patch(se + "get_expected_move", return_value={}),
        patch("database.market_cache.save_wall_levels", new=AsyncMock()),
        patch(
            "database.market_cache.get_market_cache",
            return_value={"previous_call_wall": 155.0},
        ),
        patch("database.cache.save_kv_cache", side_effect=_save_kv),
        patch("database.cache.get_kv_cache_with_age", return_value=(None, 0.0)),
        patch("database.cache.get_kv_cache_session_fresh", return_value=None),
        patch(
            "cogs.unified_terminal.radar_data._load_cached_earnings_timing",
            return_value=(2, 36.0),
        ),
        patch("services.llm_service.is_memory_safe", return_value=False),
    ):
        res = await cog._fetch_sym_radar_data_slow_raw("NVDA")

    assert res["dte_er"] == 2
    assert res["earnings_tte_hours"] == 36.0
    assert res["previous_call_wall"] == 155.0
    assert isinstance(res["psq_matrix"], dict)
    assert "D" in res["psq_matrix"]
    # High skew + positive mom, but LONG_GAMMA + expanding SQZ + CallWall up -> exempt!
    assert saved["radar_terminal_NVDA"]["is_divergence"] is False
    assert saved["radar_terminal_NVDA"]["earnings_tte_hours"] == 36.0
    assert "psq_matrix_NVDA" in saved


@pytest.mark.asyncio
async def test_batch_scan_passes_cached_market_regime_safely() -> None:
    cog = UnifiedTerminalCog(MagicMock())

    async def _fast(sym: str) -> dict[str, Any]:
        return _base_row(sym)

    cog._fetch_sym_radar_data_fast = _fast  # type: ignore[method-assign]
    it = MagicMock()
    it.user.id = 12345
    it.response = MagicMock()
    it.response.defer = AsyncMock()
    it.followup = MagicMock()
    it.followup.send = AsyncMock()

    asset = MagicMock()
    asset.symbol = "NVDA"
    with (
        patch("services.asset_manager.AssetManager.get_assets", return_value=[asset]),
        patch(
            "services.macro_state_service.get_shared_macro_state",
            new=AsyncMock(return_value=MacroState("A", 1.0)),
        ),
        patch("cogs.unified_terminal.batch_scan.build_radar_scan_embed") as bld,
        patch(
            "cogs.unified_terminal.batch_scan.BatchScanPaginatedView",
            return_value=discord.ui.View(),
        ),
    ):
        bld.return_value = [discord.Embed(title="scan")]
        await cog.execute_unified_scan(
            it, {"scope": "HOLDINGS", "quant_filters": [], "params": {}}, 12345
        )
    assert bld.call_args.kwargs["macro_state"] == MacroState("A", 1.0)


# ---------------------------------------------------------------------------
# 3. /market shallow negative Gamma vs triple hard lock
# ---------------------------------------------------------------------------


def _macro(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "spx": 1000.0,
        "vix": 23.0,
        "vts_ratio": 1.05,
        "us10y": 4.2,
        "gamma_flip_line": 1000.0,
        "spy_spot": 99.2,
        "spy_gamma_flip": 100.0,
        "wti": 75.0,
        "rrp": 420.5,
        "rrp_change_30d": 5.0,
        "fed_balance": 7.25,
        "cpi_nfp_calendar": "近期無重大數據",
        "fear_greed": 48.0,
        "uer": 4.0,
        "sahm_rule": 0.1,
        "payout_threshold": 13000.0,
        "short_gamma_critical": False,
        "recession_warning": False,
        "fedwatch_probability": 0.3,
        "fedwatch_is_fallback": False,
        "fedwatch_details": {},
        "escape_win_status": "NEUTRAL",
        "gex_is_fallback": False,
        "gex_is_expired": False,
    }
    base.update(over)
    return base


def test_market_overview_shallow_vs_deep_triple_lock() -> None:
    # 1. Shallow negative Gamma (-0.80%, within 0% to -1.0%)
    shallow_embed = build_market_macro_overview_embed(
        _macro(spy_spot=99.2, spy_gamma_flip=100.0, vix=18.0, vts_ratio=0.95)
    )
    shallow_text = _all_text([shallow_embed])
    assert (
        "🟡 淺負 Gamma 區 (0%~-1.0%)：嚴禁 -3x，減碼轉 BOXX／至多 -1x PSQ/SH"
        in shallow_text
    )
    assert "低於 Flip -0.80%" in shallow_text
    assert int(getattr(shallow_embed.color, "value")) == 0xF39C12

    # 2. Deep breakdown zone (> 1.0%) without full triple lock (VIX < 22.0)
    deep_unmet_embed = build_market_macro_overview_embed(
        _macro(spy_spot=98.5, spy_gamma_flip=100.0, vix=21.0, vts_ratio=1.05)
    )
    deep_unmet_text = _all_text([deep_unmet_embed])
    assert "深層破位預警" in deep_unmet_text
    assert "低於 Flip -1.50%" in deep_unmet_text
    assert "VIX 21.00 < 22.0" in deep_unmet_text
    assert int(getattr(deep_unmet_embed.color, "value")) == 0xF39C12

    # 3. Deep breakdown triple hard lock (> 1.0%, VIX >= 22.0, VTS > 1.00)
    triple_embed = build_market_macro_overview_embed(
        _macro(spy_spot=98.5, spy_gamma_flip=100.0, vix=22.5, vts_ratio=1.05)
    )
    triple_text = _all_text([triple_embed])
    assert "🚨 CRITICAL｜深層破位三重硬鎖" in triple_text
    assert "低於 Flip -1.50% > 1.0%" in triple_text
    assert int(getattr(triple_embed.color, "value")) == 0xE74C3C


@pytest.mark.asyncio
async def test_utils_get_macro_overview_data_populates_gamma_flip_zone_and_triple_lock() -> (
    None
):
    kv_vals: dict[str, Any] = {
        "macro_spx": 985.0,
        "macro_spy_spot": 98.5,
        "macro_spy_gamma_flip": 100.0,
        "macro_gamma_flip_line": 1000.0,
        "macro_vix": 22.5,
        "macro_vts_ratio": 1.05,
        "macro_us10y": 4.2,
        "macro_wti": 75.0,
        "macro_rrp": 400.0,
        "macro_fed_balance": 7.0,
        "macro_fear_greed": 45.0,
        "macro_uer": 4.0,
        "macro_sahm_rule": 0.1,
        "macro_gex_is_fallback": 0,
    }
    with (
        patch("cogs.unified_terminal.utils.is_memory_safe", return_value=True),
        patch("cogs.unified_terminal.utils._macro_overview_cache", {}),
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "database.get_kv_cache", side_effect=lambda k, *_a, **_kw: kv_vals.get(k)
        ),
        patch(
            "database.cache.get_kv_cache",
            side_effect=lambda k, *_a, **_kw: kv_vals.get(k),
        ),
        patch(
            "database.cache.get_kv_cache_many",
            return_value={
                "macro_spy_gamma_flip": (100.0, 60.0),
                "macro_vts_ratio": (1.05, 60.0),
            },
        ),
        patch("database.save_kv_cache", new_callable=AsyncMock),
        patch("database.cache.save_kv_cache", new_callable=AsyncMock),
        patch(
            "market_analysis.index_microstructure.fetch_gex_metrics",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "market_analysis.index_microstructure.fetch_core_macro_metrics",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch(
            "services.calendar_service.calendar_service.prefetch_monthly_macro_cache",
            new_callable=AsyncMock,
        ),
        patch("database.calendar_cache.get_macro_events_between", return_value=[]),
        patch(
            "cogs.unified_terminal.utils.get_credit_spreads",
            new_callable=AsyncMock,
            return_value={"hy": None, "ig": None},
        ),
        patch(
            "market_analysis.trading_orchestration.get_safety_payout_threshold",
            return_value=13000.0,
        ),
    ):
        data = await get_macro_overview_data(1)

    assert data["gamma_flip_breach_pct"] == pytest.approx(1.5)
    assert data["gamma_flip_zone"] == "DEEP_BREAKDOWN"
    assert data["deep_breakdown_triple_lock"] is True


# ---------------------------------------------------------------------------
# 4. Round 2 Rework Regressions (Live earnings timing, released event, GEX meta)
# ---------------------------------------------------------------------------


def test_load_cached_earnings_timing_returns_none_when_same_day_released() -> None:
    import market_time

    today_ny = datetime.now(market_time.ny_tz).date()
    released_ev = SimpleNamespace(is_released=True, tte_hours=-1.5)
    with (
        patch(
            "database.calendar_cache.get_cached_earnings",
            return_value={"earnings_date": today_ny.isoformat(), "hour": "bmo"},
        ),
        patch(
            "services.calendar_service.calendar_service._build_earnings_event",
            return_value=released_ev,
        ),
    ):
        assert _load_cached_earnings_timing("NVDA") == (None, None)

    upcoming_ev = SimpleNamespace(is_released=False, tte_hours=4.5)
    with (
        patch(
            "database.calendar_cache.get_cached_earnings",
            return_value={"earnings_date": today_ny.isoformat(), "hour": "amc"},
        ),
        patch(
            "services.calendar_service.calendar_service._build_earnings_event",
            return_value=upcoming_ev,
        ),
    ):
        assert _load_cached_earnings_timing("NVDA") == (0, 4.5)


@pytest.mark.asyncio
async def test_fast_path_live_earnings_overrides_stale_radar_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", set())
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)

    async def _run_case(
        radar_age_s: float,
        live_timing: tuple[int | None, float | None],
        has_record: bool,
    ) -> dict[str, Any]:
        rows: dict[str, tuple[Any, datetime | None]] = {
            "uoa_NVDA": ([{"strike": 100}], now),
            "radar_terminal_NVDA": (
                {
                    "mp_near": 150.0,
                    "dte_er": 3,
                    "earnings_tte_hours": 72.0,
                },
                now - timedelta(seconds=radar_age_s),
            ),
        }
        with (
            patch(
                "services.market_data_service.get_quote",
                return_value={"c": 150.0, "volume": 1000},
            ),
            patch(
                "cogs.unified_terminal.radar_data._load_symbol_caches",
                return_value=(
                    _KvSnapshot(rows),
                    {"max_pain": 150.0, "expiry": "2026-12-04", "is_stale": 0},
                    {"momentum": 1.0, "direction": "🟢", "is_squeezing": False},
                ),
            ),
            patch(
                "cogs.unified_terminal.radar_data._load_history_reads",
                return_value=(None, None, None, None),
            ),
            patch(
                "cogs.unified_terminal.radar_data._load_cached_earnings_timing",
                return_value=live_timing,
            ),
            patch(
                "cogs.unified_terminal.radar_data._has_cached_earnings_record",
                return_value=has_record,
            ),
        ):
            res: dict[str, Any] = await cog._fetch_sym_radar_data_fast_raw("NVDA")
            return res

    # 1. Live timing overrides fresh radar_cache snapshot (72h -> 18h)
    live_res = await _run_case(60.0, (1, 18.0), True)
    assert live_res["dte_er"] == 1
    assert live_res["earnings_tte_hours"] == 18.0

    # 2. Released record in calendar cache (returns (None, None), has_record=True)
    #    MUST NOT fall back to non-stale radar_cache countdown
    released_res = await _run_case(60.0, (None, None), True)
    assert released_res["dte_er"] is None
    assert released_res["earnings_tte_hours"] is None

    # 3. No record in calendar cache + fresh radar_cache -> falls back to radar_cache
    fallback_res = await _run_case(60.0, (None, None), False)
    assert fallback_res["dte_er"] == 3
    assert fallback_res["earnings_tte_hours"] == 72.0

    # 4. No record in calendar cache + stale radar_cache -> does NOT fall back
    stale_res = await _run_case(7200.0, (None, None), False)
    assert stale_res["dte_er"] is None
    assert stale_res["earnings_tte_hours"] is None


def test_empty_gex_profile_data_falls_back_consistently_for_skew_exempt_and_rank1() -> (
    None
):
    non_exempt = _base_row(
        "AAPL",
        quote={"c": 115.0, "dp": 0.5},
        max_pain={"max_pain": 100.0},
        skew_percentile=95.0,
        previous_call_wall=120.0,
        psq_result={"momentum": 5.0, "direction": "🟢", "is_squeezing": False},
    )
    # gex_profile_data is empty; net_gex & call_wall live in gex_metrics / top-level r
    exempt_from_metrics = _base_row(
        "NVDA",
        quote={"c": 115.0, "dp": 1.5},
        max_pain={"max_pain": 100.0},
        skew_percentile=95.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 130.0, "net_gex": 5_000_000.0},
        gex_profile_data={},
        previous_call_wall=120.0,
        psq_result={
            "momentum": 8.0,
            "direction": "🟢",
            "is_squeezing": False,
            "momentum_color": "LightBlue",
        },
    )
    exempt_top_level = _base_row(
        "MSFT",
        quote={"c": 115.0, "dp": 1.5},
        max_pain={"max_pain": 100.0},
        skew_percentile=95.0,
        gex_metrics={},
        gex_profile_data={},
        net_gex=5_000_000.0,
        call_wall=130.0,
        put_wall=95.0,
        previous_call_wall=120.0,
        psq_result={
            "momentum": 8.0,
            "direction": "🟢",
            "is_squeezing": False,
            "momentum_color": "LightBlue",
        },
    )

    embeds = _build(
        [non_exempt, exempt_from_metrics, exempt_top_level], market_regime="NORMAL"
    )
    lines = _table_lines(embeds[0])
    row1 = [c.strip() for c in lines[2].strip("|").split("|")]
    row2 = [c.strip() for c in lines[3].strip("|").split("|")]
    row3 = [c.strip() for c in lines[4].strip("|").split("|")]

    assert "🥇#1" in row1[0] and "NVDA" in row1[0]
    assert "防洗盤處置" not in row1[9]
    assert "🥇#1" in row2[0] and "MSFT" in row2[0]
    assert "防洗盤處置" not in row2[9]
    assert "🥇#1" not in row3[0] and "AAPL" in row3[0]
    assert "防洗盤處置" in row3[9]

    text = _all_text(embeds)
    assert "豁免高 Skew" in text
    aapl_idx = text.rfind("AAPL")
    assert "偽突破" in text[aapl_idx:]
    assert "偽突破" not in text[:aapl_idx].split("NVDA", 2)[-1]
