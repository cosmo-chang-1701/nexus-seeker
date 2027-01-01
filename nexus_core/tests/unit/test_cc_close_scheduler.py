"""CC 平倉排程 Cog 單元測試（真實 DB；部位以原始 metadata 建列）。"""

import json
import logging
from collections.abc import Generator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from cogs.trading.cc_close_scheduler import CcCloseSchedulerCog
from database import push_engine_state as push_state
from database.intraday_scanners import set_user_intraday_scanner_setting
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
    spot: AsyncMock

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
    spot = AsyncMock(return_value={"c": 100.0})
    with (
        patch("services.market_data_service.get_quote", spot),
        patch("market_analysis.portfolio.get_option_chain_quote", quote),
        patch(f"{M}.notify", notify),
        patch.object(calendar_service, "lookup_next_earnings_date_strict", earnings),
    ):
        yield Env(CcCloseSchedulerCog(bot), db_conn, quote, notify, earnings, spot)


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
    assert "23:00–23:15 UTC+8（冬令）" in text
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
    assert "22:00–22:15 UTC+8（夏令）" in text


async def test_closed_position_is_cancelled(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.db.execute("DELETE FROM assets")
    env.db.commit()

    await env.cog.run_tick(at(FRI, 10, 0))
    await env.cog.run_tick(at(FRI, 10, 0))  # 同一輪不重複計數
    assert env.statuses() == ["PENDING"]
    await env.cog.run_tick(at(FRI, 10, 1))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


@pytest.mark.parametrize("minute", [55, 0], ids=["reminder", "execution"])
async def test_single_absent_read_then_reappears_sends(env: Env, minute: int) -> None:
    hour = 9 if minute == 55 else 10
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.db.execute("DELETE FROM assets")
    env.db.commit()
    await env.cog.run_tick(at(FRI, hour, minute))
    env.add()
    await env.cog.run_tick(at(FRI, hour, minute + 1))

    assert env.notify.await_count == 1
    assert env.statuses() == ["REMINDED" if minute == 55 else "EXECUTED"]


async def test_missing_quantity_at_send_is_not_held(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.db.execute("DELETE FROM assets")
    env.add(quantity=...)

    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 9, 56))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_pending_expires_at_10_15_ten_fifteen(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    await env.cog.run_tick(at(FRI, 10, 15))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_execution_at_10_10_ten_fifteen_window(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))  # PENDING

    await env.cog.run_tick(at(FRI, 10, 10))

    assert env.notify.await_count == 1
    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith("cc_close_exec_")
    assert env.statuses() == ["EXECUTED"]


async def test_reminded_execution_at_10_10_ten_fifteen_window(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    assert env.statuses() == ["REMINDED"]

    await env.cog.run_tick(at(FRI, 10, 10))

    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith("cc_close_exec_")
    assert env.statuses() == ["EXECUTED"]


async def test_summer_execution_at_10_10_ten_fifteen_window(env: Env) -> None:
    env.add(expiry="2026-08-21")
    await env.cog.run_tick(at(date(2026, 7, 8), 16, 15))

    await env.cog.run_tick(at(date(2026, 7, 9), 10, 10))

    call = env.notify.await_args
    assert call is not None
    assert call.kwargs["dedup_key"].startswith("cc_close_exec_")
    assert env.statuses(date(2026, 7, 9)) == ["EXECUTED"]


async def test_summer_pending_expires_at_10_15_ten_fifteen(env: Env) -> None:
    env.add(expiry="2026-08-21")
    await env.cog.run_tick(at(date(2026, 7, 8), 16, 15))

    await env.cog.run_tick(at(date(2026, 7, 9), 10, 15))

    env.notify.assert_not_awaited()
    assert env.statuses(date(2026, 7, 9)) == ["CANCELLED"]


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
    env.add(expiry="2026-12-17")  # 距 12/03 恰 14 天
    env.set_mid(0.0, "MISSING")

    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))

    call = env.notify.await_args
    assert call is not None
    embed = call.kwargs["embed"]
    assert "DTE 14 ≤ 14" in embed.title
    assert "前一交易日收盤獲利：缺值" in embed.description


async def test_dte_15_alone_does_not_trigger(env: Env) -> None:
    env.add(expiry="2026-12-18")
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


# ── 單一不重複訊號（D6）、頻道關閉與 leader（D8 相關）──────────────────
MON = date(2026, 12, 7)
TUE = date(2026, 12, 8)


def payload_of(action: push_state.ScheduledAction) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(action.reason or "")
    return parsed


