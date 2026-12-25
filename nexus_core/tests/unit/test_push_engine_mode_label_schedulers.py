"""排程類推播卡（−3x 實推、CC 平倉、T+1 准入）的模式標籤前綴測試。

每個測試只隔離它名稱所指的規則：其餘輸入維持良性值。
"""

import json
from collections.abc import Generator
from dataclasses import dataclass
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from cogs.trading import cc_close_scheduler as cc_mod
from cogs.trading import minus3x_live_scheduler as m3_mod
from cogs.trading.cc_close_scheduler import CcCloseSchedulerCog
from cogs.trading.minus3x_live_scheduler import Minus3xLiveSchedulerCog
from database import push_engine_state as push_state
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.push_engine.card_payload import build_p0_card
from market_analysis.push_engine.common import ExitDecision
from services.calendar_service import calendar_service
from tests.unit.test_wall_break_pipeline import _clean_sent as _clean_sent
from tests.unit.test_wall_break_pipeline import (
    _at,
    _funding_sources,
    _push,
    _settle,
    _upgrade,
)

__all__ = ["_funding_sources"]

ET = ZoneInfo("America/New_York")
USER = 7
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
CONS = "[保守模式 10.0%] "
AGGR = "[積極模式 16.0%] "
GUARD = "services.regime_profile_service.get_guard_profile"
ENTRY = "services.wall_break_entry_service._load_entry_profile"


def at(day: date, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


# ── −3x ───────────────────────────────────────────────────────────────
@dataclass
class M3Env:
    cog: Minus3xLiveSchedulerCog
    db: Any
    notify: AsyncMock

    async def seed_and_hold(self) -> None:
        assert await push_state.schedule_action(
            USER,
            "LIVE",
            "SQQQ",
            push_state.ACTION_MINUS3X_LIQUIDATE,
            "VTS 0.90 < 1.00",
            THU.isoformat(),
            FRI.isoformat(),
        )
        self.db.execute(
            "INSERT INTO assets (user_id, symbol, context_type, metadata) "
            "VALUES (?, 'SQQQ', 'HOLDING', ?)",
            (USER, json.dumps({"quantity": 100.0, "acquired_at": "2026-12-01"})),
        )
        self.db.commit()


@pytest.fixture
def m3(db_conn: Any) -> Generator[M3Env, None, None]:
    bot = MagicMock()
    bot._is_leader_instance = True
    notify = AsyncMock(return_value=True)
    m = "cogs.trading.minus3x_live_scheduler"
    inputs = AsyncMock(
        return_value=SimpleNamespace(vts_ratio=1.2, spy_spot=500.0, gamma_flip=520.0)
    )
    psq = AsyncMock(return_value=({"D": SimpleNamespace(momentum_value=-0.5)}, None))
    with (
        patch(f"{m}.notify", notify),
        patch(f"{m}.is_channel_enabled", AsyncMock(return_value=True)),
        patch(f"{m}.get_market_regime_inputs", inputs),
        patch(f"{m}.fetch_psq_matrix", psq),
        patch(f"{m}.is_memory_safe", return_value=True),
    ):
        yield M3Env(Minus3xLiveSchedulerCog(bot), db_conn, notify)


def _embed_title(notify: AsyncMock) -> str:
    call = notify.await_args
    assert call is not None
    embed = call.kwargs["embed"]
    return str(embed.title)


def _channel(notify: AsyncMock) -> str:
    call = notify.await_args
    assert call is not None
    return str(call.args[2])


def _guard(profile: Optional[RegimeRiskProfile]) -> Any:
    return patch(GUARD, new=AsyncMock(return_value=profile))


_M3_PHASES = [
    (at(FRI, 9, 55), "預執行提醒"),
    (at(FRI, 10, 0), "執行"),
    (at(FRI, 10, 20), "逾期"),
]


@pytest.mark.parametrize(
    "profile,prefix",
    [(None, CONS), (REGIME_PROFILE_AGGRESSIVE, AGGR)],
    ids=["guard-none", "aggressive"],
)
@pytest.mark.parametrize("now,keyword", _M3_PHASES)
async def test_minus3x_cards_carry_mode_label(
    m3: M3Env,
    profile: Optional[RegimeRiskProfile],
    prefix: str,
    now: datetime,
    keyword: str,
) -> None:
    await m3.seed_and_hold()
    with _guard(profile):
        await m3.cog.run_tick(now)

    assert _embed_title(m3.notify).startswith(prefix)
    assert keyword in _embed_title(m3.notify)
    assert len(_embed_title(m3.notify)) <= 256


@pytest.mark.parametrize("now,keyword", _M3_PHASES)
async def test_minus3x_guard_failure_is_conservative_and_card_still_sent(
    m3: M3Env, now: datetime, keyword: str
) -> None:
    await m3.seed_and_hold()
    with patch(GUARD, new=AsyncMock(side_effect=RuntimeError("db down"))):
        await m3.cog.run_tick(now)

    m3.notify.assert_awaited_once()
    assert _embed_title(m3.notify).startswith(CONS)


async def test_minus3x_liquidation_p0_and_gap_cards_carry_label(m3: M3Env) -> None:
    with _guard(REGIME_PROFILE_AGGRESSIVE):
        await m3.cog._send_gap(THU, at(THU, 16, 15), USER, "SQQQ", ("原因",))
        assert _embed_title(m3.notify).startswith(AGGR)
        m3.notify.reset_mock()
        p0 = build_p0_card(
            ExitDecision(
                symbol="SQQQ",
                action="−3x 無條件清倉",
                priority="P0",
                should_act=True,
                reasons=("x",),
                notes=(),
                red_line=None,
            ),
            at(THU, 16, 15),
        )
        await m3.cog._notify_p0(THU, USER, "SQQQ", p0)
        assert _embed_title(m3.notify).startswith(AGGR)
        assert "[P0 緊急風控]" in _embed_title(m3.notify)


def test_minus3x_et_notes_annotated_with_utc8() -> None:
    cog = Minus3xLiveSchedulerCog(MagicMock())
    action = push_state.ScheduledAction(
        id=1,
        user_id=USER,
        symbol="SQQQ",
        action_kind=push_state.ACTION_MINUS3X_LIQUIDATE,
        reason="r",
        created_trade_date=THU.isoformat(),
        execute_trade_date=FRI.isoformat(),
        status="PENDING",
    )
    reminder = cog._reminder_card(action, at(FRI, 9, 55))
    execution = cog._execution_card(action, 10.0, at(FRI, 10, 0))
    assert any("UTC+8" in n for n in reminder.lines)
    assert any("UTC+8" in line for line in execution.lines)
    assert "UTC+8" in m3_mod._LIQUIDATE_RED_LINE
    assert "冬令 23:00／夏令 22:00" in m3_mod._LIQUIDATE_RED_LINE


# ── CC 平倉 ───────────────────────────────────────────────────────────
@dataclass
class CcEnv:
    cog: CcCloseSchedulerCog
    notify: AsyncMock


@pytest.fixture
def cc(db_conn: Any) -> Generator[CcEnv, None, None]:
    bot = MagicMock()
    bot._is_leader_instance = True
    notify = AsyncMock(return_value=True)
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, 'NVDA', 'TRADE', ?)",
        (
            USER,
            json.dumps(
                {
                    "opt_type": "call",
                    "strike": 150.0,
                    "expiry": "2027-01-15",
                    "entry_price": 2.0,
                    "quantity": -1,
                }
            ),
        ),
    )
    db_conn.commit()
    with (
        patch(
            "market_analysis.portfolio.get_option_chain_quote",
            AsyncMock(return_value={"mid": 1.0, "source": "MID"}),
        ),
        patch(f"{cc_mod.__name__}.notify", notify),
        patch.object(
            calendar_service,
            "lookup_next_earnings_date_strict",
            AsyncMock(return_value=None),
        ),
    ):
        yield CcEnv(CcCloseSchedulerCog(bot), notify)


