"""正式期單檔上限開關：寫入、嚴格讀取與 /settings 切換。"""

from __future__ import annotations

import sqlite3
from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import pytest

import database
from cogs.terminal import SETTINGS_LABELS, AccountSettingsView
from database.user_settings import get_formal_single_name_cap_strict

_UID = 116001
_KEY = "formal_single_name_cap"
_LABEL = "🔓 正式期單檔上限 33%"


@pytest.fixture(autouse=True)
def _clean(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM user_settings")
    db_conn.commit()


def _store(db_conn: Any, stored: object) -> None:
    database.upsert_user_config(_UID, risk_limit=15.0)
    db_conn.execute(
        "UPDATE user_settings SET formal_single_name_cap = ? WHERE user_id = ?",
        (stored, _UID),
    )
    db_conn.commit()


def _option_text(view: AccountSettingsView) -> str:
    select = view.children[0]
    assert isinstance(select, discord.ui.Select)
    option = next(o for o in select.options if o.value == _KEY)
    assert option.label == _LABEL
    description = str(option.description)
    assert "16% 以內" in description  # 100 字截斷後仍完整
    return description


def _embed_line(view: AccountSettingsView) -> str:
    value = str(view.build_embed().fields[0].value)
    assert len(value) <= 1024
    line = next(x for x in value.split("\n") if "正式期單檔上限" in x)
    assert "回撤 ≤16%" in line
    return line


def _interaction() -> AsyncMock:
    interaction = AsyncMock()
    interaction.data = {"values": [_KEY]}
    return interaction


def test_missing_row_and_null_read_as_off() -> None:
    assert get_formal_single_name_cap_strict(_UID) is False
    assert database.upsert_user_config(_UID, risk_limit=15.0)
    assert get_formal_single_name_cap_strict(_UID) is False


@pytest.mark.parametrize(
    "value,expected", [(True, True), (1, True), (False, False), (0, False)]
)
def test_accepted_values(value: object, expected: bool) -> None:
    assert database.upsert_user_config(_UID, formal_single_name_cap=value)
    assert get_formal_single_name_cap_strict(_UID) is expected


@pytest.mark.parametrize("value", [2, -1, 0.0, 1.0, "1", "off", None])
def test_invalid_write_keeps_stored_value(value: object) -> None:
    assert database.upsert_user_config(_UID, formal_single_name_cap=True)
    database.upsert_user_config(_UID, formal_single_name_cap=value)
    assert get_formal_single_name_cap_strict(_UID) is True


@pytest.mark.parametrize("stored", [2, -1, 0.5, "x"])
def test_corrupt_stored_value_raises(db_conn: Any, stored: object) -> None:
    _store(db_conn, stored)
    with pytest.raises(ValueError):
        get_formal_single_name_cap_strict(_UID)


def test_db_error_propagates() -> None:
    with patch(
        "database.user_settings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            get_formal_single_name_cap_strict(_UID)


@pytest.mark.asyncio
async def test_toggle_on_then_off_persists(db_conn: Any) -> None:
    view = AccountSettingsView(_UID)
    assert "目前: 關閉" in _option_text(view)
    assert "`關閉`" in _embed_line(view)
    for expected, text in ((True, "開啟"), (False, "關閉")):
        interaction = _interaction()
        await view.on_select_callback(interaction)
        assert get_formal_single_name_cap_strict(_UID) is expected
        interaction.response.edit_message.assert_called_once()
        interaction.response.send_message.assert_not_called()
        assert f"目前: {text}" in _option_text(view)
        assert f"`{text}`" in _embed_line(view)


@pytest.mark.asyncio
async def test_read_failure_writes_nothing(db_conn: Any) -> None:
    _store(db_conn, 7)
    view = AccountSettingsView(_UID)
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
    view = AccountSettingsView(_UID)
    interaction = _interaction()
    with patch.object(database, "upsert_user_config", return_value=reported):
        await view.on_select_callback(interaction)
    interaction.response.edit_message.assert_not_called()
    message = interaction.response.send_message.call_args[0][0]
    assert "正式期單檔上限設定未儲存" in message
    assert get_formal_single_name_cap_strict(_UID) is False


def test_label_count_within_discord_limit() -> None:
    assert _KEY in SETTINGS_LABELS
    assert len(SETTINGS_LABELS) <= 25
