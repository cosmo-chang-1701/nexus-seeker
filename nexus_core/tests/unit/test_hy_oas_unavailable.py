"""HY OAS 狀態讀取失敗：新進場以黃燈從嚴，但不得產生任何賣出建議。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
import market_time
from cogs.embed_builders.market_embeds import (
    _format_hy_oas_risk_lines,
    build_market_macro_overview_embed,
)
from cogs.trading import push_engine_ch1 as ch1
from cogs.trading.push_engine_dry_run import CHANNEL_PLUS2X_HY_OAS, _Tick
from database import push_engine_state as push_state
from database.hy_oas_state import load_hy_oas_state, save_hy_oas_state
from database.mdd_guard_state import load_mdd_state
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis import x_guards as xg
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.margin_defense import (
    evaluate_margin_defense_impl,
)
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
    resolve_throttle_caps,
    tier_badge,
)
from market_analysis.mdd_guard import STATE_RED
from market_analysis.push_engine import card_payload
from market_analysis.push_engine.capital_guard import compute_core_parking_plan
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4 as real_evaluate_channel4,
)
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.exits_positions import evaluate_ch4_regime_or_mdd_exit
from market_analysis.push_engine.router import relabel_unavailable_hy, route_regime
from market_analysis.push_engine.silence_gate import SessionContext
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)
from services import (
    downside_risk_service,
    hy_oas_service,
    mdd_guard_service,
    regime_profile_service,
)
from tests.unit.test_hy_oas_push_engine_wiring import _ch4_position, _tick_at
from tests.unit.test_hy_oas_service_wiring import (
    _D0,
    _D1,
    _UID,
    _agg_selector,
    _bot,
    _clean_profile_tables,
    _hy_state,
    _seed_nav,
)
from tests.unit.test_push_engine_dry_run import (
    FRI,
    INPUTS_A,
    INPUTS_A_WIDE,
    Harness,
    M,
    _keep_patches,
    _macro_flatten_rows,
    _seed_keep_position,
    at,
    h,
)
from tests.unit.test_push_engine_dry_run_ch1 import N, Ch1Harness, c

__all__ = ["_clean_profile_tables", "c", "h"]

_WED = date(2026, 12, 2)
_LOAD = "services.hy_oas_service.load_hy_oas_state"


def _tick_at_day(day: date, hour: int, minute: int) -> _Tick:
    now = at(day, hour, minute)
    return _Tick(
        now_et=now,
        trade_date=day,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


@pytest.fixture
def _db_broken() -> Iterator[None]:
    with patch(_LOAD, side_effect=RuntimeError("db locked")):
        yield


async def test_strict_read_failure_returns_unavailable_but_missing_row_is_initial(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    assert await hy_oas_service.get_hy_oas_state_strict() == (
        INITIAL_HY_OAS_STATE,
        True,
    )
    with patch(_LOAD, side_effect=RuntimeError("db locked")):
        state, ok = await hy_oas_service.get_hy_oas_state_strict()
    assert ok is False
    assert state == HY_OAS_UNAVAILABLE_STATE
    assert state.data_available is False
    assert state.effective_tier == TIER_CAUTION
    assert state.hysteresis_locked is True


def test_unavailable_caps_restrict_entries_without_any_sell_flag() -> None:
    caps = resolve_throttle_caps(HY_OAS_UNAVAILABLE_STATE)
    assert caps.allow_unlock_aggressive_equity is False
    assert caps.allow_aggressive_mode is False
    assert caps.ch4_max_nominal_pct == pytest.approx(6.0)
    assert caps.flag_exit_plus2x is False
    assert caps.flag_withdraw_core_to_boxx is False
    assert format_hy_oas_action_flags(HY_OAS_UNAVAILABLE_STATE) == ()
    line = format_hy_oas_status_line(HY_OAS_UNAVAILABLE_STATE)
    assert "資料不可用" in line
    assert "警戒降速" not in line
    assert "bps" not in line


async def test_refresh_db_failure_never_writes(db_conn: Any) -> None:
    with (
        patch(_LOAD, side_effect=RuntimeError("db locked")),
        patch.object(hy_oas_service, "save_hy_oas_state", new=AsyncMock()) as save,
    ):
        state = await hy_oas_service.refresh_and_evaluate_hy_oas(credit_spreads={})
    assert state == HY_OAS_UNAVAILABLE_STATE
    save.assert_not_awaited()


async def test_refresh_exception_on_green_state_never_returns_green(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    with patch.object(
        hy_oas_service,
        "get_credit_spreads",
        new=AsyncMock(side_effect=RuntimeError("fred down")),
    ):
        state = await hy_oas_service.refresh_and_evaluate_hy_oas()
    assert state == HY_OAS_UNAVAILABLE_STATE
    assert load_hy_oas_state() is None


# ---------------------------------------------------------------------------
# 推播引擎
# ---------------------------------------------------------------------------


async def test_push_engine_db_failure_emits_no_plus2x_exit_or_core_withdrawal(
    h: Harness, _db_broken: None
) -> None:
    h.inputs = INPUTS_A
    h.holdings[1] = [{"symbol": "QLD", "quantity": 50.0, "avg_cost": 80.0}]
    cog = h.new_cog()
    await cog.run_tick(at(_WED, 11, 0))

    exits = [
        r for r in h.log_entries("EXIT") if r.get("channel") == CHANNEL_PLUS2X_HY_OAS
    ]
    assert exits == []
    assert h.log_entries("CORE_ROTATION") == []
    regimes = h.log_entries("REGIME")
    assert len(regimes) == 1
    assert regimes[0]["payload"]["hy_oas_tier"] == TIER_CAUTION
    assert regimes[0]["payload"]["unlock_aggressive_equity"] is False


async def test_push_engine_hy_state_exception_falls_back_to_unavailable(
    h: Harness,
) -> None:
    tick = _tick_at_day(_WED, 11, 0)
    with patch(f"{M}.get_hy_oas_state", AsyncMock(side_effect=RuntimeError("boom"))):
        state = await h.new_cog()._hy_oas_state(tick)
    assert state == HY_OAS_UNAVAILABLE_STATE


@pytest.mark.parametrize("db_broken", [True, False])
async def test_ch4_time_stop_on_expansion_position_at_t3(
    h: Harness, _clean_profile_tables: None, db_broken: bool
) -> None:
    """讀取失敗不得把擴張版 T+4 收斂成 T+3；真實黃燈仍收斂。"""
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    h.holding_days = 3
    h.prices["NVDA"] = 105.0
    cog = h.new_cog()
    meta = push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False)
    load = (
        patch(_LOAD, side_effect=RuntimeError("db locked"))
        if db_broken
        else patch(_LOAD, return_value=_hy_state(TIER_CAUTION))
    )
    with (
        load,
        patch.object(
            cog, "_entry_profile", AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE)
        ),
        patch.object(push_state, "get_ch4_meta", return_value=meta),
    ):
        await cog._ch4_verify_position(
            _tick_at(16, 20), _UID, date(2026, 12, 3), _ch4_position("NVDA")
        )

    exits = h.log_entries("EXIT")
    if db_broken:
        assert exits == []
    else:
        assert [r["payload"]["action"] for r in exits] == ["CH4_TIME_STOP"]


# ---------------------------------------------------------------------------
# 通道 4：進場閘門從嚴、出場不收緊
# ---------------------------------------------------------------------------

_PROFILE_LOAD = "services.regime_profile_service.load_profile_state"


def _hy_patch(db_broken: bool, state: HyOasState) -> Any:
    if db_broken:
        return patch(_LOAD, side_effect=RuntimeError("db locked"))
    return patch(_LOAD, return_value=state)


def _mdd_view(dd: float) -> Any:
    return patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        AsyncMock(return_value=SimpleNamespace(state="NORMAL", last_dd=dd)),
    )


@pytest.mark.parametrize(
    ("db_broken", "dd", "entries"),
    [(True, -0.08, 0), (True, -0.01, 1), (False, -0.08, 1)],
)
async def test_ch4_entry_drawdown_gate_stays_conservative_on_db_failure(
    c: Ch1Harness, db_broken: bool, dd: float, entries: int
) -> None:
    """持久化擴張組、回撤 -8%：讀取失敗時通道 4 不得進場（其餘閘門放行）。"""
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
    regime = route_regime(
        INPUTS_A_WIDE.spy_spot,
        INPUTS_A_WIDE.gamma_flip,
        INPUTS_A_WIDE.vix,
        INPUTS_A_WIDE.vts_ratio,
        True,
        hy_oas_tier=TIER_CAUTION if db_broken else None,
    )
    cog = c.base.new_cog()
    tick = _tick_at(11, 50)
    snap = await c._load("NVDA", tick.now_et)

    with (
        _hy_patch(db_broken, INITIAL_HY_OAS_STATE),
        patch(_PROFILE_LOAD, return_value=_agg_selector()),
        _mdd_view(dd),
        patch(f"{N}.evaluate_channel4", side_effect=real_evaluate_channel4),
    ):
        await cog._ch1._ch4_entry_eval(
            tick,
            1,
            "NVDA",
            snap,
            ch1._classify_pin(snap, tick, 200.0),
            None,
            regime,
            200.0,
            [],
            REGIME_PROFILE_CONSERVATIVE,
        )

    assert len(c.base.log_entries(ch1.EVENT_CH4)) == entries


async def test_ch4_existing_position_not_liquidated_on_db_failure(
    h: Harness, _db_broken: None
) -> None:
    cog = h.new_cog()
    meta = push_state.Ch4Meta(symbol="NVDA", stop_price=96.0, breakeven_locked=False)
    regime = route_regime(505.0, 500.0, 18.0, 0.9, False, hy_oas_tier=TIER_CAUTION)
    with (
        patch(_PROFILE_LOAD, return_value=_agg_selector()),
        _mdd_view(-0.08),
        patch.object(push_state, "get_ch4_meta", return_value=meta),
    ):
        await cog._ch4_position_intraday(
            _tick_at(12, 0), 1, regime, _ch4_position("NVDA")
        )
    actions = [r["payload"].get("action") for r in h.log_entries("EXIT")]
    assert "LIQUIDATE_CH4" not in actions


@pytest.mark.parametrize(
    ("db_broken", "dd", "price", "flattened"),
    [
        # 擴張組保留、基準組平倉
        (True, -0.025, 102.0, 0),
        (False, -0.025, 102.0, 1),
        # 基準組保留、擴張組（浮盈不足 1.5%）平倉
        (True, -0.01, 101.0, 0),
    ],
)
async def test_ch4_macro_tail_flatten_not_created_by_db_failure(
    h: Harness, db_broken: bool, dd: float, price: float, flattened: int
) -> None:
    await _seed_keep_position(h)
    h.prices["NVDA"] = price
    cog = h.new_cog()
    events, view, account = _keep_patches(
        dd, AsyncMock(return_value=SimpleNamespace(nav=100_000.0))
    )
    with (
        _hy_patch(db_broken, _hy_state(TIER_CAUTION)),
        patch(_PROFILE_LOAD, return_value=_agg_selector()),
        patch.object(cog, "_ch4_stop_protected", AsyncMock(return_value=True)),
        events,
        view,
        account,
    ):
        await cog._ch4_tail_macro_node(_tick_at_day(FRI, 15, 25))

    assert len(_macro_flatten_rows(h)) == flattened


# ---------------------------------------------------------------------------
# 保證金防禦
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("db_broken", "expected"), [(True, []), (False, ["QLD"])])
async def test_margin_defense_end_to_end(db_broken: bool, expected: list[str]) -> None:
    portfolio = [
        {
            "symbol": "QLD",
            "asset_class": "SATELLITE",
            "quantity": 100.0,
            "spot_price": 100.0,
            "current_value": 10_000.0,
        }
    ]
    with (
        _hy_patch(db_broken, _hy_state(TIER_CAUTION)),
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new=AsyncMock(return_value="NORMAL"),
        ),
    ):
        result = await evaluate_margin_defense_impl(
            DynamicRolloverEngine(),
            lambda _uid: MagicMock(cash_reserve=1_000.0, load_failed=False),
            1,
            portfolio,
        )
    assert [ins["symbol"] for ins in result] == expected


# ---------------------------------------------------------------------------
# 回撤守門
# ---------------------------------------------------------------------------


async def test_guard_profile_keeps_persisted_aggressive_on_db_failure(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    decision = route_regime(612.0, 600.0, 15.0, 0.90, False)

    with patch(_LOAD, side_effect=RuntimeError("db locked")):
        guard = await regime_profile_service.get_guard_profile(_UID)
        entry = await regime_profile_service.get_entry_profile(
            _UID, live_regime="A", live_unlock_aggressive_equity=True
        )
    assert guard == REGIME_PROFILE_AGGRESSIVE
    assert entry == REGIME_PROFILE_CONSERVATIVE

    assert guard is not None
    exit_dec = evaluate_ch4_regime_or_mdd_exit(
        "NVDA",
        decision,
        rolling_30d_mdd=-0.08,
        guard_profile=guard,
        hy_oas_tier=TIER_CAUTION,
        hy_oas_hysteresis_locked=True,
    )
    assert exit_dec.should_act is False


async def test_mdd_eod_db_failure_does_not_touch_selector_or_turn_red(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    _seed_nav(db_conn, {_D0: 0.0, _D1: -0.095})
    before = load_profile_state(_UID)

    with (
        patch(_LOAD, side_effect=RuntimeError("db locked")),
        patch.object(mdd_guard_service, "notify", AsyncMock(return_value=True)),
        patch.object(
            downside_risk_service, "get_users_with_positions", return_value=[_UID]
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=INPUTS_A),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
    ):
        await mdd_guard_service.run_mdd_eod_job(_bot(), _D1)

    assert load_profile_state(_UID) == before
    mdd = load_mdd_state(_UID)
    assert mdd is not None and mdd.state != STATE_RED


async def test_real_caution_still_clamps_guard(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    await save_hy_oas_state(_hy_state(TIER_CAUTION))
    guard = await regime_profile_service.get_guard_profile(_UID)
    assert guard == REGIME_PROFILE_CONSERVATIVE


# ---------------------------------------------------------------------------
# 顯示
# ---------------------------------------------------------------------------


def _assert_unavailable_text(text: str) -> None:
    assert "資料不可用" in text
    assert "警戒降速" not in text
    assert "恢復" not in text
    assert "bps" not in text


def test_market_embed_shows_unavailable() -> None:
    _assert_unavailable_text(
        "\n".join(_format_hy_oas_risk_lines(HY_OAS_UNAVAILABLE_STATE, {}))
    )
    embed = build_market_macro_overview_embed(
        {"hy_oas_state": HY_OAS_UNAVAILABLE_STATE}
    )
    body = "\n".join(str(f.value) for f in embed.fields)
    assert "資料不可用" in body
    assert "警戒降速" not in body


def test_market_embed_mapping_keeps_unavailable_flag() -> None:
    embed = build_market_macro_overview_embed(
        {
            "hy_oas_state": {
                "effective_tier": TIER_CAUTION,
                "hysteresis_locked": True,
                "data_available": False,
            }
        }
    )
    body = "\n".join(str(f.value) for f in embed.fields)
    assert "資料不可用" in body
    assert "警戒降速" not in body


def test_push_card_compliance_line_shows_unavailable() -> None:
    compliance = card_payload.ComplianceSnapshot(
        is_odd_lot=False,
        active_trades_today=0,
        has_long_stopout_today=False,
        stage0_count=0,
        rs_leader_count=0,
        hy_oas_state=HY_OAS_UNAVAILABLE_STATE,
    )
    line = card_payload._compliance_line(compliance, channel=None, premium_pct=None)
    assert "HY OAS 資料不可用" in line
    assert "警戒降速" not in line
    assert "恢復倒數" not in line


def test_x_guards_detail_label_shows_unavailable() -> None:
    state = xg.macro_state_from_decision(
        route_regime(612.0, 600.0, 15.0, 0.90, False),
        hy_oas_state=HY_OAS_UNAVAILABLE_STATE,
    )
    assert state.unlock_aggressive_equity is False
    assert "HY OAS 資料不可用" in state.detail_label
    assert "警戒降速" not in state.detail_label
    assert "恢復" not in state.detail_label


# ---------------------------------------------------------------------------
# 原因文字：不可用不得呈現為燈號
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spot", [506.0, 497.0])
def test_unavailable_hy_reason_has_no_badge(spot: float) -> None:
    def _route(available: bool) -> Any:
        return route_regime(
            spot,
            500.0,
            16.0,
            0.95,
            False,
            hy_oas_tier=HY_OAS_UNAVAILABLE_STATE.effective_tier,
            hy_oas_hysteresis_locked=HY_OAS_UNAVAILABLE_STATE.hysteresis_locked,
            hy_oas_available=available,
        )

    unavailable, real = _route(False), _route(True)
    text = "\n".join(unavailable.reasons)
    assert "HY OAS 資料不可用（保守處理）" in text
    assert tier_badge(TIER_CAUTION) not in text
    assert "遲滯鎖定" not in text
    # 真實黃燈仍顯示燈號；限制完全相同
    assert tier_badge(TIER_CAUTION) in "\n".join(real.reasons)
    assert replace(unavailable, reasons=()) == replace(real, reasons=())


def test_unavailable_hy_parking_reason_has_no_badge() -> None:
    plan = compute_core_parking_plan(
        "A",
        1.2,
        0.95,
        20_000.0,
        20_000.0,
        core_index_value=0.0,
        nav=100_000.0,
        hy_oas_tier=TIER_CAUTION,
        hy_oas_hysteresis_locked=True,
    )
    text = "".join(relabel_unavailable_hy(plan.reasons, hy_oas_available=False))
    assert "HY OAS 資料不可用（保守處理）" in text
    assert tier_badge(TIER_CAUTION) not in text
    assert relabel_unavailable_hy(plan.reasons, hy_oas_available=True) == plan.reasons