@pytest.mark.parametrize(
    "profile,prefix",
    [(None, CONS), (REGIME_PROFILE_AGGRESSIVE, AGGR)],
    ids=["guard-none", "aggressive"],
)
async def test_cc_close_reminder_and_execution_carry_mode_label(
    cc: CcEnv, profile: Optional[RegimeRiskProfile], prefix: str
) -> None:
    with _guard(profile):
        await cc.cog.run_tick(at(THU, 16, 15))
        await cc.cog.run_tick(at(FRI, 9, 55))
        remind = _embed_title(cc.notify)
        await cc.cog.run_tick(at(FRI, 10, 0))
        execute = _embed_title(cc.notify)

    assert cc.notify.await_count == 2
    assert remind.startswith(prefix) and "預告" in remind
    assert execute.startswith(prefix) and "執行" in execute
    assert len(remind) <= 256 and len(execute) <= 256


async def test_cc_close_guard_failure_is_conservative_and_card_still_sent(
    cc: CcEnv,
) -> None:
    with patch(GUARD, new=AsyncMock(side_effect=RuntimeError("db down"))):
        await cc.cog.run_tick(at(THU, 16, 15))
        await cc.cog.run_tick(at(FRI, 9, 55))

    cc.notify.assert_awaited_once()
    assert _embed_title(cc.notify).startswith(CONS)


# ── T+1 ───────────────────────────────────────────────────────────────
async def test_t1_p1_uses_entry_profile_label_aggressive() -> None:
    now = _at(12, 10)
    with patch(ENTRY, new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)):
        sent, _ = await _push(_upgrade(now), now)

    title = _embed_title(sent)
    assert _channel(sent) == "push_engine_p1_entry"
    assert title.startswith(AGGR)
    assert len(title) <= 256


