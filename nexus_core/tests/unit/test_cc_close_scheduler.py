"""CC 平倉排程 Cog 單元測試（真實 DB；部位以原始 metadata 建列）。"""

import json
import logging
from collections.abc import Generator
from dataclasses import dataclass
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from cogs.trading.cc_close_scheduler import CcCloseSchedulerCog
from database import push_engine_state as push_state
from services.calendar_service import calendar_service

ET = ZoneInfo("America/New_York")
M = "cogs.trading.cc_close_scheduler"
USER = 7
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
EXPIRY = "2027-01-15"
ALL_STATUSES = ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")


def at(day: date, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


@dataclass
class Env:
    cog: CcCloseSchedulerCog
    db: Any
    quote: AsyncMock
    notify: AsyncMock
    earnings: AsyncMock

    def add(self, **overrides: Any) -> None:
        """寫入一筆 TRADE 部位；值為 `...` 的鍵整個不存在於 metadata。"""
        meta: dict[str, Any] = {
            "opt_type": "call",
            "strike": 150.0,
            "expiry": EXPIRY,
            "entry_price": 2.0,
            "quantity": -1,
        }
        meta.update(overrides)
        meta = {k: v for k, v in meta.items() if v is not ...}
        self.db.execute(
            "INSERT INTO assets (user_id, symbol, context_type, metadata) "
            "VALUES (?, 'NVDA', 'TRADE', ?)",
            (USER, json.dumps(meta)),
        )
        self.db.commit()

    def set_mid(self, mid: float, source: str = "MID") -> None:
        self.quote.return_value = {"mid": mid, "source": source}

    def actions(self, day: date = FRI) -> list[push_state.ScheduledAction]:
        return push_state.get_actions_for_date("LIVE", day.isoformat(), ALL_STATUSES)

    def statuses(self, day: date = FRI) -> list[str]:
        return [a.status for a in self.actions(day)]


@pytest.fixture
def env(db_conn: Any) -> Generator[Env, None, None]:
    bot = MagicMock()
    bot._is_leader_instance = True
    quote = AsyncMock(return_value={"mid": 1.0, "source": "MID"})
    notify = AsyncMock(return_value=True)
    earnings = AsyncMock(return_value=None)
    with (
        patch("market_analysis.portfolio.get_option_chain_quote", quote),
        patch(f"{M}.notify", notify),
        patch.object(calendar_service, "lookup_next_earnings_date_strict", earnings),
    ):
        yield Env(CcCloseSchedulerCog(bot), db_conn, quote, notify, earnings)


async def test_schedules_at_exactly_50_percent_once(env: Env) -> None:
    env.add()

    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(THU, 16, 16))
    env.cog._scanned_date = None  # 模擬重啟
    await env.cog.run_tick(at(THU, 16, 17))

    [action] = env.actions()
    assert action.action_kind == "CC_CLOSE"
    assert action.execute_trade_date == "2026-12-04"
    assert action.symbol == "NVDA 2027-01-15 C150"
    payload = json.loads(action.reason or "")
    assert payload["profit_pct"] == 50.0
    assert payload["contracts"] == 1


async def test_49_9_percent_is_not_scheduled(env: Env) -> None:
    env.add(entry_price=1.0)
    env.set_mid(0.501)

    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []
    assert env.cog._scanned_date == THU


async def test_not_before_post_close_time_or_non_leader(env: Env) -> None:
    env.add()

    await env.cog.run_tick(at(THU, 16, 14))
    env.cog.bot._is_leader_instance = False
    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []


async def test_reminder_then_execution_once(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 9, 56))

    assert env.notify.await_count == 1
    call = env.notify.await_args
    assert call is not None
    assert call.args[1:] == (USER, "trim_covered_call")
    assert call.kwargs["dedup_key"].startswith("cc_close_remind_")
    text = call.kwargs["embed"].description
    assert "22:55 UTC+8（冬令）" in text
    assert "23:00–23:05 UTC+8（冬令）" in text
    assert env.statuses() == ["REMINDED"]

    await env.cog.run_tick(at(FRI, 10, 0))
    await env.cog.run_tick(at(FRI, 10, 1))

    assert env.notify.await_count == 2
    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith("cc_close_exec_")
    assert env.statuses() == ["EXECUTED"]


async def test_summer_labels(env: Env) -> None:
    env.add(expiry="2026-08-21")
    await env.cog.run_tick(at(date(2026, 7, 8), 16, 15))

    await env.cog.run_tick(at(date(2026, 7, 9), 9, 55))

    call = env.notify.await_args
    assert call is not None
    text = call.kwargs["embed"].description
    assert "21:55 UTC+8（夏令）" in text
    assert "22:00–22:05 UTC+8（夏令）" in text


