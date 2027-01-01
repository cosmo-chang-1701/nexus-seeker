"""單元測試：推播引擎乾跑 Cog (cogs/trading/push_engine_dry_run.py)。

所有資料來源皆以 mock 取代；時段、半日市與 DST 則使用真實 NYSE 行事曆（離線可算）。
每個邊界都成對測「恰好等於」與「剛好不足」，且確認該案例是由預期規則決定。
"""

from __future__ import annotations

import ast
import json
import logging
import math
import pathlib
from collections.abc import Generator, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from cogs.embed_builders._core import NexusEmbed
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from market_analysis.push_engine.tier2_signal import Tier2DailyBars
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.push_engine.card_payload import (
    CardRefused,
    build_schedule_card,
)
from market_analysis.push_engine.silence_gate import (
    CooldownRecord,
    SignalRequest,
)

from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)
from services.core_rotation_service import CoreRotationDecision
from services.dte5_wall_service import EntryWall

ET = ZoneInfo("America/New_York")
WED = date(2026, 12, 2)  # 一般交易日（冬令）
M = "cogs.trading.push_engine_dry_run"
CR = "cogs.trading.push_engine_core_rotation"


def at(d: date, hour: int, minute: int, second: int = 0, tz: Any = ET) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=tz)


def regime_inputs(
    spot: Optional[float] = 505.0,
    flip: Optional[float] = 500.0,
    vix: Optional[float] = 18.0,
    vts: Optional[float] = 0.9,
) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="X",
        vix=vix,
        vts_ratio=vts,
        spy_spot=spot,
        gamma_flip=flip,
        computed_at=0.0,
    )


# 體制 A（緩衝 +1%，未達 CC 解鎖的 +1.5%）／ 體制 A 解鎖（+2%）／ 體制 C ／ 體制 B
INPUTS_A = regime_inputs(505.0, 500.0)
INPUTS_A_WIDE = regime_inputs(510.0, 500.0)
INPUTS_C = regime_inputs(480.0, 500.0, vix=25.0, vts=1.1)
INPUTS_B = regime_inputs(497.0, 500.0, vix=18.0, vts=0.9)


_REAL_KV_GET = mod.get_kv_cache_or_raise


class Harness:
    """把所有外部依賴換成 mock，並用記憶體模擬日誌／排程動作／UNIQUE 約束。"""

    def __init__(self) -> None:
        self.bot = MagicMock()
        self.bot._is_leader_instance = True
        self.inputs: Optional[MarketRegimeInputs] = INPUTS_A
        self.unlock_allowed: Any = True
        self.orders: list[dict[str, Any]] = []
        self.holdings: dict[int, Any] = {}
        self.portfolio: dict[int, Any] = {}
        self.user_ids: list[int] = [1]
        self.prices: dict[str, float] = {}
        self.momentum: Optional[float] = -1.0
        self.stopout: Any = False
        self.cooldowns: dict[str, push_state.CooldownEntry] = {}
        self.actions: dict[int, push_state.ScheduledAction] = {}
        self.scheduled_keys: set[tuple[int, str, str, str]] = set()
        self.db_rows: list[dict[str, Any]] = []
        self.delivered: set[str] = set()
        self.month_known = True
        self.holding_days: Optional[int] = 2
        # 日線 ATR(1D)：預設小到讓保本閘門放行，各測試需要時覆寫
        self.atr: Any = 2.0
        self.mocks: dict[str, Any] = {}

    # ── 日誌 ──
    def log_entries(self, kind: Optional[str] = None) -> list[dict[str, Any]]:
        rows = [r for r in self.db_rows if kind is None or r["event_kind"] == kind]
        return rows

    def add_action(
        self,
        action_id: int,
        user_id: int = 1,
        symbol: str = "SQQQ",
        execute: date = WED,
        status: str = push_state.ACTION_STATUS_PENDING,
        kind: str = push_state.ACTION_MINUS3X_LIQUIDATE,
    ) -> None:
        self.actions[action_id] = push_state.ScheduledAction(
            id=action_id,
            user_id=user_id,
            symbol=symbol,
            action_kind=kind,
            reason="測試原因",
            created_trade_date="2026-12-01",
            execute_trade_date=execute.isoformat(),
            status=status,
        )

    def new_cog(self) -> PushEngineDryRunCog:
        return PushEngineDryRunCog(self.bot)

    # ── 被 patch 的實作 ──
    def _get_actions(
        self, mode: str, day: str, statuses: Any = ("PENDING",)
    ) -> list[push_state.ScheduledAction]:
        return [
            a
            for a in sorted(self.actions.values(), key=lambda a: a.id)
            if a.execute_trade_date == day and a.status in statuses
        ]

    def _open_before(
        self, mode: str, kind: str, before: str
    ) -> list[push_state.ScheduledAction]:
        return [
            a
            for a in sorted(self.actions.values(), key=lambda a: a.id)
            if a.action_kind == kind
            and a.execute_trade_date < before
            and a.status in ("PENDING", "REMINDED")
        ]

    async def _update_status(self, action_id: int, status: str) -> int:
        old = self.actions.get(action_id)
        if old is None:
            return 0
        self.actions[action_id] = push_state.ScheduledAction(
            old.id,
            old.user_id,
            old.symbol,
            old.action_kind,
            old.reason,
            old.created_trade_date,
            old.execute_trade_date,
            status,
        )
        return 1

    async def _schedule(
        self,
        user_id: int,
        mode: str,
        symbol: str,
        kind: str,
        reason: Optional[str],
        created: str,
        execute: str,
    ) -> bool:
        key = (user_id, symbol.upper(), kind, execute)
        if key in self.scheduled_keys:
            return False
        self.scheduled_keys.add(key)
        return True

    def _kv_get(self, key: str) -> Any:
        if key.startswith("push_live_"):
            return True if key in self.delivered else None
        return _REAL_KV_GET(key)

    async def _log(self, entry: push_state.DryRunLogEntry) -> bool:
        payload = (
            json.loads(json.dumps(entry.payload, allow_nan=False))
            if entry.payload
            else None
        )
        self.db_rows.append(
            {
                "id": len(self.db_rows) + 1,
                "user_id": entry.user_id,
                "trade_date": entry.trade_date,
                "event_kind": entry.event_kind,
                "channel": entry.channel,
                "symbol": entry.symbol.upper() if entry.symbol else None,
                "priority": entry.priority,
                "regime": entry.regime,
                "verdict": entry.verdict,
                "reasons": list(entry.reasons),
                "payload": payload,
            }
        )
        return True

    def _get_log(
        self,
        trade_date: str,
        user_id: Optional[int] = None,
        limit: int = 200,
        event_kinds: Optional[Sequence[str]] = None,
    ) -> list[dict[str, Any]]:
        if event_kinds is not None and not event_kinds:
            return []
        kinds = set(event_kinds) if event_kinds is not None else None
        rows = [
            r
            for r in self.db_rows
            if r["trade_date"] == trade_date
            and (user_id is None or r["user_id"] == user_id)
            and (kinds is None or r["event_kind"] in kinds)
        ]
        return list(reversed(rows))[:limit]

    def _get_cooldown(self, user_id: int, mode: str, key: str) -> Any:
        return self.cooldowns.get(key)

    def _get_daily(self, user_id: int, mode: str, day: str) -> Any:
        if isinstance(self.stopout, Exception):
            raise self.stopout
        return push_state.DailyState(day, 0, self.stopout)

    def _get_stopout_any_mode(self, user_id: int, day: str) -> Any:
        if isinstance(self.stopout, Exception):
            raise self.stopout
        return self.stopout

    def _holdings(self, user_id: int) -> Any:
        value = self.holdings.get(user_id, [])
        if isinstance(value, Exception):
            raise value
        return value

    def _holding_quantities(self, user_id: int) -> dict[str, Optional[float]]:
        """嚴格讀取替身：缺值或非有限數值為 None（與正式實作一致）。"""
        rows = self._holdings(user_id)
        result: dict[str, Optional[float]] = {}
        for row in rows:
            qty = row.get("quantity")
            ok = (
                isinstance(qty, (int, float))
                and not isinstance(qty, bool)
                and math.isfinite(qty)
            )
            result[str(row["symbol"]).upper()] = float(qty) if ok else None
        return result

    def _portfolio(self, user_id: int) -> Any:
        value = self.portfolio.get(user_id, [])
        if isinstance(value, Exception):
            raise value
        return value

    async def _atr_1d(self, symbol: str) -> float:
        if isinstance(self.atr, Exception):
            raise self.atr
        return float(self.atr)

    async def _quote(self, symbol: str) -> dict[str, float]:
        return {"c": self.prices.get(symbol.upper(), 0.0)}

    async def _psq(self, symbol: str) -> Any:
        if self.momentum is None:
            return ({}, None)
        return ({"D": SimpleNamespace(momentum_value=self.momentum)}, None)

    async def _inputs(self) -> Optional[MarketRegimeInputs]:
        return self.inputs

    async def _unlock(self) -> Any:
        if isinstance(self.unlock_allowed, Exception):
            raise self.unlock_allowed
        return self.unlock_allowed

    def _month_status(self, key: str) -> Any:
        return {"month_key": key} if self.month_known else None

    def _holding_days(self, acquired: Any, trade_date: date) -> Optional[int]:
        return self.holding_days


_REAL_POSITION_SYNC = PushEngineDryRunCog._phase_position_sync

# 遠低於各測試現價的平盤日線：日線 EMA 出場一律「未跌破」
QUIET_DAILY_BARS = Tier2DailyBars(
    dates=tuple(WED - timedelta(days=i) for i in range(80, 0, -1)),
    closes=(1.0,) * 80,
    lows=(1.0,) * 80,
)


async def _noop_position_sync(self: Any, tick: Any) -> None:
    return None


@pytest.fixture
def h() -> Generator[Harness, None, None]:
    harness = Harness()
    notify_mock = AsyncMock(return_value=True)
    patches: list[Any] = [
        patch(f"{M}.is_memory_safe", return_value=True),
        patch(f"{M}.get_market_regime_inputs", side_effect=harness._inputs),
        patch(f"{M}.is_covered_call_unlock_allowed", side_effect=harness._unlock),
        patch(f"{M}.get_all_active_orders", side_effect=lambda: harness.orders),
        patch(f"{M}.get_user_holdings", side_effect=harness._holdings),
        patch(f"{M}.get_user_portfolio", side_effect=harness._portfolio),
        patch(f"{M}.get_all_user_ids", side_effect=lambda: harness.user_ids),
        patch(f"{M}.get_quote", side_effect=harness._quote),
        patch(f"{M}.fetch_psq_matrix", side_effect=harness._psq),
        patch(f"{M}.read_macro_events_between", return_value=[]),
        patch(f"{M}.get_macro_month_status", side_effect=harness._month_status),
        patch(f"{M}._holding_trading_days", side_effect=harness._holding_days),
        patch.object(push_state, "get_daily_state", side_effect=harness._get_daily),
        patch.object(push_state, "get_cooldown", side_effect=harness._get_cooldown),
        patch.object(
            push_state, "get_actions_for_date", side_effect=harness._get_actions
        ),
        patch.object(push_state, "get_dry_run_log", side_effect=harness._get_log),
        patch.object(push_state, "log_dry_run", side_effect=harness._log),
        patch.object(
            push_state, "update_action_status", side_effect=harness._update_status
        ),
        patch.object(push_state, "schedule_action", side_effect=harness._schedule),
        patch.object(push_state, "mark_long_stopout", new_callable=AsyncMock),
        patch.object(
            push_state,
            "claim_active_trade",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(push_state, "release_active_trade", new_callable=AsyncMock),
        patch.object(push_state, "set_cooldown", new_callable=AsyncMock),
        patch("cogs.trading.push_engine_ch1.get_all_watchlist", return_value=[]),
        patch("services.mdd_guard_service.is_red_lockout_active", return_value=False),
        patch(
            f"{M}.get_holding_quantities_strict",
            side_effect=harness._holding_quantities,
        ),
        # 預設無 NAV：低風險保留例外不成立，既有尾盤測試維持 P0
        patch(
            f"{M}.load_account_snapshot",
            new=AsyncMock(return_value=SimpleNamespace(nav=None)),
        ),
        patch.object(
            push_state,
            "has_long_stopout_any_mode",
            side_effect=harness._get_stopout_any_mode,
        ),
        # 持倉同步另有專屬測試；此處不讓它依登記持股清掉直接植入的引擎持倉
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _noop_position_sync),
        patch(f"{M}.fetch_atr_1d", side_effect=harness._atr_1d),
        # 保本鎖的 DTE>=5 牆位預設缺值：沿用既有牆位行為，且不讀期權鏈
        patch(
            f"{M}.load_entry_call_wall",
            new=AsyncMock(return_value=EntryWall("MISSING")),
        ),
        patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            new=AsyncMock(return_value=None),
        ),
        patch(
            f"{M}.load_tier2_daily_bars",
            new=AsyncMock(return_value=QUIET_DAILY_BARS),
        ),
        # 核心輪動階段：不得碰帳戶快照；與本 Cog 共用同一個 notify 替身
        patch(f"{CR}.is_channel_enabled", new=AsyncMock(return_value=True)),
        patch(f"{CR}.notify", new=notify_mock),
        patch(f"{M}.save_regime_intraday_c", new_callable=AsyncMock),
        patch(f"{CR}.load_rotation_market_context", new_callable=AsyncMock),
        patch(
            f"{CR}.decide_core_rotation",
            new=AsyncMock(
                return_value=CoreRotationDecision(
                    "NO_ACTION", None, None, None, None, ()
                )
            ),
        ),
        patch(f"{M}.notify", new=notify_mock),
    ]
    # 去重鍵讀取放在最後啟動（不影響上面的索引）
    kv_patch = patch(f"{M}.get_kv_cache_or_raise", side_effect=harness._kv_get)
    overdue_patch = patch.object(
        push_state, "get_open_actions_before", side_effect=harness._open_before
    )
    started: list[Any] = []
    try:
        started = [p.start() for p in patches]
        kv_patch.start()
        overdue_patch.start()
        notify = started[-1]

        def _deliver(*args: Any, **kwargs: Any) -> Any:
            # 比照正式 notify：入列成功才寫持久去重鍵
            if notify.return_value is True and kwargs.get("dedup_key"):
                harness.delivered.add(kwargs["dedup_key"])
            return DEFAULT

        notify.side_effect = _deliver
        harness.mocks = {
            "inputs": started[1],
            "unlock": started[2],
            "orders": started[3],
            "holdings": started[4],
            "quote": started[7],
            "mark_stopout": started[19],
            "claim": started[20],
            "release": started[21],
            "set_cooldown": started[22],
            "schedule": started[18],
            "update_status": started[17],
            "memory": started[0],
            "save_c": started[-4],
            "rotation_market": started[-3],
            "decide": started[-2],
            "notify": started[-1],
        }
        yield harness
    finally:
        overdue_patch.stop()
        kv_patch.stop()
        for p in reversed(patches[: len(started)]):
            p.stop()


def assert_only_dry_run_modes(h: Harness) -> None:
    """所有帶 mode 的寫入呼叫都必須是乾跑模式。"""
    for call in h.mocks["mark_stopout"].call_args_list:
        assert call.args[1] == push_state.MODE_DRY_RUN
    for call in h.mocks["claim"].call_args_list:
        assert call.args[1] == push_state.MODE_DRY_RUN
    for call in h.mocks["set_cooldown"].call_args_list:
        assert call.args[1] == push_state.MODE_DRY_RUN
    for call in h.mocks["schedule"].call_args_list:
        assert call.args[1] == push_state.MODE_DRY_RUN


def regime_c_rows(h: Harness) -> list[dict[str, Any]]:
    """體制 C 分派的 EXIT 列（排除停損鎖 P0 卡的 EXIT 列）。"""
    return [r for r in h.log_entries("EXIT") if r["channel"] == mod.CHANNEL_REGIME_C]


def minus3x_row(symbol: str = "SQQQ", qty: Any = 100.0) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quantity": qty,
        "avg_cost": 20.0,
        "acquired_at": "2026-11-30",
    }


