from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

from cogs.embed_builders.wall_break_embeds import create_wall_break_t1_entry_embed
from market_analysis.hy_oas_throttle import TIER_NORMAL
from market_analysis.push_engine.correlation_caps import exempt_room
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.push_engine.position_tiers import GateDecision
from market_analysis.regime_allocation import (
    AllocationTarget,
    EntryFundingPlan,
    LegInput,
    plan_entry_funding,
)
from market_analysis.push_engine.router import Regime, RegimeDecision
from market_analysis.push_engine.silence_gate import MacroEvent, SessionContext
from market_analysis.wall_break import (
    T1EventInput,
    T1Snapshot,
    T1StructureMetrics,
    t1_structure_metrics,
)
from market_analysis.wall_break_entry import (
    T1AccountInputs,
    T1Card,
    T1EntryDecision,
    T1MarketInputs,
    T1Structure,
    build_t1_card,
    evaluate_t1_entry_gates,
    plan_t1_funding,
)
from services.account_snapshot import AccountSnapshot
from tests.unit.test_push_engine_dry_run_ch1 import ok_allocation, rotation_legs

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=ET_TZ)
SESSION = SessionContext(True, time(9, 30), time(16, 0))
# 日線停損落在 91.5% 地板，不會比任何通過寬度閘門的 15 分 K 停損緊
LOOSE_SIZING = EntrySizingInputs(1000.0, 0.01, False)


def regime(name: Regime = "A", buffer: Optional[float] = 0.5) -> RegimeDecision:
    return RegimeDecision(
        name,
        buffer,
        False,
        name == "A",
        False,
        False,
        False,
        False,
        None,
        (),
        hy_oas_tier=TIER_NORMAL,
    )


def inputs(**kw: Any) -> T1MarketInputs:
    base = T1MarketInputs(
        symbol="ABC",
        now=NOW,
        spot=100.0,
        new_call_wall=106.0,
        atr_15m=0.8,
        regime=regime(),
        momentum_w=1.0,
        momentum_3d=1.0,
        session=SESSION,
        macro_events=(),
        calendar_known=True,
        earnings_date=date(2027, 2, 1),
        earnings_read_failed=False,
        gamma_flip=95.0,
        pin_magnet=101.0,
        old_wall=99.0,
        max_pain=98.0,
        max_pain_degraded=False,
        gex_age_minutes=5.0,
        gex_is_stale=False,
        pin_status="NOT_APPLICABLE",
        ex_weekly_call_wall=None,
        monthly_expiry=None,
    )
    return replace(base, **kw)


METRICS = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
STRUCTURE = T1Structure("ABC", "2026-11-30", 99.0, METRICS)


def account(
    boxx_shares: float = 1000.0,
    boxx_price: Optional[float] = 115.0,
    floor: float = 0.40,
    **kw: Any,
) -> T1AccountInputs:
    nav = kw.get("nav", 150000.0)
    target = AllocationTarget(True, floor, 0.1, True, True, False, ())

    def fund(buy_usd: float) -> EntryFundingPlan:
        return plan_entry_funding(
            target,
            nav=nav,
            spendable_cash=0.0,
            locked_cash=0.0,
            collateral_gap_usd=0.0,
            buy_usd=buy_usd,
            boxx=LegInput("BOXX", boxx_shares, boxx_price, 0.0),
            spy=LegInput("SPY", 0.0, 600.0, 0.0),
            qqq=LegInput("QQQ", 0.0, 500.0, 0.0),
        )

    base = T1AccountInputs(
        nav=150000.0,
        symbol_held_qty=0.0,
        unknown_reasons=(),
        fund=fund,
        boxx_floor_pct=floor * 100.0,
        mdd_level="NORMAL",
        ch1_slots_used=0,
        stock_slot=GateDecision(True, "OK", "槽位可用"),
        sizing=LOOSE_SIZING,
        correlation=exempt_room(),
    )
    return replace(base, **kw)


