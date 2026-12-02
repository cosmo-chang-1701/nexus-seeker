"""驗證宏觀逃頂 Embed 因子去重、欄位前綴區隔與 ANSI 1024 字元防溢位。"""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders._core import NexusEmbed
from cogs.embed_builders.scan_embeds.macro_and_fomc import (
    create_fomc_escape_window_embed,
)
from market_analysis.analyst_runners import strategy_runner


def _field_map(embed: Any) -> dict[str, str]:
    return {str(f.name): str(f.value or "") for f in embed.fields}


@pytest.mark.asyncio
async def test_macro_escape_embed_no_duplicate_factors_end_to_end() -> None:
    """跑完整盤前宏觀逃頂簡報流程，確認五大因子在整個 Embed 中各自僅出現一次。"""
    from services.calendar_service import calendar_service

    ctx = MagicMock()
    ctx.enable_macro_top_escape_defense = False

    def _kv_lookup(key: str) -> Any:
        if key == "macro_wti":
            return 88.0
        if key == "macro_cpi_deviation":
            return 0.25
        return None

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                calendar_service,
                "get_latest_fedwatch_info",
                return_value=(0.85, False, {}, False),
            )
        )
        stack.enter_context(
            patch(
                "database.cache.get_fedwatch_probability_fresh",
                return_value=(0.85, False),
            )
        )
        stack.enter_context(
            patch("database.cache.get_kv_cache", side_effect=_kv_lookup)
        )
        stack.enter_context(
            patch("database.user_settings.get_full_user_context", return_value=ctx)
        )
        stack.enter_context(
            patch(
                "market_analysis.index_microstructure.get_market_regime",
                new_callable=AsyncMock,
                return_value="SHORT_GAMMA_CRITICAL",
            )
        )
        stack.enter_context(
            patch(
                "market_analysis.analyst_runners.strategy_runner.get_vix_term_structure",
                new_callable=AsyncMock,
                return_value={
                    "vts_ratio": 1.05,
                    "vts_state": "Backwardation",
                    "is_valid": True,
                },
            )
        )
        stack.enter_context(
            patch(
                "market_analysis.index_microstructure.fetch_core_macro_metrics",
                new_callable=AsyncMock,
                return_value={"fear_greed": 84.0, "_is_fallback": False},
            )
        )
        embed = await strategy_runner.run_fomc_escape_window_analysis(1)

    assert embed is not None
    assert isinstance(embed, NexusEmbed)
    assert all(not f.inline for f in embed.fields)

    fields = _field_map(embed)
    factors_text = fields["📊 多因子監測結果"]
    score_text = fields["🛡️ 宏觀逃頂綜合評分 (Top-Escape Composite Score)"]
    reason_text = fields["💡 推演邏輯與風控分析"]

    combined_three = "\n".join([factors_text, score_text, reason_text])
    for token in ("Fear & Greed", "FedWatch", "VTS", "SPY GEX", "CPI/WTI"):
        assert (
            combined_three.count(token) == 1
        ), f"{token} 應僅出現 1 次，實際出現 {combined_three.count(token)} 次"
        assert token not in score_text
        assert token not in reason_text


def test_macro_escape_embed_distinct_field_prefixes_and_no_consecutive_target() -> None:
    """所有欄位必須為非並排且使用不同前綴，不得連續出現 🎯。"""
    embed = create_fomc_escape_window_embed(
        direction="收縮",
        reason="流動性平衡：收縮 3 項／寬鬆 0 項（⚠️ 收縮 (高利率+波動倒掛+結構承壓)）。",
        tier_title="🚨 收縮警戒 (Tightening Contraction)",
        tactical_directive="🟠 **警戒升高**：考慮 SPY 保護性 Put。",
        factors_summary=[
            ("FOMC 利率定價 (FedWatch)", "🚨 鷹派高位 (85.0%)"),
            ("通膨與油價壓力 (CPI/WTI)", "🟢 通膨平穩 (WTI $72.0, CPI偏差 -0.05%)"),
            ("恐慌期限結構 (VIX Term)", "🚨 期限倒掛 (VTS: 1.050)"),
            ("大盤微觀結構 (SPY GEX)", "🚨 負 Gamma 踩踏"),
        ],
        top_escape_score=3,
        top_escape_tier="🚨🚨 逃頂確認 (Top-Escape Critical)",
        top_escape_factors=[
            ("VIX 期限結構逆價差", "🚨 期限倒掛 (VTS: 1.050)"),
            ("市場情緒 (Fear & Greed)", "🚨 極度貪婪 (F&G: 86)"),
            ("FOMC 鷹派傾向分數 (FedWatch)", "🚨 鷹派傾向偏高 (85.0%)"),
            ("大盤微觀結構 (SPY GEX)", "🚨 負 Gamma 踩踏加速區"),
            ("衛星持倉亢奮廣度", "🟢 結構健康 (20% 衛星持倉觸頂)"),
        ],
    )

    assert isinstance(embed, NexusEmbed)
    assert all(not f.inline for f in embed.fields)

    names = [str(f.name) for f in embed.fields]
    prefixes = [name.split(" ", 1)[0] for name in names]
    assert len(prefixes) == len(set(prefixes))
    for i in range(len(prefixes) - 1):
        assert not (prefixes[i] == "🎯" and prefixes[i + 1] == "🎯")

    fields = _field_map(embed)
    assert "市場情緒 (Fear & Greed)" in fields["📊 多因子監測結果"]
    assert "衛星持倉亢奮廣度" in fields["📊 多因子監測結果"]
    assert "🚨 觸發 4 項" in fields["🛡️ 宏觀逃頂綜合評分 (Top-Escape Composite Score)"]
    assert "🟢 常態 1 項" in fields["🛡️ 宏觀逃頂綜合評分 (Top-Escape Composite Score)"]


def test_macro_escape_embed_ansi_overflow_safety() -> None:
    """超過 1024 字元之 ANSI／文字輸入必須安全截斷或分欄，不得破壞圍欄。"""
    huge_reason = "流動性失衡風險升高，建議嚴控槓桿與部位曝險。" * 45
    huge_directive = "請立即依序檢視各核心倉位對沖覆蓋比例。" * 45
    huge_factors = [(f"額外因子 {idx}", "狀態異常 " + ("Z" * 120)) for idx in range(12)]

    embed = create_fomc_escape_window_embed(
        direction="收縮",
        reason=huge_reason,
        tier_title="🚨 收縮警戒 " + ("!" * 1100),
        tactical_directive=huge_directive,
        factors_summary=huge_factors,
        top_escape_score=2,
        top_escape_tier="🚨 逃頂警戒 " + ("*" * 1100),
        top_escape_factors=[("市場情緒 (Fear & Greed)", "🚨 極度貪婪 (F&G: 90)")],
    )

    assert all(not f.inline for f in embed.fields)
    for f in embed.fields:
        value = str(f.value or "")
        assert len(value) <= 1024
        if "```" in value:
            assert value.startswith("```ansi\n")
            assert value.count("```") == 2
            assert "**" not in value
