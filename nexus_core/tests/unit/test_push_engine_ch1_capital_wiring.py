"""單元測試：Tier 1 乾跑的評分順序、槽位／資金守門、MDD 降檔與紅燈鎖接線。"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import pytest
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.push_engine.card_payload import (
    ComplianceSnapshot,
    _compliance_line,
)
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    DailyCounters,
    SessionContext,
)
from tests.unit.test_push_engine_dry_run import Harness, at, h
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    WED,
    Ch1Harness,
    c,
    evaluation,
    ok_allocation,
    run,
)

__all__ = ["c", "h"]

# 保留原函式；`c` fixture 會 patch 掉模組屬性
_REAL_T1_SYMBOLS = ch1._t1_p1_symbols


class Wiring:
    def __init__(self) -> None:
        self.state = "NORMAL"
        self.red: Any = False
        self.admitted: set[str] = set()
        self.holdings: Any = {}

    def _view(self, user_id: int, today: Optional[date] = None) -> Any:
        return SimpleNamespace(state=self.state)

    def _red(self, user_id: int, today: Optional[date] = None) -> bool:
        if isinstance(self.red, Exception):
            raise self.red
        return bool(self.red)

    def _holdings(self, user_id: int) -> Any:
        if isinstance(self.holdings, Exception):
            raise self.holdings
        return self.holdings

    def hold(self, *symbols: str) -> None:
        self.admitted = set(symbols)
        self.holdings = {s: 30.0 for s in symbols}


@pytest.fixture
def w(c: Ch1Harness) -> Generator[Wiring, None, None]:
    env = Wiring()
    c.result = evaluation("ENTRY")
    patches: list[Any] = [
        patch(
            "services.mdd_guard_service.get_effective_mdd_view", side_effect=env._view
        ),
        patch("services.mdd_guard_service.is_red_lockout_active", side_effect=env._red),
        patch(f"{N}._t1_p1_symbols", side_effect=lambda uid: env.admitted),
        patch(f"{N}.get_holding_quantities_strict", side_effect=env._holdings),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


def item5(row: dict[str, Any]) -> str:
    return str(row["payload"]["card"]["items"][4])


async def one(c: Ch1Harness) -> dict[str, Any]:
    await run(c, WED, 11, 45)
    rows = c.ch1_rows()
    assert len(rows) == 1
    return rows[0]


async def test_ranked_by_score_not_alphabet(c: Ch1Harness, w: Wiring) -> None:
    c.watchlist = [(1, "AAA", True), (1, "ZZZ", True)]
    spots = {"AAA": 300.0, "ZZZ": 200.0}
    original = c._load

    async def load(symbol: str, now_et: Any, *, include_skew: bool = False) -> Any:
        c.snapshot_fields = {"spot": spots[symbol]}
        return await original(symbol, now_et, include_skew=include_skew)

    async def liquidity(symbol: str, spot: float, today: date) -> bool:
        assert symbol == "ZZZ"
        return True

    c.result = evaluation("VETOED")
    with (
        patch(f"{N}.load_ch1_market_snapshot", side_effect=load),
        patch(f"{N}.load_option_liquidity", side_effect=liquidity),
    ):
        await run(c, WED, 11, 45)
    assert [i.symbol for i in c.evaluated if not i.uoa_call_sweep_ladder] == [
        "ZZZ",
        "AAA",
    ]
    score = c.ch1_rows()[0]["payload"]["diagnostics"]["ch1_score"]
    assert score["mid_price_bonus"] == 20.0
    assert score["option_liquidity_high"] is True


async def test_second_slot_would_push(c: Ch1Harness, w: Wiring) -> None:
    w.hold("AMD")
    row = await one(c)
    assert row["verdict"] == "WOULD_PUSH"
    assert row["priority"] == "P1"
    assert "MDD 等級：正常" in item5(row)
    assert "Tier 1 槽位 2/2" in item5(row)
    assert "BOXX＋現金 " in item5(row)


async def test_holdings_not_admitted_by_t1_do_not_use_slots(
    c: Ch1Harness, w: Wiring
) -> None:
    w.holdings = {"AAPL": 500.0, "MSFT": 500.0, "TSLA": None}
    row = await one(c)
    assert row["verdict"] == "WOULD_PUSH"
    assert "Tier 1 槽位 1/2" in item5(row)


async def test_two_held_slots_full(c: Ch1Harness, w: Wiring) -> None:
    w.hold("AMD", "TSM")
    row = await one(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["Tier 1 槽位已滿 2/2"]


async def test_boxx_floor_blocks(c: Ch1Harness, w: Wiring) -> None:
    # 下限 38%：300000 × 38% = 114000，BOXX 115000 只能動用 1000 → 最多 9 股
    c.allocation = ok_allocation(0.38)
    original = c._account

    async def account(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        return replace(result, nav=300000.0 if kwargs["need_nav"] else None)

    with patch(f"{N}.load_account_snapshot", side_effect=account):
        row = await one(c)
    assert row["verdict"] == "INFO"
    assert "可改以 9 股建倉" in row["reasons"]


async def test_third_entry_in_same_tick_blocked(c: Ch1Harness, w: Wiring) -> None:
    c.watchlist = [(1, s, True) for s in ("AAA", "BBB", "CCC")]
    await run(c, WED, 11, 45)
    rows = c.ch1_rows()
    assert [r["verdict"] for r in rows] == ["WOULD_PUSH", "WOULD_PUSH", "INFO"]
    assert "Tier 1 槽位 2/2" in item5(rows[1])
    assert rows[2]["reasons"] == ["Tier 1 槽位已滿 2/2"]


async def test_yellow_buys_15_single_slot_slow_bull(c: Ch1Harness, w: Wiring) -> None:
    w.state = "YELLOW_COOLDOWN"
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    row = await one(c)
    items = row["payload"]["card"]["items"]
    assert "買入 15 股" in items[0]
    assert "右側第一段慢牛豁免建倉（15 股）" in items[0]
    assert "MDD 等級：黃燈降檔 首段 15 股・單槽" in items[4]
    assert "Tier 1 槽位 1/1" in items[4]


async def test_red_lockout_builds_no_card(c: Ch1Harness, w: Wiring) -> None:
    w.state, w.red = "RED_LOCKOUT", True
    row = await one(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["MDD 紅燈鎖定：禁止新倉"]
    assert "card" not in row["payload"]


async def test_red_view_without_gate_lock_still_blocked(
    c: Ch1Harness, w: Wiring
) -> None:
    w.state, w.red = "RED_LOCKOUT", False
    row = await one(c)
    assert row["verdict"] == "INFO"
    assert "MDD 紅燈鎖定：禁止新倉" in row["reasons"]


async def test_mdd_view_failure_blocks(c: Ch1Harness, w: Wiring) -> None:
    with patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        side_effect=RuntimeError("db"),
    ):
        row = await one(c)
    assert row["reasons"] == ["MDD 狀態未知（fail-closed）"]


@pytest.mark.parametrize("failure", ["holdings", "records", "quantity"])
async def test_slot_count_unknown_blocks(
    c: Ch1Harness, w: Wiring, failure: str
) -> None:
    w.hold("AMD")
    if failure == "holdings":
        w.holdings = RuntimeError("db")
    if failure == "quantity":
        w.holdings = {"AMD": None}
    if failure == "records":
        with patch(f"{N}._t1_p1_symbols", side_effect=RuntimeError("db")):
            row = await one(c)
    else:
        row = await one(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["Tier 1 槽位數未知（fail-closed）"]


async def test_daily_counters_red_lockout_and_failure_fallback(
    h: Harness,
) -> None:
    cog = h.new_cog()
    session = SessionContext(True, at(WED, 9, 30).time(), at(WED, 16, 0).time())
    tick = mod._Tick(now_et=at(WED, 11, 45), trade_date=WED, session=session)
    with patch("services.mdd_guard_service.is_red_lockout_active", return_value=True):
        assert (await cog._daily_counters(tick, 1)).mdd_red_lockout is True
    tick.daily.clear()
    with patch(
        "services.mdd_guard_service.is_red_lockout_active",
        side_effect=RuntimeError("db"),
    ):
        assert await cog._daily_counters(tick, 1) == DailyCounters(
            DAILY_CIRCUIT_BREAKER_MAX_TRADES,
            True,
            True,
            escape_valve_block=mod.ESCAPE_VALVE_UNKNOWN_REASON,
        )
    assert push_state.MODE_DRY_RUN == ch1.MODE


@pytest.mark.parametrize(("cash", "scenario"), [(0.0, "A"), (50000.0, "B")])
async def test_card_shows_cash_scenario_from_account(
    c: Ch1Harness, w: Wiring, cash: float, scenario: str
) -> None:
    original = c._account

    async def account(*args: Any, **kwargs: Any) -> Any:
        return replace(await original(*args, **kwargs), cash=cash)

    with patch(f"{N}.load_account_snapshot", side_effect=account):
        row = await one(c)
    assert f"情境 {scenario} ｜ 通道 4 保留額度：可用" in item5(row)


@pytest.mark.parametrize(("spot", "tagged"), [(150.0, True), (265.01, False)])
async def test_mid_price_tag(
    c: Ch1Harness, w: Wiring, spot: float, tagged: bool
) -> None:
    c.snapshot_fields = {"spot": spot}
    # 基準組單一個股上限 15%：百股需 NAV 足夠
    c.nav = 200000.0
    row = await one(c)
    assert ("中價位效率標的（$150–$265）" in item5(row)) is tagged


@pytest.mark.parametrize("channel", ["STAGE0", "RS_LEADER"])
def test_regime_b_line_on_channel_2_and_3(channel: str) -> None:
    compliance = ComplianceSnapshot(
        True, 0, False, 1, 1, regime_b_total_pct=22.0, ch2_count=1, ch3_count=1
    )
    text = _compliance_line(compliance, channel=channel, premium_pct=0.0)
    assert "體制 B 雙軌曝險 22.0% / 22%（第 0 段探針: 1/1・RS 龍頭零股: 1/1）" in text


def test_t1_symbol_query_filters_user_and_tier_and_rejects_orphans() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE wall_break_events (id INTEGER PRIMARY KEY, symbol TEXT);
        CREATE TABLE wall_break_t1_sent (event_id INTEGER, user_id INTEGER, tier TEXT);
        INSERT INTO wall_break_events VALUES (1, 'AMD'), (2, 'TSM'), (3, 'MU');
        INSERT INTO wall_break_t1_sent VALUES (1, 1, 'P1'), (2, 1, 'P2'), (3, 2, 'P1');
        """
    )
    wrapper = SimpleNamespace(execute=conn.execute, close=lambda: None)
    with patch(f"{N}.get_read_connection", return_value=wrapper):
        assert _REAL_T1_SYMBOLS(1) == {"AMD"}
        conn.execute("INSERT INTO wall_break_t1_sent VALUES (99, 1, 'P1')")
        with pytest.raises(ValueError):
            _REAL_T1_SYMBOLS(1)
    conn.close()
