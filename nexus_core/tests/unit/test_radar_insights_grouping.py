"""
tests/unit/test_radar_insights_grouping.py

批次量化雷達「即時聯動警示」欄位改為依標的分組（標頭 + 項目符號，不重複標的），
並驗證「⚡ 批次分析警示標的」按鈕的解析器可讀取新格式（含舊格式回退）。
"""

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders import market_embeds
from cogs.embed_builders.market_embeds import (
    _render_grouped_insights,
    _render_grouped_insights_fields,
    _strip_sym_prefix,
    build_radar_scan_embed,
)
from cogs.embed_builders._embed_helpers import ANSI_CONTINUATION_FIELD_NAME
from cogs.unified_terminal.batch_scan_view import (
    BatchScanWarningButton,
    _extract_warning_symbols,
)

_HDR = "\u001b[1;36m{}\u001b[0m"


def _hdr(sym: str) -> str:
    return _HDR.format(sym)


# ==========================================
# 版面與預算（純函式）
# ==========================================


def test_grouped_layout_header_once_and_blank_between_groups() -> None:
    out = _render_grouped_insights(
        {
            "AAOI": ["• 🪨 上方 $95.0 負 Gamma 泥淖", "• 📈 接近 HVN"],
            "NVDA": ["• 🧱 偵測到硬封頂"],
        }
    )
    assert out == (
        f"{_hdr('AAOI')}\n• 🪨 上方 $95.0 負 Gamma 泥淖\n• 📈 接近 HVN\n\n"
        f"{_hdr('NVDA')}\n• 🧱 偵測到硬封頂"
    )
    assert out.count(_hdr("AAOI")) == 1
    assert not out.endswith("\n")


def test_empty_groups_use_fallback_without_header() -> None:
    expected = "• ✨ 所有標的當前價格與 Max Pain 及波動邊界皆無極端異常偏離。"
    assert _render_grouped_insights({}) == expected
    assert _render_grouped_insights({"AAA": [], "BBB": ["  "]}) == expected


def test_ten_bullet_cap_and_summary_line() -> None:
    out = _render_grouped_insights({"AAA": [f"• 🔹 第{i}則" for i in range(14)]})
    bullets = [ln for ln in out.splitlines() if ln.startswith("•")]
    assert len(bullets) <= 10
    assert bullets[-1] == "• …其餘 5 則警示略：AAA"
    assert out.count(_hdr("AAA")) == 1
    assert len(out) <= 920


def test_exactly_ten_bullets_no_summary() -> None:
    out = _render_grouped_insights({"AAA": [f"• 🔹 第{i}則" for i in range(10)]})
    assert "其餘" not in out
    assert len([ln for ln in out.splitlines() if ln.startswith("•")]) == 10


def test_budget_truncation_never_orphans_header() -> None:
    long_a = "• 🔹 " + "甲" * 500
    long_b = "• 🔹 " + "乙" * 500
    out = _render_grouped_insights({"AAA": [long_a], "BBB": [long_b, long_b]})
    lines = out.splitlines()
    assert len(out) <= 920
    assert lines[-1] == "• …其餘 2 則警示略：BBB"
    # BBB 的第一則放不下 -> 標頭不得單獨出現
    assert _hdr("BBB") not in out
    assert lines[0] == _hdr("AAA")


def test_header_not_followed_by_summary_only() -> None:
    out = _render_grouped_insights(
        {"AAA": ["• 🔹 " + "甲" * 880], "BBB": ["• 🔹 短"], "CCC": ["• 🔹 短"]}
    )
    lines = out.splitlines()
    assert len(out) <= 920
    for i, ln in enumerate(lines):
        if ln.startswith("\u001b[1;36m"):
            assert lines[i + 1].startswith("• ")
    assert lines[-1] == "• …其餘 2 則警示略：BBB、CCC"


def test_first_bullet_too_long_is_truncated_under_header() -> None:
    out = _render_grouped_insights({"AAA": ["• 🔹 " + "甲" * 2000]})
    lines = out.splitlines()
    assert lines[0] == _hdr("AAA")
    assert len(lines[1]) <= 900
    assert len(out) <= 1024


