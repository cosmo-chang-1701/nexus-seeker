from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Optional

import pytest

from cogs.embed_builders.push_engine_embeds import (
    build_push_p0_embed,
    build_push_p1_embed,
    build_push_p2_embed,
    build_push_schedule_embed,
)
from market_analysis.push_engine import long_call_cards as m
from market_analysis.push_engine.card_payload import (
    CardRefused,
    P0CardPayload,
    P2CardPayload,
)
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.long_call_contract_screen import (
    LongCallCandidate,
    LongCallPick,
)
from market_analysis.push_engine.long_call_exits import (
    Action,
    LongCallExitDecision,
    LongCallPositionInputs,
    evaluate_long_call_exit,
    next_first_round_window,
)

NOW = datetime(2026, 1, 5, 10, 47, tzinfo=ET_TZ)
CONTRACT = "NVDA 2026-04-17 C150"


def _pick() -> LongCallPick:
    candidate = LongCallCandidate(
        expiry=date(2026, 4, 17),
        strike=150.0,
        opt_type="CALL",
        delta=0.55,
        bid=9.8,
        ask=10.0,
    )
    return LongCallPick(candidate, 102, 2, 2000.0, reason="選定理由測試")


def _entry(
    pick: Optional[LongCallPick] = None,
    *,
    nav: float = 100_000.0,
    invalidation_line: float = 130.0,
) -> m.P1CardPayload:
    return m.build_long_call_entry_card(
        pick or _pick(),
        symbol="nvda",
        generated_at=NOW,
        nav=nav,
        invalidation_line=invalidation_line,
        line_source="Gamma Flip",
        ceiling=160.0,
        ceiling_basis="DTE≥5 CallWall",
        quoted_at=NOW,
    )


def _decision(
    action: Action = "CLOSE_ALL", contracts: int = 2, schedule: bool = False
) -> LongCallExitDecision:
    return LongCallExitDecision(action, contracts, ("測試理由",), schedule)


def test_entry_card_contents() -> None:
    card = _entry()
    text = "\n".join(card.items)
    for part in (
        CONTRACT,
        "2 口",
        "限價 $10.00",
        "$2,000.00",
        "NAV 2.00%",
        "失效線 $130.00（Gamma Flip）",
        "DTE≥5 CallWall",
        "選定理由測試",
        "出場規則",
        m.REGISTRATION_NOTE,
        m.QUOTA_NOTE,
    ):
        assert part in text
    for banned in ("BOXX", "融資", "加碼", "攤平", "價差單"):
        assert banned not in text
    embed = build_push_p1_embed(card)
    assert len(embed.fields) == 6
    # 欄位值未被截斷
    assert [f.value for f in embed.fields] == list(card.items)


