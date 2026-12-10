"""兩級體制避險引擎 (market_analysis.dynamic_rollover.regime_hedge) 單元測試。"""

import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import config
from market_time import is_nyse_trading_day
from database import push_engine_state as push_state
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.dynamic_rollover.regime_hedge_timing import MacroFreezeStatus

_MOD = "market_analysis.dynamic_rollover.regime_hedge"
_REGIME = "market_analysis.index_microstructure.get_market_regime"
_INPUTS = "market_analysis.index_microstructure.get_market_regime_inputs"
_CTX = "market_analysis.dynamic_rollover.get_full_user_context"

_ORDERS = "database.orders.get_user_active_orders"

_PRICES = {"PSQ": 30.0, "SH": 35.0, "SQQQ": 10.0, "SPXU": 15.0, "SOXS": 20.0}


def _asset(symbol: str, value: float, **kw: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "symbol": symbol,
        "asset_class": "SATELLITE",
        "quantity": 100.0,
        "current_value": value,
        "spot_price": 100.0,
        "put_wall": 0.0,
        "instrument_type": "SPOT",
    }
    base.update(kw)
    return base


def _orders_kw(orders: Any) -> Dict[str, Any]:
    if isinstance(orders, Exception):
        return {"side_effect": orders}
    return {"return_value": orders if orders is not None else []}


def _engine() -> DynamicRolloverEngine:
    eng = DynamicRolloverEngine()

    async def _price(sym: str) -> float:
        return _PRICES.get(sym, 0.0)

    setattr(eng, "_resolve_target_reference_price", _price)
    return eng


def _ctx(cash: float = 10000.0, load_failed: bool = False) -> MagicMock:
    return MagicMock(cash_reserve=cash, load_failed=load_failed)


_UNSET: Any = object()


def _inputs(
    vix: Optional[float] = 25.0,
    vts: Optional[float] = 1.05,
    spot: Optional[float] = 98.0,
    flip: Optional[float] = 100.0,
    regime: str = "SHORT_GAMMA_CRITICAL",
) -> MarketRegimeInputs:
    return MarketRegimeInputs(regime, vix, vts, spot, flip, 0.0)


async def _run(
    assets: List[Dict[str, Any]],
    regime: str,
    *,
    cash: float = 10000.0,
    load_failed: bool = False,
    no_edge: Any = False,
    frozen: bool = False,
    preliminary: bool = False,
    flagged: Any = None,
    freeze_error: bool = False,
    orders: Any = None,
    inputs: Any = _UNSET,
) -> List[Any]:
    if inputs is _UNSET:
        inputs = _inputs()
    inputs_mock = (
        AsyncMock(side_effect=inputs)
        if isinstance(inputs, Exception)
        else AsyncMock(return_value=inputs)
    )
    eng = _engine()
    if callable(no_edge):
        edge = AsyncMock(side_effect=lambda **kw: (no_edge(kw["symbol"]), False, False))
    else:
        edge = AsyncMock(return_value=(no_edge, False, False))
    setattr(eng, "_evaluate_structural_no_edge", edge)
    status = MacroFreezeStatus(
        frozen=frozen,
        calendar_known=True,
        event_name="FOMC 利率決策",
        event_time_utc=None,
    )
    if frozen:
        status = MacroFreezeStatus(frozen=True, calendar_known=False)
    with (
        patch(_REGIME, new=AsyncMock(return_value=regime)),
        patch(_INPUTS, new=inputs_mock),
        patch(_CTX, return_value=_ctx(cash, load_failed)),
        patch(f"{_MOD}.load_earnings_dates", new=AsyncMock(return_value={})),
        patch(
            f"{_MOD}.load_macro_freeze_status",
            new=AsyncMock(
                side_effect=RuntimeError("x") if freeze_error else None,
                return_value=status,
            ),
        ),
        patch(f"{_MOD}.is_preliminary_window", return_value=preliminary),
        patch(_ORDERS, **_orders_kw(orders)),
    ):
        return await eng.evaluate_regime_hedge(1, assets, flagged)


async def test_unknown_regime_returns_empty() -> None:
    assert await _run([_asset("NVDA", 50000.0)], "UNKNOWN") == []