def test_strip_sym_prefix_only_first_occurrence() -> None:
    assert _strip_sym_prefix("• 🔥 AAA: 文字 AAA: 次要", "AAA") == "• 🔥 文字 AAA: 次要"
    assert _strip_sym_prefix("", "AAA") == ""
    assert _strip_sym_prefix("  ", "AAA") == ""


# ==========================================
# 按鈕解析器
# ==========================================


def test_parser_new_format_with_dotted_symbol_and_ansi_header() -> None:
    value = (
        f"```ansi\n{_hdr('AAOI')}\n• 🪨 上方負 Gamma\n\n{_hdr('BRK.B')}\n• 📈 HVN\n\n"
        "NVDA\n• 🚨 Volume PCR:1.30 殺盤背離\n```"
    )
    assert _extract_warning_symbols(value) == ["AAOI", "BRK.B", "NVDA"]


def test_parser_does_not_pick_pcr_from_bullet() -> None:
    value = f"```ansi\n{_hdr('STX')}\n• 🚨 實體跌破 PutWall，PCR:1.30\n```"
    assert _extract_warning_symbols(value) == ["STX"]


def test_parser_legacy_fallback() -> None:
    value = "```ansi\n• 🚀 AAPL: 價格接近下緣\n• ⚠️ TSLA: 籌碼面異常\n```"
    assert _extract_warning_symbols(value) == ["AAPL", "TSLA"]


def test_parser_empty_fallback_text_yields_nothing() -> None:
    value = (
        "```ansi\n• ✨ 所有標的當前價格與 Max Pain 及波動邊界皆無極端異常偏離。\n```"
    )
    assert _extract_warning_symbols(value) == []


# ==========================================
# 原始碼掃描：不得再於 append 中帶入 {sym}:
# ==========================================


def test_no_insight_append_embeds_symbol() -> None:
    src = Path(market_embeds.__file__).read_text(encoding="utf-8")
    offenders: list[int] = []
    for m in re.finditer(r"insights\.append\(", src):
        depth = 0
        end = m.end() - 1
        for i in range(end, len(src)):
            if src[i] == "(":
                depth += 1
            elif src[i] == ")":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if "{sym}:" in src[m.start() : end]:
            offenders.append(src.count("\n", 0, m.start()) + 1)
    assert offenders == []


# ==========================================
# 端到端：builder -> 欄位 -> 按鈕
# ==========================================


def _row(
    sym: str,
    price: float,
    max_pain: float,
    *,
    put_wall: float = 0.0,
    vol_pcr: float = 0.9,
    hvn: float = 0.0,
    swamp: tuple[float, float] | None = None,
) -> dict[str, Any]:
    return {
        "symbol": sym,
        "quote": {"c": price, "dp": 0.5},
        "iv_metrics": {
            "iv_rank": 40.0,
            "expected_move_weekly": 5.0,
            "expected_move_lower": price * 0.95,
            "expected_move_upper": price * 1.05,
        },
        "skew": 0.0,
        "skew_percentile": 50.0,
        "volume_pcr": vol_pcr,
        "max_pain": {"max_pain": max_pain, "expiry": "2099-01-02"},
        "uoa": [],
        "gex_metrics": {"put_wall": put_wall, "call_wall": 0.0, "net_gex": -3e6},
        "gex_profile_data": {
            "put_wall": put_wall,
            "call_wall": 0.0,
            "net_gex": -3e6,
        },
        "overhead_neg_gex_swamp": swamp,
        "vp_data": {"hvn": hvn, "lvn": 0.0},
        "psq_result": {"momentum": -1.0, "signal_direction": "🔴"},
    }


def _insights_field_value(embeds: list[Any]) -> str:
    for e in embeds:
        for f in e.fields:
            if f.name and "即時聯動警示" in f.name:
                return str(f.value)
    raise AssertionError("找不到即時聯動警示欄位")


def _build(rows: list[dict[str, Any]]) -> list[Any]:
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
    ):
        return build_radar_scan_embed(rows, "ALL", 12345)


