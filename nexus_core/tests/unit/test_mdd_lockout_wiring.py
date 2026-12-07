"""MDD 紅燈鎖定接線：每個情境只切換鎖定狀態，其餘閘門全部通過。"""

from contextlib import AbstractContextManager
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading.portfolio_monitor import PortfolioMonitorCog
from cogs.trading.scan import MarketScanCog
from database.connection import execute_write_async
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.regime_hedge_sizing import HedgePlan
from market_analysis.mdd_guard import STATE_YELLOW
from market_analysis.mdd_lockout_policy import RED_LOCKOUT_EXIT_NOTE
from tests.unit import test_allocation_drift_service as drift
from tests.unit import test_wall_break_pipeline as wall
from tests.unit.test_user_context_load_failed import _ctx
from tests.unit.test_watchlist_advisor import _advice, _dispatch, _make_pipeline

_RED = "services.mdd_guard_service.is_red_lockout_active"


def _lockout(active: bool) -> AbstractContextManager[Any]:
    return patch(_RED, new=AsyncMock(return_value=active))


# ── 盤中管線 ──────────────────────────────────────────────


@pytest.fixture
async def _clean_t1(db_conn: Any) -> Any:
    await execute_write_async("DELETE FROM wall_break_t1_sent")
    yield
    await execute_write_async("DELETE FROM wall_break_t1_sent")


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_t1_card_blocked_without_burning_claim(red: bool, _clean_t1: Any) -> None:
    with _lockout(red):
        sent, _ = await wall._push(wall._settle(wall._at(11, 40)), wall._at(11, 40))
    assert sent.await_count == (0 if red else 1)
    assert wall._sent_rows() == ([] if red else [(1, "P1")])


@pytest.mark.asyncio
async def test_t1_p1_exposure_ratio_follows_mdd_shares(_clean_t1: Any) -> None:
    view = SimpleNamespace(state=STATE_YELLOW)
    with _lockout(False), patch(
        "services.mdd_guard_service.get_effective_mdd_view",
        new=AsyncMock(return_value=view),
    ):
        sent, _ = await wall._push(wall._settle(wall._at(11, 40)), wall._at(11, 40))
    kwargs = wall._last(sent)[1]
    ratio = kwargs["record"].exposure_ratio
    assert kwargs["record"].action == "WALL_BREAK_T1_P1"
    assert ratio != 0.3
    assert f"= {round(ratio * 100)} 股" in wall._embed_text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_entry_advisor_blocked_without_dedup_flag(red: bool) -> None:
    pipeline = _make_pipeline()
    notify = AsyncMock(return_value=True)
    with _lockout(red), patch("services.notification_dispatcher.notify", new=notify):
        kv = await _dispatch(pipeline, _advice())
    assert notify.await_count == (0 if red else 1)
    if red:
        assert kv.saved == set()
        assert not any("dedup_key" in c.kwargs for c in notify.await_args_list)


# ── 持倉監控 ──────────────────────────────────────────────


def _ins(scenario: str, action: str, symbol: str, **over: Any) -> dict[str, Any]:
    ins: dict[str, Any] = {
        "symbol": symbol,
        "action": action,
        "sell_ratio": 0.0 if action.startswith(("OPEN", "HOLD", "HEDGE")) else 1.0,
        "target_core": symbol,
        "reason": "r",
        "suggested_strategy": "s",
        "scenario": scenario,
    }
    ins.update(over)
    return ins


