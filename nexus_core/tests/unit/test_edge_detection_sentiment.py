"""Unit tests for Edge Detection & Polymarket Sentiment using NVDA and TSLA.

Covers:
1. StockAliasMatrix alias resolution & keyword matching for NVDA & TSLA.
2. Edge Detection divergence decision tree (Structural Divergence, IV Suppression, Price+Skew Warning).
3. ANSI Radar Embed card rendering and dynamic market intention formatting.
4. Polymarket volume-weighted bullish probability (VWBP).
"""

from __future__ import annotations

from typing import Any, Dict, List
import pytest

from market_analysis.stock_alias_matrix import StockAliasMatrix
from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed


# =====================================================================
# 1. NVDA & TSLA Alias Matrix & Keyword Matching Tests
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "symbol, expected_aliases",
    [
        (
            "NVDA",
            ["nvda", "nvidia", "jensen huang", "blackwell"],
        ),
        (
            "TSLA",
            ["tsla", "tesla", "elon musk", "robotaxi"],
        ),
    ],
)
async def test_alias_resolution(symbol: str, expected_aliases: List[str]) -> None:
    """驗證別名解析。"""
    aliases: List[str] = await StockAliasMatrix.get_aliases_for_symbol(symbol)
    for expected_alias in expected_aliases:
        assert expected_alias in aliases


def test_alias_keyword_matching_nvda_and_tsla() -> None:
    """驗證嚴格詞界與別名在市場標題中的匹配精準度。"""
    nvda_aliases: List[str] = ["nvda", "nvidia", "jensen huang"]
    tsla_aliases: List[str] = ["tsla", "tesla", "elon musk", "robotaxi"]

    # NVDA matching
    assert StockAliasMatrix.is_text_matching_symbol(
        "Will NVDA exceed $140 by Friday?", "NVDA", nvda_aliases
    )
    assert StockAliasMatrix.is_text_matching_symbol(
        "Jensen Huang keynote highlights accelerating AI demand",
        "NVDA",
        nvda_aliases,
    )
    assert not StockAliasMatrix.is_text_matching_symbol(
        "AMD and INTC earnings discussion", "NVDA", nvda_aliases
    )

    # TSLA matching
    assert StockAliasMatrix.is_text_matching_symbol(
        "TSLA put volume surges ahead of deliveries", "TSLA", tsla_aliases
    )
    assert StockAliasMatrix.is_text_matching_symbol(
        "Elon Musk announces robotaxi event date", "TSLA", tsla_aliases
    )
    assert not StockAliasMatrix.is_text_matching_symbol(
        "Rivian and Lucid deliveries update", "TSLA", tsla_aliases
    )


# =====================================================================
# 2. Edge Detection & Divergence Decision Matrix Tests
# =====================================================================


def test_nvda_structural_warning_price_up_and_extreme_skew() -> None:
    """情境 1 (NVDA): 現價上漲 (dp > 0) 且 Skew > 90%
    預期觸發: '⚠️ 警告：結構性情緒背離'，建議 '留意結構性背離：建議降槓桿、以保護性結構防禦'
    """
    mock_data: Dict[str, Any] = {
        "symbol": "NVDA",
        "price": 128.00,
        "quote": {
            "c": 128.00,
            "dp": 1.8,
            "d": 2.3,
            "o": 126.0,
            "h": 129.0,
            "l": 125.5,
            "pc": 125.7,
        },
        "skew": 9.2,
        "skew_percentile": 93.0,
        "polymarket_odds": "72% 看多",
        "pcr": {"volume_pcr": 0.75},
        "iv_data": {
            "iv_rank": 60.0,
            "current_iv": 0.52,
            "iv_percentile": 65.0,
            "iv_status": "Normal",
        },
    }

    embed = create_tactical_symbol_embed(mock_data)
    text = "\n".join(f"{x.name}\n{x.value}" for x in embed.fields)
    assert "⚠️ 結構背離" in text