def stock_row(symbol: str, qty: Any, cost: Any = 100.0) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quantity": qty,
        "avg_cost": cost,
        "acquired_at": "2026-01-02",
    }


# ════════════════════════════════════════════════════════════════════
# 守衛與 no-op
# ════════════════════════════════════════════════════════════════════
async def test_dry_run_log_always_written(h: Harness) -> None:
    """日誌沒有開關：一輪 tick 即寫入 REGIME 列，即時推播照常。"""
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert h.log_entries("REGIME")
    assert regime_c_rows(h)
    h.mocks["notify"].assert_awaited_once()
    assert h.mocks["notify"].await_args.args[2] == "push_engine_p0_risk"


async def test_log_write_failure_does_not_block_push(h: Harness) -> None:
    """日誌寫入失敗不阻擋推播，同一實例下一輪也不重送。"""
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    with patch.object(push_state, "log_dry_run", new=AsyncMock(return_value=False)):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
    assert h.db_rows == []
    h.mocks["notify"].assert_awaited_once()


async def test_non_leader_is_noop(h: Harness) -> None:
    h.bot._is_leader_instance = False
    await h.new_cog().run_tick(at(WED, 15, 30))
    h.mocks["inputs"].assert_not_called()
    assert h.db_rows == []


async def test_non_leader_missing_attribute_is_noop(h: Harness) -> None:
    bot = SimpleNamespace()  # 沒有 _is_leader_instance 屬性
    await PushEngineDryRunCog(bot).run_tick(at(WED, 15, 30))
    h.mocks["inputs"].assert_not_called()


async def test_memory_unsafe_is_noop(h: Harness) -> None:
    h.mocks["memory"].return_value = False
    await h.new_cog().run_tick(at(WED, 15, 30))
    h.mocks["inputs"].assert_not_called()
    assert h.db_rows == []


@pytest.mark.parametrize(
    "day", [date(2026, 12, 5), date(2026, 12, 6), date(2026, 11, 26)]
)
async def test_non_trading_day_is_noop(h: Harness, day: date) -> None:
    """週六、週日與感恩節都不評估任何節點。"""
    h.add_action(1, execute=day)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    for hh, mm in ((9, 55), (10, 0), (12, 30), (15, 30), (16, 15)):
        await cog.run_tick(at(day, hh, mm, 1))
    h.mocks["inputs"].assert_not_called()
    assert h.db_rows == []
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING


async def test_naive_datetime_is_rejected(h: Harness) -> None:
    with pytest.raises(ValueError):
        await h.new_cog().run_tick(datetime(2026, 12, 2, 10, 0))


# ════════════════════════════════════════════════════════════════════
# 體制輪詢與轉入 C
# ════════════════════════════════════════════════════════════════════
async def test_regime_a_to_a_logs_once_only(h: Harness) -> None:
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(WED, 11, 5))
    await cog.run_tick(at(WED, 11, 10))
    regimes = h.log_entries("REGIME")
    assert len(regimes) == 1
    assert regimes[0]["user_id"] is None and regimes[0]["verdict"] == "INFO"
    assert regimes[0]["regime"] == "A"
    assert h.log_entries("EXIT") == []


async def test_regime_a_to_c_logs_and_dispatches_p0_exit(h: Harness) -> None:
    h.user_ids = [1, 2]
    h.holdings[1] = [stock_row("AAPL", 150.0)]
    h.portfolio[1] = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 5))
    exits = h.log_entries("EXIT")
    assert sorted(r["user_id"] for r in exits) == [1, 2]
    for row in exits:
        assert row["priority"] == "P0" and row["verdict"] == "WOULD_PUSH"
        assert row["channel"] == mod.CHANNEL_REGIME_C
        assert row["payload"]["tier"] == "P0"
    regimes = h.log_entries("REGIME")
    assert [r["regime"] for r in regimes] == ["A", "C"]
    # REGIME 列最後才寫入（在所有分派列之後）
    assert regimes[-1]["id"] > max(r["id"] for r in exits)
    # C → C 不再分派
    await cog.run_tick(at(WED, 11, 10))
    assert len(h.log_entries("EXIT")) == 2
    assert_only_dry_run_modes(h)


_SHORT_CALL = [(1, "AAPL", "call", 200.0, "2027-01-15", 1.0, -1.0, 100.0, 0, 0, 0, "X")]


@pytest.mark.parametrize(
    "branch,holdings,portfolio,stopout,has_red_line",
    [
        # 每個分支的紅字都必須渲染（含 BLOCKED_STOPOUT）
        ("BLOCKED_STOPOUT", [stock_row("AAPL", 150.0)], _SHORT_CALL, True, True),
        ("ODD_LOT_ONLY", [stock_row("AAPL", float("nan"))], _SHORT_CALL, False, True),
        ("CORE_HEDGE", [stock_row("AAPL", 150.0)], _SHORT_CALL, False, True),
        # 反向案例：核心持倉確認沒有 CC → 不得出現紅字
        ("CORE_HEDGE", [stock_row("AAPL", 150.0)], [], False, False),
        ("BLOCKED_STOPOUT", [stock_row("AAPL", 150.0)], [], True, False),
        ("NO_LONG", [], [], False, False),
    ],
)
async def test_regime_c_dispatch_red_line_per_branch(
    h: Harness,
    branch: str,
    holdings: list[Any],
    portfolio: list[Any],
    stopout: bool,
    has_red_line: bool,
) -> None:
    h.holdings[1] = holdings
    h.portfolio[1] = portfolio
    h.stopout = stopout
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = regime_c_rows(h)[0]
    assert branch in " ".join(row["reasons"])
    assert (row["payload"]["red_line"] is not None) is has_red_line


async def test_regime_c_unparsable_portfolio_row_keeps_red_line(h: Harness) -> None:
    """期權部位有無法解析的列：CC 狀態視為未知，核心持倉仍要紅字。"""
    h.holdings[1] = [stock_row("AAPL", 150.0)]
    h.portfolio[1] = [(1, "AAPL")]
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert h.log_entries("EXIT")[0]["payload"]["red_line"] is not None


async def test_regime_c_card_recommends_no_minus3x(h: Harness) -> None:
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    payload = h.log_entries("EXIT")[0]["payload"]
    assert any("不得加碼" in line for line in payload["lines"])
    assert not any("NAV" in line for line in payload["lines"])


async def test_regime_c_stopout_unknown_blocks_and_keeps_red_line(h: Harness) -> None:
    h.holdings[1] = [stock_row("AAPL", 150.0)]
    h.portfolio[1] = [
        (1, "AAPL", "call", 200.0, "2027-01-15", 1.0, -1.0, 100.0, 0, 0, 0, "X")
    ]
    h.stopout = RuntimeError("db down")  # 讀不到停損旗標 → 視為已停損
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "BLOCKED_STOPOUT" in " ".join(row["reasons"])
    assert row["payload"]["red_line"] is not None


async def test_regime_c_unreadable_holdings_fail_closed(h: Harness) -> None:
    """持倉讀不到：走資料未知分支、禁 −3x，且紅字不得漏。"""
    h.holdings[1] = RuntimeError("boom")
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "ODD_LOT_ONLY" in " ".join(row["reasons"])
    assert any("資料未知" in line for line in row["payload"]["lines"])
    assert row["payload"]["red_line"] is not None


async def test_regime_c_no_long_when_no_holdings_and_stopout_false(
    h: Harness,
) -> None:
    h.holdings[1] = [stock_row("BOXX", 500.0, 110.0)]  # BOXX 不算核心持倉
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "NO_LONG" in " ".join(row["reasons"])
    assert row["payload"]["red_line"] is None


async def test_regime_c_cc_flag_from_short_call_rows(h: Harness) -> None:
    """有 short call 的核心持倉仍要紅字（須先平倉買回）；NaN 股數視為未知。"""
    h.holdings[1] = [stock_row("AAPL", 100.0)]
    h.portfolio[1] = [
        (1, "AAPL", "call", 200.0, "2027-01-15", 1.0, -1.0, 100.0, 0, 0, 0, "X")
    ]
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "CORE_HEDGE" in " ".join(row["reasons"])
    assert row["payload"]["red_line"] is not None
    assert any("不得加碼" in line for line in row["payload"]["lines"])


async def test_regime_c_nan_shares_is_unknown_not_zero(h: Harness) -> None:
    h.holdings[1] = [stock_row("AAPL", float("nan"))]
    h.portfolio[1] = [
        (1, "AAPL", "call", 200.0, "2027-01-15", 1.0, -1.0, 100.0, 0, 0, 0, "X")
    ]
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("EXIT")[0]
    assert "ODD_LOT_ONLY" in " ".join(row["reasons"])
    assert row["payload"]["red_line"] is not None


async def test_regime_restart_seeds_from_log_without_duplicate(h: Harness) -> None:
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    assert len(h.log_entries("REGIME")) == 1
    restarted = h.new_cog()  # 模擬重啟：記憶體狀態消失，日誌仍在
    await restarted.run_tick(at(WED, 11, 5))
    assert len(h.log_entries("REGIME")) == 1


async def test_regime_restart_in_c_does_not_redispatch(h: Harness) -> None:
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert len(h.log_entries("EXIT")) == 1
    await h.new_cog().run_tick(at(WED, 11, 5))
    assert len(h.log_entries("EXIT")) == 1
    assert len(h.log_entries("REGIME")) == 1


async def test_regime_crash_between_dispatch_and_regime_row_skips_done_users(
    h: Harness,
) -> None:
    """分派寫到一半崩潰（沒有 C 的 REGIME 列）：重啟後只補派尚未處理的使用者。"""
    h.user_ids = [1, 2]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))  # A，寫入 REGIME(A)
    h.inputs = INPUTS_C
    original = cog._dispatch_regime_c_user
    calls: list[int] = []

    async def flaky(tick: Any, user_id: int) -> None:
        calls.append(user_id)
        if user_id == 2:
            raise RuntimeError("第二位失敗")
        await original(tick, user_id)

    with patch.object(cog, "_dispatch_regime_c_user", side_effect=flaky):
        await cog.run_tick(at(WED, 11, 5))
    assert [r["user_id"] for r in h.log_entries("EXIT")] == [1]
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["A"]  # 失敗 → 不寫 C 的列
    restarted = h.new_cog()
    await restarted.run_tick(at(WED, 11, 10))
    assert sorted(r["user_id"] for r in h.log_entries("EXIT")) == [1, 2]
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["A", "C"]


async def test_regime_unlock_change_is_logged(h: Harness) -> None:
    cog = h.new_cog()
    h.inputs = INPUTS_A  # 緩衝 +1%：未達 +1.5%，不解鎖
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_A_WIDE  # 緩衝 +2%，CC 未被擋 → 解鎖
    await cog.run_tick(at(WED, 11, 5))
    regimes = h.log_entries("REGIME")
    assert [r["payload"]["unlock_full_cc"] for r in regimes] == [False, True]


async def test_regime_unlock_unknown_is_treated_as_blocked(h: Harness) -> None:
    h.unlock_allowed = RuntimeError("macro down")
    h.inputs = INPUTS_A_WIDE
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert h.log_entries("REGIME")[0]["payload"]["unlock_full_cc"] is False


async def test_cc_unlock_cached_for_thirty_minutes(h: Harness) -> None:
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(WED, 11, 29, 59))
    assert h.mocks["unlock"].call_count == 1
    await cog.run_tick(at(WED, 11, 30, 0))  # 恰好 30 分鐘：快取失效
    assert h.mocks["unlock"].call_count == 2


async def test_regime_nan_inputs_route_unknown_and_payload_is_json_safe(
    h: Harness,
) -> None:
    h.inputs = regime_inputs(float("nan"), float("inf"), float("nan"), float("nan"))
    await h.new_cog().run_tick(at(WED, 11, 0))
    row = h.log_entries("REGIME")[0]
    assert row["regime"] == "UNKNOWN"
    assert row["payload"]["spot"] is None and row["payload"]["gamma_flip"] is None
    assert row["payload"]["vix"] is None


async def test_regime_inputs_none_routes_unknown(h: Harness) -> None:
    h.inputs = None
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert h.log_entries("REGIME")[0]["regime"] == "UNKNOWN"
    assert h.log_entries("EXIT") == []


async def test_regime_only_polled_inside_regular_session(h: Harness) -> None:
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 29, 59))
    assert h.log_entries("REGIME") == []
    await cog.run_tick(at(WED, 9, 30, 0))
    assert len(h.log_entries("REGIME")) == 1


async def test_regime_not_polled_at_or_after_close(h: Harness) -> None:
    cog = h.new_cog()
    await cog.run_tick(at(WED, 16, 0, 0))  # 收盤時刻（不含）
    assert h.log_entries("REGIME") == []


async def test_regime_half_day_stops_polling_at_one_pm(h: Harness) -> None:
    half = date(2026, 11, 27)
    cog = h.new_cog()
    await cog.run_tick(at(half, 12, 59, 59))
    assert len(h.log_entries("REGIME")) == 1
    h.inputs = INPUTS_B
    await cog.run_tick(at(half, 13, 0, 0))
    assert len(h.log_entries("REGIME")) == 1  # 13:00 已收盤，不再輪詢


# ════════════════════════════════════════════════════════════════════
# 09:55／10:00 節點與 15 分鐘寬限
# ════════════════════════════════════════════════════════════════════
async def test_nodes_fire_once_at_boundary_ticks(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 54, 59))
    assert h.log_entries("REMINDER") == []
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
    await cog.run_tick(at(WED, 10, 0, 1))
    assert len(h.log_entries("REMINDER")) == 1
    assert len(h.log_entries("EXECUTION")) == 1
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    h.mocks["claim"].assert_not_awaited()  # 熔斷額度只計新倉
    await cog.run_tick(at(WED, 10, 5, 1))
    assert len(h.log_entries("REMINDER")) == 1
    assert len(h.log_entries("EXECUTION")) == 1
    h.mocks["claim"].assert_not_awaited()
    assert_only_dry_run_modes(h)


async def test_reminder_exact_start_fires_and_execution_waits(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 55, 0))  # 恰好等於 09:55
    assert len(h.log_entries("REMINDER")) == 1
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    assert h.log_entries("EXECUTION") == []
    await cog.run_tick(at(WED, 9, 59, 59))  # 剛好不足 10:00
    assert h.log_entries("EXECUTION") == []
    await cog.run_tick(at(WED, 10, 0, 0))  # 恰好等於 10:00
    assert len(h.log_entries("EXECUTION")) == 1
    assert len(h.log_entries("REMINDER")) == 1


async def test_grace_missed_ticks_catch_up_once_in_order(h: Harness) -> None:
    """09:55 與 10:00 的 tick 都漏掉：首個 tick（10:03）補跑提醒再執行，各一次。"""
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 3, 0))
    reminder = h.log_entries("REMINDER")
    execution = h.log_entries("EXECUTION")
    assert len(reminder) == 1 and len(execution) == 1
    assert reminder[0]["id"] < execution[0]["id"]
    await cog.run_tick(at(WED, 10, 8, 0))
    assert len(h.log_entries("REMINDER")) == 1 and len(h.log_entries("EXECUTION")) == 1


async def test_grace_reminder_window_ends_at_ten_ten(h: Harness) -> None:
    """提醒寬限到 10:10（不含）：10:09:59 補跑、10:10:00 不再補提醒（只剩執行）。"""
    h.add_action(1)
    h.add_action(2, symbol="SOXS")
    h.holdings[1] = [minus3x_row(), minus3x_row("SOXS")]
    late = h.new_cog()
    await late.run_tick(at(WED, 10, 9, 59))
    assert len(h.log_entries("REMINDER")) == 2

    h2 = h.new_cog()
    h.db_rows.clear()
    h.add_action(1)
    h.add_action(2, symbol="SOXS")
    await h2.run_tick(at(WED, 10, 10, 0))
    assert h.log_entries("REMINDER") == []  # 提醒視窗已結束
    assert len(h.log_entries("EXECUTION")) == 2  # 執行仍在寬限內