async def test_load_failed_returns_empty() -> None:
    out = await _run(
        [_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL", load_failed=True
    )
    assert out == []


async def test_normal_without_putwall_break_returns_empty() -> None:
    out = await _run([_asset("NVDA", 50000.0, put_wall=90.0)], "NORMAL")
    assert out == []


async def test_normal_putwall_break_emits_tier1_psq_only() -> None:
    out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")
    assert len(out) == 1
    ins = out[0]
    assert ins["symbol"] == "PORTFOLIO"
    assert ins["action"] == "HEDGE_TIER1"
    assert ins["scenario"] == "REGIME_HEDGE"
    assert ins["hedge_tier"] == 1
    assert ins["market_regime"] == "NORMAL"
    assert ins["is_manual_override_required"] is True
    assert [leg.symbol for leg in ins["hedge_plan"].legs] == ["PSQ"]
    assert ins["target_core"] == "PSQ"


async def test_cash_equivalents_and_inverse_not_counted_as_broken() -> None:
    # 各自獨立：排除邏輯失效時會產出 PSQ 腿而使測試失敗
    for sym, cls in (("BOXX", "CORE"), ("PSQ", "SATELLITE"), ("SQQQ", "SATELLITE")):
        assets = [_asset(sym, 1000.0, put_wall=120.0, asset_class=cls)]
        assert await _run(assets, "NORMAL", cash=30000.0) == [], sym


async def test_crisis_no_edge_emits_tier2_with_liquidations() -> None:
    assets = [
        _asset("NVDA", 30000.0),
        _asset("AAPL", 30000.0),
        _asset("AMD", 20000.0),
        _asset("VOO", 20000.0, asset_class="CORE"),
    ]
    out = await _run(
        assets,
        "SHORT_GAMMA_CRITICAL",
        no_edge=lambda sym: sym in ("NVDA", "AAPL"),
    )
    assert len(out) == 1
    ins = out[0]
    assert ins["action"] == "HEDGE_TIER2"
    assert ins["hedge_tier"] == 2
    plan = ins["hedge_plan"]
    assert set(plan.liquidate_symbols) == {"NVDA", "AAPL"}
    assert {leg.symbol for leg in plan.legs} == {"SOXS", "SPXU"}
    assert ins["target_core"] == "SOXS/SPXU"


async def test_crisis_macro_freeze_drops_minus3x_legs() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(assets, "SYSTEMIC_LIQUIDITY_CRISIS", no_edge=True, frozen=True)
    assert len(out) == 1
    plan = out[0]["hedge_plan"]
    assert plan.legs == ()
    assert plan.minus3x_frozen_reason
    assert plan.liquidate_symbols
    assert out[0]["target_core"] == "BOXX"


async def test_options_positions_ignored() -> None:
    opt = _asset(
        "NVDA",
        50000.0,
        put_wall=120.0,
        instrument_type="OPTION",
    )
    assert await _run([opt], "NORMAL", cash=1000.0) == []


async def test_is_preliminary_passed_through() -> None:
    assets = [_asset("NVDA", 50000.0, put_wall=120.0)]
    on = await _run(assets, "NORMAL", preliminary=True)
    off = await _run(assets, "NORMAL", preliminary=False)
    assert on[0]["is_preliminary"] is True
    assert off[0]["is_preliminary"] is False


async def test_macro_freeze_load_failure_fails_closed() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(
        assets,
        "SHORT_GAMMA_CRITICAL",
        no_edge=True,
        freeze_error=True,
    )
    plan = out[0]["hedge_plan"]
    assert plan.legs == ()
    assert plan.minus3x_frozen_reason
    assert plan.liquidate_symbols


async def test_fallback_reference_price_treated_as_missing() -> None:
    eng = _engine()

    async def _fallback(sym: str) -> float:
        return 500.0

    setattr(eng, "_resolve_target_reference_price", _fallback)
    with (
        patch(_REGIME, new=AsyncMock(return_value="NORMAL")),
        patch(_CTX, return_value=_ctx()),
        patch(f"{_MOD}.is_preliminary_window", return_value=False),
    ):
        out = await eng.evaluate_regime_hedge(
            1, [_asset("NVDA", 50000.0, put_wall=120.0)], None
        )
    plan = out[0]["hedge_plan"]
    assert plan.legs[0].shares == 0
    assert any("股數待確認" in n for n in plan.notes)


async def test_no_edge_exception_skips_symbol() -> None:
    def _boom(sym: str) -> bool:
        if sym == "NVDA":
            raise RuntimeError("x")
        return True

    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(assets, "SHORT_GAMMA_CRITICAL", no_edge=_boom)
    assert out[0]["hedge_plan"].liquidate_symbols == ("AAPL",)


async def test_core_defense_etf_never_liquidated() -> None:
    assets = [_asset("VOO", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(assets, "SHORT_GAMMA_CRITICAL", no_edge=True)
    assert "VOO" not in out[0]["hedge_plan"].liquidate_symbols
    assert "AAPL" in out[0]["hedge_plan"].liquidate_symbols


def _gtc_buy(amount: float) -> Dict[str, Any]:
    return {"validity": "GTC", "side": "BUY", "limit_price": amount, "quantity": 1.0}


async def test_tier1_gtc_commitment_reduces_funding() -> None:
    assets = [_asset("NVDA", 50000.0, put_wall=120.0)]
    base = await _run(assets, "NORMAL", cash=30000.0)
    assert base[0]["hedge_plan"].sell_for_funding_value == 0.0
    assert not any("GTC" in n for n in base[0]["hedge_plan"].notes)
    out = await _run(assets, "NORMAL", cash=30000.0, orders=[_gtc_buy(30000.0)])
    plan = out[0]["hedge_plan"]
    assert plan.sell_for_funding_value > 0
    assert plan.boxx_target_value >= 30000 - 1e-6
    assert any("已預留 GTC 買單承諾 $30,000" in n for n in plan.notes)


async def test_tier2_gtc_commitment_reduces_funding() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    base = await _run(
        assets, "SHORT_GAMMA_CRITICAL", cash=20000.0, no_edge=lambda s: s == "NVDA"
    )
    out = await _run(
        assets,
        "SHORT_GAMMA_CRITICAL",
        cash=20000.0,
        no_edge=lambda s: s == "NVDA",
        orders=[_gtc_buy(20000.0)],
    )
    b, plan = base[0]["hedge_plan"], out[0]["hedge_plan"]
    assert plan.boxx_target_value >= 20000 - 1e-6
    legs_b = sum(leg.target_value for leg in b.legs)
    legs_p = sum(leg.target_value for leg in plan.legs)
    assert b.boxx_target_value + legs_b - b.sell_for_funding_value == pytest.approx(
        20000 + b.liquidate_value
    )
    assert plan.boxx_target_value - 20000 + legs_p - plan.sell_for_funding_value == (
        pytest.approx(plan.liquidate_value)
    )
    assert any("已預留 GTC 買單承諾 $20,000" in n for n in plan.notes)
    assert not any("GTC" in n for n in b.notes)


async def test_gtc_commitment_ignores_non_gtc_and_sell_orders() -> None:
    assets = [_asset("NVDA", 50000.0, put_wall=120.0)]
    orders = [
        {"validity": "DAY", "side": "BUY", "limit_price": 30000.0, "quantity": 1.0},
        {"validity": "GTC", "side": "SELL", "limit_price": 30000.0, "quantity": 1.0},
    ]
    out = await _run(assets, "NORMAL", cash=30000.0, orders=orders)
    plan = out[0]["hedge_plan"]
    assert plan.sell_for_funding_value == 0.0
    assert not any("GTC" in n for n in plan.notes)


async def test_gtc_commitment_orders_read_failure_falls_back() -> None:
    assets = [_asset("NVDA", 50000.0, put_wall=120.0)]
    out = await _run(assets, "NORMAL", cash=30000.0, orders=RuntimeError("db"))
    assert len(out) == 1
    assert not any("GTC" in n for n in out[0]["hedge_plan"].notes)


_REDLINE_PREFIX = "−3x 啟動紅線未達："


async def test_redline_not_met_freezes_minus3x_keeps_liquidations() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(
        assets,
        "SHORT_GAMMA_CRITICAL",
        no_edge=True,
        inputs=_inputs(vix=21.0, vts=1.05, spot=98.0, flip=100.0),
    )
    assert len(out) == 1
    plan = out[0]["hedge_plan"]
    assert not [leg for leg in plan.legs if leg.symbol in ("SQQQ", "SOXS")]
    assert set(plan.liquidate_symbols) == {"NVDA", "AAPL"}
    assert plan.minus3x_frozen_reason.startswith(_REDLINE_PREFIX)
    assert plan.boxx_target_value > 0


async def test_redline_met_produces_minus3x_legs() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(assets, "SHORT_GAMMA_CRITICAL", no_edge=True)
    plan = out[0]["hedge_plan"]
    assert {leg.symbol for leg in plan.legs} == {"SOXS", "SQQQ"}
    assert plan.minus3x_frozen_reason is None


@pytest.mark.parametrize("bad", [None, RuntimeError("boom")])
async def test_redline_inputs_unavailable_fails_closed(bad: Any) -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(assets, "SHORT_GAMMA_CRITICAL", no_edge=True, inputs=bad)
    plan = out[0]["hedge_plan"]
    assert not plan.legs
    assert "啟動紅線資料不足" in plan.minus3x_frozen_reason


async def test_redline_and_macro_freeze_reasons_joined() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(
        assets,
        "SHORT_GAMMA_CRITICAL",
        no_edge=True,
        frozen=True,
        inputs=_inputs(vix=20.0),
    )
    reason = out[0]["hedge_plan"].minus3x_frozen_reason
    assert "；" in reason
    assert _REDLINE_PREFIX in reason
    assert not out[0]["hedge_plan"].legs


async def test_redline_liquidity_crisis_with_low_vix_frozen() -> None:
    assets = [_asset("NVDA", 30000.0), _asset("AAPL", 30000.0)]
    out = await _run(
        assets,
        "SYSTEMIC_LIQUIDITY_CRISIS",
        no_edge=True,
        inputs=_inputs(vix=18.0, regime="SYSTEMIC_LIQUIDITY_CRISIS"),
    )
    plan = out[0]["hedge_plan"]
    assert not [leg for leg in plan.legs if leg.symbol in ("SQQQ", "SOXS")]
    assert plan.minus3x_frozen_reason.startswith(_REDLINE_PREFIX)


async def test_channel4_holdings_forwarded_and_excluded_from_minus3x() -> None:
    # NVDA 為 CH4（即使 200 股），AAPL 無勝率清倉 → 不得為 NVDA 開設 SOXS
    assets_only_ch4 = [
        _asset("NVDA", 40000.0, quantity=200.0, channel="CH4", allow_inverse_3x=False),
        _asset("AAPL", 30000.0, quantity=100.0, channel="CH1"),
    ]
    out = await _run(
        assets_only_ch4,
        "SHORT_GAMMA_CRITICAL",
        no_edge=lambda sym: sym == "AAPL",
    )
    assert len(out) == 1
    plan = out[0]["hedge_plan"]
    assert plan.legs == ()
    assert plan.liquidate_symbols == ("AAPL",)
    assert any("NVDA" in n and "通道 4" in n for n in plan.notes)

    # 混合：NVDA（CH4, 200 股）與 MSFT（CH1, 200 股）→ 僅對 MSFT 開 SQQQ，不開 SOXS
    assets_mixed = [
        _asset("NVDA", 30000.0, quantity=200.0, channel="CH4"),
        _asset("MSFT", 50000.0, quantity=200.0, channel="CH1"),
    ]
    out_mixed = await _run(assets_mixed, "SHORT_GAMMA_CRITICAL", no_edge=False)
    assert len(out_mixed) == 1
    plan_mixed = out_mixed[0]["hedge_plan"]
    assert [leg.symbol for leg in plan_mixed.legs] == ["SQQQ"]
    assert any("NVDA" in n and "通道 4" in n for n in plan_mixed.notes)


async def test_stop_short_excludes_channel4_liquidation_from_minus3x() -> None:
    # (a) 全為 CH4 持倉且全數無勝率清倉 → STOP_SHORT 不開 −3x，全數轉泊 BOXX
    ch4_only = [
        _asset("NVDA", 40000.0, quantity=50.0, channel="CH4", allow_inverse_3x=False),
    ]
    out_only = await _run(ch4_only, "SHORT_GAMMA_CRITICAL", cash=10000.0, no_edge=True)
    assert len(out_only) == 1
    ins_only = out_only[0]
    plan_only = ins_only["hedge_plan"]
    assert plan_only.mode == "STOP_SHORT"
    assert plan_only.legs == ()
    assert ins_only["target_core"] == "BOXX"
    assert plan_only.liquidate_symbols == ("NVDA",)
    assert plan_only.boxx_target_value == pytest.approx(50000.0)
    assert any("NVDA" in n and "通道 4" in n for n in plan_only.notes)

    # (b) 混合 CH4（NVDA）與 CH1（MSFT）皆無勝率清倉 → 排除 NVDA 的 SOXS 權重，僅開 SQQQ
    mixed = [
        _asset("NVDA", 40000.0, quantity=200.0, channel="CH4"),
        _asset("MSFT", 40000.0, quantity=200.0, channel="CH1"),
    ]
    out_mixed = await _run(mixed, "SHORT_GAMMA_CRITICAL", cash=20000.0, no_edge=True)
    assert len(out_mixed) == 1
    plan_mixed = out_mixed[0]["hedge_plan"]
    assert plan_mixed.mode == "STOP_SHORT"
    assert [leg.symbol for leg in plan_mixed.legs] == ["SQQQ"]
    assert any("NVDA" in n and "通道 4" in n for n in plan_mixed.notes)


# ---------------------------------------------------------------------------
# 推播引擎 −3x 實推接管（D11）：雙旗標皆開時舊版 EXIT_MINUS3X 不再推送
# ---------------------------------------------------------------------------
_LEGACY_EXIT_REASON = (
    "🛑 **−3x 波段出場紀律（次日無條件平倉）**\n"
    "大盤 Regime: `SHORT_GAMMA_CRITICAL`；平倉標的：SQQQ。"
)
_HAS_OPEN = "database.push_engine_state.has_open_action"


def _today_et() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


@contextmanager
def _flags(live: bool, minus3x: bool) -> Iterator[None]:
    with (
        patch.object(config, "PUSH_ENGINE_LIVE_ENABLED", live),
        patch.object(config, "PUSH_ENGINE_LIVE_MINUS3X_ENABLED", minus3x),
    ):
        yield


def _exit_assets() -> List[Dict[str, Any]]:
    """SQQQ 持有滿 10 個交易日：舊版時間上限規則必然觸發出場。"""
    return [
        _asset("SQQQ", 10000.0, holding_trading_days=10),
        _asset("NVDA", 40000.0),
    ]


async def test_legacy_exit_minus3x_unchanged_when_flags_off() -> None:
    with _flags(False, False), patch(_HAS_OPEN, side_effect=AssertionError("不得讀取")):
        out = await _run(_exit_assets(), "SHORT_GAMMA_CRITICAL")

    assert len(out) == 1
    ins = out[0]
    assert ins["action"] == "EXIT_MINUS3X"
    assert ins["reason"] == _LEGACY_EXIT_REASON
    assert ins["suggested_strategy"] == "無條件次日平倉 −3x（SQQQ）→ 轉入 BOXX"
    assert ins["target_core"] == "BOXX"
    assert ins["hedge_plan"].mode == "EXIT_MINUS3X"
    assert ins["hedge_plan"].liquidate_symbols == ("SQQQ",)
    assert ins["hedge_plan"].legs == ()


@pytest.mark.parametrize("flags", [(True, False), (False, True)])
async def test_legacy_exit_minus3x_unchanged_when_only_one_flag_on(
    flags: tuple[bool, bool],
) -> None:
    with _flags(*flags), patch(_HAS_OPEN, side_effect=AssertionError("不得讀取")):
        out = await _run(_exit_assets(), "SHORT_GAMMA_CRITICAL")

    assert [i["action"] for i in out] == ["EXIT_MINUS3X"]
    assert out[0]["reason"] == _LEGACY_EXIT_REASON


async def test_both_flags_on_suppress_legacy_exit_and_do_not_fall_through() -> None:
    # NVDA 無勝率：若落入避險試算，會產出 HEDGE_TIER2（出場日反而建議加碼 −3x）
    with _flags(True, True):
        out = await _run(_exit_assets(), "SHORT_GAMMA_CRITICAL", no_edge=True)

    assert out == []


async def test_both_flags_on_pending_live_action_returns_empty() -> None:
    await push_state.schedule_action(
        1,
        "LIVE",
        "SQQQ",
        "MINUS3X_LIQUIDATE",
        "r",
        "2026-12-03",
        _today_et().isoformat(),
    )
    assets = [_asset("NVDA", 50000.0, put_wall=120.0)]
    with _flags(False, False):  # 對照：旗標關閉時照常產出第一級
        assert [i["action"] for i in await _run(assets, "NORMAL")] == ["HEDGE_TIER1"]
    with _flags(True, True):
        assert await _run(assets, "NORMAL") == []


async def test_both_flags_on_reminded_live_action_also_returns_empty() -> None:
    day = _today_et().isoformat()
    await push_state.schedule_action(
        1, "LIVE", "SQQQ", "MINUS3X_LIQUIDATE", "r", "2026-12-03", day
    )
    [action] = push_state.get_actions_for_date("LIVE", day)
    await push_state.update_action_status(action.id, "REMINDED")
    with _flags(True, True):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert out == []


@pytest.mark.parametrize(
    ("mode", "kind", "status", "user"),
    [
        ("DRY_RUN", "MINUS3X_LIQUIDATE", "PENDING", 1),  # 乾跑命名空間不算
        ("LIVE", "CC_CLOSE", "PENDING", 1),  # 其他種類不算
        ("LIVE", "MINUS3X_LIQUIDATE", "EXECUTED", 1),  # 已結案不算
        ("LIVE", "MINUS3X_LIQUIDATE", "CANCELLED", 1),
        ("LIVE", "MINUS3X_LIQUIDATE", "PENDING", 2),  # 其他使用者不算
    ],
)
async def test_both_flags_on_non_blocking_actions_keep_normal_hedge(
    mode: str, kind: str, status: str, user: int
) -> None:
    day = _today_et().isoformat()
    await push_state.schedule_action(user, mode, "SQQQ", kind, "r", "2026-12-03", day)
    [action] = push_state.get_actions_for_date(mode, day)
    await push_state.update_action_status(action.id, status)
    with _flags(True, True):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert [i["action"] for i in out] == ["HEDGE_TIER1"]


async def test_both_flags_on_pending_read_failure_fails_closed() -> None:
    with _flags(True, True), patch(_HAS_OPEN, side_effect=RuntimeError("db down")):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert out == []  # 讀取失敗不當成「沒有排程」：不產生任何避險建議


async def test_both_flags_on_held_minus3x_without_exit_keeps_hedging() -> None:
    # SQQQ 持有僅 3 日、緩衝 −2%（< −1%）、VTS 1.2：舊版出場規則皆未觸發
    assets = [
        _asset("SQQQ", 10000.0, holding_trading_days=3),
        _asset("NVDA", 50000.0, put_wall=120.0),
    ]
    inputs = _inputs(vts=1.2, spot=98.0, flip=100.0, regime="NORMAL")
    with _flags(True, True):
        out = await _run(assets, "NORMAL", inputs=inputs)

    assert [i["action"] for i in out] == ["HEDGE_TIER1"]


async def test_both_flags_on_stale_open_row_never_suppresses_hedging() -> None:
    # 執行日早於前一交易日（遠超過回看窗）的殘留列：排程 Cog 會收尾，但在那之前
    # 絕不可永久壓制該使用者的全部避險建議
    stale = (_today_et() - timedelta(days=30)).isoformat()
    await push_state.schedule_action(
        1, "LIVE", "SQQQ", "MINUS3X_LIQUIDATE", "r", "2026-01-01", stale
    )
    assert push_state.has_open_action(1, "LIVE", "MINUS3X_LIQUIDATE") is True
    with _flags(True, True):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert [i["action"] for i in out] == ["HEDGE_TIER1"]


async def test_both_flags_on_previous_trading_day_row_still_suppresses() -> None:
    # 前一交易日的未結案列（今日 09:55 才會逾期收尾）仍屬有效的未結案出場
    prev = _today_et() - timedelta(days=1)
    for _ in range(10):
        if is_nyse_trading_day(prev):
            break
        prev -= timedelta(days=1)
    await push_state.schedule_action(
        1, "LIVE", "SQQQ", "MINUS3X_LIQUIDATE", "r", "2026-01-01", prev.isoformat()
    )
    with _flags(True, True):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert out == []


async def test_open_action_check_runs_off_event_loop() -> None:
    loop_thread = threading.get_ident()
    calendar_threads: List[int] = []
    db_threads: List[int] = []

    def _calendar(day: date) -> bool:
        calendar_threads.append(threading.get_ident())
        return True

    def _has_open(*_: Any) -> bool:
        db_threads.append(threading.get_ident())
        return True  # 命中即返回，之後不再有其他日曆呼叫

    with (
        _flags(True, True),
        patch("market_time.is_nyse_trading_day", _calendar),
        patch(_HAS_OPEN, _has_open),
    ):
        out = await _run([_asset("NVDA", 50000.0, put_wall=120.0)], "NORMAL")

    assert out == []
    assert calendar_threads and loop_thread not in calendar_threads
    assert db_threads and loop_thread not in db_threads
