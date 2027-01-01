"""30D MDD 守門接入基準／擴張參數組：狀態機門檻與呈現文字（純函式）。"""

from __future__ import annotations

from datetime import date

import discord

from cogs.embed_builders.alert_embeds.mdd_alerts import (
    create_mdd_red_embed,
    create_mdd_yellow_embed,
)
from market_analysis import mdd_guard as g
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    yellow_level_label,
)

T = date(2026, 12, 1)
UNTIL = date(2026, 12, 4)
AGGRESSIVE = g.thresholds_for(REGIME_PROFILE_AGGRESSIVE)

# 以下字串擷取自接入參數組之前的版本，基準組必須逐字不變；
# 本次修訂刻意更動股數與現金等價物相關措辭
_YELLOW_FIELD = (
    "30D 回撤：-6.62%\n"
    "30D 峰值淨值：$107,089.31\n"
    "距 -6.5% 黃燈安全空間：-0.12%\n"
    "距 -9.0% 紅燈安全空間：+2.38%\n"
    "目前 MDD 等級：黃燈降檔 首段 15 股・單槽\n"
    "資料日期：2026-12-01（收盤）"
)
_RED_FIELD = (
    "30D 回撤：-9.21%\n"
    "30D 峰值淨值：$110,144.29\n"
    "距 -6.5% 黃燈安全空間：-2.71%\n"
    "距 -9.0% 紅燈安全空間：-0.21%\n"
    "目前 MDD 等級：紅燈鎖定（剩 2 個交易日）\n"
    "資料日期：2026-12-01（收盤）"
)
_YELLOW_DESCRIPTION = (
    "30D 回撤 -6.62% 已觸及 -6.5% 黃燈門檻，進入黃燈降檔冷卻（YELLOW_COOLDOWN）。\n"
    "Tier 1 第一段試單由 30 股降為 15 股（慢牛豁免同為 15 股；三段合計一手 100 股），Tier 1 並行槽位由 2 降為 1。\n"
    "解除條件：收盤淨值指數回到 30D 峰值（期間曾出清者自出清日起算）；"
    "收盤時已無 BOXX／BIL／SHV／SGOV 以外的任何部位，也視為回到峰值。\n"
    "本系統僅提供建議，不會自動下單。"
)
_RED_DESCRIPTION = (
    "30D 回撤 -9.21% 已觸及 -9.0% 紅燈門檻，觸發紅燈強制靜默（RED_LOCKOUT）。\n"
    "立即清空 BOXX／BIL／SHV／SGOV 以外的所有部位（先買回／賣出平倉期權，再賣出現股），清倉資金轉回 BOXX。\n"
    "紅燈鎖定 3 個交易日（至 2026-12-04 收盤），期間封鎖所有新倉推播（Tier 1／第 0 段探針／RS 龍頭零股與 -3x 買入）。\n"
    "第 4 個交易日自動轉入黃燈降檔冷卻（屆時已無 BOXX／BIL／SHV／SGOV 以外的部位則直接解除）；紅燈須待 30D 回撤回升至 -9.0% 以上才重新武裝。\n"
    "本系統僅提供建議，不會自動下單。"
)


def weekday(d: date) -> bool:
    return d.weekday() < 5


def reading(dd: float) -> g.DrawdownReading:
    return g.DrawdownReading("2026-12-01", dd, 1.0, 1.0 + dd, 100_000.0, 2, False)


def view(state: str, remaining: int = 2) -> g.MddView:
    return g.MddView(state, state, True, None, remaining, None)


def ev(
    prev: g.MddState,
    dd: float,
    thresholds: g.MddThresholds,
    day: date = T,
    eod: bool = True,
) -> g.MddTransition:
    return g.evaluate_mdd(
        prev,
        reading(dd),
        day,
        eod=eod,
        is_trading_day=weekday,
        thresholds=thresholds,
    )


def test_thresholds_per_profile() -> None:
    assert g.thresholds_for(REGIME_PROFILE_CONSERVATIVE) == g.CONSERVATIVE_THRESHOLDS
    assert g.CONSERVATIVE_THRESHOLDS == g.MddThresholds(-0.065, -0.09)
    assert AGGRESSIVE == g.MddThresholds(-0.10, -0.14)


def test_aggressive_state_machine_boundaries() -> None:
    start = g.INITIAL_MDD_STATE
    calm = ev(start, -0.09, AGGRESSIVE)
    assert calm.state.state == g.STATE_NORMAL and calm.events == ()
    assert calm.state.pending_push is None
    assert ev(start, -0.10, AGGRESSIVE).state.state == g.STATE_YELLOW
    assert ev(start, -0.1399, AGGRESSIVE).state.state == g.STATE_YELLOW
    assert ev(start, -0.14, AGGRESSIVE).state.state == g.STATE_RED


