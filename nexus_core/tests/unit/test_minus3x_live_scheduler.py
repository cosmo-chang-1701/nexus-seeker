"""−3x 清倉實推排程 Cog 單元測試（真實 DB；外部輸入與推播以替身隔離）。

每個測試只隔離它名稱所指的規則：其餘輸入維持「不觸發、無缺失」的良性值。
"""

import json
import math
from collections.abc import Generator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import config
from cogs.trading import minus3x_live_scheduler as mod
from cogs.trading.minus3x_live_scheduler import Minus3xLiveSchedulerCog
from database import push_engine_state as push_state
from database.cache import (
    _KV_CACHE_DEDUP_KEY_PREFIXES,
    get_kv_cache,
    purge_stale_kv_cache_dedup_keys,
)

ET = ZoneInfo("America/New_York")
M = "cogs.trading.minus3x_live_scheduler"
USER = 7
OTHER = 8
WED = date(2026, 12, 2)
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
SAT = date(2026, 12, 5)
MON = date(2026, 12, 7)
HALF_DAY = date(2026, 11, 27)  # 感恩節次日：13:00 ET 收盤
THIRD = 9
ALL_STATUSES = ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
_UNSET: Any = object()


def at(day: date, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


TAIL = at(THU, 15, 30)
VERIFY = at(THU, 16, 15)
LATE = at(THU, 17, 0)
REMIND = at(FRI, 9, 55)
EXEC = at(FRI, 10, 0)


@dataclass
class Env:
    cog: Minus3xLiveSchedulerCog
    db: Any
    notify: AsyncMock
    channel: AsyncMock
    inputs: AsyncMock
    psq: AsyncMock
    sent: list[str]

    def hold(
        self,
        symbol: str = "SQQQ",
        quantity: Any = 100.0,
        acquired: Any = "2026-12-01",
        user: int = USER,
    ) -> None:
        """寫入一筆 HOLDING；quantity／acquired 為 `...` 時該鍵整個不存在。"""
        meta: dict[str, Any] = {"quantity": quantity, "acquired_at": acquired}
        meta = {k: v for k, v in meta.items() if v is not ...}
        self.db.execute(
            "INSERT INTO assets (user_id, symbol, context_type, metadata) "
            "VALUES (?, ?, 'HOLDING', ?)",
            (user, symbol, json.dumps(meta)),
        )
        self.db.commit()

    def set_inputs(
        self,
        vts: Any = 1.2,
        spot: Any = 500.0,
        flip: Any = 520.0,
    ) -> None:
        """預設為良性輸入：VTS 1.2、SPY 低於 Flip 3.8%（緩衝 < −1%）。"""
        self.inputs.return_value = SimpleNamespace(
            vts_ratio=vts, spy_spot=spot, gamma_flip=flip
        )

    def set_momentum(self, value: Any) -> None:
        self.psq.return_value = (
            {"D": SimpleNamespace(momentum_value=value)},
            None,
        )

    def actions(self, day: date = FRI) -> list[push_state.ScheduledAction]:
        return push_state.get_actions_for_date("LIVE", day.isoformat(), ALL_STATUSES)

    def statuses(self, day: date = FRI) -> list[str]:
        return [a.status for a in self.actions(day)]

    async def seed(
        self,
        execute: date = FRI,
        user: int = USER,
        symbol: str = "SQQQ",
        created: date = THU,
        reason: Optional[str] = "VTS 0.90 < 1.00",
    ) -> None:
        assert await push_state.schedule_action(
            user,
            "LIVE",
            symbol,
            push_state.ACTION_MINUS3X_LIQUIDATE,
            reason,
            created.isoformat(),
            execute.isoformat(),
        )

    def last_embed(self) -> Any:
        call = self.notify.await_args
        assert call is not None
        return call.kwargs["embed"]

    def keys(self) -> list[str]:
        """實際送出（未被去重擋下）的 dedup_key。"""
        return list(self.sent)

    def state(self) -> Any:
        return get_kv_cache(mod.STATE_KEY)

    def set_state(
        self, since: Optional[date], days: Optional[dict[str, Any]] = None
    ) -> None:
        """直接寫入永久狀態（模擬先前已運作的環境）。"""
        value = {
            "since": None if since is None else since.isoformat(),
            "days": days or {},
        }
        self.db.execute(
            "INSERT OR REPLACE INTO kv_cache (key, value) VALUES (?, ?)",
            (mod.STATE_KEY, json.dumps(value)),
        )
        self.db.commit()

    def active_trades(self, day: date = FRI, user: int = USER) -> int:
        return push_state.get_daily_state(
            user, "LIVE", day.isoformat()
        ).active_trades_today


@pytest.fixture
def env(db_conn: Any) -> Generator[Env, None, None]:
    bot = MagicMock()
    bot._is_leader_instance = True
    sent: list[str] = []

    async def dedup_notify(
        bot: Any,
        user_id: int,
        channel_key: str,
        *,
        embed: Any = None,
        dedup_key: Optional[str] = None,
    ) -> bool:
        """比照真實 notify：同一 dedup_key 只送一次，其餘回 False。"""
        assert dedup_key is not None
        if dedup_key in sent:
            return False
        sent.append(dedup_key)
        return True

    notify = AsyncMock(side_effect=dedup_notify)
    channel = AsyncMock(return_value=True)
    inputs = AsyncMock()
    psq = AsyncMock()
    with (
        patch(f"{M}.notify", notify),
        patch(f"{M}.is_channel_enabled", channel),
        patch(f"{M}.get_market_regime_inputs", inputs),
        patch(f"{M}.fetch_psq_matrix", psq),
        patch(f"{M}.is_memory_safe", return_value=True),
    ):
        e = Env(
            Minus3xLiveSchedulerCog(bot), db_conn, notify, channel, inputs, psq, sent
        )
        e.set_inputs()
        e.set_momentum(-0.5)
        yield e


# ── 無條件執行與環境旗標移除驗證 ──────────────────────────────────────
def test_rollout_flags_removed_from_config() -> None:
    assert not hasattr(config, "PUSH_ENGINE_LIVE_ENABLED")
    assert not hasattr(config, "PUSH_ENGINE_LIVE_MINUS3X_ENABLED")
    assert not hasattr(config, "minus3x_live_enabled")


async def test_runs_unconditionally_on_leader_memory_safe_trading_day(
    env: Env,
) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    await env.cog.run_tick(TAIL)
    assert len(env.actions()) == 1
    assert len(env.keys()) == 1


async def test_non_leader_is_noop(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)  # 若評估會跑，必然觸發清倉
    env.cog.bot._is_leader_instance = False

    await env.cog.run_tick(TAIL)

    env.notify.assert_not_awaited()
    env.inputs.assert_not_awaited()
    assert env.actions() == []
    assert env.state() is None


async def test_memory_unsafe_is_noop(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    with patch(f"{M}.is_memory_safe", return_value=False):
        await env.cog.run_tick(TAIL)

    env.notify.assert_not_awaited()
    env.inputs.assert_not_awaited()
    assert env.actions() == []
    assert env.state() is None


async def test_non_trading_day_is_noop(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(at(SAT, 15, 30))

    env.notify.assert_not_awaited()
    env.inputs.assert_not_awaited()
    assert env.actions() == []
    assert env.state() is None


# ── 尾盤觸發：排程一次、推播一次 ──────────────────────────────────────
async def test_tail_trigger_schedules_once_and_notifies_once(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(TAIL)
    await env.cog.run_tick(at(THU, 15, 31))
    await env.cog.run_tick(VERIFY)  # 盤後驗證再次觸發：UNIQUE 已存在，不得再推
    await env.cog.run_tick(at(THU, 16, 16))

    [action] = env.actions()
    assert action.action_kind == "MINUS3X_LIQUIDATE"
    assert action.symbol == "SQQQ"
    assert action.status == "PENDING"
    assert action.created_trade_date == "2026-12-03"
    assert "VTS" in (action.reason or "")
    assert len(env.keys()) == 1
    call = env.notify.await_args
    assert call is not None
    assert call.args[1:] == (USER, "push_engine_p0_risk")
    assert call.kwargs["dedup_key"] == f"push_live_minus3x_p0_{USER}_SQQQ_20261203"
    assert "BOXX" in call.kwargs["embed"].description


async def test_rerun_after_restart_does_not_renotify(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    await env.cog.run_tick(TAIL)
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    await restarted.run_tick(at(THU, 15, 40))

    assert len(env.keys()) == 1
    assert len(env.actions()) == 1


async def test_benign_inputs_schedule_nothing_and_mark_done(env: Env) -> None:
    env.hold()

    await env.cog.run_tick(TAIL)
    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    env.notify.assert_not_awaited()
    assert env.cog._node_done("TAIL", THU) and env.cog._node_done("VERIFY", THU)


async def test_post_close_window_also_triggers(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(VERIFY)

    assert env.statuses() == ["PENDING"]
    assert len(env.keys()) == 1


async def test_zero_known_quantity_is_not_held_and_silent(env: Env) -> None:
    env.hold(quantity=0.0)
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(TAIL)
    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    env.notify.assert_not_awaited()


async def test_non_minus3x_symbol_is_ignored(env: Env) -> None:
    env.hold(symbol="NVDA", quantity=50.0)
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(TAIL)

    assert env.actions() == []
    env.notify.assert_not_awaited()


async def test_users_are_isolated(env: Env) -> None:
    env.hold(user=USER)
    env.hold(user=OTHER)
    env.set_inputs(vts=0.9)
    real = mod._read_minus3x_holdings

    def flaky(user_id: int) -> Any:
        if user_id == USER:
            raise RuntimeError("db boom")
        return real(user_id)

    with patch(f"{M}._read_minus3x_holdings", side_effect=flaky):
        await env.cog.run_tick(TAIL)

    assert [a.user_id for a in env.actions()] == [OTHER]
    assert len(env.keys()) == 1
    assert not env.cog._node_done("TAIL", THU)  # 有使用者失敗：視窗內重試


# ── D16：資料缺失，絕不當成 0／不觸發清倉 ──────────────────────────────
@pytest.mark.parametrize("quantity", [..., "abc", math.nan, None, True], ids=str)
async def test_unknown_quantity_gap_card_not_schedule(env: Env, quantity: Any) -> None:
    env.hold(quantity=quantity)
    env.set_inputs(vts=0.9)  # 即使規則會觸發，股數未知也不得排程清倉

    await env.cog.run_tick(TAIL)  # 尾盤：靜默重試
    env.notify.assert_not_awaited()
    assert not env.cog._node_done("TAIL", THU)

    await env.cog.run_tick(VERIFY)  # 盤後：資料缺失卡
    assert env.actions() == []
    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]
    description = env.last_embed().description
    assert "資料缺失，無法判定 −3x 出場" in env.last_embed().title
    assert "持股數量" in description
    assert "清倉" in description and "不構成" in description


@pytest.mark.parametrize(
    ("kwargs", "marker"),
    [
        ({"vts": math.nan}, "VTS"),
        ({"vts": None}, "VTS"),
        ({"vts": 0.0}, "VTS"),
        ({"spot": math.nan}, "SPY 緩衝"),
        ({"flip": None}, "SPY 緩衝"),
    ],
    ids=str,
)
async def test_missing_regime_input_gap_card_and_never_liquidates(
    env: Env, kwargs: dict[str, Any], marker: str
) -> None:
    env.hold()
    env.set_inputs(**kwargs)

    await env.cog.run_tick(TAIL)
    env.notify.assert_not_awaited()
    await env.cog.run_tick(VERIFY)

    assert env.actions() == []  # NaN／缺值的 VTS 不當成 < 1.00，也不當成 0
    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]
    assert marker in env.last_embed().description


async def test_missing_momentum_gap_card(env: Env) -> None:
    env.hold()
    env.set_momentum(math.nan)

    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]
    assert "動能" in env.last_embed().description


async def test_momentum_fetch_failure_gap_card(env: Env) -> None:
    env.hold()
    env.psq.side_effect = RuntimeError("no data")

    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    assert len(env.keys()) == 1 and "_gap_" in env.keys()[0]


async def test_regime_inputs_unavailable_gap_card(env: Env) -> None:
    env.hold()
    env.inputs.return_value = None

    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    assert len(env.keys()) == 1 and "_gap_" in env.keys()[0]


async def test_missing_acquired_at_gap_card(env: Env) -> None:
    env.hold(acquired=...)

    await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    assert "持有交易日數" in env.last_embed().description


async def test_gap_card_with_valid_trigger_still_liquidates(env: Env) -> None:
    """VTS < 1.00 為有效觸發；動能缺失只是附註，不得因此放過清倉。"""
    env.hold()
    env.set_inputs(vts=0.9)
    env.set_momentum(None)

    await env.cog.run_tick(VERIFY)

    assert env.statuses() == ["PENDING"]
    assert env.keys() == [f"push_live_minus3x_p0_{USER}_SQQQ_20261203"]


async def test_gap_card_once_per_user_symbol_day(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=math.nan)

    await env.cog.run_tick(VERIFY)
    await env.cog.run_tick(at(THU, 16, 16))
    await env.cog.run_tick(LATE)  # 已完成：不再補送

    assert len(env.keys()) == 1


# ── 當日評估未完成：下一個合格 tick 不得靜默 ─────────────────────────────
async def test_missed_windows_send_gap_card_for_held_minus3x(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)  # 即使規則會觸發，漏跑只送缺失卡，不補排清倉

    await env.cog.run_tick(at(THU, 16, 30))  # 兩個視窗都已過
    await env.cog.run_tick(LATE)

    assert env.actions() == []
    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]
    assert "皆未完成" in env.last_embed().description


async def test_missed_check_survives_restart_without_duplicate(env: Env) -> None:
    env.hold()
    await env.cog.run_tick(LATE)
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    await restarted.run_tick(at(THU, 17, 5))

    assert len(env.keys()) == 1


async def test_missed_check_skipped_when_tail_completed(env: Env) -> None:
    env.hold()
    await env.cog.run_tick(TAIL)  # 完成（良性、不觸發）
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)  # 重啟：記憶體旗標消失，靠持久旗標
    await restarted.run_tick(LATE)

    env.notify.assert_not_awaited()


async def test_missed_check_unknown_quantity_also_gap_card(env: Env) -> None:
    env.hold(quantity="abc")

    await env.cog.run_tick(LATE)

    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]