async def test_grace_execution_window_ends_at_ten_twenty(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 20, 0))  # 恰好等於寬限終點：已過期
    assert h.log_entries("EXECUTION") == []
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
    await cog.run_tick(at(WED, 10, 19, 59))  # 剛好未過期
    assert len(h.log_entries("EXECUTION")) == 1


async def test_reminder_restart_does_not_repeat_for_already_reminded(
    h: Harness,
) -> None:
    h.add_action(1, status=push_state.ACTION_STATUS_REMINDED)
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(WED, 9, 56))
    assert h.log_entries("REMINDER") == []
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED


async def test_execution_restart_does_not_repeat_executed(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    await h.new_cog().run_tick(at(WED, 10, 5, 1))  # 重啟後的新實例
    assert len(h.log_entries("EXECUTION")) == 1
    h.mocks["claim"].assert_not_awaited()


async def test_scheduled_exits_never_consume_circuit_breaker(h: Harness) -> None:
    """熔斷額度只計新倉：−3x 清倉與通道 4 時間停損執行後都不遞增計數。"""
    h.add_action(1)
    h.add_action(2, symbol="NVDA", kind=push_state.ACTION_CH4_TIME_STOP)
    h.holdings[1] = [minus3x_row(), stock_row("NVDA", 10.0)]
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    assert h.actions[2].status == push_state.ACTION_STATUS_EXECUTED
    assert len(h.log_entries("EXECUTION")) == 2
    h.mocks["claim"].assert_not_awaited()


async def test_execution_cancels_when_position_gone(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = []  # 已不再持有
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED  # 單次不取消
    await cog.run_tick(at(WED, 10, 5, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_CANCELLED
    row = h.log_entries("EXECUTION")[0]
    assert row["verdict"] == "INFO"
    h.mocks["claim"].assert_not_called()


async def test_execution_unknown_holding_retries_next_tick(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = RuntimeError("db")
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0, 1))
    assert (
        h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    )  # 提醒已做，執行未做
    assert h.log_entries("EXECUTION") == []
    h.holdings[1] = [minus3x_row()]
    await cog.run_tick(at(WED, 10, 5, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    assert len(h.log_entries("EXECUTION")) == 1
    assert len(h.log_entries("REMINDER")) == 1


async def test_execution_one_failing_action_does_not_block_others(h: Harness) -> None:
    h.add_action(1, user_id=1)
    h.add_action(2, user_id=2, symbol="SPXU")
    h.holdings[1] = RuntimeError("壞資料")
    h.holdings[2] = [minus3x_row("SPXU")]
    h.user_ids = [1, 2]
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    assert h.actions[2].status == push_state.ACTION_STATUS_EXECUTED
    assert h.actions[1].status != push_state.ACTION_STATUS_EXECUTED


async def test_execution_silence_gate_applies_and_cooldown_written(h: Harness) -> None:
    h.add_action(1)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0, 1))
    row = h.log_entries("EXECUTION")[0]
    assert row["verdict"] == "WOULD_PUSH" and row["priority"] == "P0"
    assert row["payload"]["tier"] == "P0"
    call = h.mocks["set_cooldown"].await_args_list[-1]
    assert call.args[2] == "SQQQ|"
    assert call.args[3] == 30  # P0 階級 = 3*10 + 0


# ════════════════════════════════════════════════════════════════════
# 尾盤核心與收盤後驗證的 −3x 清倉
# ════════════════════════════════════════════════════════════════════
def _fire_inputs() -> MarketRegimeInputs:
    """SPY 站上 Flip：由「收復 Gamma Flip」規則觸發（VTS、持有日數、動能皆不觸發）。"""
    return regime_inputs(505.0, 500.0, vix=18.0, vts=1.2)


async def test_minus3x_liquidation_schedules_next_trading_date(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    h.mocks["schedule"].assert_awaited_once()
    args = h.mocks["schedule"].await_args.args
    assert args[0] == 1 and args[1] == push_state.MODE_DRY_RUN and args[2] == "SQQQ"
    assert args[3] == push_state.ACTION_MINUS3X_LIQUIDATE
    assert args[5] == "2026-12-02" and args[6] == "2026-12-03"
    row = h.log_entries("EXIT")[0]
    assert row["priority"] == "P0" and row["verdict"] == "WOULD_PUSH"
    assert row["payload"]["tier"] == "P0" and row["symbol"] == "SQQQ"
    assert_only_dry_run_modes(h)


@pytest.mark.parametrize(
    "day,expected_next",
    [
        (date(2026, 12, 4), "2026-12-07"),  # 週五 → 下週一
        (date(2026, 11, 25), "2026-11-27"),  # 感恩節前一日 → 跳過假日
    ],
)
async def test_minus3x_liquidation_next_date_skips_weekend_and_holiday(
    h: Harness, day: date, expected_next: str
) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(day, 15, 30, 0))
    assert h.mocks["schedule"].await_args.args[6] == expected_next


async def test_minus3x_tail_window_boundaries(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 29, 59))  # 剛好不足
    assert h.mocks["schedule"].await_count == 0
    await cog.run_tick(at(WED, 15, 45, 0))  # 視窗終點（不含，close−15）
    assert h.mocks["schedule"].await_count == 0
    await cog.run_tick(at(WED, 15, 44, 59))  # 視窗內最後一刻
    assert h.mocks["schedule"].await_count == 1


async def test_minus3x_half_day_tail_at_twelve_thirty(h: Harness) -> None:
    half = date(2026, 11, 27)
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(half, 12, 29, 59))  # 剛好不足
    assert h.mocks["schedule"].await_count == 0
    await cog.run_tick(at(half, 12, 30, 0))  # 恰好等於 close − 30 分
    assert h.mocks["schedule"].await_count == 1
    assert h.mocks["schedule"].await_args.args[6] == "2026-11-30"
    await cog.run_tick(at(half, 15, 30, 0))  # 半日市不用 15:30
    assert h.mocks["schedule"].await_count == 1


async def test_minus3x_half_day_does_not_evaluate_at_regular_tail_time(
    h: Harness,
) -> None:
    half = date(2026, 11, 27)
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(half, 15, 30, 0))
    h.mocks["schedule"].assert_not_called()


async def test_minus3x_post_close_verification_regular_and_half_day(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 16, 14, 59))
    assert h.mocks["schedule"].await_count == 0
    await cog.run_tick(at(WED, 16, 15, 0))
    assert h.mocks["schedule"].await_count == 1

    half = date(2026, 11, 27)
    h.mocks["schedule"].reset_mock()
    cog2 = h.new_cog()
    await cog2.run_tick(at(half, 13, 14, 59))
    assert h.mocks["schedule"].await_count == 0
    await cog2.run_tick(at(half, 13, 15, 0))
    assert h.mocks["schedule"].await_count == 1


async def test_minus3x_second_node_does_not_double_schedule_or_log(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 30, 0))
    await cog.run_tick(at(WED, 16, 15, 0))
    assert h.mocks["schedule"].await_count == 2  # 兩次嘗試排程
    assert (
        len(h.log_entries("EXIT")) == 1
    )  # 第二次 UNIQUE 命中 → 視為已處理，不重複記錄
    await h.new_cog().run_tick(at(WED, 15, 31, 0))  # 重啟後同樣不重複
    assert len(h.log_entries("EXIT")) == 1


async def test_minus3x_cancelled_action_is_not_rescheduled_or_logged(
    h: Harness,
) -> None:
    """同日同鍵已被 CANCELLED：UNIQUE 命中，視為已處理，不得重排或再推。"""
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    h.scheduled_keys.add((1, "SQQQ", push_state.ACTION_MINUS3X_LIQUIDATE, "2026-12-03"))
    h.add_action(
        9, execute=date(2026, 12, 3), status=push_state.ACTION_STATUS_CANCELLED
    )
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.log_entries("EXIT") == []


async def test_minus3x_buffer_boundary_exactly_equal_and_just_short(h: Harness) -> None:
    """緩衝 −1.0% 恰好觸發（僅由緩衝規則決定）；−1.02% 不觸發。"""
    h.holdings[1] = [minus3x_row()]
    h.momentum = -1.0
    h.holding_days = 2
    h.inputs = regime_inputs(495.0, 500.0, vix=18.0, vts=1.2)  # 緩衝 −1.00%
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    row = h.log_entries("EXIT")[0]
    text = " ".join(row["payload"]["lines"])
    assert "SPY 緩衝" in text and "VTS" not in text and "收復 Gamma Flip" not in text

    h.db_rows.clear()
    h.scheduled_keys.clear()
    h.mocks["schedule"].reset_mock()
    h.inputs = regime_inputs(494.9, 500.0, vix=18.0, vts=1.2)  # 緩衝 −1.02%
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    assert h.log_entries("EXIT") == []


async def test_minus3x_holding_days_boundary(h: Harness) -> None:
    """持有 10 交易日恰好觸發（僅由持有日數規則）；9 日不觸發。"""
    h.holdings[1] = [minus3x_row()]
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=1.2)  # 緩衝 −4%、VTS 1.2
    h.momentum = -1.0
    h.holding_days = 10
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    text = " ".join(h.log_entries("EXIT")[0]["payload"]["lines"])
    assert "已持有 10 個交易日" in text and "SPY 緩衝" not in text and "VTS" not in text

    h.db_rows.clear()
    h.scheduled_keys.clear()
    h.mocks["schedule"].reset_mock()
    h.holding_days = 9
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0


async def test_minus3x_vts_boundary(h: Harness) -> None:
    """VTS 1.00 恰好不觸發；0.99 觸發（僅由 VTS 規則決定）。"""
    h.holdings[1] = [minus3x_row()]
    h.momentum = -1.0
    h.holding_days = 2
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=1.0)
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=0.99)
    await h.new_cog().run_tick(at(WED, 15, 31, 0))
    assert h.mocks["schedule"].await_count == 1
    text = " ".join(h.log_entries("EXIT")[0]["payload"]["lines"])
    assert "VTS" in text and "SQZ" not in text


async def test_minus3x_momentum_boundary(h: Harness) -> None:
    """底層日線動能恰好 0 不觸發；> 0 觸發（僅由動能規則決定）。"""
    h.holdings[1] = [minus3x_row()]
    h.holding_days = 2
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=1.2)
    h.momentum = 0.0
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    h.momentum = 0.0001
    await h.new_cog().run_tick(at(WED, 15, 31, 0))
    assert h.mocks["schedule"].await_count == 1
    assert "SQZ" in " ".join(h.log_entries("EXIT")[0]["payload"]["lines"])


async def test_minus3x_hold_when_nothing_fires(h: Harness) -> None:
    h.holdings[1] = [minus3x_row()]
    h.holding_days = 2
    h.momentum = -1.0
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=1.2)
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.log_entries("EXIT") == []


async def test_minus3x_missing_inputs_do_not_trigger(h: Harness) -> None:
    h.holdings[1] = [minus3x_row()]
    h.inputs = None
    h.momentum = None
    h.holding_days = None
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0


async def test_minus3x_nan_quantity_and_zero_quantity_skipped(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.user_ids = [1, 2, 3]
    h.holdings[1] = [minus3x_row(qty=float("nan"))]
    h.holdings[2] = [minus3x_row(qty=0.0)]
    h.holdings[3] = [minus3x_row("AAPL", 10.0)]  # 非 −3x
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0


async def test_minus3x_one_user_failure_does_not_stop_others_and_retries(
    h: Harness,
) -> None:
    h.inputs = _fire_inputs()
    h.user_ids = [1, 2]
    h.holdings[1] = RuntimeError("壞資料")
    h.holdings[2] = [minus3x_row("SPXU")]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 30, 0))
    assert [r["user_id"] for r in h.log_entries("EXIT")] == [2]
    h.holdings[1] = [minus3x_row()]
    await cog.run_tick(at(WED, 15, 33, 0))  # 節點未標記完成 → 同視窗內重試
    assert sorted(r["user_id"] for r in h.log_entries("EXIT")) == [
        1,
        2,
    ]  # 使用者 2 不重複


async def test_minus3x_node_done_after_success_not_reevaluated(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 30, 0))
    h.mocks["holdings"].reset_mock()
    await cog.run_tick(at(WED, 15, 33, 0))
    h.mocks["holdings"].assert_not_called()


# ════════════════════════════════════════════════════════════════════
# STOP 觸價 → 停損旗標
# ════════════════════════════════════════════════════════════════════
def stop_order(
    user_id: int = 1,
    symbol: str = "AAPL",
    stop: Any = 100.0,
    side: str = "SELL",
    order_type: str = "STOP",
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "symbol": symbol,
        "stop_price": stop,
        "side": side,
        "order_type": order_type,
        "quantity": 10,
    }


async def test_stopout_touch_marks_flag_and_logs_state_once(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 100.0  # 恰好等於停損價 → 觸及
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(WED, 11, 5))
    h.mocks["mark_stopout"].assert_awaited_once_with(
        1, push_state.MODE_DRY_RUN, "2026-12-02"
    )
    states = h.log_entries("STATE")
    assert len(states) == 1 and states[0]["symbol"] == "AAPL"
    assert states[0]["verdict"] == "INFO"
    assert_only_dry_run_modes(h)


