"""單元測試：/settings 盤中背景掃描排程子面板 (IntradayScannersSelectView) 與 UI 限制。"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import pytest

import database
from cogs.embed_builders.settings_embeds import create_account_settings_embed
from cogs.settings_ui import (
    _SETTINGS_LOAD_FAILED_MESSAGE,
    SETTINGS_LABELS,
    AccountSettingsView,
    IntradayScannersSelectView,
)
from database.intraday_scanner_registry import (
    ALL_INTRADAY_SCANNER_KEYS,
    INTRADAY_SCANNERS,
)
from database.user_settings import UserContext

_UID = 206001


@pytest.fixture(autouse=True)
def _clean(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.execute(
        "DELETE FROM user_intraday_scanner_settings WHERE user_id = ?", (_UID,)
    )
    db_conn.commit()


def _select_item(view: IntradayScannersSelectView) -> discord.ui.Select[Any]:
    item = next(
        c
        for c in view.children
        if isinstance(c, discord.ui.Select)
        and c.custom_id == "select_intraday_scanners"
    )
    return item


def _button_item(
    view: IntradayScannersSelectView, custom_id: str
) -> discord.ui.Button[Any]:
    item = next(
        c
        for c in view.children
        if isinstance(c, discord.ui.Button) and c.custom_id == custom_id
    )
    return item


@pytest.mark.asyncio
async def test_selecting_intraday_scanners_opens_subview_with_defaults(
    db_conn: Any,
) -> None:
    """從 AccountSettingsView 選擇 intraday_scanners 應開啟子面板且預設全勾選。"""
    parent = AccountSettingsView(_UID)
    interaction = AsyncMock()
    interaction.user.id = _UID
    interaction.data = {"values": ["intraday_scanners"]}

    await parent.on_select_callback(interaction)

    interaction.response.edit_message.assert_awaited_once()
    kwargs = interaction.response.edit_message.call_args.kwargs
    subview = kwargs["view"]
    embed = kwargs["embed"]
    assert isinstance(subview, IntradayScannersSelectView)
    assert subview.parent_view is parent
    assert "盤中背景掃描排程設定" in str(embed.title)
    assert "🟢 全開 (10/10)" in str(embed.description)

    select = _select_item(subview)
    assert select.min_values == 0
    assert select.max_values == len(INTRADAY_SCANNERS)
    assert len(select.options) == 10
    assert [opt.value for opt in select.options] == list(ALL_INTRADAY_SCANNER_KEYS)
    assert all(opt.default is True for opt in select.options)

    assert _button_item(subview, "btn_intraday_enable_all").label == "🟢 全部開啟"
    assert _button_item(subview, "btn_intraday_disable_all").label == "🔴 全部關閉"
    assert _button_item(subview, "btn_intraday_back").label == "⬅️ 返回帳戶設定"


@pytest.mark.asyncio
async def test_multiselect_submit_updates_db_and_rerenders(db_conn: Any) -> None:
    """多選送出時，勾選者開啟、未勾選者關閉並即時更新子面板 Embed。"""
    parent = AccountSettingsView(_UID)
    subview = IntradayScannersSelectView(_UID, parent_view=parent)

    kept = ["market_macro_ddp", "push_engine", "hedge_monitor"]
    interaction = AsyncMock()
    interaction.data = {"values": kept}

    await subview.on_select_callback(interaction)

    settings = database.get_user_intraday_scanner_settings(_UID)
    for key in ALL_INTRADAY_SCANNER_KEYS:
        assert settings[key] is (key in kept)

    interaction.response.edit_message.assert_awaited_once()
    kwargs = interaction.response.edit_message.call_args.kwargs
    embed = kwargs["embed"]
    assert "🟡 3/10 開啟（已關閉 7 項）" in str(embed.description)
    field_text = "\n".join(str(f.value) for f in embed.fields)
    assert "🟢 **🕒 15分大盤總經與 DDP 掃描**" in field_text
    assert "🔴 **👻 30分虛擬交易室 (VTR) 巡檢**" in field_text

    select = _select_item(subview)
    defaults_by_key = {opt.value: opt.default for opt in select.options}
    assert all(defaults_by_key[k] is (k in kept) for k in ALL_INTRADAY_SCANNER_KEYS)

    # 全部取消勾選（空陣列）也必須合法將 10 項全數關閉
    clear_interaction = AsyncMock()
    clear_interaction.data = {"values": []}
    await subview.on_select_callback(clear_interaction)
    assert all(
        v is False for v in database.get_user_intraday_scanner_settings(_UID).values()
    )


@pytest.mark.asyncio
async def test_enable_all_and_disable_all_buttons(db_conn: Any) -> None:
    """全部關閉與全部開啟按鈕應原子更新所有 10 個排程並重繪子面板。"""
    parent = AccountSettingsView(_UID)
    subview = IntradayScannersSelectView(_UID, parent_view=parent)

    disable_interaction = AsyncMock()
    await subview.on_disable_all(disable_interaction)

    settings_off = database.get_user_intraday_scanner_settings(_UID)
    assert all(v is False for v in settings_off.values())
    disable_embed = disable_interaction.response.edit_message.call_args.kwargs["embed"]
    assert "🔴 全部關閉 (0/10)" in str(disable_embed.description)
    assert all(opt.default is False for opt in _select_item(subview).options)

    enable_interaction = AsyncMock()
    await subview.on_enable_all(enable_interaction)

    settings_on = database.get_user_intraday_scanner_settings(_UID)
    assert all(v is True for v in settings_on.values())
    enable_embed = enable_interaction.response.edit_message.call_args.kwargs["embed"]
    assert "🟢 全開 (10/10)" in str(enable_embed.description)
    assert all(opt.default is True for opt in _select_item(subview).options)


@pytest.mark.asyncio
async def test_back_button_refreshes_parent_account_settings_view(
    db_conn: Any,
) -> None:
    """返回帳戶設定應刷新父面板選項摘要與 Core Settings Embed。"""
    parent = AccountSettingsView(_UID)
    subview = IntradayScannersSelectView(_UID, parent_view=parent)

    await subview.on_select_callback(
        AsyncMock(data={"values": ["push_engine", "vtr_monitor"]})
    )

    back_interaction = AsyncMock()
    await subview.on_back(back_interaction)

    back_interaction.response.edit_message.assert_awaited_once()
    kwargs = back_interaction.response.edit_message.call_args.kwargs
    assert kwargs["view"] is parent
    parent_embed = kwargs["embed"]
    core_value = str(parent_embed.fields[0].value)
    assert "🛰️ **盤中背景掃描排程**: `🟡 2/10 開啟（已關閉 8 項）`" in core_value

    parent_select = parent.children[0]
    assert isinstance(parent_select, discord.ui.Select)
    scanner_opt = next(
        o for o in parent_select.options if o.value == "intraday_scanners"
    )
    assert scanner_opt.description is not None
    assert "🟡 2/10 開啟（已關閉 8 項）" in scanner_opt.description


@pytest.mark.asyncio
async def test_load_failed_blocks_writes_and_sends_ephemeral_warning(
    db_conn: Any,
) -> None:
    """UserContext.load_failed=True 時所有寫入路徑必須 fail closed。"""
    failed_ctx = UserContext(_UID, 1.0, 15.0, 0.0, 0.0, 0.0, load_failed=True)
    parent = AccountSettingsView(_UID)

    with patch("database.get_full_user_context", return_value=failed_ctx):
        subview = IntradayScannersSelectView(_UID, parent_view=parent)

    with (
        patch("database.set_user_intraday_scanner_settings_bulk") as bulk_mock,
        patch("database.set_all_user_intraday_scanner_settings") as all_mock,
    ):
        sel_interaction = AsyncMock()
        sel_interaction.data = {"values": ["push_engine"]}
        await subview.on_select_callback(sel_interaction)

        en_interaction = AsyncMock()
        await subview.on_enable_all(en_interaction)

        dis_interaction = AsyncMock()
        await subview.on_disable_all(dis_interaction)

        bulk_mock.assert_not_called()
        all_mock.assert_not_called()
        for inter in (sel_interaction, en_interaction, dis_interaction):
            inter.response.edit_message.assert_not_called()
            inter.response.send_message.assert_awaited_once()
            assert (
                inter.response.send_message.call_args.args[0]
                == _SETTINGS_LOAD_FAILED_MESSAGE
            )
            assert inter.response.send_message.call_args.kwargs["ephemeral"] is True

    # AccountSettingsView 開啟子面板前也會擋下 load_failed=True
    with patch("database.get_full_user_context", return_value=failed_ctx):
        open_interaction = AsyncMock()
        open_interaction.data = {"values": ["intraday_scanners"]}
        await parent.on_select_callback(open_interaction)
        open_interaction.response.edit_message.assert_not_called()
        open_interaction.response.send_message.assert_awaited_once()
        assert (
            open_interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        )


def test_discord_ui_limits_and_embed_truncation(db_conn: Any) -> None:
    """驗證 Discord Select 選項數、標籤／描述 100 字元限制與 Embed 欄位 1024 字元截斷。"""
    assert len(SETTINGS_LABELS) <= 25

    parent = AccountSettingsView(_UID)
    parent_select = parent.children[0]
    assert isinstance(parent_select, discord.ui.Select)
    assert len(parent_select.options) <= 25
    for opt in parent_select.options:
        assert len(opt.label) <= 100
        assert opt.description is None or len(opt.description) <= 100

    parent_embed = parent.build_embed()
    for field in parent_embed.fields:
        assert len(str(field.value)) <= 1024

    subview = IntradayScannersSelectView(_UID, parent_view=parent)
    sub_select = _select_item(subview)
    assert len(sub_select.options) <= 25
    for opt in sub_select.options:
        assert len(opt.label) <= 100
        assert opt.description is not None and len(opt.description) <= 100

    sub_embed = subview.build_embed()
    assert len(sub_embed.fields) >= 1
    for field in sub_embed.fields:
        assert len(str(field.value)) <= 1024

    # create_account_settings_embed 超過 1024 字元時應防禦性截斷
    oversized = create_account_settings_embed(
        basic_settings=["x" * 1500],
        runway_settings=["y" * 1500],
    )
    assert len(str(oversized.fields[0].value)) == 1024
    assert len(str(oversized.fields[1].value)) == 1024