def t1_snapshot(
    held_qty: dict[str, Optional[float]],
    nav: float = 150000.0,
    boxx_shares: float = 1000.0,
    cash: float = 0.0,
) -> AccountSnapshot:
    return AccountSnapshot(
        nav,
        boxx_shares,
        115.0,
        held_qty,
        (),
        cash=cash,
        rotation_legs=rotation_legs(115.0, boxx_shares),
        short_put_collateral=0.0,
    )


@contextmanager
def funding_sources(floor: float = 0.40) -> Iterator[None]:
    """服務層的配置目標與資金帳本假來源（下限 `floor`、帳本為空）。"""
    wes = "services.wall_break_entry_service"
    tracker = "services.core_rotation_target_tracker"
    with (
        patch(
            f"{wes}.load_entry_sizing_inputs",
            new=AsyncMock(return_value=LOOSE_SIZING),
        ),
        patch(f"{wes}.load_live_market_context", new=AsyncMock()),
        patch(
            f"{wes}.resolve_user_allocation",
            new=AsyncMock(return_value=ok_allocation(floor)),
        ),
        patch(f"{wes}.record_target_key", new=AsyncMock()),
        # 主題／板塊額度預設不受限；相關性接線另由 test_entry_correlation_wiring 驗證
        patch(
            f"{wes}.check_correlation_room",
            new=AsyncMock(return_value=exempt_room()),
        ),
        patch(
            f"{tracker}.record_funding_instruction", new=AsyncMock(return_value=True)
        ),
        patch(
            f"{tracker}.release_funding_instruction", new=AsyncMock(return_value=True)
        ),
    ):
        yield


def card_for(
    inp: Optional[T1MarketInputs] = None,
    acc: Optional[T1AccountInputs] = None,
    structure: T1Structure = STRUCTURE,
    sent: Optional[int] = 0,
    has_long_stopout_today: Optional[bool] = False,
    window_reason: Optional[str] = None,
    shared: Optional[int] = 0,
    scenario: Optional[str] = None,
) -> T1Card:
    inp = inp or inputs()
    decision = evaluate_t1_entry_gates(inp)
    funding, reasons = plan_t1_funding(decision, acc or account())
    return build_t1_card(
        structure,
        decision,
        funding,
        reasons,
        inp.now,
        sent,
        has_long_stopout_today=has_long_stopout_today,
        window_reason=window_reason,
        shared_trades_today=shared,
        cash_scenario=scenario,
    )


def card_text(card: T1Card) -> str:
    return "\n".join(
        (card.title, *card.header_lines, card.structure_title, *card.structure_lines)
        + (card.body_title, *card.body_lines, card.unlock_title or "")
        + (*card.unlock_lines, card.footer)
    )


def gate(decision: T1EntryDecision, key: str) -> Any:
    return next(g for g in decision.gates if g.key == key)


def firewall(**kw: Any) -> str:
    g = gate(evaluate_t1_entry_gates(inputs(**kw)), "firewall")
    assert not g.passed
    return "\n".join(g.lines)


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=ET_TZ)


def assert_funding_p2(acc: T1AccountInputs, expected: str) -> None:
    card = card_for(acc=acc)
    assert card.tier == "P2"
    assert any("資金閘門：" in x and expected in x for x in card.body_lines)
    assert "資金條件滿足" in card.unlock_lines[0]


def test_be_example_p2_three_locks() -> None:
    inp = inputs(
        symbol="BE",
        now=datetime(2026, 12, 2, 10, 41, tzinfo=ET_TZ),
        spot=220.21,
        new_call_wall=230.0,
        atr_15m=3.632,
        momentum_w=-40.39,
        momentum_3d=-69.27,
        macro_events=(
            MacroEvent("非農就業", datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc)),
        ),
        old_wall=180.0,
        max_pain=210.0,
    )
    structure = T1Structure(
        "BE",
        "2026-12-01",
        180.0,
        T1StructureMetrics(1604.0, 1413.0, 230.0, 92.9, 10.0, 9.29, 220.21),
    )
    card = card_for(inp, structure=structure)
    assert card.tier == "P2"
    assert "2026-12-02 23:41 UTC+8（美股冬令盤中）" in card.header_lines[0]
    assert len(card.body_lines) == 3 and "命中 3 項" in card.body_title
    first, second, third = card.body_lines
    assert first.startswith("├─ 1. ") and "動能斷層期" in first
    assert "大週期動能未共振：W (-40.39) 與 3D (-69.27)" in second
    assert third.startswith("└─ 3. ")
    for part in ("空間 +4.45%", "2.5×ATR₁₅ₘ 停損需 $9.08（4.12%）"):
        assert part in third
    assert "R/R = 1.08（低於 1.50）" in third
    text = card_text(card)
    for banned in ("非農", "CSP", "Put", "回踩", "接刀", "1%–2.5%"):
        assert banned not in text


