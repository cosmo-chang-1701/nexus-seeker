"""/market 總經面板標示：Flip 三態、TED 改名、RRP 小基數、低波自滿（僅呈現）。"""

from datetime import datetime
from typing import Any
from unittest.mock import patch

import pytest

import market_time
import cogs.embed_builders.market_embeds as market_embeds_mod
from cogs.embed_builders.market_embeds import (
    build_market_macro_overview_embed,
    build_radar_scan_embed,
)


def _et(y: int, mo: int, d: int, h: int, mi: int) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=market_time.ny_tz)


@pytest.fixture(autouse=True)
def _pin_regular_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """預設釘在 2026-10-15（週四）11:00 ET 常規盤，讓低波自滿測試與牆鐘無關。"""
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 15, 11, 0))


def _text(embed: Any) -> str:
    parts = [str(embed.description or "")]
    for f in embed.fields:
        parts.append(str(f.name))
        parts.append(str(f.value))
    return "\n".join(parts)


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


def _render(**over: Any) -> str:
    return _text(build_market_macro_overview_embed(_macro(**over)))


def test_flip_buffer_negative_shows_negative_gamma_zone() -> None:
    text = _render(spy_spot=99.7, spy_gamma_flip=100.0)
    assert "淺負 Gamma 區 (0%~-1.0%)" in text
    assert "嚴禁 -3x" in text
    assert "BOXX" in text
    assert "PSQ/SH" in text
    assert "低於 Flip -0.30%" in text
    assert "NORMAL (網格步長正常)" not in text
    assert "(SPY Flip $100.00，緩衝 -0.30%)" in text


def test_flip_buffer_knife_edge() -> None:
    text = _render(spy_spot=100.07, spy_gamma_flip=100.0)
    assert "臨界（緩衝 +0.07%）" in text
    assert "NORMAL (網格步長正常)" not in text


def test_flip_buffer_comfortable_stays_normal() -> None:
    text = _render(spy_spot=102.0, spy_gamma_flip=100.0)
    assert "NORMAL (網格步長正常)" in text
    assert "臨界" not in text
    assert "(SPY Flip $100.00，緩衝 +2.00%)" in text


def test_flip_buffer_hidden_when_expired_or_missing() -> None:
    expired = _render(spy_spot=99.0, spy_gamma_flip=100.0, gex_is_expired=True)
    assert "SPY Flip" not in expired
    assert "負 Gamma 區" not in expired
    missing = _render(spy_spot=None, spy_gamma_flip=100.0)
    assert "SPY Flip" not in missing


def test_critical_keeps_existing_label() -> None:
    text = _render(spy_spot=99.0, spy_gamma_flip=100.0, short_gamma_critical=True)
    assert "CRITICAL (網格步長 1.5x 已生效)" in text
    assert "負 Gamma 區" not in text


def test_ted_label_moved_from_radar_to_market() -> None:
    scan = [
        {
            "symbol": "SPY",
            "quote": {"c": 500.0, "dp": 0.5},
            "iv_metrics": {"iv_rank": 20.0, "expected_move_weekly": 5.0},
            "max_pain": {"max_pain": 500.0},
        }
    ]
    with patch("database.cache.get_kv_cache") as mock_kv:
        mock_kv.side_effect = lambda k: "0.03" if k == "macro_ted_spread" else None
        embeds = build_radar_scan_embed(scan, "ALL", 12345)
    text = "\n".join(_text(e) for e in embeds)
    assert "🌍" not in text
    assert "CP−T-Bill" not in text
    assert "TED Spread (流動性指標)" not in text
    market = _render(ted_spread=0.03)
    assert "CP−T-Bill 利差 (TED 代理): \u001b[1;36m0.03\u001b[0m" in market
    assert "TED Spread (流動性指標)" not in market


def test_rrp_small_base_hides_percentage() -> None:
    text = _render(rrp=2.3, rrp_change_30d=477.0)
    assert "477" not in text
    assert "小基數不計%" in text
    assert "+1.9B" in text  # 2.3 - 2.3/5.77


def test_rrp_small_base_total_drain_omits_bracket() -> None:
    text = _render(rrp=0.3, rrp_change_30d=-100.0)
    assert "小基數" not in text


def test_rrp_large_base_keeps_percentage() -> None:
    text = _render(rrp=420.5, rrp_change_30d=5.0)
    assert "30天變動" in text and "+5.0%" in text


def test_complacency_fires_on_low_vix_high_yield() -> None:
    text = _render(vix=15.4, us10y=5.23, wti=91.0)
    assert "低波自滿（參考）：VIX 15.4 未反映" in text
    assert "10Y 5.23%" in text and "WTI $91" in text