async def _run_monitor(
    red: bool, instructions: list[dict[str, Any]], hook_error: bool = False
) -> tuple[AsyncMock, AsyncMock, list[str], AsyncMock]:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot.get_cog = MagicMock(return_value=None)
    with patch("discord.ext.tasks.Loop.start"):
        cog = PortfolioMonitorCog(bot)
    cog.trading_service.audit_real_portfolio_risk = AsyncMock(return_value=[])  # type: ignore[method-assign]
    engine = cog.rollover_engine
    for name in (
        "evaluate_covered_call_overlay",
        "evaluate_margin_defense",
        "evaluate_regime_hedge",
        "evaluate_macro_top_escape_defense",
        "evaluate_covered_call_profit_lock",
    ):
        setattr(engine, name, AsyncMock(return_value=[]))
    order: list[str] = []

    async def _rebalance(*a: Any, **k: Any) -> list[dict[str, Any]]:
        order.append("engine")
        return list(instructions)

    async def _hook(*a: Any, **k: Any) -> None:
        order.append("mdd")
        if hook_error:
            raise RuntimeError("boom")

    engine.check_satellite_rebalancing = _rebalance  # type: ignore[assignment]
    hook = AsyncMock(side_effect=_hook)
    notify = AsyncMock(return_value=True)
    saved = AsyncMock()
    holding = {
        "id": 1,
        "user_id": 1,
        "symbol": "NVDA",
        "metadata": "{}",
        "quantity": 100.0,
        "avg_cost": 200.0,
    }
    with _lockout(red), patch(
        "services.mdd_guard_service.run_mdd_intraday_checks", new=hook
    ), patch(
        "cogs.trading.portfolio_monitor.market_time.is_market_open", return_value=True
    ), patch("services.llm_service.is_memory_safe", return_value=True), patch(
        "database.holdings.get_all_holdings", return_value=[holding]
    ), patch("database.watchlist.get_user_watchlist", return_value=[]), patch(
        "market_analysis.trading_orchestration.recommend_covered_calls",
        new=AsyncMock(return_value={"recommendations": [{}]}),
    ), patch(
        "cogs.embed_builder.create_covered_call_unlock_embed",
        return_value=MagicMock(),
    ), patch(
        "cogs.trading.portfolio_monitor.is_channel_enabled",
        new=AsyncMock(return_value=True),
    ), patch("database.get_kv_cache", return_value=None), patch(
        "database.save_kv_cache", new=saved
    ), patch("database.log_rollover_instruction", new=AsyncMock()), patch(
        "cogs.trading.portfolio_monitor.config.PYRAMID_ADD_DRY_RUN", False
    ), patch("cogs.trading.portfolio_monitor.notify", new=notify):
        await cog.monitor_real_portfolio_task()
    return notify, saved, order, hook


def _channels(notify: AsyncMock) -> list[str]:
    return [c.args[2] for c in notify.await_args_list]


