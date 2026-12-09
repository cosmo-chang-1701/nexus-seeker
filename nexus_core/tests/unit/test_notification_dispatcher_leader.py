"""notify()/notify_many() 在非 leader 實例上不得做任何 I/O、也不得燒去重旗標。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.notification_dispatcher import notify, notify_many


def _bot(is_leader: bool) -> SimpleNamespace:
    return SimpleNamespace(queue_dm=AsyncMock(), _is_leader_instance=is_leader)


@pytest.mark.asyncio
async def test_notify_follower_returns_false_without_io() -> None:
    bot = _bot(False)
    with (
        patch("database.is_notification_enabled", return_value=True) as enabled,
        patch("database.get_kv_cache", return_value=None) as get_kv,
        patch("database.save_kv_cache", new=AsyncMock()) as save_kv,
    ):
        result = await notify(
            bot, 1, "defense_hedge_advice", message="x", dedup_key="k"
        )

    assert result is False
    bot.queue_dm.assert_not_awaited()
    save_kv.assert_not_awaited()
    get_kv.assert_not_called()
    enabled.assert_not_called()


@pytest.mark.asyncio
async def test_notify_many_follower_returns_false_without_io() -> None:
    bot = _bot(False)
    with (
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new=AsyncMock()) as save_kv,
    ):
        result = await notify_many(
            bot, 1, "defense_event_calendar", [MagicMock()], dedup_key="k"
        )

    assert result is False
    bot.queue_dm.assert_not_awaited()
    save_kv.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_leader_unchanged() -> None:
    bot = _bot(True)
    with (
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_kv_cache", return_value=None),
        patch("database.save_kv_cache", new=AsyncMock()) as save_kv,
    ):
        result = await notify(
            bot, 1, "defense_hedge_advice", message="x", dedup_key="k"
        )

    assert result is True
    bot.queue_dm.assert_awaited_once()
    save_kv.assert_awaited_once_with("k", True)


@pytest.mark.asyncio
async def test_notify_mock_bot_without_flag_keeps_working() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    with patch("database.is_notification_enabled", return_value=True):
        assert await notify(bot, 1, "defense_hedge_advice", message="x") is True
    bot.queue_dm.assert_awaited_once()
