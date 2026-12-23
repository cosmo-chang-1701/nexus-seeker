"""單元測試：體制參數組唯讀服務的 fail-closed 分支與 /settings 說明文字。"""

from __future__ import annotations

import sqlite3
from typing import Any
from unittest.mock import patch

import pytest

import database
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileName,
    ProfileSelectorState,
)
from services.regime_profile_service import (
    describe_for_settings,
    get_entry_profile,
    get_guard_profile,
    load_effective_inputs,
    mode_target_label,
)

_UID = 105002
_SUFFIX = "（依最近一次收盤評估）"
_MODE_READER = "services.regime_profile_service.get_regime_profile_mode_strict"
_STATE_READER = "services.regime_profile_service.load_profile_state"


@pytest.fixture(autouse=True)
def _clean(db_conn: Any) -> None:
    db_conn.execute("DELETE FROM regime_profile_state")
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.commit()


def _state(
    entry: ProfileName = "AGGRESSIVE",
    guard: ProfileName = "AGGRESSIVE",
    reason: str = "ACTIVE",
    regime: str | None = "A",
    streak: int = 0,
) -> ProfileSelectorState:
    return ProfileSelectorState(entry, guard, streak, None, reason, regime)


async def _setup(mode: str, state: ProfileSelectorState | None) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=mode)
    if state is not None:
        await save_profile_state(_UID, state)


async def _entry(regime: str | None = "A", unlock: bool | None = True) -> object:
    return await get_entry_profile(
        _UID, live_regime=regime, live_unlock_aggressive_equity=unlock
    )


@pytest.mark.asyncio
async def test_entry_decoupled_from_cc_unlock() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    assert (
        await get_entry_profile(
            _UID,
            live_regime="A",
            live_unlock_aggressive_equity=True,
            live_unlock_full_cc=False,
        )
        == REGIME_PROFILE_AGGRESSIVE
    )
    assert (
        await get_entry_profile(
            _UID,
            live_regime="A",
            live_unlock_aggressive_equity=False,
            live_unlock_full_cc=True,
        )
        == REGIME_PROFILE_CONSERVATIVE
    )
    assert mode_target_label(REGIME_PROFILE_CONSERVATIVE) == "保守 MDD ≤ 10.0%"
    assert mode_target_label(REGIME_PROFILE_AGGRESSIVE) == "積極 MDD ≤ 16.0%"


@pytest.mark.asyncio
async def test_all_conditions_met_returns_aggressive() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    assert await _entry() == REGIME_PROFILE_AGGRESSIVE
    assert await get_guard_profile(_UID) == REGIME_PROFILE_AGGRESSIVE
    assert describe_for_settings(_UID) == (
        "設定：自動擴張／目前生效：擴張（原因：條件成立）" + _SUFFIX
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "regime,unlock", [("B", True), (None, True), ("A", False), ("A", None)]
)
async def test_live_conditions_block_entry(
    regime: str | None, unlock: bool | None
) -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    assert await _entry(regime, unlock) == REGIME_PROFILE_CONSERVATIVE


@pytest.mark.asyncio
async def test_no_settings_and_no_row_are_conservative() -> None:
    assert await load_effective_inputs(_UID) == (PROFILE_MODE_LOCKED, None, True)
    assert await _entry() == REGIME_PROFILE_CONSERVATIVE
    assert await get_guard_profile(_UID) == REGIME_PROFILE_CONSERVATIVE
    assert describe_for_settings(_UID) == (
        "設定：固定基準／目前生效：基準（原因：設定為固定基準）" + _SUFFIX
    )


@pytest.mark.asyncio
async def test_auto_without_row_is_not_evaluated() -> None:
    await _setup(PROFILE_MODE_AUTO, None)
    assert await _entry() == REGIME_PROFILE_CONSERVATIVE
    assert "目前生效：基準（原因：尚未評估）" in describe_for_settings(_UID)


