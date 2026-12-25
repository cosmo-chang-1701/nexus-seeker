"""Beat-the-Market 實作接線端到端單元測試：情境 (a)、(c)、(d) 與體制 A 泊車／標題強化。"""

from __future__ import annotations

from contextlib import contextmanager

import logging

from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.embed_builders._core import NexusEmbed
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import INITIAL_HY_OAS_STATE, TIER_REDUCE
from market_analysis.push_engine.channel4_catalyst_rebound import (
    Ch4Evaluation,
    evaluate_channel4 as real_evaluate_channel4,
)
from market_analysis.push_engine.common import EntryEvaluation, MomentumSnapshot
from market_analysis.push_engine.silence_gate import SignalRequest
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_AGGRESSIVE,
    ProfileSelectorState,
)
from services.account_snapshot import AccountSnapshot
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_B,
    WED,
    Harness,
    _tick_at,
    at,
    h,
    regime_inputs,
    stock_row,
)
from tests.unit.test_push_engine_dry_run_ch1 import Ch1Harness, N, c, run, rotation_legs

__all__ = ["c", "h"]

_PS = "services.regime_profile_service"
_AGGRESSIVE_STATE = ProfileSelectorState(
    entry_profile="AGGRESSIVE",
    guard_profile="AGGRESSIVE",
    upgrade_streak=3,
    last_observed_trade_date=date(2026, 12, 1),
    reason_code="ACTIVE",
    last_regime="A",
)


# ════════════════════════════════════════════════════════════════════
# 情境 (a)：體制 A 積極權益解鎖與 CC 開倉封鎖解耦
# ════════════════════════════════════════════════════════════════════
async def test_scenario_a_aggressive_equity_unlocked_while_cc_blocked(
    h: Harness,
) -> None:
    """SPX +1.2% / VTS 0.95 / 衰退預警封鎖 CC → 進場參數取擴張版、日誌雙旗標正確、CC 賣出封鎖且 P1 顯示開關狀態。"""
    h.inputs = regime_inputs(506.0, 500.0, vix=16.0, vts=0.95)  # +1.2% (>+1.0%, <+1.5%)
    h.unlock_allowed = False  # 衰退預警：封鎖 CC 開倉，但不阻擋積極權益解鎖
    h.holdings[1] = [stock_row("NVDA", 100.0, 100.0)]
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol="NVDA",
            channel=push_state.CHANNEL_CH1,
            stage=1,
            shares=100.0,
            avg_cost=100.0,
            capital_pct=10.0,
            breakout_wall=None,
            opened_trade_date=WED.isoformat(),
        ),
    )

    cog = h.new_cog()
    with (
        patch(f"{_PS}.load_profile_state", return_value=_AGGRESSIVE_STATE),
        patch(f"{_PS}.get_regime_profile_mode_strict", return_value=PROFILE_MODE_AUTO),
    ):
        await cog.run_tick(at(WED, 12, 0))

        regimes = h.log_entries(mod.EVENT_REGIME)
        assert len(regimes) == 1
        payload = regimes[0]["payload"]
        assert payload["regime"] == "A"
        assert payload["unlock_aggressive_equity"] is True
        assert payload["unlock_full_cc"] is False

        # CC 開倉在確認窗內仍被封鎖（不讀取 holdings / 不出 CC 卡）
        assert h.log_entries("CC_SELL") == []

        tick = await _tick_at(cog, at(WED, 12, 5))
        tick.regime_decision = None
        await cog._phase_regime(tick)
        assert await cog._entry_profile(tick, 1) == REGIME_PROFILE_AGGRESSIVE

        # P1 卡片於體制 A 保留模式前綴並於描述附註兩組開關狀態
        await cog._gate_and_record(
            tick,
            1,
            SignalRequest("P1", "NEW_POSITION", "NVDA", "CH1", 1),
            event_kind=mod.EVENT_EXIT,
            reasons=("情境 a 測試",),
            payload={},
            embed=NexusEmbed(title="通道 1 進場"),
            notif_channel="push_engine_p1_entry",
            dedup_key="push_live_test_scenario_a_p1",
        )

    embed = h.mocks["notify"].await_args.kwargs["embed"]
    assert embed.title == "[積極模式 16.0%] 通道 1 進場"
    assert "積極權益：已解鎖／CC 開倉：封鎖" in (embed.description or "")


async def test_regime_unlock_aggressive_equity_transition_is_logged(
    h: Harness,
) -> None:
    """unlock_aggressive_equity 由 False 轉 True（即使 unlock_full_cc 維持 False）須寫入新 REGIME 列。"""
    cog = h.new_cog()
    h.unlock_allowed = False
    h.inputs = INPUTS_A  # +1.0% → 兩個開關皆 False
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = regime_inputs(
        506.0, 500.0, vix=16.0, vts=0.95
    )  # +1.2% → 僅積極權益 True
    await cog.run_tick(at(WED, 11, 5))

    regimes = h.log_entries(mod.EVENT_REGIME)
    assert [
        (r["payload"]["unlock_aggressive_equity"], r["payload"]["unlock_full_cc"])
        for r in regimes
    ] == [
        (False, False),
        (True, False),
    ]