async def test_t1_p2_uses_entry_profile_label_conservative() -> None:
    now = _at(15, 40)
    with patch(ENTRY, new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE)):
        sent, _ = await _push(_settle(now), now)

    assert _channel(sent) == "push_engine_p2_watch"
    assert _embed_title(sent).startswith(CONS)


async def test_t1_label_reuses_sizing_profile() -> None:
    now = _at(12, 10)
    entry = AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)
    with patch(ENTRY, new=entry):
        sent, _ = await _push(_upgrade(now), now)

    entry.assert_awaited_once()
    sent.assert_awaited_once()
    assert _embed_title(sent).startswith(AGGR)


# ── 標籤須在最後一次 leader 檢查之前算好 ──────────────────────────────
def _lose_leadership_on_label(bot: Any) -> AsyncMock:
    async def _resolve(user_id: int) -> str:
        bot._is_leader_instance = False
        return CONS

    return AsyncMock(side_effect=_resolve)


@pytest.mark.parametrize(
    "now",
    [at(FRI, 9, 55), at(FRI, 10, 0), at(FRI, 10, 20), None],
    ids=["reminder", "execution", "overdue", "gap"],
)
async def test_minus3x_label_computed_before_final_leader_check(
    m3: M3Env, now: Optional[datetime]
) -> None:
    resolver = _lose_leadership_on_label(m3.cog.bot)
    with patch.object(m3_mod, "_mode_label", resolver):
        if now is None:
            await m3.cog._send_gap(THU, at(THU, 16, 15), USER, "SQQQ", ("原因",))
        else:
            await m3.seed_and_hold()
            await m3.cog.run_tick(now)

    resolver.assert_awaited()
    m3.notify.assert_not_awaited()


async def test_minus3x_settle_and_p0_label_resolved_by_caller() -> None:
    cog = Minus3xLiveSchedulerCog(MagicMock())
    cog.bot._is_leader_instance = True
    resolver = _lose_leadership_on_label(cog.bot)
    notify_p0 = AsyncMock()
    row = push_state.ScheduledAction(
        id=1,
        user_id=USER,
        symbol="SQQQ",
        action_kind=push_state.ACTION_MINUS3X_LIQUIDATE,
        reason="r",
        created_trade_date=THU.isoformat(),
        execute_trade_date=FRI.isoformat(),
        status="PENDING",
    )
    with (
        patch.object(m3_mod, "_mode_label", resolver),
        patch.object(cog, "_notify_p0", notify_p0),
    ):
        done = await cog._settle_scheduled(THU, at(THU, 16, 15), USER, "SQQQ", row)

    assert done is False
    resolver.assert_awaited()
    notify_p0.assert_not_awaited()


async def test_cc_close_label_computed_before_final_leader_check(cc: CcEnv) -> None:
    resolver = _lose_leadership_on_label(cc.cog.bot)
    with patch.object(cc_mod, "_mode_label", resolver):
        await cc.cog.run_tick(at(THU, 16, 15))
        await cc.cog.run_tick(at(FRI, 9, 55))

    resolver.assert_awaited()
    cc.notify.assert_not_awaited()


# ── −3x 即時評估 ──────────────────────────────────────────────────────
@pytest.mark.parametrize("lose_leadership", [False, True], ids=["leader", "lost"])
async def test_minus3x_evaluate_symbol_labels_then_rechecks_leader(
    db_conn: Any, lose_leadership: bool
) -> None:
    cog = Minus3xLiveSchedulerCog(MagicMock())
    cog.bot._is_leader_instance = True

    async def _resolve(user_id: int) -> str:
        # 標籤須在排程寫入之後解析
        assert push_state.get_actions_for_date("LIVE", FRI.isoformat(), ("PENDING",))
        if lose_leadership:
            cog.bot._is_leader_instance = False
        return AGGR

    resolver = AsyncMock(side_effect=_resolve)
    notify_p0 = AsyncMock()
    decision = ExitDecision(
        symbol="SQQQ",
        action="−3x 清倉",
        priority="P0",
        should_act=True,
        reasons=("VTS 0.90 < 1.00",),
        notes=(),
        red_line=None,
    )
    with (
        patch.object(m3_mod, "_mode_label", resolver),
        patch.object(m3_mod, "evaluate_minus3x_liquidation", return_value=decision),
        patch.object(cog, "_regime_inputs", AsyncMock(return_value=None)),
        patch.object(cog, "_momentum", AsyncMock(return_value=None)),
        patch.object(cog, "_notify_p0", notify_p0),
    ):
        done = await cog._evaluate_symbol(
            THU,
            at(THU, 16, 15),
            "VERIFY",
            USER,
            FRI,
            m3_mod._Holding("SQQQ", 100.0, "2026-12-01"),
            m3_mod._PassData(),
        )

    resolver.assert_awaited_once_with(USER)
    assert done is not lose_leadership
    if lose_leadership:
        notify_p0.assert_not_awaited()
    else:
        notify_p0.assert_awaited_once()
        assert notify_p0.await_args is not None
        assert notify_p0.await_args.kwargs["label"] == AGGR
