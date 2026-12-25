"""待發送通知寫入失敗必須回報「未入列」，不得燒掉去重旗標。"""

import asyncio
from collections import deque
from datetime import timedelta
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
    monkeypatch.setattr(bot_module, "DM_OUTBOX_RETRY_SECONDS", 0.0)


def _bot() -> Any:
    bot = bot_module.NexusBot.__new__(bot_module.NexusBot)
    bot._is_leader_instance = True
    bot.message_signal = MagicMock()
    bot._dm_outbox = deque()
    bot._dm_outbox_lock = asyncio.Lock()
    bot._dm_outbox_task = None
    return bot


def _embed() -> discord.Embed:
    return discord.Embed(title="t", description="d")


def test_add_pending_notification_raises_on_write_failure() -> None:
    with patch("database.notifications.execute_write", side_effect=OSError("disk")):
        with pytest.raises(OSError):
            add_pending_notification(1, "x", None)


@pytest.mark.asyncio
async def test_persistent_failure_is_retried_until_written(db_conn: Any) -> None:
    bot = _bot()
    effects = [OSError("disk")] * 5 + [None]
    with patch("bot.add_pending_notification", side_effect=effects) as add:
        sent = await notify(
            bot, 8001, "alpha_wti_oil", embed=_embed(), dedup_key="wti_alert_8001_a"
        )
        assert sent is True
        await asyncio.wait_for(bot._dm_outbox_task, timeout=5)
    assert add.call_count == 6
    assert "延遲補送" in add.call_args.args[1]
    assert not bot._dm_outbox
    bot.message_signal.set.assert_called()


@pytest.mark.asyncio
async def test_full_outbox_returns_false_and_keeps_flag_unset(
    db_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bot_module, "DM_OUTBOX_MAX_ITEMS", 0)
    bot = _bot()
    with patch("bot.add_pending_notification", side_effect=OSError("disk")):
        sent = await notify(
            bot, 8005, "alpha_wti_oil", embed=_embed(), dedup_key="wti_alert_8005_a"
        )
    assert sent is False
    assert database.get_kv_cache("wti_alert_8005_a") is None


@pytest.mark.asyncio
async def test_stale_item_is_dropped_next_day() -> None:
    bot = _bot()
    yesterday = bot_module._et_now() - timedelta(days=1)
    bot._dm_outbox.append((yesterday, 1, None, {}))
    with patch("bot.add_pending_notification") as add:
        await bot._flush_dm_outbox()
    add.assert_not_called()
    assert not bot._dm_outbox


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
async def test_long_message_defers_only_the_failed_chunk() -> None:
    bot = _bot()
    effects = [None] + [OSError("x")] * 3 + [None] * 5
    with patch("bot.add_pending_notification", side_effect=effects):
        assert await bot.queue_dm(1, message="a\n" * 5000) is True
        assert len(bot._dm_outbox) == 1
        await asyncio.wait_for(bot._dm_outbox_task, timeout=5)
    assert not bot._dm_outbox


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