# ════════════════════════════════════════════════════════════════════
# 情境 (c)：核心基地 SPY/QQQ 不排擠 CH4 額度 + 體制切換核心輪動 + 體制 A 泊車
# ════════════════════════════════════════════════════════════════════
async def test_scenario_c_core_index_equity_does_not_crowd_out_ch4_inputs(
    c: Ch1Harness,
) -> None:
    """體制 A 持有核心基地 SPY/QQQ（$40,000）時，Ch4Inputs 與 Ch4PathCInputs 皆帶入 core_index_equity 且不排擠 CH4 准入。"""
    c.base.inputs = regime_inputs(510.0, 500.0, vix=15.0, vts=0.90)  # +2.0%
    c.non_boxx_equity = 55_000.0  # 總非 BOXX 含 $40k SPY/QQQ，主動權益僅 $15k
    c.snapshot_fields = {
        "spot": 500.0,
        "atr_15m": 1.0,
        "call_wall": 540.0,
        "stock_gamma_flip": 480.0,
        "max_pain": 500.0,
        "structure_invalidation": 488.0,
        "session_vwap": 495.0,
        # W/3D 為負讓真實 CH1 否決，轉由真實 CH4 路徑 A/B/C 評估
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.3),
    }
    captured_path_c: list[Any] = []
    captured_ab: list[Any] = []

    def spy_path_c(
        inputs: Any,
        regime: Any,
        now: Any,
        *,
        profile: Any = None,
        guard_profile: Any = None,
    ) -> Ch4Evaluation:
        captured_path_c.append(inputs)
        return Ch4Evaluation(
            channel="CH4",
            symbol=inputs.symbol,
            status="VETOED",
            priority=None,
            stage=None,
            target_shares=0,
            target_capital_pct=0.0,
            entry_price=None,
            stop_price=None,
            risk_per_share=0.0,
            reward_per_share=0.0,
            rr=0.0,
            max_loss_pct_nav=0.0,
            max_pain_premium_pct=0.0,
            breakout_wall=None,
            new_call_wall=None,
            reasons=("測試轉回路徑 A/B",),
            notes=(),
            ch4_path="C",
        )

    def spy_ab(
        inputs: Any,
        regime: Any,
        now: Any,
        *,
        profile: Any = None,
        guard_profile: Any = None,
    ) -> EntryEvaluation:
        captured_ab.append(inputs)
        return real_evaluate_channel4(
            inputs, regime, now, profile=profile, guard_profile=guard_profile
        )

    account_with_core = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=250.0,
        boxx_price=115.0,
        held_qty={"NVDA": 0.0},
        red_line=13_000.0,
        unknown_reasons=(),
        non_boxx_equity=55_000.0,
        cash=16_250.0,
        core_index_equity=40_000.0,
        rotation_legs=rotation_legs(115.0, 250.0),
        short_put_collateral=0.0,
    )
    with (
        patch(
            f"{N}.load_account_snapshot",
            new=AsyncMock(return_value=account_with_core),
        ),
        patch(
            f"{N}.evaluate_channel1",
            side_effect=lambda *a, **kw: c.result,
        ),
        patch(f"{N}.evaluate_channel4_path_c", side_effect=spy_path_c),
        patch(f"{N}.evaluate_channel4", side_effect=spy_ab),
    ):
        await run(c, WED, 11, 45)

    assert len(captured_path_c) == 1
    assert captured_path_c[0].core_index_equity == 40_000.0
    assert len(captured_ab) == 1
    assert captured_ab[0].core_index_equity == 40_000.0
    ch4_rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(ch4_rows) == 1
    assert ch4_rows[0]["verdict"] == "WOULD_PUSH"


