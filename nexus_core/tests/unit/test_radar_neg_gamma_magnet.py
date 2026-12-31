"""負 Gamma（淨 GEX<0）不得再亮超跌磁吸／磁吸回升；/market Flip 行顯示 SPY Flip 與估算標示。"""

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from cogs.embed_builders.market_embeds import (
    _psq_tf_light,
    build_market_macro_overview_embed,
    build_radar_scan_embed,
)
from market_analysis.x_guards import MacroState

# 磁吸判讀只採 DTE >= 5 的到期日
_FAR_EXPIRY = (date.today() + timedelta(days=10)).isoformat()


def _scan(price: float, net_gex: float) -> List[Dict[str, Any]]:
    # max_pain=100、put_wall=50：現價恆高於 PutWall，單靠 net_gex 決定負 Gamma
    return [
        {
            "symbol": "XYZ",
            "quote": {"c": price, "dp": -1.0},
            "iv_metrics": {"iv_rank": 35.0, "expected_move_weekly": 5.0},
            "dte_er": 5,
            "skew": 0.5,
            "skew_percentile": 60.0,
            "max_pain": {"max_pain": 100.0, "expiry": _FAR_EXPIRY},
            "uoa": [],
            "gex_metrics": {"put_wall": 50.0, "call_wall": 0.0, "net_gex": net_gex},
            "psq_result": {"is_squeezing": False, "momentum": 0.0},
            "psq_matrix": {
                "D": {"momentum_value": 0.0, "momentum_color": "Neutral"},
                "15m": {"momentum_value": 0.0, "momentum_color": "Neutral"},
            },
        }
    ]


