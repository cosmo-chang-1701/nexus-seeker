"""持倉同步階段（PushEngineDryRunCog._phase_position_sync）測試：patch push_state。"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from database.push_engine_state import get_t1_p1_sends as real_get_t1_p1_sends

M = "cogs.trading.push_engine_dry_run"
ET = ZoneInfo("America/New_York")
THU = date(2026, 12, 3)


def _tick() -> Any:
    return mod._Tick(
        now_et=datetime(2026, 12, 3, 11, 0, tzinfo=ET),
        trade_date=THU,
        session=MagicMock(),
    )


def _row(symbol: str = "NVDA", qty: float = 30.0) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quantity": qty,
        "avg_cost": 50.0,
        "acquired_at": THU.isoformat(),
    }


def _card(symbol: str = "NVDA", card_id: int = 1) -> push_state.EntryCard:
    return push_state.EntryCard(
        symbol=symbol,
        channel=push_state.CHANNEL_CH1,
        stage=1,
        sent_trade_date=THU.isoformat(),
        stop_price=48.0,
        id=card_id,
    )


class Env:
    """patch 持倉同步階段用到的所有外部依賴，並記錄寫入呼叫。"""

    def __init__(self) -> None:
        self.users: list[int] = [1]
        self.holdings: dict[int, Any] = {1: [_row()]}
        self.positions: dict[int, Any] = {1: []}
        self.sends: dict[int, Any] = {1: []}
        self.cards: dict[int, Any] = {1: [_card()]}
        self.portfolio: Any = []
        self.cc_flags: tuple[dict[str, Optional[bool]], bool] = ({}, False)
        self.upsert = AsyncMock()
        self.remove = AsyncMock(return_value=1)
        self.remove_meta = AsyncMock(return_value=0)
        self.remove_cc = AsyncMock(return_value=0)
        self.upsert_meta = AsyncMock()
        self.consume = AsyncMock(return_value=1)
        self.unconsume = AsyncMock(return_value=1)
        self.insert_card = AsyncMock(return_value=True)
        self.set_cc = AsyncMock()
        self.notify = AsyncMock(return_value=True)
        self.known_cards: Any = {}
        self.metas: dict[str, push_state.Ch4Meta] = {}
        self.stack = ExitStack()

    def _pick(self, table: dict[int, Any], uid: int) -> Any:
        value = table.get(uid, [])
        if isinstance(value, Exception):
            raise value
        return value

    def _meta(self, uid: int, mode: str, symbol: str) -> Optional[push_state.Ch4Meta]:
        return self.metas.get(symbol.upper())

    def _known(self) -> Any:
        if isinstance(self.known_cards, Exception):
            raise self.known_cards
        return self.known_cards

    def start(self) -> "Env":
        s = self.stack
        s.enter_context(patch(f"{M}.get_all_user_ids", side_effect=lambda: self.users))
        s.enter_context(
            patch(
                f"{M}._read_holdings_strict",
                side_effect=lambda uid: self._pick(self.holdings, uid),
            )
        )
        s.enter_context(patch(f"{M}.get_user_active_orders", return_value=[]))
        s.enter_context(
            patch(
                f"{M}.get_user_portfolio",
                side_effect=lambda uid: self._pick({uid: self.portfolio}, uid),
            )
        )
        s.enter_context(
            patch(
                f"{M}._cc_flags_from_portfolio", side_effect=lambda rows: self.cc_flags
            )
        )
        ps = push_state
        s.enter_context(
            patch.object(
                ps,
                "get_engine_positions",
                side_effect=lambda uid, mode: self._pick(self.positions, uid),
            )
        )
        s.enter_context(
            patch.object(
                ps,
                "get_t1_p1_sends",
                side_effect=lambda uid, since, **kw: self._pick(self.sends, uid),
            )
        )
        s.enter_context(
            patch.object(
                ps,
                "get_unconsumed_entry_cards",
                side_effect=lambda uid, mode, since: self._pick(self.cards, uid),
            )
        )
        s.enter_context(patch.object(ps, "get_ch4_meta", side_effect=self._meta))
        s.enter_context(
            patch.object(ps, "get_cc_flags", side_effect=lambda uid, mode: {})
        )
        s.enter_context(
            patch.object(
                ps, "get_entry_card_keys", side_effect=lambda uid, mode, since: set()
            )
        )
        s.enter_context(
            patch(
                "services.push_engine_position_sync.read_known_entry_cards",
                side_effect=lambda uid, mode, ids: self._known(),
            )
        )
        for name, mock in (
            ("upsert_engine_position", self.upsert),
            ("remove_engine_position", self.remove),
            ("remove_ch4_meta", self.remove_meta),
            ("remove_cc_flag", self.remove_cc),
            ("upsert_ch4_meta", self.upsert_meta),
            ("mark_entry_card_consumed", self.consume),
            ("unconsume_entry_card", self.unconsume),
            ("insert_entry_card_if_absent", self.insert_card),
            ("set_cc_flag", self.set_cc),
        ):
            s.enter_context(patch.object(ps, name, mock))
        s.enter_context(patch(f"{M}.notify", new=self.notify))
        return self

    def stop(self) -> None:
        self.stack.close()

    def cog(self) -> PushEngineDryRunCog:
        bot = MagicMock()
        bot._is_leader_instance = True
        return PushEngineDryRunCog(bot)

    def no_writes(self) -> bool:
        return not any(
            m.await_count
            for m in (
                self.upsert,
                self.remove,
                self.upsert_meta,
                self.consume,
                self.insert_card,
                self.set_cc,
                self.remove_meta,
                self.remove_cc,
                self.unconsume,
            )
        )


@pytest.fixture
def env() -> Any:
    e = Env().start()
    try:
        yield e
    finally:
        e.stop()


def _tracked_ch4(symbol: str = "NVDA", card_id: int = 1) -> push_state.EnginePosition:
    return push_state.EnginePosition(
        symbol=symbol,
        channel=push_state.CHANNEL_CH4,
        stage=None,
        shares=30.0,
        avg_cost=50.0,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date=THU.isoformat(),
        stop_price=48.0,
        entry_card_id=card_id,
        breakeven_notified_date="2026-12-03",
    )


async def test_holdings_read_failure_skips_only_that_user(env: Env) -> None:
    """讀取失敗不得當成「沒有持股」：已追蹤的持倉不得被移除或撤銷消化。"""
    env.users = [1, 2]
    env.holdings = {1: RuntimeError("db"), 2: [_row("AAPL")]}
    env.positions = {1: [_tracked_ch4()], 2: []}
    env.cards = {1: [], 2: [_card("AAPL", 2)]}
    env.known_cards = {
        1: push_state.EntryCard(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=0,
            sent_trade_date=THU.isoformat(),
            id=1,
            consumed_at="x",
        )
    }
    await env.cog()._phase_position_sync(_tick())
    assert env.unconsume.await_count == 0
    assert all(c.args[0] != 1 for c in env.remove.await_args_list)
    assert all(c.args[0] != 1 for c in env.remove_meta.await_args_list)
    assert all(c.args[0] != 1 for c in env.remove_cc.await_args_list)
    assert [c.args[0] for c in env.upsert.await_args_list] == [2]
    assert [c.args[2].symbol for c in env.upsert.await_args_list] == ["AAPL"]


async def test_active_orders_read_failure_makes_no_writes(env: Env) -> None:
    """已登記停損 52 的穩態：讀取成功零寫入、讀取失敗零寫入；吞錯（回 []）會產生寫入。"""
    env.positions = {1: [replace(_tracked_ch4(), stop_price=52.0)]}
    env.cards = {1: []}
    env.metas = {
        "NVDA": push_state.Ch4Meta(
            symbol="NVDA", stop_price=52.0, breakeven_locked=True
        )
    }
    stop_order = {
        "symbol": "NVDA",
        "order_type": "STOP",
        "side": "SELL",
        "quantity": 30.0,
        "stop_price": 52.0,
        "validity": "GTC_90",
        "created_at": "2026-12-03 10:00:00",
    }
    with patch(f"{M}.get_user_active_orders", return_value=[stop_order]):
        await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()
    with patch(f"{M}.get_user_active_orders", side_effect=RuntimeError("db")):
        await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()
    # 對照組：吞錯等同回傳 []，meta 會翻成未鎖定並被寫入。
    with patch(f"{M}.get_user_active_orders", return_value=[]):
        await env.cog()._phase_position_sync(_tick())
    assert not env.no_writes()


async def test_known_cards_read_failure_makes_no_writes(env: Env) -> None:
    env.holdings = {1: []}
    env.positions = {1: [_tracked_ch4()]}
    env.cards = {1: []}
    env.known_cards = RuntimeError("db")
    await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()


async def test_positions_read_failure_makes_no_writes(env: Env) -> None:
    env.positions = {1: RuntimeError("db")}
    await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()


async def test_t1_sends_read_failure_makes_no_writes(env: Env) -> None:
    env.sends = {1: RuntimeError("db")}
    await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()


async def test_cards_read_failure_makes_no_writes(env: Env) -> None:
    env.cards = {1: RuntimeError("db")}
    await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()


async def test_user_list_failure_is_noop(env: Env) -> None:
    with patch(f"{M}.get_all_user_ids", side_effect=RuntimeError("db")):
        await env.cog()._phase_position_sync(_tick())
    assert env.no_writes()


async def test_t1_send_is_mirrored_into_ledger(env: Env) -> None:
    env.sends = {
        1: [
            push_state.T1P1Send(
                symbol="NVDA",
                sent_trade_date=THU.isoformat(),
                old_wall=55.0,
                event_close=56.0,
            )
        ]
    }
    await env.cog()._phase_position_sync(_tick())
    env.insert_card.assert_awaited_once()
    call = env.insert_card.await_args
    assert call is not None
    args = call.args
    assert args[0] == 1
    card = args[2]
    assert card.source == "T1_P1"
    assert card.channel == push_state.CHANNEL_CH1
    assert card.stage == 1
    assert card.breakout_wall == 55.0
    assert card.entry_price == 56.0
    assert card.symbol == "NVDA"


async def test_cc_parse_error_skips_mirror_but_syncs_positions(env: Env) -> None:
    env.cc_flags = ({"NVDA": True}, True)
    await env.cog()._phase_position_sync(_tick())
    env.set_cc.assert_not_awaited()
    env.upsert.assert_awaited_once()


async def test_cc_flags_mirrored_for_tracked_symbols_only(env: Env) -> None:
    env.holdings = {1: [_row("NVDA"), _row("AAPL")]}
    env.cards = {1: [_card("NVDA", 1), _card("AAPL", 2)]}
    env.cc_flags = ({"NVDA": True, "AAPL": None, "MSFT": True}, False)
    await env.cog()._phase_position_sync(_tick())
    written = {c.args[2]: c.args[3] for c in env.set_cc.await_args_list}
    assert written == {"NVDA": True}


async def test_cc_false_flag_is_written(env: Env) -> None:
    env.cc_flags = ({"NVDA": False}, False)
    await env.cog()._phase_position_sync(_tick())
    assert [(c.args[2], c.args[3]) for c in env.set_cc.await_args_list] == [
        ("NVDA", False)
    ]


async def test_unattributed_holding_not_tracked_logged_once_per_day(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.cards = {1: []}
    cog = env.cog()
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        await cog._phase_position_sync(_tick())
        await cog._phase_position_sync(_tick())
    env.upsert.assert_not_awaited()
    env.notify.assert_not_awaited()
    hits = [
        r
        for r in caplog.records
        if "NVDA" in r.getMessage() and "無可歸因" in r.getMessage()
    ]
    assert len(hits) == 1


async def test_removal_cleans_meta_and_cc_flag(env: Env) -> None:
    env.holdings = {1: []}
    env.positions = {
        1: [
            push_state.EnginePosition(
                symbol="NVDA",
                channel=push_state.CHANNEL_CH4,
                stage=None,
                shares=30.0,
                avg_cost=50.0,
                capital_pct=None,
                breakout_wall=None,
                opened_trade_date=THU.isoformat(),
            )
        ]
    }
    env.cards = {1: []}
    await env.cog()._phase_position_sync(_tick())
    env.remove.assert_awaited_once()
    env.remove_meta.assert_awaited_once()
    env.remove_cc.assert_awaited_once()


def test_position_sync_is_first_phase() -> None:
    import inspect

    source = inspect.getsource(PushEngineDryRunCog.run_tick)
    first = source.index("phases = (")
    assert source[first:].split("\n")[1].strip() == "self._phase_position_sync,"


async def test_phase_never_notifies(env: Env) -> None:
    cog = env.cog()
    env.cards = {1: []}
    await cog._phase_position_sync(_tick())
    env.cards = {1: [_card()]}
    await cog._phase_position_sync(_tick())
    env.notify.assert_not_awaited()
    cog.bot.queue_dm.assert_not_called()


async def test_removal_failure_replanned_next_tick(env: Env) -> None:
    """第一輪移除中途失敗不刪持倉列；第二輪重新規劃並完成刪除。"""
    env.holdings = {1: []}
    env.positions = {1: [_tracked_ch4()]}
    env.cards = {1: []}
    env.known_cards = {}
    env.remove_cc.side_effect = RuntimeError("db")
    cog = env.cog()
    await cog._phase_position_sync(_tick())
    env.remove.assert_not_awaited()
    env.remove_meta.assert_awaited_once()
    env.remove_cc.side_effect = None
    await cog._phase_position_sync(_tick())
    env.remove.assert_awaited_once()
    assert env.remove_meta.await_count == 2
    assert env.remove_cc.await_count == 2


class _FakeReadConn:
    """只供 get_t1_p1_sends 使用：回傳一列畸形（無標的）與一列正常紀錄。"""

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        cur = MagicMock()
        cur.fetchall.return_value = [
            (None, THU.isoformat(), None, None),
            ("NVDA", THU.isoformat(), 55.0, 56.0),
        ]
        return cur

    def close(self) -> None:
        return None


async def test_malformed_t1_row_does_not_stop_user_sync(env: Env) -> None:
    send_mock = push_state.get_t1_p1_sends
    assert isinstance(send_mock, MagicMock)
    send_mock.side_effect = lambda uid, since, **kw: real_get_t1_p1_sends(
        uid, since, **kw
    )
    with patch.object(push_state, "get_read_connection", lambda: _FakeReadConn()):
        await env.cog()._phase_position_sync(_tick())
    assert send_mock.call_args.kwargs.get("skip_unknown") is True
    # 畸形列被略過，其餘 T+1 紀錄仍鏡射、持倉同步照常進行
    env.insert_card.assert_awaited_once()
    env.upsert.assert_awaited_once()