def test_p1_all_gates_pass_card_layout() -> None:
    card = card_for()
    assert card.tier == "P1" and card.unlock_title is None
    assert len(card.body_lines) == 6
    body = "\n".join(card.body_lines)
    for part in (
        "賣出 BOXX 27 股",
        "@ $100.00",
        "佔總資金 2.00%",
        "BOXX＋現金 74.7%（下限 ≥ 40%）",
        "STOP MARKET @ $98.00（寬度 -2.00%",
        "R/R = 3.00",
        "單筆最大止損 $60.00（佔總資金 0.04%）",
        "當日准入推送 0/3",
        "熔斷 0/3｜情境 未知｜通道 4 保留額度：可用",
        "同日停損鎖：無",
        "Flip $95.00（+5.26%）",
    ):
        assert part in body
    assert "（OI 1,604 → 1,413）" in card.structure_lines[0]
    assert "GEX 深度 9.29x ≥ 1.10x" in card.structure_lines[1]


def test_rr_exact_1_50_passes() -> None:
    d = evaluate_t1_entry_gates(inputs(new_call_wall=103.0))
    assert gate(d, "room_rr").passed


def test_rr_below_1_50_fails() -> None:
    d = evaluate_t1_entry_gates(inputs(new_call_wall=102.99))
    assert not gate(d, "room_rr").passed


def test_stop_width_upper_bound_8pct() -> None:
    wide = evaluate_t1_entry_gates(inputs(atr_15m=3.3, new_call_wall=130.0))
    assert not gate(wide, "stop_width").passed
    edge = evaluate_t1_entry_gates(inputs(atr_15m=3.2, new_call_wall=130.0))
    assert gate(edge, "stop_width").passed


def test_risk_floor_basis_floor_text() -> None:
    d = evaluate_t1_entry_gates(inputs(atr_15m=0.1, new_call_wall=102.0))
    assert d.risk_basis == "FLOOR"
    assert "2.0% 下限 停損需 $2.00" in gate(d, "room_rr").lines[0]


def test_regime_unknown_fail_closed() -> None:
    d = evaluate_t1_entry_gates(inputs(regime=regime("UNKNOWN", None)))
    assert gate(d, "regime").lines == ("宏觀體制未知（fail-closed）",)


def test_regime_b_blocked() -> None:
    d = evaluate_t1_entry_gates(inputs(regime=regime("B", -0.4)))
    assert "目前體制 B（SPX 緩衝 -0.40%" in gate(d, "regime").lines[0]


def test_momentum_nan_fails() -> None:
    d = evaluate_t1_entry_gates(inputs(momentum_w=float("nan")))
    assert not gate(d, "momentum").passed
    assert "W (缺值)" in gate(d, "momentum").lines[0]


def test_momentum_gap_window_blocks_and_confirmation_window_passes() -> None:
    assert "動能斷層期" in firewall(now=at(10, 20))
    assert evaluate_t1_entry_gates(inputs(now=at(11, 30))).all_passed