async def test_payload_stores_reason_kinds(env: Env) -> None:
    env.add(expiry="2026-12-17")  # DTE 14

    await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    assert payload_of(action)["reason_kinds"] == ["PROFIT", "DTE"]


async def test_same_kinds_next_day_not_rescheduled(env: Env) -> None:
    """DTE 13 → DTE 12：原因字串數字不同，但觸發種類相同，不重排。"""
    env.add(expiry="2026-12-16", entry_price=1.0)  # 12/03 DTE 13
    env.set_mid(1.0)  # 無獲利，只有 DTE
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))
    assert env.statuses() == ["EXECUTED"]

    await env.cog.run_tick(at(FRI, 16, 15))  # DTE 12

    assert env.actions(MON) == []


async def test_new_kind_reschedules(env: Env) -> None:
    env.add(expiry="2026-12-16", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))

    env.set_mid(0.4)  # 新增獲利條件
    await env.cog.run_tick(at(FRI, 16, 15))

    [action] = env.actions(MON)
    assert payload_of(action)["reason_kinds"] == ["PROFIT", "DTE"]


async def test_five_trading_days_later_reschedules(env: Env) -> None:
    env.add(expiry="2026-12-16", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))  # 執行日 12/04
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))

    for day in (FRI, MON, TUE, date(2026, 12, 9)):
        await env.cog.run_tick(at(day, 16, 15))  # 執行日 12/07–12/10：未滿 5 日
        assert env.actions(env_next(day)) == []
    assert env.actions(date(2026, 12, 10)) == []
    await env.cog.run_tick(at(date(2026, 12, 10), 16, 15))  # 執行日 12/11：滿 5 日

    assert len(env.actions(date(2026, 12, 11))) == 1


async def test_expiry_within_window_always_reschedules(env: Env) -> None:
    env.add(expiry="2026-12-10", entry_price=1.0)  # 12/03 DTE 7
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))

    await env.cog.run_tick(at(FRI, 16, 15))  # 12/04 執行日 DTE 3：無新種類
    assert env.actions(MON) == []
    await env.cog.run_tick(at(MON, 16, 15))  # 12/07 執行日 12/08 DTE 2 → EXPIRY

    [action] = env.actions(TUE)
    assert "EXPIRY" in payload_of(action)["reason_kinds"]


async def test_cancelled_previous_reschedules(env: Env) -> None:
    env.add(expiry="2026-12-16", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))
    [action] = env.actions()
    await push_state.update_action_status(action.id, "CANCELLED")

    await env.cog.run_tick(at(FRI, 16, 15))

    assert len(env.actions(MON)) == 1


async def test_previous_without_kinds_allows_once(env: Env) -> None:
    env.add(expiry="2026-12-16", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))
    [action] = env.actions()
    legacy = payload_of(action)
    del legacy["reason_kinds"]
    env.db.execute(
        "UPDATE push_engine_scheduled_actions SET reason = ? WHERE id = ?",
        (json.dumps(legacy, ensure_ascii=False), action.id),
    )
    env.db.commit()

    await env.cog.run_tick(at(FRI, 16, 15))
    [second] = env.actions(MON)
    await push_state.update_action_status(second.id, "EXECUTED")
    await env.cog.run_tick(at(MON, 16, 15))  # 新紀錄已含種類 → 不再放行
    assert env.actions(TUE) == []


async def test_previous_read_failure_skips_whole_scan(env: Env) -> None:
    env.add()

    with patch(f"{M}.get_latest_action", side_effect=RuntimeError("x")):
        assert await env.cog._scan(THU) is None
    assert env.actions() == []

    assert await env.cog._scan(THU) == []
    assert len(env.actions()) == 1


