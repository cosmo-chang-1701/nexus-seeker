"""建議文字須與新資產配置一致（體制 C：個股不因體制賣出；HY OAS：維持 BOXX 下限）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from cogs.embed_builders.alert_embeds.escape_valve_alerts import (
    create_escape_valve_embed,
)
from cogs.embed_builders.market_embeds import build_market_macro_overview_embed
from cogs.embed_builders.regime_hedge_embeds import create_regime_hedge_embed
from market_analysis import escape_valve as ev
from market_analysis import regime_allocation as ra
from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    build_shallow_negative_gamma_plan,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    HY_SYSTEMIC_BOXX_MIN_PCT,
    HY_THROTTLE_BOXX_MIN_PCT,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    format_hy_oas_action_flags,
)
from market_analysis.push_engine.exits_hedge_cc import (
    HoldingView,
    RegimeCDispatch,
    dispatch_regime_c,
)

_NAN = float("nan")
_SELL_PHRASES = ("減碼現貨", "清倉零股", "轉泊 BOXX", "減倉")


def _h(symbol: str, shares: float, cc: bool = False) -> HoldingView:
    return HoldingView(symbol, shares, shares * 100.0, cc)


def _cases() -> list[RegimeCDispatch]:
    return [
        dispatch_regime_c([], False),
        dispatch_regime_c([_h("A", 50)], False),
        dispatch_regime_c([_h("A", 300, True)], False),
        dispatch_regime_c([_h("A", _NAN, True)], False),
        dispatch_regime_c([_h("A", 300)], True),
        dispatch_regime_c([_h("A", _NAN)], None),
    ]


def _text(d: RegimeCDispatch) -> str:
    return "\n".join([d.red_line or "", *d.lines])


def test_regime_c_card_never_advises_selling_stocks() -> None:
    for d in _cases():
        text = _text(d)
        for phrase in _SELL_PHRASES:
            assert phrase not in text, (d.branch, phrase)


def test_regime_c_stock_line_excepts_exit_cards() -> None:
    exempt = "（結構失效者、通道 4、RS 龍頭零股除外；收到出場卡者依該卡執行）"
    for d in _cases():
        if d.branch != "NO_LONG":
            assert any(exempt in line for line in d.lines), d.branch


@pytest.mark.parametrize("stopout", [False, True, None])
@pytest.mark.parametrize(
    "holding",
    [_h("A", 300, True), _h("A", _NAN, True)],
    ids=["active_cc", "unknown_shares"],
)
def test_regime_c_red_line_requires_cc_close_first(
    holding: HoldingView, stopout: object
) -> None:
    red_line = dispatch_regime_c([holding], stopout).red_line
    assert red_line is not None
    assert "須先平倉／買回該口 Covered Call" in red_line
    assert "始得賣出該批現股" in red_line


def test_regime_c_card_states_70_30() -> None:
    for d in _cases():
        text = _text(d)
        assert "BOXX 至少 30%" in text
        assert "HY OAS 紅燈或逃生閥啟動時更高，以核心輪動卡為準" in text
        assert "今日已發過輪動卡時，防守輪動最快次一交易日" in text
        assert "70%" not in text
    # 體制 C 疊加 HY OAS 紅燈：引擎下限更高且暫停買核心，卡片不得寫死 70/30
    target = ra.resolve_allocation_target(
        regime="C",
        hy_tier=TIER_SYSTEMIC,
        hy_hysteresis_locked=True,
        hy_available=True,
        valve_blocked=False,
        valve_boxx_floor=None,
        valve_core_refill=False,
        valve_from_fault=False,
        valve_known=True,
        tactical_buffer=False,
        spx_buffer_pct=-2.0,
        critical_zone=False,
        entry_aggressive=False,
    )
    assert target.boxx_floor == pytest.approx(0.40)
    assert target.boxx_floor > ra.BOXX_FLOOR_REGIME_C == pytest.approx(0.30)


def test_regime_c_keeps_ch4_and_minus3x_lines() -> None:
    ch4 = HoldingView("NVDA", 200, 1.0, False, channel="CH4")
    for stopout in (False, True):
        d = dispatch_regime_c([ch4], stopout)
        assert "通道 4 零股（NVDA）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）" in d.lines
        assert d.lines[-1].startswith("若仍持有 SQQQ／SPXU／SOXS，不得加碼")
    assert "嚴禁 −3x" in dispatch_regime_c([], True).lines[0]


def test_regime_hedge_texts_do_not_trim_stocks() -> None:
    plan = build_shallow_negative_gamma_plan([], 100_000.0, [], [], 100_000.0, {})
    embed = create_regime_hedge_embed(
        plan, market_regime="NORMAL", is_preliminary=False, reason="測試"
    )
    text = "\n".join(
        [
            str(embed.title),
            str(embed.description),
            *[f.value or "" for f in embed.fields],
            plan.minus3x_frozen_reason or "",
            *plan.notes,
        ]
    )
    assert "個股不因大盤體制減碼（結構失效者除外）" in text
    assert "嚴禁 −3x" in text
    for phrase in ("優先直接減碼", "直接減碼現貨", "優先減碼"):
        assert phrase not in text
    assert all(len(n) <= 100 for n in plan.notes)


def test_market_panel_shallow_gamma_text() -> None:
    embed = build_market_macro_overview_embed(
        {
            "vix": 20.0,
            "vts_ratio": 0.95,
            "spy_spot": 99.7,
            "spy_gamma_flip": 100.0,
            # 最長的 HY 旗標組合（系統性紅燈）仍須在欄位上限內
            "hy_oas_state": _state(TIER_SYSTEMIC),
        }
    )
    text = "\n".join(f.value or "" for f in embed.fields)
    assert "淺負 Gamma 區" in text
    assert "個股不因體制減碼" in text
    assert "減碼轉 BOXX" not in text
    assert all(len(f.value or "") <= 1024 for f in embed.fields)
    # 截斷後：系統性紅燈的完整旗標與欄位末行仍須保留
    risk = next(f.value or "" for f in embed.fields if "風控引擎" in str(f.name))
    assert "／".join(format_hy_oas_action_flags(_state(TIER_SYSTEMIC))) in risk
    assert "安全提領紅線" in risk
    assert risk.endswith("```")


def _state(tier: HyOasTier) -> HyOasState:
    return replace(
        INITIAL_HY_OAS_STATE,
        effective_tier=tier,
        raw_tier=tier,
        hysteresis_locked=True,
        last_fred_date=date(2026, 12, 23),
        hy_oas=600.0,
    )


def test_hy_flags_match_allocation_floors() -> None:
    assert HY_THROTTLE_BOXX_MIN_PCT == pytest.approx(ra.BOXX_FLOOR_HY_THROTTLE * 100)
    assert HY_SYSTEMIC_BOXX_MIN_PCT == pytest.approx(ra.BOXX_FLOOR_HY_SYSTEMIC * 100)
    for tier in (TIER_CAUTION, TIER_REDUCE):
        flags = format_hy_oas_action_flags(_state(tier))
        assert "維持 BOXX ≥ 20%" in flags
        assert flags[0].startswith("退出 +2x")
    systemic = format_hy_oas_action_flags(_state(TIER_SYSTEMIC))
    assert "維持 BOXX ≥ 40%、暫停買進 SPY／QQQ" in systemic
    assert systemic[-1].startswith("禁止任何多頭加碼與新倉")
    assert not any("撤出" in f for f in systemic)


def test_hy_unavailable_has_no_flags() -> None:
    assert format_hy_oas_action_flags(HY_OAS_UNAVAILABLE_STATE) == ()


def test_valve_stage1_text_allows_refill_card() -> None:
    for event, header in ((ev.EVENT_ENTER_STAGE_1, "[標頭]"), (ev.EVENT_UNLOCKED, "")):
        text = str(create_escape_valve_embed(event, header).description)
        assert "首輪限價窗以核心輪動卡呈現" in text
        assert "不會推播" not in text
        assert "不會補發" not in text