async def test_stopout_just_above_stop_price_is_not_a_touch(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 100.01
    await h.new_cog().run_tick(at(WED, 11, 0))
    h.mocks["mark_stopout"].assert_not_called()
    assert h.log_entries("STATE") == []


async def test_stopout_restart_marks_again_but_logs_state_once(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.0
    await h.new_cog().run_tick(at(WED, 11, 0))
    await h.new_cog().run_tick(at(WED, 11, 5))
    assert len(h.log_entries("STATE")) == 1
    assert h.mocks["mark_stopout"].await_count == 2  # 旗標寫入是冪等的


@pytest.mark.parametrize(
    "order",
    [
        stop_order(side="BUY"),
        stop_order(stop=float("nan")),
        stop_order(stop=float("inf")),
        stop_order(stop=0.0),
        stop_order(stop=-5.0),
        stop_order(order_type="LIMIT"),
        stop_order(order_type="TRAILING_STOP_PCT"),
        stop_order(symbol=""),
    ],
)
async def test_stopout_ignores_non_long_or_invalid_stops(
    h: Harness, order: dict[str, Any]
) -> None:
    h.orders = [order]
    h.prices["AAPL"] = 1.0  # 價格極低：若被誤判為多單停損就會觸及
    await h.new_cog().run_tick(at(WED, 11, 0))
    h.mocks["mark_stopout"].assert_not_called()


async def test_stopout_missing_quote_is_not_a_touch(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 0.0  # 報價失敗（c = 0）
    await h.new_cog().run_tick(at(WED, 11, 0))
    h.mocks["mark_stopout"].assert_not_called()


async def test_stopout_quote_exception_does_not_break_tick(h: Harness) -> None:
    h.orders = [stop_order(), stop_order(user_id=2, symbol="MSFT", stop=50.0)]
    h.prices["MSFT"] = 49.0

    async def quote(symbol: str) -> dict[str, float]:
        if symbol == "AAPL":
            raise RuntimeError("rate limited")
        return {"c": h.prices.get(symbol, 0.0)}

    with patch(f"{M}.get_quote", side_effect=quote):
        await h.new_cog().run_tick(at(WED, 11, 0))
    h.mocks["mark_stopout"].assert_awaited_once_with(
        2, push_state.MODE_DRY_RUN, "2026-12-02"
    )
    assert len(h.log_entries("REGIME")) == 1  # 體制輪詢不受影響


async def test_stopout_only_in_regular_session(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 90.0
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 29, 59))
    h.mocks["mark_stopout"].assert_not_called()
    await cog.run_tick(at(WED, 9, 30, 0))
    assert h.mocks["mark_stopout"].await_count == 1


async def test_stopout_write_failure_for_one_user_does_not_block_another(
    h: Harness,
) -> None:
    h.orders = [stop_order(), stop_order(user_id=2, symbol="MSFT", stop=50.0)]
    h.prices.update({"AAPL": 90.0, "MSFT": 40.0})

    async def mark(user_id: int, mode: str, day: str) -> None:
        if user_id == 1:
            raise RuntimeError("write failed")

    h.mocks["mark_stopout"].side_effect = mark
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    assert [r["user_id"] for r in h.log_entries("STATE")] == [2]
    await cog.run_tick(at(WED, 11, 5))  # 使用者 1 下一輪重試（尚未標記為已處理）
    assert h.mocks["mark_stopout"].await_count == 3


async def test_stopout_before_regime_c_dispatch_blocks_minus3x(h: Harness) -> None:
    """同一輪：先寫停損旗標，再派發體制 C；分派讀到的是已停損 → BLOCKED_STOPOUT。"""
    h.orders = [stop_order()]
    h.prices["AAPL"] = 90.0
    h.holdings[1] = [stock_row("AAPL", 150.0)]
    h.inputs = INPUTS_C

    async def mark(user_id: int, mode: str, day: str) -> None:
        h.stopout = True

    h.mocks["mark_stopout"].side_effect = mark
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert "BLOCKED_STOPOUT" in " ".join(regime_c_rows(h)[0]["reasons"])


async def test_stopout_flag_blocks_minus3x_buy_in_gate(h: Harness) -> None:
    """停損旗標為真時，即使是 P0 優先級，−3x 買入仍被靜默防火牆擋下。"""
    h.stopout = True
    cog = h.new_cog()
    tick = mod._Tick(
        now_et=at(WED, 11, 45),
        trade_date=WED,
        session=await cog._load_session(WED) or pytest.fail("no session"),
    )
    decision = await cog._gate(
        tick, 1, SignalRequest(priority="P0", kind="MINUS3X_BUY", symbol="SQQQ")
    )
    assert decision.allowed is False
    assert any("−3x" in r for r in decision.reasons)


async def test_stopout_flag_false_does_not_block_minus3x_buy(h: Harness) -> None:
    h.stopout = False
    cog = h.new_cog()
    tick = mod._Tick(
        now_et=at(WED, 11, 45),
        trade_date=WED,
        session=await cog._load_session(WED) or pytest.fail("no session"),
    )
    decision = await cog._gate(
        tick, 1, SignalRequest(priority="P0", kind="MINUS3X_BUY", symbol="SQQQ")
    )
    assert decision.allowed is True


async def test_stopout_unreadable_daily_state_fails_closed_in_gate(h: Harness) -> None:
    h.stopout = RuntimeError("db")
    cog = h.new_cog()
    tick = mod._Tick(
        now_et=at(WED, 11, 45),
        trade_date=WED,
        session=await cog._load_session(WED) or pytest.fail("no session"),
    )
    decision = await cog._gate(
        tick, 1, SignalRequest(priority="P0", kind="MINUS3X_BUY", symbol="SQQQ")
    )
    assert decision.allowed is False


# ════════════════════════════════════════════════════════════════════
# 冷卻
# ════════════════════════════════════════════════════════════════════
async def _tick_at(cog: PushEngineDryRunCog, now: datetime) -> Any:
    session = await cog._load_session(now.date())
    assert session is not None
    return mod._Tick(now_et=now, trade_date=now.date(), session=session)


async def test_cooldown_is_read_before_gate_and_written_after_would_push(
    h: Harness,
) -> None:
    now = at(WED, 11, 45)
    h.cooldowns["NVDA|CH1"] = push_state.CooldownEntry(
        "NVDA|CH1",
        20,
        now - timedelta(minutes=1),  # 已過期
    )
    cog = h.new_cog()
    tick = await _tick_at(cog, now)
    with patch(f"{M}.evaluate_silence_gate", wraps=mod.evaluate_silence_gate) as spy:
        decision = await cog._gate(
            tick,
            1,
            SignalRequest(
                priority="P1", kind="NEW_POSITION", symbol="NVDA", channel="CH1"
            ),
        )
    assert spy.call_args.args[6] == CooldownRecord(20, now - timedelta(minutes=1))
    assert decision.allowed is True
    call = h.mocks["set_cooldown"].await_args
    assert call.args[:3] == (1, push_state.MODE_DRY_RUN, "NVDA|CH1")
    assert call.args[3] == 20  # P1、無階段 → 2*10
    assert call.args[4] == now + timedelta(minutes=60)


async def test_cooldown_blocks_same_rank_inside_window_and_boundary_exact(
    h: Harness,
) -> None:
    now = at(WED, 11, 45)
    request = SignalRequest(
        priority="P1", kind="NEW_POSITION", symbol="NVDA", channel="CH1"
    )
    cog = h.new_cog()
    tick = await _tick_at(cog, now)

    h.cooldowns["NVDA|CH1"] = push_state.CooldownEntry(
        "NVDA|CH1", 20, now + timedelta(seconds=1)
    )  # 剛好還差 1 秒到期
    blocked = await cog._gate(tick, 1, request)
    assert blocked.allowed is False and any("冷卻" in r for r in blocked.reasons)
    h.mocks["set_cooldown"].assert_not_called()

    h.cooldowns["NVDA|CH1"] = push_state.CooldownEntry("NVDA|CH1", 20, now)  # 恰好到期
    released = await cog._gate(tick, 1, request)
    assert released.allowed is True


async def test_cooldown_read_failure_fails_closed(h: Harness) -> None:
    now = at(WED, 11, 45)
    cog = h.new_cog()
    tick = await _tick_at(cog, now)
    with patch.object(push_state, "get_cooldown", side_effect=RuntimeError("db")):
        decision = await cog._gate(
            tick,
            1,
            SignalRequest(
                priority="P1", kind="NEW_POSITION", symbol="NVDA", channel="CH1"
            ),
        )
    assert decision.allowed is False


async def test_gate_macro_calendar_unknown_blocks_non_whitelisted(h: Harness) -> None:
    h.month_known = False
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 45))
    decision = await cog._gate(
        tick,
        1,
        SignalRequest(priority="P1", kind="NEW_POSITION", symbol="NVDA", channel="CH1"),
    )
    assert decision.allowed is False
    assert any("日曆未知" in r for r in decision.reasons)


async def test_gate_and_record_commits_cooldown_only_after_notify_succeeds(
    h: Harness,
) -> None:
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 45))
    req = SignalRequest(
        priority="P1", kind="NEW_POSITION", symbol="NVDA", channel="STAGE0", stage=0
    )
    embed = NexusEmbed(title="測試", description="測試")

    h.mocks["notify"].return_value = False
    dec_false = await cog._gate_and_record(
        tick,
        1,
        req,
        event_kind="CH2_ENTRY",
        reasons=("測試",),
        payload={},
        channel="STAGE0",
        embed=embed,
        notif_channel="push_engine_p1_entry",
        dedup_key="push_live_test_false",
    )
    assert dec_false.allowed is True
    h.mocks["set_cooldown"].assert_not_called()

    h.mocks["notify"].side_effect = RuntimeError("dm failed")
    dec_err = await cog._gate_and_record(
        tick,
        1,
        req,
        event_kind="CH2_ENTRY",
        reasons=("測試",),
        payload={},
        channel="STAGE0",
        embed=embed,
        notif_channel="push_engine_p1_entry",
        dedup_key="push_live_test_err",
    )
    assert dec_err.allowed is True
    h.mocks["set_cooldown"].assert_not_called()

    h.mocks["notify"].side_effect = None
    h.mocks["notify"].return_value = True
    dec_ok = await cog._gate_and_record(
        tick,
        1,
        req,
        event_kind="CH2_ENTRY",
        reasons=("測試",),
        payload={},
        channel="STAGE0",
        embed=embed,
        notif_channel="push_engine_p1_entry",
        dedup_key="push_live_test_ok",
    )
    assert dec_ok.allowed is True
    h.mocks["set_cooldown"].assert_awaited_once()


# ════════════════════════════════════════════════════════════════════
# DST、半日市、時區
# ════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize(
    "day,utc_hour",
    [
        (
            date(2026, 11, 2),
            14,
        ),  # DST 結束後的週一（EST = UTC−5）：09:55 ET = 14:55 UTC
        (date(2026, 3, 9), 13),  # DST 開始後的週一（EDT = UTC−4）：09:55 ET = 13:55 UTC
        (date(2026, 7, 8), 13),  # 夏令中
    ],
)
async def test_nodes_use_new_york_time_across_dst(
    h: Harness, day: date, utc_hour: int
) -> None:
    h.add_action(1, execute=day)
    h.holdings[1] = [minus3x_row()]
    cog = h.new_cog()
    await cog.run_tick(
        datetime(day.year, day.month, day.day, utc_hour, 54, 59, tzinfo=timezone.utc)
    )
    assert h.log_entries("REMINDER") == []
    await cog.run_tick(
        datetime(day.year, day.month, day.day, utc_hour, 55, 0, tzinfo=timezone.utc)
    )
    assert len(h.log_entries("REMINDER")) == 1


async def test_nodes_do_not_fire_one_hour_off_in_wrong_season(h: Harness) -> None:
    """夏令的 14:55 UTC 是 10:55 ET，不是 09:55 ET：不得觸發提醒。"""
    day = date(2026, 7, 8)
    h.add_action(1, execute=day)
    await h.new_cog().run_tick(datetime(2026, 7, 8, 14, 55, 0, tzinfo=timezone.utc))
    assert h.log_entries("REMINDER") == []


async def test_minus3x_next_date_across_dst_boundary(h: Harness) -> None:
    """DST 結束前的週五（10/30）尾盤 → 下個交易日是週一 11/2。"""
    day = date(2026, 10, 30)
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(day, 15, 30, 0))
    assert h.mocks["schedule"].await_args.args[6] == "2026-11-02"


async def test_half_day_morning_nodes_still_run(h: Harness) -> None:
    """半日市的 09:55／10:00 節點照常運作（只有尾盤節點移到 close − 30）。"""
    half = date(2026, 11, 27)
    h.add_action(1, execute=half)
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(half, 10, 0, 1))
    assert len(h.log_entries("REMINDER")) == 1 and len(h.log_entries("EXECUTION")) == 1


def test_footer_is_utc8_display_only() -> None:
    """卡片頁尾顯示 UTC+8，但排程判斷仍以 ET（見上方各節點測試）。"""
    card = build_schedule_card("t", ("l",), at(WED, 10, 0))
    assert (
        card.footer.endswith("UTC+8") and "23:00" in card.footer
    )  # 10:00 EST = 23:00 UTC+8


# ════════════════════════════════════════════════════════════════════
# 輔助函式
# ════════════════════════════════════════════════════════════════════
def test_holding_trading_days_real_calendar() -> None:
    # 週一 11/30 持有 → 12/1、12/2 兩個交易日
    assert mod._holding_trading_days("2026-11-30", date(2026, 12, 2)) == 2
    assert mod._holding_trading_days("2026-11-30T14:30:00Z", date(2026, 12, 2)) == 2
    assert mod._holding_trading_days("2026-12-02", date(2026, 12, 2)) == 0
    assert mod._holding_trading_days(None, WED) is None
    assert mod._holding_trading_days("not-a-date", WED) is None
    assert mod._holding_trading_days("", WED) is None


def test_quantity_missing_or_invalid_is_nan_not_zero() -> None:
    assert math.isnan(mod._quantity({}))
    assert math.isnan(mod._quantity({"quantity": None}))
    assert math.isnan(mod._quantity({"quantity": "abc"}))
    assert math.isnan(mod._quantity({"quantity": float("inf")}))
    assert mod._quantity({"quantity": 0}) == 0.0
    assert mod._quantity({"quantity": 12.5}) == 12.5


def test_cc_flags_unknown_quantity_is_none() -> None:
    rows = [
        (1, "AAPL", "call", 1, "x", 1, "bad", 1, 0, 0, 0, "x"),
        (2, "MSFT", "call", 1, "x", 1, -1.0, 1, 0, 0, 0, "x"),
        (3, "MSFT", "call", 1, "x", 1, float("nan"), 1, 0, 0, 0, "x"),
        (4, "NVDA", "put", 1, "x", 1, -1.0, 1, 0, 0, 0, "x"),
        (5, "TSLA", "call", 1, "x", 1, 1.0, 1, 0, 0, 0, "x"),
    ]
    flags, had_error = mod._cc_flags_from_portfolio(rows)
    assert had_error is False
    assert flags["AAPL"] is None
    assert flags["MSFT"] is True  # 已確認 short call，不被後面的無效列覆蓋
    assert "NVDA" not in flags
    assert flags["TSLA"] is False
    assert mod._cc_flags_from_portfolio(None) == ({}, True)


@pytest.mark.parametrize(
    "rows",
    [
        [(1, "AAPL", "call")],  # 欄位不足（無 quantity）
        [None],  # 整列損壞
        [(1, "", "call", 1, "x", 1, -1.0, 1, 0, 0, 0, "x")],  # call 列缺標的
        [(1, "AAPL", "call", 1, "x", 1, -1.0, 1, 0, 0, 0, "x"), (2,)],  # 好列＋壞列
    ],
)
def test_cc_flags_unparsable_row_marks_error(rows: list[Any]) -> None:
    _, had_error = mod._cc_flags_from_portfolio(rows)
    assert had_error is True


# ════════════════════════════════════════════════════════════════════
# 靜態不變式
# ════════════════════════════════════════════════════════════════════
def _module_source() -> str:
    return pathlib.Path(mod.__file__).read_text(encoding="utf-8")


def test_module_never_calls_queue_dm_and_routes_via_notify() -> None:
    tree = ast.parse(_module_source())
    forbidden = {"queue_dm", "MODE_LIVE"}
    seen: set[str] = set()
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            seen.add(node.id)
        elif isinstance(node, ast.Attribute):
            seen.add(node.attr)
        elif isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                seen.add(alias.name.split(".")[-1])
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called.add(node.func.attr)
    assert not (forbidden & seen)
    assert "queue_dm" not in _module_source()
    assert "notify" in called


def test_module_has_no_suppressions() -> None:
    text = _module_source()
    assert "# type: ignore" not in text and "# noqa" not in text


def test_module_writes_only_through_push_engine_state_writers() -> None:
    """模組內所有寫入呼叫都來自 push_state 的 async writer，且不碰其他資料庫寫入函式。"""
    tree = ast.parse(_module_source())
    called: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "push_state"
        ):
            called.add(node.func.attr)
    writers = {
        "log_dry_run",
        "mark_long_stopout",
        "set_cooldown",
        "schedule_action",
        "update_action_status",
        "update_action_reason",
        "upsert_sto_cap",
        "unlock_weekly_sto_caps",
        "claim_active_trade",
        "release_active_trade",
        "record_rule_activation",
        "set_ema21_reminder",
        "set_ema21_exempt_through",
    }
    readers = {
        "default_position_tier",
        "get_rule_activation",
        "get_daily_state",
        "has_long_stopout_any_mode",
        "get_cooldown",
        "get_actions_for_date",
        "get_open_actions_before",
        "get_dry_run_log",
        "get_engine_positions",
        "get_active_sto_caps",
        "get_pending_oi_sto_caps",
        "get_ch4_meta",
        "ch4_position",
        "get_t1_p1_sends",
        "get_unconsumed_entry_cards",
    }
    assert writers <= called
    assert "increment_active_trades" not in called  # 只走原子認領
    assert called <= writers | readers | {"DryRunLogEntry"}
    assert "execute_write" not in _module_source().replace("execute_write_", "")


def test_tick_loop_uses_aligned_times() -> None:
    loop = PushEngineDryRunCog.push_engine_task
    times = loop.time
    assert times is not None
    assert set(times) == set(mod.PUSH_ENGINE_TICK_TIMES)
    assert loop.minutes is None


async def test_daily_counter_read_failure_fails_closed(h: Harness) -> None:
    h.stopout = RuntimeError("db")
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 45))
    counters = await cog._daily_counters(tick, 1)
    assert counters.has_long_stopout_today is True
    assert counters.active_trades_today == mod.DAILY_CIRCUIT_BREAKER_MAX_TRADES