@pytest.mark.parametrize("ask", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_entry_refuses_bad_price(ask: Optional[float]) -> None:
    pick = _pick()
    with pytest.raises(CardRefused):
        _entry(replace(pick, candidate=replace(pick.candidate, ask=ask)))


def test_entry_refuses_zero_contracts_and_bad_inputs() -> None:
    with pytest.raises(CardRefused):
        _entry(replace(_pick(), contracts=0))
    with pytest.raises(CardRefused):
        _entry(nav=float("nan"))
    with pytest.raises(CardRefused):
        _entry(invalidation_line=0.0)


@pytest.mark.parametrize(
    "now,et_day,utc8",
    [
        (datetime(2026, 1, 5, 11, 0, tzinfo=ET_TZ), "2026-01-06", "23:00"),
        (datetime(2026, 7, 6, 11, 0, tzinfo=ET_TZ), "2026-07-07", "22:00"),
    ],
)
def test_exit_card_schedule_utc8(now: datetime, et_day: str, utc8: str) -> None:
    window = next_first_round_window(now, lambda d: d.weekday() < 5)
    card = m.build_long_call_exit_card(
        _decision(schedule=True),
        contract=CONTRACT,
        generated_at=now,
        schedule_window=window,
    )
    assert isinstance(card, P0CardPayload)
    line = card.lines[1]
    assert f"{et_day} 10:00–10:15 ET" in line
    assert f"{et_day} {utc8} UTC+8" in line
    assert build_push_p0_embed(card).description


def test_exit_card_short_call_warning_is_first_line() -> None:
    card = m.build_long_call_exit_card(
        _decision(), contract=CONTRACT, generated_at=NOW, has_short_call=True
    )
    assert isinstance(card, P0CardPayload)
    description = build_push_p0_embed(card).description
    assert description is not None
    assert m.SHORT_CALL_WARNING in description.splitlines()[0]


def test_exit_card_remind_only_is_p2() -> None:
    card = m.build_long_call_exit_card(
        _decision("CLOSE_HALF", 1),
        contract=CONTRACT,
        generated_at=NOW,
        has_short_call=True,
        remind_only=True,
    )
    assert isinstance(card, P2CardPayload)
    assert card.lines[0] == m.SHORT_CALL_WARNING
    assert "分批平倉" in card.lines[2]
    assert build_push_p2_embed(card).description


def test_unknown_contracts_close_all_still_issues() -> None:
    card = m.build_long_call_exit_card(
        _decision(contracts=0), contract=CONTRACT, generated_at=NOW
    )
    assert isinstance(card, P0CardPayload)
    assert m.CONFIRM_CONTRACTS_NOTE in card.lines[0]
    action = m.build_long_call_action_card(
        stage="EXECUTE",
        contract=CONTRACT,
        action="CLOSE_ALL",
        contracts_to_close=0,
        generated_at=NOW,
    )
    assert m.CONFIRM_CONTRACTS_NOTE in action.lines[0]


@pytest.mark.parametrize(
    "action,contracts",
    [("HOLD", 1), ("UNKNOWN", 1), ("CLOSE_HALF", 0), ("CLOSE_ALL", -1)],
)
def test_exit_and_action_refuse(action: Action, contracts: int) -> None:
    with pytest.raises(CardRefused):
        m.build_long_call_exit_card(
            _decision(action, contracts), contract=CONTRACT, generated_at=NOW
        )
    with pytest.raises(CardRefused):
        m.build_long_call_action_card(
            stage="REMINDER",
            contract=CONTRACT,
            action=action,
            contracts_to_close=contracts,
            generated_at=NOW,
        )


@pytest.mark.parametrize(
    "stage,label", [("REMINDER", "排程提醒"), ("EXECUTE", "排程執行")]
)
def test_action_card_labels(stage: m.LongCallActionStage, label: str) -> None:
    card = m.build_long_call_action_card(
        stage=stage,
        contract=CONTRACT,
        action="CLOSE_ALL",
        contracts_to_close=2,
        generated_at=NOW,
        has_short_call=True,
    )
    assert label in card.title
    assert card.lines[0] == m.SHORT_CALL_WARNING
    assert build_push_schedule_embed(card).description


def test_notice_card_truncates_rows() -> None:
    rows = [(f"SYM{i}", ("收盤價", "DTE")) for i in range(13)]
    card = m.build_long_call_notice_card(rows, NOW)
    assert card.lines[0] == "SYM0：缺少 收盤價、DTE"
    assert "其餘 3 筆未列出" in card.lines
    assert not any("SYM10" in line for line in card.lines)
    assert build_push_p2_embed(card).description
    short = m.build_long_call_notice_card(rows[:10], NOW)
    assert not any("其餘" in line for line in short.lines)
    with pytest.raises(CardRefused):
        m.build_long_call_notice_card([], NOW)


def test_unknown_contracts_real_decision_has_no_zero_text() -> None:
    decision = evaluate_long_call_exit(
        LongCallPositionInputs(
            entry_premium=10.0,
            mark_premium=5.0,
            contracts=None,
            dte=90,
            rth_close=None,
            invalidation_line=None,
            call_wall=None,
            spot=None,
            max_pain=None,
            d_momentum=None,
            partial_taken=False,
        )
    )
    assert decision.action == "CLOSE_ALL"
    assert any("0 口" in r for r in decision.reasons)
    exit_card = m.build_long_call_exit_card(
        decision, contract=CONTRACT, generated_at=NOW
    )
    remind = m.build_long_call_exit_card(
        decision, contract=CONTRACT, generated_at=NOW, remind_only=True
    )
    action = m.build_long_call_action_card(
        stage="EXECUTE",
        contract=CONTRACT,
        action=decision.action,
        contracts_to_close=decision.contracts_to_close,
        generated_at=NOW,
        reasons=decision.reasons,
    )
    assert isinstance(exit_card, P0CardPayload)
    assert isinstance(remind, P2CardPayload)
    for lines in (exit_card.lines, remind.lines, action.lines):
        text = "\n".join(lines)
        assert "0 口" not in text
        assert m.CONFIRM_CONTRACTS_NOTE in text
        assert "理由：硬停損" in text
        assert "備註：結構失效" in text
        assert not any(line.startswith("理由") and "無法判定" in line for line in lines)


def test_remind_only_scheduled_decision_is_advice_only() -> None:
    reason = "硬停損：權利金損益 -45.0% ≤ -40%，排入次日首輪窗全數出場"
    card = m.build_long_call_exit_card(
        LongCallExitDecision("CLOSE_ALL", 2, (reason,), True),
        contract=CONTRACT,
        generated_at=NOW,
        remind_only=True,
    )
    assert isinstance(card, P2CardPayload)
    text = "\n".join(card.lines)
    assert card.lines[0] == m.REMIND_ONLY_NOTE
    assert "建議動作：" in text
    assert "建議時點：次一交易日" in text
    assert "請於" not in text
    assert "排入" not in text
    assert "建議全數出場" in text


def test_scheduled_exit_without_window_lists_both_utc8_times() -> None:
    card = m.build_long_call_exit_card(
        _decision(schedule=True), contract=CONTRACT, generated_at=NOW
    )
    assert isinstance(card, P0CardPayload)
    assert "次一交易日 10:00–10:15 ET" in card.lines[1]
    assert "冬令 23:00–23:15／夏令 22:00–22:15" in card.lines[1]


@pytest.mark.parametrize("stage", ["REMINDER", "EXECUTE"])
@pytest.mark.parametrize(
    "now,utc8",
    [
        (datetime(2026, 1, 6, 9, 55, tzinfo=ET_TZ), "2026-01-06 23:00 UTC+8"),
        (datetime(2026, 7, 7, 9, 55, tzinfo=ET_TZ), "2026-07-07 22:00 UTC+8"),
    ],
)
def test_action_card_utc8(
    stage: m.LongCallActionStage, now: datetime, utc8: str
) -> None:
    card = m.build_long_call_action_card(
        stage=stage,
        contract=CONTRACT,
        action="CLOSE_ALL",
        contracts_to_close=1,
        generated_at=now,
    )
    assert utc8 in card.lines[1]


def test_action_card_refuses_unknown_stage() -> None:
    with pytest.raises(CardRefused):
        m.build_long_call_action_card(
            stage="LATER",  # type: ignore[arg-type]
            contract=CONTRACT,
            action="CLOSE_ALL",
            contracts_to_close=1,
            generated_at=NOW,
        )