async def test_scenario_c_regime_switch_emits_core_rotation_and_protects_red_line(
    h: Harness, kv: dict[str, Any]
) -> None:
    """體制 B → A 產出 BOXX→SPY/QQQ 排程建議卡並嚴守 $13,000 紅線；A → B 撤回卡暫停。"""
    snap_b_to_a = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=100.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        non_boxx_equity=0.0,
        cash=15_000.0,  # BOXX $10k + cash $15k = $25k → 可輪動 $12k（保留 $13k）
        core_index_equity=0.0,
    )
    snap_a_to_b = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=0.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        non_boxx_equity=30_000.0,
        cash=13_000.0,
        core_index_equity=30_000.0,
    )
    cog = h.new_cog()

    # 1. B → A
    h.inputs = INPUTS_B
    with patch(
        f"{mod.__name__}.load_account_snapshot", new=AsyncMock(return_value=snap_b_to_a)
    ):
        await cog.run_tick(at(WED, 11, 0))
        assert h.log_entries(mod.EVENT_CORE_ROTATION) == []

        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 5))

    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert len(rows) == 1
    assert rows[0]["payload"]["direction"] == "BOXX_TO_CORE"
    assert rows[0]["payload"]["amount"] == 12_000.0
    assert rows[0]["payload"]["protected_red_line"] == 13_000.0
    notify_call = h.mocks["notify"].await_args
    assert notify_call.args[2] == "push_engine_p2_watch"
    assert (
        notify_call.kwargs["dedup_key"] == "push_live_core_rotation_1_B_to_A_2026-12-02"
    )

    # 2. A → B：撤回卡暫停
    h.mocks["notify"].reset_mock()
    h.inputs = INPUTS_B
    with patch(
        f"{mod.__name__}.load_account_snapshot", new=AsyncMock(return_value=snap_a_to_b)
    ):
        await cog.run_tick(at(WED, 11, 10))

    assert len(h.log_entries(mod.EVENT_CORE_ROTATION)) == 1
    h.mocks["notify"].assert_not_awaited()


_HELD_CORE_SNAP = AccountSnapshot(
    nav=100_000.0,
    boxx_shares=0.0,
    boxx_price=100.0,
    held_qty={},
    red_line=13_000.0,
    unknown_reasons=(),
    non_boxx_equity=30_000.0,
    cash=13_000.0,
    core_index_equity=30_000.0,
)


@pytest.mark.parametrize("new_regime", ["B", "C"])
async def test_regime_switch_core_withdraw_muted(
    h: Harness, kv: dict[str, Any], new_regime: str
) -> None:
    """A → B／C 不推播撤回卡、不留待辦，之後的 tick 也不補送。"""
    load = AsyncMock(return_value=_HELD_CORE_SNAP)
    cog = h.new_cog()
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 0))
        h.inputs = (
            INPUTS_B
            if new_regime == "B"
            else regime_inputs(490.0, 500.0, vix=30.0, vts=1.10)
        )
        await cog.run_tick(at(WED, 11, 5))
        await cog.run_tick(at(WED, 11, 10))

    assert [r["payload"]["regime"] for r in h.log_entries(mod.EVENT_REGIME)] == [
        "A",
        new_regime,
    ]
    assert h.log_entries(mod.EVENT_CORE_ROTATION) == []
    assert kv.get(_PENDING) is None
    assert cog._pending_core_rotation_from is None
    assert len(cog._core_rotation_seen) == 0
    assert not any(
        str(call.kwargs.get("dedup_key", "")).startswith("push_live_core_rotation")
        for call in h.mocks["notify"].await_args_list
    )


async def test_hy_oas_core_withdraw_still_sent(h: Harness, kv: dict[str, Any]) -> None:
    """靜音的切換之後 HY OAS 升至實質減碼，撤回卡照常推播。"""
    hy = AsyncMock(return_value=INITIAL_HY_OAS_STATE)
    cog = h.new_cog()
    with patch.object(mod, "get_hy_oas_state", hy), patch(
        f"{mod.__name__}.load_account_snapshot",
        new=AsyncMock(return_value=_HELD_CORE_SNAP),
    ):
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 0))
        h.inputs = INPUTS_B
        await cog.run_tick(at(WED, 11, 5))
        assert h.log_entries(mod.EVENT_CORE_ROTATION) == []
        hy.return_value = replace(INITIAL_HY_OAS_STATE, effective_tier=TIER_REDUCE)
        await cog.run_tick(at(WED, 11, 10))

    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert [r["payload"]["direction"] for r in rows] == ["CORE_TO_BOXX"]
    assert rows[0]["payload"]["hy_oas_triggered"] is True
    h.mocks["notify"].assert_awaited()
    assert "push_live_core_rotation_hy_1_2026-12-02" in [
        call.kwargs.get("dedup_key") for call in h.mocks["notify"].await_args_list
    ]


async def test_core_rotation_snapshot_failure_does_not_block_phase_regime(
    h: Harness, kv: dict[str, Any]
) -> None:
    """load_account_snapshot 拋例外時，體制切換日誌與記憶體更新不得被阻斷。"""
    cog = h.new_cog()
    h.inputs = INPUTS_B
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_A
    with patch(
        f"{mod.__name__}.load_account_snapshot",
        new=AsyncMock(side_effect=RuntimeError("snapshot down")),
    ):
        await cog.run_tick(at(WED, 11, 5))
    assert [r["regime"] for r in h.log_entries(mod.EVENT_REGIME)] == ["B", "A"]
    assert h.log_entries(mod.EVENT_CORE_ROTATION) == []