def _saved_keys(saved: AsyncMock) -> str:
    return " ".join(str(c.args[0]) for c in saved.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_monitor_blocks_openings_and_keeps_exits(red: bool) -> None:
    instructions = [
        _ins("PYRAMID_ADD", "OPEN_PYRAMID", "AAA"),
        _ins("REGIME_HEDGE", "HEDGE_TIER2", "PORTFOLIO", target_core="SQQQ"),
        _ins("CORE_DEPLOYMENT", "HOLD", "VOO"),
        _ins("COVERED_CALL_PROFIT_LOCK", "LIQUIDATE", "BBB"),
        _ins("REGIME_HEDGE", "EXIT_MINUS3X", "SQQQ", target_core="BOXX"),
    ]
    notify, saved, _, _ = await _run_monitor(red, instructions)
    keys = _saved_keys(saved)
    for blocked in ("_AAA_", "_PORTFOLIO_", "_VOO_"):
        assert (blocked in keys) is (not red)
    assert "_BBB_" in keys and "_SQQQ_" in keys
    rollover = [c for c in notify.await_args_list if "record" in c.kwargs]
    symbols = {c.kwargs["record"].symbol for c in rollover}
    assert {"BBB", "SQQQ"} <= symbols
    assert ("AAA" in symbols) is (not red)


@pytest.mark.asyncio
async def test_monitor_keeps_sell_only_hedge_tier2_when_red() -> None:
    plan = HedgePlan(
        tier=2,
        mode="SHALLOW_NEG_GAMMA",
        nav=100_000.0,
        net_delta_before_pct=80.0,
        net_delta_after_pct=40.0,
        legs=(),
        liquidate_symbols=("NVDA",),
        liquidate_value=40_000.0,
        sell_for_funding_value=0.0,
        boxx_target_value=40_000.0,
        within_guard=True,
        minus3x_frozen_reason=None,
        notes=(),
    )
    ins = _ins(
        "REGIME_HEDGE",
        "HEDGE_TIER2",
        "PORTFOLIO",
        target_core="BOXX",
        hedge_plan=plan,
        hedge_tier=2,
        market_regime="SHORT_GAMMA_CRITICAL",
        is_preliminary=False,
    )
    notify, saved, _, _ = await _run_monitor(True, [ins])
    assert "_PORTFOLIO_" in _saved_keys(saved)
    rollover = [c for c in notify.await_args_list if "record" in c.kwargs]
    assert [c.kwargs["record"].action for c in rollover] == ["HEDGE_TIER2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_monitor_hold_card_rotation_text(red: bool) -> None:
    notify, _, _, _ = await _run_monitor(
        red, [_ins("SATELLITE_REBALANCE", "HOLD", "CCC")]
    )
    cards = [c.kwargs["embed"] for c in notify.await_args_list if "record" in c.kwargs]
    text = "\n".join(str(f.value) for e in cards for f in e.fields)
    assert ("轉入 BOXX" in text) is red
    assert ("轉入 VOO" in text) is (not red)


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_monitor_cc_unlock_advisory(red: bool) -> None:
    notify, _, _, _ = await _run_monitor(red, [])
    assert ("trim_covered_call" in _channels(notify)) is (not red)


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_error", [False, True])
async def test_mdd_hook_runs_once_before_engine(hook_error: bool) -> None:
    _, _, order, hook = await _run_monitor(False, [], hook_error=hook_error)
    hook.assert_awaited_once()
    assert order == ["mdd", "engine"]


# ── 掃描推播 ──────────────────────────────────────────────


async def _run_scan(red: bool) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    cog = MarketScanCog(MagicMock())
    service = cog.trading_service
    service.run_ddp_scan = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"symbol": "AAA"}]
    )
    record = AsyncMock(return_value=True)
    service.ddp_inspector.record_signal = record  # type: ignore[method-assign]
    service.run_iv_opportunity_scan = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {"symbol": "AAA", "strategy": "CHEAP"},
            {"symbol": "AAA", "strategy": "CRUSH", "is_high_risk_vol": True},
        ]
    )
    service.run_market_scan = AsyncMock(  # type: ignore[method-assign]
        return_value={
            7: [
                {
                    "symbol": "AAA",
                    "alert_type": "OPTION",
                    "execution_decision": {"x": 1},
                    "rehedge_info": {"y": 1},
                }
            ]
        }
    )
    notify = AsyncMock(return_value=True)
    notify_many = AsyncMock()
    with _lockout(red), patch(
        "cogs.trading.scan.database.get_all_watchlist", return_value=[(7, "AAA", 1)]
    ), patch(
        "cogs.trading.scan.database.get_full_user_context",
        return_value=_ctx(False, option_alert_mode=1, enable_vtr=False),
    ), patch(
        "cogs.trading.scan.database.get_watchlist_alert_state", return_value=None
    ), patch(
        "cogs.trading.scan.should_send_priority_alert",
        new=AsyncMock(return_value=(True, "")),
    ), patch(
        "cogs.trading.scan.is_channel_enabled", new=AsyncMock(return_value=True)
    ), patch("cogs.embed_builder.create_ddp_embed", return_value=MagicMock()), patch(
        "cogs.embed_builder.create_volatility_embed", return_value=MagicMock()
    ), patch(
        "cogs.embed_builders.create_execution_decision_embed",
        return_value=MagicMock(),
    ), patch("cogs.trading.scan.create_scan_embed", return_value=MagicMock()), patch(
        "cogs.trading.scan.create_rehedge_embed", return_value=MagicMock()
    ), patch.object(cog, "_should_send_alert", new=AsyncMock(return_value=True)), patch(
        "cogs.trading.scan.notify", notify
    ), patch("cogs.trading.scan.notify_many", notify_many):
        await cog._run_market_scan_logic(is_auto=True)
    return notify, notify_many, record


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_scan_pushes(red: bool) -> None:
    notify, notify_many, record = await _run_scan(red)
    keys = [str(c.kwargs.get("dedup_key", "")) for c in notify.await_args_list]
    channels = _channels(notify)
    assert any(k.startswith("ddp_alert_") for k in keys) is (not red)
    assert record.await_count == (0 if red else 1)
    assert any("CHEAP" in k for k in keys) is (not red)
    assert any("CRUSH" in k for k in keys)
    assert ("alpha_option_scan" in channels) is (not red)
    many = [c.args[2] for c in notify_many.await_args_list]
    assert ("alpha_option_scan" in many) is (not red)
    assert "defense_hedge_advice" in many