def test_rearm_line_follows_red_threshold() -> None:
    red = ev(g.INITIAL_MDD_STATE, -0.141, AGGRESSIVE).state
    released = ev(red, -0.141, AGGRESSIVE, date(2026, 12, 7)).state
    assert released.state == g.STATE_YELLOW and released.red_armed is False
    day = date(2026, 12, 8)
    assert ev(released, -0.141, AGGRESSIVE, day).state.red_armed is False
    assert ev(released, -0.139, AGGRESSIVE, day).state.red_armed is True


def test_baseline_report_field_is_unchanged() -> None:
    yellow = g.format_mdd_report_field(view(g.STATE_YELLOW), reading(-0.0662))
    red = g.format_mdd_report_field(view(g.STATE_RED), reading(-0.0921))
    assert yellow == (g.MDD_FIELD_NAME, _YELLOW_FIELD, False)
    assert red == (g.MDD_FIELD_NAME, _RED_FIELD, False)
    explicit = g.format_mdd_report_field(
        view(g.STATE_YELLOW),
        reading(-0.0662),
        thresholds=g.CONSERVATIVE_THRESHOLDS,
        yellow_label=yellow_level_label(REGIME_PROFILE_CONSERVATIVE),
    )
    assert explicit == yellow


def test_baseline_embeds_are_unchanged() -> None:
    field = (g.MDD_FIELD_NAME, _YELLOW_FIELD, False)
    yellow = create_mdd_yellow_embed(reading(-0.0662), field)
    assert yellow.title == "🟡 [P2] 30D 滾動回撤黃燈：降檔冷卻"
    assert yellow.description == _YELLOW_DESCRIPTION
    assert [(f.name, f.value) for f in yellow.fields] == [
        (g.MDD_FIELD_NAME, _YELLOW_FIELD)
    ]
    assert yellow.color == discord.Color(15965202)

    red = create_mdd_red_embed(
        reading(-0.0921),
        UNTIL,
        ["AAA：賣出 10 股"],
        (g.MDD_FIELD_NAME, _RED_FIELD, False),
    )
    assert red.title == "🔴 [P0] 30D 滾動回撤紅燈：立即清倉，資金轉回 BOXX"
    assert red.description == _RED_DESCRIPTION
    assert [(f.name, f.value) for f in red.fields] == [
        ("📋 清倉清單", "AAA：賣出 10 股"),
        (g.MDD_FIELD_NAME, _RED_FIELD),
    ]


def test_aggressive_report_field_and_embeds() -> None:
    field = g.format_mdd_report_field(
        view(g.STATE_YELLOW),
        reading(-0.102),
        thresholds=AGGRESSIVE,
        yellow_label=yellow_level_label(REGIME_PROFILE_AGGRESSIVE),
    )
    assert "距 -10.0% 黃燈安全空間：-0.20%" in field[1]
    assert "距 -14.0% 紅燈安全空間：+3.80%" in field[1]
    assert "目前 MDD 等級：黃燈降檔 首段 20 股・2 槽" in field[1]

    yellow = create_mdd_yellow_embed(
        reading(-0.102),
        field,
        profile=REGIME_PROFILE_AGGRESSIVE,
        entry_profile=REGIME_PROFILE_AGGRESSIVE,
    )
    text = yellow.description or ""
    assert "已觸及 -10.0% 黃燈門檻" in text
    assert (
        "核心底倉（SPY／QQQ）減半轉泊 BOXX，通道 4 既有部位立即清倉轉泊 BOXX。" in text
    )
    assert "由 40 股降為 20 股（慢牛豁免同為 20 股；三段合計一手 100 股）" in text
    assert "槽位由 8 降為 2" in text

    red = create_mdd_red_embed(
        reading(-0.141), UNTIL, [], field, profile=REGIME_PROFILE_AGGRESSIVE
    )
    text = red.description or ""
    assert "已觸及 -14.0% 紅燈門檻" in text
    assert "積極模式強制退回保守模式並轉泊 100% BOXX，靜默鎖定 3 個交易日。" in text
    assert "回升至 -14.0% 以上才重新武裝" in text
    assert "-9.0%" not in text


def test_guard_and_entry_profiles_can_diverge() -> None:
    embed = create_mdd_yellow_embed(
        reading(-0.102),
        (g.MDD_FIELD_NAME, "值", False),
        profile=REGIME_PROFILE_AGGRESSIVE,
        entry_profile=REGIME_PROFILE_CONSERVATIVE,
    )
    text = embed.description or ""
    assert "已觸及 -10.0% 黃燈門檻" in text
    assert "由 30 股降為 15 股（慢牛豁免同為 15 股；三段合計一手 100 股）" in text
    assert "槽位由 2 降為 1" in text


def test_yellow_label_only_affects_yellow() -> None:
    label = "黃燈降檔 首段 20 股・2 槽"
    assert g.mdd_level_label(view(g.STATE_NORMAL), yellow_label=label) == "正常"
    assert g.mdd_level_label(view(g.STATE_YELLOW), yellow_label=label) == label
    assert (
        g.mdd_level_label(view(g.STATE_RED), yellow_label=label)
        == "紅燈鎖定（剩 2 個交易日）"
    )