def test_complacency_fires_on_hike_probability() -> None:
    text = _render(vix=14.0, fedwatch_details={"prob_hike": 18.8})
    assert "升息機率 19%" in text


def test_complacency_not_fired() -> None:
    assert "低波自滿" in _render(vix=18.0, us10y=5.23, wti=91.0)
    assert "低波自滿" not in _render(vix=14.0, us10y=4.2, wti=70.0)
    stale = _render(
        vix=14.0,
        fedwatch_details={"prob_hike": 30.0},
        fedwatch_is_stale=True,
    )
    assert "低波自滿" not in stale


# ───────────── 審查修正 ─────────────


def _neg(**over: Any) -> str:
    return _render(spy_spot=99.7, spy_gamma_flip=100.0, **over)


def test_negative_gamma_reason_vix_missing() -> None:
    text = _neg(vix=None)
    assert "VIX 缺值" in text
    assert "VIX/VTS 未達危機門檻" not in text


def test_negative_gamma_reason_vix_high_vts_not_inverted() -> None:
    text = _neg(vix=30.0, vts_ratio=0.95)
    assert "VTS 0.95 未倒掛" in text
    assert "VIX 30.00 ≤ 20" not in text


def test_negative_gamma_reason_vts_stale_uses_vix_25() -> None:
    text = _neg(vix=22.0, vts_ratio=None)
    assert "VTS 缺值且 VIX 22.00 ≤ 25" in text
    assert "VIX 22.00 ≤ 20" not in text


def test_negative_gamma_reason_vix_low() -> None:
    assert "VIX 18.00 ≤ 20" in _neg(vix=18.0, vts_ratio=0.9)


def test_negative_gamma_reason_vix_two_decimals() -> None:
    # 19.99 不得被 .1f 四捨五入成「20.0 ≤ 20」
    text = _neg(vix=19.99, vts_ratio=0.9)
    assert "VIX 19.99 ≤ 20" in text
    assert "VIX 20.0 ≤ 20" not in text


def test_rrp_near_total_drain_past_large_prints_percentage() -> None:
    # 0.3B 較 30 天前約 300B 下降 99.9%：過去為實質規模，百分比有意義
    text = _render(rrp=0.3, rrp_change_30d=-99.9)
    assert "-99.9%" in text and "小基數" not in text


def test_rrp_full_drain_prints_percentage_not_omitted() -> None:
    text = _render(rrp=0.3, rrp_change_30d=-100.0)
    assert "30天變動" in text and "-100.0%" in text


def test_rrp_large_past_prints_percentage() -> None:
    # 現值 5B 但 30 天前約 50B：過去為實質規模，印百分比
    text = _render(rrp=5.0, rrp_change_30d=-90.0)
    assert "-90.0%" in text and "小基數" not in text


def test_complacency_skips_fallback_fedwatch() -> None:
    assert "低波自滿" not in _render(
        vix=14.0, fedwatch_is_fallback=True, fedwatch_details={"prob_hike": 30.0}
    )
    assert "低波自滿" not in _render(
        vix=14.0, fedwatch_details={"prob_hike": 30.0, "source": "fallback"}
    )


def test_complacency_line_is_last_tree_node() -> None:
    text = _render(vix=15.4, us10y=5.23)
    assert "├─ 安全提領紅線" in text
    assert "└─ ⚠ 低波自滿" in text
    assert "└─ 安全提領紅線" not in text
    assert "└─ 安全提領紅線" in _render(vix=18.0)


def test_spy_buffer_suffix_hidden_when_ratio_out_of_range() -> None:
    # SPX 5150 / SPY 100 = 51.5：SPY 報價不可信
    text = _render(spx=5150.0, spy_spot=100.07, spy_gamma_flip=100.0)
    assert "SPY Flip" not in text
    ok = _render(spx=1001.0, spy_spot=100.07, spy_gamma_flip=100.0)
    assert "(SPY Flip $100.00，緩衝 +0.07%)" in ok


def test_border_warning_for_negative_and_knife_edge_only() -> None:
    # NexusEmbed 會把 gold 正規化為警示色 0xF39C12、green 為 0x2ECC71、red 為 0xE74C3C
    def _c(**over: Any) -> int:
        emb = build_market_macro_overview_embed(_macro(**over))
        return int(getattr(emb.color, "value"))

    assert _c(spy_spot=99.7, spy_gamma_flip=100.0) == 0xF39C12
    assert _c(spy_spot=100.07, spy_gamma_flip=100.0) == 0xF39C12
    assert _c(spy_spot=102.0, spy_gamma_flip=100.0) == 0x2ECC71
    assert (
        _c(spy_spot=99.0, spy_gamma_flip=100.0, short_gamma_critical=True) == 0xE74C3C
    )
    assert _c(spy_spot=99.0, spy_gamma_flip=100.0, gex_is_expired=True) == 0x2ECC71