async def test_session_calendar_failure_makes_tick_noop(h: Harness) -> None:
    with patch(
        f"{M}.market_time.get_session_bounds_utc", side_effect=RuntimeError("cal")
    ):
        await h.new_cog().run_tick(at(WED, 11, 0))
    assert h.db_rows == []


async def test_phase_exception_is_isolated(h: Harness) -> None:
    """單一階段拋出程式錯誤不得中斷其他階段（例外會被記錄而非吞掉）。"""
    h.orders = []
    cog = h.new_cog()
    with patch(f"{M}.get_all_active_orders", side_effect=RuntimeError("boom")):
        await cog.run_tick(at(WED, 11, 0))
    assert len(h.log_entries("REGIME")) == 1


def test_json_safe_drops_non_finite() -> None:
    assert mod._json_safe(float("nan")) is None
    assert mod._json_safe(float("inf")) is None
    assert mod._json_safe(1.5) == 1.5
    assert mod._json_safe(None) is None


# ════════════════════════════════════════════════════════════════════
# 審查修正：UNKNOWN 閃爍、空使用者清單、視窗 15 分鐘、逾期動作等
# ════════════════════════════════════════════════════════════════════
async def test_regime_c_unknown_c_flicker_dispatches_once_same_instance(
    h: Harness,
) -> None:
    h.user_ids = [1, 2]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))  # A
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 5))  # C：分派
    h.inputs = None
    await cog.run_tick(at(WED, 11, 10))  # UNKNOWN：沒有觀測
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 15))  # 回到 C：不是新的轉入
    assert sorted(r["user_id"] for r in h.log_entries("EXIT")) == [1, 2]
    assert [r["regime"] for r in h.log_entries("REGIME")] == [
        "A",
        "C",
        "UNKNOWN",
        "C",
    ]


async def test_regime_c_unknown_c_flicker_dispatches_once_after_restart(
    h: Harness,
) -> None:
    h.user_ids = [1, 2]
    await h.new_cog().run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 5))
    h.inputs = None
    await h.new_cog().run_tick(at(WED, 11, 10))
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 15))  # 每次都是新實例：由日誌回推
    assert len(h.log_entries("EXIT")) == 2


async def test_regime_c_unknown_then_a_then_c_is_second_entry(h: Harness) -> None:
    h.user_ids = [1, 2]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 5))
    h.inputs = None
    await cog.run_tick(at(WED, 11, 10))
    h.inputs = INPUTS_A
    await cog.run_tick(at(WED, 11, 15))
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 20))  # C → UNKNOWN → A → C
    assert len(h.log_entries("EXIT")) == 4
    # 重啟後同一個狀態不再重複
    await h.new_cog().run_tick(at(WED, 11, 25))
    assert len(h.log_entries("EXIT")) == 4


async def test_regime_unknown_first_then_c_dispatches(h: Harness) -> None:
    h.inputs = None
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 5))
    assert len(h.log_entries("EXIT")) == 1


async def test_regime_empty_user_list_does_not_write_regime_or_swallow_entry(
    h: Harness,
) -> None:
    """使用者清單讀取失敗（回空清單）：不得寫 REGIME(C)，下一輪補派。"""
    h.inputs = INPUTS_C
    h.user_ids = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("REGIME") == [] and h.log_entries("EXIT") == []
    h.user_ids = [1]
    await cog.run_tick(at(WED, 11, 5))
    assert len(h.log_entries("EXIT")) == 1
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["C"]


async def test_minus3x_empty_user_list_does_not_mark_node_done(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    h.user_ids = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    h.user_ids = [1]
    await cog.run_tick(at(WED, 15, 33, 0))
    assert h.mocks["schedule"].await_count == 1


async def test_verify_node_empty_user_list_does_not_mark_node_done(
    h: Harness,
) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    h.user_ids = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 16, 15, 0))
    h.user_ids = [1]
    await cog.run_tick(at(WED, 16, 20, 0))
    assert h.mocks["schedule"].await_count == 1


async def test_verify_window_end_boundary_regular_and_half_day(h: Harness) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(WED, 16, 30, 0))  # close+30 不在視窗內
    assert h.mocks["schedule"].await_count == 0
    await h.new_cog().run_tick(at(WED, 16, 29, 59))
    assert h.mocks["schedule"].await_count == 1

    half = date(2026, 11, 27)
    h.mocks["schedule"].reset_mock()
    h.scheduled_keys.clear()
    await h.new_cog().run_tick(at(half, 13, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    await h.new_cog().run_tick(at(half, 13, 29, 59))
    assert h.mocks["schedule"].await_count == 1


async def test_tail_window_end_boundary_half_day(h: Harness) -> None:
    half = date(2026, 11, 27)
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    await h.new_cog().run_tick(at(half, 12, 45, 0))  # close−15 不在視窗內
    assert h.mocks["schedule"].await_count == 0
    await h.new_cog().run_tick(at(half, 12, 44, 59))
    assert h.mocks["schedule"].await_count == 1


async def test_overdue_action_warns_each_tick_and_logs_info_once(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.add_action(5, execute=date(2026, 12, 1), status=push_state.ACTION_STATUS_PENDING)
    h.add_action(6, execute=date(2026, 12, 1), status=push_state.ACTION_STATUS_EXECUTED)
    cog = h.new_cog()
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
    assert caplog.text.count("已逾期未處理") == 1  # 每筆每日一次警告
    rows = h.log_entries("OVERDUE_ACTION")
    assert len(rows) == 1 and rows[0]["payload"]["action_id"] == 5
    await h.new_cog().run_tick(at(WED, 11, 10))  # 重啟後仍只有一筆
    assert len(h.log_entries("OVERDUE_ACTION")) == 1


async def test_buy_side_stop_is_skipped_but_counted_in_info_log(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.orders = [stop_order(side="BUY"), stop_order(side="BUY", symbol="MSFT")]
    h.prices.update({"AAPL": 1.0, "MSFT": 1.0})
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        await h.new_cog().run_tick(at(WED, 11, 0))
    assert "略過 2 張 BUY 方向的 STOP 委託" in caplog.text
    h.mocks["mark_stopout"].assert_not_called()
    assert h.log_entries("STATE") == []  # 只寫 log，不寫 DB


async def test_minus3x_data_invalid_hold_writes_info_row_once(h: Harness) -> None:
    h.holdings[1] = [minus3x_row()]
    h.inputs = None
    h.momentum = None
    h.holding_days = None
    cog = h.new_cog()
    await cog.run_tick(at(WED, 15, 30, 0))
    await cog.run_tick(at(WED, 15, 31, 0))  # 節點已完成，不再評估
    await h.new_cog().run_tick(at(WED, 15, 32, 0))  # 重啟後以日誌去重
    rows = h.log_entries("EXIT_DATA_INVALID")
    assert len(rows) == 1
    assert rows[0]["verdict"] == "INFO" and rows[0]["symbol"] == "SQQQ"
    assert any("資料無效" in r for r in rows[0]["reasons"])
    assert h.mocks["schedule"].await_count == 0


async def test_minus3x_plain_hold_writes_nothing(h: Harness) -> None:
    """資料齊全且規則未觸發：不寫任何日誌列。"""
    h.holdings[1] = [minus3x_row()]
    h.holding_days = 2
    h.momentum = -1.0
    h.inputs = regime_inputs(480.0, 500.0, vix=18.0, vts=1.2)
    await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.log_entries("EXIT_DATA_INVALID") == [] and h.log_entries("EXIT") == []


async def test_minus3x_refused_card_does_not_leave_orphan_schedule(
    h: Harness,
) -> None:
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row()]
    with patch(f"{M}.build_p0_card", side_effect=CardRefused("測試拒絕")):
        await h.new_cog().run_tick(at(WED, 15, 30, 0))
    assert h.mocks["schedule"].await_count == 0
    assert h.log_entries("EXIT") == []


def test_non_core_symbols_come_from_regime_hedge_sizing() -> None:
    assert mod._NON_CORE_SYMBOLS == frozenset(
        {"PSQ", "SH", "SQQQ", "SPXU", "SOXS", "BOXX"}
    )


# ════════════════════════════════════════════════════════════════════
# 第 2 輪審查修正：日誌讀取失敗 fail-closed 等
# ════════════════════════════════════════════════════════════════════
def _log_down() -> Any:
    return patch.object(push_state, "get_dry_run_log", side_effect=RuntimeError("db"))


async def test_regime_log_unreadable_after_restart_in_c_does_not_redispatch(
    h: Harness,
) -> None:
    h.user_ids = [1, 2]
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert len(h.log_entries("EXIT")) == 2
    rows_before = len(h.db_rows)
    restarted = h.new_cog()
    with _log_down():
        await restarted.run_tick(at(WED, 11, 5))
    assert len(h.db_rows) == rows_before  # 不分派、不寫 REGIME 列
    await restarted.run_tick(at(WED, 11, 10))  # 日誌恢復：回推為 C，不重發
    assert len(h.log_entries("EXIT")) == 2
    assert len(h.log_entries("REGIME")) == 1


async def test_regime_log_unreadable_on_retry_does_not_resend_to_succeeded_users(
    h: Harness,
) -> None:
    h.user_ids = [1, 2]
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))  # A
    h.inputs = INPUTS_C
    original = cog._dispatch_regime_c_user

    async def flaky(tick: Any, user_id: int) -> None:
        if user_id == 2:
            raise RuntimeError("第二位失敗")
        await original(tick, user_id)

    with patch.object(cog, "_dispatch_regime_c_user", side_effect=flaky):
        await cog.run_tick(at(WED, 11, 5))
    assert [r["user_id"] for r in h.log_entries("EXIT")] == [1]
    with _log_down():
        await cog.run_tick(at(WED, 11, 10))  # 重試 tick 遇到日誌讀取例外
    assert [r["user_id"] for r in h.log_entries("EXIT")] == [1]
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["A"]
    await cog.run_tick(at(WED, 11, 15))  # 日誌恢復：只補使用者 2
    assert sorted(r["user_id"] for r in h.log_entries("EXIT")) == [1, 2]
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["A", "C"]


async def test_log_scan_limit_reached_is_treated_as_unreadable(h: Harness) -> None:
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    exits = len(h.log_entries("EXIT"))
    with patch.object(mod, "LOG_SCAN_LIMIT", len(h.db_rows)):  # 恰好達上限＝可能被截斷
        await h.new_cog().run_tick(at(WED, 11, 5))
    assert len(h.log_entries("EXIT")) == exits
    assert len(h.log_entries("REGIME")) == 1


async def test_log_scan_just_below_limit_is_readable(h: Harness) -> None:
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    with patch.object(mod, "LOG_SCAN_LIMIT", len(h.db_rows) + 1):
        await h.new_cog().run_tick(at(WED, 11, 5))
    assert len(h.log_entries("EXIT")) == 1  # 讀得到 → 正確回推，不重發


async def test_stopout_state_log_skipped_when_log_unreadable_then_written(
    h: Harness,
) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 90.0
    cog = h.new_cog()
    with _log_down():
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("STATE") == []
    h.mocks["mark_stopout"].assert_awaited()  # 旗標本身仍寫入（保守）
    await cog.run_tick(at(WED, 11, 5))
    assert len(h.log_entries("STATE")) == 1


async def test_overdue_log_write_skipped_when_log_unreadable(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.add_action(5, execute=date(2026, 12, 1))
    cog = h.new_cog()
    with caplog.at_level(logging.WARNING, logger=mod.logger.name), _log_down():
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("OVERDUE_ACTION") == []
    await cog.run_tick(at(WED, 11, 5))
    assert len(h.log_entries("OVERDUE_ACTION")) == 1


async def test_baseline_skips_regime_rows_with_non_dict_payload(h: Harness) -> None:
    def row(i: int, kind: str, payload: Any, **kw: Any) -> dict[str, Any]:
        base = {
            "id": i,
            "user_id": None,
            "trade_date": "2026-12-02",
            "event_kind": kind,
            "channel": None,
            "symbol": None,
            "priority": None,
            "regime": None,
            "verdict": "INFO",
            "reasons": [],
            "payload": payload,
        }
        base.update(kw)
        return base

    h.db_rows.extend(
        [
            row(1, "REGIME", {"regime": "A", "unlock_full_cc": False}),
            row(2, "EXIT", {"tier": "P0"}, user_id=1, channel="REGIME_C"),
            row(3, "REGIME", None),  # 格式不符：回推與基準都應略過
        ]
    )
    h.delivered.add(f"push_live_regime_c_1_{WED.isoformat()}")
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 0))
    assert await cog._users_already_dispatched(tick) == {1}


async def test_two_consecutive_c_days_dispatch_each_day(h: Harness) -> None:
    tue = date(2026, 12, 1)
    h.user_ids = [1, 2]
    h.inputs = INPUTS_C
    cog = h.new_cog()
    await cog.run_tick(at(tue, 11, 0))
    await cog.run_tick(at(tue, 11, 5))
    assert len(h.log_entries("EXIT")) == 2
    await cog.run_tick(at(WED, 9, 30, 0))  # 第二天第一個 tick：新觀測，再次分派
    await cog.run_tick(at(WED, 9, 35, 0))
    assert len(h.log_entries("EXIT")) == 4
    assert [r["trade_date"] for r in h.log_entries("REGIME")] == [
        "2026-12-01",
        "2026-12-02",
    ]


async def test_high_volume_ch1_rows_do_not_truncate_control_log_scan(
    h: Harness,
) -> None:
    """同日 5000+ 筆 CH1_ENTRY / OPEX_REEVAL 不得塞滿 LOG_SCAN_LIMIT 或中止體制階段。"""
    for idx in range(mod.LOG_SCAN_LIMIT + 50):
        kind = "OPEX_REEVAL" if idx % 10 == 0 else "CH1_ENTRY"
        h.db_rows.append(
            {
                "id": idx + 1,
                "user_id": 1,
                "trade_date": WED.isoformat(),
                "event_kind": kind,
                "channel": "CH1",
                "symbol": "NVDA",
                "priority": None,
                "regime": "A",
                "verdict": "INFO",
                "reasons": [],
                "payload": None,
            }
        )
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    assert len(h.log_entries("REGIME")) == 1
    assert len(h.log_entries("EXIT")) == 1


# ════════════════════════════════════════════════════════════════════
# 通道 4 生命週期與兩階段 STO 封頂接線
# ════════════════════════════════════════════════════════════════════
async def test_holding_views_enriches_ch4_channel_for_regime_c(h: Harness) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=115.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="AAPL",
            channel=push_state.CHANNEL_CH1,
            stage=1,
            shares=100.0,
            avg_cost=200.0,
            capital_pct=10.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        ),
    )
    h.holdings[1] = [stock_row("NVDA", 20.0, 100.0), stock_row("AAPL", 100.0, 200.0)]
    cog = h.new_cog()
    views = await cog._holding_views(1)
    by_sym = {v.symbol: v for v in views}
    assert by_sym["NVDA"].channel == push_state.CHANNEL_CH4
    assert by_sym["NVDA"].allow_covered_call is False
    assert by_sym["NVDA"].allow_inverse_3x is False
    assert by_sym["AAPL"].channel == push_state.CHANNEL_CH1
    assert by_sym["AAPL"].allow_covered_call is None

    h.inputs = INPUTS_C
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await cog.run_tick(at(WED, 11, 0))
    regime_c_rows = [
        r for r in h.log_entries("EXIT") if r.get("channel") == mod.CHANNEL_REGIME_C
    ]
    assert len(regime_c_rows) == 1
    assert any(
        "通道 4 零股（NVDA）" in line for line in regime_c_rows[0]["payload"]["lines"]
    )


