"""單元測試：/settings「體制風控模式」的持久化與 UI。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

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
import market_time
from database import user_settings
from database.regime_profile_state import load_profile_state, save_profile_state
from database.user_settings import UserContext, get_regime_profile_mode_strict
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.regime_profile import PROFILE_MODES, ProfileSelectorState
from services import downside_risk_service as dsvc
from services import escape_valve_service, regime_profile_service
from services import mdd_guard_service as svc
from services.hy_oas_service import get_hy_oas_state_strict

_UID = 105003
_DAYS = (date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3))
_MODE_READERS = (
    "services.regime_profile_service.get_regime_profile_mode_strict",
    "services.mdd_guard_service.get_regime_profile_mode_strict",
)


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


def test_default_is_automatic() -> None:
    assert UserContext(1, 1.0, 15.0, 0.0, 0.0, 0.0).regime_profile_mode == (
        "AUTO_SWITCH"
    )
    # 查無設定列
    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"
    assert database.get_full_user_context(_UID).regime_profile_mode == "AUTO_SWITCH"


def test_write_round_trip_and_unknown_falls_back() -> None:
    assert database.upsert_user_config(_UID, regime_profile_mode="LOCKED_CONSERVATIVE")
    assert get_regime_profile_mode_strict(_UID) == "LOCKED_CONSERVATIVE"
    assert database.get_full_user_context(_UID).regime_profile_mode == (
        "LOCKED_CONSERVATIVE"
    )

    assert database.upsert_user_config(_UID, regime_profile_mode="YOLO")
    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"


@pytest.mark.parametrize("stored", [None, "YOLO"])
def test_stored_null_or_unknown_reads_as_automatic(
    db_conn: Any, stored: str | None
) -> None:
    database.upsert_user_config(_UID, risk_limit=15.0)
    db_conn.execute(
        "UPDATE user_settings SET regime_profile_mode_choice = ? WHERE user_id = ?",
        (stored, _UID),
    )
    db_conn.commit()
    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"
    assert database.get_full_user_context(_UID).regime_profile_mode == "AUTO_SWITCH"


def test_old_column_is_no_longer_read(db_conn: Any) -> None:
    database.upsert_user_config(_UID, risk_limit=15.0)
    db_conn.execute(
        "UPDATE user_settings SET regime_profile_mode = 'LOCKED_CONSERVATIVE' "
        "WHERE user_id = ?",
        (_UID,),
    )
    db_conn.commit()
    assert get_regime_profile_mode_strict(_UID) == "AUTO_SWITCH"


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
    assert "目前: 自動切換（預設）" in option.description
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
        ("LOCKED_CONSERVATIVE", "固定保守", False),
        ("AUTO_SWITCH", "自動切換（預設）", True),
    ]


@pytest.mark.asyncio
async def test_select_writes_and_returns_to_parent() -> None:
    parent = AccountSettingsView(_UID)
    select = RegimeProfileModeSelect(_UID, parent)
    interaction = _interaction("LOCKED_CONSERVATIVE")
    await select.callback(interaction)

    assert get_regime_profile_mode_strict(_UID) == "LOCKED_CONSERVATIVE"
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


@pytest.mark.asyncio
async def test_select_reports_error_when_write_fails() -> None:
    parent = AccountSettingsView(_UID)
    select = RegimeProfileModeSelect(_UID, parent)
    interaction = _interaction("LOCKED_CONSERVATIVE")
    with patch("database.upsert_user_config", return_value=False):
        await select.callback(interaction)

    interaction.response.edit_message.assert_not_called()
    kwargs = interaction.response.send_message.call_args[1]
    assert kwargs["ephemeral"] is True
    assert "設定更新失敗" in (kwargs["embed"].description or "")


def test_embed_shows_effective_profile_before_first_evaluation() -> None:
    database.upsert_user_config(_UID, regime_profile_mode="AUTO_SWITCH")
    assert (
        "🧭 **體制風控模式**: 設定：自動切換（預設）／目前生效：基準（原因：尚未評估）"
        in _embed_core_field()
    )


def test_mode_descriptions_distinguish_targets_and_decoupled_switches() -> None:
    locked = REGIME_PROFILE_MODE_DESCRIPTIONS["LOCKED_CONSERVATIVE"]
    auto = REGIME_PROFILE_MODE_DESCRIPTIONS["AUTO_SWITCH"]
    assert "10.0%" in locked and len(locked) <= 100
    assert "積極紅線" in auto
    assert "16.0%" in auto and "1.0%" in auto and "CC" in auto and len(auto) <= 100


@pytest.fixture
def eod_env(db_conn: Any) -> Iterator[None]:
    """收盤作業的外部依賴：體制 A（SPX +2%）、VTS 0.9、無回撤。"""
    inputs = MarketRegimeInputs(
        regime="N",
        vix=15.0,
        vts_ratio=0.9,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=0.0,
    )
    db_conn.execute("DELETE FROM portfolio_nav_daily WHERE user_id = ?", (_UID,))
    db_conn.execute("DELETE FROM mdd_guard_state WHERE user_id = ?", (_UID,))
    db_conn.commit()
    with (
        patch.object(svc, "notify", AsyncMock(return_value=True)),
        patch.object(escape_valve_service, "run_escape_valve_eod", AsyncMock()),
        patch.object(dsvc, "get_users_with_positions", return_value=[_UID]),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
    ):
        _seed_flat_navs(db_conn)
        yield


def _seed_flat_navs(db_conn: Any) -> None:
    """全股票部位的持平 NAV 列，讓回撤讀值為 0（正常燈號）。"""
    prev: date | None = None
    for day in (date(2026, 11, 30), *_DAYS):
        payload = {
            "shares": {"AAA": 10.0},
            "closes": {"AAA": 100.0},
            "mdd": {
                "v": 1,
                "ok": True,
                "base_date": None if prev is None else prev.isoformat(),
                "returns": {} if prev is None else {"AAA": 0.0},
            },
        }
        db_conn.execute(
            "INSERT INTO portfolio_nav_daily "
            "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
            (_UID, day.isoformat(), 1000.0, json.dumps(payload)),
        )
        prev = day
    db_conn.commit()


async def _run_closes() -> list[tuple[str, int]]:
    bot = MagicMock()
    bot._is_leader_instance = True
    seen: list[tuple[str, int]] = []
    for day in _DAYS:
        await svc.run_mdd_eod_job(bot, day)
        state = load_profile_state(_UID)
        assert state is not None
        seen.append((state.entry_profile, state.upgrade_streak))
    return seen


async def _entry_name() -> str:
    _, hy_ok = await get_hy_oas_state_strict()
    assert hy_ok
    profile = await regime_profile_service.get_entry_profile(
        _UID, live_regime="A", live_unlock_aggressive_equity=True
    )
    return profile.name


@pytest.mark.asyncio
async def test_unset_choice_is_automatic_end_to_end(eod_env: None) -> None:
    # v105 舊欄位仍為預設的固定保守，不得影響結果
    database.upsert_user_config(_UID, risk_limit=15.0)
    assert await _run_closes() == [
        ("CONSERVATIVE", 1),
        ("CONSERVATIVE", 2),
        ("AGGRESSIVE", 3),
    ]


@pytest.mark.asyncio
async def test_explicit_locked_choice_stays_conservative(eod_env: None) -> None:
    database.upsert_user_config(_UID, regime_profile_mode="LOCKED_CONSERVATIVE")
    assert await _run_closes() == [("CONSERVATIVE", 0)] * 3
    assert await _entry_name() == "CONSERVATIVE"


@pytest.mark.asyncio
async def test_entry_text_profile_uses_automatic_when_unset(eod_env: None) -> None:
    await save_profile_state(
        _UID,
        ProfileSelectorState("AGGRESSIVE", "AGGRESSIVE", 3, _DAYS[0], "ACTIVE", "A"),
    )
    assert (await svc._entry_text_profile(_UID)).name == "AGGRESSIVE"
    assert await _entry_name() == "AGGRESSIVE"


@pytest.mark.asyncio
async def test_mode_read_failure_keeps_selector_state(eod_env: None) -> None:
    seeded = ProfileSelectorState(
        "AGGRESSIVE", "AGGRESSIVE", 3, date(2026, 11, 30), "ACTIVE", "A"
    )
    await save_profile_state(_UID, seeded)
    error = RuntimeError("boom")
    with (
        patch(_MODE_READERS[0], side_effect=error),
        patch(_MODE_READERS[1], side_effect=error),
    ):
        bot = MagicMock()
        bot._is_leader_instance = True
        await svc.run_mdd_eod_job(bot, _DAYS[0])
        assert load_profile_state(_UID) == seeded
        assert (await svc._entry_text_profile(_UID)).name == "CONSERVATIVE"
        assert await _entry_name() == "CONSERVATIVE"