@pytest.mark.asyncio
async def test_locked_mode_ignores_aggressive_state_for_entry() -> None:
    await _setup(PROFILE_MODE_LOCKED, _state())
    assert await _entry() == REGIME_PROFILE_CONSERVATIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [_MODE_READER, _STATE_READER])
@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("boom"), ValueError("corrupt")]
)
async def test_read_failure_fails_closed(reader: str, error: Exception) -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(reader, side_effect=error):
        assert await load_effective_inputs(_UID) == (PROFILE_MODE_LOCKED, None, False)
        assert await _entry() == REGIME_PROFILE_CONSERVATIVE
        assert describe_for_settings(_UID) == (
            "設定：讀取失敗／目前生效：基準（原因：帳戶設定讀取失敗）"
        )


@pytest.mark.asyncio
async def test_guard_read_failure_returns_none() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(_STATE_READER, side_effect=sqlite3.OperationalError("boom")):
        assert await get_guard_profile(_UID) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "regime,streak,expected",
    [
        ("B", 0, "體制 B"),
        ("A", 0, "進場條件未成立"),
        ("A", 2, "升檔確認中 2/3"),
    ],
)
async def test_describe_splits_entry_and_guard_on_hold(
    regime: str, streak: int, expected: str
) -> None:
    await _setup(
        PROFILE_MODE_AUTO,
        _state("CONSERVATIVE", "AGGRESSIVE", "GUARD_HOLD", regime, streak),
    )
    assert describe_for_settings(_UID) == (
        f"設定：自動擴張／進場：基準（原因：{expected}）／"
        "MDD 門檻：擴張（降檔遲滯，回撤回到 −6.5% 以上才換回）" + _SUFFIX
    )
    assert await get_guard_profile(_UID) == REGIME_PROFILE_AGGRESSIVE


@pytest.mark.asyncio
async def test_describe_shows_aggressive_guard_when_locked() -> None:
    await _setup(PROFILE_MODE_LOCKED, _state())
    text = describe_for_settings(_UID)
    assert "進場：基準（原因：設定為固定基準）" in text
    assert "MDD 門檻：擴張" in text
    assert await get_guard_profile(_UID) == REGIME_PROFILE_AGGRESSIVE


@pytest.mark.asyncio
async def test_guard_profile_survives_mode_read_failure() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(_MODE_READER, side_effect=sqlite3.OperationalError("boom")), patch(
        _STATE_READER, wraps=load_profile_state
    ) as reader:
        inputs = await load_effective_inputs(_UID)
        assert inputs == (PROFILE_MODE_LOCKED, None, False)
        guard = await get_guard_profile(_UID, inputs=inputs)
    assert guard == REGIME_PROFILE_AGGRESSIVE
    assert reader.call_count == 1


@pytest.mark.asyncio
async def test_guard_profile_none_on_state_read_failure() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(_STATE_READER, side_effect=sqlite3.OperationalError("boom")) as reader:
        inputs = await load_effective_inputs(_UID)
        assert await get_guard_profile(_UID, inputs=inputs) is None
    assert reader.call_count == 1


@pytest.mark.asyncio
async def test_state_row_read_failure_log_names_state_row(
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(_STATE_READER, side_effect=sqlite3.OperationalError("boom")):
        await load_effective_inputs(_UID)
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("讀取體制參數組狀態列失敗" in m for m in messages)
    assert not any("讀取體制風控模式失敗" in m for m in messages)


@pytest.mark.asyncio
async def test_preloaded_inputs_avoid_extra_reads() -> None:
    await _setup(PROFILE_MODE_AUTO, _state())
    with patch(_STATE_READER, wraps=load_profile_state) as reader:
        inputs = await load_effective_inputs(_UID)
        guard = await get_guard_profile(_UID, inputs=inputs)
        entry = await get_entry_profile(
            _UID,
            live_regime="A",
            live_unlock_aggressive_equity=True,
            inputs=inputs,
        )
    assert guard == entry == REGIME_PROFILE_AGGRESSIVE
    assert reader.call_count == 1
