"""單元測試：推播引擎 v2.2 第 0 段探針／RS 龍頭零股自選掃描、合規風控與出場規則接線。"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.embed_builders._core import NexusEmbed
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
)
from market_analysis.push_engine.channel2_stage0 import evaluate_channel2
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.router import route_regime
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_B,
    INPUTS_C,
    Harness,
    M,
    _tick_at,
    at,
    h,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    WED,
    Ch1Harness,
    N,
    c,
    snapshot,
)

__all__ = ["c", "h"]


@pytest.fixture
def ch3_enabled() -> Any:
    """RS 龍頭零股新倉預設停用；需要出卡的測試以此開啟。"""
    with patch.object(ch1, "CH3_NEW_ENTRIES_ENABLED", True):
        yield


def _ch2_snapshot(symbol: str, now_et: Any, **overrides: Any) -> Ch1MarketSnapshot:
    base: dict[str, Any] = {
        "spot": 94.0,
        "atr_15m": 0.5,
        "atr_1d": 4.0,
        "call_wall": 106.0,
        "put_wall": 88.0,
        "stock_gamma_flip": 106.0,
        "prev_close": 100.0,
        "today_open": 99.0,
        "intraday_low": 92.0,
        "session_vwap": 93.5,
        "weekly_rsi": 28.0,
        "lvn_lower_edge": 92.5,
        "sma_60": 92.5,
        "touched_support": True,
        "support_label": "20 日 LVN",
        "upper_target": 106.0,
        "tail_reversal_candle": True,
        "is_fundamental_blowup": False,
        "momentum": MomentumSnapshot(w=0.5, d3=-0.2, d=-0.1, m65=0.1, m15=0.1),
        "max_pain": 95.0,
        "max_pain_degraded": False,
    }
    base.update(overrides)
    return snapshot(symbol, now_et, **base)


def _ch3_entry_snapshot(
    symbol: str, now_et: Any, **overrides: Any
) -> Ch1MarketSnapshot:
    base: dict[str, Any] = {
        "spot": 104.0,
        "atr_15m": 1.5,
        "call_wall": 115.0,
        "retest_old_wall": 100.0,
        "volume_breakout": True,
        "stock_gamma_flip": 95.0,
        "session_vwap": 103.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.4),
        "max_pain": 100.0,
        "max_pain_degraded": False,
    }
    base.update(overrides)
    return snapshot(symbol, now_et, **base)


def _ch3_watch_snapshot(
    symbol: str, now_et: Any, **overrides: Any
) -> Ch1MarketSnapshot:
    base: dict[str, Any] = {
        "spot": 99.0,
        "atr_15m": 1.0,
        "call_wall": 100.0,
        "retest_old_wall": None,
        "volume_breakout": False,
        "stock_gamma_flip": 95.0,
        "session_vwap": 98.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.2),
        "max_pain": 98.0,
        "max_pain_degraded": False,
    }
    base.update(overrides)
    return snapshot(symbol, now_et, **base)


# ── 第 0 段探針：尾盤 15:20–15:40 ET 掃描與體制 B 風控 ────────────────────────
async def test_ch2_tail_window_dispatches_p1_and_not_starved_by_ch1_throttle(
    c: Ch1Harness,
) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    cog = c.base.new_cog()

    # 15:10 ET 先跑確認期（消耗 Ch1 30m 節流），15:20 ET 尾盤窗仍須執行 Ch2
    with patch(
        f"{N}.load_ch1_market_snapshot",
        new=AsyncMock(side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now)),
    ) as mock_load:
        await cog.run_tick(at(WED, 15, 10))
        c.base.mocks["notify"].reset_mock()
        c.base.db_rows.clear()
        await cog.run_tick(at(WED, 15, 25))

    assert mock_load.await_args_list[-1].kwargs.get("include_ch2_inputs") is True
    ch2_rows = c.base.log_entries(ch1.EVENT_CH2)
    assert len(ch2_rows) == 1
    assert ch2_rows[0]["verdict"] == "WOULD_PUSH"
    assert ch2_rows[0]["channel"] == "STAGE0"
    card = ch2_rows[0]["payload"]["card"]
    assert "原突破牆" not in card["items"][5]
    assert "新頂牆" not in card["items"][5]
    assert "停損價" in card["items"][5]
    assert "反彈目標" in card["items"][5]
    call = c.base.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p1_entry")
    assert isinstance(call.kwargs["embed"], NexusEmbed)
    assert call.kwargs["dedup_key"] == "push_live_ch2_p1_1_NVDA_2026-12-02"


async def test_ch2_sto_put_wall_touch_and_blowup_veto(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    uoa_put = [{"type": "PUT", "action": "STO", "strike": 92.0, "volume": 1200}]

    # 僅靠 uoa_{SYM} STO PUT 牆觸及即可通過支撐鎖
    with (
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: _ch2_snapshot(
                    sym, now, touched_support=False, support_label=None
                )
            ),
        ),
        patch(f"{N}.get_kv_cache_fresh", return_value=uoa_put),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    assert c.base.log_entries(ch1.EVENT_CH2)[0]["verdict"] == "WOULD_PUSH"

    # 基本面／治理爆雷旗標為 True 時必須否決（不出卡）
    c.base.db_rows.clear()
    c.base.mocks["notify"].reset_mock()
    with (
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: _ch2_snapshot(
                    sym, now, is_fundamental_blowup=True
                )
            ),
        ),
        patch(f"{N}.get_kv_cache_fresh", return_value=None),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    row = c.base.log_entries(ch1.EVENT_CH2)[0]
    assert row["verdict"] == "INFO"
    assert any("爆雷" in r for r in row["reasons"])
    c.base.mocks["notify"].assert_not_awaited()


async def test_ch2_regime_b_stop_loss_fail_closed_and_intra_tick_reservation(
    c: Ch1Harness,
) -> None:
    c.base.inputs = INPUTS_B
    # 1. 既有體制 B 持倉缺少 SELL STOP 委託 -> fail-closed 阻擋
    # （第 0 段上限 1 檔，故用 RS Leader 持倉驗證停損總額，才輪得到第 0 段進場）
    c.positions = [
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=0,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=1.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        )
    ]
    c.base.orders = []
    with (
        patch(f"{N}.get_all_active_orders", side_effect=lambda: c.base.orders),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now)),
        ),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    row = c.base.log_entries(ch1.EVENT_CH2)[0]
    assert row["verdict"] == "INFO"
    assert any("停損未知或無效" in r for r in row["reasons"])
    c.base.mocks["notify"].assert_not_awaited()

    # 2. 補上有效的 SELL STOP 委託，且同輪有兩檔標的 -> 本輪第 1 檔放行，第 2 檔達 1 檔上限被擋
    c.base.db_rows.clear()
    c.base.orders = [
        {
            "user_id": 1,
            "symbol": "AMD",
            "side": "SELL",
            "order_type": "STOP",
            "stop_price": 90.0,
            "quantity": 10.0,
        }
    ]
    c.watchlist = [(1, "NVDA", True), (1, "MSFT", True)]
    with (
        patch(f"{N}.get_all_active_orders", side_effect=lambda: c.base.orders),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now)),
        ),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    rows = c.base.log_entries(ch1.EVENT_CH2)
    assert [r["verdict"] for r in rows] == ["WOULD_PUSH", "INFO"]
    assert any("已達 1 檔" in r for r in rows[1]["reasons"])
    assert c.base.mocks["notify"].await_count == 1


# ── 第 0 段探針：探針 A 紅線、停損與卡片文字 ─────────────────────────────────
async def _run_ch2(c: Ch1Harness, **fields: Any) -> dict[str, Any]:
    c.base.inputs = fields.pop("inputs", INPUTS_B)
    c.watchlist = [(1, "NVDA", True)]
    with patch(
        f"{N}.load_ch1_market_snapshot",
        new=AsyncMock(
            side_effect=lambda sym, now, **kw: _ch2_snapshot(sym, now, **fields)
        ),
    ):
        await c.base.new_cog().run_tick(at(WED, 15, 25))
    (row,) = c.base.log_entries(ch1.EVENT_CH2)
    return row


def _assert_ch2_refused(c: Ch1Harness, row: dict[str, Any], needle: str) -> None:
    assert row["verdict"] == "INFO"
    assert any(needle in r for r in row["reasons"]), row["reasons"]
    c.base.mocks["notify"].assert_not_awaited()


async def test_ch2_card_uses_capped_stop_and_recomputed_rr(c: Ch1Harness) -> None:
    # 否決用停損 88.20；實際停損 max(90, 94×0.965) = 90.71；R/R = 12 / 3.29
    row = await _run_ch2(c, intraday_low=90.0)
    assert row["verdict"] == "WOULD_PUSH", row["reasons"]
    items = row["payload"]["card"]["items"]
    assert items[0].startswith("NVDA｜第 0 段 A（超跌反轉｜軌道 2A）｜P1")
    assert "STOP MARKET @ $90.71（距離 −3.50%" in items[2]
    assert items[3].startswith("R/R = 3.65 : 1")
    assert "停損價 $90.71" in items[5]
    assert "第 0 段持有 0/1" in items[4]
    assert "第 0 段探針: 1/1" in items[4]


@pytest.mark.parametrize(
    ("vts", "sent"), [(1.0, True), (1.01, False)], ids=["edge", "inverted"]
)
async def test_ch2_vts_from_tick_inputs(c: Ch1Harness, vts: float, sent: bool) -> None:
    row = await _run_ch2(c, inputs=replace(INPUTS_B, vts_ratio=vts))
    if sent:
        assert row["verdict"] == "WOULD_PUSH", row["reasons"]
    else:
        _assert_ch2_refused(c, row, "VTS 1.01 > 1.00")


@pytest.mark.parametrize(
    ("view", "needle"),
    [
        ({"state": "YELLOW_COOLDOWN"}, "帳戶回撤非正常狀態"),
        ({"last_dd": None}, "帳戶回撤燈號未知"),
        (None, "帳戶回撤燈號未知"),
    ],
    ids=["yellow", "never_evaluated", "read_error"],
)
async def test_ch2_requires_confirmed_normal_mdd(
    c: Ch1Harness, view: Any, needle: str
) -> None:
    async def _view(user_id: int, today: Any) -> Any:
        if view is None:
            raise RuntimeError("db down")
        values = {
            "state": "NORMAL",
            "last_dd": -0.01,
            "last_eval_trade_date": today - timedelta(days=1),
        }
        return SimpleNamespace(**{**values, **view})

    with patch("services.mdd_guard_service.get_effective_mdd_view", new=_view):
        row = await _run_ch2(c)
    _assert_ch2_refused(c, row, needle)


async def test_ch2_unavailable_hy_oas_is_passed_as_unknown(c: Ch1Harness) -> None:
    cog = c.base.new_cog()
    tick = await _tick_at(cog, at(WED, 15, 25))
    c.base.inputs = INPUTS_B
    snap = _ch2_snapshot("NVDA", tick.now_et)
    regime = route_regime(
        INPUTS_B.spy_spot, INPUTS_B.gamma_flip, INPUTS_B.vix, INPUTS_B.vts_ratio, False
    )
    with (
        patch(
            f"{M}.get_hy_oas_state", AsyncMock(return_value=HY_OAS_UNAVAILABLE_STATE)
        ),
        patch(f"{N}.evaluate_channel2", side_effect=evaluate_channel2) as spy,
    ):
        await cog._ch1._ch2_user(
            tick,
            1,
            "NVDA",
            snap,
            ch1._classify_pin(snap, tick, 94.0),
            None,
            regime,
            94.0,
            touched_support=True,
            support_label="20 日 LVN",
        )
    inputs = spy.call_args.args[0]
    assert inputs.hy_oas_tier is None
    assert (inputs.vts_ratio, inputs.mdd_level) == (INPUTS_B.vts_ratio, "NORMAL")
    (row,) = c.base.log_entries(ch1.EVENT_CH2)
    _assert_ch2_refused(c, row, "HY OAS 狀態未知")


@pytest.mark.parametrize(
    ("changes", "needle"),
    [
        ({}, "HY OAS 狀態未知"),
        (
            {"last_fred_date": WED, "hysteresis_locked": True},
            "減碼／系統性壓力",
        ),
    ],
    ids=["no_observation", "green_but_locked"],
)
async def test_ch2_refuses_undated_or_locked_green_hy(
    c: Ch1Harness, changes: dict[str, Any], needle: str
) -> None:
    state = replace(INITIAL_HY_OAS_STATE, **changes)
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=state)):
        row = await _run_ch2(c)
    _assert_ch2_refused(c, row, needle)


async def test_ch2_held_probe_blocks_second_probe(c: Ch1Harness) -> None:
    c.positions = [
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=5.0,
            avg_cost=100.0,
            capital_pct=0.5,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        )
    ]
    row = await _run_ch2(c)
    _assert_ch2_refused(c, row, "第 0 段持有標的已達 1 檔")


# ── RS 龍頭零股：確認期 11:30–15:20 ET 掃描（P1／P2／同輪預留）────────────────
@pytest.mark.usefixtures("ch3_enabled")
async def test_ch3_entry_watch_and_intra_tick_reservation(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "AAA", True), (1, "BBB", True)]

    # 兩檔皆符合 Ch3 ENTRY：首檔放行 P1（push_live_ch3_p1_*），次檔因同輪已預留 RS Leader 被阻擋
    with patch(
        f"{N}.load_ch1_market_snapshot",
        new=AsyncMock(side_effect=lambda sym, now, **kw: _ch3_entry_snapshot(sym, now)),
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    rows = c.base.log_entries(ch1.EVENT_CH3)
    assert [r["verdict"] for r in rows] == ["WOULD_PUSH", "INFO"]
    assert "階段未定" not in "\n".join(rows[0]["payload"]["card"]["items"])
    assert any("已持有 RS Leader" in r for r in rows[1]["reasons"])
    call = c.base.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p1_entry")
    assert call.kwargs["dedup_key"] == "push_live_ch3_p1_1_AAA_2026-12-02"

    # 逼近觀察 WATCH -> P2 卡 -> push_engine_p2_watch (push_live_ch3_p2_*)
    c.base.db_rows.clear()
    c.base.mocks["notify"].reset_mock()
    c.watchlist = [(1, "TSM", True)]
    with patch(
        f"{N}.load_ch1_market_snapshot",
        new=AsyncMock(side_effect=lambda sym, now, **kw: _ch3_watch_snapshot(sym, now)),
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    watch_rows = c.base.log_entries(ch1.EVENT_CH3)
    assert len(watch_rows) == 1
    assert watch_rows[0]["verdict"] == "WOULD_PUSH"
    assert watch_rows[0]["priority"] == "P2"
    p2_call = c.base.mocks["notify"].await_args
    assert p2_call.args[1:] == (1, "push_engine_p2_watch")
    assert p2_call.kwargs["dedup_key"] == "push_live_ch3_p2_1_TSM_2026-12-02"


# ── RS 龍頭零股新倉停用（預設）───────────────────────────────────────────
def _allow_ch4_in_b() -> Any:
    return replace(
        route_regime(
            INPUTS_B.spy_spot,
            INPUTS_B.gamma_flip,
            INPUTS_B.vix,
            INPUTS_B.vts_ratio,
            False,
        ),
        allow_channel4=True,
    )


@pytest.mark.parametrize(
    ("build", "status"),
    [(_ch3_entry_snapshot, "ENTRY"), (_ch3_watch_snapshot, "WATCH")],
)
async def test_ch3_disabled_only_records_info(
    c: Ch1Harness, build: Any, status: str
) -> None:
    assert ch1.CH3_NEW_ENTRIES_ENABLED is False
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    cog = c.base.new_cog()
    reserved: list[Any] = []
    real_ch4 = ch1.Ch1DryRunPhases._ch4_entry_eval

    async def _spy_ch4(self: Any, tick: Any, *args: Any, **kwargs: Any) -> Any:
        reserved.append(dict(tick.rs_leader_reserved))
        return await real_ch4(self, tick, *args, **kwargs)

    with (
        patch(f"{M}.route_regime", return_value=_allow_ch4_in_b()),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(side_effect=lambda sym, now, **kw: build(sym, now)),
        ),
        patch.object(ch1.Ch1DryRunPhases, "_ch4_entry_eval", _spy_ch4),
        patch.object(ch1.Ch1DryRunPhases, "_entry_funding", AsyncMock()) as funding,
    ):
        await cog.run_tick(at(WED, 12, 0))

    (row,) = c.base.log_entries(ch1.EVENT_CH3)
    assert row["verdict"] == "INFO"
    assert row["reasons"] == [ch1._CH3_DISABLED_REASON, f"原評估結果：{status}"]
    assert "card" not in row["payload"]
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    for call in c.base.mocks["notify"].await_args_list:
        assert not str(call.kwargs.get("dedup_key")).startswith("push_live_ch3_")
    # 單一標的：WATCH 往下評估通道 4、ENTRY 不往下（多標的見下方測試）
    if status == "WATCH":
        assert reserved == [{}]
    else:
        assert reserved == []
        c.base.mocks["notify"].assert_not_awaited()
        funding.assert_not_awaited()


async def test_ch3_disabled_still_evaluates_ch4(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    with (
        patch(f"{M}.route_regime", return_value=_allow_ch4_in_b()),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: _ch3_watch_snapshot(sym, now)
            ),
        ),
        patch.object(ch1.Ch1DryRunPhases, "_ch4_entry_eval", AsyncMock()) as ch4,
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    ch4.assert_awaited_once()


async def test_ch3_disabled_two_entries_neither_reaches_ch4(c: Ch1Harness) -> None:
    """停用時不預約槽位：同輪第二檔仍是 ENTRY（非 BLOCKED），兩檔都不評估通道 4。"""
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "AAA", True), (1, "BBB", True)]
    with (
        patch(f"{M}.route_regime", return_value=_allow_ch4_in_b()),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: _ch3_entry_snapshot(sym, now)
            ),
        ),
        patch.object(ch1.Ch1DryRunPhases, "_ch4_entry_eval", AsyncMock()) as ch4,
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    rows = c.base.log_entries(ch1.EVENT_CH3)
    assert [r["reasons"] for r in rows] == [
        [ch1._CH3_DISABLED_REASON, "原評估結果：ENTRY"]
    ] * 2
    ch4.assert_not_awaited()


async def test_ch3_disabled_held_rs_leader_blocked_then_ch4(c: Ch1Harness) -> None:
    c.positions = [
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=4.0,
            breakout_wall=98.0,
            opened_trade_date=WED.isoformat(),
        )
    ]
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    with (
        patch(f"{M}.route_regime", return_value=_allow_ch4_in_b()),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: _ch3_entry_snapshot(sym, now)
            ),
        ),
        patch.object(ch1.Ch1DryRunPhases, "_ch4_entry_eval", AsyncMock()) as ch4,
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))
    (row,) = c.base.log_entries(ch1.EVENT_CH3)
    assert any("已持有 RS Leader" in r for r in row["reasons"])
    assert ch1._CH3_DISABLED_REASON not in row["reasons"]
    ch4.assert_awaited_once()


# ── 出場規則接線（體制 C／15:30 尾盤／16:15 時間停損與盤後破底）──────────
async def test_rs_leader_regime_c_exit_dispatches_p0(h: Harness) -> None:
    assert ch1.CH3_NEW_ENTRIES_ENABLED is False  # 停用新倉不影響既有持倉出場
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=4.0,
            breakout_wall=98.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    h.inputs = INPUTS_C
    await h.new_cog().run_tick(at(WED, 11, 0))
    rs_exits = [
        r for r in h.log_entries(mod.EVENT_EXIT) if r.get("channel") == "RS_LEADER"
    ]
    assert len(rs_exits) == 1
    assert rs_exits[0]["payload"]["action"] == "LIQUIDATE_ODD_LOT"
    p0_calls = [
        c
        for c in h.mocks["notify"].await_args_list
        if c.kwargs.get("dedup_key") == "push_live_pos_exit_1_NVDA_REGIME_C_2026-12-02"
    ]
    assert len(p0_calls) == 1
    assert p0_calls[0].args[1:] == (1, "push_engine_p0_risk")


async def test_tail_confirmation_negative_putwall_and_breakout_wall_exit(
    h: Harness,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=20.0,
            avg_cost=100.0,
            capital_pct=4.0,
            breakout_wall=105.0,
            opened_trade_date=WED.isoformat(),
        ),
    )
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        ),
    )
    h.inputs = INPUTS_A
    h.prices["NVDA"] = 104.0  # 跌破突破牆 105.0
    h.prices["AMD"] = 99.0  # 正 GEX PutWall 不觸發
    gex_by_sym = {
        "NVDA": {"put_wall": 95.0, "gex_profile": {95.0: -2.0e6}},
        "AMD": {"put_wall": 100.0, "gex_profile": {100.0: 3.0e6}},
    }
    with patch(
        f"{M}.fetch_symbol_gex_metrics",
        new=AsyncMock(side_effect=lambda sym: gex_by_sym[sym]),
    ):
        await h.new_cog().run_tick(at(WED, 15, 30))

    tail_exits = [
        r for r in h.log_entries(mod.EVENT_EXIT) if r.get("symbol") in ("NVDA", "AMD")
    ]
    assert [r["symbol"] for r in tail_exits] == ["NVDA"]
    assert tail_exits[0]["payload"]["action"] == "ROTATE_TO_BOXX"
    p0_calls = [
        c
        for c in h.mocks["notify"].await_args_list
        if c.kwargs.get("dedup_key") == "push_live_pos_exit_1_NVDA_TAIL_2026-12-02"
    ]
    assert len(p0_calls) == 1
    assert p0_calls[0].args[1:] == (1, "push_engine_p0_risk")


async def test_post_close_stage0_time_stop_and_breakdown_schedule(
    h: Harness,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="AAPL",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date="2026-11-24",
        ),
    )
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="META",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=15.0,
            avg_cost=200.0,
            capital_pct=4.0,
            breakout_wall=195.0,
            opened_trade_date="2026-11-30",
        ),
    )
    h.inputs = INPUTS_A
    h.prices["AAPL"] = 102.0
    h.prices["META"] = 188.0  # 跌破前 10 日波段低點 190.0
    h.holding_days = 5  # AAPL >= 5 觸發時間停損；META <= 5 觸發盤後破底

    prior_dates = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    today_idx = pd.DatetimeIndex([pd.Timestamp(WED)])
    full_idx = prior_dates.append(today_idx)
    df_meta = pd.DataFrame(
        {"Low": [190.0] * 10 + [187.0], "Close": [195.0] * 10 + [188.0]},
        index=full_idx,
    )
    df_aapl = pd.DataFrame(
        {"Low": [95.0] * 10 + [101.0], "Close": [98.0] * 10 + [102.0]},
        index=full_idx,
    )

    with (
        patch(
            f"{M}.fetch_symbol_gex_metrics",
            new=AsyncMock(return_value={"call_wall": 110.0, "gex_profile": {}}),
        ),
        patch(f"{M}.get_wall_break_event", return_value=None),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(
                side_effect=lambda sym, **kw: df_meta if sym == "META" else df_aapl
            ),
        ),
    ):
        await h.new_cog().run_tick(at(WED, 16, 15))

    exits = {r["symbol"]: r for r in h.log_entries(mod.EVENT_EXIT)}
    assert exits["AAPL"]["payload"]["action"] == "TAKE_PROFIT_TO_BOXX"
    assert exits["META"]["payload"]["action"] == "BREAKDOWN_EXECUTE"
    assert (
        1,
        "META",
        push_state.ACTION_BREAKDOWN_EXECUTE,
        "2026-12-03",
    ) in h.scheduled_keys
    dedups = {c.kwargs.get("dedup_key") for c in h.mocks["notify"].await_args_list}
    assert "push_live_pos_exit_1_AAPL_VERIFY_TAKE_PROFIT_TO_BOXX_2026-12-02" in dedups
    assert "push_live_pos_exit_1_META_VERIFY_BREAKDOWN_EXECUTE_2026-12-02" in dedups


# ── Review Round 2：JSON 字串鍵 GEX／日誌重試／清倉前檢核／帳戶快照重用 ────
async def test_tail_confirmation_json_str_gex_profile_triggers_negative_putwall(
    h: Harness,
) -> None:
    assert mod._finite_number_or_str("95.0") == 95.0
    for bad in (None, True, False, "", " ", "nan", "inf", "-inf", "abc"):
        assert mod._finite_number_or_str(bad) is None

    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        ),
    )
    h.inputs = INPUTS_A
    h.prices["AMD"] = 94.0  # 跌破 JSON 字串鍵負 GEX PutWall 95.0
    gex_json = {"put_wall": 95.0, "gex_profile": {"95.0": -2.0e6, "105.0": 1.0e6}}
    with patch(
        f"{M}.fetch_symbol_gex_metrics",
        new=AsyncMock(return_value=gex_json),
    ):
        await h.new_cog().run_tick(at(WED, 15, 30))

    exits = [r for r in h.log_entries(mod.EVENT_EXIT) if r.get("symbol") == "AMD"]
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "ROTATE_TO_BOXX"
    assert any("95.00" in r for r in exits[0]["reasons"])
    p0_calls = [
        call
        for call in h.mocks["notify"].await_args_list
        if call.kwargs.get("dedup_key") == "push_live_pos_exit_1_AMD_TAIL_2026-12-02"
    ]
    assert len(p0_calls) == 1
    assert p0_calls[0].args[1:] == (1, "push_engine_p0_risk")


async def test_post_close_stage0_json_str_gex_profile_flip_touch_and_reclaim(
    h: Harness,
) -> None:
    # 1. 第 3 日反彈觸及 Flip（call_wall 為 None，僅依賴 JSON 字串鍵 gex_profile 算出 Flip=100.0）
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="AMD",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=95.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date="2026-11-27",
        ),
    )
    h.inputs = INPUTS_A
    h.holding_days = 3
    h.prices["AMD"] = 101.0
    gex_json = {"call_wall": None, "gex_profile": {"95.0": -2.0e6, "100.0": 3.0e6}}
    prior_dates = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    full_idx = prior_dates.append(pd.DatetimeIndex([pd.Timestamp(WED)]))
    df_amd = pd.DataFrame(
        {"Low": [90.0] * 10 + [99.0], "Close": [94.0] * 10 + [101.0]},
        index=full_idx,
    )
    with (
        patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value=gex_json)),
        patch(f"{M}.get_wall_break_event", return_value=None),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(return_value=df_amd),
        ),
    ):
        await h.new_cog().run_tick(at(WED, 16, 15))

    exits = [r for r in h.log_entries(mod.EVENT_EXIT) if r.get("symbol") == "AMD"]
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "TAKE_PROFIT_TO_BOXX"
    assert any("觸及 Flip" in r for r in exits[0]["reasons"])

    # 2. 第 5 日帶量收復 Flip（依賴 JSON 字串鍵算出 Flip=100.0）-> 出場並附「提示併入右側第一段」
    await push_state.remove_engine_position(1, push_state.MODE_DRY_RUN, "AMD")
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_STAGE0,
            stage=0,
            shares=10.0,
            avg_cost=95.0,
            capital_pct=2.0,
            breakout_wall=None,
            opened_trade_date="2026-11-24",
        ),
    )
    h.db_rows.clear()
    h.holding_days = 5
    h.prices["NVDA"] = 102.0
    with (
        patch(f"{M}.fetch_symbol_gex_metrics", new=AsyncMock(return_value=gex_json)),
        patch(
            f"{M}.get_wall_break_event",
            return_value={"verdict": "CANDIDATE", "t1_verdict": None},
        ),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(return_value=df_amd),
        ),
    ):
        await h.new_cog().run_tick(at(WED, 16, 15))

    nvda_exits = [r for r in h.log_entries(mod.EVENT_EXIT) if r.get("symbol") == "NVDA"]
    assert len(nvda_exits) == 1
    assert nvda_exits[0]["payload"]["action"] == "TAKE_PROFIT_TO_BOXX"
    assert "提示併入右側第一段" in nvda_exits[0]["payload"]["lines"]


async def test_pos_verify_breakdown_skips_schedule_when_log_unavailable_and_alerts_on_retry(
    h: Harness,
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="META",
            channel=push_state.CHANNEL_RS_LEADER,
            stage=None,
            shares=15.0,
            avg_cost=200.0,
            capital_pct=4.0,
            breakout_wall=195.0,
            opened_trade_date="2026-11-30",
        ),
    )
    h.inputs = INPUTS_A
    h.holding_days = 2
    h.prices["META"] = 188.0
    prior_dates = pd.bdate_range(end=WED - timedelta(days=1), periods=10)
    full_idx = prior_dates.append(pd.DatetimeIndex([pd.Timestamp(WED)]))
    df_meta = pd.DataFrame(
        {"Low": [190.0] * 10 + [187.0], "Close": [195.0] * 10 + [188.0]},
        index=full_idx,
    )

    cog = h.new_cog()
    with (
        patch.object(
            push_state, "get_dry_run_log", side_effect=RuntimeError("db busy")
        ),
        patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(return_value=df_meta),
        ),
    ):
        await cog.run_tick(at(WED, 16, 15))

    # 日誌讀取失敗期間不得先排程，避免重試時因 UNIQUE 鍵回傳 False 而漏發 P0 警報
    assert h.scheduled_keys == set()
    h.mocks["notify"].assert_not_awaited()

    # 日誌恢復後重試，應完成排程並補發 P0 破底警報
    with patch(
        f"{M}.market_data_service.get_history_df",
        new=AsyncMock(return_value=df_meta),
    ):
        await cog.run_tick(at(WED, 16, 16))

    assert (
        1,
        "META",
        push_state.ACTION_BREAKDOWN_EXECUTE,
        "2026-12-03",
    ) in h.scheduled_keys
    dedups = {
        call.kwargs.get("dedup_key") for call in h.mocks["notify"].await_args_list
    }
    assert "push_live_pos_exit_1_META_VERIFY_BREAKDOWN_EXECUTE_2026-12-02" in dedups


async def test_breakdown_execute_action_checks_still_held_and_cancels_when_exited(
    h: Harness,
) -> None:
    h.inputs = INPUTS_A
    h.holdings[1] = []
    h.add_action(
        1,
        user_id=1,
        symbol="META",
        execute=WED,
        kind=push_state.ACTION_BREAKDOWN_EXECUTE,
    )
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0))
    assert h.actions[1].status != push_state.ACTION_STATUS_CANCELLED  # 單次不取消
    await cog.run_tick(at(WED, 10, 5))
    assert h.actions[1].status == push_state.ACTION_STATUS_CANCELLED
    exec_rows = h.log_entries(mod.EVENT_EXECUTION)
    assert len(exec_rows) == 1
    assert exec_rows[0]["verdict"] == mod.VERDICT_INFO
    assert any("已不在持倉" in r for r in exec_rows[0]["reasons"])
    assert not any(
        (call.kwargs.get("dedup_key") or "").startswith("push_live_action_execution_")
        for call in h.mocks["notify"].await_args_list
    )


async def test_ch3_user_reuses_account_snapshot_for_ch4_eval(c: Ch1Harness) -> None:
    c.base.inputs = INPUTS_B
    c.watchlist = [(1, "NVDA", True)]
    both_regime = replace(
        route_regime(
            INPUTS_B.spy_spot,
            INPUTS_B.gamma_flip,
            INPUTS_B.vix,
            INPUTS_B.vts_ratio,
            False,
        ),
        allow_channel4=True,
    )
    acct_spy = AsyncMock(side_effect=c._account)
    with (
        patch(f"{N}.load_account_snapshot", new=acct_spy),
        patch(f"{M}.route_regime", return_value=both_regime),
        patch(
            f"{N}.load_ch1_market_snapshot",
            new=AsyncMock(
                side_effect=lambda sym, now, **kw: snapshot(
                    sym,
                    now,
                    spot=102.0,
                    stock_gamma_flip=95.0,
                    session_vwap=100.0,
                    momentum=MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=1.0, m15=0.5),
                    call_wall=120.0,
                    volume_breakout=False,
                )
            ),
        ),
    ):
        await c.base.new_cog().run_tick(at(WED, 12, 0))

    assert acct_spy.await_count == 1