def test_complacency_deferred_before_open_on_trading_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 15, 8, 30))
    text = _render(vix=15.4, us10y=5.23, wti=91.0)
    assert "⚪ 低波自滿：盤前 VIX 為前日收盤，開盤後判讀" in text
    assert "⚠ 低波自滿" not in text
    assert "└─ ⚪ 低波自滿" in text


def test_complacency_warns_after_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 15, 10, 0))
    text = _render(vix=15.4, us10y=5.23, wti=91.0)
    assert "⚠ 低波自滿（參考）" in text
    assert "⚪" not in text


def test_complacency_warns_on_weekend_morning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 17, 8, 0))
    text = _render(vix=15.4, us10y=5.23, wti=91.0)
    assert "⚠ 低波自滿（參考）" in text


def test_complacency_premarket_without_trigger_prints_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market_embeds_mod, "_now_et", lambda: _et(2026, 10, 15, 8, 30))
    assert "低波自滿" not in _render(vix=21.0, us10y=5.23, wti=91.0)


# ---- 信用利差（HY／IG OAS，僅呈現） ----

_GREEN = "\u001b[1;32m"
_YELLOW = "\u001b[1;33m"
_RED = "\u001b[1;31m"


def _spread(
    bps: int, change: int | None = 5, obs_date: str = "2026-10-14"
) -> dict[str, Any]:
    return {"bps": bps, "change_1m_bps": change, "obs_date": obs_date}


def _credit_line(text: str, label: str) -> str:
    return next(ln for ln in text.splitlines() if label in ln)


@pytest.mark.parametrize(
    "bps,color",
    [(399, _GREEN), (400, _YELLOW), (499, _YELLOW), (500, _RED)],
)
def test_credit_spread_threshold_hy(bps: int, color: str) -> None:
    text = _render(credit_spreads={"hy": _spread(bps), "ig": _spread(94)})
    assert f"{color}{bps} bps" in _credit_line(text, "HY OAS")


@pytest.mark.parametrize(
    "bps,color",
    [(149, _GREEN), (150, _YELLOW), (199, _YELLOW), (200, _RED)],
)
def test_credit_spread_threshold_ig(bps: int, color: str) -> None:
    text = _render(credit_spreads={"hy": _spread(343), "ig": _spread(bps)})
    assert f"{color}{bps} bps" in _credit_line(text, "IG OAS")


def test_credit_spread_row_format_and_stale_marker() -> None:
    fresh = _render(credit_spreads={"hy": _spread(343, 29), "ig": _spread(94, None)})
    hy = _credit_line(fresh, "HY OAS")
    assert "343 bps" in hy and "(1M +29)" in hy and "10/14" in hy
    assert "逾" not in hy
    ig = _credit_line(fresh, "IG OAS")
    assert "(1M" not in ig  # 變動為 None 時省略
    stale = _render(
        credit_spreads={"hy": _spread(343, -3, "2026-10-08"), "ig": _spread(94)}
    )
    hy_stale = _credit_line(stale, "HY OAS")
    assert "(1M -3)" in hy_stale and "[逾 7 天]" in hy_stale
    # 恰好 5 天不標示
    edge = _render(credit_spreads={"hy": _spread(343, 1, "2026-10-10"), "ig": None})
    assert "逾" not in _credit_line(edge, "HY OAS")


def test_credit_spread_missing_side_and_key() -> None:
    text = _render(credit_spreads={"hy": None, "ig": _spread(94)})
    assert "獲取數據失敗" in _credit_line(text, "HY OAS")
    assert "94 bps" in _credit_line(text, "IG OAS")
    # 完全缺 key（舊快取 payload）與型別異常皆不得崩潰
    payloads: list[Any] = [{}, None, "bad"]
    for payload in payloads:
        out = _render(credit_spreads=payload)
        assert "獲取數據失敗" in _credit_line(out, "HY OAS")
        assert "獲取數據失敗" in _credit_line(out, "IG OAS")
    no_key = _text(build_market_macro_overview_embed(_macro()))
    assert "HY OAS" in no_key and "IG OAS" in no_key
    bad_side = _render(credit_spreads={"hy": {"bps": "x"}, "ig": {}})
    assert "獲取數據失敗" in _credit_line(bad_side, "HY OAS")


