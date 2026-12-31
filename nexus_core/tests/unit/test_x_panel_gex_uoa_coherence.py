"""PR-B：/x GEX／UOA／風控呈現一致性（MRVL golden）。"""

import pytest
from typing import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd

from cogs.embed_builders._embed_helpers import get_sqz_status_display
from cogs.embed_builders.portfolio_embeds import (
    _resolve_gex_expiry,
    create_tactical_symbol_embed,
)
from market_time import ny_tz
from tests.unit.test_x_panel_embed_budget import _mrvl_data


@pytest.fixture(autouse=True)
def _sell_put_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """本檔驗證禁令放行時的賣 Put 文案；禁令由 test_sell_put_guard 覆蓋。"""
    monkeypatch.setattr(
        "cogs.embed_builders.portfolio_embeds.evaluate_sell_put_block",
        lambda **_k: [],
    )


_NOW = datetime(2026, 10, 7, 21, 14, tzinfo=ny_tz)


@pytest.fixture(autouse=True)
def _post_market_phase() -> Iterator[None]:
    """交易時段固定為盤後，測試結果不隨實際時鐘改變（UOA 展開／折疊依時段）。"""
    with patch(
        "cogs.embed_builders.portfolio_embeds._session_phase", return_value="盤後"
    ):
        yield


class _FakeDT(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> "_FakeDT":
        return _NOW  # type: ignore[return-value]


def _render(data: dict[str, Any]) -> tuple[str, list[str]]:
    with patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT):
        embed = create_tactical_symbol_embed(data)
    names = [f.name or "" for f in embed.fields]
    text = "\n".join((f.name or "") + "\n" + (f.value or "") for f in embed.fields)
    return text, names


def _gex_present(names: list[str]) -> bool:
    return any("🧲 GEX 結構與體制" in n for n in names)


def test_resolve_gex_expiry_actual_beats_inferred() -> None:
    data = {"option_expiries": ["2026-10-09", "2026-10-16"]}
    gex = {"expiry": "2026-10-16", "gex_profile": {"1": 1}}
    assert _resolve_gex_expiry(gex, data, _NOW) == "2026-10-16"
    assert _resolve_gex_expiry({"gex_profile": {"1": 1}}, data, _NOW) == "2026-10-09"


def test_resolve_gex_expiry_stale_cache_not_annotated() -> None:
    data = {"option_expiries": ["2026-10-09"]}
    gex = {"expiry": "2026-10-09", "_is_stale_cache": True}
    assert _resolve_gex_expiry(gex, data, _NOW) is None


def test_resolve_gex_expiry_uses_full_expiry_list_not_max_pain_list() -> None:
    """Max Pain 計算失敗而缺席的最近一檔，仍須被推定出來。"""
    data = {
        "month_max_pains": [{"expiry": "2026-10-16"}],
        "option_expiries": ["2026-10-09", "2026-10-16"],
    }
    assert _resolve_gex_expiry({"gex_profile": {}}, data, _NOW) == "2026-10-09"


def test_resolve_gex_expiry_expiry_day_after_settle_is_unknown() -> None:
    data = {"option_expiries": ["2026-10-09", "2026-10-16"]}
    after = datetime(2026, 10, 9, 16, 30, tzinfo=ny_tz)
    assert _resolve_gex_expiry({"gex_profile": {}}, data, after) is None


def test_kelly_header_and_seller_prerequisites() -> None:
    d = _mrvl_data()
    d["iv_data"].iv_source = "LIVE_IV"  # IV 抓取失敗會停開賣 Put
    text, names = _render(d)
    assert _gex_present(names)
    # 盤後情境全局閘門阻擋：口數照給、不打綠勾
    assert "賣 Put (16Δ): ⏸ 上限 1 口（全局判定：觀察名單" in text
    # MRVL：IVR 累積中—、結算窗一律未指定到期、PutWall 270 淨 GEX 正✅、事件✅（無事件清單）
    assert "賣方前提: IVR— 結算窗—（未指定到期） 牆淨GEX✅ 局部Γ" in text


def test_seller_prerequisites_negative_wall_and_low_ivr() -> None:
    d = _mrvl_data()
    d["iv_rank"] = 5.0
    d["gex_profile_data"]["gex_profile"]["270.0"] = -50_000_000
    text, names = _render(d)
    assert _gex_present(names)
    line = next(ln for ln in text.splitlines() if "賣 Put (16Δ)" in ln)
    assert "⛔ 1 口（IVR❌｜牆淨GEX❌" in line
    assert "事件" not in line


