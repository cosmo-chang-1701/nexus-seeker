"""/x 奧卡姆版面 Golden Snapshot：NET 2026-12-02 盤前（04:39 ET）手工 fixture。

數值取自快照 `radar_terminal_NET`／`gex_metrics_NET`／`uoa_NET`／`market_cache`。
Golden 與快照無法吻合的兩處（跨式 IV/HV20 0.76x、7 日區間 ±$31.72）以「快照算出的值」
為期望，不為吻合 Golden 字面值而調整 fixture。
"""

from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.rsi_reentry import RsiReentryStatus
from market_time import ny_tz

_ANSI = re.compile(r"\u001b\[[0-9;]*m")
NOW = datetime(2026, 12, 2, 4, 39, tzinfo=ny_tz)

NET_PROFILE: dict[float, float] = {
    350.0: 1.46e8,
    345.0: 2.0e7,
    340.0: 1.29e8,
    337.5: 9.3e6,
    335.0: 9.92e7,
    332.5: 2.2e7,
    330.0: 2.4e8,
    327.5: 3.0e7,
    325.0: 5.05e7,
    322.5: 1.1e7,
    320.0: -2.5e6,
    317.5: -2.5e6,
    312.5: 8.7e6,
    310.0: -2.11e7,
    300.0: -2.7e7,
}


def _tf(mv: float, color: str, ts: str = "2026-12-01") -> SimpleNamespace:
    return SimpleNamespace(
        momentum_value=mv,
        momentum_color=color,
        squeeze_level="Release",
        green_dot=False,
        green_dot_bars_ago=None,
        turbo=False,
        preview_squeeze_level=None,
        bar_ts=ts,
    )


def _event(name: str, tte_hours: float) -> SimpleNamespace:
    return SimpleNamespace(
        event=name, time="2026-12-03T15:00:00", tte_hours=tte_hours, type="ECON"
    )


def net_data(**over: Any) -> dict[str, Any]:
    """NET 盤前 fixture（Golden）。"""
    from models.quant import IVMetrics
    from market_analysis.risk_engine import OptimizationResult

    iv = IVMetrics(
        symbol="NET",
        current_iv=1.0273774780839242,
        iv_source="STORED_IV",
        is_premarket=True,
        event_loading_applied=True,
        has_macro_event=True,
        straddle_implied_iv=0.6888744861673851,
        straddle_dte=10,
        hv_20=0.9028879509633703,
        expected_move_weekly=31.720084641303032,
        reference_spot_price=332.5,
        term_structure_ratio=1.0841995582318218,
        iv_term_structure_status="Contango",
        iv_rank=None,
        iv_history_required=60,
        iv_history_count=38,
    )
    d: dict[str, Any] = {
        "symbol": "NET",
        "price": 331.75,
        "quote": {
            "c": 332.50,
            "pc": 331.75,
            "dp": 0.226,
            "d": 0.75,
            "h": 338.07,
            "l": 323.62,
            "t": int(NOW.timestamp()) - 600,
        },
        "iv_data": iv,
        "expected_move_context": {
            "reference_price": 332.5,
            "reference_label": "現價",
        },
        "session_vwap": 333.49,
        "session_vwap_date": datetime(2026, 12, 1).date(),
        "atr_14": 21.78,
        "atr_1d": 21.78,
        "atr_15m": 2.26,
        "skew": 2.1,
        "skew_percentile": 62.07,
        "pcr": {"oi_pcr": 0.82, "volume_pcr": 1.12},
        "volume_profile": {"hvn": 293.68, "lvn": 251.9},
        "psq_result": {
            "is_squeezing": False,
            "momentum": 30.06,
            "squeeze_level": "Release",
            "direction": "Neutral",
            "vix_momentum_label": "NORMAL",
        },
        "psq_bar_is_live": False,
        "rsi_reentry": RsiReentryStatus(
            weekly_rsi=52.35,
            weekly_rsi_live=52.35,
            weekly_state="NORMAL",
            weekly_is_oversold=False,
            daily_rsi=50.0,
            daily_prev_rsi=49.0,
            daily_reentry_state="NONE",
            daily_above_sma20=True,
            daily_reentry_bars_since_oversold=None,
        ),
        "squeeze_eval": SimpleNamespace(
            matrix={
                "W": _tf(-3.2, "Red", "2026-11-28"),
                "3D": _tf(-1.1, "Red", "2026-11-30"),
                "D": _tf(30.06, "LightBlue"),
                "65m": _tf(40.01, "DarkBlue", "2026-12-01 15:00"),
                "15m": _tf(-0.71, "Red", "2026-12-01 15:45"),
                "5m": _tf(0.12, "LightBlue", "2026-12-01 15:55"),
            },
            result=SimpleNamespace(
                status="NONE",
                tier=None,
                size_pct=None,
                stop=None,
                triggers=[],
                reason="⏸️ 多頭前提不成立：W 動能轉弱（紅）",
                resistance_warning=None,
            ),
        ),
        "gex_profile_data": {
            "spot": 332.5,
            "net_gex": 1.007e9,
            "call_wall": 350.0,
            "put_wall": 310.0,
            "expiry": "2026-12-04",
            "_is_stale_cache": True,
            "_data_ts": NOW.timestamp() - 9 * 3600,
            "gex_profile": {str(k): v for k, v in NET_PROFILE.items()},
        },
        "month_max_pains": [
            {"expiry": "2026-12-04", "max_pain": 310.0},
            {"expiry": "2026-12-11", "max_pain": 295.0},
            {"expiry": "2026-12-18", "max_pain": 295.0},
            {"expiry": "2026-12-24", "max_pain": 300.0},
            {"expiry": "2026-12-31", "max_pain": 300.0},
        ],
        "max_pain": 310.0,
        "max_pain_expiry": "2026-12-04",
        "uoa": [
            {
                "expiry": "2026-12-18",
                "strike": 330.0,
                "type": "PUT",
                "volume": 572,
                "oi": 148,
                "ratio": 3.86,
                "ratio_str": "3.86x",
                "trade_type": "SWEEP",
                "trade_type_inferred": True,
                "action": "🔴 賣出開倉 (STO - Bid)",
                "trade_price": 5.0,
                "bid_price": 4.9,
                "ask_price": 5.1,
                "intent": "🛡️ 機構在 $330.00 開倉賣出 PUT，構成地板",
                "classified_spot": 333.4,
                "level_breached": False,
            }
        ],
        "kelly_sizing": OptimizationResult(
            suggested_contracts=0,
            exposure_pct=0.0,
            warnings=[],
            risk_budget_shares=120.0,
            degraded_haircut=0.5,
        ),
        "catalysts": [_event("ISM 服務業 PMI", 28.8), _event("非農就業人數", 52.8)],
        "market_regime": "NORMAL",
    }
    d.update(over)
    return d


