"""逃生閥通知卡片。"""

import pytest

from cogs.embed_builders.alert_embeds.escape_valve_alerts import (
    CARD_EVENTS,
    create_escape_valve_embed,
)
from market_analysis import escape_valve as ev


def test_card_events_cover_every_valve_event() -> None:
    assert CARD_EVENTS == {
        ev.EVENT_ENTER_COOLDOWN,
        ev.EVENT_HY_OAS_ESCALATION,
        ev.EVENT_P0_RED_CLEAR,
        ev.EVENT_ENTER_STAGE_1,
        ev.EVENT_P0_REVERT,
        ev.EVENT_UNLOCKED,
    }


@pytest.mark.parametrize("event", sorted(CARD_EVENTS))
def test_cards_state_limits_without_sell_instruction(event: str) -> None:
    embed = create_escape_valve_embed(
        event, "" if event == ev.EVENT_UNLOCKED else "[測試標頭]"
    )
    text = f"{embed.title}\n{embed.description}"
    assert "照常" in text
    if event == ev.EVENT_UNLOCKED:
        assert "[極端防禦逃生閥｜已解除]" in text
    else:
        assert "[測試標頭]" in text and "暫停" in text
    for word in ("賣出", "平倉", "清空", "清倉", "減碼", "轉回"):
        assert word not in text