async def test_regime_a_standby_cash_parks_in_core_index_instead_of_boxx(
    h: Harness,
) -> None:
    """確認處於體制 A 時，10:00 閒置現金超過 $13,000 改建議泊入 SPY/QQQ 核心基地（不推 BOXX 歸集）。"""
    h.inputs = INPUTS_A
    h.prices["BOXX"] = 100.0
    h.user_ids = [1, 2]
    h.cash = {1: 20_000.0, 2: 12_500.0}
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    rows = h.log_entries(mod.EVENT_BOXX)
    assert [r["user_id"] for r in rows] == [1]
    assert rows[0]["payload"]["title"] == "[排程] 體制 A 核心基地泊車"
    assert rows[0]["payload"]["parking_plan"]["parkable_amount"] == 7_000.0
    assert rows[0]["payload"]["parking_plan"]["protected_red_line"] == 13_000.0
    assert any("SPY／QQQ" in line for line in rows[0]["payload"]["lines"])


# ════════════════════════════════════════════════════════════════════
# 情境 (d)：盤後 CH4 檢核（T+4 橫盤時間停損 vs 保本鎖後取消時間停損並上移 10MA）
# ════════════════════════════════════════════════════════════════════
async def _seed_ch4(
    h: Harness,
    symbol: str,
    *,
    stop_price: float,
    breakeven_locked: bool,
    ch4_path: str | None = "C",
) -> None:
    await push_state.upsert_engine_position(
        1,
        push_state.MODE_DRY_RUN,
        push_state.EnginePosition(
            symbol=symbol,
            channel=push_state.CHANNEL_CH4,
            stage=None,
            shares=10.0,
            avg_cost=100.0,
            capital_pct=4.0,
            breakout_wall=125.0,
            opened_trade_date="2026-11-25",
            ch4_path=ch4_path,
        ),
    )
    await push_state.upsert_ch4_meta(
        1,
        push_state.MODE_DRY_RUN,
        push_state.Ch4Meta(
            symbol=symbol,
            stop_price=stop_price,
            breakeven_locked=breakeven_locked,
        ),
    )


async def test_scenario_d_t4_aggressive_sideways_non_breakeven_triggers_time_stop(
    h: Harness,
) -> None:
    """擴張組 T+4 未鎖保本且未破阻力 → 盤後排程 ACTION_CH4_TIME_STOP 並發送 P0 卡。"""
    await _seed_ch4(h, "NVDA", stop_price=96.0, breakeven_locked=False, ch4_path="B")
    h.inputs = regime_inputs(506.0, 500.0, vix=16.0, vts=0.95)
    h.prices["NVDA"] = 100.8
    h.holding_days = 4
    with (
        patch(f"{_PS}.load_profile_state", return_value=_AGGRESSIVE_STATE),
        patch(f"{_PS}.get_regime_profile_mode_strict", return_value=PROFILE_MODE_AUTO),
    ):
        await h.new_cog().run_tick(at(WED, 16, 15))

    h.mocks["schedule"].assert_awaited_once()
    assert h.mocks["schedule"].call_args.args[3] == push_state.ACTION_CH4_TIME_STOP
    exits = [r for r in h.log_entries(mod.EVENT_EXIT) if r.get("channel") == "CH4"]
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "CH4_TIME_STOP"
    assert h.log_entries(mod.EVENT_CH4_TRAILING) == []


async def test_scenario_d_t4_breakeven_locked_cancels_time_stop_and_emits_10ma_trailing(
    h: Harness,
) -> None:
    """擴張組 T+4 已鎖保本（stop >= entry * 1.002）→ 取消時間停損、查 10MA 並發送移動止盈線更新卡且去重。"""
    await _seed_ch4(h, "AVGO", stop_price=100.20, breakeven_locked=False, ch4_path="C")
    h.inputs = regime_inputs(506.0, 500.0, vix=16.0, vts=0.95)
    h.prices["AVGO"] = 112.0
    h.holding_days = 4
    daily_df = pd.DataFrame(
        {
            "Close": [
                101.0,
                102.0,
                103.0,
                104.0,
                105.0,
                106.0,
                107.0,
                108.0,
                109.0,
                110.0,
            ]
        },
        index=pd.date_range("2026-11-18", periods=10, freq="B"),
    )
    cog = h.new_cog()
    with (
        patch(f"{_PS}.load_profile_state", return_value=_AGGRESSIVE_STATE),
        patch(f"{_PS}.get_regime_profile_mode_strict", return_value=PROFILE_MODE_AUTO),
        patch(
            f"{mod.__name__}.market_data_service.get_history_df",
            new=AsyncMock(return_value=daily_df),
        ),
        patch(
            f"{mod.__name__}.vwap_utils.fetch_session_vwap",
            new=AsyncMock(return_value=108.25),
        ),
    ):
        await cog.run_tick(at(WED, 16, 15))
        # 同日再跑一次 tick（例如失敗重試情境）不應重複發卡
        await cog.run_tick(at(WED, 16, 20))

    h.mocks["schedule"].assert_not_awaited()
    assert h.log_entries(mod.EVENT_EXIT) == []
    trailing_rows = h.log_entries(mod.EVENT_CH4_TRAILING)
    assert len(trailing_rows) == 1
    row_payload = trailing_rows[0]["payload"]
    assert row_payload["suggested_stop_price"] == 105.50
    assert row_payload["sma_10"] == 105.50
    assert row_payload["session_vwap"] == 108.25
    assert "STOP MARKET 105.50" in "\n".join(row_payload["lines"])

    notify_call = h.mocks["notify"].await_args
    assert notify_call.args[1:] == (1, "push_engine_p2_watch")
    assert notify_call.kwargs["dedup_key"] == "push_live_ch4_trailing_1_AVGO_2026-12-02"
    embed = notify_call.kwargs["embed"]
    assert isinstance(embed, NexusEmbed)
    assert "移動止盈線更新｜通道 4 AVGO" in (embed.title or "")


