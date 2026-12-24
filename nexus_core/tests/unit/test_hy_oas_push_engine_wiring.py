"""單元測試：HY OAS 三段式曝險節流閥與推播引擎接線。

驗證 `push_engine_dry_run.py`、`push_engine_ch1.py` 與 `push_engine_cc_sell.py`：
- 四層級（NORMAL／CAUTION／REDUCE／SYSTEMIC）與遲滯鎖定對體制路由、參數組之影響；
- 體制 A 下 `REDUCE`／`SYSTEMIC`／遲滯鎖定之核心基地撤回（`CORE_TO_BOXX`）與日誌去重；
- `CAUTION`+ 持有 `QLD`／`SSO` 時之 `+2x ETF` 退出警報與 `push_live_` 去重；
- `CAUTION` 下 `_boxx_sweep_user` 載入 `nav` 與 `core_index_equity` 嚴守 50%–60% 上限；
- 通道 4 盤中保本保護（`CAUTION`／`REDUCE` 不清倉保本贏家，體制 C／MDD 照常強平）
  與盤後 `T+3` 收斂／移動止盈；
- `SYSTEMIC` 全面封鎖通道 1／2／3／4（含路徑 C）新倉；
- 通道 1／2／3／4 與 CC 賣出 P1 卡片合規行正確渲染 HY OAS 節流狀態。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import _Tick
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    tier_badge,
)
from market_analysis.push_engine.channel1_right_side import (
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.channel2_stage0 import (
    evaluate_channel2 as real_evaluate_channel2,
)
from market_analysis.push_engine.channel3_rs_leader import (
    evaluate_channel3 as real_evaluate_channel3,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4 as real_evaluate_channel4,
    evaluate_channel4_path_c as real_evaluate_channel4_path_c,
)
from market_analysis.push_engine.common import EntryEvaluation, MomentumSnapshot
from market_analysis.push_engine.router import route_regime
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from services.account_snapshot import AccountSnapshot
from tests.unit.test_push_engine_cc_sell_wiring import CcEnv, cc, run_at
from tests.unit.test_push_engine_dry_run import (
    FRI,
    INPUTS_A,
    INPUTS_A_WIDE,
    INPUTS_B,
    INPUTS_C,
    Harness,
    M,
    _keep_patches,
    _macro_flatten_rows,
    _seed_keep_position,
    at,
    h,
    stock_row,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    N,
    WED,
    Ch1Harness,
    c,
    evaluation,
    run,
)

__all__ = ["c", "cc", "h"]


def _hy_state(
    tier: HyOasTier,
    *,
    locked: bool = False,
    pending: Optional[HyOasTier] = None,
    breach_days: int = 0,
    recovery_days: int = 0,
    hy_oas: float = 400.0,
    hy_oas_1m: float = 20.0,
) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=pending,
        consecutive_breach_days=breach_days,
        hysteresis_locked=locked,
        recovery_streak_days=recovery_days,
        last_fred_date=WED,
        hy_oas=hy_oas,
        hy_oas_1m=hy_oas_1m,
        ig_oas=100.0,
        ig_oas_1m=5.0,
        hy_ig_spread=hy_oas - 100.0,
        hy_ig_spread_1m=hy_oas_1m - 5.0,
        vts_ratio=0.90,
        reason="測試狀態",
    )


def _tick_at(hour: int = 11, minute: int = 45) -> _Tick:
    return _Tick(
        now_et=at(WED, hour, minute),
        trade_date=WED,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


def _ch4_position(
    symbol: str = "NVDA",
    *,
    avg_cost: float = 100.0,
    breakout_wall: Optional[float] = 120.0,
    opened_trade_date: str = "2026-11-27",
) -> push_state.EnginePosition:
    return push_state.EnginePosition(
        symbol=symbol,
        channel=push_state.CHANNEL_CH4,
        stage=0,
        shares=10.0,
        avg_cost=avg_cost,
        capital_pct=5.0,
        breakout_wall=breakout_wall,
        opened_trade_date=opened_trade_date,
        ch4_path="B",
    )


# ── 1. Tick 快取與 fail-safe 讀取 ────────────────────────────────────────


async def test_hy_oas_state_cached_per_tick_and_fails_safe(h: Harness) -> None:
    cog = h.new_cog()
    tick = _tick_at()
    caution = _hy_state(TIER_CAUTION, hy_oas=430.0, hy_oas_1m=65.0)
    mock_get = AsyncMock(return_value=caution)
    with patch(f"{M}.get_hy_oas_state", mock_get):
        first = await cog._hy_oas_state(tick)
        second = await cog._hy_oas_state(tick)
    assert first == caution
    assert second == caution
    assert mock_get.await_count == 1

    tick2 = _tick_at()
    with patch(f"{M}.get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db err"))):
        fallback = await cog._hy_oas_state(tick2)
    assert fallback == HY_OAS_UNAVAILABLE_STATE


# ── 2. 四層級體制路由、Payload 與參數組鎖定 ──────────────────────────────


@pytest.mark.parametrize(
    ("tier", "locked", "exp_ch1", "exp_ch4", "exp_unlock", "exp_suspected_c"),
    [
        (TIER_NORMAL, False, True, True, True, False),
        (TIER_CAUTION, False, True, True, False, False),
        (TIER_REDUCE, False, True, True, False, False),
        (TIER_NORMAL, True, True, True, False, False),
        (TIER_SYSTEMIC, False, False, False, False, True),
    ],
)
async def test_four_tiers_and_hysteresis_in_live_regime_and_payload(
    h: Harness,
    tier: HyOasTier,
    locked: bool,
    exp_ch1: bool,
    exp_ch4: bool,
    exp_unlock: bool,
    exp_suspected_c: bool,
) -> None:
    h.inputs = INPUTS_A_WIDE
    h.unlock_allowed = True
    cog = h.new_cog()
    state = _hy_state(
        tier,
        locked=locked,
        pending=TIER_REDUCE if tier == TIER_CAUTION else None,
        breach_days=1 if tier == TIER_CAUTION else 0,
        recovery_days=2 if locked else 0,
    )
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=state)):
        live = await cog._live_regime(_tick_at())
        await cog.run_tick(at(WED, 11, 0))

    assert live.regime == "A"
    assert live.allow_channel1 is exp_ch1
    assert live.allow_channel4 is exp_ch4
    assert live.unlock_aggressive_equity is exp_unlock
    assert live.suspected_regime_c is exp_suspected_c

    regimes = h.log_entries("REGIME")
    assert len(regimes) == 1
    payload = regimes[0]["payload"]
    assert payload["hy_oas_tier"] == tier
    assert payload["hy_oas_hysteresis_locked"] is locked
    assert payload["hy_oas_recovery_streak_days"] == (2 if locked else 0)


@pytest.mark.parametrize(
    ("tier", "locked", "expected_name"),
    [
        (TIER_NORMAL, False, "AGGRESSIVE"),
        (TIER_CAUTION, False, "CONSERVATIVE"),
        (TIER_REDUCE, False, "CONSERVATIVE"),
        (TIER_SYSTEMIC, False, "CONSERVATIVE"),
        (TIER_NORMAL, True, "CONSERVATIVE"),
    ],
)
async def test_entry_profile_locked_conservative_on_reduce_systemic_or_hysteresis(
    h: Harness,
    tier: HyOasTier,
    locked: bool,
    expected_name: str,
) -> None:
    h.inputs = INPUTS_A_WIDE
    cog = h.new_cog()
    selector_state = ProfileSelectorState(
        entry_profile="AGGRESSIVE",
        guard_profile="AGGRESSIVE",
        upgrade_streak=3,
        last_observed_trade_date=WED,
        reason_code="ACTIVE",
        last_regime="A",
    )
    hy = _hy_state(tier, locked=locked)
    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch(
            f"{M}.regime_profile_service.load_effective_inputs",
            AsyncMock(return_value=(PROFILE_MODE_AUTO, selector_state, True)),
        ),
    ):
        prof = await cog._entry_profile(_tick_at(), 1)
    assert prof.name == expected_name


# ── 3. 體制 A 維持期間之 HY OAS 核心基地撤回（CORE_TO_BOXX）與去重 ────────


@pytest.mark.parametrize(
    ("tier", "locked"),
    [(TIER_REDUCE, False), (TIER_SYSTEMIC, False), (TIER_NORMAL, True)],
)
async def test_regime_a_escalation_triggers_core_to_boxx_even_when_regime_unchanged(
    h: Harness, tier: HyOasTier, locked: bool
) -> None:
    """即使大盤維持體制 A 且 previous_logged == current，HY OAS 升檔仍須觸發 CORE_TO_BOXX 並去重。"""
    h.inputs = INPUTS_A  # 緩衝 +1%：unlock_aggressive_equity 原即 False
    cog = h.new_cog()

    # 第一輪：常態體制 A，先寫入 REGIME 列
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=_hy_state(TIER_NORMAL))):
        await cog.run_tick(at(WED, 11, 0))
    assert len(h.log_entries("REGIME")) == 1
    assert h.log_entries("CORE_ROTATION") == []

    # 第二輪：體制不變（仍是 A，previous_logged == current），HY OAS 升至 REDUCE/SYSTEMIC/遲滯鎖定
    snap = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=200.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        cash=5_000.0,
        core_index_equity=45_000.0,
    )
    escalated = _hy_state(tier, locked=locked, hy_oas=470.0, hy_oas_1m=80.0)
    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=escalated)),
        patch(f"{M}.load_account_snapshot", AsyncMock(return_value=snap)),
    ):
        await cog.run_tick(at(WED, 11, 5))
        # 第三輪同條件：不得重複推播
        await cog.run_tick(at(WED, 11, 10))

    rotations = h.log_entries("CORE_ROTATION")
    assert len(rotations) == 1
    payload = rotations[0]["payload"]
    assert payload["direction"] == "CORE_TO_BOXX"
    assert payload["amount"] == 45_000.0
    assert payload["hy_oas_triggered"] is True
    assert h.mocks["notify"].await_count == 1
    assert h.mocks["notify"].await_args.kwargs["dedup_key"] == (
        f"push_live_core_rotation_hy_1_{WED.isoformat()}"
    )


async def test_core_to_boxx_skipped_when_user_has_no_core_index(h: Harness) -> None:
    h.inputs = INPUTS_A
    cog = h.new_cog()
    snap = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=800.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        cash=20_000.0,
        core_index_equity=0.0,
    )
    with (
        patch(
            f"{M}.get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_REDUCE, hy_oas=460.0)),
        ),
        patch(f"{M}.load_account_snapshot", AsyncMock(return_value=snap)),
    ):
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("CORE_ROTATION") == []


# ── 4. +2x ETF（QLD／SSO）退出警報與去重 ─────────────────────────────────


@pytest.mark.parametrize("tier", [TIER_CAUTION, TIER_REDUCE, TIER_SYSTEMIC])
async def test_caution_plus_emits_plus2x_exit_alert_when_holding_qld_or_sso(
    h: Harness, tier: HyOasTier
) -> None:
    h.inputs = INPUTS_A
    cog = h.new_cog()

    # 先以常態跑過一輪寫入 REGIME 列（此時持有 QLD 不應觸發）
    h.holdings[1] = [{"symbol": "QLD", "quantity": 50.0, "avg_cost": 80.0}]
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=_hy_state(TIER_NORMAL))):
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("EXIT") == []

    # HY OAS 升檔至 CAUTION+，大盤仍維持體制 A（previous_logged == current）
    hy = _hy_state(tier, hy_oas=435.0, hy_oas_1m=70.0)
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)):
        await cog.run_tick(at(WED, 11, 5))
        # 再跑一次與重啟新實例皆須去重
        await cog.run_tick(at(WED, 11, 10))
        await h.new_cog().run_tick(at(WED, 11, 15))

    exits = [
        r
        for r in h.log_entries("EXIT")
        if r.get("channel") == mod.CHANNEL_PLUS2X_HY_OAS
    ]
    assert len(exits) == 1
    assert exits[0]["symbol"] == "QLD"
    assert "退出 +2x ETF（QLD／SSO）" in exits[0]["payload"]["title"]
    assert h.mocks["notify"].await_count == 1
    assert h.mocks["notify"].await_args.kwargs["dedup_key"] == (
        f"push_live_plus2x_exit_1_QLD_{WED.isoformat()}"
    )


async def test_caution_no_plus2x_alert_without_qld_or_sso(h: Harness) -> None:
    h.inputs = INPUTS_A
    h.holdings[1] = [{"symbol": "SPY", "quantity": 100.0, "avg_cost": 500.0}]
    cog = h.new_cog()
    with patch(
        f"{M}.get_hy_oas_state",
        AsyncMock(return_value=_hy_state(TIER_CAUTION, hy_oas=430.0)),
    ):
        await cog.run_tick(at(WED, 11, 0))
    assert h.log_entries("EXIT") == []


# ── 5. _boxx_sweep_user 在 CAUTION 下嚴守核心 50%–60% NAV 上限 ───────────


async def test_boxx_sweep_caution_caps_core_at_60pct_nav_and_sweeps_excess_to_boxx(
    h: Harness,
) -> None:
    h.inputs = INPUTS_A
    h.cash[1] = 30_000.0  # 扣除保留金 13,000 後超額現金 17,000
    h.prices["BOXX"] = 100.0
    cog = h.new_cog()
    tick = _tick_at(10, 5)
    tick.inputs = INPUTS_A
    tick.regime_decision = route_regime(
        INPUTS_A.spy_spot,
        INPUTS_A.gamma_flip,
        INPUTS_A.vix,
        INPUTS_A.vts_ratio,
        False,
        hy_oas_tier=TIER_CAUTION,
    )

    # 情形 1：NAV 100,000、現有核心 SPY/QQQ 50,000 → 距 60% 上限僅剩 10,000 空間
    snap_partial = AccountSnapshot(
        nav=100_000.0,
        boxx_shares=200.0,
        boxx_price=100.0,
        held_qty={},
        red_line=13_000.0,
        unknown_reasons=(),
        cash=30_000.0,
        core_index_equity=50_000.0,
    )
    with (
        patch(
            f"{M}.get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_CAUTION, hy_oas=430.0)),
        ),
        patch(f"{M}.load_account_snapshot", AsyncMock(return_value=snap_partial)),
    ):
        await cog._boxx_sweep_user(tick, 1, 100.0, None)

    rows = h.log_entries("BOXX_SWEEP")
    assert len(rows) == 1
    assert rows[0]["payload"]["parking_plan"]["parkable_amount"] == 10_000.0

    # 情形 2：現有核心已達 60,000 (60% NAV) → 不可再泊 SPY/QQQ，改歸集 BOXX
    h.db_rows.clear()
    tick2 = _tick_at(10, 5)
    tick2.inputs = INPUTS_A
    tick2.regime_decision = tick.regime_decision
    snap_full = replace(snap_partial, core_index_equity=60_000.0)
    with (
        patch(
            f"{M}.get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_CAUTION, hy_oas=430.0)),
        ),
        patch(f"{M}.load_account_snapshot", AsyncMock(return_value=snap_full)),
    ):
        await cog._boxx_sweep_user(tick2, 1, 100.0, None)

    rows2 = h.log_entries("BOXX_SWEEP")
    assert len(rows2) == 1
    assert rows2[0]["symbol"] == "BOXX"
    assert "BOXX 歸集" in rows2[0]["payload"]["title"]


async def test_boxx_sweep_reduce_sweeps_to_boxx_not_core_index(h: Harness) -> None:
    h.inputs = INPUTS_A
    h.cash[1] = 30_000.0
    cog = h.new_cog()
    tick = _tick_at(10, 5)
    tick.inputs = INPUTS_A
    tick.regime_decision = route_regime(
        INPUTS_A.spy_spot,
        INPUTS_A.gamma_flip,
        INPUTS_A.vix,
        INPUTS_A.vts_ratio,
        False,
        hy_oas_tier=TIER_REDUCE,
    )
    with patch(
        f"{M}.get_hy_oas_state",
        AsyncMock(return_value=_hy_state(TIER_REDUCE, hy_oas=460.0)),
    ):
        await cog._boxx_sweep_user(tick, 1, 100.0, None)

    rows = h.log_entries("BOXX_SWEEP")
    assert len(rows) == 1
    assert rows[0]["symbol"] == "BOXX"
    assert "BOXX 歸集" in rows[0]["payload"]["title"]


# ── 6. 通道 4 盤中保本保護與盤後 T+3 收斂／移動止盈 ─────────────────────


@pytest.mark.parametrize("tier", [TIER_CAUTION, TIER_REDUCE, TIER_SYSTEMIC])
async def test_ch4_intraday_protects_winners_under_throttle_but_regime_c_still_liquidates(
    h: Harness, tier: HyOasTier
) -> None:
    cog = h.new_cog()
    pos = _ch4_position("NVDA", avg_cost=100.0)
    meta = push_state.Ch4Meta(
        symbol="NVDA",
        stop_price=100.2,
        breakeven_locked=True,
    )
    hy = _hy_state(tier, hy_oas=460.0)
    regime_a = route_regime(505.0, 500.0, 18.0, 0.9, False, hy_oas_tier=tier)
    regime_c = route_regime(
        INPUTS_C.spy_spot,
        INPUTS_C.gamma_flip,
        INPUTS_C.vix,
        INPUTS_C.vts_ratio,
        False,
        hy_oas_tier=tier,
    )

    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch(
            f"{M}.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch.object(push_state, "get_ch4_meta", return_value=meta),
    ):
        await cog._ch4_position_intraday(_tick_at(12, 0), 1, regime_a, pos)
        assert h.log_entries("EXIT") == []

        await cog._ch4_position_intraday(_tick_at(12, 5), 1, regime_c, pos)

    exits = h.log_entries("EXIT")
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "LIQUIDATE_CH4"


async def test_ch4_intraday_mdd_guard_still_liquidates_under_caution(
    h: Harness,
) -> None:
    cog = h.new_cog()
    pos = _ch4_position("NVDA", avg_cost=100.0)
    meta = push_state.Ch4Meta(symbol="NVDA", stop_price=100.2, breakeven_locked=True)
    hy = _hy_state(TIER_CAUTION, hy_oas=430.0)
    regime_a = route_regime(505.0, 500.0, 18.0, 0.9, False, hy_oas_tier=TIER_CAUTION)

    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch(
            f"{M}.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(
                return_value=SimpleNamespace(state="YELLOW_COOLDOWN", last_dd=-0.07)
            ),
        ),
        patch(
            f"{M}.regime_profile_service.get_guard_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch.object(push_state, "get_ch4_meta", return_value=meta),
    ):
        await cog._ch4_position_intraday(_tick_at(12, 0), 1, regime_a, pos)

    exits = h.log_entries("EXIT")
    assert len(exits) == 1
    assert exits[0]["payload"]["action"] == "LIQUIDATE_CH4"


async def test_ch4_verify_converges_unprotected_to_t3_and_keeps_winner_trailing(
    h: Harness,
) -> None:
    """CAUTION 下即使為擴張參數組（原 T+4），未保本仍須於 T+3 出場；已保本則續走移動止盈。"""
    h.holding_days = 3
    h.prices["NVDA"] = 105.0
    h.prices["AAPL"] = 112.0
    cog = h.new_cog()
    next_day = date(2026, 12, 3)

    unprotected_pos = _ch4_position("NVDA", avg_cost=100.0, breakout_wall=120.0)
    unprotected_meta = push_state.Ch4Meta(
        symbol="NVDA", stop_price=96.0, breakeven_locked=False
    )

    protected_pos = _ch4_position("AAPL", avg_cost=100.0, breakout_wall=120.0)
    protected_meta = push_state.Ch4Meta(
        symbol="AAPL", stop_price=100.2, breakeven_locked=True
    )

    daily_df = pd.DataFrame(
        {"Close": [101.0 + i * 0.5 for i in range(10)]},
        index=pd.date_range("2026-11-18", periods=10, freq="B"),
    )

    def _get_meta(uid: int, mode: str, sym: str) -> push_state.Ch4Meta:
        return unprotected_meta if sym == "NVDA" else protected_meta

    hy = _hy_state(TIER_CAUTION, hy_oas=430.0)
    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch.object(
            cog, "_entry_profile", AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)
        ),
        patch.object(push_state, "get_ch4_meta", side_effect=_get_meta),
        patch(
            f"{M}.market_data_service.get_history_df",
            AsyncMock(return_value=daily_df),
        ),
        patch(f"{M}.vwap_utils.fetch_session_vwap", AsyncMock(return_value=110.0)),
    ):
        await cog._ch4_verify_position(_tick_at(16, 20), 1, next_day, unprotected_pos)
        await cog._ch4_verify_position(_tick_at(16, 20), 1, next_day, protected_pos)

    exits = h.log_entries("EXIT")
    assert len(exits) == 1
    assert exits[0]["symbol"] == "NVDA"
    assert exits[0]["payload"]["action"] == "CH4_TIME_STOP"
    assert "T+3" in exits[0]["payload"]["title"]

    trailing = h.log_entries("CH4_TRAILING_STOP")
    assert len(trailing) == 1
    assert trailing[0]["symbol"] == "AAPL"
    assert "T+3" in " ".join(trailing[0]["payload"]["lines"])


# ── 7. SYSTEMIC 全面封鎖通道 1／2／3／4 新倉 ───────────────────────────


async def test_systemic_blocks_ch1_ch3_ch4_and_ch2_entries(c: Ch1Harness) -> None:
    """SYSTEMIC 下 phase_ch1 不開任何通道 1／2／3／4（含路徑 C）新倉。"""
    c.base.inputs = INPUTS_A_WIDE
    c.snapshot_fields = {
        "spot": 500.0,
        "atr_15m": 1.0,
        "call_wall": 540.0,
        "stock_gamma_flip": 480.0,
        "max_pain": 500.0,
        "structure_invalidation": 485.0,
        "session_vwap": 495.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=0.8, m15=0.5),
    }
    hy_sys = _hy_state(TIER_SYSTEMIC, hy_oas=560.0, hy_oas_1m=130.0)
    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy_sys)),
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel2", side_effect=real_evaluate_channel2),
        patch(f"{N}.evaluate_channel3", side_effect=real_evaluate_channel3),
        patch(f"{N}.evaluate_channel4", side_effect=real_evaluate_channel4),
        patch(
            f"{N}.evaluate_channel4_path_c", side_effect=real_evaluate_channel4_path_c
        ),
    ):
        await run(c, WED, 11, 45)
        await run(c, WED, 15, 25)  # 尾盤 CH2 時窗

    assert c.base.mocks["notify"].await_count == 0
    assert c.base.log_entries(ch1.EVENT_CH1) == []
    assert c.base.log_entries(ch1.EVENT_CH2) == []
    assert c.base.log_entries(ch1.EVENT_CH3) == []
    assert c.base.log_entries(ch1.EVENT_CH4) == []


async def test_systemic_blocks_direct_ch4_path_c_and_ch4_ab_calls(
    c: Ch1Harness,
) -> None:
    """即使直接以未收緊的 regime 呼叫 _ch4_entry_eval，HY OAS SYSTEMIC 仍須在評估器層封鎖。"""
    hy_sys = _hy_state(TIER_SYSTEMIC, hy_oas=560.0, hy_oas_1m=130.0)
    c.snapshot_fields = {
        "spot": 500.0,
        "atr_15m": 1.0,
        "call_wall": 540.0,
        "stock_gamma_flip": 480.0,
        "max_pain": 500.0,
        "structure_invalidation": 485.0,
        "session_vwap": 495.0,
        "momentum": MomentumSnapshot(w=-1.0, d3=-1.0, d=1.0, m65=0.8, m15=0.5),
    }
    c.non_boxx_equity = 0.0
    unthrottled_a = route_regime(510.0, 500.0, 18.0, 0.9, False)
    cog = c.base.new_cog()
    tick = _tick_at(11, 45)
    snap = await c._load("NVDA", tick.now_et)
    pin = ch1._classify_pin(snap, tick, 500.0)

    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy_sys)),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(f"{N}.evaluate_channel4", side_effect=real_evaluate_channel4),
        patch(
            f"{N}.evaluate_channel4_path_c", side_effect=real_evaluate_channel4_path_c
        ),
    ):
        await cog._ch1._ch4_entry_eval(
            tick,
            1,
            "NVDA",
            snap,
            pin,
            None,
            unthrottled_a,
            500.0,
            [],
            REGIME_PROFILE_CONSERVATIVE,
        )

    assert c.base.mocks["notify"].await_count == 0
    assert c.base.log_entries(ch1.EVENT_CH4) == []


# ── 8. P1 合規行顯示 HY OAS 節流狀態（Ch1／Ch2／Ch3／Ch4／CC Sell） ─────


def _assert_hy_oas_in_compliance_item(card_dict: dict[str, Any]) -> None:
    item5 = str(card_dict["items"][4])
    assert "HY OAS 🟡 警戒降速" in item5
    assert "435 bps" in item5


async def test_p1_cards_render_hy_oas_status_in_ch1_ch2_ch3_ch4(
    c: Ch1Harness,
) -> None:
    hy = _hy_state(
        TIER_CAUTION,
        pending=TIER_REDUCE,
        breach_days=1,
        hy_oas=435.0,
        hy_oas_1m=65.0,
    )
    c.snapshot_fields = {
        "spot": 200.0,
        "atr_15m": 1.0,
        "call_wall": 230.0,
        "stock_gamma_flip": 180.0,
        "max_pain": 200.0,
        "structure_invalidation": 194.0,
        "session_vwap": 198.0,
        "momentum": MomentumSnapshot(w=1.0, d3=1.0, d=1.0, m65=0.8, m15=0.5),
    }
    c.non_boxx_equity = 0.0
    c.result = evaluation("ENTRY", symbol="NVDA", entry_price=200.0, stop_price=194.0)

    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(f"{N}._held_ch1_slots", return_value=0),
        patch(
            f"{N}.evaluate_channel4",
            side_effect=real_evaluate_channel4,
        ),
    ):
        # Ch1 P1
        c.base.inputs = INPUTS_A
        await run(c, WED, 11, 45)
        ch1_rows = c.ch1_rows()
        assert len(ch1_rows) == 1
        _assert_hy_oas_in_compliance_item(ch1_rows[0]["payload"]["card"])

        # Ch4 P1（讓 CH1 否決後走 CH4）
        c.base.db_rows.clear()
        c.result = evaluation("VETOED")
        c.snapshot_fields["momentum"] = MomentumSnapshot(
            w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.5
        )
        await run(c, WED, 11, 50)
        ch4_rows = c.base.log_entries(ch1.EVENT_CH4)
        assert len(ch4_rows) == 1
        _assert_hy_oas_in_compliance_item(ch4_rows[0]["payload"]["card"])

        # Ch2 & Ch3 P1
        cog = c.base.new_cog()
        tick = _tick_at(15, 25)
        snap = await c._load("AMD", tick.now_et)
        pin = ch1._classify_pin(snap, tick, 200.0)
        regime_b = route_regime(
            INPUTS_B.spy_spot,
            INPUTS_B.gamma_flip,
            INPUTS_B.vix,
            INPUTS_B.vts_ratio,
            False,
            hy_oas_tier=TIER_CAUTION,
        )
        acct = await c._account(cog.bot, 1, symbols=["AMD"], need_nav=True)
        reg_b_state = ch1._RegimeBPortfolioState((), (), None, None, ())

        ch2_eval = EntryEvaluation(
            channel="STAGE0",
            symbol="AMD",
            status="ENTRY",
            priority="P1",
            stage=0,
            target_shares=12,
            target_capital_pct=2.4,
            entry_price=200.0,
            stop_price=192.0,
            risk_per_share=8.0,
            reward_per_share=16.0,
            rr=2.0,
            max_loss_pct_nav=0.1,
            max_pain_premium_pct=0.0,
            breakout_wall=None,
            new_call_wall=230.0,
            reasons=(),
            notes=("CH2 測試",),
        )
        diag = ch1._diagnostics(snap, pin, earnings=None, evaluation=ch2_eval)
        with patch(f"{N}.evaluate_channel2", return_value=ch2_eval):
            await cog._ch1._ch2_user(
                tick,
                1,
                "AMD",
                snap,
                pin,
                None,
                regime_b,
                200.0,
                touched_support=True,
                support_label="VWAP",
            )
        ch2_rows = c.base.log_entries(ch1.EVENT_CH2)
        assert len(ch2_rows) == 1
        _assert_hy_oas_in_compliance_item(ch2_rows[0]["payload"]["card"])

        ch3_eval = replace(
            ch2_eval,
            channel="RS_LEADER",
            stage=None,
            target_shares=20,
            target_capital_pct=4.0,
            notes=("CH3 測試",),
        )
        await cog._ch1._ch3_entry(
            tick,
            1,
            ch3_eval,
            snap,
            reg_b_state,
            acct,
            diag,
            REGIME_PROFILE_CONSERVATIVE,
        )
        ch3_rows = c.base.log_entries(ch1.EVENT_CH3)
        assert len(ch3_rows) == 1
        _assert_hy_oas_in_compliance_item(ch3_rows[0]["payload"]["card"])


async def test_cc_sell_p1_card_renders_hy_oas_status(cc: CcEnv) -> None:
    hy = _hy_state(TIER_CAUTION, hy_oas=435.0, hy_oas_1m=65.0)
    cog = cc.base.new_cog()
    with patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)):
        await run_at(cc, cog)

    rows = cc.base.log_entries("CC_SELL")
    assert len(rows) == 1
    _assert_hy_oas_in_compliance_item(rows[0]["payload"])


def test_throttled_ch4_card_profile_caps_limits_only_when_throttled() -> None:
    normal = _hy_state(TIER_NORMAL)
    assert (
        ch1.throttled_ch4_card_profile(REGIME_PROFILE_AGGRESSIVE, normal)
        is REGIME_PROFILE_AGGRESSIVE
    )
    assert (
        ch1.throttled_ch4_card_profile(REGIME_PROFILE_CONSERVATIVE, normal)
        is REGIME_PROFILE_CONSERVATIVE
    )

    for hy in (
        _hy_state(TIER_CAUTION, hy_oas=430.0, hy_oas_1m=65.0),
        _hy_state(TIER_REDUCE, hy_oas=465.0, hy_oas_1m=80.0),
        _hy_state(TIER_NORMAL, locked=True, recovery_days=2),
    ):
        throttled = ch1.throttled_ch4_card_profile(REGIME_PROFILE_AGGRESSIVE, hy)
        assert throttled is not REGIME_PROFILE_AGGRESSIVE
        assert throttled.ch4_max_nominal_pct == pytest.approx(6.0)
        assert throttled.ch4_max_loss_pct_nav == pytest.approx(0.30)
        assert throttled.ch4_max_hold_trading_days == 3

        stricter = replace(
            REGIME_PROFILE_CONSERVATIVE,
            ch4_max_nominal_pct=4.0,
            ch4_max_loss_pct_nav=0.20,
            ch4_max_hold_trading_days=2,
        )
        throttled_stricter = ch1.throttled_ch4_card_profile(stricter, hy)
        assert throttled_stricter.ch4_max_nominal_pct == pytest.approx(4.0)
        assert throttled_stricter.ch4_max_loss_pct_nav == pytest.approx(0.20)
        assert throttled_stricter.ch4_max_hold_trading_days == 2


@pytest.mark.parametrize(
    ("tier", "expected_channel_label", "expected_loss_cap", "expect_same_obj"),
    [
        (TIER_NORMAL, "通道 4（<= 10.0%／T+4）", "上限 <= 0.60% NAV", True),
        (TIER_CAUTION, "通道 4（<= 6.0%／T+3）", "上限 <= 0.30% NAV", False),
        (TIER_REDUCE, "通道 4（<= 6.0%／T+3）", "上限 <= 0.30% NAV", False),
    ],
)
async def test_ch4_p1_card_shows_throttled_limits_for_aggressive_profile(
    c: Ch1Harness,
    tier: HyOasTier,
    expected_channel_label: str,
    expected_loss_cap: str,
    expect_same_obj: bool,
) -> None:
    hy = _hy_state(tier, hy_oas=435.0 if tier != TIER_NORMAL else 350.0)
    c.snapshot_fields = {
        "spot": 200.0,
        "atr_15m": 1.0,
        "call_wall": 230.0,
        "stock_gamma_flip": 180.0,
        "max_pain": 200.0,
        "structure_invalidation": 194.0,
        "session_vwap": 198.0,
        "momentum": MomentumSnapshot(w=-1.0, d3=-0.5, d=1.0, m65=0.8, m15=0.5),
    }
    c.non_boxx_equity = 0.0
    regime_a = route_regime(
        INPUTS_A_WIDE.spy_spot,
        INPUTS_A_WIDE.gamma_flip,
        INPUTS_A_WIDE.vix,
        INPUTS_A_WIDE.vts_ratio,
        True,
        hy_oas_tier=tier,
    )
    cog = c.base.new_cog()
    tick = _tick_at(11, 50)
    snap = await c._load("NVDA", tick.now_et)
    pin = ch1._classify_pin(snap, tick, 200.0)

    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=hy)),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=-0.01)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch(f"{N}.evaluate_channel4", side_effect=real_evaluate_channel4),
        patch(f"{N}.build_p1_card", side_effect=ch1.build_p1_card) as spy_build,
    ):
        await cog._ch1._ch4_entry_eval(
            tick,
            1,
            "NVDA",
            snap,
            pin,
            None,
            regime_a,
            200.0,
            [],
            REGIME_PROFILE_AGGRESSIVE,
        )

    rows = c.base.log_entries(ch1.EVENT_CH4)
    assert len(rows) == 1
    card = rows[0]["payload"]["card"]
    assert expected_channel_label in card["items"][0]
    assert expected_loss_cap in card["items"][3]
    passed_profile = spy_build.call_args.kwargs["profile"]
    if expect_same_obj:
        assert passed_profile is REGIME_PROFILE_AGGRESSIVE
    else:
        assert passed_profile is not REGIME_PROFILE_AGGRESSIVE


@pytest.mark.parametrize("tier", [TIER_REDUCE, TIER_SYSTEMIC])
async def test_same_tick_core_rotation_dispatched_once(
    h: Harness, tier: HyOasTier
) -> None:
    cog = h.new_cog()
    h.inputs = INPUTS_A_WIDE
    normal = AsyncMock(return_value=_hy_state(TIER_NORMAL))
    with patch(f"{M}.get_hy_oas_state", normal):
        await cog.run_tick(at(WED, 11, 0))

    h.inputs = INPUTS_B
    rotation = AsyncMock()
    with (
        patch(f"{M}.get_hy_oas_state", AsyncMock(return_value=_hy_state(tier))),
        patch.object(cog, "_dispatch_core_rotation_all", rotation),
    ):
        await cog.run_tick(at(WED, 11, 5))
        assert rotation.await_count == 1
        # 體制未再切換時，HY OAS 覆蓋層仍照常評估
        await cog.run_tick(at(WED, 11, 10))
        assert rotation.await_count == 2


async def test_tail_node_retries_when_hy_unavailable(h: Harness) -> None:
    """僅因 HY OAS 讀取失敗而保留時節點不得標記完成；恢復後同一視窗內重新評估。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = 102.0
    cog = h.new_cog()
    events, view, account = _keep_patches(
        -0.025, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    hy = AsyncMock(side_effect=RuntimeError("db locked"))

    async def _tick() -> _Tick:
        tick = _Tick(
            now_et=at(FRI, 15, 25),
            trade_date=FRI,
            session=SessionContext(True, time(9, 30), time(16, 0)),
        )
        await cog._ch4_tail_macro_node(tick)
        return tick

    with (
        patch.object(mod, "get_hy_oas_state", hy),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
        patch.object(cog, "_ch4_stop_protected", AsyncMock(return_value=True)),
        patch.object(
            cog,
            "_entry_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        events,
        view,
        account,
    ):
        tick = await _tick()
        assert _macro_flatten_rows(h) == []
        assert not cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)

        hy.side_effect = None
        hy.return_value = INITIAL_HY_OAS_STATE
        tick = await _tick()
        assert len(_macro_flatten_rows(h)) == 1
        assert cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    ("failure", "mdd", "price"),
    [
        ("guard_none", -0.025, 102.0),
        # 僅靠低風險例外（需 NAV）保留
        ("nav_none", -0.025, 101.0),
        # 僅靠浮盈例外（需停損單）保留
        ("stop_unprotected", -0.04, 102.0),
    ],
)
async def test_tail_keep_not_flipped_to_flatten_while_hy_unavailable(
    h: Harness, failure: str, mdd: float, price: float, restart: bool
) -> None:
    """今日已保留的部位，HY OAS 仍不可讀時，其他讀取失敗（含重啟後）不得改出清倉卡。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = price
    events, view, account = _keep_patches(
        mdd, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    hy = AsyncMock(side_effect=RuntimeError("db locked"))
    guard = AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)
    protected = AsyncMock(return_value=True)
    store: dict[str, Any] = {}

    async def _save(key: str, value: Any) -> bool:
        store[key] = value
        return True

    async def _tick(cog: Any) -> _Tick:
        tick = _Tick(
            now_et=at(FRI, 15, 25),
            trade_date=FRI,
            session=SessionContext(True, time(9, 30), time(16, 0)),
        )
        with patch.object(cog, "_ch4_stop_protected", protected), patch.object(
            cog,
            "_entry_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ):
            await cog._ch4_tail_macro_node(tick)
        return tick

    with (
        # 重啟情境模擬日誌寫入失敗：保留判定只能靠持久化 kv
        patch.object(
            mod.push_state,
            "log_dry_run",
            new=AsyncMock(return_value=False) if restart else h._log,
        ),
        patch.object(mod, "save_kv_cache", side_effect=_save),
        patch.object(mod, "get_kv_cache_or_raise", side_effect=store.get),
        patch.object(mod, "get_hy_oas_state", hy),
        patch("services.regime_profile_service.get_guard_profile", new=guard),
        events,
        view,
        account,
    ):
        cog = h.new_cog()
        await _tick(cog)
        h.mocks["notify"].assert_not_awaited()

        if restart:
            cog = h.new_cog()
        if failure == "guard_none":
            guard.return_value = None
        elif failure == "stop_unprotected":
            protected.return_value = False
        nav = None if failure == "nav_none" else 100_000.0
        with patch.object(
            mod,
            "load_account_snapshot",
            new=AsyncMock(return_value=SimpleNamespace(nav=nav)),
        ):
            tick = await _tick(cog)
        h.mocks["notify"].assert_not_awaited()
        assert _macro_flatten_rows(h) == []
        assert not cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)

        hy.side_effect = None
        hy.return_value = INITIAL_HY_OAS_STATE
        tick = await _tick(cog)
        h.mocks["notify"].assert_awaited_once()
        assert cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)


async def _run_tail_tick(cog: Any, *, protected: bool = True) -> _Tick:
    tick = _Tick(
        now_et=at(FRI, 15, 25),
        trade_date=FRI,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )
    with patch.object(
        cog, "_ch4_stop_protected", AsyncMock(return_value=protected)
    ), patch.object(
        cog,
        "_entry_profile",
        AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
    ):
        await cog._ch4_tail_macro_node(tick)
    return tick


async def test_tail_suppressed_flatten_logs_warning(h: Harness) -> None:
    """因今日已保留而扣住平倉卡時須留下一筆 warning，不得靜默略過。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = 102.0
    events, view, account = _keep_patches(
        -0.025, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    cog = h.new_cog()

    with (
        patch.object(
            mod, "get_kv_cache_or_raise", return_value=FRI.strftime("%Y-%m-%d")
        ),
        patch.object(
            mod, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db locked"))
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch.object(mod.logger, "warning") as warning,
        events,
        view,
        account,
    ):
        tick = await _run_tail_tick(cog)

    named = [call for call in warning.call_args_list if "NVDA" in str(call)]
    assert len(named) == 1
    h.mocks["notify"].assert_not_awaited()
    assert not cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)


async def test_tail_kept_read_error_on_first_tick(h: Harness) -> None:
    """重啟後首輪即讀不到保留紀錄時視為已保留，不得出清倉卡。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = 102.0
    events, view, account = _keep_patches(
        -0.025, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    cog = h.new_cog()
    read = patch.object(
        mod, "get_kv_cache_or_raise", side_effect=RuntimeError("db locked")
    )

    with (
        read as kv_read,
        patch.object(
            mod, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db locked"))
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        events,
        view,
        account,
    ):
        tick = await _run_tail_tick(cog)

    kv_read.assert_called_once()
    h.mocks["notify"].assert_not_awaited()
    assert _macro_flatten_rows(h) == []
    assert not cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)


async def test_tail_kept_old_date_is_ignored(h: Harness) -> None:
    """前一交易日的保留紀錄不得扣住今日的平倉卡。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = 102.0
    events, view, account = _keep_patches(
        -0.025, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    cog = h.new_cog()

    with (
        patch.object(
            mod, "get_kv_cache_or_raise", return_value=WED.strftime("%Y-%m-%d")
        ),
        patch.object(
            mod, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db locked"))
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            new=AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        events,
        view,
        account,
    ):
        await _run_tail_tick(cog)
        await _run_tail_tick(cog)

    h.mocks["notify"].assert_awaited_once()
    assert len(_macro_flatten_rows(h)) == 1


async def test_tail_kept_write_failure_retried(h: Harness) -> None:
    """保留紀錄寫入失敗時靠記憶體擋住改判，且下一輪保留判定會再補寫。"""
    await _seed_keep_position(h)
    h.prices["NVDA"] = 102.0
    events, view, account = _keep_patches(
        -0.025, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    guard = AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)
    save = AsyncMock(side_effect=[False, RuntimeError("db locked"), True])
    cog = h.new_cog()

    with (
        # 模擬日誌寫入失敗，避免日誌列取代記憶體標記
        patch.object(mod.push_state, "log_dry_run", new=AsyncMock(return_value=False)),
        patch.object(mod, "save_kv_cache", save),
        patch.object(mod, "get_kv_cache_or_raise", return_value=None),
        patch.object(
            mod, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db locked"))
        ),
        patch("services.regime_profile_service.get_guard_profile", new=guard),
        events,
        view,
        account,
    ):
        await _run_tail_tick(cog)
        assert save.await_count == 1

        guard.return_value = REGIME_PROFILE_CONSERVATIVE
        tick = await _run_tail_tick(cog)
        h.mocks["notify"].assert_not_awaited()
        assert not cog._node_done(mod.NODE_CH4_TAIL_MACRO, tick)
        assert save.await_count == 1

        guard.return_value = REGIME_PROFILE_AGGRESSIVE
        await _run_tail_tick(cog)
        assert save.await_count == 2
        await _run_tail_tick(cog)
        assert save.await_count == 3
        # 寫入成功後不再重寫
        await _run_tail_tick(cog)
        assert save.await_count == 3

    h.mocks["notify"].assert_not_awaited()


async def test_parking_card_relabels_unavailable_hy(h: Harness) -> None:
    """泊車卡在 HY OAS 不可用時顯示資料不可用，不得呈現黃燈燈號。"""
    h.inputs = INPUTS_A
    h.prices["BOXX"] = 100.0
    h.cash = {1: 20_000.0}
    with patch.object(
        mod, "get_hy_oas_state", AsyncMock(side_effect=RuntimeError("db"))
    ), patch(
        f"{mod.__name__}.load_account_snapshot",
        new=AsyncMock(
            return_value=SimpleNamespace(nav=100_000.0, core_index_equity=0.0)
        ),
    ):
        await h.new_cog().run_tick(at(WED, 10, 0, 1))

    rows = h.log_entries(mod.EVENT_BOXX)
    text = str(rows[0]["payload"]) + str(rows[0].get("reasons"))
    assert "HY OAS 資料不可用（保守處理）" in text
    assert tier_badge(TIER_CAUTION) not in text


# ════════════════════════════════════════════════════════════════════
# 重啟後：有日誌列但未送達的 HY OAS 卡須補送
# ════════════════════════════════════════════════════════════════════
async def _overlay_tick(cog: Any) -> _Tick:
    return _Tick(
        now_et=at(FRI, 11, 0),
        trade_date=FRI,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


async def _emit_hy_card(h: Harness, cog: Any, card: str) -> Any:
    tick = await _overlay_tick(cog)
    tier = TIER_CAUTION if card == "plus2x" else TIER_REDUCE
    state = _hy_state(tier, hy_oas=430.0 if card == "plus2x" else 520.0)
    decision = route_regime(505.0, 500.0, 18.0, 0.9, False, hy_oas_tier=tier)
    with patch.object(mod, "get_hy_oas_state", AsyncMock(return_value=state)):
        if card == "plus2x":
            return await cog._dispatch_plus2x_exit_all(tick, decision, None, state)
        return await cog._dispatch_core_rotation_all(tick, "A", decision, None)


def _hy_card_setup(h: Harness, card: str) -> Any:
    h.holdings[1] = [stock_row("QLD" if card == "plus2x" else "SPY", 10.0)]
    snap = SimpleNamespace(
        boxx_shares=0.0,
        boxx_price=110.0,
        cash=5_000.0,
        core_index_equity=60_000.0,
        nav=100_000.0,
        unknown_reasons=(),
    )
    return patch.object(mod, "load_account_snapshot", new=AsyncMock(return_value=snap))


@pytest.mark.parametrize("card", ["plus2x", "core_withdraw"])
async def test_undelivered_hy_card_is_sent_once_after_restart(
    h: Harness, card: str
) -> None:
    with _hy_card_setup(h, card):
        h.mocks["notify"].return_value = False
        await _emit_hy_card(h, h.new_cog(), card)
        assert h.db_rows

        h.mocks["notify"].return_value = True
        h.mocks["notify"].reset_mock()
        await _emit_hy_card(h, h.new_cog(), card)
        await _emit_hy_card(h, h.new_cog(), card)
    h.mocks["notify"].assert_awaited_once()


@pytest.mark.parametrize("card", ["plus2x", "core_withdraw"])
async def test_unreadable_dedup_key_retries_hy_card(h: Harness, card: str) -> None:
    with _hy_card_setup(h, card):
        h.mocks["notify"].return_value = False
        await _emit_hy_card(h, h.new_cog(), card)

        h.mocks["notify"].return_value = True
        h.mocks["notify"].reset_mock()
        cog = h.new_cog()
        with patch.object(mod, "get_kv_cache_or_raise", side_effect=RuntimeError("db")):
            result = await _emit_hy_card(h, cog, card)
        h.mocks["notify"].assert_not_awaited()
        if card == "core_withdraw":
            assert result is False
        await _emit_hy_card(h, cog, card)
    h.mocks["notify"].assert_awaited_once()
