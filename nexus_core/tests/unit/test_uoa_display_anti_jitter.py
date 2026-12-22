"""UOA 盤中防抖動呈現測試：/x、雷達、Sentiment Scan 的高雜訊標記與僅供參考揭露。"""

from datetime import date, timedelta
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from cogs.embed_builders._embed_helpers import (
    UOA_HEURISTIC_DISCLOSURE,
    UOA_INTRADAY_REF_NOTE,
    UOA_OI_PREV_DAY_NOTE,
)
from cogs.embed_builders.market_embeds import build_radar_scan_embed
from cogs.embed_builders.portfolio_embeds import (
    _format_uoa_field as _x_format_uoa_field,
    create_tactical_symbol_embed,
)
from cogs.embed_builders.scan_embeds.sentiment_scan import (
    _format_uoa_field as _scan_format_uoa_field,
    create_sentiment_scan_embed,
)
from market_analysis.uoa_telemetry import (
    UOA_DIRECTION_FLIP_TAG,
    UOA_INTRADAY_REF_HINT,
)


def _x_base(**extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "symbol": "SPCX",
        "price": 154.0,
        "atr_1d": 2.5,
        "atr_15m": 0.5,
        "gex_profile_data": {
            "spot": 154.0,
            "put_wall": 150.0,
            "call_wall": 160.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {
                "150.0": 2_000_000.0,
                "154.0": 1_000_000.0,
                "160.0": 3_000_000.0,
            },
        },
    }
    d.update(extra)
    return d


def _radar_row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "symbol": "TEST",
        "quote": {"c": 100.0, "dp": 0.5, "pc": 99.5},
        "iv_metrics": {
            "iv_rank": 40.0,
            "expected_move_weekly": 5.0,
            "term_structure_ratio": 1.0,
        },
        "max_pain": {"max_pain": 100.0},
        "gex_metrics": {
            "put_wall": 80.0,
            "call_wall": 120.0,
            "net_gex": 5_000_000.0,
        },
        "psq_result": {"momentum": 10.0, "direction": "Long", "is_squeezing": False},
        "psq_matrix": {
            "D": {"momentum_value": 10.0, "momentum_color": "LightBlue"},
            "15m": {"momentum_value": 1.0, "momentum_color": "LightBlue"},
        },
        "uoa": [],
        "skew": 0.0,
        "skew_percentile": 50.0,
        "radar_cache": {},
    }
    base.update(overrides)
    return base


def _build_radar(rows: list[dict[str, Any]]) -> tuple[str, str, str]:
    with patch(
        "market_analysis.insights_engine.InsightsEngine.generate_cro_insight",
        return_value=(None, None, None),
    ):
        embeds = build_radar_scan_embed(rows, "WATCHLIST", 12345)
    assert len(embeds) == 1
    table = "\n".join(
        str(f.value) for f in embeds[0].fields if "核心 AI" in (f.name or "")
    )
    legend = "\n".join(
        str(f.value) for f in embeds[0].fields if "雷達圖例" in (f.name or "")
    )
    description = str(embeds[0].description or "")
    return table, legend, description


@pytest.fixture()
def _post_market_phase() -> Iterator[None]:
    with patch(
        "cogs.embed_builders.portfolio_embeds._session_phase", return_value="盤後"
    ):
        yield


def test_embed_helper_constants_preserve_disclosures_and_add_intraday_hint() -> None:
    assert "啟發式" in UOA_HEURISTIC_DISCLOSURE
    assert "前一交易日" in UOA_OI_PREV_DAY_NOTE
    assert UOA_INTRADAY_REF_HINT == "盤中方向僅供參考｜待隔日 OI 確認"
    assert UOA_INTRADAY_REF_HINT in UOA_INTRADAY_REF_NOTE


def test_x_panel_uoa_table_tags_flipped_without_duplication_and_shows_hint(
    _post_market_phase: None,
) -> None:
    uoa = [
        {
            "expiry": "2099-01-15",
            "strike": 160.0,
            "type": "CALL",
            "volume": 3000,
            "oi": 500,
            "ratio": 6.0,
            "ratio_str": "6.00x",
            "trade_type": "SWEEP",
            "action": "🟢 買入開倉 (BTO - Ask)",
            "intent": "🔥 看漲買盤",
            "direction_flipped": True,
            "symbol": "SPCX",
        },
        {
            "expiry": "2099-01-15",
            "strike": 165.0,
            "type": "CALL",
            "volume": 2500,
            "oi": 500,
            "ratio": 5.0,
            "ratio_str": "5.00x",
            "trade_type": "SWEEP",
            "action": "🟢 買入開倉 (BTO - Ask)",
            "intent": f"🔥 看漲買盤｜⚠️ {UOA_DIRECTION_FLIP_TAG}",
            "direction_flipped": True,
            "symbol": "SPCX",
        },
    ]
    embed = create_tactical_symbol_embed(_x_base(uoa=uoa))
    uoa_field = next(f for f in embed.fields if "異常活動" in (f.name or ""))
    val = str(uoa_field.value)
    assert "到期日" in val
    assert UOA_INTRADAY_REF_HINT in val
    data_rows = [line for line in val.splitlines() if "2099-01-15" in line]
    assert len(data_rows) == 2
    for row in data_rows:
        assert row.count(UOA_DIRECTION_FLIP_TAG) == 1

    # 舊版快取項目（無 action/intent 欄位）亦應加上翻轉標記
    legacy_table = _x_format_uoa_field(
        [
            {
                "expiry": "2099-01-15",
                "strike": 150.0,
                "type": "PUT",
                "volume": 1200,
                "oi": 300,
                "ratio": 4.0,
                "trade_type": "SWEEP",
                "direction_flipped": True,
                "symbol": "SPCX",
            }
        ]
    )
    assert UOA_DIRECTION_FLIP_TAG in legacy_table


