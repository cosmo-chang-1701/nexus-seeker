"""30D MDD 守門服務接入體制參數組：收盤順序、降檔遲滯、讀取失敗與升檔。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import database
import market_time
from database.mdd_guard_state import load_mdd_state
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis import mdd_guard as g
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.regime_profile import (
    INITIAL_SELECTOR_STATE,
    ProfileName,
    ProfileSelectorState,
)
from services import downside_risk_service as dsvc
from services import escape_valve_service
from services import mdd_guard_service as svc
from services import regime_profile_service

UID, UID2 = 7101, 7102
D0, D1 = date(2026, 11, 30), date(2026, 12, 1)
D2, D3 = date(2026, 12, 2), date(2026, 12, 3)

_INPUTS = "market_analysis.index_microstructure.get_market_regime_inputs"
_UNLOCK = "market_analysis.trading_orchestration.is_covered_call_unlock_allowed"


def _regime_inputs(spot: float) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="N",
        vix=15.0,
        vts_ratio=0.9,
        spy_spot=spot,
        gamma_flip=600.0,
        computed_at=0.0,
    )


class Env:
    def __init__(self) -> None:
        self.notify = AsyncMock(return_value=True)
        self.inputs = AsyncMock(return_value=_regime_inputs(612.0))  # 體制 A，+2%
        self.unlock = AsyncMock(return_value=True)
        self.users = [UID]
        self.transitions: list[g.MddTransition] = []
        self.thresholds: list[g.MddThresholds] = []

    def evaluate(self, *args: Any, **kwargs: Any) -> g.MddTransition:
        transition = g.evaluate_mdd(*args, **kwargs)
        self.transitions.append(transition)
        self.thresholds.append(kwargs["thresholds"])
        return transition

    def regime_b(self) -> None:
        self.inputs.return_value = _regime_inputs(598.0)

    def embed(self) -> discord.Embed:
        assert self.notify.await_args is not None
        embed: discord.Embed = self.notify.await_args.kwargs["embed"]
        return embed


@pytest.fixture
def env(db_conn: Any) -> Iterator[Env]:
    e = Env()
    with (
        patch.object(svc, "notify", e.notify),
        patch.object(svc, "evaluate_mdd", e.evaluate),
        # 逃生閥每輪都觀測體制，另由 test_escape_valve_service.py 驗證
        patch.object(escape_valve_service, "run_escape_valve_eod", AsyncMock()),
        patch.object(
            dsvc, "get_users_with_positions", side_effect=lambda: list(e.users)
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch.object(market_time, "is_market_open", return_value=True),
        patch(_INPUTS, e.inputs),
        patch(_UNLOCK, e.unlock),
    ):
        database.upsert_user_config(UID, regime_profile_mode="AUTO_SWITCH")
        yield e


def _bot() -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = True
    return bot


def _navs(db_conn: Any, drawdowns: dict[date, float], uid: int = UID) -> None:
    """全股票部位的連續 NAV 列：各日指數相對首日峰值的回撤即為給定值。"""
    prev_day: Optional[date] = None
    prev_close = 0.0
    for day, dd in drawdowns.items():
        close = 100.0 * (1.0 + dd)
        payload = {
            "shares": {"AAA": 10.0},
            "closes": {"AAA": close},
            "mdd": {
                "v": 1,
                "ok": True,
                "base_date": None if prev_day is None else prev_day.isoformat(),
                "returns": (
                    {} if prev_day is None else {"AAA": close / prev_close - 1.0}
                ),
            },
        }
        db_conn.execute(
            "INSERT OR REPLACE INTO portfolio_nav_daily "
            "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
            (uid, day.isoformat(), 10.0 * close, json.dumps(payload)),
        )
        prev_day, prev_close = day, close
    db_conn.commit()


async def _seed(
    entry: ProfileName,
    guard: ProfileName,
    uid: int = UID,
    streak: int = 3,
    last: date = D0,
) -> ProfileSelectorState:
    state = ProfileSelectorState(entry, guard, streak, last, "ACTIVE", "A")
    await save_profile_state(uid, state)
    return state


async def _intraday(day: date, quote: tuple[float, float]) -> None:
    await svc.run_mdd_intraday_checks(
        _bot(),
        {"AAA": quote},
        datetime(day.year, day.month, day.day, 11, tzinfo=market_time.ny_tz),
    )


def _profile(uid: int = UID) -> ProfileSelectorState:
    state = load_profile_state(uid)
    assert state is not None
    return state


def _mdd(uid: int = UID) -> g.MddState:
    state = load_mdd_state(uid)
    assert state is not None
    return state


# ---------------------------------------------------------------------------
# (a) 固定保守模式
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_mode_observes_regime_once_and_baseline_output(
    db_conn: Any, env: Env
) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.065})
    database.upsert_user_config(UID, regime_profile_mode="LOCKED_CONSERVATIVE")
    await svc.run_mdd_eod_job(_bot(), D1)
    # 選擇器不抓體制；僅收盤體制紀錄於迴圈後觀測一次
    env.inputs.assert_awaited_once()
    env.unlock.assert_awaited_once()
    assert env.thresholds == [g.CONSERVATIVE_THRESHOLDS]
    assert _mdd().state == g.STATE_YELLOW
    env.notify.assert_awaited_once()
    text = env.embed().description or ""
    assert "由 30 股降為 15 股（慢牛豁免同為 15 股；三段合計一手 100 股）" in text
    assert "目前 MDD 等級：黃燈降檔 首段 15 股・單槽" in str(
        env.embed().fields[0].value
    )
    state = _profile()
    assert (state.entry_profile, state.guard_profile) == (
        "CONSERVATIVE",
        "CONSERVATIVE",
    )
    assert state.reason_code == "MODE_LOCKED"


@pytest.mark.asyncio
async def test_locked_mode_keeps_aggressive_guard_hysteresis(
    db_conn: Any, env: Env
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    database.upsert_user_config(UID, regime_profile_mode="LOCKED_CONSERVATIVE")
    await svc.run_mdd_eod_job(_bot(), D1)
    assert env.thresholds == [g.thresholds_for(svc.profile_by_name("AGGRESSIVE"))]
    assert _mdd().state == g.STATE_NORMAL
    env.notify.assert_not_awaited()
    state = _profile()
    assert (state.entry_profile, state.guard_profile) == ("CONSERVATIVE", "AGGRESSIVE")


# ---------------------------------------------------------------------------
# (b)(c) 降檔遲滯
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_downgrade_never_liquidates_then_guard_releases(
    db_conn: Any, env: Env
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    env.regime_b()
    _navs(db_conn, {D0: 0.0, D1: -0.095})

    await svc.run_mdd_eod_job(_bot(), D1)

    (transition,) = env.transitions
    assert g.EVENT_RED_ENTERED not in transition.events
    assert g.EVENT_YELLOW_ENTERED not in transition.events
    assert transition.state.pending_push != g.PENDING_RED
    assert _mdd().state == g.STATE_NORMAL
    env.notify.assert_not_awaited()
    state = _profile()
    assert (state.entry_profile, state.guard_profile) == ("CONSERVATIVE", "AGGRESSIVE")

    _navs(db_conn, {D0: 0.0, D1: -0.095, D2: -0.064})
    await svc.run_mdd_eod_job(_bot(), D2)
    assert _profile().guard_profile == "CONSERVATIVE"
    assert _mdd().state == g.STATE_NORMAL
    env.notify.assert_not_awaited()

    await _intraday(D3, (92.0, 95.1))
    assert env.thresholds[-1] == g.CONSERVATIVE_THRESHOLDS
    assert _mdd().state == g.STATE_RED
    env.notify.assert_awaited_once()
    assert "已觸及 -9.0% 紅燈門檻" in (env.embed().description or "")


@pytest.mark.asyncio
async def test_intraday_uses_aggressive_guard_without_updating_selector(
    db_conn: Any, env: Env
) -> None:
    seeded = await _seed("CONSERVATIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    await _intraday(D2, (90.5, 100.0))
    assert env.thresholds == [g.thresholds_for(svc.profile_by_name("AGGRESSIVE"))]
    assert (_mdd().state, _mdd().pending_push) == (g.STATE_NORMAL, None)
    env.notify.assert_not_awaited()
    assert _profile() == seeded
    env.inputs.assert_not_awaited()


# ---------------------------------------------------------------------------
# (d) 擴張版燈號與文字
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aggressive_yellow_text(db_conn: Any, env: Env) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.102})
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().state == g.STATE_YELLOW
    text = env.embed().description or ""
    assert "已觸及 -10.0% 黃燈門檻" in text
    assert (
        "核心底倉（SPY／QQQ）減半轉泊 BOXX，通道 4 既有部位立即清倉轉泊 BOXX。" in text
    )
    assert "由 40 股降為 20 股" in text and "槽位由 3 降為 2" in text
    field = str(env.embed().fields[0].value)
    assert "距 -10.0% 黃燈" in field and "距 -14.0% 紅燈" in field
    assert "黃燈降檔 首段 20 股・2 槽" in field
    _, report, _ = await svc.build_mdd_report_field(UID, D1)
    assert "距 -10.0% 黃燈" in report and "距 -14.0% 紅燈" in report


@pytest.mark.asyncio
async def test_aggressive_red_text(db_conn: Any, env: Env) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.141})
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().state == g.STATE_RED
    text = env.embed().description or ""
    assert "已觸及 -14.0% 紅燈門檻" in text
    assert "積極模式強制退回保守模式並轉泊 100% BOXX，靜默鎖定 3 個交易日。" in text
    assert "回升至 -14.0% 以上才重新武裝" in text
    assert _profile().guard_profile == "AGGRESSIVE"


@pytest.mark.asyncio
async def test_text_follows_entry_profile_when_guard_diverges(
    db_conn: Any, env: Env
) -> None:
    await _seed("CONSERVATIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.102})
    await svc.run_mdd_eod_job(_bot(), D1)
    text = env.embed().description or ""
    assert "已觸及 -10.0% 黃燈門檻" in text
    assert "由 30 股降為 15 股" in text and "槽位由 2 降為 1" in text
    field = str(env.embed().fields[0].value)
    assert "距 -14.0% 紅燈" in field and "黃燈降檔 首段 15 股・單槽" in field


# ---------------------------------------------------------------------------
# (e)(f) 讀寫失敗
# ---------------------------------------------------------------------------


def _failing_load(user_id: int) -> Optional[ProfileSelectorState]:
    """UID 的狀態列毀損。"""
    if user_id == UID:
        raise ValueError("corrupt")
    return load_profile_state(user_id)


def _transient_load(user_id: int) -> Optional[ProfileSelectorState]:
    """UID 的讀取遇到暫時性錯誤。"""
    if user_id == UID:
        raise OSError("disk I/O error")
    return load_profile_state(user_id)


@pytest.mark.asyncio
async def test_eod_corrupted_selector_evaluates_with_baseline(
    db_conn: Any, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    seeded = await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    save_profile = AsyncMock()
    with (
        patch.object(svc, "load_profile_state", side_effect=_failing_load),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert env.thresholds == [g.CONSERVATIVE_THRESHOLDS]
    assert (_mdd().state, _mdd().pending_push) == (g.STATE_RED, None)
    env.notify.assert_awaited_once()
    assert "已觸及 -9.0% 紅燈門檻" in (env.embed().description or "")
    save_profile.assert_awaited_once_with(UID, INITIAL_SELECTOR_STATE)
    assert _profile() == seeded  # 寫入已被替身攔截
    assert any(
        r.levelname == "ERROR"
        and f"uid={UID}" in r.getMessage()
        and "以基準門檻判定" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_eod_utf8_corruption_repaired_to_conservative(
    db_conn: Any, env: Env
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    db_conn.execute(
        "UPDATE regime_profile_state SET reason_code = CAST(X'FF' AS TEXT) "
        "WHERE user_id = ?",
        (UID,),
    )
    db_conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        load_profile_state(UID)
    _navs(db_conn, {D0: 0.0, D1: -0.095})

    await svc.run_mdd_eod_job(_bot(), D1)

    assert env.thresholds == [g.CONSERVATIVE_THRESHOLDS]
    assert _mdd().state == g.STATE_RED
    env.notify.assert_awaited_once()
    assert _profile() == INITIAL_SELECTOR_STATE


@pytest.mark.asyncio
async def test_eod_other_operational_error_raises_without_write(
    db_conn: Any, env: Env
) -> None:
    seeded = await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    save_profile = AsyncMock()
    with (
        patch.object(
            svc,
            "load_profile_state",
            side_effect=sqlite3.OperationalError("database is locked"),
        ),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        with pytest.raises(sqlite3.OperationalError):
            await svc._load_judgement_selector(UID)
        await svc.run_mdd_eod_job(_bot(), D1)

    save_profile.assert_not_awaited()
    env.notify.assert_not_awaited()
    assert load_mdd_state(UID) is None
    assert _profile() == seeded


@pytest.mark.asyncio
async def test_intraday_corrupted_selector_resends_pending_push(
    db_conn: Any, env: Env
) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    env.notify.return_value = False
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().pending_push == g.PENDING_RED
    seeded = _profile()
    env.notify.reset_mock()
    env.notify.return_value = True
    save_profile = AsyncMock()
    with (
        patch.object(svc, "load_profile_state", side_effect=_failing_load),
        patch.object(
            regime_profile_service, "load_profile_state", side_effect=_failing_load
        ),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        await _intraday(D2, (93.0, 93.0))
    env.notify.assert_awaited_once()
    assert env.thresholds[-1] == g.CONSERVATIVE_THRESHOLDS
    assert (_mdd().state, _mdd().pending_push) == (g.STATE_RED, None)
    save_profile.assert_not_awaited()
    assert _profile() == seeded


@pytest.mark.asyncio
async def test_intraday_transient_selector_error_skips_without_red(
    db_conn: Any, env: Env
) -> None:
    seeded = await _seed("AGGRESSIVE", "AGGRESSIVE")
    env.users = [UID, UID2]
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    _navs(db_conn, {D0: 0.0, D1: 0.0}, UID2)
    save_profile = AsyncMock()
    with (
        patch.object(svc, "load_profile_state", side_effect=_transient_load),
        patch.object(
            regime_profile_service, "load_profile_state", side_effect=_transient_load
        ),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        await _intraday(D2, (90.5, 100.0))
    assert load_mdd_state(UID) is None
    assert _profile() == seeded
    save_profile.assert_not_awaited()
    assert _mdd(UID2).state == g.STATE_RED
    assert [c.args[1] for c in env.notify.await_args_list] == [UID2]


@pytest.mark.asyncio
async def test_eod_transient_selector_error_skips_only_that_user(
    db_conn: Any, env: Env
) -> None:
    seeded = await _seed("AGGRESSIVE", "AGGRESSIVE")
    env.users = [UID, UID2]
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    _navs(db_conn, {D0: 0.0, D1: -0.095}, UID2)
    with patch.object(svc, "load_profile_state", side_effect=_transient_load):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert load_mdd_state(UID) is None
    assert _profile() == seeded
    assert _mdd(UID2).state == g.STATE_RED
    assert _profile(UID2).last_observed_trade_date == D1
    assert [c.args[1] for c in env.notify.await_args_list] == [UID2]


@pytest.mark.asyncio
async def test_selector_save_failure_keeps_mdd_and_push(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    with patch.object(
        svc, "save_profile_state", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().state == g.STATE_RED
    assert _mdd().pending_push is None
    env.notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_eod_repair_write_failure_still_sends_push(
    db_conn: Any, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    save_profile = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch.object(svc, "load_profile_state", side_effect=_failing_load),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    save_profile.assert_awaited_once_with(UID, INITIAL_SELECTOR_STATE)
    env.notify.assert_awaited_once()
    assert (_mdd().state, _mdd().pending_push) == (g.STATE_RED, None)
    assert any(
        r.levelname == "ERROR" and "狀態列修復失敗" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [False, True])
async def test_eod_without_selector_day_keeps_corrupted_row(
    db_conn: Any, env: Env, failing: bool
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.095})
    calls: list[date] = []

    def _trading_day(day: date) -> bool:
        calls.append(day)
        # 僅第一次呼叫（工作本身的 selector_day 判定）回否或失敗
        if len(calls) == 1:
            if failing:
                raise RuntimeError("boom")
            return False
        return day.weekday() < 5

    save_profile = AsyncMock()
    with (
        patch.object(market_time, "is_nyse_trading_day", _trading_day),
        patch.object(svc, "load_profile_state", side_effect=_failing_load),
        patch.object(svc, "save_profile_state", save_profile),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert len(calls) > 1
    save_profile.assert_not_awaited()
    env.notify.assert_awaited_once()
    assert _mdd().state == g.STATE_RED


@pytest.mark.asyncio
async def test_mode_read_failure_skips_selector_but_still_judges(
    db_conn: Any, env: Env
) -> None:
    await _seed("AGGRESSIVE", "AGGRESSIVE")
    _navs(db_conn, {D0: 0.0, D1: -0.102})
    with patch.object(
        svc, "get_regime_profile_mode_strict", side_effect=RuntimeError("boom")
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().state == g.STATE_YELLOW
    env.notify.assert_awaited_once()
    assert "由 30 股降為 15 股" in (env.embed().description or "")
    # 選擇器不推進：守門參數組與升檔計數原樣保留
    state = _profile()
    assert (state.entry_profile, state.guard_profile) == ("AGGRESSIVE", "AGGRESSIVE")
    assert state.upgrade_streak == 3
    assert state.last_observed_trade_date == D0
    env.inputs.assert_awaited_once()  # 收盤體制紀錄仍觀測一次


@pytest.mark.asyncio
async def test_report_marks_guard_read_failure(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: -0.02})
    with patch.object(
        regime_profile_service, "load_profile_state", side_effect=ValueError("x")
    ):
        _, value, _ = await svc.build_mdd_report_field(UID, D1)
    assert "距 -6.5% 黃燈" in value
    assert (
        "守門參數讀取失敗：本欄暫以基準門檻（較嚴）顯示；"
        "參數列毀損時燈號判定亦改用基準門檻"
    ) in value


# ---------------------------------------------------------------------------
# (g)(h) 升檔
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upgrade_needs_three_consecutive_closes(db_conn: Any, env: Env) -> None:
    _navs(db_conn, {D0: 0.0, D1: 0.0, D2: 0.0, D3: 0.0})
    seen: list[tuple[str, str, int]] = []
    for day in (D1, D2, D3):
        await svc.run_mdd_eod_job(_bot(), day)
        s = _profile()
        seen.append((s.entry_profile, s.guard_profile, s.upgrade_streak))
    assert seen == [
        ("CONSERVATIVE", "CONSERVATIVE", 1),
        ("CONSERVATIVE", "CONSERVATIVE", 2),
        ("AGGRESSIVE", "AGGRESSIVE", 3),
    ]
    assert env.inputs.await_count == 3


@pytest.mark.asyncio
async def test_regime_is_observed_once_per_job(db_conn: Any, env: Env) -> None:
    env.users = [UID, UID2]
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    _navs(db_conn, {D0: 0.0, D1: 0.0}, UID2)
    await svc.run_mdd_eod_job(_bot(), D1)
    env.inputs.assert_awaited_once()
    env.unlock.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_trading_day_does_not_update_selector(db_conn: Any, env: Env) -> None:
    seeded = await _seed("CONSERVATIVE", "CONSERVATIVE", streak=2, last=D0)
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    await svc.run_mdd_eod_job(_bot(), date(2026, 12, 5))
    assert _profile() == seeded
    env.inputs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["vts_inverted", "vts_missing", "buffer_low", "inputs_raise"]
)
async def test_blocked_or_unknown_observation_resets_streak(
    db_conn: Any, env: Env, failure: str
) -> None:
    await _seed("CONSERVATIVE", "CONSERVATIVE", streak=2, last=D0)
    if failure == "vts_inverted":
        env.inputs.return_value = MarketRegimeInputs(
            regime="N",
            vix=15.0,
            vts_ratio=1.05,
            spy_spot=612.0,
            gamma_flip=600.0,
            computed_at=0.0,
        )
    elif failure == "vts_missing":
        env.inputs.return_value = MarketRegimeInputs(
            regime="N",
            vix=15.0,
            vts_ratio=None,
            spy_spot=612.0,
            gamma_flip=600.0,
            computed_at=0.0,
        )
    elif failure == "buffer_low":
        env.inputs.return_value = _regime_inputs(606.0)  # +1.0% 未超過門檻
    else:
        env.inputs.side_effect = RuntimeError("boom")
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    await svc.run_mdd_eod_job(_bot(), D1)
    state = _profile()
    assert (state.entry_profile, state.upgrade_streak) == ("CONSERVATIVE", 0)


@pytest.mark.asyncio
async def test_cc_block_does_not_block_aggressive_upgrade(
    db_conn: Any, env: Env
) -> None:
    await _seed("CONSERVATIVE", "CONSERVATIVE", streak=2, last=D0)
    env.inputs.return_value = MarketRegimeInputs(
        regime="N",
        vix=21.0,
        vts_ratio=0.95,
        spy_spot=607.2,  # +1.2% > +1.0%
        gamma_flip=600.0,
        computed_at=0.0,
    )
    env.unlock.return_value = False  # 衰退警告擋住 CC，不擋積極權益升檔
    _navs(db_conn, {D0: 0.0, D1: 0.0})
    await svc.run_mdd_eod_job(_bot(), D1)
    state = _profile()
    assert (state.entry_profile, state.guard_profile, state.upgrade_streak) == (
        "AGGRESSIVE",
        "AGGRESSIVE",
        3,
    )


@pytest.mark.asyncio
async def test_yellow_cannot_upgrade(db_conn: Any, env: Env) -> None:
    await _seed("CONSERVATIVE", "CONSERVATIVE", streak=2, last=D0)
    _navs(db_conn, {D0: 0.0, D1: -0.07})
    await svc.run_mdd_eod_job(_bot(), D1)
    assert _mdd().state == g.STATE_YELLOW
    state = _profile()
    assert (state.entry_profile, state.guard_profile, state.upgrade_streak) == (
        "CONSERVATIVE",
        "CONSERVATIVE",
        0,
    )
    assert state.reason_code == "MDD_NOT_RECOVERED"