@pytest.mark.asyncio
async def test_end_to_end_grouping_and_button_parse() -> None:
    rows = [
        _row("AAOI", 77.5, 100.0, hvn=77.63, swamp=(95.0, -5_000_000.0)),
        _row("STX", 843.1, 860.0, put_wall=850.0, vol_pcr=1.81),
        _row("BRK.B", 400.0, 500.0, hvn=400.5),
    ]
    value = _insights_field_value(_build(rows))

    assert len(value) <= 1024
    assert value.startswith("```ansi")
    assert value.endswith("```")
    body_lines = value.splitlines()
    for sym in ("AAOI", "STX", "BRK.B"):
        assert not any(ln.startswith("•") and f"{sym}:" in ln for ln in body_lines), sym
    assert _hdr("AAOI") in value
    assert "股價距離 Max Pain 有" in value
    # 標頭順序 = 列順序
    plain = [ln for ln in re.sub(r"\x1b\[[0-9;]*m", "", value).splitlines()]
    headers = [ln for ln in plain if re.fullmatch(r"[A-Za-z0-9.\-]{1,10}", ln)]
    assert headers == ["AAOI", "STX", "BRK.B"]
    assert sum(1 for ln in plain if ln.startswith("•")) >= 4

    cog = MagicMock()
    cog._run_warning_symbols_hub = AsyncMock()
    btn = BatchScanWarningButton(cog, MagicMock())
    interaction = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()
    field = MagicMock()
    field.name = "💡 即時聯動警示 (Real-time Insights)"
    field.value = value
    embed = MagicMock()
    embed.fields = [field]
    interaction.message = MagicMock()
    interaction.message.embeds = [embed]
    view = MagicMock()
    view.children = [btn]
    view.is_finished.return_value = False
    btn._view = view

    await btn.callback(interaction)

    cog._run_warning_symbols_hub.assert_awaited_once()
    assert cog._run_warning_symbols_hub.call_args.args[1] == [
        "AAOI",
        "STX",
        "BRK.B",
    ]


def test_same_symbol_in_two_rows_merges_into_one_group() -> None:
    rows = [
        _row("AAOI", 77.5, 100.0, hvn=77.63),
        _row("ZZZ", 50.0, 50.0),
        _row("AAOI", 77.5, 100.0, hvn=77.63),
    ]
    value = _insights_field_value(_build(rows))
    assert value.count(_hdr("AAOI")) == 1


# ==========================================
# 多欄位溢出排版
# ==========================================

_SYMS = [f"S{i}" for i in range(10)]


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _many_groups() -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for i, sym in enumerate(_SYMS):
        n = 3 if i < 9 else 2
        groups[sym] = [f"• ⚠️ {sym} 警示{j}" + "文" * 55 for j in range(n)]
    return groups


def test_fields_small_input_identical_to_single_render() -> None:
    groups = {"AAA": ["• 🪨 一", "• 📈 二"], "BBB": ["• 🧱 三"]}
    assert _render_grouped_insights_fields(groups, 5000) == [
        _render_grouped_insights(groups)
    ]


def test_fields_29_insights_spread_over_up_to_three_fields() -> None:
    groups = _many_groups()
    assert sum(len(v) for v in groups.values()) == 29
    assert "其餘" in _render_grouped_insights(groups)
    bodies = _render_grouped_insights_fields(groups, 4000)
    assert 2 <= len(bodies) <= 3
    assert all(len(b) <= 920 for b in bodies)
    text = "\n".join(bodies)
    kept = text.count("• ⚠️")
    assert kept > 10
    m = re.search(r"其餘 (\d+) 則", text)
    assert (int(m.group(1)) if m else 0) + kept == 29


def test_fields_tight_budget_drops_least_severe_and_keeps_symbol_order() -> None:
    groups: dict[str, list[str]] = {}
    for sym in _SYMS:
        groups[sym] = [
            f"• 🕓 {sym} 資料" + "甲" * 60,
            f"• 📈 {sym} 資訊" + "乙" * 60,
            f"• 🚨 {sym} 嚴重" + "丙" * 60,
        ]
    bodies = _render_grouped_insights_fields(groups, 1400)
    text = "\n".join(bodies)
    assert text.count("• 🚨") == 10
    # 較低嚴重度被保留時，更低一級不得先於其被保留
    assert text.count("• 🕓") <= text.count("• 📈")
    assert text.count("• 🕓") + text.count("• 📈") < 20
    assert "其餘" in text
    plain = _plain(text).splitlines()
    headers = [ln for ln in plain if re.fullmatch(r"S\d", ln)]
    assert headers == sorted(headers, key=_SYMS.index)
    # 同一標的內嚴重者在前
    first = plain.index("S0")
    assert plain[first + 1].startswith("• 🚨")


