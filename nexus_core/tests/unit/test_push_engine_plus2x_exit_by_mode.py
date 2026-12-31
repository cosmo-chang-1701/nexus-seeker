"""+2x ETF（QLD／SSO）出場卡：HY OAS 綠燈下的各觸發條件、模式切換與上線寬限。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import market_time
import pytest
from cogs.trading.push_engine_dry_run import PLUS2X_SEEN_KV_PREFIX
from database.cache import (
    get_kv_cache,
    purge_stale_kv_cache_dedup_keys,
    save_kv_cache,
)
from database.mdd_guard_state import save_mdd_state
from database.regime_close_daily import RegimeClose, save_regime_close
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
)
from market_analysis.mdd_guard import INITIAL_MDD_STATE, STATE_RED
from market_analysis.regime_allocation import RegimeName
from market_analysis.regime_profile import (
    INITIAL_SELECTOR_STATE,
    PROFILE_MODE_AUTO,
    PROFILE_MODE_LOCKED,
    REASON_ACTIVE,
    REASON_BUFFER_LOW,
    REASON_DEBOUNCING,
    REASON_HY_OAS_LOCKED,
    REASON_MDD_NOT_RECOVERED,
    REASON_MDD_RED_OR_UNKNOWN,
    REASON_MODE_LOCKED,
    REASON_REGIME_NOT_A,
    REASON_UNLOCK_FALSE,
    ProfileName,
    ProfileObservation,
    ProfileSelectorState,
    select_regime_profile,
)
from tests.unit.test_hy_oas_push_engine_wiring import _hy_state
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_B,
    INPUTS_C,
    WED,
    Harness,
    M,
    at,
    h,
    regime_inputs,
    stock_row,
)

__all__ = ["h"]

THU = WED + timedelta(days=1)
MON = WED - timedelta(days=2)
TUE = WED - timedelta(days=1)
UID = 1
MODE_PATCH = "services.regime_profile_service.get_regime_profile_mode_strict"

INPUTS_A_INVERTED = regime_inputs(505.0, 500.0, vts=1.1)
INPUTS_B_NO_VTS = regime_inputs(497.0, 500.0, vts=None)


def _exit_key(day: date, sym: str = "QLD") -> str:
    return f"push_live_plus2x_exit_{UID}_{sym}_{day.isoformat()}"


def _grace_key(day: date, sym: str = "QLD") -> str:
    return f"push_live_plus2x_grace_{UID}_{sym}_{day.isoformat()}"


def _sent(h: Harness) -> list[str]:
    """本輪送出的 +2x 相關卡片去重鍵（依序）。"""
    keys = [str(c.kwargs.get("dedup_key")) for c in h.mocks["notify"].await_args_list]
    return [k for k in keys if k.startswith("push_live_plus2x_")]


def _card_text(h: Harness, key: str) -> str:
    call = next(
        c for c in h.mocks["notify"].await_args_list if c.kwargs["dedup_key"] == key
    )
    embed = call.kwargs["embed"]
    fields = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    return f"{embed.title}\n{embed.description}\n{fields}"


def _marker(sym: str = "QLD") -> Any:
    return get_kv_cache(f"{PLUS2X_SEEN_KV_PREFIX}{UID}_{sym}")


async def _state(
    guard: ProfileName,
    *,
    last_regime: Optional[str] = "A",
    reason: str = REASON_ACTIVE,
) -> None:
    await save_profile_state(
        UID, ProfileSelectorState(guard, guard, 2, WED, reason, last_regime)
    )


@pytest.fixture
def held(h: Harness) -> Iterator[Harness]:
    """持有 QLD、HY OAS 綠燈、模式未知（無狀態列）。"""
    h.holdings[UID] = [stock_row("QLD", 10.0)]
    with patch(
        f"{M}.get_hy_oas_state", new=AsyncMock(return_value=INITIAL_HY_OAS_STATE)
    ):
        yield h


def _hy(state: Any) -> Any:
    return patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=state))


def _locked() -> Any:
    return patch(MODE_PATCH, return_value=PROFILE_MODE_LOCKED)


# ── 各觸發條件（HY OAS 綠燈）──────────────────────────────────────────
@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (INPUTS_B, "體制轉為 B"),
        (INPUTS_C, "體制轉為 C"),
        (INPUTS_A_INVERTED, "VTS=1.10"),
        (INPUTS_B, "SPX 緩衝 -0.60%"),
    ],
    ids=["regime_b", "regime_c", "vts", "buffer"],
)
async def test_market_trigger_with_hy_green(
    held: Harness, inputs: Any, expected: str
) -> None:
    await _state("AGGRESSIVE")
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    assert _sent(held) == []
    assert _marker() == {"first_seen": WED.isoformat(), "grace": False}

    held.inputs = inputs
    await cog.run_tick(at(WED, 11, 5))
    await cog.run_tick(at(WED, 11, 10))
    assert _sent(held) == [_exit_key(WED)]
    text = _card_text(held, _exit_key(WED))
    assert expected in text
    assert "HY OAS" not in text
    assert "立即退出 +2x ETF" in text


@pytest.mark.parametrize("source", ["locked", "auto"])
async def test_conservative_mode_trigger_with_hy_green(
    held: Harness, source: str
) -> None:
    await _state("AGGRESSIVE")
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))

    await _state("CONSERVATIVE", last_regime="B", reason=REASON_REGIME_NOT_A)
    if source == "locked":
        with _locked():
            await cog.run_tick(at(WED, 11, 5))
    else:
        await cog.run_tick(at(WED, 11, 5))
    assert _sent(held) == [_exit_key(WED)]
    assert "生效風控模式為保守" in _card_text(held, _exit_key(WED))


async def test_locked_mode_without_state_row_is_conservative(held: Harness) -> None:
    cog = held.new_cog()
    with _locked():
        await cog.run_tick(at(WED, 11, 0))
    assert _sent(held) == [_grace_key(WED)]


async def test_guard_hysteresis_keeps_aggressive(held: Harness) -> None:
    """降檔遲滯期間守門仍是擴張版，即使設定已改固定保守也不以模式出場。"""
    await _state("AGGRESSIVE")
    cog = held.new_cog()
    with _locked():
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(THU, 11, 0))
    assert _sent(held) == []


# ── 未知不觸發 ───────────────────────────────────────────────────────
async def test_all_unknown_gives_no_card(held: Harness) -> None:
    held.inputs = None
    cog = held.new_cog()
    with _hy(HY_OAS_UNAVAILABLE_STATE):
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(THU, 11, 0))
    assert _sent(held) == []
    assert _marker() is None
    assert held.log_entries("EXIT") == []


async def test_mode_read_failure_is_not_a_switch(held: Harness) -> None:
    await _state("CONSERVATIVE", last_regime="B", reason=REASON_REGIME_NOT_A)
    with patch(MODE_PATCH, side_effect=RuntimeError("db")):
        await held.new_cog().run_tick(at(WED, 11, 0))
    assert _sent(held) == []
    assert _marker() is None


async def test_hy_fallback_is_not_a_mode_switch(held: Harness) -> None:
    """HY OAS 回退只讓進場參數組回保守版，不得視為模式切換而出場。"""
    await _state("AGGRESSIVE")
    cog = held.new_cog()
    with _hy(HY_OAS_UNAVAILABLE_STATE):
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(THU, 11, 0))
    assert _sent(held) == []


@pytest.mark.parametrize(
    ("last_regime", "reason", "close_vts"),
    [
        ("B", REASON_REGIME_NOT_A, None),
        ("C", REASON_REGIME_NOT_A, None),
        ("A", REASON_BUFFER_LOW, None),
        ("A", REASON_UNLOCK_FALSE, 1.1),
        ("A", REASON_MDD_RED_OR_UNKNOWN, None),
        ("A", REASON_HY_OAS_LOCKED, 0.9),
    ],
)
async def test_known_downgrade_reason_is_conservative(
    held: Harness, last_regime: str, reason: str, close_vts: Optional[float]
) -> None:
    await _state("CONSERVATIVE", last_regime=last_regime, reason=reason)
    if close_vts is not None:
        await save_regime_close(RegimeClose(WED, "A", 2.0, 18.0, close_vts))
    if reason == REASON_MDD_RED_OR_UNKNOWN:
        await save_mdd_state(
            UID,
            replace(
                INITIAL_MDD_STATE,
                state=STATE_RED,
                red_lockout_trigger_date=TUE,
                red_lockout_until=THU,
                red_lockout_remaining_trading_days=2,
            ),
        )
    assert await held.new_cog()._plus2x_conservative_mode(UID) is True


@pytest.mark.parametrize(
    ("last_regime", "reason", "close_vts"),
    [
        ("UNKNOWN", REASON_REGIME_NOT_A, None),
        (None, REASON_REGIME_NOT_A, None),
        ("A", REASON_REGIME_NOT_A, 0.9),
        ("UNKNOWN", REASON_HY_OAS_LOCKED, None),
        ("A", REASON_UNLOCK_FALSE, None),
        ("A", REASON_MDD_RED_OR_UNKNOWN, 0.9),
        ("A", REASON_DEBOUNCING, 0.9),
        ("A", REASON_MDD_NOT_RECOVERED, 0.9),
        ("A", REASON_MODE_LOCKED, 0.9),
        ("A", "", 0.9),
        ("A", "SOMETHING_NEW", 0.9),
    ],
)
async def test_other_reasons_are_unknown(
    held: Harness,
    last_regime: Optional[str],
    reason: str,
    close_vts: Optional[float],
) -> None:
    await _state("CONSERVATIVE", last_regime=last_regime, reason=reason)
    if close_vts is not None:
        await save_regime_close(RegimeClose(WED, "A", 2.0, 18.0, close_vts))
    with patch(MODE_PATCH, return_value=PROFILE_MODE_AUTO):
        cog = held.new_cog()
        assert await cog._plus2x_conservative_mode(UID) is None
        await cog.run_tick(at(WED, 11, 0))
    assert _sent(held) == []
    assert _marker() is None


@pytest.mark.parametrize(
    "reason", [REASON_UNLOCK_FALSE, REASON_HY_OAS_LOCKED], ids=["unlock", "hy"]
)
async def test_close_row_without_vts_is_unknown(held: Harness, reason: str) -> None:
    await _state("CONSERVATIVE", reason=reason)
    await save_regime_close(RegimeClose(WED, "A", 2.0, 18.0, None))
    assert await held.new_cog()._plus2x_conservative_mode(UID) is None


async def _close(
    day: date,
    *,
    regime: RegimeName,
    buffer_pct: Optional[float],
    vts: Optional[float],
    unlock: bool,
) -> ProfileSelectorState:
    """走正式選擇器推進一次收盤，並寫入同日的收盤體制紀錄。"""
    previous = load_profile_state(UID)
    assert previous is not None
    state = select_regime_profile(
        previous,
        ProfileObservation(
            trade_date=day,
            regime=regime,
            spx_buffer_pct=buffer_pct,
            unlock_aggressive_equity=unlock,
            mdd_state="NORMAL",
            last_dd=0.0,
            unlock_full_cc=False,
            vts_ratio=vts,
        ),
        mode=PROFILE_MODE_AUTO,
        is_trading_day=market_time.is_nyse_trading_day,
    )
    await save_profile_state(UID, state)
    await save_regime_close(RegimeClose(day, regime, buffer_pct, 18.0, vts))
    return state


_MISSING_CLOSES: dict[str, dict[str, Any]] = {
    "unknown_regime": {
        "regime": "UNKNOWN",
        "buffer_pct": None,
        "vts": None,
        "unlock": False,
    },
    "missing_vts": {"regime": "A", "buffer_pct": 2.0, "vts": None, "unlock": False},
}


@pytest.mark.parametrize("case", list(_MISSING_CLOSES))
async def test_missing_data_close_then_good_close_gives_no_card(
    held: Harness, case: str
) -> None:
    await save_profile_state(
        UID,
        ProfileSelectorState("AGGRESSIVE", "AGGRESSIVE", 2, MON, REASON_ACTIVE, "A"),
    )
    cog = held.new_cog()
    await cog.run_tick(at(TUE, 11, 0))

    bad = await _close(TUE, **_MISSING_CLOSES[case])
    assert bad.guard_profile == "CONSERVATIVE"
    await cog.run_tick(at(WED, 11, 0))

    good = await _close(WED, regime="A", buffer_pct=2.0, vts=0.9, unlock=True)
    assert (good.guard_profile, good.reason_code) == ("CONSERVATIVE", REASON_DEBOUNCING)
    await cog.run_tick(at(THU, 11, 0))
    await held.new_cog().run_tick(at(THU, 11, 5))
    assert _sent(held) == []


async def test_repaired_state_in_debouncing_gives_no_card(held: Harness) -> None:
    await save_profile_state(UID, INITIAL_SELECTOR_STATE)
    state = await _close(TUE, regime="A", buffer_pct=2.0, vts=0.9, unlock=True)
    assert state.reason_code == REASON_DEBOUNCING
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(THU, 11, 0))
    assert _sent(held) == []


async def test_missing_vts_is_not_a_reason(held: Harness) -> None:
    held.inputs = INPUTS_B_NO_VTS
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(THU, 11, 0))
    text = _card_text(held, _exit_key(THU))
    assert "體制轉為 B" in text
    assert "VTS" not in text


# ── 與 HY 卡合併、不受寬限 ───────────────────────────────────────────
async def test_hy_and_mode_give_one_card(held: Harness) -> None:
    await _state("CONSERVATIVE")
    held.inputs = INPUTS_C
    cog = held.new_cog()
    with _locked(), _hy(_hy_state(TIER_CAUTION, hy_oas=430.0)):
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
        await held.new_cog().run_tick(at(WED, 11, 10))
    assert _sent(held) == [_exit_key(WED)]
    text = _card_text(held, _exit_key(WED))
    assert "HY OAS" in text
    assert "體制轉為 C" in text
    assert "生效風控模式為保守" in text


async def test_hy_exit_after_mode_card_is_not_repeated(held: Harness) -> None:
    await _state("AGGRESSIVE")
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    held.inputs = INPUTS_B
    await cog.run_tick(at(WED, 11, 5))
    with _hy(_hy_state(TIER_CAUTION, hy_oas=430.0)):
        await cog.run_tick(at(WED, 11, 10))
        await held.new_cog().run_tick(at(WED, 11, 15))
    assert _sent(held) == [_exit_key(WED)]


async def test_hy_exit_is_not_delayed_after_reminder(held: Harness) -> None:
    held.inputs = INPUTS_B
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    with _hy(_hy_state(TIER_CAUTION, hy_oas=430.0)):
        await cog.run_tick(at(WED, 11, 5))
    assert _sent(held) == [_grace_key(WED), _exit_key(WED)]
    assert _marker() == {"first_seen": WED.isoformat(), "grace": False}


# ── 上線寬限 ─────────────────────────────────────────────────────────
async def test_grace_across_restart(held: Harness) -> None:
    held.inputs = INPUTS_B
    await held.new_cog().run_tick(at(WED, 11, 0))
    await held.new_cog().run_tick(at(WED, 11, 5))
    assert _sent(held) == [_grace_key(WED)]
    text = _card_text(held, _grace_key(WED))
    assert "不需下單" in text
    assert "清倉" not in text and "立即退出" not in text
    assert held.log_entries("EXIT") == [] or all(
        r["symbol"] != "QLD" for r in held.log_entries("EXIT")
    )

    await held.new_cog().run_tick(at(THU, 11, 0))
    await held.new_cog().run_tick(at(THU, 11, 5))
    assert _sent(held) == [_grace_key(WED), _exit_key(THU)]


async def test_grace_recovered_next_day_gives_no_card(held: Harness) -> None:
    held.inputs = INPUTS_B
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    held.inputs = INPUTS_A
    await cog.run_tick(at(THU, 11, 0))
    assert _sent(held) == [_grace_key(WED)]


async def test_closed_position_resets_grace(held: Harness) -> None:
    held.inputs = INPUTS_B
    cog = held.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    held.holdings[UID] = []
    await cog.run_tick(at(WED, 11, 5))
    assert _marker() is None
    held.holdings[UID] = [stock_row("QLD", 5.0)]
    await held.new_cog().run_tick(at(THU, 11, 0))
    assert _sent(held) == [_grace_key(WED), _grace_key(THU)]


async def test_marker_write_failure_sends_nothing(held: Harness) -> None:
    held.inputs = INPUTS_B
    cog = held.new_cog()
    with patch(f"{M}.save_kv_cache", new=AsyncMock(return_value=False)):
        await cog.run_tick(at(WED, 11, 0))
    assert _sent(held) == []
    await cog.run_tick(at(WED, 11, 5))
    assert _sent(held) == [_grace_key(WED)]


async def test_first_seen_marker_survives_daily_purge(db_conn: Any) -> None:
    key = f"{PLUS2X_SEEN_KV_PREFIX}{UID}_QLD"
    await save_kv_cache(key, {"first_seen": "2026-01-02", "grace": True})
    db_conn.execute("UPDATE kv_cache SET updated_at = '2000-01-01 00:00:00'")
    db_conn.commit()
    await purge_stale_kv_cache_dedup_keys()
    assert get_kv_cache(key) is not None


# ── 送達失敗重試 ─────────────────────────────────────────────────────
async def test_reminder_and_exit_are_retried_after_failed_delivery(
    held: Harness,
) -> None:
    held.inputs = INPUTS_B
    cog = held.new_cog()
    held.mocks["notify"].return_value = False
    await cog.run_tick(at(WED, 11, 0))
    held.mocks["notify"].return_value = True
    await cog.run_tick(at(WED, 11, 5))
    await cog.run_tick(at(WED, 11, 10))
    assert _sent(held) == [_grace_key(WED)] * 2

    held.mocks["notify"].return_value = False
    await cog.run_tick(at(THU, 11, 0))
    held.mocks["notify"].return_value = True
    await held.new_cog().run_tick(at(THU, 11, 5))
    await held.new_cog().run_tick(at(THU, 11, 10))
    assert _sent(held)[2:] == [_exit_key(THU)] * 2
    assert _exit_key(THU) in held.delivered


async def test_evaluation_runs_with_hy_green_tier(held: Harness) -> None:
    """綠燈狀態列（非缺值）照常評估。"""
    held.inputs = INPUTS_C
    with _hy(_hy_state(TIER_NORMAL)):
        await held.new_cog().run_tick(at(WED, 11, 0))
    assert _sent(held) == [_grace_key(WED)]