async def test_scenario_d_vwap_failure_falls_back_gracefully_with_sma_10(
    h: Harness,
) -> None:
    """Session VWAP 取得失敗時仍應 fail-safe（session_vwap=None）並正常以 10MA 更新移動止盈。"""
    await _seed_ch4(h, "MU", stop_price=100.20, breakeven_locked=True, ch4_path="A")
    h.prices["MU"] = 112.0
    h.holding_days = 4
    daily_df = pd.DataFrame(
        {
            "Close": [
                101.0,
                102.0,
                103.0,
                104.0,
                105.0,
                106.0,
                107.0,
                108.0,
                109.0,
                110.0,
            ]
        },
        index=pd.date_range("2026-11-18", periods=10, freq="B"),
    )
    with (
        patch.object(
            PushEngineDryRunCog,
            "_entry_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(
            f"{mod.__name__}.market_data_service.get_history_df",
            new=AsyncMock(return_value=daily_df),
        ),
        patch(
            f"{mod.__name__}.vwap_utils.fetch_session_vwap",
            new=AsyncMock(side_effect=RuntimeError("vwap down")),
        ),
    ):
        await h.new_cog().run_tick(at(WED, 16, 15))

    trailing_rows = h.log_entries(mod.EVENT_CH4_TRAILING)
    assert len(trailing_rows) == 1
    assert trailing_rows[0]["payload"]["suggested_stop_price"] == 105.50
    assert trailing_rows[0]["payload"]["session_vwap"] is None


async def test_regime_memory_backward_compatible_with_legacy_rows(h: Harness) -> None:
    """重啟後回推舊格式 REGIME 列（缺少 unlock_aggressive_equity 鍵）須安全視為 False。"""
    h.db_rows.append(
        {
            "id": 1,
            "user_id": None,
            "trade_date": WED.isoformat(),
            "event_kind": mod.EVENT_REGIME,
            "channel": None,
            "symbol": None,
            "priority": None,
            "regime": "B",
            "verdict": "INFO",
            "reasons": [],
            "payload": {"regime": "B", "unlock_full_cc": False},
        }
    )
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 11, 0))
    mem = await cog._regime_memory(tick)
    assert mem is not None
    assert mem.logged == ("B", False, False)
    assert mem.known == ("B", False, False)


@pytest.mark.parametrize("cash,expected_rows", [(13_499.0, 0), (13_500.0, 1)])
async def test_core_parking_card_skipped_below_min_excess(
    h: Harness, cash: float, expected_rows: int
) -> None:
    h.inputs = INPUTS_A
    h.prices["BOXX"] = 100.0
    h.cash = {1: cash}
    await h.new_cog().run_tick(at(WED, 10, 0, 1))
    assert len(h.log_entries(mod.EVENT_BOXX)) == expected_rows


async def test_deferred_core_rotation_dispatches_when_vts_recovers(
    h: Harness, kv: dict[str, Any]
) -> None:
    snap = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=100.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        non_boxx_equity=0.0,
        cash=15_000.0,
        core_index_equity=0.0,
    )
    cog = h.new_cog()
    inverted = regime_inputs(505.0, 500.0, vts=1.05)
    with patch(
        f"{mod.__name__}.load_account_snapshot", new=AsyncMock(return_value=snap)
    ):
        h.inputs = INPUTS_B
        await cog.run_tick(at(WED, 11, 0))
        h.inputs = inverted
        await cog.run_tick(at(WED, 11, 5))
        await cog.run_tick(at(WED, 11, 10))
        assert h.log_entries(mod.EVENT_CORE_ROTATION) == []
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 15))
        await cog.run_tick(at(WED, 11, 20))

    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert len(rows) == 1
    assert rows[0]["payload"]["direction"] == "BOXX_TO_CORE"
    assert rows[0]["payload"]["prev_regime"] == "B"
    assert cog._pending_core_rotation_from is None