def _render(price: float, net_gex: float) -> str:
    with (
        patch(
            "database.notifications.get_user_notification_settings",
            return_value={
                "radar_macro_edge": False,
                "radar_alpha_signals": True,
                "radar_risk_defenses": True,
            },
        ),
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
        embeds = build_radar_scan_embed(_scan(price, net_gex), "ALL", 12345)
    parts: List[str] = []
    for e in embeds:
        parts.append(str(e.description or ""))
        for f in e.fields:
            parts.append(str(f.value))
    return "\n".join(parts)


def test_below_put_wall_high_ivr_advice_is_single_leg() -> None:
    data = _scan(price=45.0, net_gex=-5e8)  # 現價 < PutWall=50，無護航網
    data[0]["iv_metrics"]["iv_rank"] = 85.0
    with patch(f"{__name__}._scan", return_value=data):
        text = _render(price=45.0, net_gex=-5e8)
    assert "暫泊 VOO 或僅以持股 Covered Call 防禦" in text
    assert "Spread" not in text


def test_neg_gamma_deep_oversold_no_magnet_label() -> None:
    text = _render(price=90.0, net_gex=-5e8)  # dist -10%，現價 > PutWall
    assert "超跌磁吸" not in text
    assert "磁吸回升" not in text
    assert "🟢 超跌" not in text
    assert "勿抄底" in text


def test_neg_gamma_mild_dip_no_rebound_label() -> None:
    text = _render(price=97.0, net_gex=-5e8)  # dist -3%
    assert "磁吸回升" not in text
    assert "超跌磁吸" not in text
    assert "⚠️ XYZ" in text


def test_pos_gamma_control_keeps_magnet_labels() -> None:
    deep = _render(price=90.0, net_gex=5e8)
    assert "超跌磁吸" in deep
    assert "負Gamma" not in deep
    mild = _render(price=97.0, net_gex=5e8)
    assert "負Gamma" not in mild


def _macro(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "spx": 1000.0,
        "vix": 16.0,
        "vts_ratio": 0.9,
        "us10y": 4.2,
        "gamma_flip_line": 5180.0,
        "spy_spot": 99.0,
        "spy_gamma_flip": 100.0,
        "wti": 75.0,
        "rrp": 420.5,
        "rrp_change_30d": 5.0,
        "fed_balance": 7.25,
        "cpi_nfp_calendar": "近期無重大數據",
        "fear_greed": 48.0,
        "uer": 4.0,
        "sahm_rule": 0.1,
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


def _macro_text(**over: Any) -> str:
    embed = build_market_macro_overview_embed(_macro(**over))
    parts: List[str] = [str(embed.description or "")]
    for f in embed.fields:
        parts.append(str(f.value))
    return "\n".join(parts)


def test_flip_line_shows_spy_flip_and_buffer() -> None:
    text = _macro_text()
    assert "SPY Flip $100.00，緩衝 -1.00%" in text
    assert "≈" not in text


def test_flip_line_marks_derived_spot_as_estimate() -> None:
    text = _macro_text(spy_spot_is_derived=True)
    assert "緩衝 ≈-1.00%" in text
    assert "低於 Flip ≈-1.00%" in text


def test_flip_line_hidden_when_missing() -> None:
    text = _macro_text(spy_spot=None)
    assert "SPY Flip $" not in text


def _scan_dte0(price: float, net_gex: float) -> List[Dict[str, Any]]:
    from datetime import date

    rows = _scan(price, net_gex)
    # 到期日為今日（DTE 0），痛點高於現價 10% 以上
    rows[0]["month_max_pains"] = [
        {"expiry": date.today().isoformat(), "max_pain": price * 1.12}
    ]
    return rows


def _render_rows(rows: List[Dict[str, Any]]) -> str:
    with (
        patch(
            "database.notifications.get_user_notification_settings",
            return_value={
                "radar_macro_edge": False,
                "radar_alpha_signals": True,
                "radar_risk_defenses": True,
            },
        ),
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
        patch("market_time.days_to_expiry_et", return_value=0),
    ):
        embeds = build_radar_scan_embed(rows, "ALL", 12345)
    parts: List[str] = []
    for e in embeds:
        parts.append(str(e.description or ""))
        for f in e.fields:
            parts.append(str(f.value))
    return "\n".join(parts)


@pytest.mark.parametrize("net_gex", [-5e8, 5e8])
def test_dte0_pain_has_no_expiry_magnet(net_gex: float) -> None:
    text = _render_rows(_scan_dte0(100.0, net_gex))
    assert "末日" not in text
    assert "向上磁吸力" not in text


def _calibration_base_row(symbol: str, **overrides: Any) -> Dict[str, Any]:
    """建立可觸發高 Skew 豁免與超跌磁吸對照之標準多頭結構列。"""
    row: Dict[str, Any] = {
        "symbol": symbol,
        "quote": {"c": 100.0, "dp": -1.0},
        "iv_metrics": {
            "iv_rank": 35.0,
            "expected_move_weekly": 10.0,
            "expected_move_lower": 102.0,
            "expected_move_upper": 122.0,
        },
        "dte_er": 10,
        "skew": 4.0,
        "skew_percentile": 95.0,
        "max_pain": {"max_pain": 120.0, "expiry": _FAR_EXPIRY},
        "uoa": [],
        "gex_metrics": {
            "put_wall": 80.0,
            "call_wall": 130.0,
            "previous_call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        "gex_profile_data": {
            "put_wall": 80.0,
            "call_wall": 130.0,
            "previous_call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        "psq_result": {
            "is_squeezing": False,
            "momentum": 12.0,
            "direction": "Long",
            "momentum_color": "LightBlue",
            "is_sqz_expanding": True,
        },
        "psq_matrix": {
            "W": {"momentum_value": 3.0, "momentum_color": "LightBlue"},
            "3D": {"momentum_value": 2.0, "momentum_color": "LightBlue"},
            "D": {"momentum_value": 12.0, "momentum_color": "LightBlue"},
            "15m": {"momentum_value": 1.0, "momentum_color": "LightBlue"},
        },
    }
    row.update(overrides)
    return row


def _render_with_regime(
    rows: List[Dict[str, Any]], *, market_regime: str = "NORMAL"
) -> str:
    macro_state = (
        MacroState("A", 1.0) if market_regime == "NORMAL" else MacroState("C", -2.0)
    )
    with (
        patch(
            "database.notifications.get_user_notification_settings",
            return_value={
                "radar_macro_edge": False,
                "radar_alpha_signals": True,
                "radar_risk_defenses": True,
            },
        ),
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
        embeds = build_radar_scan_embed(
            rows, "ALL", 12345, market_regime=market_regime, macro_state=macro_state
        )
    parts: List[str] = []
    for e in embeds:
        parts.append(str(e.description or ""))
        for f in e.fields:
            parts.append(str(f.value))
    return "\n".join(parts)


@pytest.mark.parametrize(
    "case_name,symbol,overrides",
    [
        (
            "net_below_flip",
            "NET",
            {
                "quote": {"c": 367.73, "dp": -1.2},
                "iv_metrics": {
                    "iv_rank": 35.0,
                    "expected_move_weekly": 15.0,
                    "expected_move_lower": 370.0,
                    "expected_move_upper": 400.0,
                },
                "max_pain": {"max_pain": 430.0, "expiry": _FAR_EXPIRY},
                "gex_metrics": {
                    "put_wall": 340.0,
                    "call_wall": 410.0,
                    "previous_call_wall": 390.0,
                    "net_gex": 5_000_000.0,
                },
                "gex_profile_data": {
                    "put_wall": 340.0,
                    "call_wall": 410.0,
                    "previous_call_wall": 390.0,
                    "net_gex": 5_000_000.0,
                    "gamma_flip": 370.0,
                },
            },
        ),
        (
            "net_15m_darkblue_and_overhead_swamp",
            "NET",
            {
                "quote": {"c": 371.0, "dp": -0.8},
                "iv_metrics": {
                    "iv_rank": 35.0,
                    "expected_move_weekly": 15.0,
                    "expected_move_lower": 372.0,
                    "expected_move_upper": 402.0,
                },
                "max_pain": {"max_pain": 430.0, "expiry": _FAR_EXPIRY},
                "gex_metrics": {
                    "put_wall": 340.0,
                    "call_wall": 410.0,
                    "previous_call_wall": 390.0,
                    "net_gex": 5_000_000.0,
                },
                "gex_profile_data": {
                    "put_wall": 340.0,
                    "call_wall": 410.0,
                    "previous_call_wall": 390.0,
                    "net_gex": 5_000_000.0,
                    "gamma_flip": 365.0,
                },
                "overhead_neg_gex_swamp": (375.0, -84_300_000.0),
                "psq_matrix": {
                    "W": {"momentum_value": 2.0, "momentum_color": "LightBlue"},
                    "3D": {"momentum_value": 1.5, "momentum_color": "LightBlue"},
                    "D": {"momentum_value": 12.0, "momentum_color": "LightBlue"},
                    "15m": {"momentum_value": 0.4, "momentum_color": "DarkBlue"},
                },
            },
        ),
        (
            "intc_w_3d_neg_and_near_neg_put_wall",
            "INTC",
            {
                "quote": {"c": 55.60, "dp": -1.5},
                "iv_metrics": {
                    "iv_rank": 35.0,
                    "expected_move_weekly": 4.0,
                    "expected_move_lower": 56.0,
                    "expected_move_upper": 64.0,
                },
                "max_pain": {"max_pain": 65.0, "expiry": _FAR_EXPIRY},
                "gex_metrics": {
                    "put_wall": 55.0,
                    "call_wall": 70.0,
                    "previous_call_wall": 65.0,
                    "net_gex": 5_000_000.0,
                },
                "gex_profile_data": {
                    "put_wall": 55.0,
                    "call_wall": 70.0,
                    "previous_call_wall": 65.0,
                    "net_gex": 5_000_000.0,
                },
                "put_wall_gex": -12_000_000.0,
                "psq_matrix": {
                    "W": {"momentum_value": -1.5, "momentum_color": "Red"},
                    "3D": {"momentum_value": -0.4, "momentum_color": "Red"},
                    "D": {"momentum_value": 6.0, "momentum_color": "LightBlue"},
                    "15m": {"momentum_value": 0.2, "momentum_color": "LightBlue"},
                },
            },
        ),
        (
            "skhy_15m_negative",
            "SKHY",
            {
                "psq_matrix": {
                    "W": {"momentum_value": 2.0, "momentum_color": "LightBlue"},
                    "3D": {"momentum_value": 1.0, "momentum_color": "LightBlue"},
                    "D": {"momentum_value": 12.0, "momentum_color": "LightBlue"},
                    "15m": {"momentum_value": -0.3, "momentum_color": "Red"},
                },
            },
        ),
        (
            "sndk_steep_plunge_and_w_3d_negative",
            "SNDK",
            {
                "quote": {"c": 100.0, "dp": -10.73},
                "psq_matrix": {
                    "W": {"momentum_value": -2.0, "momentum_color": "Red"},
                    "3D": {"momentum_value": -1.2, "momentum_color": "Red"},
                    "D": {"momentum_value": 12.0, "momentum_color": "LightBlue"},
                    "15m": {"momentum_value": 0.5, "momentum_color": "LightBlue"},
                },
            },
        ),
    ],
)
def test_radar_calibration_suppresses_false_green_exempt_and_magnet(
    case_name: str, symbol: str, overrides: Dict[str, Any]
) -> None:
    """NET/INTC/SKHY/SNDK 結構或動能轉弱時，絕不可輸出綠色高 Skew 豁免或超跌磁吸。"""
    row = _calibration_base_row(symbol, **overrides)
    text = _render_with_regime([row], market_regime="NORMAL")
    for forbidden in (
        "🟢 高Skew豁免",
        "🟢 超跌磁吸",
        "超跌磁吸 🚀",
        "多頭磁吸引力",
        "🥇#1",
        "🥇 #1 優先追蹤",
    ):
        assert forbidden not in text, f"[{case_name}] 不應出現: {forbidden}"
    assert "磁吸" in text and "不成立" in text


def test_radar_priority_sort_demotes_skew_exempt_override_row() -> None:
    """_is_radar_row_skew_exempt 須套用結構／動能覆寫，避免劣化標的排在 #1。"""
    good_row = _calibration_base_row(
        "GOOD",
        quote={"c": 125.0, "dp": 1.0},
        max_pain={"max_pain": 120.0, "expiry": _FAR_EXPIRY},
    )
    bad_net_row = _calibration_base_row(
        "NET",
        quote={"c": 367.73, "dp": -1.0},
        max_pain={"max_pain": 365.0, "expiry": _FAR_EXPIRY},
        gex_metrics={
            "put_wall": 340.0,
            "call_wall": 410.0,
            "previous_call_wall": 390.0,
            "net_gex": 5_000_000.0,
        },
        gex_profile_data={
            "put_wall": 340.0,
            "call_wall": 410.0,
            "previous_call_wall": 390.0,
            "net_gex": 5_000_000.0,
            "gamma_flip": 370.0,
        },
    )
    text = _render_with_regime([bad_net_row, good_row], market_regime="NORMAL")
    table_lines = [line for line in text.splitlines() if line.startswith("|")]
    assert "🥇#1" in table_lines[2] and "GOOD" in table_lines[2]
    assert "🥇#1" not in table_lines[3]


def test_psq_tf_light_prioritizes_numeric_momentum_before_neutral() -> None:
    """mc=='Neutral' 且 numeric mom > 0 / < 0 時，不應被遮蔽為 ⚪。"""
    assert _psq_tf_light({"momentum_color": "Neutral", "momentum_value": 1.5}) == "🟢"
    assert _psq_tf_light({"momentum_color": "Neutral", "momentum_value": -1.5}) == "🔴"
    assert _psq_tf_light({"momentum_color": "Neutral", "momentum_value": 0.0}) == "⚪"
    assert _psq_tf_light({"momentum_color": "Neutral", "momentum_value": None}) == "⚪"
    assert _psq_tf_light({"momentum_color": "DarkBlue", "momentum_value": 1.5}) == "🟡"
    assert _psq_tf_light({"momentum_color": "Red", "momentum_value": -1.5}) == "🔴"