def render(data: dict[str, Any], now: datetime = NOW, intraday: bool = False) -> Any:
    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_FakeDT":
            return now  # type: ignore[return-value]

    with (
        patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT),
        patch("market_time.is_market_open", return_value=intraday),
        patch(
            "cogs.embed_builders.portfolio_embeds.estimate_symbol_gamma_flip",
            return_value=320.0,
        ),
        patch(
            "cogs.embed_builders.portfolio_embeds.gamma_flip_materiality",
            return_value=SimpleNamespace(ratio=0.01, neg_peak=2.5e6),
        ),
        patch(
            "cogs.embed_builders.portfolio_embeds.estimate_material_gamma_flip",
            return_value=312.5,
        ),
    ):
        return create_tactical_symbol_embed(data)


def norm(text: str) -> str:
    text = _ANSI.sub("", text).replace("```ansi", "").replace("```", "")
    text = text.replace("\u200b", "")
    out = []
    for line in text.split("\n"):
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            out.append(line)
    return "\n".join(out)


def embed_text(embed: Any) -> str:
    parts = [embed.title or "", embed.description or ""]
    for f in embed.fields:
        parts.append(norm(f.name or ""))
        parts.append(norm(f.value or ""))
    return "\n".join(parts)


@pytest.fixture(autouse=True)
def _no_calendar_db() -> Iterator[None]:
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        yield


_GOLDEN_HEATMAP = [
    "├─ 🚧 350.00 | #### | +$1.5M CallWall (+5.26%，壓制天花板)",
    "├─ 340.00 | #### | +$1.3M",
    "├─ 335.00 | #### | +$992K",
    "├─ 📍 332.50 | #### | +$220K 現價",
    "├─ 🧲 330.00 | #### | +$2.4M 最大磁鐵 (-0.75%｜失效 $328.87)",
    "├─ 325.00 | #### | +$505K",
    "├─ ⚡ 320.00 | #### | -$25K Flip (-3.76%｜雜訊，濾噪 $312.50)",
    "└─ ⚠️ 310.00 | #### | -$211K PutWall 助跌 (-6.77%｜加速 $304.56)",
]
# 熱力圖長條依公式 int(|v|/max*10)：max=2.4e8
_BAR_COUNTS = [6, 5, 4, 0, 10, 2, 0, 0]