async def test_channel_off_cancels_without_notify(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    with patch(f"{M}.is_channel_enabled", AsyncMock(return_value=False)):
        await env.cog.run_tick(at(FRI, 9, 55))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["CANCELLED"]


async def test_notify_false_with_channel_on_still_advances(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    env.notify.return_value = False  # 去重鍵已存在（重啟前已送過）

    await env.cog.run_tick(at(FRI, 9, 55))
    assert env.statuses() == ["REMINDED"]
    await env.cog.run_tick(at(FRI, 10, 0))
    assert env.statuses() == ["EXECUTED"]


async def test_lost_leadership_before_status_update_keeps_status(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    async def lose_leader(*_: Any, **__: Any) -> bool:
        env.cog.bot._is_leader_instance = False
        return False

    env.notify.side_effect = lose_leader
    await env.cog.run_tick(at(FRI, 9, 55))

    assert env.statuses() == ["PENDING"]


async def test_not_leader_at_send_does_not_notify_or_update(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    [action] = env.actions()
    env.cog.bot._is_leader_instance = False

    await env.cog._send_one(
        FRI, "REMINDER", action, [{"user_id": USER, "opt_type": "call"}]
    )

    env.notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]


def env_next(day: date) -> date:
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


async def test_expiry_card_on_execution_day_despite_recent_card(env: Env) -> None:
    """週一到期：週四卡已送達，週五盤後掃描仍須排週一卡且帶 EXPIRY。"""
    env.add(expiry="2026-12-07", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))
    assert env.statuses() == ["EXECUTED"]

    await env.cog.run_tick(at(FRI, 16, 15))  # 掃描日 DTE 3，執行日 DTE 0

    [action] = env.actions(MON)
    assert "EXPIRY" in payload_of(action)["reason_kinds"]


async def test_consecutive_expiry_days_each_reschedule(env: Env) -> None:
    """週三到期：執行日 DTE 2（週一，跨週末）、1、0 的卡都要排，不受重推窗限制。"""
    env.add(expiry="2026-12-09", entry_price=1.0)
    env.set_mid(1.0)
    wed = date(2026, 12, 9)

    for scan_day, exec_day in ((FRI, MON), (MON, TUE), (TUE, wed)):
        await env.cog.run_tick(at(scan_day, 16, 15))
        [action] = env.actions(exec_day)
        assert "EXPIRY" in payload_of(action)["reason_kinds"]
        await push_state.update_action_status(action.id, "EXECUTED")


async def test_past_pending_previous_does_not_suppress(env: Env) -> None:
    env.add(expiry="2026-12-16", entry_price=1.0)
    env.set_mid(1.0)
    await env.cog.run_tick(at(THU, 16, 15))  # 12/04 排程，之後停機從未送出
    assert env.statuses() == ["PENDING"]

    await env.cog._scan(FRI)

    assert len(env.actions(MON)) == 1


async def test_lost_leadership_inside_channel_check_keeps_status(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))

    async def flip(*_: Any, **__: Any) -> bool:
        env.cog.bot._is_leader_instance = False
        return False

    with patch(f"{M}.is_channel_enabled", flip):
        await env.cog.run_tick(at(FRI, 9, 55))

    env.notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]


# ── 同日合併與過期排程收尾 ──────────────────────────────────────────
def earnings_in_30h() -> Any:
    event = SimpleNamespace(tte_hours=30.0, is_released=False)
    return patch.object(calendar_service, "_build_earnings_event", return_value=event)


async def test_same_day_new_kind_merged_into_pending_row(env: Env) -> None:
    env.add()
    env.set_mid(0.96)  # 獲利 52%
    await env.cog.run_tick(at(THU, 15, 50))
    [action] = env.actions()
    assert payload_of(action)["reason_kinds"] == ["PROFIT"]

    env.set_mid(0.9)  # 獲利 55%
    env.earnings.return_value = FRI
    with earnings_in_30h():
        await env.cog.run_tick(at(THU, 16, 15))

        [merged] = env.actions()
        assert merged.id == action.id
        payload = payload_of(merged)
        assert payload["reason_kinds"] == ["PROFIT", "EARNINGS"]
        assert payload["reasons"] == [
            "獲利 55.0% ≥ 50%",
            "距財報 30.0 小時 ≤ 48 小時",
        ]
        assert payload["profit_pct"] == pytest.approx(55.0)
        assert payload["close_mid"] == 0.9

        await env.cog.run_tick(at(FRI, 10, 0))
        assert env.statuses() == ["EXECUTED"]
        await env.cog.run_tick(at(FRI, 16, 15))

    assert env.actions(MON) == []


async def test_merge_keeps_stored_profit_when_later_quote_missing(env: Env) -> None:
    env.add()
    env.set_mid(0.96)
    await env.cog.run_tick(at(THU, 15, 50))

    env.set_mid(0.0, "MISSING")
    env.earnings.return_value = FRI
    with earnings_in_30h():
        await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    payload = payload_of(action)
    assert payload["reasons"][0] == "獲利 52.0% ≥ 50%"
    assert payload["profit_pct"] == pytest.approx(52.0)
    assert payload["close_mid"] == 0.96