async def test_closed_position_is_cancelled(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.db.execute("DELETE FROM assets")
    env.db.commit()

    await env.cog.run_tick(at(FRI, 10, 0))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_missing_quantity_at_send_is_not_held(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.db.execute("DELETE FROM assets")
    env.add(quantity=...)

    await env.cog.run_tick(at(FRI, 9, 55))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_pending_expires_at_10_05(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    await env.cog.run_tick(at(FRI, 10, 5))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_positions_read_failure_changes_nothing(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    with patch(f"{M}.get_trade_positions_strict", side_effect=RuntimeError("x")):
        await env.cog.run_tick(at(FRI, 9, 55))
        assert await env.cog._post_close_scan(FRI) is False

    env.notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]


async def test_notify_failure_keeps_status_for_retry(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.notify.side_effect = [RuntimeError("x"), True]

    await env.cog.run_tick(at(FRI, 9, 55))
    assert env.statuses() == ["PENDING"]

    await env.cog.run_tick(at(FRI, 9, 56))
    assert env.statuses() == ["REMINDED"]


async def test_missing_quantity_key_is_skipped_with_warning(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.add(quantity=...)

    with caplog.at_level(logging.WARNING, logger=M):
        await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []
    assert "口數缺失或無效" in caplog.text


@pytest.mark.parametrize("quantity", [1, 0, True, "-1"])
async def test_non_short_or_invalid_quantity_is_skipped(
    env: Env, quantity: Any
) -> None:
    env.add(quantity=quantity)

    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []


async def test_ask_half_is_not_scheduled_and_scan_retries(env: Env) -> None:
    env.add()
    env.set_mid(1.0, "ASK_HALF")

    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []
    assert env.cog._scanned_date is None

    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 16))

    assert len(env.actions()) == 1
    assert env.cog._scanned_date == THU


async def test_all_quotes_missing_keeps_prescan_and_warns_at_deadline(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 15, 50))
    assert len(env.actions()) == 1
    env.add(strike=160.0)
    env.set_mid(0.0, "MISSING")

    await env.cog.run_tick(at(THU, 15, 51))  # 預掃只做一次
    assert env.quote.await_count == 1
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(THU, 19, 59))
    assert env.cog._scanned_date is None
    with caplog.at_level(logging.WARNING, logger=M):
        await env.cog.run_tick(at(THU, 20, 0))

    assert "20:00 ET 仍缺報價" in caplog.text
    assert "C160" in caplog.text
    assert [a.symbol for a in env.actions()] == ["NVDA 2027-01-15 C150"]


async def test_half_day_prescan_at_12_50(env: Env) -> None:
    env.add()
    half_day = date(2026, 11, 27)

    await env.cog.run_tick(at(half_day, 12, 49))
    env.quote.assert_not_awaited()
    await env.cog.run_tick(at(half_day, 12, 50))

    assert len(env.actions(date(2026, 11, 30))) == 1


async def test_dte_trigger_needs_no_quote(env: Env) -> None:
    env.add(expiry="2026-12-24")  # 距 12/03 恰 21 天
    env.set_mid(0.0, "MISSING")

    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))

    call = env.notify.await_args
    assert call is not None
    embed = call.kwargs["embed"]
    assert "DTE 21 ≤ 21" in embed.title
    assert "前一交易日收盤獲利：缺值" in embed.description


async def test_dte_22_alone_does_not_trigger(env: Env) -> None:
    env.add(expiry="2026-12-25")
    env.set_mid(1.9)

    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []


async def test_earnings_trigger(env: Env) -> None:
    env.add()
    env.set_mid(1.9)
    env.earnings.return_value = FRI
    event = SimpleNamespace(tte_hours=30.0, is_released=False)

    with patch.object(calendar_service, "_build_earnings_event", return_value=event):
        await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    assert "距財報 30.0 小時" in (action.reason or "")


async def test_earnings_failure_only_skips_that_condition(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.add()
    env.earnings.side_effect = RuntimeError("x")

    with caplog.at_level(logging.WARNING, logger=M):
        await env.cog.run_tick(at(THU, 16, 15))

    assert len(env.actions()) == 1
    assert "財報日查詢失敗" in caplog.text


async def test_expiry_before_next_session_is_excluded(env: Env) -> None:
    env.add(expiry="2026-12-02")
    env.add(expiry="2026-12-03", strike=160.0)

    await env.cog.run_tick(at(THU, 16, 15))

    assert env.actions() == []
    env.quote.assert_not_awaited()


async def test_lots_of_same_contract_are_summed_and_capped_by_held(env: Env) -> None:
    env.add(quantity=-1)
    env.add(quantity=-2)
    await env.cog.run_tick(at(THU, 16, 15))

    await env.cog.run_tick(at(FRI, 9, 55))
    call = env.notify.await_args
    assert call is not None
    assert "× 3 口" in call.kwargs["embed"].description

    env.db.execute("DELETE FROM assets")
    env.add(quantity=-1)
    await env.cog.run_tick(at(FRI, 10, 0))
    call = env.notify.await_args
    assert call is not None
    assert "× 1 口" in call.kwargs["embed"].description