async def test_ch4_regime_c_and_mdd_liquidate_vs_regime_b_deep_hold(
    h: Harness,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=115.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    # 體制 B 深負（-1.6%）＋ MDD 健康：不強平
    h.inputs = regime_inputs(spot=492.0, flip=500.0, vix=18.0, vts=0.9)
    cog = h.new_cog()
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.015)),
    ):
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("EXIT") == []

    # 30 日 MDD 觸及 -6.5%：P0 強平
    h.inputs = INPUTS_A
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.065)),
    ):
        await cog.run_tick(at(WED, 11, 5))
    ch4_exits = [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]
    assert len(ch4_exits) == 1
    assert ch4_exits[0]["priority"] == "P0"
    assert ch4_exits[0]["payload"]["action"] == "LIQUIDATE_CH4"

    # 同日重複輪詢去重；體制 C 在新的一天會再次觸發 P0 強平
    thu = date(2026, 12, 3)
    h.inputs = INPUTS_C
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await cog.run_tick(at(thu, 11, 0))
        await cog.run_tick(at(thu, 11, 5))
    thu_ch4_exits = [
        r
        for r in h.log_entries("EXIT")
        if r.get("trade_date") == thu.isoformat() and r.get("channel") == "CH4"
    ]
    assert len(thu_ch4_exits) == 1
    assert thu_ch4_exits[0]["payload"]["action"] == "LIQUIDATE_CH4"


async def _seed_breakeven_position() -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(
            symbol="NVDA",
            stop_price=96.0,
            breakeven_locked=False,
            high_price_bridge=None,
            catalyst_summary="大型商用合約",
        ),
    )


async def test_ch4_breakeven_card_emitted_once_without_locking_meta(
    h: Harness,
) -> None:
    await _seed_breakeven_position()
    h.prices["NVDA"] = 103.5  # +3.5% >= +3.0%
    cog = h.new_cog()
    thu = date(2026, 12, 3)
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
        await cog.run_tick(at(thu, 11, 0))

    exits = [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "CH4_BREAKEVEN_LOCK"
    positions = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
    assert positions[0].breakeven_notified_date == WED.isoformat()
    # 鎖定與停損價只由持倉同步依已登記的 STOP 委託決定，發卡不再改 meta
    meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
    assert meta is not None
    assert meta.breakeven_locked is False
    assert meta.stop_price == 96.0
    assert meta.catalyst_summary == "大型商用合約"


async def _seed_breakeven_card(stop: float) -> None:
    """寫入進場卡並掛到引擎持倉上（初始停損來源）。"""
    await push_state.record_entry_card(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=0,
            sent_trade_date=WED.isoformat(),
            stop_price=stop,
        ),
    )
    card = push_state.get_unconsumed_entry_cards(
        1, push_state.MODE_DRY_RUN, WED.isoformat()
    )[0]
    pos = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
    await push_state.upsert_engine_position(
        1, push_state.MODE_DRY_RUN, replace(pos, entry_card_id=card.id)
    )


async def _tick_breakeven(h: Harness, price: float) -> list[dict[str, Any]]:
    h.prices["NVDA"] = price
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await h.new_cog().run_tick(at(WED, 11, 0))
    return [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]


def _notified() -> Optional[str]:
    return push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[
        0
    ].breakeven_notified_date


@pytest.mark.parametrize(("price", "emitted"), [(103.5, False), (104.0, True)])
async def test_ch4_breakeven_requires_one_r_from_entry_card(
    h: Harness, price: float, emitted: bool
) -> None:
    await _seed_breakeven_position()
    await _seed_breakeven_card(96.0)
    h.atr = 5.0
    assert len(await _tick_breakeven(h, price)) == int(emitted)
    assert _notified() == (WED.isoformat() if emitted else None)


async def test_ch4_breakeven_call_wall_without_gate_sends_nothing(h: Harness) -> None:
    await _seed_breakeven_position()
    await _seed_breakeven_card(96.0)
    h.atr = 5.0
    with patch(
        f"{M}.fetch_symbol_gex_metrics",
        new=AsyncMock(return_value={"call_wall": 101.0}),
    ):
        assert await _tick_breakeven(h, 101.5) == []
    assert _notified() is None


@pytest.mark.parametrize("atr", [0.0, float("nan"), RuntimeError("atr down")])
async def test_ch4_breakeven_blocked_when_card_and_atr_missing(
    h: Harness, atr: Any
) -> None:
    await _seed_breakeven_position()
    h.atr = atr
    assert await _tick_breakeven(h, 110.0) == []
    assert _notified() is None


@pytest.mark.parametrize(("atr", "emitted"), [(3.0, True), (5.0, False)])
async def test_ch4_breakeven_card_read_failure_falls_back_to_atr_only(
    h: Harness, atr: float, emitted: bool
) -> None:
    await _seed_breakeven_position()
    await _seed_breakeven_card(99.0)  # 讀得到的話 1R 會直接放行
    h.atr = atr
    with patch.object(
        push_state, "get_entry_cards_by_id", side_effect=RuntimeError("db")
    ):
        assert len(await _tick_breakeven(h, 103.5)) == int(emitted)


@pytest.mark.parametrize(("price", "emitted"), [(103.5, False), (104.0, True)])
async def test_ch4_breakeven_one_r_ignores_raised_registered_stop(
    h: Harness, price: float, emitted: bool
) -> None:
    await _seed_breakeven_position()
    await _seed_breakeven_card(96.0)
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=99.0, breakeven_locked=False),
    )
    h.atr = 50.0
    assert len(await _tick_breakeven(h, price)) == int(emitted)


async def test_ch4_breakeven_skips_fetch_without_profit(h: Harness) -> None:
    await _seed_breakeven_position()
    h.atr = AssertionError("不應抓取 ATR")
    with patch.object(mod.PushEngineDryRunCog, "_ch4_atr_1d") as atr_mock:
        assert await _tick_breakeven(h, 99.0) == []
    atr_mock.assert_not_called()


async def _run_path_breakeven(
    h: Harness, path: Optional[str], profile: Any, price: float
) -> list[dict[str, Any]]:
    await _seed_breakeven_position()
    pos = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
    await push_state.upsert_engine_position(
        1, push_state.MODE_DRY_RUN, replace(pos, ch4_path=path)
    )
    h.prices["NVDA"] = price
    cog = h.new_cog()
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch.object(cog, "_entry_profile", new=AsyncMock(return_value=profile)),
    ):
        await cog.run_tick(at(WED, 11, 0))
    return [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]


@pytest.mark.parametrize(
    ("path", "profile", "price", "emitted"),
    [
        ("A", REGIME_PROFILE_CONSERVATIVE, 102.8, False),
        ("B", REGIME_PROFILE_CONSERVATIVE, 102.8, True),
        (None, REGIME_PROFILE_CONSERVATIVE, 102.8, True),
        ("A", REGIME_PROFILE_AGGRESSIVE, 102.6, True),
    ],
)
async def test_ch4_breakeven_trigger_follows_path(
    h: Harness,
    path: Optional[str],
    profile: Any,
    price: float,
    emitted: bool,
) -> None:
    exits = await _run_path_breakeven(h, path, profile, price)
    after = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
    if emitted:
        assert len(exits) == 1
        assert exits[0]["payload"]["action"] == "CH4_BREAKEVEN_LOCK"
        assert after.breakeven_notified_date == WED.isoformat()
    else:
        assert exits == []
        assert after.breakeven_notified_date is None
        meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
        assert meta is not None
        assert meta.breakeven_locked is False
        assert meta.stop_price == 96.0


async def test_ch4_breakeven_retries_mark_after_exit_emitted(h: Harness) -> None:
    await _seed_breakeven_position()
    h.prices["NVDA"] = 103.5
    orig_upsert = push_state.upsert_engine_position
    fail_state = {"fail": True}

    async def flaky_upsert(*args: Any, **kwargs: Any) -> Any:
        if fail_state["fail"]:
            fail_state["fail"] = False
            raise RuntimeError("transient position write error")
        return await orig_upsert(*args, **kwargs)

    cog = h.new_cog()
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch.object(push_state, "upsert_engine_position", side_effect=flaky_upsert),
    ):
        # Tick 1：卡片送出後標記寫入失敗
        await cog.run_tick(at(WED, 11, 0))
        positions = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
        assert positions[0].breakeven_notified_date is None
        # Tick 2：卡片由日誌去重不重發，標記補寫成功
        await cog.run_tick(at(WED, 11, 5))
    positions = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
    assert positions[0].breakeven_notified_date == WED.isoformat()
    assert len([r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]) == 1

    # 全新 Cog 實例（模擬重啟）：已標記，不再評估保本卡
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await h.new_cog().run_tick(at(WED, 11, 10))
    assert len([r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]) == 1


async def test_ch4_friday_tail_macro_flatten_and_closed_hours_noop(
    h: Harness,
) -> None:
    fri = date(2026, 12, 4)
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False),
    )
    h.prices["NVDA"] = 101.0
    monday_cpi = [
        {
            "event": "美國 CPI 年率",
            "event_time": "2026-12-07T13:30:00Z",
            "country": "US",
        }
    ]
    cog = h.new_cog()
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        # 盤外 / 維護窗 / 盤後（含台北 13:30 = ET 00:30）皆嚴格 no-op
        await cog.run_tick(at(fri, 0, 30))
        await cog.run_tick(at(fri, 3, 30))
        await cog.run_tick(at(fri, 17, 0))
        assert h.log_entries("EXIT") == []

        # 週五尾盤確認視窗 15:25 ET（冬令 04:25 UTC+8）偵測週一 CPI → P0 平倉
        await cog.run_tick(at(fri, 15, 25))

    exits = [
        r
        for r in h.log_entries("EXIT")
        if r.get("channel") == "CH4"
        and isinstance(r.get("payload"), dict)
        and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
    ]
    assert len(exits) == 1
    assert exits[0]["priority"] == "P0"

    # 若已鎖保本（stop >= entry * 1.002），則週五尾盤不觸發平倉
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=100.2, breakeven_locked=True),
    )
    h.db_rows.clear()
    cog2 = h.new_cog()
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        await cog2.run_tick(at(fri, 15, 25))
    assert [
        r
        for r in h.log_entries("EXIT")
        if isinstance(r.get("payload"), dict)
        and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
    ] == []


async def test_ch4_tail_macro_retries_when_calendar_unknown_or_log_unavailable(
    h: Harness,
) -> None:
    fri = date(2026, 12, 4)
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False),
    )
    h.prices["NVDA"] = 101.0
    monday_cpi = [
        {
            "event": "美國 CPI 年率",
            "event_time": "2026-12-07T13:30:00Z",
            "country": "US",
        }
    ]

    # 情境 A：calendar_known=False 時不得標記 NODE_CH4_TAIL_MACRO 完成，恢復後同一視窗重試成功
    cog_a = h.new_cog()
    h.month_known = False
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        await cog_a.run_tick(at(fri, 15, 25))
        assert not cog_a._done.get(f"{mod.NODE_CH4_TAIL_MACRO}:{fri.isoformat()}")
        assert [
            r
            for r in h.log_entries("EXIT")
            if isinstance(r.get("payload"), dict)
            and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
        ] == []

        h.month_known = True
        await cog_a.run_tick(at(fri, 15, 30))
        assert cog_a._done.get(f"{mod.NODE_CH4_TAIL_MACRO}:{fri.isoformat()}") is True
    assert (
        len(
            [
                r
                for r in h.log_entries("EXIT")
                if isinstance(r.get("payload"), dict)
                and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
            ]
        )
        == 1
    )

    # 情境 B：_log_rows 回 None（日誌不可用）時不得標記 NODE_CH4_TAIL_MACRO 完成，恢復後重試成功
    h.db_rows.clear()
    cog_b = h.new_cog()
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        with _log_down():
            await cog_b.run_tick(at(fri, 15, 25))
        assert not cog_b._done.get(f"{mod.NODE_CH4_TAIL_MACRO}:{fri.isoformat()}")
        assert [
            r
            for r in h.log_entries("EXIT")
            if isinstance(r.get("payload"), dict)
            and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
        ] == []

        await cog_b.run_tick(at(fri, 15, 30))
        assert cog_b._done.get(f"{mod.NODE_CH4_TAIL_MACRO}:{fri.isoformat()}") is True
    assert (
        len(
            [
                r
                for r in h.log_entries("EXIT")
                if isinstance(r.get("payload"), dict)
                and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
            ]
        )
        == 1
    )

    # 情境 C：CardRefused 屬明確拒絕而非暫時性日誌失敗，節點正常標記完成
    h.db_rows.clear()
    cog_c = h.new_cog()
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(f"{M}.build_p0_card", side_effect=CardRefused("拒絕")),
    ):
        await cog_c.run_tick(at(fri, 15, 25))
    assert cog_c._done.get(f"{mod.NODE_CH4_TAIL_MACRO}:{fri.isoformat()}") is True


async def test_ch4_tail_macro_skips_when_force_liquidated_same_tick(
    h: Harness,
) -> None:
    fri = date(2026, 12, 4)
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False),
    )
    h.inputs = INPUTS_C
    h.prices["NVDA"] = 101.0
    monday_cpi = [
        {
            "event": "美國 CPI 年率",
            "event_time": "2026-12-07T13:30:00Z",
            "country": "US",
        }
    ]
    with (
        patch(f"{M}.read_macro_events_between", return_value=monday_cpi),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        await h.new_cog().run_tick(at(fri, 15, 25))

    ch4_actions = [
        r["payload"].get("action")
        for r in h.log_entries("EXIT")
        if r.get("channel") == "CH4" and isinstance(r.get("payload"), dict)
    ]
    assert ch4_actions == ["LIQUIDATE_CH4"]


async def test_ch4_t3_post_close_schedules_and_still_held_cancels(
    h: Harness,
) -> None:
    fri = date(2026, 12, 4)
    mon = date(2026, 12, 7)
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date="2026-12-01",
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False),
    )
    h.prices["NVDA"] = 105.0
    h.holding_days = 3
    cog = h.new_cog()
    await cog.run_tick(at(fri, 16, 15))

    h.mocks["schedule"].assert_awaited_once()
    sched_args = h.mocks["schedule"].call_args.args
    assert sched_args[0] == 1
    assert sched_args[1] == push_state.MODE_DRY_RUN
    assert sched_args[2] == "NVDA"
    assert sched_args[3] == push_state.ACTION_CH4_TIME_STOP
    assert sched_args[6] == mon.isoformat()
    ch4_exits = [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]
    assert len(ch4_exits) == 1
    assert ch4_exits[0]["payload"]["action"] == "CH4_TIME_STOP"

    # 次交易日 09:55 提醒與 10:00 執行：若已無持倉，_still_held 應取消排程
    h.add_action(
        101,
        user_id=1,
        symbol="NVDA",
        execute=mon,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )
    h.holdings[1] = []
    await cog.run_tick(at(mon, 9, 55))
    assert len(h.log_entries("REMINDER")) == 1
    await cog.run_tick(at(mon, 10, 0))
    await cog.run_tick(at(mon, 10, 5))
    assert h.actions[101].status == push_state.ACTION_STATUS_CANCELLED
    exec_rows = h.log_entries("EXECUTION")
    assert len(exec_rows) == 1
    assert exec_rows[0]["verdict"] == mod.VERDICT_INFO
    assert "已不在持倉" in exec_rows[0]["reasons"][0]


async def test_sto_stage2a_post_close_and_friday_weekly_unlock(h: Harness) -> None:
    from market_analysis.push_engine.sto_cap import create_intraday_sto_cap

    fri = date(2026, 12, 4)
    weekly = create_intraday_sto_cap(
        "NVDA", "2026-12-04", 102.0, 0, 600, 500, fri.isoformat()
    )
    intraweek = create_intraday_sto_cap(
        "NVDA", "2026-12-08", 106.0, 4, 700, 500, fri.isoformat()
    )
    prov_sto = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 112.0, 14, 1000, 800, fri.isoformat()
    )
    prov_bto = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 115.0, 14, 1000, 800, fri.isoformat()
    )
    for rec in (weekly, intraweek, prov_sto, prov_bto):
        await push_state.upsert_sto_cap(push_state.MODE_DRY_RUN, rec)

    uoa_rows = [
        {"expiry": "2026-12-18", "strike": 112.0, "type": "CALL", "action": "STO"},
        {"expiry": "2026-12-18", "strike": 115.0, "type": "CALL", "action": "BTO"},
    ]
    written = at(fri, 15, 40).astimezone(timezone.utc)
    with patch(f"{M}.get_kv_cache_with_updated_at", return_value=(uoa_rows, written)):
        await h.new_cog().run_tick(at(fri, 16, 15))

    active = push_state.get_active_sto_caps(push_state.MODE_DRY_RUN, "NVDA")
    assert len(active) == 1
    assert active[0].strike == 112.0
    assert active[0].status == "PENDING_NEXT_DAY_OI"
    assert active[0].post_market_is_sto is True


