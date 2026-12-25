"""/settings 的戰術緩衝開關。"""

from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import pytest

import database
from cogs.terminal import SETTINGS_LABELS, AccountSettingsView
from database.user_settings import get_tactical_buffer_strict

UID = 990100


@pytest.fixture(autouse=True)
def clean_db(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM user_settings")
    db_conn.commit()


def _option_text(view: AccountSettingsView) -> str:
    select = view.children[0]
    assert isinstance(select, discord.ui.Select)
    option = next(o for o in select.options if o.value == "tactical_buffer")
    assert option.label == "🛟 戰術緩衝"
    return str(option.description)


def _embed_line(view: AccountSettingsView) -> str:
    value = str(view.build_embed().fields[0].value)
    assert len(value) < 1024
    return next(line for line in value.split("\n") if "戰術緩衝" in line)


def _interaction() -> AsyncMock:
    interaction = AsyncMock()
    interaction.data = {"values": ["tactical_buffer"]}
    return interaction


def test_default_shows_off(db_conn: Any) -> None:
    view = AccountSettingsView(UID)
    assert "目前: 關閉" in _option_text(view)
    assert "`關閉`" in _embed_line(view)


@pytest.mark.asyncio
async def test_toggle_on_then_off_persists(db_conn: Any) -> None:
    view = AccountSettingsView(UID)
    for expected, text in ((True, "開啟"), (False, "關閉")):
        interaction = _interaction()
        await view.on_select_callback(interaction)
        assert get_tactical_buffer_strict(UID) is expected
        interaction.response.edit_message.assert_called_once()
        interaction.response.send_message.assert_not_called()
        assert f"目前: {text}" in _option_text(view)
        assert f"`{text}`" in _embed_line(view)


@pytest.mark.asyncio
async def test_read_failure_writes_nothing(db_conn: Any) -> None:
    database.upsert_user_config(UID, risk_limit=10.0)
    db_conn.execute(
        "UPDATE user_settings SET tactical_buffer = 7 WHERE user_id = ?", (UID,)
    )
    db_conn.commit()
    view = AccountSettingsView(UID)
    assert "目前: 讀取失敗" in _option_text(view)
    assert "`讀取失敗`" in _embed_line(view)

    interaction = _interaction()
    with patch.object(database, "upsert_user_config") as upsert:
        await view.on_select_callback(interaction)
    upsert.assert_not_called()
    interaction.response.edit_message.assert_not_called()
    assert "讀取失敗" in interaction.response.send_message.call_args[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [False, True])
async def test_write_failure_is_reported(db_conn: Any, reported: bool) -> None:
    """寫入回報失敗，或回報成功但重讀值不符，皆須告知未儲存。"""
    view = AccountSettingsView(UID)
    interaction = _interaction()
    with patch.object(database, "upsert_user_config", return_value=reported):
        await view.on_select_callback(interaction)
    interaction.response.edit_message.assert_not_called()
    assert "未儲存" in interaction.response.send_message.call_args[0][0]
    assert get_tactical_buffer_strict(UID) is False


def test_label_count_within_discord_limit() -> None:
    assert "tactical_buffer" in SETTINGS_LABELS
    assert len(SETTINGS_LABELS) <= 25