async def test_deferred_core_rotation_cleared_on_leaving_regime_a(
    h: Harness, kv: dict[str, Any]
) -> None:
    cog = h.new_cog()
    h.inputs = INPUTS_B
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = regime_inputs(505.0, 500.0, vts=1.05)
    await cog.run_tick(at(WED, 11, 5))
    assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
    h.inputs = INPUTS_B
    await cog.run_tick(at(WED, 11, 10))
    assert cog._pending_core_rotation_from is None


# ════════════════════════════════════════════════════════════════════
# B／C → A 核心輪動待辦：跨重啟保留與失敗重試
# ════════════════════════════════════════════════════════════════════
_PENDING = mod.PENDING_CORE_ROTATION_KV_KEY
_ROTATE_SNAP = AccountSnapshot(
    nav=100_000.0,
    boxx_shares=100.0,
    boxx_price=100.0,
    held_qty={},
    red_line=13_000.0,
    unknown_reasons=(),
    non_boxx_equity=0.0,
    cash=15_000.0,
    core_index_equity=0.0,
)
_PARTIAL_SNAP = replace(_ROTATE_SNAP, cash=None, unknown_reasons=("現金讀取失敗",))
_NO_ADVICE_SNAP = replace(_ROTATE_SNAP, boxx_shares=0.0, cash=5_000.0)
_INVERTED = regime_inputs(505.0, 500.0, vts=1.05)


@pytest.fixture
def kv() -> Iterator[dict[str, Any]]:
    """以記憶體字典取代待辦的 kv 讀寫。"""
    store: dict[str, Any] = {}

    async def _save(key: str, value: Any) -> bool:
        store[key] = value
        return True

    with (
        patch.object(mod, "save_kv_cache", side_effect=_save),
        patch.object(mod, "get_kv_cache_or_raise", side_effect=store.get),
    ):
        yield store


def _snapshots(by_user: dict[int, list[Any]]) -> AsyncMock:
    """每位使用者依序回傳；序列只剩一個時持續沿用。例外物件會拋出。"""

    async def _load(bot: Any, user_id: int, **_: Any) -> Any:
        queue = by_user[user_id]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    return AsyncMock(side_effect=_load)


def _sent_users(h: Harness) -> list[int]:
    return [call.args[1] for call in h.mocks["notify"].await_args_list]


async def _b_then_a(h: Harness, cog: PushEngineDryRunCog) -> None:
    h.inputs = INPUTS_B
    await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_A
    await cog.run_tick(at(WED, 11, 5))


async def test_pending_core_rotation_survives_restart(
    h: Harness, kv: dict[str, Any]
) -> None:
    load = _snapshots({1: [_ROTATE_SNAP]})
    with (
        patch(f"{mod.__name__}.load_account_snapshot", new=load),
    ):
        first = h.new_cog()
        h.inputs = INPUTS_B
        await first.run_tick(at(WED, 11, 0))
        h.inputs = _INVERTED
        await first.run_tick(at(WED, 11, 5))
        assert kv[_PENDING] == {"date": WED.isoformat(), "prev_regime": "B"}
        assert _sent_users(h) == []

        second = h.new_cog()
        h.inputs = INPUTS_A
        await second.run_tick(at(WED, 11, 10))
        await second.run_tick(at(WED, 11, 15))

    assert _sent_users(h) == [1]
    assert kv[_PENDING] is None
    assert second._pending_core_rotation_from is None