def test_first_round_window_blocks_winter_and_boundaries() -> None:
    text = firewall(now=at(10, 10))
    assert "首輪例行限價執行期 10:00–10:15 ET（23:00–23:15 UTC+8（冬令））" in text
    unlock = gate(evaluate_t1_entry_gates(inputs(now=at(10, 10))), "firewall").unlock
    assert "動能斷層期結束（23:15–00:30 UTC+8（冬令） 之後）" in unlock
    assert "首輪例行限價執行期" in firewall(now=at(10, 0))
    assert "首輪例行限價執行期" in firewall(
        now=datetime(2026, 12, 1, 10, 14, 59, tzinfo=ET_TZ)
    )
    assert "首輪例行限價執行期" not in firewall(now=at(10, 15))
    assert "動能斷層期" in firewall(now=at(10, 15))
    assert "動能斷層期" in firewall(now=at(10, 20))
    assert "首輪例行限價執行期" not in firewall(now=at(10, 20))


def test_first_round_window_blocks_summer() -> None:
    def summer(h: int, m: int) -> str:
        return firewall(now=datetime(2026, 7, 8, h, m, tzinfo=ET_TZ))

    text = summer(10, 10)
    assert "首輪例行限價執行期 10:00–10:15 ET（22:00–22:15 UTC+8（夏令））" in text
    d = evaluate_t1_entry_gates(inputs(now=datetime(2026, 7, 8, 10, 10, tzinfo=ET_TZ)))
    assert (
        "動能斷層期結束（22:15–23:30 UTC+8（夏令） 之後）" in gate(d, "firewall").unlock
    )
    assert "動能斷層期" in summer(10, 15)
    assert "首輪例行限價執行期" not in summer(10, 15)


def test_firewall_has_no_gap_between_09_30_and_11_30() -> None:
    labels = ("開盤點差期", "首輪例行限價執行期", "動能斷層期")
    for total in range(9 * 60 + 30, 11 * 60 + 30):
        h, m = divmod(total, 60)
        text = firewall(now=at(h, m))
        assert any(label in text for label in labels), (h, m)
    unlocked = gate(evaluate_t1_entry_gates(inputs(now=at(11, 30))), "firewall")
    after = "\n".join(unlocked.lines)
    assert not any(label in after for label in labels)


def test_open_spread_window_blocks() -> None:
    assert "開盤點差期" in firewall(now=at(9, 45))


def test_half_day_blocks() -> None:
    assert "半日市" in firewall(session=SessionContext(True, time(9, 30), time(13, 0)))


def test_macro_tier1_blackout_blocks() -> None:
    event = MacroEvent("非農就業", NOW + timedelta(hours=7))
    assert "總經 Tier-1 黑窗" in firewall(macro_events=(event,))


def test_calendar_unknown_blocks() -> None:
    assert "總經日曆未知" in firewall(calendar_known=False)


def test_earnings_within_48h_blocks() -> None:
    assert "財報隔離：距財報 2 天" in firewall(earnings_date=date(2026, 12, 3))


def test_earnings_unknown_note_only() -> None:
    inp = inputs(earnings_date=None)
    d = evaluate_t1_entry_gates(inp)
    assert d.all_passed and any("財報日未知" in n for n in d.notes)
    card = card_for(inp)
    assert card.tier == "P1"
    assert card.body_lines[4].endswith("｜財報日未知（請自行確認）")


def test_funding_nav_unknown_p2() -> None:
    assert_funding_p2(account(nav=None), "NAV")
    assert_funding_p2(account(nav=float("nan")), "NAV")


def test_funding_boxx_insufficient_p2() -> None:
    assert_funding_p2(account(boxx_shares=10.0), "BOXX 低於下限")


def test_funding_floor_breach_p2() -> None:
    assert_funding_p2(account(boxx_shares=540.0), "可改以 20 股建倉")


def test_funding_already_held_p2() -> None:
    assert_funding_p2(account(symbol_held_qty=5.0), "已持有 5 股")


def test_funding_holdings_unknown_p2() -> None:
    assert_funding_p2(account(symbol_held_qty=None), "持倉讀取失敗")


def test_funding_boxx_price_missing_p2() -> None:
    assert_funding_p2(account(boxx_price=None), "持倉股數或價格缺漏")