def test_fields_continuation_repeats_symbol_header() -> None:
    groups = {"AAA": [f"• ⚠️ 第{i}則" + "文" * 150 for i in range(8)]}
    bodies = _render_grouped_insights_fields(groups, 4000)
    assert len(bodies) >= 2
    for b in bodies:
        assert b.startswith(_hdr("AAA"))


@pytest.mark.parametrize("n_rows", [10])
def test_end_to_end_many_insights_fit_page_and_fields(n_rows: int) -> None:
    rows = [
        _row(f"T{i}", 77.5, 100.0, put_wall=80.0, vol_pcr=1.8, hvn=77.6)
        for i in range(n_rows)
    ]
    embeds = _build(rows)
    for e in embeds:
        assert len(e) <= 5300
        names = [f.name for f in e.fields]
        idx = next(i for i, n in enumerate(names) if n and "即時聯動警示" in n)
        assert names[-1] == "📋 雷達圖例與風控指引"
        for f in e.fields:
            assert len(str(f.value)) <= 1024
            v = str(f.value)
            assert v.startswith("```") and v.endswith("```")
        cont = [n for n in names[idx + 1 : -1]]
        assert all(n == ANSI_CONTINUATION_FIELD_NAME for n in cont)
        assert len(cont) <= 2


@pytest.mark.asyncio
async def test_button_reads_continuation_fields_but_not_legend() -> None:
    def fld(name: str, body: str) -> MagicMock:
        f = MagicMock()
        f.name = name
        f.value = f"```ansi\n{body}\n```"
        return f

    embed = MagicMock()
    embed.fields = [
        fld("表格", "ZZZ"),
        fld("💡 即時聯動警示 (Real-time Insights)", f"{_hdr('AAA')}\n• 🚨 x"),
        fld(ANSI_CONTINUATION_FIELD_NAME, f"{_hdr('BBB')}\n• 🚨 y"),
        fld(ANSI_CONTINUATION_FIELD_NAME, f"{_hdr('CCC')}\n• 🚨 z"),
        fld("📋 雷達圖例與風控指引", "LEGEND\n• 提示"),
        fld(ANSI_CONTINUATION_FIELD_NAME, "DDD\n• q"),
    ]
    cog = MagicMock()
    cog._run_warning_symbols_hub = AsyncMock()
    btn = BatchScanWarningButton(cog, MagicMock())
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.message = MagicMock()
    interaction.message.embeds = [embed]
    view = MagicMock()
    view.children = [btn]
    view.is_finished.return_value = False
    btn._view = view
    await btn.callback(interaction)
    assert cog._run_warning_symbols_hub.call_args.args[1] == ["AAA", "BBB", "CCC"]


# ==========================================
# 資料時效合併／溢出行名單
# ==========================================


def _stale_row(
    sym: str, age_s: float = 7200.0, premarket: bool = False
) -> dict[str, Any]:
    row = _row(sym, 100.0, 100.0)
    row["max_pain"] = {
        "max_pain": 100.0,
        "distance_pct": 0.0,
        "is_stale": not premarket,
        "calculation_mode": "OI",
        "is_degraded": False,
        "circuit_breaker_triggered": False,
        "cache_age_seconds": age_s,
    }
    if premarket:
        row["iv_metrics"]["is_premarket"] = True
        row["gex_metrics"]["_is_stale_cache"] = True
        row["gex_metrics"]["cache_age_seconds"] = age_s
    return row


def _all_insight_text(embeds: list[Any]) -> str:
    return "\n".join(
        _plain(str(f.value))
        for e in embeds
        for f in e.fields
        if f.name
        and ("即時聯動警示" in f.name or f.name == ANSI_CONTINUATION_FIELD_NAME)
    )


