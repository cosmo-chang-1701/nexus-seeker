"""單元測試：cogs/trading/push_engine_core_rotation.py（狀態 DAO 與資金帳本用真實 DB）。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import config
import pytest
from cogs.trading import push_engine_core_rotation as mod
from cogs.trading.push_engine_core_rotation import CoreRotationPhase
from cogs.trading.push_engine_dry_run import _Tick
from database import push_engine_state as push_state
from database.cache import get_kv_cache_or_raise
from database.connection import execute_write_async
from database.core_rotation_state import (
    claim_core_rotation,
    load_latest_core_rotation,
)
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_allocation import (
    AllocationTarget,
    RotationOrder,
    RotationPlan,
)
from services import core_rotation_target_tracker as tracker
from services.core_rotation_service import CoreRotationDecision, DecisionAccount
from services.notification_dispatcher import notify as real_notify

from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    at,
    h,  # noqa: F401  （fixture）
)

UID = 990311
OTHER = 990312
CARD = f"push_live_core_rotation_{UID}_{WED.isoformat()}"
BOXX_CARD = f"push_live_boxx_{UID}_{WED.isoformat()}"
_PLAN_JSON = (
    '{"v": 2, "quantities": {"BOXX": 0, "SPY": 100, "QQQ": 0},'
    ' "sellable": {"BOXX": 0, "SPY": 100, "QQQ": 0}, "blocked": [],'
    ' "orders": [{"symbol": "SPY", "side": "SELL", "shares": 7}]}'
)


def _account(boxx: float = 10.0) -> DecisionAccount:
    quantities = {"BOXX": boxx, "SPY": 100.0, "QQQ": 200.0}
    return DecisionAccount(
        quantities=quantities,
        prices={"BOXX": 100.0, "SPY": 500.0, "QQQ": 400.0},
        locked_shares={"BOXX": 0.0, "SPY": 0.0, "QQQ": 100.0},
        nav=200_000.0,
        cash=1_234.0,
        short_put_collateral=0.0,
        ledger_quantities={**quantities},
    )


def _decision(
    regime: str = "A",
    orders: tuple[RotationOrder, ...] = (
        RotationOrder("BOXX", "BUY", 30),
        RotationOrder("SPY", "SELL", 7),
    ),
    *,
    status: str = "READY",
    cc_blocked: tuple[tuple[str, int], ...] = (),
    short_legs: tuple[str, ...] = (),
    gap: Optional[float] = 0.0,
    previous: Optional[date] = date(2026, 12, 1),
    sweep: Optional[RotationOrder] = None,
    reasons: tuple[str, ...] = ("原因甲",),
    key: str = "K1",
    boxx: float = 10.0,
) -> CoreRotationDecision:
    target = AllocationTarget(True, 0.3, 0.05, True, True, False, ())
    plan = RotationPlan(True, orders, cc_blocked, (), short_legs)
    return CoreRotationDecision(
        status,  # type: ignore[arg-type]
        regime,  # type: ignore[arg-type]
        target,
        key,
        plan,
        reasons,
        plan_json=_PLAN_JSON,
        collateral_gap_usd=gap,
        sweep=sweep,
        account=_account(boxx),
        previous_trade_date=previous,
    )


def _sweep(shares: int = 50, **kwargs: Any) -> CoreRotationDecision:
    return _decision(
        orders=(),
        status="NO_ACTION",
        sweep=RotationOrder("BOXX", "BUY", shares),
        **kwargs,
    )


def _status(status: str, *reasons: str) -> CoreRotationDecision:
    return CoreRotationDecision(status, None, None, None, None, reasons)  # type: ignore[arg-type]


class Env:
    def __init__(self, harness: Harness) -> None:
        self.h = harness
        harness.user_ids = [UID]
        self.enabled = True
        self.decide = AsyncMock(return_value=_decision())
        self.notify = AsyncMock(return_value=True)
        self.market = AsyncMock(return_value=SimpleNamespace(ok=True))
        self.cog = harness.new_cog()
        self.phase = CoreRotationPhase(self.cog)

    @property
    def claim(self) -> Any:
        return push_state.claim_active_trade

    @property
    def release(self) -> Any:
        return push_state.release_active_trade

    async def run(
        self,
        regime: str = "A",
        *,
        window: bool = True,
        session: bool = True,
        now: Optional[datetime] = None,
        phase: Optional[CoreRotationPhase] = None,
    ) -> None:
        now = now or at(WED, 10, 2)
        tick = _Tick(
            now_et=now,
            trade_date=now.date(),
            session=SessionContext(True, time(9, 30), time(16, 0)),
        )
        tick.regime_decision = SimpleNamespace(  # type: ignore[assignment]
            regime=regime,
            spx_buffer_pct=0.8,
            unlock_aggressive_equity=False,
            unlock_full_cc=False,
        )
        await (phase or self.phase).run(
            tick, in_execution_window=window, in_regular_session=session
        )

    def text(self, index: int = -1) -> str:
        embed = self.notify.await_args_list[index].kwargs["embed"]
        return f"{embed.title}\n{embed.description}"


async def _clean() -> None:
    for uid in (UID, OTHER):
        await execute_write_async(
            "DELETE FROM core_rotation_daily WHERE user_id = ?", (uid,)
        )
        await execute_write_async(
            "DELETE FROM kv_cache WHERE key LIKE ?", (f"%{uid}%",)
        )


@pytest.fixture
async def env(
    h: Harness,  # noqa: F811
    db_conn: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await _clean()
    e = Env(h)

    async def _enabled(user_id: int, channel: str) -> bool:
        return e.enabled

    monkeypatch.setattr(config, "CORE_ROTATION_CARDS_ENABLED", True)
    monkeypatch.setattr(mod, "decide_core_rotation", e.decide)
    monkeypatch.setattr(mod, "load_rotation_market_context", e.market)
    monkeypatch.setattr(mod, "notify", e.notify)
    monkeypatch.setattr(mod, "is_channel_enabled", _enabled)
    yield e
    await _clean()


def _awaited(mock: Any) -> Any:
    call = mock.await_args
    assert call is not None
    return call


async def _ledger() -> list[tuple[str, str, float]]:
    ledger = await tracker.load_funding_ledger(UID, WED)
    return [(leg.symbol, leg.side, leg.shares) for leg in ledger.legs]


def _row() -> Any:
    return load_latest_core_rotation(UID)


# ── 認領、派發、退回 ───────────────────────────────────────────────────
async def test_claim_quota_notify_mark_order(env: Env) -> None:
    seen: list[str] = []

    async def _claim(*args: Any) -> bool:
        assert _row().status == "CLAIMED"
        seen.append("quota")
        return True

    async def _notify(*args: Any, **kwargs: Any) -> bool:
        assert _row().status == "CLAIMED" and len(await _ledger()) == 2
        assert kwargs["dedup_key"] == CARD and args[2] == "push_engine_p2_watch"
        seen.append("notify")
        return True

    env.claim.side_effect = _claim
    env.notify.side_effect = _notify
    with patch.object(
        env.cog, "_gate", wraps=env.cog._gate
    ) as gate:  # 走真實靜默防火牆
        await env.run()
    request = _awaited(gate).args[2]
    assert (request.priority, request.kind, request.symbol) == (
        "P2",
        "SCHEDULED_EXECUTION",
        None,
    )
    assert seen == ["quota", "notify"]
    assert _row().status == "SENT"
    env.release.assert_not_called()
    await env.run()
    env.notify.assert_awaited_once()


async def test_not_delivered_releases_row_and_quota(env: Env) -> None:
    async def _lose_leader(*args: Any, **kwargs: Any) -> bool:
        env.h.bot._is_leader_instance = False
        return False

    env.notify.side_effect = _lose_leader
    await env.run()
    assert _row() is None and await _ledger() == []
    env.release.assert_awaited_once()
    # 非 leader：下一輪重試；仍是 leader 則為終局
    env.h.bot._is_leader_instance = True
    env.notify.side_effect = None
    env.notify.return_value = False
    await env.run()
    await env.run()
    assert env.notify.await_count == 2 and _row() is None


async def test_notify_exception_keeps_claims(env: Env) -> None:
    env.notify.side_effect = RuntimeError("boom")
    await env.run()
    await env.run()
    assert _row().status == "CLAIMED" and len(await _ledger()) == 2
    env.release.assert_not_called()
    env.notify.assert_awaited_once()


async def test_mark_sent_failure_keeps_claims(env: Env) -> None:
    with patch.object(
        mod, "mark_core_rotation_sent", AsyncMock(side_effect=OSError("x"))
    ):
        await env.run()
    assert _row().status == "CLAIMED" and len(await _ledger()) == 2
    env.release.assert_not_called()


async def test_claim_error_is_retried(env: Env) -> None:
    with patch.object(mod, "claim_core_rotation", AsyncMock(side_effect=OSError("x"))):
        await env.run()
    env.notify.assert_not_called()
    await env.run()
    env.notify.assert_awaited_once()


async def test_refused_ledger_record_releases_and_redecides(env: Env) -> None:
    with patch.object(mod, "record_funding_instruction", AsyncMock(return_value=False)):
        await env.run()
    env.notify.assert_not_called()
    assert _row() is None and env.decide.await_count == 2
    assert env.release.await_count == 2


async def test_quota_full_blocks_ab_card(env: Env) -> None:
    env.claim.return_value = False
    await env.run()
    env.notify.assert_not_called()
    assert _row() is None and await _ledger() == []
    env.release.assert_not_called()


async def test_quota_full_still_sends_regime_c_sell(env: Env) -> None:
    env.claim.return_value = False
    env.decide.return_value = _decision("C", (RotationOrder("SPY", "SELL", 7),))
    with patch.object(env.cog, "_gate", wraps=env.cog._gate) as gate:
        await env.run("C")
    request = _awaited(gate).args[2]
    assert (request.priority, request.kind) == ("P0", "EXIT")
    assert _awaited(env.notify).args[2] == "push_engine_p0_risk"
    assert _row().status == "SENT"
    env.release.assert_not_called()


async def test_quota_cap_is_three_in_scenario_a(env: Env) -> None:
    await env.run()
    assert _awaited(env.claim).args == (UID, mod.MODE, WED.isoformat(), 3)


# ── 時段、記號、重試 ──────────────────────────────────────────────────
async def test_ab_only_inside_execution_window(env: Env) -> None:
    await env.run(window=False)
    env.decide.assert_not_called()
    await env.run()
    env.notify.assert_awaited_once()


async def test_c_any_regular_session_tick(env: Env) -> None:
    env.decide.return_value = _decision("C", (RotationOrder("SPY", "SELL", 7),))
    await env.run("C", window=False, session=False)
    env.decide.assert_not_called()
    await env.run("C", window=False)
    env.notify.assert_awaited_once()


async def test_ab_hold_does_not_block_same_day_c(env: Env) -> None:
    env.decide.return_value = _status("HOLD")
    await env.run()
    await env.run()
    assert env.decide.await_count == 1
    env.decide.return_value = _decision("C", (RotationOrder("SPY", "SELL", 7),))
    await env.run("C", window=False)
    env.notify.assert_awaited_once()


async def test_insufficient_is_retried_and_logged_once(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.decide.return_value = _status("INSUFFICIENT_DATA", "缺報價")
    with caplog.at_level(logging.INFO, logger=mod.__name__):
        await env.run()
        await env.run()
        env.decide.return_value = _status("INSUFFICIENT_DATA", "缺淨值")
        await env.run()
    assert env.decide.await_count == 3
    assert len([r for r in caplog.records if "資料不足" in r.getMessage()]) == 2


async def test_rotation_and_sweep_are_exclusive(env: Env) -> None:
    env.decide.return_value = _decision(sweep=RotationOrder("BOXX", "BUY", 50))
    await env.run()
    env.notify.assert_awaited_once()
    assert _awaited(env.notify).kwargs["dedup_key"] == CARD
    assert env.h.log_entries("BOXX_SWEEP") == []


async def test_sweep_uses_no_quota_or_row(env: Env) -> None:
    env.decide.return_value = _sweep()
    await env.run()
    assert _awaited(env.notify).kwargs["dedup_key"] == BOXX_CARD
    env.claim.assert_not_called()
    assert _row() is None
    assert await _ledger() == [("BOXX", "BUY", 50.0)]
    assert "整次輪動" not in env.text() and "買入 BOXX 50 股" in env.text()


async def test_sweep_outside_window_is_not_terminal(env: Env) -> None:
    env.decide.return_value = _sweep(regime="C")
    await env.run("C", window=False)
    env.notify.assert_not_called()
    await env.run("C")
    env.notify.assert_awaited_once()


async def test_ignored_sweep_repeats_only_on_change(env: Env) -> None:
    env.decide.return_value = _sweep()
    await env.run()
    next_day = at(WED + timedelta(days=1), 10, 2)
    # 1 股的價格飄移不算所需金額改變
    env.decide.return_value = _sweep(51)
    await env.run(now=next_day)
    assert env.notify.await_count == 1
    env.decide.return_value = _sweep(80)
    await env.run(now=at(WED + timedelta(days=2), 10, 2))
    assert env.notify.await_count == 2
    env.decide.return_value = _sweep(80, key="K2")
    await env.run(now=at(WED + timedelta(days=5), 10, 2))
    assert env.notify.await_count == 3


async def test_sweep_not_delivered_releases_ledger(env: Env) -> None:
    env.decide.return_value = _sweep()
    env.notify.return_value = False
    await env.run()
    assert await _ledger() == []


async def test_kill_switch_sends_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "CORE_ROTATION_CARDS_ENABLED", False)
    await env.run()
    env.decide.assert_not_called()
    env.notify.assert_not_called()


async def test_channel_off_claims_nothing(env: Env) -> None:
    env.enabled = False
    await env.run()
    env.claim.assert_not_called()
    env.notify.assert_not_called()
    assert _row() is None and await _ledger() == []


async def test_one_user_failure_does_not_stop_others(env: Env) -> None:
    env.h.user_ids = [UID, OTHER]

    async def _decide(bot: Any, user_id: int, **kwargs: Any) -> Any:
        if user_id == UID:
            raise RuntimeError("boom")
        return _decision()

    env.decide.side_effect = _decide
    await env.run()
    assert [c.args[1] for c in env.notify.await_args_list] == [OTHER]


async def test_cancel_during_dispatch_still_completes(env: Env) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def _notify(*args: Any, **kwargs: Any) -> bool:
        started.set()
        await release.wait()
        return True

    env.notify.side_effect = _notify
    outer = asyncio.create_task(env.run())
    await started.wait()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    release.set()
    await asyncio.gather(*env.phase._tasks)
    assert _row().status == "SENT" and len(await _ledger()) == 2


async def _orphan(regime: str) -> None:
    assert await claim_core_rotation(
        UID,
        WED,
        target_key="K1",
        regime=regime,  # type: ignore[arg-type]
        blocked=False,
        plan_json=_PLAN_JSON,
    )


async def test_restart_orphan_claim_resends_c_sell(env: Env) -> None:
    await _orphan("C")
    assert await tracker.record_funding_instruction(
        UID, WED, CARD, (RotationOrder("SPY", "SELL", 7),), {"SPY": 100.0}
    )

    async def _decide(*args: Any, **kwargs: Any) -> Any:
        if _row() is not None and _row().status == "CLAIMED":
            return CoreRotationDecision("HOLD", "C", None, None, None, ())
        return _decision("C", (RotationOrder("SPY", "SELL", 7),))

    env.decide.side_effect = _decide
    await env.run("C", window=False)
    env.notify.assert_awaited_once()
    assert _row().status == "SENT"
    # 重啟後的新實例不再重發
    await env.run("C", phase=CoreRotationPhase(env.cog))
    env.notify.assert_awaited_once()


async def test_restart_orphan_claim_ab_only_warns(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    await _orphan("A")
    env.decide.return_value = CoreRotationDecision("HOLD", "A", None, None, None, ())
    await env.run()
    env.notify.assert_not_called()
    assert _row().status == "CLAIMED"
    assert "未確認送達" in caplog.text


async def test_reflected_sweep_blocks_later_c_buy_card(env: Env) -> None:
    env.decide.return_value = _sweep()
    await env.run()
    env.decide.return_value = _decision(
        "C", (RotationOrder("BOXX", "BUY", 30),), boxx=60
    )
    await env.run("C")
    env.notify.assert_awaited_once()
    assert _row() is None


async def test_unreflected_sweep_allows_protective_c_sell(env: Env) -> None:
    env.decide.return_value = _sweep()
    await env.run()
    env.decide.return_value = replace(
        _decision("C", (RotationOrder("SPY", "SELL", 7),)), protective_only=True
    )
    await env.run("C")
    assert env.notify.await_count == 2 and _row().status == "SENT"
    assert await _ledger() == [("BOXX", "BUY", 50.0), ("SPY", "SELL", 7.0)]


@pytest.mark.parametrize("raises", [True, False])
async def test_possibly_delivered_card_is_never_resent(env: Env, raises: bool) -> None:
    async def _decide(*args: Any, **kwargs: Any) -> Any:
        if _row() is not None:
            return CoreRotationDecision("HOLD", "C", None, None, None, ())
        return _decision()

    env.decide.side_effect = _decide
    if raises:
        env.notify.side_effect = RuntimeError("boom")
    # notify 回 True 但去重鍵未寫入、標記失敗
    with patch.object(
        mod, "mark_core_rotation_sent", AsyncMock(side_effect=OSError("x"))
    ):
        await env.run()
    # 原卡計畫含賣單，換成體制 C 也不得退回重發
    await env.run("C")
    env.notify.assert_awaited_once()
    assert _row().status == "CLAIMED" and len(await _ledger()) == 2
    env.release.assert_not_called()


async def test_delivered_key_marks_claimed_row_sent(env: Env) -> None:
    await _orphan("A")
    await execute_write_async(
        "INSERT INTO kv_cache (key, value) VALUES (?, ?)", (CARD, "true")
    )
    env.decide.return_value = CoreRotationDecision("HOLD", "A", None, None, None, ())
    await env.run()
    assert _row().status == "SENT"
    env.notify.assert_not_called()


async def test_record_read_failure_is_retried(env: Env) -> None:
    with patch.object(mod, "load_latest_core_rotation", side_effect=OSError("x")):
        await env.run()
    env.decide.assert_not_called()
    await env.run()
    env.notify.assert_awaited_once()


async def test_ledger_release_failure_keeps_row(env: Env) -> None:
    env.notify.return_value = False
    with patch.object(
        mod, "release_funding_instruction", AsyncMock(return_value=False)
    ):
        await env.run()
    assert _row().status == "CLAIMED"


async def test_interrupted_record_releases_ledger(env: Env) -> None:
    async def _record_then_fail(*args: Any, **kwargs: Any) -> bool:
        assert await tracker.record_funding_instruction(*args, **kwargs)
        raise OSError("x")

    with patch.object(mod, "record_funding_instruction", _record_then_fail):
        await env.run()
    assert _row() is None and await _ledger() == []


async def test_quota_full_is_logged_once(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.claim.return_value = False
    env.decide.return_value = _decision("C", (RotationOrder("BOXX", "BUY", 30),))
    await env.run("C")
    await env.run("C")
    assert caplog.text.count("未認領到主動額度") == 1


async def test_first_line_not_repeated_on_later_sweeps(env: Env) -> None:
    env.decide.return_value = _sweep(previous=None)
    await env.run()
    env.decide.return_value = _sweep(80, previous=None)
    await env.run(now=at(WED + timedelta(days=1), 10, 2))
    assert "首次依新配置規則" in env.text(0)
    assert "首次依新配置規則" not in env.text(1)


# ── 卡片與稽核 ────────────────────────────────────────────────────────
async def test_card_lists_orders_cc_and_gap(env: Env) -> None:
    env.decide.return_value = _decision(
        "C",
        (RotationOrder("BOXX", "BUY", 30), RotationOrder("SPY", "SELL", 7)),
        cc_blocked=(("QQQ", 100),),
        gap=1500.0,
    )
    await env.run("C")
    text = env.text()
    for part in (
        "目標：BOXX ≥ 30%、SPY／QQQ 各半",
        "QQQ 有 100 股",
        "請先平倉 CC",
        "擔保金缺口 $1,500.00",
        "淨值 $200,000.00",
        "原因甲",
        "整次輪動計 1 筆主動交易",
        "個股不建議賣出",
    ):
        assert part in text
    assert text.index("賣出 SPY 7 股") < text.index("買入 BOXX 30 股")
    assert "首次依新配置規則" not in text


async def test_card_unknown_gap_is_not_zero(env: Env) -> None:
    env.decide.return_value = _decision(gap=None)
    await env.run()
    assert "擔保金缺口未知" in env.text() and "缺口 $0" not in env.text()


async def test_first_card_asks_to_verify_inputs(env: Env) -> None:
    env.decide.return_value = _decision(previous=None)
    await env.run()
    assert "首次依新配置規則產生，請先核對持股、現金與淨值" in env.text()


async def test_blocked_flag_includes_short_legs(env: Env) -> None:
    env.decide.return_value = _decision(short_legs=("SPY",))
    await env.run()
    assert _row().blocked is True


async def test_cc_blocked_without_orders_claims_no_quota(env: Env) -> None:
    env.decide.return_value = _decision(
        "C", (), status="CC_BLOCKED", cc_blocked=(("QQQ", 100),)
    )
    await env.run("C")
    env.claim.assert_not_called()
    assert _awaited(env.notify).args[2] == "push_engine_p0_risk"
    assert _row().status == "SENT"


async def test_trade_date_is_pure_date(env: Env) -> None:
    with patch.object(mod, "claim_core_rotation", wraps=claim_core_rotation) as claim:
        await env.run()
    assert type(_awaited(claim).args[1]) is date
    assert _row().trade_date == WED


async def test_audit_payload_has_no_nav_or_cash(env: Env) -> None:
    await env.run()
    (row,) = env.h.log_entries("CORE_ROTATION")
    assert set(row["payload"]) == {"status", "target_key", "orders", "cc_blocked"}
    for secret in ("200000", "200,000", "1234", "1,234"):
        assert secret not in str(row)


async def test_target_tracker_flag_is_passed(env: Env) -> None:
    monday = date(2026, 11, 30)
    assert await claim_core_rotation(
        UID, monday, target_key="K0", regime="A", blocked=False
    )
    await tracker.record_target_key(UID, monday, "K0")
    await tracker.record_target_key(UID, date(2026, 12, 1), "K1")
    await env.run()
    assert _awaited(env.decide).kwargs["target_changed_since"] is True
    stored = get_kv_cache_or_raise(f"core_rotation_target_{UID}")
    assert stored is not None and stored["key"] == "K1"


# ── 逾時、失去 leader 與重試 ──────────────────────────────────────────
async def _hang(*args: Any, **kwargs: Any) -> Any:
    await asyncio.sleep(30)


def _hang_for_first_user(env: Env) -> None:
    async def _decide(bot: Any, user_id: int, **kwargs: Any) -> CoreRotationDecision:
        if user_id == UID:
            await asyncio.sleep(30)
        return _decision()

    env.decide.side_effect = _decide


def _sent_users(env: Env) -> list[int]:
    return [c.args[1] for c in env.notify.await_args_list]


def _evaluated_users(env: Env) -> list[int]:
    return [c.args[1] for c in env.decide.await_args_list]


async def test_user_timeout_skips_only_that_user_and_retries(env: Env) -> None:
    env.h.user_ids = [UID, OTHER]
    _hang_for_first_user(env)
    with patch.object(mod, "USER_TIMEOUT_SECONDS", 0.5):
        await env.run()
    assert _sent_users(env) == [OTHER]
    assert _row() is None and await _ledger() == []
    env.claim.assert_awaited_once()
    assert env.claim.await_args is not None
    assert env.claim.await_args.args[0] == OTHER

    env.decide.side_effect = None
    await env.run()
    assert _sent_users(env) == [OTHER, UID]


async def test_total_deadline_logs_unreached_users_and_retries(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.h.user_ids = [UID, OTHER]
    _hang_for_first_user(env)
    with patch.object(mod, "TOTAL_TIMEOUT_SECONDS", 0.5):
        await env.run()
    assert _evaluated_users(env) == [UID]
    assert f"未評估的使用者: [{OTHER}]" in caplog.text
    env.notify.assert_not_awaited()

    env.decide.side_effect = None
    await env.run()
    assert _sent_users(env) == [UID, OTHER]


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_market_load_failure_sends_nothing_and_ch1_still_runs(
    env: Env, failure: str
) -> None:
    env.market.side_effect = RuntimeError("boom") if failure == "error" else _hang
    ch1 = AsyncMock()
    with (
        patch.object(env.cog._ch1, "phase_ch1", ch1),
        patch.object(mod, "TOTAL_TIMEOUT_SECONDS", 0.5),
    ):
        await env.cog.run_tick(at(WED, 10, 2))
        env.decide.assert_not_awaited()
        env.notify.assert_not_awaited()
        ch1.assert_awaited_once()

        env.market.side_effect = None
        await env.cog.run_tick(at(WED, 10, 7))
    assert _sent_users(env) == [UID]


async def test_unreadable_user_list_is_not_terminal(env: Env) -> None:
    env.h.user_ids = []  # 空清單視為讀取失敗（`_all_user_ids` 回 None）
    await env.run()
    env.decide.assert_not_awaited()
    env.h.user_ids = [UID]
    await env.run()
    assert _sent_users(env) == [UID]


async def test_undelivered_sweep_is_sent_exactly_once_by_new_instance(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.decide.return_value = _sweep()
    env.notify.return_value = False
    await env.run()
    env.notify.assert_awaited_once()
    assert await _ledger() == []

    # 改用真實 notify()，由它寫入持久去重鍵
    env.h.bot.queue_dm = AsyncMock()
    monkeypatch.setattr(mod, "notify", real_notify)
    await env.run(phase=CoreRotationPhase(env.h.new_cog()))
    await env.run(phase=CoreRotationPhase(env.h.new_cog()))
    env.h.bot.queue_dm.assert_awaited_once()
    assert get_kv_cache_or_raise(BOXX_CARD)


async def test_unreadable_sweep_key_holds_card_and_retries(env: Env) -> None:
    env.decide.return_value = _sweep()

    def _read(key: str) -> Any:
        if key.startswith("push_live_boxx_"):
            raise RuntimeError("db")
        return get_kv_cache_or_raise(key)

    with patch.object(mod, "get_kv_cache_or_raise", side_effect=_read):
        await env.run()
    env.notify.assert_not_awaited()
    assert await _ledger() == []
    await env.run()
    env.notify.assert_awaited_once()


async def test_lost_leadership_stops_remaining_users(env: Env) -> None:
    env.h.user_ids = [UID, OTHER]

    async def _notify(*args: Any, **kwargs: Any) -> bool:
        env.h.bot._is_leader_instance = False
        return True

    env.notify.side_effect = _notify
    await env.run()
    assert _evaluated_users(env) == [UID] and _sent_users(env) == [UID]

    env.h.bot._is_leader_instance = True
    env.notify.side_effect = None
    await env.run()
    assert _sent_users(env) == [UID, OTHER]
