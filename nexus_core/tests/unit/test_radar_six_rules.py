"""/x 批次雷達六項共用防護規則與追加／Critic 要求完整單元測試。"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pandas as pd
import pytest

import market_time
from cogs.embed_builders.market_embeds import (
    _format_rr_stop_cell,
    build_radar_scan_embed,
)
from cogs.unified_terminal.cog import UnifiedTerminalCog
from cogs.unified_terminal.radar_data import _KvSnapshot
from market_analysis import x_guards as g
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.x_guards import MacroState

_FUTURE_EXPIRY = (date.today() + timedelta(days=21)).isoformat()
_PAST_EXPIRY = (date.today() - timedelta(days=1)).isoformat()

_FULL_MATRIX: dict[str, dict[str, Any]] = {
    "W": {"momentum_value": 3.0, "momentum_color": "LightBlue"},
    "3D": {"momentum_value": 2.0, "momentum_color": "LightBlue"},
    "D": {"momentum_value": 8.0, "momentum_color": "LightBlue", "is_squeezing": False},
    "65m": {"momentum_value": 1.5, "momentum_color": "LightBlue"},
    "15m": {"momentum_value": 1.0, "momentum_color": "LightBlue"},
}

_MACRO_A = MacroState("A", 1.2)
_MACRO_B_SHALLOW = MacroState("B", -0.4, "SHALLOW")
_MACRO_B_DEEP = MacroState("B", -1.5, "DEEP")
_MACRO_C = MacroState("C", -2.2)


def _cap(
    status: str,
    *,
    dte: int = 7,
    strike: float = 130.0,
    expiry: str = _FUTURE_EXPIRY,
) -> StoCapRecord:
    return StoCapRecord(
        symbol="NVDA",
        expiry=expiry,
        strike=strike,
        detected_trade_date=date.today().isoformat(),
        dte_at_detection=dte,
        dte_bucket=g.classify_sto_dte_bucket(dte),
        status=status,  # type: ignore[arg-type]
        sto_volume=5000,
        prev_day_oi=1000,
    )


def _row(symbol: str = "NVDA", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "symbol": symbol,
        "is_rth": True,
        "quote": {"c": 100.0, "dp": 1.0, "pc": 99.0},
        "iv_metrics": {
            "iv_rank": 40.0,
            "expected_move_weekly": 5.0,
            "expected_move_lower": 95.0,
            "expected_move_upper": 105.0,
            "term_structure_ratio": 1.0,
        },
        "max_pain": {
            "max_pain": 100.0,
            "is_stale": False,
            "is_degraded": False,
            "calculation_mode": "OI",
            "circuit_breaker_triggered": False,
        },
        "gex_metrics": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "previous_call_wall": 110.0,
            "net_gex": 5_000_000.0,
            "_is_stale_cache": False,
        },
        "gex_profile_data": {
            "put_wall": 95.0,
            "call_wall": 120.0,
            "previous_call_wall": 110.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {"95.0": 2_000_000.0, "120.0": 3_000_000.0},
            "_is_stale_cache": False,
        },
        "previous_call_wall": 110.0,
        "psq_result": {
            "momentum": 8.0,
            "direction": "🟢",
            "is_squeezing": False,
            "momentum_color": "LightBlue",
            "is_sqz_expanding": True,
        },
        "psq_matrix": dict(_FULL_MATRIX),
        "uoa": [],
        "uoa_age_seconds": 60.0,
        "uoa_fetch_failed": False,
        "_freshness": {"gex_age_seconds": 60.0},
        "skew": 0.5,
        "skew_percentile": 50.0,
        "volume_pcr": 0.8,
        "oi_pcr": 1.0,
        "session_vwap": 99.0,
        "sto_tracking_enabled": True,
        "sto_cap_records": (),
        "sto_cap_records_ok": True,
        "atr_15m": 1.0,
        "radar_cache": {},
    }
    base.update(overrides)
    return base


def _render(
    rows: list[dict[str, Any]],
    *,
    macro_state: Optional[MacroState] = _MACRO_A,
    orders: Optional[list[dict[str, Any]]] = None,
) -> discord.Embed:
    with (
        patch("database.orders.get_user_active_orders", return_value=orders or []),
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
        embeds = build_radar_scan_embed(
            rows, "WATCHLIST", 12345, macro_state=macro_state
        )
    assert len(embeds) >= 1
    return embeds[0]


def _table_rows(embed: discord.Embed) -> list[list[str]]:
    out: list[list[str]] = []
    for f in embed.fields:
        if "核心 AI" in (f.name or ""):
            for ln in str(f.value).splitlines():
                if (
                    ln.startswith("| ")
                    and not ln.startswith("| 標的")
                    and not ln.startswith("| ---")
                ):
                    out.append([c.strip() for c in ln.strip("|").split("|")])
    return out


def _insights_text(embed: discord.Embed) -> str:
    return "\n".join(
        str(f.value) for f in embed.fields if "即時聯動警示" in (f.name or "")
    )


# ── 1. 宏觀體制覆寫與優先追蹤 ────────────────────────────────────────────


@pytest.mark.parametrize("macro", [_MACRO_B_DEEP, _MACRO_C])
def test_macro_deep_b_and_c_override_non_protective_but_keep_protective(
    macro: MacroState,
) -> None:
    normal_row = _row("NORM")
    # 跌破 PutWall 且無護航網 -> 產出 🔴 保護性警示
    protective_row = _row(
        "PROT",
        quote={"c": 90.0, "dp": -3.0, "pc": 93.0},
        iv_metrics={
            "iv_rank": 40.0,
            "expected_move_weekly": 20.0,
            "expected_move_lower": 70.0,
            "expected_move_upper": 110.0,
            "term_structure_ratio": 1.0,
        },
        max_pain={"max_pain": 90.0},
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": -2_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": -2_000_000.0,
            "gex_profile": {},
        },
        atr_15m=1.0,
    )
    embed = _render([normal_row, protective_row], macro_state=macro)
    assert f"大盤體制：{macro.label}" in (embed.description or "")
    rows = _table_rows(embed)
    assert rows[0][9] == g.LABEL_MACRO_OVERRIDE
    assert rows[1][9].startswith("🔴")
    assert "本頁覆寫 1/2：宏觀 1" in (embed.description or "")


@pytest.mark.parametrize("macro", [_MACRO_A, _MACRO_B_SHALLOW, None])
def test_macro_a_and_shallow_b_and_unknown_do_not_override(
    macro: Optional[MacroState],
) -> None:
    embed = _render([_row("OK")], macro_state=macro)
    expected_label = macro.label if macro is not None else g.UNKNOWN_MACRO.label
    assert f"大盤體制：{expected_label}" in (embed.description or "")
    rows = _table_rows(embed)
    assert rows[0][9] != g.LABEL_MACRO_OVERRIDE
    assert "本頁覆寫" not in (embed.description or "")


@pytest.mark.parametrize("macro", [_MACRO_B_SHALLOW, _MACRO_B_DEEP, _MACRO_C, None])
def test_priority_badge_and_sort_require_regime_a(macro: Optional[MacroState]) -> None:
    plain = _row("AAA", skew_percentile=50.0, previous_call_wall=120.0)
    exempt = _row("BBB", skew_percentile=95.0)
    embed = _render([plain, exempt], macro_state=macro)
    rows = _table_rows(embed)
    # 非體制 A 不重排、不出 🥇#1
    assert "AAA" in rows[0][0]
    assert "BBB" in rows[1][0]
    assert "🥇#1" not in rows[0][0] + rows[1][0]

    embed_a = _render([plain, exempt], macro_state=_MACRO_A)
    rows_a = _table_rows(embed_a)
    assert "🥇#1" in rows_a[0][0] and "BBB" in rows_a[0][0]


# ── 2. RTH VWAP 鎖 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "is_rth, spot, vwap, expect_locked",
    [
        (True, 98.5, 100.0, True),
        (True, 100.0, 100.0, False),
        (False, 98.5, 100.0, False),
    ],
)
def test_vwap_lock_rth_vs_off_hours(
    is_rth: bool, spot: float, vwap: float, expect_locked: bool
) -> None:
    row = _row("VWAP", is_rth=is_rth, quote={"c": spot, "dp": 0.0}, session_vwap=vwap)
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    if expect_locked:
        assert tactical == g.LABEL_BELOW_VWAP
        assert "本頁覆寫 1/1：VWAP 1" in (embed.description or "")
    else:
        assert tactical != g.LABEL_BELOW_VWAP


def test_vwap_lock_preserves_protective_alert() -> None:
    row = _row(
        "PROT",
        is_rth=True,
        quote={"c": 90.0, "dp": -2.0},
        iv_metrics={
            "iv_rank": 40.0,
            "expected_move_weekly": 20.0,
            "expected_move_lower": 70.0,
            "expected_move_upper": 110.0,
            "term_structure_ratio": 1.0,
        },
        session_vwap=100.0,
        max_pain={"max_pain": 90.0},
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": -2_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": -2_000_000.0,
            "gex_profile": {},
        },
    )
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    assert tactical.startswith("🔴")
    assert tactical != g.LABEL_BELOW_VWAP


# ── 3. 週選主導 (DTE≤2) ─────────────────────────────────────────────────


@pytest.mark.parametrize("is_rth", [True, False])
def test_weekly_dominated_removes_priority_in_rth_only(is_rth: bool) -> None:
    exempt_normal = _row("NORM", is_rth=is_rth, skew_percentile=95.0)
    exempt_weekly = _row(
        "WKLY",
        is_rth=is_rth,
        skew_percentile=95.0,
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "previous_call_wall": 110.0,
            "net_gex": 5_000_000.0,
            "net_gex_dte_le2": 6_000_000.0,
            "net_gex_dte_gt2": 4_000_000.0,
            "gex_profile": {"95.0": 2_000_000.0},
        },
    )
    embed = _render([exempt_weekly, exempt_normal], macro_state=_MACRO_A)
    rows = _table_rows(embed)
    insights = _insights_text(embed)
    if is_rth:
        # NORM 排第一拿 🥇#1；WKLY 被取消 🥇#1 與豁免，且洞察加註週選佔比
        assert "🥇#1" in rows[0][0] and "NORM" in rows[0][0]
        assert "🥇#1" not in rows[1][0] and "WKLY" in rows[1][0]
        assert f"{g.BADGE_WEEKLY_DOMINATED} 佔比 60%" in insights
        assert "本頁覆寫 1/2：週選 1" in (embed.description or "")
    else:
        assert "🥇#1" in rows[0][0] and "WKLY" in rows[0][0]
        assert g.BADGE_WEEKLY_DOMINATED not in insights


def test_weekly_dominated_cancels_positive_gamma_escort_net_in_rth() -> None:
    row = _row(
        "WKESC",
        is_rth=True,
        quote={"c": 94.6, "dp": -1.0},
        iv_metrics={
            "iv_rank": 40.0,
            "expected_move_weekly": 20.0,
            "expected_move_lower": 75.0,
            "expected_move_upper": 115.0,
            "term_structure_ratio": 1.0,
        },
        session_vwap=90.0,
        max_pain={"max_pain": 95.0},
        atr_15m=1.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 20_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 20_000_000.0,
            "net_gex_dte_le2": 7_000_000.0,
            "net_gex_dte_gt2": 3_000_000.0,
            "gex_profile": {"95.0": 10_000_000.0},
        },
    )
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    assert "護航網支撐" not in tactical
    assert "負 Gamma Delta 拋售風險" in tactical


# ── 4. R/R 與 8.5% 停損寬度 ──────────────────────────────────────────────


def test_rr_8_5_pct_boundary_and_new_formula_and_provisional_ignored() -> None:
    # 8.50% 正好在邊界內：price=100, support=91.5, atr_15m=0 -> stop=91.5 (8.5%), target=130 -> rr=3.53x
    assert _format_rr_stop_cell(100.0, 130.0, 0.0, 91.5, None) == "✅3.53x ($91.5)"
    # 8.51% 超標 -> 顯示 TEXT_STOP_TOO_WIDE
    assert _format_rr_stop_cell(100.0, 130.0, 0.0, 91.49, None) == g.TEXT_STOP_TOO_WIDE

    # 新公式最低停損為 2.5% * price (2.5) 與 1.5 * atr_15m，且 PROVISIONAL 不作 target
    provisional = _cap("PROVISIONAL_CAP_WARNING", strike=105.0)
    row = _row(
        "RRCAP",
        quote={"c": 100.0, "dp": 0.5},
        atr_15m=1.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {},  # 無正 GEX 支撐 -> distance = max(1.5*1.0, 0.025*100) = 2.5
        },
        sto_cap_records=(provisional,),
    )
    embed = _render([row], macro_state=_MACRO_A)
    rr_cell = _table_rows(embed)[0][5]
    # target=120 (忽略 provisional 105), risk=2.5, stop=97.5, rr=20/2.5=8.00x
    assert rr_cell == "✅8.00x ($97.5)"

    # CONFIRMED_HARD_CAP 低於 CallWall 時納入 target：target=105, reward=5, risk=2.5, rr=2.00x < 2.20 -> ⛔
    confirmed = _cap("CONFIRMED_HARD_CAP", strike=105.0)
    row_conf = _row(
        "RRCAP2",
        quote={"c": 100.0, "dp": 0.5},
        atr_15m=1.0,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {},
        },
        sto_cap_records=(confirmed,),
    )
    embed_conf = _render([row_conf], macro_state=_MACRO_A)
    assert _table_rows(embed_conf)[0][5] == "⛔2.00x ($97.5)"


# ── 5. STO 物理封頂僅認 CONFIRMED_HARD_CAP 與追蹤註記 ─────────────────────


@pytest.mark.parametrize(
    "status, dte",
    [
        ("WEEKLY_PIN_NOISE", 2),
        ("INTRAWEEK_PRESSURE", 3),
        ("INTRAWEEK_PRESSURE", 4),
        ("PROVISIONAL_CAP_WARNING", 5),
        ("PENDING_NEXT_DAY_OI", 7),
    ],
)
def test_sto_non_confirmed_does_not_veto_call_wall_entry(status: str, dte: int) -> None:
    row = _row(
        "STO_P",
        quote={"c": 120.0, "dp": 1.0},
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        sto_cap_records=(_cap(status, dte=dte, strike=125.0),),
    )
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    assert "⛔ 禁止進場：偵測到 STO 物理封頂" not in tactical


def test_sto_confirmed_above_spot_vetoes_and_below_spot_does_not() -> None:
    wide_iv = {
        "iv_rank": 40.0,
        "expected_move_weekly": 30.0,
        "expected_move_lower": 80.0,
        "expected_move_upper": 140.0,
        "term_structure_ratio": 1.0,
    }
    above = _row(
        "STOC",
        quote={"c": 120.0, "dp": 1.0},
        iv_metrics=wide_iv,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        sto_cap_records=(_cap("CONFIRMED_HARD_CAP", strike=125.0),),
    )
    tactical_above = _table_rows(_render([above], macro_state=_MACRO_A))[0][9]
    assert tactical_above == "⛔ 禁止進場：偵測到 STO 物理封頂，機構鎖死上方空間"

    below = _row(
        "STOB",
        quote={"c": 120.0, "dp": 1.0},
        iv_metrics=wide_iv,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        sto_cap_records=(_cap("CONFIRMED_HARD_CAP", strike=110.0),),
    )
    tactical_below = _table_rows(_render([below], macro_state=_MACRO_A))[0][9]
    assert "禁止進場：偵測到 STO 物理封頂" not in tactical_below

    expired = _row(
        "STOE",
        quote={"c": 120.0, "dp": 1.0},
        iv_metrics=wide_iv,
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5_000_000.0},
        sto_cap_records=(
            _cap("CONFIRMED_HARD_CAP", strike=125.0, expiry=_PAST_EXPIRY),
        ),
    )
    tactical_expired = _table_rows(_render([expired], macro_state=_MACRO_A))[0][9]
    assert "禁止進場：偵測到 STO 物理封頂" not in tactical_expired


def test_sto_untracked_shown_once_in_header_and_unknown_in_row_insights() -> None:
    r1 = _row("S1", sto_tracking_enabled=False, sto_cap_records_ok=True)
    r2 = _row("S2", sto_tracking_enabled=False, sto_cap_records_ok=False)
    embed_untracked = _render([r1, r2], macro_state=_MACRO_A)
    desc = embed_untracked.description or ""
    assert desc.count(g.TEXT_STO_UNTRACKED) == 1
    assert g.TEXT_STO_UNKNOWN not in _insights_text(embed_untracked)

    r_ok = _row("S3", sto_tracking_enabled=True, sto_cap_records_ok=True)
    r_fail = _row("S4", sto_tracking_enabled=True, sto_cap_records_ok=False)
    embed_unknown = _render([r_ok, r_fail], macro_state=_MACRO_A)
    assert g.TEXT_STO_UNTRACKED not in (embed_unknown.description or "")
    assert g.TEXT_STO_UNKNOWN in _insights_text(embed_unknown)


# ── 6. 數據降級 fail-closed 與優先序 ──────────────────────────────────────


@pytest.mark.parametrize(
    "case_name, overrides",
    [
        ("mp_stale", {"max_pain": {"max_pain": 100.0, "is_stale": True}}),
        ("mp_degraded", {"max_pain": {"max_pain": 100.0, "is_degraded": True}}),
        (
            "mp_volume",
            {"max_pain": {"max_pain": 100.0, "calculation_mode": "Volume"}},
        ),
        (
            "missing_d",
            {
                "psq_matrix": {
                    "15m": {"momentum_value": 1.0, "momentum_color": "LightBlue"}
                }
            },
        ),
        (
            "missing_15m",
            {
                "psq_matrix": {
                    "D": {"momentum_value": 5.0, "momentum_color": "LightBlue"}
                }
            },
        ),
        ("rth_gex_age_gt_30m", {"_freshness": {"gex_age_seconds": 1801.0}}),
        ("rth_uoa_age_gt_30m", {"uoa_age_seconds": 1801.0}),
        ("rth_uoa_fetch_failed", {"uoa_fetch_failed": True}),
        ("price_missing", {"quote": {"c": 0.0, "dp": 0.0}}),
        (
            "off_hours_non_rth_gex",
            {"is_rth": False, "gex_rth_snapshot_ok": False},
        ),
    ],
)
def test_fail_closed_reasons_override_tactical(
    case_name: str, overrides: dict[str, Any]
) -> None:
    row = _row("FAIL", **overrides)
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    cache_only = case_name in {
        "rth_gex_age_gt_30m",
        "rth_uoa_age_gt_30m",
        "off_hours_non_rth_gex",
    }
    expected = g.LABEL_CACHE_STALE if cache_only else g.LABEL_DATA_DEGRADED
    assert tactical == expected, f"[{case_name}] got {tactical}"
    assert "本頁覆寫 1/1：數據 1" in (embed.description or "")


def test_fail_closed_degraded_keeps_protective_alert_with_suffix_and_counts_row() -> (
    None
):
    row = _row(
        "PROT_DEG",
        quote={"c": 90.0, "dp": -2.0},
        iv_metrics={
            "iv_rank": 40.0,
            "expected_move_weekly": 20.0,
            "expected_move_lower": 70.0,
            "expected_move_upper": 110.0,
            "term_structure_ratio": 1.0,
        },
        max_pain={"max_pain": 90.0, "is_degraded": True},
        gex_metrics={"put_wall": 95.0, "call_wall": 120.0, "net_gex": -2_000_000.0},
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": -2_000_000.0,
            "gex_profile": {},
        },
    )
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    assert tactical.startswith("🔴") and tactical.endswith("（數據降級）")
    assert "本頁覆寫 1/1：數據 1" in (embed.description or "")


def test_off_hours_valid_rth_snapshot_is_not_locked_even_with_old_age() -> None:
    row = _row(
        "AFTER",
        is_rth=False,
        gex_rth_snapshot_ok=True,
        _freshness={"gex_age_seconds": 14_400.0},
        uoa_age_seconds=14_400.0,
        uoa_fetch_failed=True,
    )
    embed = _render([row], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    assert tactical != g.LABEL_DATA_DEGRADED
    assert "本頁覆寫" not in (embed.description or "")


def test_override_priority_order_data_then_macro_then_vwap_and_summary() -> None:
    r_data = _row(
        "D1",
        max_pain={"max_pain": 100.0, "is_degraded": True},
        session_vwap=150.0,
    )
    r_macro = _row("M1", session_vwap=150.0)
    r_weekly_and_macro = _row(
        "WM1",
        gex_profile_data={
            "put_wall": 95.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
            "net_gex_dte_le2": 8_000_000.0,
            "net_gex_dte_gt2": 2_000_000.0,
            "gex_profile": {"95.0": 2_000_000.0},
        },
    )
    embed_c = _render([r_data, r_macro, r_weekly_and_macro], macro_state=_MACRO_C)
    rows_c = _table_rows(embed_c)
    assert rows_c[0][9] == g.LABEL_DATA_DEGRADED
    assert rows_c[1][9] == g.LABEL_MACRO_OVERRIDE
    assert rows_c[2][9] == g.LABEL_MACRO_OVERRIDE
    # X=3 (3 rows affected even though 4 rule counts occurred)
    assert "本頁覆寫 3/3：數據 1・宏觀 2・週選 1" in (embed_c.description or "")

    # 宏觀 A 下移除宏觀覆寫，M1 落入 VWAP 覆寫
    embed_a = _render([r_data, r_macro], macro_state=_MACRO_A)
    rows_a = _table_rows(embed_a)
    assert rows_a[0][9] == g.LABEL_DATA_DEGRADED
    assert rows_a[1][9] == g.LABEL_BELOW_VWAP
    assert "本頁覆寫 2/2：數據 1・VWAP 1" in (embed_a.description or "")


# ── 7. radar_data fast & slow 路徑接線（15m / VWAP / RTH / STO / DTE）─────


def _sample_intraday_df(
    periods: int, freq: str, start: str = "2026-10-10 09:30:00"
) -> pd.DataFrame:
    idx = pd.date_range(start, periods=periods, freq=freq)
    closes = [100.0 + (i % 7) * 0.5 for i in range(periods)]
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 1.0 for c in closes],
            "Low": [c - 1.0 for c in closes],
            "Close": closes,
            "Volume": [10_000.0] * periods,
        },
        index=idx,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("is_rth", [True, False])
async def test_fast_path_rth_vwap_sto_and_dte_split(is_rth: bool) -> None:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)
    today_ny = datetime.now(market_time.ny_tz).date()
    close_ts = now.timestamp() - 600.0
    rows: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100.0}], now),
        "psq_matrix_NVDA": (dict(_FULL_MATRIX), now),
        "gex_metrics_NVDA": (
            {
                "data_timestamp": close_ts,
                "data": {
                    "put_wall": 95.0,
                    "call_wall": 120.0,
                    "net_gex": 5_000_000.0,
                    "net_gex_dte_le2": 6_000_000.0,
                    "net_gex_dte_gt2": 4_000_000.0,
                },
            },
            now,
        ),
    }
    stats = SimpleNamespace(vwap=101.5, session_date=today_ny)
    sto_rec = _cap("PROVISIONAL_CAP_WARNING")
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=is_rth,
        ),
        patch(
            "market_analysis.index_microstructure.get_last_rth_close_ts",
            return_value=close_ts - 60.0,
        ),
        patch(
            "market_analysis.index_microstructure.is_last_rth_snapshot_ts",
            return_value=True,
        ),
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(_KvSnapshot(rows), {"max_pain": 100.0}, {"momentum": 1.0}),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_history_reads",
            return_value=(None, None, None, None),
        ),
        patch(
            "market_analysis.vwap_utils.fetch_session_stats",
            new=AsyncMock(return_value=stats),
        ) as mock_vwap,
        patch(
            "database.push_engine_state.get_active_sto_caps",
            return_value=[sto_rec],
        ),
    ):
        res = await cog._fetch_sym_radar_data_fast_raw("NVDA")

    assert res["is_rth"] is is_rth
    assert res["sto_tracking_enabled"] is True
    assert res["sto_cap_records"] == (sto_rec,)
    assert res["sto_cap_records_ok"] is True
    assert res["gex_profile_data"]["net_gex_dte_le2"] == 6_000_000.0
    assert res["gex_profile_data"]["net_gex_dte_gt2"] == 4_000_000.0
    if is_rth:
        mock_vwap.assert_awaited_once_with("NVDA", force_refresh=False)
        assert res["session_vwap"] == 101.5
        assert res["gex_rth_snapshot_ok"] is None
    else:
        mock_vwap.assert_not_awaited()
        assert res["session_vwap"] is None
        assert res["gex_rth_snapshot_ok"] is True


@pytest.mark.asyncio
async def test_fast_path_rejects_stale_session_date_vwap_and_handles_sto_error() -> (
    None
):
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)
    yesterday_ny = datetime.now(market_time.ny_tz).date() - timedelta(days=1)
    rows: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100.0}], now),
        "psq_matrix_NVDA": (dict(_FULL_MATRIX), now),
    }
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=True,
        ),
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(_KvSnapshot(rows), {"max_pain": 100.0}, {"momentum": 1.0}),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_history_reads",
            return_value=(None, None, None, None),
        ),
        patch(
            "market_analysis.vwap_utils.fetch_session_stats",
            new=AsyncMock(
                return_value=SimpleNamespace(vwap=99.0, session_date=yesterday_ny)
            ),
        ),
        patch(
            "database.push_engine_state.get_active_sto_caps",
            side_effect=RuntimeError("db locked"),
        ),
    ):
        res = await cog._fetch_sym_radar_data_fast_raw("NVDA")

    assert res["session_vwap"] is None
    assert res["sto_tracking_enabled"] is True
    assert res["sto_cap_records"] == ()
    assert res["sto_cap_records_ok"] is False


@pytest.mark.asyncio
async def test_fast_path_off_hours_refreshes_gex_from_edge_when_kv_before_close() -> (
    None
):
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)
    close_ts = now.timestamp() - 1800.0
    kv_pre_close_ts = close_ts - 3600.0
    rows: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100.0}], now),
        "psq_matrix_NVDA": (dict(_FULL_MATRIX), now),
        "gex_metrics_NVDA": (
            {"data_timestamp": kv_pre_close_ts, "data": {"put_wall": 90.0}},
            now,
        ),
    }
    edge_snapshot = {
        "put_wall": 95.0,
        "call_wall": 125.0,
        "net_gex": 8_000_000.0,
        "_rth_locked": True,
        "_is_stale_cache": False,
        "_data_ts": close_ts,
    }
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=False,
        ),
        patch(
            "market_analysis.index_microstructure.get_last_rth_close_ts",
            return_value=close_ts,
        ),
        patch(
            "market_analysis.index_microstructure.is_last_rth_snapshot_ts",
            side_effect=lambda ts: ts >= close_ts - 10.0,
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value=edge_snapshot),
        ) as mock_gex,
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(_KvSnapshot(rows), {"max_pain": 100.0}, {"momentum": 1.0}),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_history_reads",
            return_value=(None, None, None, None),
        ),
        patch("database.push_engine_state.get_active_sto_caps", return_value=[]),
    ):
        res = await cog._fetch_sym_radar_data_fast_raw("NVDA")

    mock_gex.assert_awaited_once_with("NVDA")
    assert res["gex_rth_snapshot_ok"] is True
    assert res["gex_metrics"]["put_wall"] == 95.0
    assert res["gex_metrics"]["call_wall"] == 125.0
    assert res["gex_metrics"]["_is_stale_cache"] is False


@pytest.mark.asyncio
async def test_fast_path_backfills_15m_matrix_writes_kv_and_skips_second_scan() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)
    kv_store: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100.0}], now),
        "radar_terminal_NVDA": (
            {
                "psq_matrix": {
                    "D": {"momentum_value": 4.0, "momentum_color": "LightBlue"}
                }
            },
            now,
        ),
        "gex_metrics_NVDA": (
            {"data_timestamp": now.timestamp() - 60.0, "data": {"put_wall": 95.0}},
            now,
        ),
    }

    async def _save_kv(k: str, v: Any) -> bool:
        kv_store[k] = (v, datetime.now(timezone.utc))
        return True

    fetched_matrix = {
        "D": SimpleNamespace(
            momentum_value=4.0,
            momentum_color="LightBlue",
            is_squeezing=False,
            squeeze_level="Normal",
        ),
        "15m": SimpleNamespace(
            momentum_value=1.2,
            momentum_color="LightBlue",
            is_squeezing=False,
            squeeze_level="Normal",
        ),
    }
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=True,
        ),
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            side_effect=lambda *_a: (
                _KvSnapshot(dict(kv_store)),
                {"max_pain": 100.0},
                {"momentum": 1.0},
            ),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_history_reads",
            return_value=(None, None, None, None),
        ),
        patch(
            "market_analysis.vwap_utils.fetch_session_stats",
            new=AsyncMock(return_value=None),
        ),
        patch("database.push_engine_state.get_active_sto_caps", return_value=[]),
        patch(
            "market_analysis.squeeze_entry.timeframes.fetch_psq_matrix",
            new=AsyncMock(return_value=(fetched_matrix, None)),
        ) as mock_fetch_mat,
        patch("database.cache.save_kv_cache", side_effect=_save_kv),
    ):
        first = await cog._fetch_sym_radar_data_fast_raw("NVDA")
        second = await cog._fetch_sym_radar_data_fast_raw("NVDA")

    mock_fetch_mat.assert_awaited_once_with("NVDA")
    assert "psq_matrix_NVDA" in kv_store
    assert "15m" in first["psq_matrix"] and "D" in first["psq_matrix"]
    assert "15m" in second["psq_matrix"] and "D" in second["psq_matrix"]
    # 帶入完整 D + 15m 後該列不被數據鎖定
    embed = _render([second], macro_state=_MACRO_A)
    assert _table_rows(embed)[0][9] != g.LABEL_DATA_DEGRADED


@pytest.mark.asyncio
async def test_fast_path_memory_unsafe_skips_backfill_and_locks_row() -> None:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    now = datetime.now(timezone.utc)
    rows: dict[str, tuple[Any, Optional[datetime]]] = {
        "uoa_NVDA": ([{"strike": 100.0}], now),
        "gex_metrics_NVDA": (
            {"data_timestamp": now.timestamp() - 60.0, "data": {"put_wall": 95.0}},
            now,
        ),
    }
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=True,
        ),
        patch(
            "services.market_data_service.get_quote",
            return_value={"c": 100.0, "volume": 1000},
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(_KvSnapshot(rows), {"max_pain": 100.0}, {"momentum": 1.0}),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_history_reads",
            return_value=(None, None, None, None),
        ),
        patch(
            "market_analysis.vwap_utils.fetch_session_stats",
            new=AsyncMock(return_value=None),
        ),
        patch("database.push_engine_state.get_active_sto_caps", return_value=[]),
        patch("services.llm_service.is_memory_safe", return_value=False),
    ):
        res = await cog._fetch_sym_radar_data_fast_raw("NVDA")

    assert res["psq_matrix"] is None
    embed = _render([res], macro_state=_MACRO_A)
    assert _table_rows(embed)[0][9] == g.LABEL_DATA_DEGRADED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "is_rth, gex_return, expected_rth_ok, has_15m",
    [
        (True, {"put_wall": 95.0, "call_wall": 120.0, "net_gex": 5e6}, None, True),
        (
            False,
            {
                "put_wall": 95.0,
                "call_wall": 120.0,
                "net_gex": 5e6,
                "_rth_locked": True,
                "_is_stale_cache": False,
            },
            True,
            True,
        ),
        (
            False,
            {
                "put_wall": 95.0,
                "call_wall": 120.0,
                "net_gex": 5e6,
                "_rth_locked": True,
                "_is_stale_cache": True,
            },
            False,
            False,
        ),
    ],
)
async def test_slow_path_15m_matrix_and_off_hours_rth_snapshot_ok(
    is_rth: bool,
    gex_return: dict[str, Any],
    expected_rth_ok: Optional[bool],
    has_15m: bool,
) -> None:
    cog = UnifiedTerminalCog(MagicMock())
    cog._async_revalidate_market_cache = AsyncMock()  # type: ignore[method-assign]
    df_1d = _sample_intraday_df(260, "B", start="2025-01-02")
    df_15m = _sample_intraday_df(120, "15min", start="2026-10-01 09:30:00")
    df_5m = _sample_intraday_df(120, "5min", start="2026-10-08 09:30:00")

    async def _get_hist(
        sym: str, period: str = "1y", interval: str = "1d", **_kw: Any
    ) -> pd.DataFrame:
        if interval == "15m":
            return df_15m if has_15m else pd.DataFrame()
        if interval == "5m":
            return df_5m
        return df_1d

    se = "market_analysis.sentiment_engine.SentimentEngine."
    with ExitStack() as st:
        st.enter_context(
            patch(
                "market_analysis.index_microstructure._gex_session_is_regular",
                return_value=is_rth,
            )
        )
        st.enter_context(
            patch(
                "services.market_data_service.get_quote",
                return_value={"c": 100.0, "volume": 1000},
            )
        )
        st.enter_context(
            patch("services.market_data_service.get_history_df", side_effect=_get_hist)
        )
        st.enter_context(
            patch("services.llm_service.is_memory_safe", return_value=True)
        )
        st.enter_context(
            patch("database.squeeze_cache.get_squeeze_cache", return_value=None)
        )
        st.enter_context(
            patch("database.squeeze_cache.save_squeeze_cache", new=AsyncMock())
        )
        st.enter_context(
            patch(
                "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
                new=AsyncMock(return_value=gex_return),
            )
        )
        st.enter_context(
            patch("market_analysis.atr_utils.fetch_atr_15m", return_value=1.0)
        )
        st.enter_context(
            patch(se + "detect_uoa_with_physical_caps", return_value=([], []))
        )
        st.enter_context(patch(se + "calculate_pcr", return_value={}))
        st.enter_context(patch(se + "calculate_skew", return_value={"skew": 0.0}))
        st.enter_context(
            patch(se + "fetch_and_calculate_iv_metrics", return_value=None)
        )
        st.enter_context(
            patch(se + "get_unified_max_pain", return_value={"max_pain": 100.0})
        )
        st.enter_context(patch(se + "get_expected_move", return_value={}))
        st.enter_context(
            patch("database.market_cache.save_wall_levels", new=AsyncMock())
        )
        st.enter_context(
            patch("database.market_cache.get_market_cache", return_value={})
        )
        st.enter_context(patch("database.cache.save_kv_cache", new=AsyncMock()))
        st.enter_context(
            patch("database.cache.get_kv_cache_with_age", return_value=(None, 0.0))
        )
        st.enter_context(
            patch("database.cache.get_kv_cache_session_fresh", return_value=None)
        )
        st.enter_context(
            patch(
                "market_analysis.vwap_utils.fetch_session_stats",
                new=AsyncMock(return_value=None),
            )
        )
        st.enter_context(
            patch("database.push_engine_state.get_active_sto_caps", return_value=[])
        )
        res = await cog._fetch_sym_radar_data_slow_raw("NVDA")

    assert res["is_rth"] is is_rth
    assert res["gex_rth_snapshot_ok"] is expected_rth_ok
    assert "D" in (res["psq_matrix"] or {})
    if has_15m:
        assert "15m" in (res["psq_matrix"] or {})
    else:
        assert "15m" not in (res["psq_matrix"] or {})

    embed = _render([res], macro_state=_MACRO_A)
    tactical = _table_rows(embed)[0][9]
    if has_15m and expected_rth_ok is not False:
        assert tactical != g.LABEL_DATA_DEGRADED
    else:
        assert tactical == g.LABEL_DATA_DEGRADED


# ── 8. batch_scan.py 接線 get_shared_macro_state ─────────────────────────


@pytest.mark.asyncio
async def test_batch_scan_passes_shared_macro_state() -> None:
    cog = UnifiedTerminalCog(MagicMock())

    async def _fast(sym: str) -> dict[str, Any]:
        return _row(sym)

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
            new=AsyncMock(return_value=_MACRO_B_DEEP),
        ) as mock_macro,
        patch(
            "cogs.unified_terminal.batch_scan.build_radar_scan_embed",
            return_value=[discord.Embed(title="scan")],
        ) as mock_bld,
        patch(
            "cogs.unified_terminal.batch_scan.BatchScanPaginatedView",
            return_value=discord.ui.View(),
        ),
    ):
        await cog.execute_unified_scan(
            it, {"scope": "HOLDINGS", "quant_filters": [], "params": {}}, 12345
        )
    mock_macro.assert_awaited_once()
    assert mock_bld.call_args.kwargs["macro_state"] == _MACRO_B_DEEP
