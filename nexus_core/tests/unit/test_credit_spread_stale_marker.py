"""/market「流動性與總經指標」信用利差逾 7 天滯後警示與防誤讀為綠燈正常之單元測試。"""

from datetime import datetime
from typing import Any

import pytest

import market_time
import cogs.embed_builders.market_embeds as market_embeds_mod
from cogs.embed_builders.market_embeds import (
    _CREDIT_SPREAD_SEVERE_STALE_DAYS,
    _CREDIT_SPREAD_STALE_DAYS,
    _credit_spread_age_days,
    build_market_macro_overview_embed,
)

_GREEN = "\u001b[1;32m"
_YELLOW = "\u001b[1;33m"
_RED = "\u001b[1;31m"
_RESET = "\u001b[0m"


def _et(y: int, mo: int, d: int, h: int, mi: int) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=market_time.ny_tz)


@pytest.fixture(autouse=True)
def _pin_et_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定 ET 基準日為 2026-10-15，使日曆天數計算完全可重現。"""
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 15, 11, 0))


def _spread(bps: Any, change: Any = 5, obs_date: Any = "2026-10-14") -> dict[str, Any]:
    return {"bps": bps, "change_1m_bps": change, "obs_date": obs_date}


def _macro(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "spx": 1000.0,
        "vix": 18.0,
        "us10y": 4.25,
        "gamma_flip_line": 5180.0,
        "spy_spot": 100.0,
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


def _macro_field(**over: Any) -> str:
    embed = build_market_macro_overview_embed(_macro(**over))
    return str(
        next(f for f in embed.fields if "流動性與總經" in str(f.name)).value or ""
    )


def _line(panel: str, label: str) -> str:
    return next(ln for ln in panel.splitlines() if label in ln)


def test_stale_constants_preserved() -> None:
    assert _CREDIT_SPREAD_STALE_DAYS == 5
    assert _CREDIT_SPREAD_SEVERE_STALE_DAYS == 7


@pytest.mark.parametrize(
    "hy_bps,hy_color,ig_bps,ig_color",
    [
        (343, _GREEN, 94, _GREEN),
        (420, _YELLOW, 165, _YELLOW),
        (550, _RED, 230, _RED),
    ],
)
def test_age_within_5_days_keeps_tier_color_without_stale_marker(
    hy_bps: int, hy_color: str, ig_bps: int, ig_color: str
) -> None:
    # 2026-10-10 距 2026-10-15 為 5 天（<= 5）
    panel = _macro_field(
        credit_spreads={
            "hy": _spread(hy_bps, 12, "2026-10-10"),
            "ig": _spread(ig_bps, -4, "2026-10-10"),
        }
    )
    hy_line = _line(panel, "HY OAS")
    ig_line = _line(panel, "IG OAS")
    assert f"{hy_color}{hy_bps} bps{_RESET}" in hy_line
    assert f"{ig_color}{ig_bps} bps{_RESET}" in ig_line
    assert "逾" not in hy_line and "數據滯後" not in hy_line
    assert "逾" not in ig_line and "數據滯後" not in ig_line
    assert "待人工複核" not in panel


def test_age_exactly_7_days_keeps_legacy_marker_and_green_tier() -> None:
    # 2026-10-08 距 2026-10-15 為 7 天（5 < age <= 7）
    panel = _macro_field(
        credit_spreads={
            "hy": _spread(343, -3, "2026-10-08"),
            "ig": _spread(94, 2, "2026-10-08"),
        }
    )
    hy_line = _line(panel, "HY OAS")
    ig_line = _line(panel, "IG OAS")
    assert f"{_GREEN}343 bps{_RESET}" in hy_line
    assert f"{_GREEN}94 bps{_RESET}" in ig_line
    assert f"{_YELLOW}[逾 7 天]{_RESET}" in hy_line
    assert f"{_YELLOW}[逾 7 天]{_RESET}" in ig_line
    assert "數據滯後" not in panel
    assert "待人工複核" not in panel


def test_age_8_days_normal_tier_blocks_green_and_forces_yellow() -> None:
    # 2026-10-07 距 2026-10-15 為 8 天（> 7）
    panel = _macro_field(
        credit_spreads={
            "hy": _spread(343, 29, "2026-10-07"),
            "ig": _spread(94, -5, "2026-10-07"),
        }
    )
    hy_line = _line(panel, "HY OAS")
    ig_line = _line(panel, "IG OAS")

    assert _GREEN not in hy_line
    assert _GREEN not in ig_line
    assert f"{_YELLOW}343 bps{_RESET} (1M +29) 10/07" in hy_line
    assert f"{_YELLOW}94 bps{_RESET} (1M -5) 10/07" in ig_line
    assert f" {_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in hy_line
    assert f" {_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in ig_line
    assert (
        f" {_YELLOW}⚠️ 信用利差（HY/IG OAS）數據滯後逾 7 天｜待人工複核{_RESET}"
        in panel.splitlines()
    )


def test_age_8_days_preserves_warning_yellow_and_red_tiers() -> None:
    warn_panel = _macro_field(
        credit_spreads={
            "hy": _spread(420, 15, "2026-10-07"),
            "ig": _spread(165, 8, "2026-10-07"),
        }
    )
    warn_hy = _line(warn_panel, "HY OAS")
    warn_ig = _line(warn_panel, "IG OAS")
    assert f"{_YELLOW}420 bps{_RESET} (1M +15) 10/07" in warn_hy
    assert f"{_YELLOW}165 bps{_RESET} (1M +8) 10/07" in warn_ig
    assert f"{_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in warn_hy
    assert f"{_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in warn_ig

    red_panel = _macro_field(
        credit_spreads={
            "hy": _spread(550, 40, "2026-10-07"),
            "ig": _spread(230, 22, "2026-10-07"),
        }
    )
    red_hy = _line(red_panel, "HY OAS")
    red_ig = _line(red_panel, "IG OAS")
    assert f"{_RED}550 bps{_RESET} (1M +40) 10/07" in red_hy
    assert f"{_RED}230 bps{_RESET} (1M +22) 10/07" in red_ig
    assert f"{_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in red_hy
    assert f"{_YELLOW}[數據滯後 8 天｜待人工複核]{_RESET}" in red_ig


def test_single_side_severe_stale_flags_only_stale_side_and_summary() -> None:
    # 2026-10-05 距 2026-10-15 為 10 天
    ig_stale_panel = _macro_field(
        credit_spreads={
            "hy": _spread(343, 10, "2026-10-14"),
            "ig": _spread(94, None, "2026-10-05"),
        }
    )
    hy_fresh_line = _line(ig_stale_panel, "HY OAS")
    ig_stale_line = _line(ig_stale_panel, "IG OAS")
    assert f"{_GREEN}343 bps{_RESET}" in hy_fresh_line
    assert "數據滯後" not in hy_fresh_line and "逾" not in hy_fresh_line
    assert _GREEN not in ig_stale_line
    assert f"{_YELLOW}94 bps{_RESET} 10/05" in ig_stale_line
    assert f"{_YELLOW}[數據滯後 10 天｜待人工複核]{_RESET}" in ig_stale_line
    assert (
        f" {_YELLOW}⚠️ 信用利差（IG OAS）數據滯後逾 7 天｜待人工複核{_RESET}"
        in ig_stale_panel.splitlines()
    )

    hy_stale_panel = _macro_field(
        credit_spreads={
            "hy": _spread(343, -12, "2026-10-05"),
            "ig": _spread(94, 1, "2026-10-14"),
        }
    )
    assert f"{_YELLOW}[數據滯後 10 天｜待人工複核]{_RESET}" in _line(
        hy_stale_panel, "HY OAS"
    )
    assert f"{_GREEN}94 bps{_RESET}" in _line(hy_stale_panel, "IG OAS")
    assert (
        f" {_YELLOW}⚠️ 信用利差（HY OAS）數據滯後逾 7 天｜待人工複核{_RESET}"
        in hy_stale_panel.splitlines()
    )


def test_tree_row_adjacency_preserved_with_summary_warning() -> None:
    panel = _macro_field(
        credit_spreads={
            "hy": _spread(343, 10, "2026-10-05"),
            "ig": _spread(94, 2, "2026-10-05"),
        }
    )
    lines = panel.splitlines()
    ig_idx = next(i for i, ln in enumerate(lines) if "IG OAS" in ln)
    assert "HY−IG 利差差值" in lines[ig_idx + 1]
    assert "CP−T-Bill" in lines[ig_idx + 2]
    uer_idx = next(i for i, ln in enumerate(lines) if "美國失業率" in ln)
    warn_idx = next(i for i, ln in enumerate(lines) if "數據滯後逾 7 天" in ln)
    assert warn_idx > uer_idx


def test_age_helper_handles_malformed_inputs_without_false_summary_warning() -> None:
    today = _et(2026, 10, 15, 11, 0).date()
    assert _credit_spread_age_days(None, today) is None
    assert _credit_spread_age_days({}, today) is None
    assert (
        _credit_spread_age_days({"bps": "bad", "obs_date": "2026-10-01"}, today) is None
    )
    assert _credit_spread_age_days({"bps": 343, "obs_date": "bad"}, today) is None
    assert _credit_spread_age_days(_spread(343, 5, "2026-10-07"), today) == 8

    panel = _macro_field(
        credit_spreads={
            "hy": {"bps": "bad", "obs_date": "2020-01-01"},
            "ig": None,
        }
    )
    assert "獲取數據失敗" in _line(panel, "HY OAS")
    assert "獲取數據失敗" in _line(panel, "IG OAS")
    assert "數據滯後逾 7 天" not in panel


def test_credit_spread_field_length_worst_case_with_severe_stale() -> None:
    embed = build_market_macro_overview_embed(
        _macro(
            wti=199.99,
            rrp=2500.0,
            rrp_change_30d=12345.6,
            fed_balance=99.99,
            fear_greed=100.0,
            uer=14.7,
            sahm_rule=-10.55,
            sahm_rule_date="2026-09-01",
            credit_spreads={
                "hy": _spread(3998, -1999, "2020-01-01"),
                "ig": _spread(1999, 1999, "2020-01-01"),
            },
            core_is_expired=True,
            core_cache_age_seconds=999 * 86400.0,
            fedwatch_is_fallback=True,
            fedwatch_details={
                "meeting_date": "2026-12-09",
                "prob_maintain": 100.0,
                "prob_hike": 100.0,
                "prob_cut": 100.0,
                "prob_hike_25": 100.0,
                "prob_hike_50": 100.0,
                "ladder_saturated": True,
                "source": "CBOT ZQ",
            },
            fedwatch_probability=1.0,
            cpi_actual=-10.1,
            cpi_expected=10.1,
            cpi_is_fallback=True,
            ted_spread=99.99,
            ted_is_fallback=True,
        )
    )
    field = next(f for f in embed.fields if "流動性與總經" in str(f.name))
    value = str(field.value or "")
    assert len(value) <= 1024
    assert len(embed) <= 6000
    assert "數據滯後" in value and "HY/IG OAS" in value
    assert value.endswith("可能有落差。\n```")