def test_metrics_missing_forces_p2() -> None:
    card = card_for(structure=replace(STRUCTURE, metrics=None))
    assert card.tier == "P2"
    assert "新牆重錨資料缺值" in card.structure_lines[1]
    assert any("結構數值缺失" in x for x in card.body_lines)


def test_gex_ratio_none_when_old_gex_non_positive() -> None:
    event = T1EventInput("BREAKOUT", 99.0, "CANDIDATE", 1604.0, None)
    snap = T1Snapshot(
        "2026-12-01", 100.0, 106.0, None, None, {99.0: -1.0, 106.0: 5.0}, 1413.0
    )
    metrics = t1_structure_metrics(event, snap)
    assert metrics.gex_ratio is None and metrics.old_wall_gex == -1.0
    card = card_for(structure=replace(STRUCTURE, metrics=metrics))
    assert "GEX 深度 不適用（舊牆淨 GEX ≤ 0）" in card.structure_lines[1]


def test_embed_field_lengths_within_limits() -> None:
    p1 = card_for()
    p2 = card_for(
        inputs(
            regime=regime("UNKNOWN", None),
            spot=None,
            atr_15m=None,
            momentum_w=None,
            calendar_known=False,
            gex_age_minutes=None,
            max_pain=None,
            now=at(10, 10),
            pin_status="NOISE",
        )
    )
    assert (p1.tier, p2.tier) == ("P1", "P2")
    for card, count in ((p1, 2), (p2, 3)):
        embed = create_wall_break_t1_entry_embed(card)
        assert len(embed.fields) == count
        assert embed.description == "\n".join(card.header_lines)
        assert all(len(str(f.value)) <= 1024 for f in embed.fields)
        assert all(len(str(f.name)) <= 256 for f in embed.fields)
        assert all(not f.inline for f in embed.fields)
        assert (embed.footer.text or "").endswith(card.footer)


def test_structure_invalid_spot_back_under_old_wall_p2() -> None:
    card = card_for(inputs(old_wall=101.0))
    assert card.tier == "P2"
    assert "現價 $100.00 已收回舊牆 $101.00 內" in card.body_lines[0]
    assert "命中 1 項" in card.body_title


def test_structure_invalid_wall_not_above_old_wall_p2() -> None:
    card = card_for(inputs(old_wall=100.0, new_call_wall=100.0))
    assert card.tier == "P2"
    assert "即時 CallWall $100.00 未高於舊牆 $100.00" in card.body_lines[0]


def test_structure_line_uses_live_wall() -> None:
    card = card_for(inputs(new_call_wall=108.0))
    line = card.structure_lines[1]
    assert "上移至 $108.00" in line and "結算時 9.29x" in line
    assert line.endswith("（結算時 $106.00）")
    assert "新頂牆 $108.00" in card.body_lines[5]


def test_max_pain_premium_over_15_blocks() -> None:
    assert "Max Pain 正乖離" in firewall(max_pain=80.0)


def test_max_pain_degraded_blocks() -> None:
    assert "Max Pain 資料降級" in firewall(max_pain_degraded=True)


def test_stale_gex_blocks() -> None:
    assert "使用快取資料" in firewall(gex_is_stale=True)


def test_p1_count_unknown_p2() -> None:
    card = card_for(sent=None)
    assert card.tier == "P2"
    assert "當日准入推送計數讀取失敗" in card.body_lines[0]


def test_earnings_lookup_failure_blocks_gate2() -> None:
    d = evaluate_t1_entry_gates(inputs(earnings_read_failed=True))
    g = gate(d, "firewall")
    assert g.lines == ("財報日查詢失敗，無法確認財報隔離（fail-closed）",)
    assert g.unlock == "財報日查詢恢復" and not d.all_passed


def test_earnings_lookup_failure_card_does_not_claim_pass() -> None:
    inp = inputs(earnings_date=None, earnings_read_failed=True)
    decision = evaluate_t1_entry_gates(inp)
    text = "\n".join((*decision.notes, card_text(card_for(inp))))
    assert "放行" not in text