def test_nvda_structural_divergence_skew_vs_volume_pcr() -> None:
    """情境 2 (NVDA): 結構性背離 (P1 優先級)
    Skew Percentile > 85% 且 Volume PCR < 0.4 (買 Call 動能強，但機構重金買 Put 避險)
    預期觸發: '⚠️ 警告：結構性情緒背離'，建議 '高度背離：避免追價買權；僅允許小倉位收租並搭配保護'
    """
    mock_data: Dict[str, Any] = {
        "symbol": "NVDA",
        "price": 130.00,
        "quote": {
            "c": 130.00,
            "dp": -0.2,
            "d": -0.3,
            "o": 130.5,
            "h": 131.0,
            "l": 129.5,
            "pc": 130.3,
        },
        "skew": 9.0,
        "skew_percentile": 88.0,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": 0.25},
        "iv_data": {
            "iv_rank": 50.0,
            "current_iv": 0.50,
            "iv_percentile": 55.0,
            "iv_status": "Normal",
        },
    }

    embed = create_tactical_symbol_embed(mock_data)
    text = "\n".join(f"{x.name}\n{x.value}" for x in embed.fields)
    assert "⚠️ 結構背離" in text


def test_tsla_structural_divergence_low_skew_high_pcr() -> None:
    """情境 3 (TSLA): 結構性背離 (P1 優先級)
    Skew Percentile < 15% 且 Volume PCR > 1.5 (市場期權定價極度輕視下行，但成交量出現大量 Put 殺盤)
    預期觸發: '⚠️ 警告：結構性情緒背離'
    """
    mock_data: Dict[str, Any] = {
        "symbol": "TSLA",
        "price": 195.00,
        "quote": {
            "c": 195.00,
            "dp": -1.5,
            "d": -3.0,
            "o": 198.0,
            "h": 199.0,
            "l": 194.0,
            "pc": 198.0,
        },
        "skew": 0.8,
        "skew_percentile": 10.0,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": 1.85},
        "iv_data": {
            "iv_rank": 40.0,
            "current_iv": 0.48,
            "iv_percentile": 42.0,
            "iv_status": "Normal",
        },
    }

    embed = create_tactical_symbol_embed(mock_data)
    text = "\n".join(f"{x.name}\n{x.value}" for x in embed.fields)
    assert "⚠️ 結構背離" in text


def test_nvda_normal_synchronized_market_state() -> None:
    """情境 5 (NVDA): 正常市場狀態
    無結構性背離，Skew 正常 (55%)
    預期觸發: '同步'，建議 '保持觀察'
    """
    mock_data: Dict[str, Any] = {
        "symbol": "NVDA",
        "price": 128.00,
        "quote": {
            "c": 128.00,
            "dp": 0.5,
            "d": 0.6,
            "o": 127.5,
            "h": 129.0,
            "l": 127.0,
            "pc": 127.4,
        },
        "skew": 4.5,
        "skew_percentile": 55.0,
        "polymarket_odds": "52% 看多",
        "pcr": {"volume_pcr": 0.85},
        "iv_data": {
            "iv_rank": 45.0,
            "current_iv": 0.48,
            "iv_percentile": 50.0,
            "iv_status": "Normal",
        },
    }

    embed = create_tactical_symbol_embed(mock_data)
    text = "\n".join(f"{x.name}\n{x.value}" for x in embed.fields)
    assert "結構背離" not in text
    assert "(55%)" in text


def test_polymarket_na_hides_market_intention() -> None:
    """情境 6: 當 Polymarket 為 N/A 時，自動隱藏意圖映射區塊，避免雜訊。"""
    mock_data: Dict[str, Any] = {
        "symbol": "NVDA",
        "price": 120.00,
        "quote": {
            "c": 120.00,
            "dp": 0.0,
            "d": 0.0,
            "o": 120.0,
            "h": 121.0,
            "l": 119.0,
            "pc": 120.0,
        },
        "skew": 4.0,
        "skew_percentile": 50.0,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": 0.8},
        "iv_data": {
            "iv_rank": 40.0,
            "current_iv": 0.45,
            "iv_percentile": 42.0,
            "iv_status": "Normal",
        },
    }

    embed = create_tactical_symbol_embed(mock_data)
    text = "\n".join(f"{x.name}\n{x.value}" for x in embed.fields)
    assert "巨鯨意圖映射" not in text
    assert "Polymarket:" not in text
    assert "結構背離" not in text