def test_sentiment_scan_uoa_shows_flip_tag_and_preserves_notes() -> None:
    uoa = [
        {
            "expiry": "2099-01-15",
            "strike": 100.0,
            "type": "CALL",
            "volume": 4000,
            "oi": 500,
            "ratio": 8.0,
            "ratio_str": "8.00x",
            "action": "🟢 買入開倉 (BTO - Ask)",
            "intent": "🔥 主動買入",
            "direction_flipped": True,
            "symbol": "AAA",
        },
        {
            "expiry": "2099-01-15",
            "strike": 95.0,
            "type": "PUT",
            "volume": 2000,
            "oi": 400,
            "ratio": 5.0,
            "trade_type": "BLOCK",
            "direction_flipped": True,
            "symbol": "AAA",
        },
        {
            "expiry": "2099-01-15",
            "strike": 90.0,
            "type": "PUT",
            "volume": 1500,
            "oi": 300,
            "ratio": 5.0,
            "action": "🟢 買入開倉 (BTO - Ask)",
            "intent": f"🔥 主動買入｜⚠️ {UOA_DIRECTION_FLIP_TAG}",
            "direction_flipped": True,
            "symbol": "AAA",
        },
    ]
    embed = create_sentiment_scan_embed("AAA", {"skew": 1.0}, {}, uoa, {})
    full_text = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    assert UOA_HEURISTIC_DISCLOSURE in full_text
    assert UOA_OI_PREV_DAY_NOTE in full_text
    assert UOA_INTRADAY_REF_HINT in full_text

    table_str = _scan_format_uoa_field(uoa)
    data_rows = [line for line in table_str.splitlines() if "2099-01-15" in line]
    assert len(data_rows) == 3
    for row in data_rows:
        assert row.count(UOA_DIRECTION_FLIP_TAG) == 1


def test_radar_top_uoa_and_legend_display_anti_jitter_hints() -> None:
    exp = (date.today() + timedelta(days=14)).isoformat()
    row = _radar_row(
        uoa=[
            {
                "expiry": exp,
                "strike": 110.0,
                "type": "CALL",
                "volume": 5000,
                "oi": 500,
                "action": "🟢 買入開倉 (BTO - Ask)",
                "direction_flipped": True,
            }
        ]
    )
    table, legend, description = _build_radar([row])
    assert UOA_DIRECTION_FLIP_TAG in table
    assert f"ℹ️ UOA：{UOA_INTRADAY_REF_HINT}" in description
    assert len(legend) <= 310

    _, empty_legend, empty_description = _build_radar([_radar_row(uoa=[])])
    assert UOA_INTRADAY_REF_HINT not in empty_description
    assert len(empty_legend) <= 310


def test_radar_ignores_flipped_uoa_for_escort_support_and_sto_cell() -> None:
    exp = (date.today() + timedelta(days=14)).isoformat()
    # spot=95 < put_wall=100、負淨 GEX 且無下方正 Gamma 支撐、spot >= anti_washout_stop
    # 若為有效 DTE>=7 STO PUT，應觸發「🟡 護航網支撐，現貨續抱」並在 STO 欄顯示 P$95.0
    # 但若該筆已標記 direction_flipped=True，必須排除，不得升級建議或汙染 STO 欄
    base_kwargs: dict[str, Any] = {
        "quote": {"c": 95.0, "dp": -1.0, "pc": 96.0},
        "atr_15m": 20.0,  # anti_washout_stop = 100 - 0.5*20 = 90 <= spot(95)
        "gex_metrics": {
            "put_wall": 100.0,
            "call_wall": 120.0,
            "net_gex": -2_000_000.0,
        },
        "gex_profile_data": {
            "spot": 95.0,
            "put_wall": 100.0,
            "call_wall": 120.0,
            "net_gex": -2_000_000.0,
            "gex_profile": {"90.0": -500_000.0, "100.0": -1_000_000.0},
        },
    }
    flipped_sto_put = {
        "expiry": exp,
        "strike": 95.0,
        "type": "PUT",
        "volume": 3000,
        "oi": 500,
        "action": "🔴 賣出開倉 (STO - Bid)",
        "direction_flipped": True,
    }
    flipped_bto_call = {
        "expiry": exp,
        "strike": 105.0,
        "type": "CALL",
        "volume": 4000,
        "oi": 500,
        "action": "🟢 買入開倉 (BTO - Ask)",
        "direction_flipped": True,
    }

    table_flipped, _, _ = _build_radar(
        [_radar_row(**base_kwargs, uoa=[flipped_sto_put, flipped_bto_call])]
    )
    assert "護航網支撐" not in table_flipped
    assert "P$95.0" not in table_flipped

    valid_sto_put = {**flipped_sto_put, "direction_flipped": False}
    table_valid, _, _ = _build_radar([_radar_row(**base_kwargs, uoa=[valid_sto_put])])
    assert "護航網支撐" in table_valid
    assert "P$95.0" in table_valid