def test_p1_count_cap_p2() -> None:
    card = card_for(sent=3)
    assert card.tier == "P2"
    assert "單日熔斷：系統今日已推送 3 張准入買點" in card.body_lines[0]


def test_shared_count_reserves_ch4_slot_by_scenario() -> None:
    assert card_for(shared=0).tier == "P1"
    a = card_for(shared=1)
    assert a.tier == "P2"
    assert "情境 A：非通道 4 上限 1 筆" in a.body_lines[0]
    assert card_for(shared=1, scenario="B").tier == "P1"
    b = card_for(shared=2, scenario="B")
    assert b.tier == "P2"
    assert "情境 B：非通道 4 上限 2 筆" in b.body_lines[0]
    assert "每日 3 筆熔斷" in card_for(shared=3, scenario="B").body_lines[0]


def test_shared_count_unknown_never_p1() -> None:
    card = card_for(shared=None)
    assert card.tier == "P2"
    assert "當日換倉計數讀取失敗" in card.body_lines[0]


def test_pin_noise_inline_on_p1() -> None:
    card = card_for(
        inputs(
            pin_status="NOISE",
            ex_weekly_call_wall=110.0,
            monthly_expiry=date(2026, 12, 18),
        )
    )
    assert card.tier == "P1"
    assert card.body_lines[5].endswith("｜Ex-Weekly 月線頂牆 $110.00（2026-12-18）")


def test_pin_unknown_inline_on_p1() -> None:
    card = card_for(inputs(pin_status="UNKNOWN"))
    assert card.tier == "P1"
    assert card.body_lines[5].endswith("｜即期釘住資料未知")


def test_stopout_today_true_blocks_p1_without_false_cap() -> None:
    card = card_for(has_long_stopout_today=True)
    assert card.tier == "P2"
    body = "\n".join(card.body_lines)
    assert "同日停損鎖：今日已觸發多單停損，暫停准入" in body
    assert "單日熔斷" not in body


def test_stopout_today_none_fail_closed_p2() -> None:
    card = card_for(has_long_stopout_today=None)
    assert card.tier == "P2"
    assert any("同日停損鎖狀態讀取失敗（fail-closed）" in x for x in card.body_lines)


def test_post_1520_window_reason_not_labeled_as_funding_and_no_reeval_hint() -> None:
    inp = inputs(now=at(15, 40))
    decision = evaluate_t1_entry_gates(inp)
    assert decision.all_passed
    card = build_t1_card(
        STRUCTURE,
        decision,
        None,
        (),
        inp.now,
        0,
        window_reason="非 T+1 當日確認期 00:30–04:20 UTC+8（冬令），不發准入指令",
    )
    assert card.tier == "P2"
    body = "\n".join(card.body_lines)
    assert "進場時窗：非 T+1 當日確認期" in body
    assert "資金閘門：" not in body
    assert "資金試算缺值" not in body
    unlock = card.unlock_lines[0]
    assert "資金條件滿足" not in unlock
    assert "已結束" in unlock and "不再自動重估" in unlock
    assert "內自動重估" not in unlock


def test_post_1520_gate_fail_unlock_states_window_ended() -> None:
    card = card_for(inputs(now=at(15, 20), momentum_w=-1.0))
    assert card.tier == "P2"
    unlock = card.unlock_lines[0]
    assert "W 與 3D 動能皆翻正" in unlock
    assert "已結束" in unlock and "不再自動重估" in unlock
    assert "內自動重估" not in unlock


def test_stock_slot_unknown_is_p2() -> None:
    assert_funding_p2(account(stock_slot=None), "全帳戶個股槽位未知(fail-closed)")


def test_stock_slot_blocked_is_p2_without_funding() -> None:
    reason = "BLOCKED: 全帳戶個股已達 8/8 硬頂"
    acc = account(stock_slot=GateDecision(False, "BLOCK_STOCK_SLOT_CAP", reason))
    assert_funding_p2(acc, "全帳戶個股已達 8/8 硬頂")
    funding, reasons = plan_t1_funding(evaluate_t1_entry_gates(inputs()), acc)
    assert funding is None and reason in reasons
