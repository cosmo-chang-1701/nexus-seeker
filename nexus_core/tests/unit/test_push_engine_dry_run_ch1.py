"""單元測試：乾跑 Cog 的 Tier 1 評估與 OpEx 歸檔／重估階段。

沿用 `test_push_engine_dry_run` 的 Harness（Cog 端外部依賴），本檔另外 patch 自選清單、
市場快照、帳戶快照、引擎持倉、財報嚴格查詢與 OpEx 清單；不打任何網路。
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import pathlib
import time
from collections.abc import Generator
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import market_time
import pytest
from cogs.embed_builders._core import NexusEmbed
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import previous_trading_day
from market_analysis.push_engine.card_payload import CardRefused
from market_analysis.push_engine.ch1_mechanisms import (
    PinNoiseResult,
    RetestPlan,
    empty_pin_result,
)
from market_analysis.push_engine.channel1_right_side import (
    Ch1Inputs,
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.correlation_caps import (
    CorrelationRoom,
    exempt_room,
)
from market_analysis.push_engine.common import (
    EntryEvaluation,
    EntryStatus,
    MomentumSnapshot,
)
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_allocation import AllocationTarget
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    create_intraday_sto_cap,
    review_sto_cap_post_market,
    verify_sto_cap_next_day_oi,
)
from services.account_snapshot import AccountSnapshot, RotationLeg
from services.core_rotation_service import RotationMarketContext, UserAllocation
from services.core_rotation_target_tracker import FundingLedger
from services.dte5_wall_service import EntryWall
from services.push_engine_ch1_inputs import Ch1MarketSnapshot, EdgePinNoise
from services.push_engine_ch4_pathc_inputs import PathCMarketData
from tests.unit.test_push_engine_dry_run import Harness, M, at, h

__all__ = ["h"]

N = "cogs.trading.push_engine_ch1"
WED = date(2026, 12, 2)
THU = date(2026, 12, 3)
FRI = date(2026, 12, 4)
MON = date(2026, 12, 7)
MONTHLY = date(2026, 12, 18)


def ok_allocation(floor: float = 0.0) -> UserAllocation:
    """配置目標可用、下限 `floor`、允許賣核心、帳本為空。"""
    target = AllocationTarget(True, floor, 0.1, True, True, False, ())
    return UserAllocation(
        "OK",
        "A",
        target,
        "A|test",
        False,
        None,
        (),
        funding_ledger=FundingLedger(),
    )


def rotation_legs(
    boxx_price: Optional[float] = 115.0, boxx_shares: float = 1000.0
) -> dict[str, RotationLeg]:
    stamp = int(time.time())
    return {
        "BOXX": RotationLeg("BOXX", boxx_shares, boxx_price, stamp, 0.0),
        "SPY": RotationLeg("SPY", 0.0, 600.0, stamp, 0.0),
        "QQQ": RotationLeg("QQQ", 0.0, 500.0, stamp, 0.0),
    }


def snapshot(symbol: str, now_et: datetime, **overrides: Any) -> Ch1MarketSnapshot:
    base = Ch1MarketSnapshot(
        symbol=symbol,
        now_et=now_et,
        spot=100.0,
        session_vwap=99.0,
        atr_15m=0.5,
        atr_1d=None,
        call_wall=110.0,
        put_wall=90.0,
        gex_profile={110.0: 5.0},
        net_gex=1.0,
        gex_age_minutes=5.0,
        gex_is_stale=False,
        stock_gamma_flip=95.0,
        structure_invalidation=97.0,
        prev_call_wall=105.0,
        retest_old_wall=None,
        volume_breakout=False,
        momentum=MomentumSnapshot(),
        max_pain=100.0,
        max_pain_degraded=False,
        earnings_date=None,
        pin_payload_present=False,
        pin=None,
        monthly_target=MONTHLY,
        data_gaps=(),
    )
    return replace(base, **overrides)


def evaluation(status: EntryStatus, **overrides: Any) -> EntryEvaluation:
    entry = status == "ENTRY"
    base = EntryEvaluation(
        channel="CH1",
        symbol="NVDA",
        status="VETOED",
        priority="P1" if entry else ("P2" if status == "WATCH" else None),
        stage=1,
        target_shares=30 if entry else 0,
        target_capital_pct=None,
        entry_price=100.0 if entry else None,
        stop_price=98.0 if entry else None,
        risk_per_share=2.0,
        reward_per_share=10.0,
        rr=5.0,
        max_loss_pct_nav=None,
        max_pain_premium_pct=0.0,
        breakout_wall=None,
        new_call_wall=None,
        reasons=() if status != "VETOED" else ("測試否決",),
        notes=("測試備註",),
    )
    return replace(base, status=status, **overrides)


RETEST_PLAN = RetestPlan(
    stage=1,
    prev_call_wall=98.0,
    current_call_wall=110.0,
    floor=96.0,
    failure_line=95.0,
    mid=97.0,
    upside_pct=13.4,
    risk_per_share=2.0,
    rr=6.5,
    threshold=1.2,
    in_zone=False,
    live_reward=None,
    live_risk=None,
    live_rr=None,
    live_stop=None,
)


def noise_result() -> PinNoiseResult:
    return replace(
        empty_pin_result("NOISE", "測試釘住"),
        weekly_call_wall=110.0,
        weekly_expiry=FRI,
        weekly_dte=1,
        weekly_oi_share=0.6,
        ex_weekly_call_wall=120.0,
        ex_weekly_upside_pct=20.0,
        monthly_expiry=MONTHLY,
    )


def noise_snapshot_fields(now_et: datetime) -> dict[str, Any]:
    return {
        "pin_payload_present": True,
        "pin": EdgePinNoise(
            as_of_utc=now_et.astimezone(timezone.utc),
            as_of_et_date=now_et.date(),
            complete=True,
            call_wall=110.0,
            weekly_expiries=(FRI,),
            monthly_expiry=MONTHLY,
            weekly_oi_share=0.6,
            weekly_gex_share=0.4,
            ex_weekly_call_wall=120.0,
        ),
    }


class Ch1Harness:
    def __init__(self, base: Harness) -> None:
        self.base = base
        self.watchlist: Any = [(1, "NVDA", True)]
        self.snapshot_fields: dict[str, Any] = {}
        self.loaded: list[str] = []
        self.include_skew: list[bool] = []
        self.result: EntryEvaluation = evaluation("VETOED")
        self.evaluated: list[Ch1Inputs] = []
        # 影子評估（uoa_call_sweep_ladder=True）的回傳值；None 時沿用 result
        self.shadow_result: Optional[EntryEvaluation] = None
        self.shadow_error: Optional[Exception] = None
        self.positions: Any = []
        self.held: Optional[float] = 0.0
        self.boxx_price: Optional[float] = 115.0
        self.non_boxx_equity: Optional[float] = None
        self.nav_calls: int = 0
        self.strict: Any = None
        self.items: list[push_state.OpexReevalItem] = []
        self.added: list[tuple[Any, ...]] = []
        self.add_error: Optional[Exception] = None
        self.archive_error: Optional[Exception] = None
        self.expired: list[str] = []
        self.record_entry_card: AsyncMock = AsyncMock(return_value=1)
        self.allocation: UserAllocation = ok_allocation()
        self.record_funding: AsyncMock = AsyncMock(return_value=True)
        self.release_funding: AsyncMock = AsyncMock(return_value=True)
        self.archived_weeks: list[str] = []
        self.nav: float = 100000.0
        # 預設不收緊測試停損：ATR 極寬、結構低點極低、非四巫日
        self.sizing_inputs = EntrySizingInputs(
            atr_1d=1000.0, structural_low=0.01, is_quad_witching=False
        )
        self.sizing_error: Optional[BaseException] = None
        self.sizing_calls: list[tuple[str, date, bool]] = []
        # DTE>=5 牆位替身：預設與快照的 call_wall 相同；測缺牆／紙牆時覆寫
        self.entry_wall: Optional[EntryWall] = None
        self.entry_wall_calls: list[tuple[str, float]] = []
        self.snapshot_walls: dict[str, Optional[float]] = {}
        # 主題／板塊額度預設不受限；相關性接線另由 test_entry_correlation_wiring 驗證
        self.room: CorrelationRoom = exempt_room()

    async def _sizing(
        self, symbol: str, trade_date: date, *, need_daily: bool = True
    ) -> EntrySizingInputs:
        self.sizing_calls.append((symbol, trade_date, need_daily))
        if self.sizing_error is not None:
            raise self.sizing_error
        if need_daily:
            return self.sizing_inputs
        return replace(self.sizing_inputs, atr_1d=None, structural_low=None)

    async def _correlation_room(
        self, user_id: int, symbol: str, *, nav: Optional[float], price_of: Any
    ) -> CorrelationRoom:
        return self.room

    def _watchlist(self) -> Any:
        if isinstance(self.watchlist, Exception):
            raise self.watchlist
        return self.watchlist

    async def _load(
        self, symbol: str, now_et: datetime, *, include_skew: bool = False
    ) -> Ch1MarketSnapshot:
        self.loaded.append(symbol)
        self.include_skew.append(include_skew)
        snap = snapshot(symbol, now_et, **self.snapshot_fields)
        self.snapshot_walls[symbol] = snap.call_wall
        return snap

    async def _entry_wall(
        self, symbol: str, spot: float, trade_date: date
    ) -> EntryWall:
        self.entry_wall_calls.append((symbol, spot))
        if self.entry_wall is not None:
            return self.entry_wall
        wall = self.snapshot_walls.get(
            symbol, self.snapshot_fields.get("call_wall", 110.0)
        )
        return EntryWall("MISSING") if wall is None else EntryWall("OK", wall)

    def _evaluate(
        self, inputs: Ch1Inputs, regime: Any, now: datetime
    ) -> EntryEvaluation:
        self.evaluated.append(inputs)
        result = self.result
        if inputs.uoa_call_sweep_ladder:
            if self.shadow_error is not None:
                raise self.shadow_error
            result = self.shadow_result or result
        return replace(result, symbol=inputs.symbol)

    def _positions(self, user_id: int, mode: str) -> Any:
        if isinstance(self.positions, Exception):
            raise self.positions
        return self.positions

    async def _account(
        self,
        bot: Any,
        user_id: int,
        *,
        symbols: Any = (),
        need_nav: bool = True,
        need_rotation_legs: bool = False,
    ) -> AccountSnapshot:
        if need_nav:
            self.nav_calls += 1
        return AccountSnapshot(
            nav=self.nav if need_nav else None,
            boxx_shares=1000.0,
            boxx_price=self.boxx_price,
            held_qty={s: self.held for s in symbols},
            unknown_reasons=(),
            non_boxx_equity=self.non_boxx_equity if need_nav else None,
            core_index_equity=0.0 if need_nav else None,
            cash=0.0,
            rotation_legs=(
                rotation_legs(self.boxx_price) if need_rotation_legs else None
            ),
            short_put_collateral=0.0 if need_rotation_legs else None,
        )

    async def _resolve(self, user_id: int, *, market: Any) -> UserAllocation:
        return self.allocation

    async def _market(self, **kwargs: Any) -> RotationMarketContext:
        return RotationMarketContext(
            True,
            (),
            kwargs["live_regime"],
            kwargs["spx_buffer_pct"],
            None,
            None,
            None,
            kwargs["now"],
        )

    async def _strict(self, symbol: str) -> Optional[date]:
        if isinstance(self.strict, Exception):
            raise self.strict
        value: Optional[date] = self.strict
        return value

    def item(self, week_key: str, status: str, symbol: str = "NVDA") -> None:
        self.items.append(
            push_state.OpexReevalItem(
                push_state.MODE_DRY_RUN,
                symbol,
                week_key,
                week_key,
                110.0,
                120.0,
                MONTHLY.isoformat(),
                status,
                None,
            )
        )

    def _items(self, mode: str, statuses: Any) -> list[push_state.OpexReevalItem]:
        return [i for i in self.items if i.status in statuses]

    async def _add(self, *args: Any) -> bool:
        if self.add_error is not None:
            raise self.add_error
        self.added.append(args)
        return True

    async def _archive(self, mode: str, week_key: str) -> int:
        if self.archive_error is not None:
            raise self.archive_error
        self.archived_weeks.append(week_key)
        self.items = [
            replace(i, status="ARCHIVED")
            if i.week_key == week_key and i.status == "PENDING"
            else i
            for i in self.items
        ]
        return 1

    async def _complete(
        self, mode: str, symbol: str, week_key: str, result_json: str
    ) -> int:
        self.items = [
            replace(i, status="DONE", result_json=result_json)
            if i.symbol == symbol and i.week_key == week_key
            else i
            for i in self.items
        ]
        return 1

    async def _expire(self, mode: str, before_week_key: str) -> int:
        self.expired.append(before_week_key)
        self.items = [
            replace(i, status="EXPIRED")
            if i.week_key < before_week_key and i.status in ("PENDING", "ARCHIVED")
            else i
            for i in self.items
        ]
        return 0

    def ch1_rows(self) -> list[dict[str, Any]]:
        return self.base.log_entries(ch1.EVENT_CH1)


async def _blank_path_c(
    symbol: str, snap: Ch1MarketSnapshot, now_et: datetime, raw_uoa: Any
) -> PathCMarketData:
    return PathCMarketData(
        days_since_t0=None,
        t0_gap_pct=None,
        double_beat=None,
        guidance_raised=None,
        iv_crush_pct=None,
        ivr=None,
        orb60_high=None,
        t0_body_mid=None,
        rvol_15m=None,
        has_new_uoa=None,
        new_uoa_min_dte=None,
        ex_weekly_call_wall=None,
        data_gaps=("測試無資料",),
    )


_GREEN_HY = replace(INITIAL_HY_OAS_STATE, last_fred_date=date(2026, 12, 1))


def _normal_mdd_view(user_id: int, today: date) -> SimpleNamespace:
    """前一交易日收盤確認過的正常燈號（第 0 段探針紅線需要）。"""
    return SimpleNamespace(
        state="NORMAL",
        last_dd=-0.01,
        last_eval_trade_date=previous_trading_day(
            today, market_time.is_nyse_trading_day
        ),
    )


@pytest.fixture
def c(h: Harness) -> Generator[Ch1Harness, None, None]:
    env = Ch1Harness(h)
    patches: list[Any] = [
        patch(f"{N}.get_all_watchlist", side_effect=env._watchlist),
        patch(f"{N}.load_ch1_market_snapshot", side_effect=env._load),
        patch(f"{N}.load_entry_call_wall", side_effect=env._entry_wall),
        patch(f"{N}.evaluate_channel1", side_effect=env._evaluate),
        patch(f"{N}.load_account_snapshot", side_effect=env._account),
        patch(f"{N}.load_entry_sizing_inputs", side_effect=env._sizing),
        patch(f"{N}.resolve_user_allocation", side_effect=env._resolve),
        patch(f"{N}.check_correlation_room", side_effect=env._correlation_room),
        patch(f"{N}.load_rotation_market_context", side_effect=env._market),
        patch(f"{N}.record_target_key", new_callable=AsyncMock),
        patch(f"{N}.record_funding_instruction", new=env.record_funding),
        patch(f"{N}.release_funding_instruction", new=env.release_funding),
        patch(
            "services.calendar_service.calendar_service"
            ".lookup_next_earnings_date_strict",
            side_effect=env._strict,
        ),
        patch.object(push_state, "get_engine_positions", side_effect=env._positions),
        patch.object(push_state, "get_opex_reeval_items", side_effect=env._items),
        patch.object(push_state, "add_opex_reeval_item", side_effect=env._add),
        patch.object(push_state, "archive_opex_reeval_week", side_effect=env._archive),
        patch.object(
            push_state, "complete_opex_reeval_item", side_effect=env._complete
        ),
        patch.object(push_state, "expire_opex_reeval_items", side_effect=env._expire),
        patch.object(push_state, "record_entry_card", new=env.record_entry_card),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            side_effect=_normal_mdd_view,
        ),
        patch("services.mdd_guard_service.has_eod_reading", return_value=True),
        # 有觀測日期的真實綠燈；DB 無列時的初始狀態會被第 0 段探針紅線視為未知
        # 換掉最底層的讀取，讓各測試自行模擬的讀取失敗仍能蓋過
        patch("services.hy_oas_service.load_hy_oas_state", return_value=_GREEN_HY),
        patch(f"{N}._t1_p1_symbols", return_value=set()),
        patch(f"{N}.get_holding_quantities_strict", return_value={}),
        patch(f"{N}.load_option_liquidity", return_value=None),
        # 路徑 C 載入器預設不碰 DB／網路：全缺值，使路徑 C 否決並回到 A/B
        patch(f"{N}.load_path_c_market_data", side_effect=_blank_path_c),
    ]
    for p in patches:
        p.start()
    try:
        yield env
    finally:
        for p in reversed(patches):
            p.stop()


async def run(c: Ch1Harness, day: date, hour: int, minute: int) -> None:
    await c.base.new_cog().run_tick(at(day, hour, minute))


def only_row(c: Ch1Harness) -> dict[str, Any]:
    rows = c.ch1_rows()
    assert len(rows) == 1
    return rows[0]


# ── Tier 1 ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("hour", "minute", "runs"),
    [(11, 29, False), (11, 30, True), (15, 19, True), (15, 20, False)],
)
async def test_ch1_phase_only_in_confirmation_window(
    c: Ch1Harness, hour: int, minute: int, runs: bool
) -> None:
    await run(c, WED, hour, minute)
    assert c.loaded == (["NVDA"] if runs else [])


async def test_ch1_slow_bull_entry_logged_would_push(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "WOULD_PUSH"
    assert row["priority"] == "P1"
    assert row["channel"] == "CH1"
    assert row["payload"]["card"]["tier"] == "P1"
    assert row["payload"]["diagnostics"]["slow_bull_exempt"] is True


async def test_ch1_pin_noise_adds_reeval_then_p2(c: Ch1Harness) -> None:
    c.snapshot_fields = noise_snapshot_fields(at(THU, 11, 45))
    c.result = evaluation("WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result())
    await run(c, THU, 11, 45)
    assert c.added == [
        (
            push_state.MODE_DRY_RUN,
            "NVDA",
            "2026-12-04",
            "2026-12-03",
            110.0,
            120.0,
            "2026-12-18",
        )
    ]
    row = only_row(c)
    assert row["priority"] == "P2"
    assert row["payload"]["card"]["tier"] == "P2"
    assert row["payload"]["card"]["title"].startswith("[P2 ")


async def test_ch1_pin_noise_reeval_write_failure_no_card(c: Ch1Harness) -> None:
    c.snapshot_fields = noise_snapshot_fields(at(THU, 11, 45))
    c.result = evaluation("WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result())
    c.add_error = RuntimeError("db")
    await run(c, THU, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["重估清單寫入失敗，不出釘住卡"]
    assert "card" not in row["payload"]


async def test_ch1_retest_ambush_logs_p2(c: Ch1Harness) -> None:
    c.result = evaluation("WATCH", watch_kind="RETEST_AMBUSH", retest=RETEST_PLAN)
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["priority"] == "P2"
    assert row["verdict"] == "WOULD_PUSH"
    assert row["payload"]["card"]["title"].startswith("[P2 ")
    assert row["payload"]["diagnostics"]["retest"]["floor"] == 96.0
    assert c.added == []


async def test_ch1_vetoed_logs_info_with_diagnostics(c: Ch1Harness) -> None:
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["測試否決"]
    assert {"retest", "pin", "slow_bull_exempt"} <= set(row["payload"]["diagnostics"])


async def test_ch1_user_holds_symbol_fail_closed(c: Ch1Harness) -> None:
    c.held = 5.0
    await run(c, WED, 11, 45)
    assert only_row(c)["reasons"] == [
        "已持有實際部位，但無引擎進場卡（可能為手動買入），不發加碼卡（fail-closed）"
    ]
    assert c.evaluated == []


async def test_ch1_holdings_unknown_fail_closed(c: Ch1Harness) -> None:
    c.held = None
    await run(c, WED, 11, 45)
    assert only_row(c)["reasons"] == ["實際持倉未知（fail-closed）"]
    assert c.evaluated == []


async def test_ch1_engine_positions_read_failure_fail_closed(c: Ch1Harness) -> None:
    c.positions = RuntimeError("db")
    await run(c, WED, 11, 45)
    assert only_row(c)["reasons"] == ["引擎持倉讀取失敗（fail-closed）"]
    assert c.evaluated == []


async def test_ch1_watchlist_read_failure_aborts(c: Ch1Harness) -> None:
    c.watchlist = RuntimeError("db")
    await run(c, WED, 11, 45)
    assert c.loaded == []
    assert c.ch1_rows() == []


async def test_ch1_symbol_rate_limit_15min_and_12_per_tick(c: Ch1Harness) -> None:
    symbols = [f"S{i:02d}" for i in range(14)]
    c.watchlist = [(1, s, True) for s in reversed(symbols)]
    cog = c.base.new_cog()

    async def tick(minute_of_day: int) -> list[str]:
        c.loaded.clear()
        await cog.run_tick(at(WED, *divmod(minute_of_day, 60)))
        return list(c.loaded)

    start = 11 * 60 + 30
    assert await tick(start) == symbols[:12]
    assert await tick(start + 5) == symbols[12:]
    assert await tick(start + 10) == []
    assert await tick(start + 15) == symbols[:12]


async def test_ch1_excludes_boxx_and_inverse_etfs(c: Ch1Harness) -> None:
    c.watchlist = [(1, s, True) for s in ("BOXX", "BIL", "SH", "SQQQ", "NVDA")]
    await run(c, WED, 11, 45)
    assert c.loaded == ["NVDA"]


async def test_ch1_gate_silences_when_breaker_full(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="STANDARD")
    with patch.object(
        push_state,
        "get_daily_state",
        return_value=push_state.DailyState(WED.isoformat(), 2, False),
    ):
        await run(c, WED, 11, 45)
    assert only_row(c)["verdict"] == "SILENCED"


async def test_ch1_passes_retest_old_wall(c: Ch1Harness) -> None:
    c.snapshot_fields = {"retest_old_wall": 98.0}
    await run(c, WED, 11, 45)
    assert c.evaluated[0].retest_old_wall == 98.0


async def test_ch1_earnings_lookup_failure_skips_symbol(c: Ch1Harness) -> None:
    c.strict = RuntimeError("finnhub")
    c.result = evaluation("ENTRY", entry_kind="STANDARD")
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["財報日查詢失敗（fail-closed）"]
    assert row["payload"]["diagnostics"]["earnings_date"] is None
    assert c.evaluated == []
    assert c.added == []


async def test_ch1_strict_earnings_date_passed_to_evaluator(c: Ch1Harness) -> None:
    c.strict = date(2026, 12, 10)
    c.snapshot_fields = {"earnings_date": date(2026, 11, 1)}  # 過期快取不採用
    await run(c, WED, 11, 45)
    assert c.evaluated[0].earnings_date == date(2026, 12, 10)
    assert only_row(c)["payload"]["diagnostics"]["earnings_date"] == "2026-12-10"


# ── 影子評估 ─────────────────────────────────────────────────────────
def shadow_pin_noise(c: Ch1Harness) -> None:
    c.snapshot_fields = noise_snapshot_fields(at(THU, 11, 45))
    c.shadow_result = evaluation(
        "WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result()
    )


async def test_shadow_entry_recorded_in_diagnostics_only(c: Ch1Harness) -> None:
    c.snapshot_fields = {"skew_percentile": 42.5}
    c.shadow_result = evaluation("ENTRY", entry_kind="STANDARD")
    with (
        patch(f"{N}.build_p1_card") as p1,
        patch(f"{N}.build_p2_card") as p2,
        patch.object(mod.PushEngineDryRunCog, "_gate_and_record") as gate,
    ):
        await run(c, WED, 11, 45)
    p1.assert_not_called()
    p2.assert_not_called()
    gate.assert_not_called()
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["測試否決"]
    assert "card" not in row["payload"]
    diag = row["payload"]["diagnostics"]
    assert diag["status"] == "VETOED"
    assert diag["skew_percentile"] == 42.5
    assert diag["shadow"] == {
        "wall_basis": "NEAR",
        "assumption": "UOA_PASSED",
        "status": "ENTRY",
        "stage": 1,
        "entry_kind": "STANDARD",
        "watch_kind": None,
        "slow_bull_exempt": False,
        "rr": 5.0,
        "reasons": [],
        "retest": None,
    }
    assert c.include_skew == [True]
    actual, shadow = c.evaluated
    assert actual.uoa_call_sweep_ladder is False
    assert actual.skew_percentile == 42.5
    assert actual.call_wall_reanchored_up is False
    assert shadow == replace(actual, uoa_call_sweep_ladder=True)
    assert c.added == []


async def test_shadow_pin_noise_adds_reeval_item(c: Ch1Harness) -> None:
    shadow_pin_noise(c)
    await run(c, THU, 11, 45)
    assert c.added == [
        (
            push_state.MODE_DRY_RUN,
            "NVDA",
            "2026-12-04",
            "2026-12-03",
            110.0,
            120.0,
            "2026-12-18",
        )
    ]
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert "card" not in row["payload"]
    shadow = row["payload"]["diagnostics"]["shadow"]
    assert (shadow["status"], shadow["watch_kind"]) == ("WATCH", "PIN_NOISE")
    assert "reeval_write_failed" not in shadow


@pytest.mark.parametrize("status", ["BLOCKED", "WATCH"])
async def test_shadow_not_computed_when_blocked(
    c: Ch1Harness, status: EntryStatus
) -> None:
    c.result = evaluation(status, watch_kind="RETEST_AMBUSH", retest=RETEST_PLAN)
    await run(c, WED, 11, 45)
    assert len(c.evaluated) == 1
    assert "shadow" not in only_row(c)["payload"]["diagnostics"]
    assert c.added == []


async def test_shadow_failure_keeps_actual_record(c: Ch1Harness) -> None:
    c.shadow_error = RuntimeError("shadow boom")
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["測試否決"]
    assert row["payload"]["diagnostics"]["status"] == "VETOED"
    assert row["payload"]["diagnostics"]["shadow"] == {
        "assumption": "UOA_PASSED",
        "error": True,
    }


async def test_shadow_reeval_write_failure_flagged(
    c: Ch1Harness, caplog: pytest.LogCaptureFixture
) -> None:
    shadow_pin_noise(c)
    c.add_error = RuntimeError("db")
    with caplog.at_level(logging.WARNING, logger=ch1.logger.name):
        await run(c, THU, 11, 45)
    row = only_row(c)
    assert row["reasons"] == ["測試否決"]
    shadow = row["payload"]["diagnostics"]["shadow"]
    assert shadow["status"] == "WATCH"
    assert shadow["watch_kind"] == "PIN_NOISE"
    assert c.added == []
    assert any("影子重估清單寫入失敗" in rec.message for rec in caplog.records)


async def test_shadow_skips_reeval_when_log_write_fails_and_orders_after_info(
    c: Ch1Harness,
) -> None:
    shadow_pin_noise(c)
    with patch.object(push_state, "log_dry_run", return_value=False):
        await run(c, THU, 11, 45)
    assert c.added == []

    order: list[str] = []
    orig_log = c.base._log
    orig_add = c._add

    async def tracked_log(entry: push_state.DryRunLogEntry) -> bool:
        if entry.event_kind == ch1.EVENT_CH1:
            order.append("log")
        return await orig_log(entry)

    async def tracked_add(*args: Any) -> bool:
        order.append("add")
        return await orig_add(*args)

    with (
        patch.object(push_state, "log_dry_run", side_effect=tracked_log),
        patch.object(push_state, "add_opex_reeval_item", side_effect=tracked_add),
    ):
        await run(c, THU, 11, 45)
    assert order == ["log", "add"]


async def test_ch1_watch_builds_p2_card_before_adding_reeval_item(
    c: Ch1Harness,
) -> None:
    c.snapshot_fields = noise_snapshot_fields(at(THU, 11, 45))
    c.result = evaluation("WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result())
    with patch(f"{N}.build_p2_card", side_effect=CardRefused("P2 拒絕")):
        await run(c, THU, 11, 45)
    assert c.added == []
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["P2 拒絕"]

    order: list[str] = []
    orig_build = ch1.build_p2_card
    orig_add = c._add

    def tracked_build(*args: Any, **kwargs: Any) -> Any:
        order.append("card")
        return orig_build(*args, **kwargs)

    async def tracked_add(*args: Any) -> bool:
        order.append("add")
        return await orig_add(*args)

    with (
        patch(f"{N}.build_p2_card", side_effect=tracked_build),
        patch.object(push_state, "add_opex_reeval_item", side_effect=tracked_add),
    ):
        await run(c, THU, 11, 45)
    assert order == ["card", "add"]


async def test_ch1_diagnostics_includes_skew_percentile_source(c: Ch1Harness) -> None:
    c.snapshot_fields = {
        "skew_percentile": 42.5,
        "skew_percentile_source": "CANONICAL",
    }
    await run(c, WED, 11, 45)
    diag = only_row(c)["payload"]["diagnostics"]
    assert diag["skew_percentile"] == 42.5
    assert diag["skew_percentile_source"] == "CANONICAL"


async def test_ch1_entry_boxx_price_none_refuses_card(c: Ch1Harness) -> None:
    c.boxx_price = None
    c.result = evaluation("ENTRY", entry_kind="STANDARD")
    await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert "card" not in row["payload"]
    assert not [r for r in c.ch1_rows() if r["verdict"] == "WOULD_PUSH"]


async def test_ch1_snapshot_timeout_fails_closed(
    c: Ch1Harness, caplog: pytest.LogCaptureFixture
) -> None:
    async def slow_load(*args: Any, **kwargs: Any) -> Ch1MarketSnapshot:
        raise asyncio.TimeoutError

    with (
        patch(f"{N}.load_ch1_market_snapshot", side_effect=slow_load),
        caplog.at_level(logging.WARNING, logger=ch1.logger.name),
    ):
        await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["市場快照讀取逾時（fail-closed）"]
    assert any("市場快照讀取逾時" in rec.message for rec in caplog.records)


async def test_ch1_user_and_entry_account_timeouts_fail_closed(
    c: Ch1Harness,
) -> None:
    with patch(f"{N}.load_account_snapshot", side_effect=asyncio.TimeoutError):
        await run(c, WED, 11, 45)
    row = only_row(c)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == ["帳戶快照讀取逾時（fail-closed）"]
    assert c.evaluated == []

    c.base.db_rows.clear()
    c.result = evaluation("ENTRY", entry_kind="STANDARD")
    orig_account = c._account

    async def entry_timeout(
        bot: Any,
        user_id: int,
        *,
        symbols: Any = (),
        need_nav: bool = True,
        need_rotation_legs: bool = False,
    ) -> AccountSnapshot:
        if need_nav:
            raise asyncio.TimeoutError
        return await orig_account(bot, user_id, symbols=symbols, need_nav=need_nav)

    with patch(f"{N}.load_account_snapshot", side_effect=entry_timeout):
        await run(c, WED, 11, 45)
    row2 = only_row(c)
    assert row2["verdict"] == "INFO"
    assert row2["reasons"] == ["帳戶快照讀取逾時（fail-closed）"]
    assert "card" not in row2["payload"]


async def test_opex_reeval_snapshot_timeout_keeps_archived(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    with patch(f"{N}.load_ch1_market_snapshot", side_effect=asyncio.TimeoutError):
        await run(c, MON, 10, 0)
    assert c.items[0].status == "ARCHIVED"
    assert c.base.log_entries(ch1.EVENT_OPEX_REEVAL) == []


async def test_reeval_payload_marks_shadow_assumption(c: Ch1Harness) -> None:
    suffix = "（影子樣本：假設 UOA 通過）"
    c.item("2026-12-04", "PENDING")
    await run(c, FRI, 16, 15)
    (archive,) = c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE)
    assert archive["payload"]["shadow_assumption"] == "UOA_PASSED"
    assert suffix in archive["payload"]["label"]
    await run(c, MON, 10, 0)
    payload = reeval_row(c)["payload"]
    assert payload["shadow_assumption"] == "UOA_PASSED"
    assert suffix in payload["label"]
    stored = json.loads(c.items[0].result_json or "{}")
    assert stored["shadow_assumption"] == "UOA_PASSED"


# ── OpEx 歸檔 ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (FRI, "2026-12-05 05:15 UTC+8"),
        (date(2026, 7, 10), "2026-07-11 04:15 UTC+8"),
    ],
)
async def test_opex_archive_friday_post_close_dst_labels(
    c: Ch1Harness, day: date, expected: str
) -> None:
    c.item(day.isoformat(), "PENDING")
    await run(c, day, 16, 15)
    (row,) = c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE)
    assert expected in row["payload"]["label"]
    assert row["payload"]["week_key"] == day.isoformat()
    assert row["payload"]["symbols"] == ["NVDA"]


async def test_opex_archive_on_thursday_when_friday_holiday(c: Ch1Harness) -> None:
    await run(c, date(2026, 4, 2), 16, 15)  # 04-03 耶穌受難日休市
    assert c.archived_weeks == ["2026-04-03"]


async def test_opex_archive_idempotent_node(c: Ch1Harness) -> None:
    cog = c.base.new_cog()
    await cog.run_tick(at(FRI, 16, 15))
    await cog.run_tick(at(FRI, 16, 20))
    assert c.archived_weeks == ["2026-12-04"]
    assert len(c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE)) == 1


async def test_opex_archive_idempotent_across_restart_and_log_unreadable(
    c: Ch1Harness,
) -> None:
    c.item("2026-12-04", "PENDING")
    with patch.object(
        push_state, "get_dry_run_log", side_effect=RuntimeError("log down")
    ):
        await c.base.new_cog().run_tick(at(FRI, 16, 15))
    assert c.archived_weeks == []
    assert c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE) == []

    # 首個實例成功歸檔後，重啟產生全新 Cog 實例仍不得重複寫入歸檔日誌
    await c.base.new_cog().run_tick(at(FRI, 16, 18))
    await c.base.new_cog().run_tick(at(FRI, 16, 22))
    assert c.archived_weeks == ["2026-12-04"]
    assert len(c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE)) == 1


async def test_opex_archive_not_run_on_regular_thursday(c: Ch1Harness) -> None:
    c.item("2026-12-04", "PENDING")
    await run(c, THU, 16, 15)
    assert c.archived_weeks == []
    assert c.items[0].status == "PENDING"
    assert c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE) == []


async def test_opex_archive_not_run_at_or_after_window_end(c: Ch1Harness) -> None:
    c.item("2026-12-04", "PENDING")
    await run(c, FRI, 16, 30)
    assert c.archived_weeks == []
    assert c.items[0].status == "PENDING"
    assert c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE) == []


async def test_opex_archive_write_failure_retries(c: Ch1Harness) -> None:
    cog = c.base.new_cog()
    c.archive_error = RuntimeError("db")
    await cog.run_tick(at(FRI, 16, 15))
    assert c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE) == []
    c.archive_error = None
    await cog.run_tick(at(FRI, 16, 20))
    assert c.archived_weeks == ["2026-12-04"]
    assert len(c.base.log_entries(ch1.EVENT_OPEX_ARCHIVE)) == 1


# ── OpEx 重估 ────────────────────────────────────────────────────────
def reeval_row(c: Ch1Harness) -> dict[str, Any]:
    (row,) = c.base.log_entries(ch1.EVENT_OPEX_REEVAL)
    return row


async def test_opex_reeval_monday_after_10am_only(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    await run(c, MON, 9, 59)
    assert c.items[0].status == "ARCHIVED"
    await run(c, MON, 10, 0)
    assert c.items[0].status == "DONE"
    assert json.loads(c.items[0].result_json or "{}") == reeval_row(c)["payload"]
    assert c.include_skew == [False]  # 重估不抓 Skew


async def test_opex_reeval_tuesday_when_monday_holiday(c: Ch1Harness) -> None:
    c.item("2027-01-15", "ARCHIVED")
    await run(c, date(2027, 1, 19), 10, 0)  # 01-18 馬丁路德金紀念日
    assert c.items[0].status == "DONE"


async def test_opex_reeval_not_run_on_regular_tuesday(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    await run(c, date(2026, 12, 8), 10, 0)  # 12-07 週一為一般交易日
    assert c.items[0].status == "ARCHIVED"
    assert c.loaded == []
    assert c.base.log_entries(ch1.EVENT_OPEX_REEVAL) == []


async def test_opex_first_and_last_trading_day_memoized_per_date(
    c: Ch1Harness,
) -> None:
    cog = c.base.new_cog()
    orig_first = ch1._is_first_trading_day_of_week
    calls = {"first": 0, "fail_once": True}

    def tracked_first(day: date) -> bool:
        calls["first"] += 1
        if calls["fail_once"]:
            calls["fail_once"] = False
            raise RuntimeError("transient calendar error")
        return orig_first(day)

    with patch(f"{N}._is_first_trading_day_of_week", side_effect=tracked_first):
        await cog.run_tick(at(MON, 10, 0))  # 例外不得快取
        await cog.run_tick(at(MON, 10, 5))  # 重算並快取
        await cog.run_tick(at(MON, 10, 10))  # 命中快取
        await cog.run_tick(at(MON, 10, 15))  # 命中快取
    assert calls["first"] == 2


async def test_opex_reeval_stale_gex_keeps_archived(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    c.snapshot_fields = {"gex_is_stale": True}
    await run(c, MON, 10, 0)
    assert c.items[0].status == "ARCHIVED"
    assert c.base.log_entries(ch1.EVENT_OPEX_REEVAL) == []


async def test_opex_reeval_label_meets_normal(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    await run(c, MON, 10, 0)
    payload = reeval_row(c)["payload"]
    assert payload["meets_normal"] is True
    assert payload["label"] == (
        "OpEx 後重估（影子樣本：假設 UOA 通過）：CallWall $110.00（空間 +10.00%）R/R 3.33（常態門檻 1.50）"
        "→ 達標，可於 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後依 Tier 1 正常評估"
    )


async def test_opex_reeval_label_below_normal(c: Ch1Harness) -> None:
    c.item("2026-12-04", "ARCHIVED")
    c.snapshot_fields = {"call_wall": 101.0}
    await run(c, MON, 10, 0)
    payload = reeval_row(c)["payload"]
    assert payload["meets_normal"] is False
    assert payload["label"].endswith("→ 仍未達標")


async def test_opex_reeval_rejects_excess_risk_even_when_room_and_rr_pass(
    c: Ch1Harness,
) -> None:
    """停損風險超過 8.0% 時，即使空間與 R/R 達標亦不得回報達標。"""
    c.item("2026-12-04", "ARCHIVED")
    # spot=100, call_wall=125 -> room=+25%; invalidation=90 -> risk=10.0 (>8%), rr=2.5 (>=1.5)
    c.snapshot_fields = {"call_wall": 125.0, "structure_invalidation": 90.0}
    await run(c, MON, 10, 0)
    payload = reeval_row(c)["payload"]
    assert payload["room_pct"] == pytest.approx(25.0)
    assert payload["rr"] == pytest.approx(2.5)
    assert payload["meets_normal"] is False
    assert payload["label"].endswith("→ 仍未達標")


async def test_opex_reeval_archives_missed_pending_first(c: Ch1Harness) -> None:
    c.item("2026-12-04", "PENDING")
    await run(c, MON, 10, 0)
    assert c.archived_weeks == ["2026-12-04"]
    assert c.items[0].status == "DONE"


async def test_opex_expire_old_items(c: Ch1Harness) -> None:
    c.item("2026-11-20", "ARCHIVED")
    c.snapshot_fields = {"spot": None}  # 無法重估，只剩過期路徑
    await run(c, MON, 10, 0)
    assert c.expired == ["2026-11-27"]
    assert c.items[0].status == "EXPIRED"


# ── 總經日曆與靜態不變式 ─────────────────────────────────────────────
async def test_macro_context_read_failure_calendar_unknown(c: Ch1Harness) -> None:
    cog = c.base.new_cog()
    tick = mod._Tick(
        now_et=at(WED, 11, 45),
        trade_date=WED,
        session=SessionContext(True, at(WED, 9, 30).time(), at(WED, 16, 0).time()),
    )
    with patch(f"{M}.read_macro_events_between", side_effect=RuntimeError("db")):
        assert await cog._macro_context(tick) == ([], False)


def _new_source() -> str:
    return pathlib.Path(ch1.__file__).read_text(encoding="utf-8")


def test_new_module_never_calls_queue_dm_or_live_mode() -> None:
    forbidden = {"queue_dm", "MODE_LIVE"}
    seen: set[str] = set()
    for node in ast.walk(ast.parse(_new_source())):
        if isinstance(node, ast.Name):
            seen.add(node.id)
        elif isinstance(node, ast.Attribute):
            seen.add(node.attr)
        elif isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                seen.add(alias.name.split(".")[-1])
    assert not (forbidden & seen)
    for word in ("queue_dm", "MODE_LIVE"):
        assert word not in _new_source()
    assert ch1.MODE == push_state.MODE_DRY_RUN


def test_new_module_has_no_suppressions() -> None:
    text = _new_source()
    assert "# type: ignore" not in text and "# noqa" not in text


# ── STO 封頂接線與盤中初檢持久化 ──────────────────────────────────────────
async def test_ch1_passes_sto_cap_records_confirmed_vs_provisional(
    c: Ch1Harness,
) -> None:
    provisional = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 100.5, 16, 1000, 800, WED.isoformat()
    )
    confirmed = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(provisional, post_market_is_sto=True),
        next_day_oi=1500,
        confirmed_trade_date=WED.isoformat(),
    )
    c.snapshot_fields = {
        "spot": 100.0,
        "call_wall": 115.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0),
        "sto_cap_records": (provisional,),
    }
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 11, 45)
        prov_row = c.ch1_rows()[-1]
        assert (
            prov_row["payload"]["diagnostics"]["sto_cap_status"]
            == "PROVISIONAL_CAP_WARNING"
        )
        assert not any("確認 STO 硬封頂" in r for r in prov_row["reasons"])

        # 改為 CONFIRMED_HARD_CAP 後，100.50 的硬封頂應壓縮上方空間而否決（即使影子 UOA 通過）
        c.snapshot_fields["sto_cap_records"] = (confirmed,)
        await run(c, WED, 12, 20)
        conf_row = c.ch1_rows()[-1]
        assert (
            conf_row["payload"]["diagnostics"]["sto_cap_status"] == "CONFIRMED_HARD_CAP"
        )
        assert conf_row["payload"]["diagnostics"]["sto_cap_strike"] == 100.5
        assert conf_row["payload"]["diagnostics"]["shadow"]["status"] == "VETOED"


async def test_ch1_persists_intraday_sto_candidates_and_preserves_confirmed(
    c: Ch1Harness,
) -> None:
    existing_confirmed = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "NVDA", "2026-12-18", 120.0, 16, 1000, 800, "2026-12-01"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=1500,
        confirmed_trade_date="2026-12-02",
    )
    c.snapshot_fields = {"sto_cap_records": (existing_confirmed,)}
    uoa_payload = {
        "physical_cap_strikes": [
            {
                "strike": 102.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-04",
                "dte": 2,
                "sto_dte_bucket": "WEEKLY_PIN_NOISE",
                "volume": 600,
                "oi": 500,
                "ratio": 1.2,
            },
            {
                "strike": 106.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-05",
                "dte": 3,
                "sto_dte_bucket": "INTRAWEEK_PRESSURE",
                "volume": 700,
                "oi": 500,
                "ratio": 1.4,
            },
            {
                "strike": 112.0,
                "type": "CALL",
                "action": "🔴 賣出開倉 (STO - Bid)",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 900,
                "oi": 800,
                "ratio": 1.125,
            },
            {
                "strike": 120.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 1000,
                "oi": 800,
                "ratio": 1.25,
            },
        ]
    }
    saved: list[tuple[str, StoCapRecord]] = []

    async def capture_upsert(mode: str, rec: StoCapRecord) -> None:
        saved.append((mode, rec))

    with (
        patch(f"{N}.get_kv_cache_fresh", return_value=uoa_payload),
        patch.object(push_state, "upsert_sto_cap", side_effect=capture_upsert),
    ):
        await run(c, WED, 11, 45)

    assert all(m == push_state.MODE_DRY_RUN for m, _ in saved)
    by_strike = {rec.strike: rec for _, rec in saved}
    assert set(by_strike) == {102.0, 106.0, 112.0}
    assert by_strike[102.0].status == "WEEKLY_PIN_NOISE"
    assert by_strike[106.0].status == "INTRAWEEK_PRESSURE"
    assert by_strike[112.0].status == "PROVISIONAL_CAP_WARNING"
    # 既有的 CONFIRMED_HARD_CAP（120.0）不得被盤中掃描覆寫回 PROVISIONAL_CAP_WARNING
    assert 120.0 not in by_strike
    # 本輪 Ch1Inputs 收到既有硬封頂加上新寫入的暫定/短週期紀錄
    assert len(c.evaluated[0].sto_cap_records) == 4


async def test_ch1_sto_cap_snapshot_failure_skips_intraday_upsert(
    c: Ch1Harness,
) -> None:
    uoa_payload = {
        "physical_cap_strikes": [
            {
                "strike": 120.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 1000,
                "oi": 800,
                "ratio": 1.25,
            }
        ]
    }
    upsert_mock = patch.object(
        push_state, "upsert_sto_cap", side_effect=AssertionError("should not upsert")
    )

    for fields in (
        {"sto_cap_records_ok": False, "data_gaps": ()},
        {"sto_cap_records_ok": True, "data_gaps": ("STO 封頂狀態讀取失敗",)},
    ):
        c.snapshot_fields = fields
        with (
            patch(f"{N}.get_kv_cache_fresh", return_value=uoa_payload),
            upsert_mock,
        ):
            await run(c, WED, 11, 45)
        assert c.evaluated[-1].sto_cap_records == ()


async def test_ch1_persists_rejects_zero_vol_and_preserves_cleared(
    c: Ch1Harness,
) -> None:
    """帶有 sto_dte_bucket 仍須拒收 sto_vol<=0，且不得將既有 CLEARED 覆寫回暫定警示。"""
    cleared_rec = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "NVDA", "2026-12-18", 125.0, 16, 1000, 800, "2026-12-01"
        ),
        post_market_is_sto=False,
    )
    assert cleared_rec.status == "CLEARED"
    c.snapshot_fields = {"sto_cap_records": (cleared_rec,)}

    uoa_payload = {
        "physical_cap_strikes": [
            {
                "strike": 115.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 0,
                "oi": 500,
                "ratio": 1.2,
            },
            {
                "strike": 125.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 1200,
                "oi": 800,
                "ratio": 1.5,
            },
        ]
    }
    saved: list[tuple[str, StoCapRecord]] = []

    async def capture_upsert(mode: str, rec: StoCapRecord) -> None:
        saved.append((mode, rec))

    with (
        patch(f"{N}.get_kv_cache_fresh", return_value=uoa_payload),
        patch.object(push_state, "upsert_sto_cap", side_effect=capture_upsert),
    ):
        await run(c, WED, 11, 45)

    assert saved == []
    assert c.evaluated[0].sto_cap_records == (cleared_rec,)


# ── session_vwap 與重倉 PUT BTO 接線 ──────────────────────────────────
async def test_ch1_forwards_session_vwap_and_blocks_below_vwap(
    c: Ch1Harness,
) -> None:
    """_ch1_user 須轉發 snap.session_vwap 至 Ch1Inputs，spot < session_vwap 時阻擋進場。"""
    captured: list[Ch1Inputs] = []

    def _spy_eval(inp: Ch1Inputs, reg: Any, now: datetime) -> EntryEvaluation:
        captured.append(inp)
        return real_evaluate_channel1(inp, reg, now)

    c.snapshot_fields = {
        "spot": 100.0,
        "call_wall": 115.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.2),
        "session_vwap": 101.0,
    }
    with (
        patch(f"{N}.get_kv_cache_fresh", return_value=None),
        patch(f"{N}.evaluate_channel1", side_effect=_spy_eval),
    ):
        await run(c, WED, 11, 45)
    assert captured[0].session_vwap == 101.0
    assert captured[0].has_heavy_put_bto is False
    row = c.ch1_rows()[-1]
    assert row["verdict"] == "INFO"
    assert any("VWAP" in r for r in row["reasons"])
    assert row["payload"]["diagnostics"]["shadow"]["status"] == "VETOED"


async def test_ch1_uoa_cache_ignores_stale_snapshot(c: Ch1Harness) -> None:
    """超過年齡上限或年齡未知的 uoa_{SYM} 視同缺值，不觸發重倉 PUT BTO 否決。"""
    heavy_uoa = [{"type": "PUT", "action": "BTO", "strike": 95.0, "volume": 8000}]
    c.snapshot_fields = {
        "spot": 100.0,
        "call_wall": 115.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.2),
        "session_vwap": 99.5,
    }
    cases: tuple[tuple[Optional[float], int, int, bool], ...] = (
        (600.0, 11, 45, True),
        (4000.0, 12, 20, False),
        (None, 12, 55, False),
    )
    for age, hour, minute, fresh in cases:
        with (
            patch(
                "database.cache.get_kv_cache_with_age",
                return_value=(heavy_uoa, age),
            ),
            patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1) as spy,
        ):
            assert await ch1._load_uoa_cache("NVDA") == (heavy_uoa if fresh else None)
            await run(c, WED, hour, minute)
        assert spy.call_args_list[0].args[0].has_heavy_put_bto is fresh
        reasons = c.ch1_rows()[-1]["reasons"]
        assert any("Put BTO" in r for r in reasons) is fresh


async def test_ch1_wires_heavy_put_bto_from_uoa_cache(c: Ch1Harness) -> None:
    """uoa_{SYM} 含未突破、非 Whale_Hedge、volume >= 5000 的 PUT BTO 時阻擋 CH1 Stage 1。"""
    captured: list[Ch1Inputs] = []

    def _spy_eval(inp: Ch1Inputs, reg: Any, now: datetime) -> EntryEvaluation:
        captured.append(inp)
        return real_evaluate_channel1(inp, reg, now)

    c.snapshot_fields = {
        "spot": 100.0,
        "call_wall": 115.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.2),
        "session_vwap": 99.5,
    }

    # 非重倉（<5000）、Whale_Hedge 或已突破 level_breached 的 PUT BTO 皆不得誤殺
    benign_uoa = [
        {
            "type": "PUT",
            "action": "🟢 買入開倉 (BTO - Ask)",
            "strike": 95.0,
            "volume": 4999,
        },
        {
            "type": "PUT",
            "action": "BTO",
            "strike": 95.0,
            "volume": 8000,
            "intent": "看跌｜Whale_Hedge (巨鯨避險)",
        },
        {
            "type": "PUT",
            "action": "BTO",
            "strike": 105.0,
            "volume": 8000,
            "level_breached": True,
        },
    ]
    with (
        patch(f"{N}.get_kv_cache_fresh", return_value=benign_uoa),
        patch(f"{N}.evaluate_channel1", side_effect=_spy_eval),
    ):
        await run(c, WED, 11, 45)
    assert captured[0].has_heavy_put_bto is False
    assert not any("Put BTO" in r for r in c.ch1_rows()[-1]["reasons"])

    # 未突破非避險重倉 PUT BTO（volume >= 5000）-> has_heavy_put_bto=True 並阻擋
    captured.clear()
    heavy_uoa = [
        *benign_uoa,
        {
            "type": "PUT",
            "action": "🟢 買入開倉 (BTO - Ask)",
            "strike": 95.0,
            "volume": 5000,
            "intent": "主觀看跌押注",
            "level_breached": False,
        },
    ]
    with (
        patch(f"{N}.get_kv_cache_fresh", return_value=heavy_uoa),
        patch(f"{N}.evaluate_channel1", side_effect=_spy_eval),
    ):
        await run(c, WED, 12, 20)
    assert captured[0].has_heavy_put_bto is True
    row = c.ch1_rows()[-1]
    assert row["verdict"] == "INFO"
    assert any("Put BTO" in r for r in row["reasons"])
    assert row["payload"]["diagnostics"]["shadow"]["status"] == "VETOED"

    # UOA 快取讀取失敗時 fail-safe 為 False
    with patch(f"{N}.get_kv_cache_fresh", side_effect=RuntimeError("db error")):
        await run(c, WED, 12, 55)
    assert c.evaluated[-1].has_heavy_put_bto is False


# ── 即時 P1 / P2 推播與通道 4 雙週期反轉共振執行期掃描 ────────────────────
async def test_ch1_live_dispatch_p1_and_p2(c: Ch1Harness) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    await run(c, WED, 11, 45)
    p1_call = c.base.mocks["notify"].await_args
    assert p1_call.args[1:] == (1, "push_engine_p1_entry")
    assert isinstance(p1_call.kwargs["embed"], NexusEmbed)
    assert p1_call.kwargs["dedup_key"] == "push_live_ch1_p1_1_NVDA_1_2026-12-02"

    c.base.mocks["notify"].reset_mock()
    c.watchlist = [(1, "AMD", True)]
    c.snapshot_fields = noise_snapshot_fields(at(WED, 12, 0))
    c.result = evaluation("WATCH", watch_kind="PIN_NOISE", pin_noise=noise_result())
    await run(c, WED, 12, 0)
    p2_call = c.base.mocks["notify"].await_args
    assert p2_call.args[1:] == (1, "push_engine_p2_watch")
    assert isinstance(p2_call.kwargs["embed"], NexusEmbed)
    assert p2_call.kwargs["dedup_key"] == "push_live_ch1_p2_1_AMD_PIN_NOISE_2026-12-02"


async def test_ch4_runtime_dual_resonance_entry_regime_a_and_deep_b(
    c: Ch1Harness,
) -> None:
    """Tier 1 未准入時，通道 4 雙週期反轉共振於體制 A 與體制 B DEEP（VTS <= 1.00）皆能出卡。"""
    c.non_boxx_equity = 0.0
    c.snapshot_fields = {
        "spot": 100.0,
        "atr_15m": 1.0,
        "call_wall": 108.0,  # 空間 +8%，R/R = 8.0 / 3.0 = 2.67x >= 1.00x
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "session_vwap": 99.0,
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.3),
    }

    # 體制 A：W/3D 負值讓真實 CH1 否決，轉由 CH4 雙週期共振進場（全額）
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 11, 45)
    ch4_rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(ch4_rows) == 1
    assert ch4_rows[0]["verdict"] == "WOULD_PUSH"
    assert ch4_rows[0]["channel"] == "CH4"
    card_a = ch4_rows[0]["payload"]["card"]
    assert "短線雙週期反轉共振" in card_a["items"][4]
    assert "體制 B 深負減半額度" not in card_a["items"][4]
    call_a = c.base.mocks["notify"].await_args
    assert call_a.args[1:] == (1, "push_engine_p1_entry")
    assert isinstance(call_a.kwargs["embed"], NexusEmbed)
    assert call_a.kwargs["dedup_key"] == "push_live_ch4_p1_1_NVDA_2026-12-02"

    # 體制 B DEEP (buffer = -2%, VTS = 0.95 <= 1.00)：CH1 BLOCKED，CH4 減半零股進場
    c.base.mocks["notify"].reset_mock()
    c.base.db_rows.clear()
    c.watchlist = [(1, "MSFT", True)]
    c.base.inputs = MarketRegimeInputs("B", 18.0, 0.95, 490.0, 500.0, 0.0)
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 12, 20)
    ch4_rows_b = c.base.log_entries(ch1.EVENT_CH4)
    assert len(ch4_rows_b) == 1
    card_b = ch4_rows_b[0]["payload"]["card"]
    assert "體制 B 深負減半額度" in card_b["items"][4]
    # 通道標籤顯示本筆實際名目上限（基準組半額首批 2.5%）
    assert "<= 2.5%" in card_b["items"][0]
    call_b = c.base.mocks["notify"].await_args
    assert call_b.args[1:] == (1, "push_engine_p1_entry")
    assert call_b.kwargs["dedup_key"] == "push_live_ch4_p1_1_MSFT_2026-12-02"


@pytest.mark.parametrize("hang", [False, True])
async def test_ch4_runtime_scan_wires_low_20d_and_timeout_keeps_18pct(
    c: Ch1Harness, hang: bool
) -> None:
    """實盤掃描把 20 日低點傳進 Ch4Inputs；讀取逾時時 Max Pain 上限維持 18%。"""
    c.non_boxx_equity = 0.0
    c.snapshot_fields = {
        "spot": 100.0,
        "atr_15m": 1.0,
        "call_wall": 108.0,
        "stock_gamma_flip": 95.0,
        "structure_invalidation": 97.0,
        "session_vwap": 99.0,
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.3),
        "max_pain": 80.0,  # 偏離 20%：僅 22% 上限可放行
    }

    async def _low(symbol: str, trade_date: date) -> float:
        if hang:
            await asyncio.sleep(30)
        return 95.0

    seen: list[tuple[Any, Any]] = []
    real_ch4 = ch1.evaluate_channel4

    def _spy(inputs: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_ch4(inputs, *args, **kwargs)
        seen.append((inputs, result))
        return result

    # 只在逾時情境縮短逾時，避免正常情境受機器速度影響
    timeout = 0.2 if hang else ch1.CH1_ACCOUNT_TIMEOUT_SECONDS
    with (
        patch(f"{N}.load_low_20d", side_effect=_low) as load,
        patch(f"{N}.CH1_ACCOUNT_TIMEOUT_SECONDS", timeout),
        patch(f"{N}.evaluate_channel4", side_effect=_spy),
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
    ):
        await run(c, WED, 11, 45)

    load.assert_awaited_once_with("NVDA", WED)
    assert len(seen) == 1
    inputs, result = seen[0]
    assert inputs.low_20d == (None if hang else 95.0)
    assert result.max_pain_limit_pct == (18.0 if hang else 22.0)
    rows = c.base.log_entries(ch1.EVENT_CH4)
    if hang:
        assert result.status == "VETOED"
        assert rows == []
    else:
        assert result.status == "ENTRY"
        assert "(≤22% PASS)" in rows[0]["payload"]["card"]["items"][4]


async def test_ch4_runtime_scan_skips_nav_when_prechecks_fail(c: Ch1Harness) -> None:
    """動能預檢未通過（m65 <= 0 且 D <= 0）時，不得額外呼叫 need_nav=True。"""
    c.non_boxx_equity = 0.0
    c.snapshot_fields = {
        "spot": 100.0,
        "stock_gamma_flip": 95.0,
        "session_vwap": 99.0,
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=-1.0, m65=-0.2, m15=0.3),
    }
    with patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1):
        await run(c, WED, 11, 45)
    assert c.nav_calls == 0
    assert c.base.log_entries(ch1.EVENT_CH4) == []
    c.base.mocks["notify"].assert_not_awaited()


async def test_ch1_entry_compliance_reports_real_stage0_and_rs_leader_counts(
    c: Ch1Harness,
) -> None:
    c.result = evaluation("ENTRY", entry_kind="SLOW_BULL_EXEMPT", slow_bull_exempt=True)
    c.positions = [
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=1.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        ),
        push_state.EnginePosition(
            symbol="MSFT",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=20.0,
            avg_cost=200.0,
            capital_pct=4.0,
            breakout_wall=195.0,
            opened_trade_date=WED.isoformat(),
        ),
    ]
    await run(c, WED, 11, 45)
    row = only_row(c)
    item5 = row["payload"]["card"]["items"][4]
    assert "第 0 段持有 1/1" in item5
    assert "RS 龍頭零股持有 1/1" in item5


async def test_phase_ch1_reuses_tick_regime_decision(c: Ch1Harness) -> None:
    with patch(f"{N}.route_regime", wraps=ch1.route_regime) as spy_route:
        await run(c, WED, 11, 45)
    spy_route.assert_not_called()