_EXPECTED_QUOTE = [
    "├─ 盤前現價: $332.50 (+0.23% vs 前收 $331.75｜前日區間 $323.62–$338.07)",
    "├─ 關鍵錨點: 前日 VWAP $333.49 (+0.30%)｜ATR₁D $21.78 (6.55%)｜ATR₁₅ₘ $2.26",
    # Golden 寫 0.75x／±$31.21，快照算得 0.76x／±$31.72（D21 已核准差異）
    "├─ 市場 IV: 73.4%（跨式 IV/HV20 = 0.76x｜不額外加載事件乘數）",
    "└─ 7日 1σ 區間: $300.78 ~ $364.22 (±$31.72，近似值，含 ISM/非農集中波動風險)",
]
_EXPECTED_MOMENTUM = [
    "├─ W │ ⚪ 解除 │ ▼ 紅 -3.20 │ 11-28",
    "├─ 3D │ ⚪ 解除 │ ▼ 紅 -1.10 │ 11-30",
    "├─ D │ ⚪ 解除 │ ▲ 淺藍 +30.06 │ 12-01",
    "├─ 65m │ ⚪ 解除 │ ▽ 深藍 +40.01 │ 15:00",
    "├─ 15m │ ⚪ 解除 │ ▼ 紅 -0.71 │ 15:45",
    "└─ 5m │ ⚪ 解除 │ ▲ 淺藍 +0.12 │ 15:55",
]
_EXPECTED_RISK = [
    "├─ 情緒結構: Skew 2.10% (62%)｜OI PCR 0.82 (偏多)｜事件警示: ISM (1.2d)、非農 (2.2d)",
    "├─ 現貨擠壓: ⚪ 無訊號（W/3D 動能轉弱）",
    "└─ 賣 Put (16Δ): ⛔ 0 口（牆淨GEX❌｜事件⚠️｜降級後額度不足）",
]


def _field(embed: Any, prefix: str) -> Any:
    return next(f for f in embed.fields if (f.name or "").startswith(prefix))


def _lines(field: Any) -> list[str]:
    return norm(field.value).split("\n")


def test_golden_title_description_footer() -> None:
    e = render(net_data())
    assert e.title == "🌌 標的分析中心: NET [盤前｜GEX 舊快照 9h]"
    assert e.description == (
        "🚦 判定: ⏸ 觀察名單（快取逾時）（阻擋：快取逾時（GEX 非最近 RTH 快照）"
        "｜W/3D 動能轉弱｜ISM 1.2d／非農 2.2d｜關鍵欄位缺失（Vol PCR））｜ℹ️ 期權快取"
    )
    assert e.footer.text == "🌌 Nexus Seeker • /settle_hedge • /event_impact"


def test_golden_field_names_and_order() -> None:
    e = render(net_data())
    assert [f.name for f in e.fields if f.name != "\u200b"] == [
        "💹 報價與波動 (Quote & Vol)",
        "🧲 GEX 結構與體制 (Net +$10.1M｜🟢 LONG_GAMMA)",
        "🌊 多時間框架動能 (週線 RSI 52.35｜⚠️ 短線轉弱：65m 減速、15m 轉負)",
        "🛡️ 執行與風控 (Action & Risk)",
        "ℹ️ 盤前／無效欄位已折疊",
    ]


def test_golden_quote_field() -> None:
    e = render(net_data())
    assert _lines(_field(e, "💹")) == _EXPECTED_QUOTE


def test_golden_gex_field() -> None:
    e = render(net_data())
    lines = _lines(_field(e, "🧲"))
    assert len(lines) == 9
    for got, want, bars in zip(lines[:8], _GOLDEN_HEATMAP, _BAR_COUNTS):
        m = re.search(r"[█░]{10}", got)
        assert m, got
        assert got.count("█") == bars, got
        assert got.replace(m.group(), "####") == want
    assert lines[8] == (
        "📌 體制結論: 釘住 $330.00 區間震盪為主，上檔 $350.00 壓制突破；"
        "週五痛點 $310.00 (-6.77%)／月線 OpEx 12-18 $295.00 (-11.28%)。"
    )


def test_golden_momentum_field() -> None:
    e = render(net_data())
    assert _lines(_field(e, "🌊")) == _EXPECTED_MOMENTUM


def test_golden_risk_field() -> None:
    e = render(net_data())
    assert _lines(_field(e, "🛡️")) == _EXPECTED_RISK


def test_golden_fold_field() -> None:
    e = render(net_data())
    f = _field(e, "ℹ️")
    assert f.name == "ℹ️ 盤前／無效欄位已折疊"
    assert norm(f.value) == (
        "15m 量比、IVR (38/60)、期限結構、Vol PCR、UOA、DDP估值、HVN/LVN (>15%遠)"
    )
    # 盤前 UOA 折疊、不展開
    assert not any("🐋" in (x.name or "") for x in e.fields)


def test_golden_no_silent_field_drop_and_budget() -> None:
    e = render(net_data())
    assert len(e.to_dict()["fields"]) == len(e.fields)
    total = len(e.title or "") + len(e.description or "") + len(e.footer.text or "")
    total += sum(len(f.name or "") + len(f.value or "") for f in e.fields)
    assert total <= 4000, total