def test_credit_spread_field_length_worst_case() -> None:
    embed = build_market_macro_overview_embed(
        _macro(
            credit_spreads={
                "hy": _spread(1999, -1999, "2026-09-01"),
                "ig": _spread(999, -999, "2026-09-01"),
            },
            core_is_expired=True,
            core_cache_age_seconds=99 * 86400,
            fedwatch_is_fallback=True,
            fedwatch_details={
                "meeting_date": "2026-12-09",
                "prob_maintain": 0.0,
                "prob_hike": 100.0,
                "prob_cut": 0.0,
                "prob_hike_25": 50.0,
                "prob_hike_50": 50.0,
                "ladder_saturated": True,
                "source": "fallback",
            },
            fedwatch_probability=1.0,
            rrp_change_30d=-99.9,
            sahm_rule=0.5,
            sahm_rule_date="2026-09-01",
            ted_spread=-99.99,
            ted_is_fallback=True,
        )
    )
    field = next(f for f in embed.fields if "流動性與總經" in str(f.name))
    assert len(str(field.value)) <= 1024
    assert len(embed) <= 6000


def test_credit_spread_diff_row_present() -> None:
    text = _render(
        credit_spreads={
            "hy": _spread(380, 50, "2026-10-14"),
            "ig": _spread(99, 9, "2026-10-14"),
        }
    )
    diff_line = _credit_line(text, "HY−IG 利差差值")
    assert diff_line == " ├─ HY−IG 利差差值: 281 bps (1M +41)"


def _vts_line(**over: Any) -> str:
    embed = build_market_macro_overview_embed(_macro(**over))
    return next(
        x for x in str(embed.fields[0].value).splitlines() if "VIX 期限結構 (VTS)" in x
    )


@pytest.mark.parametrize(
    "ratio,color,word",
    [
        (0.89, "32", "正價差"),
        (0.99, "32", "正價差"),
        (1.00, "33", "期限倒掛"),
        (1.09, "33", "期限倒掛"),
        (1.10, "31", "嚴重倒掛"),
        (1.25, "31", "嚴重倒掛"),
    ],
)
def test_vts_thresholds(ratio: float, color: str, word: str) -> None:
    line = _vts_line(vts_ratio=ratio)
    assert f"\u001b[1;{color}m{ratio:.2f} ({word})\u001b[0m" in line


@pytest.mark.parametrize("bad", ["__absent__", None, 0.0, -1.0, "bad", float("nan")])
def test_vts_missing_shows_failure(bad: Any) -> None:
    over: dict[str, Any] = {} if bad == "__absent__" else {"vts_ratio": bad}
    line = _vts_line(**over)
    assert "獲取數據失敗" in line
    assert "0.00" not in line
    assert "⚪" not in line


@pytest.mark.parametrize("ratio", [None, 1.25])
def test_vts_expired_hides_number(ratio: float | None) -> None:
    line = _vts_line(
        vts_is_expired=True, vts_cache_age_seconds=73 * 86400, vts_ratio=ratio
    )
    assert "⚪" in line
    assert "[73.0 天前快取・不納入判定]" in line
    assert "獲取數據失敗" not in line
    assert "1.25" not in line


def test_vts_tree_and_ansi_structure() -> None:
    value = str(
        build_market_macro_overview_embed(_macro(vts_ratio=1.05)).fields[0].value
    )
    lines = value.splitlines()
    idx = next(i for i, x in enumerate(lines) if "VIX 期限結構 (VTS)" in x)
    assert lines[idx].startswith(" ├─ ")
    assert "恐慌指數 (VIX)" in lines[idx - 1]
    assert "US10Y" in lines[idx + 1]
    assert value.count(" └─ ") == 1
    assert "GEX Flip" in lines[-2]
    assert value.startswith("```ansi\n") and value.endswith("\n```")
    assert lines[idx].count("\u001b[1;3") == lines[idx].count("\u001b[0m")


def test_vts_is_presentation_only() -> None:
    a = build_market_macro_overview_embed(
        _macro(vts_ratio=1.25, spy_spot=102.0, spy_gamma_flip=100.0)
    )
    b = build_market_macro_overview_embed(
        _macro(vts_ratio=0.85, spy_spot=102.0, spy_gamma_flip=100.0)
    )
    assert a.color == b.color
    ra = next(f for f in a.fields if f.name and "聯動風控引擎狀態" in f.name)
    rb = next(f for f in b.fields if f.name and "聯動風控引擎狀態" in f.name)
    assert str(ra.value) == str(rb.value)
    # 除 fields[0]（核心欄，合法含 VTS 列）外，其餘欄位須完全一致
    assert len(a.fields) == len(b.fields)
    for fa, fb in zip(a.fields[1:], b.fields[1:], strict=True):
        assert fa.name == fb.name
        assert fa.value == fb.value


def test_core_field_length_worst_case() -> None:
    embed = build_market_macro_overview_embed(
        _macro(
            gex_is_expired=True,
            gex_cache_age_seconds=99999 * 86400,
            gamma_flip_line=99999.99,
            vts_is_expired=True,
            vts_cache_age_seconds=99999 * 86400,
        )
    )
    assert len(str(embed.fields[0].value)) <= 1024