def test_seller_prerequisites_without_gex_shows_dash() -> None:
    d = _mrvl_data()
    d["gex_profile_data"] = None
    d["iv_rank"] = 40.0
    text, _ = _render(d)
    assert "IVR✅" in text
    assert "牆淨GEX— 局部Γ—" in text


def test_uoa_spread_intent_is_tentative() -> None:
    from market_analysis.uoa_telemetry import annotate_spread_structures

    entries: list[dict[str, Any]] = [
        {
            "expiry": "2026-10-09", "type": "CALL", "strike": 280.0,
            "volume": 1000, "action": "🟢 買入開倉 (BTO - Ask)", "intent": "x",
        },
        {
            "expiry": "2026-10-09", "type": "CALL", "strike": 285.0,
            "volume": 1000, "action": "🔴 賣出開倉 (STO - Bid)", "intent": "y，z",
        },
    ]  # fmt: skip
    annotate_spread_structures(entries)
    assert (
        "疑似" in entries[1]["intent"]
        and "賣出腿（日累積配對）" in entries[1]["intent"]
    )
    assert (
        "疑似" in entries[0]["intent"]
        and "買入腿（日累積配對）" in entries[0]["intent"]
    )
    assert entries[0]["spread_role"] == "LONG_LEG"
    assert entries[1]["spread_role"] == "SHORT_LEG"


def test_tod_median_resists_outlier() -> None:
    from market_analysis.price_volume_alert import (
        compute_time_of_day_avg_volume,
        compute_time_of_day_median_volume,
    )

    idx = pd.DatetimeIndex(
        [f"2026-10-0{d} 15:45" for d in (1, 2, 5, 6)] + ["2026-10-07 15:45"]
    )
    df = pd.DataFrame({"Volume": [100, 100, 100, 1000, 500]}, index=idx)
    med, n = compute_time_of_day_median_volume(df)
    avg, _ = compute_time_of_day_avg_volume(df)
    assert (med, n) == (100.0, 4)
    assert avg == 325.0


def test_sqz_display_default_unchanged_and_decel() -> None:
    base = get_sqz_status_display(True, 3.1, "Long")
    assert base == get_sqz_status_display(True, 3.1, "Long", momentum_color=None)
    assert base == get_sqz_status_display(True, 3.1, "Long", momentum_color="LightBlue")
    assert "多頭推進" in base[0]
    t1, _ = get_sqz_status_display(True, 3.1, "Long", momentum_color="DarkBlue")
    assert "多頭減速 / 擠壓中" in t1
    t2, _ = get_sqz_status_display(False, 3.1, "Long", momentum_color="DarkBlue")
    assert "多頭減速 / 無擠壓" in t2
    t3, _ = get_sqz_status_display(False, -2.0, "Short", momentum_color="Golden")
    assert "空頭減速" in t3


def _matrix(m65: float, m15: float) -> SimpleNamespace:
    mk = lambda v: SimpleNamespace(momentum_value=v)  # noqa: E731
    return SimpleNamespace(
        result=None, matrix={"D": mk(34.4), "65m": mk(m65), "15m": mk(m15)}
    )


def _sqz_data() -> dict[str, Any]:
    d = _mrvl_data()
    d["psq_result"] = {
        "is_squeezing": False, "momentum": 35.69, "squeeze_level": "Release",
        "direction": "Long", "vix_momentum_label": "NORMAL",
        "momentum_color": "DarkBlue",
    }  # fmt: skip
    return d


def test_sqz_block_no_duplicate_mom_line_and_intraday_turn() -> None:
    d = _sqz_data()
    d["squeeze_eval"] = _matrix(-1.0, 1.0)
    text, _ = _render(d)
    assert "動能數值 (SQZ MOM)" not in text
    assert "短線轉弱：65m 轉負" in text
    assert "日內轉弱" not in text


def test_sqz_block_no_turn_when_aligned() -> None:
    d = _sqz_data()
    d["squeeze_eval"] = _matrix(1.0, 1.0)
    text, _ = _render(d)
    assert "日內轉弱" not in text