def test_freshness_consolidated_stale_rows_single_line() -> None:
    syms = [f"ST{i}" for i in range(10)]
    text = _all_insight_text(_build([_stale_row(s) for s in syms]))
    assert text.count("• 🕓") == 1
    assert "本列數據" not in text
    line = next(ln for ln in text.splitlines() if ln.startswith("• 🕓"))
    for s in syms:
        assert s in line
    headers = [ln for ln in text.splitlines() if re.fullmatch(r"ST\d", ln)]
    assert headers == []
    assert "資料時效" in text


def test_freshness_consolidated_premarket_single_line() -> None:
    text = _all_insight_text(
        _build([_stale_row("NVDA", premarket=True), _stale_row("TSM", premarket=True)])
    )
    assert text.count("• 🌙") == 1
    assert "• 🕓" not in text
    line = next(ln for ln in text.splitlines() if ln.startswith("• 🌙"))
    assert "NVDA、TSM" in line


def test_freshness_consolidated_mixed_with_real_alert() -> None:
    rows = [_stale_row("AAA"), _stale_row("BBB", premarket=True)]
    text = _all_insight_text(_build(rows))
    assert text.count("• 🕓") <= 1
    assert text.count("• 🌙") <= 1
    assert text.count("資料時效") == 1
    assert "\n".join(_extract_warning_symbols(text)) == ""


def test_overflow_names_single_field_lists_dropped_symbols() -> None:
    groups = {
        "AAA": ["• ⚠️ " + "甲" * 500],
        "BBB": ["• ⚠️ " + "乙" * 500],
        "CCC": ["• ⚠️ 丙"],
        "資料時效": ["• 🕓 非即時：X 1小時前"],
    }
    out = _render_grouped_insights(groups)
    last = out.splitlines()[-1]
    assert last.startswith("• …其餘 ")
    assert "：" in last
    assert "BBB" in last
    assert "資料時效" not in last
    assert len(out) <= 920


def test_overflow_names_only_freshness_dropped_keeps_plain_line() -> None:
    groups = {
        "AAA": [f"• ⚠️ 第{i}則" for i in range(9)],
        "資料時效": ["• 🕓 非即時：A 1小時前", "• 🌙 盤前：B"],
    }
    out = _render_grouped_insights(groups)
    assert out.splitlines()[-1] == "• …其餘 2 則警示略"


def test_overflow_names_caps_at_six_with_deng() -> None:
    groups = {f"S{i}": ["• ⚠️ " + "文" * 100] for i in range(20)}
    out = _render_grouped_insights(groups)
    last = out.splitlines()[-1]
    assert last.endswith("等")
    assert last.count("、") == 5
    assert len(out) <= 920


def test_overflow_names_multi_field_paths_fit_budget() -> None:
    groups = _many_groups()
    groups["資料時效"] = ["• 🕓 非即時：" + "、".join(_SYMS)]
    bodies = _render_grouped_insights_fields(groups, 1400)
    assert all(len(b) <= 1024 for b in bodies)
    assert sum(len(b) for b in bodies) <= 1400
    last = _plain(bodies[-1]).splitlines()[-1]
    assert last.startswith("• …其餘 ")
    assert "：" in last
    assert "資料時效" not in last


def test_extract_warning_overflow_names_parsed_and_freshness_ignored() -> None:
    value = (
        "```ansi\n"
        + _hdr("AAA")
        + "\n• ⚠️ x\n\n"
        + _hdr("aaa")
        + "\n• ⚠️ y\n"
        + "• …其餘 3 則警示略：TSM、nvda、BRK.B等\n"
        + "資料時效\n• 🕓 非即時：ZZZ 1小時前\n```"
    )
    assert _extract_warning_symbols(value) == ["AAA", "AAA", "TSM", "NVDA", "BRK.B"]


def test_extract_warning_overflow_plain_line_adds_nothing() -> None:
    value = "```ansi\n" + _hdr("AAA") + "\n• ⚠️ x\n• …其餘 2 則警示略\n```"
    assert _extract_warning_symbols(value) == ["AAA"]
