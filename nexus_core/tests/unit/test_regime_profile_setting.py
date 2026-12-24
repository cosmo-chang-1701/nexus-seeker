"""單元測試：/settings「體制風控模式」的持久化與 UI。"""

from __future__ import annotations

import sqlite3
from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import pytest

import database
from cogs.settings_ui import (
    REGIME_PROFILE_MODE_DESCRIPTIONS,
    SETTINGS_LABELS,
    AccountSettingsView,
    RegimeProfileModeSelect,
    RegimeProfileModeSelectView,
)
from database import user_settings
from database.user_settings import UserContext, get_regime_profile_mode_strict
from market_analysis.regime_profile import PROFILE_MODES

_UID = 105003


@pytest.fixture(autouse=True)
def _clean(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.execute("DELETE FROM regime_profile_state WHERE user_id = ?", (_UID,))
    db_conn.commit()


def _interaction(value: str) -> AsyncMock:
    interaction = AsyncMock()
    interaction.user.id = _UID
    interaction.data = {"values": [value]}
    return interaction


def _account_option(key: str) -> discord.SelectOption:
    select = AccountSettingsView(_UID).children[0]
    assert isinstance(select, discord.ui.Select)
    return next(o for o in select.options if o.value == key)


def _embed_core_field() -> str:
    value = AccountSettingsView(_UID).build_embed().fields[0].value
    assert value is not None
    return value


def test_valid_modes_match_leaf_module() -> None:
    assert user_settings._VALID_REGIME_PROFILE_MODES == frozenset(PROFILE_MODES)


def test_default_is_locked() -> None:
    assert UserContext(1, 1.0, 15.0, 0.0, 0.0, 0.0).regime_profile_mode == (
        "LOCKED_CONSERVATIVE"
    )
    assert get_regime_profile_mode_strict(_UID) == "LOCKED_CONSERVATIVE"
    assert database.get_full_user_context(_UID).regime_profile_mode == (
        "LOCKED_CONSERVATIVE"
    )


def test_write_round_trip_and_unknown_falls_back() -> None:
    assert database.upsert_user_config(_UID, regime_profile_mode="AUTO_SWITCH")
    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"
    assert database.get_full_user_context(_UID).regime_profile_mode == "AUTO_SWITCH"

    assert database.upsert_user_config(_UID, regime_profile_mode="YOLO")
    assert get_regime_profile_mode_strict(_UID) == "LOCKED_CONSERVATIVE"


@pytest.mark.parametrize("stored", [None, "YOLO"])
def test_stored_null_or_unknown_reads_as_locked(
    db_conn: Any, stored: str | None
) -> None:
    database.upsert_user_config(_UID, risk_limit=15.0)
    db_conn.execute(
        "UPDATE user_settings SET regime_profile_mode = ? WHERE user_id = ?",
        (stored, _UID),
    )
    db_conn.commit()
    assert get_regime_profile_mode_strict(_UID) == "LOCKED_CONSERVATIVE"
    assert database.get_full_user_context(_UID).regime_profile_mode == (
        "LOCKED_CONSERVATIVE"
    )


def test_load_failed_context_is_locked_and_strict_raises() -> None:
    with patch(
        "database.user_settings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        ctx = database.get_full_user_context(_UID)
        with pytest.raises(sqlite3.OperationalError):
            get_regime_profile_mode_strict(_UID)
    assert ctx.load_failed is True
    assert ctx.regime_profile_mode == "LOCKED_CONSERVATIVE"


def test_option_exists_with_distinction_text() -> None:
    option = _account_option("regime_profile_mode")
    assert option.label == "🧭 體制風控模式"
    assert option.description is not None
    assert "目前: 固定基準" in option.description
    assert "風險偏好" in option.description
    assert option.description.endswith("無關")  # 未被 100 字上限截斷
    risk = _account_option("risk_appetite").description
    assert risk is not None and risk.endswith("與體制風控模式無關")
    assert len(SETTINGS_LABELS) <= 25


@pytest.mark.asyncio
async def test_choosing_setting_opens_two_option_select() -> None:
    parent = AccountSettingsView(_UID)
    interaction = _interaction("regime_profile_mode")
    await parent.on_select_callback(interaction)

    view = interaction.response.edit_message.call_args[1]["view"]
    assert isinstance(view, RegimeProfileModeSelectView)
    select = view.children[0]
    assert isinstance(select, RegimeProfileModeSelect)
    assert [(o.value, o.label, o.default) for o in select.options] == [
        ("LOCKED_CONSERVATIVE", "固定基準", True),
        ("AUTO_SWITCH", "自動擴張", False),
    ]


@pytest.mark.asyncio
async def test_select_writes_and_returns_to_parent() -> None:
    parent = AccountSettingsView(_UID)
    select = RegimeProfileModeSelect(_UID, parent)
    interaction = _interaction("AUTO_SWITCH")
    await select.callback(interaction)

    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"
    assert interaction.response.edit_message.call_args[1]["view"] is parent


@pytest.mark.asyncio
async def test_select_refuses_write_when_load_failed() -> None:
    parent = AccountSettingsView(_UID)
    failed = UserContext(_UID, 1.0, 15.0, 0.0, 0.0, 0.0, load_failed=True)
    with patch("database.get_full_user_context", return_value=failed):
        select = RegimeProfileModeSelect(_UID, parent)
    interaction = _interaction("AUTO_SWITCH")
    with patch("database.upsert_user_config") as upsert:
        await select.callback(interaction)

    upsert.assert_not_called()
    interaction.response.edit_message.assert_not_called()
    assert interaction.response.send_message.call_args[1]["ephemeral"] is True


def test_embed_shows_effective_profile_before_first_evaluation() -> None:
    database.upsert_user_config(_UID, regime_profile_mode="AUTO_SWITCH")
    assert (
        "🧭 **體制風控模式**: 設定：自動擴張／目前生效：基準（原因：尚未評估）"
        in _embed_core_field()
    )


def test_mode_descriptions_distinguish_targets_and_decoupled_switches() -> None:
    locked = REGIME_PROFILE_MODE_DESCRIPTIONS["LOCKED_CONSERVATIVE"]
    auto = REGIME_PROFILE_MODE_DESCRIPTIONS["AUTO_SWITCH"]
    assert "10.0%" in locked and len(locked) <= 100
    assert "16.0%" in auto and "1.0%" in auto and "CC" in auto and len(auto) <= 100
