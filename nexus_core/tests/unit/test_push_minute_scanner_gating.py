"""單元測試：推播引擎與分鐘級排程器之盤中掃描開關門控與提早略過。"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from cogs.trading import cc_close_scheduler as cc_close_mod
from cogs.trading import minus3x_live_scheduler as m3x_mod
from cogs.trading import push_engine_ch1 as ch1_mod
from cogs.trading.cc_close_scheduler import CcCloseSchedulerCog
from cogs.trading.minus3x_live_scheduler import Minus3xLiveSchedulerCog
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog, _Tick
from database import push_engine_state as push_state
from database.cache import get_kv_cache
from database.intraday_scanners import set_user_intraday_scanner_setting
from market_analysis.push_engine.silence_gate import SessionContext
from services.calendar_service import calendar_service
from tests.unit.test_push_engine_cc_sell_wiring import (
    CcEnv,
    cc,
    make_tick as cc_make_tick,
    position as cc_position,
)
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A_WIDE,
    INPUTS_C,
    WED,
    Harness,
    M,
    at,
    h,
)
from tests.unit.test_push_engine_dry_run_ch1 import snapshot as ch1_snapshot

__all__ = ["h", "cc"]

ET = ZoneInfo("America/New_York")
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)


def _tick(now_et: datetime) -> _Tick:
    return _Tick(
        now_et=now_et,
        trade_date=now_et.date(),
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


def _stock_row(symbol: str, quantity: float) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quantity": quantity,
        "avg_cost": 100.0,
        "acquired_at": "2026-11-20",
    }


def _insert_trade_call(
    db: Any,
    user_id: int,
    symbol: str,
    expiry: str = "2027-01-15",
    strike: float = 150.0,
) -> None:
    meta = {
        "opt_type": "call",
        "strike": strike,
        "expiry": expiry,
        "entry_price": 2.0,
        "quantity": -1,
    }
    db.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'TRADE', ?)",
        (user_id, symbol, json.dumps(meta)),
    )
    db.commit()


def _insert_holding(
    db: Any,
    user_id: int,
    symbol: str = "SQQQ",
    quantity: float = 100.0,
    acquired_at: str = "2026-12-01",
) -> None:
    meta = {"quantity": quantity, "acquired_at": acquired_at}
    db.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'HOLDING', ?)",
        (user_id, symbol, json.dumps(meta)),
    )
    db.commit()


# ── PushEngineDryRunCog ──────────────────────────────────────────────
async def test_push_engine_run_tick_early_skips_all_13_phases_when_all_disabled(
    h: Harness,
) -> None:
    """所有已註冊使用者皆關閉 push_engine 時，run_tick 應在載入階段前直接略過。"""
    h.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", False)

    phase_names = (
        "_phase_position_sync",
        "_phase_overdue",
        "_phase_stop_touches",
        "_phase_regime",
        "_phase_ch4",
        "_phase_reminder",
        "_phase_execution",
        "_phase_tail",
        "_phase_verify",
        "_phase_ch1",
        "_phase_cc_sell",
        "_phase_opex_archive",
        "_phase_opex_reeval",
    )
    phase_mocks = {
        name: patch.object(PushEngineDryRunCog, name, new_callable=AsyncMock)
        for name in phase_names
    }
    started = {name: p.start() for name, p in phase_mocks.items()}
    try:
        cog = h.new_cog()
        await cog.run_tick(at(WED, 12, 0))
    finally:
        for p in reversed(list(phase_mocks.values())):
            p.stop()

    for name, mock_phase in started.items():
        assert mock_phase.await_count == 0, f"{name} 不應被執行"
    h.mocks["inputs"].assert_not_awaited()
    h.mocks["quote"].assert_not_awaited()


async def test_push_engine_run_tick_empty_user_list_still_fails_closed(
    h: Harness,
) -> None:
    """get_all_user_ids 回空清單時必須維持 fail-closed，不可視為全體停用。"""
    h.inputs = INPUTS_C
    h.user_ids = []
    cog = h.new_cog()

    await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("REGIME") == []
    assert h.log_entries("EXIT") == []

    h.user_ids = [1]
    await cog.run_tick(at(WED, 11, 5))
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["C"]
    assert len(h.log_entries("EXIT")) == 1


async def test_push_engine_run_tick_user_list_error_still_fails_closed(
    h: Harness,
) -> None:
    """讀取使用者清單拋出例外時必須維持 fail-closed，不可視為全體停用。"""
    h.inputs = INPUTS_C
    cog = h.new_cog()
    with patch(f"{M}.get_all_user_ids", side_effect=RuntimeError("db down")):
        await cog.run_tick(at(WED, 11, 0))

    assert h.log_entries("REGIME") == []
    assert h.log_entries("EXIT") == []


async def test_push_engine_stop_touches_skips_disabled_user_price_fetch(
    h: Harness,
) -> None:
    """混合使用者下，STOP 觸價只對開啟 push_engine 的使用者抓取報價與通知。"""
    h.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)
    h.orders = [
        {
            "user_id": 1,
            "symbol": "AAPL",
            "order_type": "STOP",
            "side": "SELL",
            "stop_price": 150.0,
        },
        {
            "user_id": 2,
            "symbol": "NVDA",
            "order_type": "STOP",
            "side": "SELL",
            "stop_price": 120.0,
        },
    ]
    h.prices = {"AAPL": 100.0, "NVDA": 110.0}

    cog = h.new_cog()
    await cog._phase_stop_touches(_tick(at(WED, 12, 0)))

    quoted_symbols = [call.args[0] for call in h.mocks["quote"].await_args_list]
    assert quoted_symbols == ["NVDA"]
    assert [call.args[0] for call in h.mocks["mark_stopout"].await_args_list] == [2]
    assert [call.args[1] for call in h.mocks["notify"].await_args_list] == [2]


async def test_push_engine_reminder_skips_disabled_without_cancelling(
    h: Harness,
) -> None:
    """停用 push_engine 時略過預執行提醒，不改狀態也不取消；重新開啟後可恢復。"""
    h.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)
    h.add_action(
        1,
        user_id=1,
        symbol="NVDA",
        execute=WED,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )
    h.add_action(
        2,
        user_id=2,
        symbol="AMD",
        execute=WED,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )

    cog = h.new_cog()
    await cog._phase_reminder(_tick(at(WED, 9, 55)))

    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
    assert h.actions[2].status == push_state.ACTION_STATUS_REMINDED
    assert [call.args[1] for call in h.mocks["notify"].await_args_list] == [2]

    # 重新開啟後於同一提醒視窗內仍可補送提醒
    set_user_intraday_scanner_setting(1, "push_engine", True)
    await cog._phase_reminder(_tick(at(WED, 9, 56)))
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    assert [call.args[1] for call in h.mocks["notify"].await_args_list] == [2, 1]


async def test_push_engine_execution_skips_disabled_holdings_and_preserves_action(
    h: Harness,
) -> None:
    """停用 push_engine 時執行階段不讀持倉、不改動作狀態，重開後可正常執行。"""
    h.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)
    h.add_action(
        1,
        user_id=1,
        symbol="NVDA",
        execute=WED,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )
    h.add_action(
        2,
        user_id=2,
        symbol="AMD",
        execute=WED,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )
    h.holdings = {
        1: [_stock_row("NVDA", 10.0)],
        2: [_stock_row("AMD", 10.0)],
    }

    holding_reads: list[int] = []
    orig_qty = h._holding_quantities

    def track_qty(user_id: int) -> dict[str, Optional[float]]:
        holding_reads.append(user_id)
        return orig_qty(user_id)

    cog = h.new_cog()
    with patch(f"{M}.get_holding_quantities_strict", side_effect=track_qty):
        await cog._phase_execution(_tick(at(WED, 10, 0)))

    assert holding_reads == [2]
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
    assert h.actions[2].status == push_state.ACTION_STATUS_EXECUTED
    assert [call.args[1] for call in h.mocks["notify"].await_args_list] == [2]

    set_user_intraday_scanner_setting(1, "push_engine", True)
    with patch(f"{M}.get_holding_quantities_strict", side_effect=track_qty):
        await cog._phase_execution(_tick(at(WED, 10, 5)))
    assert 1 in holding_reads
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED


async def test_push_engine_overdue_skips_disabled_user(h: Harness) -> None:
    """逾期排程階段只為開啟 push_engine 的使用者記錄逾期事件。"""
    h.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)
    yesterday = WED - timedelta(days=1)
    h.add_action(1, user_id=1, symbol="SQQQ", execute=yesterday)
    h.add_action(2, user_id=2, symbol="SPXU", execute=yesterday)

    cog = h.new_cog()
    await cog._phase_overdue(_tick(at(WED, 11, 0)))

    overdue_rows = h.log_entries("OVERDUE_ACTION")
    assert [r["user_id"] for r in overdue_rows] == [2]


# ── Ch1DryRunPhases.phase_ch1 ────────────────────────────────────────
async def test_ch1_skips_snapshot_for_symbols_watched_only_by_disabled_users(
    h: Harness,
) -> None:
    """僅由停用 push_engine 使用者追蹤的標的，不得載入快照或流動性。"""
    h.user_ids = [1, 2]
    h.inputs = INPUTS_A_WIDE
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)

    loaded_symbols: list[str] = []

    async def fake_load_snap(
        tick: _Tick, symbol: str, *, include_ch2_inputs: bool = False
    ) -> Any:
        loaded_symbols.append(symbol)
        return ch1_snapshot(symbol, tick.now_et, spot=100.0)

    cog = h.new_cog()
    with (
        patch.object(
            ch1_mod,
            "get_all_watchlist",
            return_value=[(1, "AAPL", None), (2, "NVDA", None)],
        ),
        patch.object(cog._ch1, "_load_snapshot", side_effect=fake_load_snap),
        patch.object(ch1_mod, "load_option_liquidity", AsyncMock(return_value=True)),
        patch.object(cog._ch1, "_emit_preflip_cards", AsyncMock()),
        patch.object(cog._ch1, "_ch1_symbol", AsyncMock()),
    ):
        await cog._phase_ch1(_tick(at(WED, 12, 0)))

    assert loaded_symbols == ["NVDA"]


async def test_ch1_returns_early_when_all_watchers_disabled(h: Harness) -> None:
    """所有自選追蹤者皆停用 push_engine 時，phase_ch1 提早返回不載入任何標的。"""
    h.user_ids = [1]
    h.inputs = INPUTS_A_WIDE
    set_user_intraday_scanner_setting(1, "push_engine", False)

    cog = h.new_cog()
    with (
        patch.object(ch1_mod, "get_all_watchlist", return_value=[(1, "AAPL", None)]),
        patch.object(cog._ch1, "_select_symbols") as select_mock,
        patch.object(cog._ch1, "_load_snapshot", AsyncMock()) as snap_mock,
    ):
        await cog._phase_ch1(_tick(at(WED, 12, 0)))

    select_mock.assert_not_called()
    snap_mock.assert_not_awaited()


# ── CcSellPhase.run ──────────────────────────────────────────────────
async def test_cc_sell_skips_all_disabled_without_regime_or_chain_fetches(
    cc: CcEnv,
) -> None:
    """全體使用者皆停用 push_engine 時，CcSellPhase.run 不查體制也不抓期權鏈。"""
    cc.base.user_ids = [1]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    cog = cc.base.new_cog()

    with (
        patch.object(
            PushEngineDryRunCog, "_live_regime", AsyncMock()
        ) as mock_live_regime,
        patch.object(
            PushEngineDryRunCog, "_regime_inputs", AsyncMock()
        ) as mock_regime_inputs,
    ):
        await cog._phase_cc_sell(cc_make_tick(at(WED, 12, 0)))

    mock_live_regime.assert_not_awaited()
    mock_regime_inputs.assert_not_awaited()
    assert cc.expiry_calls == []
    assert cc.notify_calls() == []


async def test_cc_sell_mixed_users_skips_disabled_without_loading_chains(
    cc: CcEnv,
) -> None:
    """混合使用者下，CcSellPhase.run 只為啟用使用者載入期權鏈與推播。"""
    cc.base.user_ids = [1, 2]
    set_user_intraday_scanner_setting(1, "push_engine", False)
    set_user_intraday_scanner_setting(2, "push_engine", True)
    cc.base.holdings[1] = [_stock_row("AAPL", 200.0)]
    cc.base.holdings[2] = [_stock_row("NVDA", 200.0)]
    cc.base.portfolio[1] = []
    cc.base.portfolio[2] = []
    cc.base.prices["AAPL"] = 99.5
    cc.base.prices["NVDA"] = 99.5

    def positions_for_user(user_id: int, mode: str) -> list[Any]:
        sym = "AAPL" if user_id == 1 else "NVDA"
        return [cc_position(symbol=sym)]

    cog = cc.base.new_cog()
    with patch.object(
        push_state, "get_engine_positions", side_effect=positions_for_user
    ):
        await cog._phase_cc_sell(cc_make_tick(at(WED, 12, 0)))

    assert cc.expiry_calls == ["NVDA"]
    assert [call.args[1] for call in cc.notify_calls()] == [2]


# ── CcCloseSchedulerCog ──────────────────────────────────────────────
async def test_cc_close_scan_skips_quote_and_earnings_for_disabled_user(
    db_conn: Any,
) -> None:
    """停用 cc_close_scheduler 的使用者部位不得觸發報價或財報查詢。"""
    _insert_trade_call(db_conn, 7, "AAPL")
    _insert_trade_call(db_conn, 8, "NVDA")
    set_user_intraday_scanner_setting(7, "cc_close_scheduler", False)
    set_user_intraday_scanner_setting(8, "cc_close_scheduler", True)

    bot = MagicMock()
    bot._is_leader_instance = True
    quote_mock = AsyncMock(return_value={"mid": 1.0, "source": "MID"})
    earnings_mock = AsyncMock(return_value=None)
    notify_mock = AsyncMock(return_value=True)

    with (
        patch("market_analysis.portfolio.get_option_chain_quote", quote_mock),
        patch.object(
            calendar_service, "lookup_next_earnings_date_strict", earnings_mock
        ),
        patch(f"{cc_close_mod.__name__}.notify", notify_mock),
    ):
        cog = CcCloseSchedulerCog(bot)
        await cog._scan(THU)

    quoted_symbols = [call.args[0] for call in quote_mock.await_args_list]
    earnings_symbols = [call.args[0] for call in earnings_mock.await_args_list]
    assert quoted_symbols == ["NVDA"]
    assert earnings_symbols == ["NVDA"]

    actions = push_state.get_actions_for_date(
        "LIVE", FRI.isoformat(), ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
    )
    assert [(a.user_id, a.symbol) for a in actions] == [(8, "NVDA 2027-01-15 C150")]


async def test_cc_close_send_skips_disabled_user_without_cancelling(
    db_conn: Any,
) -> None:
    """停用 cc_close_scheduler 時 _send 不送 DM 也不取消已排程動作，重開後可恢復。"""
    _insert_trade_call(db_conn, 7, "NVDA")
    bot = MagicMock()
    bot._is_leader_instance = True
    quote_mock = AsyncMock(return_value={"mid": 1.0, "source": "MID"})
    earnings_mock = AsyncMock(return_value=None)
    notify_mock = AsyncMock(return_value=True)

    with (
        patch("market_analysis.portfolio.get_option_chain_quote", quote_mock),
        patch.object(
            calendar_service, "lookup_next_earnings_date_strict", earnings_mock
        ),
        patch(f"{cc_close_mod.__name__}.notify", notify_mock),
    ):
        cog = CcCloseSchedulerCog(bot)
        await cog._scan(THU)

        set_user_intraday_scanner_setting(7, "cc_close_scheduler", False)
        await cog._send(FRI, "REMINDER")
        await cog._send(FRI, "EXECUTION")

        notify_mock.assert_not_awaited()
        statuses_paused = [
            a.status
            for a in push_state.get_actions_for_date(
                "LIVE",
                FRI.isoformat(),
                ("PENDING", "REMINDED", "EXECUTED", "CANCELLED"),
            )
        ]
        assert statuses_paused == ["PENDING"]

        set_user_intraday_scanner_setting(7, "cc_close_scheduler", True)
        await cog._send(FRI, "EXECUTION")

    notify_mock.assert_awaited_once()
    statuses_resumed = [
        a.status
        for a in push_state.get_actions_for_date(
            "LIVE", FRI.isoformat(), ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
        )
    ]
    assert statuses_resumed == ["EXECUTED"]


# ── Minus3xLiveSchedulerCog ──────────────────────────────────────────
async def test_minus3x_evaluate_pass_skips_fetches_when_all_disabled(
    db_conn: Any,
) -> None:
    """全體使用者停用 minus3x_live_scheduler 時，不抓體制與動能且不標記完成。"""
    _insert_holding(db_conn, 7, symbol="SQQQ", quantity=100.0)
    set_user_intraday_scanner_setting(7, "minus3x_live_scheduler", False)

    bot = MagicMock()
    bot._is_leader_instance = True
    notify_mock = AsyncMock(return_value=True)
    channel_mock = AsyncMock(return_value=True)
    inputs_mock = AsyncMock(
        return_value=SimpleNamespace(vts_ratio=0.9, spy_spot=500.0, gamma_flip=520.0)
    )
    psq_mock = AsyncMock(
        return_value=({"D": SimpleNamespace(momentum_value=-0.5)}, None)
    )

    with (
        patch(f"{m3x_mod.__name__}.get_all_user_ids", return_value=[7]),
        patch(f"{m3x_mod.__name__}.notify", notify_mock),
        patch(f"{m3x_mod.__name__}.is_channel_enabled", channel_mock),
        patch(f"{m3x_mod.__name__}.get_market_regime_inputs", inputs_mock),
        patch(f"{m3x_mod.__name__}.fetch_psq_matrix", psq_mock),
        patch(f"{m3x_mod.__name__}.is_memory_safe", return_value=True),
    ):
        cog = Minus3xLiveSchedulerCog(bot)
        await cog.run_tick(datetime(2026, 12, 3, 15, 30, tzinfo=ET))
        await cog.run_tick(datetime(2026, 12, 3, 16, 15, tzinfo=ET))

        inputs_mock.assert_not_awaited()
        psq_mock.assert_not_awaited()
        notify_mock.assert_not_awaited()
        assert not cog._node_done("TAIL", THU)
        assert not cog._node_done("VERIFY", THU)
        raw_state = get_kv_cache(m3x_mod.STATE_KEY)
        assert not (
            isinstance(raw_state, dict)
            and raw_state.get("days", {}).get(THU.isoformat(), {}).get("complete")
        )

        # 同日重新開啟後，於同一盤後視窗仍可恢復評估並排程
        set_user_intraday_scanner_setting(7, "minus3x_live_scheduler", True)
        await cog.run_tick(datetime(2026, 12, 3, 16, 16, tzinfo=ET))

    inputs_mock.assert_awaited()
    psq_mock.assert_awaited()
    actions = push_state.get_actions_for_date(
        "LIVE", FRI.isoformat(), ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
    )
    assert [a.status for a in actions] == ["PENDING"]


async def test_minus3x_handle_one_skips_disabled_user_without_mutating_status(
    db_conn: Any,
) -> None:
    """停用 minus3x_live_scheduler 時 _handle_one 不送 DM 也不改排程狀態，重開後恢復。"""
    _insert_holding(db_conn, 7, symbol="SQQQ", quantity=100.0)
    assert await push_state.schedule_action(
        7,
        "LIVE",
        "SQQQ",
        push_state.ACTION_MINUS3X_LIQUIDATE,
        "VTS 0.90 < 1.00",
        THU.isoformat(),
        FRI.isoformat(),
    )
    set_user_intraday_scanner_setting(7, "minus3x_live_scheduler", False)

    bot = MagicMock()
    bot._is_leader_instance = True
    notify_mock = AsyncMock(return_value=True)
    channel_mock = AsyncMock(return_value=True)
    inputs_mock = AsyncMock(
        return_value=SimpleNamespace(vts_ratio=1.2, spy_spot=500.0, gamma_flip=520.0)
    )
    psq_mock = AsyncMock(
        return_value=({"D": SimpleNamespace(momentum_value=-0.5)}, None)
    )

    with (
        patch(f"{m3x_mod.__name__}.get_all_user_ids", return_value=[7]),
        patch(f"{m3x_mod.__name__}.notify", notify_mock),
        patch(f"{m3x_mod.__name__}.is_channel_enabled", channel_mock),
        patch(f"{m3x_mod.__name__}.get_market_regime_inputs", inputs_mock),
        patch(f"{m3x_mod.__name__}.fetch_psq_matrix", psq_mock),
        patch(f"{m3x_mod.__name__}.is_memory_safe", return_value=True),
    ):
        cog = Minus3xLiveSchedulerCog(bot)
        await cog.run_tick(datetime(2026, 12, 4, 9, 55, tzinfo=ET))
        await cog.run_tick(datetime(2026, 12, 4, 10, 0, tzinfo=ET))

        notify_mock.assert_not_awaited()
        paused = push_state.get_actions_for_date(
            "LIVE", FRI.isoformat(), ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
        )
        assert [a.status for a in paused] == ["PENDING"]

        set_user_intraday_scanner_setting(7, "minus3x_live_scheduler", True)
        await cog.run_tick(datetime(2026, 12, 4, 10, 1, tzinfo=ET))

    notify_mock.assert_awaited_once()
    resumed = push_state.get_actions_for_date(
        "LIVE", FRI.isoformat(), ("PENDING", "REMINDED", "EXECUTED", "CANCELLED")
    )
    assert [a.status for a in resumed] == ["EXECUTED"]
