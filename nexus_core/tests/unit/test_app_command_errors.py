"""app command 全域錯誤處理：互動逾時只記 WARNING，其餘維持 ERROR。"""

import logging
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from discord import app_commands

from bot import NexusBot
from cogs.app_command_errors import (
    interaction_age_seconds,
    is_expired_interaction_error,
    make_app_command_error_handler,
)
from tests.unit.network_guard import NetworkGuard


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    guard = NetworkGuard()
    guard.install(monkeypatch)
    yield guard
    guard.assert_clean()


def _http_error(cls: type[discord.HTTPException], code: int) -> discord.HTTPException:
    err = cls(MagicMock(status=404), "boom")
    err.code = code
    return err


def _invoke_error(inner: Exception) -> app_commands.CommandInvokeError:
    cmd: Any = MagicMock()
    cmd.qualified_name = "x"
    return app_commands.CommandInvokeError(cmd, inner)


def _interaction() -> MagicMock:
    it = MagicMock()
    it.command.qualified_name = "x"
    it.created_at = discord.utils.utcnow() - timedelta(seconds=5)
    it.followup.send = AsyncMock()
    it.response.send_message = AsyncMock()
    it.response.defer = AsyncMock()
    it.edit_original_response = AsyncMock()
    return it


def _assert_untouched(it: MagicMock) -> None:
    it.followup.send.assert_not_awaited()
    it.response.send_message.assert_not_awaited()
    it.response.defer.assert_not_awaited()
    it.edit_original_response.assert_not_awaited()


@pytest.mark.parametrize(
    "cls,code", [(discord.NotFound, 10062), (discord.HTTPException, 40060)]
)
@pytest.mark.asyncio
async def test_expired_interaction_logs_single_warning(
    cls: type[discord.HTTPException], code: int, caplog: pytest.LogCaptureFixture
) -> None:
    handler = make_app_command_error_handler(lambda: 0.123)
    it = _interaction()
    with caplog.at_level(logging.DEBUG, logger="cogs.app_command_errors"):
        await handler(it, _invoke_error(_http_error(cls, code)))
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    msg = caplog.records[0].getMessage()
    assert "/x" in msg and str(code) in msg
    assert "5." in msg  # 互動年齡秒數
    assert "123 ms" in msg
    _assert_untouched(it)


@pytest.mark.asyncio
async def test_other_exception_logs_error_with_exc_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler = make_app_command_error_handler(lambda: 0.1)
    it = _interaction()
    err = _invoke_error(ValueError("bad"))
    with caplog.at_level(logging.DEBUG, logger="cogs.app_command_errors"):
        await handler(it, err)
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert caplog.records[0].exc_info is not None
    _assert_untouched(it)


@pytest.mark.parametrize("latency", [float("inf"), float("nan")])
@pytest.mark.asyncio
async def test_non_finite_latency_does_not_raise(
    latency: float, caplog: pytest.LogCaptureFixture
) -> None:
    handler = make_app_command_error_handler(lambda: latency)
    with caplog.at_level(logging.DEBUG, logger="cogs.app_command_errors"):
        await handler(
            _interaction(), _invoke_error(_http_error(discord.NotFound, 10062))
        )
    assert "未知" in caplog.records[0].getMessage()


def test_is_expired_other_codes_and_unwrapped() -> None:
    assert is_expired_interaction_error(_http_error(discord.NotFound, 10062)) == 10062
    assert is_expired_interaction_error(_http_error(discord.NotFound, 10008)) is None
    assert (
        is_expired_interaction_error(_http_error(discord.HTTPException, 10062)) is None
    )
    assert is_expired_interaction_error(ValueError("x")) is None


def test_interaction_age_seconds_guards() -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert interaction_age_seconds(now - timedelta(seconds=4), now) == 4.0
    assert interaction_age_seconds(None, now) is None
    assert interaction_age_seconds(now, None) is None
    naive = datetime(2026, 1, 1)
    assert interaction_age_seconds(naive, now) is None


def test_nexus_bot_registers_handler_on_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(NexusBot, "_instance", NexusBot._instance)
    tree: Any = MagicMock()
    with patch("discord.Intents.default"), patch(
        "discord.ext.commands.Bot.__init__", return_value=None
    ), patch.object(NexusBot, "tree", new_callable=PropertyMock, return_value=tree):
        NexusBot()
    tree.error.assert_called_once()
    handler = tree.error.call_args.args[0]
    assert handler.__name__ == "on_app_command_error"


@pytest.mark.asyncio
async def test_real_nexus_bot_tree_on_error_is_handler(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不 patch Bot.__init__／tree：真實 CommandTree.error 的檢查也要通過。"""
    monkeypatch.setattr(NexusBot, "_instance", NexusBot._instance)
    bot = NexusBot()
    try:
        assert bot.tree.on_error.__name__ == "on_app_command_error"
        it = _interaction()
        with caplog.at_level(logging.DEBUG, logger="cogs.app_command_errors"):
            await bot.tree.on_error(
                it, _invoke_error(_http_error(discord.NotFound, 10062))
            )
        mine = [r for r in caplog.records if r.name == "cogs.app_command_errors"]
        assert [r.levelno for r in mine] == [logging.WARNING]
        _assert_untouched(it)
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_command_with_own_error_handler_is_not_logged_twice(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler = make_app_command_error_handler(lambda: 0.1)
    it = _interaction()
    it.command._has_any_error_handlers.return_value = True
    with caplog.at_level(logging.DEBUG, logger="cogs.app_command_errors"):
        await handler(it, _invoke_error(ValueError("bad")))
        assert caplog.records == []
        await handler(it, _invoke_error(_http_error(discord.NotFound, 10062)))
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