async def test_missed_check_with_zero_holdings_is_silent_and_marks_done(
    env: Env,
) -> None:
    env.hold(symbol="NVDA", quantity=10.0)

    await env.cog.run_tick(LATE)

    env.notify.assert_not_awaited()
    assert env.cog._node_done("MISSED", THU)


async def test_missed_check_flag_read_failure_sends_nothing(env: Env) -> None:
    env.hold()
    with patch(f"{M}.get_kv_cache_or_raise", side_effect=RuntimeError("kv down")):
        await env.cog.run_tick(LATE)

    env.notify.assert_not_awaited()
    assert not env.cog._node_done("MISSED", THU)


async def test_missed_check_not_before_windows_end(env: Env) -> None:
    env.hold()

    await env.cog.run_tick(at(THU, 12, 0))
    await env.cog.run_tick(at(THU, 15, 50))  # 尾盤視窗之後、盤後視窗之前
    await env.cog.run_tick(at(THU, 16, 20))  # 盤後視窗內：走正常評估而非漏跑

    assert env.cog._node_done("VERIFY", THU)
    env.notify.assert_not_awaited()  # 良性輸入，且漏跑檢查未提前觸發


# ── 讀取失敗不是「沒有資料」 ─────────────────────────────────────────
async def test_user_list_read_failure_is_retried_not_empty(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    with patch(f"{M}.get_all_user_ids", side_effect=RuntimeError("db down")):
        await env.cog.run_tick(TAIL)
    assert not env.cog._node_done("TAIL", THU)
    assert env.actions() == []

    await env.cog.run_tick(at(THU, 15, 31))  # 恢復後同視窗重試
    assert env.statuses() == ["PENDING"]


async def test_holdings_read_failure_is_retried_not_empty(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    with patch(f"{M}.get_holding_quantities_strict", side_effect=RuntimeError("x")):
        await env.cog.run_tick(TAIL)
        await env.cog.run_tick(VERIFY)
    assert env.actions() == []
    env.notify.assert_not_awaited()  # 讀取失敗：不推「已不持有」也不推清倉
    assert not env.cog._node_done("VERIFY", THU)

    await env.cog.run_tick(at(THU, 16, 16))
    assert env.statuses() == ["PENDING"]


async def test_leader_lost_mid_pass_does_not_schedule(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    async def lose_leader(*_: Any, **__: Any) -> Any:
        env.cog.bot._is_leader_instance = False
        return SimpleNamespace(vts_ratio=0.9, spy_spot=500.0, gamma_flip=520.0)

    env.inputs.side_effect = lose_leader
    await env.cog.run_tick(TAIL)

    assert env.actions() == []
    env.notify.assert_not_awaited()


# ── 09:55 提醒 ────────────────────────────────────────────────────────
async def test_reminder_sent_once_and_status_advances(env: Env) -> None:
    await env.seed()
    env.hold()

    await env.cog.run_tick(at(FRI, 9, 54))
    env.notify.assert_not_awaited()  # 未到 09:55
    await env.cog.run_tick(REMIND)
    await env.cog.run_tick(at(FRI, 9, 56))

    assert env.statuses() == ["REMINDED"]
    assert len(env.keys()) == 1
    call = env.notify.await_args
    assert call is not None
    assert call.args[1:] == (USER, "push_engine_p0_risk")
    assert call.kwargs["dedup_key"].startswith(f"push_live_minus3x_remind_{USER}_")
    assert "預執行提醒" in call.kwargs["embed"].title
    assert env.active_trades() == 0  # 提醒不計入熔斷


async def test_reminder_not_resent_after_reminded_but_execution_follows(
    env: Env,
) -> None:
    await env.seed()
    env.hold()
    await env.cog.run_tick(REMIND)
    await env.cog.run_tick(EXEC)

    assert env.statuses() == ["EXECUTED"]
    assert [k.split("_")[3] for k in env.keys()] == ["remind", "exec"]


# ── 10:00 執行 ───────────────────────────────────────────────────────
async def test_execution_card_marks_executed_without_consuming_circuit_breaker(
    env: Env,
) -> None:
    await env.seed()
    env.hold(quantity=123.0)

    await env.cog.run_tick(EXEC)
    await env.cog.run_tick(at(FRI, 10, 1))

    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1
    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith(f"push_live_minus3x_exec_{USER}_")
    assert "123" in call.kwargs["embed"].description
    assert env.active_trades() == 0  # 熔斷額度只計新倉：−3x 清倉不占
    dry = push_state.get_daily_state(USER, "DRY_RUN", FRI.isoformat())
    assert dry.active_trades_today == 0


async def test_execution_without_reminder_still_sends(env: Env) -> None:
    await env.seed()
    env.hold()

    await env.cog.run_tick(at(FRI, 10, 7))  # 漏掉 09:55：寬限內直接補執行卡

    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1


@pytest.mark.parametrize(
    "quantity", [0.0, -5.0, ...], ids=["zero", "short-position", "no-row"]
)
async def test_execution_cancelled_when_known_not_held(env: Env, quantity: Any) -> None:
    await env.seed()
    if quantity is not ...:
        env.hold(quantity=quantity)
    else:
        env.hold(symbol="NVDA", quantity=5.0)  # 使用者存在，但沒有 SQQQ 列

    await env.cog.run_tick(EXEC)
    await env.cog.run_tick(EXEC)  # 同一輪不重複計數
    assert env.statuses() == ["PENDING"]
    await env.cog.run_tick(at(FRI, 10, 1))

    assert env.statuses() == ["CANCELLED"]
    env.notify.assert_not_awaited()
    assert env.active_trades() == 0


async def test_execution_unknown_quantity_retries_within_grace(env: Env) -> None:
    await env.seed()
    env.hold(quantity="abc")

    await env.cog.run_tick(EXEC)
    await env.cog.run_tick(at(FRI, 10, 5))

    assert env.statuses() == ["PENDING"]  # 未知不等於未持有：不取消、不執行
    env.notify.assert_not_awaited()
    assert env.active_trades() == 0

    env.db.execute("DELETE FROM assets")
    env.db.commit()
    env.hold(quantity=40.0)
    await env.cog.run_tick(at(FRI, 10, 6))
    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1


async def test_execution_holdings_read_failure_retries(env: Env) -> None:
    await env.seed()
    env.hold()
    with patch(f"{M}.get_holding_quantities_strict", side_effect=RuntimeError("x")):
        await env.cog.run_tick(EXEC)

    assert env.statuses() == ["PENDING"]
    env.notify.assert_not_awaited()


async def test_action_read_failure_does_nothing(env: Env) -> None:
    await env.seed()
    env.hold()
    with patch(f"{M}.get_actions_for_date", side_effect=RuntimeError("x")):
        await env.cog.run_tick(EXEC)

    assert env.statuses() == ["PENDING"]
    env.notify.assert_not_awaited()


async def test_other_action_kinds_and_modes_untouched(env: Env) -> None:
    env.hold()
    await push_state.schedule_action(
        USER,
        "LIVE",
        "NVDA 2027-01-15 C150",
        "CC_CLOSE",
        "x",
        "2026-12-03",
        "2026-12-04",
    )
    await push_state.schedule_action(
        USER, "DRY_RUN", "SQQQ", "MINUS3X_LIQUIDATE", "x", "2026-12-03", "2026-12-04"
    )

    await env.cog.run_tick(EXEC)
    await env.cog.run_tick(at(FRI, 11, 0))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]  # CC_CLOSE 仍待其排程 Cog 處理
    dry = push_state.get_actions_for_date("DRY_RUN", "2026-12-04", ALL_STATUSES)
    assert [a.status for a in dry] == ["PENDING"]


# ── 頻道關閉、notify 回 False、leader ─────────────────────────────────
@pytest.mark.parametrize("when", [REMIND, EXEC], ids=["reminder", "execution"])
async def test_channel_off_cancels_without_push(env: Env, when: datetime) -> None:
    await env.seed()
    env.hold()
    env.channel.return_value = False

    await env.cog.run_tick(when)

    assert env.statuses() == ["CANCELLED"]
    env.notify.assert_not_awaited()
    assert env.active_trades() == 0
    env.channel.assert_awaited_with(USER, "push_engine_p0_risk")


async def test_notify_false_still_advances_status(env: Env) -> None:
    await env.seed()
    env.hold()
    env.notify.side_effect = None
    env.notify.return_value = False  # 去重旗標已存在（例如重啟前已送過）

    await env.cog.run_tick(EXEC)

    assert env.statuses() == ["EXECUTED"]
    assert env.active_trades() == 0  # 熔斷額度只計新倉：−3x 清倉不占


async def test_leader_lost_during_send_leaves_status(env: Env) -> None:
    await env.seed()
    env.hold()

    async def lose(*_: Any, **__: Any) -> bool:
        env.cog.bot._is_leader_instance = False
        return True

    env.notify.side_effect = lose
    await env.cog.run_tick(EXEC)

    assert env.statuses() == ["PENDING"]
    assert env.active_trades() == 0


# ── 逾期 ──────────────────────────────────────────────────────────────
async def test_overdue_after_grace_pushes_once_then_executed(env: Env) -> None:
    await env.seed()
    env.hold(quantity=55.0)

    await env.cog.run_tick(at(FRI, 10, 19))  # 寬限內：仍是執行卡，不是逾期
    assert env.keys()[0].startswith(f"push_live_minus3x_exec_{USER}_")

    env.db.execute("UPDATE push_engine_scheduled_actions SET status='PENDING'")
    env.db.commit()
    env.notify.reset_mock()
    env.sent.clear()
    await env.cog.run_tick(at(FRI, 10, 20))
    await env.cog.run_tick(at(FRI, 10, 21))

    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1
    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith(f"push_live_minus3x_overdue_{USER}_")
    assert "逾期" in call.kwargs["embed"].title
    assert "55" in call.kwargs["embed"].description


async def test_overdue_does_not_count_as_executed_trade(env: Env) -> None:
    await env.seed()
    env.hold()

    await env.cog.run_tick(at(FRI, 10, 30))

    assert env.statuses() == ["EXECUTED"]
    assert env.active_trades() == 0


async def test_overdue_unknown_holding_still_warns(env: Env) -> None:
    await env.seed()
    env.hold(quantity="abc")

    await env.cog.run_tick(at(FRI, 10, 30))

    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1  # 未知不當成未持有
    assert "請自行確認是否仍持有" in env.last_embed().description


async def test_overdue_known_not_held_cancels_silently(env: Env) -> None:
    await env.seed()
    env.hold(symbol="NVDA", quantity=1.0)

    await env.cog.run_tick(at(FRI, 10, 30))
    assert env.statuses() == ["PENDING"]
    await env.cog.run_tick(at(FRI, 10, 31))

    assert env.statuses() == ["CANCELLED"]
    env.notify.assert_not_awaited()


@pytest.mark.parametrize("when", [EXEC, at(FRI, 10, 30)], ids=["exec", "overdue"])
async def test_single_absent_read_then_reappears_sends(
    env: Env, when: datetime
) -> None:
    await env.seed()
    await env.cog.run_tick(when)
    env.hold()
    await env.cog.run_tick(when + timedelta(minutes=1))

    assert env.statuses() == ["EXECUTED"]
    assert len(env.keys()) == 1


async def test_overdue_from_earlier_day(env: Env) -> None:
    await env.seed(execute=THU, created=WED)
    env.hold()

    await env.cog.run_tick(at(FRI, 8, 0))  # 09:55 ET 之前不推逾期卡
    await env.cog.run_tick(at(FRI, 9, 54))
    assert env.statuses(THU) == ["PENDING"]
    env.notify.assert_not_awaited()

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.statuses(THU) == ["EXECUTED"]
    assert env.keys()[0].startswith(f"push_live_minus3x_overdue_{USER}_")


async def test_future_action_not_touched_today(env: Env) -> None:
    await env.seed(execute=FRI)
    env.hold()

    await env.cog.run_tick(at(THU, 10, 0))
    await env.cog.run_tick(at(THU, 10, 30))

    assert env.statuses() == ["PENDING"]
    env.notify.assert_not_awaited()


async def test_card_refused_falls_back_to_gap_card_without_schedule(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    with patch(f"{M}.build_p0_card", side_effect=mod.CardRefused("x")):
        await env.cog.run_tick(TAIL)
        assert env.actions() == []
        await env.cog.run_tick(VERIFY)

    assert env.actions() == []
    assert env.keys() == [f"push_live_minus3x_gap_{USER}_SQQQ_20261203"]


def test_module_has_no_direct_dm_path() -> None:
    import inspect

    source = inspect.getsource(mod)
    assert "queue_dm" not in source


# ── 殘留（超過回看窗）的未結案列必須走到終態，且不得壓制避險 ─────────────
async def test_stale_open_row_is_closed_without_push_and_never_suppresses(
    env: Env,
) -> None:
    stale = date(2026, 11, 20)  # 距 12/04 超過 7 個日曆日
    await env.seed(execute=stale, created=date(2026, 11, 19))
    env.hold()

    assert push_state.has_open_action(USER, "LIVE", "MINUS3X_LIQUIDATE") is True
    # 呼叫端（體制避險）以前一交易日為下限：殘留列不得壓制
    assert (
        push_state.has_open_action(USER, "LIVE", "MINUS3X_LIQUIDATE", THU.isoformat())
        is False
    )

    await env.cog.run_tick(at(FRI, 3, 0))  # 收尾不推播，任何時段皆可

    assert env.statuses(stale) == ["CANCELLED"]
    env.notify.assert_not_awaited()
    assert push_state.has_open_action(USER, "LIVE", "MINUS3X_LIQUIDATE") is False


async def test_stale_boundary_row_inside_lookback_still_gets_overdue_card(
    env: Env,
) -> None:
    inside = date(2026, 11, 27)  # 距 12/04 恰 7 個日曆日：仍在回看窗內
    await env.seed(execute=inside, created=date(2026, 11, 25))
    env.hold()

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.statuses(inside) == ["EXECUTED"]
    assert env.keys()[0].startswith(f"push_live_minus3x_overdue_{USER}_")


async def test_stale_rows_of_all_users_are_closed(env: Env) -> None:
    for user in (USER, OTHER):
        await env.seed(execute=date(2026, 10, 1), created=date(2026, 9, 30), user=user)

    await env.cog.run_tick(at(FRI, 10, 30))

    assert env.statuses(date(2026, 10, 1)) == ["CANCELLED", "CANCELLED"]
    env.notify.assert_not_awaited()


async def test_stale_close_requires_leader(env: Env) -> None:
    await env.seed(execute=date(2026, 10, 1), created=date(2026, 9, 30))

    original = env.cog._close_stale

    async def lose_leader_then_close(action: Any) -> None:
        env.cog.bot._is_leader_instance = False
        await original(action)

    env.cog._close_stale = lose_leader_then_close  # type: ignore[method-assign]
    await env.cog.run_tick(at(FRI, 10, 30))

    assert env.statuses(date(2026, 10, 1)) == ["PENDING"]


# ── 漏跑補送：跨午夜、週末、啟用首日 ───────────────────────────────────
def _gap_key(user: int, day: date) -> str:
    return f"push_live_minus3x_gap_{user}_SQQQ_{day:%Y%m%d}"


async def test_outage_spanning_midnight_sends_gap_for_previous_day(env: Env) -> None:
    env.hold()
    env.set_state(since=WED)  # 先前已在運作；THU 尾盤到午夜停機，沒有任何評估 tick

    await env.cog.run_tick(at(FRI, 9, 54))  # 09:55 ET 之前不補送
    assert env.keys() == []
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 9, 56))  # 同日不重複

    assert env.keys() == [_gap_key(USER, THU)]
    text = env.last_embed().description
    assert "前一交易日（2026-12-03）" in text and "皆未完成" in text
    assert env.actions() == []  # 補送缺失卡，不補排清倉
    state = env.state()
    assert state["since"] == "2026-12-02"  # 首次啟用日不被覆寫
    assert state["days"]["2026-12-03"]["complete"] is True


async def test_weekend_gap_checks_previous_trading_day(env: Env) -> None:
    env.hold()
    env.set_state(since=WED)  # FRI 停機到週一

    await env.cog.run_tick(at(SAT, 12, 0))  # 週六非交易日：不動作
    assert env.keys() == []
    await env.cog.run_tick(at(MON, 10, 0))

    assert env.keys() == [_gap_key(USER, FRI)]


async def test_first_day_after_enable_does_not_look_back(env: Env) -> None:
    env.hold()

    await env.cog.run_tick(at(FRI, 9, 55))  # 沒有任何先前狀態：THU 在啟用之前
    await env.cog.run_tick(at(FRI, 10, 30))

    assert env.keys() == []
    assert env.state()["since"] == "2026-12-04"


async def test_since_marker_set_on_first_tick_then_missed_day_is_flagged(
    env: Env,
) -> None:
    env.hold()
    await env.cog.run_tick(at(THU, 9, 30))  # 啟用首日第一個合格 tick
    assert env.state()["since"] == "2026-12-03"
    # THU 之後停機到 FRI（沒有尾盤／盤後 tick）
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    await restarted.run_tick(at(FRI, 9, 55))

    assert env.keys() == [_gap_key(USER, THU)]


async def test_previous_day_completed_normally_sends_nothing(env: Env) -> None:
    env.hold()
    env.set_state(since=THU)
    await env.cog.run_tick(TAIL)  # THU 尾盤完成（良性、不觸發）
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    await restarted.run_tick(at(FRI, 9, 55))

    assert env.keys() == []


async def test_previous_day_without_minus3x_holdings_is_silent_and_marked(
    env: Env,
) -> None:
    env.hold(symbol="NVDA", quantity=3.0)
    env.set_state(since=WED)

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == []
    assert env.state()["days"]["2026-12-03"]["complete"] is True


async def test_previous_day_skips_handled_and_scheduled_symbols(env: Env) -> None:
    env.hold(user=USER)
    env.hold(user=OTHER)
    env.hold(user=THIRD)
    await env.seed(execute=FRI, created=THU, user=THIRD)  # THU 已排程清倉
    env.set_state(
        since=WED,
        days={"2026-12-03": {"complete": False, "handled": [f"{USER}:SQQQ"]}},
    )

    await env.cog.run_tick(at(FRI, 9, 55))

    gaps = [
        k for k in env.keys() if "_gap_" in k
    ]  # 另有 THIRD 的 09:55 提醒卡，與本規則無關
    assert gaps == [_gap_key(OTHER, THU)]


async def test_previous_day_unknown_quantity_gap_mentions_quantity(env: Env) -> None:
    env.hold(quantity="abc")
    env.set_state(since=WED)

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == [_gap_key(USER, THU)]
    assert "持股數量" in env.last_embed().description


async def test_previous_day_negative_quantity_is_silent(env: Env) -> None:
    env.hold(quantity=-10.0)  # 空頭部位：不是多頭持有
    env.set_state(since=WED)

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == []


def _write_raw_state(env: Env, raw: Any) -> None:
    env.db.execute(
        "INSERT OR REPLACE INTO kv_cache (key, value) VALUES (?, ?)",
        (mod.STATE_KEY, json.dumps(raw)),
    )
    env.db.commit()


@pytest.mark.parametrize("raw", ["garbage", {"since": "x", "days": {}}, {"days": 1}])
async def test_corrupt_state_without_since_is_rebuilt_from_today(
    env: Env, raw: Any
) -> None:
    env.hold()
    _write_raw_state(env, raw)

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == []  # 啟用日不可考：不補送先前日子
    assert env.state() == {"since": "2026-12-04", "days": {}, "disabled": False}


async def test_corrupted_state_rebuilt_keeps_since_and_catches_up(env: Env) -> None:
    env.hold()
    _write_raw_state(env, {"since": WED.isoformat(), "days": "x"})

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == [_gap_key(USER, THU)]
    state = env.state()
    assert mod._State.from_json(state) is not None
    assert state["since"] == "2026-12-02"
    assert state["days"]["2026-12-03"]["complete"] is True


async def test_non_bool_disabled_is_corruption_not_a_disable(env: Env) -> None:
    env.hold()
    _write_raw_state(env, {"since": WED.isoformat(), "days": {}, "disabled": "yes"})

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == [_gap_key(USER, THU)]
    assert env.state()["disabled"] is False


async def test_corrupted_state_keeps_explicit_disable(env: Env) -> None:
    env.hold()
    _write_raw_state(env, {"since": WED.isoformat(), "days": "x", "disabled": True})

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == []
    assert env.state()["since"] == "2026-12-04"


async def test_one_day_outage_without_disable_marker_still_catches_up(
    env: Env,
) -> None:
    env.hold()
    env.set_state(since=WED)  # 舊格式：沒有 disabled 鍵；THU 沒有任何紀錄
    assert "disabled" not in env.state()

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == [_gap_key(USER, THU)]


async def test_legacy_disabled_state_resets_since_on_startup(env: Env) -> None:
    env.hold()
    _write_raw_state(env, {"since": WED.isoformat(), "days": {}, "disabled": True})

    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.keys() == []
    assert env.state()["since"] == "2026-12-04"
    assert env.state()["disabled"] is False


async def test_since_reset_write_failure_sends_nothing_and_retries(env: Env) -> None:
    env.hold()
    _write_raw_state(env, {"since": WED.isoformat(), "days": {}, "disabled": True})
    with patch(f"{M}.save_kv_cache", AsyncMock(return_value=False)):
        await env.cog.run_tick(at(FRI, 9, 55))
    assert env.keys() == []
    assert not env.cog._node_done("SINCE", FRI)

    await env.cog.run_tick(at(FRI, 9, 56))

    assert env.keys() == []
    assert env.state()["since"] == "2026-12-04"


@pytest.mark.parametrize("gap", ["inputs", "quantity"])
async def test_no_gap_card_when_same_day_liquidation_row_exists(
    env: Env, gap: str
) -> None:
    await env.seed(execute=FRI, created=THU)  # 尾盤已排程清倉
    if gap == "inputs":
        env.hold()
        env.set_inputs(vts=math.nan)
    else:
        env.hold(quantity="abc")

    await env.cog.run_tick(VERIFY)

    assert not [k for k in env.keys() if "_gap_" in k]
    assert env.state()["days"]["2026-12-03"]["handled"] == [f"{USER}:SQQQ"]
    assert env.cog._node_done("VERIFY", THU)


async def test_same_day_row_read_failure_sends_no_gap_card(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=math.nan)
    with patch(f"{M}.get_latest_action", side_effect=RuntimeError("x")):
        await env.cog.run_tick(VERIFY)

    env.notify.assert_not_awaited()
    assert not env.cog._node_done("VERIFY", THU)


async def test_pending_row_p0_retried_only_before_execution_day(env: Env) -> None:
    p0_key = f"push_live_minus3x_p0_{USER}_SQQQ_20261203"
    await env.seed(execute=FRI, created=THU)  # 已排程但 P0 卡未送出
    env.hold()

    await env.cog.run_tick(LATE)  # MISSED：執行日未到，以原去重鍵補推

    assert env.keys() == [p0_key]
    assert "VTS 0.90 < 1.00" in env.last_embed().description

    env.sent.clear()  # 模擬長週末後去重鍵已被清理
    env.set_state(since=WED)
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    # 擋下 09:55 提醒，讓該列在執行日當天仍為 PENDING
    with patch(f"{M}.get_actions_for_date", side_effect=RuntimeError("x")):
        await restarted.run_tick(at(FRI, 9, 55))

    assert env.statuses() == ["PENDING"]
    assert env.keys() == []
    assert env.state()["days"]["2026-12-03"]["complete"] is True


async def test_state_read_failure_does_not_mark_window_done(env: Env) -> None:
    env.hold()
    with patch(f"{M}.get_kv_cache_or_raise", side_effect=RuntimeError("kv down")):
        await env.cog.run_tick(TAIL)
    assert not env.cog._node_done("TAIL", THU)

    await env.cog.run_tick(at(THU, 15, 31))

    assert env.cog._node_done("TAIL", THU)
    assert env.state()["days"]["2026-12-03"]["complete"] is True


async def test_state_read_failure_sends_nothing_but_evaluation_continues(
    env: Env,
) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    with patch(f"{M}.get_kv_cache_or_raise", side_effect=RuntimeError("kv down")):
        await env.cog.run_tick(at(FRI, 9, 55))  # 補送檢查：狀態未知，不送
        assert env.keys() == []
        await env.cog.run_tick(TAIL)  # 評估不依賴狀態：照常排程清倉

    assert env.statuses() == ["PENDING"]
    assert env.keys() == [f"push_live_minus3x_p0_{USER}_SQQQ_20261203"]


def test_state_key_is_outside_the_purged_dedup_prefixes() -> None:
    assert not any(
        mod.STATE_KEY.startswith(prefix) for prefix in _KV_CACHE_DEDUP_KEY_PREFIXES
    )
    assert "push_live_" in _KV_CACHE_DEDUP_KEY_PREFIXES  # 去重旗標仍照舊被清理


async def test_state_survives_dedup_purge_across_long_weekend(env: Env) -> None:
    env.hold()
    env.set_state(since=WED)
    await env.cog.run_tick(TAIL)  # 寫入 THU 完成旗標
    # 模擬 FRI→下週二的 4 天：去重旗標與狀態都「老化」超過 3 天
    env.db.execute("UPDATE kv_cache SET updated_at = '2020-01-01 00:00:00'")
    env.db.commit()

    await purge_stale_kv_cache_dedup_keys(3)

    assert env.state() is not None
    assert env.state()["days"]["2026-12-03"]["complete"] is True


# ── 單一使用者失敗不得連累其他使用者 ───────────────────────────────────
async def test_only_unevaluated_user_gets_incomplete_card(env: Env) -> None:
    env.hold(user=USER, acquired="2026-12-01")  # 讀取會失敗的使用者
    env.hold(user=OTHER, acquired="2026-11-01")  # 持有 ≥ 10 日：觸發清倉
    env.hold(user=THIRD, acquired="2026-12-01")  # 乾淨評估、未觸發
    real = mod._read_minus3x_holdings
    failing = {"on": True}

    def flaky(user_id: int) -> Any:
        if user_id == USER and failing["on"]:
            raise RuntimeError("db boom")
        return real(user_id)

    with patch(f"{M}._read_minus3x_holdings", side_effect=flaky):
        await env.cog.run_tick(TAIL)
        await env.cog.run_tick(VERIFY)  # USER 一路失敗，整輪不算完成
        assert not env.cog._node_done("VERIFY", THU)
        failing["on"] = False
        await env.cog.run_tick(at(THU, 16, 30))  # 視窗已過：漏跑檢查

    assert [a.user_id for a in env.actions()] == [OTHER]
    assert f"push_live_minus3x_p0_{OTHER}_SQQQ_20261203" in env.keys()
    assert [k for k in env.keys() if "_gap_" in k] == [_gap_key(USER, THU)]
    assert len(env.keys()) == 2  # THIRD 乾淨評估、OTHER 已收 P0：都沒有「評估未完成」卡
    gap_calls = [
        c for c in env.notify.await_args_list if "_gap_" in c.kwargs["dedup_key"]
    ]
    assert all(c.args[1] == USER for c in gap_calls)
    state = env.state()
    assert f"{THIRD}:SQQQ" in state["days"]["2026-12-03"]["handled"]
    assert f"{OTHER}:SQQQ" in state["days"]["2026-12-03"]["handled"]
    assert (
        f"{USER}:SQQQ" in state["days"]["2026-12-03"]["handled"]
    )  # 缺失卡亦為明確結果


async def test_triggered_user_never_gets_incomplete_card_after_restart(
    env: Env,
) -> None:
    env.hold(user=OTHER, acquired="2026-11-01")
    env.set_inputs(vts=1.2)
    await env.cog.run_tick(TAIL)  # 觸發並推 P0
    # 重啟且完成旗標遺失：模擬 TAIL 在寫入完成旗標前中斷
    env.db.execute("DELETE FROM kv_cache WHERE key = ?", (mod.STATE_KEY,))
    env.db.commit()
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    await restarted.run_tick(LATE)

    assert env.keys() == [
        f"push_live_minus3x_p0_{OTHER}_SQQQ_20261203"
    ]  # 靠排程列判斷已處理


# ── P0 卡推播失敗要重試 ───────────────────────────────────────────────
async def test_p0_push_retried_when_notify_failed_after_scheduling(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    real = env.notify.side_effect
    calls = {"n": 0}

    async def flaky(*args: Any, **kwargs: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("queue_dm failed")
        return bool(await real(*args, **kwargs))

    env.notify.side_effect = flaky
    await env.cog.run_tick(TAIL)  # 排程已寫入，但推播丟例外
    assert env.statuses() == ["PENDING"]
    assert env.keys() == []
    assert not env.cog._node_done("TAIL", THU)

    await env.cog.run_tick(at(THU, 15, 31))  # 同視窗下一輪：列已存在，仍補推

    assert env.keys() == [f"push_live_minus3x_p0_{USER}_SQQQ_20261203"]
    await env.cog.run_tick(at(THU, 15, 32))
    assert len(env.keys()) == 1  # 之後不再重複


async def test_existing_row_from_other_day_or_status_is_not_repushed(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)
    await env.seed(execute=FRI, created=WED, reason="舊決策")  # 先前日期建立的同鍵列

    await env.cog.run_tick(TAIL)

    assert env.keys() == []  # 非同日排入：視為已處理，不補推


# ── 空頭部位、半日市、CC 排程互不干擾 ──────────────────────────────────
@pytest.mark.parametrize("when", [TAIL, VERIFY, LATE], ids=["tail", "verify", "late"])
async def test_negative_quantity_is_silent_not_unknown(
    env: Env, when: datetime
) -> None:
    env.hold(quantity=-25.0)
    env.set_inputs(vts=0.9)  # 即使規則會觸發，空頭部位也不是多頭持有

    await env.cog.run_tick(when)

    assert env.actions() == []
    env.notify.assert_not_awaited()  # 不是缺失卡、也不是清倉卡


async def test_early_close_uses_half_day_windows(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(at(HALF_DAY, 12, 29))  # 尾盤視窗之前
    assert env.actions(date(2026, 11, 30)) == []
    await env.cog.run_tick(at(HALF_DAY, 12, 30))  # 13:00 收盤 → 尾盤 12:30

    [action] = env.actions(date(2026, 11, 30))  # 次一交易日為週一
    assert action.created_trade_date == "2026-11-27"
    assert env.keys() == [f"push_live_minus3x_p0_{USER}_SQQQ_20261127"]


async def test_early_close_post_close_window_is_1315(env: Env) -> None:
    env.hold()
    env.set_inputs(vts=0.9)

    await env.cog.run_tick(at(HALF_DAY, 13, 14))
    assert env.actions(date(2026, 11, 30)) == []
    await env.cog.run_tick(at(HALF_DAY, 13, 15))

    assert [a.status for a in env.actions(date(2026, 11, 30))] == ["PENDING"]


async def test_early_close_missed_check_waits_for_1330(env: Env) -> None:
    env.hold()

    await env.cog.run_tick(
        at(HALF_DAY, 13, 29)
    )  # 盤後視窗內：走正常評估（良性，不送卡）
    assert env.keys() == []
    restarted = Minus3xLiveSchedulerCog(env.cog.bot)
    env.db.execute("DELETE FROM kv_cache WHERE key = ?", (mod.STATE_KEY,))
    env.db.commit()
    await restarted.run_tick(at(HALF_DAY, 13, 30))  # 視窗已過、當日無完成紀錄

    assert env.keys() == [_gap_key(USER, HALF_DAY)]


async def test_cc_close_scheduler_ignores_minus3x_rows(env: Env) -> None:
    from cogs.trading.cc_close_scheduler import CcCloseSchedulerCog

    await env.seed()
    env.hold()
    cc_notify = AsyncMock(return_value=True)
    with patch("cogs.trading.cc_close_scheduler.notify", cc_notify):
        cc_cog = CcCloseSchedulerCog(env.cog.bot)
        for when in (REMIND, EXEC, at(FRI, 10, 16)):  # 含 10:15 之後的 EXPIRED 取消階段
            await cc_cog.run_tick(when)

    cc_notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]


async def test_json_decode_error_rebuilds_state(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.db.execute(
        "INSERT OR REPLACE INTO kv_cache (key, value) VALUES (?, ?)",
        (mod.STATE_KEY, "{broken"),
    )
    env.db.commit()

    state = await env.cog._load_state(FRI)

    assert state is not None
    assert (state.since, state.days, state.dirty) == (FRI, {}, True)
    assert "JSON 無法解析" in caplog.text


def test_rebuilt_state_keeps_valid_days_and_drops_malformed() -> None:
    state = mod._State.rebuilt(
        {
            "since": WED.isoformat(),
            "days": {
                WED.isoformat(): {"complete": True, "handled": ["7:SQQQ"]},
                THU.isoformat(): {"complete": "yes", "handled": []},
                FRI.isoformat(): {"complete": True, "handled": [1]},
                "bad": "corrupt",
            },
        },
        FRI,
    )

    assert state.days == {
        WED.isoformat(): {"complete": True, "handled": ["7:SQQQ"]},
    }
    assert state.is_complete(WED) and state.is_handled(WED, 7, "SQQQ")


@pytest.mark.parametrize("bad", ["bad", "20261202", "2026-W49-3", "2026-12-2", ""])
def test_rebuilt_state_drops_non_iso_day_keys(bad: str) -> None:
    entry = {"complete": True, "handled": []}
    state = mod._State.rebuilt({"days": {WED.isoformat(): entry, bad: entry}}, FRI)
    assert list(state.days) == [WED.isoformat()]


@pytest.mark.parametrize("bad", ["bad", "20261202", "2026-W49-3", "2026-12-2", ""])
def test_from_json_rejects_non_iso_day_key(bad: str) -> None:
    entry = {"complete": True, "handled": []}
    good = {"since": None, "days": {WED.isoformat(): entry}, "disabled": False}
    assert mod._State.from_json(good) is not None
    assert mod._State.from_json({**good, "days": {bad: entry}}) is None
