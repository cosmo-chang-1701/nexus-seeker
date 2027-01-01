"""盤前跳空洗盤與隔夜停損稽核接線（cogs/trading/push_engine_gap_stop.py）。

沿用 `test_push_engine_dry_run` 的 Harness；追蹤狀態與引擎持倉走真實測試資料庫。
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Literal, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from cogs.trading.push_engine_gap_stop import (
    GapStopPhase,
    freeze_washout_protection,
    short_call_contracts,
)
from database import gap_stop_state
from database import push_engine_state as push_state
from database.holdings import HoldingSlotRow
from market_analysis.push_engine.silence_gate import SignalRequest
from services.push_engine_position_sync import SyncPlan

from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,
    stock_row,
)

__all__ = ["h"]

D = WED.isoformat()
THU = WED + timedelta(days=1)
MODE = push_state.MODE_DRY_RUN

WITHDRAW = f"push_live_gap_washout_1_NVDA_{D}"
CONFIRM = f"push_live_gap_confirm_1_NVDA_{D}"
DATA = f"push_live_gap_data_1_{D}"
AUDIT = f"push_live_overnight_stop_1_{D}"
HOLD = f"push_live_overnight_stop_hold_1_{D}"
VERIFY = f"push_live_overnight_stop_verify_1_{D}"
UNREADABLE = f"push_live_overnight_stop_unreadable_1_{D}"
CONDITION = "以下僅適用於您已暫撤停損單且目前仍持有者"


class Market:
    def __init__(self, h: Harness) -> None:
        self.h = h
        self.premarket: dict[str, Optional[float]] = {}
        self.stamp: Optional[datetime] = None
        self.bars: dict[str, tuple[float, float]] = {}  # symbol -> (low, close)
        self.real: Optional[datetime] = None
        self.clock = at(WED, 9, 22, 30)
        self.slots: list[HoldingSlotRow] = []

    def now(self) -> datetime:
        return self.real or self.clock

    async def quote(
        self, symbol: str, include_extended: bool = False
    ) -> dict[str, Any]:
        if not include_extended:
            return await self.h._quote(symbol)
        price = self.premarket.get(symbol)
        stamp = self.stamp or self.clock - timedelta(minutes=2)
        return {} if price is None else {"c": price, "t": int(stamp.timestamp())}

    async def history(self, symbol: str, *args: Any, **kwargs: Any) -> pd.DataFrame:
        if symbol not in self.bars:
            return pd.DataFrame()
        low, close = self.bars[symbol]
        start = datetime(WED.year, WED.month, WED.day, 9, 30)
        return pd.DataFrame(
            {"Open": [close], "High": [close], "Low": [low], "Close": [close]},
            index=pd.DatetimeIndex([start]),
        )


@pytest.fixture
def m(h: Harness) -> Generator[Market, None, None]:
    market = Market(h)
    patches: list[Any] = [
        patch.object(GapStopPhase, "_real_now", lambda self: market.now()),
        patch(f"{M}.get_quote", side_effect=market.quote),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(side_effect=market.history),
        ),
        patch(
            f"{M}.get_holding_slot_rows_strict",
            side_effect=lambda uid: list(market.slots),
        ),
    ]
    for p in patches:
        p.start()
    try:
        yield market
    finally:
        for p in reversed(patches):
            p.stop()


def order(
    symbol: str = "NVDA",
    stop: float = 95.0,
    qty: float = 100.0,
    user_id: int = 1,
    created: str = "2026-11-20 15:00:00",
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "symbol": symbol,
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "stop_price": stop,
        "quantity": qty,
        "created_at": created,
    }


def short_call(symbol: str = "NVDA", contracts: int = 1) -> tuple[Any, ...]:
    return (1, symbol, "call", 120.0, "2027-01-15", 1.0, -contracts, 100.0, 0, 0)


async def tick(cog: PushEngineDryRunCog, m: Market, now: datetime) -> None:
    m.clock = now
    await cog.run_tick(now)


def keys(h: Harness) -> list[str]:
    return [str(c.kwargs.get("dedup_key")) for c in h.mocks["notify"].await_args_list]


def card(h: Harness, key: str) -> str:
    for call in h.mocks["notify"].await_args_list:
        if call.kwargs.get("dedup_key") == key:
            embed = call.kwargs["embed"]
            return f"{embed.title}\n{embed.description}"
    raise AssertionError(f"沒有送出 {key}：{keys(h)}")


def state_of(symbol: str = "NVDA", user_id: int = 1) -> Optional[str]:
    rows = {r.symbol: r for r in gap_stop_state.get_open_washouts(user_id, MODE)}
    row = rows.get(symbol)
    return None if row is None else row.state


def holding(h: Harness, qty: float = 100.0, price: float = 100.0) -> None:
    h.holdings[1] = [stock_row("NVDA", qty)]
    h.orders = [order(qty=qty)]
    h.prices["NVDA"] = price


async def detect(h: Harness, m: Market, premarket: float = 90.0) -> PushEngineDryRunCog:
    holding(h)
    m.premarket["NVDA"] = premarket
    cog = h.new_cog()
    await tick(cog, m, at(WED, 9, 22, 30))
    return cog


# ── 盤前判定 ─────────────────────────────────────────────────────────
async def test_detection_stores_state_and_sends_withdraw_card(
    h: Harness, m: Market
) -> None:
    cog = await detect(h, m)
    assert keys(h) == [WITHDRAW]
    text = card(h, WITHDRAW)
    assert "[P0 緊急風控] NVDA｜盤前跳空洗盤：可暫撤停損" in text
    assert "盤前價 90.00 低於停損觸發價 95.00" in text
    assert state_of() == "DETECTED"
    await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [WITHDRAW]


@pytest.mark.parametrize("minute", [17, 32])
async def test_no_detection_outside_pre_open_ticks(
    h: Harness, m: Market, minute: int
) -> None:
    holding(h, price=100.0)
    m.premarket["NVDA"] = 90.0
    await tick(h.new_cog(), m, at(WED, 9, minute, 30))
    assert WITHDRAW not in keys(h)
    assert state_of() is None


async def test_catch_up_grid_time_after_open_does_not_advise_withdraw(
    h: Harness, m: Market
) -> None:
    holding(h)
    m.premarket["NVDA"] = 90.0
    m.real = at(WED, 9, 31)
    await tick(h.new_cog(), m, at(WED, 9, 27, 30))
    assert keys(h) == []
    assert state_of() is None


async def test_stale_quote_retries_then_one_merged_warning(
    h: Harness, m: Market
) -> None:
    h.holdings[1] = [stock_row("NVDA", 100.0), stock_row("AMD", 50.0)]
    h.orders = [order(), order("AMD", qty=50.0)]
    m.premarket = {"NVDA": 90.0, "AMD": 90.0}
    m.stamp = at(WED - timedelta(days=1), 16, 0)
    cog = h.new_cog()
    await tick(cog, m, at(WED, 9, 22, 30))
    assert keys(h) == []
    await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [DATA]
    text = card(h, DATA)
    assert "[P2 風控提醒]" in text and "AMD、NVDA" in text and "保留原停損單" in text
    assert h.mocks["notify"].await_args.args[2] == "push_engine_p2_watch"
    assert state_of() is None


async def test_price_above_trigger_boxx_and_minus3x_are_ignored(
    h: Harness, m: Market
) -> None:
    h.holdings[1] = [
        stock_row("NVDA", 100.0),
        stock_row("BOXX", 100.0),
        stock_row("SQQQ", 100.0),
    ]
    h.orders = [order(), order("BOXX"), order("SQQQ")]
    m.premarket = {"NVDA": 95.0, "BOXX": 1.0, "SQQQ": 1.0}
    await tick(h.new_cog(), m, at(WED, 9, 27, 30))
    assert keys(h) == []


async def test_pre_market_new_entries_and_boxx_stay_blocked(
    h: Harness, m: Market
) -> None:
    cog = await detect(h, m)
    pre = await _tick_at(cog, at(WED, 9, 27, 30))
    kinds: tuple[Literal["NEW_POSITION", "ADD_POSITION"], ...] = (
        "NEW_POSITION",
        "ADD_POSITION",
    )
    for kind in kinds:
        decision = await cog._gate(
            pre,
            1,
            SignalRequest(priority="P1", kind=kind, symbol="NVDA"),
            commit_cooldown=False,
        )
        assert not decision.allowed
    # BOXX 歸集（核心輪動階段）盤前完全不評估，也不認領任何主動交易額度
    h.mocks["decide"].assert_not_awaited()
    h.mocks["claim"].assert_not_awaited()
    assert keys(h) == [WITHDRAW]


# ── 首根 15 分 K ─────────────────────────────────────────────────────
async def test_body_close_below_advises_manual_exit_with_cc_first(
    h: Harness, m: Market
) -> None:
    cog = await detect(h, m)
    h.portfolio[1] = [short_call()]
    m.bars["NVDA"] = (88.0, 92.0)
    h.orders = []
    h.prices["NVDA"] = 92.0
    await tick(cog, m, at(WED, 9, 57, 30))
    text = card(h, CONFIRM)
    body = text.split("\n", 1)[1]
    assert body.startswith("🔴") and "先平倉 Covered Call" in body.split("\n")[0]
    assert "僅適用於您已暫撤停損單且目前仍持有者" in text
    assert "僅當現價回到 95.00 之上時" in text
    assert state_of() == "EXIT_ADVISED"
    await tick(cog, m, at(WED, 10, 7, 30))
    assert keys(h).count(CONFIRM) == 1


async def test_wick_only_break_holds_and_asks_to_rehang(h: Harness, m: Market) -> None:
    cog = await detect(h, m)
    m.bars["NVDA"] = (80.0, 96.0)  # 影線跌破、實體守住
    h.orders = []
    await tick(cog, m, at(WED, 9, 57, 30))
    text = card(h, CONFIRM)
    assert "[P2 風控提醒] NVDA｜首根 15 分 K 守住：待重掛停損" in text
    assert "應保護股數 100 股" in text and "不得低於 95.00" in text
    assert "僅限應保護股數" in text
    assert state_of() == "PENDING_REHANG"


async def test_manual_exit_suppressed_after_stop_out(h: Harness, m: Market) -> None:
    """未撤的登記單照常走既有停損路徑，且不再推手動出場卡。"""
    cog = await detect(h, m)
    m.bars["NVDA"] = (88.0, 92.0)
    h.prices["NVDA"] = 92.0
    await tick(cog, m, at(WED, 9, 32, 30))
    assert f"push_live_stopout_1_NVDA_{D}" in keys(h)
    h.mocks["mark_stopout"].assert_awaited()
    await tick(cog, m, at(WED, 9, 57, 30))
    assert CONFIRM not in keys(h)
    # 已觸價的登記單不能當作仍有保護：稽核要求先確認成交、不結案
    await tick(cog, m, at(WED, 10, 2, 30))
    assert "今日已記錄停損觸價" in card(h, AUDIT)
    assert "無法讀取" not in card(h, AUDIT)
    assert state_of() == "DETECTED"


async def test_missing_bar_retries_then_warns_and_keeps_row_open(
    h: Harness, m: Market
) -> None:
    cog = await detect(h, m)
    h.orders = []
    await tick(cog, m, at(WED, 9, 57, 30))
    await tick(cog, m, at(WED, 10, 2, 30))
    assert CONFIRM not in keys(h)
    await tick(cog, m, at(WED, 10, 7, 30))
    assert "缺資料" in card(h, CONFIRM)
    assert state_of() == "DETECTED"


async def test_undelivered_card_retries_and_disabled_channel_settles(
    h: Harness, m: Market
) -> None:
    holding(h)
    m.premarket["NVDA"] = 90.0
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=True)):
        await tick(cog, m, at(WED, 9, 22, 30))
        h.mocks["notify"].return_value = True
        await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [WITHDRAW, WITHDRAW]
    assert WITHDRAW in h.delivered

    h.mocks["notify"].reset_mock()
    h.delivered.clear()
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=False)):
        await tick(cog, m, at(WED, 9, 22, 30))
        await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [WITHDRAW]


async def test_restart_between_detection_confirmation_and_audit(
    h: Harness, m: Market
) -> None:
    await detect(h, m)
    m.bars["NVDA"] = (88.0, 96.0)
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 9, 57, 30))
    assert state_of() == "PENDING_REHANG"
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    await tick(h.new_cog(), m, at(WED, 10, 7, 30))
    assert keys(h) == [WITHDRAW, CONFIRM, AUDIT]


async def test_exit_action_today_skips_cards_and_is_rechecked_post_close(
    h: Harness, m: Market
) -> None:
    holding(h)
    h.orders = []
    h.add_action(1, symbol="NVDA", kind=push_state.ACTION_CH4_TIME_STOP)
    cog = h.new_cog()
    await tick(cog, m, at(WED, 10, 2, 30))
    assert AUDIT not in keys(h)
    await tick(cog, m, at(WED, 16, 17, 30))
    assert "NVDA" in card(h, VERIFY) and "請立即掛回" in card(h, VERIFY)


# ── 隔夜稽核 ─────────────────────────────────────────────────────────
async def test_share_reduction_then_rehang(h: Harness, m: Market) -> None:
    h.holdings[1] = [stock_row("NVDA", 60.0)]
    h.orders = [order(qty=100.0)]
    h.prices["NVDA"] = 100.0
    cog = h.new_cog()
    await tick(cog, m, at(WED, 10, 2, 30))
    text = card(h, AUDIT)
    body = text.split("\n", 1)[1]
    assert body.split("\n")[1].startswith("• [P0] NVDA｜超掛：持倉 60 股")
    assert "委託 100 股（差 +40）" in text
    assert "停損單股數超過應保護股數" in text and "應保護股數 60 股" in text

    h.mocks["notify"].reset_mock()
    h.delivered.clear()
    h.orders = [order(qty=60.0)]
    await tick(h.new_cog(), m, at(WED, 10, 7, 30))
    assert keys(h) == []


async def test_covered_call_lots_reduce_required_shares(h: Harness, m: Market) -> None:
    h.holdings[1] = [stock_row("NVDA", 250.0)]
    h.portfolio[1] = [short_call(contracts=2)]
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    assert "應保護股數 50 股" in card(h, AUDIT)


async def test_merged_cards_order_long_term_and_unknown(h: Harness, m: Market) -> None:
    h.holdings[1] = [
        stock_row("AAPL", float("nan")),
        stock_row("MSFT", 10.0),
        stock_row("NVDA", 100.0),
        stock_row("SPY", 10.0),
    ]
    h.orders = []
    m.slots = [HoldingSlotRow("MSFT", 10.0, True)]
    await gap_stop_state.save_detected(1, MODE, "NVDA", "2026-12-01", 95.0, 90.0)
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    text = card(h, AUDIT)
    assert text.index("NVDA") < text.index("AAPL")
    assert "（跳空洗盤追蹤中）" in text
    assert "無法確認" in text
    assert "MSFT" not in text and "SPY" not in text
    assert text.count("請僅保留一張停損單") == 1
    assert "MSFT" in card(h, HOLD) and "[P2 風控提醒]" in card(h, HOLD)


async def test_several_users_get_their_own_cards(h: Harness, m: Market) -> None:
    h.user_ids = [1, 2]
    h.holdings[1] = [stock_row("NVDA", 100.0)]
    h.holdings[2] = [stock_row("AMD", 10.0)]
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    second = f"push_live_overnight_stop_2_{D}"
    assert "NVDA" in card(h, AUDIT) and "AMD" not in card(h, AUDIT)
    assert "AMD" in card(h, second) and "NVDA" not in card(h, second)


async def test_unreadable_orders_retry_then_manual_check(h: Harness, m: Market) -> None:
    holding(h)
    cog = h.new_cog()
    with patch(f"{M}.get_all_active_orders", side_effect=RuntimeError("db")):
        for minute in (2, 7, 12):
            await tick(cog, m, at(WED, 10, minute, 30))
        assert UNREADABLE not in keys(h)
        await tick(cog, m, at(WED, 10, 17, 30))
    assert "無法讀取停損單，請人工確認" in card(h, UNREADABLE)
    assert AUDIT not in keys(h)
    # 10:00 未實際稽核過：收盤後稽核完整持股（重啟亦同）
    h.orders = []
    await tick(cog, m, at(WED, 16, 17, 30))
    assert "NVDA" in card(h, VERIFY) and "找不到停損賣單" in card(h, VERIFY)


async def test_row_resolves_when_protected_and_stays_open_otherwise(
    h: Harness, m: Market
) -> None:
    holding(h)
    h.orders = []
    await gap_stop_state.save_detected(1, MODE, "NVDA", "2026-12-01", 95.0, 90.0)
    cog = h.new_cog()
    await tick(cog, m, at(WED, 10, 2, 30))
    assert state_of() == "DETECTED"
    await tick(cog, m, at(WED, 16, 17, 30))
    assert VERIFY in keys(h)
    h.orders = [order()]
    await tick(cog, m, at(THU, 10, 2, 30))
    assert state_of() is None


async def test_row_resolves_when_shares_are_gone(h: Harness, m: Market) -> None:
    await gap_stop_state.save_detected(1, MODE, "NVDA", "2026-12-01", 95.0, 90.0)
    h.holdings[1] = []
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    assert keys(h) == []
    assert state_of() is None


@pytest.mark.parametrize(
    ("trade_date", "remaining"), [("2026-12-01", None), (D, "DETECTED")]
)
async def test_excluded_washout_row_is_retired_only_from_prior_days(
    h: Harness, m: Market, trade_date: str, remaining: Optional[str]
) -> None:
    h.holdings[1] = [stock_row("NVDA", 100.0)]
    h.orders = []
    await gap_stop_state.save_detected(1, MODE, "SPY", trade_date, 95.0, 90.0)
    await gap_stop_state.save_detected(1, MODE, "NVDA", "2026-12-01", 95.0, 90.0)
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    assert keys(h) == [AUDIT]
    text = card(h, AUDIT)
    assert "SPY" not in text
    assert "NVDA" in text and "（跳空洗盤追蹤中）" in text
    assert state_of("SPY") == remaining
    assert state_of("NVDA") == "DETECTED"


async def test_failed_washout_retirement_does_not_abort_the_audit(
    h: Harness, m: Market
) -> None:
    h.holdings[1] = [stock_row("NVDA", 100.0)]
    h.orders = []
    for symbol in ("QQQ", "SPY"):
        await gap_stop_state.save_detected(1, MODE, symbol, "2026-12-01", 95.0, 90.0)
    with patch.object(
        gap_stop_state, "set_washout_state", side_effect=RuntimeError("db")
    ) as write:
        await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    assert [c.args[2] for c in write.await_args_list] == ["QQQ", "SPY"]
    assert "NVDA" in card(h, AUDIT)


async def test_anomaly_summary_overflow_lists_every_symbol(
    h: Harness, m: Market
) -> None:
    symbols = [f"S{i:02d}" for i in range(40)]
    h.holdings[1] = [stock_row(symbol, 10.0) for symbol in symbols]
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    text = card(h, AUDIT)
    listed = next(line for line in text.split("\n") if "檔停損異常：" in line)
    detailed = [s for s in symbols if f"[P0] {s}｜" in text]
    assert 0 < len(detailed) < len(symbols)
    assert listed.split("：", 1)[1].split("、") == symbols[len(detailed) :]
    assert "…" not in text


@pytest.mark.parametrize("symbol", ["NVDA", "SPY", "QQQ", "BOXX"])
async def test_orphan_order_without_holding(h: Harness, m: Market, symbol: str) -> None:
    h.holdings[1] = []
    h.orders = [order(symbol)]
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    if symbol != "NVDA":
        assert keys(h) == []
        return
    text = card(h, AUDIT)
    assert "[P0] NVDA｜殘留單：持倉 0 股" in text and "掛回單一張" not in text


async def test_long_term_wrong_quantity_is_p0_but_missing_stays_p2(
    h: Harness, m: Market
) -> None:
    h.holdings[1] = [stock_row("NVDA", 60.0), stock_row("MSFT", 10.0)]
    h.orders = [order(qty=100.0)]
    m.slots = [
        HoldingSlotRow("NVDA", 60.0, True),
        HoldingSlotRow("MSFT", 10.0, True),
    ]
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    urgent, hold = card(h, AUDIT), card(h, HOLD)
    assert "[P0] NVDA｜超掛" in urgent and "MSFT" not in urgent
    assert "[P2] MSFT｜漏掛" in hold and "NVDA" not in hold


# ── 觸價後的重掛指引 ─────────────────────────────────────────────────
@pytest.mark.parametrize("order_removed", [False, True])
async def test_touched_then_close_above_asks_to_confirm_fill(
    h: Harness, m: Market, order_removed: bool
) -> None:
    cog = await detect(h, m)
    h.prices["NVDA"] = 92.0  # 09:32 觸價（登記單未撤）
    await tick(cog, m, at(WED, 9, 32, 30))
    assert f"push_live_stopout_1_NVDA_{D}" in keys(h)
    if order_removed:
        h.orders = []
    m.bars["NVDA"] = (88.0, 96.0)
    await tick(cog, m, at(WED, 9, 57, 30))
    text = card(h, CONFIRM)
    assert "今日已觸價：請先確認成交" in text
    assert "請先向券商確認是否成交並更新持股" in text
    assert "僅在仍有持股" in text
    assert "續抱" not in text and "應保護股數 100 股" not in text
    await tick(cog, m, at(WED, 10, 2, 30))
    audit = card(h, AUDIT)
    assert "停損保護狀態待確認" in audit and "更新持股" in audit
    assert "無法讀取" not in audit and "應保護股數 100 股" not in audit
    await tick(cog, m, at(WED, 16, 17, 30))
    verify = card(h, VERIFY)
    assert "停損保護狀態待確認" in verify and "請立即掛回" in verify
    assert state_of() == "PENDING_REHANG"


async def test_replaced_order_after_stop_out_is_trusted(h: Harness, m: Market) -> None:
    cog = await detect(h, m)
    h.prices["NVDA"] = 92.0
    await tick(cog, m, at(WED, 9, 32, 30))
    h.orders = [order(created=f"{D} 14:40:00")]  # 開盤後（09:40 ET）重新登記
    h.prices["NVDA"] = 100.0
    m.bars["NVDA"] = (88.0, 96.0)
    await tick(cog, m, at(WED, 9, 57, 30))
    assert "續抱" in card(h, CONFIRM)
    await tick(cog, m, at(WED, 10, 2, 30))
    assert AUDIT not in keys(h)
    assert state_of() is None


async def test_protected_order_with_close_above_states_the_condition(
    h: Harness, m: Market
) -> None:
    cog = await detect(h, m)  # 未撤單、未觸價
    m.bars["NVDA"] = (96.0, 98.0)
    await tick(cog, m, at(WED, 9, 57, 30))
    body = card(h, CONFIRM).split("\n", 1)[1]
    first = body.split("\n")[0]
    assert CONDITION in first and "切勿再下第二張" in first
    await tick(cog, m, at(WED, 10, 2, 30))
    assert AUDIT not in keys(h)
    assert state_of() is None


# ── 讀取失敗 ─────────────────────────────────────────────────────────
def broken_actions() -> Any:
    return patch.object(
        push_state, "get_actions_for_date", side_effect=RuntimeError("db")
    )


async def test_unreadable_exit_actions_never_advise_withdraw(
    h: Harness, m: Market
) -> None:
    holding(h)
    m.premarket["NVDA"] = 90.0
    cog = h.new_cog()
    with broken_actions():
        await tick(cog, m, at(WED, 9, 22, 30))
        assert keys(h) == []
        await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [DATA]
    assert "保留原停損單" in card(h, DATA)
    assert state_of() is None


async def test_exit_actions_recover_on_retry(h: Harness, m: Market) -> None:
    holding(h)
    m.premarket["NVDA"] = 90.0
    cog = h.new_cog()
    with broken_actions():
        await tick(cog, m, at(WED, 9, 22, 30))
    await tick(cog, m, at(WED, 9, 27, 30))
    assert keys(h) == [WITHDRAW]
    m.bars["NVDA"] = (96.0, 98.0)
    with broken_actions():
        await tick(cog, m, at(WED, 9, 57, 30))
    assert CONFIRM not in keys(h)
    await tick(cog, m, at(WED, 10, 2, 30))
    assert CONFIRM in keys(h)


async def test_unreadable_exit_actions_do_not_narrow_the_audit(
    h: Harness, m: Market
) -> None:
    holding(h)
    h.orders = []
    with broken_actions():
        await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    assert "NVDA" in card(h, AUDIT)


@pytest.mark.parametrize("source", ["actions", "orders"])
async def test_post_close_unreadable_retries_then_manual_check(
    h: Harness, m: Market, source: str
) -> None:
    holding(h)
    await gap_stop_state.save_detected(1, MODE, "NVDA", D, 95.0, 90.0)
    broken = (
        broken_actions()
        if source == "actions"
        else patch(f"{M}.get_all_active_orders", side_effect=RuntimeError("db"))
    )
    cog = h.new_cog()
    with broken:
        await tick(cog, m, at(WED, 16, 17, 30))
        await tick(cog, m, at(WED, 16, 22, 30))
        assert VERIFY not in keys(h)
        await tick(cog, m, at(WED, 16, 27, 30))
    assert "無法讀取停損單，請人工確認" in card(h, VERIFY)
    assert state_of() == "DETECTED"


async def test_contract_read_failure_is_unconfirmed(h: Harness, m: Market) -> None:
    cog = await detect(h, m)
    m.bars["NVDA"] = (96.0, 98.0)
    with patch(f"{M}.get_user_portfolio", side_effect=RuntimeError("db")):
        await tick(cog, m, at(WED, 9, 57, 30))
        for minute in (2, 7, 12):
            await tick(cog, m, at(WED, 10, minute, 30))
        assert AUDIT not in keys(h)
        await tick(cog, m, at(WED, 10, 17, 30))
    assert "系統無法確認" in card(h, CONFIRM)
    assert "無法確認" in card(h, AUDIT) and "系統無法確認" in card(h, AUDIT)
    assert state_of() == "PENDING_REHANG"


async def test_fractional_contracts_use_one_rule(h: Harness, m: Market) -> None:
    cog = await detect(h, m)
    h.portfolio[1] = [(1, "NVDA", "call", 120.0, "2027-01-15", 1.0, -0.5, 1.0, 0, 0)]
    m.bars["NVDA"] = (96.0, 98.0)
    await tick(cog, m, at(WED, 9, 57, 30))
    await tick(cog, m, at(WED, 10, 2, 30))
    assert "系統無法確認" in card(h, CONFIRM)
    assert "系統無法確認" in card(h, AUDIT)


# ── 收盤後複查 ───────────────────────────────────────────────────────
async def test_post_close_covers_audit_that_never_delivered(
    h: Harness, m: Market
) -> None:
    holding(h)
    h.holdings[1].append(stock_row("MSFT", 10.0))
    h.orders = []
    m.slots = [HoldingSlotRow("MSFT", 10.0, True)]
    cog = h.new_cog()
    h.mocks["notify"].return_value = False
    with patch(f"{M}.is_channel_enabled", new=AsyncMock(return_value=True)):
        for minute in (2, 7, 12, 17):
            await tick(cog, m, at(WED, 10, minute, 30))
    h.mocks["notify"].return_value = True
    h.mocks["notify"].reset_mock()
    h.delivered.clear()
    await tick(cog, m, at(WED, 16, 17, 30))
    assert "NVDA" in card(h, VERIFY) and "MSFT" not in card(h, VERIFY)
    assert "MSFT" in card(h, HOLD)


async def test_post_close_covers_audit_that_never_ran(h: Harness, m: Market) -> None:
    holding(h)
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 16, 17, 30))
    assert "NVDA" in card(h, VERIFY)


async def test_post_close_skips_full_audit_after_delivered_audit(
    h: Harness, m: Market
) -> None:
    holding(h)
    h.orders = []
    await tick(h.new_cog(), m, at(WED, 10, 2, 30))
    await tick(h.new_cog(), m, at(WED, 16, 17, 30))
    assert keys(h) == [AUDIT]


async def test_post_close_minus3x_says_finish_the_exit(h: Harness, m: Market) -> None:
    h.holdings[1] = [stock_row("SQQQ", 100.0)]
    h.orders = []
    h.prices["SQQQ"] = 10.0
    h.add_action(1, symbol="SQQQ", kind=push_state.ACTION_MINUS3X_LIQUIDATE)
    await tick(h.new_cog(), m, at(WED, 16, 17, 30))
    text = card(h, VERIFY)
    assert "清倉尚未完成" in text and "請先完成出清" in text
    assert "掛回單一張" not in text and "請僅保留一張停損單" not in text


@pytest.mark.parametrize("leftover", [True, False])
async def test_post_close_minus3x_leftover_stop_asks_to_cancel(
    h: Harness, m: Market, leftover: bool
) -> None:
    h.holdings[1] = []
    h.orders = [order("SQQQ")] if leftover else []
    h.add_action(1, symbol="SQQQ", kind=push_state.ACTION_MINUS3X_LIQUIDATE)
    await tick(h.new_cog(), m, at(WED, 16, 17, 30))
    if not leftover:
        assert keys(h) == []
        return
    text = card(h, VERIFY)
    assert "SQQQ 隔夜停損稽核：持倉為 0 但仍有停損單" in text and "請立即撤單" in text
    assert "清倉尚未完成" not in text and "仍登記持股" not in text


# ── 保護狀態凍結與備兌口數 ───────────────────────────────────────────
def test_protection_state_keeps_pre_withdrawal_value() -> None:
    old = push_state.EnginePosition(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH4,
        shares=100.0,
        avg_cost=90.0,
        stage=1,
        capital_pct=None,
        breakout_wall=None,
        opened_trade_date="2026-12-01",
        stop_price=95.0,
    )
    meta = push_state.Ch4Meta(symbol="NVDA", stop_price=95.0, breakeven_locked=True)
    plan = SyncPlan(
        upserts=(replace(old, shares=60.0, stop_price=85.0),),
        new_ch4_meta=(replace(meta, stop_price=85.0, breakeven_locked=False),),
    )
    frozen = freeze_washout_protection(plan, [old], {"NVDA": meta}, frozenset({"NVDA"}))
    assert frozen.upserts == (replace(old, shares=60.0),)
    assert frozen.new_ch4_meta == ()
    # 上調停損照常生效
    raised = freeze_washout_protection(
        SyncPlan(upserts=(replace(old, stop_price=97.0),)),
        [old],
        {"NVDA": meta},
        frozenset({"NVDA"}),
    )
    assert raised.upserts[0].stop_price == 97.0


async def test_position_sync_keeps_breakeven_lock_while_row_open(
    h: Harness, m: Market
) -> None:
    from tests.unit.test_push_engine_dry_run import _REAL_POSITION_SYNC

    await push_state.upsert_engine_position(
        1,
        MODE,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH4,
            shares=100.0,
            avg_cost=90.0,
            stage=1,
            capital_pct=None,
            breakout_wall=None,
            opened_trade_date="2026-12-01",
            stop_price=95.0,
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        MODE,
        push_state.Ch4Meta(symbol="NVDA", stop_price=95.0, breakeven_locked=True),
    )
    await gap_stop_state.save_detected(1, MODE, "NVDA", D, 95.0, 90.0)
    h.holdings[1] = [stock_row("NVDA", 100.0, 90.0)]
    cog = h.new_cog()
    with patch(f"{M}.get_user_active_orders", return_value=[]):
        await _REAL_POSITION_SYNC(cog, await _tick_at(cog, at(WED, 9, 32, 30)))
    meta = push_state.get_ch4_meta(1, MODE, "NVDA")
    assert meta is not None and meta.breakeven_locked and meta.stop_price == 95.0


def test_short_call_contracts() -> None:
    expired = (2, "NVDA", "call", 120.0, "2026-11-20", 1.0, -3, 100.0)
    assert short_call_contracts([short_call(), expired], WED) == {"NVDA": 1.0}
    assert short_call_contracts([(1, "NVDA")], WED) is None
    assert short_call_contracts(None, WED) is None
