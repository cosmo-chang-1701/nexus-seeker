"""單元測試：services/account_snapshot.py 與嚴格讀取器。"""

from __future__ import annotations

import json
import sqlite3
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
