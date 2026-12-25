"""待發送通知寫入失敗必須回報「未入列」，不得燒掉去重旗標。"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot as bot_module
import database
from database.notifications import add_pending_notification
from services.notification_dispatcher import notify, notify_many


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_module, "DM_ENQUEUE_RETRY_DELAYS", (0.0, 0.0))


def _bot() -> Any:
    bot = bot_module.NexusBot.__new__(bot_module.NexusBot)
    bot._is_leader_instance = True
    bot.message_signal = MagicMock()
    return bot


def _embed() -> discord.Embed:
    return discord.Embed(title="t", description="d")


def test_add_pending_notification_raises_on_write_failure() -> None:
    with patch("database.notifications.execute_write", side_effect=OSError("disk")):
        with pytest.raises(OSError):
            add_pending_notification(1, "x", None)


@pytest.mark.asyncio
async def test_persistent_failure_returns_false_and_keeps_flag_unset(
    db_conn: Any,
) -> None:
    bot = _bot()
    with patch("bot.add_pending_notification", side_effect=OSError("disk")) as add:
        sent = await notify(
            bot, 8001, "alpha_wti_oil", embed=_embed(), dedup_key="wti_alert_8001_a"
        )
    assert sent is False
    assert add.call_count == 3
    bot.message_signal.set.assert_not_called()
    assert database.get_kv_cache("wti_alert_8001_a") is None


@pytest.mark.asyncio
async def test_transient_failure_is_retried(db_conn: Any) -> None:
    bot = _bot()
    with patch("bot.add_pending_notification", side_effect=[OSError("x"), None]) as add:
        sent = await notify(
            bot, 8002, "alpha_wti_oil", embed=_embed(), dedup_key="wti_alert_8002_a"
        )
    assert sent is True
    assert add.call_count == 2
    assert database.get_kv_cache("wti_alert_8002_a")


@pytest.mark.asyncio
async def test_timeout_is_not_retried_and_propagates(db_conn: Any) -> None:
    bot = _bot()
    with patch("bot.add_pending_notification", side_effect=TimeoutError()) as add:
        with pytest.raises(TimeoutError):
            await notify(bot, 8003, "alpha_wti_oil", embed=_embed())
    assert add.call_count == 1


@pytest.mark.asyncio
async def test_follower_queue_dm_returns_false() -> None:
    bot = _bot()
    bot._is_leader_instance = False
    assert await bot.queue_dm(1, message="x") is False


@pytest.mark.asyncio
async def test_long_message_stops_at_first_failed_chunk() -> None:
    bot = _bot()
    message = "a\n" * 5000
    with patch(
        "bot.add_pending_notification", side_effect=[None] + [OSError("x")] * 3
    ) as add:
        assert await bot.queue_dm(1, message=message) is False
    assert add.call_count == 4


@pytest.mark.asyncio
async def test_notify_many_failure_keeps_flag_unset(db_conn: Any) -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock(side_effect=[True, False])
    sent = await notify_many(
        bot,
        8004,
        "alpha_wti_oil",
        [_embed(), _embed()],
        dedup_key="wti_alert_8004_a",
    )
    assert sent is False
    assert database.get_kv_cache("wti_alert_8004_a") is None
