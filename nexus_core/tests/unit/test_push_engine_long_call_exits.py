"""Long Call 出場接線：同步、各規則推播、重送、排程、逾期與 fail-closed。

沿用 `test_push_engine_dry_run` 的 Harness；狀態表用測試資料庫的真實讀寫，部位列與
市場資料以替身提供。
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import long_call_state as lcs
from database import push_engine_state as push_state
from tests.unit.test_push_engine_dry_run import WED, Harness, at, h

__all__ = ["h"]

L = "cogs.trading.push_engine_long_call"
MODE = push_state.MODE_DRY_RUN
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
MON = date(2026, 12, 7)
EXPIRY = "2027-03-19"
CODE = "NVDA 2027-03-19 C100"
P0 = "push_engine_p0_risk"
P2 = "push_engine_p2_watch"


def row(
    symbol: str = "NVDA",
    strike: Any = 100.0,
    qty: Any = 2,
    premium: Any = 10.0,
    expiry: str = EXPIRY,
    opt_type: str = "CALL",
    user_id: int = 1,
    category: str = "SPECULATIVE",
) -> dict[str, Any]:
    return {
        "id": 1,
        "user_id": user_id,
        "symbol": symbol,
        "opt_type": opt_type,
        "strike": strike,
        "expiry": expiry,
        "entry_price": premium,
        "quantity": qty,
        "category": category,
    }


class Market:
    """部位列與市場資料替身。預設值下沒有任何出場規則成立。"""

    def __init__(self, harness: Harness) -> None:
        self.h = harness
        self.rows: Any = [row()]
        self.mark: Optional[float] = 10.0
        self.spot: float = 100.0
        self.quote_day: Optional[date] = None
        self.wall: Optional[float] = 150.0
        self.max_pain: Optional[float] = 100.0
        self.momentum: Optional[float] = 1.0
        self.now = at(WED, 11, 0)

    def read_rows(self) -> list[dict[str, Any]]:
        if isinstance(self.rows, Exception):
            raise self.rows
        return list(self.rows)

    async def quote(self, symbol: str) -> dict[str, float]:
        day = self.quote_day or self.now.date()
        return {
            "c": self.spot,
            "t": datetime.combine(day, self.now.timetz()).timestamp(),
        }

    async def contract_mark(self, *_: Any) -> Optional[float]:
        return self.mark

    async def gex(self, symbol: str) -> dict[str, Any]:
        return {} if self.wall is None else {"call_wall": self.wall}

    async def pain(self, symbol: str, **_: Any) -> dict[str, Any]:
        return {
            "max_pain": self.max_pain,
            "is_degraded": False,
            "circuit_breaker_triggered": False,
            "is_stale": False,
        }

    async def momentum_pair(self, *_: Any) -> Any:
        return SimpleNamespace(d=self.momentum, d_prev=None)

    async def tick(
        self, cog: PushEngineDryRunCog, day: date, hour: int, minute: int, sec: int = 0
    ) -> None:
        self.now = at(day, hour, minute, sec)
        await cog.run_tick(self.now)

    async def verify(self, cog: PushEngineDryRunCog, day: date = WED) -> None:
        for minute in (17, 22, 27):
            await self.tick(cog, day, 16, minute, 30)

    # ── 觀察 ──
    def dms(self, channel: Optional[str] = None) -> list[str]:
        texts = []
        for call in self.h.mocks["notify"].await_args_list:
            if channel is not None and call.args[2] != channel:
                continue
            embed = call.kwargs["embed"]
            texts.append(f"{embed.title}\n{embed.description}")
        return texts

    def schedules(self) -> list[tuple[str, str, str]]:
        return [
            (c.args[2], c.args[3], c.args[6])
            for c in self.h.mocks["schedule"].call_args_list
        ]


@pytest.fixture
def m(h: Harness) -> Generator[Market, None, None]:
    market = Market(h)
    next_id = [0]

    async def _schedule(
        user_id: int,
        mode: str,
        symbol: str,
        kind: str,
        reason: Optional[str],
        created: str,
        execute: str,
    ) -> bool:
        if any(
            (a.user_id, a.symbol, a.action_kind, a.execute_trade_date)
            == (user_id, symbol, kind, execute)
            for a in h.actions.values()
        ):
            return False
        next_id[0] += 1
        h.actions[next_id[0]] = push_state.ScheduledAction(
            next_id[0],
            user_id,
            symbol,
            kind,
            reason,
            created,
            execute,
            push_state.ACTION_STATUS_PENDING,
        )
        return True

    h.mocks["schedule"].side_effect = _schedule
    h.mocks["quote"].side_effect = market.quote

    def _open_before(
        mode: str, kind: str, before: str
    ) -> list[push_state.ScheduledAction]:
        open_statuses = (
            push_state.ACTION_STATUS_PENDING,
            push_state.ACTION_STATUS_REMINDED,
        )
        return sorted(
            (
                a
                for a in h.actions.values()
                if a.action_kind == kind
                and a.status in open_statuses
                and a.execute_trade_date < before
            ),
            key=lambda a: (a.execute_trade_date, a.id),
        )

    patches = [
        patch(f"{L}.push_state.get_open_actions_before", side_effect=_open_before),
        patch(f"{L}.get_trade_positions_strict", side_effect=market.read_rows),
        patch(f"{L}.load_contract_mark", side_effect=market.contract_mark),
        patch(f"{L}.fetch_symbol_gex_metrics", side_effect=market.gex),
        patch(f"{L}.get_unified_max_pain", side_effect=market.pain),
        patch(f"{L}.load_daily_momentum_pair", side_effect=market.momentum_pair),
        patch(
            f"{L}.market_data_service.get_all_option_expiries",
            new=AsyncMock(return_value=["2026-12-11", "2026-12-18"]),
        ),
    ]
    for p in patches:
        p.start()
    try:
        yield market
    finally:
        for p in reversed(patches):
            p.stop()


async def seed_card(
    strike: float = 100.0, sent: str = "2026-12-01", line: float = 90.0
) -> None:
    assert await lcs.add_pending_card(
        1,
        MODE,
        f"NVDA {EXPIRY} C{strike:g}",
        "NVDA",
        EXPIRY,
        strike,
        sent_trade_date=sent,
        card_contracts=2,
        card_premium=10.0,
        invalidation_line=line,
        line_source="FLIP",
    )


def states() -> list[lcs.LongCallState]:
    return lcs.get_open_long_calls(1, MODE)


# ── 各規則觸發 ───────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "setup,needle,scheduled",
    [
        ({"mark": 5.0}, "硬停損", True),
        ({"rows": [row(expiry="2026-12-18")]}, "時間停損：剩餘 DTE", False),
        ({"rows": [row(expiry="2026-12-28")], "momentum": -1.0}, "軟時間停損", False),
        ({"mark": 16.0}, "分批止盈", False),
        ({"mark": 21.0}, "全數止盈", False),
        ({"wall": 100.0}, "CallWall", False),
        ({"max_pain": 80.0}, "Max Pain 過熱", False),
    ],
)
async def test_each_rule_sends_p0_for_card_position(
    m: Market, setup: dict[str, Any], needle: str, scheduled: bool
) -> None:
    for key, value in setup.items():
        setattr(m, key, value)
    expiry = m.rows[0]["expiry"]
    assert await lcs.add_pending_card(
        1,
        MODE,
        f"NVDA {expiry} C100",
        "NVDA",
        expiry,
        100.0,
        sent_trade_date="2026-12-01",
        card_contracts=2,
        card_premium=10.0,
        invalidation_line=90.0,
        line_source="FLIP",
    )
    await m.tick(m.h.new_cog(), WED, 11, 0)
    (text,) = m.dms(P0)
    assert "P0 Long Call 出場" in text and needle in text
    assert bool(m.schedules()) is scheduled
    if scheduled:
        assert m.schedules() == [
            (f"NVDA {expiry} C100", push_state.ACTION_LONG_CALL_CLOSE, "2026-12-03")
        ]


async def test_structure_break_only_on_post_close_verify(m: Market) -> None:
    await seed_card()
    m.spot = 85.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert m.dms() == [] and m.schedules() == []  # 盤中 UNKNOWN 不推播
    await m.verify(cog)
    (text,) = m.dms(P0)
    assert "結構失效" in text
    (action,) = m.h.actions.values()  # 三輪驗證只排一次、只發一張
    assert (action.symbol, action.action_kind, action.execute_trade_date) == (
        CODE,
        push_state.ACTION_LONG_CALL_CLOSE,
        "2026-12-03",
    )


async def test_stale_quote_is_not_a_close_price(m: Market) -> None:
    await seed_card()
    m.spot, m.quote_day = 85.0, date(2026, 12, 1)
    await m.verify(m.h.new_cog())
    assert m.dms(P0) == [] and m.schedules() == []
    (notice,) = m.dms(P2)
    assert "收盤價" in notice


# ── 重送與隔日 ───────────────────────────────────────────────────────
async def test_retry_until_delivered_then_next_day_again(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ):
        await m.tick(cog, WED, 11, 0)
        await m.tick(cog, WED, 11, 5)  # 未送達：下一輪即重試
        assert notify.await_count == 2
        notify.return_value = True
        await m.tick(cog, WED, 11, 10)
        await m.tick(cog, WED, 11, 45)
        assert notify.await_count == 3  # 送達後不重送
        await m.tick(cog, THU, 11, 0)
        assert notify.await_count == 4  # 隔日仍持有再發


async def test_exits_ignore_all_entry_locks(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    m.h.stopout = True
    block = SimpleNamespace(reason="逃生閥啟動")
    with (
        patch("services.mdd_guard_service.is_red_lockout_active", return_value=True),
        patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            new=AsyncMock(return_value=block),
        ),
    ):
        await m.tick(m.h.new_cog(), WED, 9, 35)
    assert len([t for t in m.dms(P0) if "Long Call 出場" in t]) == 1


async def test_evaluation_throttled_to_30_minutes(m: Market) -> None:
    await seed_card()
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 21.0
    await m.tick(cog, WED, 11, 10)
    assert m.dms() == []
    await m.tick(cog, WED, 11, 30)
    assert len(m.dms(P0)) == 1


# ── 分批 ─────────────────────────────────────────────────────────────
async def test_partial_recorded_only_after_delivery(m: Market) -> None:
    await seed_card()
    m.mark = 16.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ):
        await m.tick(cog, WED, 11, 0)
        assert states()[0].partial_notified_date is None
        notify.return_value = True
        await m.tick(cog, WED, 11, 5)
    assert states()[0].partial_notified_date == WED.isoformat()
    sent = notify.await_count
    await m.tick(cog, THU, 11, 0)
    assert notify.await_count == sent  # 已分批不再建議


async def test_partial_not_recorded_when_channel_off(m: Market) -> None:
    await seed_card()
    m.mark = 16.0
    m.h.mocks["notify"].return_value = False
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=False),
    ):
        await m.tick(m.h.new_cog(), WED, 11, 0)
    assert states()[0].partial_notified_date is None


async def test_reduced_contracts_count_as_partial_taken(m: Market) -> None:
    await seed_card()
    m.rows = [row(qty=4)]
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.rows, m.mark = [row(qty=2)], 16.0
    await m.tick(cog, WED, 11, 30)
    assert m.dms() == []


# ── 舊部位／狀態同步 ─────────────────────────────────────────────────
async def test_observed_position_gets_daily_p2_only(m: Market) -> None:
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    await m.tick(cog, WED, 11, 30)
    assert m.dms(P0) == [] and m.schedules() == []
    (text,) = m.dms(P2)
    assert "出場提醒" in text
    (state,) = states()
    assert state.source == "OBSERVED" and state.invalidation_line is None
    await m.tick(cog, THU, 11, 0)
    assert len(m.dms(P2)) == 2


async def test_hedge_call_is_ignored(m: Market) -> None:
    m.rows, m.mark = [row(category="HEDGE")], 5.0
    await m.tick(m.h.new_cog(), WED, 11, 0)
    assert m.dms() == [] and states() == []


async def test_pending_card_takes_different_strike_and_keeps_line(m: Market) -> None:
    await seed_card(strike=110.0, line=91.0)
    m.rows = [row(strike=100.0)]
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    (state,) = states()
    assert (state.status, state.contract, state.strike) == ("OPEN", CODE, 100.0)
    assert state.invalidation_line == 91.0 and state.initial_contracts == 2
    await m.tick(cog, THU, 11, 0)
    assert states()[0].invalidation_line == 91.0


async def test_pending_outside_window_is_not_attributed(m: Market) -> None:
    await seed_card(strike=110.0, sent="2026-11-27")
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert {s.source for s in states()} == {"CARD", "OBSERVED"}
    await m.tick(cog, WED, 11, 5)  # 第 2 次確認不存在才結案
    assert [s.source for s in states()] == ["OBSERVED"]


async def test_pending_inside_window_stays(m: Market) -> None:
    await seed_card(sent=WED.isoformat())
    m.rows = []
    cog = m.h.new_cog()
    for minute in (0, 5, 10):
        await m.tick(cog, WED, 11, minute)
    assert [s.status for s in states()] == ["PENDING"]


async def test_mark_open_failure_keeps_line_and_card_path(m: Market) -> None:
    await seed_card(strike=110.0)
    m.mark = 21.0
    with patch.object(lcs, "mark_open", side_effect=RuntimeError("db")):
        await m.tick(m.h.new_cog(), WED, 11, 0)
    assert len(m.dms(P0)) == 1
    assert [s.status for s in states()] == ["PENDING"]  # 不另建 OBSERVED


async def test_close_needs_two_successful_syncs(m: Market) -> None:
    await seed_card()
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.rows = []
    await m.tick(cog, WED, 11, 5)
    m.rows = RuntimeError("db")
    await m.tick(cog, WED, 11, 10)
    assert len(states()) == 1
    m.rows = []
    await m.tick(cog, WED, 11, 15)
    assert states() == []


async def test_unparsed_row_is_not_absence(m: Market) -> None:
    await seed_card()
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.rows = [row(premium=None)]
    for minute in (5, 10, 15):
        await m.tick(cog, WED, 11, minute)
    assert len(states()) == 1


# ── 讀取失敗 ─────────────────────────────────────────────────────────
async def test_position_read_failure_keeps_data_and_notifies(m: Market) -> None:
    await seed_card()
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    await push_state.schedule_action(
        1,
        MODE,
        CODE,
        push_state.ACTION_LONG_CALL_CLOSE,
        "硬停損",
        "2026-12-01",
        WED.isoformat(),
    )
    m.rows = RuntimeError("db")
    await m.tick(cog, WED, 10, 2)
    assert [a.status for a in m.h.actions.values()] == ["PENDING"]
    await m.tick(cog, WED, 16, 17, 30)
    assert m.dms(P2) == []  # 非最後一輪只記警告
    await m.tick(cog, WED, 16, 27, 30)
    (notice,) = m.dms(P2)
    assert CODE in notice and "讀取失敗" in notice
    assert len(states()) == 1


async def test_state_read_failure_still_reminds(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    with patch.object(lcs, "get_open_long_calls", side_effect=RuntimeError("db")):
        await m.tick(m.h.new_cog(), WED, 11, 0)
    assert m.dms(P0) == []
    assert len(m.dms(P2)) == 1


# ── 排程提醒／執行／逾期 ─────────────────────────────────────────────
async def test_reminder_and_execution_cards(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    m.rows = [row(), row(strike=120.0, qty=-1)]
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert "有賣出 Call" in m.dms(P0)[0]
    await m.tick(cog, THU, 9, 57)
    assert m.h.actions[1].status == "REMINDED"
    reminder = [t for t in m.dms(P0) if "排程提醒" in t]
    assert len(reminder) == 1 and "有賣出 Call" in reminder[0]
    await m.tick(cog, THU, 10, 2)
    assert m.h.actions[1].status == "EXECUTED"
    assert len([t for t in m.dms(P0) if "排程執行" in t]) == 1


async def test_action_cancelled_when_position_gone(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.rows = []
    await m.tick(cog, THU, 9, 57)
    assert m.h.actions[1].status == "PENDING"  # 提醒階段不取消
    assert not [t for t in m.dms(P0) if "排程提醒" in t]
    await m.tick(cog, THU, 10, 2)
    assert m.h.actions[1].status == "CANCELLED"
    assert not [t for t in m.dms(P0) if "排程執行" in t]


async def test_action_unchanged_and_retried_when_unknown(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.rows = RuntimeError("db")
    await m.tick(cog, THU, 10, 2)
    assert m.h.actions[1].status == "PENDING"
    m.rows = [row()]
    await m.tick(cog, THU, 10, 7)
    assert m.h.actions[1].status == "EXECUTED"


async def test_missed_execution_window_resends_then_reminds_daily(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 10.0  # 規則不再觸發，僅剩逾期排程
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, FRI, 11, 5)
    assert len(cards(m, "逾期未處理")) == 1 and cards(m, UNCLOSED) == []
    assert m.h.actions[1].status == "EXECUTED"
    await m.tick(cog, MON, 11, 0)
    assert len(cards(m, "逾期未處理")) == 1 and len(cards(m, UNCLOSED)) == 1


async def test_unsent_action_cancelled_after_two_absent_reads(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark, m.rows = 10.0, []
    await m.tick(cog, FRI, 11, 0)
    assert m.h.actions[1].status == "PENDING"  # 單次讀不到不取消
    await m.tick(cog, FRI, 11, 5)
    assert m.h.actions[1].status == "CANCELLED"


# ── 頻道關閉：排程平倉不記為完成，重開後補發 ─────────────────────────
UNCLOSED = "部位仍在登記中"


def cards(m: Market, needle: str) -> list[str]:
    # 逾期卡同樣含「部位仍在登記中」，以指示句區分每日提醒
    if needle == UNCLOSED:
        needle = "已送出全數平倉指示"
    return [t for t in m.dms(P0) if needle in t]


def channel(enabled: bool) -> Any:
    return patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=enabled),
    )


async def test_channel_off_keeps_schedule_open_until_reenabled(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 10.0
    sent = len(m.dms())
    later = date(2027, 2, 1)  # 超過舊的 30 日回看
    with channel(False):
        await m.tick(cog, THU, 9, 57)
        await m.tick(cog, THU, 10, 2)
        await m.tick(cog, THU, 11, 0)
        await m.tick(cog, FRI, 11, 0)
        assert len(m.dms()) == sent
        assert m.h.actions[1].status == "PENDING"
        assert states()[0].close_all_sent_date is None
    await m.tick(m.h.new_cog(), later, 11, 0)  # 重啟後仍在
    (card,) = cards(m, "逾期未處理")
    assert "2026-12-03" in card
    assert m.h.actions[1].status == "EXECUTED"
    assert states()[0].close_all_sent_date == later.isoformat()


# ── 平倉指示送達後，部位仍登記時每日提醒 ─────────────────────────────
async def delivered_execution(m: Market) -> PushEngineDryRunCog:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert states()[0].close_all_sent_date is None  # 排程版卡片不起算
    m.mark = 10.0
    await m.tick(cog, THU, 10, 2)
    assert states()[0].close_all_sent_date == THU.isoformat()
    await m.tick(cog, THU, 11, 0)
    assert cards(m, UNCLOSED) == []  # 送達當日不重複
    return cog


async def test_unclosed_card_once_per_day_until_removed(m: Market) -> None:
    cog = await delivered_execution(m)
    for minute in (32, 37):
        await m.tick(cog, FRI, 9, minute)
    await m.tick(cog, FRI, 11, 0)
    (card,) = cards(m, UNCLOSED)
    assert "硬停損" in card and THU.isoformat() in card and "/remove_trade" in card
    cog = m.h.new_cog()  # 重啟不重發、次日照發
    await m.tick(cog, FRI, 11, 30)
    assert len(cards(m, UNCLOSED)) == 1
    await m.tick(cog, date(2027, 2, 1), 11, 0)  # 不受回看限制
    assert len(cards(m, UNCLOSED)) == 2
    saved, m.rows = m.rows, []
    await m.tick(cog, date(2027, 2, 2), 11, 0)  # 單次讀不到不清除
    assert len(cards(m, UNCLOSED)) == 2
    m.rows = saved
    await m.tick(cog, date(2027, 2, 2), 11, 30)
    assert len(cards(m, UNCLOSED)) == 3
    m.rows = []
    await m.tick(cog, date(2027, 2, 3), 11, 0)
    await m.tick(cog, date(2027, 2, 3), 11, 5)
    assert states() == []
    m.rows = saved  # 重新登記：重置
    await m.tick(cog, date(2027, 2, 4), 11, 0)
    await m.tick(cog, date(2027, 2, 5), 11, 0)
    assert len(cards(m, UNCLOSED)) == 3
    assert states()[0].close_all_sent_date is None


async def test_unclosed_card_waits_for_channel_and_keeps_short_warning(
    m: Market,
) -> None:
    cog = await delivered_execution(m)
    m.rows = [row(), row(strike=130.0, qty=-1)]
    sent = len(m.dms())
    with channel(False):
        await m.tick(cog, FRI, 11, 0)
    assert len(m.dms()) == sent
    await m.tick(cog, MON, 11, 0)
    (card,) = cards(m, UNCLOSED)
    assert "請先平掉賣出 Call" in card


async def test_immediate_close_starts_reminder_without_same_day_duplicate(
    m: Market,
) -> None:
    await seed_card()
    m.mark = 21.0  # 全數止盈（即時）
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert states()[0].close_all_sent_date == WED.isoformat()
    await m.tick(cog, THU, 11, 0)  # 規則仍成立：只發出場卡
    assert len(m.dms(P0)) == 2 and cards(m, UNCLOSED) == []
    m.mark = 10.0
    await m.tick(cog, FRI, 11, 0)
    assert len(cards(m, UNCLOSED)) == 1


async def test_partial_profit_does_not_start_reminder(m: Market) -> None:
    await seed_card()
    m.mark = 16.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 10.0
    await m.tick(cog, THU, 11, 0)
    assert states()[0].close_all_sent_date is None and cards(m, UNCLOSED) == []


async def test_record_failure_keeps_action_open(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    with patch.object(lcs, "record_close_all_sent", side_effect=RuntimeError("db")):
        await m.tick(cog, THU, 10, 2)
    assert m.h.actions[1].status == "REMINDED"
    sent = len(m.dms(P0))
    await m.tick(cog, THU, 10, 7)
    assert m.h.actions[1].status == "EXECUTED" and len(m.dms(P0)) == sent
    assert states()[0].close_all_sent_date == THU.isoformat()


# ── 部位移除即取消排程：重新登記不得沿用舊指示 ──────────────────────
async def remove_then_reregister(m: Market, via_verify: bool) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)  # 排程版卡片：次日執行
    assert action_rows(m) == [("2026-12-03", "PENDING")]
    m.mark, m.rows = 10.0, []
    if via_verify:
        await m.verify(cog)
    else:
        await m.tick(cog, WED, 11, 5)
        await m.tick(cog, WED, 11, 10)
    assert action_rows(m) == [("2026-12-03", "CANCELLED")] and states() == []
    m.rows = [row()]
    hour, minute = (16, 27) if via_verify else (11, 15)
    await m.tick(cog, WED, hour, minute, 30)
    sent = len(m.dms(P0))
    for day, hour, minute in ((THU, 9, 57), (THU, 10, 2), (THU, 11, 0), (FRI, 11, 0)):
        await m.tick(cog, day, hour, minute)
    assert len(m.dms(P0)) == sent
    (state,) = states()
    assert (state.source, state.close_all_sent_date) == ("OBSERVED", None)


@pytest.mark.parametrize("via_verify", [False, True])
async def test_removal_cancels_schedule_before_reregistration(
    m: Market, via_verify: bool
) -> None:
    await remove_then_reregister(m, via_verify)


async def test_cancel_failure_keeps_state_open_until_retried(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark, m.rows = 10.0, []
    await m.tick(cog, WED, 11, 5)
    with patch.object(
        push_state, "get_open_actions_before", side_effect=RuntimeError("db")
    ):
        await m.tick(cog, WED, 11, 10)
    assert len(states()) == 1 and action_rows(m) == [("2026-12-03", "PENDING")]
    await m.tick(cog, WED, 11, 15)
    assert states() == [] and action_rows(m) == [("2026-12-03", "CANCELLED")]


async def test_action_matching_observed_row_finishes_without_reminder(
    m: Market,
) -> None:
    m.h.actions[99] = push_state.ScheduledAction(
        99,
        1,
        CODE,
        push_state.ACTION_LONG_CALL_CLOSE,
        None,
        WED.isoformat(),
        THU.isoformat(),
        push_state.ACTION_STATUS_PENDING,
    )
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)  # 建立 OBSERVED 列
    await m.tick(cog, THU, 10, 2)
    assert m.h.actions[99].status == "EXECUTED"
    sent = len(m.dms(P0))
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, MON, 11, 0)
    assert len(m.dms(P0)) == sent and states()[0].close_all_sent_date is None


# ── 盤後彙整 ─────────────────────────────────────────────────────────
async def test_notice_lists_missing_inputs_once(m: Market) -> None:
    m.mark = None
    cog = m.h.new_cog()
    await m.verify(cog)
    (notice,) = m.dms(P2)
    assert "權利金報價" in notice and "失效線" in notice and CODE in notice


async def test_notice_skips_wall_and_max_pain_only_gaps(m: Market) -> None:
    await seed_card()
    m.wall, m.max_pain = None, None
    await m.verify(m.h.new_cog())
    assert m.dms() == []


async def test_undelivered_immediate_close_is_scheduled_once(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    m.h.mocks["notify"].return_value = False
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ):
        cog = m.h.new_cog()
        await m.tick(cog, WED, 16, 17, 30)  # 第一輪驗證即排程
        assert action_rows(m) == [("2026-12-03", "PENDING")]
        await m.tick(cog, WED, 16, 22, 30)
    assert action_rows(m) == [("2026-12-03", "PENDING")]


async def test_schedule_failure_still_sends_and_retries(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    ok = m.h.mocks["schedule"].side_effect
    m.h.mocks["schedule"].side_effect = RuntimeError("db")
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert len(m.dms(P0)) == 1 and m.h.actions == {}
    m.h.mocks["schedule"].side_effect = ok
    await m.tick(cog, WED, 11, 5)
    assert len(m.h.actions) == 1 and len(m.dms(P0)) == 1


async def test_phase_runs_right_after_execution(m: Market) -> None:
    order: list[str] = []
    cog = m.h.new_cog()

    def _spy(name: str) -> Any:
        async def _run(tick: Any) -> None:
            order.append(name)

        return _run

    for name in [n for n in dir(cog) if n.startswith("_phase_")]:
        setattr(cog, name, _spy(name))
    await m.tick(cog, WED, 10, 2)
    index = order.index("_phase_long_call_exits")
    assert order[index - 1] == "_phase_execution"


# ── 排程執行日不重複排程 ─────────────────────────────────────────────
def action_rows(m: Market) -> list[tuple[str, str]]:
    return [(a.execute_trade_date, a.status) for a in m.h.actions.values()]


async def test_execution_day_sequence_has_no_next_day_card(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert len(m.dms(P0)) == 1
    assert action_rows(m) == [("2026-12-03", "PENDING")]
    await m.tick(cog, THU, 9, 32)
    assert len(m.dms(P0)) == 1
    assert action_rows(m) == [("2026-12-03", "PENDING")]
    await m.tick(cog, THU, 9, 57)
    await m.tick(cog, THU, 10, 2)
    await m.tick(cog, THU, 10, 7)
    texts = m.dms(P0)
    assert len(texts) == 3
    assert "Long Call 出場" in texts[0]
    assert "[排程提醒]" in texts[1] and "[排程執行]" in texts[2]
    assert action_rows(m) == [("2026-12-03", "EXECUTED")]
    await m.tick(cog, THU, 10, 22)  # 窗結束仍持有：再發並排次日
    assert len(m.dms(P0)) == 4 and "Long Call 出場" in m.dms(P0)[3]
    assert action_rows(m) == [
        ("2026-12-03", "EXECUTED"),
        ("2026-12-04", "PENDING"),
    ]


async def test_schedule_read_failure_is_not_no_schedule(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    with patch.object(
        push_state, "get_actions_for_date", side_effect=RuntimeError("db")
    ):
        await m.tick(cog, WED, 9, 35)
    assert m.dms() == [] and m.h.actions == {}
    await m.tick(cog, WED, 9, 40)
    assert len(m.dms(P0)) == 1 and len(m.h.actions) == 1


async def test_cancelled_row_is_revived_when_rule_fires_again(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    m.h.actions[99] = push_state.ScheduledAction(
        99,
        1,
        CODE,
        push_state.ACTION_LONG_CALL_CLOSE,
        None,
        WED.isoformat(),
        THU.isoformat(),
        push_state.ACTION_STATUS_CANCELLED,
    )
    await m.tick(m.h.new_cog(), WED, 11, 0)
    assert action_rows(m) == [("2026-12-03", "PENDING")]


# ── 未送達的決策保留重送 ─────────────────────────────────────────────
def channel_on() -> Any:
    return patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=True),
    )


@pytest.mark.parametrize("mark,needle", [(10.0, "CallWall"), (16.0, "分批止盈")])
async def test_undelivered_survives_unknown(
    m: Market, mark: float, needle: str
) -> None:
    await seed_card()
    m.mark = mark
    if needle == "CallWall":
        m.wall = 100.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
        m.mark, m.wall = None, None  # 下一輪 UNKNOWN
        await m.tick(cog, WED, 11, 5)
        assert notify.await_count == 2
        notify.return_value = True
        await m.tick(cog, WED, 11, 10)
        await m.tick(cog, WED, 11, 15)
    assert notify.await_count == 3
    assert needle in m.dms(P0)[-1]
    if needle == "分批止盈":
        assert states()[0].partial_notified_date == WED.isoformat()


async def test_undelivered_survives_hold(m: Market) -> None:
    await seed_card()
    m.wall = 100.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 16, 17, 30)
        m.wall = 150.0  # 全部資料齊全且無觸發：HOLD
        notify.return_value = True
        await m.tick(cog, WED, 16, 22, 30)
        await m.tick(cog, WED, 16, 27, 30)
    assert notify.await_count == 2
    assert "CallWall" in m.dms(P0)[-1]
    # 第一輪未送達即已排次日，不等最後一輪
    assert action_rows(m) == [("2026-12-03", "PENDING")]


async def test_undelivered_resent_when_positions_unreadable(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
        m.rows = RuntimeError("db")
        notify.return_value = True
        await m.tick(cog, WED, 11, 5)
    assert notify.await_count == 2


@pytest.mark.parametrize("ending", ["gone", "channel_off", "next_day"])
async def test_undelivered_dropped(m: Market, ending: str) -> None:
    await seed_card()
    m.mark = 21.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
    m.mark = 10.0
    enabled = ending != "channel_off"
    with patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(return_value=enabled),
    ):
        if ending == "gone":
            m.rows = []
        day = THU if ending == "next_day" else WED
        await m.tick(cog, day, 11, 5)
        sent = notify.await_count
        await m.tick(cog, day, 11, 10)
    assert notify.await_count == sent == (2 if ending == "channel_off" else 1)


async def test_state_unknown_is_not_marked_evaluated(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    with patch.object(lcs, "get_open_long_calls", side_effect=RuntimeError("db")):
        await m.tick(cog, WED, 11, 0)
    await m.tick(cog, WED, 11, 5)
    assert len(m.dms(P2)) == 1 and len(m.dms(P0)) == 1


async def test_unavailable_call_wall_is_logged(
    m: Market, caplog: pytest.LogCaptureFixture
) -> None:
    await seed_card()
    m.wall = None
    with caplog.at_level("WARNING"):
        await m.tick(m.h.new_cog(), WED, 11, 0)
    assert "CallWall 不可用" in caplog.text


# ── NaN 與多使用者 ───────────────────────────────────────────────────
async def test_nan_mark_triggers_nothing_and_is_reported(m: Market) -> None:
    await seed_card()
    m.mark = float("nan")
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert m.dms() == [] and m.schedules() == []
    await m.verify(cog)
    (notice,) = m.dms(P2)
    assert "權利金報價" in notice and m.dms(P0) == []


def recipients(m: Market) -> list[tuple[int, str]]:
    return [(c.args[1], c.args[2]) for c in m.h.mocks["notify"].await_args_list]


async def test_users_are_isolated(m: Market) -> None:
    await seed_card()  # 只有使用者 1 有卡
    m.mark = 5.0
    m.rows = [row(), row(user_id=2), row(user_id=2, strike=120.0, qty=-1)]
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    assert recipients(m) == [(1, P0), (2, P2)]
    one, two = (
        c.kwargs["embed"].description for c in m.h.mocks["notify"].await_args_list
    )
    assert "有賣出 Call" not in one and "有賣出 Call" in two
    assert [a.user_id for a in m.h.actions.values()] == [1]
    # 使用者 2 的部位與壞列不影響使用者 1 的結案判定
    m.rows = [row(user_id=2), row(user_id=2, premium=None)]
    await m.tick(cog, WED, 11, 5)
    await m.tick(cog, WED, 11, 10)
    assert states() == []
    assert len(lcs.get_open_long_calls(2, MODE)) == 1


async def test_one_users_failed_delivery_does_not_block_another(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    m.rows = [row(), row(user_id=2)]
    notify = m.h.mocks["notify"]
    base = notify.side_effect
    failing = {1}

    def _deliver(*args: Any, **kwargs: Any) -> Any:
        if args[1] in failing:
            return False
        return base(*args, **kwargs)

    notify.side_effect = _deliver
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
        failing.clear()
        await m.tick(cog, WED, 11, 5)
    assert recipients(m) == [(1, P0), (2, P2), (1, P0)]


async def test_single_absent_read_keeps_undelivered_card(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
        m.rows, m.mark = [], 10.0
        notify.return_value = True
        await m.tick(cog, WED, 11, 5)
        assert notify.await_count == 1
        m.rows = [row()]
        await m.tick(cog, WED, 11, 10)
    assert notify.await_count == 2


# ── 排程執行：單次讀不到部位不取消 ───────────────────────────────────
async def scheduled_today(m: Market) -> PushEngineDryRunCog:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 10.0
    return cog


def executions(m: Market) -> list[str]:
    return cards(m, "排程執行")


async def test_one_absent_read_does_not_cancel_then_reappears_and_sends(
    m: Market,
) -> None:
    cog = await scheduled_today(m)
    m.rows = []
    await m.tick(cog, THU, 10, 2)
    assert m.h.actions[1].status == "PENDING" and executions(m) == []
    m.rows = [row()]
    await m.tick(cog, THU, 10, 7)
    assert m.h.actions[1].status == "EXECUTED" and len(executions(m)) == 1


async def test_retries_within_one_tick_count_once(m: Market) -> None:
    cog = await scheduled_today(m)
    m.rows = []
    deliver = cog._long_call.deliver_action
    tick = SimpleNamespace(now_et=at(THU, 10, 2), date_text=THU.isoformat())
    for _ in range(3):
        assert not await deliver(tick, m.h.actions[1], "EXECUTE")  # type: ignore[arg-type]
    assert m.h.actions[1].status == "PENDING"


async def test_two_absent_syncs_cancel_at_execution(m: Market) -> None:
    cog = await scheduled_today(m)
    m.rows = []
    with patch.object(cog._long_call, "run_exits", new=AsyncMock()):
        await m.tick(cog, THU, 10, 2)
        assert m.h.actions[1].status == "PENDING"
        await m.tick(cog, THU, 10, 7)
    assert m.h.actions[1].status == "CANCELLED" and executions(m) == []


async def test_present_read_breaks_the_absent_streak(m: Market) -> None:
    cog = await scheduled_today(m)
    with channel(False), patch.object(cog._long_call, "run_exits", new=AsyncMock()):
        for minute, rows in ((2, []), (7, [row()]), (12, [])):
            m.rows = rows
            await m.tick(cog, THU, 10, minute)
    assert m.h.actions[1].status == "PENDING"


async def test_read_failure_is_not_absence(m: Market) -> None:
    cog = await scheduled_today(m)
    with patch.object(cog._long_call, "run_exits", new=AsyncMock()):
        m.rows = []
        await m.tick(cog, THU, 10, 2)
        m.rows = RuntimeError("db")
        await m.tick(cog, THU, 10, 7)
    assert m.h.actions[1].status == "PENDING"


async def test_absent_across_window_end_is_handled_by_overdue(m: Market) -> None:
    cog = await scheduled_today(m)
    m.rows = []
    await m.tick(cog, THU, 10, 14)  # 窗內僅讀到一次
    m.rows = [row()]
    await m.tick(cog, THU, 10, 30)
    assert m.h.actions[1].status == "PENDING" and executions(m) == []
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, FRI, 11, 5)
    assert len(cards(m, "逾期未處理")) == 1 and executions(m) == []
    assert m.h.actions[1].status == "EXECUTED"


async def test_single_reduced_read_keeps_undelivered_half(m: Market) -> None:
    await seed_card()
    m.mark = 16.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
        m.rows, m.mark = [row(qty=1)], 10.0
        notify.return_value = True
        await m.tick(cog, WED, 11, 5)
        assert notify.await_count == 1
        m.rows = [row()]
        await m.tick(cog, WED, 11, 10)
    assert notify.await_count == 2


# ── 頻道關閉期間的全數平倉出場卡：重開後補發 ─────────────────────────
RESENT = "當時 P0 通知頻道關閉"


async def closed_trigger(m: Market, mark: float) -> None:
    await seed_card()
    m.mark = mark
    notify = m.h.mocks["notify"]
    notify.return_value = False  # 頻道關閉時 notify 不入列
    with channel(False):
        await m.tick(m.h.new_cog(), WED, 11, 0)
    assert states()[0].close_all_pending_at is not None
    notify.return_value = True
    notify.reset_mock()
    m.mark = 10.0


async def test_immediate_close_resent_after_reenable(m: Market) -> None:
    await closed_trigger(m, 21.0)
    cog = m.h.new_cog()  # 重啟後仍在
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, FRI, 11, 30)
    (card,) = cards(m, RESENT)
    assert "全數止盈" in card and "2026-12-03 00:00 UTC+8" in card
    assert len(m.dms(P0)) == 1
    assert states()[0].close_all_sent_date == FRI.isoformat()
    assert states()[0].close_all_pending_at is None
    await m.tick(cog, MON, 11, 0)
    assert len(cards(m, UNCLOSED)) == 1 and len(cards(m, RESENT)) == 1


async def test_hard_stop_resent_same_day_keeps_schedule(m: Market) -> None:
    await closed_trigger(m, 5.0)
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 30)
    (card,) = m.dms(P0)  # 不另發新觸發的排程版卡片
    assert RESENT in card and "次一交易日" in card
    assert action_rows(m) == [("2026-12-03", "PENDING")]
    m.mark = 10.0
    await m.tick(cog, THU, 10, 2)
    assert action_rows(m) == [("2026-12-03", "EXECUTED")]
    assert len(cards(m, "排程執行")) == 1 and len(cards(m, RESENT)) == 1


async def test_resend_covers_overdue_schedule(m: Market) -> None:
    await closed_trigger(m, 5.0)
    cog = m.h.new_cog()
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, FRI, 11, 30)
    (card,) = m.dms(P0)
    assert RESENT in card and "硬停損" in card
    assert "2026-12-03 00:00 UTC+8" in card
    assert "原排程已逾期，請立即全數平倉，不會再發排程執行卡" in card
    assert "排入次" not in card and "次一交易日" not in card
    assert action_rows(m) == [("2026-12-03", "EXECUTED")]


async def test_overdue_resend_stays_final_while_rule_still_holds(m: Market) -> None:
    await closed_trigger(m, 5.0)
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, FRI, 11, 0)
    await m.tick(cog, FRI, 11, 30)
    assert len(m.dms(P0)) == 1
    assert action_rows(m) == [("2026-12-03", "EXECUTED")]


async def test_deferred_close_all_suppresses_same_day_half(m: Market) -> None:
    await closed_trigger(m, 21.0)
    m.mark = 16.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 30)
    await m.tick(cog, WED, 12, 0)
    (card,) = m.dms(P0)
    assert RESENT in card
    assert states()[0].partial_notified_date is None


async def test_deferred_card_keeps_first_trigger_time(m: Market) -> None:
    await seed_card()
    m.mark = 21.0
    notify = m.h.mocks["notify"]
    notify.return_value = False
    cog = m.h.new_cog()
    with channel_on():
        await m.tick(cog, WED, 11, 0)
    with channel(False):
        await m.tick(cog, WED, 11, 35)
    assert states()[0].close_all_pending_at == at(WED, 11, 0).isoformat()


async def test_resend_cancelled_by_confirmed_removal(m: Market) -> None:
    await closed_trigger(m, 21.0)
    m.rows = []
    cog = m.h.new_cog()
    with channel(False):
        await m.tick(cog, THU, 11, 0)
        await m.tick(cog, THU, 11, 5)
    assert states() == []
    m.rows = [row()]
    await m.tick(cog, FRI, 11, 0)
    assert cards(m, RESENT) == []


async def test_resend_read_failures_change_nothing(m: Market) -> None:
    await closed_trigger(m, 21.0)
    cog = m.h.new_cog()
    failing = patch(
        "cogs.trading.push_engine_dry_run.is_channel_enabled",
        new=AsyncMock(side_effect=RuntimeError("db")),
    )
    with failing:
        await m.tick(cog, THU, 11, 0)
    with patch.object(lcs, "get_open_long_calls", side_effect=RuntimeError("db")):
        await m.tick(cog, THU, 11, 30)
    assert cards(m, RESENT) == []
    assert states()[0].close_all_pending_at is not None


async def test_overdue_resend_while_state_unreadable(m: Market) -> None:
    await seed_card()
    m.mark = 5.0
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    m.mark = 10.0
    with patch.object(lcs, "get_open_long_calls", side_effect=RuntimeError("db")):
        await m.tick(cog, FRI, 11, 0)
        await m.tick(cog, FRI, 11, 5)
    assert len(cards(m, "逾期未處理")) == 1
    assert m.h.actions[1].status == "PENDING"  # 狀態未知：保持未結案
    await m.tick(cog, FRI, 11, 30)
    assert m.h.actions[1].status == "EXECUTED" and len(cards(m, "逾期未處理")) == 1
    assert states()[0].close_all_sent_date == FRI.isoformat()


async def test_overdue_dedupes_several_old_actions(m: Market) -> None:
    await seed_card()
    for action_id, day in ((11, date(2026, 11, 30)), (12, date(2026, 12, 1))):
        m.h.add_action(
            action_id,
            symbol=CODE,
            execute=day,
            kind=push_state.ACTION_LONG_CALL_CLOSE,
        )
    cog = m.h.new_cog()
    await m.tick(cog, WED, 11, 0)
    await m.tick(cog, WED, 11, 5)
    (card,) = m.dms(P0)
    assert "原訂 2026-12-01" in card
    assert {a.status for a in m.h.actions.values()} == {"EXECUTED"}