@pytest.mark.parametrize(
    "stored",
    [
        {"date": "2026-12-01", "prev_regime": "B"},
        {"date": WED.isoformat(), "prev_regime": "A"},
        {"date": WED.isoformat()},
        "broken",
        None,
    ],
)
async def test_pending_core_rotation_ignores_other_day_or_malformed(
    h: Harness, kv: dict[str, Any], stored: Any
) -> None:
    kv[_PENDING] = stored
    load = _snapshots({1: [_ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 0))
    assert cog._pending_core_rotation_from is None
    assert _sent_users(h) == []


async def test_failed_core_rotation_user_is_retried_without_resending_others(
    h: Harness, kv: dict[str, Any]
) -> None:
    h.user_ids = [1, 2]
    load = _snapshots(
        {1: [_ROTATE_SNAP], 2: [RuntimeError("snapshot down"), _ROTATE_SNAP]}
    )
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        assert _sent_users(h) == [1]
        assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
        await cog.run_tick(at(WED, 11, 10))
        await cog.run_tick(at(WED, 11, 15))
    assert _sent_users(h) == [1, 2]
    assert kv[_PENDING] is None


async def test_partial_snapshot_core_rotation_is_retried(
    h: Harness, kv: dict[str, Any]
) -> None:
    load = _snapshots({1: [_PARTIAL_SNAP, _ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        assert _sent_users(h) == []
        assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
        await cog.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == [1]
    assert kv[_PENDING] is None


async def test_no_advice_user_not_reevaluated(h: Harness, kv: dict[str, Any]) -> None:
    h.user_ids = [1, 2]
    load = _snapshots(
        {
            1: [_NO_ADVICE_SNAP, _ROTATE_SNAP],
            2: [RuntimeError("snapshot down"), _ROTATE_SNAP],
        }
    )
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        await cog.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == [2]
    assert [c.args[1] for c in load.await_args_list] == [1, 2, 2]
    assert kv[_PENDING] is None


async def test_leadership_lost_mid_dispatch_keeps_pending(
    h: Harness, kv: dict[str, Any]
) -> None:
    h.user_ids = [1, 2]

    async def _notify(bot: Any, user_id: int, *args: Any, **kwargs: Any) -> bool:
        bot._is_leader_instance = False
        return False

    h.mocks["notify"].side_effect = _notify
    load = _snapshots({1: [_ROTATE_SNAP], 2: [_ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
        assert kv[_PENDING] == {"date": WED.isoformat(), "prev_regime": "B"}
        assert _sent_users(h) == [1]

        h.bot._is_leader_instance = True
        h.mocks["notify"].reset_mock(side_effect=True)
        await cog.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == [1, 2]
    assert kv[_PENDING] is None


async def test_notify_exception_core_rotation_is_retried(
    h: Harness, kv: dict[str, Any]
) -> None:
    h.mocks["notify"].side_effect = [RuntimeError("queue down"), True]
    load = _snapshots({1: [_ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        assert cog._pending_core_rotation_from == (WED.isoformat(), "B")
        await cog.run_tick(at(WED, 11, 10))
        await cog.run_tick(at(WED, 11, 15))
    assert h.mocks["notify"].await_count == 2
    assert kv[_PENDING] is None


async def test_pending_core_rotation_reloaded_after_leadership_returns(
    h: Harness, kv: dict[str, Any]
) -> None:
    load = _snapshots({1: [_ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 0))
        h.bot._is_leader_instance = False
        await cog.run_tick(at(WED, 11, 5))
        # 期間另一個實例留下待辦
        kv[_PENDING] = {"date": WED.isoformat(), "prev_regime": "B"}
        h.bot._is_leader_instance = True
        await cog.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == [1]
    assert kv[_PENDING] is None


async def test_second_reentry_same_day_reevaluates_no_advice_user(
    h: Harness, kv: dict[str, Any]
) -> None:
    load = _snapshots({1: [_NO_ADVICE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        await _b_then_a(h, cog)
        h.inputs = INPUTS_B
        await cog.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == []
    load = _snapshots({1: [_ROTATE_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        h.inputs = INPUTS_A
        await cog.run_tick(at(WED, 11, 15))
        await cog.run_tick(at(WED, 11, 20))
    assert _sent_users(h) == [1]
    rows = h.log_entries(mod.EVENT_CORE_ROTATION)
    assert [r["payload"]["direction"] for r in rows] == ["BOXX_TO_CORE"]


async def test_failed_pending_write_is_retried_next_tick(
    h: Harness, kv: dict[str, Any]
) -> None:
    results = [False, True]

    async def _save(key: str, value: Any) -> bool:
        ok = results.pop(0)
        if ok:
            kv[key] = value
        return ok

    with patch.object(mod, "save_kv_cache", side_effect=_save):
        cog = h.new_cog()
        h.inputs = INPUTS_B
        await cog.run_tick(at(WED, 11, 0))
        h.inputs = _INVERTED
        await cog.run_tick(at(WED, 11, 5))
        assert _PENDING not in kv
        await cog.run_tick(at(WED, 11, 10))
    assert kv[_PENDING] == {"date": WED.isoformat(), "prev_regime": "B"}


async def test_clear_does_not_overwrite_pending_written_by_another_instance(
    h: Harness, kv: dict[str, Any]
) -> None:
    cog = h.new_cog()
    await cog._set_pending_core_rotation((WED.isoformat(), "B"))
    other = {"date": WED.isoformat(), "prev_regime": "C"}
    kv[_PENDING] = other
    await cog._set_pending_core_rotation(None)
    assert kv[_PENDING] == other
    tick = await _tick_at(cog, at(WED, 11, 0))
    await cog._load_pending_core_rotation(tick)
    assert cog._pending_core_rotation_from == (WED.isoformat(), "C")


async def test_failed_send_is_resent_after_restart_with_log_on(
    h: Harness, kv: dict[str, Any]
) -> None:
    h.mocks["notify"].side_effect = [RuntimeError("queue down"), True]
    load = _snapshots({1: [_ROTATE_SNAP]})
    with (
        patch(f"{mod.__name__}.load_account_snapshot", new=load),
        patch.object(
            mod.push_state, "log_dry_run", wraps=mod.push_state.log_dry_run
        ) as log,
    ):
        await _b_then_a(h, h.new_cog())
        restarted = h.new_cog()
        await restarted.run_tick(at(WED, 11, 10))
    assert _sent_users(h) == [1, 1]
    assert kv[_PENDING] is None
    rotation_rows = [
        c.args[0]
        for c in log.await_args_list
        if c.args[0].event_kind == mod.EVENT_CORE_ROTATION
    ]
    assert len(rotation_rows) == 1


async def test_missing_snapshot_warns_once_per_day(
    h: Harness, kv: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    load = _snapshots({1: [_PARTIAL_SNAP]})
    with patch(f"{mod.__name__}.load_account_snapshot", new=load):
        cog = h.new_cog()
        with caplog.at_level(logging.DEBUG, logger=mod.logger.name):
            await _b_then_a(h, cog)
            await cog.run_tick(at(WED, 11, 10))
    levels = [r.levelno for r in caplog.records if "帳戶快照資料缺失" in r.message]
    assert levels == [logging.WARNING, logging.DEBUG]


# ════════════════════════════════════════════════════════════════════
# 重啟後：移動止盈卡與 BOXX 歸集卡未送達須補送
# ════════════════════════════════════════════════════════════════════
@contextmanager
def _trailing_patches() -> Iterator[None]:
    daily_df = pd.DataFrame(
        {"Close": [float(v) for v in range(101, 111)]},
        index=pd.date_range("2026-11-18", periods=10, freq="B"),
    )
    with (
        patch(f"{_PS}.load_profile_state", return_value=_AGGRESSIVE_STATE),
        patch(f"{_PS}.get_regime_profile_mode_strict", return_value=PROFILE_MODE_AUTO),
        patch(
            f"{mod.__name__}.market_data_service.get_history_df",
            new=AsyncMock(return_value=daily_df),
        ),
        patch(
            f"{mod.__name__}.vwap_utils.fetch_session_vwap",
            new=AsyncMock(return_value=108.25),
        ),
    ):
        yield


async def _seed_trailing(h: Harness) -> None:
    await _seed_ch4(h, "AVGO", stop_price=100.20, breakeven_locked=False, ch4_path="C")
    h.inputs = regime_inputs(506.0, 500.0, vix=16.0, vts=0.95)
    h.prices["AVGO"] = 112.0
    h.holding_days = 4


def _trailing_sends(h: Harness) -> int:
    return sum(
        str(c.kwargs.get("dedup_key")).startswith("push_live_ch4_trailing_")
        for c in h.mocks["notify"].await_args_list
    )


async def test_undelivered_trailing_card_is_sent_once_after_restart(
    h: Harness,
) -> None:
    await _seed_trailing(h)
    with _trailing_patches():
        h.mocks["notify"].return_value = False
        await h.new_cog().run_tick(at(WED, 16, 15))
        assert len(h.log_entries(mod.EVENT_CH4_TRAILING)) == 1

        h.mocks["notify"].return_value = True
        h.mocks["notify"].reset_mock()
        await h.new_cog().run_tick(at(WED, 16, 20))
        await h.new_cog().run_tick(at(WED, 16, 25))
    assert _trailing_sends(h) == 1


async def test_trailing_dedup_key_read_error_retries_in_window(h: Harness) -> None:
    await _seed_trailing(h)
    with _trailing_patches():
        h.mocks["notify"].return_value = False
        await h.new_cog().run_tick(at(WED, 16, 15))

        h.mocks["notify"].return_value = True
        h.mocks["notify"].reset_mock()
        cog = h.new_cog()
        with patch.object(mod, "get_kv_cache_or_raise", side_effect=RuntimeError("db")):
            await cog.run_tick(at(WED, 16, 20))
        assert _trailing_sends(h) == 0
        await cog.run_tick(at(WED, 16, 25))
    assert _trailing_sends(h) == 1


def _boxx_sends(h: Harness) -> int:
    return sum(
        str(c.kwargs.get("dedup_key")).startswith("push_live_boxx_")
        for c in h.mocks["notify"].await_args_list
    )


async def test_undelivered_boxx_card_is_sent_once_after_restart(h: Harness) -> None:
    h.cash[1] = 40_000.0
    h.prices[mod.BOXX_SYMBOL] = 110.0
    h.mocks["notify"].return_value = False
    await h.new_cog().run_tick(at(WED, 10, 0))
    assert len(h.log_entries(mod.EVENT_BOXX)) == 1

    h.mocks["notify"].return_value = True
    h.mocks["notify"].reset_mock()
    cog = h.new_cog()
    with patch.object(mod, "get_kv_cache_or_raise", side_effect=RuntimeError("db")):
        await cog.run_tick(at(WED, 10, 5))
    assert _boxx_sends(h) == 0
    await cog.run_tick(at(WED, 10, 10))
    await h.new_cog().run_tick(at(WED, 10, 15))
    assert _boxx_sends(h) == 1