# ── 配置偏離 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_allocation_drift_into_stocks_blocked(db_conn: Any) -> None:
    world, bot = drift._World(), drift._bot()
    with _lockout(True):
        await drift._run(world, bot, drift.DAY1)
    bot.queue_dm.assert_not_awaited()
    assert drift._state() is None
    with _lockout(False):
        await drift._run(world, bot, drift.DAY2)
    bot.queue_dm.assert_awaited_once()


@pytest.mark.asyncio
async def test_allocation_drift_into_boxx_still_sent(db_conn: Any) -> None:
    world, bot = drift._World(), drift._bot()
    world.shares = {"NVDA": 100.0}
    world.target = 0.0
    with _lockout(True):
        await drift._run(world, bot, date(2026, 11, 2))
    bot.queue_dm.assert_awaited_once()


# ── 出場指令改轉 BOXX ──────────────────────────────────────


async def _rebalance(red: bool, **over: Any) -> tuple[Any, MagicMock]:
    engine = DynamicRolloverEngine()
    asset: dict[str, Any] = {
        "symbol": "XYZ",
        "asset_class": "SATELLITE",
        "quantity": 100.0,
        "current_value": 4500.0,
        "max_allocation_pct": 0.30,
        "spot_price": 90.0,
        "price_15m_close": 90.0,
        "put_wall": 100.0,
        "atr_15m": 2.0,
        "ivr": 25.0,
        "sqz_mom": -1.0,
        "gex_profile_data": {},
    }
    asset.update(over)
    rotate = MagicMock(return_value="ZZZ")
    with _lockout(red), patch.object(
        engine, "_find_best_rollover_target", rotate
    ), patch(
        "market_analysis.dynamic_rollover.get_full_user_context",
        return_value=MagicMock(can_trade_spreads=False),
    ), patch(
        "market_analysis.dynamic_rollover.is_gamma_cliff_confirmed",
        new=AsyncMock(return_value=False),
    ), patch.object(
        engine, "_resolve_target_reference_price", new=AsyncMock(return_value=100.0)
    ):
        result = await engine.check_satellite_rebalancing(1, [asset], 10000.0)
    return result[-1], rotate


def _all_text(ins: Any) -> str:
    return " ".join(str(v) for v in ins.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_stop_exit_targets_boxx_only_when_red(red: bool) -> None:
    ins, _ = await _rebalance(red)
    assert (ins["action"], ins["sell_ratio"]) == ("LIQUIDATE", 1.0)
    assert ins["target_core"] == ("BOXX" if red else "VOO")
    assert (RED_LOCKOUT_EXIT_NOTE in ins["reason"]) is red
    assert ("VOO" in _all_text(ins)) is (not red)


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_take_profit_does_not_rotate_when_red(red: bool) -> None:
    ins, rotate = await _rebalance(
        red,
        spot_price=120.0,
        price_15m_close=120.0,
        put_wall=100.0,
        call_wall=120.0,
        sqz_mom=1.0,
    )
    assert ins["target_core"] == ("BOXX" if red else "ZZZ")
    assert rotate.called is (not red)


@pytest.mark.asyncio
@pytest.mark.parametrize("red", [True, False])
async def test_forced_settlement_no_roll_when_red(red: bool) -> None:
    ins, _ = await _rebalance(red, instrument_type="OPTIONS", dte=1, quantity=1.0)
    assert (ins["action"], ins["sell_ratio"]) == ("LIQUIDATE", 1.0)
    assert ins["target_core"] == ("BOXX" if red else "XYZ")
    assert ("次月主力合約" in _all_text(ins)) is (not red)