def test_skew_sign_note() -> None:
    text, _ = _render(_mrvl_data())
    assert "Skew -1.10% (40%)" in text


# --- 審查修正 B-F2 / F3 / F4 / F5 ------------------------------------------


def test_gamma_flip_noise_cross_is_not_a_breakdown() -> None:
    d = _sqz_data()
    d["squeeze_eval"] = _matrix(1.0, 1.0)
    d["price"] = 200.0
    d["quote"] = {"c": 200.0, "d": 0.0, "dp": 0.0, "pc": 200.0}
    d["gex_profile_data"]["gex_profile"] = {
        "190.0": -5e8, "195.0": -4e8, "200.0": -1e8, "205.0": 3e8, "210.0": 6e8,
    }  # fmt: skip
    d["gex_profile_data"]["spot"] = 200.0
    d["gex_profile_data"]["call_wall"] = 210.0
    d["gex_profile_data"]["put_wall"] = 190.0
    with patch(
        "cogs.embed_builders.portfolio_embeds.gamma_flip_noise_note",
        return_value="（負側量級過小，視為雜訊）",
    ):
        text, names = _render(d)
    assert _gex_present(names)
    assert "跌破 Gamma Flip" not in text


def _tod_data(**kw: Any) -> dict[str, Any]:
    d = _mrvl_data()
    d.update(
        {
            "open_15m": 280.0, "high_15m": 283.0, "low_15m": 279.0,
            "close_15m": 282.0, "volume_15m": 1_613_509,
            "volume_15m_sma20": 481_138, "rvol_15m": 3.35,
            "rvol_15m_tod": 1.41,
        }
    )  # fmt: skip
    d.update(kw)
    return d


def test_tod_stats_single_function_matches_wrappers() -> None:
    from market_analysis.price_volume_alert import (
        compute_time_of_day_avg_volume,
        compute_time_of_day_median_volume,
        compute_time_of_day_volume_stats,
    )

    idx = pd.DatetimeIndex(
        [f"2026-10-0{d} 15:45" for d in (1, 2, 5, 6)] + ["2026-10-07 15:45"]
    )
    df = pd.DataFrame({"Volume": [100, 100, 100, 1000, 500]}, index=idx)
    assert compute_time_of_day_volume_stats(df) == (325.0, 100.0, 4)
    assert compute_time_of_day_avg_volume(df) == (325.0, 4)
    assert compute_time_of_day_median_volume(df) == (100.0, 4)
    short = df.iloc[-3:]
    assert compute_time_of_day_volume_stats(short) == (None, None, 2)


def test_kelly_gravity_dash_when_circuit_breaker_triggered() -> None:
    d = _mrvl_data()
    d["circuit_breaker_triggered"] = True
    text, _ = _render(d)
    assert "結算窗—" in text


def test_kelly_ivr_unknown_negative_is_warning() -> None:
    d = _mrvl_data()
    d["iv_rank"] = -1.0
    text, _ = _render(d)
    assert "賣方前提: IVR⚠" in text


def test_kelly_ivr_uses_gate_threshold(monkeypatch: Any) -> None:
    import market_analysis.ivr_strategy_gate as gate

    d = _mrvl_data()
    d["iv_rank"] = 12.0
    assert "賣方前提: IVR✅" in _render(d)[0]
    monkeypatch.setattr(gate, "_IVR_SELLING_LOCKOUT", 15.0)
    assert "⛔ 1 口（IVR❌" in _render(d)[0]


def test_macro_status_omits_loading_note_without_str_replace() -> None:
    from cogs.embed_builders._embed_helpers import macro_iv_status_text

    full = macro_iv_status_text("STORED_IV", True)
    short = macro_iv_status_text("STORED_IV", True, omit_loading_note=True)
    assert "1.4x" in full and "1.4x" not in short
    assert macro_iv_status_text("LIVE_IV", False) == macro_iv_status_text(
        "LIVE_IV", False, omit_loading_note=True
    )


def test_next_unsettled_expiry_helper() -> None:
    from market_analysis.sentiment.max_pain import next_unsettled_expiry

    assert (
        next_unsettled_expiry(["2026-10-16", "2026-10-09", "bad"], _NOW) == "2026-10-09"
    )
    assert next_unsettled_expiry([], _NOW) is None
    assert next_unsettled_expiry(["2026-10-01"], _NOW) is None