async def test_sto_stage2b_preopen_and_pre_market_hook(h: Harness) -> None:
    from cogs.trading.pre_market import PreMarketCog
    from market_analysis.push_engine.sto_cap import (
        create_intraday_sto_cap,
        review_sto_cap_post_market,
    )

    nvda_pending = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "NVDA", "2026-12-18", 112.0, 14, 1000, 800, "2026-12-02"
        ),
        post_market_is_sto=True,
    )
    amd_pending = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "AMD", "2026-12-18", 150.0, 14, 1000, 800, "2026-12-02"
        ),
        post_market_is_sto=True,
    )
    await push_state.upsert_sto_cap(push_state.MODE_DRY_RUN, nvda_pending)
    await push_state.upsert_sto_cap(push_state.MODE_DRY_RUN, amd_pending)

    seen_prune_pcts: list[Any] = []

    async def fake_chain(
        symbol: str, expiry: str, *, prune_pct: Any = "MISSING"
    ) -> Any:
        seen_prune_pcts.append(prune_pct)
        if symbol == "NVDA":
            return SimpleNamespace(
                calls=[{"strike": 112.0, "openInterest": 1400}],
                puts=[],
            )
        return SimpleNamespace(
            calls=[{"strike": 150.0, "openInterest": 900}],
            puts=[],
        )

    # 維護時段 03:30 ET（含省略 now_et 時）皆不得執行盤前 OI 驗證
    maint_now = at(date(2026, 12, 3), 3, 30)

    class _FakeMaintDateTime:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return maint_now

    with (
        patch(f"{M}.datetime", _FakeMaintDateTime),
        patch.object(push_state, "get_pending_oi_sto_caps") as mock_pending,
        patch.object(
            mod.market_data_service, "get_option_chain", side_effect=fake_chain
        ),
    ):
        skipped_omitted = await mod.run_preopen_sto_oi_verification(date(2026, 12, 3))
        assert skipped_omitted == 0
        mock_pending.assert_not_called()

    with patch.object(
        mod.market_data_service, "get_option_chain", side_effect=fake_chain
    ):
        skipped = await mod.run_preopen_sto_oi_verification(
            date(2026, 12, 3), now_et=at(date(2026, 12, 3), 3, 30)
        )
        assert skipped == 0
        count = await mod.run_preopen_sto_oi_verification(
            date(2026, 12, 3), now_et=at(date(2026, 12, 3), 8, 45)
        )
    assert count == 2
    assert seen_prune_pcts == [None, None]
    nvda_confirmed = push_state.get_confirmed_sto_caps(push_state.MODE_DRY_RUN, "NVDA")
    assert len(nvda_confirmed) == 1
    assert nvda_confirmed[0].oi_delta == 600
    assert push_state.get_active_sto_caps(push_state.MODE_DRY_RUN, "AMD") == []

    # 驗證 pre_market_risk_monitor 於 08:45 ET 確實安全呼叫 run_preopen_sto_oi_verification
    with patch("discord.ext.tasks.Loop.start"):
        pre_cog = PreMarketCog(h.bot)
    fake_now = at(date(2026, 12, 3), 8, 45)

    class _FakeDateTime:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return fake_now

    with (
        patch("cogs.trading.pre_market.datetime", _FakeDateTime),
        patch(
            "cogs.trading.pre_market.market_time.nyse_calendar.schedule",
            return_value=SimpleNamespace(empty=False),
        ),
        patch("cogs.trading.pre_market.is_memory_safe", return_value=True),
        patch(
            "market_analysis.sentiment.canonical_history.snapshot_trading_day",
            new=AsyncMock(),
        ),
        patch(
            "services.downside_risk_service.warm_downside_series",
            new=AsyncMock(return_value=0),
        ),
        patch.object(pre_cog, "_pre_warm_all_targets", return_value=None),
        patch(
            f"{M}.run_preopen_sto_oi_verification",
            new=AsyncMock(return_value=0),
        ) as mock_preopen,
    ):
        await pre_cog.pre_market_risk_monitor()
    mock_preopen.assert_awaited_once_with(date(2026, 12, 3), now_et=fake_now)


_KEEP_CPI = [
    {"event": "美國 CPI 年率", "event_time": "2026-12-07T13:30:00Z", "country": "US"}
]
FRI = date(2026, 12, 4)


async def _seed_keep_position(
    h: Harness, stop: float = 96.0, locked: bool = False
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=120.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(symbol="NVDA", stop_price=stop, breakeven_locked=locked),
    )
    h.prices["NVDA"] = 101.0


def _keep_patches(mdd: float, snapshot: Any) -> tuple[Any, Any, Any]:
    return (
        patch(f"{M}.read_macro_events_between", return_value=_KEEP_CPI),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=mdd)),
        ),
        patch(f"{M}.load_account_snapshot", new=snapshot),
    )


def _macro_flatten_rows(h: Harness) -> list[dict[str, Any]]:
    return [
        r
        for r in h.log_entries("EXIT")
        if isinstance(r.get("payload"), dict)
        and r["payload"].get("action") == "CH4_MACRO_FLATTEN"
    ]


async def test_ch4_macro_keep_records_info_row_and_no_flatten(h: Harness) -> None:
    await _seed_keep_position(h)
    p1, p2, p3 = _keep_patches(
        -0.01, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    cog = h.new_cog()
    with p1, p2, p3:
        await cog.run_tick(at(FRI, 15, 25))
        await cog.run_tick(at(FRI, 15, 30))
    keeps = h.log_entries("CH4_MACRO_KEEP")
    assert len(keeps) == 1
    assert keeps[0]["verdict"] == "INFO"
    assert keeps[0]["channel"] == "CH4"
    assert keeps[0]["payload"]["action"] == "CH4_MACRO_KEEP"
    assert keeps[0]["payload"]["stop_price"] == 96.0
    assert _macro_flatten_rows(h) == []


async def test_ch4_macro_keep_p0_when_mdd_too_deep(h: Harness) -> None:
    await _seed_keep_position(h)
    p1, p2, p3 = _keep_patches(
        -0.021, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    with p1, p2, p3:
        await h.new_cog().run_tick(at(FRI, 15, 25))
    assert len(_macro_flatten_rows(h)) == 1
    assert h.log_entries("CH4_MACRO_KEEP") == []


async def test_ch4_macro_keep_p0_when_nav_unavailable(h: Harness) -> None:
    for snapshot in (
        AsyncMock(side_effect=RuntimeError("boom")),
        AsyncMock(return_value=SimpleNamespace(nav=None)),
    ):
        h.db_rows.clear()
        await _seed_keep_position(h)
        p1, p2, p3 = _keep_patches(-0.01, snapshot)
        with p1, p2, p3:
            await h.new_cog().run_tick(at(FRI, 15, 25))
        assert len(_macro_flatten_rows(h)) == 1
        assert h.log_entries("CH4_MACRO_KEEP") == []


async def test_ch4_macro_keep_dedupe_across_cog_instances(h: Harness) -> None:
    await _seed_keep_position(h)
    p1, p2, p3 = _keep_patches(
        -0.01, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    with p1, p2, p3:
        await h.new_cog().run_tick(at(FRI, 15, 25))
        await h.new_cog().run_tick(at(FRI, 15, 30))
    assert len(h.log_entries("CH4_MACRO_KEEP")) == 1
    assert _macro_flatten_rows(h) == []


async def test_ch4_macro_keep_lazy_load_skipped_when_locked_or_no_event(
    h: Harness,
) -> None:
    # 盤中守護階段本身會讀 MDD，故以尾盤節點專用的載入 helper 作為觀測點
    snapshot = AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    mdd_helper = AsyncMock(return_value=-0.01)

    # 已鎖保本：第一次判定即 hold，不得為保留例外載入 NAV／MDD
    await _seed_keep_position(h, stop=100.2, locked=True)
    with (
        patch(f"{M}.read_macro_events_between", return_value=_KEEP_CPI),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(f"{M}.load_account_snapshot", new=snapshot),
        patch.object(PushEngineDryRunCog, "_ch4_rolling_mdd", new=mdd_helper),
    ):
        await h.new_cog().run_tick(at(FRI, 15, 25))
    snapshot.assert_not_awaited()
    mdd_helper.assert_not_awaited()

    # 無 Tier-1 事件
    await _seed_keep_position(h)
    h.db_rows.clear()
    with (
        patch(f"{M}.read_macro_events_between", return_value=[]),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(f"{M}.load_account_snapshot", new=snapshot),
        patch.object(PushEngineDryRunCog, "_ch4_rolling_mdd", new=mdd_helper),
    ):
        await h.new_cog().run_tick(at(FRI, 15, 25))
    snapshot.assert_not_awaited()
    mdd_helper.assert_not_awaited()
    assert h.log_entries("CH4_MACRO_KEEP") == []


# ════════════════════════════════════════════════════════════════════
# 即時 Discord DM 派發與 −3x 防重複推播
# ════════════════════════════════════════════════════════════════════
async def test_live_dispatch_regime_c(h: Harness) -> None:
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    cog = h.new_cog()

    await cog.run_tick(at(WED, 10, 5))
    calls = h.mocks["notify"].await_args_list
    # 同一輪另有隔夜停損稽核卡（該持股沒有停損單）
    audit_key = "push_live_overnight_stop_1_2026-12-02"
    assert [c.kwargs["dedup_key"] for c in calls].count(audit_key) == 1
    calls = [c for c in calls if c.kwargs["dedup_key"] != audit_key]
    assert len(calls) == 1

    reg_call = calls[0]
    assert reg_call.args[1:] == (1, "push_engine_p0_risk")
    assert isinstance(reg_call.kwargs["embed"], NexusEmbed)
    assert reg_call.kwargs["dedup_key"] == "push_live_regime_c_1_2026-12-02"


async def test_live_dispatch_ch4_p0_variants_and_scheduled_actions(h: Harness) -> None:
    await _seed_keep_position(h, stop=96.0, locked=False)
    cog = h.new_cog()

    # 1. CH4_BREAKEVEN_LOCK (現價 >= +2.5% -> 103.0)
    h.prices["NVDA"] = 103.0
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(
            f"{M}.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value={"call_wall": 120.0}),
        ),
    ):
        await cog.run_tick(at(WED, 11, 0))
    call = h.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p0_risk")
    assert isinstance(call.kwargs["embed"], NexusEmbed)
    assert (
        call.kwargs["dedup_key"]
        == "push_live_ch4_p0_1_NVDA_CH4_BREAKEVEN_LOCK_2026-12-02"
    )

    # 2. LIQUIDATE_CH4 (體制 C)
    h.mocks["notify"].reset_mock()
    h.inputs = INPUTS_C
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await cog.run_tick(at(WED, 11, 5))
    ch4_liq_calls = [
        c
        for c in h.mocks["notify"].await_args_list
        if "LIQUIDATE_CH4" in c.kwargs["dedup_key"]
    ]
    assert len(ch4_liq_calls) == 1
    assert ch4_liq_calls[0].args[2] == "push_engine_p0_risk"

    # 3. CH4_MACRO_FLATTEN (週五尾盤 Tier-1 未鎖保本)
    h.mocks["notify"].reset_mock()
    h.inputs = INPUTS_A
    await _seed_keep_position(h, stop=96.0, locked=False)
    p1, p2, p3 = _keep_patches(
        -0.021, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    with p1, p2, p3:
        await h.new_cog().run_tick(at(FRI, 15, 25))
    call = h.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p0_risk")
    assert (
        call.kwargs["dedup_key"]
        == "push_live_ch4_p0_1_NVDA_CH4_MACRO_FLATTEN_2026-12-04"
    )

    # 4. CH4_TIME_STOP (盤後 T+3 時間停損排程與次日提醒/執行)
    h.mocks["notify"].reset_mock()
    h.holding_days = 3
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
    ):
        await h.new_cog().run_tick(at(WED, 16, 20))
    call = h.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p0_risk")
    assert call.kwargs["dedup_key"] == "push_live_ch4_timestop_1_NVDA_2026-12-02"

    # 5. 非 −3x 排程動作（ACTION_CH4_TIME_STOP）09:55 提醒與 10:00 執行皆會推播
    h.mocks["notify"].reset_mock()
    h.add_action(
        10,
        user_id=1,
        symbol="NVDA",
        execute=WED,
        status=push_state.ACTION_STATUS_PENDING,
        kind=push_state.ACTION_CH4_TIME_STOP,
    )
    h.holdings[1] = [stock_row("NVDA", 20.0)]
    cog2 = h.new_cog()
    await cog2.run_tick(at(WED, 9, 55))
    rem_call = h.mocks["notify"].await_args
    assert rem_call.args[1:] == (1, "push_engine_p0_risk")
    assert rem_call.kwargs["dedup_key"] == "push_live_action_reminder_1_10_2026-12-02"

    h.mocks["notify"].reset_mock()
    await cog2.run_tick(at(WED, 10, 0))
    exec_call = h.mocks["notify"].await_args
    assert exec_call.args[1:] == (1, "push_engine_p0_risk")
    assert exec_call.kwargs["dedup_key"] == "push_live_action_execution_1_10_2026-12-02"


async def test_live_dispatch_never_double_pushes_minus3x(h: Harness) -> None:
    """−3x 由 Minus3xLiveSchedulerCog 專責，PushEngineDryRunCog 絕不對 −3x 呼叫 notify。"""
    h.inputs = _fire_inputs()
    h.holdings[1] = [minus3x_row("SQQQ", 100.0)]
    h.add_action(
        20,
        user_id=1,
        symbol="SQQQ",
        execute=WED,
        status=push_state.ACTION_STATUS_PENDING,
        kind=push_state.ACTION_MINUS3X_LIQUIDATE,
    )
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 55))
    await cog.run_tick(at(WED, 10, 0))
    await cog.run_tick(at(WED, 15, 30))
    h.mocks["notify"].assert_not_awaited()


async def test_live_dispatch_respects_notif_settings_disabled(h: Harness) -> None:
    """使用者於 /notif_settings 關閉頻道時，真實 notify() 不會呼叫 bot.queue_dm。"""
    from services.notification_dispatcher import notify as real_notify

    h.bot.queue_dm = AsyncMock()
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    with (
        patch(f"{M}.notify", new=real_notify),
        patch("database.is_notification_enabled", return_value=False),
    ):
        await h.new_cog().run_tick(at(WED, 11, 0))
    h.bot.queue_dm.assert_not_awaited()


# ── 持倉同步整合（真實 push_state、無規劃器 mock）──────────────────────


def _stop_order(**overrides: Any) -> dict[str, Any]:
    order: dict[str, Any] = {
        "symbol": "AAPL",
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "stop_price": 95.0,
        "quantity": 10,
        "created_at": "2026-12-01 12:00:00",
    }
    order.update(overrides)
    return order


def test_protective_stop_price_takes_highest_and_ignores_unqualified() -> None:
    now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    orders = [
        _stop_order(stop_price=90.0),
        _stop_order(stop_price=95.0),
        _stop_order(stop_price=99.0, order_type="STOP_LIMIT"),
        _stop_order(stop_price=99.0, validity="DAY"),
        _stop_order(stop_price=99.0, created_at="2026-01-01 12:00:00"),
        _stop_order(stop_price=99.0, side="BUY"),
        _stop_order(stop_price=99.0, quantity=5),
        _stop_order(stop_price=float("nan")),
        _stop_order(stop_price=99.0, symbol="MSFT"),
    ]
    assert mod._protective_stop_price(orders, "AAPL", 10.0, now_utc=now) == 95.0
    assert mod._protective_stop_price(orders[2:], "AAPL", 10.0, now_utc=now) is None
    assert mod._has_stop_market_protection(orders, "AAPL", 10.0, now_utc=now) is True
    assert (
        mod._has_stop_market_protection(orders[2:], "AAPL", 10.0, now_utc=now) is False
    )