def test_media_sentiment_tab_renders_hyperlinks() -> None:
    """驗證『輿情社群』頁籤完整渲染共振雷達、Polymarket 預測事件與結構化新聞超連結。"""
    from cogs.embed_builders import create_media_sentiment_embed

    news_items = [
        {
            "source": "Bloomberg",
            "headline": "NVIDIA AI revenue soars according to quarterly reports",
            "url": "https://finance.yahoo.com/news/nvidia-ai-revenue",
            "time_tag": "25分鐘前",
        }
    ]
    poly_odds = "[Will Nvidia hit $150 in September?](https://polymarket.com/event/nvda-150) (Yes: 68.0%)"

    embed = create_media_sentiment_embed(
        "NVDA",
        news_items=news_items,
        polymarket_odds=poly_odds,
        polymarket_summary="🟢 68.0% 巨鯨看多 (1檔加權 · 池量 $1.20M)",
        skew_val=7.82,
        skew_percentile=28.5,
        pcr_val=0.65,
    )
    fields = {f.name: str(f.value) for f in embed.fields}

    # 1. 驗證頂部 ANSI 輿情與期權共振雷達
    assert "📊 輿情與期權共振雷達" in fields
    radar_text = fields["📊 輿情與期權共振雷達"]
    assert "巨鯨定價 (Polymarket)" in radar_text
    assert "期權微觀結構 (Greeks & Skew)" in radar_text
    assert "Skew 值: " in radar_text
    assert "輿情籌碼共振 (Resonance Check)" in radar_text
    assert "巨鯨看多且期權微結構健康" in radar_text

    # 2. 驗證 Polymarket 預測事件超連結
    assert "🐋 Polymarket 預測事件" in fields
    poly_text = fields["🐋 Polymarket 預測事件"]
    assert (
        "[Will Nvidia hit $150 in September?](https://polymarket.com/event/nvda-150)"
        in poly_text
    )
    assert "(Yes: 68.0%)" in poly_text

    # 3. 驗證新聞結構化超連結與來源時間戳
    assert "📰 即時市場新聞與權威報導" in fields
    news_field = fields["📰 即時市場新聞與權威報導"]
    assert "`[Bloomberg]`" in news_field
    assert (
        "[NVIDIA AI revenue soars according to quarterly reports](https://finance.yahoo.com/news/nvidia-ai-revenue)"
        in news_field
    )
    assert "25分鐘前" in news_field


@pytest.mark.asyncio
async def test_polymarket_volume_weighted_bullish_probability() -> None:
    """驗證 Polymarket 方案一：成交量加權看多勝率 (VWBP) 計算與方向性標準化。"""
    from cogs.unified_terminal.utils import calculate_polymarket_weighted_odds

    markets = [
        {
            "question": "Will Nvidia hit $150 by September?",
            "tokens": [{"outcome": "Yes", "price": 0.70}],
            "volumeNum": 1_000_000.0,
        },
        {
            "question": "Will Nvidia Blackwell shipments beat targets?",
            "tokens": [{"outcome": "Yes", "price": 0.80}],
            "volumeNum": 500_000.0,
        },
        {
            # 看跌事件: Yes 20% 相當於看多 80% (1.0 - 0.20)
            "question": "Will Nvidia drop below $100 in 2026?",
            "tokens": [{"outcome": "Yes", "price": 0.20}],
            "volumeNum": 500_000.0,
        },
    ]

    # Weighted Bullish = (0.70 * 1M + 0.80 * 0.5M + 0.80 * 0.5M) / 2.0M = 1.5M / 2.0M = 75.0%
    summary = await calculate_polymarket_weighted_odds("NVDA", markets)
    assert "🟢 75.0% 巨鯨看多" in summary
    assert "3檔加權" in summary
    assert "$2.00M" in summary