async def test_merge_keeps_profit_numbers_with_stored_profit_line(env: Env) -> None:
    """盤後獲利掉到 50% 以下：沿用的獲利行與卡片數字須出自同一次掃描。"""
    env.add()
    env.set_mid(0.96)  # 獲利 52%
    await env.cog.run_tick(at(THU, 15, 50))

    env.set_mid(1.1)  # 獲利 45%
    env.earnings.return_value = FRI
    with earnings_in_30h():
        await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    payload = payload_of(action)
    assert payload["reasons"] == ["獲利 52.0% ≥ 50%", "距財報 30.0 小時 ≤ 48 小時"]
    assert payload["profit_pct"] == pytest.approx(52.0)
    assert payload["close_mid"] == 0.96


async def test_merge_orders_reason_families(env: Env) -> None:
    env.add()
    env.set_mid(1.9)  # 預掃只有財報
    env.earnings.return_value = FRI
    with earnings_in_30h():
        await env.cog.run_tick(at(THU, 15, 50))

    env.set_mid(0.9)  # 盤後只有獲利
    env.earnings.return_value = None
    await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    payload = payload_of(action)
    assert payload["reasons"] == ["獲利 55.0% ≥ 50%", "距財報 30.0 小時 ≤ 48 小時"]
    assert payload["reason_kinds"] == ["EARNINGS", "PROFIT"]


async def test_merge_leaves_unparseable_row_unchanged(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.add()
    await push_state.schedule_action(
        USER,
        "LIVE",
        "NVDA 2027-01-15 C150",
        "CC_CLOSE",
        "broken",
        THU.isoformat(),
        FRI.isoformat(),
    )

    with caplog.at_level(logging.WARNING, logger=M):
        await env.cog.run_tick(at(THU, 16, 15))

    [action] = env.actions()
    assert action.reason == "broken"
    assert "不併入本次掃描" in caplog.text


async def test_merge_read_failure_leaves_row_unchanged(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 15, 50))
    [before] = env.actions()

    env.earnings.return_value = FRI
    latest = push_state.get_latest_action
    calls: list[int] = []

    def fail_second(
        user_id: int, mode: str, symbol: str, kind: str
    ) -> push_state.ScheduledAction | None:
        calls.append(user_id)
        if len(calls) > 1:
            raise RuntimeError("x")
        return latest(user_id, mode, symbol, kind)

    with earnings_in_30h():
        with patch(f"{M}.get_latest_action", fail_second):
            await env.cog.run_tick(at(THU, 16, 15))

        [after] = env.actions()
        assert after.reason == before.reason
        assert "當日排程讀取失敗" in caplog.text
        assert env.cog._scanned_date is None

        await env.cog.run_tick(at(THU, 16, 16))

    [merged] = env.actions()
    assert payload_of(merged)["reason_kinds"] == ["PROFIT", "EARNINGS"]
    assert env.cog._scanned_date == THU


async def schedule_stale(symbol: str, execute_day: date) -> None:
    await push_state.schedule_action(
        USER,
        "LIVE",
        symbol,
        "CC_CLOSE",
        "{}",
        THU.isoformat(),
        execute_day.isoformat(),
    )


async def test_past_dated_pending_action_cancelled_without_push(env: Env) -> None:
    saturday = date(2026, 12, 5)  # 非交易日：當天 tick 直接返回
    await schedule_stale("AAA", saturday)
    await schedule_stale("BBB", saturday)
    [_, reminded] = env.actions(saturday)
    await push_state.update_action_status(reminded.id, "REMINDED")

    await env.cog.run_tick(at(saturday, 10, 15))
    assert env.statuses(saturday) == ["PENDING", "REMINDED"]
    await env.cog.run_tick(at(MON, 10, 15))

    assert env.statuses(saturday) == ["CANCELLED", "CANCELLED"]
    env.notify.assert_not_awaited()


