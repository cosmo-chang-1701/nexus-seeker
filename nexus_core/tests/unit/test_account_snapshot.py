"""單元測試：services/account_snapshot.py 與嚴格讀取器。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, patch

import pytest
from database.connection import execute_write_async
from database.holdings import get_holding_quantities_strict
from database.user_settings import get_cash_reserve_strict
from market_analysis.trading_orchestration import SAFETY_PAYOUT_LIQUIDITY_STRESS
from services import account_snapshot as mod

UID = 990001


@pytest.fixture(autouse=True)
async def _clean_tables(db_conn: Any) -> Any:
    async def _wipe() -> None:
        await execute_write_async("DELETE FROM assets WHERE user_id = ?", (UID,))
        await execute_write_async("DELETE FROM user_settings WHERE user_id = ?", (UID,))

    await _wipe()
    yield
    await _wipe()


async def _holding(symbol: str, metadata: str) -> None:
    await execute_write_async(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'HOLDING', ?)",
        (UID, symbol, metadata),
    )


async def _cash(value: Optional[float]) -> None:
    await execute_write_async(
        "INSERT INTO user_settings (user_id, cash_reserve) VALUES (?, ?)",
        (UID, value),
    )


# ── 嚴格讀取器 ─────────────────────────────────────────────────────────
async def test_holdings_strict_missing_quantity_is_none() -> None:
    await _holding("NVDA", json.dumps({"avg_cost": 1.0}))
    assert get_holding_quantities_strict(UID) == {"NVDA": None}


async def test_holdings_strict_absent_symbol_not_in_dict() -> None:
    await _holding("NVDA", json.dumps({"quantity": 3}))
    result = get_holding_quantities_strict(UID)
    assert result == {"NVDA": 3.0}
    assert "AMD" not in result


async def test_holdings_strict_nan_quantity_none() -> None:
    await _holding("NVDA", '{"quantity": NaN}')
    assert get_holding_quantities_strict(UID) == {"NVDA": None}


async def test_holdings_strict_multiple_rows_summed() -> None:
    await _holding("NVDA", json.dumps({"quantity": 3}))
    await _holding("nvda", json.dumps({"quantity": 2.5}))
    assert get_holding_quantities_strict(UID) == {"NVDA": 5.5}


async def test_holdings_strict_one_bad_row_makes_symbol_none() -> None:
    await _holding("NVDA", json.dumps({"quantity": 3}))
    await _holding("nvda", "{}")
    assert get_holding_quantities_strict(UID) == {"NVDA": None}


def test_holdings_strict_db_error_raises() -> None:
    with patch(
        "database.holdings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            get_holding_quantities_strict(UID)


async def test_cash_reserve_strict_null_none() -> None:
    await _cash(None)
    assert get_cash_reserve_strict(UID) is None


def test_cash_reserve_strict_no_row_none() -> None:
    assert get_cash_reserve_strict(UID) is None


async def test_cash_reserve_strict_negative_none() -> None:
    await _cash(-1.0)
    assert get_cash_reserve_strict(UID) is None


async def test_cash_reserve_strict_explicit_zero_kept() -> None:
    await _cash(0.0)
    assert get_cash_reserve_strict(UID) == 0.0


def test_cash_reserve_strict_db_error_raises() -> None:
    with patch(
        "database.user_settings.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            get_cash_reserve_strict(UID)


# ── 帳戶快照 ───────────────────────────────────────────────────────────
class _Env:
    def __init__(self) -> None:
        self.pnl = AsyncMock(return_value={})
        self.nav = AsyncMock(return_value={"nav": 50000.0, "is_complete": True})


@pytest.fixture
def env() -> Iterator[_Env]:
    state = _Env()
    with (
        patch.object(
            mod.market_data_service,
            "get_quote",
            AsyncMock(return_value={"c": 115.0}),
        ),
        patch.object(mod, "TradingService") as service,
        patch.object(mod, "get_kv_cache", return_value=1.0),
        patch.object(mod, "get_safety_payout_threshold", return_value=13000.0),
    ):
        service.return_value.get_portfolio_pnl = state.pnl
        service.return_value.get_market_nav = state.nav
        yield state


async def test_account_nav_incomplete_is_none_with_reason(env: _Env) -> None:
    await _cash(1000.0)
    env.nav.return_value = {"nav": 50000.0, "is_complete": False}
    snap = await mod.load_account_snapshot(None, UID)
    assert snap.nav is None
    assert "NAV 不完整（缺報價或部位）" in snap.unknown_reasons


async def test_account_nav_missing_cash_not_zero(env: _Env) -> None:
    snap = await mod.load_account_snapshot(None, UID)
    assert snap.nav is None
    assert "現金儲備未設定或讀取失敗" in snap.unknown_reasons
    env.nav.assert_not_awaited()


async def test_account_boxx_absent_after_ok_read_is_zero(env: _Env) -> None:
    await _cash(1000.0)
    snap = await mod.load_account_snapshot(None, UID, symbols=("nvda",))
    assert snap.boxx_shares == 0.0
    assert snap.held_qty == {"NVDA": 0.0}
    assert snap.boxx_price == 115.0
    assert snap.nav == 50000.0
    assert snap.unknown_reasons == ()


async def test_account_boxx_missing_quantity_unknown(env: _Env) -> None:
    await _cash(1000.0)
    await _holding("BOXX", "{}")
    snap = await mod.load_account_snapshot(None, UID)
    assert snap.boxx_shares is None
    assert snap.nav is None


async def test_account_holdings_read_failure_all_unknown(env: _Env) -> None:
    await _cash(1000.0)
    with patch.object(
        mod,
        "get_holding_quantities_strict",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        snap = await mod.load_account_snapshot(None, UID, symbols=("NVDA", "AMD"))
    assert snap.held_qty == {"NVDA": None, "AMD": None}
    assert snap.boxx_shares is None
    assert snap.nav is None
    assert "持倉讀取失敗" in snap.unknown_reasons


@pytest.mark.parametrize(
    "dynamic, expected",
    [
        (9000.0, 13000.0),
        (20000.0, 20000.0),
        (RuntimeError("boom"), SAFETY_PAYOUT_LIQUIDITY_STRESS),
        (float("nan"), SAFETY_PAYOUT_LIQUIDITY_STRESS),
    ],
)
async def test_account_red_line_never_below_13000(
    env: _Env, dynamic: Any, expected: float
) -> None:
    kwargs = (
        {"side_effect": dynamic}
        if isinstance(dynamic, Exception)
        else {"return_value": dynamic}
    )
    with patch.object(mod, "get_safety_payout_threshold", **kwargs):
        snap = await mod.load_account_snapshot(None, UID, need_nav=False)
    assert snap.red_line == expected


@pytest.mark.parametrize("rrp", [None, "n/a", float("nan"), RuntimeError("boom")])
async def test_account_red_line_stress_when_rrp_unknown(env: _Env, rrp: Any) -> None:
    kwargs = (
        {"side_effect": rrp} if isinstance(rrp, Exception) else {"return_value": rrp}
    )
    with patch.object(mod, "get_kv_cache", **kwargs):
        snap = await mod.load_account_snapshot(None, UID, need_nav=False)
    assert snap.red_line == SAFETY_PAYOUT_LIQUIDITY_STRESS
    assert snap.unknown_reasons == ()


async def test_account_need_nav_false_skips_pnl(env: _Env) -> None:
    snap = await mod.load_account_snapshot(None, UID, need_nav=False)
    assert snap.nav is None
    assert snap.unknown_reasons == ()
    env.pnl.assert_not_awaited()
    env.nav.assert_not_awaited()


async def test_account_nav_none_when_option_trade_missing_quantity() -> None:
    """期權部位缺少 quantity 時，真實 get_portfolio_pnl -> get_market_nav 須使 nav=None 且帶原因。"""
    from unittest.mock import MagicMock

    await _cash(5000.0)
    bad_trade = MagicMock()
    bad_trade.id = 1
    bad_trade.symbol = "AAPL"
    bad_trade.entry_price = 2.0
    bad_trade.metadata = {
        "opt_type": "put",
        "strike": 150.0,
        "expiry": "2026-01-16",
        "entry_price": 2.0,
    }

    def _get_assets(self: Any, user_id: int, ctx_type: Any) -> list[Any]:
        if getattr(ctx_type, "value", str(ctx_type)) == "TRADE":
            return [bad_trade]
        return []

    with (
        patch("services.asset_manager.AssetManager.get_assets", new=_get_assets),
        patch(
            "market_analysis.portfolio.get_option_chain_quote",
            AsyncMock(return_value={"mid": 2.5, "source": "MID"}),
        ),
        patch.object(
            mod.market_data_service, "get_quote", AsyncMock(return_value={"c": 115.0})
        ),
        patch.object(mod, "get_kv_cache", return_value=1.0),
        patch.object(mod, "get_safety_payout_threshold", return_value=13000.0),
    ):
        snap = await mod.load_account_snapshot(None, UID)

    assert snap.nav is None
    assert mod._REASON_NAV_INCOMPLETE in snap.unknown_reasons


async def test_account_non_boxx_equity_computed_and_clamped(env: _Env) -> None:
    await _cash(1000.0)
    await _holding("BOXX", json.dumps({"quantity": 100.0}))
    snap = await mod.load_account_snapshot(None, UID)
    # 50000 - 1000 - 100 * 115 = 37500.0
    assert snap.non_boxx_equity == pytest.approx(37500.0)

    # 現金 + BOXX 超過 NAV 時夾緊至 0.0
    env.nav.return_value = {"nav": 10000.0, "is_complete": True}
    snap_clamped = await mod.load_account_snapshot(None, UID)
    assert snap_clamped.non_boxx_equity == 0.0


async def test_account_non_boxx_equity_fail_closed_none(env: _Env) -> None:
    # need_nav=False -> None
    await _cash(1000.0)
    await _holding("BOXX", json.dumps({"quantity": 100.0}))
    assert (
        await mod.load_account_snapshot(None, UID, need_nav=False)
    ).non_boxx_equity is None

    # BOXX 報價缺失 -> None
    with patch.object(mod.market_data_service, "get_quote", AsyncMock(return_value={})):
        assert (await mod.load_account_snapshot(None, UID)).non_boxx_equity is None

    # NAV 不完整 -> None
    env.nav.return_value = {"nav": 50000.0, "is_complete": False}
    assert (await mod.load_account_snapshot(None, UID)).non_boxx_equity is None


async def test_account_non_boxx_equity_none_when_boxx_qty_missing(env: _Env) -> None:
    await _cash(1000.0)
    await _holding("BOXX", "{}")
    snap = await mod.load_account_snapshot(None, UID)
    assert snap.boxx_shares is None
    assert snap.non_boxx_equity is None


async def test_account_core_index_equity_zero_calls_when_not_held(env: _Env) -> None:
    await _cash(15_000.0)
    await _holding("BOXX", json.dumps({"quantity": 200.0}))
    with patch.object(
        mod.market_data_service,
        "get_quote",
        AsyncMock(return_value={"c": 115.0}),
    ) as mock_quote:
        snap = await mod.load_account_snapshot(None, UID)
    assert snap.core_index_equity == 0.0
    assert snap.red_line >= 13_000.0
    assert mock_quote.await_count == 1
    mock_quote.assert_awaited_once_with("BOXX")


async def test_account_core_index_equity_computed_for_spy_qqq_and_fail_closed(
    env: _Env,
) -> None:
    await _cash(15_000.0)
    await _holding("BOXX", json.dumps({"quantity": 100.0}))
    await _holding("SPY", json.dumps({"quantity": 40.0}))
    await _holding("QQQ", json.dumps({"quantity": 20.0}))

    async def _quote(sym: str) -> dict[str, float]:
        return {"BOXX": {"c": 115.0}, "SPY": {"c": 500.0}, "QQQ": {"c": 450.0}}[sym]

    with patch.object(mod.market_data_service, "get_quote", side_effect=_quote):
        snap = await mod.load_account_snapshot(None, UID)
    assert snap.core_index_equity == pytest.approx(40.0 * 500.0 + 20.0 * 450.0)
    assert snap.red_line >= 13_000.0

    # SPY 報價缺失 → fail-closed None
    async def _missing_spy(sym: str) -> dict[str, float]:
        return {"BOXX": {"c": 115.0}, "QQQ": {"c": 450.0}}.get(sym, {})

    with patch.object(mod.market_data_service, "get_quote", side_effect=_missing_spy):
        snap_missing = await mod.load_account_snapshot(None, UID)
    assert snap_missing.core_index_equity is None
    assert "SPY 報價缺失" in snap_missing.unknown_reasons

    # need_nav=False → core_index_equity 為 None
    snap_no_nav = await mod.load_account_snapshot(None, UID, need_nav=False)
    assert snap_no_nav.core_index_equity is None


async def test_account_core_index_equity_skips_quotes_when_any_core_qty_none(
    env: _Env,
) -> None:
    await _cash(15_000.0)
    await _holding("BOXX", json.dumps({"quantity": 100.0}))
    await _holding("QQQ", json.dumps({"quantity": 20.0}))
    await _holding("SPY", "{}")
    with patch.object(
        mod.market_data_service,
        "get_quote",
        AsyncMock(return_value={"c": 115.0}),
    ) as mock_quote:
        snap = await mod.load_account_snapshot(None, UID)
    assert snap.core_index_equity is None
    assert "SPY 持股數量缺失" in snap.unknown_reasons
    mock_quote.assert_awaited_once_with("BOXX")


# ── 輪動部位（need_rotation_legs）──────────────────────────────────────
_TODAY = date(2026, 12, 24)
_LEG_SYMBOLS = ("SPY", "QQQ", "BOXX")


async def _trade(symbol: str, metadata: str) -> None:
    await execute_write_async(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (?, ?, 'TRADE', ?)",
        (UID, symbol, metadata),
    )


def _option(
    opt_type: str = "call", quantity: Any = -1, expiry: str = "2027-01-15"
) -> str:
    return json.dumps(
        {
            "opt_type": opt_type,
            "strike": 500.0,
            "expiry": expiry,
            "quantity": quantity,
        }
    )


async def _legs() -> dict[str, mod.RotationLeg]:
    snap = await mod.load_account_snapshot(
        None, UID, need_nav=False, need_rotation_legs=True, today=_TODAY
    )
    assert snap.rotation_legs is not None
    assert tuple(snap.rotation_legs) == _LEG_SYMBOLS
    return snap.rotation_legs


async def test_rotation_legs_default_call_unchanged(env: _Env) -> None:
    await _cash(1000.0)
    await _holding("SPY", json.dumps({"quantity": 10}))
    await _holding("BOXX", json.dumps({"quantity": 100}))
    with (
        patch.object(
            mod.market_data_service,
            "get_quote",
            AsyncMock(return_value={"c": 115.0}),
        ) as quote,
        patch.object(mod, "list_trade_metadata") as trades,
    ):
        snap = await mod.load_account_snapshot(None, UID)
    assert snap.rotation_legs is None
    assert [c.args for c in quote.await_args_list] == [("BOXX",), ("SPY",)]
    trades.assert_not_called()


async def test_rotation_legs_one_quote_per_symbol(env: _Env) -> None:
    await _cash(1000.0)
    await _holding("SPY", json.dumps({"quantity": 10}))
    await _holding("QQQ", json.dumps({"quantity": 5}))
    quotes = {
        "BOXX": {"c": 115.0, "t": 1000},
        "SPY": {"c": 500.0, "t": 2000},
        "QQQ": {"c": 450.0, "t": 3000},
    }
    with patch.object(
        mod.market_data_service, "get_quote", AsyncMock(side_effect=quotes.get)
    ) as quote:
        snap = await mod.load_account_snapshot(None, UID, need_rotation_legs=True)
    assert sorted(c.args[0] for c in quote.await_args_list) == ["BOXX", "QQQ", "SPY"]
    assert snap.core_index_equity == pytest.approx(10 * 500.0 + 5 * 450.0)
    assert snap.rotation_legs is not None
    assert {
        k: (v.symbol, v.price, v.price_time) for k, v in snap.rotation_legs.items()
    } == {
        "SPY": ("SPY", 500.0, 2000),
        "QQQ": ("QQQ", 450.0, 3000),
        "BOXX": ("BOXX", 115.0, 1000),
    }
    assert snap.unknown_reasons == ()


async def test_rotation_legs_signed_quantity_and_absent_zero(env: _Env) -> None:
    await _holding("SPY", json.dumps({"quantity": -10}))
    legs = await _legs()
    assert legs["SPY"].quantity == -10.0
    assert legs["QQQ"].quantity == 0.0
    assert legs["BOXX"].quantity == 0.0


async def test_rotation_legs_no_spy_row_is_zero(env: _Env) -> None:
    assert (await _legs())["SPY"].quantity == 0.0


async def test_rotation_legs_missing_quantity_is_unknown(env: _Env) -> None:
    await _holding("SPY", "{}")
    snap = await mod.load_account_snapshot(
        None, UID, need_nav=False, need_rotation_legs=True
    )
    assert snap.rotation_legs is not None
    assert snap.rotation_legs["SPY"].quantity is None
    assert snap.rotation_legs["QQQ"].quantity == 0.0
    assert snap.unknown_reasons == ()


async def test_rotation_legs_holdings_read_failure(env: _Env) -> None:
    with patch.object(
        mod,
        "get_holding_quantities_strict",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        legs = await _legs()
    assert [leg.quantity for leg in legs.values()] == [None, None, None]


@pytest.mark.parametrize(
    "quote",
    [
        {"c": float("nan"), "t": 1000},
        {"c": 0.0, "t": 1000},
        {"c": True, "t": 1000},
        {"t": 1000},
        {},
        RuntimeError("boom"),
    ],
)
async def test_rotation_legs_bad_price_is_unknown(env: _Env, quote: Any) -> None:
    kwargs = (
        {"side_effect": quote}
        if isinstance(quote, Exception)
        else {"return_value": quote}
    )
    with patch.object(mod.market_data_service, "get_quote", AsyncMock(**kwargs)):
        legs = await _legs()
    for leg in legs.values():
        assert leg.price is None
        assert leg.price_time is None


@pytest.mark.parametrize("stamp", [None, 0, -5, float("nan"), True, "n/a"])
async def test_rotation_legs_bad_time_keeps_price(env: _Env, stamp: Any) -> None:
    with patch.object(
        mod.market_data_service,
        "get_quote",
        AsyncMock(return_value={"c": 115.0, "t": stamp}),
    ):
        legs = await _legs()
    for leg in legs.values():
        assert leg.price == 115.0
        assert leg.price_time is None


@pytest.mark.parametrize(
    "trades, locked",
    [
        ([], 0.0),
        ([_option(), _option()], 200.0),
        ([_option(quantity=-2)], 200.0),
        ([_option(expiry="2026-12-23")], 0.0),
        ([_option(expiry="2026-12-24")], 100.0),
        ([_option(), _option(quantity=1)], 100.0),
        ([_option("CALL")], 100.0),
        ([_option("put")], 0.0),
        ([_option("put", quantity=None, expiry="bad")], 0.0),
        ([_option(quantity=1, expiry="bad")], 0.0),
    ],
)
async def test_rotation_legs_cc_locked_shares(
    env: _Env, trades: list[str], locked: float
) -> None:
    for metadata in trades:
        await _trade("SPY", metadata)
    assert (await _legs())["SPY"].cc_locked_shares == locked


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[]",
        _option("straddle"),
        _option(quantity=None),
        _option(quantity=True),
        _option(quantity=float("nan")),
        _option(expiry="bad"),
    ],
)
async def test_rotation_legs_bad_row_only_affects_its_symbol(
    env: _Env, bad: str
) -> None:
    await _trade("SPY", _option())
    await _trade("QQQ", _option())
    await _trade("QQQ", bad)
    legs = await _legs()
    assert legs["QQQ"].cc_locked_shares is None
    assert legs["SPY"].cc_locked_shares == 100.0
    assert legs["BOXX"].cc_locked_shares == 0.0


async def test_rotation_legs_trade_read_failure(env: _Env) -> None:
    with patch.object(
        mod, "list_trade_metadata", side_effect=sqlite3.OperationalError("boom")
    ):
        legs = await _legs()
    assert [leg.cc_locked_shares for leg in legs.values()] == [None, None, None]
    assert [leg.quantity for leg in legs.values()] == [0.0, 0.0, 0.0]


async def test_rotation_legs_fractional_short_call_rounds_up(env: _Env) -> None:
    await _trade("SPY", _option(quantity=-1.5))
    assert (await _legs())["SPY"].cc_locked_shares == 200.0


async def test_rotation_legs_default_today_is_us_eastern(env: _Env) -> None:
    # UTC 已是 12/25，美東仍是 12/24：當日到期的部位必須計入
    instant = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return instant.astimezone(tz)

    await _trade("SPY", _option(expiry="2026-12-24"))
    await _trade("SPY", _option("put", expiry="2026-12-24"))
    with patch.object(mod, "datetime", _Clock):
        snap = await mod.load_account_snapshot(
            None, UID, need_nav=False, need_rotation_legs=True
        )
    assert snap.rotation_legs is not None
    assert snap.rotation_legs["SPY"].cc_locked_shares == 100.0
    assert snap.short_put_collateral == 50_000.0


async def test_rotation_legs_one_quote_failure_keeps_others(env: _Env) -> None:
    await _holding("QQQ", json.dumps({"quantity": 5}))

    async def _quote(sym: str) -> dict[str, float]:
        if sym == "QQQ":
            raise RuntimeError("boom")
        return {"c": 500.0 if sym == "SPY" else 115.0, "t": 1000}

    with patch.object(mod.market_data_service, "get_quote", side_effect=_quote):
        legs = await _legs()
    assert (legs["QQQ"].price, legs["QQQ"].price_time) == (None, None)
    assert legs["QQQ"].quantity == 5.0
    assert (legs["SPY"].price, legs["SPY"].price_time) == (500.0, 1000)
    assert (legs["BOXX"].price, legs["BOXX"].price_time) == (115.0, 1000)


# ── 短 put 擔保金 ──────────────────────────────────────────────────────
def _put(strike: Any = 500.0, quantity: Any = -1, expiry: str = "2027-01-15") -> str:
    return json.dumps(
        {
            "opt_type": "put",
            "strike": strike,
            "expiry": expiry,
            "quantity": quantity,
        }
    )


async def _collateral() -> Optional[float]:
    snap = await mod.load_account_snapshot(
        None, UID, need_nav=False, need_rotation_legs=True, today=_TODAY
    )
    return snap.short_put_collateral


@pytest.mark.parametrize(
    "trades, expected",
    [
        ([], 0.0),
        ([_option()], 0.0),
        ([_option(quantity=None, expiry="bad")], 0.0),
        ([_put(quantity=-2)], 100_000.0),
        ([_put(), _put(490.0, 1)], 1_000.0),
        ([_put(490.0, 1)], 0.0),
        ([_put(expiry="2026-12-24")], 50_000.0),
        ([_put(expiry="2026-12-23")], 0.0),
        ([_put(None, None, "2026-12-23")], 0.0),
    ],
)
async def test_put_collateral_values(
    env: _Env, trades: list[str], expected: float
) -> None:
    for metadata in trades:
        await _trade("SPY", metadata)
    assert await _collateral() == expected


async def test_put_collateral_does_not_pair_across_symbols(env: _Env) -> None:
    await _trade("SPY", _put())
    await _trade("AAPL", _put(490.0, 1))
    assert await _collateral() == 50_000.0


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[]",
        _option("straddle"),
        _put(expiry="bad"),
        _put(quantity=None),
        _put(quantity=0),
        _put(quantity=-1.5),
        _put(quantity=True),
        _put(quantity=float("nan")),
        _put(strike=None),
        _put(strike=0),
        _put(strike=-5.0),
        _put(strike=True),
        _put(strike=float("inf")),
    ],
)
async def test_put_collateral_bad_row_is_unknown(env: _Env, bad: str) -> None:
    await _trade("SPY", _option())
    await _trade("SPY", _put())
    await _trade("AAPL", bad)
    snap = await mod.load_account_snapshot(
        None, UID, need_nav=False, need_rotation_legs=True, today=_TODAY
    )
    assert snap.short_put_collateral is None
    assert snap.rotation_legs is not None
    assert snap.rotation_legs["SPY"].cc_locked_shares == 100.0
    assert snap.unknown_reasons == ()


async def test_put_collateral_read_failure_is_unknown(env: _Env) -> None:
    with patch.object(
        mod, "list_trade_metadata", side_effect=sqlite3.OperationalError("boom")
    ):
        assert await _collateral() is None


async def test_put_collateral_reads_trades_once_only_when_requested(
    env: _Env,
) -> None:
    with patch.object(mod, "list_trade_metadata", return_value=[]) as trades:
        snap = await mod.load_account_snapshot(None, UID, need_nav=False)
        assert snap.short_put_collateral is None
        trades.assert_not_called()
        assert await _collateral() == 0.0
        trades.assert_called_once_with(UID)


async def test_put_collateral_contract_cap(env: _Env) -> None:
    cap = mod._MAX_PUT_CONTRACTS

    async def _wipe() -> None:
        await execute_write_async("DELETE FROM assets WHERE user_id = ?", (UID,))

    await _trade("SPY", _put(quantity=-(cap + 1)))
    assert await _collateral() is None

    # 多空合計超過上限
    await _wipe()
    await _trade("SPY", _put(quantity=-cap))
    await _trade("SPY", _put(400.0, 1))
    assert await _collateral() is None

    await _wipe()
    await _trade("SPY", _put(quantity=-cap))
    assert await _collateral() == 500.0 * 100 * cap


async def test_put_collateral_different_expiry_not_offset(env: _Env) -> None:
    await _trade("SPY", _put())
    await _trade("SPY", _put(400.0, 1, "2027-02-19"))
    assert await _collateral() == 50_000.0