@pytest.mark.asyncio
async def test_polymarket_volume_weighted_bearish_probability() -> None:
    """驗證 Polymarket 看空行情下的成交量加權勝率與 Emoji 判定。"""
    from cogs.unified_terminal.utils import calculate_polymarket_weighted_odds

    markets = [
        {
            # 看跌事件: Yes 80% 相當於看多 20%
            "question": "Will Tesla drop below $150 in October?",
            "tokens": [{"outcome": "Yes", "price": 0.80}],
            "volumeNum": 1_000_000.0,
        },
        {
            "question": "Will Tesla hit $300 this year?",
            "tokens": [{"outcome": "Yes", "price": 0.20}],
            "volumeNum": 1_000_000.0,
        },
    ]

    # Weighted Bullish = (0.20 * 1M + 0.20 * 1M) / 2.0M = 20.0%
    summary = await calculate_polymarket_weighted_odds("TSLA", markets)
    assert "🔴 20.0% 巨鯨偏空" in summary
    assert "2檔加權" in summary
    assert "$2.00M" in summary


def _poly_market(question: str, token: Dict[str, Any], vol: float) -> Dict[str, Any]:
    return {"question": question, "tokens": [token], "volumeNum": vol}


@pytest.mark.asyncio
async def test_polymarket_unpriced_contract_excluded_from_weighting() -> None:
    from cogs.unified_terminal.utils import calculate_polymarket_weighted_odds

    markets = [
        _poly_market(
            "Will Nvidia hit $150?", {"outcome": "Yes", "odds": 0.70}, 1_000_000.0
        ),
        _poly_market(
            "Will Nvidia drop below $100?",
            {"outcome": "Yes", "price": None},
            5_000_000.0,
        ),
        _poly_market(
            "Will Nvidia split in 2026?",
            {"outcome": "Yes", "price": True, "odds": float("nan")},
            5_000_000.0,
        ),
    ]
    summary = await calculate_polymarket_weighted_odds("NVDA", markets)
    assert "🟢 70.0% 巨鯨看多" in summary
    assert "1檔加權" in summary
    assert "$1.00M" in summary


@pytest.mark.asyncio
async def test_polymarket_unpriced_contract_shows_no_quote() -> None:
    from cogs.unified_terminal.utils import find_matching_polymarket_odds

    markets = [
        _poly_market("Will Nvidia hit $150?", {"outcome": "Yes"}, 3_000.0),
        _poly_market(
            "Will Nvidia hit $200?", {"outcome": "Yes", "odds": 0.25}, 2_000.0
        ),
        _poly_market("Will Nvidia hit $300?", {"outcome": "Yes", "price": 0}, 1_000.0),
    ]
    text = await find_matching_polymarket_odds("NVDA", markets)
    lines = text.split("\n")
    assert "Yes: 暫無報價" in lines[0]
    assert "Yes: 25.0%" in lines[1]
    assert "Yes: 0.0%" in lines[2]


@pytest.mark.asyncio
async def test_polymarket_string_price_accepted() -> None:
    from cogs.unified_terminal.utils import (
        calculate_polymarket_weighted_odds,
        find_matching_polymarket_odds,
    )

    markets = [
        _poly_market(
            "Will Nvidia hit $150?", {"outcome": "Yes", "price": "0.65"}, 500_000.0
        )
    ]
    assert "65.0%" in await calculate_polymarket_weighted_odds("NVDA", markets)
    assert "Yes: 65.0%" in await find_matching_polymarket_odds("NVDA", markets)


@pytest.mark.asyncio
async def test_polymarket_all_unpriced_returns_na() -> None:
    from cogs.unified_terminal.utils import calculate_polymarket_weighted_odds

    markets = [
        _poly_market("Will Nvidia hit $150?", {"outcome": "Yes"}, 1_000_000.0),
        _poly_market(
            "Will Nvidia hit $200?", {"outcome": "Yes", "price": "1.5"}, 1_000_000.0
        ),
    ]
    assert await calculate_polymarket_weighted_odds("NVDA", markets) == "N/A"