async def test_past_rows_read_failure_does_not_break_tick(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    await schedule_stale("AAA", THU)
    env.add()

    with patch(f"{M}.get_open_actions_before", side_effect=RuntimeError("x")):
        await env.cog.run_tick(at(FRI, 16, 15))

    assert env.statuses(THU) == ["PENDING"]
    assert len(env.actions(MON)) == 1  # 同一 tick 的掃描照常
    assert "過期排程讀取失敗" in caplog.text

    await env.cog.run_tick(at(FRI, 16, 16))
    assert env.statuses(THU) == ["CANCELLED"]


async def test_non_leader_does_not_cancel_past_rows(env: Env) -> None:
    await schedule_stale("AAA", THU)
    env.cog.bot._is_leader_instance = False

    await env.cog._expire(FRI)

    assert env.statuses(THU) == ["PENDING"]


async def test_non_leader_scan_and_expire_do_not_write(env: Env) -> None:
    env.add()
    env.cog.bot._is_leader_instance = False

    assert await env.cog._scan(THU) is None
    assert env.actions() == []

    env.cog.bot._is_leader_instance = True
    await env.cog._scan(THU)
    env.cog.bot._is_leader_instance = False

    await env.cog._expire(FRI)

    assert env.statuses() == ["PENDING"]


async def test_all_disabled_users_skip_strict_position_read(env: Env) -> None:
    env.add()
    await env.cog.run_tick(at(THU, 16, 15))
    set_user_intraday_scanner_setting(USER, "cc_close_scheduler", False)
    strict = MagicMock()

    with patch(f"{M}.get_trade_positions_strict", strict):
        await env.cog._send(FRI, "REMINDER")

    strict.assert_not_called()
    env.notify.assert_not_awaited()
    assert env.statuses() == ["PENDING"]


# ── Pin Risk ──────────────────────────────────────────────────────────
PIN_EXPIRY = "2026-12-06"  # 掃描日 12/03，執行日 12/04 DTE 2


async def _cards_after_scan(env: Env) -> list[Any]:
    await env.cog.run_tick(at(THU, 16, 15))
    await env.cog.run_tick(at(FRI, 9, 55))
    await env.cog.run_tick(at(FRI, 10, 0))
    return [c.kwargs["embed"] for c in env.notify.await_args_list]


async def test_pin_risk_is_added_to_existing_cards_only(env: Env) -> None:
    env.add(expiry=PIN_EXPIRY)
    env.spot.return_value = {"c": 150.6}

    cards = await _cards_after_scan(env)

    assert len(cards) == 2  # 只有原本的預告與執行卡
    for card in cards:
        assert "Pin Risk 執行日 DTE 2" in card.title
        assert "務必於本次執行時窗內買回平倉" in card.description
        assert "未評估" not in card.description


async def test_pin_risk_not_evaluated_outside_execution_dte(env: Env) -> None:
    env.add(expiry="2026-12-07")  # 執行日 DTE 3
    env.spot.return_value = {"c": 150.0}

    cards = await _cards_after_scan(env)

    env.spot.assert_not_awaited()
    assert all("Pin Risk" not in c.title + c.description for c in cards)


@pytest.mark.parametrize("missing", ["spot", "spot_error", "quote"])
async def test_pin_risk_unevaluated_keeps_existing_reasons(
    env: Env, missing: str
) -> None:
    env.add(expiry=PIN_EXPIRY)
    env.spot.return_value = {"c": 150.0}
    if missing == "spot":
        env.spot.return_value = {}
    elif missing == "spot_error":
        env.spot.side_effect = RuntimeError("x")
    else:
        env.set_mid(0.0, "MISSING")

    cards = await _cards_after_scan(env)

    assert len(cards) == 2
    for card in cards:
        assert "DTE 3 ≤ 14" in card.title
        assert "Pin Risk" not in card.title
        assert "Pin Risk 未評估" in card.description


async def test_pin_risk_rescan_replaces_unevaluated_note(env: Env) -> None:
    env.add(expiry=PIN_EXPIRY)
    env.spot.return_value = {}
    await env.cog.run_tick(at(THU, 15, 50))
    assert payload_of(env.actions()[0])["pin_unevaluated"] is True

    env.spot.return_value = {"c": 150.0}
    await env.cog.run_tick(at(THU, 16, 15))

    payload = payload_of(env.actions()[0])
    assert payload["pin_unevaluated"] is False
    assert [r.split(" ")[0] for r in payload["reasons"]] == ["獲利", "DTE", "Pin"]


async def test_pin_risk_survives_merge_with_missing_data(env: Env) -> None:
    env.add(expiry=PIN_EXPIRY)
    env.spot.return_value = {"c": 150.0}
    await env.cog.run_tick(at(THU, 15, 50))

    env.spot.return_value = {}
    await env.cog.run_tick(at(THU, 16, 15))

    payload = payload_of(env.actions()[0])
    assert payload["pin_unevaluated"] is False
    assert payload["reasons"][-1].startswith("Pin Risk ")


async def test_pin_risk_multiple_lots_uses_highest_residual(env: Env) -> None:
    env.add(expiry=PIN_EXPIRY, entry_price=4.0)  # 殘值 25%
    env.add(expiry=PIN_EXPIRY, entry_price=2.0)  # 殘值 50%
    env.spot.return_value = {"c": 150.0}

    await env.cog.run_tick(at(THU, 16, 15))

    reasons = payload_of(env.actions()[0])["reasons"]
    assert [r for r in reasons if r.startswith("Pin Risk")] == [
        "Pin Risk 執行日 DTE 2，價距 0.00%，殘值 50.0%"
    ]
