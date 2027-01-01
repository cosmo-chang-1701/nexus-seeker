"""帳戶層主題／板塊額度查詢（持倉估值＋分類）。"""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

import market_time
from database import push_engine_state as push_state
from market_analysis.push_engine.correlation_caps import CorrelationRoom
from services.stock_classification_service import StockClassification
from services.stock_correlation_service import (
    check_correlation_room,
    load_group_weights,
)

_USER = 916101
_NAV = 100_000.0
_S = "services.stock_correlation_service"
_SEMI = ("Semiconductors", "Technology")

_CLASSES: dict[str, tuple[Optional[str], Optional[str]]] = {
    "NEW": _SEMI,
    "AAA": _SEMI,
    "BBB": _SEMI,
    "HODL": _SEMI,
    "TQQQ": _SEMI,
    "CCC": _SEMI,
    "DDD": _SEMI,
}


@pytest.fixture(autouse=True)
def clean_rows(db_conn: Any) -> Iterator[None]:
    def _clean() -> None:
        db_conn.execute("DELETE FROM assets WHERE user_id = ?", (_USER,))
        db_conn.execute(
            "DELETE FROM push_engine_entry_cards WHERE user_id = ?", (_USER,)
        )
        db_conn.execute("DELETE FROM push_engine_positions WHERE user_id = ?", (_USER,))
        db_conn.commit()

    _clean()
    yield
    _clean()


async def _classify(symbols: list[str]) -> dict[str, StockClassification]:
    result: dict[str, StockClassification] = {}
    for symbol in symbols:
        if symbol == "ETF":
            result[symbol] = StockClassification(symbol, None, None, "YAHOO", True)
            continue
        theme, sector = _CLASSES.get(symbol, (None, None))
        result[symbol] = StockClassification(symbol, theme, sector, "STATIC")
    return result


@pytest.fixture(autouse=True)
def classes() -> Iterator[None]:
    with patch(f"{_S}.load_classifications", new=_classify):
        yield


def _hold(
    db_conn: Any, symbol: str, quantity: float = 100.0, buy_and_hold: int = 0
) -> None:
    db_conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata, buy_and_hold) "
        "VALUES (?, ?, 'HOLDING', ?, ?)",
        (_USER, symbol, json.dumps({"quantity": quantity}), buy_and_hold),
    )
    db_conn.commit()


async def _price(_symbol: str) -> float:
    return 100.0


async def _check(symbol: str = "NEW", nav: Optional[float] = _NAV) -> CorrelationRoom:
    return await check_correlation_room(_USER, symbol, nav=nav, price_of=_price)


async def test_counts_tactical_holdings_only(db_conn: Any) -> None:
    _hold(db_conn, "AAA")
    _hold(db_conn, "BBB", quantity=230.0)
    _hold(db_conn, "HODL", quantity=900.0, buy_and_hold=1)
    _hold(db_conn, "TQQQ", quantity=900.0)
    _hold(db_conn, "SPY", quantity=900.0)
    _hold(db_conn, "ETF", quantity=900.0)
    _hold(db_conn, "GONE", quantity=0.0)
    result = await _check()
    assert result.ok
    assert result.theme_count == 2
    assert result.remaining_usd == pytest.approx(17_000.0)


async def test_unknown_candidate_blocks(db_conn: Any) -> None:
    result = await _check("MYSTERY")
    assert not result.ok
    assert result.reasons == ("細分主題／板塊資料未知",)
    assert (await _check("NEW")).ok


async def test_etf_candidate_is_not_capped_or_blocked(db_conn: Any) -> None:
    _hold(db_conn, "AAA", quantity=900.0)
    result = await _check("ETF")
    assert result.ok and result.remaining_usd is None
    assert not (await _check("NEW")).ok


async def _pending_card(symbol: str) -> None:
    yesterday = datetime.now(market_time.ny_tz).date() - timedelta(days=1)
    await push_state.record_entry_card(
        _USER,
        push_state.MODE_DRY_RUN,
        push_state.EntryCard(
            symbol=symbol,
            channel=push_state.CHANNEL_CH1,
            stage=1,
            sent_trade_date=yesterday.isoformat(),
            source=push_state.SOURCE_ENGINE_P1,
            entry_price=100.0,
            target_shares=100,
        ),
    )


async def test_own_pending_card_does_not_bypass_theme_count(db_conn: Any) -> None:
    for symbol in ("AAA", "BBB", "CCC", "DDD"):
        _hold(db_conn, symbol, quantity=50.0)
    await _pending_card("NEW")
    result = await _check()
    assert not result.ok and result.remaining_usd == 0.0
    assert "4/4 檔" in result.reasons[0]
    # 對照：候選已登記持股時不受檔數限制
    _hold(db_conn, "NEW", quantity=50.0)
    held = await _check()
    assert held.ok
    assert held.remaining_usd == pytest.approx(25_000.0)


async def test_pending_entry_card_counts() -> None:
    await _pending_card("AAA")
    result = await _check()
    assert result.theme_count == 1
    assert result.remaining_usd == pytest.approx(40_000.0)


async def test_unpriced_holding_blocks(db_conn: Any) -> None:
    _hold(db_conn, "AAA")

    async def _none(_symbol: str) -> None:
        return None

    result = await check_correlation_room(_USER, "NEW", nav=_NAV, price_of=_none)
    assert not result.ok and result.remaining_usd == 0.0
    assert (await _check()).ok


@pytest.mark.parametrize(
    "patched",
    [
        {"new": AsyncMock(return_value=None)},
        {"new": AsyncMock(side_effect=RuntimeError("boom"))},
    ],
    ids=["none", "raise"],
)
async def test_holdings_failure_blocks_and_weights_unknown(
    patched: dict[str, Any],
) -> None:
    with patch(f"{_S}.load_valued_lots", **patched):
        assert not (await _check()).ok
        assert await load_group_weights(_USER, nav=_NAV, price_of=_price) is None


async def test_classification_failure_blocks() -> None:
    with patch(f"{_S}.load_classifications", side_effect=RuntimeError("boom")):
        assert not (await _check()).ok
        assert await load_group_weights(_USER, nav=_NAV, price_of=_price) is None


@pytest.mark.parametrize("nav", [None, 0.0, float("nan")])
async def test_invalid_nav(nav: Optional[float]) -> None:
    assert not (await _check(nav=nav)).ok
    assert await load_group_weights(_USER, nav=nav, price_of=_price) is None


async def test_group_weights(db_conn: Any) -> None:
    _hold(db_conn, "AAA", quantity=540.0)
    _hold(db_conn, "ETF", quantity=900.0)
    groups = await load_group_weights(_USER, nav=_NAV, price_of=_price)
    assert groups is not None
    assert [(g.kind, g.name, g.count, g.drifted) for g in groups] == [
        ("THEME", "Semiconductors", 1, True),
        ("SECTOR", "Technology", 1, False),
    ]
    assert groups[0].weight_pct == pytest.approx(0.54)