async def _seed_ch1_card(sent: date = WED, stop: float = 92.0) -> None:
    await push_state.record_entry_card(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol="AAPL",
            channel=push_state.CHANNEL_CH1,
            stage=1,
            sent_trade_date=sent.isoformat(),
            stop_price=stop,
            entry_price=100.0,
            breakout_wall=105.0,
        ),
    )


async def test_position_sync_integration_entry_p0_exit_then_removal(
    h: Harness,
) -> None:
    h.holdings[1] = [
        {
            "symbol": "AAPL",
            "quantity": 10.0,
            "avg_cost": 100.0,
            "acquired_at": WED.isoformat(),
        }
    ]
    await _seed_ch1_card()
    gex = {"put_wall": 100.0, "gex_profile": {100.0: -5.0}}
    h.prices["AAPL"] = 95.0
    with (
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _REAL_POSITION_SYNC),
        patch(f"{M}.get_user_active_orders", return_value=[]),
        patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value=gex)),
    ):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        positions = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)
        assert [p.symbol for p in positions] == ["AAPL"]
        assert positions[0].channel == push_state.CHANNEL_CH1
        assert positions[0].stop_price == 92.0
        assert positions[0].entry_card_id is not None
        assert (
            push_state.get_unconsumed_entry_cards(
                1, push_state.MODE_DRY_RUN, "2026-12-01"
            )
            == []
        )

        await cog.run_tick(at(WED, 15, 30))
        exits = [
            r
            for r in h.log_entries("EXIT")
            if r.get("channel") == push_state.CHANNEL_CH1
        ]
        assert len(exits) == 1
        assert exits[0]["payload"]["action"] == "ROTATE_TO_BOXX"
        call = h.mocks["notify"].await_args
        assert call is not None
        assert call.args[1:] == (1, "push_engine_p0_risk")
        assert call.kwargs["dedup_key"] == "push_live_pos_exit_1_AAPL_TAIL_2026-12-02"

        # 使用者賣出全部持股：隔日同步移除，尾盤不再發任何出場卡
        h.holdings[1] = []
        thu = date(2026, 12, 3)
        await cog.run_tick(at(thu, 15, 30))
    assert push_state.get_engine_positions(1, push_state.MODE_DRY_RUN) == []
    after = [r for r in h.log_entries("EXIT") if r.get("trade_date") == thu.isoformat()]
    assert after == []


async def test_position_sync_share_change_keeps_unrelated_columns(h: Harness) -> None:
    h.holdings[1] = [
        {
            "symbol": "AAPL",
            "quantity": 10.0,
            "avg_cost": 100.0,
            "acquired_at": WED.isoformat(),
        }
    ]
    await _seed_ch1_card()
    with (
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _REAL_POSITION_SYNC),
        patch(f"{M}.get_user_active_orders", return_value=[]),
    ):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        seeded = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
        await push_state.upsert_engine_position(
            1,
            push_state.MODE_DRY_RUN,
            replace(seeded, breakeven_notified_date="2026-12-02"),
        )
        h.holdings[1][0]["quantity"] = 6.0
        await cog.run_tick(at(WED, 11, 5))
    after = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
    assert after.shares == 6.0
    assert after.entry_card_id == seeded.entry_card_id
    assert after.stop_price == seeded.stop_price == 92.0
    assert after.breakeven_notified_date == "2026-12-02"


async def test_position_sync_protective_stop_lifecycle_for_ch4(h: Harness) -> None:
    await push_state.record_entry_card(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=0,
            sent_trade_date=WED.isoformat(),
            ch4_path="A",
            stop_price=96.0,
        ),
    )
    h.holdings[1] = [
        {
            "symbol": "NVDA",
            "quantity": 20.0,
            "avg_cost": 100.0,
            "acquired_at": WED.isoformat(),
        }
    ]
    orders: list[dict[str, Any]] = []
    with (
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _REAL_POSITION_SYNC),
        patch(f"{M}.get_user_active_orders", side_effect=lambda uid: orders),
    ):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
        assert meta is not None
        assert (meta.stop_price, meta.breakeven_locked) == (96.0, False)

        orders.append(
            _stop_order(
                symbol="NVDA",
                stop_price=100.2,
                quantity=20,
                created_at="2026-12-02 14:00:00",
            )
        )
        await cog.run_tick(at(WED, 11, 5))
        meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
        pos = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
        assert meta is not None
        assert (meta.stop_price, meta.breakeven_locked) == (100.2, True)
        assert pos.stop_price == 100.2

        orders.clear()
        await cog.run_tick(at(WED, 11, 10))
        meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
        pos = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
        assert meta is not None
        assert (meta.stop_price, meta.breakeven_locked) == (96.0, False)
        assert pos.stop_price == 96.0


async def test_position_sync_removal_window_unconsumes_card_for_readd(
    h: Harness,
) -> None:
    await _seed_ch1_card()
    row = {
        "symbol": "AAPL",
        "quantity": 10.0,
        "avg_cost": 100.0,
        "acquired_at": WED.isoformat(),
    }
    h.holdings[1] = [row]
    with (
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _REAL_POSITION_SYNC),
        patch(f"{M}.get_user_active_orders", return_value=[]),
    ):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        h.holdings[1] = []
        await cog.run_tick(at(WED, 11, 5))
        assert push_state.get_engine_positions(1, push_state.MODE_DRY_RUN) == []
        h.holdings[1] = [dict(row)]
        await cog.run_tick(at(WED, 11, 10))
        assert len(push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)) == 1

        # 視窗外（卡片已超過下一交易日）移除，不撤銷消化
        h.holdings[1] = []
        await cog.run_tick(at(date(2026, 12, 7), 11, 0))
    assert push_state.get_engine_positions(1, push_state.MODE_DRY_RUN) == []
    assert (
        push_state.get_unconsumed_entry_cards(1, push_state.MODE_DRY_RUN, "2026-12-01")
        == []
    )


async def test_real_sync_keeps_breakeven_mark_and_card_emitted_once(
    h: Harness,
) -> None:
    await push_state.record_entry_card(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            stage=0,
            sent_trade_date=WED.isoformat(),
            ch4_path="A",
            stop_price=96.0,
            breakout_wall=120.0,
        ),
    )
    h.holdings[1] = [
        {
            "symbol": "NVDA",
            "quantity": 20.0,
            "avg_cost": 100.0,
            "acquired_at": WED.isoformat(),
        }
    ]
    h.prices["NVDA"] = 103.5
    thu = date(2026, 12, 3)
    with (
        patch.object(PushEngineDryRunCog, "_phase_position_sync", _REAL_POSITION_SYNC),
        patch(f"{M}.get_user_active_orders", return_value=[]),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            new=AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
    ):
        cog = h.new_cog()
        await cog.run_tick(at(WED, 11, 0))
        await cog.run_tick(at(WED, 11, 5))
        await cog.run_tick(at(thu, 11, 0))
    exits = [r for r in h.log_entries("EXIT") if r.get("channel") == "CH4"]
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "CH4_BREAKEVEN_LOCK"
    pos = push_state.get_engine_positions(1, push_state.MODE_DRY_RUN)[0]
    assert pos.breakeven_notified_date == WED.isoformat()
    meta = push_state.get_ch4_meta(1, push_state.MODE_DRY_RUN, "NVDA")
    assert meta is not None
    assert meta.breakeven_locked is False
    assert meta.stop_price == 96.0


# ════════════════════════════════════════════════════════════════════
# 重啟後：有日誌列但 DM 未送達的出場卡須補送
# ════════════════════════════════════════════════════════════════════
def _p0_exit(symbol: str = "NVDA") -> Any:
    return mod.ExitDecision(
        symbol=symbol,
        action="清倉測試",
        priority="P0",
        should_act=True,
        reasons=("測試出場",),
    )


async def _emit_exit(cog: PushEngineDryRunCog, path: str) -> Any:
    tick = await _tick_at(cog, at(WED, 11, 0))
    if path == "ch4":
        return await cog._emit_ch4_p0_once(tick, 1, "NVDA", _p0_exit())
    return await cog._emit_pos_exit_p0_once(
        tick,
        1,
        "NVDA",
        push_state.CHANNEL_CH1,
        _p0_exit(),
        dedup_key=f"push_live_pos_exit_1_NVDA_TAIL_{tick.date_text}",
    )


@pytest.mark.parametrize("path", ["ch4", "pos"])
async def test_undelivered_exit_is_sent_once_after_restart(
    h: Harness, path: str
) -> None:
    h.mocks["notify"].return_value = False
    await _emit_exit(h.new_cog(), path)
    assert h.log_entries("EXIT")

    h.mocks["notify"].return_value = True
    h.mocks["notify"].reset_mock()
    assert await _emit_exit(h.new_cog(), path) == "EMITTED"
    assert await _emit_exit(h.new_cog(), path) == "ALREADY_EMITTED"
    h.mocks["notify"].assert_awaited_once()


@pytest.mark.parametrize("path", ["ch4", "pos"])
async def test_unreadable_dedup_key_sends_nothing(h: Harness, path: str) -> None:
    await _emit_exit(h.new_cog(), path)
    h.mocks["notify"].reset_mock()
    with patch.object(mod, "get_kv_cache_or_raise", side_effect=RuntimeError("db")):
        assert await _emit_exit(h.new_cog(), path) == "LOG_UNAVAILABLE"
    h.mocks["notify"].assert_not_awaited()


async def test_undelivered_regime_c_card_is_sent_once_after_restart(
    h: Harness,
) -> None:
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    h.mocks["notify"].return_value = False
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert regime_c_rows(h) and h.log_entries("REGIME")

    h.mocks["notify"].return_value = True
    h.mocks["notify"].reset_mock()
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 5))
    await cog.run_tick(at(WED, 11, 10))
    await h.new_cog().run_tick(at(WED, 11, 15))
    h.mocks["notify"].assert_awaited_once()


# ── 清倉排程：單次讀不到持股不取消 ───────────────────────────────────
def _ch4_action(h: Harness, **kwargs: Any) -> None:
    h.add_action(1, symbol="NVDA", kind=push_state.ACTION_CH4_TIME_STOP, **kwargs)


def _executions(h: Harness) -> int:
    return sum(
        "排程執行" in call.kwargs["embed"].title + call.kwargs["embed"].description
        for call in h.mocks["notify"].await_args_list
    )


async def test_absent_once_then_reappears_sends_card(h: Harness) -> None:
    _ch4_action(h)
    h.holdings[1] = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    await cog.run_tick(at(WED, 10, 5, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    assert _executions(h) == 1


async def test_absent_retries_within_one_tick_count_once(h: Harness) -> None:
    _ch4_action(h)
    h.holdings[1] = []
    cog = h.new_cog()
    for _ in range(3):
        await cog.run_tick(at(WED, 10, 0, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED


async def test_holding_read_failure_never_counts_as_absent(h: Harness) -> None:
    _ch4_action(h)
    h.holdings[1] = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0, 1))
    h.holdings[1] = RuntimeError("db")
    await cog.run_tick(at(WED, 10, 5, 1))
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED


LATE = "逾期未處理：原訂 2026-12-02"
THU_ = date(2026, 12, 3)


def _texts(h: Harness) -> list[str]:
    return [
        call.kwargs["embed"].title + call.kwargs["embed"].description
        for call in h.mocks["notify"].await_args_list
    ]


def _late_cards(h: Harness) -> list[str]:
    return [t for t in _texts(h) if LATE in t]


async def _run(h: Harness, cog: Any, day: date, *minutes: int) -> None:
    for minute in minutes:
        await cog.run_tick(at(day, 10, minute))


def _lot(acquired: str = "2026-11-01") -> dict[str, Any]:
    return {**stock_row("NVDA", 10.0), "acquired_at": acquired}


async def test_unconfirmed_row_is_resent_only_in_next_execution_window(
    h: Harness,
) -> None:
    _ch4_action(h)
    h.holdings[1] = []
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 15))
    h.holdings[1] = [_lot()]
    await cog.run_tick(at(WED, 10, 30))
    await cog.run_tick(at(THU_, 9, 30))
    await cog.run_tick(at(THU_, 11, 0))
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
    assert _late_cards(h) == []
    await _run(h, h.new_cog(), THU_, 0, 5)
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    (card,) = _late_cards(h)
    assert "今日 10:00" not in card


async def test_channel_off_keeps_row_open_then_sends_late_card(h: Harness) -> None:
    _ch4_action(h)
    h.holdings[1] = [_lot()]
    cog = h.new_cog()
    notify = h.mocks["notify"]
    notify.return_value = False  # 比照正式 notify：頻道關閉回 False、不寫去重鍵
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        await _run(h, cog, WED, 0, 5)
    assert h.actions[1].status == push_state.ACTION_STATUS_REMINDED
    notify.return_value = True
    notify.reset_mock()
    await _run(h, cog, THU_, 0, 5)
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    assert len(_late_cards(h)) == 1


@pytest.mark.parametrize("holding", [[], [_lot("2026-12-03")]], ids=["gone", "new-lot"])
async def test_late_row_cancelled_without_card(h: Harness, holding: Any) -> None:
    _ch4_action(h)
    h.holdings[1] = holding
    await _run(h, h.new_cog(), THU_, 0, 5)
    assert h.actions[1].status == push_state.ACTION_STATUS_CANCELLED
    assert _late_cards(h) == []


async def test_delivered_card_is_not_repeated_on_later_day(h: Harness) -> None:
    _ch4_action(h)
    h.holdings[1] = [_lot()]
    h.delivered.add("push_live_action_execution_1_1_2026-12-02")
    await _run(h, h.new_cog(), THU_, 0)
    assert h.actions[1].status == push_state.ACTION_STATUS_EXECUTED
    assert _late_cards(h) == []


@pytest.mark.parametrize("newer", [False, True], ids=["too-old", "superseded"])
async def test_old_or_superseded_row_closed_without_card(
    h: Harness, newer: bool
) -> None:
    _ch4_action(h, execute=WED if newer else date(2026, 11, 20))
    if newer:
        h.add_action(
            2, symbol="NVDA", kind=push_state.ACTION_BREAKDOWN_EXECUTE, execute=THU_
        )
    h.holdings[1] = [_lot()]
    await _run(h, h.new_cog(), THU_, 0)
    assert h.actions[1].status == push_state.ACTION_STATUS_CANCELLED
    assert _late_cards(h) == []


@pytest.mark.parametrize("executed_id", [1, 2], ids=["older-id", "newer-id"])
async def test_executed_sibling_on_same_date_blocks_second_card(
    h: Harness, executed_id: int
) -> None:
    for action_id, kind in (
        (1, push_state.ACTION_CH4_TIME_STOP),
        (2, push_state.ACTION_BREAKDOWN_EXECUTE),
    ):
        status = (
            push_state.ACTION_STATUS_EXECUTED
            if action_id == executed_id
            else push_state.ACTION_STATUS_PENDING
        )
        h.add_action(action_id, symbol="NVDA", kind=kind, status=status)
    h.holdings[1] = [_lot()]
    await _run(h, h.new_cog(), THU_, 0)
    assert h.actions[3 - executed_id].status == push_state.ACTION_STATUS_CANCELLED
    assert _late_cards(h) == []


async def test_one_failed_cancel_does_not_stop_other_executions(h: Harness) -> None:
    _ch4_action(h, execute=date(2026, 11, 20))
    h.add_action(2, symbol="AAPL", kind=push_state.ACTION_CH4_TIME_STOP, execute=THU_)
    h.holdings[1] = [_lot(), stock_row("AAPL", 10.0)]
    cog = h.new_cog()
    with patch.object(
        cog, "_cancel_exit_action", new=AsyncMock(side_effect=RuntimeError("db"))
    ):
        await _run(h, cog, THU_, 0)
    assert h.actions[2].status == push_state.ACTION_STATUS_EXECUTED
    assert h.actions[1].status == push_state.ACTION_STATUS_PENDING
